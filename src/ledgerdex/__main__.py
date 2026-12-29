"""Command line entry point: python -m ledgerdex <command>."""

import argparse
import json
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from ledgerdex.authz import Principal
from ledgerdex.db import connect_ro, connect_rw, init_db, load_cards, seed_cards
from ledgerdex.ledger import listed_by_channel, variance_for_card
from ledgerdex.models import TIMESTAMP_FORMAT
from ledgerdex.scenarios import ScenarioSpec, build_scenario, load_specs
from ledgerdex.tools import ToolError, run_tool


def _refuse_existing(path: Path) -> None:
    if path.exists():
        sys.exit(f"{path} already exists. Move or delete it first.")


def _init(path: Path) -> None:
    _refuse_existing(path)
    cards = load_cards()
    with closing(connect_rw(path)) as conn:
        init_db(conn)
        with conn:
            seed_cards(conn, cards, datetime.now(UTC).strftime(TIMESTAMP_FORMAT))
    print(f"Created {path} with {len(cards)} cards.")


def _spec(scenario_id: int) -> ScenarioSpec:
    spec = next((s for s in load_specs() if s.id == scenario_id), None)
    if spec is None:
        sys.exit(f"No scenario {scenario_id} in data/scenarios.json.")
    return spec


def _scenario(scenario_id: int, path: Path | None) -> None:
    spec = _spec(scenario_id)
    if path is not None:
        _refuse_existing(path)
    with tempfile.TemporaryDirectory() as scratch:
        with closing(connect_rw(path or Path(scratch) / "scenario.db")) as conn:
            build_scenario(conn, spec)
            _print_scenario(conn, spec)


def _print_scenario(conn: sqlite3.Connection, spec: ScenarioSpec) -> None:
    """Show the evidence without the answer, so a human can work the case first."""
    print(f"Scenario {spec.id} ({spec.difficulty}), card {spec.card_id}")
    print("\nCount against the ledger")
    for v in variance_for_card(conn, spec.card_id):
        listed = listed_by_channel(conn, v.sku_id, v.counted_at)
        print(
            f"  {v.condition:<3}  counted {v.counted:>2}  on hand {v.on_hand:>2}"
            f"  variance {v.variance:>+2}  listed {listed or '-'}"
        )
    print("\nLedger, in the order it was entered")
    for row in conn.execute(
        "SELECT e.*, s.condition FROM ledger_event e JOIN sku s ON s.id = e.sku_id"
        " WHERE s.card_id = ? ORDER BY e.id",
        (spec.card_id,),
    ):
        details = [row[k] for k in ("channel", "ref", "reason") if row[k]]
        if row["recorded_at"] != row["occurred_at"]:
            details.append(f"(entered {row['recorded_at']})")
        print(
            f"  #{row['id']:<3} {row['occurred_at']}  {row['condition']:<3}  {row['type']:<7}"
            f" {row['qty']:>2}  {'  '.join(details)}".rstrip()
        )
    print("\neBay order feed")
    for row in conn.execute(
        "SELECT o.*, s.condition FROM channel_order o JOIN sku s ON s.id = o.sku_id"
        " WHERE s.card_id = ? ORDER BY o.id",
        (spec.card_id,),
    ):
        print(f"  #{row['id']:<3} {row['ordered_at']}  {row['condition']:<3}  {row['qty']:>2}  {row['order_ref']}")
    counted_at = conn.execute("SELECT MAX(counted_at) FROM physical_count").fetchone()[0]
    print(f"\nCounted at {counted_at}. The answer is in data/scenarios.json.")


def _tool(scenario_id: int, name: str, arguments: str) -> None:
    """Call one agent tool exactly as the agent would, on a read-only connection."""
    spec = _spec(scenario_id)
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError as error:
        sys.exit(f"Arguments must be JSON: {error}")
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "scenario.db"
        with closing(connect_rw(path)) as conn:
            build_scenario(conn, spec)
        with closing(connect_ro(path)) as conn:
            try:
                result = run_tool(conn, Principal.AGENT, name, parsed)
            except ToolError as error:
                sys.exit(f"Tool error: {error}")
    print(json.dumps(json.loads(result), indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(prog="ledgerdex")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="create the database and seed cards")
    init.add_argument("--db", type=Path, default=Path("ledgerdex.db"))
    scenario = commands.add_parser("scenario", help="build one scenario and print its evidence")
    scenario.add_argument("id", type=int)
    scenario.add_argument("--db", type=Path, help="also keep the database at this path")
    tool = commands.add_parser("tool", help="run one agent tool on a scenario and print its JSON")
    tool.add_argument("id", type=int)
    tool.add_argument("name")
    tool.add_argument("arguments", help='JSON, for example \'{"card_id": "base1-16"}\'')
    args = parser.parse_args()
    if args.command == "init":
        _init(args.db)
    elif args.command == "scenario":
        _scenario(args.id, args.db)
    elif args.command == "tool":
        _tool(args.id, args.name, args.arguments)


if __name__ == "__main__":
    main()
