"""Deterministic publication bundles and v1 compatibility."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Callable, Mapping

from ..errors import ArtifactError
from ..model import Snapshot, canonical_json, deep_copy
from ..disclosure import DisclosurePolicy, build_disclosure, render_public_view
from ..provenance import OriginJournal
from .canonical import canonical_resources, resource_digest


@dataclass(frozen=True)
class PublicationReceipt:
    path: str
    revision: int
    digest: str
    resource_digest: str
    resource_count: int
    reference_count: int
    disclosure_policy: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "revision": self.revision,
            "digest": self.digest,
            "resource_digest": self.resource_digest,
            "resource_count": self.resource_count,
            "reference_count": self.reference_count,
            "disclosure_policy": self.disclosure_policy,
        }


class BundleWriter:
    def __init__(self, fault_hook: Callable[[str], None] | None = None) -> None:
        self.fault_hook = fault_hook

    def build(self, snapshot: Snapshot) -> dict[str, Any]:
        journal = OriginJournal.from_dict(snapshot.provenance)
        policy = DisclosurePolicy.from_dict(snapshot.disclosure_policy) if snapshot.disclosure_policy else None
        if policy is None or policy.is_default:
            # No explicit disclosure rules: keep the historical bundle layout
            # byte for byte. as_dict() without audit=True still applies the
            # schema-sensitive redaction to the now-authoritative full values.
            origins = journal.as_dict(include_deleted=True, include_values=True)
            body = {
                "format": "schemashuttle.bundle/v2",
                "revision": snapshot.revision,
                "schema_revision": snapshot.schema_revision,
                "resources": canonical_resources(snapshot.resources),
                "resource_keys": sorted(snapshot.resources),
                "resource_digest": resource_digest(snapshot.resources),
                "origins": origins,
                "references": deep_copy(list(snapshot.references)),
            }
        else:
            # A declared policy replaces the public provenance with a filtered
            # view and adds a disclosure block committing the full event chain.
            # Resources and resource_digest are computed from the same
            # snapshot, so the two views can never change the resource summary.
            body = {
                "format": "schemashuttle.bundle/v2",
                "revision": snapshot.revision,
                "schema_revision": snapshot.schema_revision,
                "resources": canonical_resources(snapshot.resources),
                "resource_keys": sorted(snapshot.resources),
                "resource_digest": resource_digest(snapshot.resources),
                "origins": render_public_view(journal, policy),
                "disclosure": build_disclosure(journal, policy),
                "references": deep_copy(list(snapshot.references)),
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
            str(bundle.get("disclosure", {}).get("policy_version", "")) if "disclosure" in bundle else "",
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
        disclosure = value.get("disclosure")
        disclosure_policy = None
        if disclosure is not None:
            if not isinstance(disclosure, Mapping):
                raise ArtifactError("disclosure-format", "bundle disclosure block must be an object")
            self._check_disclosure(disclosure)
            if disclosure.get("policy"):
                disclosure_policy = deep_copy(disclosure["policy"])
        return Snapshot(
            int(value.get("revision", 0)), str(value.get("schema_revision", "")), resources,
            deep_copy(value.get("origins", {"format": "schemashuttle.origins/v2", "records": {}})),
            tuple(deep_copy(value.get("references", []))),
            disclosure_policy,
        )

    @staticmethod
    def _check_disclosure(disclosure: Mapping[str, Any]) -> None:
        from ..disclosure import journal_anchor
        anchors = disclosure.get("record_anchors")
        if not isinstance(anchors, Mapping) or not isinstance(disclosure.get("journal_anchor"), str):
            raise ArtifactError("disclosure-format", "disclosure block is missing anchor commitments")
        if journal_anchor({key: str(value) for key, value in anchors.items()}) != disclosure["journal_anchor"]:
            raise ArtifactError("disclosure-anchor", "journal anchor does not cover the recorded per-record anchors")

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
