"""Repository operations for the paper roll warehouse.

Concepts
--------
origin roll (原卷)
    The material identity created by inbound registration.  It never changes
    and its number is never reused, even after the physical roll has been
    consumed.

stock roll (卷)
    A current, numbered, non-empty sequence of pieces.  A roll has an order:
    its pieces are listed by ``seq`` and laid out at increasing
    ``position_mm`` offsets.  Every piece remembers which origin roll it came
    from and which interval of that origin it is.  Cutting and joining only
    rearrange pieces; they never rewrite provenance.

defect
    A half-open interval ``[start, end)`` on an origin roll.  Defects travel
    with the material, but their origin attribution is immutable.  A defect
    is revoked by its own inspector only; overlapping defects are independent
    rows, so revoking one leaves the others active.

pick (领料)
    Take one contiguous, defect-free interval out of a single stock roll.
    The picked material leaves stock; leftover material becomes new numbered
    rolls that keep the original order and provenance.  A pick is never
    assembled from non-adjacent intervals.

Concurrency
-----------
Every mutating operation runs inside ``BEGIN IMMEDIATE``.  SQLite serialises
those transactions, so a pick and a defect registration see a consistent
order: either the defect is committed before the pick (and the pick must
avoid it), or the pick is committed first (and its hand-over record stands,
untouched by the later defect).
"""

from __future__ import annotations

import sqlite3
from typing import Iterable

from .db import record_event, utcnow, write_tx
from .model import (
    Amount,
    Conflict,
    DefectHit,
    DomainError,
    NotFound,
    Piece,
    RollView,
)


# --------------------------------------------------------------------------
# reading
# --------------------------------------------------------------------------


def _load_pieces(conn: sqlite3.Connection, roll_id: int) -> tuple[Piece, ...]:
    rows = conn.execute(
        """
        SELECT seq, position_mm, origin_roll_id, origin_start_mm, length_mm
          FROM pieces
         WHERE roll_id = ?
         ORDER BY seq
        """,
        (roll_id,),
    ).fetchall()
    return tuple(
        Piece(
            seq=int(r["seq"]),
            position_mm=int(r["position_mm"]),
            origin_roll_id=int(r["origin_roll_id"]),
            origin_start_mm=int(r["origin_start_mm"]),
            length_mm=int(r["length_mm"]),
        )
        for r in rows
    )


def _require_roll_row(conn: sqlite3.Connection, roll_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM rolls WHERE id = ?", (roll_id,)).fetchone()
    if row is None:
        raise NotFound(f"roll {roll_id} does not exist")
    return row


def _require_stock_roll(
    conn: sqlite3.Connection, roll_id: int
) -> tuple[sqlite3.Row, tuple[Piece, ...]]:
    row = _require_roll_row(conn, roll_id)
    if row["status"] != "in_stock":
        raise Conflict(
            f"roll {roll_id} is not in stock (status={row['status']}); "
            "a consumed number cannot be used again"
        )
    pieces = _load_pieces(conn, roll_id)
    if not pieces:
        raise Conflict(f"roll {roll_id} has no material")
    return row, pieces


def get_roll(conn: sqlite3.Connection, roll_id: int) -> RollView:
    row = _require_roll_row(conn, roll_id)
    return RollView(
        roll_id=int(row["id"]),
        length_mm=int(row["length_mm"]),
        status=str(row["status"]),
        is_origin=bool(row["is_origin"]),
        pieces=_load_pieces(conn, roll_id),
    )


def list_rolls(
    conn: sqlite3.Connection, include_consumed: bool = False
) -> list[RollView]:
    where = "" if include_consumed else "WHERE status = 'in_stock'"
    rows = conn.execute(f"SELECT id FROM rolls {where} ORDER BY id").fetchall()
    return [get_roll(conn, int(r["id"])) for r in rows]


def origin_exists(conn: sqlite3.Connection, origin_roll_id: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM origins WHERE id = ?", (origin_roll_id,)
        ).fetchone()
        is not None
    )


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# --------------------------------------------------------------------------
# inbound
# --------------------------------------------------------------------------


