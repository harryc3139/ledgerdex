"""Command line entry point: python -m ledgerdex <command>."""

import argparse
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from ledgerdex.db import connect_rw, init_db, load_cards, seed_cards
from ledgerdex.models import TIMESTAMP_FORMAT


def _init(path: Path) -> None:
    if path.exists():
        sys.exit(f"{path} already exists. Move or delete it first.")
    cards = load_cards()
    with closing(connect_rw(path)) as conn:
        init_db(conn)
        with conn:
            seed_cards(conn, cards, datetime.now(UTC).strftime(TIMESTAMP_FORMAT))
    print(f"Created {path} with {len(cards)} cards.")


def main() -> None:
    parser = argparse.ArgumentParser(prog="ledgerdex")
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="create the database and seed cards")
    init.add_argument("--db", type=Path, default=Path("ledgerdex.db"))
    args = parser.parse_args()
    if args.command == "init":
        _init(args.db)


if __name__ == "__main__":
    main()
