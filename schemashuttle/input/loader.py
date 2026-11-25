"""Manifest and layer loading."""

from __future__ import annotations

from pathlib import Path
import json
from typing import Any

from ..errors import DecodeError
from ..model import Layer
from . import yaml_subset


class ManifestLoader:
    def decode(self, text: str, *, format_hint: str = "") -> list[dict[str, Any]]:
        stripped = text.lstrip("\ufeff \t\r\n")
        hint = format_hint.lower().lstrip(".")
        try_json = hint == "json" or (not hint and stripped.startswith(("{", "[")))
        if try_json:
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise DecodeError("json-decode", "invalid JSON manifest", {"line": exc.lineno, "column": exc.colno}) from exc
            values = value if isinstance(value, list) else [value]
        else:
            values = yaml_subset.loads(text)
        documents: list[dict[str, Any]] = []
        for index, value in enumerate(values):
            if value is None:
                continue
            if not isinstance(value, dict):
                raise DecodeError("document-type", "each manifest document must be an object", {"document": index})
            documents.append(value)
        return documents

    def from_path(self, path: str | Path) -> list[dict[str, Any]]:
        source = Path(path)
        try:
            text = source.read_text(encoding="utf-8")
        except OSError as exc:
            raise DecodeError("read-failed", "manifest file could not be read", {"path": str(source), "error": str(exc)}) from exc
        return self.decode(text, format_hint=source.suffix)


def load_layer(path: str | Path, ordinal: int, *, source_id: str | None = None, peer_group: str = "") -> Layer:
    source = Path(path)
    documents = ManifestLoader().from_path(source)
    return Layer.create(source_id or source.as_posix(), ordinal, documents, label=source.name, peer_group=peer_group)

