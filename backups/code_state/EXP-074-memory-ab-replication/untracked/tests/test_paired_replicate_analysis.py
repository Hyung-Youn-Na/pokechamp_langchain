import json
from pathlib import Path

import pytest

from pokechamp.memory.stores import compute_store_hash
from pokechamp.memory.models import BattleMemorySnapshot
from scripts.exp.analyze_paired_replicates import (
    AnalysisError,
    build_report,
    conditional_matchup_inference,
    exact_mcnemar_p,
    main,
)
from tests.memory_helpers import make_snapshot


MANIFEST_HASH = "sha256:manifest-hash"
COMMIT = "abc123def456"
SEEDS = (42, 7, 99)


def _memory_store(tmp_path: Path) -> tuple[Path, str]:
    store = tmp_path / "store"
    store.mkdir()
    (store / "episodes.jsonl").write_text("", encoding="utf-8")
    (store / "guides.json").write_text("{}\n", encoding="utf-8")
    (store / "skills.json").write_text("[]\n", encoding="utf-8")
    return store, compute_store_hash(str(store))


def _config(mode, seed, store, store_hash, player_indices, opponent_indices):
    return {
        "algorithm": "react",
        "backend": "ollama/glm-5.1:cloud",
        "player_name": "pokechamp",
        "opponent_name": "abyssal",
        "opponent_backend": "gemini-2.5-pro",
        "opponent_algorithm": "io",
        "battle_format": "gen9ou",
        "n_battles": len(player_indices),
        "seed": seed,
        "temperature": 0.3,
        "max_tokens": 65536,
        "max_tool_calls": 5,
        "enable_dynamic_flags": False,
        "enable_dynamic_calcs": False,
        "enable_showdown_oracle": True,
        "oracle_backend": "damagecalc",
        "enable_llm_lead_selection": True,
        "critic_backend": "",
        "preview_backend": "",
        "plan_reconcile": True,
        "team_mode": "fixed",
        "team_manifest": "manifest.json",
        "team_manifest_hash": MANIFEST_HASH,
        "teams": {
            "player": {"indices": player_indices},
            "opponent": {"indices": opponent_indices},
        },
        "memory_mode": mode,
        "memory_store": str(store) if mode == "read_only" else None,
        "memory_snapshot_hash": store_hash if mode == "read_only" else None,
        "memory_schema_version": 1 if mode == "read_only" else None,
        "llm_call_metric": "in_turn_graph_only_excludes_preview",
    }


