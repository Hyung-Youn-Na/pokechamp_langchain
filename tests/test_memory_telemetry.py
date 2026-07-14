"""Per-decision telemetry: durable ``decisions.jsonl`` + in-memory aggregate."""

from __future__ import annotations

import os
import json
from types import SimpleNamespace

from .memory_helpers import make_skill, make_snapshot, write_store

from pokechamp.memory import (
    BattleMemoryContext,
    TelemetryStore,
    WorkingContext,
    open_read_only_memory_service,
)


def _service(store_dir, telemetry_dir):
    service, _hash = open_read_only_memory_service(
        store_dir,
        telemetry_dir=telemetry_dir,
        git_commit="t",
        experiment_id="t",
        model="t",
        prompt_algo="react",
        source="seed",
    )
    return service


def _populated_service(tmp_path):
    # One wildcard general skill so retrieval is non-empty.
    write_store(
        str(tmp_path / "store"),
        skills=[make_skill(skill_id="sk-1", content="Hint.")],
    )
    return _service(str(tmp_path / "store"), str(tmp_path / "tel"))


def test_record_decision_appends_one_jsonl_row(tmp_path):
    service = _populated_service(tmp_path)
    snap = make_snapshot()
    ctx = service.retrieve(snap)
    service.record_decision(snap, ctx, action_chosen="earthquake", legal_action_count=3)

    path = os.path.join(str(tmp_path / "tel"), "decisions.jsonl")
    records = TelemetryStore(path).read_all()
    assert len(records) == 1
    r = records[0]
    assert r.snapshot_id == snap.snapshot_id
    assert r.decision_type == snap.decision_type
    assert r.battle_format == "gen9ou"
    assert r.action_chosen == "earthquake"
    assert r.legal_action_count == 3
    assert r.failopen is False
    assert r.snapshot_fingerprint  # non-empty


def test_telemetry_row_has_required_keys(tmp_path):
    service = _populated_service(tmp_path)
    snap = make_snapshot()
    ctx = service.retrieve(snap)
    service.record_decision(snap, ctx)
    path = os.path.join(str(tmp_path / "tel"), "decisions.jsonl")
    d = TelemetryStore(path).read_all()[0].to_dict()
    for key in (
        "timestamp",
        "battle_tag",
        "battle_format",
        "turn",
        "decision_index",
        "decision_type",
        "snapshot_id",
        "snapshot_fingerprint",
        "retrieved_skill_ids",
        "retrieved_episode_ids",
        "guide_id",
        "estimated_tokens",
        "retrieval_latency_ms",
        "failopen",
        "action_chosen",
        "legal_action_count",
        "snapshot",
    ):
        assert key in d


def test_record_decision_persists_snapshot(tmp_path):
    # B1: the already-computed oracle-sanitized snapshot is persisted so the
    # offline extractor can rebuild the legal-action set + public state.
    service = _populated_service(tmp_path)
    snap = make_snapshot()
    ctx = service.retrieve(snap)
    service.record_decision(snap, ctx, action_chosen="earthquake", legal_action_count=3)
    path = os.path.join(str(tmp_path / "tel"), "decisions.jsonl")
    r = TelemetryStore(path).read_all()[0]
    assert r.snapshot is not None
    assert isinstance(r.snapshot, dict)
    assert r.snapshot["available_actions"] == list(snap.available_actions)
    assert r.snapshot["active_species"] == snap.active_species
    # The persisted snapshot is oracle-clean (re-runs the read contract).
    from pokechamp.memory import BattleMemorySnapshot

    assert (
        BattleMemorySnapshot.from_dict(r.snapshot).fingerprint() == snap.fingerprint()
    )


def test_per_battle_summary_aggregation(tmp_path):
    service = _populated_service(tmp_path)
    service.per_battle_telemetry_reset()
    ctx_hit = service.retrieve(make_snapshot())  # has sk-1 -> l5 hit
    empty_ctx = BattleMemoryContext(
        working_context=WorkingContext(),
        rendered_context="",
        snapshot_id="snap-empty",
        decision_type="normal_move",
        estimated_tokens=0,
        retrieval_latency_ms=0.0,
        failopen=False,
    )
    service.per_battle_telemetry_accumulate(ctx_hit)
    service.per_battle_telemetry_accumulate(empty_ctx)
    summary = service.per_battle_telemetry_summary()
    assert summary["memory_decisions_total"] == 2
    assert summary["memory_l5_hit_rate"] == 0.5  # 1 of 2 had skills
    assert summary["memory_failopen_count"] == 0
    assert summary["memory_max_tokens_per_decision"] <= 600
    assert summary["token_ceiling_violations"] == 0


def test_record_decision_is_fail_open(tmp_path):
    # Make the telemetry "file" a directory so the append open() raises an
    # OSError; record_decision must swallow it and never break the battle.
    write_store(
        str(tmp_path / "store"),
        skills=[make_skill(skill_id="sk-1", content="Hint.")],
    )
    tel = tmp_path / "tel"
    tel.mkdir()
    (tel / "decisions.jsonl").mkdir()  # directory where the file should be
    service = _service(str(tmp_path / "store"), str(tel))
    snap = make_snapshot()
    ctx = service.retrieve(snap)
    assert service.record_decision(snap, ctx) is False  # must not raise


def test_terminal_telemetry_uses_abstract_battle_private_format(tmp_path):
    service = _populated_service(tmp_path)
    battle = SimpleNamespace(
        _format="gen9ou",
        battle_tag="battle-terminal",
        turn=7,
        teampreview=False,
        force_switch=False,
        active_pokemon=SimpleNamespace(
            species="Dragonite", current_hp_fraction=0.5, fainted=False
        ),
        opponent_active_pokemon=SimpleNamespace(
            species="Kingambit", moves={}, ability=None
        ),
        opponent_team={},
        team={},
        weather={},
        fields={},
        side_conditions={},
        opponent_side_conditions={},
        available_moves=[],
        available_switches=[],
        can_tera=False,
        can_dynamax=False,
    )
    assert service.record_terminal(battle, {"outcome": "loss", "turns": 7})
    terminal_path = tmp_path / "tel" / "terminal.jsonl"
    row = json.loads(terminal_path.read_text(encoding="utf-8").strip())
    assert row["battle_format"] == "gen9ou"
    assert row["snapshot"]["battle_format"] == "gen9ou"
