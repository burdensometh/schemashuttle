"""Reader for the real v1 layer-set format used by samples."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from ..errors import DecodeError
from ..model import Layer


@dataclass(frozen=True)
class LegacyLayerSet:
    format_version: int
    layers: tuple[Layer, ...]


def read_legacy_layer_set(path: str | Path) -> LegacyLayerSet:
    source = Path(path)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DecodeError("legacy-read", "legacy layer set could not be decoded", {"path": str(source)}) from exc
    if raw.get("format") != "schemashuttle.layers/v1":
        raise DecodeError("legacy-format", "unsupported legacy layer set", {"format": raw.get("format")})
    layers: list[Layer] = []
    for ordinal, item in enumerate(raw.get("layers", [])):
        layer = Layer.create(
            str(item.get("id", f"legacy-{ordinal}")),
            int(item.get("ordinal", ordinal)),
            item.get("resources", []),
            label=str(item.get("label", "")),
            peer_group=str(item.get("peer_group", "")),
        )
        layers.append(layer)
    return LegacyLayerSet(1, tuple(sorted(layers, key=lambda layer: layer.source.ordinal)))
