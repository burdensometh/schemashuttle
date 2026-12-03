import json
import unittest

from schemashuttle.compose import ComposeEngine
from schemashuttle.errors import DecodeError
from schemashuttle.input import ManifestLoader
from schemashuttle.model import Layer
from schemashuttle.schema import FieldRule, ListRule, ResourceSchema, SchemaRegistry, builtin_registry

from tests.fixtures import deployment


DEPLOYMENT_HEADER = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: web
  namespace: demo
"""


def custom_registry() -> SchemaRegistry:
    schema = ResourceSchema(
        "v1", "Thing",
        list_rules={"/spec/ports": ListRule("keyed", ("name", "port"))},
        field_rules={
            "/spec/replicas": FieldRule("integer"),
            "/spec/revisionHistoryLimit": FieldRule("integer", nullable=True),
            "/spec/rate": FieldRule("number"),
            "/spec/enabled": FieldRule("boolean"),
            "/spec/ports/[*/port": FieldRule("integer"),
            "/spec/ports/[*/host": FieldRule("string"),
        },
    )
    return SchemaRegistry.create([schema])


def _emit_scalar(value) -> str:
    # Strings are always quoted so the YAML lexer keeps them strings, matching
    # the JSON document exactly (for example "0" must not become 0).
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    return json.dumps(value, ensure_ascii=False)


def _emit_entries(entries, indent: int) -> str:
    """Render a sequence; item dictionaries align their keys under the dash."""
    pad = " " * indent
    out: list[str] = []
    for item in entries:
        if isinstance(item, dict):
            for position, (key, child) in enumerate(item.items()):
                prefix = pad + ("- " if position == 0 else "  ")
                if isinstance(child, dict):
                    out.append(f"{prefix}{key}:")
                    out.append(_emit_mapping(child, indent + 4))
                elif isinstance(child, list):
                    out.append(f"{prefix}{key}:")
                    out.append(_emit_entries(child, indent + 4))
                else:
                    out.append(f"{prefix}{key}: {_emit_scalar(child)}")
        elif isinstance(item, list):
            out.append(f"{pad}-")
            out.append(_emit_entries(item, indent + 2))
        else:
            out.append(f"{pad}- {_emit_scalar(item)}")
    return "\n".join(out)


def _emit_mapping(value, indent: int) -> str:
    pad = " " * indent
    out: list[str] = []
    for key, child in value.items():
        if isinstance(child, dict):
            out.append(f"{pad}{key}:")
            out.append(_emit_mapping(child, indent + 2))
        elif isinstance(child, list):
            out.append(f"{pad}{key}:")
            out.append(_emit_entries(child, indent + 2))
        else:
            out.append(f"{pad}{key}: {_emit_scalar(child)}")
    return "\n".join(out)


def _emit_yaml(value) -> str:
    return _emit_mapping(value, 0) + "\n"


class SchemaDecodeTests(unittest.TestCase):
    def setUp(self):
        self.registry = builtin_registry()
        self.loader = ManifestLoader(self.registry)

    def decode_yaml(self, body, *, source_id="layer.yaml"):
        return self.loader.decode(body, format_hint="yaml", source_id=source_id)

    def decode_json(self, body, *, source_id="layer.json"):
        return self.loader.decode(body, format_hint="json", source_id=source_id)

    # --- quoted scalars stay strings ------------------------------------

    def test_quoted_scalar_kept_as_string_at_integer_field(self):
        text = DEPLOYMENT_HEADER + "spec:\n  replicas: \"8080\"\n"
        with self.assertRaises(DecodeError) as caught:
            self.decode_yaml(text)
        details = caught.exception.details
        self.assertEqual(caught.exception.code, "wrong-type")
        self.assertEqual(details["path"], "/spec/replicas")
        self.assertTrue(details["quoted"])
        self.assertEqual(details["style"], "double-quoted")
        self.assertEqual(details["actual"], "string")
        self.assertEqual(details["expected"], "integer")
        self.assertEqual(details["line"], 7)
        self.assertEqual(details["document"], 0)
        self.assertEqual(details["source"], "layer.yaml")

    def test_single_quoted_scalar_also_stays_string(self):
        text = DEPLOYMENT_HEADER + "spec:\n  replicas: '8080'\n"
        with self.assertRaises(DecodeError) as caught:
            self.decode_yaml(text)
        self.assertEqual(caught.exception.details["style"], "single-quoted")

    def test_plain_leading_zero_port_is_locatable_type_error(self):
        text = DEPLOYMENT_HEADER + "spec:\n  replicas: 080\n"
        with self.assertRaises(DecodeError) as caught:
            self.decode_yaml(text)
        details = caught.exception.details
        self.assertEqual(caught.exception.code, "wrong-type")
        self.assertEqual(details["path"], "/spec/replicas")
        self.assertFalse(details["quoted"])
        self.assertEqual(details["line"], 7)
        self.assertIn("column", details)

    def test_leading_zero_service_port_as_merge_key_is_located(self):
        # The motivating case: a leading-zero port parses as a string and then
        # fails the integer merge-key field with an exact source location.
        text = (
            "apiVersion: v1\nkind: Service\nmetadata:\n  name: svc\n"
            "spec:\n  ports:\n    - name: http\n      port: 080\n"
        )
        with self.assertRaises(DecodeError) as caught:
            self.decode_yaml(text, source_id="svc.yaml")
        details = caught.exception.details
        self.assertEqual(details["path"], "/spec/ports/[http,080]/port")
        self.assertEqual(details["source"], "svc.yaml")
        self.assertEqual(details["line"], 8)
        self.assertFalse(details["quoted"])

    def test_deployment_quoted_container_port_is_rejected(self):
        text = (
            DEPLOYMENT_HEADER
            + "spec:\n  template:\n    spec:\n      containers:\n"
            + "        - name: web\n          image: x\n          ports:\n"
            + "            - name: http\n              containerPort: \"8080\"\n"
        )
        with self.assertRaises(DecodeError) as caught:
            self.decode_yaml(text)
        details = caught.exception.details
        self.assertEqual(
            details["path"],
            "/spec/template/spec/containers/[web]/ports/[http,8080]/containerPort",
        )
        self.assertTrue(details["quoted"])

    def test_quoted_string_at_string_field_is_accepted(self):
        text = (
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: cm\n"
            "data:\n  port: \"0080\"\n"
        )
        value = self.decode_yaml(text)[0]
        self.assertEqual(value["data"]["port"], "0080")
        self.assertIsInstance(value["data"]["port"], str)

    # --- explicit null only at nullable fields ---------------------------

    def test_explicit_null_accepted_at_nullable_field(self):
        text = DEPLOYMENT_HEADER + "spec:\n  revisionHistoryLimit: null\n"
        value = self.decode_yaml(text)[0]
        self.assertIsNone(value["spec"]["revisionHistoryLimit"])

    def test_explicit_null_rejected_at_non_nullable_field(self):
        text = DEPLOYMENT_HEADER + "spec:\n  replicas: null\n"
        with self.assertRaises(DecodeError) as caught:
            self.decode_yaml(text)
        self.assertEqual(caught.exception.code, "null-not-allowed")
        self.assertEqual(caught.exception.details["path"], "/spec/replicas")

    def test_tilde_and_empty_value_treated_as_explicit_null(self):
        for scalar in ("~", ""):
            text = DEPLOYMENT_HEADER + "spec:\n  replicas: " + scalar + "\n"
            with self.assertRaises(DecodeError) as caught:
                self.decode_yaml(text)
            self.assertEqual(caught.exception.code, "null-not-allowed", scalar)

    def test_quoted_null_word_is_a_string_not_null(self):
        # The nullable field accepts null; a quoted "null" must instead fail as
        # a string/type mismatch, proving quoting dominates the null keyword.
        text = DEPLOYMENT_HEADER + "spec:\n  revisionHistoryLimit: \"null\"\n"
        with self.assertRaises(DecodeError) as caught:
            self.decode_yaml(text)
        self.assertEqual(caught.exception.code, "wrong-type")
        self.assertTrue(caught.exception.details["quoted"])

    def test_json_null_respects_nullability_too(self):
        body = '{"apiVersion":"apps/v1","kind":"Deployment","metadata":{"name":"web"},"spec":{"replicas":null}}'
        with self.assertRaises(DecodeError) as caught:
            self.decode_json(body)
        self.assertEqual(caught.exception.code, "null-not-allowed")
        self.assertEqual(caught.exception.details["path"], "/spec/replicas")
        self.assertEqual(caught.exception.details["document"], 0)

    # --- numeric overflow ------------------------------------------------

    def test_integer_overflow_rejected_with_path(self):
        body = '{"apiVersion":"apps/v1","kind":"Deployment","metadata":{"name":"web"},"spec":{"replicas":9223372036854775808}}'
        with self.assertRaises(DecodeError) as caught:
            self.decode_json(body)
        self.assertEqual(caught.exception.code, "numeric-overflow")
        self.assertEqual(caught.exception.details["path"], "/spec/replicas")
        self.assertEqual(caught.exception.details["maximum"], 2**63 - 1)

    def test_boundary_integer_accepted(self):
        body = '{"apiVersion":"apps/v1","kind":"Deployment","metadata":{"name":"web"},"spec":{"replicas":9223372036854775807}}'
        value = self.decode_json(body)[0]
        self.assertEqual(value["spec"]["replicas"], 2**63 - 1)

    def test_yaml_overflow_uses_source_location(self):
        text = DEPLOYMENT_HEADER + "spec:\n  replicas: -9223372036854775809\n"
        with self.assertRaises(DecodeError) as caught:
            self.decode_yaml(text)
        self.assertEqual(caught.exception.code, "numeric-overflow")
        self.assertEqual(caught.exception.details["line"], 7)

    # --- keyed merge key typing ------------------------------------------

    def test_keyed_item_missing_merge_key_is_located(self):
        text = (
            DEPLOYMENT_HEADER
            + "spec:\n  template:\n    spec:\n      containers:\n        - image: example/x:1\n"
        )
        with self.assertRaises(DecodeError) as caught:
            self.decode_yaml(text)
        self.assertEqual(caught.exception.code, "missing-list-key")
        self.assertEqual(
            caught.exception.details["path"],
            "/spec/template/spec/containers/[0]",
        )
        self.assertEqual(caught.exception.details["keys"], ["name"])

    def test_keyed_item_duplicate_merge_key_is_located(self):
        text = (
            DEPLOYMENT_HEADER
            + "spec:\n  template:\n    spec:\n      containers:\n"
            + "        - name: web\n          image: a\n        - name: web\n          image: b\n"
        )
        with self.assertRaises(DecodeError) as caught:
            self.decode_yaml(text)
        self.assertEqual(caught.exception.code, "duplicate-list-key")
        self.assertEqual(
            caught.exception.details["path"],
            "/spec/template/spec/containers/[web]",
        )

    def test_keyed_merge_key_null_rejected_at_key_path(self):
        loader = ManifestLoader(custom_registry())
        text = (
            "apiVersion: v1\nkind: Thing\nmetadata:\n  name: t\n"
            "spec:\n  ports:\n    - name: http\n      port: 80\n"
            "    - name: null\n      port: 81\n"
        )
        with self.assertRaises(DecodeError) as caught:
            loader.decode(text, format_hint="yaml", source_id="t.yaml")
        self.assertEqual(caught.exception.code, "null-not-allowed")
        self.assertEqual(
            caught.exception.details["path"],
            "/spec/ports/[null,81]/name",
        )

    def test_keyed_merge_field_wrong_type_uses_schema_path(self):
        loader = ManifestLoader(custom_registry())
        text = (
            "apiVersion: v1\nkind: Thing\nmetadata:\n  name: t\n"
            "spec:\n  ports:\n    - name: http\n      port: \"8080\"\n"
        )
        with self.assertRaises(DecodeError) as caught:
            loader.decode(text, format_hint="yaml", source_id="t.yaml")
        self.assertEqual(caught.exception.code, "wrong-type")
        self.assertEqual(
            caught.exception.details["path"],
            "/spec/ports/[http,8080]/port",
        )
        self.assertTrue(caught.exception.details["quoted"])

    def test_nested_wrong_type_reports_full_path_and_line(self):
        loader = ManifestLoader(custom_registry())
        text = (
            "apiVersion: v1\nkind: Thing\nmetadata:\n  name: t\n"
            "spec:\n  ports:\n    - name: http\n      port: 80\n      host: 9\n"
        )
        with self.assertRaises(DecodeError) as caught:
            loader.decode(text, format_hint="yaml", source_id="t.yaml")
        self.assertEqual(caught.exception.code, "wrong-type")
        self.assertEqual(
            caught.exception.details["path"],
            "/spec/ports/[http,80]/host",
        )
        self.assertEqual(caught.exception.details["line"], 9)

    # --- multi-document atomicity ----------------------------------------

    def test_any_failing_document_aborts_the_whole_source(self):
        text = (
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: good\n---\n"
            + DEPLOYMENT_HEADER + "spec:\n  replicas: null\n"
        )
        with self.assertRaises(DecodeError) as caught:
            self.decode_yaml(text)
        self.assertEqual(caught.exception.details["document"], 1)
        # Nothing is returned: the caller cannot build even the good document.
        self.assertFalse(hasattr(caught.exception, "partial"))

    def test_load_layer_creates_nothing_when_a_document_fails(self):
        import tempfile
        from pathlib import Path
        from schemashuttle.input import load_layer

        text = (
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: good\n---\n"
            + DEPLOYMENT_HEADER + "spec:\n  replicas: null\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "010-bad.yaml"
            path.write_text(text, encoding="utf-8")
            with self.assertRaises(DecodeError):
                load_layer(path, 0, registry=self.registry)

    # --- JSON / YAML parity ----------------------------------------------

    def test_json_and_yaml_equal_values_compose_identically(self):
        resource = deployment()
        yaml_text = _emit_yaml(resource)
        # Round-trip through the YAML loader first: JSON and YAML must decode
        # to byte-identical structures before composition even runs.
        yaml_doc = self.decode_yaml(yaml_text, source_id="same")[0]
        self.assertEqual(yaml_doc, resource)

        json_layer = Layer.create("same", 0, [resource])
        yaml_layer = Layer.create("same", 0, [yaml_doc])
        engine = ComposeEngine(self.registry)
        json_result = engine.compose([json_layer])
        yaml_result = engine.compose([yaml_layer])
        self.assertEqual(
            json_result.snapshot.resources,
            yaml_result.snapshot.resources,
        )
        # Equal source ids/digests make the provenance summaries comparable;
        # the same composed values must produce the same origin records.
        self.assertEqual(
            json_result.snapshot.provenance,
            yaml_result.snapshot.provenance,
        )

    def test_exponent_float_parity_between_formats(self):
        loader = ManifestLoader(custom_registry())
        yaml_doc = loader.decode(
            "apiVersion: v1\nkind: Thing\nmetadata:\n  name: t\nspec:\n  rate: 1e3\n",
            format_hint="yaml",
        )[0]
        json_doc = loader.decode(
            '{"apiVersion":"v1","kind":"Thing","metadata":{"name":"t"},"spec":{"rate":1000.0}}',
            format_hint="json",
        )[0]
        self.assertEqual(yaml_doc["spec"]["rate"], json_doc["spec"]["rate"])
        self.assertEqual(yaml_doc["spec"]["rate"], 1000.0)

    def test_boolean_and_keyword_parity(self):
        loader = ManifestLoader(custom_registry())
        yaml_doc = loader.decode(
            "apiVersion: v1\nkind: Thing\nmetadata:\n  name: t\nspec:\n  enabled: true\n",
            format_hint="yaml",
        )[0]
        json_doc = loader.decode(
            '{"apiVersion":"v1","kind":"Thing","metadata":{"name":"t"},"spec":{"enabled":true}}',
            format_hint="json",
        )[0]
        self.assertIs(yaml_doc["spec"]["enabled"], True)
        self.assertEqual(yaml_doc, json_doc)

    def test_json_type_error_includes_document_and_path_without_line(self):
        body = (
            '[{"apiVersion":"apps/v1","kind":"Deployment","metadata":{"name":"a"},"spec":{"replicas":1}},'
            '{"apiVersion":"apps/v1","kind":"Deployment","metadata":{"name":"b"},"spec":{"replicas":"x"}}]'
        )
        with self.assertRaises(DecodeError) as caught:
            self.decode_json(body)
        details = caught.exception.details
        self.assertEqual(details["document"], 1)
        self.assertEqual(details["path"], "/spec/replicas")
        self.assertNotIn("line", details)

    # --- unknown kinds stay permissive -----------------------------------

    def test_unknown_kind_uses_permissive_default_schema(self):
        text = "apiVersion: custom.io/v1\nkind: Widget\nmetadata:\n  name: w\nspec:\n  anything: 080\n"
        value = self.decode_yaml(text)[0]
        # No registered schema: plain leading-zero remains a string, no failure.
        self.assertEqual(value["spec"]["anything"], "080")

    def test_delete_marker_passes_through_decode(self):
        text = (
            DEPLOYMENT_HEADER
            + "spec:\n  template:\n    spec:\n      containers:\n        - name: metrics\n          $delete: true\n"
        )
        value = self.decode_yaml(text)[0]
        self.assertTrue(value["spec"]["template"]["spec"]["containers"][0]["$delete"])

    def test_delete_marker_on_scalar_field_bypasses_type_check(self):
        text = DEPLOYMENT_HEADER + "spec:\n  replicas:\n    $delete: true\n"
        value = self.decode_yaml(text)[0]
        self.assertEqual(value["spec"]["replicas"], {"$delete": True})


if __name__ == "__main__":
    unittest.main()
