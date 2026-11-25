"""Origin queries and comparisons used by explain endpoints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .journal import OriginJournal, OriginRecord


@dataclass(frozen=True)
class OriginChange:
    resource: str
    path: str
    before_source: str | None
    after_source: str | None
    action: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "resource": self.resource,
            "path": self.path,
            "before_source": self.before_source,
            "after_source": self.after_source,
            "action": self.action,
        }


def subtree(journal: OriginJournal, resource: str, path: str, *, include_values: bool = True) -> list[dict[str, Any]]:
    prefix = path.rstrip("/")
    values = []
    for record in journal.live_records(resource):
        if record.path == prefix or record.path.startswith(prefix + "/"):
            values.append(record.as_dict(include_values=include_values))
    return sorted(values, key=lambda item: item["path"])


def by_source(journal: OriginJournal, source_id: str, *, include_values: bool = False) -> list[dict[str, Any]]:
    values = []
    for record in journal.live_records():
        if record.winner and record.winner.source.source_id == source_id:
            values.append(record.as_dict(include_values=include_values))
    return sorted(values, key=lambda item: (item["resource"], item["path"]))


def compare(before: OriginJournal, after: OriginJournal) -> tuple[OriginChange, ...]:
    left = {(item.resource, item.path): item for item in before.live_records()}
    right = {(item.resource, item.path): item for item in after.live_records()}
    changes: list[OriginChange] = []
    for key in sorted(set(left) | set(right)):
        old = left.get(key)
        new = right.get(key)
        old_source = old.winner.source.source_id if old and old.winner else None
        new_source = new.winner.source.source_id if new and new.winner else None
        if old_source == new_source and bool(old) == bool(new):
            continue
        action = "add" if old is None else "delete" if new is None else "replace"
        changes.append(OriginChange(key[0], key[1], old_source, new_source, action))
    return tuple(changes)

