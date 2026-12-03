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
from .model import FieldRule, ListRule, ReferenceRule, ResourceSchema, normalize_path


ROOT_KEYS = {"format", "apiVersion", "kind", "allowUnknown", "lists", "fields", "references"}


def _unknown(value: Mapping[str, Any], allowed: set[str], context: str) -> None:
    names = sorted(set(value) - allowed)
    if names:
        raise SchemaError("schema-unknown-key", "schema declaration contains unknown keys", {"context": context, "keys": names})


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
        _unknown(raw, {"mode", "keys", "preserveOrder"}, f"lists.{path}")
        try:
            list_rules[normalize_path(path)] = ListRule(str(raw.get("mode", "atomic")), tuple(map(str, raw.get("keys", []))), bool(raw.get("preserveOrder", True)))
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
        _unknown(raw, {"targetKinds", "targetApiVersions", "namespacePath", "optional", "many", "pinField"}, f"references.{path}")
        kinds = tuple(map(str, raw.get("targetKinds", [])))
        if not kinds:
            raise SchemaError("schema-reference-rule", "reference rule requires targetKinds", {"path": path})
        reference_rules[normalize_path(path)] = ReferenceRule(
            kinds, tuple(map(str, raw.get("targetApiVersions", []))),
            str(raw["namespacePath"]) if raw.get("namespacePath") is not None else None,
            bool(raw.get("optional", False)), bool(raw.get("many", False)),
            str(raw.get("pinField", "")),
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
    return {
        "format": "schemashuttle.schema/v1",
        "apiVersion": schema.api_version,
        "kind": schema.kind,
        "allowUnknown": schema.allow_unknown,
        "lists": {path: {"mode": rule.mode, "keys": list(rule.keys), "preserveOrder": rule.preserve_order} for path, rule in sorted(schema.list_rules.items())},
        "fields": {path: {"type": rule.value_type, "nullable": rule.nullable, "sensitive": rule.sensitive, "immutable": rule.immutable} for path, rule in sorted(schema.field_rules.items())},
        "references": {path: {"targetKinds": list(rule.target_kinds), "targetApiVersions": list(rule.target_api_versions), "namespacePath": rule.namespace_path, "optional": rule.optional, "many": rule.many, "pinField": rule.pin_field} for path, rule in sorted(schema.reference_rules.items())},
    }

