"""Record events, orders and counts, and derive every quantity from the ledger.

`as_of` filters on occurred_at, not recorded_at: a sale entered late still counts from
the moment it happened. Leave it out to include every event.
"""

import sqlite3

from ledgerdex.audit import write_audit
from ledgerdex.models import AuditEntry, ChannelOrder, LedgerEvent, PhysicalCount, Variance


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


def import_order(conn: sqlite3.Connection, order: ChannelOrder) -> None:
    """Store one row of the marketplace order feed, with its audit row. Never commits."""
    values = order.model_dump(mode="json", exclude={"id"})
    cursor = conn.execute(
        "INSERT INTO channel_order (channel, order_ref, sku_id, qty, ordered_at)"
        " VALUES (:channel, :order_ref, :sku_id, :qty, :ordered_at)",
        values,
    )
    _audit_seed(conn, "IMPORT_ORDER", "channel_order", cursor.lastrowid, order.ordered_at, values)


def record_count(conn: sqlite3.Connection, count: PhysicalCount) -> None:
    """Store a physical count, with its audit row. Never commits."""
    values = count.model_dump(mode="json", exclude={"id"})
    cursor = conn.execute(
        "INSERT INTO physical_count (sku_id, counted_qty, counted_at, counted_by)"
        " VALUES (:sku_id, :counted_qty, :counted_at, :counted_by)",
        values,
    )
    _audit_seed(conn, "RECORD_COUNT", "physical_count", cursor.lastrowid, count.counted_at, values)


def _audit_seed(
    conn: sqlite3.Connection, action: str, entity_type: str, entity_id: int, ts: str, after: dict
) -> None:
    write_audit(
        conn,
        AuditEntry(
            ts=ts,
            actor="seed",
            action=action,
            entity_type=entity_type,
            entity_id=str(entity_id),
            after=after,
        ),
    )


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
    """Units currently listed per channel.

    LIST opens units; DELIST or a SELL on the same channel closes them. Events are replayed
    in order because a sale with nothing listed must not cancel a later listing.
    """
    rows = conn.execute(
        "SELECT channel, type, qty FROM ledger_event"
        " WHERE sku_id = :sku_id AND channel IS NOT NULL AND type IN ('LIST', 'DELIST', 'SELL')"
        "   AND (:as_of IS NULL OR occurred_at <= :as_of)"
        " ORDER BY occurred_at, id",
        {"sku_id": sku_id, "as_of": as_of},
    )
    listed: dict[str, int] = {}
    for row in rows:
        change = row["qty"] if row["type"] == "LIST" else -row["qty"]
        listed[row["channel"]] = max(0, listed.get(row["channel"], 0) + change)
    return {channel: qty for channel, qty in sorted(listed.items()) if qty}


def variance_for_card(conn: sqlite3.Connection, card_id: str) -> list[Variance]:
    """Compare each SKU's latest count with on-hand at that moment.

    SKUs that were never counted are left out: uncounted is unknown, not zero.
    """
    rows = conn.execute(
        "SELECT s.id AS sku_id, s.condition, c.id AS count_id, c.counted_at, c.counted_qty"
        " FROM sku s JOIN physical_count c ON c.id = ("
        "   SELECT id FROM physical_count WHERE sku_id = s.id"
        "   ORDER BY counted_at DESC, id DESC LIMIT 1)"
        " WHERE s.card_id = ? ORDER BY s.id",
        (card_id,),
    ).fetchall()
    return [
        Variance(
            count_id=row["count_id"],
            sku_id=row["sku_id"],
            condition=row["condition"],
            counted_at=row["counted_at"],
            counted=row["counted_qty"],
            on_hand=on_hand(conn, row["sku_id"], row["counted_at"]),
        )
        for row in rows
    ]
