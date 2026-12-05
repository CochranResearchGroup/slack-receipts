from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen


WAKE_SCHEMA = "slack_receipts_listener_wake_v1"


def validate_loopback_webhook_target(target: str) -> str:
    value = str(target or "").strip()
    parsed = urlparse(value)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("webhook listener target must be an http loopback URL")
    if parsed.username or parsed.password or parsed.fragment:
        raise ValueError("webhook listener target cannot contain credentials or a fragment")
    if not parsed.port:
        raise ValueError("webhook listener target requires an explicit port")
    if not parsed.path or parsed.path == "/":
        raise ValueError("webhook listener target requires an explicit path")
    return value


def dispatch_listener_webhooks(
    conn,
    *,
    workspace_id: int,
    delivery_ids: list[int] | None = None,
    limit: int = 25,
    timeout_seconds: float = 2.0,
) -> dict[str, int]:
    params: list[Any] = [workspace_id]
    where = ["d.workspace_id = ?", "d.status = 'pending'", "l.enabled = 1", "l.delivery_mode = 'webhook'"]
    if delivery_ids is not None:
        if not delivery_ids:
            return {"attempted": 0, "accepted": 0, "errored": 0}
        placeholders = ",".join("?" for _ in delivery_ids)
        where.append(f"d.id IN ({placeholders})")
        params.extend(delivery_ids)
    params.append(max(1, min(int(limit), 100)))
    rows = conn.execute(
        f"""
        SELECT d.id, d.listener_id, d.event_type, d.source_kind, d.source_ref,
               l.target, w.name AS workspace
        FROM listener_deliveries d
        JOIN listeners l ON l.id = d.listener_id AND l.workspace_id = d.workspace_id
        JOIN workspaces w ON w.id = d.workspace_id
        WHERE {' AND '.join(where)}
        ORDER BY d.id ASC
        LIMIT ?
        """,
        tuple(params),
    ).fetchall()

    accepted = 0
    errored = 0
    for row in rows:
        try:
            target = validate_loopback_webhook_target(str(row["target"] or ""))
            body = json.dumps(
                {
                    "schema": WAKE_SCHEMA,
                    "workspace": str(row["workspace"]),
                    "listener_id": int(row["listener_id"]),
                    "delivery_id": int(row["id"]),
                    "event_type": str(row["event_type"]),
                    "source_kind": str(row["source_kind"]),
                    "source_ref": row["source_ref"],
                },
                separators=(",", ":"),
            ).encode("utf-8")
            request = Request(
                target,
                data=body,
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(request, timeout=timeout_seconds) as response:
                if 200 <= int(response.status) < 300:
                    accepted += 1
                else:
                    errored += 1
        except Exception:  # noqa: BLE001 - queue retention is the retry contract
            errored += 1
    return {"attempted": len(rows), "accepted": accepted, "errored": errored}
