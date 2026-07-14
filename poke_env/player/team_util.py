from poke_env.data.download import LATEST_TEAMS_REVISION, download_teams
from poke_env.player.player import Player
from poke_env.player.baselines import AbyssalPlayer, MaxBasePowerPlayer, OneStepPlayer
from poke_env.player.random_player import RandomPlayer
from poke_env.ps_client.account_configuration import AccountConfiguration
from poke_env.ps_client.server_configuration import ShowdownServerConfiguration
from poke_env.teambuilder import Teambuilder
from numpy.random import randint
import hashlib
import importlib
import inspect
import json
import os
import random
import re

BANNED_MOVES_BY_FORMAT = {
    "gen9ou": {"Tera Blast", "Last Respects", "Shed Tail", "Baton Pass"},
    "gen9ubers": {"Last Respects", "Baton Pass"},
    "gen9uu": {"Tera Blast", "Last Respects", "Shed Tail", "Baton Pass"},
}


class TeamSet(Teambuilder):
    """Sample from a directory of Showdown team files.

    A simple wrapper around poke-env's Teambuilder that randomly samples a team from a
    directory of team files.

    Args:
        team_file_dir: The directory containing the team files (searched recursively).
            Team files are just text files in the standard Showdown export format. See
            https://pokepast.es/syntax.html for details.
        battle_format: The battle format of the team files (e.g. "gen1ou", "gen2ubers",
            etc.). Note that we assume files have a matching extension (e.g.
            "any_name.gen1ou_team").
    """

    def __init__(self, team_file_dir: str, battle_format: str):
        super().__init__()
        self.team_file_dir = team_file_dir
        self.battle_format = battle_format
        self.team_files = self._find_team_files()

    def _find_team_files(self):
        team_files = []
        for root, _, files in os.walk(self.team_file_dir):
            for file in files:
                if file.endswith(f".{self.battle_format}_team"):
                    team_files.append(os.path.join(root, file))
        return sorted(team_files)

    def _has_banned_content(self, team_data: str) -> bool:
        banned_moves = BANNED_MOVES_BY_FORMAT.get(self.battle_format, set())
        if not banned_moves:
            return False
        normalized = team_data.lower().replace(" ", "").replace("-", "")
        for move in banned_moves:
            normalized_move = move.lower().replace(" ", "").replace("-", "")
            if normalized_move in normalized:
                return True
        return False

    def yield_team(self):
        if not self.team_files:
            raise ValueError(f"No team files found for format {self.battle_format}")
        attempts = 0
        max_attempts = len(self.team_files) + 1
        while attempts < max_attempts:
            file = random.choice(self.team_files)
            with open(file, "r") as f:
                team_data = f.read()
            if not self._has_banned_content(team_data):
                break
            attempts += 1
        team = self.parse_showdown_team(team_data)
        print(team)
        for mon in team:
            if mon.species is not None:
                mon.nickname = mon.species
        return self.join_team(team)


def get_metamon_teams(
    battle_format: str,
    set_name: str,
    version: str = LATEST_TEAMS_REVISION,
) -> TeamSet:
    """
    Download a set of teams from huggingface (if necessary) and return a TeamSet.

    Args:
        battle_format: The battle format of the team files (e.g. "gen1ou", "gen2ubers", etc.).
        set_name: The name of the set of teams to download. See the README for options.
    """
    if set_name not in {
        "competitive",
        "paper_replays",
        "paper_variety",
        "modern_replays",
        "pokeagent_modern_replays",
    }:
        raise ValueError(
            f"Invalid set name: {set_name}. Must be one of: competitive, paper_replays, paper_variety, modern_replays"
        )
    path = download_teams(battle_format, set_name=set_name, version=version)
    if not os.path.exists(path):
        raise ValueError(
            f"Cannot locate valid team directory for format {battle_format} at path {path}"
        )
    return TeamSet(path, battle_format)


