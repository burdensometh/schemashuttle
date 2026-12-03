"""Declarative provenance disclosure policy.

A disclosure policy governs how origin records are presented in a *public*
publication view. The published resource values themselves are never changed by
a policy; only the provenance attached alongside them is filtered.

Three field modes are supported:

* ``retain``  - values and the full shadow history are published unchanged;
* ``hash``    - every decision value is replaced by a fixed-length commitment,
  so value lengths and contents are hidden while the history length and the
  event chain stay verifiable;
* ``collapse`` - like ``hash``, but the shadow history is folded away so the
  number of replacements (a side channel for field churn) is hidden. The
  collapsed event chain is still committed by the disclosure anchors.

Rules are matched against the resource identity and the absolute field path.
The first matching rule wins; ``"*"`` matches a single path segment. A rule may
target every kind via ``kind: "*"``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ..errors import SchemaShuttleError

RETAIN = "retain"
HASH = "hash"
COLLAPSE = "collapse"
MODES = frozenset({RETAIN, HASH, COLLAPSE})

POLICY_FORMAT = "schemashuttle.disclosure-policy/v1"
DEFAULT_POLICY_VERSION = "1"


class DisclosurePolicyError(SchemaShuttleError):
    pass


@dataclass(frozen=True)
class DisclosureRule:
    path: str
    mode: str
    kind: str = "*"
    api_version: str = "*"
    namespace: str = "*"

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise DisclosurePolicyError(
                "disclosure-mode", "unknown disclosure field mode",
                {"mode": self.mode, "allowed": sorted(MODES)},
            )
        if not self.path or not self.path.startswith("/"):
            raise DisclosurePolicyError("disclosure-path", "rule path must be absolute and start with '/'", {"path": self.path})

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "mode": self.mode,
            "kind": self.kind,
            "apiVersion": self.api_version,
            "namespace": self.namespace,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DisclosureRule":
        return cls(
            str(value["path"]),
            str(value["mode"]),
            str(value.get("kind", "*")),
            str(value.get("apiVersion", "*")),
            str(value.get("namespace", "*")),
        )


@dataclass(frozen=True)
class DisclosurePolicy:
    rules: tuple[DisclosureRule, ...] = ()
    version: str = DEFAULT_POLICY_VERSION
    name: str = ""

    def __post_init__(self) -> None:
        if not self.version:
            raise DisclosurePolicyError("disclosure-version", "disclosure policy requires a version")

    @property
    def is_default(self) -> bool:
        """A policy without explicit rules changes nothing beyond the
        schema-driven sensitive redaction that already exists."""
        return not self.rules

    def mode_for(self, resource_key: str, path: str) -> str | None:
        """Return the declared mode for a field, or ``None`` when no rule
        matches. Schema-sensitive fields without a matching rule are handled
        by the view renderer (legacy redaction), never by this lookup."""
        try:
            api_version, kind, namespace, _name = resource_key.split("|", 3)
        except ValueError:
            return None
        actual = _path_segments(path)
        for rule in self.rules:
            if rule.kind != "*" and rule.kind != kind:
                continue
            if rule.api_version != "*" and rule.api_version != api_version:
                continue
            if rule.namespace != "*" and rule.namespace != namespace:
                continue
            if _path_matches(rule.path, actual):
                return rule.mode
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "format": POLICY_FORMAT,
            "version": self.version,
            "name": self.name,
            "rules": [rule.as_dict() for rule in self.rules],
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DisclosurePolicy":
        format_name = value.get("format")
        if format_name not in {None, POLICY_FORMAT}:
            raise DisclosurePolicyError(
                "disclosure-format", "unsupported disclosure policy format", {"format": format_name},
            )
        rules = tuple(DisclosureRule.from_dict(item) for item in value.get("rules", []))
        return cls(rules, str(value.get("version", DEFAULT_POLICY_VERSION)), str(value.get("name", "")))


def _path_segments(path: str) -> tuple[str, ...]:
    if not path or path == "/":
        return ()
    return tuple(part for part in path.strip("/").split("/") if part)


def _path_matches(pattern: str, actual: tuple[str, ...]) -> bool:
    expected = _path_segments(pattern)
    if len(expected) != len(actual):
        return False
    return all(token == "*" or token == segment for token, segment in zip(expected, actual))


def policy_from_rules(rules: Iterable[Mapping[str, Any]], *, version: str = DEFAULT_POLICY_VERSION, name: str = "") -> DisclosurePolicy:
    return DisclosurePolicy(tuple(DisclosureRule.from_dict(rule) for rule in rules), str(version), str(name))
