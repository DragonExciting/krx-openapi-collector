"""
MySQL(krx_db) 저장소.

- 테이블: 이름은 specs.ApiSpec.table (예: stock_daily, 유가·코스닥 API 는 한 테이블을 market 으로 나눠 씀). 컬럼명은 FieldSpec.column
- 저장: 다건 INSERT … AS _new ON DUPLICATE KEY UPDATE (MySQL 8.0.19+ 행 별칭, 이전 버전·MariaDB 는 VALUES())
- 시각: loaded_at 은 DATETIME (TIMESTAMP 의 2038년 한계를 피함), 저장·갱신 때 자동으로 바뀜
- 스키마 동기화: 새 컬럼 추가, 손실 없는 타입 확장, 설명(COMMENT) 정리, 보조 인덱스 정리. 기본키 차이는 경고만
- 예전 이름 이전(migrate_legacy): sto_stk_bydd_trd·tdd_clsprc·bas_dd·updated_at 처럼 KRX 약어로 만든 테이블을
  데이터 그대로 새 이름으로 바꾼다
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable

import pymysql

from specs import ApiSpec

log = logging.getLogger("krx")

CHUNK_ROWS = 1000  # INSERT 문 하나에 넣는 행 수

DbError = pymysql.MySQLError  # 호출자가 잡는 DB 오류의 기준 클래스

# 서버 연결 불가·끊김 오류 코드 (재시도해도 같은 연결로는 안 됨)
_CONN_ERRORS = {2002, 2003, 2006, 2013, 2055, 1042, 1043, 1047, 1053, 1077, 1152, 1159, 1160, 1161}


@dataclass(slots=True)
class DbConfig:
    host: str = "localhost"
    port: int = 3306
    user: str = "root"
    password: str = ""
    database: str = "krx_db"

    def connect(self, use_db: bool = True, autocommit: bool = False) -> pymysql.connections.Connection:
        return pymysql.connect(host=self.host, port=int(self.port), user=self.user, password=self.password,
                               database=self.database if use_db else None, charset="utf8mb4",
                               autocommit=autocommit, connect_timeout=10, read_timeout=600, write_timeout=600)


def server_version(conn: pymysql.connections.Connection) -> str:
    return str(conn.get_server_info())


def _supports_row_alias(version: str) -> bool:
    """INSERT … AS _new 행 별칭은 MySQL 8.0.19 부터 (MariaDB 는 없음)."""
    if "mariadb" in version.lower():
        return False
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    return bool(m) and tuple(map(int, m.groups())) >= (8, 0, 19)


def is_connection_error(e: BaseException) -> bool:
    """서버 연결 불가/끊김 (재시도해도 같은 연결로는 안 되는 오류)."""
    if isinstance(e, pymysql.err.InterfaceError):
        return True
    if isinstance(e, pymysql.err.OperationalError):
        code = e.args[0] if e.args else None
        return code in _CONN_ERRORS
    return False


def ensure_database(cfg: DbConfig) -> str:
    """DB 가 없으면 만든다. 서버 버전 문자열 반환."""
    if not re.fullmatch(r"[A-Za-z0-9_]+", cfg.database):
        raise ValueError(f"DB 이름은 영문/숫자/_ 만 가능합니다: {cfg.database!r}")
    conn = cfg.connect(use_db=False, autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{cfg.database}` "
                        "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci")
        return server_version(conn)
    finally:
        conn.close()


# ── 테이블 정의 ──────────────────────────────────────────────────────
def _q(s: str) -> str:
    return s.replace("\\", "\\\\").replace("'", "''")


def _norm_type(t: str) -> str:
    """타입 비교용 표기 (소문자, 공백 없음). MySQL 8 은 bigint 표시 폭을 붙이지 않는다."""
    t = t.lower().replace(" ", "")
    t = re.sub(r"^bigint\(\d+\)", "bigint", t)
    return t


@dataclass(frozen=True, slots=True)
class _Column:
    name: str
    type: str
    not_null: bool
    comment: str
    extra: str = ""

    @property
    def sql(self) -> str:
        return (f"`{self.name}` {self.type} {'NOT NULL' if self.not_null else 'NULL'}"
                f"{' ' + self.extra if self.extra else ''} COMMENT '{_q(self.comment)}'")

    @property
    def my_type(self) -> str:
        return _norm_type(self.type)


_LOADED_AT = _Column("loaded_at", "DATETIME", True, "저장/갱신 시각",
                     "DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP")
_LEGACY_LOADED_AT = "updated_at"


def _columns(spec: ApiSpec) -> list[_Column]:
    # 기준일은 키가 아니어도(종목기본정보) 항상 채워 넣으므로 NOT NULL
    not_null = set(spec.key_columns) | {spec.date_column}
    return [_Column(f.column, f.sql_type, f.column in not_null, f.desc) for f in spec.fields] + [_LOADED_AT]


def _secondary_index(spec: ApiSpec) -> tuple[str, tuple[str, ...]]:
    """보조 인덱스 (이름, 컬럼). 기본키는 (기준일, 종목…) 순 → 일자 범위 조회/적재에 유리하고,
    종목별 시계열 조회는 (종목…, 기준일) 보조 인덱스가 맡는다. 종목기본정보는 기준일 인덱스."""
    rest = tuple(c for c in spec.key_columns if c != spec.date_column)
    if spec.date_column in spec.key_columns and rest:
        return f"ix_{rest[0]}", (*rest, spec.date_column)
    return f"ix_{spec.date_column}", (spec.date_column,)


def create_table_sql(spec: ApiSpec) -> str:
    name, cols = _secondary_index(spec)
    lines = [c.sql for c in _columns(spec)]
    lines.append(f"PRIMARY KEY ({', '.join(f'`{c}`' for c in spec.key_columns)})")
    lines.append(f"KEY `{name}` ({', '.join(f'`{c}`' for c in cols)})")
    return (f"CREATE TABLE IF NOT EXISTS `{spec.table}` (\n  " + ",\n  ".join(lines) +
            f"\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='{_q(spec.title)} ({spec.path})'")


def _is_widening(old: str, new: str) -> bool:
    """기존 데이터를 잃지 않는 타입 변경인지 (old/new 는 _norm_type 형식)."""
    if old == new:
        return True
    o = re.fullmatch(r"varchar\((\d+)\)", old)
    if o and new in ("text", "mediumtext"):
        return True
    n = re.fullmatch(r"varchar\((\d+)\)", new)
    if o and n:
        return int(n[1]) >= int(o[1])
    o = re.fullmatch(r"decimal\((\d+),(\d+)\)", old)
    n = re.fullmatch(r"decimal\((\d+),(\d+)\)", new)
    if o and n:
        return int(n[2]) >= int(o[2]) and int(n[1]) - int(n[2]) >= int(o[1]) - int(o[2])
    return False


# ── 저장 SQL ─────────────────────────────────────────────────────────
@dataclass(frozen=True, slots=True)
class _UpsertSql:
    head: str  # INSERT INTO `t` (`a`, `b`) VALUES
    row: str   # (%s,%s)
    tail: str  # AS _new ON DUPLICATE KEY UPDATE ...

    def statement(self, n: int) -> str:
        return self.head + ",".join([self.row] * n) + self.tail


def build_upsert(spec: ApiSpec, alias: bool = True) -> _UpsertSql:
    cols = spec.columns
    new = (lambda c: f"_new.`{c}`") if alias else (lambda c: f"VALUES(`{c}`)")
    cur = lambda c: f"`{spec.table}`.`{c}`"  # noqa: E731
    keys = set(spec.key_columns)
    upd = [c for c in cols if c not in keys]
    if spec.keep_latest:
        # 종목당 1행: 더 최근(또는 같은) 기준일 데이터일 때만 덮어쓴다. MySQL 은 SET 을 왼쪽부터 적용하므로
        # 기준일은 비교에 쓰인 뒤 마지막에 갱신한다. loaded_at 은 행 값이 바뀔 때만 ON UPDATE 로 갱신된다.
        d = spec.date_column
        sets = [f"`{c}` = IF({new(d)} >= {cur(d)}, {new(c)}, {cur(c)})" for c in upd if c != d]
        sets.append(f"`{d}` = GREATEST({cur(d)}, {new(d)})")
    else:
        sets = [f"`{c}` = {new(c)}" for c in upd] or [f"`{cols[0]}` = `{cols[0]}`"]
    return _UpsertSql(
        head=f"INSERT INTO `{spec.table}` ({', '.join(f'`{c}`' for c in cols)}) VALUES ",
        row="(" + ",".join(["%s"] * len(cols)) + ")",
        tail=(" AS _new" if alias else "") + " ON DUPLICATE KEY UPDATE " + ", ".join(sets),
    )


def _scope_sql(spec: ApiSpec) -> tuple[str, tuple]:
    """한 테이블을 여러 API 가 쓸 때(유가·코스닥 → stock_daily) 이 API 의 행만 고르는 조건."""
    if not spec.scope:
        return "", ()
    return f" AND `{spec.scope[0]}` LIKE %s", (spec.scope[1],)


class Repository:
    def __init__(self, cfg: DbConfig):
        self.cfg = cfg
        self.conn: pymysql.connections.Connection | None = None
        self._sql: dict[str, _UpsertSql] = {}
        self._alias = True

    # ── 연결 ──
    def open(self) -> "Repository":
        self.conn = self.cfg.connect()
        self._alias = _supports_row_alias(server_version(self.conn))
        return self

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except DbError:
                pass
            self.conn = None

    def ping(self):
        """연결이 끊겼으면 다시 연결한다 (트랜잭션 밖에서 호출)."""
        if self.conn is None:
            self.open()
            return
        self.conn.ping(reconnect=True)

    def commit(self):
        self.conn.commit()

    def rollback(self):
        try:
            self.conn.rollback()
        except DbError:
            pass

    # ── 스키마 ──
    @staticmethod
    def _tables(cur) -> set[str]:
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE() "
                    "AND table_type = 'BASE TABLE'")
        return {r[0].lower() for r in cur.fetchall()}

    @staticmethod
    def _column_info(cur, table: str) -> dict[str, tuple[str, bool, str]]:
        """컬럼명 → (타입, NOT NULL 여부, 설명)."""
        cur.execute("SELECT column_name, column_type, is_nullable, column_comment FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() AND table_name = %s", (table,))
        return {n.lower(): (_norm_type(t), nullable == "NO", comment) for n, t, nullable, comment in cur.fetchall()}

    def migrate_legacy(self, specs: Iterable[ApiSpec]):
        """예전 이름(KRX 약어)으로 만든 테이블·컬럼을 새 이름으로 바꾼다 (데이터 유지). 인덱스 이름은 ensure_schema 가 맞춘다."""
        with self.conn.cursor() as cur:
            tables = self._tables(cur)
            for spec in specs:
                old = spec.legacy_table
                if old in tables and spec.table not in tables:
                    cur.execute(f"RENAME TABLE `{old}` TO `{spec.table}`")
                    tables = (tables - {old}) | {spec.table}
                    log.info("테이블 이름 변경: %s → %s", old, spec.table)
                elif old in tables:
                    log.warning("예전 테이블 %s 와 새 테이블 %s 가 둘 다 있어 예전 테이블은 그대로 둡니다.", old, spec.table)
                if spec.table in tables:
                    pairs = [(f.legacy_column, f.column) for f in spec.fields] + [(_LEGACY_LOADED_AT, _LOADED_AT.name)]
                    info = self._column_info(cur, spec.table)
                    renames = [(o, n) for o, n in pairs if o != n and o in info and n not in info]
                    if renames:
                        cur.execute(f"ALTER TABLE `{spec.table}` "
                                    + ", ".join(f"RENAME COLUMN `{o}` TO `{n}`" for o, n in renames))
                        log.info("[%s] 컬럼 이름 변경 %d개: %s", spec.table, len(renames),
                                 ", ".join(f"{o}→{n}" for o, n in renames))
        self.conn.commit()

    def ensure_schema(self, specs: Iterable[ApiSpec]):
        done: set[str] = set()
        with self.conn.cursor() as cur:
            for spec in specs:
                if spec.table in done:   # 한 테이블을 여러 API 가 쓰면 한 번만
                    continue
                done.add(spec.table)
                cur.execute(create_table_sql(spec))
                self._sync_table(cur, spec)
        self.conn.commit()

    def _sync_table(self, cur, spec: ApiSpec):
        """이미 있던 테이블을 현재 명세에 맞춘다 (새 컬럼 추가, 손실 없는 타입 변경, 설명·보조 인덱스 정리).
        기본키 차이는 경고만."""
        t = spec.table
        existing = self._column_info(cur, t)
        empty = None
        for c in _columns(spec):
            if c.name not in existing:
                cur.execute(f"ALTER TABLE `{t}` ADD COLUMN {c.sql}")
                log.info("[%s] 새 컬럼 추가: %s %s", t, c.name, c.type)
                continue
            old_type, old_nn, _ = existing[c.name]
            if (old_type, old_nn) == (c.my_type, c.not_null):
                continue
            if c.name == _LOADED_AT.name:
                continue
            if empty is None:
                cur.execute(f"SELECT NOT EXISTS (SELECT 1 FROM `{t}`)")
                empty = bool(cur.fetchone()[0])
            if not (empty or _is_widening(old_type, c.my_type)):
                log.warning("[%s] 컬럼 %s 타입이 명세와 다릅니다 (DB %s, 명세 %s). 데이터 손실 우려로 자동 변경하지 않습니다.",
                            t, c.name, old_type, c.type)
                continue
            try:
                cur.execute(f"ALTER TABLE `{t}` MODIFY COLUMN {c.sql}")
                log.info("[%s] 컬럼 변경: %s %s → %s", t, c.name, old_type, c.type)
            except DbError as e:
                log.warning("[%s] 컬럼 %s 변경 실패 (%s → %s): %s", t, c.name, old_type, c.type, e)
        self._sync_comments(cur, spec)
        self._sync_index(cur, spec)
        cur.execute("SELECT column_name FROM information_schema.statistics WHERE table_schema = DATABASE() "
                    "AND table_name = %s AND index_name = 'PRIMARY' ORDER BY seq_in_index", (t,))
        pk = tuple(r[0].lower() for r in cur.fetchall())
        if pk != spec.key_columns:
            log.warning("[%s] 기본키가 명세와 다릅니다 (DB %s, 명세 %s). 중복 판정이 달라질 수 있습니다.",
                        t, pk, spec.key_columns)

    def _sync_comments(self, cur, spec: ApiSpec):
        """테이블·컬럼 설명(COMMENT)을 명세에 맞춘다 (메타데이터만 바뀌어 즉시 끝난다)."""
        t = spec.table
        title = f"{spec.title} ({spec.path})"
        cur.execute("SELECT table_comment FROM information_schema.tables WHERE table_schema = DATABASE() "
                    "AND table_name = %s", (t,))
        row = cur.fetchone()
        if row is not None and row[0] != title:
            cur.execute(f"ALTER TABLE `{t}` COMMENT = '{_q(title)}'")
        info = self._column_info(cur, t)
        stale = [c for c in _columns(spec) if c.name in info and info[c.name][2] != c.comment]
        if stale:
            parts = ", ".join(f"MODIFY COLUMN {c.sql}" for c in stale)
            try:
                cur.execute(f"ALTER TABLE `{t}` {parts}, ALGORITHM=INSTANT")
            except DbError:
                cur.execute(f"ALTER TABLE `{t}` {parts}")

    @staticmethod
    def _sync_index(cur, spec: ApiSpec):
        """보조 인덱스: 같은 컬럼 구성의 인덱스가 다른 이름이면 이름만 바꾸고, 없으면 만든다."""
        name, cols = _secondary_index(spec)
        cur.execute("SELECT index_name, GROUP_CONCAT(column_name ORDER BY seq_in_index) FROM information_schema.statistics "
                    "WHERE table_schema = DATABASE() AND table_name = %s AND index_name <> 'PRIMARY' GROUP BY index_name",
                    (spec.table,))
        existing = {n: tuple(x.lower() for x in c.split(",")) for n, c in cur.fetchall()}
        if name in existing:
            return
        same = [n for n, c in existing.items() if c == cols]
        if same:
            cur.execute(f"ALTER TABLE `{spec.table}` RENAME INDEX `{same[0]}` TO `{name}`")
            log.info("[%s] 인덱스 이름 변경: %s → %s", spec.table, same[0], name)
        else:
            cur.execute(f"ALTER TABLE `{spec.table}` ADD INDEX `{name}` ({', '.join(f'`{c}`' for c in cols)})")
            log.info("[%s] 보조 인덱스 추가: %s %s", spec.table, name, cols)

    # ── 저장 (commit 은 호출자가 묶어서) ──
    def save(self, spec: ApiSpec, rows: list[tuple]):
        if not rows:
            return
        sql = self._sql.get(spec.api_id)
        if sql is None:
            sql = self._sql[spec.api_id] = build_upsert(spec, self._alias)
        with self.conn.cursor() as cur:
            for i in range(0, len(rows), CHUNK_ROWS):
                chunk = rows[i:i + CHUNK_ROWS]
                cur.execute(sql.statement(len(chunk)), [v for r in chunk for v in r])

    def delete_dates(self, spec: ApiSpec, dates: Iterable[date]):
        """기준일 단위로 지움(파일 가져오기에서 같은 날을 통째로 바꿀 때)."""
        ds = sorted(set(dates))
        if not ds:
            return
        with self.conn.cursor() as cur:
            cur.execute(f"DELETE FROM `{spec.table}` WHERE `{spec.date_column}` IN ({', '.join(['%s'] * len(ds))})", ds)

    # ── 조회 ──
    def done_dates(self, specs: Iterable[ApiSpec], start: date, end: date) -> dict[str, set[date]]:
        """이미 받은 날짜 (api_id → 날짜). 일별 테이블은 데이터가 있는 기준일.
        종목기본정보는 종목당 최신 1행만 남기므로, 마지막으로 받은 기준일까지는 받은 것으로 본다."""
        out: dict[str, set[date]] = {}
        with self.conn.cursor() as cur:
            existing = self._tables(cur)
            for spec in specs:
                out[spec.api_id] = found = set()
                if spec.table not in existing:
                    continue
                d = spec.date_column
                where, args = _scope_sql(spec)
                if spec.keep_latest:
                    cur.execute(f"SELECT MAX(`{d}`) FROM `{spec.table}` WHERE 1=1{where}", args)
                    last = cur.fetchone()[0]
                    if last is not None and last >= start:
                        found.update(start + timedelta(i) for i in range((min(last, end) - start).days + 1))
                else:  # 기본키 앞부분(기준일)으로 날짜만 읽는다
                    cur.execute(f"SELECT `{d}` FROM `{spec.table}` WHERE `{d}` BETWEEN %s AND %s{where} GROUP BY `{d}`",
                                (start, end, *args))
                    found.update(r[0] for r in cur.fetchall())
        self.conn.commit()  # REPEATABLE READ 스냅샷을 닫아 둔다(이후 읽기가 최신 데이터를 보도록)
        return out

    def table_stats(self, specs: Iterable[ApiSpec]) -> list[tuple[ApiSpec, int, date | None, date | None, int]]:
        """(spec, 행 수, 최소 기준일, 최대 기준일, 기준일 수). 테이블이 없으면 행 수 -1."""
        result = []
        with self.conn.cursor() as cur:
            existing = self._tables(cur)
            for spec in specs:
                if spec.table not in existing:
                    result.append((spec, -1, None, None, 0))
                    continue
                d = spec.date_column
                where, args = _scope_sql(spec)
                cur.execute(f"SELECT COUNT(*), MIN(`{d}`), MAX(`{d}`), COUNT(DISTINCT `{d}`) FROM `{spec.table}` WHERE 1=1{where}",
                            args)
                n, lo, hi, days = cur.fetchone()
                result.append((spec, n, lo, hi, days))
        self.conn.commit()
        return result
