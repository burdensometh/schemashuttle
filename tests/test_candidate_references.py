import tempfile
import unittest
from pathlib import Path

from schemashuttle.errors import ReferenceError
from schemashuttle.model import Layer, ResourceId
from schemashuttle.references import build_reference_graph, validate_candidate_references
from schemashuttle.schema import ResourceSchema, ReferenceRule, FieldRule, SchemaRegistry, builtin_registry
from schemashuttle.service import Workspace

from tests.fixtures import config_map, deployment


def deployment_with_secret_reference(secret_name="absent-secret"):
    value = deployment()
    value["spec"]["template"]["spec"]["volumes"].append(
        {"name": "credentials", "secret": {"secretName": secret_name}}
    )
    return value


class CandidateReferenceTests(unittest.TestCase):
    def setUp(self):
        self.registry = SchemaRegistry.create([
            ResourceSchema(
                "example.io/v1", "Link",
                field_rules={"/target": FieldRule("string")},
                reference_rules={"/target": ReferenceRule(("Target",))},
            ),
            ResourceSchema("example.io/v1", "Target", field_rules={"/metadata/name": FieldRule("string")}),
        ])

    def workspace(self):
        workspace = Workspace("candidate", self.registry)
        workspace.apply("base", [Layer.create("base", 0, [self.target("one")])])
        return workspace

    @staticmethod
    def target(name, namespace="default"):
        return {"apiVersion": "example.io/v1", "kind": "Target", "metadata": {"name": name, "namespace": namespace}}

    @staticmethod
    def link(name="link", target_name="one"):
        return {"apiVersion": "example.io/v1", "kind": "Link", "metadata": {"name": name, "namespace": "default"}, "target": target_name}

    def test_plan_reports_changes_without_committing(self):
        workspace = self.workspace()
        before = workspace.snapshot()
        result = workspace.plan("plan", [Layer.create("link", 1, [self.link()])])
        self.assertTrue(result["accepted"])
        added = result["references"]["added"]
        self.assertEqual([(edge["source"], edge["path"], edge["targets"]) for edge in added], [
            ("example.io/v1|Link|default|link", "/target", ["example.io/v1|Target|default|one"]),
        ])
        after = workspace.snapshot()
        self.assertEqual(after.revision, before.revision)
        self.assertEqual(after.resources, before.resources)
        self.assertEqual(after.references, before.references)

    def test_required_dangling_candidate_rejects_whole_stack(self):
        workspace = self.workspace()
        before = workspace.snapshot()
        link = self.link(target_name="missing")
        with self.assertRaises(ReferenceError) as raised:
            workspace.apply("bad", [Layer.create("link", 1, [link])])
        details = raised.exception.details
        self.assertFalse(details["accepted"])
        self.assertTrue(details["failures"])
        after = workspace.snapshot()
        self.assertEqual(after.revision, before.revision)
        self.assertEqual(after.resources, before.resources)
        self.assertEqual(after.references, before.references)

    def test_optional_missing_only_reaches_receipt(self):
        workspace = Workspace("optional", SchemaRegistry.create([
            ResourceSchema(
                "example.io/v1", "Link",
                reference_rules={"/target": ReferenceRule(("Target",), optional=True)},
            )
        ]))
        receipt = workspace.apply("link", [Layer.create("link", 0, [self.link(target_name="absent")])])
        references = receipt.result["references"]
        self.assertTrue(references["accepted"])
        self.assertEqual(references["failures"], [])
        self.assertTrue(references["added"])
        self.assertEqual(len(references["optional_missing"]), 1)
        self.assertEqual(references["optional_missing"][0]["source"], "example.io/v1|Link|default|link")
        self.assertEqual(workspace.revision, 1)

    def test_same_stack_delete_then_recreate_uses_final_state(self):
        workspace = self.workspace()
        delete_target = {"apiVersion": "example.io/v1", "kind": "Target", "metadata": {"name": "one", "namespace": "default"}, "$delete": True}
        layers = [
            Layer.create("drop", 1, [delete_target]),
            Layer.create("restore", 2, [self.target("one")]),
            Layer.create("link", 3, [self.link()]),
        ]
        receipt = workspace.apply("swap", layers)
        self.assertEqual(receipt.revision, 4)
        graph = build_reference_graph(workspace.snapshot().resources, self.registry)
        graph.validate()
        self.assertEqual(workspace.snapshot().resource("example.io/v1|Link|default|link")["target"], "one")

    def test_delete_without_recreate_is_rejected_by_candidate(self):
        workspace = self.workspace()
        workspace.apply("link", [Layer.create("link", 1, [self.link()])])
        delete_target = {"apiVersion": "example.io/v1", "kind": "Target", "metadata": {"name": "one", "namespace": "default"}, "$delete": True}
        with self.assertRaises(ReferenceError):
            workspace.apply("drop", [Layer.create("drop", 2, [delete_target])])
        self.assertEqual(workspace.revision, 2)

    def test_retargeted_edge_is_reported(self):
        workspace = Workspace("retarget", self.registry)
        workspace.apply("base", [Layer.create("base", 0, [self.target("one"), self.target("two"), self.link()])])
        receipt = workspace.apply("move", [Layer.create("move", 1, [self.link(target_name="two")])])
        changes = receipt.result["references"]["retargeted"]
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["action"], "retargeted")
        self.assertEqual(changes[0]["before"]["targets"], ["example.io/v1|Target|default|one"])
        self.assertEqual(changes[0]["after"]["targets"], ["example.io/v1|Target|default|two"])

    def test_rename_operation_reports_reference_changes(self):
        workspace = self.workspace()
        workspace.apply("link", [Layer.create("link", 1, [self.link()])])
        receipt = workspace.rename("rename", ResourceId("example.io/v1", "Target", "default", "one"), "uno")
        report = receipt.result["references"]
        self.assertTrue(report["accepted"])
        self.assertEqual(len(report["retargeted"]), 1)
        self.assertEqual(report["retargeted"][0]["after"]["targets"], ["example.io/v1|Target|default|uno"])
        self.assertEqual(workspace.snapshot().resource("example.io/v1|Link|default|link")["target"], "uno")

    def test_removed_edge_is_reported(self):
        workspace = Workspace("remove", self.registry)
        workspace.apply("base", [Layer.create("base", 0, [self.target("one"), self.link()])])
        # Drop the Link entirely; its edge must disappear from the committed graph.
        drop = {"apiVersion": "example.io/v1", "kind": "Link", "metadata": {"name": "link", "namespace": "default"}, "$delete": True}
        receipt = workspace.apply("drop", [Layer.create("drop", 1, [drop])])
        self.assertEqual(len(receipt.result["references"]["removed"]), 1)
        self.assertEqual(receipt.result["references"]["removed"][0]["source"], "example.io/v1|Link|default|link")
        graph = build_reference_graph(workspace.snapshot().resources, self.registry)
        graph.validate()
        self.assertEqual(graph.as_list(), [])

    def test_ambiguous_candidate_is_rejected(self):
        ambiguous_registry = SchemaRegistry.create([
            ResourceSchema(
                "example.io/v1", "Link",
                reference_rules={"/target": ReferenceRule(("Target",))},
            ),
            ResourceSchema("example.io/v1", "Target"),
        ])
        link = {"apiVersion": "example.io/v1", "kind": "Link", "metadata": {"name": "link", "namespace": "default"}, "target": "one"}
        first = {"apiVersion": "example.io/v1", "kind": "Target", "metadata": {"name": "one", "namespace": "default"}}
        second = {"apiVersion": "example.io/v2", "kind": "Target", "metadata": {"name": "one", "namespace": "default"}}
        report = validate_candidate_references({}, {link["apiVersion"] + "|Link|default|link": link,
                                                    "example.io/v1|Target|default|one": first,
                                                    "example.io/v2|Target|default|one": second}, ambiguous_registry)
        self.assertFalse(report.accepted)
        self.assertEqual(report.failures[0]["status"], "ambiguous")

    def test_plan_reports_failing_candidate_without_raising_or_committing(self):
        workspace = self.workspace()
        before = workspace.snapshot()
        result = workspace.plan("plan-bad", [Layer.create("link", 1, [self.link(target_name="missing")])])
        self.assertFalse(result["accepted"])
        self.assertTrue(result["references"]["failures"])
        after = workspace.snapshot()
        self.assertEqual((after.revision, after.resources, after.references), (before.revision, before.resources, before.references))
        # The same operation may still be applied later once the input is valid.
        receipt = workspace.apply("plan-bad", [Layer.create("link", 1, [self.link()])])
        self.assertEqual(receipt.revision, 2)

    def test_failed_candidate_does_not_affect_later_apply_or_publish(self):
        workspace = self.workspace()
        with self.assertRaises(ReferenceError):
            workspace.apply("bad", [Layer.create("link", 1, [self.link(target_name="missing")])])
        workspace.apply("good", [Layer.create("good", 2, [self.link(target_name="one")])])
        self.assertEqual(workspace.revision, 2)
        with tempfile.TemporaryDirectory() as directory:
            _, publication = workspace.publish("publish", Path(directory) / "bundle.json")
        self.assertEqual(publication.reference_count, 1)


class BuiltinCandidateTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()
        self.workspace = Workspace("builtin", self.registry)
        self.workspace.apply("base", [Layer.create("base", 0, [deployment(), config_map()])])

    def test_optional_reference_missing_is_accepted_and_receipted(self):
        layer = Layer.create("mount", 1, [deployment_with_secret_reference("not-created")])
        receipt = self.workspace.apply("mount", [layer])
        references = receipt.result["references"]
        self.assertTrue(references["accepted"])
        self.assertEqual(references["failures"], [])
        self.assertEqual(len(references["optional_missing"]), 1)
        self.assertEqual(references["optional_missing"][0]["name"], "not-created")

    def test_optional_target_removed_within_stack_is_accepted(self):
        secret_value = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "cred", "namespace": "demo"}, "data": {"token": "x"}}
        self.workspace.apply("cred", [Layer.create("cred", 1, [secret_value]), Layer.create("mount", 2, [deployment_with_secret_reference("cred")])])
        delete_secret = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "cred", "namespace": "demo"}, "$delete": True}
        receipt = self.workspace.apply("drop", [Layer.create("drop", 3, [delete_secret])])
        references = receipt.result["references"]
        self.assertTrue(references["accepted"])
        self.assertEqual(len(references["optional_missing"]), 1)
        self.assertEqual(references["optional_missing"][0]["status"], "optional-missing")

    def test_required_configmap_removal_with_mount_is_rejected(self):
        delete_config = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "web-config", "namespace": "demo"}, "$delete": True}
        with self.assertRaises(ReferenceError):
            self.workspace.apply("drop-config", [Layer.create("drop", 1, [delete_config])])
        self.assertEqual(self.workspace.revision, 1)


if __name__ == "__main__":
    unittest.main()
