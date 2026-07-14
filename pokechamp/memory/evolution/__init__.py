"""Immutable post-battle L4/L5 evolution primitives."""

from .authoring import (
    AuthoringError,
    DurableModelAuthor,
    DurableModelReplayJudge,
    DurableResponseStore,
    ModelIdentity,
    assert_same_backbone,
    backbone_family,
    canonical_backend_spec,
)
from .gates import (
    AcceptingMechanicsValidator,
    BuiltinPokemonMechanicsValidator,
    NormalizedContradictionDetector,
)
from .journal import EventJournal, JournalCorruptionError
from .models import Assignment, BattleArtifact, ProtectedSplitLedger, ReplayVerdict
from .orchestrator import EvolutionOrchestrator
from .postbattle import ArtifactAuthor, PostBattleUpdater, StaticReplayJudge
from .runner import SubprocessBattleRunner, SubprocessRunnerConfig
from .snapshots import (
    Snapshot,
    SnapshotDiffError,
    SnapshotIntegrityError,
    SnapshotRepository,
    derive_arm_snapshot,
)

__all__ = [
    "AcceptingMechanicsValidator",
    "ArtifactAuthor",
    "Assignment",
    "AuthoringError",
    "BattleArtifact",
    "BuiltinPokemonMechanicsValidator",
    "DurableModelAuthor",
    "DurableModelReplayJudge",
    "DurableResponseStore",
    "EventJournal",
    "EvolutionOrchestrator",
    "JournalCorruptionError",
    "ModelIdentity",
    "NormalizedContradictionDetector",
    "PostBattleUpdater",
    "ProtectedSplitLedger",
    "ReplayVerdict",
    "Snapshot",
    "SnapshotDiffError",
    "SnapshotIntegrityError",
    "SnapshotRepository",
    "StaticReplayJudge",
    "SubprocessBattleRunner",
    "SubprocessRunnerConfig",
    "assert_same_backbone",
    "backbone_family",
    "canonical_backend_spec",
    "derive_arm_snapshot",
]
