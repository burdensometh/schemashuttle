"""Baseline name-change scenario with typed reference propagation."""

from __future__ import annotations

from typing import Any, Mapping

from ..errors import ReferenceError
from ..model import FrozenDict, FrozenList, ResourceId, SourceRef, freeze
from ..provenance import OriginJournal
from ..schema import SchemaRegistry
from .graph import build_reference_graph


def _segments(path: str) -> list[str]:
    return path.strip("/").split("/") if path else []


def _decode(segment: str) -> str:
    return segment.replace("~1", "/").replace("~0", "~")


def _set_pointer(value: Any, path: str, replacement: str) -> Any:
    """Return a new value with one leaf replaced, sharing untouched siblings."""
    segments = _segments(path)
    if not segments:
        return replacement
    head, *tail = segments
    if head.startswith("["):
        if not isinstance(value, list):
            raise ReferenceError("rename-pointer", "reference path does not address a list item", {"path": path})
        index = int(head.strip("[]"))
        output = list(value)
        output[index] = _set_pointer(output[index], "/".join(tail), replacement)
        return FrozenList(output)
    if not isinstance(value, dict):
        raise ReferenceError("rename-pointer", "reference path does not address an object field", {"path": path})
    key = _decode(head)
    output = dict(value)
    if tail:
        output[key] = _set_pointer(output[key], "/".join(tail), replacement)
    else:
        output[key] = replacement
    return FrozenDict(output)


def rename_resource(
    resources: Mapping[str, dict[str, Any]],
    registry: SchemaRegistry,
    journal: OriginJournal,
    target: ResourceId,
    new_name: str,
    source: SourceRef,
    *,
    operation_id: str,
) -> tuple[Mapping[str, Any], OriginJournal]:
    if not new_name or "|" in new_name:
        raise ReferenceError("invalid-new-name", "new resource name is invalid", {"name": new_name})
    old_key = target.key
    if old_key not in resources:
        raise ReferenceError("rename-target-missing", "resource to rename does not exist", {"resource": old_key})
    new_identity = ResourceId(target.api_version, target.kind, target.namespace, new_name)
    if new_identity.key in resources:
        raise ReferenceError("rename-collision", "new resource identity already exists", {"resource": new_identity.key})
    # Shallow mapping copy: unchanged resources keep sharing their frozen
    # subtrees with the previous revision.
    output = dict(resources)
    origins = journal.clone()
    graph = build_reference_graph(output, registry)
    incoming = [(edge.source, edge.path) for edge in graph.edges if old_key in edge.targets]
    moved = output.pop(old_key)
    moved = _set_pointer(moved, "/metadata/name", new_name)
    output[new_identity.key] = freeze(moved)
    origins = origins.record(new_identity.key, "/metadata/name", source, new_name, action="rename", operation_id=operation_id, derived_from=old_key)
    for source_key, path in incoming:
        output[source_key] = _set_pointer(output[source_key], path, new_name)
        origins = origins.record(source_key, path, source, new_name, action="derived-rename", operation_id=operation_id, derived_from=old_key)
    # The operation is accepted only if all previously resolved references still resolve.
    build_reference_graph(output, registry).validate()
    return FrozenDict(output), origins
