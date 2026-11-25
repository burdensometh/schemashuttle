import json
import tempfile
import unittest
from pathlib import Path

from schemashuttle.errors import DecodeError
from schemashuttle.input import ManifestLoader, read_legacy_layer_set


class InputTests(unittest.TestCase):
    def setUp(self):
        self.loader = ManifestLoader()

    def test_json_object(self):
        values = self.loader.decode('{"apiVersion":"v1","kind":"ConfigMap","metadata":{"name":"x"}}')
        self.assertEqual(values[0]["kind"], "ConfigMap")

    def test_json_array(self):
        values = self.loader.decode('[{"kind":"A"},{"kind":"B"}]')
        self.assertEqual([item["kind"] for item in values], ["A", "B"])

    def test_yaml_multi_document_and_types(self):
        text = """apiVersion: v1
kind: ConfigMap
metadata:
  name: first
data:
  quoted: "001"
  plain: 12
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: second
data:
  enabled: true
"""
        values = self.loader.decode(text, format_hint="yaml")
        self.assertEqual(len(values), 2)
        self.assertEqual(values[0]["data"], {"quoted": "001", "plain": 12})
        self.assertIs(values[1]["data"]["enabled"], True)

    def test_yaml_sequence_of_objects(self):
        text = """items:
  - name: a
    value: one
  - name: b
    nested:
      enabled: false
"""
        value = self.loader.decode(text, format_hint="yaml")[0]
        self.assertEqual(value["items"][1]["nested"], {"enabled": False})

    def test_yaml_rejects_duplicate_key(self):
        with self.assertRaises(DecodeError):
            self.loader.decode("name: a\nname: b\n", format_hint="yaml")

    def test_yaml_rejects_anchor(self):
        with self.assertRaises(DecodeError):
            self.loader.decode("name: &x value\n", format_hint="yaml")

    def test_legacy_layer_set(self):
        payload = {
            "format": "schemashuttle.layers/v1",
            "layers": [{"id": "base", "resources": [{"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "x"}}]}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            result = read_legacy_layer_set(path)
        self.assertEqual(result.layers[0].documents[0].resource_id.name, "x")


if __name__ == "__main__":
    unittest.main()

