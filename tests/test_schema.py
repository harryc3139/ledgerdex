"""Rules the database enforces by itself, tested with raw SQL that skips the models."""

import sqlite3
from contextlib import closing

import pytest

from conftest import day, event
from ledgerdex.db import connect_ro, connect_rw, init_db, load_cards, seed_cards
from ledgerdex.ledger import append_event

INSERT_EVENT = (
    "INSERT INTO ledger_event (sku_id, type, qty, channel, reason, actor, occurred_at, recorded_at)"
    " VALUES (:sku_id, :type, :qty, :channel, :reason, :actor, :occurred_at, :recorded_at)"
)
VALID_EVENT = {
    "sku_id": 1,
    "type": "SELL",
    "qty": 1,
    "channel": None,
    "reason": None,
    "actor": "seed",
    "occurred_at": day(1),
    "recorded_at": day(1),
}


@pytest.fixture
def stored(conn):
    """One ledger event, its audit row, and one pending proposal, all with id 1."""
    with conn:
        append_event(conn, event("RECEIVE", 3, 1))
        conn.execute(
            "INSERT INTO proposed_action (card_id, payload_json, created_by, created_at)"
            """ VALUES ('base1-4', '{"root_cause": "wrong_condition"}', 'agent', ?)""",
            (day(1),),
        )
    return conn


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE ledger_event SET qty = 99",
        "DELETE FROM ledger_event",
        "INSERT OR REPLACE INTO ledger_event SELECT * FROM ledger_event",
        "UPDATE audit_log SET actor = 'agent'",
        "DELETE FROM audit_log",
        "INSERT OR REPLACE INTO audit_log SELECT * FROM audit_log",
    ],
)
def test_ledger_and_audit_are_append_only(stored, statement):
    with pytest.raises(sqlite3.IntegrityError, match="append-only"), stored:
        stored.execute(statement)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE proposed_action SET payload_json = '{}'",
        "UPDATE proposed_action SET card_id = 'base1-2'",
        "DELETE FROM proposed_action",
        "INSERT OR REPLACE INTO proposed_action (id, card_id, payload_json, created_by, created_at)"
        " SELECT id, card_id, '{}', created_by, created_at FROM proposed_action",
    ],
)
def test_proposal_content_cannot_change(stored, statement):
    with pytest.raises(sqlite3.IntegrityError, match="immutable|cannot be deleted"), stored:
        stored.execute(statement)


def test_proposal_decision_can_change(stored):
    with stored:
        stored.execute(
            "UPDATE proposed_action SET status = 'APPROVED', decided_by = 'approver', decided_at = ?",
            (day(2),),
        )
    row = stored.execute("SELECT status, root_cause FROM proposed_action").fetchone()
    assert tuple(row) == ("APPROVED", "wrong_condition")


def test_proposal_cannot_be_decided_without_an_approver(stored):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"), stored:
        stored.execute("UPDATE proposed_action SET status = 'APPROVED'")


DECIDE = "UPDATE proposed_action SET status = ?, decided_by = 'approver', decided_at = ?, decision_reason = 'x'"


@pytest.mark.parametrize(
    "steps",
    [["APPLIED"], ["REJECTED", "APPROVED"], ["REJECTED", "APPLIED"], ["APPROVED", "REJECTED"],
     ["APPROVED", "APPLIED", "APPLIED"]],
    ids="-".join,
)
def test_a_decision_cannot_be_skipped_or_changed(stored, steps):
    for status in steps[:-1]:
        stored.execute(DECIDE, (status, day(3)))
    with pytest.raises(sqlite3.IntegrityError, match="already decided"):
        stored.execute(DECIDE, (steps[-1], day(3)))


def test_applying_cannot_rewrite_the_decision(stored):
    stored.execute(DECIDE, ("APPROVED", day(3)))
    with pytest.raises(sqlite3.IntegrityError, match="already decided"):
        stored.execute(DECIDE, ("APPLIED", day(4)))


def test_a_proposal_must_start_pending(stored):
    with pytest.raises(sqlite3.IntegrityError, match="start as PENDING"):
        stored.execute(
            "INSERT INTO proposed_action (card_id, payload_json, created_by, created_at, status,"
            " decided_by, decided_at) VALUES ('base1-4', '{}', 'agent', ?, 'APPROVED', 'approver', ?)",
            (day(1), day(1)),
        )


def test_valid_event_is_accepted(conn):
    with conn:
        conn.execute(INSERT_EVENT, VALID_EVENT)


@pytest.mark.parametrize(
    "bad",
    [
        {"qty": -3},
        {"qty": 0},
        {"qty": 1.5},
        {"type": "STEAL"},
        {"type": "ADJUST", "qty": -1},
        {"type": "ADJUST", "qty": -1, "reason": " "},
        {"type": "ADJUST", "qty": 0, "reason": "recount"},
        {"type": "LIST"},
        {"actor": "agent"},
        {"sku_id": 999},
        {"occurred_at": "2026-01-01"},
        {"occurred_at": day(2)},
    ],
    ids=str,
)
def test_invalid_event_is_rejected(conn, bad):
    with pytest.raises(sqlite3.IntegrityError), conn:
        conn.execute(INSERT_EVENT, VALID_EVENT | bad)


def test_no_table_stores_on_hand(conn):
    columns = {
        row["name"]
        for table in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        for row in conn.execute("SELECT name FROM pragma_table_info(?)", (table["name"],))
    }
    assert not columns & {"on_hand", "quantity_on_hand", "stock", "balance"}


def test_read_only_connection_reads_but_cannot_write(stored, db_path):
    with closing(connect_ro(db_path)) as ro:
        assert ro.execute("SELECT COUNT(*) FROM ledger_event").fetchone()[0] == 1
        ro.execute("PRAGMA query_only = OFF")  # mode=ro must hold without it
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ro.execute(INSERT_EVENT, VALID_EVENT)


def test_seed_creates_forty_cards_with_every_condition(db_path):
    with closing(connect_rw(db_path)) as conn:
        init_db(conn)
        with conn:
            seed_cards(conn, load_cards(), day(1))
        counts = conn.execute(
            "SELECT (SELECT COUNT(*) FROM card), (SELECT COUNT(*) FROM sku), (SELECT COUNT(*) FROM audit_log)"
        ).fetchone()
    assert tuple(counts) == (40, 200, 1)