def _write_run(
    root,
    label,
    mode,
    seed,
    outcomes,
    store,
    store_hash,
):
    condition = "read-only" if mode == "read_only" else "off"
    log_dir = root / f"{label}-{condition}" / "battle_log"
    log_dir.mkdir(parents=True)
    player_indices = [100 + index for index in range(len(outcomes))]
    opponent_indices = [200 + index for index in range(len(outcomes))]
    battles = []
    telemetry = []
    for index, won in enumerate(outcomes):
        tag = f"{label}-{condition}-battle-{index}"
        battles.append(
            {
                "battle_index": index,
                "battle_tag": tag,
                "outcome": "win" if won else "loss",
                "tied": False,
                "finished": True,
                "initiator": "player" if index % 2 else "opponent",
                "won": int(won),
                "turns": 10 + index,
                "prompt_tokens": 1000 + index,
                "completion_tokens": 100 + index,
                "llm_calls": 5 + index,
                "in_turn_graph_calls": 5 + index,
                "json_parse_failures": 0,
                "action_fallbacks": 0,
                "graph_invocation_errors": 0,
                "memory_retrieval_attempts": 1 if mode == "read_only" else 0,
                "memory_retrieval_errors": 0,
                "memory_telemetry_errors": 0,
                "elapsed_seconds": 20.0 + index,
                "player_team_idx": player_indices[index],
                "opponent_team_idx": opponent_indices[index],
                "memory": (
                    {"memory_decisions_total": 1} if mode == "read_only" else {}
                ),
                "preview_status": "llm_ok",
                "expected_player_team_fingerprint": "sha256:" + "a" * 64,
                "actual_player_team_fingerprint": "sha256:" + "a" * 64,
                "expected_opponent_team_fingerprint": "sha256:" + "b" * 64,
                "actual_opponent_team_fingerprint": "sha256:" + "b" * 64,
                "player_team_rejections": 0,
                "opponent_team_rejections": 0,
                "team_integrity_verified": True,
            }
        )
        if mode == "read_only":
            snapshot = make_snapshot(snapshot_id=f"snapshot-{tag}", battle_tag=tag)
            telemetry.append(
                {
                    "timestamp": snapshot.timestamp,
                    "battle_tag": tag,
                    "battle_format": snapshot.battle_format,
                    "turn": snapshot.turn,
                    "decision_index": snapshot.decision_index,
                    "decision_type": snapshot.decision_type,
                    "snapshot_id": snapshot.snapshot_id,
                    "snapshot_fingerprint": snapshot.fingerprint(),
                    "estimated_tokens": 50,
                    "retrieval_latency_ms": 0.25,
                    "failopen": False,
                    "retrieved_skill_ids": ["skill-a"],
                    "retrieved_episode_ids": [],
                    "guide_id": None,
                    "action_chosen": "move tackle",
                    "legal_action_count": len(snapshot.available_actions),
                    "snapshot": snapshot.to_dict(),
                }
            )
    replicate_index = int(label.rsplit("-", 1)[1])
    off_first = replicate_index % 2 == 1
    condition_rank = 0 if (mode == "off") == off_first else 1
    timestamp = (
        f"2026-07-13T{replicate_index - 1:02d}:"
        f"{1 + condition_rank * 2:02d}:00+00:00"
    )
    payload = {
        "result_schema_version": 2,
        "timestamp": timestamp,
        "script": "local_1v1_langchain",
        "config": _config(
            mode,
            seed,
            store,
            store_hash,
            player_indices,
            opponent_indices,
        ),
        "summary": {
            "wins": sum(outcomes),
            "n_battles": len(outcomes),
            "ties": 0,
            "unresolved": 0,
            "json_parse_failures": 0,
            "graph_invocation_errors": 0,
            "memory_failopen_count": 0,
            "memory_retrieval_attempts": len(telemetry),
            "memory_retrieval_errors": 0,
            "memory_telemetry_errors": 0,
            "memory_decisions_total": len(telemetry),
            "team_integrity_failures": 0,
            "team_rejections": 0,
            "total_time_seconds": round(
                sum(battle["elapsed_seconds"] for battle in battles), 1
            ),
        },
        "battles": battles,
        "meta": {
            "git_commit": COMMIT,
            "git_dirty": False,
            "git_dirty_files": [],
            "git_dirty_file_hashes": {},
            "dirty_patch_file": None,
            "argv": ["runner.py", "--oracle_backend", "damagecalc"],
            "repo_root": str(root.parent),
        },
    }
    result = log_dir / "experiment_synthetic.json"
    result.write_text(json.dumps(payload), encoding="utf-8")
    if telemetry:
        memory_dir = log_dir / "memory"
        memory_dir.mkdir()
        (memory_dir / "decisions.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in telemetry),
            encoding="utf-8",
        )
    return result


def _experiment(tmp_path):
    store, store_hash = _memory_store(tmp_path)
    root = tmp_path / "EXP-074-memory-ab-replication"
    patterns = [
        ([1, 0, 1, 0], [1, 1, 0, 0]),
        ([0, 0, 1, 1], [1, 0, 1, 0]),
        ([0, 0, 0, 0], [1, 1, 0, 0]),
    ]
    paths = {}
    for index, (seed, pattern) in enumerate(zip(SEEDS, patterns), start=1):
        label = f"rep-{index:02d}"
        paths[(label, "off")] = _write_run(
            root, label, "off", seed, pattern[0], store, store_hash
        )
        paths[(label, "read_only")] = _write_run(
            root, label, "read_only", seed, pattern[1], store, store_hash
        )
    return root, store_hash, paths


