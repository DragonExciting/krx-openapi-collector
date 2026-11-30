from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable

import psycopg

from specs import ApiSpec

log = logging.getLogger("krx")

CHUNK_ROWS = 1000  # INSERT 문 하나에 넣는 행 수 (파라미터 수 65535 제한 안에서)
_MAX_PARAMS = 65535

DbError = psycopg.Error  # 호출자가 잡는 DB 오류의 기준 클래스


@dataclass(slots=True)
class DbConfig:
    host: str = "localhost"
    port: int = 5432
    user: str = "postgres"
    password: str = ""
    database: str = "krx_db"

    def connect(self, use_db: bool = True, autocommit: bool = False) -> psycopg.Connection:
        return psycopg.connect(host=self.host, port=int(self.port), user=self.user, password=self.password,
                               dbname=self.database if use_db else "postgres", autocommit=autocommit,
                               connect_timeout=10, application_name="krx_collector",
                               keepalives=1, keepalives_idle=60)


def server_version(conn: psycopg.Connection) -> str:
    v = conn.info.server_version  # 예: 180001 → 18.1
    return f"{v // 10000}.{v % 10000}" if v >= 100000 else str(v)


def is_connection_error(e: BaseException) -> bool:
    """서버 연결 불가/끊김 (재시도해도 같은 연결로는 안 되는 오류)."""
    if isinstance(e, psycopg.InterfaceError):
        return True
    if isinstance(e, psycopg.OperationalError):
        state = getattr(getattr(e, "diag", None), "sqlstate", None)
        return state is None or state.startswith("08") or state in ("57P01", "57P02", "57P03")
    return False


def ensure_database(cfg: DbConfig) -> str:
    """DB 가 없으면 만든다. 서버 버전 문자열 반환."""
    if not re.fullmatch(r"[A-Za-z0-9_]+", cfg.database):
        raise ValueError(f"DB 이름은 영문/숫자/_ 만 가능합니다: {cfg.database!r}")
    conn = cfg.connect(use_db=False, autocommit=True)  # CREATE DATABASE 는 트랜잭션 밖에서
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (cfg.database,))
            if cur.fetchone() is None:
                cur.execute(f"CREATE DATABASE \"{cfg.database}\" ENCODING 'UTF8' TEMPLATE template0")
                log.info("DB 생성: %s", cfg.database)
        return server_version(conn)
    finally:
        conn.close()


# ── 테이블 정의 ──────────────────────────────────────────────────────
def _q(s: str) -> str:
    return s.replace("'", "''")


def _norm_type(t: str) -> str:
    """명세 타입 → 비교용 PostgreSQL 표기 (소문자)."""
    t = t.lower().replace(" ", "")
    t = re.sub(r"^decimal", "numeric", t)
    return {"datetime": "timestamp"}.get(t, t)


@dataclass(frozen=True, slots=True)
class _Column:
    name: str
    type: str
    not_null: bool
    comment: str
    default: str = ""

    @property
    def sql(self) -> str:
        return (f"\"{self.name}\" {self.type} {'NOT NULL' if self.not_null else 'NULL'}"
                f"{' DEFAULT ' + self.default if self.default else ''}")

    @property
    def pg_type(self) -> str:
        return _norm_type(self.type)


# PostgreSQL 에는 ON UPDATE CURRENT_TIMESTAMP 가 없어 upsert 의 DO UPDATE 에서 직접 갱신한다.
_LOADED_AT = _Column("loaded_at", "TIMESTAMP(0)", True, "저장/갱신 시각", "CURRENT_TIMESTAMP")
_LEGACY_LOADED_AT = "updated_at"


def _columns(spec: ApiSpec) -> list[_Column]:
    # 기준일은 키가 아니어도(종목기본정보) 항상 채워 넣으므로 NOT NULL
    not_null = set(spec.key_columns) | {spec.date_column}
    return [_Column(f.column, f.sql_type, f.column in not_null, f.desc) for f in spec.fields] + [_LOADED_AT]


