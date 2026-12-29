"""The only place that writes to audit_log, and the way to read it back."""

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


def read_audit(
    conn: sqlite3.Connection, entity_type: str | None = None, entity_id: str | None = None
) -> list[AuditEntry]:
    """Entries in the order they were written, optionally for one kind of entity or one entity."""
    rows = conn.execute(
        "SELECT * FROM audit_log"
        " WHERE (:entity_type IS NULL OR entity_type = :entity_type)"
        "   AND (:entity_id IS NULL OR entity_id = :entity_id)"
        " ORDER BY id",
        {"entity_type": entity_type, "entity_id": entity_id},
    )
    return [
        AuditEntry(
            id=row["id"],
            ts=row["ts"],
            actor=row["actor"],
            action=row["action"],
            entity_type=row["entity_type"],
            entity_id=row["entity_id"],
            before=_from_json(row["before_json"]),
            after=_from_json(row["after_json"]),
        )
        for row in rows
    ]


def _from_json(text: str | None) -> dict[str, Any] | None:
    return None if text is None else json.loads(text)
