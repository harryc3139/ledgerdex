import json
import sys
from contextlib import closing

import anthropic
import httpx
import pytest

from ledgerdex import __main__ as cli
from ledgerdex.agent import Outcome
from ledgerdex.baseline import propose_by_rules
from ledgerdex.db import connect_ro
from ledgerdex.eval import (
    Case,
    Report,
    agent_solver,
    evaluate,
    format_report,
    rules_solver,
    summarize,
)
from ledgerdex.ledger import append_event, record_count
from ledgerdex.models import PhysicalCount, RootCause
from ledgerdex.scenarios import load_specs

from conftest import CARD_ID, day, event
from fake_anthropic import FakeAnthropic, reply, tool_use

SPECS = load_specs()
SALE, DOUBLE, CONDITION, UNSURE = RootCause


def case(expected, predicted, run=1, fix=None, difficulty="hard", confidence="high", **fields):
    return Case(
        scenario_id=1,
        run=run,
        difficulty=difficulty,
        expected=expected,
        predicted=predicted,
        fix_correct=(expected is predicted) if fix is None else fix,
        confidence=confidence if predicted else None,
        outcome=Outcome.PROPOSED if predicted else Outcome.REFUSED,
        **fields,
    )


# Worked out by hand: 6 cases, 3 right causes, 2 right fixes.
CASES = [
    case(SALE, SALE, difficulty="easy"),
    case(SALE, SALE, fix=False),
    case(SALE, UNSURE, confidence="low"),
    case(DOUBLE, SALE, run=2),
    case(DOUBLE, None, run=2),
    case(UNSURE, UNSURE, run=2, confidence="low"),
]


def pair(score):
    return score.hits, score.total


def test_metrics_match_a_hand_worked_example():
    s = summarize(CASES, "rules")
    assert pair(s.accuracy) == (3, 6)
    assert [pair(r) for r in s.accuracy_by_run] == [(2, 3), (1, 3)]
    assert pair(s.fix_accuracy) == (2, 6)
    assert {d: pair(v) for d, v in s.by_difficulty.items()} == {"easy": (1, 1), "hard": (2, 5)}
    assert {c: (pair(v.precision), pair(v.recall)) for c, v in s.by_cause.items()} == {
        SALE: ((2, 3), (2, 3)),
        DOUBLE: ((0, 0), (0, 2)),
        CONDITION: ((0, 0), (0, 0)),
        UNSURE: ((1, 2), (1, 1)),
    }
    assert {c: pair(v) for c, v in s.by_confidence.items()} == {
        "low": (1, 2),
        "medium": (0, 0),
        "high": (2, 3),
    }
    assert pair(s.wrong_fixes) == (2, 6)  # right cause with wrong details, and a wrong cause
    assert s.confusion[SALE] == {SALE: 2, DOUBLE: 0, CONDITION: 0, UNSURE: 1, "no_answer": 0}
    assert s.confusion[DOUBLE] == {SALE: 1, DOUBLE: 0, CONDITION: 0, UNSURE: 0, "no_answer": 1}
    assert s.outcomes == {"proposed": 5, "refused": 1}


def test_a_cause_never_named_has_no_precision():
    s = summarize(CASES, "rules")
    assert s.by_cause[DOUBLE].precision.rate is None
    assert s.by_cause[DOUBLE].recall.rate == 0


def test_cost_prices_each_kind_of_token():
    million = 1_000_000
    cases = [
        case(SALE, SALE, input_tokens=million, cache_write_tokens=million),
        case(SALE, SALE, cache_read_tokens=million, output_tokens=million),
    ]
    assert summarize(cases, "claude-opus-5-5").cost_usd == pytest.approx(4 + 5 + 0.20 + 20)
    assert summarize(cases, "some-new-model").cost_usd is None


def report(cases):
    return format_report(
        Report(created_at=day(1), solver="rules", summary=summarize(cases, "rules"), cases=cases)
    )


def test_the_report_shows_the_range_and_every_miss():
    printed = report(CASES)
    assert "mean 50%, range 33% to 67% across runs" in printed
    assert "expected double_listed, answered no_answer (refused)" in printed
    assert "answered unrecorded_sale, wrong details" in printed
    assert "WARNING" not in printed


def test_the_report_warns_when_the_api_failed():
    broken = case(SALE, None).model_copy(update={"outcome": Outcome.API_ERROR})
    assert "WARNING: 1 run(s) hit an API error" in report([broken])


# Running scenarios


def test_the_rules_baseline_solves_every_scenario():
    cases = evaluate(SPECS, 1, rules_solver)
    assert [c.scenario_id for c in cases] == [s.id for s in SPECS]
    assert all(c.correct and c.fix_correct for c in cases)


