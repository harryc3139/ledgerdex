-- STRICT tables reject wrong column types. Timestamps share one fixed format
-- (YYYY-MM-DDTHH:MM:SSZ) so that comparing them as text orders them by time.

CREATE TABLE card (
    id       TEXT PRIMARY KEY,
    name     TEXT NOT NULL,
    set_code TEXT NOT NULL,
    number   TEXT NOT NULL,
    rarity   TEXT NOT NULL,
    UNIQUE (set_code, number)
) STRICT;

CREATE TABLE sku (
    id        INTEGER PRIMARY KEY,
    card_id   TEXT NOT NULL REFERENCES card (id),
    condition TEXT NOT NULL CHECK (condition IN ('NM', 'LP', 'MP', 'HP', 'DMG')),
    UNIQUE (card_id, condition)
) STRICT;

-- On-hand quantity is derived from this table. It is never stored.
CREATE TABLE ledger_event (
    id          INTEGER PRIMARY KEY,
    sku_id      INTEGER NOT NULL REFERENCES sku (id),
    type        TEXT NOT NULL CHECK (type IN ('RECEIVE', 'SELL', 'LIST', 'DELIST', 'ADJUST')),
    qty         INTEGER NOT NULL,
    channel     TEXT,
    ref         TEXT,
    reason      TEXT,
    actor       TEXT NOT NULL CHECK (actor IN ('seed', 'approver')),  -- never 'agent'
    occurred_at TEXT NOT NULL CHECK (occurred_at GLOB '????-??-??T??:??:??Z'),
    recorded_at TEXT NOT NULL CHECK (recorded_at GLOB '????-??-??T??:??:??Z'),
    CHECK (recorded_at >= occurred_at),
    CHECK (type = 'ADJUST' OR qty > 0),
    CHECK (type <> 'ADJUST' OR (qty <> 0 AND reason IS NOT NULL AND trim(reason) <> '')),
    CHECK (type NOT IN ('LIST', 'DELIST') OR channel IS NOT NULL)
) STRICT;

CREATE INDEX ledger_event_by_sku ON ledger_event (sku_id, occurred_at);

CREATE TABLE physical_count (
    id          INTEGER PRIMARY KEY,
    sku_id      INTEGER NOT NULL REFERENCES sku (id),
    counted_qty INTEGER NOT NULL CHECK (counted_qty >= 0),
    counted_at  TEXT NOT NULL CHECK (counted_at GLOB '????-??-??T??:??:??Z'),
    counted_by  TEXT NOT NULL
) STRICT;

-- Imported marketplace order feed. The seller's own books are ledger_event.
CREATE TABLE channel_order (
    id         INTEGER PRIMARY KEY,
    channel    TEXT NOT NULL,
    order_ref  TEXT NOT NULL UNIQUE,
    sku_id     INTEGER NOT NULL REFERENCES sku (id),
    qty        INTEGER NOT NULL CHECK (qty > 0),
    ordered_at TEXT NOT NULL CHECK (ordered_at GLOB '????-??-??T??:??:??Z')
) STRICT;

CREATE TABLE proposed_action (
    id              INTEGER PRIMARY KEY,
    card_id         TEXT NOT NULL REFERENCES card (id),  -- a NoAction names no SKU
    payload_json    TEXT NOT NULL CHECK (json_valid(payload_json)),
    root_cause      TEXT GENERATED ALWAYS AS (json_extract(payload_json, '$.root_cause')) STORED,
    status          TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'APPLIED')),
    created_by      TEXT NOT NULL CHECK (created_by = 'agent'),
    created_at      TEXT NOT NULL CHECK (created_at GLOB '????-??-??T??:??:??Z'),
    decided_by      TEXT CHECK (decided_by = 'approver'),
    decided_at      TEXT CHECK (decided_at GLOB '????-??-??T??:??:??Z'),
    decision_reason TEXT,
    CHECK ((status = 'PENDING') = (decided_by IS NULL)),
    CHECK ((decided_by IS NULL) = (decided_at IS NULL)),
    CHECK (status <> 'REJECTED' OR (decision_reason IS NOT NULL AND trim(decision_reason) <> ''))
) STRICT;

CREATE TABLE audit_log (
    id          INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL CHECK (ts GLOB '????-??-??T??:??:??Z'),
    actor       TEXT NOT NULL CHECK (actor IN ('seed', 'agent', 'approver')),
    action      TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id   TEXT NOT NULL,
    before_json TEXT CHECK (json_valid(before_json)),
    after_json  TEXT CHECK (json_valid(after_json))
) STRICT;

-- Append-only enforcement. INSERT OR REPLACE deletes the old row without firing
-- DELETE triggers, so reusing an existing id is blocked separately.

CREATE TRIGGER ledger_event_no_update BEFORE UPDATE ON ledger_event
BEGIN SELECT RAISE(ABORT, 'ledger_event is append-only'); END;

CREATE TRIGGER ledger_event_no_delete BEFORE DELETE ON ledger_event
BEGIN SELECT RAISE(ABORT, 'ledger_event is append-only'); END;

CREATE TRIGGER ledger_event_no_replace BEFORE INSERT ON ledger_event
WHEN EXISTS (SELECT 1 FROM ledger_event WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'ledger_event is append-only'); END;

CREATE TRIGGER audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;

CREATE TRIGGER audit_log_no_delete BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;

CREATE TRIGGER audit_log_no_replace BEFORE INSERT ON audit_log
WHEN EXISTS (SELECT 1 FROM audit_log WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;

-- What the approver saw must be what gets applied: only the decision may change.

CREATE TRIGGER proposed_action_payload_fixed
BEFORE UPDATE OF id, card_id, payload_json, created_by, created_at ON proposed_action
BEGIN SELECT RAISE(ABORT, 'proposed_action content is immutable'); END;

CREATE TRIGGER proposed_action_no_delete BEFORE DELETE ON proposed_action
BEGIN SELECT RAISE(ABORT, 'proposed_action cannot be deleted'); END;

CREATE TRIGGER proposed_action_no_replace BEFORE INSERT ON proposed_action
WHEN EXISTS (SELECT 1 FROM proposed_action WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'proposed_action content is immutable'); END;

-- A decision is made once. PENDING goes to APPROVED or REJECTED, and APPROVED to APPLIED.

CREATE TRIGGER proposed_action_decided_once
BEFORE UPDATE OF status, decided_by, decided_at, decision_reason ON proposed_action
WHEN NOT (
    (OLD.status = 'PENDING' AND NEW.status IN ('APPROVED', 'REJECTED'))
    OR (OLD.status = 'APPROVED' AND NEW.status = 'APPLIED'
        AND NEW.decided_by IS OLD.decided_by
        AND NEW.decided_at IS OLD.decided_at
        AND NEW.decision_reason IS OLD.decision_reason)
)
BEGIN SELECT RAISE(ABORT, 'proposed_action is already decided'); END;

CREATE TRIGGER proposed_action_starts_pending BEFORE INSERT ON proposed_action
WHEN NEW.status <> 'PENDING'
BEGIN SELECT RAISE(ABORT, 'proposed_action must start as PENDING'); END;
