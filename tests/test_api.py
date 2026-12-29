import sys
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from ledgerdex import __main__ as cli
from ledgerdex.api import create_app
from ledgerdex.approvals import submit
from ledgerdex.authz import Principal
from ledgerdex.db import connect_ro
from ledgerdex.ledger import append_event, import_order, record_count, variance_for_card
from ledgerdex.models import ChannelOrder, PhysicalCount, proposed_action_adapter

from conftest import CARD_ID, day, event

TOKENS = {Principal.AGENT: "agent-secret", Principal.APPROVER: "approver-secret"}
AGENT = {"Authorization": "Bearer agent-secret"}
APPROVER = {"Authorization": "Bearer approver-secret"}

ENDPOINTS = [
    ("GET", "/proposals"),
    ("GET", "/proposals/1"),
    ("POST", "/proposals/1/approve"),
    ("POST", "/proposals/1/reject"),
    ("GET", "/audit"),
]


@pytest.fixture
def client(conn, db_path):
    """One pending proposal: enter the missing sale that explains a variance of -1."""
    proposal = proposed_action_adapter.validate_python(
        {
            "type": "record_missing_sale",
            "root_cause": "unrecorded_sale",
            "confidence": "high",
            "rationale": "Order A-1 is not in the ledger.",
            "sku_id": 1,
            "quantity": 1,
            "order_ref": "A-1",
            "evidence": [{"source": "channel_order", "id": 1, "note": "no sale"}],
        }
    )
    with conn:
        append_event(conn, event("RECEIVE", 5, 1))
        import_order(
            conn, ChannelOrder(channel="ebay", order_ref="A-1", sku_id=1, qty=1, ordered_at=day(10))
        )
        record_count(
            conn, PhysicalCount(sku_id=1, counted_qty=4, counted_at=day(20), counted_by="seller")
        )
        submit(conn, Principal.AGENT, CARD_ID, proposal, "run-1", day(21))
    with TestClient(create_app(db_path, TOKENS, now=lambda: day(31))) as client:
        yield client


def variance(db_path):
    with closing(connect_ro(db_path)) as conn:
        return [v.variance for v in variance_for_card(conn, CARD_ID)]


def test_these_are_the_only_endpoints(client):
    paths = client.get("/openapi.json").json()["paths"]
    found = {(method.upper(), path) for path, item in paths.items() for method in item}
    assert found == {(method, path.replace("1", "{proposal_id}")) for method, path in ENDPOINTS}


@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "Bearer "},
     {"Authorization": "Basic approver-secret"}, {"Authorization": "Bearer é".encode()}],
    ids=["none", "wrong", "empty", "basic", "non-ascii"],
)
def test_every_endpoint_needs_a_known_token(client, method, path, headers):
    response = client.request(method, path, headers=headers, json={"reason": "x"})
    assert response.status_code == 401
    assert client.get("/proposals/1", headers=APPROVER).json()["status"] == "PENDING"


def test_the_agent_can_read_but_not_decide(client, db_path):
    assert client.get("/proposals", headers=AGENT).status_code == 200
    assert client.post("/proposals/1/approve", headers=AGENT).status_code == 403
    assert client.post("/proposals/1/reject", headers=AGENT, json={"reason": "x"}).status_code == 403
    assert client.get("/proposals/1", headers=AGENT).json()["status"] == "PENDING"
    assert variance(db_path) == [-1]


@pytest.mark.parametrize("path", [path for method, path in ENDPOINTS if method == "GET"])
def test_reading_needs_the_read_capability(client, monkeypatch, path):
    monkeypatch.setattr("ledgerdex.authz.CAPABILITIES", {Principal.APPROVER: frozenset()})
    assert client.get(path, headers=APPROVER).status_code == 403


def test_approving_clears_the_variance_and_a_second_try_is_refused(client, db_path):
    response = client.post("/proposals/1/approve", headers=APPROVER)
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["decided_by"], body["decided_at"]) == ("APPLIED", "approver", day(31))
    assert body["proposal"]["order_ref"] == "A-1"
    assert variance(db_path) == [0]

    again = client.post("/proposals/1/approve", headers=APPROVER)
    assert (again.status_code, again.json()) == (409, {"detail": "proposal 1 is already APPLIED"})
    assert variance(db_path) == [0]

    trail = client.get(
        "/audit", params={"entity_type": "proposed_action", "entity_id": "1"}, headers=APPROVER
    ).json()
    assert [e["action"] for e in trail] == ["SUBMIT_PROPOSAL", "APPROVE_PROPOSAL", "APPLY_PROPOSAL"]


def test_a_proposal_that_no_longer_fits_is_a_conflict(client, conn):
    with conn:
        record_count(
            conn, PhysicalCount(sku_id=1, counted_qty=5, counted_at=day(25), counted_by="seller")
        )
    response = client.post("/proposals/1/approve", headers=APPROVER)
    assert response.status_code == 409 and "latest count" in response.json()["detail"]
    assert client.get("/proposals/1", headers=APPROVER).json()["status"] == "PENDING"


@pytest.mark.parametrize("body", [None, {}, {"reason": ""}, {"reason": "  "}, {"reason": "x", "by": "me"}])
def test_rejecting_needs_a_reason(client, body):
    assert client.post("/proposals/1/reject", headers=APPROVER, json=body).status_code == 422
    assert client.get("/proposals/1", headers=APPROVER).json()["status"] == "PENDING"


def test_rejecting(client, db_path):
    response = client.post("/proposals/1/reject", headers=APPROVER, json={"reason": "Recounted"})
    assert (response.status_code, response.json()["decision_reason"]) == (200, "Recounted")
    assert variance(db_path) == [-1]


def test_the_queue_can_be_filtered(client):
    def ids(**params):
        return [p["id"] for p in client.get("/proposals", params=params, headers=APPROVER).json()]

    assert ids() == ids(status="PENDING") == [1]
    assert ids(status="APPLIED") == []
    assert client.get("/proposals", params={"status": "nope"}, headers=APPROVER).status_code == 422


@pytest.mark.parametrize(("proposal_id", "code"), [("2", 404), ("0", 422), ("x", 422), (str(2**63), 422)])
def test_bad_ids(client, proposal_id, code):
    assert client.get(f"/proposals/{proposal_id}", headers=APPROVER).status_code == code
    assert client.post(f"/proposals/{proposal_id}/approve", headers=APPROVER).status_code == code


@pytest.mark.parametrize(
    "tokens",
    [{Principal.APPROVER: ""}, {Principal.APPROVER: "same", Principal.AGENT: "same"}],
    ids=["empty", "shared"],
)
def test_unsafe_tokens_are_refused(conn, db_path, tokens):
    with pytest.raises(ValueError, match="token"):
        create_app(db_path, tokens)


def test_serve_needs_a_token_and_a_database(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **options: started.append(options))
    monkeypatch.setattr(sys, "argv", ["ledgerdex", "serve", "--db", str(tmp_path / "missing.db")])
    for name in ("AGENT", "APPROVER"):
        monkeypatch.delenv(f"LEDGERDEX_{name}_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="LEDGERDEX_APPROVER_TOKEN"):
        cli.main()
    monkeypatch.setenv("LEDGERDEX_APPROVER_TOKEN", "secret")
    with pytest.raises(SystemExit, match="does not exist"):
        cli.main()
    assert not (tmp_path / "missing.db").exists()
    (tmp_path / "missing.db").touch()
    cli.main()
    assert started == [{"host": "127.0.0.1", "port": 8000}]
