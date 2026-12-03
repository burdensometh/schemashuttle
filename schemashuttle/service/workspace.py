"""Workspace authority, idempotent operations and checkpoints."""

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
from ..compose import ComposeEngine, ConflictPolicy
from ..errors import WorkspaceError
from ..model import Layer, ResourceId, Snapshot, SourceRef, canonical_json, deep_copy
from ..provenance import OriginJournal
from ..references import build_reference_graph, rename_resource
from ..schema import SchemaRegistry
from ..schema.evolution import key_version_map, migrate_snapshot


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
        self._snapshot = Snapshot(
            0, registry.revision, {}, {"format": "schemashuttle.origins/v2", "records": {}},
            key_versions=key_version_map(registry),
        )
        self._receipts: dict[str, OperationReceipt] = {}
        self._previous: Snapshot | None = None
        self._lock = RLock()
        #: Events from the most recent artifact key-evolution migration.
        self.key_migration_events: tuple[Mapping[str, Any], ...] = ()

    @property
    def revision(self) -> int:
        return self._snapshot.revision

    def snapshot(self) -> Snapshot:
        with self._lock:
            return Snapshot(
                self._snapshot.revision, self._snapshot.schema_revision,
                deep_copy(dict(self._snapshot.resources)), deep_copy(dict(self._snapshot.provenance)),
                tuple(deep_copy(list(self._snapshot.references))),
                dict(deep_copy(dict(self._snapshot.key_versions))),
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
            if self._snapshot.schema_revision != self.registry.revision:
                raise WorkspaceError("schema-revision-mismatch", "workspace is pinned to a different schema revision")
            engine = ComposeEngine(self.registry, self.policy)
            result = engine.compose(layer_values, base=self._snapshot, operation_id=operation_id)
            if self.fault_hook:
                self.fault_hook("before-workspace-commit")
            self._previous = self._snapshot
            self._snapshot = result.snapshot
            receipt = OperationReceipt(operation_id, "apply", self._snapshot.revision, fingerprint, {
                "layers": list(result.applied_layers),
                "warnings": list(result.warnings),
                "key_versions": dict(result.snapshot.key_versions),
            })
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
            source = SourceRef(f"operation:{operation_id}", self._snapshot.revision + 1, 0, "rename")
            journal = OriginJournal.from_dict(self._snapshot.provenance)
            resources, origins = rename_resource(self._snapshot.resources, self.registry, journal, target, new_name, source, operation_id=operation_id)
            graph = build_reference_graph(resources, self.registry)
            graph.validate()
            self._previous = self._snapshot
            self._snapshot = Snapshot(
                self._snapshot.revision + 1, self.registry.revision, resources,
                origins.as_dict(include_deleted=True, include_values=True), tuple(graph.as_list()),
                dict(self._snapshot.key_versions),
            )
            receipt = OperationReceipt(operation_id, "rename", self._snapshot.revision, fingerprint, {"old": target.key, "new": ResourceId(target.api_version, target.kind, target.namespace, new_name).key})
            self._receipts[operation_id] = receipt
            return receipt

    def explain(self, resource: ResourceId | str, path: str, *, include_values: bool = True) -> dict[str, Any] | None:
        key = resource if isinstance(resource, str) else resource.key
        with self._lock:
            return OriginJournal.from_dict(self._snapshot.provenance).explain(key, path, include_values=include_values)

    def preview(self) -> Preview:
        with self._lock:
            return create_preview(self._snapshot, self._previous)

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
                    dict(result.get("key_versions", {})),
                )
            graph = build_reference_graph(self._snapshot.resources, self.registry)
            graph.validate()
            publish_snapshot = Snapshot(
                self._snapshot.revision, self._snapshot.schema_revision, self._snapshot.resources,
                self._snapshot.provenance, tuple(graph.as_list()),
                dict(self._snapshot.key_versions),
            )
            publication = BundleWriter(self.fault_hook).write(publish_snapshot, target)
            result = publication.as_dict()
            receipt = OperationReceipt(operation_id, "publish", self._snapshot.revision, fingerprint, result)
            self._receipts[operation_id] = receipt
            self._snapshot = publish_snapshot
            return receipt, publication

    def checkpoint(self, path: str | Path) -> str:
        with self._lock:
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
        snapshot = cls._snapshot_from_dict(value["snapshot"])
        stored_revision = value.get("schema_revision")
        if stored_revision != registry.revision:
            # Older checkpoints predate a declared key evolution. Migrate their
            # provenance segments to the adopted key version before reopening.
            snapshot, events = migrate_snapshot(snapshot, registry)
        else:
            events = []
        workspace = cls(str(value["workspace_id"]), registry, policy=policy, fault_hook=fault_hook)
        workspace._snapshot = snapshot
        workspace._previous = cls._snapshot_from_dict(value["previous"]) if value.get("previous") else None
        workspace._receipts = {key: OperationReceipt.from_dict(item) for key, item in value.get("receipts", {}).items()}
        workspace.key_migration_events = tuple(events)
        return workspace

    @staticmethod
    def _snapshot_from_dict(value: Mapping[str, Any]) -> Snapshot:
        key_versions = value.get("key_versions")
        if not key_versions:
            key_versions = value.get("key_evolution", {})
        return Snapshot(
            int(value["revision"]), str(value["schema_revision"]), deep_copy(value.get("resources", {})),
            deep_copy(value.get("provenance", {})), tuple(deep_copy(value.get("references", []))),
            dict(deep_copy(key_versions or {})),
        )

    @classmethod
    def from_bundle(cls, workspace_id: str, path: str | Path, registry: SchemaRegistry) -> "Workspace":
        workspace = cls(workspace_id, registry)
        snapshot = BundleReader().read(path)
        if snapshot.schema_revision == registry.revision:
            workspace._snapshot = Snapshot(
                snapshot.revision, registry.revision, snapshot.resources, snapshot.provenance,
                snapshot.references, dict(snapshot.key_versions or key_version_map(registry)),
            )
            return workspace
        # Published artifacts from an older key regime (including bundle v1's
        # "legacy-v1" pin) are migrated onto the declared current key versions.
        migrated, events = migrate_snapshot(snapshot, registry)
        workspace._snapshot = migrated
        workspace.key_migration_events = tuple(events)
        return workspace

