"""Field and list-item origin journal.

During composition the journal is a mutable overlay whose *records* are
immutable frozen values: adding or replacing a record is an O(1) dictionary
store, and records inherited from a base revision are shared, not copied.
When a revision is published the overlay is frozen once into a ``FrozenDict``;
that mapping is what a ``Snapshot`` retains, so later composition against it
cannot mutate an earlier revision.  Cloning a journal for an atomic layer is
a shallow dictionary copy of already-frozen records.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ..model import FrozenDict, FrozenList, SourceRef, deep_copy, freeze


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


@dataclass(frozen=True)
class OriginRecord:
    resource: str
    path: str
    winner: Decision | None = None
    history: tuple[Decision, ...] = ()
    sensitive: bool = False
    deleted: bool = False


def _decision_dict(
    action: str,
    source: SourceRef,
    value: Any,
    operation_id: str,
    reason: str,
    derived_from: str,
) -> FrozenDict:
    return FrozenDict({
        "action": action,
        "source": freeze(source.as_dict()),
        "value": freeze(value),
        "operation_id": operation_id,
        "reason": reason,
        "derived_from": derived_from,
    })


def _record_dict(
    resource: str,
    path: str,
    winner: Mapping[str, Any] | None,
    history: Iterable[Mapping[str, Any]],
    sensitive: bool,
    deleted: bool,
) -> FrozenDict:
    return FrozenDict({
        "resource": resource,
        "path": path,
        "winner": winner,
        "history": FrozenList(history),
        "sensitive": sensitive,
        "deleted": deleted,
    })


def _records_of(value: Mapping[str, Any]) -> Mapping[str, Any]:
    return value.get("records", {}) if isinstance(value, Mapping) else {}


class OriginJournal:
    def __init__(self, records: Mapping[str, Any] | None = None) -> None:
        # A mutable dict of frozen records.  Records are never modified in
        # place; a changed record replaces its key.  Records that arrive as
        # plain (e.g. from a checkpoint) are frozen once here so no snapshot
        # ever exposes a writable record.
        if records is None:
            self._records: dict[str, Any] = {}
        elif isinstance(records, FrozenDict) and all(isinstance(value, FrozenDict) for value in records.values()):
            self._records = dict(records)
        else:
            self._records = {key: value if isinstance(value, FrozenDict) else freeze(value) for key, value in records.items()}
        # ``resource::path`` prefix -> number of record keys beneath it.
        # Records are tombstoned, never removed, so a prefix with a count of
        # zero can never gain descendants; subtree scans can then be skipped
        # instead of walking the whole journal.
        self._descendants: dict[str, int] = {}
        for key in self._records:
            self._index_key(key)

    @staticmethod
    def _ancestor_keys(key: str) -> list[str]:
        resource, _, path = key.partition("::")
        if not path:
            return []
        segments = path.strip("/").split("/")
        joined = ""
        ancestors = []
        for segment in segments[:-1]:
            joined = f"{joined}/{segment}"
            ancestors.append(f"{resource}::{joined}")
        return ancestors

    def _index_key(self, key: str) -> None:
        for ancestor in self._ancestor_keys(key):
            self._descendants[ancestor] = self._descendants.get(ancestor, 0) + 1

    def _has_descendants(self, prefix: str) -> bool:
        return self._descendants.get(prefix, 0) > 0

    def _store(self, key: str, record: Mapping[str, Any]) -> None:
        if key not in self._records:
            self._index_key(key)
        self._records[key] = record

    @staticmethod
    def key(resource: str, path: str) -> str:
        return f"{resource}::{path or '/'}"

    def clone(self) -> "OriginJournal":
        """Shallow copy for an atomic layer; frozen records are shared."""
        clone = OriginJournal.__new__(OriginJournal)
        clone._records = dict(self._records)
        clone._descendants = dict(self._descendants)
        return clone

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
    ) -> "OriginJournal":
        key = self.key(resource, path)
        old = self._records.get(key)
        decision = _decision_dict(action, source, value, operation_id, reason, derived_from)
        if old is None:
            self._store(key, _record_dict(resource, path, decision, (), sensitive, deleted))
        else:
            history = list(old["history"])
            if old["winner"] is not None:
                history.append(old["winner"])
            self._store(key, _record_dict(resource, path, decision, history, sensitive, deleted))
        return self

    def _tombstone(self, key: str, record: Mapping[str, Any], source: SourceRef, operation_id: str) -> None:
        previous = record["winner"]["value"] if record["winner"] else None
        history = list(record["history"])
        if record["winner"] is not None:
            history.append(record["winner"])
        decision = _decision_dict("delete", source, previous, operation_id, "", "")
        self._store(key, _record_dict(record["resource"], record["path"], decision, history, record["sensitive"], True))

    def delete_prefix(self, resource: str, path: str, source: SourceRef, *, operation_id: str = "") -> "OriginJournal":
        prefix = self.key(resource, path)
        touched = False
        for key, record in self._records.items():
            if key == prefix or key.startswith(prefix + "/"):
                self._tombstone(key, record, source, operation_id)
                touched = True
        if not touched:
            self.record(resource, path, source, None, action="delete", operation_id=operation_id, deleted=True)
        return self

    def delete_descendants(self, resource: str, path: str, source: SourceRef, *, operation_id: str = "") -> "OriginJournal":
        """Tombstone children replaced by a scalar/list without inventing a delete of the winner path."""
        prefix = self.key(resource, path)
        if not self._has_descendants(prefix):
            return self
        for key, record in list(self._records.items()):
            if key.startswith(prefix + "/"):
                self._tombstone(key, record, source, operation_id)
        return self

    def seed_tree(self, resource: str, path: str, value: Any, source: SourceRef, schema: Any, *, operation_id: str = "") -> "OriginJournal":
        if isinstance(value, dict):
            if not value:
                self.record(resource, path, source, {}, operation_id=operation_id, sensitive=schema.field_rule(path).sensitive)
            for key, child in value.items():
                self.seed_tree(resource, f"{path}/{key}", child, source, schema, operation_id=operation_id)
            return self
        if isinstance(value, list):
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
            return self
        return self.record(resource, path, source, value, operation_id=operation_id, sensitive=schema.field_rule(path).sensitive)

    def explain(self, resource: str, path: str, *, include_values: bool = True) -> dict[str, Any] | None:
        record = self._records.get(self.key(resource, path))
        return _export_record(record, include_values=include_values) if record else None

    def live_records(self, resource: str | None = None) -> Iterable[OriginRecord]:
        for record in self._records.values():
            if not record["deleted"] and (resource is None or record["resource"] == resource):
                yield _view_record(record)

    def as_dict(self, *, include_deleted: bool = True, include_values: bool = True) -> Mapping[str, Any]:
        if include_deleted and include_values:
            # One pass: share every frozen record value in a frozen mapping.
            return FrozenDict({"format": "schemashuttle.origins/v2", "records": FrozenDict(self._records)})
        records: dict[str, Any] = {}
        for key, record in sorted(self._records.items()):
            if include_deleted or not record["deleted"]:
                records[key] = _export_record(record, include_values=include_values)
        return {"format": "schemashuttle.origins/v2", "records": records}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "OriginJournal":
        return cls(_records_of(value))


def _export_record(record: Mapping[str, Any], *, include_values: bool) -> dict[str, Any]:
    redact = record["sensitive"] or not include_values
    winner = _export_decision(record["winner"], redact=redact) if record["winner"] else None
    return {
        "resource": record["resource"],
        "path": record["path"],
        "winner": winner,
        "history": [_export_decision(item, redact=redact) for item in record["history"]],
        "sensitive": record["sensitive"],
        "deleted": record["deleted"],
    }


def _export_decision(decision: Mapping[str, Any], *, redact: bool) -> dict[str, Any]:
    value = decision["value"]
    return {
        "action": decision["action"],
        "source": dict(decision["source"]),
        "value": "<redacted>" if redact and value is not None else deep_copy(value),
        "operation_id": decision["operation_id"],
        "reason": decision["reason"],
        "derived_from": decision["derived_from"],
    }


def _view_record(record: Mapping[str, Any]) -> OriginRecord:
    winner = Decision.from_dict(record["winner"]) if record["winner"] else None
    history = tuple(Decision.from_dict(item) for item in record["history"])
    return OriginRecord(record["resource"], record["path"], winner, history, record["sensitive"], record["deleted"])
