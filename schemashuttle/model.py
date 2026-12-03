"""Core immutable identities, layer documents and shared snapshots.

Snapshots are built from frozen JSON value trees.  Every mutable operation
produces a fresh tree that shares unchanged subtrees with the previous one,
so a workspace apply costs the size of what changed rather than the size of
the whole workspace.  A tree is never modified in place: the copy-on-write
helpers below only ever build replacements along the edited path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
from typing import Any, Iterable, Iterator, Mapping


JsonValue = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]


class FrozenDict(dict):
    """A dict that refuses mutation but serializes and compares like a dict."""

    __slots__ = ()

    def _immutable(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("snapshot values are immutable")

    __setitem__ = _immutable
    __delitem__ = _immutable
    __ior__ = _immutable
    clear = _immutable
    pop = _immutable
    popitem = _immutable
    setdefault = _immutable
    update = _immutable

    def __hash__(self) -> int:  # pragma: no cover - dicts are not hashable by policy
        raise TypeError("snapshot values are not hashable")


class FrozenList(list):
    """A list that refuses mutation but serializes and compares like a list."""

    __slots__ = ()

    def _immutable(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("snapshot values are immutable")

    __setitem__ = _immutable
    __delitem__ = _immutable
    __iadd__ = _immutable
    __imul__ = _immutable
    append = _immutable
    clear = _immutable
    extend = _immutable
    insert = _immutable
    pop = _immutable
    remove = _immutable
    reverse = _immutable
    sort = _immutable


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def deep_copy(value: Any) -> Any:
    # JSON round-tripping is deterministic and rejects accidental custom state.
    # It is also the escape hatch from a frozen tree: callers that need a
    # private, mutable value must ask for one explicitly.
    return json.loads(json.dumps(value, ensure_ascii=False))


def freeze(value: Any) -> Any:
    """Return an immutable value tree, reusing argumentally-provided nodes.

    Nodes that are already frozen are returned as-is so successive revisions
    can share whole subtrees without copying them.
    """
    if isinstance(value, FrozenDict):
        return value
    if isinstance(value, FrozenList):
        return value
    if isinstance(value, dict):
        output: dict[str, Any] = {}
        for key, child in value.items():
            output[key] = freeze(child)
        return FrozenDict(output)
    if isinstance(value, list):
        return FrozenList([freeze(child) for child in value])
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise TypeError(f"snapshot values must be JSON transferable, got {type(value).__name__}")

def is_frozen(value: Any) -> bool:
    if isinstance(value, (FrozenDict, FrozenList)):
        return True
    if isinstance(value, dict):
        return all(is_frozen(child) for child in value.values())
    if isinstance(value, list):
        return all(is_frozen(child) for child in value)
    return True


def thaw(value: Any) -> Any:
    """Alias for deep_copy that names the intent: leave the frozen tree."""
    return deep_copy(value)


def value_digest(value: Any) -> str:
    return sha256(canonical_json(value)).hexdigest()


@dataclass(frozen=True, order=True)
class ResourceId:
    api_version: str
    kind: str
    namespace: str
    name: str

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> "ResourceId":
        metadata = document.get("metadata") or {}
        return cls(
            str(document.get("apiVersion", "")),
            str(document.get("kind", "")),
            str(metadata.get("namespace", "default")),
            str(metadata.get("name", "")),
        )

    @property
    def key(self) -> str:
        return f"{self.api_version}|{self.kind}|{self.namespace}|{self.name}"

    @classmethod
    def parse(cls, key: str) -> "ResourceId":
        parts = key.split("|", 3)
        if len(parts) != 4:
            raise ValueError(f"invalid resource key: {key}")
        return cls(*parts)

    def as_dict(self) -> dict[str, str]:
        return {
            "apiVersion": self.api_version,
            "kind": self.kind,
            "namespace": self.namespace,
            "name": self.name,
        }


@dataclass(frozen=True)
class SourceRef:
    source_id: str
    ordinal: int
    document: int = 0
    label: str = ""
    digest: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "ordinal": self.ordinal,
            "document": self.document,
            "label": self.label,
            "digest": self.digest,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "SourceRef":
        return cls(
            str(value["source_id"]), int(value["ordinal"]), int(value.get("document", 0)),
            str(value.get("label", "")), str(value.get("digest", "")),
        )


@dataclass(frozen=True)
class Document:
    resource_id: ResourceId
    value: dict[str, Any]
    source: SourceRef


@dataclass(frozen=True)
class Layer:
    source: SourceRef
    documents: tuple[Document, ...]
    peer_group: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        source_id: str,
        ordinal: int,
        values: Iterable[Mapping[str, Any]],
        *,
        label: str = "",
        peer_group: str = "",
    ) -> "Layer":
        raw_values = [deep_copy(dict(value)) for value in values]
        digest = sha256(canonical_json(raw_values)).hexdigest()
        base = SourceRef(source_id, ordinal, 0, label, digest)
        docs: list[Document] = []
        seen: set[ResourceId] = set()
        for index, value in enumerate(raw_values):
            identity = ResourceId.from_document(value)
            if identity in seen:
                from .errors import ComposeError
                raise ComposeError("duplicate-resource", "a layer contains the same resource twice", {"resource": identity.key})
            seen.add(identity)
            source = SourceRef(source_id, ordinal, index, label, digest)
            docs.append(Document(identity, value, source))
        return cls(base, tuple(docs), peer_group)

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source.as_dict(),
            "peer_group": self.peer_group,
            "metadata": dict(self.metadata),
            "documents": [doc.value for doc in self.documents],
        }


class Snapshot:
    """An immutable, structurally-shared view of a workspace revision.

    ``resources`` and ``provenance`` are frozen trees.  A snapshot never
    changes after construction; a mutation builds a new ``Snapshot`` that
    shares every untouched resource (and every untouched provenance record)
    with its predecessor.
    """

    __slots__ = ("revision", "schema_revision", "resources", "provenance", "references", "_digest", "__weakref__")

    def __init__(
        self,
        revision: int,
        schema_revision: str,
        resources: Mapping[str, Any],
        provenance: Mapping[str, Any],
        references: Iterable[Mapping[str, Any]] = (),
    ) -> None:
        self.revision = int(revision)
        self.schema_revision = str(schema_revision)
        # An already-frozen mapping is shared verbatim; otherwise freeze
        # (potentially untrusted, mutable) input into an immutable tree.
        self.resources = resources if isinstance(resources, FrozenDict) else freeze(dict(resources))
        self.provenance = provenance if isinstance(provenance, FrozenDict) else freeze(dict(provenance))
        self.references = references if isinstance(references, FrozenList) else freeze(list(references))
        self._digest: str | None = None

    @property
    def digest(self) -> str:
        if self._digest is None:
            self._digest = value_digest([self.revision, self.schema_revision, list(self.resources.values()), dict(self.provenance), list(self.references)])
        return self._digest

    def resource(self, identity: ResourceId | str) -> dict[str, Any] | None:
        key = identity if isinstance(identity, str) else identity.key
        value = self.resources.get(key)
        return deep_copy(value) if value is not None else None

    def frozen_resource(self, identity: ResourceId | str) -> Any:
        key = identity if isinstance(identity, str) else identity.key
        return self.resources.get(key)

    def with_resources(self, resources: Mapping[str, Any]) -> "Snapshot":
        return Snapshot(self.revision, self.schema_revision, resources, self.provenance, self.references)

    def with_provenance(self, provenance: Mapping[str, Any]) -> "Snapshot":
        return Snapshot(self.revision, self.schema_revision, self.resources, provenance, self.references)

    def derive(
        self,
        *,
        revision: int | None = None,
        resources: Mapping[str, Any] | None = None,
        provenance: Mapping[str, Any] | None = None,
        references: Iterable[Mapping[str, Any]] | None = None,
    ) -> "Snapshot":
        return Snapshot(
            self.revision if revision is None else revision,
            self.schema_revision,
            self.resources if resources is None else resources,
            self.provenance if provenance is None else provenance,
            self.references if references is None else references,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "schema_revision": self.schema_revision,
            "resources": deep_copy(dict(self.resources)),
            "provenance": deep_copy(dict(self.provenance)),
            "references": deep_copy(list(self.references)),
        }

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Snapshot):
            return NotImplemented
        return (
            self.revision == other.revision
            and self.schema_revision == other.schema_revision
            and self.resources == other.resources
            and self.provenance == other.provenance
            and self.references == other.references
        )

    def __hash__(self) -> int:
        return hash((self.revision, self.schema_revision, self.digest))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Snapshot(revision={self.revision!r}, schema_revision={self.schema_revision!r}, resources={len(self.resources)} items)"
