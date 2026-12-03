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

## Key evolution

A keyed list's merge identity can grow without breaking old manifests or published provenance. A list rule declares the active keys with a version label and the older generations it supersedes:

```json
{
  "mode": "keyed",
  "keys": ["name", "containerPort"],
  "keyVersion": "v2",
  "keyVersions": [{"version": "v1", "keys": ["name"]}]
}
```

The built-in Deployment schema declares this evolution for
`/spec/template/spec/containers/[*/ports` (`v1: [name]` → `v2: [name, containerPort]`).

The migration contract is enforced end to end:

- **Reopen migrates.** `Workspace.from_bundle` and `Workspace.reopen` accept artifacts pinned to the old schema revision and rewrite provenance item segments from the legacy key to the adopted key when the mapping is unique (`[http]` → `[http,8080]`). Resource values are unchanged; migration events are exposed on `Workspace.key_migration_events`.
- **Old and new patches converge.** During the migration window a patch written with `{name: "http"}` and a patch written with `{name: "http", containerPort: 8080}` resolve to the same port item. Legacy-key resolutions add a `legacy-key-resolved` warning and record origins under the canonical adopted segment.
- **Ambiguity rejects the layer.** If an old key maps to more than one current item (for example two ports named `http` with different `containerPort`), composition raises `ambiguous-legacy-key` with the candidate keys. The whole layer is discarded and the workspace revision and committed resources stay on the previous revision; the operation id is not recorded, so a corrected layer can be retried.
- **Records carry the adopted version.** `Preview.as_dict()["key_versions"]` (and the `key_evolution` alias), `PublicationReceipt.key_versions`, and the publication bundle's `key_versions` / `key_evolution` fields record the active version, its keys, and the full declared history per evolved list path.

`scripts/key_evolution_demo.py` walks through the whole flow, and
`samples/legacy-ports-bundle-v1.json` is an old v1 publication with v1-keyed port provenance.

