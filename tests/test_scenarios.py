import subprocess
import sys
from collections import Counter
from contextlib import closing

import pytest
from pydantic import ValidationError

from ledgerdex.db import connect_rw
from ledgerdex.ledger import listed_by_channel, on_hand, variance_for_card
from ledgerdex.models import RootCause
from ledgerdex.scenarios import ScenarioSpec, build_scenario, load_specs

SPECS = load_specs()
every_scenario = pytest.mark.parametrize("spec", SPECS, ids=lambda s: f"{s.id}-{s.plant}")


@pytest.fixture
def build(tmp_path):
    """Build a spec into a fresh database. Connections close after the test."""
    opened = []

    def _build(spec):
        conn = connect_rw(tmp_path / f"{len(opened)}.db")
        opened.append(conn)
        build_scenario(conn, spec)
        return conn

    yield _build
    for conn in opened:
        conn.close()


def unmatched_orders(conn, card_id, *, before_count):
    """eBay orders with no SELL carrying their reference, as (sku_id, qty)."""
    comparison = "<=" if before_count else ">"
    query = (
        "SELECT o.sku_id, o.qty FROM channel_order o JOIN sku s ON s.id = o.sku_id"
        " WHERE s.card_id = ? AND o.ordered_at COMPARISON (SELECT MAX(counted_at) FROM physical_count)"
        " AND NOT EXISTS (SELECT 1 FROM ledger_event e WHERE e.type = 'SELL' AND e.ref = o.order_ref)"
    ).replace("COMPARISON", comparison)
    return [tuple(row) for row in conn.execute(query, (card_id,))]


def sold_on_both_channels(conn, sku_id):
    rows = conn.execute(
        "SELECT type, channel FROM ledger_event WHERE sku_id = ? AND type IN ('LIST', 'SELL')"
        " GROUP BY type, channel",
        (sku_id,),
    )
    return {tuple(r) for r in rows} == {(t, c) for t in ("LIST", "SELL") for c in ("ebay", "card_show")}


def matching_signatures(conn, card_id):
    """The D4 signatures, written from DECISIONS.md without looking at the generator."""
    off = [v for v in variance_for_card(conn, card_id) if v.variance]
    orders = unmatched_orders(conn, card_id, before_count=True)
    found = set()
    if len(off) == 1 and off[0].variance < 0 and orders == [(off[0].sku_id, -off[0].variance)]:
        found.add(RootCause.UNRECORDED_SALE)
    if (
        len(off) == 1
        and off[0].variance > 0
        and off[0].on_hand < 0
        and sold_on_both_channels(conn, off[0].sku_id)
    ):
        found.add(RootCause.DOUBLE_LISTED)
    if len(off) == 2 and off[0].variance == -off[1].variance and not orders:
        found.add(RootCause.WRONG_CONDITION)
    if off and not found and not orders:
        found.add(RootCause.INSUFFICIENT_EVIDENCE)
    return found


def test_the_set_is_five_per_cause_plus_three_controls():
    assert Counter(s.root_cause for s in SPECS) == {
        "unrecorded_sale": 5,
        "double_listed": 5,
        "wrong_condition": 5,
        "insufficient_evidence": 3,
    }
    assert [s.id for s in SPECS] == list(range(1, 19))
    for cause in ("unrecorded_sale", "double_listed", "wrong_condition"):
        assert {s.difficulty for s in SPECS if s.root_cause == cause} == {"easy", "hard"}


@every_scenario
def test_evidence_matches_the_label_and_no_other(build, spec):
    assert matching_signatures(build(spec), spec.card_id) == {spec.root_cause}


@every_scenario
def test_same_spec_builds_identical_rows(build, spec):
    assert list(build(spec).iterdump()) == list(build(spec).iterdump())


@every_scenario
def test_generator_ignores_the_label(build, spec):
    wrong = next(c for c in RootCause if c != spec.root_cause)
    relabelled = spec.model_copy(update={"root_cause": wrong})
    assert list(build(spec).iterdump()) == list(build(relabelled).iterdump())


@every_scenario
def test_no_row_names_the_cause(build, spec):
    rows = "\n".join(line for line in build(spec).iterdump() if line.startswith("INSERT")).lower()
    for word in {spec.root_cause.value, spec.plant, spec.difficulty, "scenario", "plant", "noise"}:
        assert word not in rows


@every_scenario
def test_row_ids_follow_time_so_position_gives_nothing_away(build, spec):
    conn = build(spec)
    entered = [r[0] for r in conn.execute("SELECT recorded_at FROM ledger_event ORDER BY id")]
    ordered = [r[0] for r in conn.execute("SELECT ordered_at FROM channel_order ORDER BY id")]
    assert entered == sorted(entered)
    assert ordered == sorted(ordered)


@every_scenario
def test_book_goes_negative_only_for_a_double_sale(build, spec):
    conn = build(spec)
    times = [tuple(r) for r in conn.execute("SELECT sku_id, occurred_at FROM ledger_event")]
    lowest = min(on_hand(conn, sku_id, at) for sku_id, at in times)
    assert (lowest < 0) == (spec.plant == "double_sale")


@pytest.mark.parametrize("spec", [s for s in SPECS if s.difficulty == "hard"], ids=lambda s: str(s.id))
def test_hard_scenarios_carry_harmless_noise(build, spec):
    conn = build(spec)
    results = variance_for_card(conn, spec.card_id)
    clean = [v for v in results if v.variance == 0]
    assert clean and listed_by_channel(conn, clean[0].sku_id)
    late = conn.execute("SELECT COUNT(*) FROM ledger_event WHERE recorded_at > occurred_at").fetchone()[0]
    assert late >= 1
    # Controls have no unmatched order at all; the others have one that came too late to matter.
    after_count = unmatched_orders(conn, spec.card_id, before_count=False)
    assert len(after_count) == (0 if spec.root_cause == "insufficient_evidence" else 1)


@pytest.mark.parametrize(
    "bad",
    [
        {"plant": "wrong_condition"},
        {"counted_as": "LP"},
        {"plant": "double_sale", "quantity": 2},
        {"plant": "wrong_condition", "counted_as": "NM"},
    ],
    ids=str,
)
def test_inconsistent_spec_is_rejected(bad):
    with pytest.raises(ValidationError):
        ScenarioSpec.model_validate(SPECS[0].model_dump() | bad)


def test_unknown_card_leaves_no_partial_scenario(tmp_path):
    with closing(connect_rw(tmp_path / "x.db")) as conn:
        with pytest.raises(ValueError, match="unknown card"):
            build_scenario(conn, SPECS[0].model_copy(update={"card_id": "nope"}))
        assert conn.execute("SELECT COUNT(*) FROM card").fetchone()[0] == 0


def test_command_prints_the_same_evidence_twice_without_the_answer():
    command = [sys.executable, "-m", "ledgerdex", "scenario", "7"]
    first, second = (subprocess.run(command, capture_output=True, text=True, check=True) for _ in range(2))
    assert first.stdout == second.stdout
    assert "variance +1" in first.stdout
    assert "double" not in first.stdout.lower()
