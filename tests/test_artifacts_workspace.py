import json
import tempfile
import unittest
from pathlib import Path

from schemashuttle.artifacts import BundleReader
from schemashuttle.errors import ArtifactError, ComposeError, WorkspaceError
from schemashuttle.model import Layer, ResourceId
from schemashuttle.schema import builtin_registry
from schemashuttle.service import Workspace

from tests.fixtures import config_map, deployment


class ArtifactWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()

    def workspace(self):
        workspace = Workspace("test", self.registry)
        workspace.apply("base-op", [Layer.create("base", 0, [deployment(), config_map()])])
        return workspace

    def test_apply_operation_is_idempotent(self):
        workspace = Workspace("test", self.registry)
        layer = Layer.create("base", 0, [deployment(), config_map()])
        first = workspace.apply("same", [layer])
        second = workspace.apply("same", [layer])
        self.assertEqual(first, second)
        self.assertEqual(workspace.revision, 1)

    def test_operation_id_cannot_change_input(self):
        workspace = Workspace("test", self.registry)
        workspace.apply("same", [Layer.create("base", 0, [deployment()])])
        with self.assertRaises(WorkspaceError):
            workspace.apply("same", [Layer.create("other", 0, [config_map()])])

    def test_preview_is_immutable_across_next_apply(self):
        workspace = self.workspace()
        before = workspace.preview()
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 7}}
        workspace.apply("scale", [Layer.create("scale", 1, [patch])])
        self.assertIn('"replicas": 2', before.rendered)
        self.assertIn('"replicas": 7', workspace.preview().rendered)

    def test_publish_and_reopen_preserve_digest(self):
        workspace = self.workspace()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            _, receipt = workspace.publish("publish", path)
            snapshot = BundleReader().read(path)
            reopened = Workspace.from_bundle("reopened", path, self.registry)
            self.assertEqual(snapshot.resources, reopened.snapshot().resources)
            self.assertEqual(receipt.resource_count, 2)
            self.assertEqual(receipt.resource_digest, reopened.preview().digest)

    def test_bundle_tampering_is_rejected(self):
        workspace = self.workspace()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            workspace.publish("publish", path)
            value = json.loads(path.read_text(encoding="utf-8"))
            value["resources"][0]["metadata"]["name"] = "tampered"
            path.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaises(ArtifactError):
                BundleReader().read(path)

    def test_publish_rejects_dangling_reference(self):
        workspace = Workspace("test", self.registry)
        workspace.apply("base", [Layer.create("base", 0, [deployment()])])
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(Exception):
                workspace.publish("publish", Path(directory) / "bundle.json")

    def test_checkpoint_reopen_preserves_receipts(self):
        workspace = self.workspace()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "checkpoint.json"
            workspace.checkpoint(path)
            reopened = Workspace.reopen(path, self.registry)
            layer = Layer.create("base", 0, [deployment(), config_map()])
            receipt = reopened.apply("base-op", [layer])
            self.assertEqual(receipt.revision, 1)
            self.assertEqual(reopened.revision, 1)

    def test_checkpoint_tampering_rejected(self):
        workspace = self.workspace()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "checkpoint.json"
            workspace.checkpoint(path)
            value = json.loads(path.read_text(encoding="utf-8"))
            value["workspace_id"] = "changed"
            path.write_text(json.dumps(value), encoding="utf-8")
            with self.assertRaises(WorkspaceError):
                Workspace.reopen(path, self.registry)

    def test_fault_before_commit_leaves_revision_unchanged(self):
        def fault(phase):
            if phase == "before-workspace-commit":
                raise RuntimeError("injected")
        workspace = Workspace("test", self.registry, fault_hook=fault)
        with self.assertRaises(RuntimeError):
            workspace.apply("base", [Layer.create("base", 0, [deployment()])])
        self.assertEqual(workspace.revision, 0)

    def test_fault_after_commit_retry_returns_existing_receipt(self):
        fired = {"value": False}
        def fault(phase):
            if phase == "after-workspace-commit" and not fired["value"]:
                fired["value"] = True
                raise RuntimeError("injected")
        workspace = Workspace("test", self.registry, fault_hook=fault)
        layer = Layer.create("base", 0, [deployment()])
        with self.assertRaises(RuntimeError):
            workspace.apply("base", [layer])
        receipt = workspace.apply("base", [layer])
        self.assertEqual(receipt.revision, 1)
        self.assertEqual(workspace.revision, 1)

    def test_rename_operation_and_reference(self):
        workspace = self.workspace()
        workspace.rename("rename", ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings")
        resource = workspace.snapshot().resource("apps/v1|Deployment|demo|web")
        self.assertEqual(resource["spec"]["template"]["spec"]["volumes"][0]["configMap"]["name"], "web-settings")

    def test_rename_preserves_origins_under_new_identity(self):
        workspace = self.workspace()
        workspace.rename("rename", ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings")
        new_key = "v1|ConfigMap|demo|web-settings"
        old_key = "v1|ConfigMap|demo|web-config"
        record = workspace.explain(new_key, "/data/mode")
        self.assertEqual(record["winner"]["source"]["source_id"], "base")
        self.assertEqual(record["winner"]["value"], "safe")
        old = workspace.explain(old_key, "/data/mode")
        self.assertIsNotNone(old)
        self.assertTrue(old["deleted"])
        self.assertEqual(old["winner"]["action"], "rename-source")
        self.assertEqual(old["winner"]["derived_from"], new_key)

    def test_rename_is_idempotent_on_retry(self):
        workspace = self.workspace()
        first = workspace.rename("rename", ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings")
        second = workspace.rename("rename", ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings")
        self.assertEqual(first, second)
        self.assertEqual(workspace.revision, first.revision)
        new_key = "v1|ConfigMap|demo|web-settings"
        self.assertEqual(workspace.explain(new_key, "/data/mode")["history"], [])

    def test_rename_collision_leaves_workspace_unchanged(self):
        workspace = self.workspace()
        patch = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "web-other", "namespace": "demo"}, "data": {"mode": "other"}}
        workspace.apply("second", [Layer.create("second", 1, [patch])])
        before_revision = workspace.revision
        before_snapshot = workspace.snapshot()
        with self.assertRaises(Exception) as caught:
            workspace.rename("rename", ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-other")
        self.assertEqual(caught.exception.code, "rename-collision")
        self.assertEqual(workspace.revision, before_revision)
        self.assertEqual(workspace.snapshot().resources, before_snapshot.resources)
        self.assertEqual(workspace.snapshot().provenance, before_snapshot.provenance)

    def test_rename_reference_failure_leaves_workspace_unchanged(self):
        workspace = self.workspace()
        # A non-optional dangling reference already prevents publication; renaming a
        # resource cannot repair it, and the failsafe must not partially commit.
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web-two", "namespace": "demo"}, "spec": {"template": {"spec": {"volumes": [{"name": "settings", "configMap": {"name": "missing-config"}}]}}}}
        workspace.apply("second", [Layer.create("second", 1, [patch])])
        before = workspace.snapshot()
        with self.assertRaises(Exception) as caught:
            workspace.rename("rename", ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings")
        self.assertEqual(caught.exception.code, "invalid-reference-graph")
        self.assertEqual(workspace.revision, before.revision)
        self.assertEqual(workspace.snapshot().resources, before.resources)
        self.assertEqual(workspace.snapshot().provenance, before.provenance)

    def test_v1_bundle_import(self):
        resource = config_map()
        payload = {
            "format": "schemashuttle.bundle/v1", "revision": 3,
            "resources": [resource],
            "origins": [{"resource": "v1|ConfigMap|demo|web-config", "path": "/data/mode", "source": "legacy", "value": "safe"}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "v1.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            workspace = Workspace.from_bundle("legacy", path, self.registry)
        self.assertEqual(workspace.revision, 3)
        self.assertEqual(workspace.explain("v1|ConfigMap|demo|web-config", "/data/mode")["winner"]["action"], "legacy-set")


if __name__ == "__main__":
    unittest.main()
