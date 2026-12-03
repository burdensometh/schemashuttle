"""Tests for declarative provenance disclosure policies."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from schemashuttle.artifacts import BundleReader
from schemashuttle.disclosure import (
    COLLAPSE,
    HASH,
    RETAIN,
    DisclosurePolicy,
    DisclosureRule,
    build_disclosure,
    decode_policy,
    load_policy,
    policy_from_rules,
    record_anchor,
    render_audit_view,
    render_public_view,
    verify_continuity,
)
from schemashuttle.disclosure.codec import DisclosureCodecError
from schemashuttle.disclosure.policy import DisclosurePolicyError
from schemashuttle.errors import ArtifactError, WorkspaceError
from schemashuttle.model import Layer
from schemashuttle.provenance import OriginJournal
from schemashuttle.schema import builtin_registry
from schemashuttle.service import Workspace

from tests.fixtures import config_map, deployment, secret

SECRET_KEY = "v1|Secret|demo|web-secret"
CM_KEY = "v1|ConfigMap|demo|web-config"
TOKEN_PATH = "/data/token"
MODE_PATH = "/data/mode"


def rotated_workspace() -> Workspace:
    registry = builtin_registry()
    workspace = Workspace("disclosure", registry)
    workspace.apply("base", [Layer.create("base", 0, [deployment(), config_map(), secret()])])
    workspace.apply(
        "rotate-1",
        [Layer.create("rotate-1", 1, [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "web-secret", "namespace": "demo"}, "data": {"token": "b2tlbi0y"}}])],
    )
    workspace.apply(
        "rotate-2",
        [Layer.create("rotate-2", 2, [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "web-secret", "namespace": "demo"}, "data": {"token": "b2tlbi0z"}}])],
    )
    return workspace


class DisclosurePolicyModelTests(unittest.TestCase):
    def test_unknown_mode_rejected(self):
        with self.assertRaises(DisclosurePolicyError):
            DisclosureRule("/data/x", "mask-ish")

    def test_relative_path_rejected(self):
        with self.assertRaises(DisclosurePolicyError):
            DisclosureRule("data/x", HASH)

    def test_mode_matching_is_first_rule_wins(self):
        policy = DisclosurePolicy((
            DisclosureRule("/data/*", HASH, kind="Secret"),
            DisclosureRule(TOKEN_PATH, COLLAPSE, kind="Secret"),
        ), version="v1")
        # First matching rule wins, so the wildcard selects hash.
        self.assertEqual(policy.mode_for(SECRET_KEY, TOKEN_PATH), HASH)

    def test_mode_matching_scoped_by_kind_and_path(self):
        policy = DisclosurePolicy((DisclosureRule(TOKEN_PATH, COLLAPSE, kind="Secret"),), version="v1")
        self.assertEqual(policy.mode_for(SECRET_KEY, TOKEN_PATH), COLLAPSE)
        self.assertIsNone(policy.mode_for(CM_KEY, TOKEN_PATH))
        self.assertIsNone(policy.mode_for(SECRET_KEY, "/data/other"))

    def test_wildcard_segment_matching(self):
        policy = policy_from_rules([{"path": "/data/*", "mode": "hash", "kind": "Secret"}], version="v2")
        self.assertEqual(policy.mode_for(SECRET_KEY, TOKEN_PATH), HASH)
        self.assertIsNone(policy.mode_for(SECRET_KEY, "/data/nested/leaf"))

    def test_codec_rejects_unknown_keys_and_modes(self):
        with self.assertRaises(DisclosureCodecError):
            decode_policy({"format": "schemashuttle.disclosure-policy/v1", "rules": [{"path": "/x", "mode": HASH, "bogus": 1}]})
        with self.assertRaises(DisclosureCodecError):
            decode_policy({"rules": [{"path": "/x", "mode": "peek"}]})
        with self.assertRaises(DisclosureCodecError):
            decode_policy({"rules": [{"path": "/x"}]})

    def test_codec_round_trip_through_file(self):
        policy = DisclosurePolicy((DisclosureRule(TOKEN_PATH, COLLAPSE, kind="Secret"),), version="v3", name="guard")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "policy.json"
            path.write_text(json.dumps(policy.as_dict()))
            loaded = load_policy(path)
        self.assertEqual(loaded, policy)


class PublicViewRenderingTests(unittest.TestCase):
    def setUp(self):
        self.workspace = rotated_workspace()
        self.journal = OriginJournal.from_dict(self.workspace.snapshot().provenance)

    def test_hash_mode_hides_value_but_keeps_history_length(self):
        policy = DisclosurePolicy((DisclosureRule(TOKEN_PATH, HASH, kind="Secret"),), version="v1")
        view = render_public_view(self.journal, policy)
        record = view["records"][OriginJournal.key(SECRET_KEY, TOKEN_PATH)]
        self.assertIsNone(record["winner"]["value"])
        self.assertEqual(len(record["winner"]["value_hash"]), 64)
        # Two rotations -> two shadow decisions, and each carries a hash.
        self.assertEqual(len(record["history"]), 2)
        self.assertTrue(all("value_hash" in item for item in record["history"]))

    def test_hash_is_fixed_length_and_does_not_leak_value_length(self):
        policy = DisclosurePolicy((DisclosureRule(TOKEN_PATH, HASH, kind="Secret"),), version="v1")
        view = render_public_view(self.journal, policy)
        record = view["records"][OriginJournal.key(SECRET_KEY, TOKEN_PATH)]
        lengths = {len(item["value_hash"]) for item in [record["winner"], *record["history"]]}
        self.assertEqual(lengths, {64})

    def test_collapse_mode_folds_shadow_history(self):
        policy = DisclosurePolicy((DisclosureRule(TOKEN_PATH, COLLAPSE, kind="Secret"),), version="v1")
        view = render_public_view(self.journal, policy)
        record = view["records"][OriginJournal.key(SECRET_KEY, TOKEN_PATH)]
        self.assertEqual(record["history"], [])
        self.assertEqual(record["history_policy"], "collapsed")
        self.assertIsNone(record["winner"]["value"])
        self.assertEqual(len(record["winner"]["value_hash"]), 64)

    def test_retain_mode_publishes_values_and_history(self):
        policy = DisclosurePolicy((DisclosureRule(MODE_PATH, RETAIN, kind="ConfigMap"),), version="v1")
        view = render_public_view(self.journal, policy)
        record = view["records"][OriginJournal.key(CM_KEY, MODE_PATH)]
        self.assertEqual(record["winner"]["value"], "safe")
        self.assertNotIn("value_hash", record["winner"])

    def test_legacy_sensitive_redaction_survives_without_rule(self):
        # No policy at all: schema-sensitive Secret fields keep "<redacted>".
        view = render_public_view(self.journal, None)
        record = view["records"][OriginJournal.key(SECRET_KEY, TOKEN_PATH)]
        self.assertEqual(record["winner"]["value"], "<redacted>")

    def test_declared_policy_overrides_sensitive_redaction(self):
        policy = DisclosurePolicy((DisclosureRule(TOKEN_PATH, HASH, kind="Secret"),), version="v1")
        view = render_public_view(self.journal, policy)
        record = view["records"][OriginJournal.key(SECRET_KEY, TOKEN_PATH)]
        self.assertIsNone(record["winner"]["value"])
        self.assertIn("value_hash", record["winner"])

    def test_delete_and_readd_cannot_bypass_masking(self):
        policy = DisclosurePolicy((DisclosureRule(TOKEN_PATH, COLLAPSE, kind="Secret"),), version="v1")
        self.workspace.apply(
            "delete",
            [Layer.create("delete", 3, [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "web-secret", "namespace": "demo"}, "data": {"token": {"$delete": True}}}])],
        )
        self.workspace.apply(
            "readd",
            [Layer.create("readd", 4, [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "web-secret", "namespace": "demo"}, "data": {"token": "bmV3LXNlY3JldA=="}}])],
        )
        journal = OriginJournal.from_dict(self.workspace.snapshot().provenance)
        view = render_public_view(journal, policy)
        record = view["records"][OriginJournal.key(SECRET_KEY, TOKEN_PATH)]
        # The freshly re-added value must never appear, in either winner or history.
        self.assertIsNone(record["winner"]["value"])
        self.assertIn("value_hash", record["winner"])
        self.assertEqual(record["history"], [])
        self.assertEqual(record["history_policy"], "collapsed")
        encoded = json.dumps(view)
        self.assertNotIn("bmV3LXNlY3JldA==", encoded)
        self.assertNotIn("b2tlbi0z", encoded)

    def test_masking_is_render_time_and_survives_record_recreation(self):
        # Masking comes from policy matching (identity + path), not from any
        # state stored on the record: a brand new record at the same path is
        # still protected.
        policy = DisclosurePolicy((DisclosureRule(TOKEN_PATH, HASH, kind="Secret"),), version="v1")
        fresh = Workspace("fresh", builtin_registry())
        fresh.apply("only", [Layer.create("only", 0, [secret()])])
        view = render_public_view(OriginJournal.from_dict(fresh.snapshot().provenance), policy)
        record = view["records"][OriginJournal.key(SECRET_KEY, TOKEN_PATH)]
        self.assertIsNone(record["winner"]["value"])
        self.assertIn("value_hash", record["winner"])


class AnchorContinuityTests(unittest.TestCase):
    def setUp(self):
        self.workspace = rotated_workspace()
        self.policy = DisclosurePolicy((DisclosureRule(TOKEN_PATH, COLLAPSE, kind="Secret"),), version="v7")
        self.journal = OriginJournal.from_dict(self.workspace.snapshot().provenance)

    def test_collapsed_history_is_committed_by_record_anchor(self):
        key = OriginJournal.key(SECRET_KEY, TOKEN_PATH)
        record = self.journal._records[key]
        anchor_full = record_anchor(key, record)
        # An anchor over a journal with the shadow history removed must differ:
        # the public view hides the count, but the commitment still binds it.
        trimmed = OriginJournal.from_dict(self.journal.as_dict(include_values=True))
        trimmed._records[key].history = []
        self.assertNotEqual(anchor_full, record_anchor(key, trimmed._records[key]))

    def test_anchor_changes_when_an_event_is_re_added(self):
        key = OriginJournal.key(SECRET_KEY, TOKEN_PATH)
        before = record_anchor(key, self.journal._records[key])
        self.workspace.apply(
            "rotate-3",
            [Layer.create("rotate-3", 5, [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "web-secret", "namespace": "demo"}, "data": {"token": "eWV0LWFub3RoZXI="}}])],
        )
        after_journal = OriginJournal.from_dict(self.workspace.snapshot().provenance)
        self.assertNotEqual(before, record_anchor(key, after_journal._records[key]))

    def test_verify_continuity_accepts_matching_journal(self):
        disclosure = build_disclosure(self.journal, self.policy)
        report = verify_continuity(self.journal, disclosure)
        self.assertTrue(report["verified"])
        self.assertEqual(report["policy_version"], "v7")

    def test_verify_continuity_rejects_divergent_journal(self):
        from schemashuttle.provenance import Decision
        disclosure = build_disclosure(self.journal, self.policy)
        divergent = OriginJournal.from_dict(self.journal.as_dict(include_values=True))
        key = OriginJournal.key(SECRET_KEY, TOKEN_PATH)
        winner = divergent._records[key].winner
        divergent._records[key].winner = Decision(
            winner.action, winner.source, "tampered-secret", winner.operation_id, winner.reason, winner.derived_from,
        )
        with self.assertRaises(ArtifactError):
            verify_continuity(divergent, disclosure)

    def test_audit_view_contains_full_values_and_anchors(self):
        audit = render_audit_view(self.journal)
        record = audit["records"][OriginJournal.key(SECRET_KEY, TOKEN_PATH)]
        self.assertEqual(record["winner"]["value"], "b2tlbi0z")
        self.assertEqual(len(record["history"]), 2)
        self.assertIn("disclosure", audit)
        self.assertEqual(len(audit["disclosure"]["record_anchors"]), len(self.journal._records))

    def test_anchor_is_deterministic(self):
        key = OriginJournal.key(SECRET_KEY, TOKEN_PATH)
        again = OriginJournal.from_dict(self.workspace.snapshot().provenance)
        self.assertEqual(record_anchor(key, self.journal._records[key]), record_anchor(key, again._records[key]))

    def test_delete_tombstone_is_committed_on_the_event_chain(self):
        key = OriginJournal.key(SECRET_KEY, TOKEN_PATH)
        before = record_anchor(key, self.journal._records[key])
        self.workspace.apply(
            "delete",
            [Layer.create("delete", 3, [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "web-secret", "namespace": "demo"}, "data": {"token": {"$delete": True}}}])],
        )
        deleted_journal = OriginJournal.from_dict(self.workspace.snapshot().provenance)
        deleted_record = deleted_journal._records[key]
        # The winning decision is itself a tombstone and binds that fact.
        self.assertTrue(deleted_record.winner.deleted)
        anchor_deleted = record_anchor(key, deleted_record)
        self.assertNotEqual(before, anchor_deleted)
        # Re-adding a value appends another event; the tombstone stays in history.
        self.workspace.apply(
            "readd",
            [Layer.create("readd", 4, [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "web-secret", "namespace": "demo"}, "data": {"token": "bmV3"}}])],
        )
        readd_journal = OriginJournal.from_dict(self.workspace.snapshot().provenance)
        readd_record = readd_journal._records[key]
        self.assertTrue(any(decision.deleted for decision in readd_record.history))
        self.assertNotEqual(anchor_deleted, record_anchor(key, readd_record))


class BundlePublicationTests(unittest.TestCase):
    def setUp(self):
        self.workspace = rotated_workspace()
        self.policy = DisclosurePolicy((
            DisclosureRule(TOKEN_PATH, COLLAPSE, kind="Secret"),
            DisclosureRule(MODE_PATH, HASH, kind="ConfigMap"),
        ), version="2026-12-03.1", name="guard")

    def test_default_publish_keeps_legacy_bundle_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            _, receipt = self.workspace.publish("pub-plain", path)
            bundle = json.loads(path.read_text())
        self.assertNotIn("disclosure", bundle)
        self.assertEqual(receipt.disclosure_policy, "")
        # Sensitive values still get the historical redaction string.
        record = bundle["origins"]["records"][OriginJournal.key(SECRET_KEY, TOKEN_PATH)]
        self.assertEqual(record["winner"]["value"], "<redacted>")
        # Full shadow history is present as before.
        self.assertEqual(len(record["history"]), 2)

    def test_policy_bundle_embeds_policy_version_in_receipt_and_block(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            _, receipt = self.workspace.publish("pub-policy", path, self.policy)
            bundle = json.loads(path.read_text())
        self.assertEqual(receipt.disclosure_policy, "2026-12-03.1")
        self.assertEqual(bundle["disclosure"]["policy_version"], "2026-12-03.1")
        self.assertEqual(bundle["disclosure"]["policy"]["version"], "2026-12-03.1")

    def test_views_do_not_change_resource_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            plain = Path(directory) / "plain.json"
            guarded = Path(directory) / "guarded.json"
            self.workspace.publish("pub-plain", plain)
            self.workspace.publish("pub-policy", guarded, self.policy)
            plain_bundle = json.loads(plain.read_text())
            guarded_bundle = json.loads(guarded.read_text())
        self.assertEqual(plain_bundle["resources"], guarded_bundle["resources"])
        self.assertEqual(plain_bundle["resource_digest"], guarded_bundle["resource_digest"])
        self.assertEqual(plain_bundle["resource_keys"], guarded_bundle["resource_keys"])
        # Resource values remain published in full, including the secret.
        secret_resource = next(item for item in guarded_bundle["resources"] if item["kind"] == "Secret")
        self.assertEqual(secret_resource["data"]["token"], "b2tlbi0z")

    def test_policy_bundle_round_trips_and_validates_anchors(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            self.workspace.publish("pub-policy", path, self.policy)
            snapshot = BundleReader().read(path)
            report = self.workspace.verify_publication(path)
        self.assertEqual(snapshot.disclosure_policy["version"], "2026-12-03.1")
        self.assertTrue(report["verified"])

    def test_policy_bundle_carries_no_plaintext_secret_in_origins(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            self.workspace.publish("pub-policy", path, self.policy)
            bundle = json.loads(path.read_text())
        # Resource values are published in full by design; only the provenance
        # view and the disclosure commitments must be free of secret material.
        origins_blob = json.dumps(bundle["origins"])
        disclosure_blob = json.dumps(bundle["disclosure"])
        for token in ("c2VjcmV0", "b2tlbi0y", "b2tlbi0z"):
            self.assertNotIn(token, origins_blob)
            self.assertNotIn(token, disclosure_blob)
        # And the live secret is still present in the published resources.
        secret_resource = next(item for item in bundle["resources"] if item["kind"] == "Secret")
        self.assertEqual(secret_resource["data"]["token"], "b2tlbi0z")

    def test_collapse_hides_replacement_count_in_public_bundle(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            self.workspace.publish("pub-policy", path, self.policy)
            bundle = json.loads(path.read_text())
        record = bundle["origins"]["records"][OriginJournal.key(SECRET_KEY, TOKEN_PATH)]
        self.assertEqual(record["history"], [])
        # But the anchor commits the full (three-event) chain.
        self.assertIn(OriginJournal.key(SECRET_KEY, TOKEN_PATH), bundle["disclosure"]["record_anchors"])

    def test_tampered_disclosure_anchor_is_rejected_even_with_valid_outer_digest(self):
        from hashlib import sha256
        from schemashuttle.model import canonical_json
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            self.workspace.publish("pub-policy", path, self.policy)
            bundle = json.loads(path.read_text())
            key = OriginJournal.key(SECRET_KEY, TOKEN_PATH)
            bundle["disclosure"]["record_anchors"][key] = "0" * 64
            bundle.pop("digest")
            bundle["digest"] = sha256(canonical_json(bundle)).hexdigest()
            path.write_text(json.dumps(bundle))
            with self.assertRaises(ArtifactError):
                BundleReader().read(path)

    def test_publish_is_idempotent_with_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            first, receipt_first = self.workspace.publish("pub", path, self.policy)
            second, receipt_second = self.workspace.publish("pub", path, self.policy)
        self.assertEqual(first, second)
        self.assertEqual(receipt_first, receipt_second)

    def test_reusing_operation_id_with_different_policy_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            self.workspace.publish("pub", path, self.policy)
            other = DisclosurePolicy((DisclosureRule(TOKEN_PATH, HASH, kind="Secret"),), version="other")
            with self.assertRaises(WorkspaceError):
                self.workspace.publish("pub", path, other)

    def test_workspace_from_policy_bundle_reopens_with_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            self.workspace.publish("pub", path, self.policy)
            reopened = Workspace.from_bundle("reopened", path, builtin_registry())
        self.assertEqual(reopened.snapshot().disclosure_policy["version"], "2026-12-03.1")

    def test_verifying_bundle_without_disclosure_block_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            self.workspace.publish("pub-plain", path)
            with self.assertRaises(WorkspaceError):
                self.workspace.verify_publication(path)

    def test_checkpoint_round_trip_preserves_policy_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            checkpoint = Path(directory) / "checkpoint.json"
            self.workspace.publish("pub", path, self.policy)
            self.workspace.checkpoint(checkpoint)
            reopened = Workspace.reopen(checkpoint, builtin_registry())
        self.assertEqual(reopened.snapshot().disclosure_policy["version"], "2026-12-03.1")

    def test_audit_view_verifies_frozen_bundle_after_workspace_keeps_evolving(self):
        # The bundle is a frozen commitment. After the workspace advances, its
        # live journal no longer matches the old bundle and verification fails
        # closed; an auditor holding the journal at publication time can still
        # prove the frozen bundle's event continuity.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bundle.json"
            self.workspace.publish("pub", path, self.policy)
            bundle = json.loads(path.read_text())
            journal_at_publish = OriginJournal.from_dict(rotated_workspace().snapshot().provenance)
            self.workspace.apply(
                "later-rotation",
                [Layer.create("later", 9, [{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "web-secret", "namespace": "demo"}, "data": {"token": "bGF0ZXI="}}])],
            )
            with self.assertRaises(ArtifactError):
                self.workspace.verify_publication(path)
            report = verify_continuity(journal_at_publish, bundle["disclosure"])
        self.assertTrue(report["verified"])


class LegacyBundleBehaviourTests(unittest.TestCase):
    def test_v1_bundle_still_imports_without_policy(self):
        payload = {
            "format": "schemashuttle.bundle/v1", "revision": 3,
            "resources": [config_map()],
            "origins": [{"resource": CM_KEY, "path": MODE_PATH, "source": "legacy", "value": "safe"}],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "v1.json"
            path.write_text(json.dumps(payload))
            workspace = Workspace.from_bundle("legacy", path, builtin_registry())
        self.assertIsNone(workspace.snapshot().disclosure_policy)
        self.assertEqual(workspace.explain(CM_KEY, MODE_PATH)["winner"]["action"], "legacy-set")

    def test_republishing_legacy_bundle_without_policy_keeps_full_origins(self):
        payload = {
            "format": "schemashuttle.bundle/v1", "revision": 3,
            "resources": [config_map()],
            "origins": [{"resource": CM_KEY, "path": MODE_PATH, "source": "legacy", "value": "safe"}],
        }
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "v1.json"
            republished = Path(directory) / "v2.json"
            source.write_text(json.dumps(payload))
            workspace = Workspace.from_bundle("legacy", source, builtin_registry())
            workspace.publish("republish", republished)
            bundle = json.loads(republished.read_text())
        self.assertNotIn("disclosure", bundle)
        self.assertEqual(bundle["origins"]["records"][OriginJournal.key(CM_KEY, MODE_PATH)]["winner"]["value"], "safe")


if __name__ == "__main__":
    unittest.main()
