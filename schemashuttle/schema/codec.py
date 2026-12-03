"""Portable schema declaration codec.

Custom kind schemas can be distributed independently of source code. The codec is
strict about unknown keys so a misspelled merge mode cannot silently turn a keyed
list into an atomic replacement.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from ..errors import SchemaError
from .model import FieldRule, KeyVersion, ListRule, ReferenceRule, ResourceSchema, normalize_path


ROOT_KEYS = {"format", "apiVersion", "kind", "allowUnknown", "lists", "fields", "references"}
LIST_RULE_KEYS = {
    "mode", "keys", "preserveOrder",
    "keyVersion", "keyVersions", "legacyKeyVersions", "legacyKeys", "keyEvolution",
}


def _unknown(value: Mapping[str, Any], allowed: set[str], context: str) -> None:
    names = sorted(set(value) - allowed)
    if names:
        raise SchemaError("schema-unknown-key", "schema declaration contains unknown keys", {"context": context, "keys": names})


def _decode_key_version(raw: Any, context: str) -> KeyVersion:
    if isinstance(raw, KeyVersion):
        return raw
    if isinstance(raw, Mapping):
        if "version" not in raw or "keys" not in raw:
            raise SchemaError("schema-key-version", "key version requires version and keys", {"context": context, "value": raw})
        keys = raw["keys"]
        if not isinstance(keys, (list, tuple)) or not keys:
            raise SchemaError("schema-key-version", "key version keys must be a non-empty list", {"context": context})
        return KeyVersion(str(raw["version"]), tuple(map(str, keys)))
    if isinstance(raw, (list, tuple)) and raw:
        # Bare key tuple: the label is assigned by the caller's position.
        return KeyVersion("", tuple(map(str, raw)))
    raise SchemaError("schema-key-version", "key version must be an object with version and keys", {"context": context})


def _decode_key_evolution(
    raw: Mapping[str, Any], path: str
) -> tuple[str, tuple[KeyVersion, ...], tuple[KeyVersion, ...], tuple[tuple[str, ...], ...]]:
    """Parse the declarable key-evolution spellings.

    Accepted forms: ``keyVersion`` labels the active ``keys``; ``keyVersions``
    is the ordered generation history (the entry matching ``keys`` may label the
    active generation); ``legacyKeyVersions`` / ``legacyKeys`` declare only
    older generations; ``keyEvolution`` accepts a dict with ``versions`` or
    ``legacy``/``previous`` lists.
    """
    context = f"lists.{path}"
    key_version = str(raw.get("keyVersion", "") or "")
    key_versions: list[KeyVersion] = []
    legacy_key_versions: list[KeyVersion] = []
    legacy_keys: list[tuple[str, ...]] = []

    for index, entry in enumerate(raw.get("keyVersions", []) or []):
        version = _decode_key_version(entry, f"{context}.keyVersions[{index}]")
        if not version.version:
            version = KeyVersion(f"v{index + 1}", version.keys)
        key_versions.append(version)

    for index, entry in enumerate(raw.get("legacyKeyVersions", []) or []):
        version = _decode_key_version(entry, f"{context}.legacyKeyVersions[{index}]")
        if not version.version:
            version = KeyVersion(f"legacy-{index + 1}", version.keys)
        legacy_key_versions.append(version)

    for index, entry in enumerate(raw.get("legacyKeys", []) or []):
        if not isinstance(entry, (list, tuple)) or not entry:
            raise SchemaError("schema-key-version", "legacyKeys entries must be non-empty key lists", {"context": f"{context}.legacyKeys[{index}]"})
        legacy_keys.append(tuple(map(str, entry)))

    evolution = raw.get("keyEvolution")
    if isinstance(evolution, Mapping):
        _unknown(evolution, {"active", "versions", "legacy", "previous", "keyVersion"}, f"{context}.keyEvolution")
        if evolution.get("keyVersion") is not None and not key_version:
            key_version = str(evolution["keyVersion"])
        for index, entry in enumerate(evolution.get("versions", []) or []):
            version = _decode_key_version(entry, f"{context}.keyEvolution.versions[{index}]")
            if not version.version:
                version = KeyVersion(f"v{index + 1}", version.keys)
            key_versions.append(version)
        legacy_field = evolution.get("legacy", evolution.get("previous", []))
        for index, entry in enumerate(legacy_field or []):
            version = _decode_key_version(entry, f"{context}.keyEvolution.legacy[{index}]")
            if not version.version:
                version = KeyVersion(f"legacy-{index + 1}", version.keys)
            legacy_key_versions.append(version)
    elif evolution is not None:
        raise SchemaError("schema-key-evolution", "keyEvolution must be an object", {"context": context})

    return key_version, tuple(key_versions), tuple(legacy_key_versions), tuple(legacy_keys)


def decode_schema(value: Mapping[str, Any]) -> ResourceSchema:
    _unknown(value, ROOT_KEYS, "root")
    if value.get("format") not in {None, "schemashuttle.schema/v1"}:
        raise SchemaError("schema-format", "unsupported schema declaration format", {"format": value.get("format")})
    api_version = str(value.get("apiVersion", ""))
    kind = str(value.get("kind", ""))
    if not api_version or not kind:
        raise SchemaError("schema-identity", "schema requires apiVersion and kind")
    list_rules: dict[str, ListRule] = {}
    for path, raw in value.get("lists", {}).items():
        if not isinstance(raw, dict):
            raise SchemaError("schema-list-rule", "list rule must be an object", {"path": path})
        _unknown(raw, LIST_RULE_KEYS, f"lists.{path}")
        try:
            key_version, key_versions, legacy_key_versions, legacy_keys = _decode_key_evolution(raw, path)
            list_rules[normalize_path(path)] = ListRule(
                str(raw.get("mode", "atomic")),
                tuple(map(str, raw.get("keys", []))),
                bool(raw.get("preserveOrder", True)),
                key_version=key_version,
                key_versions=key_versions,
                legacy_key_versions=legacy_key_versions,
                legacy_keys=legacy_keys,
            )
        except SchemaError:
            raise
        except ValueError as exc:
            raise SchemaError("schema-list-rule", str(exc), {"path": path}) from exc
    field_rules: dict[str, FieldRule] = {}
    for path, raw in value.get("fields", {}).items():
        if not isinstance(raw, dict):
            raise SchemaError("schema-field-rule", "field rule must be an object", {"path": path})
        _unknown(raw, {"type", "nullable", "sensitive", "immutable"}, f"fields.{path}")
        field_rules[normalize_path(path)] = FieldRule(str(raw.get("type", "any")), bool(raw.get("nullable", False)), bool(raw.get("sensitive", False)), bool(raw.get("immutable", False)))
    reference_rules: dict[str, ReferenceRule] = {}
    for path, raw in value.get("references", {}).items():
        if not isinstance(raw, dict):
            raise SchemaError("schema-reference-rule", "reference rule must be an object", {"path": path})
        _unknown(raw, {"targetKinds", "targetApiVersions", "namespacePath", "optional", "many"}, f"references.{path}")
        kinds = tuple(map(str, raw.get("targetKinds", [])))
        if not kinds:
            raise SchemaError("schema-reference-rule", "reference rule requires targetKinds", {"path": path})
        reference_rules[normalize_path(path)] = ReferenceRule(
            kinds, tuple(map(str, raw.get("targetApiVersions", []))),
            str(raw["namespacePath"]) if raw.get("namespacePath") is not None else None,
            bool(raw.get("optional", False)), bool(raw.get("many", False)),
        )
    return ResourceSchema(api_version, kind, list_rules, field_rules, reference_rules, bool(value.get("allowUnknown", True)))


def load_schema(path: str | Path) -> ResourceSchema:
    source = Path(path)
    try:
        value = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SchemaError("schema-read", "schema declaration could not be read", {"path": str(source)}) from exc
    if not isinstance(value, dict):
        raise SchemaError("schema-root", "schema declaration root must be an object")
    return decode_schema(value)


def encode_schema(schema: ResourceSchema) -> dict[str, Any]:
    lists: dict[str, Any] = {}
    for path, rule in sorted(schema.list_rules.items()):
        encoded_rule: dict[str, Any] = {
            "mode": rule.mode,
            "keys": list(rule.keys),
            "preserveOrder": rule.preserve_order,
        }
        if rule.mode == "keyed":
            from .evolution import evolution_for

            evolution = evolution_for(rule, path)
            if evolution is not None and (evolution.legacy or rule.key_version or rule.key_versions):
                encoded_rule["keyVersion"] = evolution.active.version
                if evolution.legacy:
                    encoded_rule["keyVersions"] = [version.as_dict() for version in evolution.legacy]
        lists[path] = encoded_rule
    return {
        "format": "schemashuttle.schema/v1",
        "apiVersion": schema.api_version,
        "kind": schema.kind,
        "allowUnknown": schema.allow_unknown,
        "lists": lists,
        "fields": {path: {"type": rule.value_type, "nullable": rule.nullable, "sensitive": rule.sensitive, "immutable": rule.immutable} for path, rule in sorted(schema.field_rules.items())},
        "references": {path: {"targetKinds": list(rule.target_kinds), "targetApiVersions": list(rule.target_api_versions), "namespacePath": rule.namespace_path, "optional": rule.optional, "many": rule.many} for path, rule in sorted(schema.reference_rules.items())},
    }

