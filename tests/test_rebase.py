"""Controlled schema rebase tests."""

import unittest

from schemashuttle.errors import RebaseError, WorkspaceError
from schemashuttle.migration.paths import migrate_path
from schemashuttle.model import Layer
from schemashuttle.schema import FieldRule, ListRule, ReferenceRule, ResourceSchema, SchemaRegistry, builtin_registry
from schemashuttle.service import Workspace

from tests.fixtures import config_map, deployment

COMMON = {
    "/apiVersion": FieldRule("string"),
    "/kind": FieldRule("string"),
    "/metadata/name": FieldRule("string"),
    "/metadata/namespace": FieldRule("string"),
}


def changed_registry(base: SchemaRegistry) -> SchemaRegistry:
    deployment_schema = ResourceSchema(
        "apps/v1", "Deployment",
        list_rules={
            "/spec/template/spec/containers": ListRule("atomic"),
            "/spec/template/spec/volumes": ListRule("keyed", ("name",)),
        },
        field_rules={**COMMON, "/spec/replicas": FieldRule("integer")},
        reference_rules={"/spec/template/spec/volumes/[*/configMap/name": ReferenceRule(("ConfigMap",), ("v1",))},
    )
    return base.with_schema(deployment_schema)


class RebaseTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()
        self.workspace = Workspace("test", self.registry)
        self.workspace.apply("base", [Layer.create("base", 0, [deployment(), config_map()])])
        self.new_registry = changed_registry(self.registry)

    # -- staging -----------------------------------------------------------

    def test_candidate_leaves_live_state_untouched(self):
        live = self.workspace.preview()
        candidate = self.workspace.rebase("rb-1", self.new_registry)
        self.assertEqual(self.workspace.registry.revision, self.registry.revision)
        self.assertEqual(self.workspace.revision, 1)
        self.assertEqual(self.workspace.preview().schema_revision, self.registry.revision)
        self.assertIn('"containers": [', live.rendered)
        self.assertEqual(candidate.snapshot.schema_revision, self.new_registry.revision)
        self.assertEqual(candidate.summary["old_schema_revision"], self.registry.revision)
        self.assertEqual(candidate.summary["new_schema_revision"], self.new_registry.revision)

    def test_candidate_reports_semantic_changes(self):
        candidate = self.workspace.rebase("rb-1", self.new_registry)
        changes = candidate.summary["semantic_changes"]["list_semantics"]
        by_path = {item["path"]: item for item in changes}
        self.assertEqual(by_path["/spec/template/spec/containers"]["after"]["mode"], "atomic")

    def test_failed_candidate_leaves_everything_unchanged(self):
        # Rewrite the volume reference rule to target Secrets only; the existing
        # ConfigMap target then becomes dangling under the new schema.
        strict = self.registry.with_schema(ResourceSchema(
            "apps/v1", "Deployment",
            list_rules={"/spec/template/spec/volumes": ListRule("keyed", ("name",))},
            field_rules={**COMMON, "/spec/replicas": FieldRule("integer")},
            reference_rules={"/spec/template/spec/volumes/[*/configMap/name": ReferenceRule(("Secret",), ("v1",))},
        ))
        baseline = self.workspace.preview()
        with self.assertRaises(RebaseError) as raised:
            self.workspace.rebase("rb-bad", strict)
        self.assertEqual(raised.exception.code, "rebase-reference-validation")
        self.assertEqual(self.workspace.registry.revision, self.registry.revision)
        self.assertEqual(self.workspace.revision, 1)
        self.assertEqual(self.workspace.preview().digest, baseline.digest)
        self.assertIsNone(self.workspace.rebase_status())

    def test_resource_validation_failure_is_reported(self):
        strict = self.registry.with_schema(ResourceSchema(
            "apps/v1", "Deployment",
            field_rules={**COMMON, "/spec/replicas": FieldRule("string")},
        ))
        with self.assertRaises(RebaseError) as raised:
            self.workspace.rebase("rb-bad", strict)
        self.assertEqual(raised.exception.code, "rebase-resource-validation")
        self.assertEqual(self.workspace.registry.revision, self.registry.revision)

    # -- write gating ------------------------------------------------------

    def test_writes_are_rejected_during_candidate(self):
        self.workspace.rebase("rb-1", self.new_registry)
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 5}}
        with self.assertRaises(WorkspaceError) as raised:
            self.workspace.apply("scale", [Layer.create("scale", 1, [patch])])
        self.assertEqual(raised.exception.code, "rebase-write-rejected")
        self.assertEqual(self.workspace.revision, 1)

    def test_queue_policy_stages_writes_for_the_new_schema(self):
        workspace = Workspace("test", self.registry, rebase_write_policy="queue")
        workspace.apply("base", [Layer.create("base", 0, [deployment(), config_map()])])
        workspace.rebase("rb-1", self.new_registry)
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 5}}
        queued = workspace.apply("scale", [Layer.create("scale", 1, [patch])])
        self.assertEqual(queued.action, "queued")
        self.assertEqual(workspace.revision, 1)

    # -- commit / abort ----------------------------------------------------

    def test_commit_switches_registry_and_replays_queue(self):
        workspace = Workspace("test", self.registry, rebase_write_policy="queue")
        workspace.apply("base", [Layer.create("base", 0, [deployment(), config_map()])])
        workspace.rebase("rb-1", self.new_registry)
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 5}}
        workspace.apply("scale", [Layer.create("scale", 1, [patch])])
        receipt = workspace.rebase_commit("rb-1")
        self.assertEqual(workspace.registry.revision, self.new_registry.revision)
        result = receipt.as_dict()["result"]
        self.assertEqual(result["old_schema_revision"], self.registry.revision)
        self.assertEqual(result["new_schema_revision"], self.new_registry.revision)
        self.assertNotEqual(result["old_schema_revision"], result["new_schema_revision"])
        self.assertIn("old_resource_digest", result)
        self.assertIn("new_resource_digest", result)
        self.assertEqual(result["queued_writes"][0]["status"], "applied")
        self.assertEqual(workspace.snapshot().resource("apps/v1|Deployment|demo|web")["spec"]["replicas"], 5)

    def test_abort_restores_the_old_view(self):
        before = self.workspace.preview()
        self.workspace.rebase("rb-1", self.new_registry)
        self.workspace.rebase_abort("rb-1")
        self.assertEqual(self.workspace.registry.revision, self.registry.revision)
        self.assertEqual(self.workspace.preview().digest, before.digest)
        self.assertFalse(self.workspace.rebasing)

    def test_stale_candidate_cannot_commit(self):
        self.workspace.rebase("rb-1", self.new_registry)
        # Simulate external drift after staging.
        self.workspace._snapshot = self.workspace._snapshot.__class__(
            self.workspace.revision + 1, self.workspace._snapshot.schema_revision,
            dict(self.workspace._snapshot.resources), dict(self.workspace._snapshot.provenance), self.workspace._snapshot.references,
        )
        with self.assertRaises(WorkspaceError) as raised:
            self.workspace.rebase_commit("rb-1")
        self.assertEqual(raised.exception.code, "rebase-stale")

    def test_commit_fault_before_switch_keeps_old_state(self):
        fired = {"value": False}
        def fault(phase):
            if phase == "before-rebase-commit" and not fired["value"]:
                fired["value"] = True
                raise RuntimeError("injected")
        workspace = Workspace("test", self.registry, fault_hook=fault, rebase_write_policy="queue")
        workspace.apply("base", [Layer.create("base", 0, [deployment(), config_map()])])
        workspace.rebase("rb-1", self.new_registry)
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 5}}
        workspace.apply("scale", [Layer.create("scale", 1, [patch])])
        with self.assertRaises(RuntimeError):
            workspace.rebase_commit("rb-1")
        self.assertEqual(workspace.registry.revision, self.registry.revision)
        self.assertEqual(workspace.revision, 1)
        self.assertTrue(workspace.rebasing)
        # Retry succeeds and still drains the queued write.
        receipt = workspace.rebase_commit("rb-1")
        self.assertEqual(receipt.as_dict()["result"]["queued_writes"][0]["status"], "applied")

    def test_commit_fault_after_switch_returns_same_receipt(self):
        fired = {"value": False}
        def fault(phase):
            if phase == "after-rebase-commit" and not fired["value"]:
                fired["value"] = True
                raise RuntimeError("injected")
        workspace = Workspace("test", self.registry, fault_hook=fault)
        workspace.apply("base", [Layer.create("base", 0, [deployment(), config_map()])])
        workspace.rebase("rb-1", self.new_registry)
        with self.assertRaises(RuntimeError):
            workspace.rebase_commit("rb-1")
        receipt = workspace.rebase_commit("rb-1")
        self.assertEqual(workspace.registry.revision, self.new_registry.revision)
        self.assertEqual(receipt.new_schema_revision, self.new_registry.revision)

    # -- provenance path migration ----------------------------------------

    def test_keyed_to_positional_journal_path(self):
        old = ResourceSchema("apps/v1", "Deployment", list_rules={"/spec/template/spec/containers": ListRule("keyed", ("name",))})
        new = ResourceSchema("apps/v1", "Deployment", list_rules={"/spec/template/spec/containers": ListRule("atomic")})
        resource = {"spec": {"template": {"spec": {"containers": [{"name": "metrics", "image": "m:1"}, {"name": "web", "image": "w:1"}]}}}}
        self.assertEqual(
            migrate_path("/spec/template/spec/containers/[web]/image", resource, old, new, live=True),
            "/spec/template/spec/containers/[1]/image",
        )

    def test_positional_to_keyed_journal_path(self):
        old = ResourceSchema("apps/v1", "Deployment", list_rules={"/spec/template/spec/containers": ListRule("atomic")})
        new = ResourceSchema("apps/v1", "Deployment", list_rules={"/spec/template/spec/containers": ListRule("keyed", ("name",))})
        resource = {"spec": {"template": {"spec": {"containers": [{"name": "web", "image": "w:1"}]}}}}
        self.assertEqual(
            migrate_path("/spec/template/spec/containers/[0]/image", resource, old, new, live=True),
            "/spec/template/spec/containers/[web]/image",
        )

    def test_journal_is_rewritten_during_commit(self):
        workspace = Workspace("test", self.registry)
        workspace.apply("base", [Layer.create("base", 0, [deployment(), config_map()])])
        workspace.rebase("rb-1", self.new_registry)
        receipt = workspace.rebase_commit("rb-1")
        provenance = receipt.as_dict()["result"]["summary"]["provenance"]
        self.assertGreaterEqual(provenance["rewritten"], 1)
        identity = "apps/v1|Deployment|demo|web"
        self.assertIsNotNone(workspace.explain(identity, "/spec/template/spec/containers/[0]/name"))
        self.assertIsNone(workspace.explain(identity, "/spec/template/spec/containers/[web]/name"))

    def test_commit_keeps_revision_number(self):
        self.workspace.rebase("rb-1", self.new_registry)
        receipt = self.workspace.rebase_commit("rb-1")
        self.assertEqual(self.workspace.revision, 1)
        self.assertEqual(receipt.revision, 1)

    def test_unmappable_tombstone_blocks_the_rebase(self):
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"template": {"spec": {"containers": [{"name": "metrics", "$delete": True}]}}}}
        self.workspace.apply("trim", [Layer.create("trim", 1, [patch])])
        with self.assertRaises(RebaseError) as raised:
            self.workspace.rebase("rb-1", self.new_registry)
        self.assertEqual(raised.exception.code, "provenance-path-unmappable")
        self.assertEqual(self.workspace.revision, 2)
        self.assertEqual(self.workspace.registry.revision, self.registry.revision)
        # A failed candidate is never staged, so the old schema remains writable.
        self.assertIsNone(self.workspace.rebase_status())
        self.assertFalse(self.workspace.rebasing)
        self.workspace.apply("after", [Layer.create("after", 2, [config_map()])])
        self.assertEqual(self.workspace.revision, 3)

    def test_publish_and_explain_work_after_commit(self):
        import tempfile
        from pathlib import Path
        self.workspace.rebase("rb-1", self.new_registry)
        self.workspace.rebase_commit("rb-1")
        with tempfile.TemporaryDirectory() as directory:
            receipt, publication = self.workspace.publish("pub", Path(directory) / "bundle.json")
        self.assertEqual(receipt.revision, 1)
        self.assertIsNotNone(self.workspace.explain("apps/v1|Deployment|demo|web", "/spec/template/spec/containers/[0]/image"))

    def test_candidate_preview_is_available_without_switching(self):
        self.workspace.rebase("rb-1", self.new_registry)
        candidate = self.workspace.candidate_preview()
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate.schema_revision, self.new_registry.revision)
        self.assertEqual(self.workspace.preview().schema_revision, self.registry.revision)

    def test_service_facade_exposes_rebase(self):
        from schemashuttle.service import SchemaShuttleService
        service = SchemaShuttleService(self.registry)
        workspace = service.create_workspace("svc")
        workspace.apply("base", [Layer.create("base", 0, [deployment(), config_map()])])
        staged = service.rebase("svc", "rb", self.new_registry)
        self.assertEqual(staged["status"]["state"], "candidate")
        receipt = service.rebase_commit("svc", "rb")
        self.assertEqual(receipt["result"]["new_schema_revision"], self.new_registry.revision)


if __name__ == "__main__":
    unittest.main()