def _secondary_index(spec: ApiSpec) -> tuple[str, tuple[str, ...]]:
    """보조 인덱스 (이름, 컬럼). 기본키는 (기준일, 종목…) 순 → 일자 범위 조회/적재에 유리하고,
    종목별 시계열 조회는 (종목…, 기준일) 보조 인덱스가 맡는다. 종목기본정보는 기준일 인덱스.
    PostgreSQL 인덱스 이름은 스키마 안에서 유일해야 하므로 테이블명을 붙인다."""
    rest = tuple(c for c in spec.key_columns if c != spec.date_column)
    if spec.date_column in spec.key_columns and rest:
        return f"ix_{spec.table}_{rest[0]}"[:63], (*rest, spec.date_column)
    return f"ix_{spec.table}_{spec.date_column}"[:63], (spec.date_column,)


def _pk_name(spec: ApiSpec) -> str:
    return f"pk_{spec.table}"[:63]


def create_table_sql(spec: ApiSpec) -> str:
    lines = [c.sql for c in _columns(spec)]
    lines.append(f"CONSTRAINT \"{_pk_name(spec)}\" PRIMARY KEY ({', '.join(f'\"{c}\"' for c in spec.key_columns)})")
    return f"CREATE TABLE IF NOT EXISTS \"{spec.table}\" (\n  " + ",\n  ".join(lines) + "\n)"


def _is_widening(old: str, new: str) -> bool:
    """기존 데이터를 잃지 않는 타입 변경인지 (old/new 는 _norm_type 형식)."""
    if old == new or (old.startswith("timestamp") and new.startswith("timestamp")):
        return True
    o = re.fullmatch(r"varchar\((\d+)\)", old)
    n = re.fullmatch(r"varchar\((\d+)\)", new)
    if o and n:
        return int(n[1]) >= int(o[1])
    o = re.fullmatch(r"numeric\((\d+),(\d+)\)", old)
    n = re.fullmatch(r"numeric\((\d+),(\d+)\)", new)
    if o and n:
        return int(n[2]) >= int(o[2]) and int(n[1]) - int(n[2]) >= int(o[1]) - int(o[2])
    return False


# ── 저장 SQL ─────────────────────────────────────────────────────────
@dataclass(frozen=True, slots=True)
class _UpsertSql:
    head: str  # INSERT INTO "t" ("a", "b") VALUES
    row: str   # (%s,%s)
    tail: str  # ON CONFLICT (...) DO UPDATE SET ...

    def statement(self, n: int) -> str:
        return self.head + ",".join([self.row] * n) + self.tail


def build_upsert(spec: ApiSpec) -> _UpsertSql:
    cols = spec.columns
    new = lambda c: f"EXCLUDED.\"{c}\""  # noqa: E731
    cur = lambda c: f"\"{spec.table}\".\"{c}\""  # noqa: E731
    keys = set(spec.key_columns)
    upd = [c for c in cols if c not in keys]
    if spec.keep_latest:
        # 종목당 1행: 더 최근(또는 같은) 기준일 데이터일 때만 덮어쓴다.
        # PostgreSQL 의 SET 식은 모두 갱신 전 값을 보므로 순서는 상관없다.
        d = spec.date_column
        newer = f"{new(d)} >= {cur(d)}"
        sets = [f"\"{c}\" = CASE WHEN {newer} THEN {new(c)} ELSE {cur(c)} END" for c in upd if c != d]
        sets.append(f"\"{d}\" = GREATEST({cur(d)}, {new(d)})")
        sets.append(f"\"{_LOADED_AT.name}\" = CASE WHEN {newer} THEN CURRENT_TIMESTAMP ELSE {cur(_LOADED_AT.name)} END")
    else:
        sets = [f"\"{c}\" = {new(c)}" for c in upd] + [f"\"{_LOADED_AT.name}\" = CURRENT_TIMESTAMP"]
    return _UpsertSql(
        head=f"INSERT INTO \"{spec.table}\" ({', '.join(f'\"{c}\"' for c in cols)}) VALUES ",
        row="(" + ",".join(["%s"] * len(cols)) + ")",
        tail=(f" ON CONFLICT ({', '.join(f'\"{c}\"' for c in spec.key_columns)}) DO UPDATE SET "
              + ", ".join(sets)),
    )


