"""
KRX Open API → PostgreSQL 수집기 화면 (tkinter).

UI 스레드는 위젯만 다룬다. 수집은 CollectJob 이 별도 스레드들에서 수행하고, 진행 상황·로그는 이벤트 큐로 받아
after() 폴링으로 반영한다 (tkinter 위젯은 다른 스레드에서 건드리면 안 된다).
"""
from __future__ import annotations

import calendar
import logging
import queue
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from tkinter.scrolledtext import ScrolledText

from collector import ApiStats, CollectJob, FinishedEvent, JobOptions, PlanEvent, ProgressEvent, weekdays
from config import Settings
from db import DbConfig, Repository, ensure_database
from master_files import file_date, import_file, needs_date
from specs import CATEGORIES, DEFAULT_SINCE, FILE_SPECS, SPECS

log = logging.getLogger("krx")

FONT = "Malgun Gothic"


@dataclass(frozen=True, slots=True)
class LogEvent:
    level: int
    text: str


class _QueueLogHandler(logging.Handler):
    """어느 스레드의 로그든 이벤트 큐로 넘긴다 (상세 traceback 은 파일 로그에만)."""

    def __init__(self, q: queue.Queue):
        super().__init__(logging.INFO)
        self.q = q

    def emit(self, record: logging.LogRecord):
        try:
            text = f"{time.strftime('%H:%M:%S', time.localtime(record.created))}  {record.getMessage()}"
            self.q.put_nowait(LogEvent(record.levelno, text))
        except Exception:
            self.handleError(record)


def parse_date(text: str) -> date:
    s = text.strip().replace(".", "-").replace("/", "-")
    if len(s) == 8 and s.isdigit():
        s = f"{s[:4]}-{s[4:6]}-{s[6:]}"
    return date.fromisoformat(s)


def _safe_needs_date(path: str) -> bool:
    try:
        return needs_date(path)
    except Exception:
        return False


