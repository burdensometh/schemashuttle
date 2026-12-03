"""Controlled schema rebase: staged candidate, then one atomic registry switch."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any, Mapping

from ..artifacts.canonical import resource_digest
from ..errors import RebaseError, SchemaShuttleError
from ..model import ResourceId, Snapshot, canonical_json, deep_copy
from ..provenance import OriginJournal
from ..references import build_reference_graph
from ..schema import SchemaRegistry
from .paths import migrate_provenance
from ..artifacts import Preview, create_preview


@dataclass(frozen=True)
class RebaseCandidate:
    """A fully validated snapshot prepared against a not-yet-active registry."""

    snapshot: Snapshot
    previous: Snapshot | None
    digest: str
    summary: Mapping[str, Any]
    # The live view keeps rendering under the old schema while a candidate is
    # staged; the candidate view shows the semantic outcome of the switch.
    live_snapshot: Snapshot | None = None
    live_previous: Snapshot | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "digest": self.digest,
            "schema_revision": self.snapshot.schema_revision,
            "revision": self.snapshot.revision,
            "summary": deep_copy(dict(self.summary)),
            "preview_digest": resource_digest(self.snapshot.resources),
        }

    def live_preview(self) -> Preview:
        return create_preview(self.live_snapshot or self.snapshot, self.live_previous)

    def preview(self) -> Preview:
        return create_preview(self.snapshot, self.previous)


def _semantic_changes(old: SchemaRegistry, new: SchemaRegistry) -> dict[str, Any]:
    """Describe the list/reference/field semantics that changed between registries."""
    old_schemas = {schema.identity: schema for schema in old._schemas.values()}
    new_schemas = {schema.identity: schema for schema in new._schemas.values()}
    list_changes = []
    for identity in sorted(set(old_schemas) | set(new_schemas)):
        before = old_schemas.get(identity)
        after = new_schemas.get(identity)
        before_lists = dict(before.list_rules) if before else {}
        after_lists = dict(after.list_rules) if after else {}
        for path in sorted(set(before_lists) | set(after_lists)):
            left = before_lists.get(path)
            right = after_lists.get(path)
            if left is None:
                list_changes.append({"kind": "added", "schema": identity, "path": path, "mode": right.mode, "keys": list(right.keys)})
            elif right is None:
                list_changes.append({"kind": "removed", "schema": identity, "path": path, "mode": left.mode, "keys": list(left.keys)})
            elif (left.mode, left.keys) != (right.mode, right.keys):
                list_changes.append({
                    "kind": "changed", "schema": identity, "path": path,
                    "before": {"mode": left.mode, "keys": list(left.keys)},
                    "after": {"mode": right.mode, "keys": list(right.keys)},
                })
    reference_changes = []
    for identity in sorted(set(old_schemas) | set(new_schemas)):
        before = old_schemas.get(identity)
        after = new_schemas.get(identity)
        before_refs = dict(before.reference_rules) if before else {}
        after_refs = dict(after.reference_rules) if after else {}
        for path in sorted(set(before_refs) | set(after_refs)):
            left = before_refs.get(path)
            right = after_refs.get(path)
            if left is None:
                reference_changes.append({"kind": "added", "schema": identity, "path": path, "target_kinds": list(right.target_kinds)})
            elif right is None:
                reference_changes.append({"kind": "removed", "schema": identity, "path": path, "target_kinds": list(left.target_kinds)})
            elif (left.target_kinds, left.target_api_versions) != (right.target_kinds, right.target_api_versions):
                reference_changes.append({
                    "kind": "changed", "schema": identity, "path": path,
                    "before": {"target_kinds": list(left.target_kinds), "target_api_versions": list(left.target_api_versions)},
                    "after": {"target_kinds": list(right.target_kinds), "target_api_versions": list(right.target_api_versions)},
                })
    field_changes = []
    for identity in sorted(set(old_schemas) | set(new_schemas)):
        before = old_schemas.get(identity)
        after = new_schemas.get(identity)
        before_fields = dict(before.field_rules) if before else {}
        after_fields = dict(after.field_rules) if after else {}
        for path in sorted(set(before_fields) | set(after_fields)):
            left = before_fields.get(path)
            right = after_fields.get(path)
            if left is None:
                field_changes.append({"kind": "added", "schema": identity, "path": path, "type": right.value_type})
            elif right is None:
                field_changes.append({"kind": "removed", "schema": identity, "path": path, "type": left.value_type})
            elif (left.value_type, left.nullable, left.immutable) != (right.value_type, right.nullable, right.immutable):
                field_changes.append({
                    "kind": "changed", "schema": identity, "path": path,
                    "before": {"type": left.value_type, "nullable": left.nullable, "immutable": left.immutable},
                    "after": {"type": right.value_type, "nullable": right.nullable, "immutable": right.immutable},
                })
    return {
        "list_semantics": list_changes,
        "reference_semantics": reference_changes,
        "field_semantics": field_changes,
    }


def build_candidate(snapshot: Snapshot, previous: Snapshot | None, old_registry: SchemaRegistry, new_registry: SchemaRegistry) -> RebaseCandidate:
    """Validate the snapshot against *new_registry* without installing it.

    Any failure raises :class:`RebaseError`; the caller's live snapshot and
    registry are untouched.
    """
    if snapshot.schema_revision != old_registry.revision:
        raise RebaseError("rebase-stale", "snapshot was composed under a registry that is no longer current", {"snapshot": snapshot.schema_revision, "registry": old_registry.revision})
    resources = deep_copy(dict(snapshot.resources))
    failures: list[dict[str, Any]] = []
    for key in sorted(resources):
        try:
            ResourceId.parse(key)
        except ValueError as exc:
            raise RebaseError("rebase-resource-key", "snapshot contains an invalid resource key", {"resource": key}) from exc
        try:
            new_registry.validate_resource(resources[key])
        except SchemaShuttleError as exc:
            failures.append({"resource": key, "code": exc.code, "details": exc.details})
    if failures:
        raise RebaseError("rebase-resource-validation", "resources do not validate against the new schema", {"resources": failures, "count": len(failures)})

    try:
        graph = build_reference_graph(resources, new_registry)
        graph.validate()
    except SchemaShuttleError as exc:
        raise RebaseError("rebase-reference-validation", "references do not resolve under the new schema", {"code": exc.code, "details": exc.details}) from exc

    try:
        journal, provenance_summary = migrate_provenance(
            OriginJournal.from_dict(snapshot.provenance),
            resources,
            old_registry.for_identity,
            new_registry.for_identity,
        )
    except RebaseError:
        raise
    except ValueError as exc:
        raise RebaseError("rebase-provenance-invalid", "origin journal cannot be re-expressed under the new schema", {"error": str(exc)}) from exc

    candidate_snapshot = Snapshot(snapshot.revision, new_registry.revision, resources, journal.as_dict(include_deleted=True, include_values=True), tuple(graph.as_list()))
    candidate_previous = _rebase_previous(previous, old_registry, new_registry) if previous else None
    body = {
        "revision": candidate_snapshot.revision,
        "schema_revision": candidate_snapshot.schema_revision,
        "resources": resource_digest(resources),
        "references": len(candidate_snapshot.references),
        "provenance": provenance_summary["records"],
    }
    digest = sha256(canonical_json(body)).hexdigest()
    summary = {
        "revision": snapshot.revision,
        "old_schema_revision": old_registry.revision,
        "new_schema_revision": new_registry.revision,
        "resource_count": len(resources),
        "reference_count": len(candidate_snapshot.references),
        "reference_statuses": _status_counts(graph),
        "provenance": provenance_summary,
        "semantic_changes": _semantic_changes(old_registry, new_registry),
    }
    return RebaseCandidate(candidate_snapshot, candidate_previous, digest, summary, live_snapshot=snapshot, live_previous=previous)


def _status_counts(graph: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for edge in graph.edges:
        counts[edge.status] = counts.get(edge.status, 0) + 1
    return dict(sorted(counts.items()))


def _rebase_previous(previous: Snapshot, old_registry: SchemaRegistry, new_registry: SchemaRegistry) -> Snapshot:
    """Re-express the preview baseline so differences stay comparable.

    The baseline only feeds structural diffs, so its references need not be
    publishable; its resources and provenance paths still have to conform to
    the target schema.
    """
    resources = deep_copy(dict(previous.resources))
    for key, value in resources.items():
        new_registry.validate_resource(value)
    journal, _ = migrate_provenance(
        OriginJournal.from_dict(previous.provenance),
        resources,
        old_registry.for_identity,
        new_registry.for_identity,
    )
    references = tuple(deep_copy(list(previous.references)))
    return Snapshot(previous.revision, new_registry.revision, resources, journal.as_dict(include_deleted=True, include_values=True), references)
