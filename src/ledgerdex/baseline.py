"""A few if-statements that solve the same task as the agent, for comparison.

They follow the root cause signatures in docs/DECISIONS.md, which the scenarios were built
from. A high score here says the scenarios are regular, not that the rules would hold up on
a real seller's books.
"""

import sqlite3

from ledgerdex.ledger import variance_for_card
from ledgerdex.models import ProposedAction, proposed_action_adapter


def propose_by_rules(conn: sqlite3.Connection, card_id: str) -> ProposedAction:
    counts = variance_for_card(conn, card_id)
    off = sorted((v for v in counts if v.variance), key=lambda v: v.variance)
    evidence = [
        {"source": "physical_count", "id": v.count_id, "note": f"variance {v.variance:+d}"}
        for v in off
    ]

    def answer(type_: str, cause: str, **fields) -> ProposedAction:
        return proposed_action_adapter.validate_python(
            {
                "type": type_,
                "root_cause": cause,
                "confidence": "medium",
                "rationale": "Matched by rule.",
                "evidence": evidence,
                **fields,
            }
        )

    if len(off) == 2 and off[0].variance == -off[1].variance:
        return answer(
            "reclassify",
            "wrong_condition",
            from_sku_id=off[0].sku_id,
            to_sku_id=off[1].sku_id,
            quantity=off[1].variance,
        )
    if len(off) == 1:
        [gap] = off
        orders = conn.execute(
            "SELECT o.order_ref, o.qty, EXISTS ("
            "   SELECT 1 FROM ledger_event e WHERE e.type = 'SELL' AND e.ref = o.order_ref) AS entered"
            " FROM channel_order o WHERE o.sku_id = ? AND o.ordered_at <= ? ORDER BY o.ordered_at, o.id",
            (gap.sku_id, gap.counted_at),
        ).fetchall()
        for order in orders:
            if not order["entered"] and order["qty"] == -gap.variance:
                return answer(
                    "record_missing_sale",
                    "unrecorded_sale",
                    sku_id=gap.sku_id,
                    quantity=order["qty"],
                    order_ref=order["order_ref"],
                )
        if gap.variance > 0 and gap.on_hand < 0 and orders:
            return answer(
                "resolve_oversell",
                "double_listed",
                sku_id=gap.sku_id,
                quantity=gap.variance,
                order_refs=[orders[-1]["order_ref"]],
            )
    return answer("no_action", "insufficient_evidence")
