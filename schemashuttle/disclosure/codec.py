"""File codec for declarative disclosure policy documents.

Mirrors the strict style of the schema codec: unknown keys are rejected so a
misspelled field mode cannot silently degrade into a less protective view.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from ..errors import SchemaShuttleError
from ..model import deep_copy
from .policy import DEFAULT_POLICY_VERSION, MODES, POLICY_FORMAT, DisclosurePolicy, DisclosureRule

ROOT_KEYS = {"format", "version", "name", "rules"}
RULE_KEYS = {"path", "mode", "kind", "apiVersion", "namespace"}


class DisclosureCodecError(SchemaShuttleError):
    pass


def _unknown(value: Mapping[str, Any], allowed: set[str], context: str) -> None:
    names = sorted(set(value) - allowed)
    if names:
        raise DisclosureCodecError("disclosure-unknown-key", "disclosure document contains unknown keys", {"context": context, "keys": names})


def decode_policy(value: Mapping[str, Any]) -> DisclosurePolicy:
    if not isinstance(value, Mapping):
        raise DisclosureCodecError("disclosure-root", "disclosure policy document must be an object")
    _unknown(value, ROOT_KEYS, "root")
    if value.get("format") not in {None, POLICY_FORMAT}:
        raise DisclosureCodecError("disclosure-format", "unsupported disclosure policy format", {"format": value.get("format")})
    raw_rules = value.get("rules", [])
    if not isinstance(raw_rules, list):
        raise DisclosureCodecError("disclosure-rules", "rules must be a list")
    rules: list[DisclosureRule] = []
    for index, raw in enumerate(raw_rules):
        if not isinstance(raw, Mapping):
            raise DisclosureCodecError("disclosure-rule", "each rule must be an object", {"index": index})
        _unknown(raw, RULE_KEYS, f"rules[{index}]")
        if "path" not in raw or "mode" not in raw:
            raise DisclosureCodecError("disclosure-rule", "each rule requires path and mode", {"index": index})
        if str(raw["mode"]) not in MODES:
            raise DisclosureCodecError(
                "disclosure-mode", "unknown disclosure field mode",
                {"index": index, "mode": raw["mode"], "allowed": sorted(MODES)},
            )
        rules.append(DisclosureRule.from_dict(raw))
    return DisclosurePolicy(tuple(rules), str(value.get("version", DEFAULT_POLICY_VERSION)), str(value.get("name", "")))


def load_policy(path: str | Path) -> DisclosurePolicy:
    source = Path(path)
    try:
        value = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DisclosureCodecError("disclosure-read", "disclosure policy could not be read", {"path": str(source)}) from exc
    return decode_policy(value)


def encode_policy(policy: DisclosurePolicy) -> dict[str, Any]:
    return deep_copy(policy.as_dict())
