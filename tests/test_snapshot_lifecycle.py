import gc
import tempfile
import unittest
from pathlib import Path

from schemashuttle.artifacts import RevisionStore
from schemashuttle.artifacts.preview import create_preview
from schemashuttle.errors import WorkspaceError
from schemashuttle.model import Layer, ResourceId
from schemashuttle.schema import builtin_registry
from schemashuttle.service import Workspace

from tests.fixtures import config_map, deployment


def scale(replicas):
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": replicas}}


class SnapshotLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()

    def workspace(self):
        workspace = Workspace("lease-test", self.registry)
        workspace.apply("base", [Layer.create("base", 0, [deployment(), config_map()])])
        return workspace

    def test_open_preview_keeps_original_revision_after_apply(self):
        workspace = self.workspace()
        preview = workspace.preview()
        workspace.apply("scale", [Layer.create("scale", 1, [scale(9)])])
        self.assertEqual(preview.revision, 1)
        self.assertIn('"replicas": 2', preview.rendered)
        self.assertIn('"replicas": 9', workspace.preview().rendered)
        from schemashuttle.artifacts.canonical import resource_digest
        self.assertEqual(preview.digest, resource_digest(workspace.store.peek(1).resources))
        preview.release()

    def test_lease_blocks_reclamation_until_last_reader_releases(self):
        workspace = self.workspace()
        preview = workspace.preview()
        self.assertEqual(workspace.store.lease_count(1), 1)
        workspace.apply("a", [Layer.create("a", 1, [scale(3)])])
        workspace.apply("b", [Layer.create("b", 2, [scale(4)])])
        workspace.apply("c", [Layer.create("c", 3, [scale(5)])])
        # Revision 1 is older than the pinned predecessor but still leased.
        self.assertIn(1, workspace.store.live_revisions())
        preview.release()
        gc.collect()
        self.assertNotIn(1, workspace.store.live_revisions())
        self.assertTrue(workspace.store.is_reclaimed(1))
        with self.assertRaises(WorkspaceError):
            workspace.store.lease(1)
        self.assertIn('"replicas": 2', preview.rendered)

    def test_preview_context_manager_releases(self):
        workspace = self.workspace()
        with workspace.preview() as preview:
            self.assertEqual(preview.revision, 1)
            workspace.apply("scale", [Layer.create("scale", 1, [scale(8)])])
            self.assertIn('"replicas": 2', preview.rendered)
        workspace.apply("more", [Layer.create("more", 2, [scale(10)])])
        self.assertTrue(workspace.store.is_reclaimed(1))

    def test_new_commit_does_not_modify_shared_subtrees(self):
        workspace = self.workspace()
        before = workspace.snapshot()
        deployment_before = before.resources["apps/v1|Deployment|demo|web"]
        workspace.apply("scale", [Layer.create("scale", 1, [scale(11)])])
        after = workspace.snapshot()
        self.assertIs(after.resources["v1|ConfigMap|demo|web-config"], before.resources["v1|ConfigMap|demo|web-config"])
        self.assertEqual(deployment_before["spec"]["replicas"], 2)
        # Snapshot values are frozen: a caller cannot write through them.
        with self.assertRaises(TypeError):
            after.resources["v1|ConfigMap|demo|web-config"]["data"]["mode"] = "mutated"

    def test_snapshot_reads_do_not_copy(self):
        workspace = self.workspace()
        first = workspace.snapshot()
        second = workspace.snapshot()
        self.assertIs(first, second)

    def test_reclaim_never_resurrects_through_reopen(self):
        workspace = self.workspace()
        preview = workspace.preview()
        workspace.apply("a", [Layer.create("a", 1, [scale(3)])])
        workspace.apply("b", [Layer.create("b", 2, [scale(4)])])
        workspace.apply("c", [Layer.create("c", 3, [scale(5)])])
        preview.release()
        self.assertTrue(workspace.store.is_reclaimed(1))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "checkpoint.json"
            workspace.checkpoint(path)
            reopened = Workspace.reopen(path, self.registry)
        self.assertEqual(reopened.revision, 4)
        # The temporary revision that the source workspace reclaimed is not
        # part of the checkpoint and must stay gone after reopening.
        self.assertNotIn(1, reopened.store.live_revisions())
        with self.assertRaises(WorkspaceError):
            reopened.store.lease(1)

    def test_publication_binds_one_complete_revision(self):
        workspace = self.workspace()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            _, receipt = workspace.publish("publish", path)
            self.assertEqual(receipt.revision, workspace.revision)
            published_view = workspace.preview()
            workspace.apply("later", [Layer.create("later", 1, [scale(6)])])
            # The published bundle still reflects the revision it bound, and
            # the preview opened before the later apply still shows it too.
            from schemashuttle.artifacts import BundleReader
            published = BundleReader().read(path)
            self.assertEqual(published.revision, receipt.revision)
            self.assertIn('"replicas": 2', published_view.rendered)
            self.assertIn('"replicas": 6', workspace.preview().rendered)
            published_view.release()

    def test_store_rejects_out_of_order_commit(self):
        store = RevisionStore()
        first = self.workspace().snapshot()
        store.adopt(first)
        later = first.derive(revision=first.revision + 2)
        with self.assertRaises(WorkspaceError):
            # The base of a commit must be the current head; a revision
            # composed from some other snapshot is never published.
            store.commit(later, previous=first.derive(revision=first.revision + 1))
        with self.assertRaises(WorkspaceError):
            store.commit(first, previous=None)
        self.assertEqual(store.head_revision(), first.revision)

    def test_preview_diff_uses_pinned_predecessor(self):
        workspace = self.workspace()
        second = workspace.preview()
        workspace.apply("scale", [Layer.create("scale", 1, [scale(12)])])
        third = workspace.preview()
        self.assertEqual(third.revision, 2)
        actions = [difference.resource for difference in third.differences]
        self.assertIn("apps/v1|Deployment|demo|web", actions)
        second.release()
        third.release()

    def test_unreferenced_revision_is_collected(self):
        workspace = self.workspace()
        preview = workspace.preview()
        workspace.apply("a", [Layer.create("a", 1, [scale(3)])])
        workspace.apply("b", [Layer.create("b", 2, [scale(4)])])
        preview.release()
        self.assertEqual(workspace.store.live_revisions(), (2, 3))
        self.assertEqual(workspace.revision, 3)

    def test_lease_object_count_does_not_leak_on_release(self):
        workspace = self.workspace()
        for index in range(20):
            preview = workspace.preview()
            preview.release()
        # Repeated open/close of previews on the head leaves no leases or
        # dangling live revisions behind.
        self.assertEqual(workspace.store.lease_count(workspace.revision), 0)
        self.assertEqual(workspace.store.live_revisions(), (0, 1))

    def test_failed_apply_does_not_publish_partial_revision(self):
        workspace = self.workspace()
        invalid = deployment()
        invalid["spec"]["replicas"] = None
        with self.assertRaises(Exception):
            workspace.apply("bad", [Layer.create("bad", 1, [invalid])])
        self.assertEqual(workspace.revision, 1)
        self.assertEqual(workspace.store.live_revisions(), (0, 1))
        self.assertEqual(workspace.store.head_revision(), 1)

    def test_reopen_rejects_reclaimed_previous(self):
        workspace = self.workspace()
        preview = workspace.preview()
        workspace.apply("a", [Layer.create("a", 1, [scale(3)])])
        workspace.apply("b", [Layer.create("b", 2, [scale(4)])])
        # Revision 1 is pinned only by the open preview, but a checkpoint
        # records head 3 and predecessor 2, so reopening cannot revive it.
        preview.release()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "checkpoint.json"
            workspace.checkpoint(path)
            reopened = Workspace.reopen(path, self.registry)
        self.assertEqual(reopened.store.live_revisions(), (2, 3))


if __name__ == "__main__":
    unittest.main()
