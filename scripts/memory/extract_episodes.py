#!/usr/bin/env python3
"""오프라인 L4 episode 추출 CLI (Phase B).

종료된 run 디렉토리에서 결정적 ``BattleEpisode`` 후보를 추출해 검토 가능한
candidate store에 쓴다. 배틀을 실행하지 않고, tracked seed store
(``pokechamp/memory/seed/``)도 건드리지 않는다 — seed promotion은 Phase D
인간 승인 단계.

흐름
----
1. ``--run_dir``(battle_log) 의 ``experiment_*.json`` + ``memory/decisions.jsonl`` 로드.
2. ``decisions.jsonl`` 의 distinct ``battle_tag``(파일 순서) ↔ ``battles[]`` 위치
   인덱스 조인(불일치 시 구조 오류로 종료).
3. eval-manifest pairing 제외(``--exclude_mode pairing`` 기본).
4. per-decision snapshot oracle 재검증 + episode schema/model/format 호환성 게이트.
5. 통과 후보 → ``--out`` candidate store(``episodes.jsonl`` + ``quarantine.jsonl``
   + ``candidate_manifest.json``); 거부/누락 후보는 ``quarantine.jsonl``(사유 포함).
6. 동일 ``--run_dir`` 재추출 → 동일 episode hash(결정성).

사용법
------
::

    uv run python scripts/memory/extract_episodes.py \\
      --run_dir .temp/experiments/<EXP>/battle_log \\
      --out .temp/experiments/<EXP>/memory/candidates \\
      --eval_manifest .temp/experiments/fixed-baselines/manifests/dynamic-v2.json \\
      --exclude_mode pairing \\
      [--allowed_models ollama/glm-5.1:cloud] [--dry_run]

``--dry_run`` 은 파일을 쓰지 않고 후보/제외/거부 건수만 요약 출력한다.
"""

from __future__ import annotations

import argparse
import sys

from pokechamp.memory.extractor import extract_run


def _parse_models(raw: str) -> tuple[str, ...] | None:
    """쉼표 구분 모델 문자열 → tuple. 빈 값/미지정 → None(모델 게이트 비활성)."""
    if not raw:
        return None
    return tuple(m.strip() for m in raw.split(",") if m.strip())


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--run_dir",
        required=True,
        help="종료된 run의 battle_log 디렉토리 (experiment_*.json + memory/decisions.jsonl).",
    )
    ap.add_argument(
        "--out",
        default=None,
        help="candidate store 출력 디렉토리. 기본 = <run_dir>/memory/candidates.",
    )
    ap.add_argument(
        "--eval_manifest",
        default=None,
        help="fixed-team eval manifest. 해당 pairing battle은 학습 corpus에서 제외.",
    )
    ap.add_argument(
        "--exclude_mode",
        default="pairing",
        choices=("pairing", "team"),
        help="pairing(기본)=정확 매치업 제외; team=eval 팀 id 포함 매치업 전부 제외.",
    )
    ap.add_argument(
        "--allowed_models",
        default=None,
        help="쉼표 구분 백엔드 문자열(예: ollama/glm-5.1:cloud). 지정 시 해당 모델만 허용.",
    )
    ap.add_argument(
        "--dry_run",
        action="store_true",
        help="파일 미작성, 건수 요약만 출력.",
    )
    args = ap.parse_args()

    allowed_models = _parse_models(args.allowed_models) if args.allowed_models else None

    try:
        result = extract_run(
            args.run_dir,
            out_dir=args.out,
            eval_manifest=args.eval_manifest,
            exclude_mode=args.exclude_mode,
            allowed_models=allowed_models,
            dry_run=args.dry_run,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    m = result.candidate_manifest
    counts = m.get("counts", {}) if isinstance(m, dict) else {}
    this_run = m.get("this_run", {}) if isinstance(m, dict) else {}
    n_battles = this_run.get("total", 0)
    print(f"[extract] extractor={result.extractor_version} dry_run={result.dry_run}")
    print(f"  run_dir      : {result.run_dir}")
    print(f"  out_dir      : {result.out_dir}")
    print(f"  decisions    : {result.n_decisions} rows across {n_battles} battles")
    print(
        f"  this run    : extracted={len(result.episodes)} "
        f"excluded={len(result.excluded_battle_tags)} "
        f"quarantined={len(result.quarantined)}"
    )
    if counts:
        print(
            f"  cumulative  : extracted={counts.get('extracted', 0)} "
            f"excluded={counts.get('excluded', 0)} "
            f"quarantined={counts.get('quarantined', 0)} "
            f"total={counts.get('total', 0)}"
        )
    if result.excluded_battle_tags:
        print(f"  excluded tags: {result.excluded_battle_tags}")
    if result.quarantined:
        for q in result.quarantined:
            print(f"  quarantined : {q['battle_tag']} — {q['reason']}")
    if not result.dry_run and isinstance(m, dict):
        print(f"  store hash  : {m.get('candidate_store_hash', '')[:16]}")
    if result.episodes:
        print("  episodes    :")
        for ep in result.episodes:
            print(
                f"    {ep.episode_id}  {ep.matchup_key}  "
                f"won={ep.won} turns={ep.turns} decisions={ep.decision_count}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
