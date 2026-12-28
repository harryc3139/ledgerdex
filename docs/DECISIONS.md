# Design decisions

Owned by the human. Claude Code implements around these and does not change them.

- **Chosen** = picked explicitly by me.
- **Default** = the recommended option, in force unless I change it.
- **Why** = my own words. `TODO` means not written yet.

## D1. Data sources: B (Chosen)

Ledger and counts, plus `channel_order`, a read-only imported marketplace order feed.
Listings are derived from LIST/DELIST events, not stored in their own table.

**Why:** TODO

| Sub-decision | Value | Status |
|---|---|---|
| Condition scale | NM / LP / MP / HP / DMG | Default |
| Quantity sign | `qty > 0` with sign implied by type; only ADJUST is signed | Default |
| Ledger event time | Two fields: `occurred_at` (when it happened) and `recorded_at` (when it was entered). On-hand as of a count uses `occurred_at` | Chosen |

## D2. ProposedAction schema: B (Chosen)

Discriminated union: `RecordMissingSale`, `ResolveOversell`, `Reclassify`, `NoAction`.
All share `root_cause`, `evidence[]`, `confidence` and `rationale`.

**Why:** TODO

| Sub-decision | Value | Status |
|---|---|---|
| Evidence item | `{source, id, note}`; every id is verified in code before queueing | Default |
| Confidence | `low` / `medium` / `high` | Default |
| `NoAction` / `insufficient_evidence` | Included (required by D4 option C) | Chosen via D4 |

## D3. Permission model: B (Chosen)

Capability map in code, plus a read-only SQLite connection for the agent's tools.
No hash-chained audit log.

**Why:** TODO

| Sub-decision | Value | Status |
|---|---|---|
| Approver can edit a proposal | No: approve, or reject with a reason | Default |
| Approving twice | Second call returns 409 and applies nothing | Default |

## D4. Scenarios: B + C (Chosen)

18 scenarios: 5 per root cause across easy and hard tiers, plus 3 controls labelled
`insufficient_evidence`.

**Why:** TODO

### Root cause signatures

I write these before M2. Variance = counted - on_hand.

- **unrecorded_sale:** TODO
- **double_listed:** TODO
- **wrong_condition:** TODO
- **insufficient_evidence** (what the 3 controls contain): TODO
