"""The only place that writes to audit_log."""

import json
import sqlite3
from typing import Any

from ledgerdex.models import AuditEntry


def _to_json(value: dict[str, Any] | None) -> str | None:
    return None if value is None else json.dumps(value, sort_keys=True)


def write_audit(conn: sqlite3.Connection, entry: AuditEntry) -> None:
    """Add an audit row to the caller's transaction. Never commits."""
    conn.execute(
        "INSERT INTO audit_log (ts, actor, action, entity_type, entity_id, before_json, after_json)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            entry.ts,
            entry.actor,
            entry.action,
            entry.entity_type,
            entry.entity_id,
            _to_json(entry.before),
            _to_json(entry.after),
        ),
    )
