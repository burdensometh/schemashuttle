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
        workspace.apply("same", [Layer.create("base", 0, [config_map()])])
        other = config_map()
        other["data"]["mode"] = "fast"
        with self.assertRaises(WorkspaceError):
            workspace.apply("same", [Layer.create("other", 0, [other])])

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
        # A legacy v1 import can carry a dangling reference (imports are not apply).
        payload = {
            "format": "schemashuttle.bundle/v1", "revision": 1,
            "resources": [deployment()],
            "origins": [],
        }
        with tempfile.TemporaryDirectory() as directory:
            legacy = Path(directory) / "legacy.json"
            legacy.write_text(json.dumps(payload), encoding="utf-8")
            workspace = Workspace.from_bundle("legacy", legacy, self.registry)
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
            workspace.apply("base", [Layer.create("base", 0, [deployment(), config_map()])])
        self.assertEqual(workspace.revision, 0)

    def test_fault_after_commit_retry_returns_existing_receipt(self):
        fired = {"value": False}
        def fault(phase):
            if phase == "after-workspace-commit" and not fired["value"]:
                fired["value"] = True
                raise RuntimeError("injected")
        workspace = Workspace("test", self.registry, fault_hook=fault)
        layer = Layer.create("base", 0, [deployment(), config_map()])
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
