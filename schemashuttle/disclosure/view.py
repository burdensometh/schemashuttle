"""Public and audit views of the origin journal.

The journal kept inside a workspace is the authoritative, full-fidelity record.
A publication bundle may be handed to parties that must not see secret values
or field churn. :func:`render_public_view` produces the redacted provenance
document embedded in such a bundle, while :func:`build_disclosure` produces the
commitments that let an authorized auditor prove event continuity without ever
publishing the underlying values.

Nothing in this module touches ``resources``: resource values are published as
composed, and the resource digest is therefore invariant across views.
"""

from __future__ import annotations

from hashlib import sha256
from typing import Any, Mapping

from ..errors import ArtifactError
from ..model import canonical_json
from ..provenance import OriginJournal, OriginRecord
from .policy import COLLAPSE, HASH, RETAIN, DisclosurePolicy

DISCLOSURE_FORMAT = "schemashuttle.disclosure/v1"
_VALUE_DOMAIN = "schemashuttle.disclosure/value/v1"
_EVENT_DOMAIN = "schemashuttle.disclosure/event/v1"
_JOURNAL_DOMAIN = "schemashuttle.disclosure/journal/v1"
COLLAPSED_MARKER = "collapsed"


def _value_hash(record_key: str, value: Any) -> str:
    """Fixed-length commitment to a decision value.

    The record key is bound into the hash so equal values under different
    fields cannot be correlated, while repeated equal values at the same field
    remain comparable (an auditor can confirm a winner was or was not rotated).
    The output is always 64 hex characters, so value length never leaks.
    """
    payload = canonical_json({"domain": _VALUE_DOMAIN, "record": record_key, "value": value})
    return sha256(payload).hexdigest()


def _decision_block(record_key: str, decision: Any, *, deleted: bool) -> dict[str, Any]:
    value_hash = _value_hash(record_key, decision.value)
    return {
        "domain": _EVENT_DOMAIN,
        "record": record_key,
        "action": decision.action,
        "source": decision.source.as_dict(),
        "operation_id": decision.operation_id,
        "reason": decision.reason,
        "derived_from": decision.derived_from,
        "value_hash": value_hash,
        "deleted": bool(deleted or decision.deleted),
    }


def record_anchor(record_key: str, record: OriginRecord) -> str:
    """Hash chain over every decision of one record, tombstone flags included.

    The chain is chronological: shadow history first (oldest first), then the
    current winner. Each block binds its predecessor and carries the decision's
    own tombstone state, so dropping, reordering or re-adding an event changes
    the anchor — including delete/re-add cycles hidden by a collapsed view.
    """
    digest = sha256(canonical_json({"domain": _EVENT_DOMAIN, "record": record_key, "start": True})).hexdigest()
    for decision in record.history:
        block = _decision_block(record_key, decision, deleted=False)
        digest = sha256(canonical_json({"previous": digest, "block": block})).hexdigest()
    if record.winner is not None:
        block = _decision_block(record_key, record.winner, deleted=record.deleted)
        digest = sha256(canonical_json({"previous": digest, "block": block})).hexdigest()
    return digest


def journal_anchor(anchors: Mapping[str, str]) -> str:
    """Single commitment covering every per-record anchor in sorted order."""
    return sha256(canonical_json({"domain": _JOURNAL_DOMAIN, "anchors": {key: anchors[key] for key in sorted(anchors)}})).hexdigest()


def _resolve_mode(policy: DisclosurePolicy | None, record_key: str, record: OriginRecord) -> tuple[str | None, bool]:
    """Return (declared mode, schema-sensitive fallback redaction)."""
    if policy is not None:
        mode = policy.mode_for(record_key, record.path)
        if mode is not None:
            return mode, False
    return None, record.sensitive


def _public_decision(record_key: str, decision: Any, mode: str | None, *, legacy_redact: bool) -> dict[str, Any]:
    # Disclosure documents carry the per-decision tombstone flag in addition to
    # the historical decision keys, so shadow delete events are self-describing.
    rendered = decision.as_dict(redact_value=False, include_deleted_flag=True)
    if mode == RETAIN:
        return rendered
    if mode in {HASH, COLLAPSE}:
        rendered["value"] = None
        rendered["value_hash"] = _value_hash(record_key, decision.value)
        return rendered
    if legacy_redact:
        # Preserve the pre-policy "<redacted>" behaviour byte for byte.
        return decision.as_dict(redact_value=True, include_deleted_flag=True)
    return rendered


