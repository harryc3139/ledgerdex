"""Check that what a proposal points at is real, before a human ever sees it.

This catches invented or misplaced ids. It does not judge whether the evidence supports
the conclusion: that is the approver's job, and the eval's.
"""

import sqlite3

from ledgerdex.models import (
    NoAction,
    ProposedAction,
    Reclassify,
    RecordMissingSale,
    ResolveOversell,
)

_CARD_OF_EVIDENCE = {
    "ledger_event": (
        "SELECT s.card_id FROM ledger_event e JOIN sku s ON s.id = e.sku_id WHERE e.id = ?"
    ),
    "channel_order": (
        "SELECT s.card_id FROM channel_order o JOIN sku s ON s.id = o.sku_id WHERE o.id = ?"
    ),
    "physical_count": (
        "SELECT s.card_id FROM physical_count c JOIN sku s ON s.id = c.sku_id WHERE c.id = ?"
    ),
}


def grounding_problems(
    conn: sqlite3.Connection, card_id: str, proposal: ProposedAction
) -> list[str]:
    """List every reference that does not exist or belongs elsewhere. Empty means grounded.

    `card_id` is the card under investigation. It comes from the caller, not the proposal.
    """
    problems = []
    for item in proposal.evidence:
        row = conn.execute(_CARD_OF_EVIDENCE[item.source], (item.id,)).fetchone()
        problems += _check_card(f"evidence {item.source} {item.id}", row, card_id)

    match proposal:
        case RecordMissingSale():
            sku_ids, order_refs = [proposal.sku_id], [proposal.order_ref]
        case ResolveOversell():
            sku_ids, order_refs = [proposal.sku_id], proposal.order_refs
        case Reclassify():
            sku_ids, order_refs = [proposal.from_sku_id, proposal.to_sku_id], []
        case NoAction():
            sku_ids, order_refs = [], []

    for sku_id in sku_ids:
        row = conn.execute("SELECT card_id FROM sku WHERE id = ?", (sku_id,)).fetchone()
        problems += _check_card(f"sku {sku_id}", row, card_id)
    for ref in order_refs:
        row = conn.execute("SELECT sku_id FROM channel_order WHERE order_ref = ?", (ref,)).fetchone()
        if row is None:
            problems.append(f"order {ref} does not exist")
        elif row["sku_id"] not in sku_ids:
            problems.append(f"order {ref} is for sku {row['sku_id']}, not sku {sku_ids[0]}")
    return problems


def _check_card(label: str, row: sqlite3.Row | None, card_id: str) -> list[str]:
    if row is None:
        return [f"{label} does not exist"]
    if row["card_id"] != card_id:
        return [f"{label} belongs to card {row['card_id']}, not {card_id}"]
    return []
