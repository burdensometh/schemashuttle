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

## Provenance disclosure policy

Origin queries redact sensitive values, but the shadow history inside a bundle can still reveal field lengths and how often a value was replaced. A declarative **disclosure policy** lets a publication choose how each field's provenance is presented without touching the published resources.

Three field modes are available, matched by resource identity and absolute field path (first matching rule wins, `"*"` matches one path segment):

- `retain` — publish values and the full shadow history unchanged.
- `hash` — replace every decision value with a fixed-length 64-character commitment, hiding value length and content while keeping the history length and event chain verifiable.
- `collapse` — like `hash`, but fold the shadow history away so the replacement count is hidden; the full event chain is still committed by per-record anchors.

Guarantees:

- **Resource values are always published as composed.** A policy only filters the provenance view; `resources`, `resource_keys` and `resource_digest` are identical with or without a policy, so neither view can change the resource summary.
- **Two views, one authority.** The workspace keeps the full-fidelity journal. The public bundle carries the filtered `origins` plus a `disclosure` block of hash-chain anchors; the authorized audit view (`Workspace.audit_view`, `explain(..., audit=True)`) retains every value and can verify event continuity with `Workspace.verify_publication`.
- **Delete/re-add cannot bypass masking.** Masking is computed at render time from the policy and the field's resource identity and path, not from record liveness. A field that is deleted and later re-added stays masked, and the delete event itself is bound into the anchor chain.
- **The policy version enters the receipt.** `PublicationReceipt.disclosure_policy` carries the declared version, and the full policy document is embedded in the bundle's `disclosure` block.
- **Old bundles keep their behavior.** Publishing without a policy emits the historical bundle layout byte for byte (no `disclosure` block, legacy `<redacted>` sensitive handling). Existing v1 and v2 bundles read unchanged.

```json
{
  "format": "schemashuttle.disclosure-policy/v1",
  "version": "2026-12-03.1",
  "rules": [
    {"path": "/data/*", "mode": "collapse", "kind": "Secret"},
    {"path": "/data/mode", "mode": "hash", "kind": "ConfigMap"}
  ]
}
```

```python
policy = load_policy("disclosure-policy.json")
workspace.publish("publish-op", "bundle.json", policy)
workspace.verify_publication("bundle.json")  # authorized continuity check
```

The CLI accepts the same document via `--disclosure-policy`; see `samples/disclosure-policy.json`.

