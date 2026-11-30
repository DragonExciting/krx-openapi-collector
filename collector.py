"""
기간 수집 작업: (API × 기준일) 단위 작업을 계획하고 스레드로 나눠 처리한다.

    [UI 스레드] ─start→ [작업 조정 스레드] ─start→ [HTTP 작업자 N개] ← 작업 목록을 하나씩 꺼내 처리
                                                    │ 응답 → 검증·행 튜플 변환
                                                    ▼
                                    Queue(크기 제한) ─→ [DB 저장 스레드 1개] ─→ PostgreSQL
                                                                 │ 진행 이벤트
    [UI 스레드] ←──────── events Queue (UI 가 after() 로 폴링) ←──┘

- HTTP 는 대부분 네트워크 대기라 스레드 병렬로 처리량이 오른다 (대기 중 GIL 해제).
- 작업자는 공유 반복자에서 작업을 하나씩 꺼낸다. 작업 수(수만 건)와 무관하게 조정 비용이 일정하다.
  (Future 를 한꺼번에 제출하고 wait() 하면 대기 중인 Future 수에 비례한 비용이 매번 들어 대량 기간에서 크게 느려진다)
- DB 쓰기는 한 스레드·한 커넥션이 큐에 쌓인 결과를 묶어 한 트랜잭션으로 커밋한다 → 락 경합/교착이 없고 커밋 횟수가 준다.
  큐 크기를 제한해 DB 가 느려도 메모리에 응답이 무한정 쌓이지 않는다.
- 401(API 미승인)이 나온 API 는 남은 날짜를 호출하지 않는다. 429 가 재시도 후에도 계속되거나, 연속 실패가
  MAX_FAIL_STREAK 건이거나, DB 연결이 끊기면 전체를 멈춘다 (헛된 호출로 일일 한도를 쓰지 않도록).
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Iterator

import requests

import specs
from client import KrxClient, KrxError, RateLimitError, UnauthorizedError
from db import DbConfig, DbError, Repository, ensure_database, is_connection_error
from specs import BASE_URL, SPEC_BY_ID, SPECS, ApiSpec

log = logging.getLogger("krx")

OK, EMPTY, ERROR, SKIP = "OK", "EMPTY", "ERROR", "SKIP"
BATCH_ITEMS = 32       # 한 트랜잭션에 묶는 최대 결과 수
BATCH_ROWS = 30_000    # 한 트랜잭션에 묶는 최대 행 수
MAX_FAIL_STREAK = 20   # 연속 호출 실패가 이만큼이면 중지


@dataclass(frozen=True, slots=True)
class JobOptions:
    start: date
    end: date
    api_ids: tuple[str, ...]
    workers: int = 4
    per_sec: float = 8.0
    skip_weekends: bool = True
    skip_done: bool = True


@dataclass(frozen=True, slots=True)
class FetchTask:
    spec: ApiSpec
    bas_dd: date


@dataclass(slots=True)
class FetchResult:
    task: FetchTask
    status: str
    rows: list[tuple] = field(default_factory=list)
    error: str = ""


@dataclass(slots=True)
class ApiStats:
    title: str
    table: str
    planned: int = 0   # 이번에 호출할 날짜 수
    already: int = 0   # 이미 수집되어 제외한 날짜 수
    saved: int = 0     # 저장 완료 (빈 응답 포함)
    empty: int = 0     # 빈 응답 (휴장일)
    errors: int = 0
    skipped: int = 0   # 미승인으로 건너뜀
    rows: int = 0      # 저장(upsert)한 행 수 누계
    cancelled: bool = False

    @property
    def processed(self) -> int:
        return self.saved + self.errors + self.skipped

    @property
    def state(self) -> str:
        if self.skipped:
            return "미승인(401)"
        if self.planned == 0:
            return "완료(기수집)" if self.already else "대상 없음"
        if self.processed >= self.planned:
            return f"완료(오류 {self.errors})" if self.errors else "완료"
        if self.cancelled:
            return "중지"
        return "진행중" if self.processed else "대기"


# ── UI 로 보내는 이벤트 ──
@dataclass(frozen=True, slots=True)
class PlanEvent:
    total: int
    stats: dict[str, ApiStats]


@dataclass(frozen=True, slots=True)
class ProgressEvent:
    stats: dict[str, ApiStats]  # 이번에 바뀐 API 만
    processed: int
    total: int
    rows: int
    calls: int


@dataclass(frozen=True, slots=True)
class FinishedEvent:
    processed: int
    total: int
    rows: int
    calls: int
    elapsed: float
    cancelled: bool
    error: str = ""


def weekdays(start: date, end: date, skip_weekends: bool = True) -> list[date]:
    days = (start + timedelta(i) for i in range((end - start).days + 1))
    return [d for d in days if not (skip_weekends and d.weekday() >= 5)]


class CollectJob:
    def __init__(self, opts: JobOptions, auth_key: str, db_cfg: DbConfig, events: queue.Queue,
                 base_url: str = BASE_URL):
        self.opts = opts
        self._key = auth_key
        self._db = db_cfg
        self._events = events
        self._base_url = base_url
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._blocked: set[str] = set()   # 미승인 API
        self._fail_streak = 0
        self._abort_reason = ""          # 오류로 자동 중지한 이유 (사용자 중지는 빈 값)
        self._thread: threading.Thread | None = None
        self._client: KrxClient | None = None
        self._processed = self._total = self._rows = 0

    # ── 외부 제어 ──
    def start(self):
        self._thread = threading.Thread(target=self._run, name="krx-job", daemon=True)
        self._thread.start()

    def stop(self):
        if not self._stop.is_set():
            log.info("중지 요청 — 진행 중인 호출을 마치고 받은 데이터까지 저장합니다.")
        self._stop.set()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def join(self, timeout: float | None = None):
        if self._thread:
            self._thread.join(timeout)

    def _abort(self, reason: str):
        """오류로 전체 중지 (처음 이유만 남긴다)."""
        with self._lock:
            first = not self._stop.is_set()
            if first:
                self._abort_reason = reason
            self._stop.set()
        if first:
            log.error("%s — 작업을 멈춥니다.", reason)

    @property
    def _calls(self) -> int:
        return self._client.calls if self._client else 0

    # ── 작업 조정 스레드 ──
    def _run(self):
        t0 = time.perf_counter()
        error = ""
        specs.reset_warnings()
        try:
            self._execute()
        except Exception as e:  # DB 연결 실패 등
            log.exception("수집 작업 실패: %s", e)
            error = str(e)
        self._events.put(FinishedEvent(self._processed, self._total, self._rows, self._calls,
                                       time.perf_counter() - t0, self._stop.is_set(), error or self._abort_reason))

    def _plan(self, repo: Repository) -> tuple[list[FetchTask], dict[str, ApiStats]]:
        o = self.opts
        targets = [SPEC_BY_ID[a] for a in o.api_ids]
        end = min(o.end, date.today())  # 미래 날짜는 요청하지 않는다
        days = weekdays(o.start, end, o.skip_weekends)
        done = repo.done_dates(targets, o.start, end) if o.skip_done else {}
        stats: dict[str, ApiStats] = {}
        todo: dict[str, set[date]] = {}
        for spec in targets:
            target = [d for d in days if d >= spec.since]
            left = {d for d in target if d not in done.get(spec.api_id, ())}
            todo[spec.api_id] = left
            stats[spec.api_id] = ApiStats(spec.title, spec.table, planned=len(left), already=len(target) - len(left))
        # 날짜 순으로 API 를 번갈아 배치: 미승인 API 가 첫 날짜에서 바로 걸러지고 진행이 고르게 보인다.
        tasks = [FetchTask(spec, d) for d in days for spec in targets if d in todo[spec.api_id]]
        log.info("계획: API %d개 × %s~%s %s %d일 → 호출 %d건 (이미 수집 %d건 제외)", len(targets), o.start, end,
                 "평일" if o.skip_weekends else "전체", len(days), len(tasks), sum(s.already for s in stats.values()))
        return tasks, stats

    def _execute(self):
        o = self.opts
        version = ensure_database(self._db)
        repo = Repository(self._db).open()
        try:
            repo.migrate_legacy(SPECS)  # 예전 이름(KRX 약어) 테이블이 있으면 데이터 그대로 새 이름으로
            repo.ensure_schema(SPEC_BY_ID[a] for a in o.api_ids)
            log.info("PostgreSQL %s 연결: %s@%s:%s/%s", version, self._db.user, self._db.host, self._db.port,
                     self._db.database)
            tasks, stats = self._plan(repo)
            self._total = len(tasks)
            self._events.put(PlanEvent(len(tasks), {k: replace(v) for k, v in stats.items()}))
            if not tasks:
                log.info("새로 받을 데이터가 없습니다.")
                return

            self._client = KrxClient(self._key, self._base_url, per_sec=o.per_sec)
            results: queue.Queue[FetchResult | None] = queue.Queue(maxsize=max(16, o.workers * 4))
            writer = threading.Thread(target=self._write_loop, args=(repo, results, stats),
                                      name="krx-db", daemon=True)
            source, source_lock = iter(tasks), threading.Lock()
            workers = [threading.Thread(target=self._work, args=(source, source_lock, results),
                                        name=f"krx-http-{i + 1}", daemon=True) for i in range(o.workers)]
            writer.start()
            try:
                for w in workers:
                    w.start()
                for w in workers:
                    w.join()
            finally:
                results.put(None)  # 저장 스레드 종료 신호 (남은 결과를 모두 저장한 뒤 끝남)
                writer.join()
                self._client.close()
            if self._stop.is_set():
                for s in stats.values():
                    s.cancelled = True
                self._events.put(ProgressEvent({k: replace(v) for k, v in stats.items()}, self._processed,
                                               self._total, self._rows, self._calls))
        finally:
            repo.close()

    # ── HTTP 작업자 스레드 ──
    def _work(self, source: Iterator[FetchTask], lock: threading.Lock, out: queue.Queue):
        while not self._stop.is_set():
            with lock:
                task = next(source, None)
            if task is None:
                return
            res = self._fetch(task)
            if res is not None:  # None = 중지로 호출하지 않음
                out.put(res)

    def _fetch(self, task: FetchTask) -> FetchResult | None:
        spec = task.spec
        if spec.api_id in self._blocked:
            return FetchResult(task, SKIP, error="미승인")
        try:
            resp = self._client.fetch(spec, task.bas_dd, self._stop)
            if resp is None:
                return None
            conv = spec.convert(resp.rows, task.bas_dd)
        except UnauthorizedError as e:
            with self._lock:
                first = spec.api_id not in self._blocked
                self._blocked.add(spec.api_id)
            if first:
                log.error("[%s] %s — 인증키와 이 API 의 이용신청 승인 여부를 확인하세요. 남은 날짜는 건너뜁니다.",
                          spec.title, e)
            return FetchResult(task, SKIP, error=str(e))
        except RateLimitError as e:
            self._abort(f"호출 한도 초과 (429 가 재시도 후에도 계속됨): {e}")
            return FetchResult(task, ERROR, error=str(e))
        except (KrxError, requests.RequestException) as e:
            log.warning("[%s] %s 실패: %s", spec.title, task.bas_dd, e)
            self._track_failure(True)
            return FetchResult(task, ERROR, error=str(e))
        except Exception as e:  # 변환 오류 등 예상 밖
            log.exception("[%s] %s 처리 오류: %s", spec.title, task.bas_dd, e)
            return FetchResult(task, ERROR, error=str(e))
        self._track_failure(False)
        if conv.other_date:
            specs.warn_once((spec.path, "other_date"),
                            "[%s] %s 요청에 다른 기준일 행 %d건이 와서 제외했습니다 (요청일 데이터만 저장).",
                            spec.title, task.bas_dd, conv.other_date)
        if conv.duplicates:
            specs.warn_once((spec.path, "dup"),
                            "[%s] %s 응답에 같은 기본키 %s 가 반복된 행 %d건 — 마지막 행만 남습니다.",
                            spec.title, task.bas_dd, spec.key_columns, conv.duplicates)
        return FetchResult(task, OK if conv.rows else EMPTY, conv.rows)

    def _track_failure(self, failed: bool):
        with self._lock:
            self._fail_streak = self._fail_streak + 1 if failed else 0
            tripped = self._fail_streak == MAX_FAIL_STREAK
        if tripped:
            self._abort(f"호출이 연속 {MAX_FAIL_STREAK}건 실패 — 네트워크/KRX 서버 상태를 확인하세요")

    # ── DB 저장 스레드 ──
    def _write_loop(self, repo: Repository, q: queue.Queue, stats: dict[str, ApiStats]):
        finished = False
        try:
            while not finished:
                item = q.get()
                if item is None:
                    break
                batch, nrows = [item], len(item.rows)
                while len(batch) < BATCH_ITEMS and nrows < BATCH_ROWS:  # 큐에 이미 쌓인 결과를 같이 커밋
                    try:
                        nxt = q.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        finished = True
                        break
                    batch.append(nxt)
                    nrows += len(nxt.rows)
                self._save_batch(repo, batch)
                self._report(batch, stats)
        except Exception as e:
            log.exception("DB 저장 스레드 오류: %s", e)
            self._abort(f"DB 저장 스레드 오류: {e}")
            while not finished and q.get() is not None:  # 작업자가 put 에서 막히지 않도록 비운다
                pass

    def _save_batch(self, repo: Repository, batch: list[FetchResult]):
        items = [r for r in batch if r.status == OK]  # 빈 응답은 저장할 것이 없다
        if not items:
            return
        try:
            self._commit(repo, items)
            return
        except DbError as e:
            repo.rollback()
            if len(items) == 1 or is_connection_error(e):
                self._db_failed(items, e)
                return
            log.warning("묶음 저장 실패, 한 건씩 다시 저장합니다: %s", e)
        for i, r in enumerate(items):  # 문제 건만 가려낸다
            try:
                self._commit(repo, [r])
            except DbError as e:
                repo.rollback()
                if is_connection_error(e):
                    self._db_failed(items[i:], e)
                    return
                self._db_failed([r], e)

    @staticmethod
    def _commit(repo: Repository, items: list[FetchResult]):
        repo.ping()
        for r in items:
            repo.save(r.task.spec, r.rows)
        repo.commit()

    def _db_failed(self, items: list[FetchResult], e: Exception):
        for r in items:
            r.status, r.error = ERROR, f"DB: {e}"
        if is_connection_error(e):
            self._abort(f"PostgreSQL 연결 오류: {e}")
            return
        for r in items:
            log.error("[%s] %s DB 저장 실패: %s", r.task.spec.title, r.task.bas_dd, e)

    def _report(self, batch: list[FetchResult], stats: dict[str, ApiStats]):
        changed = {}
        for r in batch:
            s = stats[r.task.spec.api_id]
            if r.status == OK:
                s.saved += 1
                s.rows += len(r.rows)
                self._rows += len(r.rows)
            elif r.status == EMPTY:
                s.saved += 1
                s.empty += 1
            elif r.status == SKIP:
                s.skipped += 1
            else:
                s.errors += 1
            self._processed += 1
            changed[r.task.spec.api_id] = s
        self._events.put(ProgressEvent({k: replace(v) for k, v in changed.items()}, self._processed,
                                       self._total, self._rows, self._calls))
