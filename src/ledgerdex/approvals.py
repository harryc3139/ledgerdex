"""The queue between the agent and the ledger: submit, approve, reject.

Approving is the only way a proposal reaches the ledger. The decision, the ledger events and
their audit rows share the caller's transaction, so either all of them happen or none do.
Call these inside `with conn:`.
"""

import sqlite3

from ledgerdex.audit import write_audit
from ledgerdex.authz import Capability, Principal, authorize
from ledgerdex.grounding import grounding_problems
from ledgerdex.ledger import append_event, variance_for_card
from ledgerdex.models import (
    AuditEntry,
    ChannelOrder,
    EventType,
    LedgerEvent,
    NoAction,
    ProposalStatus,
    ProposedAction,
    Reclassify,
    RecordMissingSale,
    ResolveOversell,
    StoredProposal,
    Variance,
    proposed_action_adapter,
)


class NotGrounded(Exception):
    pass


class UnknownProposal(Exception):
    pass


class AlreadyDecided(Exception):
    pass


class CannotApply(Exception):
    """The proposal no longer fits the records. It stays PENDING, for the approver to reject."""


def submit(
    conn: sqlite3.Connection,
    principal: Principal,
    card_id: str,
    proposal: ProposedAction,
    run_id: str,
    ts: str,
) -> int:
    """Queue a proposal as PENDING, with its audit row, and return its id. Never commits.

    Evidence is checked again here because this is the gate: nothing ungrounded may reach a
    human, whichever code calls this.
    """
    authorize(principal, Capability.PROPOSE)
    if problems := grounding_problems(conn, card_id, proposal):
        raise NotGrounded("; ".join(problems))
    cursor = conn.execute(
        "INSERT INTO proposed_action (card_id, payload_json, created_by, created_at)"
        " VALUES (?, ?, ?, ?)",
        (card_id, proposal.model_dump_json(), principal.value, ts),
    )
    write_audit(
        conn,
        AuditEntry(
            ts=ts,
            actor=principal.value,
            action="SUBMIT_PROPOSAL",
            entity_type="proposed_action",
            entity_id=str(cursor.lastrowid),
            after={
                "run_id": run_id,
                "card_id": card_id,
                "status": "PENDING",
                "proposal": proposal.model_dump(mode="json"),
            },
        ),
    )
    return cursor.lastrowid


def get_proposal(conn: sqlite3.Connection, principal: Principal, proposal_id: int) -> StoredProposal:
    authorize(principal, Capability.READ)
    return _load(conn, proposal_id)


def list_proposals(
    conn: sqlite3.Connection, principal: Principal, status: ProposalStatus | None = None
) -> list[StoredProposal]:
    """Oldest first."""
    authorize(principal, Capability.READ)
    rows = conn.execute(
        "SELECT * FROM proposed_action WHERE (:status IS NULL OR status = :status) ORDER BY id",
        {"status": status},
    )
    return [_stored(row) for row in rows]


def approve(
    conn: sqlite3.Connection, principal: Principal, proposal_id: int, ts: str
) -> StoredProposal:
    """Accept a proposal and correct the ledger as it says. Never commits."""
    authorize(principal, Capability.APPROVE)
    stored = _decide(conn, principal, proposal_id, ProposalStatus.APPROVED, None, ts)
    if not isinstance(stored.proposal, NoAction):
        _apply(conn, principal, stored, ts)
    return _load(conn, proposal_id)


def reject(
    conn: sqlite3.Connection, principal: Principal, proposal_id: int, reason: str, ts: str
) -> StoredProposal:
    """Turn a proposal down. The ledger does not change. Never commits."""
    authorize(principal, Capability.REJECT)
    return _decide(conn, principal, proposal_id, ProposalStatus.REJECTED, reason, ts)


def _decide(
    conn: sqlite3.Connection,
    principal: Principal,
    proposal_id: int,
    status: ProposalStatus,
    reason: str | None,
    ts: str,
) -> StoredProposal:
    # Update before reading anything. This takes the write lock, so of two approvals at the
    # same moment the second waits here and then finds nothing PENDING.
    cursor = conn.execute(
        "UPDATE proposed_action SET status = ?, decided_by = ?, decided_at = ?, decision_reason = ?"
        " WHERE id = ? AND status = 'PENDING'",
        (status, principal, ts, reason, proposal_id),
    )
    stored = _load(conn, proposal_id)
    if cursor.rowcount == 0:
        raise AlreadyDecided(f"proposal {proposal_id} is already {stored.status}")
    after = {"status": status.value} | ({"reason": reason} if reason else {})
    action = "REJECT_PROPOSAL" if status is ProposalStatus.REJECTED else "APPROVE_PROPOSAL"
    _audit(conn, principal, action, proposal_id, {"status": "PENDING"}, after, ts)
    return stored


