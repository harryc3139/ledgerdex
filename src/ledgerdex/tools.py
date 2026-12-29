"""The agent's entire view of the business: four read-only lookups.

`run_tool` is the only way in. It checks the principal and refuses a connection that can
write. Nothing here accepts SQL, and nothing here imports a function that writes.
"""

import sqlite3
from collections.abc import Callable
from typing import Any, NamedTuple

from pydantic import Field, TypeAdapter, ValidationError

from ledgerdex.authz import Capability, Principal, authorize
from ledgerdex.ledger import listed_by_channel, variance_for_card
from ledgerdex.models import ChannelOrder, Condition, EventType, LedgerEvent, Model


class ToolError(Exception):
    """A bad call the agent can correct. The message is safe to show it."""


def explain(error: ValidationError) -> str:
    """Say what was wrong and where, short enough for the agent to act on."""
    return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors())


# Strict tool schemas reject limits such as `minimum`, so arguments use plain types and an
# id that does not exist is caught by the lookup.


class CardArgs(Model):
    card_id: str = Field(description="Card id, for example base1-4")


class SkuArgs(Model):
    sku_id: int = Field(description="SKU id, as returned by get_counts")


class SkuCount(Model):
    """One condition of a card. The count fields are null if it was never counted."""

    sku_id: int
    condition: Condition
    count_id: int | None = None
    counted_at: str | None = None
    counted: int | None = None
    on_hand: int | None = None
    variance: int | None = None


class SkuListings(Model):
    sku_id: int
    condition: Condition
    open_at_count: dict[str, int] | None  # units per channel; None if never counted
    events: list[LedgerEvent]


def _get_counts(conn: sqlite3.Connection, args: CardArgs) -> list[SkuCount]:
    counted = {v.sku_id: v for v in variance_for_card(conn, args.card_id)}
    return [
        SkuCount(sku_id=sku_id, condition=condition)
        if (v := counted.get(sku_id)) is None
        else SkuCount(
            sku_id=sku_id,
            condition=condition,
            count_id=v.count_id,
            counted_at=v.counted_at,
            counted=v.counted,
            on_hand=v.on_hand,
            variance=v.variance,
        )
        for sku_id, condition in _skus(conn, args.card_id)
    ]


def _get_ledger_history(conn: sqlite3.Connection, args: SkuArgs) -> list[LedgerEvent]:
    if conn.execute("SELECT 1 FROM sku WHERE id = ?", (args.sku_id,)).fetchone() is None:
        raise ToolError(f"unknown sku_id {args.sku_id}")
    return _events(conn, args.sku_id)


def _get_listings(conn: sqlite3.Connection, args: CardArgs) -> list[SkuListings]:
    counted_at = {v.sku_id: v.counted_at for v in variance_for_card(conn, args.card_id)}
    return [
        SkuListings(
            sku_id=sku_id,
            condition=condition,
            open_at_count=(
                listed_by_channel(conn, sku_id, counted_at[sku_id]) if sku_id in counted_at else None
            ),
            events=[
                e for e in _events(conn, sku_id) if e.type in (EventType.LIST, EventType.DELIST)
            ],
        )
        for sku_id, condition in _skus(conn, args.card_id)
    ]


def _get_channel_orders(conn: sqlite3.Connection, args: CardArgs) -> list[ChannelOrder]:
    _skus(conn, args.card_id)  # an unknown card is an error, not "no orders"
    rows = conn.execute(
        "SELECT o.* FROM channel_order o JOIN sku s ON s.id = o.sku_id"
        " WHERE s.card_id = ? ORDER BY o.ordered_at, o.id",
        (args.card_id,),
    )
    return [ChannelOrder.model_validate(dict(row)) for row in rows]


def _skus(conn: sqlite3.Connection, card_id: str) -> list[tuple[int, Condition]]:
    rows = conn.execute("SELECT id, condition FROM sku WHERE card_id = ? ORDER BY id", (card_id,))
    skus = [(row["id"], Condition(row["condition"])) for row in rows]
    if not skus:
        raise ToolError(f"unknown card_id {card_id!r}")
    return skus


def _events(conn: sqlite3.Connection, sku_id: int) -> list[LedgerEvent]:
    rows = conn.execute(
        "SELECT * FROM ledger_event WHERE sku_id = ? ORDER BY occurred_at, id", (sku_id,)
    )
    return [LedgerEvent.model_validate(dict(row)) for row in rows]


class _Tool(NamedTuple):
    description: str
    args: type[Model]
    run: Callable[[sqlite3.Connection, Any], list[Any]]
    result: TypeAdapter[Any]


_TOOLS = {
    "get_counts": _Tool(
        "Latest physical count for every condition of a card, next to what the ledger said was on"
        " hand at that moment. variance = counted - on_hand. The count fields are null for a"
        " condition that was never counted, which means unknown, not zero. Cite count_id as"
        " physical_count evidence.",
        CardArgs,
        _get_counts,
        TypeAdapter(list[SkuCount]),
    ),
    "get_ledger_history": _Tool(
        "Every ledger event for one SKU (one condition of a card), oldest first. occurred_at is"
        " when it happened and recorded_at is when it was entered. RECEIVE adds stock, SELL"
        " removes it, ADJUST changes it by a signed qty, LIST and DELIST do not move stock. ref"
        " is the marketplace order reference, if there is one. Cite id as ledger_event evidence.",
        SkuArgs,
        _get_ledger_history,
        TypeAdapter(list[LedgerEvent]),
    ),
    "get_listings": _Tool(
        "Where each condition of a card was put up for sale: its LIST and DELIST ledger events,"
        " plus the units still open per channel at the latest count (null if never counted). A"
        " sale closes its listing on the same channel, so a sold listing has no DELIST. Cite the"
        " event id as ledger_event evidence.",
        CardArgs,
        _get_listings,
        TypeAdapter(list[SkuListings]),
    ),
    "get_channel_orders": _Tool(
        "Orders for every condition of a card from the marketplace's own feed, oldest first. This"
        " is separate from the ledger. Only eBay has a feed; card shows do not. Cite id as"
        " channel_order evidence.",
        CardArgs,
        _get_channel_orders,
        TypeAdapter(list[ChannelOrder]),
    ),
}


def tool_definitions() -> list[dict[str, Any]]:
    """The tools in the form the Messages API expects."""
    return [
        {
            "name": name,
            "description": tool.description,
            "strict": True,
            "input_schema": tool.args.model_json_schema(),
        }
        for name, tool in _TOOLS.items()
    ]


def run_tool(
    conn: sqlite3.Connection, principal: Principal, name: str, arguments: dict[str, Any]
) -> str:
    """Run one lookup and return the JSON the agent will read."""
    authorize(principal, Capability.READ)
    if not conn.execute("PRAGMA query_only").fetchone()[0]:
        raise ValueError("tools need a connection from db.connect_ro()")
    tool = _TOOLS.get(name)
    if tool is None:
        raise ToolError(f"unknown tool {name!r}")
    try:
        args = tool.args.model_validate(arguments, strict=True)
    except ValidationError as error:
        raise ToolError(f"invalid arguments for {name}: {explain(error)}") from error
    try:
        result = tool.run(conn, args)
    except OverflowError as error:
        raise ToolError("id is out of range") from error
    return tool.result.dump_json(result).decode()
