"""Baseline name-change scenario with typed reference propagation."""

from __future__ import annotations

from typing import Any, Mapping

from ..errors import ReferenceError
from ..model import ResourceId, SourceRef, deep_copy
from ..provenance import OriginJournal
from ..schema import SchemaRegistry
from .graph import _walk, build_reference_graph


def _set_pointer(value: Any, path: str, replacement: str) -> None:
    segments = path.strip("/").split("/")
    current = value
    for segment in segments[:-1]:
        if segment.startswith("["):
            current = current[int(segment.strip("[]"))]
        else:
            current = current[segment.replace("~1", "/").replace("~0", "~")]
    leaf = segments[-1]
    if leaf.startswith("["):
        current[int(leaf.strip("[]"))] = replacement
    else:
        current[leaf.replace("~1", "/").replace("~0", "~")] = replacement


def rename_resource(
    resources: Mapping[str, dict[str, Any]],
    registry: SchemaRegistry,
    journal: OriginJournal,
    target: ResourceId,
    new_name: str,
    source: SourceRef,
    *,
    operation_id: str,
) -> tuple[dict[str, dict[str, Any]], OriginJournal]:
    if not new_name or "|" in new_name:
        raise ReferenceError("invalid-new-name", "new resource name is invalid", {"name": new_name})
    old_key = target.key
    if old_key not in resources:
        raise ReferenceError("rename-target-missing", "resource to rename does not exist", {"resource": old_key})
    new_identity = ResourceId(target.api_version, target.kind, target.namespace, new_name)
    if new_identity.key in resources:
        raise ReferenceError("rename-collision", "new resource identity already exists", {"resource": new_identity.key})
    output = deep_copy(dict(resources))
    origins = journal.clone()
    graph = build_reference_graph(output, registry)
    incoming = [(edge.source, edge.path) for edge in graph.edges if old_key in edge.targets]
    moved = output.pop(old_key)
    moved["metadata"]["name"] = new_name
    output[new_identity.key] = moved
    origins.record(new_identity.key, "/metadata/name", source, new_name, action="rename", operation_id=operation_id, derived_from=old_key)
    for source_key, path in incoming:
        _set_pointer(output[source_key], path, new_name)
        origins.record(source_key, path, source, new_name, action="derived-rename", operation_id=operation_id, derived_from=old_key)
    # The operation is accepted only if every name-level reference still
    # resolves. A content pin naturally goes stale when its target's identity
    # changes; that drift is reported by the graph and re-approved separately.
    graph = build_reference_graph(output, registry)
    failures = [edge.as_dict() for edge in graph.edges if edge.status in {"dangling", "ambiguous"}]
    if failures:
        raise ReferenceError("invalid-reference-graph", "rename leaves a name reference unresolved", {"edges": failures})
    return output, origins