class TeamSet(Teambuilder):
    """Sample from a directory of Showdown team files.

    A simple wrapper around poke-env's Teambuilder that randomly samples a team from a
    directory of team files.

    Args:
        team_file_dir: The directory containing the team files (searched recursively).
            Team files are just text files in the standard Showdown export format. See
            https://pokepast.es/syntax.html for details.
        battle_format: The battle format of the team files (e.g. "gen1ou", "gen2ubers",
            etc.). Note that we assume files have a matching extension (e.g.
            "any_name.gen1ou_team").
    """

    def __init__(self, team_file_dir: str, battle_format: str):
        super().__init__()
        self.team_file_dir = team_file_dir
        self.battle_format = battle_format
        self.team_files = self._find_team_files()

    def _find_team_files(self):
        team_files = []
        for root, _, files in os.walk(self.team_file_dir):
            for file in files:
                if file.endswith(f".{self.battle_format}_team"):
                    team_files.append(os.path.join(root, file))
        return sorted(team_files)

    def _has_banned_content(self, team_data: str) -> bool:
        banned_moves = BANNED_MOVES_BY_FORMAT.get(self.battle_format, set())
        if not banned_moves:
            return False
        normalized = team_data.lower().replace(" ", "").replace("-", "")
        for move in banned_moves:
            normalized_move = move.lower().replace(" ", "").replace("-", "")
            if normalized_move in normalized:
                return True
        return False

    def yield_team(self):
        if not self.team_files:
            raise ValueError(f"No team files found for format {self.battle_format}")
        attempts = 0
        max_attempts = len(self.team_files) + 1
        while attempts < max_attempts:
            file = random.choice(self.team_files)
            with open(file, "r") as f:
                team_data = f.read()
            if not self._has_banned_content(team_data):
                break
            attempts += 1
        team = self.parse_showdown_team(team_data)
        print(team)
        for mon in team:
            if mon.species is not None:
                mon.nickname = mon.species
        return self.join_team(team)


def get_metamon_teams(
    battle_format: str,
    set_name: str,
    version: str = LATEST_TEAMS_REVISION,
) -> TeamSet:
    """
    Download a set of teams from huggingface (if necessary) and return a TeamSet.

    Args:
        battle_format: The battle format of the team files (e.g. "gen1ou", "gen2ubers", etc.).
        set_name: The name of the set of teams to download. See the README for options.
    """
    if set_name not in {
        "competitive",
        "paper_replays",
        "paper_variety",
        "modern_replays",
        "pokeagent_modern_replays",
    }:
        raise ValueError(
            f"Invalid set name: {set_name}. Must be one of: competitive, paper_replays, paper_variety, modern_replays"
        )
    if battle_format == "gen9vgc2025regi":
        path = "bayesian_dataset"
    else:
        path = download_teams(battle_format, set_name=set_name, version=version)
    if not os.path.exists(path):
        raise ValueError(
            f"Cannot locate valid team directory for format {battle_format} at path {path}"
        )

    # Check if team files exist for this format
    team_set = TeamSet(path, battle_format)
    if not team_set.team_files:
        raise ValueError(
            f"No team files found for format {battle_format} in {path}. "
            f"Expected files with extension '.{battle_format}_team'"
        )

    return team_set


# Allowed metamon set names — kept in sync with the inline set validated above.
METAMON_SET_NAMES = {
    "competitive",
    "paper_replays",
    "paper_variety",
    "modern_replays",
    "pokeagent_modern_replays",
}


def _numeric_team_sort(paths):
    """Re-sort metamon team files by their numeric index.

    ``TeamSet._find_team_files`` returns ``sorted(team_files)`` which is
    lexicographic, so ``team_10`` precedes ``team_2``. Manifest indices are
    meant to map to the numeric order, so we restore numeric ordering here.
    """

    def key(p):
        m = re.search(r"team_(\d+)\.", os.path.basename(p))
        return (int(m.group(1)) if m else 0, p)

    return sorted(paths, key=key)


_SHA256_RE = re.compile(r"^(?:sha256:)?([0-9a-f]{64})$")


