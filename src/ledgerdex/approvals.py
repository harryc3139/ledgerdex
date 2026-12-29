"""The queue between the agent and the ledger. Deciding on proposals comes in M5."""

import sqlite3

from ledgerdex.audit import write_audit
from ledgerdex.authz import Capability, Principal, authorize
from ledgerdex.grounding import grounding_problems
from ledgerdex.models import AuditEntry, ProposedAction


class NotGrounded(Exception):
    pass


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
