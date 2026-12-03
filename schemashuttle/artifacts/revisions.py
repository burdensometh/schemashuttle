"""Immutable snapshots bound to a workspace revision, with reader leases.

Every committed revision is published into a ``RevisionStore``.  The store
keeps the head and its immediate predecessor as structural state (the
predecessor is what a fresh preview diffs against); anything older survives
only while a reader lease pins it.  Because snapshots are persistent value
trees, releasing one revision does not force a copy of another: reclaimed
revisions are dropped from the registry and the garbage collector frees the
unreachable subtrees.

Rules enforced here:

* A lease pins exactly the revision it was opened on.  It is released
  explicitly, by its preview's context manager, or by the garbage collector.
* Reclamation never resurrects a revision.  Once a revision is reclaimed,
  ``peek`` and ``lease`` refuse it and no stale lease object can make it live
  again.
* ``commit`` only accepts a revision that advances the head and whose base
  is the current head.  A publication therefore binds one complete revision
  rather than values gathered from several.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import RLock
import weakref
from typing import Any

from ..errors import WorkspaceError
from ..model import Snapshot


class Lease:
    """A reader's claim on one revision.

    Leases are one-shot: after ``release()`` another call is a no-op.  They
    are also released when the last reference to the lease is collected, via
    the callback registered by the store.
    """

    __slots__ = ("_store_ref", "_revision", "_lease_id", "_released", "__weakref__")

    def __init__(self, store: "RevisionStore", revision: int, lease_id: int) -> None:
        self._store_ref = weakref.ref(store)
        self._revision = revision
        self._lease_id = lease_id
        self._released = False

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        store = self._store_ref()
        if store is not None:
            store._release(self._revision, self._lease_id)

    def __del__(self) -> None:  # pragma: no cover - interpreter timing
        try:
            self.release()
        except Exception:
            pass

    def __enter__(self) -> "Lease":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        state = "released" if self._released else "live"
        return f"Lease(revision={self._revision}, {state})"


@dataclass
class _Slot:
    revision: int
    snapshot: Snapshot
    leases: set[int] = field(default_factory=set)


class RevisionStore:
    """Registry of live revisions and their immutable payloads."""

    def __init__(self) -> None:
        self._slots: dict[int, _Slot] = {}
        self._heads: int | None = None
        self._previous: int | None = None
        self._next_lease = 0
        self._lock = RLock()
        self._reclaimed: set[int] = set()

    # -- insertion ---------------------------------------------------------

    def commit(self, snapshot: Snapshot, *, previous: Snapshot | None = None) -> None:
        """Publish a complete revision as the new head.

        ``previous`` becomes the store's pinned predecessor (the base a new
        preview diffs against).  Older unleased revisions are reclaimed.
        """
        with self._lock:
            head = self._heads
            if previous is not None and previous.revision != head:
                raise WorkspaceError(
                    "revision-order",
                    "the base of a commit is not the current revision",
                    {"base": previous.revision, "head": head},
                )
            if snapshot.revision <= (head or 0):
                raise WorkspaceError(
                    "revision-order",
                    "a committed revision must advance the head",
                    {"revision": snapshot.revision, "head": head},
                )
            self._slots[snapshot.revision] = _Slot(snapshot.revision, snapshot)
            self._heads = snapshot.revision
            self._previous = previous.revision if previous is not None else None
            if previous is not None:
                # The predecessor slot may already exist with leases; amend
                # its payload in place so readers keep their claim.
                self._amend_locked(previous.revision, previous)
            self._reclaim_below_locked(self._previous)

    def amend(self, snapshot: Snapshot) -> None:
        """Replace a live revision's payload with an equivalent complete copy.

        Used after publication recomputes the validated reference list for
        the same revision.  Resources and provenance are shared, so this
        cannot change the values a reader already sees, and leases survive.
        A reclaimed revision is never resurrected; callers detect that by
        catching the error rather than silently publishing stale state.
        """
        with self._lock:
            slot = self._slots.get(snapshot.revision)
            if slot is None:
                raise WorkspaceError(
                    "revision-reclaimed",
                    "the revision to amend is no longer available",
                    {"revision": snapshot.revision},
                )
            slot.snapshot = snapshot

    def _amend_locked(self, revision: int, snapshot: Snapshot) -> None:
        slot = self._slots.get(revision)
        if slot is not None:
            slot.snapshot = snapshot
        else:
            self._slots[revision] = _Slot(revision, snapshot)

    def adopt(self, snapshot: Snapshot) -> None:
        """Insert a snapshot that was reconstructed from disk."""
        with self._lock:
            self._slots[snapshot.revision] = _Slot(snapshot.revision, snapshot)
            if self._heads is None or snapshot.revision > self._heads:
                self._heads = snapshot.revision
                self._previous = None

    # -- leases ------------------------------------------------------------

    def lease(self, revision: int) -> Lease:
        with self._lock:
            slot = self._slots.get(revision)
            if slot is None:
                raise WorkspaceError(
                    "revision-reclaimed",
                    "the requested revision is no longer available",
                    {"revision": revision},
                )
            self._next_lease += 1
            slot.leases.add(self._next_lease)
            return Lease(self, revision, self._next_lease)

    def peek(self, revision: int) -> Snapshot | None:
        with self._lock:
            slot = self._slots.get(revision)
            return None if slot is None else slot.snapshot

    def _release(self, revision: int, lease_id: int) -> None:
        with self._lock:
            slot = self._slots.get(revision)
            if slot is None:
                return
            slot.leases.discard(lease_id)
            if not slot.leases and self._droppable_locked(revision):
                self._drop_locked(revision)

    # -- reclamation -------------------------------------------------------

    def _droppable_locked(self, revision: int) -> bool:
        return revision != self._heads and revision != self._previous

    def _drop_locked(self, revision: int) -> None:
        slot = self._slots.pop(revision, None)
        if slot is not None:
            self._reclaimed.add(revision)
            # Dropping the store's strong reference lets the garbage collector
            # free subtrees no live snapshot shares.
            slot.snapshot = None  # type: ignore[assignment]

    def _reclaim_below_locked(self, boundary: int | None) -> None:
        if boundary is None:
            return
        for revision, slot in list(self._slots.items()):
            if revision < boundary and not slot.leases:
                self._drop_locked(revision)

    def reclaim(self, before_revision: int) -> tuple[int, ...]:
        """Explicitly drop unleased revisions older than the given revision.

        The head and its pinned predecessor are never dropped, and a leased
        revision stays until its last reader releases.
        """
        dropped: list[int] = []
        with self._lock:
            for revision, slot in list(self._slots.items()):
                if revision < before_revision and not slot.leases and self._droppable_locked(revision):
                    self._drop_locked(revision)
                    dropped.append(revision)
        return tuple(sorted(dropped))

    def release_reclaimable(self) -> tuple[int, ...]:
        """Drop every unleased revision that is neither head nor predecessor."""
        return self.reclaim((self._heads or 0) + 1)

    # -- introspection -----------------------------------------------------

    def live_revisions(self) -> tuple[int, ...]:
        with self._lock:
            return tuple(sorted(self._slots))

    def is_reclaimed(self, revision: int) -> bool:
        with self._lock:
            return revision in self._reclaimed

    def head_revision(self) -> int | None:
        with self._lock:
            return self._heads

    def previous_revision(self) -> int | None:
        with self._lock:
            return self._previous

    def lease_count(self, revision: int) -> int:
        with self._lock:
            slot = self._slots.get(revision)
            return 0 if slot is None else len(slot.leases)
