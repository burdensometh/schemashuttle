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


_PUBLISH_INTENT_FORMAT = "schemashuttle.publish-intent/v1"


def _publish_intent_path(target: Path) -> Path:
    return target.parent / f".{target.name}.publish.json"


def _read_publish_intent(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict) or value.get("format") != _PUBLISH_INTENT_FORMAT:
        return None
    return value


def _write_publish_intent(path: Path, body: Mapping[str, Any]) -> None:
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    try:
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError:
        pass


def _discard_publish_intent(path: Path, body: Mapping[str, Any]) -> None:
    # Best effort, and only ever removes the journal this operation wrote: a
    # journal superseded by another publish is left untouched.
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if current != dict(body):
        return
    try:
        path.unlink()
    except OSError:
        pass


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
        self._snapshot = Snapshot(0, registry.revision, {}, {"format": "schemashuttle.origins/v2", "records": {}})
        self._receipts: dict[str, OperationReceipt] = {}
        self._publish_intents: dict[Path, dict[str, Any]] = {}
        self._previous: Snapshot | None = None
        self._lock = RLock()

    @property
    def revision(self) -> int:
        return self._snapshot.revision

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
            self._snapshot = Snapshot(self._snapshot.revision + 1, self.registry.revision, resources, origins.as_dict(include_deleted=True, include_values=True), tuple(graph.as_list()))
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
                )
            graph = build_reference_graph(self._snapshot.resources, self.registry)
            graph.validate()
            publish_snapshot = Snapshot(
                self._snapshot.revision, self._snapshot.schema_revision, self._snapshot.resources,
                self._snapshot.provenance, tuple(graph.as_list()),
            )
            bundle = BundleWriter().build(publish_snapshot)
            encoded = BundleWriter.encode(bundle)
            target_path = Path(target)
            intent_path = _publish_intent_path(target_path)
            intent = _read_publish_intent(intent_path)
            if intent is not None and str(intent.get("operation_id", "")) == operation_id:
                if str(intent.get("fingerprint", "")) != fingerprint:
                    raise WorkspaceError("operation-id-reused", "operation id is already bound to different input", {"operation_id": operation_id})
                if self._target_matches(target_path, encoded):
                    # A previous attempt committed the bundle but its receipt was
                    # never persisted; restore that receipt without rewriting.
                    publication = self._publication(target_path, bundle)
                    receipt = OperationReceipt(operation_id, "publish", publish_snapshot.revision, fingerprint, publication.as_dict())
                    self._receipts[operation_id] = receipt
                    self._snapshot = publish_snapshot
                    self._publish_intents[intent_path] = intent
                    return receipt, publication
                # The attempt stopped before the atomic replace: drop only the
                # temp file it recorded, then complete the write below.
                self._discard_staged_temp(target_path, intent)
            publication = self._commit_publish(bundle, encoded, target_path, operation_id, fingerprint)
            receipt = OperationReceipt(operation_id, "publish", publish_snapshot.revision, fingerprint, publication.as_dict())
            self._receipts[operation_id] = receipt
            self._snapshot = publish_snapshot
            return receipt, publication

    @staticmethod
    def _publication(target: Path, bundle: Mapping[str, Any]) -> PublicationReceipt:
        return PublicationReceipt(
            str(target), int(bundle["revision"]), str(bundle["digest"]), str(bundle["resource_digest"]),
            len(bundle["resources"]), len(bundle["references"]),
        )

    @staticmethod
    def _target_matches(target: Path, encoded: str) -> bool:
        try:
            return target.read_bytes() == encoded.encode("utf-8")
        except OSError:
            return False

    @staticmethod
    def _discard_staged_temp(target: Path, intent: Mapping[str, Any]) -> None:
        name = str(intent.get("temp", ""))
        if not name or Path(name).name != name:
            return
        try:
            (target.parent / name).unlink()
        except OSError:
            pass

    def _commit_publish(
        self,
        bundle: Mapping[str, Any],
        encoded: str,
        target: Path,
        operation_id: str,
        fingerprint: str,
    ) -> PublicationReceipt:
        target.parent.mkdir(parents=True, exist_ok=True)
        intent_path = _publish_intent_path(target)
        fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        intent = {
            "format": _PUBLISH_INTENT_FORMAT,
            "operation_id": operation_id,
            "fingerprint": fingerprint,
            "path": str(target),
            "revision": int(bundle["revision"]),
            "digest": str(bundle["digest"]),
            "temp": Path(temporary).name,
        }
        replaced = False
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            if self.fault_hook:
                self.fault_hook("before-replace")
            _write_publish_intent(intent_path, intent)
            os.replace(temporary, target)
            replaced = True
            if self.fault_hook:
                self.fault_hook("after-replace")
            try:
                directory_fd = os.open(target.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass
        except Exception:
            if not replaced:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                _discard_publish_intent(intent_path, intent)
            raise
        self._publish_intents[intent_path] = intent
        return self._publication(target, bundle)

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
            self._retire_publish_intents()
            return body["checksum"]

    def _retire_publish_intents(self) -> None:
        # Receipts are durable once the checkpoint is written, so the publish
        # journals this workspace owns can be retired. Journals superseded by
        # another publish do not match the recorded body and are left alone.
        for intent_path, intent in list(self._publish_intents.items()):
            _discard_publish_intent(intent_path, intent)
            self._publish_intents.pop(intent_path, None)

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

