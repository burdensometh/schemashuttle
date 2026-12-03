"""Structural schema declarations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


def normalize_path(path: str) -> str:
    if not path or path == "/":
        return ""
    return "/" + "/".join(part for part in path.strip("/").split("/") if part)


@dataclass(frozen=True)
class ListRule:
    mode: str = "atomic"  # atomic, ordered, set, keyed
    keys: tuple[str, ...] = ()
    preserve_order: bool = True

    def __post_init__(self) -> None:
        if self.mode not in {"atomic", "ordered", "set", "keyed"}:
            raise ValueError(f"unknown list mode {self.mode}")
        if self.mode == "keyed" and not self.keys:
            raise ValueError("keyed list requires at least one key")

    def as_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "keys": list(self.keys), "preserve_order": self.preserve_order}


@dataclass(frozen=True)
class FieldRule:
    value_type: str = "any"
    nullable: bool = False
    sensitive: bool = False
    immutable: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "value_type": self.value_type,
            "nullable": self.nullable,
            "sensitive": self.sensitive,
            "immutable": self.immutable,
        }


@dataclass(frozen=True)
class ReferenceRule:
    target_kinds: tuple[str, ...]
    target_api_versions: tuple[str, ...] = ()
    namespace_path: str | None = None
    optional: bool = False
    many: bool = False
    # Name of a sibling field (next to the reference value) that pins the
    # digest of the target's approved content. Empty means name-only binding.
    pin_field: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "target_kinds": list(self.target_kinds),
            "target_api_versions": list(self.target_api_versions),
            "namespace_path": self.namespace_path,
            "optional": self.optional,
            "many": self.many,
            "pin_field": self.pin_field,
        }


@dataclass(frozen=True)
class ResourceSchema:
    api_version: str
    kind: str
    list_rules: Mapping[str, ListRule] = field(default_factory=dict)
    field_rules: Mapping[str, FieldRule] = field(default_factory=dict)
    reference_rules: Mapping[str, ReferenceRule] = field(default_factory=dict)
    allow_unknown: bool = True

    @property
    def identity(self) -> str:
        return f"{self.api_version}|{self.kind}"

    def list_rule(self, path: str) -> ListRule:
        return self._match(self.list_rules, path) or ListRule()

    def field_rule(self, path: str) -> FieldRule:
        return self._match(self.field_rules, path) or FieldRule()

    def reference_rule(self, path: str) -> ReferenceRule | None:
        return self._match(self.reference_rules, path)

    @staticmethod
    def _match(rules: Mapping[str, Any], path: str) -> Any:
        normalized = normalize_path(path)
        exact = rules.get(normalized)
        if exact is not None:
            return exact
        actual = normalized.strip("/").split("/") if normalized else []
        best: tuple[int, Any] | None = None
        for pattern, rule in rules.items():
            expected = normalize_path(pattern).strip("/").split("/") if pattern else []
            if len(actual) != len(expected):
                continue
            if all(a == e or e == "*" or (e.startswith("[") and a.startswith("[")) for a, e in zip(actual, expected)):
                score = sum(e not in {"*", "[*]"} for e in expected)
                if best is None or score > best[0]:
                    best = (score, rule)
        return best[1] if best else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "api_version": self.api_version,
            "kind": self.kind,
            "allow_unknown": self.allow_unknown,
            "list_rules": {normalize_path(k): v.as_dict() for k, v in sorted(self.list_rules.items())},
            "field_rules": {normalize_path(k): v.as_dict() for k, v in sorted(self.field_rules.items())},
            "reference_rules": {normalize_path(k): v.as_dict() for k, v in sorted(self.reference_rules.items())},
        }

