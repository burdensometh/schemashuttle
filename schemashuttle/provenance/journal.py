"""Field and list-item origin journal."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ..model import SourceRef, deep_copy


@dataclass(frozen=True)
class Decision:
    action: str
    source: SourceRef
    value: Any = None
    operation_id: str = ""
    reason: str = ""
    derived_from: str = ""

    def as_dict(self, *, redact_value: bool = False) -> dict[str, Any]:
        return {
            "action": self.action,
            "source": self.source.as_dict(),
            "value": "<redacted>" if redact_value and self.value is not None else deep_copy(self.value),
            "operation_id": self.operation_id,
            "reason": self.reason,
            "derived_from": self.derived_from,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Decision":
        return cls(
            str(value["action"]), SourceRef.from_dict(value["source"]), deep_copy(value.get("value")),
            str(value.get("operation_id", "")), str(value.get("reason", "")), str(value.get("derived_from", "")),
        )


@dataclass
class OriginRecord:
    resource: str
    path: str
    winner: Decision | None = None
    history: list[Decision] = field(default_factory=list)
    sensitive: bool = False
    deleted: bool = False

    def apply(self, decision: Decision, *, deleted: bool = False, sensitive: bool | None = None) -> None:
        if self.winner is not None:
            self.history.append(self.winner)
        self.winner = decision
        self.deleted = deleted
        if sensitive is not None:
            self.sensitive = sensitive

    def as_dict(self, *, include_values: bool = True) -> dict[str, Any]:
        redact = self.sensitive or not include_values
        return {
            "resource": self.resource,
            "path": self.path,
            "winner": self.winner.as_dict(redact_value=redact) if self.winner else None,
            "history": [item.as_dict(redact_value=redact) for item in self.history],
            "sensitive": self.sensitive,
            "deleted": self.deleted,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "OriginRecord":
        record = cls(str(value["resource"]), str(value["path"]), sensitive=bool(value.get("sensitive")), deleted=bool(value.get("deleted")))
        if value.get("winner"):
            record.winner = Decision.from_dict(value["winner"])
        record.history = [Decision.from_dict(item) for item in value.get("history", [])]
        return record


def _migration_trace(
    resource: str,
    path: str,
    source: SourceRef,
    operation_id: str,
    new_resource: str,
    reason: str,
    previous: OriginRecord | None,
) -> OriginRecord:
    """Tombstoned record left on the old identity when a resource is renamed.

    It keeps the prior shadow history for traceability, but its winner is a
    ``rename-source`` decision pointing at ``new_resource`` and ``operation_id``, so
    the record never claims to own a surviving value.
    """
    trace = OriginRecord(resource, path, sensitive=previous.sensitive if previous else False, deleted=True)
    if previous is not None:
        trace.history = [item for item in previous.history]
        if previous.winner is not None:
            trace.history.append(previous.winner)
    value = previous.winner.value if previous is not None and previous.winner is not None else None
    trace.winner = Decision("rename-source", source, deep_copy(value), operation_id, reason, new_resource)
    return trace


class OriginJournal:
    def __init__(self, records: Mapping[str, OriginRecord] | None = None) -> None:
        self._records: dict[str, OriginRecord] = dict(records or {})

    @staticmethod
    def key(resource: str, path: str) -> str:
        return f"{resource}::{path or '/'}"

    def clone(self) -> "OriginJournal":
        return OriginJournal.from_dict(self.as_dict(include_deleted=True, include_values=True))

    def record(
        self,
        resource: str,
        path: str,
        source: SourceRef,
        value: Any,
        *,
        action: str = "set",
        operation_id: str = "",
        reason: str = "",
        derived_from: str = "",
        sensitive: bool = False,
        deleted: bool = False,
        inherit_path: str | None = None,
    ) -> None:
        key = self.key(resource, path)
        record = self._records.get(key)
        if record is None:
            record = OriginRecord(resource, path)
            self._records[key] = record
            if inherit_path is not None:
                # Seed a new record with the origin it derives from so the original
                # source and its shadow history are not lost on a derived write.
                base = self._records.get(self.key(resource, inherit_path))
                if base is not None:
                    record.history = list(base.history)
                    if base.winner is not None:
                        record.history.append(base.winner)
                    record.sensitive = base.sensitive
                    sensitive = sensitive or base.sensitive
        record.apply(Decision(action, source, deep_copy(value), operation_id, reason, derived_from), deleted=deleted, sensitive=sensitive)

    def migrate_resource(
        self,
        old_resource: str,
        new_resource: str,
        source: SourceRef,
        *,
        operation_id: str = "",
        reason: str = "",
    ) -> None:
        """Re-home every origin record of a renamed resource.

        Surviving (and historical) field records move to ``new_resource`` unchanged so
        their original winning source and shadow history remain queryable.  The
        ``old_resource`` identity keeps a tombstoned ``rename-source`` record per path
        that points at the destination, so the move stays traceable without claiming to
        own any surviving value.
        """
        trace_reason = reason or new_resource
        if old_resource == new_resource:
            return
        originals = [record for record in self._records.values() if record.resource == old_resource]
        if not originals:
            # Still leave one traceable marker so a committed move is recognisable even
            # when the resource never had per-field origins.
            self._records[self.key(old_resource, "")] = _migration_trace(
                old_resource, "", source, operation_id, new_resource, trace_reason, None,
            )
            return
        for record in originals:
            old_key = self.key(old_resource, record.path)
            new_key = self.key(new_resource, record.path)
            moved = OriginRecord(
                new_resource,
                record.path,
                winner=record.winner,
                history=list(record.history),
                sensitive=record.sensitive,
                deleted=record.deleted,
            )
            existing = self._records.get(new_key)
            if existing is not None and existing is not record:
                moved.history = list(existing.history) + moved.history
                if existing.winner is not None:
                    moved.history.append(existing.winner)
                moved.deleted = moved.deleted or existing.deleted
            trace = _migration_trace(
                old_resource, record.path, source, operation_id, new_resource, trace_reason, record,
            )
            self._records[old_key] = trace
            self._records[new_key] = moved

    def delete_prefix(self, resource: str, path: str, source: SourceRef, *, operation_id: str = "") -> None:
        prefix = self.key(resource, path)
        touched = False
        for key, record in self._records.items():
            if key == prefix or key.startswith(prefix + "/"):
                previous = record.winner.value if record.winner else None
                record.apply(Decision("delete", source, previous, operation_id), deleted=True)
                touched = True
        if not touched:
            self.record(resource, path, source, None, action="delete", operation_id=operation_id, deleted=True)

    def delete_descendants(self, resource: str, path: str, source: SourceRef, *, operation_id: str = "") -> None:
        """Tombstone children replaced by a scalar/list without inventing a delete of the winner path."""
        prefix = self.key(resource, path)
        for key, record in self._records.items():
            if key.startswith(prefix + "/"):
                previous = record.winner.value if record.winner else None
                record.apply(Decision("delete", source, previous, operation_id), deleted=True)

    def seed_tree(self, resource: str, path: str, value: Any, source: SourceRef, schema: Any, *, operation_id: str = "") -> None:
        if isinstance(value, dict):
            if not value:
                self.record(resource, path, source, {}, operation_id=operation_id, sensitive=schema.field_rule(path).sensitive)
            for key, child in value.items():
                self.seed_tree(resource, f"{path}/{key}", child, source, schema, operation_id=operation_id)
        elif isinstance(value, list):
            rule = schema.list_rule(path)
            if not value:
                self.record(resource, path, source, [], operation_id=operation_id, sensitive=schema.field_rule(path).sensitive)
            for index, child in enumerate(value):
                if rule.mode == "keyed" and isinstance(child, dict):
                    key_value = tuple(child.get(key) for key in rule.keys)
                    segment = f"[{','.join(map(str, key_value))}]"
                else:
                    segment = f"[{index}]"
                self.seed_tree(resource, f"{path}/{segment}", child, source, schema, operation_id=operation_id)
        else:
            self.record(resource, path, source, value, operation_id=operation_id, sensitive=schema.field_rule(path).sensitive)

    def explain(self, resource: str, path: str, *, include_values: bool = True) -> dict[str, Any] | None:
        record = self._records.get(self.key(resource, path))
        return record.as_dict(include_values=include_values) if record else None

    def live_records(self, resource: str | None = None) -> Iterable[OriginRecord]:
        for record in self._records.values():
            if not record.deleted and (resource is None or record.resource == resource):
                yield record

    def all_records(self, resource: str | None = None) -> Iterable[OriginRecord]:
        """Every record for an identity, including tombstoned migration traces."""
        for record in self._records.values():
            if resource is None or record.resource == resource:
                yield record

    def as_dict(self, *, include_deleted: bool = True, include_values: bool = True) -> dict[str, Any]:
        records = {}
        for key, record in sorted(self._records.items()):
            if include_deleted or not record.deleted:
                records[key] = record.as_dict(include_values=include_values)
        return {"format": "schemashuttle.origins/v2", "records": records}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "OriginJournal":
        records = {key: OriginRecord.from_dict(item) for key, item in value.get("records", {}).items()}
        return cls(records)