def render_public_view(journal: OriginJournal, policy: DisclosurePolicy | None = None) -> dict[str, Any]:
    """Render the provenance document safe to publish inside a bundle."""
    records: dict[str, Any] = {}
    for key, record in sorted(journal._records.items()):
        mode, legacy_redact = _resolve_mode(policy, key, record)
        winner = (
            _public_decision(key, record.winner, mode, legacy_redact=legacy_redact)
            if record.winner is not None else None
        )
        if mode == COLLAPSE:
            # The shadow history is folded away. Its existence and length are
            # still committed by the record anchor in build_disclosure().
            history: list[dict[str, Any]] = []
        else:
            history = [_public_decision(key, item, mode, legacy_redact=legacy_redact) for item in record.history]
        rendered = {
            "resource": record.resource,
            "path": record.path,
            "winner": winner,
            "history": history,
            "sensitive": record.sensitive,
            "deleted": record.deleted,
        }
        if mode == COLLAPSE:
            rendered["history_policy"] = COLLAPSED_MARKER
        records[key] = rendered
    return {"format": "schemashuttle.origins/v2", "records": records}


def render_audit_view(journal: OriginJournal) -> dict[str, Any]:
    """Authorized view: every value and every shadow decision, plus anchors.

    Unlike the public view this never applies the schema-sensitive redaction:
    an auditor is explicitly trusted with the raw values needed to re-derive
    the value commitments and prove event continuity.
    """
    document = journal.as_dict(include_deleted=True, include_values=True, audit=True, include_deleted_flag=True)
    anchors = {key: record_anchor(key, record) for key, record in sorted(journal._records.items())}
    document["disclosure"] = {
        "format": DISCLOSURE_FORMAT,
        "record_anchors": anchors,
        "journal_anchor": journal_anchor(anchors),
    }
    return document


def build_disclosure(journal: OriginJournal, policy: DisclosurePolicy | None) -> dict[str, Any]:
    """Commitments and the policy declaration embedded in a public bundle."""
    anchors = {key: record_anchor(key, record) for key, record in sorted(journal._records.items())}
    body: dict[str, Any] = {
        "format": DISCLOSURE_FORMAT,
        "record_anchors": anchors,
        "journal_anchor": journal_anchor(anchors),
    }
    if policy is not None and not policy.is_default:
        body["policy"] = policy.as_dict()
        body["policy_version"] = policy.version
    else:
        body["policy"] = None
        body["policy_version"] = ""
    return body


def verify_continuity(audit_journal: OriginJournal, bundle_disclosure: Mapping[str, Any]) -> dict[str, Any]:
    """Recompute every anchor from an authoritative journal and compare it
    against the commitments stored in a published bundle.

    Returns a structured report; raises :class:`ArtifactError` on any mismatch
    so callers can treat a failed verification like a digest failure.
    """
    expected = bundle_disclosure.get("record_anchors")
    if not isinstance(expected, Mapping):
        raise ArtifactError("disclosure-format", "bundle disclosure block has no record anchors")
    mismatches: list[str] = []
    checked: list[str] = []
    for key, record in sorted(audit_journal._records.items()):
        actual = record_anchor(key, record)
        if key not in expected:
            mismatches.append(key)
            continue
        if actual != expected[key]:
            mismatches.append(key)
        checked.append(key)
    extra = sorted(set(expected) - set(audit_journal._records))
    if extra or mismatches:
        raise ArtifactError(
            "disclosure-continuity",
            "event chain does not match the bundle disclosure commitments",
            {"mismatched": sorted(mismatches), "missing_in_bundle": extra},
        )
    journal_root = journal_anchor({key: str(expected[key]) for key in checked})
    if journal_root != bundle_disclosure.get("journal_anchor"):
        raise ArtifactError(
            "disclosure-continuity", "journal anchor does not match record anchors",
            {"expected": bundle_disclosure.get("journal_anchor"), "actual": journal_root},
        )
    return {
        "verified": True,
        "records": len(checked),
        "journal_anchor": journal_root,
        "policy_version": str(bundle_disclosure.get("policy_version", "")),
    }
