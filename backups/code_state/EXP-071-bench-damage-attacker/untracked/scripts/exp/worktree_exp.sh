#!/usr/bin/env bash
# worktree_exp.sh — 병렬 code-change ablation 을 위한 git worktree 수명주기 헬퍼.
#
# 각 worktree 는 독립된 코드 상태(dirty/commit/branch)를 가지면서도, 공통 gitignore
# 자원(.venv · pokemon-showdown 빌드 · .temp 실험 데이터 · .env / 비밀값)은 메인
# repo 의 것을 심볼릭 링크로 공유한다. → 코드만 격리, 환경은 공유 (Docker 대비
# .venv(7.6G)·Showdown 빌드(474M) 재구성 비용 0).
#
# 사용법:
#   ./scripts/exp/worktree_exp.sh create <EXP-NNN-name> [--commit <hash>] [--branch <name>]
#   ./scripts/exp/worktree_exp.sh remove <EXP-NNN-name>
#   ./scripts/exp/worktree_exp.sh list
#   ./scripts/exp/worktree_exp.sh help
#
# create 후: cd 로 worktree 진입 → 코드 1개 변경 → battle 명령 실행.
# 상세: docs/architecture/parallel-experiments.md
set -euo pipefail

# --- 메인 repo 루트 감지 (worktree 안에서 호출돼도 메인을 찾는다) -----------
MAIN="$(git -C "$(git rev-parse --show-toplevel 2>/dev/null || echo /workspace)" rev-parse --path-format=absolute --show-toplevel 2>/dev/null || echo /workspace)"
# 메인 repo = worktree 들이 매달린 공통 .git 를 가진 최상위. .claude/worktrees 가
# 있는 쪽이 메인이다.
if [ ! -d "$MAIN/.claude/worktrees" ]; then
  # MAIN 자체가 worktree 일 수 있으니 git common-dir 기반으로 메인을 역추적
  COMMON_DIR="$(git rev-parse --git-common-dir 2>/dev/null || true)"
  if [ -n "$COMMON_DIR" ]; then
    MAIN="$(cd "$COMMON_DIR/.." && pwd)"
  fi
fi
WTROOT="$MAIN/.claude/worktrees"

# 심볼릭 링크로 메인과 공유할 gitignore 자원 목록 (존재하는 것만 링크)
# damage-calc: @smogon/calc 전체가 gitignored (source + npm build 산물 dist/).
#   worktree checkout 에는 없으므로 메인의 빌드 포함 디렉토리를 통째로 공유
#   (pokemon-showdown 빌드 공유와 동일 패턴 — calc oracle 이 dist/index.js 필요).
LINK_RESOURCES=(.venv pokemon-showdown damage-calc .temp .env passwords.json passwords_vgc.json node_modules)

usage() {
  sed -n '2,20p' "$0"
  exit "${1:-0}"
}

cmd_create() {
  local name="${1:-}"
  [ -z "$name" ] && { echo "ERROR: create needs <EXP-NNN-name>" >&2; usage 1; }
  shift || true

  local commit="" branch=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --commit) commit="$2"; shift 2 ;;
      --branch) branch="$2"; shift 2 ;;
      *) echo "ERROR: unknown option $1" >&2; usage 1 ;;
    esac
  done

  local wt="$WTROOT/$name"
  if [ -e "$wt" ]; then
    echo "ERROR: worktree already exists at $wt" >&2
    echo "  (제거하려면: $0 remove $name)" >&2
    exit 1
  fi
  mkdir -p "$WTROOT"

  # worktree 생성. 기본은 HEAD 에서 분기(detach) — baseline 코드 상태로 시작.
  local ref="HEAD"
  [ -n "$commit" ] && ref="$commit"
  if [ -n "$branch" ]; then
    echo ">> git worktree add -b worktree-$name $wt $branch"
    git worktree add -b "worktree-$name" "$wt" "$branch"
  else
    echo ">> git worktree add --detach $wt $ref"
    git worktree add --detach "$wt" "$ref"
  fi

  # 공유 자원 심볼릭 링크 (이미 git checkout 으로 생긴 tracked 파일은 건너뜀)
  echo ">> linking shared resources from main ($MAIN):"
  for r in "${LINK_RESOURCES[@]}"; do
    # worktree 안에 이미 있으면 (tracked checkout 등) 덮어쓰지 않는다
    if [ -e "$wt/$r" ]; then
      echo "   - $r : exists in worktree (skip)"
      continue
    fi
    if [ -e "$MAIN/$r" ]; then
      ln -s "$MAIN/$r" "$wt/$r"
      echo "   - $r : linked -> $MAIN/$r"
    fi
  done

  echo ""
  echo "====================================================================="
  echo "  worktree ready: $wt"
  echo "====================================================================="
  echo "  cd $wt"
  echo "  # 1. 코드 1개 변경 (§0-4 변경 1개 원칙)"
  echo "  # 2. smoke:  uv run python scripts/battles/local_1v1_langchain.py \\"
  echo "  #            --player_name pokechamp --player_prompt_algo react \\"
  echo "  #            --player_backend ollama/glm-5.1:cloud --opponent_name abyssal \\"
  echo "  #            --N 1 --battle_format gen9ou --temperature 0.3 --seed 42 \\"
  echo "  #            --max_tokens 65536 --team_mode fixed \\"
  echo "  #            --team_manifest .temp/experiments/fixed-baselines/manifests/dynamic-v2.json \\"
  echo "  #            --enable_showdown_oracle --enable_llm_lead_selection \\"
  echo "  #            --log_dir .temp/experiments/active/$name/battle_log"
  echo "  # 3. 본측정: --N 30 (smoke 통과 후)"
  echo "  # .temp 는 메인과 심볼릭 링크 → 로그/EXP 인덱스 중앙 집중 유지"
  echo "====================================================================="
}

cmd_remove() {
  local name="${1:-}"
  [ -z "$name" ] && { echo "ERROR: remove needs <EXP-NNN-name>" >&2; usage 1; }
  local wt="$WTROOT/$name"
  if [ ! -e "$wt" ]; then
    echo "ERROR: no worktree at $wt" >&2; exit 1; fi
  echo ">> git worktree remove $wt"
  git worktree remove "$wt" --force || rm -rf "$wt"
  # 분기 브랜치 정리( detach 모드면 해당 없음)
  git branch -D "worktree-$name" 2>/dev/null || true
  git worktree prune
  echo "  removed: $wt"
}

cmd_list() {
  echo "worktrees under $WTROOT :"
  git worktree list | sed 's/^/  /'
  echo ""
  echo "active battle processes:"
  if pgrep -af "local_1v1" >/dev/null 2>&1; then
    pgrep -af "local_1v1" | grep -v pgrep | sed 's/^/  /'
  else
    echo "  (none running)"
  fi
}

case "${1:-help}" in
  create) shift; cmd_create "$@" ;;
  remove) shift; cmd_remove "$@" ;;
  list)   cmd_list ;;
  help|-h|--help) usage 0 ;;
  *) echo "ERROR: unknown command '$1'" >&2; usage 1 ;;
esac
