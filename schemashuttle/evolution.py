"""Convenience re-export of the key-evolution machinery.

The canonical implementation lives in :mod:`schemashuttle.schema.evolution`;
this module exists so callers can import the feature as
``schemashuttle.evolution``.
"""

from .schema.evolution import (
    ItemResolution,
    KeyEvolution,
    KeyVersionEvolution,
    effective_key_versions,
    evolution_for,
    key_version_entries,
    key_version_map,
    migrate_artifact_snapshot,
    migrate_snapshot,
    primary_key_version,
    resolve_key_item,
    resolve_list_item,
)
from .schema.model import KeyVersion, ListKeyVersion, ListRule

__all__ = [
    "KeyVersion",
    "ListKeyVersion",
    "ListRule",
    "KeyEvolution",
    "KeyVersionEvolution",
    "ItemResolution",
    "evolution_for",
    "key_version_map",
    "effective_key_versions",
    "key_version_entries",
    "primary_key_version",
    "migrate_snapshot",
    "migrate_artifact_snapshot",
    "resolve_list_item",
    "resolve_key_item",
]
