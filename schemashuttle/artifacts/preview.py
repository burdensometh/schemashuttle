"""Immutable preview with structural differences."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ..model import Snapshot, deep_copy
from ..provenance import OriginJournal
from .canonical import render_json, resource_digest


# Statuses that explain why a content-pinned reference cannot be published.
PIN_BLOCKING_STATUSES = frozenset({"pinned-missing", "stale-pin"})


@dataclass(frozen=True)
class Difference:
    resource: str
    path: str
    action: str
    before: Any
    after: Any

    def as_dict(self) -> dict[str, Any]:
        return {"resource": self.resource, "path": self.path, "action": self.action, "before": deep_copy(self.before), "after": deep_copy(self.after)}


@dataclass(frozen=True)
class Preview:
    revision: int
    schema_revision: str
    digest: str
    rendered: str
    differences: tuple[Difference, ...]
    references: tuple[Mapping[str, Any], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "schema_revision": self.schema_revision,
            "digest": self.digest,
            "rendered": self.rendered,
            "differences": [item.as_dict() for item in self.differences],
            "references": [deep_copy(dict(item)) for item in self.references],
        }


def _diff(resource: str, path: str, before: Any, after: Any, output: list[Difference]) -> None:
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            child_path = f"{path}/{key}"
            if key not in before:
                output.append(Difference(resource, child_path, "add", None, after[key]))
            elif key not in after:
                output.append(Difference(resource, child_path, "delete", before[key], None))
            else:
                _diff(resource, child_path, before[key], after[key], output)
        return
    output.append(Difference(resource, path or "/", "replace", before, after))


def _reference_entries(snapshot: Snapshot) -> tuple[dict[str, Any], ...]:
    journal = OriginJournal.from_dict(snapshot.provenance)
    entries: list[dict[str, Any]] = []
    for edge in snapshot.references:
        entry = deep_copy(dict(edge))
        if entry.get("pin_path"):
            record = journal.explain_like(entry["source"], entry["pin_path"], include_values=False)
            action = record["winner"].get("action") if record and record.get("winner") else None
            if entry["status"] == "pin-current" and action == "pin-approved":
                entry["approval"] = "approved-update"
            elif entry["status"] in PIN_BLOCKING_STATUSES:
                entry["approval"] = "unapproved"
            else:
                entry["approval"] = "unchanged"
        entries.append(entry)
    return tuple(entries)


def create_preview(snapshot: Snapshot, previous: Snapshot | None = None) -> Preview:
    differences: list[Difference] = []
    old = previous.resources if previous else {}
    for key in sorted(set(old) | set(snapshot.resources)):
        if key not in old:
            differences.append(Difference(key, "/", "add-resource", None, snapshot.resources[key]))
        elif key not in snapshot.resources:
            differences.append(Difference(key, "/", "delete-resource", old[key], None))
        else:
            _diff(key, "", old[key], snapshot.resources[key], differences)
    return Preview(
        snapshot.revision, snapshot.schema_revision, resource_digest(snapshot.resources),
        render_json(snapshot.resources), tuple(differences), _reference_entries(snapshot),
    )
