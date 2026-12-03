"""Workspace authority, idempotent operations and checkpoints."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from threading import RLock
from typing import Any, Callable, Iterable, Mapping

from ..artifacts import BundleReader, BundleWriter, Preview, PublicationReceipt, create_preview
from ..compose import ComposeEngine, ConflictPolicy
from ..errors import WorkspaceError
from ..migration import RebaseCandidate, build_candidate
from ..model import Layer, ResourceId, Snapshot, SourceRef, canonical_json, deep_copy
from ..provenance import OriginJournal
from ..references import build_reference_graph, rename_resource
from ..schema import SchemaRegistry


@dataclass(frozen=True)
class OperationReceipt:
    operation_id: str
    action: str
    revision: int
    fingerprint: str
    result: Mapping[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "action": self.action,
            "revision": self.revision,
            "fingerprint": self.fingerprint,
            "result": deep_copy(dict(self.result)),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "OperationReceipt":
        return cls(str(value["operation_id"]), str(value["action"]), int(value["revision"]), str(value["fingerprint"]), deep_copy(value.get("result", {})))


@dataclass(frozen=True)
class RebaseReceipt(OperationReceipt):
    """Receipt for a successful rebase, carrying both schema digests."""

    old_schema_revision: str = ""
    new_schema_revision: str = ""
    old_resource_digest: str = ""
    new_resource_digest: str = ""
    semantic_changes: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        value = super().as_dict()
        value["result"] = {
            **value["result"],
            "old_schema_revision": self.old_schema_revision,
            "new_schema_revision": self.new_schema_revision,
            "old_resource_digest": self.old_resource_digest,
            "new_resource_digest": self.new_resource_digest,
            "semantic_changes": deep_copy(dict(self.semantic_changes)),
        }
        return value


@dataclass
class RebaseCandidateState:
    """A staged rebase visible to preview while the old schema stays active."""

    target_registry: SchemaRegistry
    candidate: RebaseCandidate
    operation_id: str = ""
    fingerprint: str = ""
    started_revision: int = 0

    def summary(self) -> dict[str, Any]:
        return self.candidate.as_dict()


def _snapshot_resource_digest(snapshot: Snapshot) -> str:
    from ..artifacts.canonical import resource_digest
    return resource_digest(snapshot.resources)


class Workspace:
    FORMAT = "schemashuttle.workspace/v2"

    def __init__(
        self,
        workspace_id: str,
        registry: SchemaRegistry,
        *,
        policy: ConflictPolicy | None = None,
        fault_hook: Callable[[str], None] | None = None,
        rebase_write_policy: str = "reject",
    ) -> None:
        if rebase_write_policy not in {"reject", "queue"}:
            raise WorkspaceError("rebase-policy", "rebase_write_policy must be 'reject' or 'queue'")
        self.workspace_id = workspace_id
        self.registry = registry
        self.policy = policy or ConflictPolicy()
        self.fault_hook = fault_hook
        self.rebase_write_policy = rebase_write_policy
        self._snapshot = Snapshot(0, registry.revision, {}, {"format": "schemashuttle.origins/v2", "records": {}})
        self._receipts: dict[str, OperationReceipt] = {}
        self._previous: Snapshot | None = None
        self._rebase: RebaseCandidateState | None = None
        self._queued: list[tuple[str, str, tuple[Layer, ...], str]] = []
        self._lock = RLock()

    @property
    def revision(self) -> int:
        return self._snapshot.revision

    @property
    def rebasing(self) -> bool:
        return self._rebase is not None

    def rebase_status(self) -> dict[str, Any] | None:
        with self._lock:
            if self._rebase is None:
                return None
            status = {
                "state": "candidate",
                "operation_id": self._rebase.operation_id,
                "old_schema_revision": self._snapshot.schema_revision,
                "new_schema_revision": self._rebase.target_registry.revision,
                "candidate": self._rebase.summary(),
                "write_policy": self.rebase_write_policy,
                "queued_writes": len(self._queued),
            }
            return status

    def snapshot(self) -> Snapshot:
        with self._lock:
            return Snapshot(
                self._snapshot.revision, self._snapshot.schema_revision,
                deep_copy(dict(self._snapshot.resources)), deep_copy(dict(self._snapshot.provenance)),
                tuple(deep_copy(list(self._snapshot.references))),
            )

    @staticmethod
    def _fingerprint(action: str, payload: Any) -> str:
        return sha256(canonical_json({"action": action, "payload": payload})).hexdigest()

    def _idempotent(self, operation_id: str, fingerprint: str) -> OperationReceipt | None:
        if not operation_id:
            raise WorkspaceError("operation-id-required", "workspace mutations require an operation id")
        existing = self._receipts.get(operation_id)
        if existing and existing.fingerprint != fingerprint:
            raise WorkspaceError("operation-id-reused", "operation id is already bound to different input", {"operation_id": operation_id})
        return existing

    def apply(self, operation_id: str, layers: Iterable[Layer]) -> OperationReceipt:
        layer_values = tuple(layers)
        payload = [layer.as_dict() for layer in layer_values]
        fingerprint = self._fingerprint("apply", payload)
        with self._lock:
            existing = self._idempotent(operation_id, fingerprint)
            if existing:
                return existing
            if self._rebase is not None:
                return self._gate_write(operation_id, fingerprint, "apply", layer_values)
            if self._snapshot.schema_revision != self.registry.revision:
                raise WorkspaceError("schema-revision-mismatch", "workspace is pinned to a different schema revision")
            engine = ComposeEngine(self.registry, self.policy)
            result = engine.compose(layer_values, base=self._snapshot, operation_id=operation_id)
            if self.fault_hook:
                self.fault_hook("before-workspace-commit")
            self._previous = self._snapshot
            self._snapshot = result.snapshot
            receipt = OperationReceipt(operation_id, "apply", self._snapshot.revision, fingerprint, {"layers": list(result.applied_layers), "warnings": list(result.warnings)})
            self._receipts[operation_id] = receipt
            if self.fault_hook:
                self.fault_hook("after-workspace-commit")
            return receipt

    def _gate_write(self, operation_id: str, fingerprint: str, action: str, layers: tuple[Layer, ...]) -> OperationReceipt:
        if self._rebase is None:
            raise WorkspaceError("rebase-pending-missing", "internal write gate entered without a staged rebase")
        if self.rebase_write_policy != "queue":
            raise WorkspaceError(
                "rebase-write-rejected",
                "write request rejected while a schema rebase candidate is staged",
                {"operation_id": operation_id, "action": action, "rebase": self._rebase.operation_id},
            )
        for existing_id, queued_fingerprint, _queued_layers, queued_action in self._queued:
            if existing_id == operation_id:
                if fingerprint != queued_fingerprint:
                    raise WorkspaceError("operation-id-reused", "operation id is already bound to different input", {"operation_id": operation_id})
                return OperationReceipt(operation_id, "queued", self._snapshot.revision, fingerprint, {"queued": True, "action": queued_action})
        self._queued.append((operation_id, fingerprint, layers, action))
        return OperationReceipt(operation_id, "queued", self._snapshot.revision, fingerprint, {"queued": True, "action": action, "position": len(self._queued)})

    def rename(self, operation_id: str, target: ResourceId, new_name: str) -> OperationReceipt:
        payload = {"target": target.as_dict(), "new_name": new_name}
        fingerprint = self._fingerprint("rename", payload)
        with self._lock:
            existing = self._idempotent(operation_id, fingerprint)
            if existing:
                return existing
            if self._rebase is not None:
                raise WorkspaceError(
                    "rebase-write-rejected",
                    "rename rejected while a schema rebase candidate is staged",
                    {"operation_id": operation_id, "action": "rename", "rebase": self._rebase.operation_id},
                )
            source = SourceRef(f"operation:{operation_id}", self._snapshot.revision + 1, 0, "rename")
            journal = OriginJournal.from_dict(self._snapshot.provenance)
            resources, origins = rename_resource(self._snapshot.resources, self.registry, journal, target, new_name, source, operation_id=operation_id)
            graph = build_reference_graph(resources, self.registry)
            graph.validate()
            self._previous = self._snapshot
            self._snapshot = Snapshot(self._snapshot.revision + 1, self.registry.revision, resources, origins.as_dict(include_deleted=True, include_values=True), tuple(graph.as_list()))
            receipt = OperationReceipt(operation_id, "rename", self._snapshot.revision, fingerprint, {"old": target.key, "new": ResourceId(target.api_version, target.kind, target.namespace, new_name).key})
            self._receipts[operation_id] = receipt
            return receipt

    def preview(self) -> Preview:
        """Render the live snapshot; a staged rebase leaves this on the old schema."""
        with self._lock:
            return create_preview(self._snapshot, self._previous)

    def candidate_preview(self) -> Preview | None:
        """Render the staged candidate if one exists, otherwise the live preview."""
        with self._lock:
            if self._rebase is None:
                return None
            return self._rebase.candidate.preview()

    def explain(self, resource: ResourceId | str, path: str, *, include_values: bool = True) -> dict[str, Any] | None:
        key = resource if isinstance(resource, str) else resource.key
        with self._lock:
            return OriginJournal.from_dict(self._snapshot.provenance).explain(key, path, include_values=include_values)

    def rebase(self, operation_id: str, new_registry: SchemaRegistry) -> RebaseCandidate:
        """Stage a candidate composed under *new_registry* while the old schema stays live.

        The live snapshot, preview and ``registry`` are not modified.  A
        successful call returns the validated candidate; activate it with
        :meth:`rebase_commit`.  All validation failures raise ``RebaseError``
        and leave the workspace untouched.
        """
        with self._lock:
            if not operation_id:
                raise WorkspaceError("operation-id-required", "workspace mutations require an operation id")
            existing = self._receipts.get(operation_id)
            if existing:
                raise WorkspaceError("operation-id-reused", "operation id is already bound to different input", {"operation_id": operation_id})
            if self._rebase is not None:
                pending = self._rebase
                if pending.operation_id != operation_id:
                    raise WorkspaceError("rebase-pending", "another rebase candidate is already staged", {"operation_id": pending.operation_id, "requested": operation_id})
                return pending.candidate
            if new_registry.revision == self.registry.revision:
                raise WorkspaceError("rebase-noop", "target registry is identical to the active registry", {"revision": new_registry.revision})
            if self._snapshot.schema_revision != self.registry.revision:
                raise WorkspaceError("schema-revision-mismatch", "workspace is pinned to a different schema revision")
            candidate = build_candidate(self._snapshot, self._previous, self.registry, new_registry)
            self._rebase = RebaseCandidateState(new_registry, candidate, operation_id=operation_id, fingerprint=self._fingerprint("rebase", {"registry": new_registry.revision}), started_revision=self._snapshot.revision)
            return candidate

    def rebase_commit(self, operation_id: str) -> RebaseReceipt:
        """Atomically install the staged candidate and drain queued writes.

        If the fault hook fails before the switch, the old registry and
        revision remain active and every queued write is still queued.  If it
        fails after the switch, the retry sees the same receipt.
        """
        with self._lock:
            existing = self._receipts.get(operation_id)
            if existing is not None:
                if isinstance(existing, RebaseReceipt):
                    return existing
                raise WorkspaceError("operation-id-reused", "operation id is already bound to a different action", {"operation_id": operation_id})
            pending = self._rebase
            if pending is None:
                raise WorkspaceError("rebase-not-staged", "no rebase candidate is staged", {"operation_id": operation_id})
            if pending.operation_id != operation_id:
                raise WorkspaceError("rebase-operation-mismatch", "commit does not match the staged rebase candidate", {"staged": pending.operation_id, "requested": operation_id})
            candidate = pending.candidate
            if self._snapshot.revision != pending.started_revision or self._snapshot.schema_revision != self.registry.revision:
                raise WorkspaceError("rebase-stale", "workspace changed after the candidate was staged; restage the rebase")
            old_schema = self.registry.revision
            if self.fault_hook:
                self.fault_hook("before-rebase-commit")
            previous_snapshot = self._snapshot
            self.registry = pending.target_registry
            self._previous = candidate.previous
            self._snapshot = candidate.snapshot
            self._rebase = None
            queued = self._queued
            self._queued = []
            receipt = RebaseReceipt(
                operation_id, "rebase", self._snapshot.revision, pending.fingerprint,
                {"summary": deep_copy(dict(candidate.summary)), "candidate_digest": candidate.digest, "queued_writes": len(queued)},
                old_schema_revision=old_schema,
                new_schema_revision=self._snapshot.schema_revision,
                old_resource_digest=_snapshot_resource_digest(previous_snapshot),
                new_resource_digest=_snapshot_resource_digest(self._snapshot),
                semantic_changes=deep_copy(dict(candidate.summary.get("semantic_changes", {}))),
            )
            self._receipts[operation_id] = receipt
            receipt = self._drain_queue(receipt, queued)
            if self.fault_hook:
                self.fault_hook("after-rebase-commit")
            return receipt

    def _drain_queue(self, rebase_receipt: RebaseReceipt, queued: list[tuple[str, str, tuple[Layer, ...], str]]) -> RebaseReceipt:
        replay: list[dict[str, Any]] = []
        results: dict[str, Any] = deep_copy(dict(rebase_receipt.result))
        for queued_id, _, layers, action in queued:
            try:
                if action == "apply":
                    inner = self.apply(queued_id, layers)
                    replay.append({"operation_id": queued_id, "action": "apply", "status": "applied", "revision": inner.revision})
                else:
                    replay.append({"operation_id": queued_id, "action": action, "status": "skipped"})
            except Exception as exc:  # queued write fails under the new schema
                replay.append({"operation_id": queued_id, "action": action, "status": "failed", "code": getattr(exc, "code", type(exc).__name__), "details": getattr(exc, "details", None)})
        results["queued_writes"] = replay
        receipt = RebaseReceipt(
            rebase_receipt.operation_id, rebase_receipt.action, rebase_receipt.revision, rebase_receipt.fingerprint, results,
            old_schema_revision=rebase_receipt.old_schema_revision, new_schema_revision=rebase_receipt.new_schema_revision,
            old_resource_digest=rebase_receipt.old_resource_digest, new_resource_digest=rebase_receipt.new_resource_digest,
            semantic_changes=rebase_receipt.semantic_changes,
        )
        self._receipts[rebase_receipt.operation_id] = receipt
        return receipt

    def rebase_abort(self, operation_id: str = "") -> None:
        """Discard a staged candidate; live snapshot, registry and revisions are unchanged."""
        with self._lock:
            if self._rebase is None:
                raise WorkspaceError("rebase-not-staged", "no rebase candidate is staged")
            if operation_id and self._rebase.operation_id != operation_id:
                raise WorkspaceError("rebase-operation-mismatch", "abort does not match the staged rebase candidate", {"staged": self._rebase.operation_id, "requested": operation_id})
            self._rebase = None

    def publish(self, operation_id: str, path: str | Path) -> tuple[OperationReceipt, PublicationReceipt]:
        target = str(Path(path).resolve())
        fingerprint = self._fingerprint("publish", {"path": target, "revision": self._snapshot.revision})
        with self._lock:
            existing = self._idempotent(operation_id, fingerprint)
            if existing:
                result = existing.result
                return existing, PublicationReceipt(
                    str(result["path"]), existing.revision, str(result["digest"]), str(result["resource_digest"]),
                    int(result["resource_count"]), int(result["reference_count"]),
                )
            if self._rebase is not None:
                raise WorkspaceError(
                    "rebase-write-rejected",
                    "publication rejected while a schema rebase candidate is staged",
                    {"operation_id": operation_id, "action": "publish", "rebase": self._rebase.operation_id},
                )
            graph = build_reference_graph(self._snapshot.resources, self.registry)
            graph.validate()
            publish_snapshot = Snapshot(
                self._snapshot.revision, self._snapshot.schema_revision, self._snapshot.resources,
                self._snapshot.provenance, tuple(graph.as_list()),
            )
            publication = BundleWriter(self.fault_hook).write(publish_snapshot, target)
            result = publication.as_dict()
            receipt = OperationReceipt(operation_id, "publish", self._snapshot.revision, fingerprint, result)
            self._receipts[operation_id] = receipt
            self._snapshot = publish_snapshot
            return receipt, publication

    def checkpoint(self, path: str | Path) -> str:
        with self._lock:
            if self._rebase is not None:
                raise WorkspaceError("rebase-in-progress", "checkpoint cannot be written while a rebase candidate is staged", {"operation_id": self._rebase.operation_id})
            body = {
                "format": self.FORMAT,
                "workspace_id": self.workspace_id,
                "schema_revision": self.registry.revision,
                "snapshot": self._snapshot.as_dict(),
                "previous": self._previous.as_dict() if self._previous else None,
                "receipts": {key: value.as_dict() for key, value in sorted(self._receipts.items())},
            }
            body["checksum"] = sha256(canonical_json(body)).hexdigest()
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    json.dump(body, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, target)
            except Exception:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                raise
            return body["checksum"]

    @classmethod
    def reopen(
        cls,
        path: str | Path,
        registry: SchemaRegistry,
        *,
        policy: ConflictPolicy | None = None,
        fault_hook: Callable[[str], None] | None = None,
    ) -> "Workspace":
        source = Path(path)
        try:
            value = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WorkspaceError("checkpoint-read", "workspace checkpoint could not be read", {"path": str(source)}) from exc
        checksum = value.pop("checksum", None)
        if checksum != sha256(canonical_json(value)).hexdigest():
            raise WorkspaceError("checkpoint-checksum", "workspace checkpoint checksum does not match")
        if value.get("format") != cls.FORMAT:
            raise WorkspaceError("checkpoint-format", "unsupported workspace checkpoint format")
        if value.get("schema_revision") != registry.revision:
            raise WorkspaceError("schema-revision-mismatch", "checkpoint was composed under a different schema registry", {"checkpoint": value.get("schema_revision"), "registry": registry.revision})
        workspace = cls(str(value["workspace_id"]), registry, policy=policy, fault_hook=fault_hook)
        workspace._snapshot = cls._snapshot_from_dict(value["snapshot"])
        workspace._previous = cls._snapshot_from_dict(value["previous"]) if value.get("previous") else None
        workspace._receipts = {key: OperationReceipt.from_dict(item) for key, item in value.get("receipts", {}).items()}
        return workspace

    @staticmethod
    def _snapshot_from_dict(value: Mapping[str, Any]) -> Snapshot:
        return Snapshot(
            int(value["revision"]), str(value["schema_revision"]), deep_copy(value.get("resources", {})),
            deep_copy(value.get("provenance", {})), tuple(deep_copy(value.get("references", []))),
        )

    @classmethod
    def from_bundle(cls, workspace_id: str, path: str | Path, registry: SchemaRegistry) -> "Workspace":
        workspace = cls(workspace_id, registry)
        snapshot = BundleReader().read(path)
        if snapshot.schema_revision not in {registry.revision, "legacy-v1"}:
            raise WorkspaceError("schema-revision-mismatch", "bundle uses a different schema registry")
        workspace._snapshot = Snapshot(snapshot.revision, registry.revision, snapshot.resources, snapshot.provenance, snapshot.references)
        return workspace

