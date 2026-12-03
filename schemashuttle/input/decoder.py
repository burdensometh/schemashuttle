"""Schema-aware decoding stage.

The lexical YAML/JSON parsers only determine structural types: they cannot know
whether a plain scalar is acceptable at a field, whether an explicit null is
allowed, or whether a keyed-list merge key has the right type. This stage walks
the decoded documents against the schema registry *before* any layer is created,
so that:

* quoted scalars are never coerced into numbers or booleans — they stay strings;
* explicit nulls are accepted only at nullable fields;
* integer overflow and non-finite numbers fail at the originating document/path;
* keyed-list merge key problems (missing, duplicated, wrong-typed) are reported
  with the source document, JSON-pointer-like path and, for YAML, line/column.

Every document of a multi-document source is decoded together; a failure in any
of them aborts the whole stage, so no partial layer can ever be created. JSON and
YAML inputs expressing the same values traverse the same checks and therefore
produce identical composites and provenance summaries.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Mapping, Sequence

from ..errors import DecodeError
from ..schema import ResourceSchema, SchemaRegistry
from .yaml_subset import ScalarMark

# Integers outside the signed 64-bit range cannot round-trip through the typed
# systems the deployment schemas target, so they are rejected at decode time.
INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1


@dataclass(frozen=True)
class MarkedDocument:
    value: dict[str, Any]
    index: int
    marks: Mapping[tuple[Any, ...], ScalarMark]

    def mark(self, segments: Sequence[Any]) -> ScalarMark | None:
        return self.marks.get(tuple(segments))


def _schema_path(segments: Sequence[Any]) -> str:
    if not segments:
        return ""
    return "/" + "/".join("null" if part is None else str(part) for part in segments)


def _key_segment(key_value: Sequence[Any]) -> str:
    rendered = ",".join("null" if piece is None else str(piece) for piece in key_value)
    return f"[{rendered}]"


def decode_documents(
    documents: Sequence[MarkedDocument],
    registry: SchemaRegistry,
    *,
    source_id: str = "",
) -> list[dict[str, Any]]:
    """Decode every marked document or raise on the first schema violation.

    All documents are walked before any result is returned, keeping multi-document
    sources atomic: a single failure means the caller never receives partial data.
    """
    decoder = _SchemaDecoder(registry, source_id)
    decoded: list[dict[str, Any]] = []
    for document in documents:
        decoded.append(decoder.decode_document(document))
    return decoded


class _SchemaDecoder:
    def __init__(self, registry: SchemaRegistry, source_id: str) -> None:
        self.registry = registry
        self.source_id = source_id

    def decode_document(self, document: MarkedDocument) -> dict[str, Any]:
        if not isinstance(document.value, dict):
            raise self._fail(document, [], "document-type", "each manifest document must be an object")
        schema = self.registry.for_resource(document.value)
        self._walk(document, [], "", document.value, schema)
        return document.value

    def _fail(
        self,
        document: MarkedDocument,
        segments: Sequence[Any],
        code: str,
        message: str,
        *,
        path: str | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> DecodeError:
        details: dict[str, Any] = {
            "source": self.source_id,
            "document": document.index,
            # Prefer the schema-style path (keyed items render as [merge-key]).
            "path": path if path is not None else _schema_path(segments),
        }
        mark = document.mark(segments)
        if mark is not None:
            details["line"] = mark.line
            details["column"] = mark.column
            details["style"] = mark.style
            details["quoted"] = mark.quoted
        if extra:
            details.update(extra)
        return DecodeError(code, message, details)

    def _walk(
        self,
        document: MarkedDocument,
        segments: list[Any],
        path: str,
        value: Any,
        schema: ResourceSchema,
    ) -> None:
        rule = schema.field_rule(path)
        mark = document.mark(segments)

        if value is None:
            # Explicit null (the ``null``/``~`` keyword, an empty value, or JSON
            # null) only survives at fields the schema marks nullable.
            if path and not rule.nullable:
                raise self._fail(document, segments, "null-not-allowed", "explicit null is only allowed at nullable fields", path=path)
            return

        if isinstance(value, bool):
            if rule.value_type not in {"any", "boolean"}:
                raise self._wrong_type(document, segments, path, rule.value_type, "boolean")
        elif isinstance(value, int):
            if rule.value_type not in {"any", "integer", "number"}:
                raise self._wrong_type(document, segments, path, rule.value_type, "integer")
            if not INT64_MIN <= value <= INT64_MAX:
                raise self._fail(
                    document, segments, "numeric-overflow",
                    f"integer {value} overflows the signed 64-bit range",
                    path=path, extra={"minimum": INT64_MIN, "maximum": INT64_MAX},
                )
        elif isinstance(value, float):
            if rule.value_type not in {"any", "number"}:
                raise self._wrong_type(document, segments, path, rule.value_type, "number")
            if not math.isfinite(value):
                raise self._fail(
                    document, segments, "numeric-overflow", "numeric value must be finite",
                    path=path, extra={"value": str(value)},
                )
        elif isinstance(value, str):
            if rule.value_type not in {"any", "string"}:
                # A quoted string is deliberately quoted input; it is never
                # implicitly converted, so the mismatch is reported in place.
                raise self._wrong_type(
                    document, segments, path, rule.value_type, "string",
                    extra={"quoted": bool(mark and mark.quoted)},
                )
        elif isinstance(value, dict):
            # A deletion marker is a control object, not a typed value, so it
            # short-circuits before the field's declared type is enforced.
            if value.get("$delete") is True:
                return
            if rule.value_type not in {"any", "object"}:
                raise self._wrong_type(document, segments, path, rule.value_type, "object")
            for key, child in value.items():
                if key == "$delete":
                    continue
                child_segments = segments + [key]
                self._walk(document, child_segments, f"{path}/{key}", child, schema)
        elif isinstance(value, list):
            if rule.value_type not in {"any", "array"}:
                raise self._wrong_type(document, segments, path, rule.value_type, "array")
            self._walk_list(document, segments, path, value, schema)
        else:  # pragma: no cover - JSON/YAML cannot produce other leaf types
            raise self._fail(
                document, segments, "wrong-type", "unsupported scalar type",
                path=path, extra={"actual": type(value).__name__},
            )

    def _walk_list(
        self,
        document: MarkedDocument,
        segments: list[Any],
        path: str,
        value: list[Any],
        schema: ResourceSchema,
    ) -> None:
        list_rule = schema.list_rule(path)
        if list_rule.mode != "keyed":
            for index, child in enumerate(value):
                child_segments = segments + [index]
                self._walk(document, child_segments, f"{path}/[{index}]", child, schema)
            return

        seen: set[tuple[Any, ...]] = set()
        for index, child in enumerate(value):
            if not isinstance(child, dict):
                raise self._fail(
                    document, segments + [index], "keyed-item-type",
                    "keyed list items must be objects",
                    path=f"{path}/[{index}]", extra={"index": index},
                )
            missing = [key for key in list_rule.keys if key not in child]
            if missing:
                raise self._fail(
                    document, segments + [index], "missing-list-key",
                    "keyed list item is missing its merge keys",
                    path=f"{path}/[{index}]", extra={"index": index, "keys": missing},
                )
            key_value = tuple(child[key] for key in list_rule.keys)
            item_segment = _key_segment(key_value)
            # Merge keys carry the item's identity; null or wrong-typed key
            # fields would make keyed merging ambiguous and fail here.
            for key_name, key_piece in zip(list_rule.keys, key_value):
                key_segments = segments + [index, key_name]
                key_path = f"{path}/{item_segment}/{key_name}"
                if key_piece is None:
                    raise self._fail(
                        document, key_segments, "null-not-allowed",
                        "keyed list merge key cannot be null",
                        path=key_path, extra={"merge_key": key_name},
                    )
                if isinstance(key_piece, bool) or not isinstance(key_piece, (str, int)):
                    raise self._fail(
                        document, key_segments, "wrong-type",
                        "keyed list merge key must be a string or integer",
                        path=key_path, extra={"merge_key": key_name, "actual": type(key_piece).__name__},
                    )
            if key_value in seen:
                raise self._fail(
                    document, segments + [index], "duplicate-list-key",
                    "keyed list contains a duplicate merge key",
                    path=f"{path}/{item_segment}",
                    extra={"key": list(key_value)},
                )
            seen.add(key_value)
            self._walk(document, segments + [index], f"{path}/{item_segment}", child, schema)

    def _wrong_type(
        self,
        document: MarkedDocument,
        segments: Sequence[Any],
        path: str,
        expected: str,
        actual: str,
        *,
        extra: Mapping[str, Any] | None = None,
    ) -> DecodeError:
        merged = {"expected": expected, "actual": actual}
        if extra:
            merged.update(extra)
        return self._fail(document, segments, "wrong-type", "field value has the wrong type", path=path, extra=merged)
