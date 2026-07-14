"""Fail-open: broken or missing stores never break a battle.

Every read path degrades to an empty result; ``BattleMemoryService.retrieve``
catches any exception and returns a flagged empty context. A null (off) service
is empty by construction.
"""

from __future__ import annotations

import orjson

from .memory_helpers import (
    make_episode,
    make_provenance,
    make_snapshot,
)

from pokechamp.memory import (
    BattleMemoryService,
    EpisodeStore,
    GuideStore,
    NullBattleMemoryService,
    SkillStore,
    TelemetryStore,
    open_read_only_memory_service,
)


def _valid_episode_json(episode_id: str = "ep-good") -> str:
    return orjson.dumps(make_episode(episode_id=episode_id).to_dict()).decode()


def test_missing_store_dir_yields_empty_context(tmp_path):
    service, _hash = open_read_only_memory_service(
        str(tmp_path / "does-not-exist"),
        telemetry_dir=None,
        git_commit="t",
        experiment_id="t",
        model="t",
        prompt_algo="react",
        source="seed",
        strict_schema=False,
    )
    ctx = service.retrieve(make_snapshot())
    assert ctx.is_empty
    assert ctx.rendered_context == ""
    assert ctx.failopen is False  # empty store, not an error
    assert ctx.working_context.skill_ids == ()
    assert ctx.working_context.episode_ids == ()


def test_corrupt_jsonl_line_is_skipped(tmp_path):
    d = tmp_path / "store"
    d.mkdir()
    (d / "episodes.jsonl").write_text(
        "{not valid json\n" + _valid_episode_json() + "\n"
    )
    eps = EpisodeStore(str(d / "episodes.jsonl")).all()
    assert len(eps) == 1
    assert eps[0].episode_id == "ep-good"


def test_corrupt_guide_json_yields_empty(tmp_path):
    d = tmp_path / "store"
    d.mkdir()
    (d / "guides.json").write_text("{ broken json ,, }")
    guides = GuideStore(str(d / "guides.json"))
    assert guides.all() == []
    assert guides.get("dragonite|kingambit@gen9ou") is None


def test_corrupt_skills_json_yields_empty(tmp_path):
    d = tmp_path / "store"
    d.mkdir()
    (d / "skills.json").write_text("[ broken json ,, ]")
    skills = SkillStore(str(d / "skills.json"))
    assert skills.all() == []
    assert skills.query(make_snapshot(), category="combat", limit=3) == []


def test_retrieve_catches_store_exception_and_fails_open():
    class _Raising:
        def query(self, *a, **k):
            raise ValueError("boom")

        def get(self, *a, **k):
            raise ValueError("boom")

        def all(self):
            raise ValueError("boom")

    service = BattleMemoryService(
        _Raising(), _Raising(), _Raising(), TelemetryStore(None), make_provenance()
    )
    ctx = service.retrieve(make_snapshot())
    assert ctx.failopen is True
    assert ctx.rendered_context == ""
    assert ctx.estimated_tokens == 0
    assert ctx.is_empty


def test_retrieve_never_raises_on_mixed_missing_and_corrupt(tmp_path):
    d = tmp_path / "store"
    d.mkdir()
    (d / "skills.json").write_text("not json")
    (d / "guides.json").write_text("not json")
    # episodes.jsonl absent
    service, _ = open_read_only_memory_service(
        str(d),
        telemetry_dir=None,
        git_commit="t",
        experiment_id="t",
        model="t",
        prompt_algo="react",
        source="seed",
        strict_schema=False,
    )
    ctx = service.retrieve(make_snapshot())  # must not raise
    assert ctx.is_empty


def test_null_service_is_empty_and_never_raises():
    ctx = NullBattleMemoryService().retrieve(make_snapshot())
    assert ctx.is_empty
    assert ctx.failopen is False
