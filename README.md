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

## Controlled schema rebase

A workspace is pinned to the schema registry it was composed under. A registry switch goes through a staged rebase instead of exporting and rebuilding:

```python
workspace.rebase("rb-1", new_registry)   # stage and validate a candidate
workspace.rebase_commit("rb-1")          # atomic switch to the new schema
# or: workspace.rebase_abort("rb-1")     # discard; live state is unchanged
```

- `rebase` composes a candidate against the new registry without touching the live snapshot, preview digest or revision. Every resource is re-validated, every typed reference must resolve under the new schema, and every provenance path (keyed `[name]`, composite `[name,port]` or positional `[i]` list segments) is re-expressed in the target schema's shape. Any failure raises `RebaseError` and leaves the registry, revision and preview exactly as they were.
- While a candidate is staged, `preview()` keeps rendering the old snapshot and old `schema_revision`. `candidate_preview()` and `rebase_status()` expose the staged result.
- New writes (`apply`, `rename`, `publish`, `checkpoint`) are refused with `rebase-write-rejected`. A workspace created with `rebase_write_policy="queue"` instead queues `apply` requests and replays them under the new schema after the switch; each replay is reported as applied or failed in the commit receipt.
- `rebase_commit` is atomic around the `before-rebase-commit` fault hook: a failure before the switch leaves the old registry and revision active and the queue intact; a failure after the switch is idempotent on retry.
- The commit receipt (`RebaseReceipt`) reports the old and new `schema_revision`, old and new resource digest, rewritten provenance paths, reference status counts, and the list/reference/field semantics that changed between the two registries.