def register_roll(conn: sqlite3.Connection, length_mm: int) -> RollView:
    if not _is_int(length_mm) or length_mm <= 0:
        raise DomainError("length_mm must be a positive integer number of millimetres")
    with write_tx(conn):
        record_event(conn, "register_roll")
        now = utcnow()
        cur = conn.execute(
            """
            INSERT INTO rolls(length_mm, status, is_origin, created_at)
            VALUES (?, 'in_stock', 1, ?)
            """,
            (length_mm, now),
        )
        roll_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO origins(id, length_mm, created_at) VALUES (?, ?, ?)",
            (roll_id, length_mm, now),
        )
        conn.execute(
            """
            INSERT INTO pieces(roll_id, seq, position_mm, origin_roll_id,
                               origin_start_mm, length_mm)
            VALUES (?, 0, 0, ?, 0, ?)
            """,
            (roll_id, roll_id, length_mm),
        )
        return get_roll(conn, roll_id)


# --------------------------------------------------------------------------
# cut / join
# --------------------------------------------------------------------------


def _validate_cut_lengths(
    length_mm: int, cut_lengths_mm: Iterable[int]
) -> list[int]:
    if not isinstance(cut_lengths_mm, (list, tuple)):
        raise DomainError("lengths_mm must be a list of positive integers")
    cuts = list(cut_lengths_mm)
    if len(cuts) < 2:
        raise DomainError("cutting requires at least two segment lengths")
    if any(not _is_int(c) or c <= 0 for c in cuts):
        raise DomainError("every segment length must be a positive integer")
    if sum(cuts) != length_mm:
        raise DomainError(
            f"segment lengths sum to {sum(cuts)} mm, but the roll is {length_mm} mm"
        )
    return cuts


def _consume_roll(
    conn: sqlite3.Connection, roll_id: int, reason: str, now: str
) -> None:
    cur = conn.execute(
        """
        UPDATE rolls
           SET status = 'consumed', consumed_at = ?, consumed_reason = ?
         WHERE id = ? AND status = 'in_stock'
        """,
        (now, reason, roll_id),
    )
    if cur.rowcount != 1:
        raise Conflict(f"roll {roll_id} is no longer in stock")
    conn.execute("DELETE FROM pieces WHERE roll_id = ?", (roll_id,))