def _apply(
    conn: sqlite3.Connection, principal: Principal, stored: StoredProposal, ts: str
) -> None:
    before = {v.sku_id: v for v in variance_for_card(conn, stored.card_id)}
    events = [
        append_event(conn, event) for event in _corrections(conn, principal, stored, before, ts)
    ]
    after = {v.sku_id: v for v in variance_for_card(conn, stored.card_id)}
    touched = sorted({e.sku_id for e in events})
    for sku_id in touched:
        _check_closer(before[sku_id], after[sku_id])
    conn.execute("UPDATE proposed_action SET status = 'APPLIED' WHERE id = ?", (stored.id,))
    _audit(
        conn,
        principal,
        "APPLY_PROPOSAL",
        stored.id,
        {"status": "APPROVED", "skus": [_summary(before[s]) for s in touched]},
        {
            "status": "APPLIED",
            "skus": [_summary(after[s]) for s in touched],
            "ledger_event_ids": [e.id for e in events],
        },
        ts,
    )


def _corrections(
    conn: sqlite3.Connection,
    principal: Principal,
    stored: StoredProposal,
    counts: dict[int, Variance],
    ts: str,
) -> list[LedgerEvent]:
    """The ledger events a proposal stands for.

    occurred_at is when the books should have changed and recorded_at is now. A missing sale
    happened when the order did. An adjustment is dated to the count that revealed it.
    """

    def event(sku_id: int, type_: EventType, qty: int, why: str, **fields) -> LedgerEvent:
        if sku_id not in counts:
            raise CannotApply(f"sku {sku_id} was never counted, so there is nothing to correct")
        return LedgerEvent(
            sku_id=sku_id,
            type=type_,
            qty=qty,
            reason=f"Proposal {stored.id}: {why}",
            actor=principal.value,
            recorded_at=ts,
            **{"occurred_at": counts[sku_id].counted_at} | fields,
        )

    match stored.proposal:
        case RecordMissingSale() as p:
            order = _order_with_room(conn, p.order_ref, p.quantity)
            return [
                event(
                    p.sku_id,
                    EventType.SELL,
                    p.quantity,
                    "sale was never entered",
                    channel=order.channel,
                    ref=order.order_ref,
                    occurred_at=order.ordered_at,
                )
            ]
        case ResolveOversell() as p:
            why = f"sold more than existed, orders {', '.join(p.order_refs)}"
            return [event(p.sku_id, EventType.ADJUST, p.quantity, why)]
        case Reclassify() as p:
            return [
                event(p.from_sku_id, EventType.ADJUST, -p.quantity, f"moved to sku {p.to_sku_id}"),
                event(p.to_sku_id, EventType.ADJUST, p.quantity, f"moved from sku {p.from_sku_id}"),
            ]
        case other:
            raise TypeError(f"{other.type} does not change the ledger")


def _order_with_room(conn: sqlite3.Connection, order_ref: str, quantity: int) -> ChannelOrder:
    """Refuse to enter more units of an order than were ordered, so no sale is entered twice."""
    row = conn.execute("SELECT * FROM channel_order WHERE order_ref = ?", (order_ref,)).fetchone()
    order = ChannelOrder.model_validate(dict(row))
    entered = conn.execute(
        "SELECT COALESCE(SUM(qty), 0) FROM ledger_event WHERE type = 'SELL' AND ref = ?", (order_ref,)
    ).fetchone()[0]
    if entered + quantity > order.qty:
        raise CannotApply(
            f"order {order_ref} is for {order.qty} and the ledger already has {entered},"
            f" so {quantity} more cannot be entered"
        )
    return order


def _check_closer(before: Variance, after: Variance) -> None:
    """The correction must shrink the gap to the latest count, and not overshoot it.

    This stops a second proposal for a problem already fixed, and one overtaken by a recount.
    """
    old, new = before.variance, after.variance
    if new == old or not min(old, 0) <= new <= max(old, 0):
        raise CannotApply(
            f"sku {before.sku_id} is off by {old:+d} at its latest count and this would make it"
            f" {new:+d}"
        )


def _summary(v: Variance) -> dict[str, int]:
    return {"sku_id": v.sku_id, "counted": v.counted, "on_hand": v.on_hand, "variance": v.variance}


def _load(conn: sqlite3.Connection, proposal_id: int) -> StoredProposal:
    row = conn.execute("SELECT * FROM proposed_action WHERE id = ?", (proposal_id,)).fetchone()
    if row is None:
        raise UnknownProposal(f"proposal {proposal_id} does not exist")
    return _stored(row)


def _stored(row: sqlite3.Row) -> StoredProposal:
    values = dict(row)
    del values["root_cause"]  # a copy of the payload's, kept for queries
    proposal = proposed_action_adapter.validate_json(values.pop("payload_json"))
    return StoredProposal(proposal=proposal, **values)


def _audit(
    conn: sqlite3.Connection,
    principal: Principal,
    action: str,
    proposal_id: int,
    before: dict,
    after: dict,
    ts: str,
) -> None:
    write_audit(
        conn,
        AuditEntry(
            ts=ts,
            actor=principal.value,
            action=action,
            entity_type="proposed_action",
            entity_id=str(proposal_id),
            before=before,
            after=after,
        ),
    )
