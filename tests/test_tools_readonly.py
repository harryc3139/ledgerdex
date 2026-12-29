import ast
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ledgerdex import tools
from ledgerdex.authz import NotAuthorized, Principal
from ledgerdex.db import connect_ro, connect_rw
from ledgerdex.ledger import append_event, import_order, record_count
from ledgerdex.models import ChannelOrder, PhysicalCount
from ledgerdex.scenarios import build_scenario, load_specs
from ledgerdex.tools import ToolError, run_tool, tool_definitions

from conftest import CARD_ID, day, event

BY_CARD = ("get_counts", "get_listings", "get_channel_orders")


@pytest.fixture
def ro(conn, db_path):
    """Card base1-4 (sku 1 counted, sku 2 not) and an unrelated card with sku 3."""
    with conn:
        conn.execute("INSERT INTO card VALUES ('base1-2', 'Blastoise', 'base1', '2', 'Rare Holo')")
        conn.execute("INSERT INTO sku VALUES (3, 'base1-2', 'NM')")
        append_event(conn, event("RECEIVE", 3, on=1))
        append_event(conn, event("LIST", 2, on=2))
        append_event(conn, event("SELL", 1, on=4, recorded=9, channel="ebay", ref="A-1"))
        append_event(conn, event("SELL", 1, on=3, recorded=10, channel="card_show"))
        append_event(conn, event("RECEIVE", 5, on=1, sku_id=3))
        for ref, sku_id, on in (("A-2", 1, 8), ("A-1", 1, 4), ("B-1", 3, 5)):
            import_order(
                conn, ChannelOrder(channel="ebay", order_ref=ref, sku_id=sku_id, qty=1, ordered_at=day(on))
            )
        record_count(conn, PhysicalCount(sku_id=1, counted_qty=0, counted_at=day(6), counted_by="seller"))
    with closing(connect_ro(db_path)) as ro:
        yield ro


def call(conn, name, **arguments):
    return json.loads(run_tool(conn, Principal.AGENT, name, arguments))


# What the agent sees


def test_counts_show_the_variance_and_mark_uncounted_conditions_unknown(ro):
    counted, uncounted = call(ro, "get_counts", card_id=CARD_ID)
    assert counted == {
        "sku_id": 1, "condition": "NM", "count_id": 1, "counted_at": day(6),
        "counted": 0, "on_hand": 1, "variance": -1,
    }  # fmt: skip
    assert uncounted["sku_id"] == 2
    assert uncounted["counted"] is uncounted["on_hand"] is uncounted["variance"] is None


def test_history_is_in_order_of_occurrence_with_both_timestamps(ro):
    history = call(ro, "get_ledger_history", sku_id=1)
    assert [e["id"] for e in history] == [1, 2, 4, 3]
    assert (history[3]["occurred_at"], history[3]["recorded_at"]) == (day(4), day(9))
    assert call(ro, "get_ledger_history", sku_id=2) == []


def test_listings_show_events_and_units_open_at_the_count(ro):
    counted, uncounted = call(ro, "get_listings", card_id=CARD_ID)
    assert counted["open_at_count"] == {"ebay": 1}
    assert [e["id"] for e in counted["events"]] == [2]
    assert (uncounted["open_at_count"], uncounted["events"]) == (None, [])


def test_orders_cover_only_the_card_asked_about(ro):
    orders = call(ro, "get_channel_orders", card_id=CARD_ID)
    assert [o["order_ref"] for o in orders] == ["A-1", "A-2"]


@pytest.mark.parametrize("spec", load_specs(), ids=lambda s: str(s.id))
def test_tools_work_on_every_scenario_without_naming_the_answer(tmp_path, spec):
    path = tmp_path / "scenario.db"
    with closing(connect_rw(path)) as conn:
        build_scenario(conn, spec)
    before = path.read_bytes()
    with closing(connect_ro(path)) as conn:
        counts = call(conn, "get_counts", card_id=spec.card_id)
        seen = [counts] + [call(conn, name, card_id=spec.card_id) for name in BY_CARD[1:]]
        seen += [call(conn, "get_ledger_history", sku_id=c["sku_id"]) for c in counts]
    assert any(c["variance"] for c in counts)
    text = json.dumps(seen).lower()
    for word in {spec.root_cause.value, spec.plant, spec.difficulty, "scenario"}:
        assert word not in text
    assert path.read_bytes() == before