def _sha256_bytes(data: bytes) -> str:
    """Return the repository's canonical, prefixed SHA-256 representation."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _require_sha256(value, field):
    """Validate a manifest digest and return it with the ``sha256:`` prefix."""
    match = _SHA256_RE.fullmatch(str(value or ""))
    if match is None:
        raise ValueError(f"{field} must be a SHA-256 digest")
    return "sha256:" + match.group(1)


def canonicalize_team_text(team_set, team_data):
    """Parse and pack a team exactly as the fixed-team runtime does.

    This helper is shared by the v3 manifest verifier and split-freezing tooling,
    so the digest frozen offline is computed over the exact packed string later
    sent to Showdown.
    """
    team = team_set.parse_showdown_team(team_data)
    for mon in team:
        # Metamon packs commonly omit nicknames.  The parser then places the
        # species in ``nickname`` and leaves ``species`` unset; normalize this
        # before packing, matching the historical FixedTeamProvider behavior.
        species = mon.species or mon.nickname
        if species:
            mon.species = species
            mon.nickname = species
    return team_set.join_team(team), team


class FixedTeamProvider:
    """Deterministic team provider that does NOT consume the global RNG.

    ``TeamSet.yield_team`` picks a team via ``random.choice``, consuming the
    global RNG state. Because ``--seed`` initializes the global RNG only once at
    process start, the second battle onward diverges depending on how many
    random draws the previous battle consumed (turn count, LLM nondeterminism)
    — so the same seed reproduces only the first battle. See the fixed-team
    mode design doc for the full diagnosis.

    This provider loads the metamon pool once, then selects teams by manifest
    index directly (no ``random.choice``), so the global RNG is unaffected.
    Returns packed Showdown teamstrings that ``Player.update_team`` wraps into
    ``ConstantTeambuilder`` automatically.
    """

    def __init__(
        self,
        battle_format,
        set_name,
        indices,
        *,
        records=None,
        strict=False,
    ):
        if not indices:
            raise ValueError("FixedTeamProvider requires a non-empty indices list")
        self.battle_format = battle_format
        self.set_name = set_name
        self.indices = list(indices)
        self.strict = bool(strict)
        self.records = list(records or [])
        if self.records and len(self.records) != len(self.indices):
            raise ValueError("v3 team records and indices must have equal length")
        team_set = get_metamon_teams(battle_format, set_name)
        self._team_set = team_set
        self._files = _numeric_team_sort(team_set.team_files)
        if not self._files:
            raise ValueError(
                f"No team files for format {battle_format}, set {set_name!r}"
            )
        for idx in self.indices:
            if not (0 <= idx < len(self._files)):
                raise ValueError(
                    f"team index {idx} out of range for set {set_name!r} "
                    f"(pool size={len(self._files)})"
                )
        # Pre-parse and cache packed teamstrings — minimizes loop I/O and
        # guarantees identical output across instantiations.
        # EXP-050d: also keep the parsed TeambuilderPokemon sets (ability/item/
        # EV/nature/IV) for own-team info recovery — teampreview ability/item +
        # oracle EV/nature/IV (memory own-team-info-recovery.md).
        loaded = [
            self._load(index, self.records[position] if self.records else None)
            for position, index in enumerate(self.indices)
        ]
        self._teams = [packed for packed, _ in loaded]
        self._team_sets = [sets for _, sets in loaded]

    def _load(self, idx, record=None):
        path = self._files[idx]
        with open(path, "rb") as f:
            raw = f.read()
        try:
            team_data = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"team file is not UTF-8: {path}") from exc
        packed, team = canonicalize_team_text(self._team_set, team_data)

        if record is not None:
            if int(record.get("pool_index", -1)) != idx:
                raise ValueError(
                    "v3 manifest pool_index does not match its ordered index"
                )
            expected_path = str(record.get("path") or "").replace("\\", "/")
            if (
                not expected_path
                or os.path.isabs(expected_path)
                or ".." in expected_path.split("/")
            ):
                raise ValueError("v3 manifest team path must be a safe relative path")
            actual_path = os.path.relpath(path, self._team_set.team_file_dir).replace(
                os.sep, "/"
            )
            if actual_path != expected_path:
                raise ValueError(
                    f"v3 manifest team path mismatch: {expected_path!r} != "
                    f"{actual_path!r}"
                )
            expected_file_hash = _require_sha256(
                record.get("file_sha256"), "team.file_sha256"
            )
            actual_file_hash = _sha256_bytes(raw)
            if actual_file_hash != expected_file_hash:
                raise ValueError(
                    f"v3 manifest raw team hash mismatch for {expected_path}"
                )
            expected_packed_hash = _require_sha256(
                record.get("packed_sha256"), "team.packed_sha256"
            )
            actual_packed_hash = _sha256_bytes(packed.encode("utf-8"))
            if actual_packed_hash != expected_packed_hash:
                raise ValueError(
                    f"v3 manifest packed team hash mismatch for {expected_path}"
                )
        return packed, team

    def _position(self, position):
        if self.strict:
            if not (0 <= position < len(self._teams)):
                raise IndexError(
                    f"protected v3 manifest position {position} is out of range; "
                    "wrapping is forbidden"
                )
            return position
        return position % len(self._teams)

    def at(self, position):
        """Packed teamstring for the ``position``-th (0-based) battle.

        Legacy v1/v2 providers wrap with modulo.  Immutable v3 providers fail
        closed instead, because wrapping would silently repeat a protected
        assignment.
        """
        return self._teams[self._position(position)]

    def team_sets_at(self, position):
        """Parsed TeambuilderPokemon sets for the ``position``-th battle (EXP-050d).

        Own-team info recovery source: ability/item/EV/nature/IV for the player's
        own team (teampreview + oracle). See ``own-team-info-recovery.md``.
        """
        return self._team_sets[self._position(position)]

    def index_at(self, position):
        return self.indices[self._position(position)]

    def describe(self):
        description = {
            "set": self.set_name,
            "pool_size": len(self._files),
            "matchup_count": len(self.indices),
            "indices": list(self.indices),
        }
        if self.strict:
            description["immutable_v3"] = True
            description["teams"] = [dict(record) for record in self.records]
        return description


class FixedTeamCombo:
    """Container pairing a fixed player team provider with a fixed opponent one.

    Battle scripts hold a single combo object and call ``player_at`` /
    ``opponent_at`` each iteration.
    """

    def __init__(self, player, opponent, manifest_hash, manifest_meta):
        self.player = player
        self.opponent = opponent
        self.manifest_hash = manifest_hash
        self.manifest_meta = manifest_meta

    def player_at(self, position):
        return self.player.at(position)

    def opponent_at(self, position):
        return self.opponent.at(position)

    def player_sets_at(self, position):
        """Parsed own-team sets for EXP-050d own-team info recovery."""
        return self.player.team_sets_at(position)

    def player_index(self, position):
        return self.player.index_at(position)

    def opponent_index(self, position):
        return self.opponent.index_at(position)

    def describe(self):
        return {
            "player": self.player.describe(),
            "opponent": self.opponent.describe(),
        }


def load_fixed_manifest(manifest_path):
    """Load a fixed-team manifest JSON and return a ``FixedTeamCombo``.

    Schema (fixed-team-manifest-v1)::

        {
          "version": 1, "mode": "fixed", "battle_format": "gen9ou",
          "player":   {"set": "competitive",    "indices": [...]},
          "opponent": {"set": "modern_replays", "indices": [...]},
          "n_battles": 30
        }
    """
    with open(manifest_path, "rb") as f:
        raw = f.read()
    manifest = json.loads(raw)
    manifest_hash = "sha256:" + hashlib.sha256(raw).hexdigest()

    version = manifest.get("version")
    mode = manifest.get("mode")
    battle_format = manifest.get("battle_format")
    # v1 = baseline fixed-team; v2 = same schema + player/opponent selection
    # metadata (selection/seed), which this loader ignores. Both share the
    # player/opponent {set, indices} contract.
    if version not in (1, 2, 3):
        raise ValueError(
            f"Unsupported manifest version: {version!r} (expected 1, 2, or 3)"
        )
    if mode != "fixed":
        raise ValueError(f"manifest mode must be 'fixed', got {mode!r}")
    if not battle_format:
        raise ValueError("manifest missing 'battle_format'")

    player_cfg = manifest.get("player") or {}
    opponent_cfg = manifest.get("opponent") or {}

    if version == 3:
        top_allowed = {
            "version",
            "schema",
            "mode",
            "immutable",
            "battle_format",
            "split",
            "n_battles",
            "seed",
            "dataset",
            "player",
            "opponent",
            "description",
            "custom_purpose",
            "protected_ledger_sha256",
        }
        unknown = set(manifest) - top_allowed
        if unknown:
            raise ValueError(f"unknown v3 manifest fields: {sorted(unknown)}")
        if manifest.get("schema") != "pokechamp-fixed-team-manifest-v3":
            raise ValueError("invalid v3 manifest schema identifier")
        if manifest.get("immutable") is not True:
            raise ValueError("v3 manifests must declare immutable=true")
        if manifest.get("split") not in {"train", "dev", "holdout"}:
            raise ValueError("v3 manifest split must be train, dev, or holdout")
        if not isinstance(manifest.get("seed"), int) or isinstance(
            manifest.get("seed"), bool
        ):
            raise ValueError("v3 manifest seed must be an integer")
        dataset = manifest.get("dataset")
        dataset_allowed = {
            "set",
            "revision",
            "pool_size",
            "pool_ledger_sha256",
        }
        if not isinstance(dataset, dict) or set(dataset) != dataset_allowed:
            raise ValueError(
                "v3 dataset must contain exactly set, revision, pool_size, and "
                "pool_ledger_sha256"
            )
        if dataset.get("set") not in METAMON_SET_NAMES:
            raise ValueError("v3 dataset set is not a known Metamon set")
        if not isinstance(dataset.get("revision"), str) or not dataset["revision"]:
            raise ValueError("v3 dataset revision must be non-empty")
        if not isinstance(dataset.get("pool_size"), int) or dataset["pool_size"] <= 0:
            raise ValueError("v3 dataset pool_size must be positive")
        _require_sha256(dataset.get("pool_ledger_sha256"), "dataset.pool_ledger_sha256")
        _require_sha256(
            manifest.get("protected_ledger_sha256"),
            "protected_ledger_sha256",
        )

        side_allowed = {"set", "indices", "teams", "allocation"}
        team_allowed = {
            "pool_index",
            "path",
            "file_sha256",
            "packed_sha256",
            "dynamic_score",
            "quintile",
        }
        side_records = {}
        for label, cfg in (("player", player_cfg), ("opponent", opponent_cfg)):
            if not isinstance(cfg, dict) or set(cfg) != side_allowed:
                raise ValueError(
                    f"v3 {label} must contain exactly set, indices, teams, and "
                    "allocation"
                )
            if cfg.get("set") != dataset.get("set"):
                raise ValueError(f"v3 {label}.set differs from dataset.set")
            allocation = cfg.get("allocation")
            allocation_allowed = {
                "role",
                "split",
                "per_quintile",
                "quintiles",
                "order",
            }
            expected_per_quintile = {"train": 6, "dev": 1, "holdout": 6}[
                manifest["split"]
            ]
            if (
                not isinstance(allocation, dict)
                or set(allocation) != allocation_allowed
                or allocation.get("role") != label
                or allocation.get("split") != manifest["split"]
                or allocation.get("per_quintile") != expected_per_quintile
                or allocation.get("quintiles") != [1, 2, 3, 4, 5]
                or allocation.get("order")
                != "role_then_train_dev_holdout;seeded_shuffle"
            ):
                raise ValueError(f"v3 {label}.allocation contract mismatch")
            records = cfg.get("teams")
            indices = cfg.get("indices")
            if not isinstance(records, list) or not records:
                raise ValueError(f"v3 {label}.teams must be non-empty")
            if not isinstance(indices, list) or len(indices) != len(records):
                raise ValueError(f"v3 {label}.indices/teams length mismatch")
            normalized_records = []
            for position, record in enumerate(records):
                if not isinstance(record, dict) or set(record) != team_allowed:
                    raise ValueError(
                        f"v3 {label}.teams[{position}] has unknown/missing fields"
                    )
                pool_index = record.get("pool_index")
                if (
                    not isinstance(pool_index, int)
                    or isinstance(pool_index, bool)
                    or pool_index < 0
                    or pool_index != indices[position]
                ):
                    raise ValueError(
                        f"v3 {label}.teams[{position}] pool_index mismatch"
                    )
                if not isinstance(
                    record.get("dynamic_score"), (int, float)
                ) or isinstance(record.get("dynamic_score"), bool):
                    raise ValueError("v3 dynamic_score must be numeric")
                if record.get("quintile") not in (1, 2, 3, 4, 5):
                    raise ValueError("v3 quintile must be in 1..5")
                _require_sha256(record.get("file_sha256"), "team.file_sha256")
                _require_sha256(record.get("packed_sha256"), "team.packed_sha256")
                normalized_records.append(record)
            if len(set(indices)) != len(indices):
                raise ValueError(f"v3 {label} contains duplicate pool indices")
            hashes = [
                _require_sha256(r["packed_sha256"], "team.packed_sha256")
                for r in normalized_records
            ]
            if len(set(hashes)) != len(hashes):
                raise ValueError(f"v3 {label} contains duplicate packed teams")
            quintile_counts = {
                quintile: sum(record["quintile"] == quintile for record in records)
                for quintile in (1, 2, 3, 4, 5)
            }
            if set(quintile_counts.values()) != {expected_per_quintile}:
                raise ValueError(f"v3 {label} does not satisfy quintile allocation")
            side_records[label] = normalized_records

        n_battles = manifest.get("n_battles")
        if (
            not isinstance(n_battles, int)
            or isinstance(n_battles, bool)
            or n_battles <= 0
            or len(side_records["player"]) != n_battles
            or len(side_records["opponent"]) != n_battles
        ):
            raise ValueError("v3 n_battles must equal both side lengths")
        player_hashes = {
            _require_sha256(r["packed_sha256"], "team.packed_sha256")
            for r in side_records["player"]
        }
        opponent_hashes = {
            _require_sha256(r["packed_sha256"], "team.packed_sha256")
            for r in side_records["opponent"]
        }
        if player_hashes & opponent_hashes:
            raise ValueError("v3 player/opponent packed teams must be disjoint")

        player_provider = FixedTeamProvider(
            battle_format,
            player_cfg["set"],
            player_cfg["indices"],
            records=side_records["player"],
            strict=True,
        )
        opponent_provider = FixedTeamProvider(
            battle_format,
            opponent_cfg["set"],
            opponent_cfg["indices"],
            records=side_records["opponent"],
            strict=True,
        )
        if (
            len(player_provider._files) != dataset["pool_size"]
            or len(opponent_provider._files) != dataset["pool_size"]
        ):
            raise ValueError("v3 dataset pool_size differs from the active pool")
        return FixedTeamCombo(
            player_provider,
            opponent_provider,
            manifest_hash,
            {
                "version": version,
                "mode": mode,
                "immutable": True,
                "battle_format": battle_format,
                "split": manifest["split"],
                "n_battles": n_battles,
                "dataset": dict(dataset),
                "protected_ledger_sha256": manifest["protected_ledger_sha256"],
                "description": manifest.get("description"),
                "custom_purpose": manifest.get("custom_purpose"),
            },
        )

    for label, cfg in (("player", player_cfg), ("opponent", opponent_cfg)):
        set_name = cfg.get("set")
        if set_name not in METAMON_SET_NAMES:
            raise ValueError(
                f"{label}.set {set_name!r} invalid; must be one of "
                f"{sorted(METAMON_SET_NAMES)}"
            )
        if not cfg.get("indices"):
            raise ValueError(f"{label}.indices missing or empty")

    player_provider = FixedTeamProvider(
        battle_format, player_cfg["set"], player_cfg["indices"]
    )
    opponent_provider = FixedTeamProvider(
        battle_format, opponent_cfg["set"], opponent_cfg["indices"]
    )
    return FixedTeamCombo(
        player_provider,
        opponent_provider,
        manifest_hash,
        {
            "version": version,
            "mode": mode,
            "battle_format": battle_format,
            "n_battles": manifest.get("n_battles"),
            "description": manifest.get("description"),
            "custom_purpose": manifest.get("custom_purpose"),
        },
    )


def load_random_team(id=None, vgc=False):
    if id == None:
        team_id = randint(1, 14)
    else:
        team_id = id
    if vgc is True:
        print(f"Loading VGC team {team_id}")
        with open(
            f"poke_env/data/static/teams/gen9vgc2025regi/gen9vgc2025regi{team_id}.txt",
            "r",
        ) as f:
            team = f.read()
    else:
        with open(f"poke_env/data/static/teams/gen9ou/gen9ou{team_id}.txt", "r") as f:
            team = f.read()
    return team


def get_custom_bot_class(bot_name: str):
    """
    Get a custom bot class by name from the bots folder.

    Args:
        bot_name: The name of the bot (without _bot suffix)

    Returns:
        The bot class if found, None otherwise
    """
    from pokechamp.llm_player import LLMPlayer

    try:
        # Import the bot module
        module_name = f"bots.{bot_name}_bot"
        module = importlib.import_module(module_name)

        # Find the bot class in the module
        for name, obj in inspect.getmembers(module):
            if inspect.isclass(obj) and issubclass(obj, LLMPlayer) and obj != LLMPlayer:
                return obj

        return None
    except ImportError:
        return None


def get_llm_player(
    args,
    backend: str,
    prompt_algo: str,
    name: str,
    KEY: str = "",
    battle_format="gen9ou",
    llm_backend=None,
    device=0,
    PNUMBER1: str = "",
    USERNAME: str = "",
    PASSWORD: str = "",
    online: bool = False,
    use_timeout: bool = True,
    timeout_seconds: int = 90,
    enable_dynamic_flags: bool = False,
    enable_dynamic_calcs: bool = False,
    enable_showdown_oracle: bool = False,
    enable_llm_lead_selection: bool = False,
) -> Player:
    from pokechamp.llm_player import LLMPlayer
    from pokechamp.prompts import prompt_translate, state_translate2, state_translate3

    # Lazy imports to avoid circular dependency at module level
    from pokechamp.mcp_player import MCPPlayer
    from pokechamp.llm_vgc_player import LLMVGCPlayer

    server_config = None
    if online:
        server_config = ShowdownServerConfiguration
    if USERNAME == "":
        USERNAME = name

    if prompt_algo == "mcp":
        print(f"[DEBUG] Creating MCPPlayer")
        return MCPPlayer(
            battle_format=battle_format,
            api_key=KEY,
            backend=backend,
            temperature=args.temperature,
            prompt_algo=prompt_algo,
            log_dir=args.log_dir,
            account_configuration=AccountConfiguration(
                f"{USERNAME}{PNUMBER1}", PASSWORD
            ),
            server_configuration=server_config,
            save_replays=args.log_dir,
            prompt_translate=(
                state_translate3 if "vgc" in battle_format.lower() else state_translate2
            ),
            device=device,
            llm_backend=llm_backend,
            enable_dynamic_flags=enable_dynamic_flags,
            enable_dynamic_calcs=enable_dynamic_calcs,
            enable_showdown_oracle=enable_showdown_oracle,
            enable_llm_lead_selection=enable_llm_lead_selection,
        )
    if name == "abyssal":
        return AbyssalPlayer(
            battle_format=battle_format,
            account_configuration=AccountConfiguration(
                f"{USERNAME}{PNUMBER1}", PASSWORD
            ),
            server_configuration=server_config,
        )
    elif name == "max_power":
        return MaxBasePowerPlayer(
            battle_format=battle_format,
            account_configuration=AccountConfiguration(
                f"{USERNAME}{PNUMBER1}", PASSWORD
            ),
            server_configuration=server_config,
        )
    elif name == "random":
        return RandomPlayer(
            battle_format=battle_format,
            account_configuration=AccountConfiguration(
                f"{USERNAME}{PNUMBER1}", PASSWORD
            ),
            server_configuration=server_config,
        )
    elif name == "one_step":
        return OneStepPlayer(
            battle_format=battle_format,
            account_configuration=AccountConfiguration(
                f"{USERNAME}{PNUMBER1}", PASSWORD
            ),
            server_configuration=server_config,
        )
    elif "pokellmon" in name:
        if use_timeout and online:
            from pokechamp.timeout_llm_player import PokellmonTimeoutLLMPlayer

            return PokellmonTimeoutLLMPlayer(
                battle_format=battle_format,
                api_key=KEY,
                backend=backend,
                temperature=args.temperature,
                prompt_algo=prompt_algo,
                log_dir=args.log_dir,
                account_configuration=AccountConfiguration(
                    f"{USERNAME}{PNUMBER1}", PASSWORD
                ),
                server_configuration=server_config,
                save_replays=args.log_dir,
                device=device,
                llm_backend=llm_backend,
                timeout_seconds=timeout_seconds,
            )
        else:
            return LLMPlayer(
                battle_format=battle_format,
                api_key=KEY,
                backend=backend,
                temperature=args.temperature,
                prompt_algo=prompt_algo,
                log_dir=args.log_dir,
                account_configuration=AccountConfiguration(
                    f"{USERNAME}{PNUMBER1}", PASSWORD
                ),
                server_configuration=server_config,
                save_replays=args.log_dir,
                device=device,
                llm_backend=llm_backend,
                enable_dynamic_flags=enable_dynamic_flags,
                enable_dynamic_calcs=enable_dynamic_calcs,
                enable_showdown_oracle=enable_showdown_oracle,
                enable_llm_lead_selection=enable_llm_lead_selection,
            )
    elif "pokechamp" in name:
        # Use VGC player for VGC formats, timeout player for online mode, regular player for others
        if "vgc" in battle_format:
            return LLMVGCPlayer(
                battle_format=battle_format,
                api_key=KEY,
                backend=backend,
                temperature=args.temperature,
                prompt_algo=prompt_algo,
                log_dir=args.log_dir,
                account_configuration=AccountConfiguration(
                    f"{USERNAME}{PNUMBER1}", PASSWORD
                ),
                server_configuration=server_config,
                save_replays=args.log_dir,
                prompt_translate=state_translate3,
                device=device,
                llm_backend=llm_backend,
            )
        elif use_timeout and online:
            from pokechamp.timeout_llm_player import TimeoutLLMPlayer

            return TimeoutLLMPlayer(
                battle_format=battle_format,
                api_key=KEY,
                backend=backend,
                temperature=args.temperature,
                prompt_algo=prompt_algo,
                log_dir=args.log_dir,
                account_configuration=AccountConfiguration(
                    f"{USERNAME}{PNUMBER1}", PASSWORD
                ),
                server_configuration=server_config,
                save_replays=args.log_dir,
                prompt_translate=state_translate2,
                device=device,
                llm_backend=llm_backend,
                timeout_seconds=timeout_seconds,
                enable_dynamic_flags=enable_dynamic_flags,
                enable_dynamic_calcs=enable_dynamic_calcs,
                enable_showdown_oracle=enable_showdown_oracle,
                enable_llm_lead_selection=enable_llm_lead_selection,
            )
        else:
            return LLMPlayer(
                battle_format=battle_format,
                api_key=KEY,
                backend=backend,
                temperature=args.temperature,
                prompt_algo=prompt_algo,
                log_dir=args.log_dir,
                account_configuration=AccountConfiguration(
                    f"{USERNAME}{PNUMBER1}", PASSWORD
                ),
                server_configuration=server_config,
                save_replays=args.log_dir,
                prompt_translate=state_translate2,
                device=device,
                llm_backend=llm_backend,
                enable_dynamic_flags=enable_dynamic_flags,
                enable_dynamic_calcs=enable_dynamic_calcs,
                enable_showdown_oracle=enable_showdown_oracle,
                enable_llm_lead_selection=enable_llm_lead_selection,
            )
    elif "vgc" in name:
        return LLMVGCPlayer(
            battle_format=battle_format,
            api_key=KEY,
            backend=backend,
            temperature=args.temperature,
            prompt_algo=prompt_algo,
            log_dir=args.log_dir,
            account_configuration=AccountConfiguration(
                f"{USERNAME}{PNUMBER1}", PASSWORD
            ),
            server_configuration=server_config,
            save_replays=args.log_dir,
            # Use state_translate3 for VGC formats, state_translate2 for others
            prompt_translate=(
                state_translate3 if "vgc" in battle_format.lower() else state_translate2
            ),
            device=device,
            llm_backend=llm_backend,
        )
    elif "pokechamp" in name:
        return LLMPlayer(
            battle_format=battle_format,
            api_key=KEY,
            backend=backend,
            temperature=args.temperature,
            prompt_algo=prompt_algo,
            #    prompt_algo="minimax",
            #    prompt_algo="io",
            log_dir=args.log_dir,
            account_configuration=AccountConfiguration(
                f"{USERNAME}{PNUMBER1}", PASSWORD
            ),
            server_configuration=server_config,
            save_replays=args.log_dir,
            #    prompt_translate=prompt_translate,
            prompt_translate=(
                state_translate3 if "vgc" in battle_format.lower() else state_translate2
            ),
            device=device,
            llm_backend=llm_backend,
            enable_dynamic_flags=enable_dynamic_flags,
            enable_dynamic_calcs=enable_dynamic_calcs,
            enable_showdown_oracle=enable_showdown_oracle,
        )
    else:
        # Try to find a custom bot in the bots folder
        custom_bot_class = get_custom_bot_class(name)
        if custom_bot_class:
            return custom_bot_class(
                battle_format=battle_format,
                api_key=KEY,
                backend=backend,
                temperature=args.temperature,
                log_dir=args.log_dir,
                account_configuration=AccountConfiguration(
                    f"{USERNAME}{PNUMBER1}", PASSWORD
                ),
                server_configuration=server_config,
                save_replays=args.log_dir,
                device=device,
                llm_backend=llm_backend,
            )
        else:
            raise ValueError(f"Bot not found: {name}")
