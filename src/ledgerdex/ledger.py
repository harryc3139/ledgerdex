"""Append to the ledger, and derive every quantity from it.

`as_of` filters on occurred_at, not recorded_at: a sale entered late still counts from
the moment it happened. Leave it out to include every event.
"""

import sqlite3

from ledgerdex.audit import write_audit
from ledgerdex.models import AuditEntry, LedgerEvent, Variance


def append_event(conn: sqlite3.Connection, event: LedgerEvent) -> LedgerEvent:
    """Store an event and its audit row in the caller's transaction. Never commits."""
    if event.id is not None:
        raise ValueError("event is already stored")
    cursor = conn.execute(
        "INSERT INTO ledger_event"
        " (sku_id, type, qty, channel, ref, reason, actor, occurred_at, recorded_at)"
        " VALUES (:sku_id, :type, :qty, :channel, :ref, :reason, :actor, :occurred_at, :recorded_at)",
        event.model_dump(mode="json", exclude={"id"}),
    )
    stored = event.model_copy(update={"id": cursor.lastrowid})
    write_audit(
        conn,
        AuditEntry(
            ts=stored.recorded_at,
            actor=stored.actor,
            action="APPEND_LEDGER_EVENT",
            entity_type="ledger_event",
            entity_id=str(stored.id),
            after=stored.model_dump(mode="json"),
        ),
    )
    return stored


def on_hand(conn: sqlite3.Connection, sku_id: int, as_of: str | None = None) -> int:
    """Units the books say we hold. LIST and DELIST do not move stock."""
    row = conn.execute(
        "SELECT COALESCE(SUM(CASE type"
        "   WHEN 'RECEIVE' THEN qty WHEN 'SELL' THEN -qty WHEN 'ADJUST' THEN qty ELSE 0 END), 0)"
        " FROM ledger_event"
        " WHERE sku_id = :sku_id AND (:as_of IS NULL OR occurred_at <= :as_of)",
        {"sku_id": sku_id, "as_of": as_of},
    ).fetchone()
    return row[0]


def listed_by_channel(
    conn: sqlite3.Connection, sku_id: int, as_of: str | None = None
) -> dict[str, int]:
    """Units listed per channel: LIST minus DELIST. A SELL does not close a listing."""
    rows = conn.execute(
        "SELECT channel, SUM(CASE type WHEN 'LIST' THEN qty ELSE -qty END) AS listed"
        " FROM ledger_event"
        " WHERE sku_id = :sku_id AND type IN ('LIST', 'DELIST')"
        "   AND (:as_of IS NULL OR occurred_at <= :as_of)"
        " GROUP BY channel HAVING listed <> 0 ORDER BY channel",
        {"sku_id": sku_id, "as_of": as_of},
    )
    return {row["channel"]: row["listed"] for row in rows}


def variance_for_card(conn: sqlite3.Connection, card_id: str) -> list[Variance]:
    """Compare each SKU's latest count with on-hand at that moment.

    SKUs that were never counted are left out: uncounted is unknown, not zero.
    """
    rows = conn.execute(
        "SELECT s.id AS sku_id, s.condition, c.counted_at, c.counted_qty"
        " FROM sku s JOIN physical_count c ON c.id = ("
        "   SELECT id FROM physical_count WHERE sku_id = s.id"
        "   ORDER BY counted_at DESC, id DESC LIMIT 1)"
        " WHERE s.card_id = ? ORDER BY s.id",
        (card_id,),
    ).fetchall()
    return [
        Variance(
            sku_id=row["sku_id"],
            condition=row["condition"],
            counted_at=row["counted_at"],
            counted=row["counted_qty"],
            on_hand=on_hand(conn, row["sku_id"], row["counted_at"]),
        )
        for row in rows
    ]
