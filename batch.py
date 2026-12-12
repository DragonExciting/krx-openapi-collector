"""
KRX Open API → MySQL 일일 배치 (GUI 없이 실행). 스케줄러에서는 scripts/run_daily.ps1 이 호출한다.

    python batch.py                       # 어제까지 최근 7일 중 빠진 영업일을 수집
    python batch.py --date 20261211       # 기준일 하루
    python batch.py --start 20261201 --end 20261211   # 기간 백필

동작
- 설정·인증정보는 settings.json(GUI 와 공유, DPAPI) 을 그대로 쓴다 → 같은 Windows 계정으로 실행해야 한다.
- 주말 제외. 휴장일은 KOSPI 지수 API 1회 호출(probe)로 판정해, 빈 응답이면 그날 나머지 API 를 호출하지 않는다.
  (당일 데이터는 다음 날 아침 공개 → 공개 전 날짜도 '데이터 없음'으로 넘기고, 다음 실행의 lookback 에서 다시 시도한다)
- 적재는 upsert + 이미 적재한 날짜 skip 이라 몇 번을 다시 돌려도 결과가 같다.
- 수집 후 영업일 × 일별 API 마다 DB 에 행이 있는지 검증한다.
- 종료 코드: 0 = 성공(받을 것 없음 포함), 1 = 실패, 2 = 인자 오류.
"""
from __future__ import annotations

import argparse
import logging
import queue
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from client import KrxClient
from collector import CollectJob, FinishedEvent, JobOptions, ProgressEvent, weekdays
from config import Settings
from db import Repository, ensure_database
from specs import SPEC_BY_ID

log = logging.getLogger("krx")

PROBE_API = "kospi_dd_trd"   # 영업일 판정용 (응답이 작고 휴장일에는 빈 응답)
JOB_RETRIES = 2              # 하루 단위 재시도 횟수 (HTTP 재시도는 client 가 별도로 3회)
JOB_RETRY_WAIT = 60.0        # 초


def _ymd(s: str) -> date:
    return datetime.strptime(s.replace("-", ""), "%Y%m%d").date()


def _parse_args(argv):
    p = argparse.ArgumentParser(description="KRX Open API 일일 배치")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--date", type=_ymd, help="기준일 하루 (YYYYMMDD)")
    g.add_argument("--start", type=_ymd, help="백필 시작일 (YYYYMMDD, --end 와 함께)")
    p.add_argument("--end", type=_ymd, help="백필 종료일 (기본: 어제)")
    p.add_argument("--lookback", type=int, default=7, help="기본 모드에서 어제부터 거슬러 볼 일수 (기본 7)")
    p.add_argument("--apis", help="수집 API id 쉼표 목록 (기본: settings.json 의 선택)")
    p.add_argument("--log-file", type=Path, help="로그 파일 (UTF-8, 이어쓰기)")
    a = p.parse_args(argv)
    yesterday = date.today() - timedelta(days=1)
    if a.date:
        a.start = a.end = a.date
    elif a.start:
        a.end = a.end or yesterday
    else:
        if a.end:
            p.error("--end 는 --start 와 함께 쓴다")
        a.end, a.start = yesterday, yesterday - timedelta(days=max(a.lookback, 1) - 1)
    if a.start > a.end:
        p.error(f"시작일 {a.start} > 종료일 {a.end}")
    if a.end >= date.today():
        p.error("당일·미래 데이터는 다음 날 아침에 제공된다: 종료일은 어제 이전이어야 한다")
    return a


def _setup_logging(log_file: Path | None):
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(threadName)s: %(message)s")
    log.setLevel(logging.INFO)
    handlers = [logging.StreamHandler(sys.stdout)]
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    for h in handlers:
        h.setFormatter(fmt)
        log.addHandler(h)


def _pending_days(repo: Repository, specs, start: date, end: date) -> tuple[list[date], dict]:
    """주말 제외 날짜 중 일별 API 하나라도 비어 있는 날."""
    days = weekdays(start, end, True)
    done = repo.done_dates(specs, start, end)
    daily = [s for s in specs if not s.keep_latest]
    pending = [d for d in days if any(d >= s.since and d not in done[s.api_id] for s in daily)]
    return pending, done


def _is_trading_day(client: KrxClient, d: date, done: dict) -> bool:
    if d in done.get(PROBE_API, ()):
        return True
    rows = client.fetch(SPEC_BY_ID[PROBE_API], d).rows
    return bool(rows)


