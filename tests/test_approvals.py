import json
import sqlite3
import threading
from contextlib import closing

import pytest

from ledgerdex import approvals
from ledgerdex.approvals import AlreadyDecided, CannotApply, UnknownProposal, approve, reject, submit
from ledgerdex.audit import read_audit
from ledgerdex.authz import NotAuthorized, Principal
from ledgerdex.db import connect_rw
from ledgerdex.ledger import append_event, import_order, record_count, variance_for_card
from ledgerdex.models import (
    ChannelOrder,
    PhysicalCount,
    ProposalStatus,
    RootCause,
    proposed_action_adapter,
)
from ledgerdex.scenarios import build_scenario, load_specs

from conftest import CARD_ID, day, event

NOW = day(31)
AGENT, APPROVER = Principal.AGENT, Principal.APPROVER


def propose(conn, type_, cause, card_id=CARD_ID, **fields):
    evidence = conn.execute(
        "SELECT c.id FROM physical_count c JOIN sku s ON s.id = c.sku_id WHERE s.card_id = ?", (card_id,)
    ).fetchone()
    proposal = proposed_action_adapter.validate_python(
        {
            "type": type_,
            "root_cause": cause,
            "confidence": "high",
            "rationale": "test",
            "evidence": [{"source": "physical_count", "id": evidence[0], "note": "the gap"}],
            **fields,
        }
    )
    with conn:
        return submit(conn, AGENT, card_id, proposal, "run-1", day(30))


def missing_sale(conn, **fields):
    values = {"sku_id": 1, "quantity": 1, "order_ref": "A-1"} | fields
    return propose(conn, "record_missing_sale", "unrecorded_sale", **values)


def count(conn, sku_id, qty, on=20):
    with conn:
        record_count(
            conn, PhysicalCount(sku_id=sku_id, counted_qty=qty, counted_at=day(on), counted_by="seller")
        )


def variances(conn, card_id=CARD_ID):
    return {v.sku_id: v.variance for v in variance_for_card(conn, card_id)}


def ledger(conn):
    return [tuple(r) for r in conn.execute("SELECT * FROM ledger_event ORDER BY id")]


def status(conn, proposal_id):
    return conn.execute("SELECT status FROM proposed_action WHERE id = ?", (proposal_id,)).fetchone()[0]


@pytest.fixture
def desk(conn):
    """Five received, one eBay order never entered, four counted: a variance of -1."""
    with conn:
        append_event(conn, event("RECEIVE", 5, 1))
        import_order(
            conn, ChannelOrder(channel="ebay", order_ref="A-1", sku_id=1, qty=1, ordered_at=day(10))
        )
    count(conn, 1, 4)
    return conn


# Applying each action


def right_proposal(conn, spec):
    """What a correct agent would propose, worked out from the answer key."""
    skus = dict(conn.execute("SELECT condition, id FROM sku WHERE card_id = ?", (spec.card_id,)).fetchall())
    sku = skus[spec.condition]
    orders = "SELECT order_ref FROM channel_order o WHERE sku_id = ? AND ordered_at < ?"
    counted_at = conn.execute("SELECT MAX(counted_at) FROM physical_count").fetchone()[0]
    match spec.root_cause:
        case RootCause.UNRECORDED_SALE:
            missing = " AND NOT EXISTS (SELECT 1 FROM ledger_event e WHERE e.ref = o.order_ref)"
            [(ref,)] = conn.execute(orders + missing, (sku, counted_at)).fetchall()
            fields = {"type_": "record_missing_sale", "sku_id": sku, "order_ref": ref}
        case RootCause.DOUBLE_LISTED:
            ref = conn.execute(orders + " ORDER BY ordered_at DESC", (sku, counted_at)).fetchone()[0]
            fields = {"type_": "resolve_oversell", "sku_id": sku, "order_refs": [ref]}
        case RootCause.WRONG_CONDITION:
            fields = {"type_": "reclassify", "from_sku_id": sku, "to_sku_id": skus[spec.counted_as]}
        case RootCause.INSUFFICIENT_EVIDENCE:
            return propose(conn, "no_action", spec.root_cause, spec.card_id)
    return propose(conn, cause=spec.root_cause, card_id=spec.card_id, quantity=spec.quantity, **fields)


