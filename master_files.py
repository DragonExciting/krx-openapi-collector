"""
직접 내려받은 파일 → 테이블.
 · KRX 정보데이터시스템 전종목 기본정보 (xlsx/csv) → etf_master, bond_master, stock_master, futures_master,
   stock_futures_master, carbon_credit_master, gold_master, oil_master (종목당 최신 1행), 파생결합증권 발행 → els_dls_issue
 · 금융투자협회 '일자별 거래현황'(채권), '기관간RP중개매매내역', '채권시가평가기준수익률' (xls)
   → kofia_bond_daily, kofia_repo_daily, kofia_yield_daily (시가평가 파일은 날짜가 없어 가져올 때 지정)
   (파일에 있는 날짜는 지우고 다시 넣음 → 같은 날 파일을 다시 가져와도 안전)

기본정보 파일 설명:

KRX Open API 에는 ETF·채권 전종목 기본정보(운용사·총보수·과세유형, 발행기관·표면금리·상환일 등)가 없어,
정보데이터시스템 'ETF 전종목 기본정보' / '채권 전종목 기본정보' 화면에서 내려받은 파일
(data_XXXX_YYYYMMDD.xlsx 또는 .csv)을 가져온다.
- 어떤 파일인지는 열 제목으로 판별한다 (specs.FILE_MASTERS 중 필요한 열이 모두 있는 것). 열 순서는 상관없다.
- 기준일(as_of_date)은 파일명의 YYYYMMDD, 없으면 파일 수정일. 더 오래된 파일을 나중에 가져와도 최신 값을 덮지 않는다.
- 값 변환·자릿수 검사는 다른 테이블과 같은 specs 변환기를 쓴다 (비율·금리는 % 단위 그대로).
"""
from __future__ import annotations

import csv
import logging
import re
import warnings
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from db import DbConfig, Repository, ensure_database
from specs import FILE_DATE_COLUMN, FILE_DAILY, FILE_SPECS, FUTURES_MASTER, STOCK_FUTURES_MASTER, ApiSpec

log = logging.getLogger("krx")


@dataclass(frozen=True, slots=True)
class ImportResult:
    spec: ApiSpec
    path: Path
    as_of: date                 # 기본정보: 파일 기준일 / 일별 파일: 마지막 날짜
    rows: int
    duplicates: int
    first: date | None = None   # 일별 파일의 첫 날짜
    days: int = 1


def _norm(h) -> str:
    """열 제목 비교용: 공백·줄바꿈 제거 ('평균\n수익률' → '평균수익률')."""
    return "" if h is None else re.sub(r"\s+", "", str(h))


# 파일에 없는 열(직접 채움): 판별에 쓰지 않는다
_DERIVED = {"BAS_DD", "ROW_NO", "비고"}
# 날짜·숫자 열에 들어온 글자(예: 청약마감일 '발행취소', 수익률 '제한없음')는 비고로 옮김
_NOTE_COLUMNS = {"file/derivative_linked_issue": (("청약마감일", "date"), ("조건충족시수익률", "num"), ("최대손실률", "num"))}


def _move_notes(spec: ApiSpec, records: list[dict]):
    cols = _NOTE_COLUMNS.get(spec.path)
    if not cols:
        return
    for r in records:
        notes = []
        for col, kind in cols:
            v = r.get(col)
            if v is None or isinstance(v, (int, float, date)):
                continue
            t = str(v).strip().replace(",", "").removesuffix("%")
            ok = bool(re.fullmatch(r"\d{4}[./-]?\d{2}[./-]?\d{2}", t)) if kind == "date" else bool(re.fullmatch(r"-?\d+(\.\d+)?", t))
            if t and t not in ("-",) and not ok:
                notes.append(f"{col}: {str(v).strip()}")
                r[col] = None
        r["비고"] = "; ".join(notes) or None


def _headers(spec: ApiSpec) -> tuple[str, ...]:
    out = [f.name for f in spec.fields if f.name not in _DERIVED]
    if spec.api_id in FILE_DATE_COLUMN:
        out.append(FILE_DATE_COLUMN[spec.api_id])
    return tuple(out)


def file_date(path: Path) -> date:
    """파일명의 YYYYMMDD (예: data_3924_20261025.xlsx), 없으면 파일 수정일."""
    for m in re.finditer(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)", path.stem):
        try:
            return date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            continue
    return datetime.fromtimestamp(path.stat().st_mtime).date()


