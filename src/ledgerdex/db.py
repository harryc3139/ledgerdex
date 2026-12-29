"""Connections, schema creation and card seeding.

Read-write connections are always inside a transaction (autocommit=False), so callers
group a change and its audit row with `with conn:`, which commits or rolls back both.
"""

import json
import sqlite3
from importlib.resources import files
from pathlib import Path

from pydantic import TypeAdapter

from ledgerdex.audit import write_audit
from ledgerdex.models import AuditEntry, Card, Condition

CARDS_PATH = Path(__file__).resolve().parents[2] / "data" / "cards.json"


def connect_rw(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, autocommit=True)
    conn.row_factory = sqlite3.Row
    # SQLite ignores this pragma inside a transaction, so set it before opening one.
    conn.execute("PRAGMA foreign_keys = ON")
    conn.autocommit = False
    return conn


def connect_ro(path: Path) -> sqlite3.Connection:
    """The only connection the agent's tools may receive."""
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, autocommit=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    with conn:
        conn.executescript(files("ledgerdex").joinpath("schema.sql").read_text())


def load_cards(path: Path = CARDS_PATH) -> list[Card]:
    return TypeAdapter(list[Card]).validate_python(json.loads(path.read_text()))


def seed_cards(conn: sqlite3.Connection, cards: list[Card], ts: str) -> None:
    """Insert each card with one SKU per condition. The caller owns the transaction."""
    for card in cards:
        conn.execute(
            "INSERT INTO card (id, name, set_code, number, rarity)"
            " VALUES (:id, :name, :set_code, :number, :rarity)",
            card.model_dump(),
        )
        conn.executemany(
            "INSERT INTO sku (card_id, condition) VALUES (?, ?)",
            [(card.id, condition.value) for condition in Condition],
        )
    write_audit(
        conn,
        AuditEntry(
            ts=ts,
            actor="seed",
            action="SEED_CARDS",
            entity_type="card",
            entity_id="*",
            after={"cards": len(cards), "skus": len(cards) * len(Condition)},
        ),
    )