def test_the_baseline_does_not_guess(conn):
    with conn:
        append_event(conn, event("RECEIVE", 2, 1))
        record_count(
            conn, PhysicalCount(sku_id=1, counted_qty=3, counted_at=day(20), counted_by="seller")
        )
    assert propose_by_rules(conn, CARD_ID).root_cause is UNSURE


def test_the_solver_sees_only_a_fresh_database_and_a_card(tmp_path):
    seen = []

    def solve(path, card_id):
        with closing(connect_ro(path)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM proposed_action").fetchone()[0] == 0
        seen.append((path, card_id))
        return None, None

    cases = evaluate(SPECS[:2], 2, solve)
    assert [(c.run, c.scenario_id) for c in cases] == [(1, 1), (1, 2), (2, 1), (2, 2)]
    assert len({path for path, _ in seen}) == 4
    assert sorted(card for _, card in seen) == sorted([SPECS[0].card_id, SPECS[1].card_id] * 2)
    assert not any("scenario" in str(path) for path, _ in seen)
    assert not any(c.correct or c.fix_correct for c in cases)


WRONG_DETAILS = {
    1: [{"quantity": 2}, {"order_ref": "other"}, {"sku_id": 999}],
    6: [{"quantity": 2}, {"order_refs": ["other"]}],
    11: [{"quantity": 2}, "swapped"],
}


@pytest.mark.parametrize(
    ("scenario_id", "change"), [(i, c) for i, changes in WRONG_DETAILS.items() for c in changes], ids=str
)
def test_the_right_cause_with_wrong_details_is_not_a_correct_fix(scenario_id, change):
    def solve(path, card_id):
        proposal, _ = rules_solver(path, card_id)
        update = change
        if change == "swapped":
            update = {"from_sku_id": proposal.to_sku_id, "to_sku_id": proposal.from_sku_id}
        return proposal.model_copy(update=update), None

    [result] = evaluate([s for s in SPECS if s.id == scenario_id], 1, solve)
    assert result.correct and not result.fix_correct


def test_an_agent_run_is_scored_with_its_tokens():
    spec = SPECS[-1]  # a control
    answer = {
        "type": "no_action",
        "root_cause": "insufficient_evidence",
        "confidence": "low",
        "rationale": "Nothing explains it.",
        "evidence": [],
    }
    client = FakeAnthropic(
        reply(tool_use("get_counts", card_id=spec.card_id)),
        reply(tool_use("propose_action", proposal=answer)),
    )
    [result] = evaluate([spec], 1, agent_solver(client, "claude-haiku-5-5"))
    assert result.correct and result.fix_correct and result.confidence == "low"
    assert (result.input_tokens, result.cache_read_tokens, result.output_tokens) == (200, 10, 20)
    assert result.run_id and result.models == ["claude-haiku-5-5"] * 2


# The command


def run_cli(monkeypatch, tmp_path, *arguments):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["ledgerdex", "eval", *arguments])
    cli.main()
    [folder] = (tmp_path / "eval_runs").iterdir()
    return folder, Report.model_validate_json((folder / "results.json").read_text())


def test_the_baseline_command_never_creates_a_client(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli.anthropic, "Anthropic", lambda: pytest.fail("the baseline is free"))
    folder, saved = run_cli(monkeypatch, tmp_path, "--baseline")
    assert (saved.solver, pair(saved.summary.accuracy)) == ("rules", (18, 18))
    assert "Whole fix correct    18/18 100%" in capsys.readouterr().out
    assert [p.name for p in folder.iterdir()] == ["results.json"]


def test_the_live_command_saves_every_transcript(monkeypatch, tmp_path, capsys):
    error = anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.invalid"))
    client = FakeAnthropic(*[error] * 36)
    monkeypatch.setattr(cli.anthropic, "Anthropic", lambda: client)
    folder, saved = run_cli(monkeypatch, tmp_path, "--runs", "2", "--model", "claude-opus-5-5")
    assert saved.solver == "claude-opus-5-5"
    assert {r["model"] for r in client.requests} == {"claude-opus-5-5"} and len(client.requests) == 36
    transcripts = sorted(folder.glob("scenario-*.json"))
    assert len(transcripts) == 36
    assert json.loads(transcripts[0].read_text())["outcome"] == "api_error"
    assert "WARNING: 36 run(s)" in capsys.readouterr().out


@pytest.mark.parametrize("runs", ["0", "-1", "x"])
def test_runs_must_be_positive(monkeypatch, runs):
    monkeypatch.setattr(sys, "argv", ["ledgerdex", "eval", "--runs", runs])
    with pytest.raises(SystemExit):
        cli.main()
