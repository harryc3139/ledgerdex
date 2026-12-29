import json
import sqlite3

import pytest

from conftest import CARD_ID, day, event
from ledgerdex.ledger import (
    append_event,
    import_order,
    listed_by_channel,
    on_hand,
    record_count,
    variance_for_card,
)
from ledgerdex.models import ChannelOrder, PhysicalCount


def append(conn, *events):
    with conn:
        return [append_event(conn, e) for e in events]


def count(conn, sku_id, qty, on):
    with conn:
        record_count(
            conn,
            PhysicalCount(sku_id=sku_id, counted_qty=qty, counted_at=day(on), counted_by="seller"),
        )


def test_on_hand_is_zero_without_events(conn):
    assert on_hand(conn, 1) == 0


def test_on_hand_sums_receive_sell_and_signed_adjust(conn):
    append(conn, event("RECEIVE", 5, 1), event("SELL", 2, 2), event("ADJUST", -1, 3), event("ADJUST", 4, 4))
    assert on_hand(conn, 1) == 6


def test_listing_does_not_move_stock(conn):
    append(conn, event("RECEIVE", 3, 1), event("LIST", 2, 2), event("DELIST", 1, 3))
    assert on_hand(conn, 1) == 3


def test_on_hand_keeps_skus_apart(conn):
    append(conn, event("RECEIVE", 3, 1), event("RECEIVE", 7, 1, sku_id=2))
    assert (on_hand(conn, 1), on_hand(conn, 2)) == (3, 7)


def test_as_of_includes_the_exact_moment(conn):
    append(conn, event("RECEIVE", 3, 1), event("SELL", 1, 5), event("SELL", 1, 6))
    assert on_hand(conn, 1, day(4)) == 3
    assert on_hand(conn, 1, day(5)) == 2


def test_sale_or_delist_closes_listings_on_its_own_channel(conn):
    append(
        conn,
        event("RECEIVE", 4, 1),
        event("LIST", 2, 2, channel="ebay"),
        event("LIST", 2, 2, channel="card_show"),
        event("SELL", 1, 3, channel="ebay"),
        event("DELIST", 2, 4, channel="card_show"),
    )
    assert listed_by_channel(conn, 1, day(2)) == {"card_show": 2, "ebay": 2}
    assert listed_by_channel(conn, 1, day(3)) == {"card_show": 2, "ebay": 1}
    assert listed_by_channel(conn, 1) == {"ebay": 1}


def test_sale_with_nothing_listed_does_not_cancel_a_later_listing(conn):
    append(
        conn,
        event("RECEIVE", 3, 1),
        event("SELL", 1, 2, channel="ebay"),
        event("LIST", 1, 3, channel="ebay"),
        event("SELL", 1, 4),
    )
    assert listed_by_channel(conn, 1) == {"ebay": 1}


def test_sale_recorded_late_clears_the_variance_but_stays_visibly_late(conn):
    append(conn, event("RECEIVE", 3, 1))
    count(conn, 1, 2, on=10)
    assert [v.variance for v in variance_for_card(conn, CARD_ID)] == [-1]

    append(conn, event("SELL", 1, on=5, recorded=20, actor="approver"))

    assert [v.variance for v in variance_for_card(conn, CARD_ID)] == [0]
    row = conn.execute("SELECT occurred_at, recorded_at FROM ledger_event WHERE type = 'SELL'").fetchone()
    assert tuple(row) == (day(5), day(20))


def test_variance_uses_the_latest_count_and_ignores_later_events(conn):
    append(conn, event("RECEIVE", 3, 1), event("SELL", 1, 12))
    count(conn, 1, 0, on=10)
    count(conn, 1, 4, on=9)
    [result] = variance_for_card(conn, CARD_ID)
    assert (result.counted, result.on_hand, result.variance) == (0, 3, -3)


def test_uncounted_skus_are_left_out(conn):
    append(conn, event("RECEIVE", 3, 1), event("RECEIVE", 1, 1, sku_id=2))
    count(conn, 2, 1, on=2)
    assert [v.sku_id for v in variance_for_card(conn, CARD_ID)] == [2]


def test_append_event_writes_an_audit_row(conn):
    [stored] = append(conn, event("RECEIVE", 3, 1, recorded=2))
    row = conn.execute("SELECT * FROM audit_log").fetchone()
    assert (row["actor"], row["action"], row["entity_id"]) == ("seed", "APPEND_LEDGER_EVENT", str(stored.id))
    assert row["ts"] == day(2)
    assert json.loads(row["after_json"]) == stored.model_dump(mode="json")


def test_event_is_rolled_back_when_its_audit_row_fails(conn):
    with conn:
        conn.execute(
            "CREATE TRIGGER break_audit BEFORE INSERT ON audit_log"
            " BEGIN SELECT RAISE(ABORT, 'audit down'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit down"):
        append(conn, event("RECEIVE", 3, 1))
    assert on_hand(conn, 1) == 0


def test_stored_event_cannot_be_appended_again(conn):
    [stored] = append(conn, event("RECEIVE", 3, 1))
    with pytest.raises(ValueError, match="already stored"):
        append(conn, stored)


def test_orders_and_counts_are_audited(conn):
    order = ChannelOrder(channel="ebay", order_ref="A-1", sku_id=1, qty=1, ordered_at=day(1))
    with conn:
        import_order(conn, order)
    count(conn, 1, 2, on=3)
    rows = conn.execute("SELECT action, entity_id, ts FROM audit_log ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [
        ("IMPORT_ORDER", "1", day(1)),
        ("RECORD_COUNT", "1", day(3)),
    ]
