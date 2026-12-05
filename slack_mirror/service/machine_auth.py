from __future__ import annotations

from dataclasses import dataclass
import hmac
import os
import re
from typing import Any


_CLIENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
_SUPPORTED_OPERATIONS = frozenset({"messages.send", "threads.reply"})


def _parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().casefold() in {"1", "true", "yes", "on"}


class MachineAuthError(ValueError):
    def __init__(self, message: str, *, status: int, code: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class MachineAuthClient:
    client_id: str
    token_env: str
    workspaces: frozenset[str]
    operations: frozenset[str]


@dataclass(frozen=True)
class MachineAuthConfig:
    enabled: bool
    clients: tuple[MachineAuthClient, ...]


@dataclass(frozen=True)
class MachineAuthPrincipal:
    client_id: str
    workspace: str
    operation: str


def machine_auth_config(raw_config: dict[str, Any]) -> MachineAuthConfig:
    service = raw_config.get("service")
    service = service if isinstance(service, dict) else {}
    raw = service.get("machine_auth")
    raw = raw if isinstance(raw, dict) else {}
    enabled = _parse_bool(raw.get("enabled"), False)
    raw_clients = raw.get("clients") or []
    if not isinstance(raw_clients, list):
        raise ValueError("service.machine_auth.clients must be a list")

    clients: list[MachineAuthClient] = []
    seen: set[str] = set()
    for item in raw_clients:
        if not isinstance(item, dict):
            raise ValueError("service.machine_auth.clients entries must be objects")
        client_id = str(item.get("client_id") or "").strip()
        token_env = str(item.get("token_env") or "").strip()
        raw_workspaces = item.get("workspaces") or []
        raw_operations = item.get("operations") or []
        if not isinstance(raw_workspaces, list):
            raise ValueError(f"machine auth workspaces must be a list for client: {client_id}")
        if not isinstance(raw_operations, list):
            raise ValueError(f"machine auth operations must be a list for client: {client_id}")
        workspaces = frozenset(str(value).strip() for value in raw_workspaces)
        operations = frozenset(str(value).strip() for value in raw_operations)
        if _CLIENT_ID.fullmatch(client_id) is None:
            raise ValueError("machine auth client_id is invalid")
        if client_id in seen:
            raise ValueError(f"machine auth client_id is duplicated: {client_id}")
        if _ENV_NAME.fullmatch(token_env) is None:
            raise ValueError(f"machine auth token_env is invalid for client: {client_id}")
        if not workspaces or any(not value for value in workspaces):
            raise ValueError(f"machine auth workspaces are required for client: {client_id}")
        if not operations or not operations.issubset(_SUPPORTED_OPERATIONS):
            raise ValueError(f"machine auth operations are invalid for client: {client_id}")
        seen.add(client_id)
        clients.append(
            MachineAuthClient(
                client_id=client_id,
                token_env=token_env,
                workspaces=workspaces,
                operations=operations,
            )
        )
    if enabled and not clients:
        raise ValueError("enabled service.machine_auth requires at least one client")
    return MachineAuthConfig(enabled=enabled, clients=tuple(clients))


def authenticate_machine_request(
    config: MachineAuthConfig,
    *,
    authorization: str,
    client_id: str,
    workspace: str,
    operation: str,
) -> MachineAuthPrincipal:
    if not config.enabled:
        raise MachineAuthError(
            "Machine authentication is not enabled",
            status=401,
            code="MACHINE_AUTH_REQUIRED",
        )
    normalized_client_id = str(client_id or "").strip()
    scheme, separator, token = str(authorization or "").strip().partition(" ")
    if (
        _CLIENT_ID.fullmatch(normalized_client_id) is None
        or not separator
        or scheme.casefold() != "bearer"
        or not token.strip()
    ):
        raise MachineAuthError(
            "Valid machine credentials are required",
            status=401,
            code="MACHINE_AUTH_REQUIRED",
        )
    client = next(
        (candidate for candidate in config.clients if candidate.client_id == normalized_client_id),
        None,
    )
    if client is None:
        raise MachineAuthError(
            "Valid machine credentials are required",
            status=401,
            code="MACHINE_AUTH_REQUIRED",
        )
    expected = str(os.environ.get(client.token_env) or "")
    if not expected:
        raise MachineAuthError(
            "Machine credential is unavailable",
            status=503,
            code="MACHINE_AUTH_UNAVAILABLE",
        )
    if not hmac.compare_digest(token.strip(), expected):
        raise MachineAuthError(
            "Valid machine credentials are required",
            status=401,
            code="MACHINE_AUTH_REQUIRED",
        )
    if workspace not in client.workspaces:
        raise MachineAuthError(
            "Machine credential is not authorized for this workspace",
            status=403,
            code="MACHINE_AUTH_SCOPE_DENIED",
        )
    if operation not in client.operations:
        raise MachineAuthError(
            "Machine credential is not authorized for this operation",
            status=403,
            code="MACHINE_AUTH_SCOPE_DENIED",
        )
    return MachineAuthPrincipal(
        client_id=client.client_id,
        workspace=workspace,
        operation=operation,
    )


def machine_auth_profile(config: MachineAuthConfig) -> dict[str, object]:
    return {
        "supported": True,
        "enabled": config.enabled,
        "scheme": "bearer",
        "clientIdHeader": "X-Slack-Receipts-Client-ID",
        "authorizationHeader": "Authorization",
        "operations": sorted(_SUPPORTED_OPERATIONS),
        "workspaceScoped": True,
        "secretSource": "environment-reference-only",
    }
