"""Immutable preview with structural differences."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ..model import Snapshot, deep_copy
from .canonical import render_json, resource_digest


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

    def as_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "schema_revision": self.schema_revision,
            "digest": self.digest,
            "rendered": self.rendered,
            "differences": [item.as_dict() for item in self.differences],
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
    return Preview(snapshot.revision, snapshot.schema_revision, resource_digest(snapshot.resources), render_json(snapshot.resources), tuple(differences))

