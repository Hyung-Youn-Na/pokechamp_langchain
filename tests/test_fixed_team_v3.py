import json
from types import SimpleNamespace

import pytest

import poke_env.player.team_util as team_util
from pokechamp.memory.splits import TeamRecord, build_v3_manifest, sha256_bytes


class _FakeTeamSet:
    def __init__(self, root):
        self.team_file_dir = str(root)
        self.team_files = [
            str(root / f"team_{index}.gen9ou_team") for index in range(10)
        ]

    def parse_showdown_team(self, text):
        return [SimpleNamespace(species=text.strip(), nickname=None)]

    def join_team(self, team):
        return "|".join(mon.species for mon in team)


def _fixture(tmp_path, monkeypatch):
    team_set = _FakeTeamSet(tmp_path)
    records = []
    for index, path in enumerate(team_set.team_files):
        raw = f"Pokemon-{index}\n".encode()
        with open(path, "wb") as handle:
            handle.write(raw)
        packed = f"Pokemon-{index}"
        records.append(
            TeamRecord(
                pool_index=index,
                path=f"team_{index}.gen9ou_team",
                file_sha256=sha256_bytes(raw),
                packed_sha256=sha256_bytes(packed.encode()),
                dynamic_score=float(index),
                dynamic_detail={},
                packed_team=packed,
                quintile=index % 5 + 1,
            )
        )
    monkeypatch.setattr(team_util, "get_metamon_teams", lambda *_: team_set)
    manifest = build_v3_manifest(
        split="dev",
        allocation={"player": records[:5], "opponent": records[5:]},
        battle_format="gen9ou",
        set_name="modern_replays",
        dataset_revision="v3",
        pool_size=10,
        pool_ledger_sha256="sha256:" + "a" * 64,
        protected_ledger_sha256="sha256:" + "b" * 64,
    )
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path, manifest, records


def test_v3_verifies_both_hashes_and_forbids_wrapping(tmp_path, monkeypatch):
    path, _, _ = _fixture(tmp_path, monkeypatch)
    combo = team_util.load_fixed_manifest(path)

    assert combo.player_at(0) == "Pokemon-0"
    assert combo.opponent_at(4) == "Pokemon-9"
    assert combo.player.strict is True
    with pytest.raises(IndexError, match="wrapping is forbidden"):
        combo.player_at(5)


def test_v3_rejects_raw_file_mutation(tmp_path, monkeypatch):
    path, _, _ = _fixture(tmp_path, monkeypatch)
    (tmp_path / "team_0.gen9ou_team").write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="raw team hash mismatch"):
        team_util.load_fixed_manifest(path)


def test_v3_rejects_packed_hash_or_path_tampering(tmp_path, monkeypatch):
    path, manifest, _ = _fixture(tmp_path, monkeypatch)
    manifest["player"]["teams"][0]["packed_sha256"] = "sha256:" + "f" * 64
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="packed team hash mismatch"):
        team_util.load_fixed_manifest(path)

    path, manifest, _ = _fixture(tmp_path, monkeypatch)
    manifest["player"]["teams"][0]["path"] = "../team_0.gen9ou_team"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="safe relative path"):
        team_util.load_fixed_manifest(path)


def test_v3_rejects_cross_role_reuse_and_unknown_fields(tmp_path, monkeypatch):
    path, manifest, records = _fixture(tmp_path, monkeypatch)
    duplicate = records[0].manifest_dict()
    manifest["opponent"]["teams"][0] = duplicate
    manifest["opponent"]["indices"][0] = duplicate["pool_index"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="must be disjoint"):
        team_util.load_fixed_manifest(path)

    path, manifest, _ = _fixture(tmp_path, monkeypatch)
    manifest["unexpected"] = True
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown v3 manifest fields"):
        team_util.load_fixed_manifest(path)
