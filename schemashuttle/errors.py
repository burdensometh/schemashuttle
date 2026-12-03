"""Domain errors with stable machine-readable codes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(eq=False)
class SchemaShuttleError(Exception):
    code: str
    message: str
    details: dict[str, Any] | None = None

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def as_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            value["details"] = self.details
        return value


class DecodeError(SchemaShuttleError):
    pass


class SchemaError(SchemaShuttleError):
    pass


class ComposeError(SchemaShuttleError):
    pass


class ReferenceError(SchemaShuttleError):
    pass


class ArtifactError(SchemaShuttleError):
    pass


class WorkspaceError(SchemaShuttleError):
    pass


class RebaseError(SchemaShuttleError):
    pass

