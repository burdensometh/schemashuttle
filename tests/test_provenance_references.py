import unittest

from schemashuttle.compose import ComposeEngine
from schemashuttle.errors import ReferenceError
from schemashuttle.model import Layer, ResourceId, SourceRef
from schemashuttle.provenance import OriginJournal
from schemashuttle.references import build_reference_graph, rename_resource
from schemashuttle.schema import builtin_registry

from tests.fixtures import config_map, deployment, secret


class ProvenanceReferenceTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()

    def result(self):
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 4, "template": {"spec": {"containers": [{"name": "web", "env": [{"name": "MODE", "value": "fast"}]}]}}}}
        return ComposeEngine(self.registry).compose([Layer.create("base", 0, [deployment(), config_map(), secret()]), Layer.create("prod", 1, [patch])])

    def test_winner_and_shadow_history(self):
        result = self.result()
        identity = "apps/v1|Deployment|demo|web"
        record = result.journal.explain(identity, "/spec/replicas")
        self.assertEqual(record["winner"]["source"]["source_id"], "prod")
        self.assertEqual(record["history"][0]["source"]["source_id"], "base")

    def test_keyed_item_origin(self):
        result = self.result()
        identity = "apps/v1|Deployment|demo|web"
        record = result.journal.explain(identity, "/spec/template/spec/containers/[web]/env/[MODE]/value")
        self.assertEqual(record["winner"]["value"], "fast")

    def test_deleted_origin_is_tombstoned(self):
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"template": {"spec": {"containers": [{"name": "metrics", "$delete": True}]}}}}
        result = ComposeEngine(self.registry).compose([Layer.create("base", 0, [deployment()]), Layer.create("trim", 1, [patch])])
        record = result.journal.explain("apps/v1|Deployment|demo|web", "/spec/template/spec/containers/[metrics]/image")
        self.assertTrue(record["deleted"])
        self.assertEqual(record["winner"]["action"], "delete")

    def test_sensitive_origin_redacts_value(self):
        result = self.result()
        record = result.journal.explain("v1|Secret|demo|web-secret", "/data/token")
        self.assertEqual(record["winner"]["value"], "<redacted>")

    def test_reference_graph_resolves_typed_target(self):
        result = self.result()
        graph = build_reference_graph(result.snapshot.resources, self.registry)
        graph.validate()
        edge = next(edge for edge in graph.edges if edge.name == "web-config")
        self.assertEqual(edge.status, "resolved")
        self.assertEqual(edge.targets, ("v1|ConfigMap|demo|web-config",))

    def test_dangling_reference_rejected(self):
        result = ComposeEngine(self.registry).compose([Layer.create("base", 0, [deployment()])])
        graph = build_reference_graph(result.snapshot.resources, self.registry)
        with self.assertRaises(ReferenceError):
            graph.validate()

    def test_typed_rename_propagates_reference(self):
        result = self.result()
        source = SourceRef("rename", 2)
        resources, journal = rename_resource(
            result.snapshot.resources, self.registry, result.journal,
            ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings", source,
            operation_id="rename-1",
        )
        deployment_value = resources["apps/v1|Deployment|demo|web"]
        self.assertEqual(deployment_value["spec"]["template"]["spec"]["volumes"][0]["configMap"]["name"], "web-settings")
        record = journal.explain("apps/v1|Deployment|demo|web", "/spec/template/spec/volumes/[0]/configMap/name")
        self.assertEqual(record["winner"]["action"], "derived-rename")
        self.assertEqual(record["winner"]["derived_from"], "v1|ConfigMap|demo|web-config")
        self.assertEqual(record["winner"]["operation_id"], "rename-1")

    def test_rename_moves_all_surviving_origins_to_new_identity(self):
        result = self.result()
        source = SourceRef("rename", 2)
        resources, journal = rename_resource(
            result.snapshot.resources, self.registry, result.journal,
            ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings", source,
            operation_id="rename-1",
        )
        new_key = "v1|ConfigMap|demo|web-settings"
        old_key = "v1|ConfigMap|demo|web-config"
        for path in ("/apiVersion", "/kind", "/metadata/namespace", "/data/mode"):
            record = journal.explain(new_key, path)
            self.assertIsNotNone(record, path)
            self.assertEqual(record["winner"]["action"], "set")
            self.assertEqual(record["winner"]["source"]["source_id"], "base")
            self.assertEqual(record["winner"]["value"], result.journal.explain(old_key, path)["winner"]["value"])
        self.assertEqual(resources[new_key]["data"], {"mode": "safe"})

    def test_rename_leaves_old_identity_as_traceable_migration_only(self):
        result = self.result()
        resources, journal = rename_resource(
            result.snapshot.resources, self.registry, result.journal,
            ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings", SourceRef("rename", 2),
            operation_id="rename-1",
        )
        old_key = "v1|ConfigMap|demo|web-config"
        new_key = "v1|ConfigMap|demo|web-settings"
        self.assertEqual(list(journal.live_records(old_key)), [])
        traces = list(journal.all_records(old_key))
        self.assertTrue(traces)
        for trace in traces:
            self.assertTrue(trace.deleted)
            self.assertEqual(trace.winner.action, "rename-source")
            self.assertEqual(trace.winner.derived_from, new_key)
            self.assertEqual(trace.winner.reason, f"migrated to {new_key}")
            self.assertEqual(trace.winner.operation_id, "rename-1")

    def test_derived_reference_records_original_source_and_operation(self):
        result = self.result()
        source = SourceRef("rename", 2)
        resources, journal = rename_resource(
            result.snapshot.resources, self.registry, result.journal,
            ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings", source,
            operation_id="rename-1",
        )
        deployment = "apps/v1|Deployment|demo|web"
        path = "/spec/template/spec/volumes/[0]/configMap/name"
        record = journal.explain(deployment, path)
        self.assertEqual(record["winner"]["operation_id"], "rename-1")
        self.assertEqual(record["winner"]["derived_from"], "v1|ConfigMap|demo|web-config")
        self.assertEqual(record["winner"]["value"], "web-settings")
        # The original source of the reference value survives as shadow history.
        self.assertEqual([item["source"]["source_id"] for item in record["history"]], ["base"])
        # The journal's keyed-list path agrees with the numeric reference path.
        keyed = journal.explain(deployment, "/spec/template/spec/volumes/[settings]/configMap/name")
        self.assertEqual(keyed["winner"]["value"], "web-settings")
        self.assertEqual(keyed["winner"]["operation_id"], "rename-1")

    def test_rename_carries_sensitive_redaction(self):
        result = self.result()
        _, journal = rename_resource(
            result.snapshot.resources, self.registry, result.journal,
            ResourceId("v1", "Secret", "demo", "web-secret"), "web-token", SourceRef("rename", 2),
            operation_id="rename-1",
        )
        new_key = "v1|Secret|demo|web-token"
        self.assertTrue(journal.explain(new_key, "/data/token")["sensitive"])
        self.assertEqual(journal.explain(new_key, "/data/token")["winner"]["value"], "<redacted>")

    def test_rename_retry_does_not_append_history(self):
        result = self.result()
        resources, journal = rename_resource(
            result.snapshot.resources, self.registry, result.journal,
            ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings", SourceRef("rename", 2),
            operation_id="rename-1",
        )
        before = journal.as_dict()
        _, again = rename_resource(
            resources, self.registry, journal,
            ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings", SourceRef("rename", 2),
            operation_id="rename-1",
        )
        self.assertEqual(again.as_dict(), before)
        new_key = "v1|ConfigMap|demo|web-settings"
        self.assertEqual(journal.explain(new_key, "/data/mode")["history"], [])

    def test_rename_collision_leaves_every_layer_untouched(self):
        result = self.result()
        resources = dict(result.snapshot.resources)
        clash = config_map()
        clash["metadata"] = {"name": "web-other", "namespace": "demo"}
        resources["v1|ConfigMap|demo|web-other"] = clash
        original_journal = result.journal.as_dict()
        with self.assertRaises(ReferenceError) as caught:
            rename_resource(
                resources, self.registry, result.journal,
                ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-other", SourceRef("rename", 2),
                operation_id="rename-1",
            )
        self.assertEqual(caught.exception.code, "rename-collision")
        self.assertEqual(result.journal.as_dict(), original_journal)
        self.assertIn("v1|ConfigMap|demo|web-config", resources)

    def test_rename_reference_failure_leaves_every_layer_untouched(self):
        result = self.result()
        # A same-kind resource at the new name would be a collision; instead add a
        # non-optional dangling reference so post-rename resolution fails.
        broken = deployment()
        broken["metadata"] = {"name": "web-two", "namespace": "demo"}
        broken["spec"]["template"]["spec"]["volumes"][0]["configMap"]["name"] = "missing-config"
        resources = dict(result.snapshot.resources)
        resources["apps/v1|Deployment|demo|web-two"] = broken
        original_journal = result.journal.as_dict()
        with self.assertRaises(ReferenceError) as caught:
            rename_resource(
                resources, self.registry, result.journal,
                ResourceId("v1", "ConfigMap", "demo", "web-config"), "web-settings", SourceRef("rename", 2),
                operation_id="rename-1",
            )
        self.assertEqual(caught.exception.code, "invalid-reference-graph")
        self.assertEqual(result.journal.as_dict(), original_journal)
        self.assertIn("v1|ConfigMap|demo|web-config", resources)


if __name__ == "__main__":
    unittest.main()