# What the agent cannot do


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO ledger_event (sku_id, type, qty, actor, occurred_at, recorded_at)"
        " VALUES (1, 'RECEIVE', 1, 'approver', '2026-01-01T12:00:00Z', '2026-01-01T12:00:00Z')",
        "UPDATE card SET name = 'x'",
        "DELETE FROM channel_order",
        "DROP TRIGGER ledger_event_no_delete",
    ],
)
@pytest.mark.parametrize("query_only", ["ON", "OFF"])
def test_the_connection_cannot_write_even_with_query_only_turned_off(ro, statement, query_only):
    ro.execute({"ON": "PRAGMA query_only = ON", "OFF": "PRAGMA query_only = OFF"}[query_only])
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        ro.execute(statement)


def test_a_writable_connection_is_refused(conn):
    with pytest.raises(ValueError, match="connect_ro"):
        run_tool(conn, Principal.AGENT, "get_counts", {"card_id": CARD_ID})


def test_the_principal_is_checked_before_anything_else(conn):
    with pytest.raises(NotAuthorized):
        run_tool(conn, "stranger", "no_such_tool", {})


def test_tools_import_nothing_that_can_write():
    """An allowlist, so any new project import has to be added here on purpose."""
    imported = set()
    for node in ast.walk(ast.parse(Path(tools.__file__).read_text())):
        if isinstance(node, ast.ImportFrom):
            imported |= {f"{node.module}.{alias.name}" for alias in node.names}
        elif isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
    assert {name for name in imported if name.startswith("ledgerdex")} == {
        "ledgerdex.authz.Capability",
        "ledgerdex.authz.Principal",
        "ledgerdex.authz.authorize",
        "ledgerdex.ledger.listed_by_channel",
        "ledgerdex.ledger.variance_for_card",
        "ledgerdex.models.ChannelOrder",
        "ledgerdex.models.Condition",
        "ledgerdex.models.EventType",
        "ledgerdex.models.LedgerEvent",
        "ledgerdex.models.Model",
    }
    assert "importlib" not in imported


# Bad calls


@pytest.mark.parametrize(
    ("name", "arguments", "message"),
    [
        *((name, {"card_id": "nope"}, "unknown card_id") for name in BY_CARD),
        *((name, {"card_id": "' OR 1=1 --"}, "unknown card_id") for name in BY_CARD),
        ("get_ledger_history", {"sku_id": 999}, "unknown sku_id"),
        ("get_ledger_history", {"sku_id": 2**70}, "out of range"),
        ("get_ledger_history", {"sku_id": "1"}, "invalid arguments"),
        ("get_counts", {}, "invalid arguments"),
        ("get_counts", [], "invalid arguments"),
        ("get_counts", {"card_id": CARD_ID, "sql": "SELECT 1"}, "invalid arguments"),
        ("run_sql", {"query": "SELECT 1"}, "unknown tool"),
    ],
)
def test_bad_calls_raise_an_error_the_agent_can_read(ro, name, arguments, message):
    with pytest.raises(ToolError, match=message):
        run_tool(ro, Principal.AGENT, name, arguments)


# The schemas sent to the API


def test_definitions_use_only_what_strict_mode_supports():
    definitions = tool_definitions()
    assert [d["name"] for d in definitions] == [
        "get_counts", "get_ledger_history", "get_listings", "get_channel_orders",
    ]  # fmt: skip
    for definition in definitions:
        assert set(definition) == {"name", "description", "strict", "input_schema"}
        assert definition["strict"] is True
        schema = definition["input_schema"]
        assert schema["additionalProperties"] is False
        assert schema["required"] == list(schema["properties"])
        for prop in schema["properties"].values():
            assert set(prop) == {"title", "type", "description"}
