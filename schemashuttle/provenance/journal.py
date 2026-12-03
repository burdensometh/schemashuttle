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
    ) -> None:
        key = self.key(resource, path)
        record = self._records.get(key)
        if record is None:
            record = OriginRecord(resource, path)
            self._records[key] = record
        record.apply(Decision(action, source, deep_copy(value), operation_id, reason, derived_from), deleted=deleted, sensitive=sensitive)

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
            from ..schema.evolution import evolution_for

            evolution = evolution_for(rule, path) if rule.mode == "keyed" else None
            for index, child in enumerate(value):
                if rule.mode == "keyed" and isinstance(child, dict):
                    if evolution is not None:
                        key_version = evolution.classify(child)
                        key_value = tuple(child.get(key) for key in key_version.keys)
                    else:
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

    def migrate_path(self, resource: str, old_path: str, new_path: str) -> bool:
        """Rename an origin record path during a key-version migration.

        If a record already exists at the canonical path (mixed old/new
        provenance), the migrated record's decisions are folded into it so the
        shadow history is not lost. Returns whether a record was moved.
        """
        old_key = self.key(resource, old_path)
        new_key = self.key(resource, new_path)
        record = self._records.pop(old_key, None)
        if record is None:
            return False
        record.path = new_path
        target = self._records.get(new_key)
        if target is None:
            self._records[new_key] = record
            return True
        for decision in record.history:
            target.history.append(decision)
        if record.winner is not None:
            target.history.append(record.winner)
            if target.winner is None:
                target.winner = record.winner
        target.deleted = target.deleted or record.deleted
        target.sensitive = target.sensitive or record.sensitive
        return True

    def live_records(self, resource: str | None = None) -> Iterable[OriginRecord]:
        for record in self._records.values():
            if not record.deleted and (resource is None or record.resource == resource):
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

