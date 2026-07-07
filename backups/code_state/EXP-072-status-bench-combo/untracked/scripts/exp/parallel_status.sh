#!/usr/bin/env bash
# parallel_status.sh — 병렬로 실행 중인 배틀 실험의 현황을 한눈에 출력.
#
# 각 local_1v1 프로세스에 대해: PID · worktree(CWD) · EXP(log_dir) · 진행도
# (html 수) · 터미널 로그 tail · 시스템 자원을 보여준다.
#
# 사용법:
#   ./scripts/exp/parallel_status.sh                # 전체 현황
#   ./scripts/exp/parallel_status.sh --watch        # 15초 간격 자동 새로고침
#   ./scripts/exp/parallel_status.sh --watch 30     # 30초 간격
set -euo pipefail

INTERVAL=15
WATCH=0
if [ "${1:-}" = "--watch" ]; then
  WATCH=1; [ "${2:-}" =~ ^[0-9]+$ ] && INTERVAL="$2"
fi

render() {
  clear 2>/dev/null || true
  echo "============================================================"
  echo "  PARALLEL EXPERIMENT STATUS  $(date '+%H:%M:%S')"
  echo "============================================================"
  echo ""

  # Showdown 서버 (공유 자원) 확인
  if pgrep -f "pokemon-showdown start" >/dev/null 2>&1; then
    echo "Showdown server (port 8000): RUNNING"
  else
    echo "Showdown server (port 8000): !! NOT RUNNING — 배틀이 조용히 실패함"
  fi
  echo ""

  # 각 배틀 프로세스 현황 (실제 python 프로세스만 — bash -c wrapper 제외)
  local pids
  pids=$(pgrep -f "bin/python.*local_1v1" 2>/dev/null || true)
  if [ -z "$pids" ]; then
    echo "No battle processes running."
  else
    printf "%-7s %-10s %-32s %-12s %s\n" "PID" "ELAPSED" "WORKTREE" "EXP/LOG_DIR" "PROGRESS"
    printf "%-7s %-10s %-32s %-12s %s\n" "---" "-------" "--------" "-----------" "--------"
    for pid in $pids; do
      # bash -c wrapper 도 cmdline 에 python 을 포함하므로, 실제 python
      # 실행 파일(comm=python)인 프로세스만 표시.
      [ "$(cat /proc/$pid/comm 2>/dev/null || echo '?')" = "python" ] || continue
      # /proc/PID/cmdline 에서 --log_dir 추출
      local cmdline logdir expname cwd wt elapsed
      cmdline="$(tr '\0' ' ' < /proc/$pid/cmdline 2>/dev/null || echo '')"
      [ -z "$cmdline" ] && continue
      logdir="$(echo "$cmdline" | grep -oP -- '--log_dir \K[^ ]+' || echo '?')"
      expname="$(basename "$(dirname "${logdir:?x}")" 2>/dev/null || echo '?')"
      cwd="$(readlink /proc/$pid/cwd 2>/dev/null || echo '?')"
      # worktree 이름만 표시 (메인이면 'main')
      if [[ "$cwd" == */.claude/worktrees/* ]]; then
        wt="$(basename "$cwd")"
      else
        wt="main"
      fi
      elapsed="$(ps -o etime= -p "$pid" 2>/dev/null | tr -d ' ' || echo '?')"
      # 진행도: log_dir 내 파일 수
      local n target
      if [ "$logdir" != "?" ] && [ -d "$logdir" ]; then
        n="$(find "$logdir" -name '*.html' 2>/dev/null | wc -l | tr -d ' ')"
        target="$(echo "$cmdline" | grep -oP -- '--N \K[0-9]+' || echo '?')"
        printf "%-7s %-10s %-32s %-12s %s\n" "$pid" "$elapsed" "$wt" "$expname" "${n}/${target}"
      else
        printf "%-7s %-10s %-32s %-12s %s\n" "$pid" "$elapsed" "$wt" "$expname" "?"
      fi
    done
  fi
  echo ""

  # 시스템 자원
  echo "--- system load ---"
  uptime 2>/dev/null | sed 's/^/  /' || true
  echo "  memory: $(free -h 2>/dev/null | awk '/^Mem:/ {print $3 " used / " $2 " total"}')"
  # oracle worker 프로세스 (각 배틀 프로세스당 1개)
  local nw
  nw=$(pgrep -f "oracle-worker.js" 2>/dev/null | wc -l | tr -d ' ')
  echo "  oracle workers: $nw (배틀 프로세스당 1개)"
}

if [ "$WATCH" = "1" ]; then
  while true; do render; sleep "$INTERVAL"; done
else
  render
fi
