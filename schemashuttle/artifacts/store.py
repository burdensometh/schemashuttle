"""Versioned local bundle store with atomic activation and rollback."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from ..errors import ArtifactError
from ..model import Snapshot
from .bundle import BundleReader, BundleWriter, PublicationReceipt


_VERSION = re.compile(r"^revision-(?P<revision>[0-9]{8})-(?P<digest>[0-9a-f]{12})\.json$")


@dataclass(frozen=True)
class StoredBundle:
    revision: int
    digest_prefix: str
    path: Path
    active: bool


class BundleStore:
    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.pointer = self.directory / "current.json"

    def publish(self, snapshot: Snapshot) -> PublicationReceipt:
        bundle = BundleWriter().build(snapshot)
        name = f"revision-{snapshot.revision:08d}-{bundle['digest'][:12]}.json"
        target = self.directory / name
        receipt = BundleWriter().write(snapshot, target)
        self._activate(name, receipt.digest)
        return receipt

    def _activate(self, name: str, digest: str) -> None:
        target = self.directory / name
        snapshot = BundleReader().read(target)
        body = {"format": "schemashuttle.pointer/v1", "file": name, "digest": digest, "revision": snapshot.revision}
        fd, temporary = tempfile.mkstemp(prefix=".current.", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(body, handle, sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.pointer)
        except Exception:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise

    def current(self) -> Snapshot:
        try:
            pointer = json.loads(self.pointer.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ArtifactError("store-pointer", "active bundle pointer cannot be read") from exc
        path = self.directory / str(pointer.get("file", ""))
        snapshot = BundleReader().read(path)
        bundle = json.loads(path.read_text(encoding="utf-8"))
        if bundle.get("digest") != pointer.get("digest"):
            raise ArtifactError("store-pointer-digest", "active pointer digest differs from selected bundle")
        return snapshot

    def list(self) -> tuple[StoredBundle, ...]:
        active_name = None
        if self.pointer.exists():
            try:
                active_name = json.loads(self.pointer.read_text(encoding="utf-8")).get("file")
            except json.JSONDecodeError:
                active_name = None
        output = []
        for path in sorted(self.directory.iterdir()):
            match = _VERSION.match(path.name)
            if match:
                output.append(StoredBundle(int(match.group("revision")), match.group("digest"), path, path.name == active_name))
        return tuple(output)

    def rollback(self, revision: int) -> Snapshot:
        matches = [item for item in self.list() if item.revision == revision]
        if len(matches) != 1:
            raise ArtifactError("store-revision", "rollback revision is missing or ambiguous", {"revision": revision})
        bundle = json.loads(matches[0].path.read_text(encoding="utf-8"))
        self._activate(matches[0].path.name, str(bundle["digest"]))
        return self.current()
