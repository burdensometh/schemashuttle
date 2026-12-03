"""Immutable previews bound to a single workspace revision."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ..model import Snapshot, deep_copy, freeze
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


class Preview:
    """A rendered view that always describes the revision it was opened on.

    Preview values are frozen trees derived from the snapshot.  Holding a
    preview therefore pins that revision: later applies build new snapshots
    and cannot alter this object, and the store cannot reclaim its data until
    the preview (or its lease) is released.
    """

    __slots__ = ("revision", "schema_revision", "digest", "rendered", "differences", "snapshot", "_resource_digest")

    def __init__(
        self,
        revision: int,
        schema_revision: str,
        digest: str,
        rendered: str,
        differences: tuple[Difference, ...],
        *,
        snapshot: Snapshot | None = None,
        resource_digest_value: str | None = None,
    ) -> None:
        self.revision = int(revision)
        self.schema_revision = str(schema_revision)
        self.digest = str(digest)
        self.rendered = str(rendered)
        self.differences = tuple(differences)
        self.snapshot = snapshot
        self._resource_digest = resource_digest_value or str(digest)

    @property
    def resource_digest(self) -> str:
        return self._resource_digest

    def as_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "schema_revision": self.schema_revision,
            "digest": self.digest,
            "rendered": self.rendered,
            "differences": [item.as_dict() for item in self.differences],
        }

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Preview):
            return NotImplemented
        return (
            self.revision == other.revision
            and self.schema_revision == other.schema_revision
            and self.digest == other.digest
            and self.rendered == other.rendered
            and self.differences == other.differences
        )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Preview(revision={self.revision!r}, digest={self.digest!r})"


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
    rendered = render_json(snapshot.resources)
    digest = resource_digest(snapshot.resources)
    return Preview(
        snapshot.revision,
        snapshot.schema_revision,
        digest,
        rendered,
        tuple(differences),
        snapshot=snapshot,
        resource_digest_value=digest,
    )
