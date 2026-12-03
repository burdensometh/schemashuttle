"""Structural schema declarations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


def normalize_path(path: str) -> str:
    if not path or path == "/":
        return ""
    return "/" + "/".join(part for part in path.strip("/").split("/") if part)


@dataclass(frozen=True)
class KeyVersion:
    """A named generation of a keyed list's merge identity.

    The active generation is the rule's ``keys``; older generations are declared
    as key versions so patches and artifacts written against the old identity can
    be resolved onto the current items during a key evolution.
    """

    version: str
    keys: tuple[str, ...]

    def __post_init__(self) -> None:
        if not str(self.version):
            raise ValueError("key version requires a version label")
        keys = tuple(str(key) for key in self.keys)
        if not keys:
            raise ValueError("key version requires at least one key field")
        object.__setattr__(self, "version", str(self.version))
        object.__setattr__(self, "keys", keys)

    def as_dict(self) -> dict[str, Any]:
        return {"version": self.version, "keys": list(self.keys)}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | "KeyVersion") -> "KeyVersion":
        if isinstance(value, KeyVersion):
            return value
        return cls(str(value["version"]), tuple(str(key) for key in value.get("keys", ())))


# Backwards-friendly alias for callers that name the concept after the rule.
ListKeyVersion = KeyVersion


@dataclass(frozen=True)
class ListRule:
    mode: str = "atomic"  # atomic, ordered, set, keyed
    keys: tuple[str, ...] = ()
    preserve_order: bool = True
    # Label of the active key generation (e.g. "v2" for ("name", "containerPort")).
    key_version: str = ""
    # Declared key generations. May contain only legacy generations or the full
    # history including the active one; evolution_for() normalizes both shapes.
    key_versions: tuple[KeyVersion, ...] = ()
    # Alternative spellings accepted for declarative evolution declarations.
    legacy_key_versions: tuple[KeyVersion, ...] = ()
    legacy_keys: tuple[tuple[str, ...], ...] = ()
    # Convenience alias: a {"keyVersion", "versions", "legacy"} declaration or a
    # sequence of KeyVersion objects. Normalized into the fields above.
    key_evolution: Any = None

    def __post_init__(self) -> None:
        if self.mode not in {"atomic", "ordered", "set", "keyed"}:
            raise ValueError(f"unknown list mode {self.mode}")
        keys = tuple(str(key) for key in self.keys)
        if self.mode == "keyed" and not keys:
            raise ValueError("keyed list requires at least one key")
        object.__setattr__(self, "keys", keys)
        for field_name in ("key_versions", "legacy_key_versions"):
            versions = tuple(
                item if isinstance(item, KeyVersion) else KeyVersion.from_dict(item)
                for item in getattr(self, field_name)
            )
            object.__setattr__(self, field_name, versions)
        legacy = tuple(tuple(str(key) for key in entry) for entry in self.legacy_keys)
        object.__setattr__(self, "legacy_keys", legacy)
        object.__setattr__(self, "key_version", str(self.key_version or ""))
        if self.key_evolution is not None:
            self._normalize_key_evolution()

    def _normalize_key_evolution(self) -> None:
        evolution = self.key_evolution
        key_versions = list(self.key_versions)
        legacy_versions = list(self.legacy_key_versions)
        key_version = self.key_version
        if isinstance(evolution, KeyVersion):
            key_versions.append(evolution)
        elif isinstance(evolution, Mapping):
            if evolution.get("keyVersion") and not key_version:
                key_version = str(evolution["keyVersion"])
            for index, entry in enumerate(evolution.get("versions", []) or []):
                version = entry if isinstance(entry, KeyVersion) else KeyVersion.from_dict(entry)
                if not version.version:
                    version = KeyVersion(f"v{index + 1}", version.keys)
                key_versions.append(version)
            legacy_field = evolution.get("legacy", evolution.get("previous", []))
            for index, entry in enumerate(legacy_field or []):
                version = entry if isinstance(entry, KeyVersion) else KeyVersion.from_dict(entry)
                if not version.version:
                    version = KeyVersion(f"legacy-{index + 1}", version.keys)
                legacy_versions.append(version)
        elif isinstance(evolution, (list, tuple)):
            for index, entry in enumerate(evolution):
                if isinstance(entry, KeyVersion):
                    key_versions.append(entry)
                elif isinstance(entry, Mapping):
                    version = KeyVersion.from_dict(entry)
                    if not version.version:
                        version = KeyVersion(f"v{index + 1}", version.keys)
                    key_versions.append(version)
                elif isinstance(entry, (list, tuple)) and entry:
                    legacy_versions.append(KeyVersion(f"legacy-{index + 1}", tuple(map(str, entry))))
        object.__setattr__(self, "key_versions", tuple(key_versions))
        object.__setattr__(self, "legacy_key_versions", tuple(legacy_versions))
        object.__setattr__(self, "key_version", key_version)
        object.__setattr__(self, "key_evolution", None)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "keys": list(self.keys),
            "preserve_order": self.preserve_order,
            "key_version": self.key_version,
            "key_versions": [version.as_dict() for version in self.key_versions],
            "legacy_key_versions": [version.as_dict() for version in self.legacy_key_versions],
            "legacy_keys": [list(keys) for keys in self.legacy_keys],
        }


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

    def as_dict(self) -> dict[str, Any]:
        return {
            "target_kinds": list(self.target_kinds),
            "target_api_versions": list(self.target_api_versions),
            "namespace_path": self.namespace_path,
            "optional": self.optional,
            "many": self.many,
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


# Key-evolution machinery is implemented in .evolution; re-export the public
# types here so the structural schema model remains a single import source.
from .evolution import (  # noqa: E402
    ItemResolution,
    KeyEvolution,
    evolution_for,
    key_version_map,
    migrate_snapshot,
    resolve_list_item,
)

