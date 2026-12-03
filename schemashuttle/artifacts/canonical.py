"""Canonical resource ordering and serialization."""

from __future__ import annotations

import json
from typing import Any, Mapping

from ..model import canonical_json, deep_copy


IDENTITY_KEYS = ("apiVersion", "kind", "metadata", "spec", "data", "stringData", "status")


def order_object(value: Any) -> Any:
    if isinstance(value, dict):
        ordered: dict[str, Any] = {}
        for key in IDENTITY_KEYS:
            if key in value:
                ordered[key] = order_object(value[key])
        for key in sorted(value):
            if key not in ordered:
                ordered[key] = order_object(value[key])
        return ordered
    if isinstance(value, list):
        return [order_object(item) for item in value]
    return value


def canonical_resources(resources: Mapping[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [order_object(deep_copy(resources[key])) for key in sorted(resources)]


def render_json(resources: Mapping[str, dict[str, Any]], *, indent: int = 2) -> str:
    return json.dumps(canonical_resources(resources), ensure_ascii=False, indent=indent) + "\n"


def resource_digest(resources: Mapping[str, dict[str, Any]]) -> str:
    from hashlib import sha256
    return sha256(canonical_json(canonical_resources(resources))).hexdigest()


def content_digest(resource: Mapping[str, Any]) -> str:
    """Stable digest of a target resource's full canonical content.

    Content pins store this value so a reference stays bound to the exact
    target content that was approved, not merely to its name.
    """
    from hashlib import sha256
    return sha256(canonical_json(deep_copy(dict(resource)))).hexdigest()

