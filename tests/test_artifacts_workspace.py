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

    @staticmethod
    def _fail_on_write(phase):
        raise RuntimeError(f"unexpected write at {phase}")

    def test_publish_recovery_after_crash_restores_receipt(self):
        workspace = self.workspace()
        with tempfile.TemporaryDirectory() as directory:
            directory_path = Path(directory)
            checkpoint_path = directory_path / "checkpoint.json"
            bundle_path = directory_path / "bundle.json"
            workspace.checkpoint(checkpoint_path)
            first_operation, first_publication = workspace.publish("publish-op", bundle_path)
            first_bytes = bundle_path.read_bytes()
            first_stat = bundle_path.stat()
            # The process exits before the receipt is checkpointed; the retry
            # must recognize the committed bundle and restore the same receipt.
            reopened = Workspace.reopen(checkpoint_path, self.registry, fault_hook=self._fail_on_write)
            recovered_operation, recovered_publication = reopened.publish("publish-op", bundle_path)
            self.assertEqual(recovered_operation, first_operation)
            self.assertEqual(recovered_publication, first_publication)
            self.assertEqual(bundle_path.read_bytes(), first_bytes)
            self.assertEqual(bundle_path.stat().st_ino, first_stat.st_ino)
            # Once the receipt is checkpointed the journal is retired, and the
            # next reopen answers from the persisted receipt alone.
            reopened.checkpoint(checkpoint_path)
            self.assertFalse((directory_path / ".bundle.json.publish.json").exists())
            again = Workspace.reopen(checkpoint_path, self.registry, fault_hook=self._fail_on_write)
            operation, publication = again.publish("publish-op", bundle_path)
            self.assertEqual(operation, first_operation)
            self.assertEqual(publication, first_publication)

    def test_publish_fault_after_replace_recovers_without_rewrite(self):
        fired = {"value": False}
        def fault(phase):
            if phase == "after-replace" and not fired["value"]:
                fired["value"] = True
                raise RuntimeError("injected")
        workspace = Workspace("test", self.registry, fault_hook=fault)
        workspace.apply("base-op", [Layer.create("base", 0, [deployment(), config_map()])])
        with tempfile.TemporaryDirectory() as directory:
            bundle_path = Path(directory) / "bundle.json"
            with self.assertRaises(RuntimeError):
                workspace.publish("publish-op", bundle_path)
            digest_on_disk = json.loads(bundle_path.read_text(encoding="utf-8"))["digest"]
            workspace.fault_hook = self._fail_on_write
            operation, publication = workspace.publish("publish-op", bundle_path)
            self.assertEqual(publication.digest, digest_on_disk)
            self.assertEqual(operation.revision, 1)
            self.assertEqual(workspace.revision, 1)

    def test_publish_recovery_replaces_foreign_content(self):
        workspace = self.workspace()
        with tempfile.TemporaryDirectory() as directory:
            checkpoint_path = Path(directory) / "checkpoint.json"
            bundle_path = Path(directory) / "bundle.json"
            workspace.checkpoint(checkpoint_path)
            _, first_publication = workspace.publish("publish-op", bundle_path)
            # The path is taken over by other content before the retry; the
            # recovery must not mistake it for the operation's own result.
            bundle_path.write_text('{"occupied": true}\n', encoding="utf-8")
            reopened = Workspace.reopen(checkpoint_path, self.registry)
            operation, publication = reopened.publish("publish-op", bundle_path)
            self.assertEqual(publication, first_publication)
            self.assertEqual(operation.revision, first_publication.revision)
            snapshot = BundleReader().read(bundle_path)
            self.assertEqual(snapshot.revision, first_publication.revision)
            written = json.loads(bundle_path.read_text(encoding="utf-8"))
            self.assertEqual(written["digest"], first_publication.digest)

    def test_publish_operation_id_changed_input_rejected_after_crash(self):
        workspace = self.workspace()
        with tempfile.TemporaryDirectory() as directory:
            checkpoint_path = Path(directory) / "checkpoint.json"
            bundle_path = Path(directory) / "bundle.json"
            workspace.checkpoint(checkpoint_path)
            workspace.publish("publish-op", bundle_path)
            reopened = Workspace.reopen(checkpoint_path, self.registry)
            patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 7}}
            reopened.apply("scale", [Layer.create("scale", 1, [patch])])
            with self.assertRaises(WorkspaceError) as caught:
                reopened.publish("publish-op", bundle_path)
            self.assertEqual(caught.exception.code, "operation-id-reused")

    def test_publish_recovery_cleans_only_own_staged_temp(self):
        workspace = self.workspace()
        with tempfile.TemporaryDirectory() as directory:
            directory_path = Path(directory)
            checkpoint_path = directory_path / "checkpoint.json"
            bundle_path = directory_path / "bundle.json"
            workspace.checkpoint(checkpoint_path)
            workspace.publish("publish-op", bundle_path)
            intent_path = directory_path / ".bundle.json.publish.json"
            intent = json.loads(intent_path.read_text(encoding="utf-8"))
            # Simulate a crashed attempt: its staged temp is still around, next
            # to an unrelated temp file of another in-flight publish.
            own_temp = directory_path / intent["temp"]
            own_temp.write_text("partial bundle", encoding="utf-8")
            other_temp = directory_path / ".bundle.json.other9.tmp"
            other_temp.write_text("other publish in flight", encoding="utf-8")
            bundle_path.write_text("{}\n", encoding="utf-8")
            reopened = Workspace.reopen(checkpoint_path, self.registry)
            reopened.publish("publish-op", bundle_path)
            self.assertFalse(own_temp.exists())
            self.assertTrue(other_temp.exists())

    def test_checkpoint_retires_only_own_publish_intents(self):
        workspace = self.workspace()
        other = Workspace("other", self.registry)
        other.apply("base-op", [Layer.create("base", 0, [deployment(), config_map()])])
        with tempfile.TemporaryDirectory() as directory:
            directory_path = Path(directory)
            workspace.publish("publish-op", directory_path / "one.json")
            other.publish("publish-op", directory_path / "two.json")
            workspace.checkpoint(directory_path / "checkpoint.json")
            self.assertFalse((directory_path / ".one.json.publish.json").exists())
            self.assertTrue((directory_path / ".two.json.publish.json").exists())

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
