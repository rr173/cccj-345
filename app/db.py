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
        conn.executescript(SCHEMA)
    finally:
        conn.close()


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
