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
- A reference rule may declare a `pinField`: a sibling field holding the digest of the target's approved content. When that field is populated the reference is content-pinned rather than name-only.

## Content pinning

A name alone does not fix a target's version. A reference rule such as the
built-in ConfigMap volume rule declares `pinField: contentDigest`; the manifest
then stores the approved target digest next to the name:

```json
{"configMap": {"name": "web-config", "contentDigest": "sha256-…"}}
```

The digest is the SHA-256 of the target resource's canonical JSON. Pin state is
evaluated against the final committed composite, so a reference without a digest
stays an ordinary name-only reference and is unaffected by target content drift.

Pinned references report one of three statuses:

- `pin-current` — the target exists and its content matches the pinned digest; the pin write is recorded with a `pin-approved` decision.
- `stale-pin` — a same-named target exists but its content no longer matches. Publication is rejected; preview remains available and marks the reference `unapproved`.
- `pinned-missing` — no unique target matches (missing or ambiguous). A pin is never excused by the rule's `optional` marker, and publication is rejected.

Approving new content means committing the changed target and the updated digest
together. Because validation reads the finished composite, a target and its
reference changing inside one operation (or across several layers of one apply)
are approved as a unit instead of failing on a transient in-stack mismatch.

Preview and reopened workspaces distinguish the same three situations. The edge
status, pinned and observed digests, and the `pin-approved` provenance are stored
in the snapshot, publication bundle and checkpoint, so reopening reproduces the
exact status without recomputing approval.

Every layer application is atomic. Preview and publish read immutable snapshots, and publication installs a canonical bundle with a digest checked by the reader.