def _read_rows(path: Path) -> list[list]:
    if path.suffix.lower() == ".csv":
        for enc in ("utf-8-sig", "cp949"):  # 정보데이터시스템 CSV 는 보통 EUC-KR
            try:
                with path.open(encoding=enc, newline="") as f:
                    return list(csv.reader(f))
            except UnicodeDecodeError:
                continue
        raise ValueError("CSV 인코딩을 알 수 없습니다 (UTF-8/EUC-KR 아님)")
    if path.suffix.lower() == ".xls":
        return _read_xls(path)
    import openpyxl  # 엑셀을 가져올 때만 필요

    with warnings.catch_warnings():  # KRX 파일에는 기본 스타일이 없어 경고가 난다
        warnings.simplefilter("ignore")
        # read_only 모드는 KRX 파일의 잘못된 시트 범위 정보 때문에 첫 행만 읽으므로 쓰지 않는다
        wb = openpyxl.load_workbook(path, data_only=True)
    try:
        return [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    finally:
        wb.close()


def _read_xls(path: Path) -> list[list]:
    """옛 엑셀(.xls, 금융투자협회 파일) - xlrd 로 첫 시트. 날짜 셀은 date 로 바꾼다."""
    import xlrd

    wb = xlrd.open_workbook(str(path))
    try:
        sh = wb.sheet_by_index(0)
        out = []
        for r in range(sh.nrows):
            row = []
            for c in range(sh.ncols):
                cell = sh.cell(r, c)
                if cell.ctype == xlrd.XL_CELL_DATE:
                    row.append(xlrd.xldate.xldate_as_datetime(cell.value, wb.datemode).date())
                else:
                    row.append(cell.value)
            out.append(row)
        return out
    finally:
        wb.release_resources()


def read_master(path: str | Path) -> tuple[ApiSpec, list[dict], date]:
    """파일 → (어떤 마스터인지, 행 dict 목록, 기준일). 알 수 없는 파일이면 ValueError."""
    path = Path(path)
    rows = _read_rows(path)
    if not rows:
        raise ValueError("빈 파일입니다")
    header = [_norm(h) for h in rows[0]]
    fits = [s for s in FILE_SPECS if all(h in header for h in _headers(s))]
    spec = max(fits, key=lambda s: len(_headers(s))) if fits else None   # 여러 개면 열이 가장 많은(구체적인) 정의
    if spec is None:
        need = " / ".join(f"{s.title.split(' (')[0]}: {', '.join(h for h in _headers(s) if h not in header)}"
                          for s in FILE_SPECS)
        raise ValueError(f"알 수 있는 파일이 아닙니다(정보데이터시스템 기본정보·파생결합증권 발행, 금투협 파일). 없는 열 — {need}")
    records = [dict(zip(header, r)) for r in rows[1:] if any(v not in (None, "") for v in r)]
    if spec in (FUTURES_MASTER, STOCK_FUTURES_MASTER):
        # 선물·주식선물 파일은 열이 같다 → 기초자산유형이 '주권'인 행이 절반 넘으면 주식선물
        eq = sum(1 for r in records if str(r.get("기초자산유형") or "").startswith("주권"))
        spec = STOCK_FUTURES_MASTER if eq * 2 > len(records) else FUTURES_MASTER
    _move_notes(spec, records)
    return spec, records, file_date(path)


def needs_date(path: str | Path) -> bool:
    """파일 안에 날짜가 없어 가져올 때 날짜를 지정해야 하는 파일인지(채권 시가평가 기준수익률)."""
    spec, _, _ = read_master(path)
    return spec in FILE_DAILY and spec.api_id not in FILE_DATE_COLUMN


def import_file(path: str | Path, cfg: DbConfig, as_of: date | None = None) -> ImportResult:
    """파일 종류를 열 제목으로 판별해 가져온다. as_of = 날짜 열이 없는 파일의 기준일."""
    spec, records, file_as_of = read_master(path)
    if spec in FILE_DAILY:
        return _import_daily(spec, records, Path(path), cfg, as_of)
    as_of = file_as_of
    return _import_master(spec, records, as_of, Path(path), cfg)


def import_master(path: str | Path, cfg: DbConfig) -> ImportResult:
    """(예전 이름) import_file 과 같음."""
    return import_file(path, cfg)


def _clean_text(v):
    """여러 줄 → ' / ', 앞의 각주 표시(**) 제거."""
    if not isinstance(v, str):
        return v
    return v.replace("\r\n", " / ").replace("\n", " / ").strip().lstrip("*").strip()


def _import_daily(spec: ApiSpec, records: list[dict], path: Path, cfg: DbConfig, as_of: date | None) -> ImportResult:
    """일별 파일: 날짜별로 나눠 순번을 붙이고, 그 날짜의 기존 행을 지운 뒤 넣는다."""
    date_col = FILE_DATE_COLUMN.get(spec.api_id)
    if date_col is None and as_of is None:
        raise ValueError(f"{spec.title.split(' (')[0]} 파일에는 날짜가 없어 기준일을 지정해야 합니다")
    conv_date = dict(spec._plan)["BAS_DD"]
    by_day: dict[date, list[dict]] = {}
    for r in records:
        if date_col is None:
            d = as_of
        else:
            d = r.get(date_col)
            d = d if isinstance(d, date) else conv_date(d)
        if d is None:
            continue
        rec = {k: _clean_text(v) for k, v in r.items()}
        rec["BAS_DD"] = d
        by_day.setdefault(d, []).append(rec)
    if not by_day:
        raise ValueError(f"'{date_col}' 값이 있는 행이 없습니다")
    rows: list[tuple] = []
    for d, recs in sorted(by_day.items()):
        for k, rec in enumerate(recs, 1):
            rec["ROW_NO"] = k
        rows.extend(spec.convert(recs, d).rows)
    ensure_database(cfg)
    repo = Repository(cfg).open()
    try:
        repo.ensure_schema([spec])
        repo.delete_dates(spec, by_day)
        repo.save(spec, rows)
        repo.commit()
    except Exception:
        repo.rollback()
        raise
    finally:
        repo.close()
    days = sorted(by_day)
    return ImportResult(spec, path, days[-1], len(rows), 0, days[0], len(days))


def _import_master(spec: ApiSpec, records: list[dict], as_of: date, path: Path, cfg: DbConfig) -> ImportResult:
    conv = spec.convert(records, as_of)
    if conv.duplicates:
        log.warning("[%s] 같은 표준코드가 %d번 반복되어 마지막 행만 남습니다.", spec.table, conv.duplicates)
    ensure_database(cfg)
    repo = Repository(cfg).open()
    try:
        repo.ensure_schema([spec])
        repo.save(spec, conv.rows)
        repo.commit()
    except Exception:
        repo.rollback()
        raise
    finally:
        repo.close()
    return ImportResult(spec, path, as_of, len(conv.rows), conv.duplicates)
