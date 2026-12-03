"""Core immutable identities and layer documents."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
from typing import Any, Iterable, Mapping


JsonValue = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def deep_copy(value: Any) -> Any:
    # JSON round-tripping is deterministic and rejects accidental custom state.
    return json.loads(json.dumps(value, ensure_ascii=False))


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


@dataclass(frozen=True)
class Snapshot:
    revision: int
    schema_revision: str
    resources: Mapping[str, dict[str, Any]]
    provenance: Mapping[str, Any]
    references: tuple[Mapping[str, Any], ...] = ()
    #: Adopted key-version records keyed by declared list path pattern.
    key_versions: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    @property
    def key_evolution(self) -> Mapping[str, Mapping[str, Any]]:
        """Alias for :attr:`key_versions`."""
        return self.key_versions

    @property
    def key_version(self) -> str:
        """Active version label of the (first/sole) evolved list."""
        from .schema.evolution import primary_key_version

        return primary_key_version(dict(self.key_versions))

    def resource(self, identity: ResourceId | str) -> dict[str, Any] | None:
        key = identity if isinstance(identity, str) else identity.key
        value = self.resources.get(key)
        return deep_copy(value) if value is not None else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "schema_revision": self.schema_revision,
            "resources": deep_copy(dict(self.resources)),
            "provenance": deep_copy(dict(self.provenance)),
            "references": deep_copy(list(self.references)),
            "key_versions": deep_copy(dict(self.key_versions)),
            "key_evolution": deep_copy(dict(self.key_versions)),
        }
