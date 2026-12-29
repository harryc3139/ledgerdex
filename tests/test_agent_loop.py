import ast
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import anthropic
import httpx
import pytest

from ledgerdex import agent
from ledgerdex.__main__ import main
from ledgerdex.agent import MAX_TURNS, Outcome, investigate, propose_action_definition
from ledgerdex.approvals import NotGrounded, submit
from ledgerdex.authz import NotAuthorized, Principal
from ledgerdex.db import connect_ro, connect_rw
from ledgerdex.models import RecordMissingSale, proposed_action_adapter
from ledgerdex.runner import run_agent
from ledgerdex.scenarios import build_scenario, load_specs

from conftest import day
from fake_anthropic import FakeAnthropic, reply, text, thinking, tool_use

SPEC = next(s for s in load_specs() if s.id == 1)  # an easy unrecorded_sale
CARD = SPEC.card_id
TS = day(31)


@pytest.fixture
def path(tmp_path):
    path = tmp_path / "scenario.db"
    with closing(connect_rw(path)) as conn:
        build_scenario(conn, SPEC)
    return path


@pytest.fixture
def order(path):
    """The order nobody entered: the row a correct proposal has to cite."""
    with closing(connect_ro(path)) as conn:
        return conn.execute(
            "SELECT * FROM channel_order o WHERE NOT EXISTS"
            " (SELECT 1 FROM ledger_event e WHERE e.ref = o.order_ref)"
        ).fetchone()


@pytest.fixture
def right(order):
    return {
        "type": "record_missing_sale",
        "root_cause": "unrecorded_sale",
        "confidence": "high",
        "rationale": "This eBay order has no sale in the ledger.",
        "sku_id": order["sku_id"],
        "quantity": order["qty"],
        "order_ref": order["order_ref"],
        "evidence": [{"source": "channel_order", "id": order["id"], "note": "no matching sale"}],
    }


def propose(proposal):
    return tool_use("propose_action", proposal=proposal)


def counts():
    return tool_use("get_counts", card_id=CARD)


def rows(path, query):
    with closing(connect_ro(path)) as conn:
        return [tuple(r) for r in conn.execute(query)]


AGENT_AUDIT = "SELECT action FROM audit_log WHERE actor = 'agent' ORDER BY id"


def results_in(message):
    """Tool results in a user message, as (is_error, content)."""
    assert message["role"] == "user"
    return [(b["is_error"], b["content"]) for b in message["content"]]


# The whole path


def test_a_good_proposal_reaches_the_queue_with_its_trail(path, right):
    ledger = "SELECT COUNT(*) FROM ledger_event"
    before = rows(path, ledger)
    client = FakeAnthropic(
        reply(thinking(), counts(), tool_use("get_channel_orders", card_id=CARD)),
        reply(propose(right)),
    )
    run, proposal_id = run_agent(client, path, CARD, TS)

    assert run.outcome is Outcome.PROPOSED
    assert isinstance(run.proposal, RecordMissingSale)
    assert (run.turns, run.input_tokens, run.output_tokens, run.cache_read_tokens) == (2, 200, 20, 10)
    queued = rows(path, "SELECT id, card_id, status, created_by, root_cause, payload_json FROM proposed_action")
    assert queued[0][:-1] == (proposal_id, CARD, "PENDING", "agent", "unrecorded_sale")
    assert proposed_action_adapter.validate_json(queued[0][-1]) == run.proposal
    assert rows(path, AGENT_AUDIT) == [("TOOL_CALL",)] * 3 + [("AGENT_RUN",), ("SUBMIT_PROPOSAL",)]
    assert rows(path, ledger) == before
    trail = rows(path, "SELECT after_json FROM audit_log WHERE action = 'SUBMIT_PROPOSAL'")
    assert json.loads(trail[0][0])["run_id"] == run.run_id


def test_history_is_append_only_and_keeps_thinking_unchanged(path, right):
    first = reply(thinking("why", "sig-9"), counts(), tool_use("get_listings", card_id=CARD))
    client = FakeAnthropic(first, reply(propose(right)))
    run, _ = run_agent(client, path, CARD, TS)

    before, after = (r["messages"] for r in client.requests)
    assert after[: len(before)] == before
    assert after[1] == {"role": "assistant", "content": first.content}
    assert [b["tool_use_id"] for b in after[2]["content"]] == [b.id for b in first.content[1:]]
    assert run.transcript[1]["content"][0] == thinking("why", "sig-9")
    json.dumps(run.transcript)  # plain JSON, ready to save


