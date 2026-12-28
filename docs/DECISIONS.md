# Design decisions

Owned by the human. Claude Code implements around these and does not change them.

- **Chosen** = picked explicitly by me.
- **Default** = the recommended option, in force unless I change it.
- **Why** = my own words. `TODO` means not written yet.

## D1. Data sources: B (Chosen)

Ledger and counts, plus `channel_order`, a read-only imported marketplace order feed.
Listings are derived from LIST/DELIST events, not stored in their own table.

**Why:** I want three separate records to check against each other: the book (what the system says we have), the latest physical count (what is actually there), and the marketplace's sales record. The book and the count show me there is a discrepancy. The sales record gives me somewhere to start investigating why.

| Sub-decision | Value | Status |
|---|---|---|
| Condition scale | NM / LP / MP / HP / DMG | Default |
| Quantity sign | `qty > 0` with sign implied by type; only ADJUST is signed | Default |
| Ledger event time | Two fields: `occurred_at` (when it happened) and `recorded_at` (when it was entered). On-hand as of a count uses `occurred_at` | Chosen |

## D2. ProposedAction schema: B (Chosen)

Discriminated union: `RecordMissingSale`, `ResolveOversell`, `Reclassify`, `NoAction`.
All share `root_cause`, `evidence[]`, `confidence` and `rationale`.

**Why:** Stock can be over or under for many reasons. For the MVP I cover three: a sale that was never recorded, one card sold to two buyers, and a card counted under the wrong condition. Each has its own action. Real life has more causes, such as theft or stock that arrived and was never recorded, so the fourth option is "no action": the agent says it doesn't have enough evidence instead of guessing.

| Sub-decision | Value | Status |
|---|---|---|
| Evidence item | `{source, id, note}`; every id is verified in code before queueing | Default |
| Confidence | `low` / `medium` / `high` | Default |
| `NoAction` / `insufficient_evidence` | Included (required by D4 option C) | Chosen via D4 |

## D3. Permission model: B (Chosen)

Capability map in code, plus a read-only SQLite connection for the agent's tools.
No hash-chained audit log.

**Why:** The agent can hallucinate, so it has no write access to the database. It can only propose a change, and a person has to review and approve it before the ledger is updated.

| Sub-decision | Value | Status |
|---|---|---|
| Approver can edit a proposal | No: approve, or reject with a reason | Default |
| Approving twice | Second call returns 409 and applies nothing | Default |

## D4. Scenarios: B + C (Chosen)

18 scenarios: 5 per root cause across easy and hard tiers, plus 3 controls labelled
`insufficient_evidence`.

**Why:** Easy cases alone won't prove the agent works in real life, where the problem is buried among normal sales and listings. So each cause has easy and hard cases. I also added three cases where the right answer is "not enough evidence", because if the agent guesses, the wrong causes end up in our records, and any later analysis of why stock goes missing would be inaccurate. After the MVP, I want to build that analysis: tracking which causes come up most, so the seller can fix the source of the problem.

### Root cause signatures

I write these before M2. Variance = counted - on_hand.

- **unrecorded_sale:** TODO
- **double_listed:** TODO
- **wrong_condition:** TODO
- **insufficient_evidence** (what the 3 controls contain): TODO
