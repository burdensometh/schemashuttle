"""Command entry point used for local demonstrations."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from ..errors import SchemaShuttleError
from ..disclosure import load_policy
from ..input import load_layer
from ..model import Layer
from ..schema import builtin_registry
from .workspace import Workspace


def _demo() -> int:
    base = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "web", "namespace": "demo"},
        "spec": {"replicas": 1, "template": {"spec": {"containers": [{"name": "web", "image": "example/web:1", "env": [{"name": "MODE", "value": "safe"}]}]}}},
    }
    overlay = {
        "apiVersion": "apps/v1", "kind": "Deployment",
        "metadata": {"name": "web", "namespace": "demo"},
        "spec": {"replicas": 3, "template": {"spec": {"containers": [{"name": "web", "env": [{"name": "MODE", "value": "fast"}, {"name": "REGION", "value": "east"}]}]}}},
    }
    workspace = Workspace("demo", builtin_registry())
    workspace.apply("demo-apply", [Layer.create("base", 0, [base]), Layer.create("prod", 1, [overlay])])
    print(workspace.preview().rendered)
    identity = "apps/v1|Deployment|demo|web"
    print(json.dumps(workspace.explain(identity, "/spec/replicas"), ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="schemashuttle")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("demo")
    compose = subparsers.add_parser("compose")
    compose.add_argument("layers", nargs="+")
    compose.add_argument("--publish")
    compose.add_argument("--disclosure-policy", help="declarative provenance disclosure policy JSON document")
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            return _demo()
        workspace = Workspace("cli", builtin_registry())
        layers = [load_layer(path, ordinal) for ordinal, path in enumerate(args.layers)]
        workspace.apply("cli-compose", layers)
        if args.publish:
            policy = load_policy(args.disclosure_policy) if args.disclosure_policy else None
            workspace.publish("cli-publish", args.publish, policy)
        print(workspace.preview().rendered, end="")
        return 0
    except SchemaShuttleError as exc:
        print(json.dumps(exc.as_dict(), ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
