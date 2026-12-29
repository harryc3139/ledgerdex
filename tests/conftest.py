from contextlib import closing

import pytest

from ledgerdex.db import connect_rw, init_db
from ledgerdex.models import LedgerEvent

CARD_ID = "base1-4"


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "test.db"


@pytest.fixture
def conn(db_path):
    """A database with one card and two SKUs: 1 = NM, 2 = LP."""
    with closing(connect_rw(db_path)) as conn:
        init_db(conn)
        with conn:
            conn.execute("INSERT INTO card VALUES (?, 'Charizard', 'base1', '4', 'Rare Holo')", (CARD_ID,))
            conn.execute("INSERT INTO sku VALUES (1, ?, 'NM'), (2, ?, 'LP')", (CARD_ID, CARD_ID))
        yield conn


def day(n: int) -> str:
    return f"2026-01-{n:02d}T12:00:00Z"


def event(type_: str, qty: int, on: int, recorded: int | None = None, **fields) -> LedgerEvent:
    values = {"sku_id": 1, "actor": "seed", **fields}
    if type_ in ("LIST", "DELIST"):
        values.setdefault("channel", "ebay")
    if type_ == "ADJUST":
        values.setdefault("reason", "test")
    return LedgerEvent(
        type=type_, qty=qty, occurred_at=day(on), recorded_at=day(recorded or on), **values
    )