def test_every_request_follows_the_api_rules(path, right):
    client = FakeAnthropic(reply(counts()), reply(propose(right)))
    run_agent(client, path, CARD, TS)
    for request in client.requests:
        assert request["model"] == "claude-haiku-5-5"
        assert request["tool_choice"] == {"type": "auto"}
        assert request["output_config"]["effort"]
        assert request["thinking"]["type"] == "adaptive"
        assert request["fallbacks"] == "default"
        assert not {"temperature", "top_p", "top_k"} & set(request)
        assert len(request["tools"]) == 5 and all(t["strict"] for t in request["tools"])


def test_nothing_sent_to_the_model_names_the_scenario_or_answer_key(path, right):
    client = FakeAnthropic(reply(counts()), reply(propose(right)))
    run_agent(client, path, CARD, TS)
    sent = str(client.requests[0]["messages"]).lower()
    for word in ("scenario", "easy", "plant", "unrecorded"):
        assert word not in sent


# Bad proposals


def broken(right, how):
    evidence = right["evidence"][0]
    return {
        "invented evidence": right | {"evidence": [evidence | {"id": 999}]},
        "invented order": right | {"order_ref": "00-00000-00000"},
        "wrong cause for action": right | {"root_cause": "wrong_condition"},
        "missing field": {k: v for k, v in right.items() if k != "order_ref"},
        "no evidence": right | {"evidence": []},
        "not an object": "record_missing_sale",
    }[how]


BROKEN = {
    "invented evidence": "channel_order 999 does not exist",
    "invented order": "order 00-00000-00000 does not exist",
    "wrong cause for action": "root_cause",
    "missing field": "order_ref",
    "no evidence": "evidence",
    "not an object": "invalid proposal",
}


@pytest.mark.parametrize(("how", "message"), BROKEN.items(), ids=list(BROKEN))
def test_one_bad_proposal_can_be_repaired(path, right, how, message):
    client = FakeAnthropic(reply(propose(broken(right, how))), reply(propose(right)))
    run, proposal_id = run_agent(client, path, CARD, TS)
    [(is_error, content)] = results_in(client.requests[1]["messages"][-1])
    assert is_error and message in content
    assert run.outcome is Outcome.PROPOSED and proposal_id is not None


@pytest.mark.parametrize("how", BROKEN)
def test_a_second_bad_proposal_ends_the_run_and_queues_nothing(path, right, how):
    bad = broken(right, how)
    run, proposal_id = run_agent(FakeAnthropic(reply(propose(bad)), reply(propose(bad))), path, CARD, TS)
    assert (run.outcome, run.proposal, proposal_id) == (Outcome.INVALID_PROPOSAL, None, None)
    assert rows(path, "SELECT * FROM proposed_action") == []
    assert rows(path, AGENT_AUDIT) == [("TOOL_CALL",)] * 2 + [("AGENT_RUN",)]


def test_two_proposals_at_once_are_both_refused(path, right):
    client = FakeAnthropic(reply(propose(right), propose(right)), reply(propose(right)))
    run, _ = run_agent(client, path, CARD, TS)
    assert [is_error for is_error, _ in results_in(client.requests[1]["messages"][-1])] == [True, True]
    assert run.outcome is Outcome.PROPOSED
    assert rows(path, "SELECT COUNT(*) FROM proposed_action") == [(1,)]


# Other ways a run can go


def test_a_failed_lookup_is_reported_back_and_costs_no_repair(path, right):
    client = FakeAnthropic(
        reply(tool_use("get_counts", card_id="nope"), tool_use("run_sql", query="SELECT 1"), counts()),
        reply(propose(right | {"evidence": []})),
        reply(propose(right)),
    )
    run, _ = run_agent(client, path, CARD, TS)
    results = results_in(client.requests[1]["messages"][-1])
    assert [is_error for is_error, _ in results] == [True, True, False]
    assert "unknown card_id" in results[0][1] and "unknown tool" in results[1][1]
    assert run.outcome is Outcome.PROPOSED
    assert [c.ok for c in run.tool_calls] == [False, False, True, False, True]


