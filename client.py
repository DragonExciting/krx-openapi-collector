"""
KRX Open API HTTP 클라이언트.

- requests.Session 은 스레드 안전이 보장되지 않으므로 작업 스레드마다 따로 두고, 같은 스레드의 연속 요청은
  keep-alive 로 TCP/TLS 연결을 재사용한다.
- 모든 스레드가 RateLimiter 하나를 공유해 초당 요청 수를 고르게 맞춘다.
- 재시도는 여기서 직접 한다: 연결 오류·타임아웃·5xx·429 를 지수 백오프(429/503 은 Retry-After 우선)로 재시도하며,
  재시도도 RateLimiter 를 거치고 호출 수(calls)에 포함되며, 대기 중 중지 요청에 바로 반응한다.
- 401/403(API 미승인)은 재시도하지 않는다. 429 가 재시도 후에도 계속되면 RateLimitError.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import date

import requests
from requests.adapters import HTTPAdapter

from specs import BASE_URL, ApiSpec

_RETRY_STATUS = frozenset((429, 500, 502, 503, 504))
_RETRY_ERRORS = (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)
_MAX_RETRY_AFTER = 60.0


class KrxError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class UnauthorizedError(KrxError):
    """인증키가 틀렸거나 해당 API 이용신청이 승인되지 않음 (401/403)."""


class RateLimitError(KrxError):
    """호출 한도 초과 (재시도 후에도 429)."""


@dataclass(frozen=True, slots=True)
class ApiResponse:
    rows: list[dict]
    elapsed: float   # 마지막 시도의 HTTP 응답 시간 (속도 제한 대기 제외)
    attempts: int


class RateLimiter:
    """요청 시작 시각을 1/per_sec 간격으로 배정한다 (스레드 공유, 대기 중 중지 가능)."""

    def __init__(self, per_sec: float):
        self._interval = 1.0 / per_sec if per_sec > 0 else 0.0
        self._lock = threading.Lock()
        self._next = time.monotonic()

    def acquire(self, stop: threading.Event | None = None) -> bool:
        """차례가 올 때까지 기다린다. 기다리는 중 stop 이 켜지면 False."""
        delay = 0.0
        if self._interval:
            with self._lock:
                now = time.monotonic()
                slot = max(self._next, now)
                self._next = slot + self._interval
            delay = slot - now
        return _sleep(delay, stop)


def _sleep(seconds: float, stop: threading.Event | None) -> bool:
    """seconds 만큼 쉰다. stop 이 켜져 있거나 켜지면 False."""
    if stop is None:
        if seconds > 0:
            time.sleep(seconds)
        return True
    return not stop.wait(seconds) if seconds > 0 else not stop.is_set()


class KrxClient:
    def __init__(self, auth_key: str, base_url: str = BASE_URL, per_sec: float = 8.0,
                 timeout: tuple[float, float] = (5.0, 60.0), retries: int = 3, backoff: float = 1.0):
        self._key = auth_key.strip()
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._retries = retries
        self._backoff = backoff
        self.limiter = RateLimiter(per_sec)
        self._local = threading.local()
        self._sessions: list[requests.Session] = []
        self._lock = threading.Lock()
        self.calls = 0  # 실제로 보낸 HTTP 요청 수 (재시도 포함)

    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            s.headers.update({"AUTH_KEY": self._key, "Accept": "application/json"})
            adapter = HTTPAdapter(pool_connections=1, pool_maxsize=1)  # 재시도는 fetch 에서
            s.mount("https://", adapter)
            s.mount("http://", adapter)
            self._local.session = s
            with self._lock:
                self._sessions.append(s)
        return s

    def fetch(self, spec: ApiSpec, bas_dd: date, stop: threading.Event | None = None) -> ApiResponse | None:
        """해당 기준일의 OutBlock_1 (휴장일이면 빈 목록). 중지 요청으로 그만두면 None."""
        url = f"{self._base}/{spec.path}"
        params = {"basDd": bas_dd.strftime("%Y%m%d")}
        session = self._session()
        attempt = 0
        while True:
            attempt += 1
            if not self.limiter.acquire(stop):
                return None
            with self._lock:
                self.calls += 1
            t0 = time.perf_counter()
            try:
                r = session.get(url, params=params, timeout=self._timeout)
            except _RETRY_ERRORS as e:
                if attempt > self._retries:
                    raise KrxError(f"연결 실패 ({attempt}회 시도): {e}") from e
                delay = self._backoff * 2 ** (attempt - 1)
            else:
                if r.status_code not in _RETRY_STATUS or attempt > self._retries:
                    return ApiResponse(_parse(r), time.perf_counter() - t0, attempt)
                delay = _retry_after(r) or self._backoff * 2 ** (attempt - 1)
            if not _sleep(delay, stop):
                return None

    def close(self):
        with self._lock:
            sessions, self._sessions = self._sessions, []
        for s in sessions:
            s.close()


def _parse(r: requests.Response) -> list[dict]:
    if r.status_code in (401, 403):
        raise UnauthorizedError(_message(r), r.status_code)
    if r.status_code == 429:
        raise RateLimitError(_message(r), r.status_code)
    if r.status_code != 200:
        raise KrxError(f"HTTP {r.status_code}: {_message(r)}", r.status_code)
    try:
        data = r.json()
    except ValueError:
        raise KrxError(f"JSON 이 아닌 응답: {r.text[:120]!r}") from None
    rows = data.get("OutBlock_1") if isinstance(data, dict) else None
    if isinstance(rows, dict):  # 한 건을 객체로 주는 경우 대비
        rows = [rows]
    if not isinstance(rows, list):
        code = str(data.get("respCode", "")) if isinstance(data, dict) else ""
        if code in ("401", "403"):
            raise UnauthorizedError(_message(r), int(code))
        raise KrxError(f"응답 형식 오류: {str(data)[:200]}")
    return rows


def _retry_after(r: requests.Response) -> float:
    try:
        return min(max(float(r.headers.get("Retry-After", "")), 0.0), _MAX_RETRY_AFTER)
    except ValueError:
        return 0.0


def _message(r: requests.Response) -> str:
    try:
        j = r.json()
        if isinstance(j, dict) and j.get("respMsg"):
            return f"{j['respMsg']} ({j.get('respCode', r.status_code)})"
    except ValueError:
        pass
    return r.text[:200] or r.reason
