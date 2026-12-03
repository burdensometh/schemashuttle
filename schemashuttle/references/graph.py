"""Typed reference extraction and validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ..artifacts.canonical import content_digest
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


def _pointer_get(value: Any, pointer: str) -> Any:
    current: Any = value
    for segment in pointer.strip("/").split("/"):
        if not segment:
            continue
        if segment.startswith("["):
            index = int(segment.strip("[]"))
            if not isinstance(current, list) or index >= len(current):
                return None
            current = current[index]
        else:
            if not isinstance(current, dict):
                return None
            current = current.get(_decode_segment(segment))
        if current is None:
            return None
    return current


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
    pin_path: str = ""
    pinned_digest: str = ""
    observed_digest: str = ""

    @property
    def pinned(self) -> bool:
        # A pin rule is active only when the manifest actually carries a
        # digest. An empty pin field stays a plain name-only reference, so
        # existing resources opt in to content locking without migration.
        return bool(self.pin_path) and bool(self.pinned_digest)

    @property
    def status(self) -> str:
        if self.pinned:
            # A pin binds to approved target content, so the optional marker
            # never excuses a missing or drifted target.
            if not self.targets or len(self.targets) > 1:
                return "pinned-missing"
            if self.observed_digest != self.pinned_digest:
                return "stale-pin"
            return "pin-current"
        if len(self.targets) == 1:
            return "resolved"
        if not self.targets and self.optional:
            return "optional-missing"
        if not self.targets:
            return "dangling"
        return "ambiguous"

    def as_dict(self) -> dict[str, Any]:
        value = {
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
        if self.pinned:
            value["pin_path"] = self.pin_path
            value["pinned_digest"] = self.pinned_digest
            value["observed_digest"] = self.observed_digest
        return value


# Statuses that publication must reject. Name-only optional references are
# allowed to have no target; pinned references never are.
UNPUBLISHABLE_STATUSES = frozenset({"dangling", "ambiguous", "pinned-missing", "stale-pin"})


class ReferenceGraph:
    def __init__(self, edges: Iterable[ReferenceEdge]) -> None:
        self.edges = tuple(sorted(edges, key=lambda edge: (edge.source, edge.path, edge.name)))

    def validate(self) -> None:
        failures = [edge.as_dict() for edge in self.edges if edge.status in UNPUBLISHABLE_STATUSES]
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


def _pin_pointer(actual_path: str, pin_field: str) -> str:
    parent, _, _ = actual_path.rpartition("/")
    return f"{parent}/{pin_field}" if parent else f"/{pin_field}"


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
                    matches.sort()
                    pin_path = ""
                    pinned_digest = ""
                    observed_digest = ""
                    if rule.pin_field:
                        pin_path = _pin_pointer(actual_path, rule.pin_field)
                        pin_value = _pointer_get(resource, pin_path)
                        pinned_digest = "" if pin_value is None else str(pin_value)
                        if len(matches) == 1:
                            observed_digest = content_digest(resources[matches[0]])
                    edges.append(ReferenceEdge(
                        source_key, actual_path, name, namespace,
                        rule.target_kinds, rule.target_api_versions, rule.optional,
                        tuple(matches), pin_path, pinned_digest, observed_digest,
                    ))
    return ReferenceGraph(edges)