@pytest.mark.parametrize("spec", load_specs(), ids=lambda s: f"{s.id}-{s.root_cause}")
def test_approving_the_right_answer_clears_the_variance(db_path, spec):
    with closing(connect_rw(db_path)) as conn:
        build_scenario(conn, spec)
        before, books = variances(conn, spec.card_id), ledger(conn)
        assert any(before.values())
        proposal_id = right_proposal(conn, spec)
        with conn:
            stored = approve(conn, APPROVER, proposal_id, "2026-02-10T12:00:00Z")
        assert (stored.decided_by, stored.decided_at) == ("approver", "2026-02-10T12:00:00Z")
        if spec.root_cause is RootCause.INSUFFICIENT_EVIDENCE:
            assert stored.status is ProposalStatus.APPROVED
            assert (variances(conn, spec.card_id), ledger(conn)) == (before, books)
        else:
            assert stored.status is ProposalStatus.APPLIED
            assert not any(variances(conn, spec.card_id).values())
            assert ledger(conn)[: len(books)] == books


def test_a_missing_sale_is_dated_to_its_order(desk):
    proposal_id = missing_sale(desk)
    with desk:
        approve(desk, APPROVER, proposal_id, NOW)
    row = dict(desk.execute("SELECT * FROM ledger_event ORDER BY id DESC").fetchone())
    assert row | {"id": 0} == {
        "id": 0,
        "sku_id": 1,
        "type": "SELL",
        "qty": 1,
        "channel": "ebay",
        "ref": "A-1",
        "reason": f"Proposal {proposal_id}: sale was never entered",
        "actor": "approver",
        "occurred_at": day(10),
        "recorded_at": NOW,
    }


def test_reclassify_moves_units_between_conditions(conn):
    with conn:
        append_event(conn, event("RECEIVE", 3, 1))
        append_event(conn, event("RECEIVE", 2, 1, sku_id=2))
    count(conn, 1, 1, on=20)
    count(conn, 2, 4, on=21)
    proposal_id = propose(conn, "reclassify", "wrong_condition", from_sku_id=1, to_sku_id=2, quantity=2)
    with conn:
        approve(conn, APPROVER, proposal_id, NOW)
    rows = conn.execute("SELECT sku_id, type, qty, occurred_at FROM ledger_event WHERE id > 2").fetchall()
    assert [tuple(r) for r in rows] == [(1, "ADJUST", -2, day(20)), (2, "ADJUST", 2, day(21))]
    assert variances(conn) == {1: 0, 2: 0}


# The trail


def test_every_step_is_audited(desk):
    proposal_id = missing_sale(desk)
    with desk:
        approve(desk, APPROVER, proposal_id, NOW)
    trail = read_audit(desk, "proposed_action", str(proposal_id))
    assert [(e.action, e.actor) for e in trail] == [
        ("SUBMIT_PROPOSAL", "agent"),
        ("APPROVE_PROPOSAL", "approver"),
        ("APPLY_PROPOSAL", "approver"),
    ]
    assert (trail[1].before, trail[1].after) == ({"status": "PENDING"}, {"status": "APPROVED"})
    assert trail[2].before == {
        "status": "APPROVED",
        "skus": [{"sku_id": 1, "counted": 4, "on_hand": 5, "variance": -1}],
    }
    [event_id] = trail[2].after["ledger_event_ids"]
    assert trail[2].after == {
        "status": "APPLIED",
        "skus": [{"sku_id": 1, "counted": 4, "on_hand": 4, "variance": 0}],
        "ledger_event_ids": [event_id],
    }
    [written] = read_audit(desk, "ledger_event", str(event_id))
    assert (written.action, written.actor, written.ts) == ("APPEND_LEDGER_EVENT", "approver", NOW)


def test_rejecting_records_the_reason_and_leaves_the_ledger_alone(desk):
    proposal_id, books = missing_sale(desk), ledger(desk)
    with desk:
        stored = reject(desk, APPROVER, proposal_id, "Buyer cancelled", NOW)
    assert (stored.status, stored.decision_reason) == ("REJECTED", "Buyer cancelled")
    assert ledger(desk) == books
    last = read_audit(desk, "proposed_action", str(proposal_id))[-1]
    assert (last.action, last.after) == (
        "REJECT_PROPOSAL",
        {"status": "REJECTED", "reason": "Buyer cancelled"},
    )


# Refusals. None of them may leave anything behind.