def test_stopping_without_a_proposal_gets_one_reminder(path, right):
    client = FakeAnthropic(reply(text("It was a missing sale.")), reply(propose(right)))
    assert run_agent(client, path, CARD, TS)[0].outcome is Outcome.PROPOSED
    assert "propose_action" in client.requests[1]["messages"][-1]["content"]

    silent = FakeAnthropic(reply(text("Done.")), reply())  # the second reply is empty
    assert run_agent(silent, path, CARD, TS)[0].outcome is Outcome.INVALID_PROPOSAL


def test_turn_cap_ends_the_run(path):
    client = FakeAnthropic(*(reply(counts()) for _ in range(MAX_TURNS + 1)))
    run, proposal_id = run_agent(client, path, CARD, TS)
    assert (run.outcome, proposal_id, len(client.requests)) == (Outcome.TURN_LIMIT, None, MAX_TURNS)
    assert rows(path, AGENT_AUDIT)[-1] == ("AGENT_RUN",)


@pytest.mark.parametrize(
    ("stop_reason", "outcome"),
    [
        ("refusal", Outcome.REFUSED),
        ("max_tokens", Outcome.STOPPED_EARLY),
        ("model_context_window_exceeded", Outcome.STOPPED_EARLY),
        ("schema_enforcement_failed", Outcome.STOPPED_EARLY),
    ],
)
def test_a_cut_off_reply_is_never_acted_on(path, right, stop_reason, outcome):
    """Even a proposal that looks complete is ignored unless the reply finished."""
    run, proposal_id = run_agent(
        FakeAnthropic(reply(counts()), reply(propose(right), stop_reason=stop_reason)), path, CARD, TS
    )
    assert (run.outcome, proposal_id) == (outcome, None)
    assert rows(path, AGENT_AUDIT) == [("TOOL_CALL",), ("AGENT_RUN",)]


def test_an_api_failure_keeps_the_trail_so_far(path):
    error = anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.invalid"))
    run, proposal_id = run_agent(FakeAnthropic(reply(counts()), error), path, CARD, TS)
    assert (run.outcome, proposal_id) == (Outcome.API_ERROR, None)
    assert rows(path, AGENT_AUDIT) == [("TOOL_CALL",), ("AGENT_RUN",)]


def run_entry(path, run):
    """The run's AGENT_RUN audit entry. There must be exactly one."""
    [(run_id, after)] = rows(path, "SELECT entity_id, after_json FROM audit_log WHERE action = 'AGENT_RUN'")
    assert run_id == run.run_id
    return json.loads(after)


def test_a_successful_run_is_audited_and_linked_to_its_proposal(path, right):
    client = FakeAnthropic(reply(counts()), reply(propose(right)))
    run, proposal_id = run_agent(client, path, CARD, TS)
    assert run_entry(path, run) == {
        "card_id": CARD,
        "outcome": "proposed",
        "detail": None,
        "model": "claude-haiku-5-5",
        "models": ["claude-haiku-5-5", "claude-haiku-5-5"],
        "input_tokens": 200,
        "cache_read_tokens": 10,
        "cache_write_tokens": 0,
        "output_tokens": 20,
    }
    linked = (
        "SELECT p.entity_id FROM audit_log r JOIN audit_log p"
        " ON p.action = 'SUBMIT_PROPOSAL' AND json_extract(p.after_json, '$.run_id') = r.entity_id"
        " WHERE r.action = 'AGENT_RUN'"
    )
    assert rows(path, linked) == [(str(proposal_id),)]


def test_an_invalid_proposal_run_is_audited_with_its_reason(path, right):
    bad = reply(propose(broken(right, "invented evidence")))
    run, _ = run_agent(FakeAnthropic(bad, bad), path, CARD, TS)
    entry = run_entry(path, run)
    assert entry["outcome"] == "invalid_proposal"
    assert "channel_order 999 does not exist" in entry["detail"]
    assert (entry["input_tokens"], entry["output_tokens"]) == (200, 20)


def test_an_api_error_on_the_first_turn_is_still_audited(path):
    error = anthropic.APIConnectionError(request=httpx.Request("POST", "https://example.invalid"))
    run, _ = run_agent(FakeAnthropic(error), path, CARD, TS, "claude-opus-5-5")
    assert rows(path, AGENT_AUDIT) == [("AGENT_RUN",)]
    entry = run_entry(path, run)
    assert (entry["outcome"], entry["detail"]) == ("api_error", str(error))
    assert (entry["model"], entry["models"]) == ("claude-opus-5-5", [])
    assert not any(entry[k] for k in entry if k.endswith("_tokens"))


