"""Provenance path migration against a replacement schema registry.

The workspace journal addresses list items either by numeric position (atomic,
ordered and set lists) or by the schema merge key (keyed lists).  A rebase may
change which representation a list uses; before the new registry is installed
every journal path must be re-expressed in the target schema's shape.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from ..errors import RebaseError
from ..model import ResourceId
from ..provenance.journal import OriginJournal, OriginRecord
from ..schema import ResourceSchema


_MISSING = object()


def split_path(path: str) -> list[str]:
    return path.strip("/").split("/") if path else []


def is_list_segment(segment: str) -> bool:
    return segment.startswith("[") and segment.endswith("]")


def _decode_field(segment: str) -> str:
    return segment.replace("~1", "/").replace("~0", "~")


def _key_text(value: Any) -> str:
    return str(value)


def _locate(items: list[Any], segment: str, rule: Any) -> tuple[int | None, Any]:
    """Find the item an existing list segment addresses under the old schema."""
    inner = segment[1:-1]
    if rule.mode == "keyed":
        parts = inner.split(",")
        if len(parts) == len(rule.keys):
            for index, item in enumerate(items):
                if isinstance(item, dict) and tuple(_key_text(item.get(key)) for key in rule.keys) == tuple(parts):
                    return index, item
            return None, None
        if inner.isdigit() and int(inner) < len(items):
            return int(inner), items[int(inner)]
        return None, None
    if inner.isdigit():
        index = int(inner)
        return index, items[index] if index < len(items) else None
    return None, None


def _new_segment(segment: str, item: Any, index: int | None, old_rule: Any, new_rule: Any, resource: str, path: str) -> str:
    if new_rule.mode == "keyed":
        if item is not None:
            if not isinstance(item, dict):
                raise RebaseError("provenance-path-unresolved", "keyed list item is not an object", {"resource": resource, "path": path})
            missing = [key for key in new_rule.keys if key not in item]
            if missing:
                raise RebaseError("provenance-key-missing", "list item cannot supply the new merge key", {"resource": resource, "path": path, "keys": missing})
            return "[" + ",".join(_key_text(item[key]) for key in new_rule.keys) + "]"
        inner = segment[1:-1]
        if old_rule.mode == "keyed" and len(inner.split(",")) == len(new_rule.keys):
            # The item is a tombstone whose parent document is gone; the old
            # key tuple still has the right arity for the new schema.
            return segment
        raise RebaseError(
            "provenance-path-unmappable",
            "list item is unavailable and its old segment cannot be re-expressed in the new schema",
            {"resource": resource, "path": path, "segment": segment},
        )
    if index is not None:
        return f"[{index}]"
    inner = segment[1:-1]
    if old_rule.mode != "keyed" and inner.isdigit():
        return segment
    raise RebaseError(
        "provenance-path-unmappable",
        "list item is unavailable and cannot be given a positional segment",
        {"resource": resource, "path": path, "segment": segment},
    )


def migrate_path(path: str, resource: Any, old_schema: ResourceSchema, new_schema: ResourceSchema, *, live: bool, resource_key: str = "") -> str:
    """Return *path* expressed with the target schema's list conventions."""
    old_segments = split_path(path)
    new_segments: list[str] = []
    node: Any = resource
    old_parent = ""
    new_parent = ""
    for segment in old_segments:
        if is_list_segment(segment):
            old_rule = old_schema.list_rule(old_parent)
            new_rule = new_schema.list_rule(new_parent)
            index: int | None = None
            item: Any = None
            if isinstance(node, list):
                index, item = _locate(node, segment, old_rule)
            elif live:
                raise RebaseError("provenance-path-unresolved", "journal path enters a list that is no longer a list", {"resource": resource_key, "path": path, "segment": segment})
            new_segment = _new_segment(segment, item, index, old_rule, new_rule, resource_key, path)
            if live and item is None:
                raise RebaseError("provenance-path-unresolved", "journal path addresses a list item that does not exist", {"resource": resource_key, "path": path, "segment": segment})
            new_segments.append(new_segment)
            node = item if item is not None else _MISSING
        else:
            key = _decode_field(segment)
            if isinstance(node, dict) and key in node:
                node = node[key]
            else:
                if live:
                    raise RebaseError("provenance-path-unresolved", "journal path does not resolve in the current resource", {"resource": resource_key, "path": path, "segment": segment})
                node = _MISSING
            new_segments.append(segment)
        old_parent = old_parent + "/" + segment
        new_parent = new_parent + "/" + new_segments[-1]
    return "/" + "/".join(new_segments)


def validate_path_shape(path: str, schema: ResourceSchema, *, resource: str = "") -> None:
    """Check a journal path uses the list conventions declared by *schema*."""
    parent = ""
    for segment in split_path(path):
        if is_list_segment(segment):
            rule = schema.list_rule(parent)
            inner = segment[1:-1]
            if rule.mode == "keyed":
                if len(inner.split(",")) != len(rule.keys):
                    raise RebaseError(
                        "provenance-path-shape",
                        "keyed list path does not carry the declared merge keys",
                        {"resource": resource, "path": path, "segment": segment, "keys": list(rule.keys)},
                    )
            elif not inner.isdigit():
                raise RebaseError(
                    "provenance-path-shape",
                    "non-keyed list path must address an item positionally",
                    {"resource": resource, "path": path, "segment": segment, "mode": rule.mode},
                )
        parent = parent + "/" + segment


def migrate_provenance(
    journal: OriginJournal,
    resources: Mapping[str, dict[str, Any]],
    old_schema_for: Any,
    new_schema_for: Any,
) -> tuple[OriginJournal, dict[str, Any]]:
    """Rebuild every origin record under the target schema.

    ``old_schema_for`` / ``new_schema_for`` take an ``ResourceId`` and return the
    schema declaration to interpret the path with.  Live records must resolve
    completely; tombstones must at least keep a structurally valid new path.
    """
    records: dict[str, OriginRecord] = {}
    rewrites: list[dict[str, Any]] = []
    tombstones = 0
    for record in journal.records():
        try:
            identity = ResourceId.parse(record.resource)
        except ValueError as exc:
            raise RebaseError("provenance-key-invalid", "origin record names an invalid resource key", {"resource": record.resource}) from exc
        resource_value = resources.get(record.resource)
        if resource_value is None and not record.deleted:
            raise RebaseError("provenance-resource-missing", "live origin record references a missing resource", {"resource": record.resource})
        old_schema = old_schema_for(identity)
        new_schema = new_schema_for(identity)
        new_path = migrate_path(record.path, resource_value, old_schema, new_schema, live=not record.deleted, resource_key=record.resource)
        validate_path_shape(new_path, new_schema, resource=record.resource)
        if record.deleted:
            tombstones += 1
        body = record.as_dict(include_values=True)
        body["path"] = new_path
        key = OriginJournal.key(record.resource, new_path)
        if key in records:
            raise RebaseError(
                "provenance-path-collision",
                "two origin records collapse to the same path under the new schema",
                {"resource": record.resource, "old_path": record.path, "new_path": new_path},
            )
        records[key] = OriginRecord.from_dict(body)
        if new_path != record.path:
            rewrites.append({"resource": record.resource, "old_path": record.path, "new_path": new_path, "deleted": record.deleted})
    summary = {
        "records": len(records),
        "tombstones": tombstones,
        "rewritten": len(rewrites),
        "rewrites": rewrites[:20],
        "rewrites_truncated": max(0, len(rewrites) - 20),
    }
    return OriginJournal(records), summary