def _dedupe(spec: ApiSpec, rows: list[tuple]) -> list[tuple]:
    """한 INSERT 안에 같은 기본키가 두 번 있으면 PostgreSQL ON CONFLICT 가 실패하므로 미리 하나만 남긴다.
    MySQL ON DUPLICATE KEY 와 같은 결과: 마지막 행 (keep_latest 는 기준일이 가장 늦은 것 중 마지막)."""
    key_of = spec._key_of
    out: dict = {}
    if spec.keep_latest:
        pos = spec._bas_pos
        for r in rows:
            k = key_of(r)
            old = out.get(k)
            if old is None or r[pos] >= old[pos]:
                out[k] = r
    else:
        for r in rows:
            out[key_of(r)] = r
    return list(out.values()) if len(out) != len(rows) else rows


def _scope_sql(spec: ApiSpec) -> tuple[str, tuple]:
    """한 테이블을 여러 API 가 쓸 때(유가·코스닥 → stock_daily) 이 API 의 행만 고르는 조건."""
    if not spec.scope:
        return "", ()
    return f" AND \"{spec.scope[0]}\" LIKE %s", (spec.scope[1],)


_COLUMN_INFO_SQL = """
SELECT a.attname,
       format_type(a.atttypid, a.atttypmod),
       a.attnotnull,
       coalesce(col_description(a.attrelid, a.attnum), '')
FROM pg_attribute a
WHERE a.attrelid = to_regclass(quote_ident(%s)) AND a.attnum > 0 AND NOT a.attisdropped
"""


def _pg_type(formatted: str) -> str:
    """format_type() 결과 → _norm_type 형식."""
    t = formatted.lower()
    t = t.replace("character varying", "varchar").replace("timestamp without time zone", "timestamp")
    t = re.sub(r"^timestamp\((\d+)\) without time zone$", r"timestamp(\1)", t)
    return t.replace(" ", "")


