"""Deterministic directory discovery for layer stacks."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Iterable

from ..errors import DecodeError
from ..model import Layer
from ..schema import SchemaRegistry, builtin_registry
from .loader import load_layer


_LAYER_NAME = re.compile(r"^(?P<ordinal>[0-9]{3})-(?P<label>[a-z0-9][a-z0-9_-]*)\.(?P<suffix>json|ya?ml)$", re.IGNORECASE)


@dataclass(frozen=True)
class CatalogEntry:
    path: Path
    ordinal: int
    label: str


class LayerCatalog:
    def __init__(self, entries: Iterable[CatalogEntry], registry: SchemaRegistry | None = None) -> None:
        values = sorted(entries, key=lambda item: (item.ordinal, item.path.name))
        ordinals: set[int] = set()
        for item in values:
            if item.ordinal in ordinals:
                raise DecodeError("catalog-ordinal", "two layer files have the same ordinal", {"ordinal": item.ordinal})
            ordinals.add(item.ordinal)
        self.entries = tuple(values)
        self.registry = registry or builtin_registry()

    @classmethod
    def discover(
        cls,
        directory: str | Path,
        registry: SchemaRegistry | None = None,
    ) -> "LayerCatalog":
        root = Path(directory)
        if not root.is_dir():
            raise DecodeError("catalog-directory", "layer catalog path is not a directory", {"path": str(root)})
        entries: list[CatalogEntry] = []
        ignored: list[str] = []
        for path in root.iterdir():
            if not path.is_file():
                continue
            match = _LAYER_NAME.match(path.name)
            if match:
                entries.append(CatalogEntry(path, int(match.group("ordinal")), match.group("label")))
            elif path.suffix.lower() in {".json", ".yaml", ".yml"}:
                ignored.append(path.name)
        if ignored:
            raise DecodeError("catalog-name", "manifest names must begin with a three-digit ordinal", {"files": sorted(ignored)})
        return cls(entries, registry)

    def load(self) -> tuple[Layer, ...]:
        return tuple(
            load_layer(entry.path, entry.ordinal, source_id=entry.path.name, registry=self.registry)
            for entry in self.entries
        )

