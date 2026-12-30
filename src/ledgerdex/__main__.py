"""Command line entry point: python -m ledgerdex <command>."""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

import anthropic
import uvicorn

from ledgerdex.agent import MODEL, AgentRun
from ledgerdex.api import create_app
from ledgerdex.authz import Principal
from ledgerdex.db import connect_ro, connect_rw, init_db, load_cards, seed_cards
from ledgerdex.eval import (
    Case,
    Report,
    agent_solver,
    evaluate,
    format_report,
    rules_solver,
    summarize,
)
from ledgerdex.ledger import listed_by_channel, variance_for_card
from ledgerdex.models import utc_now
from ledgerdex.runner import run_agent
from ledgerdex.scenarios import ScenarioSpec, build_scenario, load_specs
from ledgerdex.tools import ToolError, run_tool


RUNS_DIR = Path("eval_runs")


def _refuse_existing(path: Path) -> None:
    if path.exists():
        sys.exit(f"{path} already exists. Move or delete it first.")


def _init(path: Path) -> None:
    _refuse_existing(path)
    cards = load_cards()
    with closing(connect_rw(path)) as conn:
        init_db(conn)
        with conn:
            seed_cards(conn, cards, utc_now())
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


def _client(model: str) -> anthropic.Anthropic:
    client = anthropic.Anthropic()
    try:
        client.models.retrieve(model)  # free, and fails before anything is created or billed
    except (TypeError, anthropic.APIError) as error:  # the SDK raises TypeError without credentials
        sys.exit(f"Cannot reach {model}: {error}")
    return client


def _run_agent(scenario_id: int, path: Path | None, model: str) -> None:
    """Build a scenario and let the live agent investigate it. Costs money."""
    spec = _spec(scenario_id)
    path = path or Path(f"scenario-{scenario_id}.db")
    _refuse_existing(path)
    client = _client(model)
    with closing(connect_rw(path)) as conn:
        build_scenario(conn, spec)
    run, proposal_id = run_agent(client, path, spec.card_id, utc_now(), model)
    RUNS_DIR.mkdir(exist_ok=True)
    transcript = RUNS_DIR / f"scenario-{scenario_id}-{run.run_id}.json"
    transcript.write_text(run.model_dump_json(indent=2))
    _print_run(run, proposal_id)
    print(f"\nDatabase: {path}\nTranscript: {transcript}")


def _print_run(run: AgentRun, proposal_id: int | None) -> None:
    print(f"Outcome: {run.outcome}" + (f" ({run.detail})" if run.detail else ""))
    if run.proposal is not None:
        print(f"Proposal {proposal_id}, waiting for approval:")
        print(run.proposal.model_dump_json(indent=2))
    print(
        f"{run.turns} turns, {len(run.tool_calls)} tool calls, models {sorted(set(run.models))}\n"
        f"Tokens: {run.input_tokens} input, {run.cache_read_tokens} cache read,"
        f" {run.cache_write_tokens} cache write, {run.output_tokens} output"
    )


def _eval(runs: int, model: str, baseline: bool) -> None:
    """Score every scenario. With the live model this costs money; the baseline is free."""
    if baseline:
        solver, solve, runs = "rules", rules_solver, 1  # rules give the same answer every time
    else:
        solver, solve = model, agent_solver(_client(model), model)
    created_at = utc_now()
    folder = RUNS_DIR / f"eval-{created_at.replace(':', '')}-{solver}"
    folder.mkdir(parents=True)

    def on_case(case: Case, run: AgentRun | None) -> None:
        if run is not None:  # saved as we go, so an interrupted eval keeps its transcripts
            name = f"scenario-{case.scenario_id:02}-run-{case.run}.json"
            (folder / name).write_text(run.model_dump_json(indent=2))
            verdict = "right" if case.fix_correct else "wrong"
            print(f"run {case.run} scenario {case.scenario_id:>2}: {verdict}", file=sys.stderr)

    cases = evaluate(load_specs(), runs, solve, on_case)
    report = Report(
        created_at=created_at, solver=solver, summary=summarize(cases, solver), cases=cases
    )
    results = folder / "results.json"
    results.write_text(report.model_dump_json(indent=2) + "\n")
    print(format_report(report))
    print(f"\nResults: {results}")


def _positive(text: str) -> int:
    if (value := int(text)) < 1:
        raise ValueError
    return value


def _serve(path: Path, port: int) -> None:
    """Serve the approval API on this machine only. Tokens come from the environment."""
    names = {p: f"LEDGERDEX_{p.name}_TOKEN" for p in Principal}
    tokens = {p: os.environ[name] for p, name in names.items() if os.environ.get(name)}
    if Principal.APPROVER not in tokens:
        sys.exit(f"Set {names[Principal.APPROVER]} to a secret of your choice first.")
    try:
        app = create_app(path, tokens)
    except ValueError as error:
        sys.exit(f"Cannot serve: {error}")
    uvicorn.run(app, host="127.0.0.1", port=port)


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
    agent = commands.add_parser("run-agent", help="investigate a scenario with the live model (costs money)")
    agent.add_argument("id", type=int)
    agent.add_argument("--db", type=Path, help="where to create the database (default scenario-<id>.db)")
    agent.add_argument("--model", default=MODEL, help="model to run (default %(default)s)")
    evaluation = commands.add_parser("eval", help="score all scenarios with the live model (costs money)")
    evaluation.add_argument("--runs", type=_positive, default=3, help="times per scenario (default 3)")
    evaluation.add_argument("--model", default=MODEL, help="model to run (default %(default)s)")
    evaluation.add_argument("--baseline", action="store_true", help="score the rules instead, for free")
    serve = commands.add_parser("serve", help="serve the approval API on 127.0.0.1")
    serve.add_argument("--db", type=Path, default=Path("ledgerdex.db"))
    serve.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if args.command == "init":
        _init(args.db)
    elif args.command == "scenario":
        _scenario(args.id, args.db)
    elif args.command == "tool":
        _tool(args.id, args.name, args.arguments)
    elif args.command == "run-agent":
        _run_agent(args.id, args.db, args.model)
    elif args.command == "eval":
        _eval(args.runs, args.model, args.baseline)
    elif args.command == "serve":
        _serve(args.db, args.port)


if __name__ == "__main__":
    main()
