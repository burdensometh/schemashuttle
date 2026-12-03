"""Manifest and layer loading.

Loading has two stages. The lexical parser (JSON or the bounded YAML subset)
produces plain values plus, for YAML, a per-scalar source map. The schema-aware
decoder in :mod:`schemashuttle.input.decoder` then walks every document against
the schema registry. All documents of a source are decoded before any layer is
constructed, so a failure in one document prevents the whole layer from existing.
"""

from __future__ import annotations

from pathlib import Path
import json
from typing import Any

from ..errors import DecodeError
from ..model import Layer
from ..schema import SchemaRegistry, builtin_registry
from . import yaml_subset
from .decoder import MarkedDocument, decode_documents


class ManifestLoader:
    def __init__(self, registry: SchemaRegistry | None = None) -> None:
        self.registry = registry or builtin_registry()

    def decode(
        self,
        text: str,
        *,
        format_hint: str = "",
        source_id: str = "",
    ) -> list[dict[str, Any]]:
        stripped = text.lstrip("\ufeff \t\r\n")
        hint = format_hint.lower().lstrip(".")
        try_json = hint == "json" or (not hint and stripped.startswith(("{", "[")))
        if try_json:
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise DecodeError(
                    "json-decode", "invalid JSON manifest",
                    {"source": source_id, "line": exc.lineno, "column": exc.colno},
                ) from exc
            values = value if isinstance(value, list) else [value]
            # JSON has no per-scalar marks; the same schema stage still applies.
            marked = [MarkedDocument(item, index, {}) for index, item in enumerate(values)]
        else:
            parsed = yaml_subset.loads_marked(text)
            marked = [MarkedDocument(item, index, marks) for index, (item, marks) in enumerate(parsed)]

        # Empty documents carry no resource and never participate in a layer.
        marked = [document for document in marked if document.value is not None]
        for document in marked:
            if not isinstance(document.value, dict):
                raise DecodeError(
                    "document-type", "each manifest document must be an object",
                    {"source": source_id, "document": document.index},
                )
        return decode_documents(marked, self.registry, source_id=source_id)

    def from_path(self, path: str | Path) -> list[dict[str, Any]]:
        source = Path(path)
        try:
            text = source.read_text(encoding="utf-8")
        except OSError as exc:
            raise DecodeError("read-failed", "manifest file could not be read", {"path": str(source), "error": str(exc)}) from exc
        return self.decode(text, format_hint=source.suffix, source_id=source.as_posix())


def load_layer(
    path: str | Path,
    ordinal: int,
    *,
    source_id: str | None = None,
    peer_group: str = "",
    registry: SchemaRegistry | None = None,
) -> Layer:
    source = Path(path)
    documents = ManifestLoader(registry).from_path(source)
    return Layer.create(source_id or source.as_posix(), ordinal, documents, label=source.name, peer_group=peer_group)