class Repository:
    def __init__(self, cfg: DbConfig):
        self.cfg = cfg
        self.conn: psycopg.Connection | None = None
        self._sql: dict[str, _UpsertSql] = {}

    # ── 연결 ──
    def open(self) -> "Repository":
        self.conn = self.cfg.connect()
        return self

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except psycopg.Error:
                pass
            self.conn = None

    def ping(self):
        """연결이 끊겼으면 다시 연결한다 (트랜잭션 밖에서 호출)."""
        if self.conn is not None and not self.conn.closed and not self.conn.broken:
            try:
                self.conn.execute("SELECT 1")
                return
            except psycopg.OperationalError:
                self.close()
        self.close()
        self.conn = self.cfg.connect()

    def commit(self):
        self.conn.commit()

    def rollback(self):
        try:
            self.conn.rollback()
        except psycopg.Error:
            pass

    # ── 스키마 ──
    @staticmethod
    def _tables(cur) -> set[str]:
        cur.execute("SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'")
        return {r[0].lower() for r in cur.fetchall()}

    @staticmethod
    def _column_info(cur, table: str) -> dict[str, tuple[str, bool, str]]:
        """컬럼명 → (타입, NOT NULL 여부, 설명)."""
        cur.execute(_COLUMN_INFO_SQL, (table,))
        return {n.lower(): (_pg_type(t), bool(nn), comment) for n, t, nn, comment in cur.fetchall()}

    def migrate_legacy(self, specs: Iterable[ApiSpec]):
        """예전 이름(KRX 약어)으로 만든 테이블·컬럼을 새 이름으로 바꾼다 (데이터 유지). 인덱스 이름은 ensure_schema 가 맞춘다."""
        with self.conn.cursor() as cur:
            tables = self._tables(cur)
            for spec in specs:
                old = spec.legacy_table
                if old in tables and spec.table not in tables:
                    cur.execute(f"ALTER TABLE \"{old}\" RENAME TO \"{spec.table}\"")
                    tables = (tables - {old}) | {spec.table}
                    log.info("테이블 이름 변경: %s → %s", old, spec.table)
                elif old in tables:
                    log.warning("예전 테이블 %s 와 새 테이블 %s 가 둘 다 있어 예전 테이블은 그대로 둡니다.", old, spec.table)
                if spec.table in tables:
                    pairs = [(f.legacy_column, f.column) for f in spec.fields] + [(_LEGACY_LOADED_AT, _LOADED_AT.name)]
                    info = self._column_info(cur, spec.table)
                    renames = [(o, n) for o, n in pairs if o != n and o in info and n not in info]
                    for o, n in renames:
                        cur.execute(f"ALTER TABLE \"{spec.table}\" RENAME COLUMN \"{o}\" TO \"{n}\"")
                    if renames:
                        log.info("[%s] 컬럼 이름 변경 %d개: %s", spec.table, len(renames),
                                 ", ".join(f"{o}→{n}" for o, n in renames))
        self.conn.commit()

    def ensure_schema(self, specs: Iterable[ApiSpec]):
        with self.conn.cursor() as cur:
            for spec in specs:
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
                cur.execute(f"ALTER TABLE \"{t}\" ADD COLUMN {c.sql}")
                log.info("[%s] 새 컬럼 추가: %s %s", t, c.name, c.type)
                continue
            old_type, old_nn, _ = existing[c.name]
            if (old_type, old_nn) == (c.pg_type, c.not_null):
                continue
            if empty is None:
                cur.execute(f"SELECT NOT EXISTS (SELECT 1 FROM \"{t}\")")
                empty = bool(cur.fetchone()[0])
            if not (empty or _is_widening(old_type, c.pg_type)):
                log.warning("[%s] 컬럼 %s 타입이 명세와 다릅니다 (DB %s, 명세 %s). 데이터 손실 우려로 자동 "
                            "변경하지 않습니다.", t, c.name, old_type, c.type)
                continue
            cur.execute("SAVEPOINT sync_col")
            try:
                if old_type != c.pg_type:
                    cur.execute(f"ALTER TABLE \"{t}\" ALTER COLUMN \"{c.name}\" TYPE {c.type}")
                if old_nn != c.not_null:
                    cur.execute(f"ALTER TABLE \"{t}\" ALTER COLUMN \"{c.name}\" "
                                f"{'SET' if c.not_null else 'DROP'} NOT NULL")
                cur.execute("RELEASE SAVEPOINT sync_col")
                log.info("[%s] 컬럼 변경: %s %s → %s%s", t, c.name, old_type, c.type,
                         " NOT NULL" if c.not_null and not old_nn else "")
            except psycopg.Error as e:
                cur.execute("ROLLBACK TO SAVEPOINT sync_col")
                log.warning("[%s] 컬럼 %s 변경 실패 (%s → %s): %s", t, c.name, old_type, c.type, e)
        self._sync_comments(cur, spec)
        self._sync_index(cur, spec)
        cur.execute("SELECT a.attname FROM pg_index i "
                    "JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON true "
                    "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
                    "WHERE i.indrelid = to_regclass(quote_ident(%s)) AND i.indisprimary ORDER BY k.ord", (t,))
        pk = tuple(r[0].lower() for r in cur.fetchall())
        if pk != spec.key_columns:
            log.warning("[%s] 기본키가 명세와 다릅니다 (DB %s, 명세 %s). 중복 판정이 달라질 수 있습니다.",
                        t, pk, spec.key_columns)

    def _sync_comments(self, cur, spec: ApiSpec):
        """테이블·컬럼 설명(COMMENT)을 명세에 맞춘다 (메타데이터만 바뀌어 즉시 끝난다)."""
        t = spec.table
        title = f"{spec.title} ({spec.path})"
        cur.execute("SELECT coalesce(obj_description(to_regclass(quote_ident(%s)), 'pg_class'), '')", (t,))
        if cur.fetchone()[0] != title:
            cur.execute(f"COMMENT ON TABLE \"{t}\" IS '{_q(title)}'")
        info = self._column_info(cur, t)
        for c in _columns(spec):
            old = info.get(c.name)
            if old and old[2] != c.comment:
                cur.execute(f"COMMENT ON COLUMN \"{t}\".\"{c.name}\" IS '{_q(c.comment)}'")

    @staticmethod
    def _sync_index(cur, spec: ApiSpec):
        """보조 인덱스: 같은 컬럼 구성의 인덱스가 다른 이름이면 이름만 바꾸고, 없으면 만든다."""
        name, cols = _secondary_index(spec)
        cur.execute("SELECT c.relname, array_agg(a.attname ORDER BY k.ord) FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid "
                    "JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON true "
                    "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
                    "WHERE i.indrelid = to_regclass(quote_ident(%s)) AND NOT i.indisprimary GROUP BY c.relname",
                    (spec.table,))
        existing = {n: tuple(x.lower() for x in c) for n, c in cur.fetchall()}
        if name in existing:
            return
        same = [n for n, c in existing.items() if c == cols]
        if same:
            cur.execute(f"ALTER INDEX \"{same[0]}\" RENAME TO \"{name}\"")
            log.info("[%s] 인덱스 이름 변경: %s → %s", spec.table, same[0], name)
        else:
            cur.execute(f"CREATE INDEX IF NOT EXISTS \"{name}\" ON \"{spec.table}\" "
                        f"({', '.join(f'\"{c}\"' for c in cols)})")
            log.info("[%s] 보조 인덱스 추가: %s %s", spec.table, name, cols)

    # ── 저장 (commit 은 호출자가 묶어서) ──
    def save(self, spec: ApiSpec, rows: list[tuple]):
        if not rows:
            return
        sql = self._sql.get(spec.api_id)
        if sql is None:
            sql = self._sql[spec.api_id] = build_upsert(spec)
        step = max(1, min(CHUNK_ROWS, _MAX_PARAMS // len(spec.columns)))
        with self.conn.cursor() as cur:
            for i in range(0, len(rows), step):
                chunk = _dedupe(spec, rows[i:i + step])
                cur.execute(sql.statement(len(chunk)), [v for r in chunk for v in r])

    def delete_dates(self, spec: ApiSpec, dates: Iterable[date]):
        """기준일 단위로 지움(파일 가져오기에서 같은 날을 통째로 바꿀 때)."""
        ds = sorted(set(dates))
        if not ds:
            return
        with self.conn.cursor() as cur:
            cur.execute(f"DELETE FROM \"{spec.table}\" WHERE \"{spec.date_column}\" = ANY(%s)", (ds,))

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
                    cur.execute(f"SELECT MAX(\"{d}\") FROM \"{spec.table}\" WHERE true{where}", args)
                    last = cur.fetchone()[0]
                    if last is not None and last >= start:
                        found.update(start + timedelta(i) for i in range((min(last, end) - start).days + 1))
                else:  # 기본키 앞부분(기준일) 인덱스로 날짜만 읽는다
                    cur.execute(f"SELECT DISTINCT \"{d}\" FROM \"{spec.table}\" WHERE \"{d}\" BETWEEN %s AND %s{where}",
                                (start, end, *args))
                    found.update(r[0] for r in cur.fetchall())
        self.conn.commit()  # 읽기 트랜잭션을 닫아 둔다 (idle in transaction 방지)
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
                cur.execute(f"SELECT COUNT(*), MIN(\"{d}\"), MAX(\"{d}\"), COUNT(DISTINCT \"{d}\") "
                            f"FROM \"{spec.table}\" WHERE true{where}", args)
                n, lo, hi, days = cur.fetchone()
                result.append((spec, n, lo, hi, days))
        self.conn.commit()
        return result
