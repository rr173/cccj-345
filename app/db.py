"""SQLite schema, connection helpers and transaction helpers.

The service deliberately uses small, explicit SQLite transactions instead of an
ORM.  Every mutating operation starts with ``BEGIN IMMEDIATE``.  SQLite then
serialises it against every other writer, which is what makes a defect
registration and a pick race-safe with respect to each other.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rolls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    length_mm       INTEGER NOT NULL CHECK (length_mm > 0),
    status          TEXT NOT NULL CHECK (status IN ('in_stock', 'consumed')),
    is_origin       INTEGER NOT NULL DEFAULT 0 CHECK (is_origin IN (0, 1)),
    created_at      TEXT NOT NULL,
    consumed_at     TEXT,
    consumed_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_rolls_status ON rolls(status);

-- An origin roll is the permanent material identity.  Its id is also the id
-- of the stock roll created by the inbound operation.  The rolls row remains
-- after the physical roll is consumed so that the origin identity can never
-- be reused.
CREATE TABLE IF NOT EXISTS origins (
    id         INTEGER PRIMARY KEY REFERENCES rolls(id),
    length_mm  INTEGER NOT NULL CHECK (length_mm > 0),
    created_at TEXT NOT NULL
);

-- A piece maps a contiguous range of an origin roll onto a contiguous range
-- of a current stock roll.  Pieces of a stock roll are ordered by seq and
-- their position_mm values are the offsets in that stock roll.
CREATE TABLE IF NOT EXISTS pieces (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id        INTEGER NOT NULL REFERENCES rolls(id),
    seq            INTEGER NOT NULL CHECK (seq >= 0),
    position_mm    INTEGER NOT NULL CHECK (position_mm >= 0),
    origin_roll_id INTEGER NOT NULL REFERENCES origins(id),
    origin_start_mm INTEGER NOT NULL CHECK (origin_start_mm >= 0),
    length_mm      INTEGER NOT NULL CHECK (length_mm > 0),
    UNIQUE (roll_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_pieces_roll
    ON pieces(roll_id, seq);
CREATE INDEX IF NOT EXISTS idx_pieces_origin
    ON pieces(origin_roll_id, origin_start_mm);

CREATE TABLE IF NOT EXISTS defects (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    origin_roll_id INTEGER NOT NULL REFERENCES origins(id),
    start_mm       INTEGER NOT NULL,
    end_mm         INTEGER NOT NULL,
    inspector      TEXT NOT NULL,
    active         INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at     TEXT NOT NULL,
    revoked_at     TEXT,
    revoked_by     TEXT,
    event_id       INTEGER NOT NULL REFERENCES events(id),
    CHECK (start_mm >= 0 AND end_mm > start_mm)
);
CREATE INDEX IF NOT EXISTS idx_defects_origin
    ON defects(origin_roll_id, active, start_mm, end_mm);

-- A pick is an immutable hand-over record.  The picked part is not a stock
-- roll; the pieces that belonged to it are recorded in pick_fragments with
-- their original-roll provenance.
CREATE TABLE IF NOT EXISTS picks (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    source_roll_id INTEGER NOT NULL REFERENCES rolls(id),
    start_mm       INTEGER NOT NULL CHECK (start_mm >= 0),
    length_mm      INTEGER NOT NULL CHECK (length_mm > 0),
    customer_id    TEXT,
    created_at     TEXT NOT NULL,
    event_id       INTEGER NOT NULL REFERENCES events(id)
);

CREATE TABLE IF NOT EXISTS pick_fragments (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    pick_id        INTEGER NOT NULL REFERENCES picks(id),
    seq            INTEGER NOT NULL CHECK (seq >= 0),
    origin_roll_id INTEGER NOT NULL REFERENCES origins(id),
    origin_start_mm INTEGER NOT NULL CHECK (origin_start_mm >= 0),
    length_mm      INTEGER NOT NULL CHECK (length_mm > 0),
    UNIQUE (pick_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_pick_fragments_pick
    ON pick_fragments(pick_id, seq);

CREATE TABLE IF NOT EXISTS pick_remainders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pick_id    INTEGER NOT NULL REFERENCES picks(id),
    roll_id    INTEGER NOT NULL REFERENCES rolls(id),
    part       TEXT NOT NULL CHECK (part IN ('prefix', 'suffix')),
    UNIQUE (pick_id, part)
);
CREATE INDEX IF NOT EXISTS idx_pick_remainders_pick
    ON pick_remainders(pick_id);

-- ------------------------------------------------------------------
-- Customer recalls
-- ------------------------------------------------------------------

-- One recall per defect.  The interval and origin are snapshotted so that
-- later report edits are impossible and the first-notified scope is stable.
CREATE TABLE IF NOT EXISTS recalls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    defect_id       INTEGER NOT NULL UNIQUE REFERENCES defects(id),
    origin_roll_id  INTEGER NOT NULL REFERENCES origins(id),
    defect_start_mm INTEGER NOT NULL,
    defect_end_mm   INTEGER NOT NULL,
    created_by      TEXT,
    created_at      TEXT NOT NULL,
    event_id        INTEGER NOT NULL REFERENCES events(id),
    CHECK (defect_start_mm >= 0 AND defect_end_mm > defect_start_mm)
);

-- A customer disposition is an immutable fact: either material physically
-- came back (and becomes quarantine) or the customer confirmed destruction.
CREATE TABLE IF NOT EXISTS dispositions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    recall_id   INTEGER NOT NULL REFERENCES recalls(id),
    pick_id     INTEGER NOT NULL REFERENCES picks(id),
    customer_id TEXT NOT NULL,
    kind        TEXT NOT NULL CHECK (kind IN ('returned', 'destroyed')),
    start_mm    INTEGER NOT NULL,
    end_mm      INTEGER NOT NULL,
    created_at  TEXT NOT NULL,
    event_id    INTEGER NOT NULL REFERENCES events(id),
    CHECK (start_mm >= 0 AND end_mm > start_mm)
);
CREATE INDEX IF NOT EXISTS idx_dispositions_pick
    ON dispositions(pick_id, start_mm, end_mm);

-- The segments a recall actually pursues.  They come from the first
-- notification; partial handling splits them while every child keeps the
-- original notified range in notified_start_mm/notified_end_mm.
CREATE TABLE IF NOT EXISTS recall_segments (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    recall_id         INTEGER NOT NULL REFERENCES recalls(id),
    customer_id       TEXT NOT NULL,
    pick_id           INTEGER NOT NULL REFERENCES picks(id),
    start_mm          INTEGER NOT NULL CHECK (start_mm >= 0),
    end_mm            INTEGER NOT NULL CHECK (end_mm > start_mm),
    notified_start_mm INTEGER NOT NULL,
    notified_end_mm   INTEGER NOT NULL,
    status            TEXT NOT NULL
        CHECK (status IN ('pending', 'returned', 'destroyed', 'stopped')),
    disposition_id    INTEGER REFERENCES dispositions(id),
    created_at        TEXT NOT NULL,
    updated_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_recall_segments_recall
    ON recall_segments(recall_id, customer_id, pick_id, start_mm);
CREATE INDEX IF NOT EXISTS idx_recall_segments_pick
    ON recall_segments(pick_id, status, start_mm, end_mm);

-- Returned material.  An item has its own zero-based coordinate system; its
-- pieces remember the origin roll and origin interval, never the customer.
-- A release closes the source item and materialises the untouched prefix
-- and suffix as fresh items, so every live item is one coordinate system.
CREATE TABLE IF NOT EXISTS quarantine_items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    disposition_id INTEGER REFERENCES dispositions(id),
    parent_item_id INTEGER REFERENCES quarantine_items(id),
    pick_id        INTEGER NOT NULL REFERENCES picks(id),
    customer_id    TEXT NOT NULL,
    length_mm      INTEGER NOT NULL CHECK (length_mm > 0),
    status         TEXT NOT NULL CHECK (status IN ('in_quarantine', 'closed')),
    created_at     TEXT NOT NULL,
    event_id       INTEGER NOT NULL REFERENCES events(id)
);
CREATE INDEX IF NOT EXISTS idx_quarantine_items_status
    ON quarantine_items(status);

CREATE TABLE IF NOT EXISTS quarantine_pieces (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id         INTEGER NOT NULL REFERENCES quarantine_items(id),
    seq             INTEGER NOT NULL CHECK (seq >= 0),
    position_mm     INTEGER NOT NULL CHECK (position_mm >= 0),
    origin_roll_id  INTEGER NOT NULL REFERENCES origins(id),
    origin_start_mm INTEGER NOT NULL CHECK (origin_start_mm >= 0),
    length_mm       INTEGER NOT NULL CHECK (length_mm > 0),
    UNIQUE (item_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_quarantine_pieces_item
    ON quarantine_pieces(item_id, seq);

-- A released segment becomes a normal stock roll.  The record, its source
-- item and the new roll are written in one transaction.
CREATE TABLE IF NOT EXISTS releases (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    quarantine_item_id INTEGER NOT NULL REFERENCES quarantine_items(id),
    start_mm           INTEGER NOT NULL CHECK (start_mm >= 0),
    end_mm             INTEGER NOT NULL,
    roll_id            INTEGER NOT NULL REFERENCES rolls(id),
    created_at         TEXT NOT NULL,
    event_id           INTEGER NOT NULL REFERENCES events(id),
    CHECK (end_mm > start_mm)
);

CREATE TABLE IF NOT EXISTS release_remainders (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    release_id         INTEGER NOT NULL REFERENCES releases(id),
    quarantine_item_id INTEGER NOT NULL REFERENCES quarantine_items(id),
    part               TEXT NOT NULL CHECK (part IN ('prefix', 'suffix')),
    UNIQUE (release_id, part)
);

-- ------------------------------------------------------------------
-- Production work orders
-- ------------------------------------------------------------------

-- A work order is identified by the caller's work-order number.  While it is
-- 'reserved', its items hold physical material (origin intervals) out of
-- ordinary picking.  A work order whose reservations hit an active defect is
-- reported as 'blocked'; that is derived from the defect table, not stored,
-- so revoking the defect restores it to 'reserved' when nothing else hits.
CREATE TABLE IF NOT EXISTS work_orders (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_no  TEXT NOT NULL UNIQUE,
    status         TEXT NOT NULL CHECK (status IN ('reserved', 'picked', 'cancelled')),
    created_at     TEXT NOT NULL,
    updated_at     TEXT,
    picked_at      TEXT,
    cancelled_at   TEXT,
    event_id       INTEGER NOT NULL REFERENCES events(id)
);
CREATE INDEX IF NOT EXISTS idx_work_orders_status ON work_orders(status);

CREATE TABLE IF NOT EXISTS work_order_items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id  INTEGER NOT NULL REFERENCES work_orders(id),
    item_no        INTEGER NOT NULL CHECK (item_no >= 1),
    length_mm      INTEGER NOT NULL CHECK (length_mm > 0),
    UNIQUE (work_order_id, item_no)
);

-- One item's reservation is a contiguous span of one stock roll at reserve
-- time.  It is stored as the ordered origin fragments that span makes up,
-- because origin provenance is permanent while stock roll numbers and
-- in-roll positions change under cuts, joins and ordinary picking.  Every
-- fragment is physically the same material for the whole reservation, so
-- a work order can always be located again.
CREATE TABLE IF NOT EXISTS work_order_reservations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id   INTEGER NOT NULL REFERENCES work_orders(id),
    item_no         INTEGER NOT NULL CHECK (item_no >= 1),
    seq             INTEGER NOT NULL CHECK (seq >= 0),
    origin_roll_id  INTEGER NOT NULL REFERENCES origins(id),
    origin_start_mm INTEGER NOT NULL CHECK (origin_start_mm >= 0),
    length_mm       INTEGER NOT NULL CHECK (length_mm > 0),
    UNIQUE (work_order_id, item_no, seq)
);
CREATE INDEX IF NOT EXISTS idx_work_order_reservations_origin
    ON work_order_reservations(origin_roll_id, origin_start_mm);
CREATE INDEX IF NOT EXISTS idx_work_order_reservations_order
    ON work_order_reservations(work_order_id, item_no, seq);

-- The hand-over of one work-order item.  It points at an ordinary internal
-- pick record (customer_id IS NULL), so the item keeps the same immutable
-- provenance and remainder bookkeeping as every other pick.
CREATE TABLE IF NOT EXISTS work_order_handovers (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id  INTEGER NOT NULL REFERENCES work_orders(id),
    item_no        INTEGER NOT NULL CHECK (item_no >= 1),
    pick_id        INTEGER NOT NULL UNIQUE REFERENCES picks(id),
    created_at     TEXT NOT NULL,
    event_id       INTEGER NOT NULL REFERENCES events(id),
    UNIQUE (work_order_id, item_no)
);

-- ------------------------------------------------------------------
-- Stocktakes (inventory count / write-off)
-- ------------------------------------------------------------------

-- A stocktake is opened with the caller's own number.  Opening snapshots the
-- chosen in-stock rolls as the counting baseline; the warehouse keeps running,
-- so the snapshot is material identity (origin intervals), not a lock.  The
-- same number can be opened only once and a posted stocktake never reopens.
CREATE TABLE IF NOT EXISTS stocktakes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    stocktake_no    TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL CHECK (status IN ('open', 'posted')),
    opened_event_id INTEGER NOT NULL REFERENCES events(id),
    posted_event_id INTEGER REFERENCES events(id),
    request_fingerprint TEXT,
    created_at      TEXT NOT NULL,
    posted_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_stocktakes_status ON stocktakes(status);

-- The rolls that were in stock when the stocktake opened, in input order,
-- with a frozen copy of their pieces and provenance.  Roll numbers may be
-- consumed later; the baseline stays addressable in its own coordinates.
CREATE TABLE IF NOT EXISTS stocktake_baseline_rolls (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    stocktake_id  INTEGER NOT NULL REFERENCES stocktakes(id),
    roll_id       INTEGER NOT NULL REFERENCES rolls(id),
    seq           INTEGER NOT NULL CHECK (seq >= 0),
    length_mm     INTEGER NOT NULL CHECK (length_mm > 0),
    UNIQUE (stocktake_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_stocktake_baseline_rolls
    ON stocktake_baseline_rolls(stocktake_id, roll_id);

CREATE TABLE IF NOT EXISTS stocktake_baseline_pieces (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    baseline_roll_id INTEGER NOT NULL REFERENCES stocktake_baseline_rolls(id),
    seq              INTEGER NOT NULL CHECK (seq >= 0),
    position_mm      INTEGER NOT NULL CHECK (position_mm >= 0),
    origin_roll_id   INTEGER NOT NULL REFERENCES origins(id),
    origin_start_mm  INTEGER NOT NULL CHECK (origin_start_mm >= 0),
    length_mm        INTEGER NOT NULL CHECK (length_mm > 0)
);
CREATE INDEX IF NOT EXISTS idx_stocktake_baseline_pieces_origin
    ON stocktake_baseline_pieces(origin_roll_id, origin_start_mm);

-- The physical ranges the keeper actually saw, expressed in baseline
-- coordinates.  Stored once, at posting time; overlap and order of the
-- submission are normalised away by the fingerprint.
CREATE TABLE IF NOT EXISTS stocktake_reports (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    stocktake_id     INTEGER NOT NULL REFERENCES stocktakes(id),
    baseline_roll_id INTEGER NOT NULL REFERENCES stocktake_baseline_rolls(id),
    seq              INTEGER NOT NULL CHECK (seq >= 0),
    start_mm         INTEGER NOT NULL CHECK (start_mm >= 0),
    end_mm           INTEGER NOT NULL CHECK (end_mm > start_mm),
    UNIQUE (stocktake_id, seq)
);

-- The variance voucher: one immutable line per merged origin interval that
-- was confirmed physically missing.  This is what the stock deduction audits.
CREATE TABLE IF NOT EXISTS stocktake_variances (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    stocktake_id    INTEGER NOT NULL REFERENCES stocktakes(id),
    seq             INTEGER NOT NULL CHECK (seq >= 0),
    origin_roll_id  INTEGER NOT NULL REFERENCES origins(id),
    origin_start_mm INTEGER NOT NULL CHECK (origin_start_mm >= 0),
    length_mm       INTEGER NOT NULL CHECK (length_mm > 0),
    UNIQUE (stocktake_id, seq)
);

-- The other two parts of the baseline partition, frozen at posting time so
-- the queryable settlement never drifts with later warehouse activity.
-- 'seen' is the reported material that was still in stock at posting;
-- 'excluded' is baseline material that had left this count's scope.
CREATE TABLE IF NOT EXISTS stocktake_settlement_amounts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    stocktake_id    INTEGER NOT NULL REFERENCES stocktakes(id),
    kind            TEXT NOT NULL CHECK (kind IN ('seen', 'excluded')),
    seq             INTEGER NOT NULL CHECK (seq >= 0),
    origin_roll_id  INTEGER NOT NULL REFERENCES origins(id),
    origin_start_mm INTEGER NOT NULL CHECK (origin_start_mm >= 0),
    length_mm       INTEGER NOT NULL CHECK (length_mm > 0)
);
CREATE INDEX IF NOT EXISTS idx_stocktake_settlement_amounts
    ON stocktake_settlement_amounts(stocktake_id, kind, seq);

-- Every stock roll the posting touched: consumed source rolls and the fresh
-- remainder rolls.  Pieces are snapshotted because consumed rolls lose their
-- live piece rows, so the settlement must remain self-contained.
CREATE TABLE IF NOT EXISTS stocktake_affected_rolls (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    stocktake_id   INTEGER NOT NULL REFERENCES stocktakes(id),
    roll_id        INTEGER NOT NULL REFERENCES rolls(id),
    kind           TEXT NOT NULL CHECK (kind IN ('consumed', 'remainder')),
    seq            INTEGER NOT NULL CHECK (seq >= 0),
    length_mm      INTEGER NOT NULL CHECK (length_mm > 0),
    UNIQUE (stocktake_id, seq)
);

CREATE TABLE IF NOT EXISTS stocktake_affected_roll_pieces (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    affected_roll_id INTEGER NOT NULL REFERENCES stocktake_affected_rolls(id),
    seq              INTEGER NOT NULL CHECK (seq >= 0),
    position_mm      INTEGER NOT NULL CHECK (position_mm >= 0),
    origin_roll_id   INTEGER NOT NULL REFERENCES origins(id),
    origin_start_mm  INTEGER NOT NULL CHECK (origin_start_mm >= 0),
    length_mm        INTEGER NOT NULL CHECK (length_mm > 0)
);

-- Work-order items whose reservation the write-off touched.  Such an item is
-- marked short and its still-existing paper is released back to ordinary
-- stock (its reservation rows are deleted); other items keep theirs.
CREATE TABLE IF NOT EXISTS stocktake_work_order_changes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    stocktake_id    INTEGER NOT NULL REFERENCES stocktakes(id),
    work_order_id   INTEGER NOT NULL REFERENCES work_orders(id),
    work_order_no   TEXT NOT NULL,
    item_no         INTEGER NOT NULL CHECK (item_no >= 1),
    length_mm       INTEGER NOT NULL CHECK (length_mm > 0),
    seq             INTEGER NOT NULL CHECK (seq >= 0),
    UNIQUE (stocktake_id, seq)
);

CREATE TABLE IF NOT EXISTS stocktake_wo_change_fragments (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    change_id        INTEGER NOT NULL REFERENCES stocktake_work_order_changes(id),
    kind             TEXT NOT NULL CHECK (kind IN ('lost', 'released')),
    seq              INTEGER NOT NULL CHECK (seq >= 0),
    origin_roll_id   INTEGER NOT NULL REFERENCES origins(id),
    origin_start_mm  INTEGER NOT NULL CHECK (origin_start_mm >= 0),
    length_mm        INTEGER NOT NULL CHECK (length_mm > 0)
);
CREATE INDEX IF NOT EXISTS idx_stocktake_wo_change_fragments
    ON stocktake_wo_change_fragments(change_id, kind, seq);

-- The live per-item shortage mark.  A row here makes the whole work order
-- unpickable until the item is re-papered through re-reserve (which deletes
-- the row) or the order is cancelled.
CREATE TABLE IF NOT EXISTS work_order_short_items (
    work_order_id  INTEGER NOT NULL REFERENCES work_orders(id),
    item_no        INTEGER NOT NULL CHECK (item_no >= 1),
    stocktake_id   INTEGER NOT NULL REFERENCES stocktakes(id),
    marked_at      TEXT NOT NULL,
    PRIMARY KEY (work_order_id, item_no)
);

-- Audit rows and handed-over material are append-only.  Defect intervals and
-- their origin attribution are also immutable; only revocation is allowed.
CREATE TRIGGER IF NOT EXISTS trg_events_no_update
BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_events_no_delete
BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_picks_no_update
BEFORE UPDATE ON picks
BEGIN SELECT RAISE(ABORT, 'pick records are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_picks_no_delete
BEFORE DELETE ON picks
BEGIN SELECT RAISE(ABORT, 'pick records are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_pick_fragments_no_update
BEFORE UPDATE ON pick_fragments
BEGIN SELECT RAISE(ABORT, 'pick fragments are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_pick_fragments_no_delete
BEFORE DELETE ON pick_fragments
BEGIN SELECT RAISE(ABORT, 'pick fragments are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_pick_remainders_no_update
BEFORE UPDATE ON pick_remainders
BEGIN SELECT RAISE(ABORT, 'pick remainders are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_pick_remainders_no_delete
BEFORE DELETE ON pick_remainders
BEGIN SELECT RAISE(ABORT, 'pick remainders are immutable'); END;

-- Origin identities are permanent, and piece provenance can never be edited.
CREATE TRIGGER IF NOT EXISTS trg_origins_no_update
BEFORE UPDATE ON origins
BEGIN SELECT RAISE(ABORT, 'origin identities are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_origins_no_delete
BEFORE DELETE ON origins
BEGIN SELECT RAISE(ABORT, 'origin identities are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_pieces_no_update
BEFORE UPDATE OF origin_roll_id, origin_start_mm, length_mm ON pieces
BEGIN SELECT RAISE(ABORT, 'piece provenance is immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_defects_core_immutable
BEFORE UPDATE OF origin_roll_id, start_mm, end_mm, inspector, created_at, event_id
ON defects
BEGIN SELECT RAISE(ABORT, 'defect provenance and interval are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_defects_no_delete
BEFORE DELETE ON defects
BEGIN SELECT RAISE(ABORT, 'defects can only be revoked, not deleted'); END;

CREATE TRIGGER IF NOT EXISTS trg_defects_no_reactivate
BEFORE UPDATE OF active ON defects
WHEN OLD.active = 0 AND NEW.active = 1
BEGIN SELECT RAISE(ABORT, 'a revoked defect cannot be reactivated'); END;

-- Recall notices, customer dispositions and released material are audit
-- facts.  A recall's notified scope and a disposition may never be edited or
-- removed; only the mutable segment status table records progress.
CREATE TRIGGER IF NOT EXISTS trg_recalls_no_update
BEFORE UPDATE ON recalls
BEGIN SELECT RAISE(ABORT, 'recall records are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_recalls_no_delete
BEFORE DELETE ON recalls
BEGIN SELECT RAISE(ABORT, 'recall records are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_dispositions_no_update
BEFORE UPDATE ON dispositions
BEGIN SELECT RAISE(ABORT, 'dispositions are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_dispositions_no_delete
BEFORE DELETE ON dispositions
BEGIN SELECT RAISE(ABORT, 'dispositions are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_quarantine_pieces_no_update
BEFORE UPDATE ON quarantine_pieces
BEGIN SELECT RAISE(ABORT, 'quarantine provenance is immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_quarantine_pieces_no_delete
BEFORE DELETE ON quarantine_pieces
BEGIN SELECT RAISE(ABORT, 'quarantine pieces are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_quarantine_items_no_delete
BEFORE DELETE ON quarantine_items
BEGIN SELECT RAISE(ABORT, 'quarantine items are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_quarantine_items_no_reopen
BEFORE UPDATE OF status ON quarantine_items
WHEN OLD.status = 'closed' AND NEW.status = 'in_quarantine'
BEGIN SELECT RAISE(ABORT, 'a closed quarantine item cannot be reopened'); END;

CREATE TRIGGER IF NOT EXISTS trg_releases_no_update
BEFORE UPDATE ON releases
BEGIN SELECT RAISE(ABORT, 'release records are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_releases_no_delete
BEFORE DELETE ON releases
BEGIN SELECT RAISE(ABORT, 'release records are immutable'); END;

-- Work-order reservations can only be replaced through the re-reserve path;
-- a work order's identity (number, item lengths, item numbers) never changes,
-- and a hand-over record is an immutable audit fact.
CREATE TRIGGER IF NOT EXISTS trg_work_orders_no_delete
BEFORE DELETE ON work_orders
BEGIN SELECT RAISE(ABORT, 'work orders are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_work_orders_core_immutable
BEFORE UPDATE OF work_order_no, created_at, event_id ON work_orders
BEGIN SELECT RAISE(ABORT, 'work-order identity is immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_work_orders_no_reopen
BEFORE UPDATE OF status ON work_orders
WHEN OLD.status IN ('picked', 'cancelled') AND NEW.status = 'reserved'
BEGIN SELECT RAISE(ABORT, 'a finished work order cannot be reopened'); END;

CREATE TRIGGER IF NOT EXISTS trg_work_order_items_no_delete
BEFORE DELETE ON work_order_items
BEGIN SELECT RAISE(ABORT, 'work-order item list is immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_work_order_items_no_update
BEFORE UPDATE ON work_order_items
BEGIN SELECT RAISE(ABORT, 'work-order item list is immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_work_order_handovers_no_update
BEFORE UPDATE ON work_order_handovers
BEGIN SELECT RAISE(ABORT, 'work-order hand-overs are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_work_order_handovers_no_delete
BEFORE DELETE ON work_order_handovers
BEGIN SELECT RAISE(ABORT, 'work-order hand-overs are immutable'); END;

-- A stocktake number is used once and a posting is permanent: only the single
-- open -> posted transition is allowed, the audit tables are append-only.
CREATE TRIGGER IF NOT EXISTS trg_stocktakes_no_delete
BEFORE DELETE ON stocktakes
BEGIN SELECT RAISE(ABORT, 'stocktakes are immutable audit records'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktakes_no_reopen
BEFORE UPDATE OF status ON stocktakes
WHEN OLD.status = 'posted' AND NEW.status = 'open'
BEGIN SELECT RAISE(ABORT, 'a posted stocktake cannot be reopened'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktakes_core_immutable
BEFORE UPDATE OF stocktake_no, opened_event_id, created_at ON stocktakes
BEGIN SELECT RAISE(ABORT, 'stocktake identity is immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_baseline_no_update
BEFORE UPDATE ON stocktake_baseline_rolls
BEGIN SELECT RAISE(ABORT, 'stocktake baselines are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_baseline_no_delete
BEFORE DELETE ON stocktake_baseline_rolls
BEGIN SELECT RAISE(ABORT, 'stocktake baselines are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_baseline_pieces_no_update
BEFORE UPDATE ON stocktake_baseline_pieces
BEGIN SELECT RAISE(ABORT, 'stocktake baseline pieces are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_baseline_pieces_no_delete
BEFORE DELETE ON stocktake_baseline_pieces
BEGIN SELECT RAISE(ABORT, 'stocktake baseline pieces are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_reports_no_update
BEFORE UPDATE ON stocktake_reports
BEGIN SELECT RAISE(ABORT, 'stocktake reports are immutable once posted'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_reports_no_delete
BEFORE DELETE ON stocktake_reports
BEGIN SELECT RAISE(ABORT, 'stocktake reports are immutable once posted'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_variances_no_update
BEFORE UPDATE ON stocktake_variances
BEGIN SELECT RAISE(ABORT, 'stocktake variance vouchers are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_variances_no_delete
BEFORE DELETE ON stocktake_variances
BEGIN SELECT RAISE(ABORT, 'stocktake variance vouchers are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_settlement_amounts_no_update
BEFORE UPDATE ON stocktake_settlement_amounts
BEGIN SELECT RAISE(ABORT, 'stocktake settlement amounts are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_settlement_amounts_no_delete
BEFORE DELETE ON stocktake_settlement_amounts
BEGIN SELECT RAISE(ABORT, 'stocktake settlement amounts are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_affected_rolls_no_update
BEFORE UPDATE ON stocktake_affected_rolls
BEGIN SELECT RAISE(ABORT, 'stocktake affected-roll records are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_affected_rolls_no_delete
BEFORE DELETE ON stocktake_affected_rolls
BEGIN SELECT RAISE(ABORT, 'stocktake affected-roll records are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_affected_roll_pieces_no_update
BEFORE UPDATE ON stocktake_affected_roll_pieces
BEGIN SELECT RAISE(ABORT, 'stocktake affected-roll pieces are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_affected_roll_pieces_no_delete
BEFORE DELETE ON stocktake_affected_roll_pieces
BEGIN SELECT RAISE(ABORT, 'stocktake affected-roll pieces are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_work_order_changes_no_update
BEFORE UPDATE ON stocktake_work_order_changes
BEGIN SELECT RAISE(ABORT, 'stocktake work-order changes are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_work_order_changes_no_delete
BEFORE DELETE ON stocktake_work_order_changes
BEGIN SELECT RAISE(ABORT, 'stocktake work-order changes are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_wo_change_fragments_no_update
BEFORE UPDATE ON stocktake_wo_change_fragments
BEGIN SELECT RAISE(ABORT, 'stocktake work-order change fragments are immutable'); END;

CREATE TRIGGER IF NOT EXISTS trg_stocktake_wo_change_fragments_no_delete
BEFORE DELETE ON stocktake_wo_change_fragments
BEGIN SELECT RAISE(ABORT, 'stocktake work-order change fragments are immutable'); END;
"""


