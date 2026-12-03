"""Name-change scenario with typed reference and origin propagation."""

from __future__ import annotations

from typing import Any, Mapping

from ..errors import ReferenceError
from ..model import ResourceId, SourceRef, deep_copy
from ..provenance import OriginJournal
from ..schema import SchemaRegistry
from .graph import build_reference_graph


def _decode(segment: str) -> str:
    return segment.replace("~1", "/").replace("~0", "~")


def _set_pointer(value: Any, path: str, replacement: str) -> None:
    segments = path.strip("/").split("/")
    current = value
    for segment in segments[:-1]:
        if segment.startswith("["):
            current = current[int(segment.strip("[]"))]
        else:
            current = current[_decode(segment)]
    leaf = segments[-1]
    if leaf.startswith("["):
        current[int(leaf.strip("[]"))] = replacement
    else:
        current[_decode(leaf)] = replacement


def _journal_path(document: Any, path: str, schema: Any) -> str:
    """Translate a JSON-pointer edge path into the journal's keyed-list notation.

    Reference edges walk lists by numeric index (``volumes/[0]``), while the origin
    journal addresses keyed list items by their merge key (``volumes/[settings]``).
    Recording a derived write on the edge path alone would strand it beside the
    original record, so map it to the journal form instead.
    """
    segments = path.strip("/").split("/")
    current = document
    journal: list[str] = []
    for segment in segments:
        if segment.startswith("["):
            index = int(segment.strip("[]"))
            rule = schema.list_rule("/" + "/".join(journal))
            item = current[index]
            if rule.mode == "keyed" and isinstance(item, dict):
                key_value = tuple(item.get(key) for key in rule.keys)
                out = f"[{','.join(map(str, key_value))}]"
            else:
                out = f"[{index}]"
            journal.append(out)
            current = item
        else:
            current = current[_decode(segment)]
            journal.append(segment)
    return "/" + "/".join(journal)


def _already_renamed(
    journal: OriginJournal,
    old_key: str,
    new_key: str,
    operation_id: str,
) -> bool:
    """True when ``old_key`` holds only this operation's tombstoned migration records."""
    traces = list(journal.all_records(old_key))
    if not traces or not all(record.deleted for record in traces):
        return False
    if not all(record.winner and record.winner.action == "rename-source" for record in traces):
        return False
    if operation_id and not all(record.winner.operation_id == operation_id for record in traces):
        return False
    return all(record.winner.derived_from == new_key for record in traces)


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
    new_identity = ResourceId(target.api_version, target.kind, target.namespace, new_name)
    new_key = new_identity.key
    if old_key not in resources:
        # A retried operation may be replayed against the already-renamed snapshot.
        # Recognise our own committed migration and return it untouched instead of
        # appending a second round of history.
        if new_key in resources and _already_renamed(journal, old_key, new_key, operation_id):
            return deep_copy(dict(resources)), journal.clone()
        raise ReferenceError("rename-target-missing", "resource to rename does not exist", {"resource": old_key})
    if new_key in resources:
        raise ReferenceError("rename-collision", "new resource identity already exists", {"resource": new_key})

    # Everything below works on detached copies so a collision or a broken reference
    # cannot leak a partial manifest, reference set, or origin journal to the caller.
    output = deep_copy(dict(resources))
    origins = journal.clone()
    graph = build_reference_graph(output, registry)
    incoming = [(edge.source, edge.path) for edge in graph.edges if old_key in edge.targets]

    # Re-home every origin of the renamed resource under its new identity. Surviving
    # paths keep their original winner and shadow history; the old identity is left
    # with tombstoned, traceable migration records that point at the destination.
    origins.migrate_resource(
        old_key,
        new_key,
        source,
        operation_id=operation_id,
        reason=f"migrated to {new_key}",
    )

    moved = output.pop(old_key)
    moved["metadata"]["name"] = new_name
    output[new_key] = moved
    origins.record(new_key, "/metadata/name", source, new_name, action="rename", operation_id=operation_id, derived_from=old_key)

    for source_key, path in incoming:
        # A resource may reference itself; after the move that edge now lives under
        # the new identity, so read and record it there.
        destination_key = new_key if source_key == old_key else source_key
        source_schema = registry.for_resource(output[destination_key])
        journal_path = _journal_path(output[destination_key], path, source_schema)
        _set_pointer(output[destination_key], path, new_name)
        # Record the derived write at the reference graph's numeric path, inheriting the
        # original source from the journal's keyed-list path, then update that journal
        # path too so the committed value and its origin agree. Both carry the operation
        # id and name the renamed resource as their source.
        origins.record(
            destination_key,
            path,
            source,
            new_name,
            action="derived-rename",
            operation_id=operation_id,
            derived_from=old_key,
            inherit_path=journal_path,
        )
        if journal_path != path:
            origins.record(
                destination_key,
                journal_path,
                source,
                new_name,
                action="derived-rename",
                operation_id=operation_id,
                derived_from=old_key,
            )

    # The operation is accepted only if all previously resolved references still resolve.
    build_reference_graph(output, registry).validate()
    return output, origins
