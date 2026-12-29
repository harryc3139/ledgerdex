"""Turn a scenario spec into a database with one planted stock problem.

`root_cause` in the spec is the answer key. The generator acts only on `plant` and never
reads or stores the label, so nothing the agent can query contains the answer.
"""

import json
import random
import sqlite3
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, PositiveInt, TypeAdapter, model_validator

from ledgerdex.db import init_db, load_cards, seed_cards
from ledgerdex.ledger import append_event, import_order, record_count
from ledgerdex.models import (
    TIMESTAMP_FORMAT,
    ChannelOrder,
    Condition,
    EventType,
    LedgerEvent,
    Model,
    PhysicalCount,
    RootCause,
    Text,
)

SCENARIOS_PATH = Path(__file__).resolve().parents[2] / "data" / "scenarios.json"

EBAY = "ebay"
CARD_SHOW = "card_show"

# Logical calendar, in days after START. Every scenario uses the same windows.
START = datetime(2026, 1, 1)
RECEIVE_DAY = 0
NOISE_DAYS = (2, 18)
PLANT_DAYS = (21, 27)
COUNT_DAY = 30
AFTER_COUNT_DAYS = (31, 33)

Plant = Literal[
    "unrecorded_sale",
    "double_sale",
    "wrong_condition",
    "unentered_show_sale",
    "unrecorded_receipt",
    "lost_card",
]


class ScenarioSpec(Model):
    id: PositiveInt
    root_cause: RootCause  # the answer key; build_scenario must not read it
    difficulty: Literal["easy", "hard"]
    plant: Plant
    card_id: Text
    condition: Condition
    counted_as: Condition | None = None
    quantity: PositiveInt
    seed: int = Field(ge=0)

    @model_validator(mode="after")
    def _check_plant(self) -> Self:
        if (self.plant == "wrong_condition") != (self.counted_as is not None):
            raise ValueError("counted_as is for wrong_condition only, and required there")
        if self.counted_as == self.condition:
            raise ValueError("counted_as must differ from condition")
        if self.plant == "double_sale" and self.quantity != 1:
            raise ValueError("double_sale is about one physical card")
        return self


def load_specs(path: Path = SCENARIOS_PATH) -> list[ScenarioSpec]:
    return TypeAdapter(list[ScenarioSpec]).validate_python(json.loads(path.read_text()))


class _History:
    """Collects what happened, then writes it in the order the seller would have entered it."""

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.events: list[LedgerEvent] = []
        self.orders: list[ChannelOrder] = []
        self.left_stock: Counter[int] = Counter()  # units that physically left, per SKU

    def time(self, day: int) -> datetime:
        """A random moment during shop hours, 09:00 to 16:59."""
        return START + timedelta(days=day, minutes=self.rng.randrange(9 * 60, 17 * 60))

    def day(self, window: tuple[int, int]) -> int:
        return self.rng.randint(*window)

    def event(
        self,
        type_: EventType,
        sku_id: int,
        qty: int,
        at: datetime,
        *,
        channel: str | None = None,
        ref: str | None = None,
        reason: str | None = None,
        entered_days_later: int = 0,
    ) -> None:
        self.events.append(
            LedgerEvent(
                type=type_,
                sku_id=sku_id,
                qty=qty,
                channel=channel,
                ref=ref,
                reason=reason,
                actor="seed",
                occurred_at=_stamp(at),
                recorded_at=_stamp(at + timedelta(days=entered_days_later)),
            )
        )

    def ebay_order(self, sku_id: int, qty: int, at: datetime) -> str:
        ref = f"{self.rng.randrange(10, 28)}-{self.rng.randrange(10**4, 10**5)}-{self.rng.randrange(10**4, 10**5)}"
        self.orders.append(
            ChannelOrder(channel=EBAY, order_ref=ref, sku_id=sku_id, qty=qty, ordered_at=_stamp(at))
        )
        return ref

    def ebay_sale(self, sku_id: int, qty: int, day: int, *, entered_days_later: int = 0) -> None:
        """A normal sale: listed, ordered, entered in the ledger."""
        self.event(EventType.LIST, sku_id, qty, self.time(day), channel=EBAY)
        sold_at = self.time(day + 1)
        ref = self.ebay_order(sku_id, qty, sold_at)
        self.event(
            EventType.SELL,
            sku_id,
            qty,
            sold_at,
            channel=EBAY,
            ref=ref,
            entered_days_later=entered_days_later,
        )
        self.left_stock[sku_id] += qty

    def write(self, conn: sqlite3.Connection, counts: dict[int, int]) -> None:
        for event in sorted(self.events, key=lambda e: (e.recorded_at, e.occurred_at)):
            append_event(conn, event)
        for order in sorted(self.orders, key=lambda o: o.ordered_at):
            import_order(conn, order)
        counted_at = _stamp(START + timedelta(days=COUNT_DAY, hours=18))
        for sku_id, qty in sorted(counts.items()):
            record_count(
                conn,
                PhysicalCount(sku_id=sku_id, counted_qty=qty, counted_at=counted_at, counted_by="seller"),
            )


def _stamp(at: datetime) -> str:
    return at.strftime(TIMESTAMP_FORMAT)


