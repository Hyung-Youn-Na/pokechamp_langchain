"""Phase B completion condition 3: different schema/model/format never auto-mix.

``assert_episode_compatible`` (re-run by ``CandidateStore.append_episode``)
rejects an episode whose provenance schema_version / format / battle_format /
model disagrees with the store's envelope. A mismatch is quarantined with a
reason, never silently appended. Two extract runs into the same candidate dir
with different models do not mix when ``allowed_models`` pins the first.
"""

from __future__ import annotations

import os

import orjson

from .memory_helpers import build_synthetic_run, make_live_episode, save_run

from pokechamp.memory import CandidateStore, EpisodeStore, extract_run


def test_schema_version_mismatch_quarantined(tmp_path):
    store = CandidateStore(str(tmp_path / "cand"), battle_format="gen9ou")
    # Store envelope is schema_version=1 (default); build a schema=99 episode.
    ep = make_live_episode(episode_id="ep-99", schema_version=99)
    outcome = store.append_episode(ep)
    assert outcome.status == "quarantined"
    assert "schema_version mismatch" in outcome.detail
    eps = EpisodeStore(os.path.join(str(tmp_path / "cand"), "episodes.jsonl")).all()
    assert eps == []  # never appended


def test_format_mismatch_quarantined(tmp_path):
    store = CandidateStore(str(tmp_path / "cand"), battle_format="gen9ou")
    ep = make_live_episode(episode_id="ep-fmt", fmt="pokechamp-memory-v9")
    outcome = store.append_episode(ep)
    assert outcome.status == "quarantined"
    assert "format mismatch" in outcome.detail
    assert not os.path.exists(os.path.join(str(tmp_path / "cand"), "episodes.jsonl"))


def test_battle_format_mismatch_quarantined(tmp_path):
    store = CandidateStore(str(tmp_path / "cand"), battle_format="gen9ou")
    ep = make_live_episode(episode_id="ep-bf", battle_format="gen8ou")
    outcome = store.append_episode(ep)
    assert outcome.status == "quarantined"
    assert "battle_format mismatch" in outcome.detail


def test_model_mismatch_quarantined(tmp_path):
    store = CandidateStore(
        str(tmp_path / "cand"),
        battle_format="gen9ou",
        allowed_models=("ollama/glm-5.1:cloud",),
    )
    ep = make_live_episode(episode_id="ep-model", model="ollama/glm-4.5:cloud")
    outcome = store.append_episode(ep)
    assert outcome.status == "quarantined"
    assert "model mismatch" in outcome.detail


def test_two_runs_different_model_do_not_mix(tmp_path):
    # Run 1: model m1, extracted into the candidate dir with allowed_models=m1.
    # Run 2: model m2, extracted into the SAME dir with allowed_models=m1.
    # m2 episodes must be quarantined; episodes.jsonl holds only m1.
    out_dir = str(tmp_path / "cand")
    spec = [
        (
            "battle-gen9ou-1",
            100,
            200,
            0,
            1,
            [(1, 0, "dragonite", "kingambit", ["kingambit"])],
        ),
        (
            "battle-gen9ou-2",
            101,
            201,
            1,
            1,
            [(1, 0, "gholdengo", "dragonite", ["dragonite"])],
        ),
    ]

    run1 = str(tmp_path / "run1" / "battle_log")
    _r1, rj1, rows1 = build_synthetic_run(run1, spec)
    # Force run 1's backend to m1.
    rj1["config"]["backend"] = "m1"
    save_run(run1, rj1, rows1)
    res1 = extract_run(run1, out_dir=out_dir, allowed_models=("m1",))
    assert len(res1.episodes) == 2
    assert all(e.provenance.model == "m1" for e in res1.episodes)

    run2 = str(tmp_path / "run2" / "battle_log")
    _r2, rj2, rows2 = build_synthetic_run(run2, spec)
    rj2["config"]["backend"] = "m2"
    save_run(run2, rj2, rows2)
    res2 = extract_run(run2, out_dir=out_dir, allowed_models=("m1",))
    # Run 2's m2 episodes are quarantined by the model gate; none appended.
    assert len(res2.episodes) == 0
    assert len(res2.quarantined) == 2
    assert all("model mismatch" in q["reason"] for q in res2.quarantined)

    # episodes.jsonl still holds only the m1 episodes from run 1.
    eps = EpisodeStore(os.path.join(out_dir, "episodes.jsonl")).all()
    assert len(eps) == 2
    assert all(e.provenance.model == "m1" for e in eps)
    # quarantine.jsonl carries the m2 rejections.
    qpath = os.path.join(out_dir, "quarantine.jsonl")
    assert os.path.exists(qpath)
    with open(qpath, "rb") as fh:
        qlines = [orjson.loads(line) for line in fh if line.strip()]
    assert len(qlines) == 2
    assert all("model mismatch" in q["reason"] for q in qlines)
