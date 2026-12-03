"""Content-pin approval reconciliation after composition.

When a layer writes a new pinned digest and the committed composite already
contains a target whose content matches that digest, the pin is approved
in-place. The original write stays in the shadow history; the winning decision
is marked ``pin-approved`` so preview and explain endpoints can distinguish an
approved update from an unapproved content drift.
"""

from __future__ import annotations

from typing import Mapping

from ..model import SourceRef
from ..provenance import OriginJournal
from ..schema import SchemaRegistry
from .graph import build_reference_graph


def reconcile_pins(
    resources: Mapping[str, dict[str, object]],
    journal: OriginJournal,
    registry: SchemaRegistry,
    *,
    operation_id: str,
) -> OriginJournal:
    graph = build_reference_graph(resources, registry)
    for edge in graph.edges:
        if not edge.pinned or edge.status != "pin-current":
            continue
        # Edges address list items positionally while the journal keys keyed
        # list items by merge key. Resolve before touching the journal so we
        # never create a parallel record under the positional spelling.
        journal_path = journal.resolve_path(edge.source, edge.pin_path)
        if journal_path is None:
            continue
        record = journal.explain(edge.source, journal_path, include_values=False)
        if record is None or not record["winner"]:
            continue
        winner = record["winner"]
        # Only annotate pins written by this operation. An already-approved pin
        # that merely still matches keeps its original provenance.
        if winner.get("operation_id") != operation_id:
            continue
        if winner.get("action") == "pin-approved":
            continue
        source = SourceRef.from_dict(winner["source"])
        journal.record(
            edge.source, journal_path, source, edge.pinned_digest,
            action="pin-approved", operation_id=operation_id,
            reason="pinned-content-approved",
            derived_from=edge.targets[0] if edge.targets else "",
        )
    return journal
