"""Conflict policy for peer layers."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ConflictPolicy:
    peer_write: str = "error"  # error, later-wins
    immutable_write: str = "error"

    def __post_init__(self) -> None:
        if self.peer_write not in {"error", "later-wins"}:
            raise ValueError("peer_write must be error or later-wins")
        if self.immutable_write not in {"error", "later-wins"}:
            raise ValueError("immutable_write must be error or later-wins")

