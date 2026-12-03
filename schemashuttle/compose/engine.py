"""Typed, atomic manifest composition over immutable shared snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ..errors import ComposeError, SchemaError
from ..model import FrozenDict, FrozenList, Layer, Snapshot, freeze
from ..provenance import OriginJournal
from ..schema import ResourceSchema, SchemaRegistry
from .policy import ConflictPolicy


DELETE = object()


def is_delete(value: Any) -> bool:
    return isinstance(value, dict) and value.get("$delete") is True


@dataclass(frozen=True)
class ComposeResult:
    snapshot: Snapshot
    journal: OriginJournal
    applied_layers: tuple[str, ...]
    warnings: tuple[Mapping[str, Any], ...] = ()


class ComposeEngine:
    def __init__(self, registry: SchemaRegistry, policy: ConflictPolicy | None = None) -> None:
        self.registry = registry
        self.policy = policy or ConflictPolicy()

    def compose(
        self,
        layers: Iterable[Layer],
        *,
        base: Snapshot | None = None,
        operation_id: str = "",
    ) -> ComposeResult:
        ordered = sorted(layers, key=lambda item: (item.source.ordinal, item.source.source_id))
        # ``resources`` is only ever rebound to a new mapping; untouched
        # resource values stay shared with the base snapshot.
        resources: Mapping[str, Any] = base.resources if base else FrozenDict()
        journal = OriginJournal.from_dict(base.provenance) if base else OriginJournal()
        peer_writes: dict[tuple[str, str, str], tuple[str, Any]] = {}
        applied: list[str] = []
        warnings: list[Mapping[str, Any]] = []

        for layer in ordered:
            # One shallow mapping copy per layer, mutated in place.  Untouched
            # resource values stay shared with the base revision, and a
            # failing layer simply discards this candidate mapping.
            candidate_resources: dict[str, Any] = dict(resources)
            candidate_journal = journal.clone()
            try:
                for document in layer.documents:
                    key = document.resource_id.key
                    patch = document.value
                    if is_delete(patch):
                        candidate_resources.pop(key, None)
                        candidate_journal.delete_prefix(key, "", document.source, operation_id=operation_id)
                        continue
                    schema = self.registry.for_resource(patch)
                    current = candidate_resources.get(key)
                    if current is None:
                        self.registry.validate_resource(patch)
                        candidate_resources[key] = freeze(patch)
                        candidate_journal.seed_tree(key, "", patch, document.source, schema, operation_id=operation_id)
                    else:
                        merged, candidate_journal = self._merge(
                            key, "", current, patch, schema, document.source, candidate_journal,
                            layer.peer_group, peer_writes, operation_id, warnings,
                        )
                        if merged is DELETE:
                            candidate_resources.pop(key, None)
                            candidate_journal.delete_prefix(key, "", document.source, operation_id=operation_id)
                        else:
                            self.registry.validate_resource(merged)
                            candidate_resources[key] = merged
            except (ComposeError, SchemaError):
                # The candidate mappings are local; dropping the bindings
                # discards the layer without restoring a copy.
                raise
            resources = candidate_resources
            journal = candidate_journal
            applied.append(layer.source.source_id)

        revision = (base.revision if base else 0) + len(ordered)
        # Values are already frozen; wrapping the top-level mapping directly
        # lets the snapshot share it instead of walking it again.
        snapshot = Snapshot(revision, self.registry.revision, FrozenDict(resources), journal.as_dict(include_deleted=True, include_values=True))
        return ComposeResult(snapshot, journal, tuple(applied), tuple(warnings))

    def _write_guard(
        self,
        resource: str,
        path: str,
        old: Any,
        new: Any,
        schema: ResourceSchema,
        peer_group: str,
        peer_writes: dict[tuple[str, str, str], tuple[str, Any]],
        source_id: str,
        warnings: list[Mapping[str, Any]],
    ) -> None:
        if old == new:
            return
        rule = schema.field_rule(path)
        if rule.immutable and self.policy.immutable_write == "error":
            raise ComposeError("immutable-field", "patch changes an immutable field", {"resource": resource, "path": path})
        if peer_group:
            key = (peer_group, resource, path)
            previous = peer_writes.get(key)
            if previous and previous[0] != source_id and previous[1] != new:
                if self.policy.peer_write == "error":
                    raise ComposeError("peer-conflict", "peer layers write different values to the same field", {"resource": resource, "path": path, "first": previous[0], "second": source_id})
                warnings.append({"code": "peer-conflict", "resource": resource, "path": path, "winner": source_id})
            peer_writes[key] = (source_id, freeze(new))

    def _merge(
        self,
        resource: str,
        path: str,
        old: Any,
        patch: Any,
        schema: ResourceSchema,
        source: Any,
        journal: OriginJournal,
        peer_group: str,
        peer_writes: dict[tuple[str, str, str], tuple[str, Any]],
        operation_id: str,
        warnings: list[Mapping[str, Any]],
    ) -> tuple[Any, OriginJournal]:
        if is_delete(patch):
            return DELETE, journal.delete_prefix(resource, path, source, operation_id=operation_id)
        if patch is None:
            if not schema.field_rule(path).nullable:
                raise ComposeError("null-not-allowed", "null is not a deletion marker and field is not nullable", {"resource": resource, "path": path})
            self._write_guard(resource, path, old, patch, schema, peer_group, peer_writes, source.source_id, warnings)
            journal = journal.delete_descendants(resource, path, source, operation_id=operation_id)
            journal = journal.record(resource, path, source, None, action="set-null", operation_id=operation_id, sensitive=schema.field_rule(path).sensitive)
            return None, journal
        if isinstance(old, dict) and isinstance(patch, dict):
            result: dict[str, Any] = dict(old)  # shallow: children stay shared
            for key, value in patch.items():
                if key == "$delete":
                    continue
                child_path = f"{path}/{key}"
                if key in result:
                    merged, journal = self._merge(resource, child_path, result[key], value, schema, source, journal, peer_group, peer_writes, operation_id, warnings)
                    if merged is DELETE:
                        result.pop(key, None)
                    else:
                        result[key] = merged
                elif not is_delete(value):
                    if value is None and not schema.field_rule(child_path).nullable:
                        raise ComposeError("null-not-allowed", "null is not allowed at this field", {"resource": resource, "path": child_path})
                    result[key] = freeze(value)
                    journal = journal.seed_tree(resource, child_path, value, source, schema, operation_id=operation_id)
                else:
                    journal = journal.delete_prefix(resource, child_path, source, operation_id=operation_id)
            return FrozenDict(result), journal
        if isinstance(old, list) and isinstance(patch, list):
            return self._merge_list(resource, path, old, patch, schema, source, journal, peer_group, peer_writes, operation_id, warnings)
        self._write_guard(resource, path, old, patch, schema, peer_group, peer_writes, source.source_id, warnings)
        journal = journal.delete_descendants(resource, path, source, operation_id=operation_id)
        journal = journal.seed_tree(resource, path, patch, source, schema, operation_id=operation_id)
        return freeze(patch), journal

    def _merge_list(
        self,
        resource: str,
        path: str,
        old: list[Any],
        patch: list[Any],
        schema: ResourceSchema,
        source: Any,
        journal: OriginJournal,
        peer_group: str,
        peer_writes: dict[tuple[str, str, str], tuple[str, Any]],
        operation_id: str,
        warnings: list[Mapping[str, Any]],
    ) -> tuple[Any, OriginJournal]:
        rule = schema.list_rule(path)
        if rule.mode == "atomic":
            self._write_guard(resource, path, old, patch, schema, peer_group, peer_writes, source.source_id, warnings)
            journal = journal.delete_descendants(resource, path, source, operation_id=operation_id)
            journal = journal.seed_tree(resource, path, patch, source, schema, operation_id=operation_id)
            return freeze(patch), journal
        if rule.mode == "ordered":
            result = FrozenList([*old, *[freeze(value) for value in patch]])
            journal = journal.delete_descendants(resource, path, source, operation_id=operation_id)
            journal = journal.seed_tree(resource, path, result, source, schema, operation_id=operation_id)
            return result, journal
        if rule.mode == "set":
            result = list(old)
            for value in patch:
                frozen = freeze(value)
                if frozen not in result:
                    result.append(frozen)
            frozen_result = FrozenList(result)
            journal = journal.delete_descendants(resource, path, source, operation_id=operation_id)
            journal = journal.seed_tree(resource, path, frozen_result, source, schema, operation_id=operation_id)
            return frozen_result, journal

        def item_key(item: Any) -> tuple[Any, ...]:
            if not isinstance(item, dict) or any(key not in item for key in rule.keys):
                raise ComposeError("missing-list-key", "keyed list item lacks its schema merge key", {"resource": resource, "path": path, "keys": list(rule.keys)})
            return tuple(item[key] for key in rule.keys)

        result = list(old)  # shallow: unchanged items stay shared
        index: dict[tuple[Any, ...], int] = {item_key(item): position for position, item in enumerate(result)}
        for patch_item in patch:
            key = item_key(patch_item)
            segment = f"[{','.join(map(str, key))}]"
            item_path = f"{path}/{segment}"
            if is_delete(patch_item):
                if key in index:
                    result.pop(index[key])
                    index = {item_key(item): position for position, item in enumerate(result)}
                journal = journal.delete_prefix(resource, item_path, source, operation_id=operation_id)
                continue
            if key in index:
                position = index[key]
                merged, journal = self._merge(resource, item_path, result[position], patch_item, schema, source, journal, peer_group, peer_writes, operation_id, warnings)
                if merged is DELETE:
                    result.pop(position)
                    index = {item_key(item): pos for pos, item in enumerate(result)}
                else:
                    result[position] = merged
            else:
                result.append(freeze(patch_item))
                index[key] = len(result) - 1
                journal = journal.seed_tree(resource, item_path, patch_item, source, schema, operation_id=operation_id)
        return FrozenList(result), journal