def build_scenario(conn: sqlite3.Connection, spec: ScenarioSpec) -> None:
    """Fill an empty database from the spec. The same spec always gives the same rows."""
    init_db(conn)
    with conn:
        seed_cards(conn, load_cards(), _stamp(START))
        skus = {
            Condition(row["condition"]): row["id"]
            for row in conn.execute("SELECT id, condition FROM sku WHERE card_id = ?", (spec.card_id,))
        }
        if not skus:
            raise ValueError(f"unknown card {spec.card_id}")

        history = _History(spec.seed)
        main = skus[spec.condition]
        # Units still on the shelf at the count, before the planted problem changes it.
        shelf = {main: 0 if spec.plant == "double_sale" else _shelf_qty(history, spec)}
        if spec.counted_as is not None:
            shelf[skus[spec.counted_as]] = _shelf_qty(history, spec)

        history.ebay_sale(main, 1, history.day(NOISE_DAYS))
        if spec.difficulty == "hard":
            unused = [sku for sku in skus.values() if sku not in shelf]
            other = history.rng.choice(unused)
            shelf[other] = _shelf_qty(history, spec)
            _add_noise(history, spec, main, other)

        counts = dict(shelf)
        _plant(history, spec, main, counts, skus)

        for sku_id, qty in shelf.items():
            received = qty + history.left_stock[sku_id]
            history.event(EventType.RECEIVE, sku_id, received, history.time(RECEIVE_DAY))
        history.write(conn, counts)


def _shelf_qty(history: _History, spec: ScenarioSpec) -> int:
    return spec.quantity + history.rng.randint(1, 3)


def _plant(
    history: _History,
    spec: ScenarioSpec,
    main: int,
    counts: dict[int, int],
    skus: dict[Condition, int],
) -> None:
    """Add the one real problem. `counts` changes only where the shelf count itself is off."""
    qty = spec.quantity
    day = history.day(PLANT_DAYS)
    match spec.plant:
        case "unrecorded_sale":
            history.event(EventType.LIST, main, qty, history.time(day), channel=EBAY)
            history.ebay_order(main, qty, history.time(day + 1))
            history.left_stock[main] += qty
        case "double_sale":
            for channel in (EBAY, CARD_SHOW):
                history.event(EventType.LIST, main, 1, history.time(day), channel=channel)
            sold_at = history.time(day + 1)
            ref = history.ebay_order(main, 1, sold_at)
            history.event(EventType.SELL, main, 1, sold_at, channel=EBAY, ref=ref)
            history.event(EventType.SELL, main, 1, history.time(day + 1), channel=CARD_SHOW)
            history.left_stock[main] += 1  # two sales, one card
        case "wrong_condition":
            counts[main] -= qty
            counts[skus[spec.counted_as]] += qty
        case "unentered_show_sale":
            history.event(EventType.LIST, main, qty, history.time(day), channel=CARD_SHOW)
            history.left_stock[main] += qty
        case "unrecorded_receipt":
            counts[main] += qty
        case "lost_card":
            history.left_stock[main] += qty


def _add_noise(history: _History, spec: ScenarioSpec, main: int, other: int) -> None:
    """Ordinary business that explains nothing, including near misses for each root cause."""
    rng = history.rng

    def show_visit_unsold(sku_id: int) -> None:
        day = history.day(NOISE_DAYS)
        history.event(EventType.LIST, sku_id, 1, history.time(day), channel=CARD_SHOW)
        history.event(EventType.DELIST, sku_id, 1, history.time(day + 1), channel=CARD_SHOW)

    def show_sale(sku_id: int) -> None:
        day = history.day(NOISE_DAYS)
        history.event(EventType.LIST, sku_id, 1, history.time(day), channel=CARD_SHOW)
        history.event(EventType.SELL, sku_id, 1, history.time(day + 1), channel=CARD_SHOW)
        history.left_stock[sku_id] += 1

    def damaged(sku_id: int) -> None:
        at = history.time(history.day(NOISE_DAYS))
        history.event(EventType.ADJUST, sku_id, -1, at, reason="Damaged, thrown away")
        history.left_stock[sku_id] += 1

    def late_entry(sku_id: int) -> None:
        history.ebay_sale(sku_id, 1, history.day(NOISE_DAYS), entered_days_later=rng.randint(2, 5))

    def open_listing(sku_id: int) -> None:
        at = history.time(history.day(PLANT_DAYS))
        history.event(EventType.LIST, sku_id, 1, at, channel=EBAY)

    late_entry(main)
    open_listing(other)
    for add in rng.sample([show_visit_unsold, show_sale, damaged], k=2):
        add(rng.choice([main, other]))

    # An eBay order after the count is not in the ledger yet and cannot explain the count.
    # Controls skip it: their signature says there is no unmatched eBay order at all.
    if spec.plant in ("unrecorded_sale", "double_sale", "wrong_condition"):
        sku_id = other if spec.plant == "double_sale" else main
        listed_at = history.time(history.day(PLANT_DAYS))
        history.event(EventType.LIST, sku_id, spec.quantity, listed_at, channel=EBAY)
        history.ebay_order(sku_id, spec.quantity, history.time(history.day(AFTER_COUNT_DAYS)))
