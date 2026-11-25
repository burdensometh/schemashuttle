import unittest

from schemashuttle.compose import ComposeEngine, ConflictPolicy
from schemashuttle.errors import ComposeError
from schemashuttle.model import Layer
from schemashuttle.schema import builtin_registry

from tests.fixtures import config_map, deployment


class ComposeTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()
        self.engine = ComposeEngine(self.registry)

    def compose(self, *values):
        layers = [Layer.create(f"L{index}", index, [value]) for index, value in enumerate(values)]
        return self.engine.compose(layers)

    def test_map_and_scalar_merge(self):
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo", "labels": {"stage": "prod"}}, "spec": {"replicas": 5}}
        resource = self.compose(deployment(), patch).snapshot.resource("apps/v1|Deployment|demo|web")
        self.assertEqual(resource["spec"]["replicas"], 5)
        self.assertEqual(resource["metadata"]["labels"], {"app": "web", "stage": "prod"})

    def test_keyed_container_and_env_merge(self):
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"template": {"spec": {"containers": [{"name": "web", "image": "example/web:2", "env": [{"name": "MODE", "value": "fast"}, {"name": "REGION", "value": "east"}]}]}}}}
        resource = self.compose(deployment(), patch).snapshot.resource("apps/v1|Deployment|demo|web")
        containers = resource["spec"]["template"]["spec"]["containers"]
        self.assertEqual([item["name"] for item in containers], ["web", "metrics"])
        self.assertEqual(containers[0]["image"], "example/web:2")
        self.assertEqual(containers[0]["env"], [{"name": "MODE", "value": "fast"}, {"name": "DEBUG", "value": "0"}, {"name": "REGION", "value": "east"}])

    def test_composite_list_key_distinguishes_ports(self):
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"template": {"spec": {"containers": [{"name": "web", "ports": [{"name": "http", "containerPort": 8081}, {"name": "http", "containerPort": 8080, "protocol": "UDP"}]}]}}}}
        resource = self.compose(deployment(), patch).snapshot.resource("apps/v1|Deployment|demo|web")
        ports = resource["spec"]["template"]["spec"]["containers"][0]["ports"]
        self.assertEqual(len(ports), 2)
        self.assertEqual(ports[0]["protocol"], "UDP")

    def test_keyed_item_delete(self):
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"template": {"spec": {"containers": [{"name": "metrics", "$delete": True}]}}}}
        resource = self.compose(deployment(), patch).snapshot.resource("apps/v1|Deployment|demo|web")
        self.assertEqual([item["name"] for item in resource["spec"]["template"]["spec"]["containers"]], ["web"])

    def test_field_delete_and_nullable_null(self):
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo", "labels": {"app": {"$delete": True}}}, "spec": {"revisionHistoryLimit": None}}
        resource = self.compose(deployment(), patch).snapshot.resource("apps/v1|Deployment|demo|web")
        self.assertNotIn("app", resource["metadata"]["labels"])
        self.assertIsNone(resource["spec"]["revisionHistoryLimit"])

    def test_null_does_not_mean_delete(self):
        patch = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": None}}
        with self.assertRaises(ComposeError):
            self.compose(deployment(), patch)

    def test_atomic_layer_failure_rolls_back(self):
        base = self.engine.compose([Layer.create("base", 0, [deployment(), config_map()])]).snapshot
        invalid = deployment()
        invalid["spec"]["replicas"] = None
        layer = Layer.create("bad", 1, [invalid])
        with self.assertRaises(ComposeError):
            self.engine.compose([layer], base=base)
        self.assertEqual(base.resource("apps/v1|Deployment|demo|web")["spec"]["replicas"], 2)

    def test_peer_conflict(self):
        first = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 3}}
        second = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 4}}
        layers = [Layer.create("base", 0, [deployment()]), Layer.create("a", 1, [first], peer_group="prod"), Layer.create("b", 2, [second], peer_group="prod")]
        with self.assertRaises(ComposeError):
            self.engine.compose(layers)

    def test_later_wins_peer_policy_warns(self):
        engine = ComposeEngine(self.registry, ConflictPolicy(peer_write="later-wins"))
        first = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 3}}
        second = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web", "namespace": "demo"}, "spec": {"replicas": 4}}
        result = engine.compose([Layer.create("base", 0, [deployment()]), Layer.create("a", 1, [first], peer_group="prod"), Layer.create("b", 2, [second], peer_group="prod")])
        self.assertEqual(result.snapshot.resource("apps/v1|Deployment|demo|web")["spec"]["replicas"], 4)
        self.assertEqual(result.warnings[0]["code"], "peer-conflict")


if __name__ == "__main__":
    unittest.main()
