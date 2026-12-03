"""Small user-facing service facade."""

from __future__ import annotations

from pathlib import Path
from threading import RLock
from typing import Any, Iterable, Mapping

from ..disclosure import DisclosurePolicy
from ..errors import WorkspaceError
from ..model import Layer, ResourceId
from ..schema import SchemaRegistry, builtin_registry
from .workspace import Workspace


class SchemaShuttleService:
    def __init__(self, registry: SchemaRegistry | None = None) -> None:
        self.registry = registry or builtin_registry()
        self._workspaces: dict[str, Workspace] = {}
        self._lock = RLock()

    def create_workspace(self, workspace_id: str) -> Workspace:
        with self._lock:
            if not workspace_id or workspace_id in self._workspaces:
                raise WorkspaceError("workspace-exists", "workspace id is empty or already exists", {"workspace_id": workspace_id})
            workspace = Workspace(workspace_id, self.registry)
            self._workspaces[workspace_id] = workspace
            return workspace

    def workspace(self, workspace_id: str) -> Workspace:
        with self._lock:
            try:
                return self._workspaces[workspace_id]
            except KeyError as exc:
                raise WorkspaceError("workspace-missing", "workspace does not exist", {"workspace_id": workspace_id}) from exc

    def apply(self, workspace_id: str, operation_id: str, layers: Iterable[Layer]) -> dict[str, Any]:
        return self.workspace(workspace_id).apply(operation_id, layers).as_dict()

    def preview(self, workspace_id: str) -> dict[str, Any]:
        return self.workspace(workspace_id).preview().as_dict()

    def explain(self, workspace_id: str, resource: str, path: str) -> dict[str, Any] | None:
        return self.workspace(workspace_id).explain(resource, path)

    def audit_view(self, workspace_id: str) -> dict[str, Any]:
        return self.workspace(workspace_id).audit_view()

    def verify_publication(self, workspace_id: str, path: str | Path) -> dict[str, Any]:
        return self.workspace(workspace_id).verify_publication(path)

    def publish(
        self,
        workspace_id: str,
        operation_id: str,
        path: str | Path,
        policy: DisclosurePolicy | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        operation, publication = self.workspace(workspace_id).publish(operation_id, path, policy)
        return {"operation": operation.as_dict(), "publication": publication.as_dict()}

