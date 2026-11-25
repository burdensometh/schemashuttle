"""Typed reference extraction and validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ..errors import ReferenceError
from ..model import ResourceId, deep_copy
from ..schema import ReferenceRule, SchemaRegistry


def _decode_segment(value: str) -> str:
    return value.replace("~1", "/").replace("~0", "~")


def _walk(value: Any, segments: list[str], actual: list[str]) -> Iterable[tuple[str, Any]]:
    if not segments:
        yield "/" + "/".join(actual), value
        return
    head, *tail = segments
    if head in {"*", "[*"} or head.startswith("[*"):
        if isinstance(value, list):
            for index, item in enumerate(value):
                yield from _walk(item, tail, [*actual, f"[{index}]"])
        elif isinstance(value, dict):
            for key in sorted(value):
                yield from _walk(value[key], tail, [*actual, key])
        return
    key = _decode_segment(head)
    if isinstance(value, dict) and key in value:
        yield from _walk(value[key], tail, [*actual, key.replace("/", "~1")])


@dataclass(frozen=True)
class ReferenceEdge:
    source: str
    path: str
    name: str
    namespace: str
    target_kinds: tuple[str, ...]
    target_api_versions: tuple[str, ...]
    optional: bool
    targets: tuple[str, ...]

    @property
    def status(self) -> str:
        if len(self.targets) == 1:
            return "resolved"
        if not self.targets and self.optional:
            return "optional-missing"
        if not self.targets:
            return "dangling"
        return "ambiguous"

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "path": self.path,
            "name": self.name,
            "namespace": self.namespace,
            "target_kinds": list(self.target_kinds),
            "target_api_versions": list(self.target_api_versions),
            "optional": self.optional,
            "targets": list(self.targets),
            "status": self.status,
        }


class ReferenceGraph:
    def __init__(self, edges: Iterable[ReferenceEdge]) -> None:
        self.edges = tuple(sorted(edges, key=lambda edge: (edge.source, edge.path, edge.name)))

    def validate(self) -> None:
        failures = [edge.as_dict() for edge in self.edges if edge.status in {"dangling", "ambiguous"}]
        if failures:
            raise ReferenceError("invalid-reference-graph", "reference graph contains unresolved edges", {"edges": failures})

    def as_list(self) -> list[dict[str, Any]]:
        return [edge.as_dict() for edge in self.edges]

    def targets_of(self, source: str) -> tuple[str, ...]:
        return tuple(target for edge in self.edges if edge.source == source for target in edge.targets)


def _namespace_at(resource: Mapping[str, Any], pointer: str | None, fallback: str) -> str:
    if not pointer:
        return fallback
    value: Any = resource
    for segment in pointer.strip("/").split("/"):
        if not isinstance(value, dict) or _decode_segment(segment) not in value:
            return fallback
        value = value[_decode_segment(segment)]
    return str(value)


def build_reference_graph(resources: Mapping[str, dict[str, Any]], registry: SchemaRegistry) -> ReferenceGraph:
    identities = {key: ResourceId.parse(key) for key in resources}
    edges: list[ReferenceEdge] = []
    for source_key, resource in sorted(resources.items()):
        source_identity = identities[source_key]
        schema = registry.for_resource(resource)
        for pattern, rule in schema.reference_rules.items():
            segments = pattern.strip("/").split("/") if pattern else []
            for actual_path, raw_value in _walk(resource, segments, []):
                values = raw_value if rule.many and isinstance(raw_value, list) else [raw_value]
                for raw_name in values:
                    if raw_name in {None, ""}:
                        continue
                    name = str(raw_name)
                    namespace = _namespace_at(resource, rule.namespace_path, source_identity.namespace)
                    matches = []
                    for target_key, identity in identities.items():
                        if identity.name != name or identity.namespace != namespace:
                            continue
                        if rule.target_kinds and identity.kind not in rule.target_kinds:
                            continue
                        if rule.target_api_versions and identity.api_version not in rule.target_api_versions:
                            continue
                        matches.append(target_key)
                    edges.append(ReferenceEdge(source_key, actual_path, name, namespace, rule.target_kinds, rule.target_api_versions, rule.optional, tuple(sorted(matches))))
    return ReferenceGraph(edges)

