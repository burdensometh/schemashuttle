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

Publication is a recoverable transaction. Before the atomic replace, the workspace journals the operation id, input fingerprint, and expected digest next to the target (`.{name}.publish.json`). If the process exits after the replace but before the receipt is checkpointed, a retried publish recognizes the committed bundle byte-for-byte, restores the original receipt without rewriting, and still rejects the same operation id bound to different input. A target holding other content is completed with a real write, never mistaken for a success. Journals and staged temp files are cleaned up only by the operation that owns them — checkpoint retires a journal solely when its on-disk content still matches what that workspace wrote.

