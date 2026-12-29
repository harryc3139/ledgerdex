import pytest

from ledgerdex.grounding import grounding_problems
from ledgerdex.ledger import append_event, import_order, record_count
from ledgerdex.models import ChannelOrder, PhysicalCount, proposed_action_adapter

from conftest import CARD_ID, day, event


@pytest.fixture
def records(conn):
    """Row 1 of each evidence table is about base1-4 sku 1; row 2 is about another card."""
    with conn:
        conn.execute("INSERT INTO card VALUES ('base1-2', 'Blastoise', 'base1', '2', 'Rare Holo')")
        conn.execute("INSERT INTO sku VALUES (3, 'base1-2', 'NM')")
        for sku_id, ref in ((1, "A-1"), (3, "B-1")):
            append_event(conn, event("RECEIVE", 1, on=1, sku_id=sku_id))
            import_order(
                conn, ChannelOrder(channel="ebay", order_ref=ref, sku_id=sku_id, qty=1, ordered_at=day(2))
            )
            record_count(
                conn, PhysicalCount(sku_id=sku_id, counted_qty=0, counted_at=day(3), counted_by="seller")
            )
    return conn


def cite(source, id_):
    return {"source": source, "id": id_, "note": "why it matters"}


CAUSE = {
    "record_missing_sale": "unrecorded_sale",
    "resolve_oversell": "double_listed",
    "reclassify": "wrong_condition",
    "no_action": "insufficient_evidence",
}


def proposal(type_="record_missing_sale", **fields):
    details = {
        "record_missing_sale": {"sku_id": 1, "quantity": 1, "order_ref": "A-1"},
        "resolve_oversell": {"sku_id": 1, "quantity": 1, "order_refs": ["A-1"]},
        "reclassify": {"from_sku_id": 1, "to_sku_id": 2, "quantity": 1},
        "no_action": {},
    }[type_]
    return proposed_action_adapter.validate_python(
        {
            "type": type_,
            "root_cause": CAUSE[type_],
            "confidence": "low",
            "rationale": "test",
            "evidence": [cite("ledger_event", 1)],
            **details,
            **fields,
        }
    )


SOURCES = ("ledger_event", "channel_order", "physical_count")


@pytest.mark.parametrize("type_", ["record_missing_sale", "resolve_oversell", "reclassify", "no_action"])
def test_real_references_pass(records, type_):
    good = proposal(type_, evidence=[cite(source, 1) for source in SOURCES])
    assert grounding_problems(records, CARD_ID, good) == []


def test_no_action_without_evidence_passes(records):
    assert grounding_problems(records, CARD_ID, proposal("no_action", evidence=[])) == []


@pytest.mark.parametrize("source", SOURCES)
def test_invented_evidence_fails(records, source):
    bad = proposal(evidence=[cite("ledger_event", 1), cite(source, 999)])
    assert grounding_problems(records, CARD_ID, bad) == [f"evidence {source} 999 does not exist"]


@pytest.mark.parametrize("source", SOURCES)
def test_real_evidence_about_another_card_fails(records, source):
    problems = grounding_problems(records, CARD_ID, proposal("no_action", evidence=[cite(source, 2)]))
    assert problems == [f"evidence {source} 2 belongs to card base1-2, not base1-4"]


def test_an_id_is_checked_in_its_own_table(records):
    with records:
        append_event(records, event("RECEIVE", 1, on=4))  # ledger_event 3 exists, order 3 does not
    assert grounding_problems(records, CARD_ID, proposal(evidence=[cite("ledger_event", 3)])) == []
    assert grounding_problems(records, CARD_ID, proposal(evidence=[cite("channel_order", 3)]))


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        (("record_missing_sale", {"sku_id": 999}), "sku 999 does not exist"),
        (("record_missing_sale", {"sku_id": 3, "order_ref": "B-1"}), "sku 3 belongs to card base1-2"),
        (("resolve_oversell", {"sku_id": 999}), "sku 999 does not exist"),
        (("reclassify", {"from_sku_id": 999}), "sku 999 does not exist"),
        (("reclassify", {"to_sku_id": 3}), "sku 3 belongs to card base1-2"),
        (("record_missing_sale", {"order_ref": "Z-9"}), "order Z-9 does not exist"),
        (("record_missing_sale", {"sku_id": 2}), "order A-1 is for sku 1, not sku 2"),
        (("resolve_oversell", {"order_refs": ["A-1", "Z-9"]}), "order Z-9 does not exist"),
        (("resolve_oversell", {"order_refs": ["B-1"]}), "order B-1 is for sku 3, not sku 1"),
    ],
    ids=str,
)
def test_the_action_itself_must_point_at_real_records(records, bad, message):
    type_, fields = bad
    problems = grounding_problems(records, CARD_ID, proposal(type_, **fields))
    assert any(message in p for p in problems)


def test_every_problem_is_reported_at_once(records):
    bad = proposal(order_ref="Z-9", evidence=[cite("ledger_event", 98), cite("physical_count", 99)])
    assert len(grounding_problems(records, CARD_ID, bad)) == 3