def utcnow() -> str:
    """Return a sortable UTC timestamp with microsecond precision."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a connection suitable for short request-scoped transactions."""
    conn = sqlite3.connect(
        str(db_path),
        timeout=30.0,
        isolation_level=None,  # explicit BEGIN/COMMIT below
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(db_path: str | Path) -> None:
    """Create the schema and switch the database to WAL mode."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        _migrate_pre_recall_picks(conn)
        conn.executescript(SCHEMA)
    finally:
        conn.close()


def _migrate_pre_recall_picks(conn: sqlite3.Connection) -> None:
    """Add ``picks.customer_id`` to a database created before recalls.

    Historical picks were never bound to a customer, so they stay NULL and
    remain ordinary picks that customer recalls never touch.
    """
    has_picks = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'picks'"
    ).fetchone()
    if has_picks is None:
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(picks)")}
    if "customer_id" not in columns:
        conn.execute("ALTER TABLE picks ADD COLUMN customer_id TEXT")


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Serialise a mutating operation against every other writer.

    ``BEGIN IMMEDIATE`` takes SQLite's RESERVED lock before any read.  A pick
    and a defect registration therefore cannot both believe they saw the same
    initial state: the one that starts second sees the first one's committed
    result (or waits for it).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def record_event(conn: sqlite3.Connection, kind: str) -> int:
    """Append an operation event and return its serialisation ordinal.

    Writers are serialised by BEGIN IMMEDIATE, so event ids give a total order
    of successful write operations.  This is used by the race tests and is
    also useful for audit.
    """
    cur = conn.execute(
        "INSERT INTO events(kind, created_at) VALUES (?, ?)",
        (kind, utcnow()),
    )
    return int(cur.lastrowid)