def test_a_fallback_model_is_recorded_and_its_marker_sent_back(path, right):
    marker = {
        "type": "fallback",
        "from": {"model": "claude-opus-5-5"},
        "to": {"model": "claude-opus-4-8"},
        "trigger": {"type": "refusal", "category": "cyber"},
    }
    client = FakeAnthropic(
        reply(marker, counts(), model="claude-opus-4-8"),
        reply(propose(right), model="claude-opus-5-5"),
    )
    run, _ = run_agent(client, path, CARD, TS, "claude-opus-5-5")
    assert run.model == "claude-opus-5-5"
    assert run.models == ["claude-opus-4-8", "claude-opus-5-5"]
    assert client.requests[1]["messages"][1]["content"][0].type == "fallback"
    assert run.transcript[1]["content"][0]["from"] == {"model": "claude-opus-5-5"}


# The boundary


def test_the_agent_refuses_a_writable_connection(path):
    with closing(connect_rw(path)) as conn, pytest.raises(ValueError, match="connect_ro"):
        investigate(FakeAnthropic(reply(counts())), conn, CARD)


def test_the_agent_module_imports_nothing_that_can_write():
    imported = set()
    for node in ast.walk(ast.parse(Path(agent.__file__).read_text())):
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
    assert {m for m in imported if m.startswith("ledgerdex")} == {
        "ledgerdex.authz",
        "ledgerdex.grounding",
        "ledgerdex.models",
        "ledgerdex.tools",
    }
    assert "importlib" not in imported


def test_only_the_agent_may_submit_and_only_grounded_proposals(path, right):
    good = proposed_action_adapter.validate_python(right)
    bad = proposed_action_adapter.validate_python(broken(right, "invented evidence"))
    with closing(connect_rw(path)) as conn:
        with pytest.raises(NotAuthorized), conn:
            submit(conn, Principal.APPROVER, CARD, good, "run", TS)
        with pytest.raises(NotGrounded, match="999"), conn:
            submit(conn, Principal.AGENT, CARD, bad, "run", TS)
    assert rows(path, "SELECT * FROM proposed_action") == []


def test_a_proposal_is_not_queued_if_its_audit_row_fails(path, right, monkeypatch):
    def fail(*_):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr("ledgerdex.approvals.write_audit", fail)
    with pytest.raises(sqlite3.OperationalError):
        run_agent(FakeAnthropic(reply(counts()), reply(propose(right))), path, CARD, TS)
    assert rows(path, "SELECT * FROM proposed_action") == []
    assert rows(path, AGENT_AUDIT) == [("TOOL_CALL",)] * 2 + [("AGENT_RUN",)]


def test_proposal_schema_uses_only_what_strict_mode_supports():
    def check(node):
        if isinstance(node, list):
            for item in node:
                check(item)
        elif isinstance(node, dict):
            assert not {"oneOf", "discriminator", "minimum", "exclusiveMinimum", "exclusiveMaximum",
                        "minLength", "default"} & set(node)  # fmt: skip
            if node.get("type") == "object" and "properties" in node:
                assert node["additionalProperties"] is False
                assert node["required"] == list(node["properties"])
            for key, value in node.items():
                check(list(value.values()) if key in ("properties", "$defs") else value)

    definition = propose_action_definition()
    assert definition["strict"] is True and definition["input_schema"]["type"] == "object"
    check(definition["input_schema"])


@pytest.mark.parametrize(
    ("flags", "expected"),
    [([], "claude-haiku-5-5"), (["--model", "claude-opus-5-5"], "claude-opus-5-5")],
)
def test_the_cli_model_option_reaches_every_request(tmp_path, monkeypatch, flags, expected):
    client = FakeAnthropic(reply(text("Done.")), reply(text("Done.")))  # two requests, then it gives up
    checked = []
    client.models.retrieve = checked.append
    monkeypatch.setattr("ledgerdex.__main__.anthropic.Anthropic", lambda: client)
    monkeypatch.setattr("sys.argv", ["ledgerdex", "run-agent", "3", *flags])
    monkeypatch.chdir(tmp_path)
    main()
    assert checked == [expected]
    assert {r["model"] for r in client.requests} == {expected}
    saved = json.loads(next((tmp_path / "eval_runs").iterdir()).read_text())
    assert saved["model"] == expected
