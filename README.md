# SchemaShuttle

SchemaShuttle composes an ordered stack of deployment manifests using schemas that describe list and field semantics. The result includes a queryable provenance journal, validated typed references, a canonical preview, and a deterministic publication bundle that can be reopened without changing values or origins.

The implementation uses only Python's standard library. JSON is accepted everywhere; the loader also supports a deliberately bounded YAML subset suitable for deployment manifests. It is intentionally not a template engine or cluster controller.

## Quick start

```bash
python -m schemashuttle.service.cli demo
python -m unittest discover -s tests -v
python scripts/workload.py --items 1000 --layers 8
```

The demo creates an in-memory workspace, composes a Deployment and Service, explains an environment variable, validates the Service selector reference, and prints the canonical preview. The service API is also usable directly from Python; `samples/` contains persisted layer sets and a legacy v1 bundle.

## Patch rules

- Maps merge recursively.
- Scalar and atomic-list values replace earlier values.
- A schema can declare ordered, set-like, or keyed lists. Keyed items merge by one or more fields.
- `{ "$delete": true }` deletes a map field. A keyed-list item with the same marker deletes that item. Ordinary `null` is preserved only when the field schema is nullable.
- Each committed leaf and keyed item retains its winning layer and ordered shadow history.
- Typed references are extracted from the committed composite. Publication rejects dangling or ambiguous targets.

Every layer application is atomic. Preview and publish read immutable snapshots, and publication installs a canonical bundle with a digest checked by the reader.

## Schema-aware decoding

Loading runs in two stages. The lexical parser (JSON or the bounded YAML subset)
builds the structure and, for YAML, a source map for every leaf scalar. A
schema-aware decoder then walks every document against the schema registry
before any layer exists:

- Quoted scalars are never coerced. `"080"` stays a string and fails a field
  declared as an integer instead of silently becoming the number 80; a plain
  `080` fails the same way because the YAML subset keeps leading-zero values
  as strings.
- Explicit `null`, `~`, empty values and JSON `null` are accepted only at
  nullable fields. A quoted `"null"` is a string, not a null.
- Integers outside the signed 64-bit range and non-finite numbers are rejected
  as `numeric-overflow`.
- Keyed-list merge keys are checked for presence, uniqueness and type, so a
  bad merge key is reported before composition rather than producing an
  ambiguous item.

Errors carry the originating source, document index, schema path and, for YAML,
the line, column and quoting style. All documents of a multi-document source are
decoded together: if any document fails, the whole source is rejected and no
layer is created. JSON and YAML expressing the same values traverse the same
checks and therefore produce identical composites and provenance summaries.


