"""The approver's HTTP API. Thin: each endpoint checks the token and calls approvals.py.

No endpoint creates a proposal or writes the ledger directly.
"""

import secrets
from collections.abc import Callable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from ledgerdex import approvals
from ledgerdex.audit import read_audit
from ledgerdex.authz import Capability, NotAuthorized, Principal, authorize
from ledgerdex.db import connect_ro, connect_rw
from ledgerdex.models import (
    AuditEntry,
    Model,
    PositiveInt,
    ProposalStatus,
    StoredProposal,
    Text,
    utc_now,
)

_STATUS_CODES = {
    NotAuthorized: 403,
    approvals.UnknownProposal: 404,
    approvals.AlreadyDecided: 409,
    approvals.CannotApply: 409,
}


class Rejection(Model):
    reason: Text


def create_app(
    db_path: Path, tokens: Mapping[Principal, str], now: Callable[[], str] = utc_now
) -> FastAPI:
    if not db_path.is_file():
        raise ValueError(f"{db_path} does not exist")
    if not all(tokens.values()) or len(set(tokens.values())) != len(tokens):
        raise ValueError("every principal needs its own non-empty token")

    app = FastAPI(title="ledgerdex")
    bearer = HTTPBearer(auto_error=False)

    def principal(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> Principal:
        sent = credentials.credentials if credentials else ""
        for name, token in tokens.items():
            if secrets.compare_digest(sent.encode(), token.encode()):
                return name
        raise HTTPException(401, "missing or unknown token", {"WWW-Authenticate": "Bearer"})

    Caller = Annotated[Principal, Depends(principal)]

    async def refuse(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, _STATUS_CODES[type(error)])

    for error_type in _STATUS_CODES:
        app.add_exception_handler(error_type, refuse)

    # Connections are opened in the endpoint because SQLite ties each one to its thread.

    @app.get("/proposals")
    def list_proposals(caller: Caller, status: ProposalStatus | None = None) -> list[StoredProposal]:
        with closing(connect_ro(db_path)) as conn:
            return approvals.list_proposals(conn, caller, status)

    @app.get("/proposals/{proposal_id}")
    def get_proposal(caller: Caller, proposal_id: PositiveInt) -> StoredProposal:
        with closing(connect_ro(db_path)) as conn:
            return approvals.get_proposal(conn, caller, proposal_id)

    @app.post("/proposals/{proposal_id}/approve")
    def approve(caller: Caller, proposal_id: PositiveInt) -> StoredProposal:
        with closing(connect_rw(db_path)) as conn, conn:
            return approvals.approve(conn, caller, proposal_id, now())

    @app.post("/proposals/{proposal_id}/reject")
    def reject(caller: Caller, proposal_id: PositiveInt, body: Rejection) -> StoredProposal:
        with closing(connect_rw(db_path)) as conn, conn:
            return approvals.reject(conn, caller, proposal_id, body.reason, now())

    @app.get("/audit")
    def audit(
        caller: Caller, entity_type: str | None = None, entity_id: str | None = None
    ) -> list[AuditEntry]:
        authorize(caller, Capability.READ)
        with closing(connect_ro(db_path)) as conn:
            return read_audit(conn, entity_type, entity_id)

    return app
