"""
KRX 정보데이터시스템 Open API 명세 (스펙 문서 18종)와 응답 → DB 행 변환.

모든 API 는 GET {BASE_URL}/{분류}/{api}?basDd=YYYYMMDD (헤더 AUTH_KEY) 로 호출하고
{"OutBlock_1": [{...}, ...]} 를 돌려준다. 응답 값은 모두 문자열이며 값이 없으면 "-" 또는 "".

여기서 필드별 DB 타입을 정하고, 응답 dict 를 INSERT 용 튜플로 바꾸는 변환기를 API 마다 미리 만들어 둔다.
(행마다 객체를 만들지 않고 튜플로 바로 변환 → 수천 행 응답도 변환 비용이 작다)

변환 규칙 — DB 에서 조용히 값이 바뀌거나(반올림) 그날 저장 전체가 실패(범위 초과)하지 않도록 파이썬에서 먼저 처리:
- 숫자: 쉼표 제거. 소수 자릿수가 컬럼보다 많으면 사사오입(ROUND_HALF_UP) 후 경고.
  정수 컬럼에 소수가 오면 사사오입 후 경고. 컬럼 범위를 넘거나 숫자가 아니면 그 값만 NULL + 경고.
- 문자: 컬럼 길이를 넘으면 잘라서 저장 + 경고 (strict 모드에서 그날 저장 전체가 실패하는 것을 막음).
- 경고는 (API, 필드, 종류)마다 한 번만 남긴다.

DB 이름 — KRX 약어 대신 읽히는 영문 이름을 쓴다 (KIS·Crypto 파이프라인과 같은 규칙):
- 테이블: {대상}_daily / _master (예: stock_daily, index_daily, stock_master). 주식은 유가·코스닥을, 지수는 KRX·KOSPI·KOSDAQ 시리즈를
  한 테이블에 두고 market / index_group 열로 구분한다(ApiSpec.scope - 이미 받은 날짜는 시장별로 따로 판단)
- 컬럼: trade_date, open/high/low/close_price, change_amt, change_rate, volume, trading_value, market_cap …
- 매핑은 아래 필드 정의의 (KRX 응답 필드명, DB 컬럼명, 한글 설명) 이다. 예전 이름(sto_stk_bydd_trd, tdd_clsprc)으로
  만든 DB 는 db.Repository.migrate_legacy 가 데이터를 그대로 둔 채 이름만 바꾼다.
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import Enum
from operator import itemgetter
from typing import Any, Callable

log = logging.getLogger("krx")

BASE_URL = "https://data-dbg.krx.co.kr/svc/apis"
DEFAULT_SINCE = date(2010, 1, 4)

# 분류 코드(URL 첫 경로) → 화면 표시명. 화면 배치 순서이기도 하다.
CATEGORIES = {"idx": "지수", "sto": "주식", "etp": "증권상품", "drv": "파생상품", "bon": "채권", "gen": "일반상품"}

_NULLS = frozenset(("", "-", "--", "N/A"))
_BIGINT_MIN, _BIGINT_MAX = -2 ** 63, 2 ** 63 - 1


class Kind(Enum):
    """필드 종류 → (PostgreSQL 타입, 전체 자릿수, 소수 자릿수)."""
    DATE = ("DATE", 0, 0)
    TEXT = ("VARCHAR", 0, 0)
    PRICE = ("DECIMAL(24,6)", 24, 6)  # 가격·지수·대비 (부호 있음)
    RATE = ("DECIMAL(16,6)", 16, 6)   # 등락률·수익률·내재변동성 (% 단위 그대로)
    QTY = ("BIGINT", 19, 0)           # 거래량·거래대금·시가총액·주식수 (정수)
    AMT = ("DECIMAL(28,4)", 28, 4)    # 채권 거래량·거래대금 (소수 표기 대비)
    FINE = ("DECIMAL(28,10)", 28, 10)  # 소수 자리가 긴 값 (조정된 주식선물 거래승수 등)

    def __init__(self, sql: str, precision: int, scale: int):
        self.sql = sql
        self.precision = precision
        self.scale = scale


# ── 경고 (API·필드·종류마다 한 번) ──────────────────────────────────
_warned: set[tuple] = set()
_warn_lock = threading.Lock()


def warn_once(key: tuple, msg: str, *args):
    with _warn_lock:
        if key in _warned:
            return
        _warned.add(key)
    log.warning(msg, *args)


def reset_warnings():
    """수집 작업마다 경고를 다시 한 번씩 보이도록 초기화."""
    with _warn_lock:
        _warned.clear()


# ── 값 변환기 ────────────────────────────────────────────────────────
def _clean(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return None if s in _NULLS else s.replace(",", "").removesuffix("%")   # 파일 값은 "7.200%" 처럼 % 가 붙기도 함


def _date_converter(owner: str, name: str) -> Callable[[Any], date | None]:
    def conv(v: Any) -> date | None:
        s = _clean(v)
        if s is None:
            return None
        t = s.replace("-", "").replace("/", "").replace(".", "")
        if len(t) == 8 and t.isdigit():
            try:
                return date(int(t[:4]), int(t[4:6]), int(t[6:]))
            except ValueError:
                pass
        warn_once((owner, name, "date"), "[%s] %s: 날짜가 아닌 값 %r → NULL", owner, name, s)
        return None

    return conv


def _decimal_converter(owner: str, name: str, kind: Kind) -> Callable[[Any], Decimal | None]:
    scale, int_digits = kind.scale, kind.precision - kind.scale
    quantum = Decimal(1).scaleb(-scale)

    def conv(v: Any) -> Decimal | None:
        s = _clean(v)
        if s is None:
            return None
        try:
            d = Decimal(s)
        except InvalidOperation:
            warn_once((owner, name, "nan"), "[%s] %s: 숫자가 아닌 값 %r → NULL", owner, name, s)
            return None
        if not d.is_finite():
            return None
        if d and d.adjusted() >= int_digits:  # 범위 검사를 먼저 해야 quantize 가 자릿수 초과로 실패하지 않는다
            warn_once((owner, name, "range"), "[%s] %s: 정수부 %d자리를 넘는 값(예: %s) → NULL",
                      owner, name, int_digits, s)
            return None
        dot = s.find(".")
        if (dot >= 0 and len(s) - dot - 1 > scale) or "e" in s or "E" in s:  # 문자열로 먼저 걸러 대부분은 건너뜀
            q = d.quantize(quantum, ROUND_HALF_UP)
            if q != d:  # 1.2300000 처럼 끝자리 0 만 많은 경우는 값이 같으므로 경고하지 않는다
                warn_once((owner, name, "scale"), "[%s] %s: 소수 %d자리를 넘는 값(예: %s) → 사사오입 저장",
                          owner, name, scale, s)
                if q.adjusted() >= int_digits:  # 9999.9999999 → 10000.000000 처럼 올림으로 자릿수가 는 경우
                    return None
            d = q
        return d

    return conv


def _int_converter(owner: str, name: str) -> Callable[[Any], int | None]:
    def conv(v: Any) -> int | None:
        s = _clean(v)
        if s is None:
            return None
        try:
            n = int(s)
        except ValueError:
            try:
                d = Decimal(s)
            except InvalidOperation:
                warn_once((owner, name, "nan"), "[%s] %s: 숫자가 아닌 값 %r → NULL", owner, name, s)
                return None
            if not d.is_finite():
                return None
            n = int(d.to_integral_value(ROUND_HALF_UP))
            if n != d:
                warn_once((owner, name, "frac"), "[%s] %s: 정수 컬럼에 소수 값(예: %s) → 사사오입 저장",
                          owner, name, s)
        if _BIGINT_MIN <= n <= _BIGINT_MAX:
            return n
        warn_once((owner, name, "range"), "[%s] %s: BIGINT 범위를 넘는 값(예: %s) → NULL", owner, name, s)
        return None

    return conv


def _text_converter(owner: str, name: str, size: int, key: bool) -> Callable[[Any], str | None]:
    def conv(v: Any) -> str | None:
        s = "" if v is None else str(v).strip()
        if not key and s in _NULLS:
            return None  # 키 컬럼은 NOT NULL 이라 빈 값도 "" 로 둔다
        if len(s) > size:
            warn_once((owner, name, "len"), "[%s] %s: %d자를 넘는 값(예: %r) → 잘라서 저장", owner, name, size, s)
            return s[:size]
        return s

    return conv


@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str          # KRX 응답 필드명 (예: TDD_CLSPRC)
    column: str        # DB 컬럼명 (예: close_price)
    desc: str          # 한글 설명 (컬럼 COMMENT)
    kind: Kind = Kind.TEXT
    size: int = 100    # TEXT 길이

    @property
    def legacy_column(self) -> str:
        """예전 버전의 컬럼명 (응답 필드명 소문자) — 기존 DB 이름 변경용."""
        return self.name.lower()

    @property
    def sql_type(self) -> str:
        return f"VARCHAR({self.size})" if self.kind is Kind.TEXT else self.kind.sql

    def converter(self, owner: str, key: bool) -> Callable[[Any], Any]:
        if self.kind is Kind.TEXT:
            return _text_converter(owner, self.name, self.size, key)
        if self.kind is Kind.DATE:
            return _date_converter(owner, self.name)
        if self.kind is Kind.QTY:
            return _int_converter(owner, self.name)
        return _decimal_converter(owner, self.name, self.kind)


@dataclass(slots=True)
class Converted:
    rows: list[tuple]
    other_date: int = 0   # 응답 기준일이 요청일과 달라 제외한 행
    duplicates: int = 0   # 같은 기본키가 반복된 행 (DB 에는 마지막 행이 남는다)


@dataclass(frozen=True, slots=True)
class ApiSpec:
    path: str                      # KRX API 경로 "sto/stk_bydd_trd"
    table: str                     # DB 테이블명 "stock_daily"
    title: str                     # 스펙 문서 제목 (테이블 COMMENT)
    fields: tuple[FieldSpec, ...]  # 응답 필드 (DB 컬럼 순서)
    keys: tuple[str, ...]          # 기본키 (응답 필드명)
    since: date = DEFAULT_SINCE    # 데이터 제공 시작일
    keep_latest: bool = False      # 종목기본정보: 종목당 1행, 가장 최근 기준일 값만 유지
    scope: tuple[str, str] = ()    # 여러 API 가 한 테이블을 쓸 때 이 API 의 행: (컬럼, LIKE 패턴) 예 ("market", "KOSPI")
    _plan: tuple = field(init=False, repr=False, compare=False)
    _bas_pos: int = field(init=False, repr=False, compare=False)
    _key_of: Callable = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        names = [f.name for f in self.fields]
        cols = [f.column for f in self.fields]
        if "BAS_DD" not in names or not set(self.keys) <= set(names) or len(set(names)) != len(names):
            raise ValueError(f"{self.path}: BAS_DD·키 필드가 있어야 하고 필드명이 중복되면 안 됩니다")
        if len(set(cols)) != len(cols) or not all(_IDENT.fullmatch(c) for c in (*cols, self.table)):
            raise ValueError(f"{self.path}: 컬럼명이 중복되거나 영문 소문자·숫자·_ 형식이 아닙니다")
        owner = self.path
        object.__setattr__(self, "_plan", tuple((f.name, f.converter(owner, f.name in self.keys))
                                                for f in self.fields))
        object.__setattr__(self, "_bas_pos", names.index("BAS_DD"))
        object.__setattr__(self, "_key_of", itemgetter(*(names.index(k) for k in self.keys)))

    @property
    def api_id(self) -> str:
        return self.path.rsplit("/", 1)[1]

    @property
    def category(self) -> str:
        return self.path.split("/", 1)[0]

    @property
    def legacy_table(self) -> str:
        """예전 버전의 테이블명 (sto_stk_bydd_trd 형식) — 기존 DB 이름 변경용."""
        return self.path.replace("/", "_")

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(f.column for f in self.fields)

    @property
    def date_column(self) -> str:
        """기준일(BAS_DD) 컬럼: 일별 테이블은 trade_date, 종목기본정보는 as_of_date."""
        return self.fields[self._bas_pos].column

    @property
    def key_columns(self) -> tuple[str, ...]:
        col = {f.name: f.column for f in self.fields}
        return tuple(col[k] for k in self.keys)

    def convert(self, raw: list[dict], bas_dd: date) -> Converted:
        """응답 OutBlock_1 → INSERT 용 튜플. 요청일의 행만 남긴다 (기준일이 없으면 요청일로 채움)."""
        plan, pos = self._plan, self._bas_pos
        rows, other = [], 0
        for r in raw:
            get = r.get
            row = [conv(get(name)) for name, conv in plan]
            d = row[pos]
            if d is None:
                row[pos] = bas_dd
            elif d != bas_dd:
                other += 1
                continue
            rows.append(tuple(row))
        dup = len(rows) - len(set(map(self._key_of, rows))) if rows else 0
        return Converted(rows, other, dup)


# ── 필드 정의: (KRX 응답 필드명, DB 컬럼명, 한글 설명) ───────────────────────
_IDENT = re.compile(r"[a-z][a-z0-9_]*")
def _dt(name, col, desc): return FieldSpec(name, col, desc, Kind.DATE)
def _tx(name, col, desc, size=100): return FieldSpec(name, col, desc, Kind.TEXT, size)
def _px(name, col, desc): return FieldSpec(name, col, desc, Kind.PRICE)
def _rt(name, col, desc): return FieldSpec(name, col, f"{desc}(%)", Kind.RATE)
def _qty(name, col, desc): return FieldSpec(name, col, desc, Kind.QTY)
def _amt(name, col, desc): return FieldSpec(name, col, desc, Kind.AMT)


_TRADE_DATE = _dt("BAS_DD", "trade_date", "기준일자")
_VOLUME = _qty("ACC_TRDVOL", "volume", "거래량")
_VALUE = _qty("ACC_TRDVAL", "trading_value", "거래대금")
_CLOSE_CHANGE = (_px("TDD_CLSPRC", "close_price", "종가"), _px("CMPPREVDD_PRC", "change_amt", "전일 대비"))
_CHANGE_RATE = _rt("FLUC_RT", "change_rate", "등락률")
_OPEN_HIGH_LOW = (_px("TDD_OPNPRC", "open_price", "시가"), _px("TDD_HGPRC", "high_price", "고가"),
                  _px("TDD_LWPRC", "low_price", "저가"))

# KRX / KOSPI / KOSDAQ 시리즈 (파생상품지수는 앞 9개)
_INDEX = (
    _TRADE_DATE, _tx("IDX_CLSS", "index_group", "계열구분", 50), _tx("IDX_NM", "index_name", "지수명", 150),
    _px("CLSPRC_IDX", "close_price", "종가"), _px("CMPPREVDD_IDX", "change_amt", "전일 대비"), _CHANGE_RATE,
    _px("OPNPRC_IDX", "open_price", "시가"), _px("HGPRC_IDX", "high_price", "고가"), _px("LWPRC_IDX", "low_price", "저가"),
    _VOLUME, _VALUE, _qty("MKTCAP", "market_cap", "상장시가총액"),
)
_INDEX_KEYS = ("BAS_DD", "IDX_CLSS", "IDX_NM")

# 유가증권 / 코스닥 일별매매정보
_STOCK = (
    _TRADE_DATE, _tx("ISU_CD", "ticker", "종목코드", 32), _tx("ISU_NM", "stock_name", "종목명", 200),
    _tx("MKT_NM", "market", "시장구분", 50), _tx("SECT_TP_NM", "market_section", "소속부", 100),
    *_CLOSE_CHANGE, _CHANGE_RATE, *_OPEN_HIGH_LOW, _VOLUME, _VALUE,
    _qty("MKTCAP", "market_cap", "시가총액"), _qty("LIST_SHRS", "listed_shares", "상장주식수"),
)

# 유가증권 / 코스닥 종목기본정보 (응답에 기준일이 없어 요청일을 as_of_date 로 저장)
_STOCK_MASTER = (
    _tx("ISU_CD", "isin_code", "표준코드", 32), _tx("ISU_SRT_CD", "ticker", "단축코드", 16),
    _tx("ISU_NM", "stock_name", "한글 종목명", 200), _tx("ISU_ABBRV", "short_name", "한글 종목약명", 100),
    _tx("ISU_ENG_NM", "english_name", "영문 종목명", 200), _dt("LIST_DD", "listing_date", "상장일"),
    _tx("MKT_TP_NM", "market", "시장구분", 50), _tx("SECUGRP_NM", "security_group", "증권구분", 50),
    _tx("SECT_TP_NM", "market_section", "소속부", 100), _tx("KIND_STKCERT_TP_NM", "stock_type", "주식종류", 50),
    _tx("PARVAL", "par_value", "액면가(무액면 등 원문)", 30), _qty("LIST_SHRS", "listed_shares", "상장주식수"),
    _dt("BAS_DD", "as_of_date", "기준일자(요청일, 마지막으로 확인한 날)"),
)

# 금 / 배출권
_COMMODITY = (
    _TRADE_DATE, _tx("ISU_CD", "item_code", "종목코드", 32), _tx("ISU_NM", "item_name", "종목명", 200),
    *_CLOSE_CHANGE, _CHANGE_RATE, *_OPEN_HIGH_LOW, _VOLUME, _VALUE,
)

# 선물 (주식선물外) / 주식선물(유가)
_FUTURES = (
    _TRADE_DATE, _tx("PROD_NM", "product_name", "상품구분", 100),
    _tx("MKT_NM", "trading_session", "시장구분(정규/야간)", 20),
    _tx("ISU_CD", "contract_code", "종목코드", 32), _tx("ISU_NM", "contract_name", "종목명", 200),
    *_CLOSE_CHANGE, *_OPEN_HIGH_LOW,
    _px("SPOT_PRC", "spot_price", "현물가"), _px("SETL_PRC", "settlement_price", "정산가"),
    _VOLUME, _VALUE, _qty("ACC_OPNINT_QTY", "open_interest", "미결제약정"),
)
_FUTURES_KEYS = ("BAS_DD", "ISU_CD", "MKT_NM")


def _bond(*extra: FieldSpec) -> tuple[FieldSpec, ...]:
    """국채전문유통 / 일반채권 공통 (extra: 만기년수·종목구분)."""
    return (
        _TRADE_DATE, _tx("MKT_NM", "market", "시장구분", 50), _tx("ISU_CD", "bond_code", "종목코드", 32),
        _tx("ISU_NM", "bond_name", "종목명", 200),
        *extra,
        _px("CLSPRC", "close_price", "종가_가격"), _px("CMPPREVDD_PRC", "change_amt", "종가_대비"),
        _rt("CLSPRC_YD", "close_yield", "종가_수익률"),
        _px("OPNPRC", "open_price", "시가_가격"), _rt("OPNPRC_YD", "open_yield", "시가_수익률"),
        _px("HGPRC", "high_price", "고가_가격"), _rt("HGPRC_YD", "high_yield", "고가_수익률"),
        _px("LWPRC", "low_price", "저가_가격"), _rt("LWPRC_YD", "low_yield", "저가_수익률"),
        _amt("ACC_TRDVOL", "volume", "거래량"), _amt("ACC_TRDVAL", "trading_value", "거래대금"),
    )


_BOND_KEYS = ("BAS_DD", "ISU_CD", "MKT_NM")
_ISU_KEYS = ("BAS_DD", "ISU_CD")

SPECS: tuple[ApiSpec, ...] = (
    # 지수
    # KRX·KOSPI·KOSDAQ 시리즈는 한 테이블(index_daily), 계열구분(index_group = KRX / KOSPI / KOSDAQ)으로 구분
    ApiSpec("idx/krx_dd_trd", "index_daily", "지수 일별시세정보 (KRX·KOSPI·KOSDAQ 시리즈)", _INDEX, _INDEX_KEYS,
            scope=("index_group", "KRX")),
    ApiSpec("idx/kospi_dd_trd", "index_daily", "지수 일별시세정보 (KRX·KOSPI·KOSDAQ 시리즈)", _INDEX, _INDEX_KEYS,
            scope=("index_group", "KOSPI")),
    ApiSpec("idx/kosdaq_dd_trd", "index_daily", "지수 일별시세정보 (KRX·KOSPI·KOSDAQ 시리즈)", _INDEX, _INDEX_KEYS,
            scope=("index_group", "KOSDAQ")),
    ApiSpec("idx/bon_dd_trd", "index_bond_daily", "채권지수 시세정보", (
        _TRADE_DATE, _tx("BND_IDX_GRP_NM", "index_name", "지수명", 150),
        _px("TOT_EARNG_IDX", "total_return_index", "총수익지수_종가"),
        _px("TOT_EARNG_IDX_CMPPREVDD", "total_return_change", "총수익지수_대비"),
        _px("NETPRC_IDX", "net_price_index", "순가격지수_종가"),
        _px("NETPRC_IDX_CMPPREVDD", "net_price_change", "순가격지수_대비"),
        _px("ZERO_REINVST_IDX", "zero_reinvest_index", "제로재투자지수_종가"),
        _px("ZERO_REINVST_IDX_CMPPREVDD", "zero_reinvest_change", "제로재투자지수_대비"),
        _px("CALL_REINVST_IDX", "call_reinvest_index", "콜재투자지수_종가"),
        _px("CALL_REINVST_IDX_CMPPREVDD", "call_reinvest_change", "콜재투자지수_대비"),
        _px("MKT_PRC_IDX", "market_price_index", "시장가격지수_종가"),
        _px("MKT_PRC_IDX_CMPPREVDD", "market_price_change", "시장가격지수_대비"),
        _px("AVG_DURATION", "duration", "듀레이션"), _px("AVG_CONVEXITY_PRC", "convexity", "컨벡시티"),
        _rt("BND_IDX_AVG_YD", "ytm", "YTM"),
    ), ("BAS_DD", "BND_IDX_GRP_NM")),
    ApiSpec("idx/drvprod_dd_trd", "index_derivative_daily", "파생상품지수 시세정보", _INDEX[:9], _INDEX_KEYS),
    # 주식
    # 주식: 유가·코스닥이 한 테이블(stock_daily / stock_master), market 열(KOSPI / KOSDAQ…)로 구분
    ApiSpec("sto/stk_bydd_trd", "stock_daily", "주식 일별매매정보 (유가·코스닥)", _STOCK, _ISU_KEYS,
            scope=("market", "KOSPI")),
    ApiSpec("sto/ksq_bydd_trd", "stock_daily", "주식 일별매매정보 (유가·코스닥)", _STOCK, _ISU_KEYS,
            scope=("market", "KOSDAQ%")),
    ApiSpec("sto/stk_isu_base_info", "stock_master", "주식 전종목 기본정보", _STOCK_MASTER, ("ISU_CD",),
            keep_latest=True, scope=("market", "KOSPI")),
    ApiSpec("sto/ksq_isu_base_info", "stock_master", "주식 전종목 기본정보", _STOCK_MASTER, ("ISU_CD",),
            keep_latest=True, scope=("market", "KOSDAQ%")),
    # 증권상품
    ApiSpec("etp/etf_bydd_trd", "etf_daily", "ETF 일별매매정보", (
        _TRADE_DATE, _tx("ISU_CD", "ticker", "종목코드", 32), _tx("ISU_NM", "etf_name", "종목명", 200),
        *_CLOSE_CHANGE, _CHANGE_RATE, _px("NAV", "nav", "순자산가치(NAV)"), *_OPEN_HIGH_LOW, _VOLUME, _VALUE,
        _qty("MKTCAP", "market_cap", "시가총액"), _qty("INVSTASST_NETASST_TOTAMT", "net_assets", "순자산총액"),
        _qty("LIST_SHRS", "listed_units", "상장좌수"), _tx("IDX_IND_NM", "underlying_index", "기초지수_지수명", 200),
        _px("OBJ_STKPRC_IDX", "underlying_close", "기초지수_종가"),
        _px("CMPPREVDD_IDX", "underlying_change_amt", "기초지수_대비"),
        _rt("FLUC_RT_IDX", "underlying_change_rate", "기초지수_등락률"),
    ), _ISU_KEYS),
    # 파생상품
    ApiSpec("drv/fut_bydd_trd", "futures_daily", "선물 일별매매정보 (주식선물外)", _FUTURES, _FUTURES_KEYS),
    ApiSpec("drv/eqsfu_stk_bydd_trd", "stock_futures_daily", "주식선물(유가) 일별매매정보", _FUTURES,
            _FUTURES_KEYS),
    ApiSpec("drv/opt_bydd_trd", "options_daily", "옵션 일별매매정보 (주식옵션外)", (
        _TRADE_DATE, _tx("PROD_NM", "product_name", "상품구분", 100),
        _tx("RGHT_TP_NM", "option_type", "권리유형(CALL/PUT)", 10),
        _tx("ISU_CD", "contract_code", "종목코드", 32), _tx("ISU_NM", "contract_name", "종목명", 200),
        *_CLOSE_CHANGE, *_OPEN_HIGH_LOW,
        _rt("IMP_VOLT", "implied_volatility", "내재변동성"), _px("NXTDD_BAS_PRC", "next_base_price", "익일정산가"),
        _VOLUME, _VALUE, _qty("ACC_OPNINT_QTY", "open_interest", "미결제약정"),
    ), _ISU_KEYS),
    # 채권
    ApiSpec("bon/kts_bydd_trd", "bond_treasury_daily", "국채전문유통시장 일별매매정보",
            _bond(_tx("BND_EXP_TP_NM", "maturity_years", "만기년수", 20),
                  _tx("GOVBND_ISU_TP_NM", "issue_type", "종목구분", 50)), _BOND_KEYS),
    ApiSpec("bon/bnd_bydd_trd", "bond_general_daily", "일반채권시장 일별매매정보", _bond(), _BOND_KEYS),
    # 일반상품
    ApiSpec("gen/oil_bydd_trd", "oil_daily", "석유시장 일별매매정보", (
        _TRADE_DATE, _tx("OIL_NM", "oil_type", "유종구분", 50),
        _px("WT_AVG_PRC", "avg_price_competitive", "가중평균가격_경쟁"),
        _px("WT_DIS_AVG_PRC", "avg_price_negotiated", "가중평균가격_협의"),
        _VOLUME, _VALUE,
    ), ("BAS_DD", "OIL_NM"), since=date(2012, 3, 30)),
    ApiSpec("gen/gold_bydd_trd", "gold_daily", "금시장 일별매매정보", _COMMODITY, _ISU_KEYS, since=date(2014, 3, 24)),
    ApiSpec("gen/ets_bydd_trd", "carbon_credit_daily", "배출권 시장 일별매매정보", _COMMODITY, _ISU_KEYS,
            since=date(2015, 1, 12)),
)

SPEC_BY_ID: dict[str, ApiSpec] = {s.api_id: s for s in SPECS}

# ETF 기본정보는 Open API 에 없어 KRX 정보데이터시스템 'ETF 전종목 기본정보' 화면에서 받은 엑셀/CSV 로 채운다
# (master_files.py). 필드명은 그 파일의 열 제목이고, 파일에 없는 기준일(BAS_DD)은 파일 날짜로 채운다.
# 종목기본정보처럼 종목당 최신 1행만 남겨, 상장폐지된 ETF 도 마지막으로 확인된 값으로 남는다.
# etf_daily 와는 ticker(단축코드)로 연결된다.
ETF_MASTER = ApiSpec("file/etf_base_info", "etf_master", "ETF 전종목 기본정보 (정보데이터시스템 파일)", (
    _tx("표준코드", "isin_code", "표준코드", 32), _tx("단축코드", "ticker", "단축코드", 16),
    _tx("한글종목명", "etf_name", "한글 종목명", 200), _tx("한글종목약명", "short_name", "한글 종목약명", 100),
    _tx("영문종목명", "english_name", "영문 종목명", 200), _dt("상장일", "listing_date", "상장일"),
    _tx("기초지수명", "underlying_index", "기초지수명", 200), _tx("지수산출기관", "index_provider", "지수산출기관", 100),
    _tx("추적배수", "leverage_type", "추적배수(일반/2X 레버리지/1X 인버스 등)", 20),
    _tx("복제방법", "replication_method", "복제방법(실물/합성, 패시브/액티브)", 20),
    _tx("기초시장분류", "underlying_market", "기초시장분류(국내/해외/국내&해외)", 20),
    _tx("기초자산분류", "asset_class", "기초자산분류(주식/채권/원자재 등)", 20),
    _qty("상장좌수", "listed_units", "상장좌수"), _tx("운용사", "asset_manager", "운용사", 50),
    _qty("CU수량", "creation_unit", "CU수량(설정·환매 단위 좌수)"), _rt("총보수", "total_fee", "연 총보수"),
    _tx("과세유형", "tax_type", "과세유형", 50),
    _dt("BAS_DD", "as_of_date", "기준일자(파일 기준일, 마지막으로 확인한 날)"),
), ("표준코드",), keep_latest=True)

# 채권 전종목 기본정보 — 정보데이터시스템 '채권 전종목 기본정보' 파일. 표준코드를 일별 채권 테이블과 같은 이름
# bond_code 로 두어 bond_treasury_daily / bond_general_daily 와 바로 연결된다. 상환·상장폐지된 채권도 남는다.
BOND_MASTER = ApiSpec("file/bond_base_info", "bond_master", "채권 전종목 기본정보 (정보데이터시스템 파일)", (
    _tx("표준코드", "bond_code", "표준코드", 32), _tx("단축코드", "short_code", "단축코드", 16),
    _tx("한글종목명", "bond_name", "한글 종목명", 200), _tx("한글종목약명", "short_name", "한글 종목약명", 100),
    _tx("영문종목명", "english_name", "영문 종목명", 200), _tx("발행기관", "issuer", "발행기관", 100),
    _tx("채권유형", "bond_type", "채권유형(국채/지방채/특수채/회사채/외국채)", 20),
    _tx("채권분류", "bond_class", "채권분류(국고채권/일반사채 등)", 50),
    _dt("상장일", "listing_date", "상장일"), _dt("발행일", "issue_date", "발행일"), _dt("상환일", "maturity_date", "상환일(만기일)"),
    _rt("표면금리", "coupon_rate", "표면금리"), _qty("발행금액", "issue_amount", "발행금액(원)"),
    _qty("상장금액", "listed_amount", "상장금액(원)"),
    _tx("(국채)만기년수", "maturity_years", "만기년수(국채만)", 20), _tx("(국채)종목구분", "issue_type", "종목구분(국채만: 지표/경과)", 50),
    _dt("BAS_DD", "as_of_date", "기준일자(파일 기준일, 마지막으로 확인한 날)"),
), ("표준코드",), keep_latest=True)

# ── 정보데이터시스템 상품군별 전종목 기본정보 파일 (data_XXXX_YYYYMMDD.xlsx) — 종목당 최신 1행 ──
_MASTER_AS_OF = _dt("BAS_DD", "as_of_date", "기준일자(파일 기준일, 마지막으로 확인한 날)")
_M_CODE = (_tx("표준코드", "isin_code", "표준코드", 32), _tx("단축코드", "ticker", "단축코드", 16))

# 주식 전종목(유가·코스닥·코넥스) — Open API 종목기본정보(유가·코스닥)와 같은 stock_master 에 넣는다(코넥스는 파일로만)
STOCK_MASTER = ApiSpec("file/stock_base_info", "stock_master", "주식 전종목 기본정보", (
    *_M_CODE, _tx("한글종목명", "stock_name", "한글 종목명", 200), _tx("한글종목약명", "short_name", "한글 종목약명", 100),
    _tx("영문종목명", "english_name", "영문 종목명", 200), _dt("상장일", "listing_date", "상장일"),
    _tx("시장구분", "market", "시장구분(KOSPI/KOSDAQ/KONEX 등)", 50), _tx("증권구분", "security_group", "증권구분", 50),
    _tx("소속부", "market_section", "소속부", 100), _tx("주식종류", "stock_type", "주식종류", 50),
    _tx("액면가", "par_value", "액면가(무액면 등 원문)", 30), _qty("상장주식수", "listed_shares", "상장주식수"), _MASTER_AS_OF,
), ("표준코드",), keep_latest=True)

# 선물 전종목 — futures_daily 와는 contract_code(단축코드)로 연결
FUTURES_MASTER = ApiSpec("file/futures_base_info", "futures_master", "선물 전종목 기본정보 (정보데이터시스템 파일)", (
    _tx("표준코드", "isin_code", "표준코드", 32), _tx("단축코드", "contract_code", "단축코드(종목코드)", 16),
    _tx("한글종목명", "contract_name", "한글 종목명", 200), _tx("한글종목약명", "short_name", "한글 종목약명", 100),
    _tx("영문종목명", "english_name", "영문 종목명", 200), _dt("상장일", "listing_date", "상장일"),
    _dt("최종거래일", "last_trade_date", "최종거래일"), _dt("최종결제일", "settlement_date", "최종결제일"),
    _tx("기초자산유형", "underlying_type", "기초자산유형", 50),
    FieldSpec("거래승수", "multiplier", "거래승수(권리 조정 시 소수)", Kind.FINE), _MASTER_AS_OF,
), ("표준코드",), keep_latest=True)

# 주식선물 전종목 — 열 구성이 선물 전종목 파일과 같아 기초자산유형('주권')으로 구분(master_files). stock_futures_daily 와 contract_code 로 연결
STOCK_FUTURES_MASTER = ApiSpec("file/stock_futures_base_info", "stock_futures_master", "주식선물 전종목 기본정보 (정보데이터시스템 파일)",
                               FUTURES_MASTER.fields, ("표준코드",), keep_latest=True)

# 배출권 전종목 — carbon_credit_daily 와는 item_code 로 연결
CARBON_MASTER = ApiSpec("file/carbon_base_info", "carbon_credit_master", "배출권 전종목 기본정보 (정보데이터시스템 파일)", (
    _tx("표준코드", "isin_code", "표준코드", 32), _tx("단축코드", "item_code", "단축코드(종목코드)", 16),
    _tx("한글종목명", "item_name", "한글 종목명", 200), _tx("한글종목약명", "short_name", "한글 종목약명", 100),
    _tx("영문종목명", "english_name", "영문 종목명", 200), _tx("영문종목약명", "english_short_name", "영문 종목약명", 100),
    _dt("상장일", "listing_date", "상장일"), _dt("상장폐지일", "delisting_date", "상장폐지일"), _MASTER_AS_OF,
), ("표준코드",), keep_latest=True)

# 금 현물 전종목 — gold_daily 와는 item_code 로 연결
GOLD_MASTER = ApiSpec("file/gold_base_info", "gold_master", "금 현물 전종목 기본정보 (정보데이터시스템 파일)", (
    _tx("표준코드", "isin_code", "표준코드", 32), _tx("단축코드", "item_code", "단축코드(종목코드)", 16),
    _tx("한글종목명", "item_name", "한글 종목명", 200), _tx("한글종목약명", "short_name", "한글 종목약명", 100),
    _tx("영문종목명", "english_name", "영문 종목명", 200), _dt("상장일", "listing_date", "상장일"),
    _tx("거래단위", "trading_unit", "거래단위", 20), _MASTER_AS_OF,
), ("표준코드",), keep_latest=True)

# 석유 전종목(유종·상표·출하지역별) — oil_daily 는 유종 집계라 종목코드 연결은 없음
OIL_MASTER = ApiSpec("file/oil_base_info", "oil_master", "석유 전종목 기본정보 (정보데이터시스템 파일)", (
    _tx("표준코드", "isin_code", "표준코드", 32), _tx("단축코드", "item_code", "단축코드(종목코드)", 16),
    _tx("한글종목명", "item_name", "한글 종목명", 200), _tx("한글종목약명", "short_name", "한글 종목약명", 100),
    _tx("영문종목명", "english_name", "영문 종목명", 200), _tx("유종", "oil_type", "유종(휘발유/경유/등유)", 20),
    _tx("상표", "brand", "상표(정유사)", 50), _tx("출하지역", "shipping_region", "출하지역", 50),
    _dt("상장일", "listing_date", "상장일"), _MASTER_AS_OF,
), ("표준코드",), keep_latest=True)

# 파생결합증권(ELS·DLS·ELB·DLB) 발행 내역 — 마스터가 아니라 발행 기록. 종목명이 고유해 종목명을 키로 두고,
# 새 파일을 가져오면 같은 종목은 최신 값으로 갱신(as_of_date = 파일 기준일)
DLS_ISSUE = ApiSpec("file/derivative_linked_issue", "els_dls_issue", "파생결합증권 발행 내역 (정보데이터시스템 파일)", (
    _tx("종목명", "issue_name", "종목명", 200), _dt("청약마감일", "subscription_end", "청약마감일"),
    _tx("증권유형", "product_type", "증권유형(원금보장형/수익한도제한형 등)", 50), _qty("위험지표", "risk_grade", "위험지표(등급)"),
    _qty("기초자산개수", "underlying_count", "기초자산 개수"), _tx("기초자산", "underlyings", "기초자산", 500),
    _dt("만기일", "maturity_date", "만기일"), _tx("발행만기", "tenor", "발행만기", 20), _tx("통화", "currency", "통화", 20),
    _tx("상장여부", "listed", "상장여부", 20), _rt("조건충족시수익률", "target_return", "조건 충족 시 수익률"),
    _rt("최대손실률", "max_loss", "최대 손실률"), _tx("발행사", "issuer", "발행사", 100), _tx("판매사", "distributor", "판매사", 200),
    _tx("비고", "note", "숫자·날짜가 아닌 원문(발행취소, 수익률 제한없음 등)", 200),
    _dt("BAS_DD", "as_of_date", "기준일자(파일 기준일, 마지막으로 확인한 날)"),
), ("종목명",), keep_latest=True)

FILE_MASTERS: tuple[ApiSpec, ...] = (ETF_MASTER, BOND_MASTER, STOCK_MASTER, FUTURES_MASTER, STOCK_FUTURES_MASTER,
                                     CARBON_MASTER, GOLD_MASTER,
                                     OIL_MASTER, DLS_ISSUE)

# ── 금융투자협회(채권정보센터 FreeSIS)에서 매일 내려받는 파일(.xls) ──────────────────────
# 행마다 고유한 키가 없어 (기준일, 파일 안 순번) 을 기본키로 두고, 파일에 있는 날짜는 통째로 지우고 다시 넣는다
# (같은 날 파일을 다시 가져와도 중복·잔여 행이 생기지 않음). 필드명은 파일 열 제목에서 공백·줄바꿈을 뺀 것.
_ROW_NO = _qty("ROW_NO", "row_no", "파일 안 순번(1부터)")

KOFIA_BOND_TRADE = ApiSpec("file/kofia_bond_trade", "kofia_bond_daily", "채권 일자별 거래현황 (금융투자협회 파일)", (
    _dt("BAS_DD", "trade_date", "거래일"), _ROW_NO,
    _tx("종류", "bond_type", "종류(국채/지방채/특수채/금융채/회사채 등)", 30), _tx("종목명", "bond_name", "종목명", 200),
    _tx("잔존기간", "remaining_term", "잔존기간(년/월/일)", 20), _tx("신용등급", "credit_rating", "신용등급", 20),
    _rt("평균수익률", "avg_yield", "평균 수익률"), _px("평균단가(원)", "avg_price", "평균단가(원)"),
    _rt("최고수익률", "high_yield", "최고 수익률"), _rt("최저수익률", "low_yield", "최저 수익률"),
    _tx("시장구분", "market", "시장구분(장내/장외)", 20), _amt("거래량", "volume", "거래량(파일 단위 그대로)"),
    _amt("거래대금", "trading_value", "거래대금(파일 단위 그대로)"), _qty("거래건수", "trade_count", "거래건수"),
), ("BAS_DD", "ROW_NO"))

KOFIA_REPO = ApiSpec("file/kofia_repo", "kofia_repo_daily", "기관간 RP 중개매매내역 (금융투자협회 파일)", (
    _dt("BAS_DD", "trade_date", "체결일"), _ROW_NO,
    _tx("매도자", "seller", "매도자(자금 차입 기관 유형)", 50), _tx("매수자", "buyer", "매수자(자금 운용 기관 유형)", 50),
    _dt("거래시작일", "start_date", "거래시작일"), _dt("거래종료일", "end_date", "거래종료일"),
    _rt("Repo이율(%)", "repo_rate", "Repo 이율"), _amt("매입가(억원)", "amount", "매입가(억원)"),
    _tx("매입종목", "collateral", "매입종목(담보 채권, 여러 개면 ' / ' 로 구분)", 2000),
), ("BAS_DD", "ROW_NO"))

# 채권 시가평가 기준수익률(평가사 평균: KIS·NICE·KAP) — 파일에 날짜가 없어 가져올 때 날짜를 지정한다.
# 한 행 = 종류·종류명·신용등급, 열 = 만기(3개월~50년). '-' 는 NULL. 금리는 % 단위 그대로.
_TENORS = (("3월", "3m"), ("6월", "6m"), ("9월", "9m"), ("1년", "1y"), ("1년6월", "18m"), ("2년", "2y"), ("2년6월", "30m"),
           ("3년", "3y"), ("4년", "4y"), ("5년", "5y"), ("7년", "7y"), ("10년", "10y"), ("15년", "15y"), ("20년", "20y"),
           ("30년", "30y"), ("50년", "50y"))
KOFIA_BOND_YIELD = ApiSpec("file/kofia_bond_yield", "kofia_yield_daily", "채권 시가평가 기준수익률 (금융투자협회 파일, 평가사 평균)", (
    _dt("BAS_DD", "trade_date", "기준일(가져올 때 지정)"), _ROW_NO,
    _tx("종류", "bond_type", "종류(국채/지방채/특수채/금융채/회사채 등)", 50), _tx("종류명", "bond_name", "종류명", 100),
    _tx("신용등급", "credit_rating", "신용등급·구분", 50), _tx("고시기관", "provider", "고시기관(평가사 평균)", 50),
    *(_rt(h, f"yield_{c}", f"만기 {h} 수익률") for h, c in _TENORS),
), ("BAS_DD", "ROW_NO"))

# 파일 안 날짜 열 → BAS_DD (없는 파일은 가져올 때 날짜를 지정)
FILE_DATE_COLUMN = {KOFIA_BOND_TRADE.api_id: "거래일", KOFIA_REPO.api_id: "체결일"}
FILE_DAILY: tuple[ApiSpec, ...] = (KOFIA_BOND_TRADE, KOFIA_REPO, KOFIA_BOND_YIELD)
FILE_SPECS: tuple[ApiSpec, ...] = (*FILE_MASTERS, *FILE_DAILY)
