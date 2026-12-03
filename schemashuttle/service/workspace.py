"""Workspace authority, idempotent operations and checkpoints.

The workspace owns a ``RevisionStore``.  Each mutation publishes one
complete immutable revision; open previews hold leases, and a revision's
data is not reclaimable while any lease on it is live.  Checkpoints and
publication copy an immutable revision out of the store, so a reclaimed
revision cannot be brought back by reopening a checkpoint.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from threading import RLock
from typing import Any, Callable, Iterable, Mapping

from ..artifacts import BundleReader, BundleWriter, Preview, PublicationReceipt, create_preview
from ..artifacts.revisions import Lease, RevisionStore
from ..compose import ComposeEngine, ConflictPolicy
from ..errors import WorkspaceError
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


class Workspace:
    FORMAT = "schemashuttle.workspace/v2"

    def __init__(
        self,
        workspace_id: str,
        registry: SchemaRegistry,
        *,
        policy: ConflictPolicy | None = None,
        fault_hook: Callable[[str], None] | None = None,
    ) -> None:
        self.workspace_id = workspace_id
        self.registry = registry
        self.policy = policy or ConflictPolicy()
        self.fault_hook = fault_hook
        empty = Snapshot(0, registry.revision, {}, {"format": "schemashuttle.origins/v2", "records": {}})
        self._receipts: dict[str, OperationReceipt] = {}
        self._lock = RLock()
        self._store = RevisionStore()
        self._store.adopt(empty)
        self._head = empty

    @property
    def revision(self) -> int:
        return self._head.revision

    @property
    def store(self) -> RevisionStore:
        return self._store

    def snapshot(self) -> Snapshot:
        """Return the immutable head snapshot (no deep copy is needed)."""
        with self._lock:
            return self._head

    def lease(self, revision: int | None = None) -> Lease:
        """Acquire a reader lease on a live revision (defaults to the head)."""
        with self._lock:
            target = self._head.revision if revision is None else revision
            return self._store.lease(target)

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

    def _commit(self, result: Snapshot, previous: Snapshot) -> None:
        """Atomically publish one complete revision (the only commit point)."""
        self._store.commit(result, previous=previous)
        self._head = result

    def apply(self, operation_id: str, layers: Iterable[Layer]) -> OperationReceipt:
        layer_values = tuple(layers)
        payload = [layer.as_dict() for layer in layer_values]
        fingerprint = self._fingerprint("apply", payload)
        with self._lock:
            existing = self._idempotent(operation_id, fingerprint)
            if existing:
                return existing
            if self._head.schema_revision != self.registry.revision:
                raise WorkspaceError("schema-revision-mismatch", "workspace is pinned to a different schema revision")
            engine = ComposeEngine(self.registry, self.policy)
            result = engine.compose(layer_values, base=self._head, operation_id=operation_id)
            if self.fault_hook:
                self.fault_hook("before-workspace-commit")
            self._commit(result.snapshot, self._head)
            receipt = OperationReceipt(operation_id, "apply", self._head.revision, fingerprint, {"layers": list(result.applied_layers), "warnings": list(result.warnings)})
            self._receipts[operation_id] = receipt
            if self.fault_hook:
                self.fault_hook("after-workspace-commit")
            return receipt

    def rename(self, operation_id: str, target: ResourceId, new_name: str) -> OperationReceipt:
        payload = {"target": target.as_dict(), "new_name": new_name}
        fingerprint = self._fingerprint("rename", payload)
        with self._lock:
            existing = self._idempotent(operation_id, fingerprint)
            if existing:
                return existing
            previous = self._head
            source = SourceRef(f"operation:{operation_id}", previous.revision + 1, 0, "rename")
            journal = OriginJournal.from_dict(previous.provenance)
            resources, origins = rename_resource(previous.resources, self.registry, journal, target, new_name, source, operation_id=operation_id)
            graph = build_reference_graph(resources, self.registry)
            graph.validate()
            result = Snapshot(previous.revision + 1, self.registry.revision, resources, origins.as_dict(include_deleted=True, include_values=True), tuple(graph.as_list()))
            self._commit(result, previous)
            receipt = OperationReceipt(operation_id, "rename", result.revision, fingerprint, {"old": target.key, "new": ResourceId(target.api_version, target.kind, target.namespace, new_name).key})
            self._receipts[operation_id] = receipt
            return receipt

    def explain(self, resource: ResourceId | str, path: str, *, include_values: bool = True) -> dict[str, Any] | None:
        key = resource if isinstance(resource, str) else resource.key
        with self._lock:
            return OriginJournal.from_dict(self._head.provenance).explain(key, path, include_values=include_values)

    def preview(self) -> Preview:
        """Open a preview that pins the current revision until released.

        The preview holds a lease on its revision, so a concurrent apply
        builds a new snapshot while this preview keeps describing (and keeps
        alive) the revision it was opened on.
        """
        with self._lock:
            snapshot = self._head
            lease = self._store.lease(snapshot.revision)
            previous_revision = self._store.previous_revision()
            previous = self._store.peek(previous_revision) if previous_revision is not None else None
            if previous is None:
                previous = self._store.peek(snapshot.revision - 1)
        # Rendering is pure over the immutable snapshots; keeping it outside
        # the workspace lock keeps large previews from blocking writers.
        view = create_preview(snapshot, previous)
        return _LeasedPreview(view, lease)

    def publish(self, operation_id: str, path: str | Path) -> tuple[OperationReceipt, PublicationReceipt]:
        target = str(Path(path).resolve())
        with self._lock:
            fingerprint = self._fingerprint("publish", {"path": target, "revision": self._head.revision})
            existing = self._idempotent(operation_id, fingerprint)
            if existing:
                result = existing.result
                return existing, PublicationReceipt(
                    str(result["path"]), existing.revision, str(result["digest"]), str(result["resource_digest"]),
                    int(result["resource_count"]), int(result["reference_count"]),
                )
            # Bind publication to exactly one complete revision.  The lease
            # pins that revision (and forbids reclamation) while the bundle is
            # built; its payload is the revision's own, never values gathered
            # from a later revision.
            source_snapshot = self._head
            lease = self._store.lease(source_snapshot.revision)
        try:
            graph = build_reference_graph(source_snapshot.resources, self.registry)
            graph.validate()
            publish_snapshot = Snapshot(
                source_snapshot.revision, source_snapshot.schema_revision, dict(source_snapshot.resources),
                dict(source_snapshot.provenance), tuple(graph.as_list()),
            )
            publication = BundleWriter(self.fault_hook).write(publish_snapshot, target)
        finally:
            lease.release()
        with self._lock:
            result = publication.as_dict()
            receipt = OperationReceipt(operation_id, "publish", publish_snapshot.revision, fingerprint, result)
            self._receipts[operation_id] = receipt
            # The head now carries the validated reference list; the value
            # tree and provenance are shared, so no data is copied.  Amending
            # the store keeps a concurrent apply on this revision consistent
            # with the published payload rather than mixing the two.
            if self._head.revision == publish_snapshot.revision:
                self._head = publish_snapshot
                self._store.amend(publish_snapshot)
            return receipt, publication

    def checkpoint(self, path: str | Path) -> str:
        with self._lock:
            head = self._head
            lease = self._store.lease(head.revision)
            try:
                previous = self._store.peek(head.revision - 1)
                body = {
                    "format": self.FORMAT,
                    "workspace_id": self.workspace_id,
                    "schema_revision": self.registry.revision,
                    "snapshot": head.as_dict(),
                    "previous": previous.as_dict() if previous else None,
                    "receipts": {key: value.as_dict() for key, value in sorted(self._receipts.items())},
                }
            finally:
                lease.release()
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
        workspace._receipts = {key: OperationReceipt.from_dict(item) for key, item in value.get("receipts", {}).items()}
        # A checkpoint restores exactly the revisions it contains.  It never
        # reintroduces a revision the source workspace already reclaimed that
        # is absent from the checkpoint body.
        head = cls._snapshot_from_dict(value["snapshot"])
        workspace._install(head, cls._snapshot_from_dict(value["previous"]) if value.get("previous") else None)
        return workspace

    @staticmethod
    def _snapshot_from_dict(value: Mapping[str, Any]) -> Snapshot:
        return Snapshot(
            int(value["revision"]), str(value["schema_revision"]), deep_copy(value.get("resources", {})),
            deep_copy(value.get("provenance", {})), tuple(deep_copy(value.get("references", []))),
        )

    def _install(self, head: Snapshot, previous: Snapshot | None) -> None:
        """Install exactly the revisions a persisted artifact contains.

        The store is rebuilt from scratch so that revisions the persisted
        artifact does not mention (for example a temporary revision that the
        original workspace already reclaimed) are not brought back to life by
        the act of reopening.
        """
        with self._lock:
            store = RevisionStore()
            if previous is not None and previous.revision < head.revision:
                store.adopt(previous)
            store.adopt(head)
            self._store = store
            self._head = head

    @classmethod
    def from_bundle(cls, workspace_id: str, path: str | Path, registry: SchemaRegistry) -> "Workspace":
        workspace = cls(workspace_id, registry)
        snapshot = BundleReader().read(path)
        if snapshot.schema_revision not in {registry.revision, "legacy-v1"}:
            raise WorkspaceError("schema-revision-mismatch", "bundle uses a different schema registry")
        head = Snapshot(snapshot.revision, registry.revision, snapshot.resources, snapshot.provenance, snapshot.references)
        workspace._install(head, None)
        return workspace


class _LeasedPreview(Preview):
    """A preview that owns a lease on the revision it describes.

    Accessing ``release`` or using it as a context manager returns the
    revision to the store; afterwards the preview's own displayed data is
    still available but it no longer pins workspace storage.
    """

    __slots__ = ("_lease",)

    def __init__(self, view: Preview, lease: Lease) -> None:
        super().__init__(view.revision, view.schema_revision, view.digest, view.rendered, view.differences, snapshot=view.snapshot, resource_digest_value=view.resource_digest)
        self._lease = lease

    @property
    def lease(self) -> Lease:
        return self._lease

    def release(self) -> None:
        self._lease.release()
        # Drop the retained snapshot reference: the rendered text and diffs
        # are already materialized, and releasing must actually let the
        # store reclaim/free the revision's value tree.
        self.snapshot = None

    def __enter__(self) -> "_LeasedPreview":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
