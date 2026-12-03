"""Candidate reference validation for an uncommitted layer stack.

The candidate graph is computed from the resources a whole layer stack would
produce on top of the current revision. It is used to report the reference
changes a commit would cause and to reject the stack before any of it becomes
part of the committed workspace state. Nothing here mutates the formal
reference graph: callers only install the candidate graph after acceptance.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ..errors import ReferenceError
from ..model import deep_copy
from ..schema import SchemaRegistry
from .graph import ReferenceEdge, ReferenceGraph, build_reference_graph


EdgeView = Mapping[str, Any]


def _signature(edge: ReferenceEdge) -> tuple[Any, ...]:
    """Full edge identity including the resolved targets."""
    return (
        edge.source, edge.path, edge.name, edge.namespace,
        edge.target_kinds, edge.target_api_versions, edge.optional, edge.targets,
    )


def _group(edges: Iterable[ReferenceEdge]) -> dict[tuple[str, str], list[ReferenceEdge]]:
    groups: dict[tuple[str, str], list[ReferenceEdge]] = {}
    for edge in edges:
        groups.setdefault((edge.source, edge.path), []).append(edge)
    return groups


@dataclass(frozen=True)
class EdgeChange:
    action: str
    before: EdgeView | None
    after: EdgeView | None

    def as_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {"action": self.action}
        if self.before is not None:
            value["before"] = deep_copy(dict(self.before))
        if self.after is not None:
            value["after"] = deep_copy(dict(self.after))
        return value


@dataclass(frozen=True)
class CandidateReport:
    """Reference changes and acceptance state for a proposed layer stack."""

    graph: ReferenceGraph
    added: tuple[EdgeView, ...]
    removed: tuple[EdgeView, ...]
    retargeted: tuple[EdgeChange, ...]
    optional_missing: tuple[EdgeView, ...]
    failures: tuple[EdgeView, ...]

    @property
    def accepted(self) -> bool:
        return not self.failures

    def as_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "added": [deep_copy(dict(edge)) for edge in self.added],
            "removed": [deep_copy(dict(edge)) for edge in self.removed],
            "retargeted": [change.as_dict() for change in self.retargeted],
            "optional_missing": [deep_copy(dict(edge)) for edge in self.optional_missing],
            "failures": [deep_copy(dict(edge)) for edge in self.failures],
        }

    def validate(self) -> None:
        """Reject the candidate when a required edge is dangling or ambiguous."""
        if self.failures:
            raise ReferenceError(
                "invalid-reference-graph",
                "candidate reference graph contains unresolved edges",
                self.as_dict(),
            )


def _compare_edges(
    current: Iterable[ReferenceEdge], candidate: Iterable[ReferenceEdge],
) -> tuple[list[EdgeView], list[EdgeView], list[EdgeChange]]:
    """Classify edges as added, removed or retargeted.

    Edges are grouped by source and path (the reference slot). Identical edges
    are unchanged. Within a slot, a leftover edge pairing is a retarget when the
    slot is single-valued, or when the reference name and namespace are the
    same but the resolved targets differ. Unpaired leftovers are removed or
    added. Everything is computed from the final candidate state, so a target
    deleted and recreated by the same stack is judged as present.
    """
    old_groups = _group(current)
    new_groups = _group(candidate)
    added: list[EdgeView] = []
    removed: list[EdgeView] = []
    retargeted: list[EdgeChange] = []
    for group_key in sorted(set(old_groups) | set(new_groups), key=str):
        old_edges = old_groups.get(group_key, [])
        new_edges = new_groups.get(group_key, [])
        # Pair equal edges by count: those are unchanged.
        old_counts: dict[tuple[Any, ...], list[ReferenceEdge]] = {}
        new_counts: dict[tuple[Any, ...], list[ReferenceEdge]] = {}
        for edge in old_edges:
            old_counts.setdefault(_signature(edge), []).append(edge)
        for edge in new_edges:
            new_counts.setdefault(_signature(edge), []).append(edge)
        old_left: list[ReferenceEdge] = []
        new_left: list[ReferenceEdge] = []
        for signature in sorted(set(old_counts) | set(new_counts), key=str):
            old_values = old_counts.get(signature, [])
            new_values = new_counts.get(signature, [])
            common = min(len(old_values), len(new_values))
            old_left.extend(old_values[common:])
            new_left.extend(new_values[common:])
        # Same reference name/namespace with different resolution is a retarget.
        for name_namespace in sorted({(edge.name, edge.namespace) for edge in old_left} & {(edge.name, edge.namespace) for edge in new_left}, key=str):
            old_match = [edge for edge in old_left if (edge.name, edge.namespace) == name_namespace]
            new_match = [edge for edge in new_left if (edge.name, edge.namespace) == name_namespace]
            for old_edge, new_edge in zip(old_match, new_match):
                retargeted.append(EdgeChange("retargeted", old_edge.as_dict(), new_edge.as_dict()))
                old_left.remove(old_edge)
                new_left.remove(new_edge)
        # A single-valued slot whose reference value changed is still one slot.
        if len(old_left) == 1 and len(new_left) == 1:
            retargeted.append(EdgeChange("retargeted", old_left[0].as_dict(), new_left[0].as_dict()))
            old_left, new_left = [], []
        order = lambda edge: (edge.name, edge.namespace, _signature(edge))
        old_left.sort(key=order)
        new_left.sort(key=order)
        removed.extend(edge.as_dict() for edge in old_left)
        added.extend(edge.as_dict() for edge in new_left)
    return added, removed, retargeted


def validate_candidate_references(
    current_resources: Mapping[str, dict[str, Any]],
    candidate_resources: Mapping[str, dict[str, Any]],
    registry: SchemaRegistry,
) -> CandidateReport:
    """Compare the committed graph with the graph a layer stack would produce.

    The comparison uses the final candidate state, so a target deleted earlier
    in the stack and recreated by a later layer counts as present. The report
    is pure: the caller decides whether to install its graph.
    """
    current_graph = build_reference_graph(current_resources, registry)
    candidate_graph = build_reference_graph(candidate_resources, registry)
    added, removed, retargeted = _compare_edges(current_graph.edges, candidate_graph.edges)
    optional_missing = tuple(edge.as_dict() for edge in candidate_graph.edges if edge.status == "optional-missing")
    failures = tuple(edge.as_dict() for edge in candidate_graph.edges if edge.status in {"dangling", "ambiguous"})
    return CandidateReport(candidate_graph, tuple(added), tuple(removed), tuple(retargeted), optional_missing, failures)