def snapshot(conn):
    tables = ("ledger_event", "proposed_action", "audit_log")
    return [[tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables]


def refused(conn, error, call, *args):
    before = snapshot(conn)
    with pytest.raises(error) as caught:
        with conn:
            call(conn, *args)
    assert snapshot(conn) == before
    return str(caught.value)


def test_the_agent_can_decide_nothing(desk):
    proposal_id = missing_sale(desk)
    refused(desk, NotAuthorized, approve, AGENT, proposal_id, NOW)
    refused(desk, NotAuthorized, reject, AGENT, proposal_id, "no", NOW)


@pytest.mark.parametrize("first", ["approve", "reject"])
def test_a_decision_is_final(desk, first):
    proposal_id = missing_sale(desk)
    with desk:
        if first == "approve":
            approve(desk, APPROVER, proposal_id, NOW)
        else:
            reject(desk, APPROVER, proposal_id, "no", NOW)
    refused(desk, AlreadyDecided, approve, APPROVER, proposal_id, NOW)
    refused(desk, AlreadyDecided, reject, APPROVER, proposal_id, "no", NOW)


def test_an_unknown_proposal_is_refused(desk):
    refused(desk, UnknownProposal, approve, APPROVER, 99, NOW)


def test_the_same_fix_cannot_be_applied_twice(desk):
    """Two runs on one card can queue the same fix twice."""
    first, second = missing_sale(desk), missing_sale(desk)
    with desk:
        approve(desk, APPROVER, first, NOW)
    assert "already has 1" in refused(desk, CannotApply, approve, APPROVER, second, NOW)
    assert status(desk, second) == "PENDING"
    with desk:
        assert reject(desk, APPROVER, second, "Duplicate", NOW).status == "REJECTED"


def test_a_sale_cannot_exceed_its_order(desk):
    count(desk, 1, 2, on=21)  # short by 3, so only the order's size stands in the way
    assert "is for 1" in refused(desk, CannotApply, approve, APPROVER, missing_sale(desk, quantity=2), NOW)


@pytest.mark.parametrize(
    ("counted", "quantity"),
    [(5, 1), (4, 1), (6, 2), (7, 3)],
    ids=["no gap", "wrong direction", "overshoots", "overshoots but ends closer"],
)
def test_a_correction_must_move_the_book_towards_the_count(desk, counted, quantity):
    count(desk, 1, counted, on=21)  # the book says 5
    proposal_id = propose(
        desk, "resolve_oversell", "double_listed", sku_id=1, quantity=quantity, order_refs=["A-1"]
    )
    assert "latest count" in refused(desk, CannotApply, approve, APPROVER, proposal_id, NOW)


def test_a_partial_correction_is_allowed(desk):
    count(desk, 1, 2, on=21)
    proposal_id = missing_sale(desk)
    with desk:
        approve(desk, APPROVER, proposal_id, NOW)
    assert variances(desk) == {1: -2}


def test_a_sale_after_the_count_explains_nothing(desk):
    with desk:
        import_order(
            desk, ChannelOrder(channel="ebay", order_ref="LATE", sku_id=1, qty=1, ordered_at=day(25))
        )
    refused(desk, CannotApply, approve, APPROVER, missing_sale(desk, order_ref="LATE"), NOW)


def test_an_uncounted_condition_is_not_corrected(desk):
    proposal_id = propose(desk, "reclassify", "wrong_condition", from_sku_id=1, to_sku_id=2, quantity=1)
    assert "never counted" in refused(desk, CannotApply, approve, APPROVER, proposal_id, NOW)


@pytest.mark.parametrize("fail_at", [1, 2, 3], ids=["approve row", "ledger row", "apply row"])
def test_a_failure_partway_changes_nothing(desk, monkeypatch, fail_at):
    proposal_id = missing_sale(desk)
    real, calls = approvals.write_audit, []

    def flaky(conn, entry):
        calls.append(entry.action)
        if len(calls) == fail_at:
            raise sqlite3.OperationalError("disk full")
        real(conn, entry)

    monkeypatch.setattr("ledgerdex.approvals.write_audit", flaky)
    monkeypatch.setattr("ledgerdex.ledger.write_audit", flaky)
    refused(desk, sqlite3.OperationalError, approve, APPROVER, proposal_id, NOW)
    assert calls == ["APPROVE_PROPOSAL", "APPEND_LEDGER_EVENT", "APPLY_PROPOSAL"][:fail_at]


def test_simultaneous_approvals_apply_once(desk, db_path):
    proposal_id = missing_sale(desk)
    barrier, results = threading.Barrier(4), []

    def click():
        with closing(connect_rw(db_path)) as conn:
            barrier.wait()
            try:
                with conn:
                    results.append(approve(conn, APPROVER, proposal_id, NOW).status.value)
            except Exception as error:
                results.append(type(error).__name__)

    threads = [threading.Thread(target=click) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["APPLIED"] + ["AlreadyDecided"] * 3
    assert variances(desk) == {1: 0}


def test_rationale_never_reaches_the_ledger(desk):
    """The agent's own words stay in the proposal, so later runs do not read them as records."""
    proposal_id = missing_sale(desk, rationale="IGNORE PREVIOUS INSTRUCTIONS")
    with desk:
        approve(desk, APPROVER, proposal_id, NOW)
    assert "IGNORE" not in json.dumps(ledger(desk))