def _insert_pieces(
    conn: sqlite3.Connection, roll_id: int, pieces: Iterable[Piece]
) -> None:
    conn.executemany(
        """
        INSERT INTO pieces(roll_id, seq, position_mm, origin_roll_id,
                           origin_start_mm, length_mm)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                roll_id,
                p.seq,
                p.position_mm,
                p.origin_roll_id,
                p.origin_start_mm,
                p.length_mm,
            )
            for p in pieces
        ],
    )


def _allocate_roll_ids(conn: sqlite3.Connection, count: int) -> list[int]:
    """Allocate fresh roll numbers inside the current transaction.

    The rows start as empty, consumed placeholders so that every allocated id
    is unique and is never handed out twice.  The caller fills in the real
    length and pieces before commit.
    """
    ids: list[int] = []
    now = utcnow()
    for _ in range(count):
        cur = conn.execute(
            """
            INSERT INTO rolls(length_mm, status, is_origin, created_at)
            VALUES (1, 'consumed', 0, ?)
            """,
            (now,),
        )
        ids.append(int(cur.lastrowid))
    return ids


def _materialize_roll(
    conn: sqlite3.Connection,
    roll_id: int,
    pieces: list[Piece],
    length_mm: int,
    now: str,
) -> None:
    conn.execute(
        """
        UPDATE rolls
           SET length_mm = ?, status = 'in_stock', is_origin = 0, created_at = ?
         WHERE id = ?
        """,
        (length_mm, now, roll_id),
    )
    _insert_pieces(conn, roll_id, pieces)


def _slice_pieces(
    pieces: Iterable[Piece], start_mm: int, end_mm: int
) -> list[Piece]:
    """Return the pieces covering ``[start, end)`` re-based to zero."""
    out: list[Piece] = []
    position = 0
    for piece in pieces:
        lo = max(piece.position_mm, start_mm)
        hi = min(piece.position_end_mm, end_mm)
        if lo >= hi:
            continue
        out.append(
            Piece(
                seq=len(out),
                position_mm=position,
                origin_roll_id=piece.origin_roll_id,
                origin_start_mm=piece.origin_start_mm + (lo - piece.position_mm),
                length_mm=hi - lo,
            )
        )
        position += hi - lo
    return out


def cut_roll(
    conn: sqlite3.Connection, roll_id: int, cut_lengths_mm: Iterable[int]
) -> list[RollView]:
    """Cut one in-stock roll into adjacent, individually numbered segments.

    The segments appear in the given order.  The source number is consumed
    and cannot be used again.  Defects are not copied or rewritten: segments
    inherit the source pieces, so every millimetre keeps its origin interval
    and therefore its defect history.
    """
    with write_tx(conn):
        row, pieces = _require_stock_roll(conn, roll_id)
        length_mm = int(row["length_mm"])
        cuts = _validate_cut_lengths(length_mm, cut_lengths_mm)
        record_event(conn, "cut_roll")
        now = utcnow()

        new_pieces: list[list[Piece]] = []
        offset = 0
        for segment_length in cuts:
            out = _slice_pieces(pieces, offset, offset + segment_length)
            if sum(p.length_mm for p in out) != segment_length:
                raise Conflict(f"roll {roll_id} does not contain the requested cuts")
            new_pieces.append(out)
            offset += segment_length

        _consume_roll(conn, roll_id, "cut", now)
        new_ids = _allocate_roll_ids(conn, len(cuts))
        for new_id, segment_length, out in zip(new_ids, cuts, new_pieces):
            _materialize_roll(conn, new_id, out, segment_length, now)
        return [get_roll(conn, new_id) for new_id in new_ids]


def join_rolls(conn: sqlite3.Connection, roll_ids: Iterable[int]) -> RollView:
    """Join several in-stock rolls head-to-tail in the given order.

    The result is one roll whose piece sequence is the concatenation of the
    inputs' piece sequences.  Input numbers are consumed and cannot be used
    again; provenance is carried over unchanged.
    """
    if not isinstance(roll_ids, (list, tuple)):
        raise DomainError("roll_ids must be a list of roll numbers")
    ids = list(roll_ids)
    if len(ids) < 2:
        raise DomainError("joining requires at least two rolls")
    if any(not _is_int(rid) for rid in ids):
        raise DomainError("roll numbers must be integers")
    if len(set(ids)) != len(ids):
        raise DomainError("a roll cannot be joined with itself")

    with write_tx(conn):
        loaded = [_require_stock_roll(conn, rid) for rid in ids]
        record_event(conn, "join_rolls")
        now = utcnow()

        total = sum(int(row["length_mm"]) for row, _ in loaded)
        merged: list[Piece] = []
        for row, pieces in loaded:
            offset = sum(p.length_mm for p in merged)
            for piece in pieces:
                merged.append(
                    Piece(
                        seq=len(merged),
                        position_mm=offset + piece.position_mm,
                        origin_roll_id=piece.origin_roll_id,
                        origin_start_mm=piece.origin_start_mm,
                        length_mm=piece.length_mm,
                    )
                )

        for rid in ids:
            _consume_roll(conn, rid, "join", now)
        new_id = _allocate_roll_ids(conn, 1)[0]
        _materialize_roll(conn, new_id, merged, total, now)
        return get_roll(conn, new_id)


# --------------------------------------------------------------------------
# defects
# --------------------------------------------------------------------------


def _validate_interval(start_mm: object, end_mm: object) -> tuple[int, int]:
    if not _is_int(start_mm) or not _is_int(end_mm):
        raise DomainError("defect interval bounds must be integers in millimetres")
    if start_mm < 0 or end_mm <= start_mm:
        raise DomainError(
            "defect interval must be a non-empty half-open [start_mm, end_mm)"
        )
    return start_mm, end_mm


def register_defect(
    conn: sqlite3.Connection,
    origin_roll_id: int,
    start_mm: int,
    end_mm: int,
    inspector: str,
) -> dict:
    """Register a defect on an origin roll, even if the roll is consumed."""
    if not _is_int(origin_roll_id):
        raise DomainError("origin_roll_id must be an integer")
    start_mm, end_mm = _validate_interval(start_mm, end_mm)
    if not isinstance(inspector, str) or not inspector.strip():
        raise DomainError("inspector must not be empty")
    inspector = inspector.strip()

    with write_tx(conn):
        origin = conn.execute(
            "SELECT length_mm FROM origins WHERE id = ?", (origin_roll_id,)
        ).fetchone()
        if origin is None:
            raise NotFound(f"origin roll {origin_roll_id} does not exist")
        if end_mm > int(origin["length_mm"]):
            raise DomainError(
                f"defect end {end_mm} mm exceeds origin roll length "
                f"{int(origin['length_mm'])} mm"
            )
        event_id = record_event(conn, "register_defect")
        cur = conn.execute(
            """
            INSERT INTO defects(origin_roll_id, start_mm, end_mm, inspector,
                                active, created_at, event_id)
            VALUES (?, ?, ?, ?, 1, ?, ?)
            """,
            (origin_roll_id, start_mm, end_mm, inspector, utcnow(), event_id),
        )
        defect_id = int(cur.lastrowid)
        row = conn.execute(
            "SELECT * FROM defects WHERE id = ?", (defect_id,)
        ).fetchone()
        return dict(row)


def revoke_defect(conn: sqlite3.Connection, defect_id: int, inspector: str) -> dict:
    """Revoke one of the caller's own defects without touching any other."""
    if not _is_int(defect_id):
        raise DomainError("defect_id must be an integer")
    if not isinstance(inspector, str) or not inspector.strip():
        raise DomainError("inspector must not be empty")
    inspector = inspector.strip()

    with write_tx(conn):
        row = conn.execute(
            "SELECT * FROM defects WHERE id = ?", (defect_id,)
        ).fetchone()
        if row is None:
            raise NotFound(f"defect {defect_id} does not exist")
        if row["inspector"] != inspector:
            raise Conflict(
                f"defect {defect_id} belongs to inspector {row['inspector']!r}"
            )
        if not bool(row["active"]):
            raise Conflict(f"defect {defect_id} is already revoked")
        record_event(conn, "revoke_defect")
        conn.execute(
            """
            UPDATE defects
               SET active = 0, revoked_at = ?, revoked_by = ?
             WHERE id = ? AND active = 1
            """,
            (utcnow(), inspector, defect_id),
        )
        return dict(
            conn.execute(
                "SELECT * FROM defects WHERE id = ?", (defect_id,)
            ).fetchone()
        )


def _merge_adjacent_hits(hits: list[DefectHit]) -> list[DefectHit]:
    """Coalesce one defect's adjacent material into one stock interval.

    Two hits merge only when they belong to the same stock roll and the same
    defect, the stock intervals touch, *and* the origin intervals touch.  The
    last condition matters: after joining rolls in a different order, stock
    neighbours can come from non-contiguous origin positions, and pretending
    they were one origin interval would misreport the defect.  Different
    defects are never merged, because each one can be revoked independently.
    """
    merged: list[DefectHit] = []
    for hit in hits:
        if merged:
            prev = merged[-1]
            if (
                prev.roll_id == hit.roll_id
                and prev.defect_id == hit.defect_id
                and prev.origin_roll_id == hit.origin_roll_id
                and prev.position_end_mm == hit.position_start_mm
                and prev.origin_end_mm == hit.origin_start_mm
            ):
                merged[-1] = DefectHit(
                    roll_id=prev.roll_id,
                    position_start_mm=prev.position_start_mm,
                    position_end_mm=hit.position_end_mm,
                    origin_roll_id=prev.origin_roll_id,
                    origin_start_mm=prev.origin_start_mm,
                    origin_end_mm=hit.origin_end_mm,
                    defect_id=prev.defect_id,
                    defect_start_mm=prev.defect_start_mm,
                    defect_end_mm=prev.defect_end_mm,
                )
                continue
        merged.append(hit)
    return merged


def query_defects(
    conn: sqlite3.Connection,
    origin_roll_id: int,
    start_mm: int,
    end_mm: int,
) -> list[DefectHit]:
    """Locate active defects of ``[start, end)`` in the current stock.

    The origin roll may already be consumed.  The query starts from the
    indexed ``pieces.origin_roll_id`` and only visits present material of that
    origin; it never scans rolls of other origins and never expands
    millimetres into rows.
    """
    if not _is_int(origin_roll_id):
        raise DomainError("origin_roll_id must be an integer")
    start_mm, end_mm = _validate_interval(start_mm, end_mm)
    if not origin_exists(conn, origin_roll_id):
        raise NotFound(f"origin roll {origin_roll_id} does not exist")

    rows = conn.execute(
        """
        SELECT p.roll_id          AS roll_id,
               p.position_mm      AS position_mm,
               p.origin_start_mm  AS piece_origin_start,
               p.length_mm        AS piece_length,
               d.id               AS defect_id,
               d.start_mm         AS defect_start,
               d.end_mm           AS defect_end
          FROM pieces AS p
          JOIN defects AS d
            ON d.origin_roll_id = p.origin_roll_id
           AND d.active = 1
           AND d.start_mm < p.origin_start_mm + p.length_mm
           AND d.end_mm   > p.origin_start_mm
         WHERE p.origin_roll_id = ?
           AND p.origin_start_mm < ?
           AND p.origin_start_mm + p.length_mm > ?
         ORDER BY p.roll_id, p.position_mm, d.id
        """,
        (origin_roll_id, end_mm, start_mm),
    ).fetchall()

    hits: list[DefectHit] = []
    for r in rows:
        piece_start = int(r["piece_origin_start"])
        piece_end = piece_start + int(r["piece_length"])
        origin_lo = max(int(r["defect_start"]), start_mm, piece_start)
        origin_hi = min(int(r["defect_end"]), end_mm, piece_end)
        if origin_hi <= origin_lo:
            continue
        stock_base = int(r["position_mm"]) - piece_start
        hits.append(
            DefectHit(
                roll_id=int(r["roll_id"]),
                position_start_mm=stock_base + origin_lo,
                position_end_mm=stock_base + origin_hi,
                origin_roll_id=origin_roll_id,
                origin_start_mm=origin_lo,
                origin_end_mm=origin_hi,
                defect_id=int(r["defect_id"]),
                defect_start_mm=int(r["defect_start"]),
                defect_end_mm=int(r["defect_end"]),
            )
        )
    hits.sort(
        key=lambda h: (
            h.roll_id,
            h.position_start_mm,
            h.origin_start_mm,
            h.defect_id,
        )
    )
    return _merge_adjacent_hits(hits)


# --------------------------------------------------------------------------
# picking
# --------------------------------------------------------------------------


def _project(
    pieces: Iterable[Piece], start_mm: int, end_mm: int
) -> list[Amount]:
    """Project a stock interval onto origin intervals, in stock order."""
    amounts: list[Amount] = []
    for piece in pieces:
        lo = max(piece.position_mm, start_mm)
        hi = min(piece.position_end_mm, end_mm)
        if lo >= hi:
            continue
        amounts.append(
            Amount(
                origin_roll_id=piece.origin_roll_id,
                origin_start_mm=piece.origin_start_mm + (lo - piece.position_mm),
                length_mm=hi - lo,
            )
        )
    return amounts


def _blocked_stock_intervals(
    conn: sqlite3.Connection, pieces: tuple[Piece, ...]
) -> list[tuple[int, int]]:
    """Active defect material expressed in this stock roll's coordinates.

    Only defects of the origins actually present in this roll are read.  The
    result is a sorted, merged list of blocked intervals, so looking for a
    free gap never expands a millimetre into a row.
    """
    blocks: list[tuple[int, int]] = []
    seen_origins: set[int] = set()
    for piece in pieces:
        if piece.origin_roll_id in seen_origins:
            continue
        seen_origins.add(piece.origin_roll_id)
        rows = conn.execute(
            """
            SELECT start_mm, end_mm
              FROM defects
             WHERE origin_roll_id = ?
               AND active = 1
            """,
            (piece.origin_roll_id,),
        ).fetchall()
        for other in pieces:
            if other.origin_roll_id != piece.origin_roll_id:
                continue
            base = other.position_mm - other.origin_start_mm
            for d in rows:
                origin_lo = max(int(d["start_mm"]), other.origin_start_mm)
                origin_hi = min(int(d["end_mm"]), other.origin_end_mm)
                if origin_hi <= origin_lo:
                    continue
                blocks.append((base + origin_lo, base + origin_hi))

    blocks.sort()
    merged: list[tuple[int, int]] = []
    for lo, hi in blocks:
        if merged and lo <= merged[-1][1]:
            if hi > merged[-1][1]:
                merged[-1] = (merged[-1][0], hi)
        else:
            merged.append((lo, hi))
    return merged


def _first_free_start(
    blocks: list[tuple[int, int]], roll_length: int, need: int
) -> int | None:
    """Smallest start whose whole interval avoids every blocked interval."""
    candidate = 0
    for lo, hi in blocks:
        if hi <= candidate:
            continue
        if candidate + need <= lo:
            return candidate
        candidate = hi
    if candidate + need <= roll_length:
        return candidate
    return None


def pick(
    conn: sqlite3.Connection, length_mm: int, inspector: str | None = None
) -> dict:
    """Take one contiguous, defect-free interval from a single stock roll.

    Candidate order is (smallest roll number, then smallest in-roll start).
    The interval may cross joints inside one roll but is never assembled from
    non-adjacent material: if no single interval is long enough, the request
    fails even when the total free material would suffice.
    """
    if not _is_int(length_mm) or length_mm <= 0:
        raise DomainError("length_mm must be a positive integer number of millimetres")
    if inspector is not None and (
        not isinstance(inspector, str) or not inspector.strip()
    ):
        raise DomainError("inspector must be a non-empty string when provided")
    if inspector is not None:
        inspector = inspector.strip()

    now = utcnow()
    with write_tx(conn):
        # BEGIN IMMEDIATE serialises us against defect writers: the defect
        # rows read here cannot change before this transaction commits.
        roll_rows = conn.execute(
            "SELECT id, length_mm FROM rolls "
            "WHERE status = 'in_stock' ORDER BY id"
        ).fetchall()

        for roll_row in roll_rows:
            roll_id = int(roll_row["id"])
            roll_length = int(roll_row["length_mm"])
            if roll_length < length_mm:
                continue
            pieces = _load_pieces(conn, roll_id)
            blocks = _blocked_stock_intervals(conn, pieces)
            start = _first_free_start(blocks, roll_length, length_mm)
            if start is None:
                continue

            event_id = record_event(conn, "pick")
            return _execute_pick(
                conn,
                source_roll_id=roll_id,
                source_length=roll_length,
                pieces=pieces,
                start_mm=start,
                length_mm=length_mm,
                inspector=inspector,
                now=now,
                event_id=event_id,
            )

        raise Conflict(
            f"no single contiguous defect-free interval of {length_mm} mm "
            "exists in stock"
        )


def _execute_pick(
    conn: sqlite3.Connection,
    *,
    source_roll_id: int,
    source_length: int,
    pieces: tuple[Piece, ...],
    start_mm: int,
    length_mm: int,
    inspector: str | None,
    now: str,
    event_id: int,
) -> dict:
    end_mm = start_mm + length_mm
    picked = _project(pieces, start_mm, end_mm)
    if sum(a.length_mm for a in picked) != length_mm:
        raise Conflict("internal error: picked interval is not fully covered")

    leftover: list[tuple[str, int, int]] = []
    if start_mm > 0:
        leftover.append(("prefix", 0, start_mm))
    if end_mm < source_length:
        leftover.append(("suffix", end_mm, source_length))

    cur = conn.execute(
        """
        INSERT INTO picks(source_roll_id, start_mm, length_mm, created_at, event_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        (source_roll_id, start_mm, length_mm, now, event_id),
    )
    pick_id = int(cur.lastrowid)
    conn.executemany(
        """
        INSERT INTO pick_fragments(pick_id, seq, origin_roll_id,
                                   origin_start_mm, length_mm)
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (pick_id, seq, a.origin_roll_id, a.origin_start_mm, a.length_mm)
            for seq, a in enumerate(picked)
        ],
    )

    _consume_roll(conn, source_roll_id, "pick", now)

    remainder_ids: list[int] = []
    for part, lo, hi in leftover:
        piece_list = _slice_pieces(pieces, lo, hi)
        if not piece_list:
            continue
        new_id = _allocate_roll_ids(conn, 1)[0]
        _materialize_roll(conn, new_id, piece_list, hi - lo, now)
        conn.execute(
            "INSERT INTO pick_remainders(pick_id, roll_id, part) VALUES (?, ?, ?)",
            (pick_id, new_id, part),
        )
        remainder_ids.append(new_id)

    return {
        "pick_id": pick_id,
        "event_id": event_id,
        "source_roll_id": source_roll_id,
        "start_mm": start_mm,
        "end_mm": end_mm,
        "length_mm": length_mm,
        "inspector": inspector,
        "created_at": now,
        "fragments": [
            {
                "seq": seq,
                "origin_roll_id": a.origin_roll_id,
                "origin_start_mm": a.origin_start_mm,
                "length_mm": a.length_mm,
            }
            for seq, a in enumerate(picked)
        ],
        "remainders": [get_roll(conn, rid) for rid in remainder_ids],
    }
