"""Score the agent, or the rules baseline, against the answer key.

The solver gets a database path and a card id, never the spec, so it cannot see the label.
A run that ends without a proposal counts as a wrong answer.
"""

import sqlite3
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any, Literal

import anthropic

from ledgerdex.agent import AgentRun, Outcome
from ledgerdex.baseline import propose_by_rules
from ledgerdex.db import connect_ro, connect_rw
from ledgerdex.models import Confidence, Model, ProposedAction, RootCause, Timestamp, utc_now
from ledgerdex.runner import run_agent
from ledgerdex.scenarios import ScenarioSpec, build_scenario

WORKERS = 4
NO_ANSWER = "no_answer"

# USD per million tokens: input, 5-minute cache write, cache read, output.
# From platform.claude.com/docs/en/about-claude/pricing on 2026-12-30.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50),  # prompts up to 100,000 tokens
    "claude-sonnet-5-5": (2.00, 2.50, 0.10, 10.00),
    "claude-opus-5-5": (4.00, 5.00, 0.20, 20.00),
    "claude-opus-5-6": (4.00, 5.00, 0.20, 20.00),
}

Solver = Callable[[Path, str], tuple[ProposedAction | None, AgentRun | None]]


class Case(Model):
    """One scenario, investigated once."""

    scenario_id: int
    run: int
    difficulty: Literal["easy", "hard"]
    expected: RootCause
    predicted: RootCause | None
    fix_correct: bool  # the cause is right and so are the SKU, quantity and order
    confidence: Confidence | None
    outcome: Outcome
    detail: str | None = None
    run_id: str | None = None
    models: list[str] = []
    input_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0

    @property
    def correct(self) -> bool:
        return self.predicted is self.expected


class Score(Model):
    hits: int
    total: int

    @property
    def rate(self) -> float | None:
        """None when there is nothing to divide by, which is not the same as zero."""
        return self.hits / self.total if self.total else None


class CauseScore(Model):
    precision: Score  # of the times it named this cause, how often it was right
    recall: Score  # of the times this was the cause, how often it said so


class Summary(Model):
    accuracy: Score
    accuracy_by_run: list[Score]
    fix_accuracy: Score
    by_difficulty: dict[str, Score]
    by_cause: dict[str, CauseScore]
    by_confidence: dict[str, Score]
    confusion: dict[str, dict[str, int]]  # expected, then predicted or no_answer
    wrong_fixes: Score  # wrong proposals that would change the ledger if approved
    outcomes: dict[str, int]
    cost_usd: float | None


class Report(Model):
    created_at: Timestamp
    solver: str  # a model id, or "rules"
    summary: Summary
    cases: list[Case]


def agent_solver(client: anthropic.Anthropic, model: str) -> Solver:
    def solve(path: Path, card_id: str) -> tuple[ProposedAction | None, AgentRun]:
        run, _ = run_agent(client, path, card_id, utc_now(), model)
        return run.proposal, run

    return solve


def rules_solver(path: Path, card_id: str) -> tuple[ProposedAction, None]:
    with closing(connect_ro(path)) as conn:
        return propose_by_rules(conn, card_id), None


def evaluate(
    specs: list[ScenarioSpec],
    runs: int,
    solve: Solver,
    on_case: Callable[[Case, AgentRun | None], None] = lambda case, run: None,
) -> list[Case]:
    """Investigate every scenario `runs` times, each in its own fresh database.

    `on_case` is called in this thread as results come in, in a fixed order.
    """
    jobs = [(spec, n) for n in range(1, runs + 1) for spec in specs]
    cases = []
    with ThreadPoolExecutor(WORKERS) as pool:
        for case, run in pool.map(lambda job: _run_case(*job, solve), jobs):
            on_case(case, run)
            cases.append(case)
    return cases


def _run_case(spec: ScenarioSpec, n: int, solve: Solver) -> tuple[Case, AgentRun | None]:
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "ledger.db"
        with closing(connect_rw(path)) as conn:
            build_scenario(conn, spec)
        proposal, run = solve(path, spec.card_id)
        with closing(connect_ro(path)) as conn:
            fix = expected_fix(conn, spec)
    trace = {}
    if run is not None:
        trace = run.model_dump(include=set(Case.model_fields) & set(AgentRun.model_fields))
    return Case(
        **{"outcome": Outcome.PROPOSED}
        | trace
        | {
            "scenario_id": spec.id,
            "run": n,
            "difficulty": spec.difficulty,
            "expected": spec.root_cause,
            "predicted": proposal and proposal.root_cause,
            "confidence": proposal and proposal.confidence,
            "fix_correct": proposal is not None and proposal.model_dump(include=set(fix)) == fix,
        }
    ), run


