# ledgerdex

Governed LLM operations desk for a small Pokémon TCG seller. An agent investigates
stock-ledger vs physical-count variance using READ-ONLY tools and proposes a typed
action; a human approves it; every state change is audited.

Decisions: docs/DECISIONS.md. Working plan: docs/PLAN.local.md (gitignored, local only;
DECISIONS.md wins if they differ).

## Stack (fixed; do not add dependencies without asking)
Python 3.12, stdlib sqlite3, Pydantic v2, FastAPI + uvicorn, anthropic SDK, pytest
(httpx for FastAPI's TestClient). No ORM, no YAML, no pandas, no web UI.

## Hard constraints (never violate)
- On-hand quantity is DERIVED from ledger_event, never stored in any column.
- ledger_event and audit_log are append-only, enforced by SQLite triggers. Never
  UPDATE or DELETE them, drop the triggers, or work around them in tests.
- The agent has NO write path. Agent tools receive only a connection from
  `db.connect_ro()`. Never pass a read-write connection into tools.py or agent.py.
  Never add a generic SQL tool.
- Every state change calls `audit.write_audit()` in the same transaction.
- Every privileged function calls `authz.authorize(principal, capability)` first.
- docs/DECISIONS.md and the labels in data/scenarios.json are owned by the human.
  Do not change them or fill in their TODOs; propose changes in chat.

## Conventions
- Pydantic models in models.py are the ontology. Convert DB rows at the db boundary;
  no raw dicts in business logic.
- SQL lives next to the function that uses it. Parameterized only, no f-string SQL.
- Timestamps are ISO-8601 UTC strings; scenarios use a seeded logical clock.
- Tests never hit the network. Use the scripted fake Anthropic client.

## Anthropic API
- Default model `claude-haiku-5-5` (`run-agent --model` overrides it); set
  `output_config.effort` explicitly.
- Hand-written tool loop. Append the full `response.content`, thinking blocks
  included, to history unchanged.
- Never force `tool_choice`: Haiku 5.5 accepts it but then skips thinking, and Opus 5.5
  rejects it. Use `auto` with a `strict: true` terminal tool, `propose_action`.
- Check `stop_reason` (refusal, max_tokens) before reading content. Turn cap: 12.

## Commands
    python3.12 -m venv .venv                      # first time only
    .venv/bin/pip install -e ".[dev]"             # first time only
    .venv/bin/pytest -q                           # unit tests, no network
    .venv/bin/python -m ledgerdex init            # create ledgerdex.db, seed cards
    .venv/bin/python -m ledgerdex scenario 5      # print a scenario's evidence (--db PATH keeps it)
    .venv/bin/python -m ledgerdex tool 7 get_counts '{"card_id": "base1-16"}'  # what the agent sees
    .venv/bin/python -m ledgerdex run-agent 3     # live model, costs money; needs API credentials
    .venv/bin/python -m ledgerdex eval --baseline # score the rules baseline, free
    .venv/bin/python -m ledgerdex eval --runs 3   # score the live model on all scenarios, costs money
    export LEDGERDEX_APPROVER_TOKEN=$(openssl rand -hex 16)   # LEDGERDEX_AGENT_TOKEN is optional
    .venv/bin/python -m ledgerdex serve --db scenario-3.db    # approval API on 127.0.0.1:8000
    curl -X POST -H "Authorization: Bearer $LEDGERDEX_APPROVER_TOKEN" localhost:8000/proposals/1/approve

CLI and API commands are added here by the milestone that builds them.

## Milestone workflow (from M1 on)
- One branch and one PR per milestone, branched from an up-to-date `main`.
- Never push to `main` directly.
- Keep the PR description short: what changed, how it was verified, and the files the
  human must review.
- Stop once the PR is open. The human reviews and squash merges. Never merge a PR or
  enable auto-merge.
- Start the next milestone only after the human has merged and says to go.
- Do not create a later milestone's files early.
- GitHub Actions runs pytest on every PR (.github/workflows/tests.yml).
