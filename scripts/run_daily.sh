#!/usr/bin/env bash
# KRX Open API 일일 배치 래퍼 (Git Bash / Linux)
#
#   scripts/run_daily.sh                        # 어제까지 최근 7일 중 빠진 영업일
#   scripts/run_daily.sh 20261211               # 기준일 하루 (재수집·백필)
#   scripts/run_daily.sh 20261201 20261211      # 기간 백필
#
# - 중복 실행 차단: mkdir 원자적 lock + PID 기록 (죽은 PID 의 lock 은 회수)
# - 로그: logs/batch/krx_batch_<실행일>.log (UTF-8), 90일 지난 로그 삭제
# - 종료 코드: 0 성공(중복 실행 skip 포함) / 1 실패 / 2 인자 오류 — batch.py 코드를 그대로 전달
# - 환경변수: KRX_PYTHON (python 경로), KRX_LOOKBACK (기본 7), KRX_LOG_RETENTION_DAYS (기본 90)
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="$ROOT/logs/batch"
LOG="$LOG_DIR/krx_batch_$(date +%Y%m%d).log"
LOCK="$ROOT/logs/batch/.run_daily.lock"
PY="${KRX_PYTHON:-python}"
LOOKBACK="${KRX_LOOKBACK:-7}"
RETENTION="${KRX_LOG_RETENTION_DAYS:-90}"

mkdir -p "$LOG_DIR"

log() { printf '%s,000 [%s] wrapper: %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" "$2" | tee -a "$LOG"; }
trap 'rc=$?; log ERROR "line $LINENO: $BASH_COMMAND (rc=$rc)"' ERR

# ── 인자 ──
is_ymd() { [[ $1 =~ ^[0-9]{8}$ ]]; }
args=()
case $# in
  0) args=(--lookback "$LOOKBACK") ;;
  1) is_ymd "$1" || { log ERROR "기준일 형식 오류: $1 (YYYYMMDD)"; exit 2; }
     args=(--date "$1") ;;
  2) is_ymd "$1" && is_ymd "$2" || { log ERROR "기간 형식 오류: $1 $2 (YYYYMMDD YYYYMMDD)"; exit 2; }
     args=(--start "$1" --end "$2") ;;
  *) log ERROR "사용법: $0 [기준일 | 시작일 종료일]"; exit 2 ;;
esac

# ── 중복 실행 차단 ──
if ! mkdir "$LOCK" 2>/dev/null; then
  old_pid="$(cat "$LOCK/pid" 2>/dev/null || true)"
  if [[ -n $old_pid ]] && kill -0 "$old_pid" 2>/dev/null; then
    log WARNING "이전 배치(PID $old_pid)가 실행 중 — 이번 실행은 건너뜀"
    exit 0
  fi
  log WARNING "남은 lock 회수 (PID ${old_pid:-?} 없음)"
  rm -rf "$LOCK"
  mkdir "$LOCK"
fi
echo $$ > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT

# ── 실행 ──
export PYTHONIOENCODING=utf-8 PYTHONUTF8=1
log INFO "시작: $PY batch.py ${args[*]}"
cd "$ROOT"
set +e
"$PY" batch.py --log-file "$LOG" "${args[@]}"
code=$?
set -e
if (( code == 0 )); then log INFO "종료 코드 $code"; else log ERROR "종료 코드 $code"; fi

find "$LOG_DIR" -maxdepth 1 -name 'krx_batch_*.log' -mtime +"$RETENTION" -delete || true
exit "$code"