def _report(root, store_hash, samples=200):
    return build_report(
        root,
        expected_replicates=3,
        expected_battles=4,
        expected_manifest_hash=MANIFEST_HASH,
        expected_memory_hash=store_hash,
        expected_commit=COMMIT,
        expected_application_seeds=SEEDS,
        bootstrap_samples=samples,
        bootstrap_seed=123,
        max_token_regression_pct=5.0,
        max_call_regression_pct=5.0,
        max_time_regression_pct=10.0,
    )


def test_exact_mcnemar_known_value_and_no_discordance():
    assert exact_mcnemar_p(4, 6) == pytest.approx(0.75390625)
    assert exact_mcnemar_p(0, 0) == 1.0


def test_conditional_matchup_inference_is_deterministic_and_degenerate():
    positive = conditional_matchup_inference(
        [[1, 1], [1, 1], [1, 1]], samples=100, seed=7
    )
    assert positive["cluster_t_ci95_pp"] == pytest.approx([100.0, 100.0])
    assert positive["matchup_bootstrap_ci95_pp"] == pytest.approx([100.0, 100.0])
    assert positive == conditional_matchup_inference(
        [[1, 1], [1, 1], [1, 1]], samples=100, seed=7
    )


def test_build_report_validates_and_preserves_pair_table(tmp_path):
    root, store_hash, _ = _experiment(tmp_path)
    report = _report(root, store_hash)

    assert report["validation"] == {
        "status": "passed",
        "n_replicates": 3,
        "n_pairs": 12,
    }
    assert report["pooled"]["read_only_win_off_loss"] == 4
    assert report["pooled"]["read_only_loss_off_win"] == 2
    assert report["pooled"]["paired_delta_pp"] == pytest.approx(16.6667)
    assert "mcnemar_exact_p" not in report["pooled"]
    assert len(report["pair_table"]) == 4
    assert len(report["pooled"]["leave_one_replicate_out"]) == 3
    assert report["gates"]["global_default_on"] is False


def test_rejects_non_memory_config_difference(tmp_path):
    root, store_hash, paths = _experiment(tmp_path)
    path = paths[("rep-01", "read_only")]
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["config"]["temperature"] = 0.9
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(AnalysisError, match="unexpected common config"):
        _report(root, store_hash)


def test_rejects_initiator_sequence_difference(tmp_path):
    root, store_hash, paths = _experiment(tmp_path)
    path = paths[("rep-01", "read_only")]
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["battles"][0]["initiator"] = "player"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(AnalysisError, match="initiator sequence differs"):
        _report(root, store_hash)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda row: row.update(estimated_tokens=601), "token ceiling"),
        (
            lambda row: row.update(snapshot={**row["snapshot"], "oracle_damage": 5}),
            "oracle",
        ),
    ],
)
def test_rejects_unsafe_memory_telemetry(tmp_path, mutation, message):
    root, store_hash, _ = _experiment(tmp_path)
    telemetry = root / "rep-01-read-only" / "battle_log" / "memory" / "decisions.jsonl"
    rows = [json.loads(line) for line in telemetry.read_text().splitlines()]
    mutation(rows[0])
    telemetry.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )

    with pytest.raises(AnalysisError, match=message):
        _report(root, store_hash)


def test_rejects_unknown_nested_snapshot_payload(tmp_path):
    root, store_hash, _ = _experiment(tmp_path)
    telemetry = root / "rep-01-read-only" / "battle_log" / "memory" / "decisions.jsonl"
    rows = [json.loads(line) for line in telemetry.read_text().splitlines()]
    rows[0]["snapshot"]["extra"] = {"note": 42}
    telemetry.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )

    with pytest.raises(AnalysisError, match="unknown/missing snapshot fields"):
        _report(root, store_hash)


