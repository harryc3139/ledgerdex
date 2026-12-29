"""Runs the agent, then stores what it did. The agent never sees the writable connection."""

import sqlite3
from contextlib import closing
from pathlib import Path

import anthropic

from ledgerdex.agent import MODEL, AgentRun, investigate
from ledgerdex.approvals import submit
from ledgerdex.audit import write_audit
from ledgerdex.authz import Principal
from ledgerdex.db import connect_ro, connect_rw
from ledgerdex.models import AuditEntry

RUN_SUMMARY = {
    "outcome",
    "detail",
    "model",
    "models",
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
}


def run_agent(
    client: anthropic.Anthropic, db_path: Path, card_id: str, ts: str, model: str = MODEL
) -> tuple[AgentRun, int | None]:
    """Investigate one card. Returns the run and the queued proposal's id, if there is one."""
    with closing(connect_ro(db_path)) as conn:
        run = investigate(client, conn, card_id, model)
    with closing(connect_rw(db_path)) as conn:
        with conn:  # committed first, so the trail survives if queueing fails
            _audit_run(conn, run, ts)
        if run.proposal is None:
            return run, None
        with conn:
            return run, submit(conn, Principal.AGENT, card_id, run.proposal, run.run_id, ts)


def _audit_run(conn: sqlite3.Connection, run: AgentRun, ts: str) -> None:
    """One TOOL_CALL per call, then one AGENT_RUN however it ended.

    The run_id is their entity_id, and SUBMIT_PROPOSAL carries it too, which links them.
    """

    def audit(action: str, after: dict) -> None:
        write_audit(
            conn,
            AuditEntry(
                ts=ts,
                actor="agent",
                action=action,
                entity_type="agent_run",
                entity_id=run.run_id,
                after={"card_id": run.card_id} | after,
            ),
        )

    for call in run.tool_calls:
        audit("TOOL_CALL", call.model_dump(mode="json"))
    audit("AGENT_RUN", run.model_dump(mode="json", include=RUN_SUMMARY))
