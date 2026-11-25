"""Repeatable keyed-list workload with an independent slow reference."""

from __future__ import annotations

import argparse
from copy import deepcopy
import json
from pathlib import Path
from random import Random
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from schemashuttle.compose import ComposeEngine
from schemashuttle.model import Layer
from schemashuttle.schema import FieldRule, ListRule, ResourceSchema, SchemaRegistry


def schema() -> SchemaRegistry:
    return SchemaRegistry.create([
        ResourceSchema(
            "example.io/v1", "Catalog",
            list_rules={"/spec/items": ListRule("keyed", ("group", "name"))},
            field_rules={"/spec/items/[*/value": FieldRule("integer")},
        )
    ])


def base_resource(items: int) -> dict:
    return {
        "apiVersion": "example.io/v1", "kind": "Catalog", "metadata": {"name": "catalog"},
        "spec": {"items": [{"group": f"g{index % 17}", "name": f"item-{index}", "value": index} for index in range(items)]},
    }


def patches(items: int, layers: int, seed: int) -> list[dict]:
    random = Random(seed)
    output = []
    width = max(1, items // max(layers, 1))
    for layer in range(layers):
        selected = random.sample(range(items), min(width, items))
        output.append({
            "apiVersion": "example.io/v1", "kind": "Catalog", "metadata": {"name": "catalog"},
            "spec": {"items": [{"group": f"g{index % 17}", "name": f"item-{index}", "value": index + (layer + 1) * 100000} for index in selected]},
        })
    return output


def slow_reference(base: dict, overlays: list[dict]) -> dict:
    result = deepcopy(base)
    items = result["spec"]["items"]
    for overlay in overlays:
        for patch in overlay["spec"]["items"]:
            key = (patch["group"], patch["name"])
            found = None
            for index, item in enumerate(items):
                if (item["group"], item["name"]) == key:
                    found = index
                    break
            if found is None:
                items.append(deepcopy(patch))
            else:
                items[found].update(deepcopy(patch))
    return result


def run(items: int, layers: int, seed: int) -> dict:
    base = base_resource(items)
    overlays = patches(items, layers, seed)
    start = perf_counter()
    expected = slow_reference(base, overlays)
    reference_seconds = perf_counter() - start
    inputs = [Layer.create("base", 0, [base])] + [Layer.create(f"patch-{index}", index + 1, [patch]) for index, patch in enumerate(overlays)]
    start = perf_counter()
    result = ComposeEngine(schema()).compose(inputs).snapshot.resource("example.io/v1|Catalog|default|catalog")
    engine_seconds = perf_counter() - start
    if result != expected:
        raise AssertionError("engine output differs from independent slow reference")
    return {"items": items, "layers": layers, "seed": seed, "correct": True, "reference_seconds": reference_seconds, "engine_seconds": engine_seconds}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--items", type=int, default=2000)
    parser.add_argument("--layers", type=int, default=8)
    parser.add_argument("--seed", type=int, default=6401)
    args = parser.parse_args()
    print(json.dumps(run(args.items, args.layers, args.seed), sort_keys=True))


if __name__ == "__main__":
    main()
