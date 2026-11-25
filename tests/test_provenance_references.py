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


if __name__ == "__main__":
    unittest.main()