def months_ago(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 - n, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def last_available_day() -> date:
    """당일 데이터는 다음 날 아침에 제공되므로 기본 종료일은 어제."""
    return date.today() - timedelta(days=1)


def _hms(sec: float) -> str:
    sec = int(max(sec, 0))
    return f"{sec // 3600:d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


class App(tk.Tk):
    POLL_MS = 100
    MAX_LOG_LINES = 3000
    TREE_COLS = (("title", "API", 220), ("table", "테이블", 190), ("planned", "대상일", 60),
                 ("already", "기수집", 60), ("saved", "완료", 60), ("empty", "휴장", 50),
                 ("errors", "오류", 50), ("rows", "처리 행", 100), ("state", "상태", 110))

    def __init__(self):
        super().__init__()
        self.title("KRX Open API → PostgreSQL 수집기")
        self._scale = self.winfo_fpixels("1i") / 96.0
        self.geometry(f"{int(1140 * self._scale)}x{int(880 * self._scale)}")
        self.minsize(int(980 * self._scale), int(700 * self._scale))
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
            tkfont.nametofont(name).configure(family=FONT, size=9)
        ttk.Style(self).configure("Treeview", rowheight=int(22 * self._scale))

        self.settings = Settings.load()
        self.events: queue.Queue = queue.Queue()
        self.job: CollectJob | None = None
        self._job_t0 = 0.0
        self._log_handler = _QueueLogHandler(self.events)
        log.addHandler(self._log_handler)

        self._build()
        self._apply_settings()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(self.POLL_MS, self._poll)

    def report_callback_exception(self, exc, val, tb):
        # pythonw 에는 콘솔이 없어 기본 동작(stderr 출력)으로는 오류가 사라진다 → 로그 창·파일로
        log.error("화면 처리 오류: %s", val, exc_info=(exc, val, tb))

    # ── 화면 구성 ─────────────────────────────────────────────
    def _build(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(5, weight=1)
        for row, frame in enumerate((self._build_conn(), self._build_period(), self._build_apis(),
                                     self._build_run(), self._build_progress())):
            frame.grid(row=row, column=0, sticky="ew", padx=8, pady=(6, 0))
        self._build_output().grid(row=5, column=0, sticky="nsew", padx=8, pady=6)

    def _build_conn(self) -> ttk.Frame:
        f = ttk.LabelFrame(self, text="연결", padding=(8, 4))
        self.v_key = tk.StringVar()
        self.v_show = tk.BooleanVar(value=False)
        ttk.Label(f, text="KRX AUTH_KEY").grid(row=0, column=0, sticky="w")
        self.e_key = ttk.Entry(f, textvariable=self.v_key, show="●", width=60)
        self.e_key.grid(row=0, column=1, columnspan=9, sticky="w", padx=4)
        ttk.Checkbutton(f, text="표시", variable=self.v_show,
                        command=lambda: self.e_key.configure(show="" if self.v_show.get() else "●")
                        ).grid(row=0, column=10, sticky="w")

        self.v_host, self.v_port, self.v_user, self.v_pw, self.v_db = (tk.StringVar() for _ in range(5))
        ttk.Label(f, text="PostgreSQL").grid(row=1, column=0, sticky="w", pady=(4, 0))
        col = 1
        for label, var, width, show in (("호스트", self.v_host, 14, ""), ("포트", self.v_port, 6, ""),
                                        ("사용자", self.v_user, 10, ""), ("비밀번호", self.v_pw, 10, "●"),
                                        ("DB", self.v_db, 12, "")):
            ttk.Label(f, text=label).grid(row=1, column=col, sticky="e", padx=(8 if col > 1 else 4, 2), pady=(4, 0))
            ttk.Entry(f, textvariable=var, width=width, show=show).grid(row=1, column=col + 1, sticky="w", pady=(4, 0))
            col += 2
        ttk.Button(f, text="연결 테스트", command=self._test_db).grid(row=1, column=col, padx=(12, 2), pady=(4, 0))
        ttk.Button(f, text="DB 현황", command=self._db_stats).grid(row=1, column=col + 1, padx=2, pady=(4, 0))
        # 둘째 줄 끝에 두면 최소 창 너비에서 잘리므로 첫 줄의 빈 자리(두 버튼 위)에 둔다
        ttk.Button(f, text="파일 가져오기(기본정보·금투협)…", command=self._import_master).grid(
            row=0, column=col, columnspan=2, sticky="ew", padx=(12, 2))
        return f

    def _build_period(self) -> ttk.Frame:
        f = ttk.LabelFrame(self, text="수집 기간 (기준일)", padding=(8, 4))
        self.v_start, self.v_end = tk.StringVar(), tk.StringVar()
        ttk.Label(f, text="시작일").pack(side="left")
        ttk.Entry(f, textvariable=self.v_start, width=12).pack(side="left", padx=4)
        ttk.Label(f, text="~  종료일").pack(side="left")
        ttk.Entry(f, textvariable=self.v_end, width=12).pack(side="left", padx=(4, 14))
        quick = (("1주", lambda e: e - timedelta(days=6)), ("1개월", lambda e: months_ago(e, 1)),
                 ("3개월", lambda e: months_ago(e, 3)), ("1년", lambda e: months_ago(e, 12)),
                 ("올해", lambda e: date(e.year, 1, 1)), ("전체", lambda e: DEFAULT_SINCE))
        for text, fn in quick:
            ttk.Button(f, text=text, width=6, command=lambda fn=fn: self._quick(fn)).pack(side="left", padx=1)
        self.l_days = ttk.Label(f, foreground="#555")
        self.l_days.pack(side="left", padx=14)
        for v in (self.v_start, self.v_end):
            v.trace_add("write", lambda *_: self._update_estimate())
        return f

    def _build_apis(self) -> ttk.Frame:
        f = ttk.LabelFrame(self, text="수집 API", padding=(8, 4))
        self.v_api = {s.api_id: tk.BooleanVar(value=True) for s in SPECS}
        groups = {}
        for i, (cat, name) in enumerate(CATEGORIES.items()):
            g = ttk.LabelFrame(f, text=name, padding=(6, 2))
            g.grid(row=i // 3, column=i % 3, sticky="nsew", padx=3, pady=2)
            groups[cat] = g
        for c in range(3):
            f.columnconfigure(c, weight=1)
        for spec in SPECS:
            text = spec.title + (f"  ({spec.since:%Y-%m-%d}~)" if spec.since != DEFAULT_SINCE else "")
            ttk.Checkbutton(groups[spec.category], text=text, variable=self.v_api[spec.api_id],
                            command=self._update_estimate).pack(anchor="w")
        btns = ttk.Frame(f)
        btns.grid(row=0, column=3, rowspan=2, sticky="n", padx=(6, 0))
        ttk.Button(btns, text="전체 선택", command=lambda: self._select_all(True)).pack(fill="x", pady=1)
        ttk.Button(btns, text="전체 해제", command=lambda: self._select_all(False)).pack(fill="x", pady=1)
        return f

    def _build_run(self) -> ttk.Frame:
        f = ttk.Frame(self)
        self.v_workers = tk.StringVar()
        self.v_rate = tk.StringVar()
        self.v_weekend = tk.BooleanVar(value=True)
        self.v_skip = tk.BooleanVar(value=True)
        ttk.Label(f, text="동시 요청(스레드)").pack(side="left")
        ttk.Spinbox(f, from_=1, to=16, textvariable=self.v_workers, width=4).pack(side="left", padx=(4, 14))
        ttk.Label(f, text="초당 최대 요청").pack(side="left")
        ttk.Spinbox(f, from_=1, to=50, textvariable=self.v_rate, width=5).pack(side="left", padx=(4, 14))
        ttk.Checkbutton(f, text="주말 제외", variable=self.v_weekend,
                        command=self._update_estimate).pack(side="left", padx=4)
        ttk.Checkbutton(f, text="이미 수집한 날짜 건너뛰기", variable=self.v_skip).pack(side="left", padx=4)
        self.b_stop = ttk.Button(f, text="■ 중지", command=self._stop, state="disabled", width=10)
        self.b_stop.pack(side="right")
        self.b_start = ttk.Button(f, text="▶ 수집 시작", command=self._start, width=14)
        self.b_start.pack(side="right", padx=6)
        return f

    def _build_progress(self) -> ttk.Frame:
        f = ttk.Frame(self)
        self.pb = ttk.Progressbar(f, mode="determinate", maximum=1)
        self.pb.pack(fill="x")
        self.l_status = ttk.Label(f, text="대기")
        self.l_status.pack(anchor="w", pady=(2, 0))
        return f

    def _build_output(self) -> ttk.PanedWindow:
        pw = ttk.PanedWindow(self, orient="vertical")
        tf = ttk.Frame(pw)
        self.tree = ttk.Treeview(tf, columns=[c[0] for c in self.TREE_COLS], show="headings", height=11)
        for key, text, width in self.TREE_COLS:
            self.tree.heading(key, text=text)
            self.tree.column(key, width=int(width * self._scale), stretch=key in ("title", "table"),
                             anchor="w" if key in ("title", "table", "state") else "e")
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for tag, color in (("done", "#1a7f37"), ("error", "#cf222e"), ("blocked", "#bc4c00"),
                           ("running", "#0969da"), ("idle", "#888888")):
            self.tree.tag_configure(tag, foreground=color)
        for spec in SPECS:
            self.tree.insert("", "end", iid=spec.api_id, values=(spec.title, spec.table, *[""] * 7))

        self.txt = ScrolledText(pw, height=10, wrap="word", font=(FONT, 9), state="disabled")
        self.txt.tag_configure("warn", foreground="#9a6700")
        self.txt.tag_configure("error", foreground="#cf222e")
        pw.add(tf, weight=3)
        pw.add(self.txt, weight=2)
        return pw

    # ── 설정 ↔ 위젯 ───────────────────────────────────────────
    def _apply_settings(self):
        s = self.settings
        self.v_key.set(s.auth_key)
        self.v_host.set(s.db.host)
        self.v_port.set(str(s.db.port))
        self.v_user.set(s.db.user)
        self.v_pw.set(s.db.password)
        self.v_db.set(s.db.database)
        end = last_available_day()
        self.v_start.set(s.start or (end - timedelta(days=6)).isoformat())
        self.v_end.set(s.end or end.isoformat())
        for api_id, var in self.v_api.items():
            var.set(api_id in s.api_ids)
        self.v_workers.set(str(s.workers))
        self.v_rate.set(f"{s.per_sec:g}")
        self.v_weekend.set(s.skip_weekends)
        self.v_skip.set(s.skip_done)
        self._update_estimate()

    def _db_cfg(self) -> DbConfig:
        return DbConfig(host=self.v_host.get().strip() or "localhost", port=int(self.v_port.get() or 5432),
                        user=self.v_user.get().strip(), password=self.v_pw.get(), database=self.v_db.get().strip())

    def _selected(self) -> list[str]:
        return [s.api_id for s in SPECS if self.v_api[s.api_id].get()]

    def _read_settings(self) -> Settings:
        """위젯 값 → Settings (숫자 형식이 틀리면 ValueError)."""
        return Settings(auth_key=self.v_key.get().strip(), db=self._db_cfg(),
                        start=self.v_start.get().strip(), end=self.v_end.get().strip(), api_ids=self._selected(),
                        workers=int(self.v_workers.get()), per_sec=float(self.v_rate.get()),
                        skip_weekends=self.v_weekend.get(), skip_done=self.v_skip.get())

    def _save_quietly(self):
        try:
            self._read_settings().save()
        except (ValueError, OSError) as e:
            log.warning("설정 저장 실패: %s", e)

    def _quick(self, fn):
        end = last_available_day()
        self.v_end.set(end.isoformat())
        self.v_start.set(fn(end).isoformat())

    def _select_all(self, on: bool):
        for v in self.v_api.values():
            v.set(on)
        self._update_estimate()

    def _update_estimate(self):
        try:
            start, end = parse_date(self.v_start.get()), parse_date(self.v_end.get())
        except ValueError:
            self.l_days.configure(text="날짜 형식: YYYY-MM-DD 또는 YYYYMMDD")
            return
        if start > end:
            self.l_days.configure(text="시작일이 종료일보다 늦습니다")
            return
        n = len(weekdays(start, min(end, date.today()), self.v_weekend.get()))
        k = len(self._selected())
        self.l_days.configure(text=f"{'평일' if self.v_weekend.get() else '전체'} {n:,}일 × API {k}개"
                                   f" → 최대 {n * k:,}회 호출 (휴장일·기수집 제외 전)")

    # ── 수집 실행 ─────────────────────────────────────────────
    def _start(self):
        if self.job and self.job.running:
            return
        try:
            s = self._read_settings()
            start, end = parse_date(s.start), parse_date(s.end)
        except ValueError as e:
            messagebox.showerror("입력 오류", f"입력값을 확인하세요.\n{e}", parent=self)
            return
        problem = ("KRX AUTH_KEY 를 입력하세요." if not s.auth_key else
                   "시작일이 종료일보다 늦습니다." if start > end else
                   "수집할 API 를 하나 이상 선택하세요." if not s.api_ids else "")
        if problem:
            messagebox.showwarning("확인", problem, parent=self)
            return
        try:
            s.save()
        except OSError as e:
            log.warning("설정 저장 실패: %s", e)
        self.settings = s
        opts = JobOptions(start, end, tuple(s.api_ids), workers=max(1, min(16, s.workers)),
                          per_sec=max(0.5, s.per_sec), skip_weekends=s.skip_weekends, skip_done=s.skip_done)
        for spec in SPECS:
            self.tree.item(spec.api_id, values=(spec.title, spec.table, *[""] * 6,
                                                "대기" if spec.api_id in s.api_ids else "-"), tags=("idle",))
        self.pb.configure(value=0, maximum=1)
        self.l_status.configure(text="준비 중…")
        log.info("수집 시작: %s ~ %s, API %d개, 동시 요청 %d, 초당 %g회", start, end, len(opts.api_ids),
                 opts.workers, opts.per_sec)
        self.job = CollectJob(opts, s.auth_key, s.db, self.events)
        self._job_t0 = time.perf_counter()
        self._set_running(True)
        self.job.start()

    def _stop(self):
        if self.job and self.job.running:
            self.job.stop()
            self.b_stop.configure(state="disabled")
            self.l_status.configure(text=self.l_status.cget("text") + "  · 중지 중…")

    def _set_running(self, running: bool):
        self.b_start.configure(state="disabled" if running else "normal")
        self.b_stop.configure(state="normal" if running else "disabled")

    # ── 이벤트 처리 (UI 스레드) ───────────────────────────────
    def _poll(self):
        try:
            for _ in range(2000):
                self._dispatch(self.events.get_nowait())
        except queue.Empty:
            pass
        finally:
            self.after(self.POLL_MS, self._poll)

    def _dispatch(self, ev):
        if isinstance(ev, LogEvent):
            self._append_log(ev)
        elif isinstance(ev, ProgressEvent):
            for api_id, st in ev.stats.items():
                self._update_row(api_id, st)
            self.pb.configure(value=ev.processed)
            elapsed = time.perf_counter() - self._job_t0
            rate = ev.processed / elapsed if elapsed > 0 else 0
            eta = (ev.total - ev.processed) / rate if rate > 0 else 0
            pct = ev.processed / ev.total * 100 if ev.total else 100
            self.l_status.configure(
                text=f"진행 {ev.processed:,} / {ev.total:,} ({pct:.1f}%)  ·  처리 {ev.rows:,}행  ·  "
                     f"API 호출 {ev.calls:,}회  ·  {rate:.1f}건/초  ·  경과 {_hms(elapsed)}  ·  남은 시간 {_hms(eta)}")
        elif isinstance(ev, PlanEvent):
            self.pb.configure(maximum=max(ev.total, 1), value=0)
            for api_id, st in ev.stats.items():
                self._update_row(api_id, st)
            self.l_status.configure(text=f"호출 대상 {ev.total:,}건")
        elif isinstance(ev, FinishedEvent):
            self._on_finished(ev)
        elif callable(ev):
            ev()

    def _update_row(self, api_id: str, st: ApiStats):
        state = st.state
        tag = ("blocked" if st.skipped else "error" if st.errors else
               "done" if state.startswith("완료") else "running" if state == "진행중" else "idle")
        self.tree.item(api_id, tags=(tag,), values=(
            st.title, st.table, f"{st.planned:,}", f"{st.already:,}", f"{st.saved:,}", f"{st.empty:,}",
            f"{st.errors:,}", f"{st.rows:,}", state))

    def _on_finished(self, ev: FinishedEvent):
        self._set_running(False)
        head = "실패" if ev.error else "중지됨" if ev.cancelled else "완료"
        self.l_status.configure(text=f"{head}: 처리 {ev.processed:,} / {ev.total:,}건 · {ev.rows:,}행 · "
                                     f"API 호출 {ev.calls:,}회 · 소요 {_hms(ev.elapsed)}")
        log.info("수집 %s — 처리 %s/%s건, %s행, API 호출 %s회, 소요 %s", head, f"{ev.processed:,}",
                 f"{ev.total:,}", f"{ev.rows:,}", f"{ev.calls:,}", _hms(ev.elapsed))
        if ev.error:
            messagebox.showerror("수집 중단", ev.error, parent=self)

    def _append_log(self, ev: LogEvent):
        t = self.txt
        t.configure(state="normal")
        tag = "error" if ev.level >= logging.ERROR else "warn" if ev.level >= logging.WARNING else ""
        t.insert("end", ev.text + "\n", tag)
        lines = int(t.index("end-1c").split(".")[0])
        if lines > self.MAX_LOG_LINES:
            t.delete("1.0", f"{lines - self.MAX_LOG_LINES}.0")
        t.configure(state="disabled")
        t.see("end")

    # ── DB 도구 (백그라운드 스레드) ──────────────────────────
    def _test_db(self):
        try:
            cfg = self._db_cfg()
        except ValueError as e:
            messagebox.showerror("입력 오류", str(e), parent=self)
            return

        def work():
            try:
                version = ensure_database(cfg)
                Repository(cfg).open().close()
            except Exception as e:
                log.error("PostgreSQL 연결 실패: %s", e)
                self.events.put(lambda e=e: messagebox.showerror("연결 테스트", f"연결 실패\n{e}", parent=self))
                return
            log.info("PostgreSQL 연결 성공: 버전 %s, DB `%s`", version, cfg.database)
            self.events.put(lambda: messagebox.showinfo(
                "연결 테스트", f"연결 성공\nPostgreSQL {version}\nDB: {cfg.database}", parent=self))

        threading.Thread(target=work, name="db-test", daemon=True).start()

    def _db_stats(self):
        try:
            cfg = self._db_cfg()
        except ValueError as e:
            messagebox.showerror("입력 오류", str(e), parent=self)
            return

        def work():
            try:
                repo = Repository(cfg).open()
                try:
                    stats = repo.table_stats((*SPECS, *FILE_SPECS))
                finally:
                    repo.close()
            except Exception as e:
                log.error("DB 현황 조회 실패: %s", e)
                return
            log.info("── DB 현황: %s ──", cfg.database)
            for spec, n, lo, hi, days in stats:
                if n < 0:
                    log.info("  %s : 테이블 없음 (%s)", spec.table, spec.title)
                else:
                    log.info("  %s : %s행, 기준일 %s ~ %s (%s일) — %s", spec.table, f"{n:,}", lo or "-", hi or "-",
                             f"{days:,}", spec.title)

        threading.Thread(target=work, name="db-stats", daemon=True).start()

    def _import_master(self):
        """직접 받은 파일들 → 테이블 (열 제목으로 종류 판별, 여러 개 한 번에).
        KRX 정보데이터시스템 ETF·채권 전종목 기본정보(xlsx/csv), 금투협 채권 일자별 거래현황·기관간RP중개매매내역(xls)."""
        try:
            cfg = self._db_cfg()
        except ValueError as e:
            messagebox.showerror("입력 오류", str(e), parent=self)
            return
        downloads = Path.home() / "Downloads"
        paths = filedialog.askopenfilenames(
            parent=self, title="가져올 파일 선택 (여러 개 가능)",
            initialdir=downloads if downloads.is_dir() else None,
            filetypes=[("엑셀·CSV", "*.xls *.xlsx *.csv"), ("모든 파일", "*.*")])
        if not paths:
            return
        # 날짜가 없는 파일(채권 시가평가 기준수익률)은 기준일을 물어본다
        dates: dict[str, date] = {}
        for path in paths:
            try:
                ask = needs_date(path)
            except Exception:
                continue  # 알 수 없는 파일은 아래에서 오류로 알림
            if not ask:
                continue
            default = file_date(Path(path))
            while default.weekday() >= 5:
                default -= timedelta(days=1)
            text = simpledialog.askstring(
                "기준일 지정", f"{Path(path).name}\n파일에 날짜가 없습니다. 기준일(YYYY-MM-DD)을 입력하세요.",
                initialvalue=default.isoformat(), parent=self)
            if text is None:
                log.info("기준일을 입력하지 않아 건너뜀: %s", Path(path).name)
                continue
            try:
                dates[path] = parse_date(text)
            except ValueError:
                messagebox.showerror("기준일 지정", f"날짜 형식이 아닙니다: {text}", parent=self)
                return
        paths = [p for p in paths if p in dates or not _safe_needs_date(p)]
        if not paths:
            return

        def work():
            lines, errors = [], []
            for path in paths:
                name = Path(path).name
                try:
                    res = import_file(path, cfg, dates.get(path))
                except Exception as e:
                    log.error("파일 가져오기 실패 (%s): %s", name, e)
                    errors.append(f"{name}: {e}")
                    continue
                title = res.spec.title.split(" (")[0]
                if res.first is not None:
                    span = str(res.first) if res.days == 1 else f"{res.first}~{res.as_of}, {res.days}일"
                    msg = f"{title}: {res.rows:,}행 ({span}) → {res.spec.table}"
                else:
                    msg = f"{title}: {res.rows:,}종목 (기준일 {res.as_of}) → {res.spec.table}"
                log.info("%s — %s", msg, name)
                lines.append(msg)
            text = "\n".join(lines + (["", "실패:"] + errors if errors else []))
            show = messagebox.showwarning if errors else messagebox.showinfo
            self.events.put(lambda: show("파일 가져오기", text, parent=self))

        log.info("파일 %d개 가져오는 중...", len(paths))
        threading.Thread(target=work, name="import-file", daemon=True).start()

    # ── 종료 ─────────────────────────────────────────────────
    def _on_close(self):
        if self.job and self.job.running:
            if not messagebox.askyesno("종료", "수집 중입니다. 중지하고 종료할까요?\n(이미 받은 데이터는 저장됩니다)",
                                       parent=self):
                return
            self.job.stop()
            self._close_when_idle(time.monotonic() + 60)
            return
        self._close()

    def _close_when_idle(self, deadline: float):
        if self.job and self.job.running and time.monotonic() < deadline:
            self.after(200, lambda: self._close_when_idle(deadline))
            return
        self._close()

    def _close(self):
        self._save_quietly()
        log.removeHandler(self._log_handler)
        self.destroy()


def main():
    try:  # 고해상도 모니터에서 글자가 흐려지지 않도록
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    App().mainloop()