def _run_day(settings: Settings, api_ids: tuple[str, ...], d: date) -> str:
    """하루 수집. 실패 사유 (성공이면 빈 문자열)."""
    events: queue.Queue = queue.Queue()
    opts = JobOptions(start=d, end=d, api_ids=api_ids, workers=settings.workers, per_sec=settings.per_sec,
                      skip_weekends=True, skip_done=True)
    job = CollectJob(opts, settings.auth_key, settings.db, events)
    job.start()
    try:
        while job.running:
            job.join(0.5)
    except KeyboardInterrupt:
        job.stop()
        job.join()
        raise
    finished, stats = None, {}
    while not events.empty():
        ev = events.get_nowait()
        if isinstance(ev, ProgressEvent):
            stats.update(ev.stats)
        elif isinstance(ev, FinishedEvent):
            finished = ev
    if finished is None:
        return "작업이 종료 이벤트 없이 끝남"
    bad = [f"{k}:{s.state}" for k, s in stats.items() if s.errors or s.skipped]
    log.info("%s 처리 %d/%d건, %s행, 호출 %d회, %.1fs%s", d, finished.processed, finished.total,
             f"{finished.rows:,}", finished.calls, finished.elapsed, f" — 문제: {', '.join(bad)}" if bad else "")
    if finished.error:
        return finished.error
    if finished.cancelled:
        return "중지됨"
    if bad:
        return "오류/미승인 API: " + ", ".join(bad)
    return ""


def main(argv=None) -> int:
    try:
        a = _parse_args(argv)
    except SystemExit as e:
        return 0 if e.code == 0 else 2
    _setup_logging(a.log_file)
    t0 = time.perf_counter()
    try:
        settings = Settings.load()
        if not settings.auth_key:
            raise RuntimeError("settings.json 에 AUTH_KEY 가 없거나 복호화 실패 (GUI 를 저장한 같은 Windows 계정으로 실행할 것)")
        ids = tuple(x.strip() for x in a.apis.split(",")) if a.apis else tuple(settings.api_ids)
        unknown = [x for x in ids if x not in SPEC_BY_ID]
        if unknown:
            raise RuntimeError(f"알 수 없는 API id: {unknown}")
        specs = [SPEC_BY_ID[x] for x in ids]
        log.info("=== 배치 시작: %s ~ %s, API %d개 ===", a.start, a.end, len(ids))

        ensure_database(settings.db)
        repo = Repository(settings.db).open()
        try:
            repo.ensure_schema(specs)  # 신규 DB 대비 (기존이면 변화 없음)
            pending, done = _pending_days(repo, specs, a.start, a.end)
        finally:
            repo.close()
        if not pending:
            log.info("빠진 영업일 없음 — 종료")
            return 0

        client = KrxClient(settings.auth_key, per_sec=settings.per_sec)
        try:
            trading, skipped = [], []
            for d in pending:
                (trading if _is_trading_day(client, d, done) else skipped).append(d)
        finally:
            client.close()
        if skipped:
            log.info("휴장일 또는 미공개로 건너뜀: %s", ", ".join(map(str, skipped)))

        failed: dict[date, str] = {}
        for d in trading:
            for attempt in range(1, JOB_RETRIES + 2):
                reason = _run_day(settings, ids, d)
                if not reason:
                    failed.pop(d, None)
                    break
                failed[d] = reason
                log.warning("%s 실패 (%d/%d): %s", d, attempt, JOB_RETRIES + 1, reason)
                if attempt <= JOB_RETRIES:
                    time.sleep(JOB_RETRY_WAIT)

        # 검증: 영업일 × 일별 API 행 존재
        missing = []
        if trading:
            repo = Repository(settings.db).open()
            try:
                done = repo.done_dates(specs, min(trading), max(trading))
            finally:
                repo.close()
            missing = [f"{d}:{s.api_id}" for d in trading for s in specs
                       if not s.keep_latest and d >= s.since and d not in done[s.api_id]]
        if missing:
            log.error("검증 실패 — DB 에 없는 (기준일:API) %d건: %s", len(missing), ", ".join(missing[:30]))
        for d, r in failed.items():
            log.error("%s 최종 실패: %s", d, r)
        ok = not failed and not missing
        log.info("=== 배치 %s: 수집일 %s, 소요 %.0fs ===", "성공" if ok else "실패",
                 ", ".join(map(str, trading)) or "-", time.perf_counter() - t0)
        return 0 if ok else 1
    except KeyboardInterrupt:
        log.error("사용자 중단")
        return 1
    except Exception as e:
        log.exception("배치 실패: %s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