def test_rejects_duplicate_telemetry_decision_identity(tmp_path):
    root, store_hash, _ = _experiment(tmp_path)
    telemetry = root / "rep-01-read-only" / "battle_log" / "memory" / "decisions.jsonl"
    rows = [json.loads(line) for line in telemetry.read_text().splitlines()]
    rows[1]["battle_tag"] = rows[0]["battle_tag"]
    rows[1]["turn"] = rows[0]["turn"]
    rows[1]["decision_index"] = rows[0]["decision_index"]
    rows[1]["snapshot"]["battle_tag"] = rows[0]["battle_tag"]
    rows[1]["snapshot"]["turn"] = rows[0]["turn"]
    rows[1]["snapshot"]["decision_index"] = rows[0]["decision_index"]
    rows[1]["snapshot_fingerprint"] = BattleMemorySnapshot.from_dict(
        rows[1]["snapshot"]
    ).fingerprint()
    telemetry.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )

    with pytest.raises(AnalysisError, match="duplicate telemetry decision identity"):
        _report(root, store_hash)


def test_rejects_tie_and_multiple_result_files(tmp_path):
    root, store_hash, paths = _experiment(tmp_path)
    path = paths[("rep-02", "off")]
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["battles"][0].update(outcome="tie", tied=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(AnalysisError, match="tie/unresolved"):
        _report(root, store_hash)

    payload["battles"][0].update(outcome="loss", tied=False)
    path.write_text(json.dumps(payload), encoding="utf-8")
    (path.parent / "experiment_duplicate.json").write_text("{}", encoding="utf-8")
    with pytest.raises(AnalysisError, match="exactly one"):
        _report(root, store_hash)


def test_rejects_telemetry_tags_that_do_not_match_result_json(tmp_path):
    root, store_hash, _ = _experiment(tmp_path)
    telemetry = root / "rep-01-read-only" / "battle_log" / "memory" / "decisions.jsonl"
    rows = [json.loads(line) for line in telemetry.read_text().splitlines()]
    rows[0]["battle_tag"] = "unrelated-battle-tag"
    telemetry.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )

    with pytest.raises(AnalysisError, match="snapshot identity|tags/decision counts"):
        _report(root, store_hash)


def test_rejects_claimed_team_integrity_when_fingerprints_disagree(tmp_path):
    root, store_hash, paths = _experiment(tmp_path)
    path = paths[("rep-03", "off")]
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["battles"][0]["actual_player_team_fingerprint"] = "sha256:different"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(AnalysisError, match="player team fingerprint fields disagree"):
        _report(root, store_hash)


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("graph_invocation_errors", "LangGraph invocation error"),
        ("memory_telemetry_errors", "memory telemetry error"),
    ],
)
def test_rejects_hidden_runtime_errors(tmp_path, field, message):
    root, store_hash, paths = _experiment(tmp_path)
    path = paths[("rep-02", "read_only")]
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["battles"][0][field] = 1
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(AnalysisError, match=message):
        _report(root, store_hash)


def test_rejects_silently_dropped_memory_decision(tmp_path):
    root, store_hash, paths = _experiment(tmp_path)
    path = paths[("rep-01", "read_only")]
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["battles"][0]["memory_retrieval_attempts"] = 2
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(AnalysisError, match="attempts do not match decisions"):
        _report(root, store_hash)


def test_cli_writes_auditable_report(tmp_path, capsys):
    root, store_hash, _ = _experiment(tmp_path)
    output = tmp_path / "analysis.json"

    exit_code = main(
        [
            str(root),
            "--expected-replicates",
            "3",
            "--expected-battles",
            "4",
            "--expected-manifest-hash",
            MANIFEST_HASH,
            "--expected-memory-hash",
            store_hash,
            "--expected-commit",
            COMMIT,
            "--expected-application-seeds",
            "42",
            "7",
            "99",
            "--bootstrap-samples",
            "20",
            "--bootstrap-seed",
            "123",
            "--out",
            str(output),
        ]
    )

    assert exit_code == 0
    assert output.is_file()
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["validation"]["status"] == "passed"
    assert len(report["pair_table"]) == 4
    assert "global_default_on=False" in capsys.readouterr().out
