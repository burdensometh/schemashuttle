"""Tests for declarable merge-key evolution (name -> name+containerPort).

The scenario under test: the container ``ports`` array changes its merge
identity from the legacy ``v1`` key ``(name,)`` to the current ``v2`` key
``(name, containerPort)`` while old manifests and published provenance keep
using the old key. The contract is:

* schemas declare the evolution;
* old artifacts reopen and migrate their provenance segments unambiguously;
* during the migration window old-key and new-key patches address the same
  item;
* an old key that maps to several current items rejects the whole layer and
  leaves the previous revision untouched;
* previews and publication records carry the actually adopted key version.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from schemashuttle.artifacts import BundleReader
from schemashuttle.errors import ComposeError, SchemaError
from schemashuttle.model import Layer, canonical_json
from schemashuttle.schema import (
    KeyVersion,
    ListRule,
    ResourceSchema,
    SchemaRegistry,
    builtin_registry,
    decode_schema,
    encode_schema,
    evolution_for,
    key_version_map,
)
from schemashuttle.service import SchemaShuttleService, Workspace

from tests.fixtures import config_map, deployment

REGISTRY = builtin_registry()
WEB = "apps/v1|Deployment|demo|web"
PORTS_PATH = "/spec/template/spec/containers/[*/ports"
CONTAINER_PATH = "/spec/template/spec/containers/[web]"
OLD_PORT_PATH = f"{CONTAINER_PATH}/ports/[http]/protocol"
NEW_PORT_PATH = f"{CONTAINER_PATH}/ports/[http,8080]/protocol"


def port_deployment(ports: list[dict], *, name: str = "web", namespace: str = "demo") -> dict:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {"template": {"spec": {"containers": [{"name": "web", "ports": ports}]}}},
    }


def old_key_port_patch(*, protocol: str = "UDP", delete: bool = False) -> dict:
    port = {"name": "http"}
    if delete:
        port["$delete"] = True
    else:
        port["protocol"] = protocol
    return port_deployment([port])


def new_key_port_patch(*, container_port: int = 8080, protocol: str = "TCP") -> dict:
    return port_deployment([{"name": "http", "containerPort": container_port, "protocol": protocol}])


def ports_of(workspace: Workspace) -> list[dict]:
    resource = workspace.snapshot().resource(WEB)
    return resource["spec"]["template"]["spec"]["containers"][0]["ports"]


class KeyEvolutionDeclarationTests(unittest.TestCase):
    def test_builtin_registry_declares_v1_to_v2_evolution(self):
        schema = REGISTRY.get("apps/v1", "Deployment")
        rule = schema.list_rule(PORTS_PATH)
        self.assertEqual(rule.mode, "keyed")
        self.assertEqual(rule.keys, ("name", "containerPort"))
        self.assertEqual(rule.key_version, "v2")
        evolution = evolution_for(rule, PORTS_PATH)
        self.assertEqual(evolution.active.version, "v2")
        self.assertEqual(evolution.active.keys, ("name", "containerPort"))
        self.assertEqual(len(evolution.legacy), 1)
        self.assertEqual(evolution.legacy[0].version, "v1")
        self.assertEqual(evolution.legacy[0].keys, ("name",))
        report = key_version_map(REGISTRY)
        entry = report[PORTS_PATH]
        self.assertEqual(entry["version"], "v2")
        self.assertEqual(entry["keys"], ["name", "containerPort"])
        self.assertEqual([version["version"] for version in entry["versions"]], ["v1", "v2"])
        self.assertTrue(entry["evolved"])

    def test_codec_round_trips_evolution_declaration(self):
        encoded = encode_schema(REGISTRY.get("apps/v1", "Deployment"))
        rule_decl = encoded["lists"][PORTS_PATH]
        self.assertEqual(rule_decl["keyVersion"], "v2")
        self.assertEqual(rule_decl["keyVersions"], [{"version": "v1", "keys": ["name"]}])
        decoded = decode_schema(encoded)
        rule = decoded.list_rule(PORTS_PATH)
        evolution = evolution_for(rule, PORTS_PATH)
        self.assertEqual(evolution.active.version, "v2")
        self.assertEqual(evolution.legacy[0].keys, ("name",))

    def test_codec_accepts_full_history_and_alias_spellings(self):
        declaration = {
            "format": "schemashuttle.schema/v1",
            "apiVersion": "example.io/v1",
            "kind": "Catalog",
            "lists": {
                "/spec/items": {
                    "mode": "keyed",
                    "keys": ["id", "sub"],
                    "keyVersions": [
                        {"version": "v1", "keys": ["id"]},
                        {"version": "v2", "keys": ["id", "sub"]},
                    ],
                },
                "/spec/other": {
                    "mode": "keyed",
                    "keys": ["name"],
                    "keyEvolution": {"keyVersion": "v1", "legacy": [{"version": "v0", "keys": ["label"]}]},
                },
            },
        }
        schema = decode_schema(declaration)
        first = evolution_for(schema.list_rule("/spec/items"), "/spec/items")
        self.assertEqual(first.active.version, "v2")
        self.assertEqual(first.legacy[0].version, "v1")
        second = evolution_for(schema.list_rule("/spec/other"), "/spec/other")
        self.assertEqual(second.active.version, "v1")
        self.assertEqual(second.legacy[0].version, "v0")
        # Strict unknown-key rejection still protects declarations.
        with self.assertRaises(SchemaError) as caught:
            decode_schema({**declaration, "lists": {PORTS_PATH: {"mode": "keyed", "keys": ["name"], "keyVerions": "v2"}}})
        self.assertEqual(caught.exception.code, "schema-unknown-key")

    def test_python_rule_accepts_evolution_aliases(self):
        rule = ListRule(
            "keyed", ("id", "sub"),
            key_evolution={"keyVersion": "v2", "versions": [
                {"version": "v1", "keys": ["id"]},
                {"version": "v2", "keys": ["id", "sub"]},
            ]},
        )
        evolution = evolution_for(rule, "/spec/items")
        self.assertEqual(evolution.active.version, "v2")
        self.assertEqual(evolution.legacy[0].keys, ("id",))
        legacy_only = ListRule("keyed", ("name", "containerPort"), key_versions=[KeyVersion("v1", ("name",))])
        evolution = evolution_for(legacy_only, PORTS_PATH)
        self.assertEqual(evolution.active.version, "current")
        self.assertEqual(evolution.legacy[0].version, "v1")


class MigrationMergeTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()

    def workspace_with_http_port(self, ports=None) -> Workspace:
        workspace = Workspace("evolution", self.registry)
        base = port_deployment(ports if ports is not None else [{"name": "http", "containerPort": 8080, "protocol": "TCP"}])
        workspace.apply("base-op", [Layer.create("base", 0, [base])])
        return workspace

    def test_old_and_new_patches_address_the_same_port(self):
        workspace = self.workspace_with_http_port()
        old_receipt = workspace.apply("old-key-op", [Layer.create("legacy-source", 1, [old_key_port_patch(protocol="UDP")])])
        self.assertEqual(old_receipt.revision, 2)
        self.assertIn("legacy-key-resolved", [warning["code"] for warning in old_receipt.result["warnings"]])
        workspace.apply("new-key-op", [Layer.create("current-source", 2, [
            new_key_port_patch(protocol="TCP", container_port=8080),
        ])])
        ports = ports_of(workspace)
        self.assertEqual(len(ports), 1)
        self.assertEqual(ports[0], {"name": "http", "containerPort": 8080, "protocol": "TCP"})

    def test_legacy_merge_records_canonical_origin_path(self):
        workspace = self.workspace_with_http_port()
        workspace.apply("old-key-op", [Layer.create("legacy-source", 1, [old_key_port_patch()])])
        record = workspace.explain(WEB, NEW_PORT_PATH)
        self.assertIsNotNone(record)
        self.assertEqual(record["winner"]["source"]["source_id"], "legacy-source")
        self.assertEqual(record["winner"]["value"], "UDP")
        self.assertEqual([item["source"]["source_id"] for item in record["history"]], ["base"])
        # The old segment is not a live explain path after canonicalization.
        self.assertIsNone(workspace.explain(WEB, OLD_PORT_PATH))

    def test_new_composite_key_still_distinguishes_same_name_ports(self):
        workspace = Workspace("composite", self.registry)
        workspace.apply("base-op", [Layer.create("base", 0, [deployment()])])
        patch = port_deployment([
            {"name": "http", "containerPort": 8081},
            {"name": "http", "containerPort": 8080, "protocol": "UDP"},
        ])
        workspace.apply("composite-op", [Layer.create("patch", 1, [patch])])
        ports = ports_of(workspace)
        self.assertEqual([(port["name"], port["containerPort"]) for port in ports], [("http", 8080), ("http", 8081)])
        self.assertEqual(ports[0]["protocol"], "UDP")

    def test_legacy_manifest_without_new_key_field_is_accepted_and_enriched(self):
        legacy_base = port_deployment([{"name": "http", "protocol": "TCP"}])
        workspace = Workspace("incomplete", self.registry)
        workspace.apply("legacy-base", [Layer.create("legacy-base", 0, [legacy_base])])
        self.assertEqual(ports_of(workspace)[0], {"name": "http", "protocol": "TCP"})
        # A current-key patch projects onto the lone incomplete legacy item and
        # fills in the new key field instead of creating a duplicate.
        receipt = workspace.apply("enrich", [Layer.create("current", 1, [new_key_port_patch(protocol="TCP")])])
        self.assertTrue(any(warning["code"] == "legacy-key-resolved" for warning in receipt.result["warnings"]))
        ports = ports_of(workspace)
        self.assertEqual(len(ports), 1)
        self.assertEqual(ports[0]["containerPort"], 8080)
        self.assertEqual(ports[0]["protocol"], "TCP")
        # An old-key patch afterwards still targets the same now-canonical item.
        workspace.apply("old-after", [Layer.create("old", 2, [old_key_port_patch(protocol="UDP")])])
        self.assertEqual(ports_of(workspace), [{"name": "http", "containerPort": 8080, "protocol": "UDP"}])

    def test_ambiguous_legacy_key_rejects_layer_and_keeps_revision(self):
        workspace = self.workspace_with_http_port([
            {"name": "http", "containerPort": 8080, "protocol": "TCP"},
            {"name": "http", "containerPort": 8081, "protocol": "TCP"},
        ])
        self.assertEqual(workspace.revision, 1)
        before = workspace.snapshot().resources[WEB]
        with self.assertRaises(ComposeError) as caught:
            workspace.apply("ambiguous-op", [Layer.create("legacy-ambiguous", 1, [old_key_port_patch()])])
        error = caught.exception
        self.assertEqual(error.code, "ambiguous-legacy-key")
        self.assertEqual(error.details["keys"], ["name"])
        self.assertEqual(error.details["key"], ["http"])
        self.assertEqual(len(error.details["candidates"]), 2)
        # The original revision and committed resource are untouched.
        self.assertEqual(workspace.revision, 1)
        self.assertEqual(workspace.snapshot().resources[WEB], before)
        # The failed operation id was not recorded; a corrected current-key
        # patch with the same operation id is accepted.
        workspace.apply("ambiguous-op", [Layer.create("fixed", 1, [new_key_port_patch(container_port=8080, protocol="UDP")])])
        self.assertEqual(workspace.revision, 2)
        ports = ports_of(workspace)
        self.assertEqual([port["containerPort"] for port in ports], [8080, 8081])
        self.assertEqual(ports[0]["protocol"], "UDP")

    def test_ambiguous_legacy_delete_is_rejected_too(self):
        workspace = self.workspace_with_http_port([
            {"name": "http", "containerPort": 8080},
            {"name": "http", "containerPort": 8081},
        ])
        with self.assertRaises(ComposeError) as caught:
            workspace.apply("delete-op", [Layer.create("old-delete", 1, [old_key_port_patch(delete=True)])])
        self.assertEqual(caught.exception.code, "ambiguous-legacy-key")
        self.assertEqual(len(ports_of(workspace)), 2)
        self.assertEqual(workspace.revision, 1)

    def test_multi_layer_apply_is_atomic_when_one_layer_is_ambiguous(self):
        workspace = self.workspace_with_http_port([
            {"name": "http", "containerPort": 8080},
            {"name": "http", "containerPort": 8081},
        ])
        good_scale = {"apiVersion": "apps/v1", "kind": "Deployment",
                      "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 9}}
        with self.assertRaises(ComposeError):
            workspace.apply("stack-op", [
                Layer.create("scale-layer", 1, [good_scale]),
                Layer.create("bad-port-layer", 2, [old_key_port_patch()]),
            ])
        self.assertEqual(workspace.revision, 1)
        resource = workspace.snapshot().resource(WEB)
        self.assertNotEqual(resource["spec"].get("replicas"), 9)
        self.assertEqual(len(resource["spec"]["template"]["spec"]["containers"][0]["ports"]), 2)


class PreviewAndPublicationTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()

    def test_preview_records_adopted_key_version(self):
        workspace = Workspace("preview", self.registry)
        workspace.apply("base-op", [Layer.create("base", 0, [deployment(), config_map()])])
        preview = workspace.preview()
        self.assertIn(PORTS_PATH, preview.key_versions)
        record = preview.key_versions[PORTS_PATH]
        self.assertEqual(record["version"], "v2")
        self.assertEqual(record["keys"], ["name", "containerPort"])
        as_dict = preview.as_dict()
        self.assertEqual(as_dict["key_versions"][PORTS_PATH]["version"], "v2")
        self.assertEqual(as_dict["key_evolution"][PORTS_PATH]["version"], "v2")
        paths = [entry["path"] for entry in as_dict["key_version_entries"]]
        self.assertIn(PORTS_PATH, paths)

    def test_publish_bundle_and_receipt_record_key_version_and_reopen(self):
        workspace = Workspace("publish", self.registry)
        workspace.apply("base-op", [Layer.create("base", 0, [deployment(), config_map()])])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            operation, receipt = workspace.publish("publish-op", path)
            self.assertEqual(operation.action, "publish")
            self.assertEqual(receipt.key_versions[PORTS_PATH]["version"], "v2")
            self.assertEqual(receipt.as_dict()["key_evolution"][PORTS_PATH]["keys"], ["name", "containerPort"])
            bundle = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(bundle["key_versions"][PORTS_PATH]["version"], "v2")
            self.assertEqual(bundle["key_evolution"][PORTS_PATH]["version"], "v2")
            # The bundle digest still verifies with the extended body.
            snapshot = BundleReader().read(path)
            self.assertEqual(snapshot.key_versions[PORTS_PATH]["version"], "v2")
            reopened = Workspace.from_bundle("reopened", path, self.registry)
            self.assertEqual(reopened.preview().digest, receipt.resource_digest)
            reopened.apply("after-reopen", [Layer.create("old", 1, [old_key_port_patch(protocol="UDP")])])
            ports = ports_of(reopened)
            self.assertEqual(len(ports), 1)
            self.assertEqual(ports[0]["protocol"], "UDP")

    def test_service_facade_exposes_key_versions(self):
        service = SchemaShuttleService(self.registry)
        service.create_workspace("svc")
        service.apply("svc", "base-op", [Layer.create("base", 0, [deployment(), config_map()])])
        preview = service.preview("svc")
        self.assertEqual(preview["key_versions"][PORTS_PATH]["version"], "v2")
        with tempfile.TemporaryDirectory() as directory:
            published = service.publish("svc", "pub-op", Path(directory) / "b.json")
            self.assertEqual(published["publication"]["key_versions"][PORTS_PATH]["version"], "v2")


class LegacyArtifactMigrationTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()

    def _write_old_v1_bundle(self, directory: Path) -> Path:
        payload = {
            "format": "schemashuttle.bundle/v1",
            "revision": 2,
            "resources": [port_deployment([{"name": "http", "containerPort": 8080, "protocol": "TCP"}])],
            "origins": [
                {"resource": WEB, "path": OLD_PORT_PATH, "source": "legacy-base",
                 "ordinal": 0, "value": "TCP"},
            ],
            "references": [],
        }
        path = directory / "legacy-ports-v1.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_old_v1_bundle_reopens_with_unambiguous_path_migration(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self._write_old_v1_bundle(Path(directory))
            workspace = Workspace.from_bundle("legacy", path, self.registry)
        self.assertEqual(workspace.revision, 2)
        migrated = [event for event in workspace.key_migration_events if event["code"] == "key-path-migrated"]
        self.assertTrue(migrated)
        event = next(event for event in migrated if event["new_path"] == NEW_PORT_PATH)
        self.assertEqual(event["old_path"] == OLD_PORT_PATH and event["new_path"] == NEW_PORT_PATH, True)
        record = workspace.explain(WEB, NEW_PORT_PATH)
        self.assertIsNotNone(record)
        self.assertEqual(record["winner"]["action"], "legacy-set")
        self.assertEqual(record["winner"]["source"]["source_id"], "legacy-base")
        self.assertEqual(record["winner"]["value"], "TCP")
        # Migration re-based the schema pin so new applies are accepted.
        workspace.apply("post-migration", [Layer.create("old-patch", 3, [old_key_port_patch(protocol="UDP")])])
        ports = ports_of(workspace)
        self.assertEqual(len(ports), 1)
        self.assertEqual(ports[0]["protocol"], "UDP")
        self.assertEqual(ports[0]["containerPort"], 8080)

    def test_old_checkpoint_reopens_and_migrates(self):
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "checkpoint.json"
            workspace = Workspace("cp", self.registry)
            workspace.apply("base-op", [Layer.create("base", 0, [port_deployment([
                {"name": "http", "containerPort": 8080, "protocol": "TCP"},
            ])])])
            workspace.checkpoint(checkpoint)
            raw = json.loads(checkpoint.read_text(encoding="utf-8"))
            old_revision = "schemashuttle.registry/legacy-ports-name-only"
            raw["schema_revision"] = old_revision
            raw["snapshot"]["schema_revision"] = old_revision
            records = raw["snapshot"]["provenance"]["records"]
            rewritten = {}
            for key, record in records.items():
                if NEW_PORT_PATH in record["path"]:
                    record["path"] = record["path"].replace("[http,8080]", "[http]")
                    key = key.replace("[http,8080]", "[http]")
                rewritten[key] = record
            raw["snapshot"]["provenance"]["records"] = rewritten
            raw["snapshot"].pop("key_versions", None)
            raw.pop("checksum", None)
            raw["checksum"] = hashlib.sha256(canonical_json(raw)).hexdigest()
            checkpoint.write_text(json.dumps(raw), encoding="utf-8")

            reopened = Workspace.reopen(checkpoint, self.registry)
            self.assertEqual(reopened.snapshot().schema_revision, self.registry.revision)
            self.assertTrue(any(event["code"] == "key-path-migrated" for event in reopened.key_migration_events))
            record = reopened.explain(WEB, NEW_PORT_PATH)
            self.assertIsNotNone(record)
            self.assertEqual(record["winner"]["value"], "TCP")
            reopened.apply("after-reopen", [Layer.create("patch", 1, [old_key_port_patch(protocol="UDP")])])
            self.assertEqual(ports_of(reopened)[0]["protocol"], "UDP")

    def test_migration_is_idempotent(self):
        workspace = Workspace("idem", self.registry)
        workspace.apply("base-op", [Layer.create("base", 0, [port_deployment([
            {"name": "http", "containerPort": 8080, "protocol": "TCP"},
        ])])])
        snapshot = workspace.snapshot()
        from schemashuttle.schema import migrate_snapshot

        first, events_first = migrate_snapshot(snapshot, self.registry)
        second, events_second = migrate_snapshot(first, self.registry)
        self.assertEqual(events_second, [])
        self.assertEqual(second.provenance, first.provenance)
        self.assertEqual(second.key_versions, first.key_versions)


class CustomSchemaEvolutionTests(unittest.TestCase):
    def test_evolution_is_declarable_for_arbitrary_keyed_lists(self):
        schema = ResourceSchema(
            "example.io/v1", "Catalog",
            list_rules={
                "/spec/items": ListRule(
                    "keyed", ("id", "sub"),
                    key_version="v2",
                    key_versions=(KeyVersion("v1", ("id",)),),
                ),
            },
        )
        registry = SchemaRegistry.create([schema])
        identity = "example.io/v1|Catalog|default|catalog"

        def catalog(items):
            return {"apiVersion": "example.io/v1", "kind": "Catalog",
                    "metadata": {"name": "catalog"}, "spec": {"items": items}}

        workspace = Workspace("custom", registry)
        workspace.apply("base", [Layer.create("base", 0, [catalog([
            {"id": "a", "sub": 1, "value": 1},
            {"id": "a", "sub": 2, "value": 2},
        ])])])
        with self.assertRaises(ComposeError) as caught:
            workspace.apply("old-amb", [Layer.create("old", 1, [catalog([{"id": "a", "value": 9}])])])
        self.assertEqual(caught.exception.code, "ambiguous-legacy-key")
        self.assertEqual(workspace.revision, 1)

        single = Workspace("custom-single", registry)
        single.apply("base", [Layer.create("base", 0, [catalog([{"id": "a", "sub": 1, "value": 1}])])])
        single.apply("old", [Layer.create("old", 1, [catalog([{"id": "a", "note": "legacy"}])])])
        single.apply("new", [Layer.create("new", 2, [catalog([{"id": "a", "sub": 1, "note": "current"}])])])
        items = single.snapshot().resource(identity)["spec"]["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0], {"id": "a", "sub": 1, "value": 1, "note": "current"})
        self.assertEqual(key_version_map(registry)["/spec/items"]["version"], "v2")


if __name__ == "__main__":
    unittest.main()
