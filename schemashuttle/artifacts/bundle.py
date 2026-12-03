"""Deterministic publication bundles and v1 compatibility."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Callable, Mapping

from ..errors import ArtifactError
from ..model import Snapshot, canonical_json, deep_copy
from ..provenance import OriginJournal
from ..schema.evolution import primary_key_version
from .canonical import canonical_resources, resource_digest


@dataclass(frozen=True)
class PublicationReceipt:
    path: str
    revision: int
    digest: str
    resource_digest: str
    resource_count: int
    reference_count: int
    key_versions: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    @property
    def key_evolution(self) -> Mapping[str, Mapping[str, Any]]:
        """Alias for :attr:`key_versions`."""
        return self.key_versions

    @property
    def key_version(self) -> str:
        """Active version label of the (first/sole) evolved list."""
        from ..schema.evolution import primary_key_version

        return primary_key_version(dict(self.key_versions))

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "revision": self.revision,
            "digest": self.digest,
            "resource_digest": self.resource_digest,
            "resource_count": self.resource_count,
            "reference_count": self.reference_count,
            "key_version": self.key_version,
            "key_versions": deep_copy(dict(self.key_versions)),
            "key_evolution": deep_copy(dict(self.key_versions)),
        }


class BundleWriter:
    def __init__(self, fault_hook: Callable[[str], None] | None = None) -> None:
        self.fault_hook = fault_hook

    def build(self, snapshot: Snapshot) -> dict[str, Any]:
        journal = OriginJournal.from_dict(snapshot.provenance)
        body = {
            "format": "schemashuttle.bundle/v2",
            "revision": snapshot.revision,
            "schema_revision": snapshot.schema_revision,
            "resources": canonical_resources(snapshot.resources),
            "resource_keys": sorted(snapshot.resources),
            "resource_digest": resource_digest(snapshot.resources),
            "origins": journal.as_dict(include_deleted=True, include_values=True),
            "references": deep_copy(list(snapshot.references)),
            "key_version": primary_key_version(dict(snapshot.key_versions or {})),
            "key_versions": deep_copy(dict(snapshot.key_versions or {})),
            "key_evolution": deep_copy(dict(snapshot.key_versions or {})),
        }
        digest = sha256(canonical_json(body)).hexdigest()
        return {**body, "digest": digest}

    def write(self, snapshot: Snapshot, path: str | Path) -> PublicationReceipt:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        bundle = self.build(snapshot)
        encoded = json.dumps(bundle, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            if self.fault_hook:
                self.fault_hook("before-replace")
            os.replace(temporary, target)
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
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise
        return PublicationReceipt(
            str(target), snapshot.revision, bundle["digest"], bundle["resource_digest"],
            len(bundle["resources"]), len(bundle["references"]),
            dict(bundle.get("key_versions", {})),
        )


class BundleReader:
    def read(self, path: str | Path) -> Snapshot:
        source = Path(path)
        try:
            value = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ArtifactError("bundle-read", "bundle could not be decoded", {"path": str(source)}) from exc
        format_name = value.get("format")
        if format_name == "schemashuttle.bundle/v1":
            return self._read_v1(value)
        if format_name != "schemashuttle.bundle/v2":
            raise ArtifactError("bundle-format", "unsupported bundle format", {"format": format_name})
        digest = value.pop("digest", None)
        expected = sha256(canonical_json(value)).hexdigest()
        if digest != expected:
            raise ArtifactError("bundle-digest", "bundle digest does not match content", {"expected": expected, "actual": digest})
        resources = self._resource_map(value.get("resources", []))
        if resource_digest(resources) != value.get("resource_digest"):
            raise ArtifactError("resource-digest", "resource digest does not match bundle resources")
        key_versions = value.get("key_versions") or value.get("key_evolution") or {}
        return Snapshot(
            int(value.get("revision", 0)), str(value.get("schema_revision", "")), resources,
            deep_copy(value.get("origins", {"format": "schemashuttle.origins/v2", "records": {}})),
            tuple(deep_copy(value.get("references", []))),
            dict(deep_copy(key_versions)),
        )

    @staticmethod
    def _resource_map(resources: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        from ..model import ResourceId
        output: dict[str, dict[str, Any]] = {}
        for resource in resources:
            key = ResourceId.from_document(resource).key
            if key in output:
                raise ArtifactError("bundle-duplicate-resource", "bundle contains duplicate resource identity", {"resource": key})
            output[key] = resource
        return output

    def _read_v1(self, value: Mapping[str, Any]) -> Snapshot:
        resources = self._resource_map(deep_copy(value.get("resources", [])))
        records: dict[str, Any] = {}
        # v1 stored one positional path and source per row, without shadow history.
        for item in value.get("origins", []):
            resource = str(item["resource"])
            path = str(item["path"])
            source = {
                "source_id": str(item.get("source", "legacy")),
                "ordinal": int(item.get("ordinal", 0)),
                "document": int(item.get("document", 0)),
                "label": str(item.get("label", "")),
                "digest": str(item.get("source_digest", "")),
            }
            records[f"{resource}::{path or '/'}"] = {
                "resource": resource,
                "path": path,
                "winner": {"action": "legacy-set", "source": source, "value": deep_copy(item.get("value")), "operation_id": "", "reason": "v1-import", "derived_from": ""},
                "history": [], "sensitive": bool(item.get("sensitive", False)), "deleted": False,
            }
        return Snapshot(int(value.get("revision", 0)), str(value.get("schema_revision", "legacy-v1")), resources, {"format": "schemashuttle.origins/v2", "records": records}, tuple(deep_copy(value.get("references", []))))
