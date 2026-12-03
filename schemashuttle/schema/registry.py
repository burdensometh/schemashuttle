"""Immutable schema registry and built-in deployment schemas."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Iterable, Mapping

from ..errors import SchemaError
from ..model import ResourceId, canonical_json
from .model import FieldRule, KeyVersion, ListRule, ReferenceRule, ResourceSchema
from .evolution import evolution_for


@dataclass(frozen=True)
class SchemaRegistry:
    _schemas: Mapping[str, ResourceSchema]
    revision: str

    @classmethod
    def create(cls, schemas: Iterable[ResourceSchema]) -> "SchemaRegistry":
        values: dict[str, ResourceSchema] = {}
        for schema in schemas:
            if schema.identity in values:
                raise SchemaError("duplicate-schema", "schema identity is registered twice", {"identity": schema.identity})
            values[schema.identity] = schema
        payload = {key: value.as_dict() for key, value in sorted(values.items())}
        return cls(values, sha256(canonical_json(payload)).hexdigest())

    def get(self, api_version: str, kind: str) -> ResourceSchema:
        identity = f"{api_version}|{kind}"
        schema = self._schemas.get(identity)
        if schema is None:
            schema = ResourceSchema(api_version, kind)
        return schema

    def for_resource(self, resource: Mapping[str, Any]) -> ResourceSchema:
        return self.get(str(resource.get("apiVersion", "")), str(resource.get("kind", "")))

    def with_schema(self, schema: ResourceSchema) -> "SchemaRegistry":
        values = dict(self._schemas)
        values[schema.identity] = schema
        return SchemaRegistry.create(values.values())

    def as_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "schemas": {key: value.as_dict() for key, value in sorted(self._schemas.items())},
        }

    def validate_resource(self, resource: Mapping[str, Any]) -> None:
        identity = ResourceId.from_document(resource)
        if not identity.api_version or not identity.kind or not identity.name:
            raise SchemaError("invalid-identity", "resource requires apiVersion, kind and metadata.name", {"resource": identity.as_dict()})
        schema = self.for_resource(resource)
        self._validate_node(schema, "", resource)

    def _validate_node(self, schema: ResourceSchema, path: str, value: Any) -> None:
        field_rule = schema.field_rule(path)
        if value is None:
            if path and not field_rule.nullable:
                raise SchemaError("null-not-allowed", "field is not nullable", {"path": path})
            return
        if field_rule.value_type != "any":
            matches = {
                "string": isinstance(value, str),
                "integer": isinstance(value, int) and not isinstance(value, bool),
                "number": isinstance(value, (int, float)) and not isinstance(value, bool),
                "boolean": isinstance(value, bool),
                "object": isinstance(value, dict),
                "array": isinstance(value, list),
            }.get(field_rule.value_type, True)
            if not matches:
                raise SchemaError("wrong-type", "field value has the wrong type", {"path": path, "expected": field_rule.value_type})
        if isinstance(value, dict):
            if value.get("$delete") is True:
                return
            for key, child in value.items():
                if key == "$delete":
                    continue
                self._validate_node(schema, f"{path}/{key}", child)
        elif isinstance(value, list):
            rule = schema.list_rule(path)
            seen: set[tuple[str, tuple[Any, ...]]] = set()
            evolution = evolution_for(rule, path)
            for index, child in enumerate(value):
                if rule.mode == "keyed":
                    if not isinstance(child, dict):
                        raise SchemaError("keyed-item-type", "keyed list items must be objects", {"path": path, "index": index})
                    if evolution is not None and evolution.legacy:
                        key_version = evolution.classify_for_validation(child, index=index)
                    else:
                        key_version = evolution.active if evolution is not None else None
                        missing = [key for key in rule.keys if key not in child]
                        if missing:
                            raise SchemaError("missing-list-key", "keyed item is missing merge keys", {"path": path, "index": index, "keys": missing})
                    key_value = tuple(child[key] for key in key_version.keys)
                    duplicate_signature = (key_version.version, key_value)
                    if duplicate_signature in seen:
                        raise SchemaError("duplicate-list-key", "keyed list contains a duplicate key", {"path": path, "index": index, "key": list(key_value)})
                    seen.add(duplicate_signature)
                    child_path = f"{path}/[{','.join(map(str, key_value))}]"
                else:
                    child_path = f"{path}/[{index}]"
                self._validate_node(schema, child_path, child)


def builtin_registry() -> SchemaRegistry:
    common_fields = {
        "/apiVersion": FieldRule("string"),
        "/kind": FieldRule("string"),
        "/metadata/name": FieldRule("string", immutable=True),
        "/metadata/namespace": FieldRule("string"),
    }
    deployment = ResourceSchema(
        "apps/v1", "Deployment",
        list_rules={
            "/spec/template/spec/containers": ListRule("keyed", ("name",)),
            "/spec/template/spec/containers/[*/env": ListRule("keyed", ("name",)),
            # Key evolution for container ports: generation v1 merged by name
            # alone; generation v2 (current) merges by (name, containerPort) so
            # two ports sharing a name but differing in containerPort coexist.
            "/spec/template/spec/containers/[*/ports": ListRule(
                "keyed", ("name", "containerPort"),
                key_version="v2",
                key_versions=(KeyVersion("v1", ("name",)),),
            ),
            "/spec/template/spec/containers/[*/volumeMounts": ListRule("keyed", ("name", "mountPath")),
            "/spec/template/spec/volumes": ListRule("keyed", ("name",)),
            "/spec/template/spec/imagePullSecrets": ListRule("set"),
            "/spec/template/spec/containers/[*/command": ListRule("atomic"),
            "/spec/template/spec/containers/[*/args": ListRule("ordered"),
        },
        field_rules={**common_fields, "/spec/replicas": FieldRule("integer"), "/spec/revisionHistoryLimit": FieldRule("integer", nullable=True)},
        reference_rules={
            "/spec/template/spec/volumes/[*/configMap/name": ReferenceRule(("ConfigMap",), ("v1",)),
            "/spec/template/spec/volumes/[*/secret/secretName": ReferenceRule(("Secret",), ("v1",), optional=True),
            "/spec/template/spec/serviceAccountName": ReferenceRule(("ServiceAccount",), ("v1",), optional=True),
        },
    )
    service = ResourceSchema(
        "v1", "Service",
        list_rules={"/spec/ports": ListRule("keyed", ("name", "port"))},
        field_rules=common_fields,
        reference_rules={"/metadata/annotations/schemashuttle.io~1target": ReferenceRule(("Deployment",), ("apps/v1",), optional=True)},
    )
    config_map = ResourceSchema("v1", "ConfigMap", field_rules=common_fields)
    secret = ResourceSchema("v1", "Secret", field_rules={**common_fields, "/data/*": FieldRule("string", sensitive=True)})
    service_account = ResourceSchema("v1", "ServiceAccount", field_rules=common_fields)
    return SchemaRegistry.create([deployment, service, config_map, secret, service_account])
