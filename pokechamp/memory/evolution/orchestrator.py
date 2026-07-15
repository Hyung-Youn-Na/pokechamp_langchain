"""Crash-resumable immutable lineage orchestrator."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .artifacts import atomic_write_json, read_json, sha256_file
from .journal import DurableFileLock, EventJournal
from .models import (
    Assignment,
    BattleArtifact,
    ChildDraft,
    ProtectedSplitLedger,
    RunnerPaths,
)
from .postbattle import PostBattleUpdater
from .runner import (
    BattleRunner,
    BattleStartedWithoutResultError,
    PreActionTransportError,
)
from .snapshots import Snapshot, SnapshotRepository


class EvolutionError(RuntimeError):
    pass


class FatalAssignmentError(EvolutionError):
    pass


class PostrunExhaustedError(EvolutionError):
    pass


@dataclass(frozen=True, slots=True)
class OrchestratorResult:
    assignment_id: str
    parent_hash: str
    child_hash: str
    experience_index: int
    resumed: bool


class EvolutionOrchestrator:
    """Execute one assignment at a time with a journal-derived state machine."""

    DEFAULT_CHECKPOINTS = frozenset({10, 20, 30})

    def __init__(
        self,
        root: Path | str,
        *,
        snapshots: SnapshotRepository,
        runner: BattleRunner,
        updater: PostBattleUpdater,
        protected_ledger: ProtectedSplitLedger | None = None,
        max_pre_action_retries: int = 3,
        max_postrun_retries: int = 3,
        max_experience_index: int = 30,
        checkpoints: frozenset[int] = DEFAULT_CHECKPOINTS,
    ) -> None:
        self.root = Path(root)
        self.snapshots = snapshots
        self.runner = runner
        self.updater = updater
        if protected_ledger is None:
            raise ValueError("a content-bound protected split ledger is required")
        if max_pre_action_retries < 0 or max_postrun_retries < 0:
            raise ValueError("retry budgets must be non-negative")
        if max_experience_index <= 0:
            raise ValueError("max_experience_index must be positive")
        if any(
            type(index) is not int or index <= 0 or index > max_experience_index
            for index in checkpoints
        ):
            raise ValueError("checkpoints must fit the lineage experience range")
        self.protected = protected_ledger
        self.max_pre_action_retries = max_pre_action_retries
        self.max_postrun_retries = max_postrun_retries
        self.max_experience_index = max_experience_index
        self.checkpoints = frozenset(checkpoints)
        self.journal = EventJournal(self.root / "events.jsonl")

    @staticmethod
    def _safe_component(value: str) -> str:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in value)
        if not safe:
            raise ValueError("empty path component")
        return safe

    def paths_for(self, assignment: Assignment) -> RunnerPaths:
        lineage = self._safe_component(assignment.lineage_id)
        assignment_dir = (
            self.root
            / "lineages"
            / lineage
            / "assignments"
            / f"{assignment.experience_index:04d}"
        )
        return RunnerPaths(
            assignment_dir=assignment_dir,
            result_path=assignment_dir / "battle-result.json",
            lifecycle_path=assignment_dir / "battle-lifecycle.jsonl",
            log_dir=assignment_dir / "battle",
        )

    @staticmethod
    def _normalise_hash(value: Any) -> str:
        if not isinstance(value, str):
            raise FatalAssignmentError("SHA-256 digest must be a string")
        digest = value.removeprefix("sha256:")
        if len(digest) != 64 or any(
            character not in "0123456789abcdef" for character in digest
        ):
            raise FatalAssignmentError(f"invalid SHA-256 digest: {value!r}")
        return digest

    def _assert_assignment_provenance(self, assignment: Assignment) -> None:
        required = {
            "manifest_path": assignment.manifest_path,
            "manifest_hash": assignment.manifest_hash,
            "player_team_fingerprint": assignment.player_team_fingerprint,
            "opponent_team_fingerprint": assignment.opponent_team_fingerprint,
        }
        missing = sorted(key for key, value in required.items() if not value)
        if missing:
            raise FatalAssignmentError(
                f"training assignment provenance missing: {missing}"
            )
        manifest_path = Path(assignment.manifest_path)
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise FatalAssignmentError("assignment manifest is missing/invalid")
        if self._normalise_hash(sha256_file(manifest_path)) != self._normalise_hash(
            assignment.manifest_hash
        ):
            raise FatalAssignmentError("assignment manifest digest mismatch")
        manifest = read_json(manifest_path)
        if (
            not isinstance(manifest, Mapping)
            or manifest.get("schema") != "pokechamp-fixed-team-manifest-v3"
            or manifest.get("immutable") is not True
            or str(manifest.get("split", "")).lower() != assignment.split.lower()
        ):
            raise FatalAssignmentError(
                "assignment requires immutable v3 split manifest"
            )
        expected_ledger = self._normalise_hash(manifest.get("protected_ledger_sha256"))
        if len(expected_ledger) != 64 or expected_ledger != self._normalise_hash(
            self.protected.source_sha256
        ):
            raise FatalAssignmentError("protected ledger/manifest digest mismatch")
        try:
            player_rows = manifest["player"]["teams"]
            opponent_rows = manifest["opponent"]["teams"]
            player = player_rows[assignment.team_offset]
            opponent = opponent_rows[assignment.team_offset]
        except (KeyError, IndexError, TypeError) as exc:
            raise FatalAssignmentError("assignment manifest row is missing") from exc
        if not isinstance(player, Mapping) or not isinstance(opponent, Mapping):
            raise FatalAssignmentError("assignment manifest row is invalid")
        fingerprints = (
            (assignment.player_team_fingerprint, player.get("packed_sha256")),
            (assignment.opponent_team_fingerprint, opponent.get("packed_sha256")),
        )
        if any(
            self._normalise_hash(expected) != self._normalise_hash(observed)
            for expected, observed in fingerprints
        ):
            raise FatalAssignmentError("assignment manifest row fingerprint mismatch")

    def _events(self, assignment_id: str) -> list[dict[str, Any]]:
        return self.journal.for_assignment(assignment_id)

    @staticmethod
    def _event(events: list[dict[str, Any]], event_type: str) -> dict[str, Any] | None:
        return next(
            (event for event in events if event["event_type"] == event_type), None
        )

    def _append(
        self,
        assignment: Assignment,
        event_type: str,
        key_suffix: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.journal.append(
            event_type,
            assignment_id=assignment.assignment_id,
            idempotency_key=f"{assignment.assignment_id}:{key_suffix}",
            payload=payload,
        )

    def _write_or_verify_assignment(self, assignment: Assignment, path: Path) -> None:
        expected = assignment.to_dict()
        if path.exists():
            if read_json(path) != expected:
                raise FatalAssignmentError("assignment.json changed across resume")
            return
        atomic_write_json(path, expected, exclusive=True)

    def _record_started_if_present(
        self, assignment: Assignment, paths: RunnerPaths
    ) -> bool:
        checker = getattr(self.runner, "battle_started", None)
        if callable(checker):
            try:
                started = bool(checker(paths.lifecycle_path, assignment))
            except TypeError:
                started = bool(checker(paths.lifecycle_path))
        else:
            started = False
        if (
            started
            and self._event(self._events(assignment.assignment_id), "battle_started")
            is None
        ):
            self._append(
                assignment,
                "battle_started",
                "battle-started",
                {"lifecycle_path": str(paths.lifecycle_path)},
            )
        return started

    def _commit_existing_result(
        self, assignment: Assignment, paths: RunnerPaths
    ) -> BattleArtifact | None:
        if not paths.result_path.is_file():
            return None
        reader = getattr(self.runner, "read_result", None)
        if callable(reader):
            artifact = reader(paths.result_path, assignment)
        else:
            value = read_json(paths.result_path)
            if not isinstance(value, Mapping):
                raise FatalAssignmentError("result is not an object")
            artifact = BattleArtifact.from_mapping(value)
        if artifact.assignment_id != assignment.assignment_id:
            raise FatalAssignmentError("result assignment mismatch")
        # A durable terminal result proves the battle had started.  This also
        # gives custom/in-process runners the same event ordering contract as
        # the subprocess lifecycle file.
        if (
            self._event(self._events(assignment.assignment_id), "battle_started")
            is None
        ):
            self._append(
                assignment,
                "battle_started",
                "battle-started",
                {"inferred_from_result": True},
            )
        self._append(
            assignment,
            "result_committed",
            "result",
            {
                "result_path": str(paths.result_path),
                "result_sha256": sha256_file(paths.result_path),
                "artifact_hash": artifact.artifact_hash,
                "battle_tag": artifact.battle_tag,
            },
        )
        return artifact

    @staticmethod
    def _draft_to_dict(
        draft: ChildDraft,
        *,
        assignment: Assignment,
        parent: Snapshot,
        artifact: BattleArtifact,
    ) -> dict[str, Any]:
        return {
            "schema": "pokechamp-evolution-postrun-draft-v1",
            "assignment_id": assignment.assignment_id,
            "parent_hash": parent.snapshot_hash,
            "artifact_hash": artifact.artifact_hash,
            "episodes": list(draft.episodes),
            "guides": dict(draft.guides),
            "skills": list(draft.skills),
            "audit": dict(draft.audit),
            "changed_layers": sorted(draft.changed_layers),
            "episode_id": draft.episode_id,
            "candidate_disposition": draft.candidate_disposition,
        }

    @staticmethod
    def _draft_from_dict(value: Mapping[str, Any]) -> ChildDraft:
        return ChildDraft(
            episodes=tuple(dict(v) for v in value.get("episodes", ())),
            guides=dict(value.get("guides", {})),
            skills=tuple(dict(v) for v in value.get("skills", ())),
            audit=dict(value.get("audit", {})),
            changed_layers=frozenset(str(v) for v in value.get("changed_layers", ())),
            episode_id=str(value.get("episode_id", "")),
            candidate_disposition=str(value.get("candidate_disposition", "none")),
        )

    @staticmethod
    def _validate_draft_identity(
        value: Mapping[str, Any],
        *,
        assignment: Assignment,
        parent_hash: str,
        artifact_hash: str,
    ) -> None:
        expected_identity = {
            "schema": "pokechamp-evolution-postrun-draft-v1",
            "assignment_id": assignment.assignment_id,
            "parent_hash": parent_hash,
            "artifact_hash": artifact_hash,
        }
        if any(
            value.get(key) != expected for key, expected in expected_identity.items()
        ):
            raise FatalAssignmentError("postrun draft identity mismatch")

    def _load_or_author_draft(
        self,
        assignment: Assignment,
        parent: Snapshot,
        artifact: BattleArtifact,
        paths: RunnerPaths,
    ) -> ChildDraft:
        postrun_dir = paths.assignment_dir / "postrun"
        postrun_dir.mkdir(parents=True, exist_ok=True)
        draft_path = postrun_dir / "draft.json"
        if draft_path.exists():
            value = read_json(draft_path)
            if not isinstance(value, Mapping):
                raise FatalAssignmentError("postrun draft is not an object")
            events = self._events(assignment.assignment_id)
            committed = self._event(events, "postrun_draft_committed")
            self._validate_draft_identity(
                value,
                assignment=assignment,
                parent_hash=parent.snapshot_hash,
                artifact_hash=artifact.artifact_hash,
            )
            draft_sha256 = sha256_file(draft_path)
            commit_payload = {
                "draft_path": str(draft_path),
                "draft_sha256": draft_sha256,
                "assignment_id": assignment.assignment_id,
                "parent_hash": parent.snapshot_hash,
                "artifact_hash": artifact.artifact_hash,
            }
            if committed is None:
                # ``atomic_write_json`` fsyncs and installs the complete draft
                # before the journal append.  A crash in that narrow window
                # leaves an orphan that is safe to adopt only after binding it
                # to the already-committed result and current parent above.
                self._append(
                    assignment,
                    "postrun_draft_committed",
                    "postrun-draft",
                    commit_payload,
                )
            elif committed.get("payload", {}) != commit_payload:
                raise FatalAssignmentError("postrun draft digest mismatch")
            return self._draft_from_dict(value)

        events = self._events(assignment.assignment_id)
        failed_attempts = sum(
            event["event_type"] == "postrun_attempt_failed" for event in events
        )
        # ``max_postrun_retries`` is a retry budget after the first attempt.
        # With the protocol default of three, attempts 1..4 are permitted.
        if failed_attempts > self.max_postrun_retries:
            raise PostrunExhaustedError(assignment.assignment_id)
        if failed_attempts:
            prior_failure = next(
                event
                for event in reversed(events)
                if event["event_type"] == "postrun_attempt_failed"
            )
            restorer = getattr(self.updater, "restore_postrun_failure", None)
            if callable(restorer):
                restorer(str(prior_failure.get("payload", {}).get("error", "")))
        parent_hash_before = parent.snapshot_hash
        attempt = failed_attempts + 1
        attempt_setter = getattr(self.updater, "set_postrun_attempt", None)
        if callable(attempt_setter):
            attempt_setter(attempt)
        try:
            draft = self.updater.update(parent, artifact, assignment)
        except Exception as exc:
            # Re-open verifies every parent byte and the manifest identity.
            self.snapshots.open(parent_hash_before)
            self._append(
                assignment,
                "postrun_attempt_failed",
                f"postrun-failed-{attempt}",
                {
                    "attempt": attempt,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            if attempt > self.max_postrun_retries:
                self._append(
                    assignment,
                    "lineage_failed",
                    "fatal",
                    {"reason": "postrun_retries_exhausted"},
                )
                raise PostrunExhaustedError(assignment.assignment_id) from exc
            raise
        payload = self._draft_to_dict(
            draft,
            assignment=assignment,
            parent=parent,
            artifact=artifact,
        )
        atomic_write_json(draft_path, payload, exclusive=True)
        self._append(
            assignment,
            "postrun_draft_committed",
            "postrun-draft",
            {
                "draft_path": str(draft_path),
                "draft_sha256": sha256_file(draft_path),
                "assignment_id": assignment.assignment_id,
                "parent_hash": parent.snapshot_hash,
                "artifact_hash": artifact.artifact_hash,
            },
        )
        return draft

    def _write_checkpoint(self, assignment: Assignment, child: Snapshot) -> None:
        if assignment.experience_index not in self.checkpoints:
            return
        ref_dir = (
            self.root
            / "lineages"
            / self._safe_component(assignment.lineage_id)
            / "refs"
        )
        ref_path = ref_dir / f"S{assignment.experience_index:02d}.json"
        value = {
            "lineage_id": assignment.lineage_id,
            "experience_index": assignment.experience_index,
            "snapshot_hash": child.snapshot_hash,
            "parent_hash": child.parent_hash,
        }
        if ref_path.exists():
            if read_json(ref_path) != value:
                raise FatalAssignmentError(f"checkpoint ref conflict: {ref_path}")
        else:
            atomic_write_json(ref_path, value, exclusive=True)
        self._append(
            assignment,
            "checkpoint_published",
            f"checkpoint-S{assignment.experience_index:02d}",
            {"ref_path": str(ref_path), "snapshot_hash": child.snapshot_hash},
        )

    def _resume_published(
        self, assignment: Assignment, events: list[dict[str, Any]]
    ) -> Snapshot | None:
        event = self._event(events, "snapshot_published")
        if event is None:
            return None
        child_hash = str(event.get("payload", {}).get("child_hash", ""))
        child = self.snapshots.open(child_hash)
        if child.parent_hash != assignment.parent_hash.removeprefix("sha256:"):
            raise FatalAssignmentError("published child has wrong parent")
        self._write_checkpoint(assignment, child)
        self._append(
            assignment,
            "assignment_completed",
            "complete",
            {"child_hash": child.snapshot_hash},
        )
        return child

    def _verify_committed_artifacts(
        self,
        assignment: Assignment,
        parent: Snapshot,
        paths: RunnerPaths,
        events: list[dict[str, Any]],
    ) -> None:
        result_event = self._event(events, "result_committed")
        if result_event is not None:
            if not paths.result_path.is_file():
                raise FatalAssignmentError("committed battle result is missing")
            if result_event.get("payload", {}).get("result_sha256") != sha256_file(
                paths.result_path
            ):
                raise FatalAssignmentError("committed battle result digest mismatch")
        draft_path = paths.assignment_dir / "postrun" / "draft.json"
        draft_event = self._event(events, "postrun_draft_committed")
        if draft_event is not None and not draft_path.exists():
            raise FatalAssignmentError("committed postrun draft is missing")
        if not draft_path.exists():
            return
        value = read_json(draft_path)
        if not isinstance(value, Mapping):
            raise FatalAssignmentError("postrun draft is not an object")
        if result_event is None:
            raise FatalAssignmentError("postrun draft exists before result commit")
        result_artifact_hash = str(
            result_event.get("payload", {}).get("artifact_hash", "")
        )
        self._validate_draft_identity(
            value,
            assignment=assignment,
            parent_hash=parent.snapshot_hash,
            artifact_hash=result_artifact_hash,
        )
        if draft_event is None:
            # Valid orphan from the atomic-file/journal crash window.  The
            # normal draft loader will append the missing event after it has
            # rehydrated and revalidated the committed BattleArtifact.
            return
        payload = draft_event.get("payload", {})
        if (
            payload.get("draft_sha256") != sha256_file(draft_path)
            or payload.get("assignment_id") != assignment.assignment_id
            or payload.get("parent_hash") != parent.snapshot_hash
            or payload.get("artifact_hash") != result_artifact_hash
            or payload.get("draft_path") != str(draft_path)
        ):
            raise FatalAssignmentError("postrun draft digest mismatch")

    def run_assignment(self, assignment: Assignment) -> OrchestratorResult:
        if assignment.experience_index > self.max_experience_index:
            raise FatalAssignmentError(
                "lineage experience index exceeds " f"S{self.max_experience_index}"
            )
        self._assert_assignment_provenance(assignment)
        self.protected.assert_training_assignment(assignment)
        parent = self.snapshots.open(assignment.parent_hash)
        if assignment.experience_index != parent.experience_index + 1:
            raise FatalAssignmentError("assignment index does not follow parent")
        if parent.experience_index > 0 and str(
            parent.manifest.get("lineage_id", "")
        ) != str(assignment.lineage_id):
            raise FatalAssignmentError("assignment parent belongs to another lineage")
        paths = self.paths_for(assignment)
        paths.assignment_dir.mkdir(parents=True, exist_ok=True)
        lineage_lock = (
            self.root
            / "lineages"
            / self._safe_component(assignment.lineage_id)
            / "lineage.lock"
        )
        with DurableFileLock(lineage_lock):
            self._write_or_verify_assignment(
                assignment, paths.assignment_dir / "assignment.json"
            )
            before = self._events(assignment.assignment_id)
            resumed = bool(before)
            self._append(
                assignment,
                "assignment_planned",
                "planned",
                {"assignment_fingerprint": assignment.fingerprint},
            )
            events = self._events(assignment.assignment_id)
            if self._event(events, "lineage_failed"):
                raise FatalAssignmentError(
                    f"lineage already failed at {assignment.assignment_id}"
                )
            self._verify_committed_artifacts(assignment, parent, paths, events)
            published = self._resume_published(assignment, events)
            if published is not None:
                return OrchestratorResult(
                    assignment.assignment_id,
                    parent.snapshot_hash,
                    published.snapshot_hash,
                    assignment.experience_index,
                    True,
                )

            artifact = self._commit_existing_result(assignment, paths)
            events = self._events(assignment.assignment_id)
            started = self._record_started_if_present(assignment, paths) or bool(
                self._event(events, "battle_started")
            )
            if artifact is None and started:
                self._append(
                    assignment,
                    "lineage_failed",
                    "fatal",
                    {"reason": "battle_started_without_result"},
                )
                raise FatalAssignmentError("battle started without a durable result")

            if artifact is None:
                failures = sum(
                    event["event_type"] == "pre_action_transport_failure"
                    for event in self._events(assignment.assignment_id)
                )
                # The first call is not a retry.  A budget of three permits
                # attempts 1..4 and fails only after the fourth transport
                # failure.
                while failures <= self.max_pre_action_retries:
                    attempt = failures + 1
                    try:
                        artifact = self.runner.run(assignment, paths)
                        self._record_started_if_present(assignment, paths)
                        artifact = (
                            self._commit_existing_result(assignment, paths) or artifact
                        )
                        # A custom fake runner may return an artifact rather than
                        # writing the contract file; persist it before postrun.
                        if not paths.result_path.exists():
                            atomic_write_json(
                                paths.result_path, artifact.to_dict(), exclusive=True
                            )
                            artifact = (
                                self._commit_existing_result(assignment, paths)
                                or artifact
                            )
                        break
                    except PreActionTransportError as exc:
                        failures = attempt
                        self._append(
                            assignment,
                            "pre_action_transport_failure",
                            f"pre-action-{attempt}",
                            {"attempt": attempt, "error": str(exc)},
                        )
                    except BattleStartedWithoutResultError as exc:
                        self._record_started_if_present(assignment, paths)
                        self._append(
                            assignment,
                            "lineage_failed",
                            "fatal",
                            {
                                "reason": "battle_started_without_result",
                                "error": str(exc),
                            },
                        )
                        raise FatalAssignmentError(str(exc)) from exc
                if artifact is None:
                    self._append(
                        assignment,
                        "lineage_failed",
                        "fatal",
                        {"reason": "pre_action_retries_exhausted"},
                    )
                    raise FatalAssignmentError("pre-action transport retries exhausted")

            # This assertion is the transaction boundary: result first, authoring second.
            if (
                self._event(self._events(assignment.assignment_id), "result_committed")
                is None
            ):
                raise FatalAssignmentError("postrun attempted before result commit")

            draft = self._load_or_author_draft(assignment, parent, artifact, paths)
            child = self.snapshots.publish(
                parent_hash=parent.snapshot_hash,
                experience_index=assignment.experience_index,
                lineage_id=assignment.lineage_id,
                assignment_id=assignment.assignment_id,
                episodes=draft.episodes,
                guides=draft.guides,
                skills=draft.skills,
                audit=draft.audit,
                allowed_changes=draft.changed_layers,
                require_one_episode=True,
                relationship="lineage_child",
                metadata={
                    "episode_id": draft.episode_id,
                    "candidate_disposition": draft.candidate_disposition,
                },
            )
            self._append(
                assignment,
                "snapshot_published",
                "snapshot",
                {
                    "parent_hash": parent.snapshot_hash,
                    "child_hash": child.snapshot_hash,
                    "experience_index": assignment.experience_index,
                },
            )
            self._write_checkpoint(assignment, child)
            self._append(
                assignment,
                "assignment_completed",
                "complete",
                {"child_hash": child.snapshot_hash},
            )
            return OrchestratorResult(
                assignment.assignment_id,
                parent.snapshot_hash,
                child.snapshot_hash,
                assignment.experience_index,
                resumed,
            )


__all__ = [
    "EvolutionError",
    "EvolutionOrchestrator",
    "FatalAssignmentError",
    "OrchestratorResult",
    "PostrunExhaustedError",
]