def expected_fix(conn: sqlite3.Connection, spec: ScenarioSpec) -> dict[str, Any]:
    """The parameters a correct proposal has, worked out from the answer key and the records."""
    skus = dict(
        conn.execute("SELECT condition, id FROM sku WHERE card_id = ?", (spec.card_id,)).fetchall()
    )
    sku_id = skus[spec.condition]
    if spec.root_cause is RootCause.INSUFFICIENT_EVIDENCE:
        return {"type": "no_action"}
    if spec.root_cause is RootCause.WRONG_CONDITION:
        return {
            "type": "reclassify",
            "from_sku_id": sku_id,
            "to_sku_id": skus[spec.counted_as],
            "quantity": spec.quantity,
        }
    # The planted order is always the last one before the count.
    [ref] = conn.execute(
        "SELECT order_ref FROM channel_order WHERE sku_id = ?"
        " AND ordered_at < (SELECT MAX(counted_at) FROM physical_count)"
        " ORDER BY ordered_at DESC LIMIT 1",
        (sku_id,),
    ).fetchone()
    fix = {"sku_id": sku_id, "quantity": spec.quantity}
    if spec.root_cause is RootCause.UNRECORDED_SALE:
        return {"type": "record_missing_sale", "order_ref": ref} | fix
    return {"type": "resolve_oversell", "order_refs": [ref]} | fix


def summarize(cases: list[Case], solver: str) -> Summary:
    def score(chosen: Iterable[Case], hit: Callable[[Case], bool] = lambda c: c.correct) -> Score:
        hits = [hit(c) for c in chosen]
        return Score(hits=sum(hits), total=len(hits))

    def changes_ledger_wrongly(c: Case) -> bool:
        return c.predicted not in (None, RootCause.INSUFFICIENT_EVIDENCE) and not c.fix_correct

    confusion = {e.value: {p: 0 for p in [*RootCause, NO_ANSWER]} for e in RootCause}
    for c in cases:
        confusion[c.expected][c.predicted or NO_ANSWER] += 1
    return Summary(
        accuracy=score(cases),
        accuracy_by_run=[
            score(c for c in cases if c.run == n) for n in sorted({c.run for c in cases})
        ],
        fix_accuracy=score(cases, lambda c: c.fix_correct),
        by_difficulty={
            d: score(c for c in cases if c.difficulty == d) for d in ("easy", "hard")
        },
        by_cause={
            cause.value: CauseScore(
                precision=score(c for c in cases if c.predicted is cause),
                recall=score(c for c in cases if c.expected is cause),
            )
            for cause in RootCause
        },
        by_confidence={
            level.value: score(c for c in cases if c.confidence is level) for level in Confidence
        },
        confusion=confusion,
        wrong_fixes=score(cases, changes_ledger_wrongly),
        outcomes=dict(Counter(c.outcome.value for c in cases)),
        cost_usd=_cost(cases, solver),
    )


def _cost(cases: list[Case], solver: str) -> float | None:
    """Approximate: every turn is priced as `solver`, even one a fallback model answered."""
    if solver == "rules":
        return 0.0
    if solver not in PRICES:
        return None
    fresh, write, read, out = PRICES[solver]
    return sum(
        c.input_tokens * fresh
        + c.cache_write_tokens * write
        + c.cache_read_tokens * read
        + c.output_tokens * out
        for c in cases
    ) / 1_000_000


def format_report(report: Report) -> str:
    s = report.summary
    rates = [r.rate for r in s.accuracy_by_run]
    lines = [
        f"{report.solver}: {len(rates)} run(s) of {s.accuracy_by_run[0].total} scenarios",
        "",
        f"Root cause accuracy  mean {_percent(sum(rates) / len(rates))},"
        f" range {_percent(min(rates))} to {_percent(max(rates))} across runs",
        f"Whole fix correct    {_show(s.fix_accuracy)}  (cause, SKU, quantity and order)",
        f"Wrong ledger changes {_show(s.wrong_fixes)}  (proposed, for the approver to catch)",
        f"Easy                 {_show(s.by_difficulty['easy'])}",
        f"Hard                 {_show(s.by_difficulty['hard'])}",
        "",
        f"{'Cause':<24}{'Precision':<16}Recall",
        *(
            f"{cause:<24}{_show(c.precision):<16}{_show(c.recall)}"
            for cause, c in s.by_cause.items()
        ),
        "",
        "Expected (rows) against answered (columns)",
        f"{'':<24}" + "".join(f"{p.removesuffix('_evidence'):>17}" for p in [*RootCause, NO_ANSWER]),
        *(
            f"{expected:<24}" + "".join(f"{n:>17}" for n in row.values())
            for expected, row in s.confusion.items()
        ),
        "",
        "Accuracy by stated confidence  "
        + ", ".join(f"{level} {_show(c)}" for level, c in s.by_confidence.items()),
        "Outcomes  " + ", ".join(f"{name} {n}" for name, n in sorted(s.outcomes.items())),
        "Approximate cost  " + ("unknown" if s.cost_usd is None else f"${s.cost_usd:.2f}"),
    ]
    if errors := s.outcomes.get(Outcome.API_ERROR):
        lines += ["", f"WARNING: {errors} run(s) hit an API error and count as wrong. Do not quote this."]
    if wrong := [c for c in report.cases if not c.fix_correct]:
        lines += ["", "Not fully correct"]
        lines += [
            f"  scenario {c.scenario_id}, run {c.run}: expected {c.expected},"
            f" answered {c.predicted or f'{NO_ANSWER} ({c.outcome})'}"
            + (", wrong details" if c.correct else "")
            for c in wrong
        ]
    return "\n".join(lines)


def _percent(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate:.0%}"


def _show(score: Score) -> str:
    return f"{score.hits}/{score.total} {_percent(score.rate)}"
