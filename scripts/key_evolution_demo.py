"""Demonstrate declarable key evolution for container ports.

Story: the ports merge key evolves from ``name`` (v1) to
``(name, containerPort)`` (v2). An old published bundle keeps v1-keyed
provenance; reopening migrates it; old-style and new-style patches then address
the same port; an ambiguous old key is rejected atomically; preview and the
publication bundle record the adopted v2 key version.

Run: python scripts/key_evolution_demo.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from schemashuttle.errors import ComposeError  # noqa: E402
from schemashuttle.model import Layer  # noqa: E402
from schemashuttle.schema import builtin_registry, key_version_map  # noqa: E402
from schemashuttle.service import Workspace  # noqa: E402

WEB = "apps/v1|Deployment|demo|web"
PORTS_PATTERN = "/spec/template/spec/containers/[*/ports"


def deployment(ports: list[dict]) -> dict:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "web", "namespace": "demo"},
        "spec": {"template": {"spec": {"containers": [{"name": "web", "ports": ports}]}}},
    }


def main() -> int:
    registry = builtin_registry()
    report: dict = {"steps": []}

    def record(step: str, **payload) -> None:
        report["steps"].append({"step": step, **payload})

    # 1. The built-in schema declares the evolution.
    key_record = key_version_map(registry)[PORTS_PATTERN]
    record("declaration", adopted=key_record)

    # 2. Reopen an old v1 bundle whose provenance uses the [name] segment.
    old_bundle = {
        "format": "schemashuttle.bundle/v1",
        "revision": 2,
        "resources": [deployment([{"name": "http", "containerPort": 8080, "protocol": "TCP"}])],
        "origins": [
            {
                "resource": WEB,
                "path": "/spec/template/spec/containers/[web]/ports/[http]/protocol",
                "source": "legacy-base",
                "ordinal": 0,
                "value": "TCP",
            }
        ],
        "references": [],
    }
    with tempfile.TemporaryDirectory() as directory:
        old_path = Path(directory) / "legacy-ports-v1.json"
        old_path.write_text(json.dumps(old_bundle), encoding="utf-8")
        workspace = Workspace.from_bundle("legacy-demo", old_path, registry)
        record("reopen-old-bundle", revision=workspace.revision,
               migration_events=workspace.key_migration_events,
               migrated_origin=workspace.explain(
                   WEB, "/spec/template/spec/containers/[web]/ports/[http,8080]/protocol"
               )["winner"])

        # 3. An old-key patch and a new-key patch merge into the same port.
        old_patch = deployment([{"name": "http", "protocol": "UDP"}])
        old_receipt = workspace.apply("old-key-op", [Layer.create("legacy-src", 3, [old_patch])])
        new_patch = deployment([{"name": "http", "containerPort": 8080, "protocol": "TCP"}])
        workspace.apply("new-key-op", [Layer.create("current-src", 4, [new_patch])])
        ports = workspace.snapshot().resource(WEB)["spec"]["template"]["spec"]["containers"][0]["ports"]
        record("mixed-patches-same-item", ports=ports,
               warnings=old_receipt.result["warnings"],
               preview_key_versions=workspace.preview().as_dict()["key_versions"])

        # 4. An old key that maps to two ports rejects the layer, revision intact.
        ambiguous_base = deployment([
            {"name": "http", "containerPort": 8080},
            {"name": "http", "containerPort": 8081},
        ])
        guard = Workspace("ambiguity-demo", registry)
        guard.apply("base", [Layer.create("base", 0, [ambiguous_base])])
        revision_before = guard.revision
        try:
            guard.apply("ambiguous-op", [Layer.create("old-amb", 1, [deployment([{"name": "http", "protocol": "UDP"}])])])
            ambiguity = None
        except ComposeError as exc:
            ambiguity = {"code": exc.code, "details": exc.details}
        record("ambiguous-old-key-rejected", error=ambiguity,
               revision_before=revision_before, revision_after=guard.revision,
               ports=guard.snapshot().resource(WEB)["spec"]["template"]["spec"]["containers"][0]["ports"])

        # 5. Publication records the adopted key version.
        bundle_path = Path(directory) / "published.json"
        _, receipt = workspace.publish("publish-op", bundle_path)
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
        record("publication", receipt_key_versions=receipt.key_versions,
               bundle_key_versions=bundle["key_versions"])

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
