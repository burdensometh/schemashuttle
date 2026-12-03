"""Declarable key-version evolution for keyed lists.

A keyed list's merge identity can evolve -- for example container ports moving
from ``name`` (generation ``v1``) to ``(name, containerPort)`` (generation
``v2``). Schemas declare every generation through :class:`ListRule`; the engine
resolves patches written against any generation onto the current items, and
reopening an old artifact migrates its provenance segments to the adopted
generation when the mapping is unique.

The module is intentionally framework-free and stdlib-only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from ..errors import ComposeError, SchemaError
from ..model import deep_copy
from ..provenance import OriginJournal
from .model import KeyVersion, ListRule, ResourceSchema, normalize_path


def key_segment(version: KeyVersion, key_values: Sequence[Any]) -> str:
    """Render the journal/explain segment for a key tuple."""
    return "[" + ",".join(str(value) for value in key_values) + "]"


@dataclass(frozen=True)
class KeyEvolution:
    """Normalized key evolution for one declared list path."""

    path: str
    active: KeyVersion
    legacy: tuple[KeyVersion, ...]

    @property
    def generations(self) -> tuple[KeyVersion, ...]:
        """All declared generations, oldest first with the active one last."""
        return (*self.legacy, self.active)

    def version_by_keys(self, keys: Sequence[str]) -> KeyVersion | None:
        wanted = tuple(str(key) for key in keys)
        if wanted == self.active.keys:
            return self.active
        for version in self.legacy:
            if version.keys == wanted:
                return version
        return None

    def classify(self, item: Any) -> KeyVersion:
        """Return the generation a patch/item is written under.

        The active generation wins whenever all of its fields are present;
        otherwise the longest declared legacy generation whose fields are all
        present is used. Raises :class:`ComposeError` for merge-time items.
        """
        if not isinstance(item, Mapping):
            raise ComposeError(
                "keyed-item-type", "keyed list items must be objects",
                {"path": self.path},
            )
        if all(key in item for key in self.active.keys):
            return self.active
        candidates = [version for version in self.legacy if all(key in item for key in version.keys)]
        if candidates:
            return max(candidates, key=lambda version: (len(version.keys), version.version))
        raise ComposeError(
            "missing-list-key",
            "keyed list item lacks its schema merge key",
            {
                "path": self.path,
                "keys": list(self.active.keys),
                "versions": [version.as_dict() for version in self.generations],
            },
        )

    def classify_for_validation(self, item: Any, *, index: int) -> KeyVersion:
        """Like :meth:`classify` but raises the schema validation error shape."""
        if not isinstance(item, dict):
            raise SchemaError("keyed-item-type", "keyed list items must be objects", {"path": self.path, "index": index})
        if all(key in item for key in self.active.keys):
            return self.active
        candidates = [version for version in self.legacy if all(key in item for key in version.keys)]
        if candidates:
            return max(candidates, key=lambda version: (len(version.keys), version.version))
        missing = [key for key in self.active.keys if key not in item]
        raise SchemaError(
            "missing-list-key", "keyed item is missing merge keys",
            {"path": self.path, "index": index, "keys": missing},
        )


def evolution_for(rule: ListRule, path: str = "") -> KeyEvolution | None:
    """Normalize a :class:`ListRule` into a :class:`KeyEvolution`.

    Returns ``None`` for non-keyed rules. A plain keyed rule (no declared
    evolution) yields a single active generation labeled ``current`` so the
    engine keeps its historical behavior exactly.
    """
    if rule.mode != "keyed":
        return None
    normalized_path = normalize_path(path)
    active_keys = tuple(rule.keys)
    declared: list[KeyVersion] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()

    def add(version: KeyVersion) -> None:
        signature = (version.version, version.keys)
        if signature not in seen:
            seen.add(signature)
            declared.append(version)

    active_label = rule.key_version
    active_entry: KeyVersion | None = None
    for version in rule.key_versions:
        if version.keys == active_keys:
            active_entry = version
        else:
            add(version)
    for version in rule.legacy_key_versions:
        add(version)
    for position, keys in enumerate(rule.legacy_keys, start=1):
        add(KeyVersion(f"legacy-{position}", keys))
    if not active_label and active_entry is not None:
        active_label = active_entry.version
    active = KeyVersion(active_label or "current", active_keys)
    legacy = tuple(version for version in declared if version.keys != active_keys)
    return KeyEvolution(normalized_path, active, legacy)


@dataclass(frozen=True)
class ItemResolution:
    found: bool
    index: int
    version: KeyVersion
    #: Segment used for the incoming patch's own item path.
    segment: str
    #: Segment the merge/delete recursion should use (canonical when possible).
    target_segment: str
    #: True when an old-generation key was mapped through evolution resolution.
    legacy_mapped: bool = False
    #: Optional resolution detail (e.g. which legacy version matched).
    detail: Mapping[str, Any] = field(default_factory=dict)


def _candidate_descriptor(item: Any, evolution: KeyEvolution) -> dict[str, Any]:
    if isinstance(item, Mapping) and all(key in item for key in evolution.active.keys):
        return {"key": [item[key] for key in evolution.active.keys], "segment": key_segment(evolution.active, [item[key] for key in evolution.active.keys])}
    if isinstance(item, Mapping):
        for version in evolution.legacy:
            if all(key in item for key in version.keys):
                return {"key_version": version.version, "key": [item[key] for key in version.keys], "segment": key_segment(version, [item[key] for key in version.keys])}
    return {"value": deep_copy(item) if isinstance(item, (dict, list)) else item}


def resolve_list_item(
    evolution: KeyEvolution,
    current: list[Any],
    patch_item: Any,
    *,
    resource: str,
    path: str,
) -> ItemResolution:
    """Resolve one patch list item against the current list.

    The resolution implements the migration contract:

    * active-generation patches match the active composite identity directly;
    * legacy-generation patches project onto current items by the old keys and
      must map to exactly one item, otherwise the caller rejects the layer;
    * an active patch whose composite is absent may still enrich a single
      incomplete legacy item (an old artifact item that never carried the new
      key fields); complete legacy matches never hijack a new composite item.
    """
    version = evolution.classify(patch_item)
    patch_key = tuple(patch_item[key] for key in version.keys)
    patch_segment = key_segment(version, patch_key)

    if version is evolution.active:
        for index, item in enumerate(current):
            if isinstance(item, Mapping) and all(key in item for key in evolution.active.keys):
                if tuple(item[key] for key in evolution.active.keys) == patch_key:
                    segment = key_segment(evolution.active, patch_key)
                    return ItemResolution(True, index, version, segment, segment)
        # No exact active match. Only enrich a lone incomplete legacy item;
        # complete items belong to the differentiated new regime and an absent
        # composite identity is a genuinely new item.
        incomplete: list[int] = []
        for legacy_version in evolution.legacy:
            projected = tuple(patch_item[key] for key in legacy_version.keys)
            matches = [
                index for index, item in enumerate(current)
                if isinstance(item, Mapping)
                and all(key in item for key in legacy_version.keys)
                and tuple(item[key] for key in legacy_version.keys) == projected
                and not all(key in item for key in evolution.active.keys)
            ]
            if len(matches) > 1:
                raise ComposeError(
                    "ambiguous-legacy-key",
                    "legacy merge key maps to multiple incomplete items; reject the layer",
                    {"resource": resource, "path": path, "key_version": legacy_version.version,
                     "keys": list(legacy_version.keys), "key": list(projected),
                     "candidates": [_candidate_descriptor(current[i], evolution) for i in matches]},
                )
            if len(matches) == 1:
                incomplete = matches
                break
        if incomplete:
            index = incomplete[0]
            canonical_segment = key_segment(evolution.active, patch_key)
            return ItemResolution(
                True, index, version, canonical_segment, canonical_segment, True,
                {"via": "active-projection",
                 "legacy_version": evolution.legacy[0].version if evolution.legacy else ""},
            )
        return ItemResolution(False, -1, version, patch_segment, patch_segment)

    # Legacy-written patch: resolve through the old identity.
    candidates: list[int] = []
    for index, item in enumerate(current):
        if isinstance(item, Mapping) and all(key in item for key in version.keys):
            if tuple(item[key] for key in version.keys) == patch_key:
                candidates.append(index)
    if len(candidates) > 1:
        raise ComposeError(
            "ambiguous-legacy-key",
            "legacy merge key is not unique in the current list; extend the patch with the current key version",
            {
                "resource": resource,
                "path": path,
                "key_version": version.version,
                "keys": list(version.keys),
                "key": list(patch_key),
                "candidates": [_candidate_descriptor(current[index], evolution) for index in candidates],
            },
        )
    if len(candidates) == 1:
        index = candidates[0]
        target = current[index]
        if isinstance(target, Mapping) and all(key in target for key in evolution.active.keys):
            active_key = tuple(target[key] for key in evolution.active.keys)
            target_segment = key_segment(evolution.active, active_key)
        else:
            target_segment = patch_segment
        return ItemResolution(True, index, version, patch_segment, target_segment, True,
                              {"key_version": version.version, "key": list(patch_key)})
    return ItemResolution(False, -1, version, patch_segment, patch_segment)

# ---------------------------------------------------------------------------
# Schema-level adoption report
# ---------------------------------------------------------------------------

def key_version_map(registry: Any) -> dict[str, dict[str, Any]]:
    """Return the adopted key-version record for every explicitly versioned list.

    The mapping is keyed by the normalized declared list path pattern and is the
    shape recorded by previews and publication bundles.
    """
    report: dict[str, dict[str, Any]] = {}
    schemas: Iterable[ResourceSchema] = (
        getattr(registry, "_schemas", {}).values() if hasattr(registry, "_schemas") else ()
    )
    for schema in sorted(schemas, key=lambda item: item.identity):
        for pattern, rule in sorted(schema.list_rules.items()):
            evolution = evolution_for(rule, pattern)
            if evolution is None:
                continue
            declared_versions = rule.key_versions + rule.legacy_key_versions
            explicitly_versioned = bool(rule.key_version or declared_versions or rule.legacy_keys)
            if not explicitly_versioned:
                continue
            report[evolution.path] = {
                "apiVersion": schema.api_version,
                "kind": schema.kind,
                "path": evolution.path,
                "version": evolution.active.version,
                "keys": list(evolution.active.keys),
                "versions": [version.as_dict() for version in evolution.generations],
                "legacy_versions": [version.as_dict() for version in evolution.legacy],
                "evolved": bool(evolution.legacy),
            }
    return report


def key_version_entries(registry: Any) -> list[dict[str, Any]]:
    """List view of :func:`key_version_map` for consumers preferring sequences."""
    return [dict(entry, path=path) for path, entry in sorted(key_version_map(registry).items())]


def primary_key_version(key_versions: Mapping[str, Mapping[str, Any]]) -> str:
    """Return the active version label of the sole/first adopted evolution.

    Convenience for callers that reason about the single evolved port array;
    deterministic because report maps are built from sorted declarations.
    """
    if not key_versions:
        return ""
    first_path = sorted(key_versions)[0]
    return str(key_versions[first_path].get("version", ""))


# Compatibility aliases for the concept named differently across call sites.
KeyVersionEvolution = KeyEvolution
effective_key_versions = key_version_map
resolve_key_item = resolve_list_item


# ---------------------------------------------------------------------------
# Artifact migration: rewrite old-key provenance segments to the adopted version
# ---------------------------------------------------------------------------

def _decode_segment(value: str) -> str:
    return value.replace("~1", "/").replace("~0", "~")


def _list_journal_segment(rule: ListRule | None, item: Any, index: int) -> str:
    if rule is not None and rule.mode == "keyed" and isinstance(item, Mapping):
        evolution = evolution_for(rule, "")
        if evolution is not None and all(key in item for key in rule.keys):
            return key_segment(KeyVersion("active", rule.keys), [item[key] for key in rule.keys])
    return f"[{index}]"


def _enumerate_list_sites(
    resource: Mapping[str, Any], schema: ResourceSchema, pattern: str
) -> list[tuple[str, list[Any], KeyEvolution]]:
    """Find concrete keyed lists matching a declared pattern.

    Returns ``(journal_prefix, list_value, evolution)`` triples where the prefix
    uses journal-style item segments (``[name]`` / ``[name,port]`` / ``[0]``).
    """
    segments = [part for part in normalize_path(pattern).strip("/").split("/") if part]
    sites: list[tuple[str, list[Any], KeyEvolution]] = []

    def walk(node: Any, head: list[str], actual: list[str]) -> None:
        if not head:
            if isinstance(node, list):
                rule = schema.list_rule("/" + "/".join(actual[:-1])) if actual else None
                evolution = evolution_for(schema.list_rule("/" + "/".join(actual)), "/" + "/".join(actual))
                if evolution is not None:
                    sites.append(("/" + "/".join(actual), node, evolution))
            return
        segment, *tail = head
        if segment == "*" or segment.startswith("[*") or segment == "[*]":
            parent_path = "/" + "/".join(actual)
            parent_rule = schema.list_rule(parent_path) if actual else None
            if isinstance(node, list):
                for index, item in enumerate(node):
                    walk(item, tail, [*actual, _list_journal_segment(parent_rule, item, index)])
            elif isinstance(node, Mapping):
                for key in sorted(node):
                    walk(node[key], tail, [*actual, key])
            return
        key = _decode_segment(segment)
        if isinstance(node, Mapping) and key in node:
            walk(node[key], tail, [*actual, key.replace("/", "~1")])

    walk(resource, segments, [])
    return sites


def build_segment_rewrites(
    resources: Mapping[str, dict[str, Any]], registry: Any
) -> dict[str, list[tuple[str, str, dict[str, Any]]]]:
    """Build ``resource -> [(list_prefix, old_segment, new_segment), ...]``."""
    rewrites: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
    schemas: Iterable[ResourceSchema] = (
        getattr(registry, "_schemas", {}).values() if hasattr(registry, "_schemas") else ()
    )
    for resource_key, resource in sorted(resources.items()):
        schema = registry.for_resource(resource)
        site_rewrites: list[tuple[str, str, dict[str, Any]]] = []
        for pattern, rule in schema.list_rules.items():
            evolution = evolution_for(rule, pattern)
            if evolution is None or not evolution.legacy:
                continue
            for prefix, list_value, site_evolution in _enumerate_list_sites(resource, schema, pattern):
                # old_segment -> list of (item_index, new_segment)
                old_to_targets: dict[str, list[tuple[int, str]]] = {}
                for index, item in enumerate(list_value):
                    if not isinstance(item, Mapping):
                        continue
                    for legacy_version in site_evolution.legacy:
                        if all(key in item for key in legacy_version.keys):
                            old_segment = key_segment(
                                legacy_version, [item[key] for key in legacy_version.keys]
                            )
                            if all(key in item for key in site_evolution.active.keys):
                                new_segment = key_segment(
                                    site_evolution.active,
                                    [item[key] for key in site_evolution.active.keys],
                                )
                            else:
                                new_segment = old_segment
                            old_to_targets.setdefault(old_segment, []).append((index, new_segment))
                for old_segment, targets in old_to_targets.items():
                    distinct_new = {new_segment for _, new_segment in targets}
                    if len(targets) == 1 and len(distinct_new) == 1:
                        new_segment = targets[0][1]
                        if new_segment != old_segment:
                            site_rewrites.append((prefix, old_segment, new_segment, {
                                "resource": resource_key, "path": prefix,
                                "from_version": site_evolution.legacy[0].version,
                                "to_version": site_evolution.active.version,
                                "item_index": targets[0][0],
                            }))
                    else:
                        # Ambiguous old-key mapping inside the artifact: leave the
                        # old segment untouched and report the unresolved site.
                        site_rewrites.append((prefix, old_segment, old_segment, {
                            "resource": resource_key, "path": prefix,
                            "unresolved": "ambiguous-legacy-key",
                            "candidate_count": len(targets),
                        }))
        if site_rewrites:
            rewrites[resource_key] = site_rewrites
    return rewrites


def migrate_snapshot(snapshot: Any, registry: Any) -> tuple[Any, list[dict[str, Any]]]:
    """Migrate an artifact snapshot to the registry's adopted key versions.

    Resource documents are value-identical (merge keys are ordinary fields); the
    provenance journal's keyed-item segments are rewritten from legacy
    generations to the active generation wherever the mapping is unique. Returns
    ``(new_snapshot, events)``. The snapshot revision pin is re-based to the
    current registry revision.
    """
    from ..model import Snapshot

    events: list[dict[str, Any]] = []
    key_map = key_version_map(registry)
    resources = deep_copy(dict(snapshot.resources))
    journal = OriginJournal.from_dict(snapshot.provenance)

    rewrites = build_segment_rewrites(resources, registry)
    for resource_key, rules in rewrites.items():
        for prefix, old_segment, new_segment, detail in rules:
            if new_segment == old_segment:
                events.append({"code": "key-migration-unresolved", **detail})
                continue
            old_prefix = f"{prefix}/{old_segment}"
            new_prefix = f"{prefix}/{new_segment}"
            # Rename every journal path rooted at the old item segment.
            for record in list(journal.live_records(resource_key)):
                path = record.path
                if path == old_prefix or path.startswith(old_prefix + "/"):
                    new_path = new_prefix + path[len(old_prefix):]
                    if journal.migrate_path(resource_key, path, new_path):
                        events.append({"code": "key-path-migrated", **detail, "old_path": path, "new_path": new_path})
            # Records that are deleted/tombstoned are not yielded by
            # live_records(); migrate them directly through the journal index.
            for stored_path in list(_all_record_paths(journal, resource_key)):
                if stored_path == old_prefix or stored_path.startswith(old_prefix + "/"):
                    new_path = new_prefix + stored_path[len(old_prefix):]
                    if journal.migrate_path(resource_key, stored_path, new_path):
                        if not any(event.get("old_path") == stored_path for event in events):
                            events.append({"code": "key-path-migrated", **detail, "old_path": stored_path, "new_path": new_path})

    migrated = Snapshot(
        snapshot.revision,
        registry.revision,
        resources,
        journal.as_dict(include_deleted=True, include_values=True),
        tuple(deep_copy(list(snapshot.references))),
        dict(key_map),
    )
    return migrated, events


def _all_record_paths(journal: OriginJournal, resource: str) -> list[str]:
    return [record.path for record in journal._records.values() if record.resource == resource]  # noqa: SLF001


# Additional compatibility aliases (defined after the migration entry point).
migrate_artifact_snapshot = migrate_snapshot
