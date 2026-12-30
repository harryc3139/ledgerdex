# ledgerdex

A small seller of Pokémon cards keeps a stock ledger by hand. Sooner or later a physical count
disagrees with it, and someone has to work out why: a sale nobody entered, one card sold twice, a
card filed under the wrong condition, or something the records can't explain.

ledgerdex gives that investigation to an LLM agent without giving it the books. The agent reads the
records, proposes one typed correction and cites its evidence. A person approves or rejects it. Only
an approval changes the ledger, and every change is audited.

**Result:** Claude Haiku 5.5 got 53 of 54 eval runs right for about $0.09. A few if-statements got all 18 scenarios right for free. [Both numbers matter](#eval).

## How it works

```mermaid
flowchart LR
    DB[("SQLite<br/>ledger, counts,<br/>eBay orders")]
    DB -- "4 read-only tools" --> Agent["Agent loop<br/>(Claude)"]
    Agent -- "typed proposal<br/>with evidence" --> Check{"Schema and<br/>evidence checks"}
    Check -- "one chance to fix" --> Agent
    Check -- PENDING --> Queue["Approval queue"]
    Human(["Seller"]) -- "approve or reject<br/>(HTTP API)" --> Queue
    Queue -- "approved: ledger events<br/>and audit rows,<br/>one transaction" --> DB
```

- **On-hand is never stored.** It is always added up from an append-only list of ledger events, as of
  the moment of the count. Each event records when it happened and when it was entered, because sales
  get entered late.
- **The agent proposes one of four actions:** `RecordMissingSale`, `ResolveOversell`, `Reclassify` or
  `NoAction`. Each has its own fields and its own fixed effect on the ledger, so the seller can see
  what approving will do.

## What stops the agent doing damage

These are enforced in code, not requested in the prompt.

| Risk                              | What stops it                                                                                                      |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| The agent writes to the database  | Its tools get a read-only SQLite connection. There are four fixed lookups and no SQL tool                          |
| It approves its own proposal      | The capability map lets the agent read and propose, and the approver approve and reject. Neither can do both       |
| It cites records that don't exist | Every cited id is looked up. A bad proposal gets one repair, then the run ends and nothing is queued               |
| The same fix is approved twice    | A decision is final. A correction must also move the book closer to the count, and can't enter an eBay order twice |
| Something fails halfway           | The decision, ledger events and audit rows share one transaction                                                   |
| History gets rewritten            | SQLite triggers block updates and deletes on the ledger and the audit log                                          |

## Try it

You need Python 3.12.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q                            # no network needed
.venv/bin/python -m ledgerdex scenario 3       # see a case the way the seller would
.venv/bin/python -m ledgerdex eval --baseline  # score the rules, free
```

To run the agent, sign in with `ant auth login` or set `ANTHROPIC_API_KEY`. One investigation costs
well under a cent on Haiku.

```bash
.venv/bin/python -m ledgerdex run-agent 3 --db demo-3.db
```

Then approve what it proposed:

```bash
export LEDGERDEX_APPROVER_TOKEN=$(openssl rand -hex 16)
.venv/bin/python -m ledgerdex serve --db demo-3.db &
```

Once the server says it is running:

```bash
curl -X POST -H "Authorization: Bearer $LEDGERDEX_APPROVER_TOKEN" localhost:8000/proposals/1/approve
curl -H "Authorization: Bearer $LEDGERDEX_APPROVER_TOKEN" "localhost:8000/audit?entity_type=proposed_action&entity_id=1"
kill %1
```

The last audit entry shows the variance before and after.

## Eval

There are 18 generated scenarios: five for each of three causes, plus three controls where the right
answer is "not enough evidence". Six are easy. Twelve are hard, with ordinary sales, late entries and
near misses mixed in. The agent never sees the label, and its prompt describes the causes in business
terms without giving the exact rules.

|                                                 | Haiku 5.5, 3 runs | Rules baseline |
| ----------------------------------------------- | ----------------- | -------------- |
| Root cause accuracy, mean (range across runs)   | 98% (94% to 100%) | 100%           |
| Whole fix right: cause, SKU, quantity and order | 53/54             | 18/18          |
| Wrong ledger changes proposed                   | 0/54              | 0/18           |

| Cause                   | Precision | Recall |
| ----------------------- | --------- | ------ |
| `unrecorded_sale`       | 15/15     | 15/15  |
| `double_listed`         | 15/15     | 15/15  |
| `wrong_condition`       | 14/14     | 14/15  |
| `insufficient_evidence` | 9/10      | 9/9    |

**The one miss** was scenario 11, run 3. One condition was a card over and another a card under. The
agent said a mis-sorted card was possible, but that no record showed it, and asked for a recount. It
got the same case right in the other two runs. I left the prompt alone, because tuning it on the test
cases would make the score meaningless.

**What this doesn't show.** The rules baseline follows the same definitions the scenarios were
generated from, so it was always going to do well. For these four causes, on data this tidy, you don't
need an LLM. The eval shows the agent can reach the answer without being handed the rules, and that it
declines to guess on all three controls. Whether it helps on messier records is untested.

Full results are in [eval_runs/sample.json](eval_runs/sample.json). `python -m ledgerdex eval --runs 3`
repeats the eval.

## Decisions I made and alternatives I rejected

The full list, with my reasons, is in [docs/DECISIONS.md](docs/DECISIONS.md).

**Data: ledger, counts and a separate eBay order feed.** With only the ledger and the counts, I could
see that something was wrong but not why. The order feed gives the agent somewhere to start.
_Rejected:_ ledger and counts only, because a missing sale would be a guess. A separate listings
table, because it would repeat what the ledger already says and could drift from it.

**Actions: one type per cause, plus "no action".** I want the agent to say it doesn't have enough
evidence instead of guessing. _Rejected:_ a single generic adjustment, which hides the reason from the
approver and can't move stock between two conditions. A free-form list of ledger changes, which would
let the model write to the ledger by proxy.

**Permissions: a capability map and a read-only connection.** The agent can hallucinate, so it can only
propose, and a person has to approve. _Rejected:_ permission checks alone, because one bug could let
the agent write. A hash-chained audit log, which I left out of this version.

**Scenarios: easy and hard cases, plus controls.** Easy cases alone wouldn't prove much. If the agent
guesses, wrong causes end up in the records and any later analysis of why stock goes missing is wrong
too. _Rejected:_ 15 clean cases, which would have been too easy to learn from.

**Approve or reject, no editing.** What the approver saw is exactly what gets applied.

## Limitations

- **The data is synthetic, small and tidy.** There are 18 scenarios with one problem each, built from
  clear definitions, so a rules baseline also solves them all. Repeating them shows consistency, not
  how the agent does on new cases. Whether it beats rules on messy, real records is the next thing to
  test.
- **Some steps still depend on the seller:** checking the actual card before approving a reclassify,
  and cancelling the eBay order after an oversell.

Smaller gaps:

- After an oversell, both sales stay in the ledger, so sales totals include the cancelled one.
- The API uses fixed tokens and runs only on this machine. It is not real authentication.
- Someone who can edit the database file could still rewrite history.
- Tool calls are audited when a run ends, so a run killed partway leaves no trail.
- I haven't tested prompt injection. The agent can't write to the ledger, so the worst case should be
  a bad proposal that a person still has to approve.

**Next:** try it on a real seller's records, then report which causes come up most, so the seller can
fix the source of the problem.

## How this was built

I built this with [Claude Code](https://claude.com/claude-code), which wrote the code, the tests and
the first draft of this README. It set out options for the main design decisions, and I chose between
them. I wrote the definition of each root cause. Claude Code turned those into the 18 labelled
scenarios, and I confirmed the labels before the eval ran. Each milestone was a pull request that I
reviewed and merged.
