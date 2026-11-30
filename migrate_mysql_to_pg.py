"""
MySQL(krx_db) → PostgreSQL(krx_db) 데이터 이관 (1회성 도구).

    python migrate_mysql_to_pg.py            # 이관 + 검증
    python migrate_mysql_to_pg.py --verify   # 검증만

- 대상 PostgreSQL 접속 정보는 settings.json(DPAPI) 또는 환경변수 PG_HOST/PG_PORT/PG_USER/PG_PASSWORD/PG_DB.
- 원본 MySQL 접속 정보는 환경변수 MYSQL_HOST/MYSQL_PORT/MYSQL_USER/MYSQL_PASSWORD/MYSQL_DB
  (기본 localhost:3306 root krx_db, 비밀번호가 없으면 물어본다).
- PostgreSQL 쪽 테이블은 specs.py 명세로 만들고(db.Repository.ensure_schema), 대상 테이블은 비운 뒤 COPY 로 넣는다.
  보조 인덱스는 적재 후에 만든다. loaded_at 등 모든 값은 그대로 옮긴다.
- 검증: 테이블마다 행 수, 기준일 최소/최대/개수, 숫자 컬럼 합계를 양쪽에서 비교한다.
"""
from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys
import time

import pymysql
import pymysql.cursors

from db import DbConfig, Repository, _columns, _secondary_index, ensure_database
from specs import FILE_SPECS, SPECS, Kind

log = logging.getLogger("krx")


def _mysql_conn():
    pw = os.environ.get("MYSQL_PASSWORD")
    if pw is None:
        pw = getpass.getpass("MySQL 비밀번호: ")
    return pymysql.connect(host=os.environ.get("MYSQL_HOST", "localhost"), port=int(os.environ.get("MYSQL_PORT", 3306)),
                           user=os.environ.get("MYSQL_USER", "root"), password=pw,
                           database=os.environ.get("MYSQL_DB", "krx_db"), charset="utf8mb4",
                           read_timeout=3600, cursorclass=pymysql.cursors.SSCursor)


def _pg_cfg() -> DbConfig:
    if os.environ.get("PG_PASSWORD") is not None:
        return DbConfig(host=os.environ.get("PG_HOST", "localhost"), port=int(os.environ.get("PG_PORT", 5432)),
                        user=os.environ.get("PG_USER", "postgres"), password=os.environ["PG_PASSWORD"],
                        database=os.environ.get("PG_DB", "krx_db"))
    from config import Settings
    return Settings.load().db


def _tables():
    """테이블명 → 명세 하나 (같은 테이블을 쓰는 API 는 컬럼 구성이 같다)."""
    out = {}
    for s in (*SPECS, *FILE_SPECS):
        out.setdefault(s.table, s)
    return out


def _mysql_tables(my) -> set[str]:
    with my.cursor(pymysql.cursors.Cursor) as cur:
        cur.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = DATABASE()")
        return {r[0].lower() for r in cur.fetchall()}


def _mysql_columns(my, table: str) -> list[str]:
    with my.cursor(pymysql.cursors.Cursor) as cur:
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = DATABASE() "
                    "AND table_name = %s ORDER BY ordinal_position", (table,))
        return [r[0].lower() for r in cur.fetchall()]


