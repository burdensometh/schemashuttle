import json
import tempfile
import unittest
from pathlib import Path

from schemashuttle.artifacts.canonical import content_digest
from schemashuttle.errors import ReferenceError
from schemashuttle.model import Layer, ResourceId
from schemashuttle.references import build_reference_graph
from schemashuttle.schema import ReferenceRule, ResourceSchema, SchemaRegistry, builtin_registry
from schemashuttle.service import Workspace

from tests.fixtures import config_map


def config_map_with(data):
    value = config_map()
    value["data"] = dict(data)
    return value


def deployment_with_pin(digest=None, *, config_name="web-config", namespace="demo"):
    config_map_block = {"name": config_name}
    if digest is not None:
        config_map_block["contentDigest"] = digest
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "web", "namespace": namespace},
        "spec": {
            "replicas": 2,
            "template": {
                "spec": {
                    "containers": [{"name": "web", "image": "example/web:1"}],
                    "volumes": [{"name": "settings", "configMap": config_map_block}],
                }
            },
        },
    }


class ContentPinGraphTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()

    def graph(self, resources):
        return build_reference_graph(resources, self.registry)

    def test_pin_rule_is_opt_in_via_digest_value(self):
        # No contentDigest -> ordinary name-only reference, unchanged behaviour.
        ws = Workspace("w", self.registry)
        ws.apply("op", [Layer.create("l", 0, [config_map(), deployment_with_pin(None)])])
        edge = [e for e in ws.snapshot().references if e["name"] == "web-config"][0]
        self.assertEqual(edge["status"], "resolved")
        self.assertNotIn("pin_path", edge)

    def test_matching_pin_is_pin_current(self):
        cm = config_map()
        digest = content_digest(cm)
        ws = Workspace("w", self.registry)
        ws.apply("op", [Layer.create("l", 0, [cm, deployment_with_pin(digest)])])
        edge = [e for e in ws.snapshot().references if e["name"] == "web-config"][0]
        self.assertEqual(edge["status"], "pin-current")
        self.assertEqual(edge["pinned_digest"], digest)
        self.assertEqual(edge["observed_digest"], digest)

    def test_same_name_changed_content_is_stale_pin(self):
        cm = config_map()
        digest = content_digest(cm)
        ws = Workspace("w", self.registry)
        ws.apply("op-1", [Layer.create("l0", 0, [cm, deployment_with_pin(digest)])])
        drifted = config_map_with({"mode": "fast"})
        ws.apply("op-2", [Layer.create("l1", 1, [drifted])])
        edge = [e for e in ws.snapshot().references if e["name"] == "web-config"][0]
        self.assertEqual(edge["status"], "stale-pin")
        self.assertEqual(edge["pinned_digest"], digest)
        self.assertEqual(edge["observed_digest"], content_digest(drifted))

    def test_missing_target_is_pinned_missing_even_when_optional_rule(self):
        schema = ResourceSchema(
            "v1", "PinHolder",
            reference_rules={"/spec/target": ReferenceRule(("ConfigMap",), ("v1",), optional=True, pin_field="digest")},
        )
        registry = SchemaRegistry.create([schema])
        holder = {
            "apiVersion": "v1", "kind": "PinHolder",
            "metadata": {"name": "h", "namespace": "demo"},
            "spec": {"target": "gone", "digest": "a" * 64},
        }
        graph = build_reference_graph({"v1|PinHolder|demo|h": holder}, registry)
        self.assertEqual(graph.edges[0].status, "pinned-missing")
        with self.assertRaises(ReferenceError):
            graph.validate()

    def test_content_digest_is_deterministic_and_content_sensitive(self):
        cm_a = config_map()
        cm_equal = json.loads(json.dumps(cm_a))
        cm_different = config_map_with({"mode": "fast"})
        self.assertEqual(content_digest(cm_a), content_digest(cm_equal))
        self.assertNotEqual(content_digest(cm_a), content_digest(cm_different))


class ContentPinPublicationTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()
        self.cm = config_map()
        self.digest_v1 = content_digest(self.cm)

    def _workspace(self):
        ws = Workspace("w", self.registry)
        ws.apply("base", [Layer.create("l0", 0, [self.cm, deployment_with_pin(self.digest_v1)])])
        return ws

    def test_approved_pin_publishes(self):
        ws = self._workspace()
        with tempfile.TemporaryDirectory() as directory:
            _, receipt = ws.publish("pub", Path(directory) / "bundle.json")
            self.assertEqual(receipt.reference_count, 1)

    def test_stale_pin_blocks_publication_but_not_preview(self):
        ws = self._workspace()
        drifted = config_map_with({"mode": "fast"})
        ws.apply("drift", [Layer.create("l1", 1, [drifted])])
        # Preview remains available and flags the unapproved drift.
        preview = ws.preview().as_dict()
        entry = [r for r in preview["references"] if r.get("pin_path")][0]
        self.assertEqual(entry["status"], "stale-pin")
        self.assertEqual(entry["approval"], "unapproved")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ReferenceError):
                ws.publish("pub", Path(directory) / "bundle.json")

    def test_missing_target_blocks_publication(self):
        ws = Workspace("w", self.registry)
        ws.apply("op", [Layer.create("l", 0, [deployment_with_pin(self.digest_v1)])])
        entry = [r for r in ws.preview().as_dict()["references"] if r.get("pin_path")][0]
        self.assertEqual(entry["status"], "pinned-missing")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ReferenceError):
                ws.publish("pub", Path(directory) / "bundle.json")

    def test_target_and_pin_together_in_one_operation(self):
        # The ConfigMap changes and the deployment's pin moves to the new digest
        # in the same apply: no transient mismatch fails the operation.
        ws = self._workspace()
        drifted = config_map_with({"mode": "fast"})
        digest_v2 = content_digest(drifted)
        ws.apply("approve", [Layer.create("l1", 1, [drifted, deployment_with_pin(digest_v2)])])
        edge = [e for e in ws.snapshot().references if e["name"] == "web-config"][0]
        self.assertEqual(edge["status"], "pin-current")
        with tempfile.TemporaryDirectory() as directory:
            ws.publish("pub", Path(directory) / "bundle.json")

    def test_drift_then_approval_across_layers_in_single_apply(self):
        ws = self._workspace()
        drifted = config_map_with({"mode": "v3"})
        digest_v3 = content_digest(drifted)
        ws.apply("combined", [
            Layer.create("drift", 1, [drifted]),
            Layer.create("approve", 2, [drifted, deployment_with_pin(digest_v3)]),
        ])
        edge = [e for e in ws.snapshot().references if e["name"] == "web-config"][0]
        self.assertEqual(edge["status"], "pin-current")
        with tempfile.TemporaryDirectory() as directory:
            ws.publish("pub", Path(directory) / "bundle.json")


class ContentPinApprovalProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()
        self.cm = config_map()
        self.digest_v1 = content_digest(self.cm)

    def test_approval_marks_journal_and_preview(self):
        ws = Workspace("w", self.registry)
        ws.apply("base", [Layer.create("l0", 0, [self.cm, deployment_with_pin(self.digest_v1)])])
        edge = [e for e in ws.snapshot().references if e["name"] == "web-config"][0]
        record = ws.explain_like(edge["source"], edge["pin_path"])
        self.assertEqual(record["winner"]["action"], "pin-approved")
        self.assertEqual(record["winner"]["reason"], "pinned-content-approved")
        entry = [r for r in ws.preview().as_dict()["references"] if r.get("pin_path")][0]
        self.assertEqual(entry["approval"], "approved-update")

    def test_re_approval_keeps_shadow_history(self):
        ws = Workspace("w", self.registry)
        ws.apply("o1", [Layer.create("l0", 0, [self.cm, deployment_with_pin(self.digest_v1)])])
        drifted = config_map_with({"mode": "v2"})
        digest_v2 = content_digest(drifted)
        ws.apply("o2", [Layer.create("l1", 1, [drifted])])  # unapproved drift
        ws.apply("o3", [Layer.create("l2", 2, [drifted, deployment_with_pin(digest_v2)])])
        edge = [e for e in ws.snapshot().references if e["name"] == "web-config"][0]
        record = ws.explain_like(edge["source"], edge["pin_path"])
        self.assertEqual(record["winner"]["action"], "pin-approved")
        self.assertEqual(record["winner"]["operation_id"], "o3")
        self.assertEqual(record["winner"]["value"], digest_v2)
        actions = [decision["action"] for decision in record["history"]]
        self.assertIn("set", actions)
        # Exactly one stored journal path for the pin, no positional duplicate.
        pin_keys = [key for key in ws.snapshot().provenance["records"] if "contentDigest" in key]
        self.assertEqual(len(pin_keys), 1)

    def test_unchanged_matching_pin_is_not_re_annotated(self):
        ws = Workspace("w", self.registry)
        ws.apply("o1", [Layer.create("l0", 0, [self.cm, deployment_with_pin(self.digest_v1)])])
        # An unrelated layer in a later operation must not re-stamp the pin.
        unrelated = {
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": "web", "namespace": "demo"},
            "spec": {"replicas": 5},
        }
        ws.apply("o2", [Layer.create("l1", 1, [unrelated])])
        edge = [e for e in ws.snapshot().references if e["name"] == "web-config"][0]
        record = ws.explain_like(edge["source"], edge["pin_path"])
        self.assertEqual(record["winner"]["operation_id"], "o1")
        self.assertEqual(edge["status"], "pin-current")


class ContentPinReopenTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()
        self.cm = config_map()
        self.digest = content_digest(self.cm)

    def test_bundle_reopen_preserves_pin_status_and_digest(self):
        ws = Workspace("w", self.registry)
        ws.apply("base", [Layer.create("l0", 0, [self.cm, deployment_with_pin(self.digest)])])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            ws.publish("pub", path)
            reopened = Workspace.from_bundle("r", path, self.registry)
            edge = [e for e in reopened.snapshot().references if e["name"] == "web-config"][0]
            self.assertEqual(edge["status"], "pin-current")
            self.assertEqual(edge["pinned_digest"], self.digest)
            self.assertEqual(edge["observed_digest"], self.digest)
            entry = [r for r in reopened.preview().as_dict()["references"] if r.get("pin_path")][0]
            self.assertEqual(entry["approval"], "approved-update")
            record = reopened.explain_like(edge["source"], edge["pin_path"])
            self.assertEqual(record["winner"]["action"], "pin-approved")

    def test_stale_pin_state_reopens_from_checkpoint(self):
        ws = Workspace("w", self.registry)
        ws.apply("base", [Layer.create("l0", 0, [self.cm, deployment_with_pin(self.digest)])])
        ws.apply("drift", [Layer.create("l1", 1, [config_map_with({"mode": "fast"})])])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "checkpoint.json"
            ws.checkpoint(path)
            reopened = Workspace.reopen(path, self.registry)
            edge = [e for e in reopened.snapshot().references if e["name"] == "web-config"][0]
            self.assertEqual(edge["status"], "stale-pin")
            with self.assertRaises(ReferenceError):
                reopened.publish("pub", Path(directory) / "bundle.json")


class ContentPinRenameTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()
        self.cm = config_map()
        self.digest = content_digest(self.cm)

    def test_rename_drifts_pin_until_reapproved(self):
        ws = Workspace("w", self.registry)
        ws.apply("base", [Layer.create("l0", 0, [self.cm, deployment_with_pin(self.digest)])])
        ws.rename("rn", ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings")
        edge = [e for e in ws.snapshot().references if e["name"] == "web-settings"][0]
        self.assertEqual(edge["status"], "stale-pin")
        renamed = ws.snapshot().resource("v1|ConfigMap|demo|web-settings")
        approved = deployment_with_pin(content_digest(renamed), config_name="web-settings")
        ws.apply("reapprove", [Layer.create("l1", 1, [approved])])
        edge = [e for e in ws.snapshot().references if e["name"] == "web-settings"][0]
        self.assertEqual(edge["status"], "pin-current")
        with tempfile.TemporaryDirectory() as directory:
            ws.publish("pub", Path(directory) / "bundle.json")


if __name__ == "__main__":
    unittest.main()