def copy_table(my, pg, spec) -> int:
    t = spec.table
    src_cols = _mysql_columns(my, t)
    dst_cols = [c.name for c in _columns(spec)]
    cols = [c for c in dst_cols if c in src_cols]
    missing = [c for c in dst_cols if c not in src_cols]
    extra = [c for c in src_cols if c not in dst_cols]
    if extra:
        log.warning("[%s] MySQL 에만 있는 컬럼은 옮기지 않습니다: %s", t, extra)
    if missing:
        log.warning("[%s] MySQL 에 없는 컬럼(NULL/기본값): %s", t, missing)
    ix_name, _ = _secondary_index(spec)
    with pg.cursor() as cur:
        cur.execute(f'DROP INDEX IF EXISTS "{ix_name}"')  # 적재 후 다시 만든다
        cur.execute(f'TRUNCATE "{t}"')
    pg.commit()
    sel = "SELECT " + ", ".join(f"`{c}`" for c in cols) + f" FROM `{t}`"
    n = 0
    started = time.monotonic()
    with my.cursor() as src, pg.cursor() as cur:
        src.execute(sel)
        with cur.copy(f'COPY "{t}" (' + ", ".join(f'"{c}"' for c in cols) + ") FROM STDIN") as cp:
            while True:
                batch = src.fetchmany(20000)
                if not batch:
                    break
                for r in batch:
                    cp.write_row(r)
                n += len(batch)
                if n % 1_000_000 < 20000:
                    log.info("[%s] %s행…", t, f"{n:,}")
    pg.commit()
    log.info("[%s] %s행 복사 (%.0f초)", t, f"{n:,}", time.monotonic() - started)
    return n


def _stats_sql(spec, q: str) -> str:
    d = spec.date_column
    nums = [f.column for f in spec.fields if f.kind not in (Kind.TEXT, Kind.DATE)]
    parts = [f"COUNT(*)", f"MIN({q}{d}{q})", f"MAX({q}{d}{q})", f"COUNT(DISTINCT {q}{d}{q})"]
    parts += [f"SUM({q}{c}{q})" for c in nums]
    parts += [f"SUM(LENGTH({q}{f.column}{q}))" for f in spec.fields if f.kind is Kind.TEXT]
    return f"SELECT {', '.join(parts)} FROM {q}{spec.table}{q}"


def verify(my, pg, tables: dict) -> bool:
    ok = True
    for t, spec in sorted(tables.items()):
        with my.cursor(pymysql.cursors.Cursor) as cur:
            cur.execute(_stats_sql(spec, "`").replace("LENGTH(", "CHAR_LENGTH("))
            a = cur.fetchone()
        b = pg.execute(_stats_sql(spec, '"')).fetchone()
        pg.commit()
        a = tuple(0 if v is None and i >= 4 else v for i, v in enumerate(a))
        b = tuple(0 if v is None and i >= 4 else v for i, v in enumerate(b))
        if len(a) == len(b) and all(x == y for x, y in zip(a, b)):  # Decimal/int 는 값으로 비교된다
            log.info("✔ %-24s %12s행  %s ~ %s  (%s일)", t, f"{int(b[0]):,}", b[1], b[2], b[3])
        else:
            ok = False
            log.error("✘ %-24s MySQL %s / PostgreSQL %s", t, a, b)
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify", action="store_true", help="이관 없이 검증만")
    ap.add_argument("--tables", nargs="*", help="이 테이블만 (기본: 전체)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)

    tables = _tables()
    my = _mysql_conn()
    src = _mysql_tables(my)
    unknown = sorted(src - set(tables))
    if unknown:
        log.warning("명세에 없는 MySQL 테이블은 옮기지 않습니다: %s", unknown)
    targets = {t: s for t, s in tables.items() if t in src and (not args.tables or t in args.tables)}

    cfg = _pg_cfg()
    log.info("PostgreSQL %s → %s@%s:%s/%s", ensure_database(cfg), cfg.user, cfg.host, cfg.port, cfg.database)
    repo = Repository(cfg).open()
    try:
        if not args.verify:
            repo.ensure_schema(targets.values())
            total = 0
            for t, spec in sorted(targets.items(), key=lambda kv: kv[0]):
                total += copy_table(my, repo.conn, spec)
            log.info("보조 인덱스 생성·통계 갱신…")
            repo.ensure_schema(targets.values())
            repo.conn.autocommit = True
            for t in targets:
                repo.conn.execute(f'ANALYZE "{t}"')
            repo.conn.autocommit = False
            log.info("복사 합계 %s행", f"{total:,}")
        ok = verify(my, repo.conn, targets)
    finally:
        repo.close()
        my.close()
    log.info("검증 %s", "통과" if ok else "실패")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
