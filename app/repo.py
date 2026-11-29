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
        _forbid_cuts_inside_reservations(conn, roll_id, cuts)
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
        now = utcnow()
        conn.execute(
            """
            UPDATE defects
               SET active = 0, revoked_at = ?, revoked_by = ?
             WHERE id = ? AND active = 1
            """,
            (now, inspector, defect_id),
        )
        # Stop pursuing only what is still unresolved.  Material a customer
        # already returned or confirmed destroyed keeps that outcome.
        conn.execute(
            """
            UPDATE recall_segments
               SET status = 'stopped', updated_at = ?
             WHERE status = 'pending'
               AND recall_id IN (SELECT id FROM recalls WHERE defect_id = ?)
            """,
            (now, defect_id),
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


def _defect_stock_blocks(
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
    return _merge_blocks(blocks)


def _merge_blocks(blocks: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(blocks):
        if merged and lo <= merged[-1][1]:
            if hi > merged[-1][1]:
                merged[-1] = (merged[-1][0], hi)
        else:
            merged.append((lo, hi))
    return merged


def _reservation_stock_intervals(
    conn: sqlite3.Connection,
    roll_id: int,
    exclude_work_order_id: int | None = None,
    merge: bool = True,
    exclude_reservation_ids: Iterable[int] | None = None,
) -> list[tuple[int, int]]:
    """Live work-order material expressed in this roll's coordinates.

    A reservation is stored as origin fragments; this projects each fragment
    onto the piece that currently carries it.  ``exclude_work_order_id`` lets
    the re-reserve planner treat the order's own current paper as available.

    ``exclude_reservation_ids`` goes one level finer: targeted re-papering of
    a material-short order releases only the short items' fragments while
    every other reservation (including the same order's healthy items) stays
    blocked.

    With ``merge=False`` the fragments are reported individually, which is
    what the cut rule needs: a cut point exactly between two reserved spans
    is legal even though a merged interval would call it interior.
    """
    params: list[object] = [roll_id, int(roll_id)]
    extra = ""
    if exclude_work_order_id is not None:
        extra = " AND wo.id <> ?"
        params.append(int(exclude_work_order_id))
    excluded = [int(rid) for rid in (exclude_reservation_ids or [])]
    if excluded:
        placeholders = ", ".join("?" for _ in excluded)
        extra += f" AND wr.id NOT IN ({placeholders})"
        params.extend(excluded)
    rows = conn.execute(
        f"""
        SELECT p.position_mm       AS position_mm,
               p.origin_start_mm   AS piece_origin_start,
               p.length_mm         AS piece_length,
               wr.origin_start_mm  AS fragment_start,
               wr.length_mm        AS fragment_length
          FROM work_order_reservations AS wr
          JOIN work_orders AS wo
            ON wo.id = wr.work_order_id AND wo.status = 'reserved'
          JOIN pieces AS p
            ON p.roll_id = ?
           AND p.origin_roll_id = wr.origin_roll_id
           AND p.origin_start_mm < wr.origin_start_mm + wr.length_mm
           AND p.origin_start_mm + p.length_mm > wr.origin_start_mm
        WHERE p.roll_id = ?{extra}
        """,
        params,
    ).fetchall()
    blocks: list[tuple[int, int]] = []
    for r in rows:
        piece_start = int(r["piece_origin_start"])
        piece_end = piece_start + int(r["piece_length"])
        frag_start = int(r["fragment_start"])
        frag_end = frag_start + int(r["fragment_length"])
        lo = max(frag_start, piece_start)
        hi = min(frag_end, piece_end)
        if hi <= lo:
            continue
        base = int(r["position_mm"]) - piece_start
        blocks.append((base + lo, base + hi))
    if not merge:
        return blocks
    return _merge_blocks(blocks)


def _reserved_stock_blocks(
    conn: sqlite3.Connection,
    roll_id: int,
    exclude_work_order_id: int | None = None,
    exclude_reservation_ids: Iterable[int] | None = None,
) -> list[tuple[int, int]]:
    return _reservation_stock_intervals(
        conn,
        roll_id,
        exclude_work_order_id=exclude_work_order_id,
        exclude_reservation_ids=exclude_reservation_ids,
    )


def _blocked_stock_intervals(
    conn: sqlite3.Connection,
    roll_id: int,
    pieces: tuple[Piece, ...],
    exclude_work_order_id: int | None = None,
    exclude_reservation_ids: Iterable[int] | None = None,
) -> list[tuple[int, int]]:
    """Everything ordinary picking may not touch in this stock roll.

    Active defects plus paper already reserved by a live work order.  Work
    orders have no other way to overlap ordinary stock.
    """
    return _merge_blocks(
        _defect_stock_blocks(conn, pieces)
        + _reserved_stock_blocks(
            conn,
            roll_id,
            exclude_work_order_id=exclude_work_order_id,
            exclude_reservation_ids=exclude_reservation_ids,
        )
    )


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
    conn: sqlite3.Connection,
    length_mm: int,
    inspector: str | None = None,
    customer_id: str | None = None,
) -> dict:
    """Take one contiguous, defect-free interval from a single stock roll.

    Candidate order is (smallest roll number, then smallest in-roll start).
    The interval may cross joints inside one roll but is never assembled from
    non-adjacent material: if no single interval is long enough, the request
    fails even when the total free material would suffice.

    When ``customer_id`` is supplied the hand-over is bound to that customer.
    Such a pick is the only kind of hand-over that can later be recalled;
    historical picks and ordinary internal picks keep working unchanged.
    """
    if not _is_int(length_mm) or length_mm <= 0:
        raise DomainError("length_mm must be a positive integer number of millimetres")
    if inspector is not None and (
        not isinstance(inspector, str) or not inspector.strip()
    ):
        raise DomainError("inspector must be a non-empty string when provided")
    if inspector is not None:
        inspector = inspector.strip()
    if customer_id is not None and (
        not isinstance(customer_id, str) or not customer_id.strip()
    ):
        raise DomainError("customer_id must be a non-empty string when provided")
    if customer_id is not None:
        customer_id = customer_id.strip()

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
            blocks = _blocked_stock_intervals(conn, roll_id, pieces)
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
                customer_id=customer_id,
                now=now,
                event_id=event_id,
            )

        raise Conflict(
            f"no single contiguous defect-free interval of {length_mm} mm "
            "exists in stock outside work-order reservations"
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
    customer_id: str | None,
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
        INSERT INTO picks(source_roll_id, start_mm, length_mm, customer_id,
                          created_at, event_id)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (source_roll_id, start_mm, length_mm, customer_id, now, event_id),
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
        "customer_id": customer_id,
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


# --------------------------------------------------------------------------
# customer recalls
# --------------------------------------------------------------------------

PENDING = "pending"
RETURNED = "returned"
DESTROYED = "destroyed"
STOPPED = "stopped"

DISPOSITION_KINDS = ("returned", "destroyed")


def _pick_row(conn: sqlite3.Connection, pick_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM picks WHERE id = ?", (pick_id,)).fetchone()
    if row is None:
        raise NotFound(f"pick {pick_id} does not exist")
    return row


def _pick_layout(
    conn: sqlite3.Connection, pick_id: int
) -> list[tuple[int, int, int, int]]:
    """Return ``(local_start, origin_roll_id, origin_start, length)`` rows.

    A hand-over's local coordinates start at zero.  Fragments are stored in
    order, so their pick-local start is the running sum of the earlier
    fragment lengths even when the pick crosses a joint and the origin jumps.
    """
    rows = conn.execute(
        """
        SELECT seq, origin_roll_id, origin_start_mm, length_mm
          FROM pick_fragments
         WHERE pick_id = ?
         ORDER BY seq
        """,
        (pick_id,),
    ).fetchall()
    layout: list[tuple[int, int, int, int]] = []
    local = 0
    for row in rows:
        length = int(row["length_mm"])
        layout.append(
            (local, int(row["origin_roll_id"]), int(row["origin_start_mm"]), length)
        )
        local += length
    return layout


def _local_amounts(
    layout: list[tuple[int, int, int, int]], start_mm: int, end_mm: int
) -> list[dict]:
    """Project a hand-over-local interval onto origin material, in order."""
    amounts: list[dict] = []
    for local_start, origin_id, origin_start, length in layout:
        local_end = local_start + length
        lo = max(local_start, start_mm)
        hi = min(local_end, end_mm)
        if lo >= hi:
            continue
        amounts.append(
            {
                "local_start_mm": lo,
                "origin_roll_id": origin_id,
                "origin_start_mm": origin_start + (lo - local_start),
                "length_mm": hi - lo,
            }
        )
    return amounts


def _disposed_gaps(
    conn: sqlite3.Connection, pick_id: int, length_mm: int
) -> list[tuple[int, int]]:
    """Hand-over-local intervals the customer no longer holds.

    A disposition is the physical fact that material came back or was
    destroyed.  Whatever was disposed -- under this or any other recall -- is
    gone from the customer's hands.
    """
    rows = conn.execute(
        """
        SELECT start_mm, end_mm FROM dispositions
         WHERE pick_id = ?
         ORDER BY start_mm, end_mm
        """,
        (pick_id,),
    ).fetchall()
    gaps: list[tuple[int, int]] = []
    cursor = 0
    for row in rows:
        lo = int(row["start_mm"])
        hi = int(row["end_mm"])
        if hi <= cursor:
            continue
        if lo > cursor:
            gaps.append((cursor, lo))
        cursor = hi
    if cursor < length_mm:
        gaps.append((cursor, length_mm))
    return gaps


def _covered(
    intervals: list[tuple[int, int]], start_mm: int, end_mm: int
) -> bool:
    """Whether the sorted, disjoint interval list fully covers [start, end)."""
    cursor = start_mm
    for lo, hi in intervals:
        if hi <= cursor:
            continue
        if lo > cursor:
            return False
        cursor = hi
        if cursor >= end_mm:
            return True
    return cursor >= end_mm


def _segment_rows(conn: sqlite3.Connection, recall_id: int) -> list[dict]:
    rows = conn.execute(
        """
        SELECT * FROM recall_segments
         WHERE recall_id = ?
         ORDER BY customer_id, pick_id, start_mm, id
        """,
        (recall_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def recall_json(conn: sqlite3.Connection, recall_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM recalls WHERE id = ?", (recall_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"recall {recall_id} does not exist")
    segments = _segment_rows(conn, recall_id)
    return {
        "recall_id": int(row["id"]),
        "defect_id": int(row["defect_id"]),
        "origin_roll_id": int(row["origin_roll_id"]),
        "defect_start_mm": int(row["defect_start_mm"]),
        "defect_end_mm": int(row["defect_end_mm"]),
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "segments": [
            {
                "segment_id": int(s["id"]),
                "customer_id": s["customer_id"],
                "pick_id": int(s["pick_id"]),
                "start_mm": int(s["start_mm"]),
                "end_mm": int(s["end_mm"]),
                "notified_start_mm": int(s["notified_start_mm"]),
                "notified_end_mm": int(s["notified_end_mm"]),
                "status": s["status"],
                "disposition_id": s["disposition_id"],
            }
            for s in segments
        ],
    }


def list_recalls(conn: sqlite3.Connection) -> list[dict]:
    ids = conn.execute("SELECT id FROM recalls ORDER BY id").fetchall()
    return [recall_json(conn, int(r["id"])) for r in ids]


def create_recall(
    conn: sqlite3.Connection, defect_id: int, created_by: str | None = None
) -> dict:
    """Open the one recall for an active defect and notify its scope.

    The scope is computed from material that customer-bound picks handed over
    and that is still in the customers' hands.  Ordinary/internal picks have
    no customer id and are never part of a recall.  Segments are expressed in
    hand-over-local coordinates (zero at the pick's start).
    """
    if not _is_int(defect_id):
        raise DomainError("defect_id must be an integer")
    if created_by is not None and (
        not isinstance(created_by, str) or not created_by.strip()
    ):
        raise DomainError("created_by must be a non-empty string when provided")
    if created_by is not None:
        created_by = created_by.strip()

    with write_tx(conn):
        defect = conn.execute(
            "SELECT * FROM defects WHERE id = ?", (defect_id,)
        ).fetchone()
        if defect is None:
            raise NotFound(f"defect {defect_id} does not exist")
        if not bool(defect["active"]):
            raise Conflict(
                f"defect {defect_id} is revoked; a recall needs an active defect"
            )
        existing = conn.execute(
            "SELECT id FROM recalls WHERE defect_id = ?", (defect_id,)
        ).fetchone()
        if existing is not None:
            raise Conflict(
                f"defect {defect_id} already has recall {int(existing['id'])}"
            )

        event_id = record_event(conn, "create_recall")
        now = utcnow()
        cur = conn.execute(
            """
            INSERT INTO recalls(defect_id, origin_roll_id, defect_start_mm,
                                defect_end_mm, created_by, created_at, event_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                defect_id,
                int(defect["origin_roll_id"]),
                int(defect["start_mm"]),
                int(defect["end_mm"]),
                created_by,
                now,
                event_id,
            ),
        )
        recall_id = int(cur.lastrowid)

        defect_origin = int(defect["origin_roll_id"])
        defect_start = int(defect["start_mm"])
        defect_end = int(defect["end_mm"])

        picks = conn.execute(
            "SELECT * FROM picks WHERE customer_id IS NOT NULL ORDER BY id"
        ).fetchall()
        for pick_row in picks:
            pick_id = int(pick_row["id"])
            pick_length = int(pick_row["length_mm"])
            layout = _pick_layout(conn, pick_id)
            if not layout:
                continue
            lost: list[tuple[int, int]] = []
            for gap_start, gap_end in _disposed_gaps(conn, pick_id, pick_length):
                for amount in _local_amounts(layout, gap_start, gap_end):
                    if amount["origin_roll_id"] != defect_origin:
                        continue
                    origin_lo = max(
                        amount["origin_start_mm"], defect_start
                    )
                    origin_hi = min(
                        amount["origin_start_mm"] + amount["length_mm"], defect_end
                    )
                    if origin_hi <= origin_lo:
                        continue
                    local_start = amount["local_start_mm"] + (
                        origin_lo - amount["origin_start_mm"]
                    )
                    lost.append((local_start, local_start + (origin_hi - origin_lo)))
            if not lost:
                continue

            lost.sort()
            merged: list[tuple[int, int]] = []
            for lo, hi in lost:
                if merged and lo <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
                else:
                    merged.append((lo, hi))
            for lo, hi in merged:
                conn.execute(
                    """
                    INSERT INTO recall_segments(
                        recall_id, customer_id, pick_id, start_mm, end_mm,
                        notified_start_mm, notified_end_mm, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        recall_id,
                        str(pick_row["customer_id"]),
                        pick_id,
                        lo,
                        hi,
                        lo,
                        hi,
                        now,
                    ),
                )
        return recall_json(conn, recall_id)


def _split_pending_segment(
    conn: sqlite3.Connection,
    segment: sqlite3.Row,
    overlap_start: int,
    overlap_end: int,
    status: str,
    disposition_id: int,
    now: str,
) -> int:
    """Mark the overlapped part handled and keep the untouched parts pending.

    Children keep the parent's first-notified range, so partial handling never
    shrinks what was originally notified.
    """
    seg_start = int(segment["start_mm"])
    seg_end = int(segment["end_mm"])
    notified_start = int(segment["notified_start_mm"])
    notified_end = int(segment["notified_end_mm"])
    conn.execute(
        """
        UPDATE recall_segments
           SET start_mm = ?, end_mm = ?, status = ?, disposition_id = ?,
               updated_at = ?
         WHERE id = ?
        """,
        (overlap_start, overlap_end, status, disposition_id, now,
         int(segment["id"])),
    )
    for lo, hi in ((seg_start, overlap_start), (overlap_end, seg_end)):
        if lo >= hi:
            continue
        conn.execute(
            """
            INSERT INTO recall_segments(
                recall_id, customer_id, pick_id, start_mm, end_mm,
                notified_start_mm, notified_end_mm, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                int(segment["recall_id"]),
                segment["customer_id"],
                int(segment["pick_id"]),
                lo,
                hi,
                notified_start,
                notified_end,
                now,
            ),
        )
    return int(segment["id"])


def _settle_overlapping_segments(
    conn: sqlite3.Connection,
    *,
    pick_id: int,
    customer_id: str,
    start_mm: int,
    end_mm: int,
    status: str,
    disposition_id: int,
    now: str,
) -> list[int]:
    """Settle pending recall segments across every recall for this pick.

    One physical act can resolve the same material under several recalls.
    Only the overlapping part of each pending segment is settled; anything
    else keeps being pursued.
    """
    rows = conn.execute(
        """
        SELECT * FROM recall_segments
         WHERE pick_id = ?
           AND customer_id = ?
           AND status = 'pending'
           AND start_mm < ?
           AND end_mm > ?
         ORDER BY recall_id, start_mm, id
        """,
        (pick_id, customer_id, end_mm, start_mm),
    ).fetchall()
    touched: list[int] = []
    for segment in rows:
        overlap_start = max(int(segment["start_mm"]), start_mm)
        overlap_end = min(int(segment["end_mm"]), end_mm)
        if overlap_end <= overlap_start:
            continue
        touched.append(
            _split_pending_segment(
                conn, segment, overlap_start, overlap_end, status,
                disposition_id, now,
            )
        )
    return touched


def _quarantine_item_json(conn: sqlite3.Connection, item_id: int) -> dict:
    row = conn.execute(
        "SELECT * FROM quarantine_items WHERE id = ?", (item_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"quarantine item {item_id} does not exist")
    pieces = conn.execute(
        """
        SELECT seq, position_mm, origin_roll_id, origin_start_mm, length_mm
          FROM quarantine_pieces WHERE item_id = ? ORDER BY seq
        """,
        (item_id,),
    ).fetchall()
    return {
        "quarantine_item_id": int(row["id"]),
        "disposition_id": row["disposition_id"],
        "parent_item_id": row["parent_item_id"],
        "pick_id": int(row["pick_id"]),
        "customer_id": row["customer_id"],
        "length_mm": int(row["length_mm"]),
        "status": row["status"],
        "created_at": row["created_at"],
        "pieces": [
            {
                "seq": int(p["seq"]),
                "position_mm": int(p["position_mm"]),
                "position_end_mm": int(p["position_mm"]) + int(p["length_mm"]),
                "origin_roll_id": int(p["origin_roll_id"]),
                "origin_start_mm": int(p["origin_start_mm"]),
                "origin_end_mm": int(p["origin_start_mm"]) + int(p["length_mm"]),
                "length_mm": int(p["length_mm"]),
            }
            for p in pieces
        ],
    }


def get_quarantine_item(conn: sqlite3.Connection, item_id: int) -> dict:
    return _quarantine_item_json(conn, item_id)


def list_quarantine_items(
    conn: sqlite3.Connection, status: str | None = None
) -> list[dict]:
    if status is None:
        rows = conn.execute("SELECT id FROM quarantine_items ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT id FROM quarantine_items WHERE status = ? ORDER BY id",
            (status,),
        ).fetchall()
    return [_quarantine_item_json(conn, int(r["id"])) for r in rows]


def register_disposition(
    conn: sqlite3.Connection,
    recall_id: int,
    customer_id: str,
    pick_id: int,
    start_mm: int,
    end_mm: int,
    kind: str,
    actor: str | None = None,
) -> dict:
    """Record that a customer returned material or confirmed its destruction.

    The interval is in hand-over-local coordinates.  It must be entirely in
    the customer's hands and entirely pending under this recall.  A valid act
    also settles the overlapping pending parts of every other recall for the
    same hand-over.  Invalid or duplicate acts write nothing.
    """
    if not _is_int(recall_id):
        raise DomainError("recall_id must be an integer")
    if not isinstance(customer_id, str) or not customer_id.strip():
        raise DomainError("customer_id must not be empty")
    customer_id = customer_id.strip()
    if not _is_int(pick_id):
        raise DomainError("pick_id must be an integer")
    start_mm, end_mm = _validate_interval(start_mm, end_mm)
    if kind not in DISPOSITION_KINDS:
        raise DomainError("kind must be 'returned' or 'destroyed'")
    if actor is not None and (not isinstance(actor, str) or not actor.strip()):
        raise DomainError("actor must be a non-empty string when provided")
    if actor is not None:
        actor = actor.strip()

    with write_tx(conn):
        recall = conn.execute(
            "SELECT r.*, d.active AS defect_active "
            "FROM recalls AS r JOIN defects AS d ON d.id = r.defect_id "
            "WHERE r.id = ?",
            (recall_id,),
        ).fetchone()
        if recall is None:
            raise NotFound(f"recall {recall_id} does not exist")
        if not bool(recall["defect_active"]):
            raise Conflict(
                f"recall {recall_id} was stopped by revocation; there is "
                "nothing left to pursue"
            )

        pick_row = _pick_row(conn, pick_id)
        if pick_row["customer_id"] != customer_id:
            raise Conflict(
                f"pick {pick_id} was not handed to customer {customer_id!r}"
            )
        pick_length = int(pick_row["length_mm"])
        if end_mm > pick_length:
            raise DomainError(
                f"disposition end {end_mm} mm exceeds pick length {pick_length} mm"
            )

        held = _disposed_gaps(conn, pick_id, pick_length)
        if not _covered(held, start_mm, end_mm):
            raise Conflict(
                "the whole interval must still be in the customer's hands; "
                "part of it was already returned or destroyed"
            )

        pending_rows = conn.execute(
            """
            SELECT start_mm, end_mm FROM recall_segments
             WHERE recall_id = ? AND pick_id = ? AND customer_id = ?
               AND status = 'pending'
             ORDER BY start_mm, end_mm
            """,
            (recall_id, pick_id, customer_id),
        ).fetchall()
        pending = [(int(r["start_mm"]), int(r["end_mm"])) for r in pending_rows]
        if not _covered(pending, start_mm, end_mm):
            raise Conflict(
                "the whole interval must belong to this recall's pending range"
            )

        event_id = record_event(conn, "register_disposition")
        now = utcnow()
        cur = conn.execute(
            """
            INSERT INTO dispositions(recall_id, pick_id, customer_id, kind,
                                     start_mm, end_mm, created_at, event_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (recall_id, pick_id, customer_id, kind, start_mm, end_mm, now,
             event_id),
        )
        disposition_id = int(cur.lastrowid)

        settled = _settle_overlapping_segments(
            conn,
            pick_id=pick_id,
            customer_id=customer_id,
            start_mm=start_mm,
            end_mm=end_mm,
            status=kind,
            disposition_id=disposition_id,
            now=now,
        )
        settled_recalls = sorted(
            {
                int(r["recall_id"])
                for r in conn.execute(
                    "SELECT DISTINCT recall_id FROM recall_segments "
                    "WHERE disposition_id = ?",
                    (disposition_id,),
                ).fetchall()
            }
        )

        quarantine_item_id = None
        if kind == "returned":
            layout = _pick_layout(conn, pick_id)
            pieces = _local_amounts(layout, start_mm, end_mm)
            length = end_mm - start_mm
            cur = conn.execute(
                """
                INSERT INTO quarantine_items(disposition_id, pick_id,
                                             customer_id, length_mm, status,
                                             created_at, event_id)
                VALUES (?, ?, ?, ?, 'in_quarantine', ?, ?)
                """,
                (disposition_id, pick_id, customer_id, length, now, event_id),
            )
            quarantine_item_id = int(cur.lastrowid)
            position = 0
            for seq, piece in enumerate(pieces):
                conn.execute(
                    """
                    INSERT INTO quarantine_pieces(item_id, seq, position_mm,
                                                  origin_roll_id,
                                                  origin_start_mm, length_mm)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        quarantine_item_id,
                        seq,
                        position,
                        piece["origin_roll_id"],
                        piece["origin_start_mm"],
                        piece["length_mm"],
                    ),
                )
                position += piece["length_mm"]
            if position != length:  # pragma: no cover - defensive
                raise Conflict("internal error: disposition is not fully covered")

        return {
            "disposition_id": disposition_id,
            "recall_id": recall_id,
            "customer_id": customer_id,
            "pick_id": pick_id,
            "kind": kind,
            "start_mm": start_mm,
            "end_mm": end_mm,
            "actor": actor,
            "created_at": now,
            "settled_segment_ids": settled,
            "settled_recall_ids": settled_recalls,
            "quarantine_item_id": quarantine_item_id,
            "quarantine_item": (
                _quarantine_item_json(conn, quarantine_item_id)
                if quarantine_item_id is not None
                else None
            ),
        }


def _item_pieces(conn: sqlite3.Connection, item_id: int) -> tuple[Piece, ...]:
    rows = conn.execute(
        """
        SELECT seq, position_mm, origin_roll_id, origin_start_mm, length_mm
          FROM quarantine_pieces WHERE item_id = ? ORDER BY seq
        """,
        (item_id,),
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


def _material_hits_active_defect(
    conn: sqlite3.Connection, pieces: Iterable[Piece]
) -> list[dict]:
    """Return the active-defect overlaps of already-projected pieces."""
    hits: list[dict] = []
    for piece in pieces:
        rows = conn.execute(
            """
            SELECT id, origin_roll_id, start_mm, end_mm
              FROM defects
             WHERE origin_roll_id = ? AND active = 1
               AND start_mm < ? AND end_mm > ?
             ORDER BY id
            """,
            (
                piece.origin_roll_id,
                piece.origin_start_mm + piece.length_mm,
                piece.origin_start_mm,
            ),
        ).fetchall()
        for row in rows:
            hits.append(
                {
                    "defect_id": int(row["id"]),
                    "origin_roll_id": int(row["origin_roll_id"]),
                    "defect_start_mm": int(row["start_mm"]),
                    "defect_end_mm": int(row["end_mm"]),
                }
            )
    return hits


def _new_quarantine_item(
    conn: sqlite3.Connection,
    *,
    disposition_id: int | None,
    parent_item_id: int | None,
    pick_id: int,
    customer_id: str,
    pieces: list[Piece],
    now: str,
    event_id: int,
) -> int:
    length = sum(p.length_mm for p in pieces)
    cur = conn.execute(
        """
        INSERT INTO quarantine_items(disposition_id, parent_item_id, pick_id,
                                     customer_id, length_mm, status,
                                     created_at, event_id)
        VALUES (?, ?, ?, ?, ?, 'in_quarantine', ?, ?)
        """,
        (disposition_id, parent_item_id, pick_id, customer_id, length, now,
         event_id),
    )
    item_id = int(cur.lastrowid)
    _insert_quarantine_pieces(conn, item_id, pieces)
    return item_id


def _insert_quarantine_pieces(
    conn: sqlite3.Connection, item_id: int, pieces: Iterable[Piece]
) -> None:
    conn.executemany(
        """
        INSERT INTO quarantine_pieces(item_id, seq, position_mm,
                                      origin_roll_id, origin_start_mm, length_mm)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                item_id,
                p.seq,
                p.position_mm,
                p.origin_roll_id,
                p.origin_start_mm,
                p.length_mm,
            )
            for p in pieces
        ],
    )


def release_quarantine(
    conn: sqlite3.Connection,
    item_id: int,
    start_mm: int,
    end_mm: int,
    inspector: str | None = None,
) -> dict:
    """Re-inspect and release one segment of a quarantine item into stock.

    The segment must still be in quarantine and must not hit any active defect
    at release time.  The released material becomes a normal in-stock roll
    with its original provenance; the untouched prefix and suffix remain in
    quarantine as fresh items.
    """
    if not _is_int(item_id):
        raise DomainError("quarantine_item_id must be an integer")
    start_mm, end_mm = _validate_interval(start_mm, end_mm)
    if inspector is not None and (
        not isinstance(inspector, str) or not inspector.strip()
    ):
        raise DomainError("inspector must be a non-empty string when provided")
    if inspector is not None:
        inspector = inspector.strip()

    with write_tx(conn):
        item = conn.execute(
            "SELECT * FROM quarantine_items WHERE id = ?", (item_id,)
        ).fetchone()
        if item is None:
            raise NotFound(f"quarantine item {item_id} does not exist")
        if item["status"] != "in_quarantine":
            raise Conflict(f"quarantine item {item_id} is no longer in quarantine")
        item_length = int(item["length_mm"])
        if end_mm > item_length:
            raise DomainError(
                f"release end {end_mm} mm exceeds quarantine item length "
                f"{item_length} mm"
            )

        pieces = _item_pieces(conn, item_id)
        released_pieces = _slice_pieces(pieces, start_mm, end_mm)
        if sum(p.length_mm for p in released_pieces) != end_mm - start_mm:
            raise Conflict("the requested segment is not in quarantine")
        hits = _material_hits_active_defect(conn, released_pieces)
        if hits:
            raise Conflict(
                "released material hits an active defect: "
                + ", ".join(
                    f"defect {h['defect_id']} [{h['defect_start_mm']},"
                    f"{h['defect_end_mm']})"
                    for h in hits
                )
            )

        event_id = record_event(conn, "release_quarantine")
        now = utcnow()
        roll_id = _allocate_roll_ids(conn, 1)[0]
        _materialize_roll(conn, roll_id, released_pieces, end_mm - start_mm, now)
        cur = conn.execute(
            """
            INSERT INTO releases(quarantine_item_id, start_mm, end_mm, roll_id,
                                 created_at, event_id)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (item_id, start_mm, end_mm, roll_id, now, event_id),
        )
        release_id = int(cur.lastrowid)

        conn.execute(
            "UPDATE quarantine_items SET status = 'closed' WHERE id = ?",
            (item_id,),
        )
        remainder_items: list[int] = []
        for part, lo, hi in (
            ("prefix", 0, start_mm),
            ("suffix", end_mm, item_length),
        ):
            if lo >= hi:
                continue
            remainder_pieces = _slice_pieces(pieces, lo, hi)
            remainder_id = _new_quarantine_item(
                conn,
                disposition_id=(
                    int(item["disposition_id"])
                    if item["disposition_id"] is not None
                    else None
                ),
                parent_item_id=item_id,
                pick_id=int(item["pick_id"]),
                customer_id=str(item["customer_id"]),
                pieces=remainder_pieces,
                now=now,
                event_id=event_id,
            )
            conn.execute(
                """
                INSERT INTO release_remainders(release_id, quarantine_item_id, part)
                VALUES (?, ?, ?)
                """,
                (release_id, remainder_id, part),
            )
            remainder_items.append(remainder_id)

        return {
            "release_id": release_id,
            "quarantine_item_id": item_id,
            "start_mm": start_mm,
            "end_mm": end_mm,
            "length_mm": end_mm - start_mm,
            "inspector": inspector,
            "created_at": now,
            "roll": get_roll(conn, roll_id),
            "remainder_items": [
                _quarantine_item_json(conn, rid) for rid in remainder_items
            ],
        }


# --------------------------------------------------------------------------
# production work orders
# --------------------------------------------------------------------------

RESERVED = "reserved"
BLOCKED = "blocked"
SHORT = "short"
PICKED = "picked"
CANCELLED = "cancelled"

WORK_ORDER_STATUSES = (RESERVED, PICKED, CANCELLED)
MAX_WORK_ORDER_ITEMS = 12


def _short_item_nos(conn: sqlite3.Connection, work_order_id: int) -> list[int]:
    """Items marked material-short by a posted stocktake, in item order."""
    rows = conn.execute(
        """
        SELECT item_no FROM work_order_short_items
         WHERE work_order_id = ?
         ORDER BY item_no
        """,
        (work_order_id,),
    ).fetchall()
    return [int(r["item_no"]) for r in rows]


def _normalize_work_order_no(work_order_no: object) -> str:
    if isinstance(work_order_no, bool):
        raise DomainError("work_order_no must be a non-empty string or integer")
    if isinstance(work_order_no, int):
        return str(work_order_no)
    if not isinstance(work_order_no, str) or not work_order_no.strip():
        raise DomainError("work_order_no must be a non-empty string")
    return work_order_no.strip()


def _validate_work_order_items(items: object) -> list[int]:
    if not isinstance(items, (list, tuple)):
        raise DomainError("items must be a list of positive integer lengths")
    if not 1 <= len(items) <= MAX_WORK_ORDER_ITEMS:
        raise DomainError(
            f"a work order must contain between 1 and {MAX_WORK_ORDER_ITEMS} items"
        )
    lengths: list[int] = []
    for item in items:
        if isinstance(item, dict):
            value = item.get("length_mm")
        else:
            value = item
        if not _is_int(value) or value <= 0:
            raise DomainError("every item length must be a positive integer")
        lengths.append(int(value))
    return lengths


def _free_gaps(blocks: list[tuple[int, int]], length_mm: int) -> list[tuple[int, int]]:
    """Complement of the merged blocked intervals inside ``[0, length_mm)``."""
    gaps: list[tuple[int, int]] = []
    cursor = 0
    for lo, hi in blocks:
        if hi <= cursor:
            continue
        if lo > cursor:
            gaps.append((cursor, lo))
        cursor = max(cursor, hi)
    if cursor < length_mm:
        gaps.append((cursor, length_mm))
    return gaps


def _plan_reservation(
    conn: sqlite3.Connection,
    lengths: list[int],
    exclude_work_order_id: int | None = None,
    exclude_reservation_ids: Iterable[int] | None = None,
) -> list[tuple[int, int, int, int]] | None:
    """Find the lexicographically smallest complete reservation.

    Each item gets one contiguous, defect-free span of a single in-stock roll.
    Spans of this order and of every other live work order stay disjoint.

    Inside a free gap the smallest possible start is the current gap start.
    Placing an item there leaves the rest of the gap as one contiguous suffix
    of the same remaining capacity, which can serve every later item any
    other placement in that gap could; so trying only gap starts loses
    nothing and gives the smallest start.  The search backtracks over rolls
    and gaps, so a first choice is never mistaken for a shortage.

    Which later items fit depends only on the multiset of remaining gap
    capacities, not on which roll a gap belongs to.  Memoising infeasible
    states on that key keeps the complete search cheap even for twelve items.
    Candidate order is roll number, then start, then item order, so the first
    complete assignment reached is the required lexicographic minimum.

    ``exclude_reservation_ids`` lets targeted re-papering release specific
    reservation fragments while every other reservation stays blocked.
    """
    excluded_ids = list(exclude_reservation_ids or [])
    roll_rows = conn.execute(
        "SELECT id, length_mm FROM rolls WHERE status = 'in_stock' ORDER BY id"
    ).fetchall()
    gaps: list[dict] = []
    for row in roll_rows:
        roll_id = int(row["id"])
        pieces = _load_pieces(conn, roll_id)
        blocks = _merge_blocks(
            _defect_stock_blocks(conn, pieces)
            + _reserved_stock_blocks(
                conn,
                roll_id,
                exclude_work_order_id=exclude_work_order_id,
                exclude_reservation_ids=excluded_ids,
            )
        )
        for lo, hi in _free_gaps(blocks, int(row["length_mm"])):
            gaps.append({"roll_id": roll_id, "lo": lo, "hi": hi, "used": 0})

    count = len(lengths)
    chosen: list[tuple[int, int, int, int]] = []
    remaining_sums = [0] * (count + 1)
    for i in range(count - 1, -1, -1):
        remaining_sums[i] = remaining_sums[i + 1] + lengths[i]
    infeasible: dict[tuple[int, tuple[int, ...]], bool] = {}

    def capacity(gap: dict) -> int:
        return gap["hi"] - gap["lo"] - gap["used"]

    def search(index: int) -> bool:
        if index == count:
            return True
        if remaining_sums[index] > sum(capacity(g) for g in gaps):
            return False
        key = (index, tuple(sorted(capacity(g) for g in gaps)))
        if key in infeasible:
            return False
        need = lengths[index]
        for gap in gaps:
            if capacity(gap) < need:
                continue
            start = gap["lo"] + gap["used"]
            gap["used"] += need
            chosen.append((gap["roll_id"], start, start + need, index))
            if search(index + 1):
                return True
            chosen.pop()
            gap["used"] -= need
        infeasible[key] = True
        return False

    if not search(0):
        return None
    return list(chosen)


def _insert_reservation(
    conn: sqlite3.Connection,
    work_order_id: int,
    plan: list[tuple[int, int, int, int]],
    rolls_by_id: dict[int, tuple[Piece, ...]],
) -> None:
    rows: list[tuple[int, int, int, int, int, int]] = []
    for roll_id, start, end, index in plan:
        pieces = rolls_by_id[roll_id]
        amounts = _project(pieces, start, end)
        if sum(a.length_mm for a in amounts) != end - start:
            raise Conflict("internal error: reservation interval is not covered")
        for seq, amount in enumerate(amounts):
            rows.append(
                (
                    work_order_id,
                    index + 1,
                    seq,
                    amount.origin_roll_id,
                    amount.origin_start_mm,
                    amount.length_mm,
                )
            )
    if not rows:
        raise Conflict("internal error: a work-order item has no material")
    conn.executemany(
        """
        INSERT INTO work_order_reservations(
            work_order_id, item_no, seq, origin_roll_id, origin_start_mm, length_mm)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def _insert_item_reservation(
    conn: sqlite3.Connection,
    work_order_id: int,
    item_no: int,
    plan: list[tuple[int, int, int, int]],
    rolls_by_id: dict[int, tuple[Piece, ...]],
) -> None:
    """Insert one item's planned span (the plan's own index is ignored)."""
    rows: list[tuple[int, int, int, int, int, int]] = []
    for roll_id, start, end, _index in plan:
        pieces = rolls_by_id[roll_id]
        amounts = _project(pieces, start, end)
        if sum(a.length_mm for a in amounts) != end - start:
            raise Conflict("internal error: reservation interval is not covered")
        for seq, amount in enumerate(amounts):
            rows.append(
                (
                    work_order_id,
                    item_no,
                    seq,
                    amount.origin_roll_id,
                    amount.origin_start_mm,
                    amount.length_mm,
                )
            )
    if not rows:
        raise Conflict("internal error: a work-order item has no material")
    conn.executemany(
        """
        INSERT INTO work_order_reservations(
            work_order_id, item_no, seq, origin_roll_id, origin_start_mm, length_mm)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def _roll_pieces_snapshot(conn: sqlite3.Connection) -> dict[int, tuple[Piece, ...]]:
    rows = conn.execute(
        "SELECT id FROM rolls WHERE status = 'in_stock' ORDER BY id"
    ).fetchall()
    return {int(r["id"]): _load_pieces(conn, int(r["id"])) for r in rows}


def create_work_order(
    conn: sqlite3.Connection,
    work_order_no: object,
    items: object,
) -> dict:
    """Create and reserve one work order for the whole order at once.

    Either every item is reserved, or nothing is written at all.
    """
    number = _normalize_work_order_no(work_order_no)
    lengths = _validate_work_order_items(items)

    with write_tx(conn):
        existing = conn.execute(
            "SELECT id FROM work_orders WHERE work_order_no = ?", (number,)
        ).fetchone()
        if existing is not None:
            raise Conflict(f"work order {number!r} already exists")

        plan = _plan_reservation(conn, lengths)
        if plan is None:
            raise Conflict(
                "stock cannot supply the whole work order; "
                "no partial reservation was made"
            )

        event_id = record_event(conn, "create_work_order")
        now = utcnow()
        cur = conn.execute(
            """
            INSERT INTO work_orders(work_order_no, status, created_at,
                                    updated_at, event_id)
            VALUES (?, 'reserved', ?, ?, ?)
            """,
            (number, now, now, event_id),
        )
        work_order_id = int(cur.lastrowid)
        conn.executemany(
            """
            INSERT INTO work_order_items(work_order_id, item_no, length_mm)
            VALUES (?, ?, ?)
            """,
            [(work_order_id, i + 1, length) for i, length in enumerate(lengths)],
        )
        _insert_reservation(
            conn, work_order_id, plan, _roll_pieces_snapshot(conn)
        )
        return work_order_json(conn, number)


def _work_order_row(conn: sqlite3.Connection, number: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM work_orders WHERE work_order_no = ?", (number,)
    ).fetchone()
    if row is None:
        raise NotFound(f"work order {number!r} does not exist")
    return row


def _work_order_item_lengths(
    conn: sqlite3.Connection, work_order_id: int
) -> list[int]:
    rows = conn.execute(
        "SELECT item_no, length_mm FROM work_order_items "
        "WHERE work_order_id = ? ORDER BY item_no",
        (work_order_id,),
    ).fetchall()
    return [int(r["length_mm"]) for r in rows]


def _reservation_fragment_rows(
    conn: sqlite3.Connection, work_order_id: int
) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT item_no, seq, origin_roll_id, origin_start_mm, length_mm
          FROM work_order_reservations
         WHERE work_order_id = ?
         ORDER BY item_no, seq
        """,
        (work_order_id,),
    ).fetchall()


def _locate_item_from_fragments(
    conn: sqlite3.Connection,
    item_no: int,
    fragments: list[sqlite3.Row],
    length_mm: int,
) -> dict:
    """Find a reserved item's current stock roll and interval.

    Reservations are recorded as origin fragments, so they survive cutting
    outside the span, joining, and ordinary picking of neighbouring paper.
    The fragments of one item are contiguous; the piece(s) that currently
    carry them must all be in one in-stock roll.
    """
    spans: list[tuple[int, int]] = []
    roll_ids: set[int] = set()
    covered = 0
    for fragment in fragments:
        origin_start = int(fragment["origin_start_mm"])
        fragment_end = origin_start + int(fragment["length_mm"])
        rows = conn.execute(
            """
            SELECT p.roll_id AS roll_id, p.position_mm AS position_mm,
                   p.origin_start_mm AS piece_origin_start,
                   p.length_mm AS piece_length
              FROM pieces AS p
              JOIN rolls AS r ON r.id = p.roll_id AND r.status = 'in_stock'
             WHERE p.origin_roll_id = ?
               AND p.origin_start_mm < ?
               AND p.origin_start_mm + p.length_mm > ?
             ORDER BY p.roll_id, p.position_mm
            """,
            (int(fragment["origin_roll_id"]), fragment_end, origin_start),
        ).fetchall()
        if not rows:
            raise Conflict(
                f"reserved material of item {item_no} is no longer in stock"
            )
        for row in rows:
            piece_start = int(row["piece_origin_start"])
            piece_end = piece_start + int(row["piece_length"])
            lo = max(origin_start, piece_start)
            hi = min(fragment_end, piece_end)
            if hi <= lo:
                continue
            base = int(row["position_mm"]) - piece_start
            spans.append((base + lo, base + hi))
            roll_ids.add(int(row["roll_id"]))
            covered += hi - lo

    if covered != length_mm:
        raise Conflict(
            f"reserved material of item {item_no} is not wholly present in stock"
        )
    if len(roll_ids) != 1:
        raise Conflict(
            f"reserved material of item {item_no} is spread over several rolls"
        )
    spans.sort()
    merged: list[tuple[int, int]] = []
    for lo, hi in spans:
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    if len(merged) != 1 or merged[0][1] - merged[0][0] != length_mm:
        raise Conflict(
            f"reserved material of item {item_no} is no longer one contiguous span"
        )
    start, end = merged[0]
    return {
        "item_no": item_no,
        "length_mm": length_mm,
        "roll_id": next(iter(roll_ids)),
        "start_mm": start,
        "end_mm": end,
        "fragments": [
            {
                "seq": seq,
                "origin_roll_id": int(f["origin_roll_id"]),
                "origin_start_mm": int(f["origin_start_mm"]),
                "length_mm": int(f["length_mm"]),
            }
            for seq, f in enumerate(fragments)
        ],
    }


def _locate_work_order_items(
    conn: sqlite3.Connection, work_order_id: int
) -> list[dict]:
    lengths = _work_order_item_lengths(conn, work_order_id)
    fragments = _reservation_fragment_rows(conn, work_order_id)
    by_item: dict[int, list[sqlite3.Row]] = {}
    for fragment in fragments:
        by_item.setdefault(int(fragment["item_no"]), []).append(fragment)
    located: list[dict] = []
    for index, length in enumerate(lengths):
        item_no = index + 1
        item_fragments = by_item.get(item_no)
        if not item_fragments:
            # Material-short items have their reservation removed until they
            # are re-papered; the caller renders them without a location.
            continue
        located.append(
            _locate_item_from_fragments(
                conn, item_no, list(item_fragments), length
            )
        )
    return located


def _blocking_defects(
    conn: sqlite3.Connection, work_order_id: int
) -> list[dict]:
    """Active defects that currently overlap a live reservation."""
    rows = conn.execute(
        """
        SELECT wr.item_no          AS item_no,
               wr.origin_roll_id   AS origin_roll_id,
               wr.origin_start_mm  AS fragment_start,
               wr.length_mm        AS fragment_length,
               d.id                AS defect_id,
               d.start_mm          AS defect_start,
               d.end_mm            AS defect_end
          FROM work_order_reservations AS wr
          JOIN work_orders AS wo
            ON wo.id = wr.work_order_id AND wo.status = 'reserved'
          JOIN defects AS d
            ON d.origin_roll_id = wr.origin_roll_id
           AND d.active = 1
           AND d.start_mm < wr.origin_start_mm + wr.length_mm
           AND d.end_mm   > wr.origin_start_mm
         WHERE wr.work_order_id = ?
         ORDER BY wr.item_no, d.id, wr.seq
        """,
        (work_order_id,),
    ).fetchall()
    hits: dict[tuple[int, int], dict] = {}
    for row in rows:
        item_no = int(row["item_no"])
        defect_id = int(row["defect_id"])
        fragment_start = int(row["fragment_start"])
        fragment_end = fragment_start + int(row["fragment_length"])
        origin_lo = max(fragment_start, int(row["defect_start"]))
        origin_hi = min(fragment_end, int(row["defect_end"]))
        if origin_hi <= origin_lo:
            continue
        key = (item_no, defect_id)
        existing = hits.get(key)
        if existing is None:
            hits[key] = {
                "item_no": item_no,
                "defect_id": defect_id,
                "origin_roll_id": int(row["origin_roll_id"]),
                "defect_start_mm": int(row["defect_start"]),
                "defect_end_mm": int(row["defect_end"]),
                "overlap_origin_start_mm": origin_lo,
                "overlap_origin_end_mm": origin_hi,
            }
        else:
            existing["overlap_origin_start_mm"] = min(
                existing["overlap_origin_start_mm"], origin_lo
            )
            existing["overlap_origin_end_mm"] = max(
                existing["overlap_origin_end_mm"], origin_hi
            )
    return list(hits.values())


def _handover_json(
    conn: sqlite3.Connection, work_order_id: int
) -> list[dict]:
    rows = conn.execute(
        """
        SELECT h.item_no, h.pick_id, p.source_roll_id, p.start_mm, p.length_mm
          FROM work_order_handovers AS h
          JOIN picks AS p ON p.id = h.pick_id
         WHERE h.work_order_id = ?
         ORDER BY h.item_no
        """,
        (work_order_id,),
    ).fetchall()
    result: list[dict] = []
    for row in rows:
        pick_id = int(row["pick_id"])
        fragments = conn.execute(
            """
            SELECT seq, origin_roll_id, origin_start_mm, length_mm
              FROM pick_fragments WHERE pick_id = ? ORDER BY seq
            """,
            (pick_id,),
        ).fetchall()
        remainders = conn.execute(
            "SELECT roll_id, part FROM pick_remainders "
            "WHERE pick_id = ? ORDER BY id",
            (pick_id,),
        ).fetchall()
        result.append(
            {
                "item_no": int(row["item_no"]),
                "pick_id": pick_id,
                "source_roll_id": int(row["source_roll_id"]),
                "start_mm": int(row["start_mm"]),
                "end_mm": int(row["start_mm"]) + int(row["length_mm"]),
                "length_mm": int(row["length_mm"]),
                "customer_id": None,
                "fragments": [
                    {
                        "seq": int(f["seq"]),
                        "origin_roll_id": int(f["origin_roll_id"]),
                        "origin_start_mm": int(f["origin_start_mm"]),
                        "length_mm": int(f["length_mm"]),
                    }
                    for f in fragments
                ],
                "remainder_roll_ids": [int(r["roll_id"]) for r in remainders],
                "remainder_parts": [r["part"] for r in remainders],
            }
        )
    return result


def work_order_json(conn: sqlite3.Connection, number: object) -> dict:
    """Return the work order's state, locations and blocking defects.

    ``blocked`` is derived from the currently active defects, so revoking a
    defect makes a still-valid reservation pickable again without any write.
    ``short`` is derived from the stocktake shortage table: material-short
    items stay unpickable even after the related defects are revoked, until
    targeted re-papering replaces the lost paper or the order is cancelled.
    """
    normalized = _normalize_work_order_no(number)
    row = _work_order_row(conn, normalized)
    work_order_id = int(row["id"])
    stored_status = str(row["status"])
    lengths = _work_order_item_lengths(conn, work_order_id)
    short_items = (
        _short_item_nos(conn, work_order_id)
        if stored_status == RESERVED
        else []
    )

    hits = (
        _blocking_defects(conn, work_order_id)
        if stored_status == RESERVED
        else []
    )
    if short_items:
        status = SHORT
    elif hits:
        status = BLOCKED
    else:
        status = stored_status
    blocked_by_item: dict[int, list[dict]] = {}
    for hit in hits:
        blocked_by_item.setdefault(int(hit["item_no"]), []).append(hit)

    result: dict = {
        "work_order_no": normalized,
        "work_order_id": work_order_id,
        "status": status,
        "stored_status": stored_status,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "picked_at": row["picked_at"],
        "cancelled_at": row["cancelled_at"],
        "event_id": int(row["event_id"]),
        "item_count": len(lengths),
        "short_item_nos": short_items,
    }

    if stored_status == RESERVED:
        # Material-short items have no live reservation until re-papering, so
        # locate only the items that still hold paper.
        short_set = set(short_items)
        lengths_by_item = {i + 1: length for i, length in enumerate(lengths)}
        located = _locate_work_order_items(conn, work_order_id)
        located_by_item = {item["item_no"]: item for item in located}
        items = []
        for item_no, item_length in lengths_by_item.items():
            item_hits = blocked_by_item.get(item_no, [])
            is_short = item_no in short_set
            item = located_by_item.get(item_no)
            if item is None:
                # A short item: its paper was written off and released.
                items.append(
                    {
                        "item_no": item_no,
                        "length_mm": item_length,
                        "roll_id": None,
                        "start_mm": None,
                        "end_mm": None,
                        "blocked": bool(item_hits),
                        "blocking_defects": item_hits,
                        "short": is_short,
                        "fragments": [],
                    }
                )
            else:
                items.append(
                    {
                        "item_no": item_no,
                        "length_mm": item["length_mm"],
                        "roll_id": item["roll_id"],
                        "start_mm": item["start_mm"],
                        "end_mm": item["end_mm"],
                        "blocked": bool(item_hits),
                        "blocking_defects": item_hits,
                        "short": is_short,
                        "fragments": item["fragments"],
                    }
                )
        result["items"] = items
        result["blocked"] = bool(hits)
        result["short"] = bool(short_items)
        result["handovers"] = []
    elif stored_status == PICKED:
        result["items"] = [
            {"item_no": i + 1, "length_mm": length}
            for i, length in enumerate(lengths)
        ]
        result["blocked"] = False
        result["short"] = False
        result["handovers"] = _handover_json(conn, work_order_id)
    else:  # cancelled
        result["items"] = [
            {"item_no": i + 1, "length_mm": length}
            for i, length in enumerate(lengths)
        ]
        result["blocked"] = False
        result["short"] = False
        result["handovers"] = []
    return result


def list_work_orders(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT work_order_no FROM work_orders ORDER BY id"
    ).fetchall()
    return [work_order_json(conn, r["work_order_no"]) for r in rows]


def get_work_order(conn: sqlite3.Connection, number: object) -> dict:
    return work_order_json(conn, number)


def cancel_work_order(conn: sqlite3.Connection, number: object) -> dict:
    """Cancel a work order that has not been picked out, releasing all items."""
    normalized = _normalize_work_order_no(number)
    with write_tx(conn):
        row = _work_order_row(conn, normalized)
        status = str(row["status"])
        if status == PICKED:
            raise Conflict(
                f"work order {normalized!r} has already been picked out"
            )
        if status == CANCELLED:
            raise Conflict(f"work order {normalized!r} is already cancelled")
        record_event(conn, "cancel_work_order")
        now = utcnow()
        work_order_id = int(row["id"])
        conn.execute(
            "DELETE FROM work_order_reservations WHERE work_order_id = ?",
            (work_order_id,),
        )
        conn.execute(
            "DELETE FROM work_order_short_items WHERE work_order_id = ?",
            (work_order_id,),
        )
        conn.execute(
            """
            UPDATE work_orders
               SET status = 'cancelled', cancelled_at = ?, updated_at = ?
             WHERE id = ?
            """,
            (now, now, work_order_id),
        )
        return work_order_json(conn, normalized)


def re_reserve_work_order(
    conn: sqlite3.Connection, number: object
) -> dict:
    """Re-paper a blocked or material-short order.

    * An order with no short items behaves exactly as before: the whole order
      may reuse its own current paper and the old reservation is replaced only
      when the whole order can be planned again.
    * An order with material-short items keeps every still-valid reservation
      (its healthy items are not touched at all) and looks for replacement
      paper only for the short items, under the same selection rules as
      ordinary planning.  A short item's replacement must come from the same
      origin roll as the lost material, so material identity is preserved.
      If any short item cannot be re-papered in one pass, nothing changes.

    Active-defect blocks are judged against the resulting reservations, so a
    blocking defect still shows the order as blocked after a successful
    re-papering until it is revoked.
    """
    normalized = _normalize_work_order_no(number)
    with write_tx(conn):
        row = _work_order_row(conn, normalized)
        status = str(row["status"])
        if status != RESERVED:
            raise Conflict(
                f"work order {normalized!r} is {status}; only a live "
                "reservation can be re-reserved"
            )
        work_order_id = int(row["id"])
        lengths = _work_order_item_lengths(conn, work_order_id)
        short_items = _short_item_nos(conn, work_order_id)

        if not short_items:
            plan = _plan_reservation(
                conn, lengths, exclude_work_order_id=work_order_id
            )
            if plan is None:
                raise Conflict(
                    "stock cannot supply the whole work order again; "
                    "the existing reservation was kept"
                )
            record_event(conn, "re_reserve_work_order")
            now = utcnow()
            conn.execute(
                "DELETE FROM work_order_reservations WHERE work_order_id = ?",
                (work_order_id,),
            )
            _insert_reservation(
                conn, work_order_id, plan, _roll_pieces_snapshot(conn)
            )
            conn.execute(
                "UPDATE work_orders SET updated_at = ? WHERE id = ?",
                (now, work_order_id),
            )
            return work_order_json(conn, normalized)

        # Targeted re-papering.  Release only the short items' fragments;
        # every healthy item of this order stays reserved and remains blocked
        # for the planner, as do all reservations of every other order.
        short_set = set(short_items)
        released_ids: list[int] = []
        fragment_rows = conn.execute(
            """
            SELECT id, item_no, seq, origin_roll_id, origin_start_mm, length_mm
              FROM work_order_reservations
             WHERE work_order_id = ?
             ORDER BY item_no, seq
            """,
            (work_order_id,),
        ).fetchall()
        for fr in fragment_rows:
            if int(fr["item_no"]) in short_set:
                released_ids.append(int(fr["id"]))
        short_lengths = [lengths[item_no - 1] for item_no in short_items]

        # One planning pass for every short item under the ordinary selection
        # rules; any failure leaves the whole reservation exactly as it was.
        plan = _plan_reservation(
            conn,
            short_lengths,
            exclude_reservation_ids=released_ids,
        )
        if plan is None:
            raise Conflict(
                "stock cannot re-paper the short item(s) under the current "
                "selection rules; the existing reservation was kept"
            )

        record_event(conn, "re_reserve_work_order")
        now = utcnow()
        snapshots = _roll_pieces_snapshot(conn)
        for item_no, (roll_id, start, end, index) in zip(short_items, plan):
            conn.execute(
                """
                DELETE FROM work_order_reservations
                 WHERE work_order_id = ? AND item_no = ?
                """,
                (work_order_id, item_no),
            )
            _insert_item_reservation(
                conn, work_order_id, item_no, [(roll_id, start, end, 0)], snapshots
            )
            conn.execute(
                "DELETE FROM work_order_short_items "
                "WHERE work_order_id = ? AND item_no = ?",
                (work_order_id, item_no),
            )
        conn.execute(
            "UPDATE work_orders SET updated_at = ? WHERE id = ?",
            (now, work_order_id),
        )
        return work_order_json(conn, normalized)


def pick_work_order(
    conn: sqlite3.Connection, number: object
) -> dict:
    """Pick the whole order's reservation in one atomic hand-over.

    If any item is blocked by an active defect, no item is picked.  Every item
    becomes an ordinary internal pick (no customer binding), so the hand-over
    cannot be repeated and the remainders stay in normal stock, carrying other
    work orders' reservations.
    """
    normalized = _normalize_work_order_no(number)
    with write_tx(conn):
        row = _work_order_row(conn, normalized)
        status = str(row["status"])
        if status == PICKED:
            raise Conflict(
                f"work order {normalized!r} has already been picked out; "
                "a work-order hand-over cannot be repeated"
            )
        if status == CANCELLED:
            raise Conflict(f"work order {normalized!r} is cancelled")
        work_order_id = int(row["id"])

        short_items = _short_item_nos(conn, work_order_id)
        if short_items:
            raise Conflict(
                "work order has material-short items and cannot be picked out: "
                f"item(s) {', '.join(str(i) for i in short_items)}; "
                "re-paper them with re-reserve first"
            )

        hits = _blocking_defects(conn, work_order_id)
        if hits:
            raise Conflict(
                "work order is blocked by active defects; no item was picked: "
                + ", ".join(
                    f"item {h['item_no']} defect {h['defect_id']}" for h in hits
                )
            )
        # Locate every item before touching anything: a missing or split
        # reservation must fail the whole order cleanly.
        located = _locate_work_order_items(conn, work_order_id)

        event_id = record_event(conn, "pick_work_order")
        now = utcnow()
        handovers: list[dict] = []
        for item in located:
            # Re-locate after earlier items of this order were picked; the
            # same physical span may now sit in a fresh remainder roll.
            fragment_rows = [
                r
                for r in _reservation_fragment_rows(conn, work_order_id)
                if int(r["item_no"]) == item["item_no"]
            ]
            current = _locate_item_from_fragments(
                conn, item["item_no"], fragment_rows, item["length_mm"]
            )
            stock_row, pieces = _require_stock_roll(conn, current["roll_id"])
            result = _execute_pick(
                conn,
                source_roll_id=current["roll_id"],
                source_length=int(stock_row["length_mm"]),
                pieces=pieces,
                start_mm=current["start_mm"],
                length_mm=item["length_mm"],
                inspector=None,
                customer_id=None,
                now=now,
                event_id=event_id,
            )
            conn.execute(
                """
                INSERT INTO work_order_handovers(
                    work_order_id, item_no, pick_id, created_at, event_id)
                VALUES (?, ?, ?, ?, ?)
                """,
                (work_order_id, item["item_no"], result["pick_id"], now,
                 event_id),
            )
            handovers.append(
                {
                    "item_no": item["item_no"],
                    "pick_id": result["pick_id"],
                    "source_roll_id": result["source_roll_id"],
                    "start_mm": result["start_mm"],
                    "end_mm": result["end_mm"],
                    "length_mm": result["length_mm"],
                    "customer_id": None,
                    "fragments": result["fragments"],
                    "remainders": result["remainders"],
                }
            )

        conn.execute(
            "DELETE FROM work_order_reservations WHERE work_order_id = ?",
            (work_order_id,),
        )
        conn.execute(
            """
            UPDATE work_orders
               SET status = 'picked', picked_at = ?, updated_at = ?
             WHERE id = ?
            """,
            (now, now, work_order_id),
        )

        return {
            "work_order_no": normalized,
            "work_order_id": work_order_id,
            "status": PICKED,
            "event_id": event_id,
            "picked_at": now,
            "handovers": handovers,
        }


def _reservation_item_intervals_in_roll(
    conn: sqlite3.Connection, roll_id: int
) -> list[tuple[int, int]]:
    """Each live reserved item's span as seen in this stock roll.

    Fragments of one item are coalesced into one span; spans of different
    items are kept separate, so a cut exactly between two items is allowed
    while a cut inside any item is not.
    """
    rows = conn.execute(
        """
        SELECT wr.work_order_id AS work_order_id,
               wr.item_no        AS item_no,
               p.position_mm     AS position_mm,
               p.origin_start_mm AS piece_origin_start,
               p.length_mm       AS piece_length,
               wr.origin_start_mm AS fragment_start,
               wr.length_mm      AS fragment_length
          FROM work_order_reservations AS wr
          JOIN work_orders AS wo
            ON wo.id = wr.work_order_id AND wo.status = 'reserved'
          JOIN pieces AS p
            ON p.roll_id = ?
           AND p.origin_roll_id = wr.origin_roll_id
           AND p.origin_start_mm < wr.origin_start_mm + wr.length_mm
           AND p.origin_start_mm + p.length_mm > wr.origin_start_mm
         ORDER BY wr.work_order_id, wr.item_no, p.position_mm
        """,
        (roll_id,),
    ).fetchall()
    spans_by_item: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for row in rows:
        piece_start = int(row["piece_origin_start"])
        piece_end = piece_start + int(row["piece_length"])
        fragment_start = int(row["fragment_start"])
        fragment_end = fragment_start + int(row["fragment_length"])
        lo = max(fragment_start, piece_start)
        hi = min(fragment_end, piece_end)
        if hi <= lo:
            continue
        base = int(row["position_mm"]) - piece_start
        key = (int(row["work_order_id"]), int(row["item_no"]))
        spans_by_item.setdefault(key, []).append((base + lo, base + hi))

    intervals: list[tuple[int, int]] = []
    for spans in spans_by_item.values():
        merged = _merge_blocks(spans)
        intervals.extend(merged)
    return intervals


def _forbid_cuts_inside_reservations(
    conn: sqlite3.Connection, roll_id: int, cuts: list[int]
) -> None:
    intervals = _reservation_item_intervals_in_roll(conn, roll_id)
    offset = 0
    for cut in cuts[:-1]:
        offset += cut
        for lo, hi in intervals:
            if lo < offset < hi:
                raise Conflict(
                    f"cut at {offset} mm falls inside a work-order reservation "
                    f"[{lo}, {hi}) on roll {roll_id}"
                )


# --------------------------------------------------------------------------
# stocktakes (inventory count / write-off)
# --------------------------------------------------------------------------

STOCKTAKE_OPEN = "open"
STOCKTAKE_POSTED = "posted"


def _normalize_stocktake_no(stocktake_no: object) -> str:
    if isinstance(stocktake_no, bool):
        raise DomainError("stocktake_no must be a non-empty string or integer")
    if isinstance(stocktake_no, int):
        return str(stocktake_no)
    if not isinstance(stocktake_no, str) or not stocktake_no.strip():
        raise DomainError("stocktake_no must be a non-empty string")
    return stocktake_no.strip()


def _merge_origin_amounts(
    amounts: Iterable[tuple[int, int, int]],
) -> list[tuple[int, int, int]]:
    """Merge overlapping/adjacent ``(origin_id, origin_start, length)`` rows.

    Two rows are joined only when they belong to the same origin and touch.
    """
    ordered = sorted(amounts, key=lambda a: (a[0], a[1]))
    merged: list[list[int]] = []
    for origin_id, origin_start, length in ordered:
        origin_end = origin_start + length
        if (
            merged
            and merged[-1][0] == origin_id
            and merged[-1][1] + merged[-1][2] >= origin_start
        ):
            merged[-1][2] = max(merged[-1][1] + merged[-1][2], origin_end) - merged[-1][1]
            continue
        merged.append([origin_id, origin_start, length])
    return [
        (origin_id, origin_start, length)
        for origin_id, origin_start, length in merged
    ]


def open_stocktake(
    conn: sqlite3.Connection, stocktake_no: object, roll_ids: object
) -> dict:
    """Open a stocktake and snapshot the chosen in-stock rolls as its baseline.

    The same stocktake number opens at most once.  The warehouse keeps running
    afterwards; the snapshot stores each roll's pieces and provenance in its
    own coordinates, so later cuts and joins never invalidate the baseline.
    """
    number = _normalize_stocktake_no(stocktake_no)
    if not isinstance(roll_ids, (list, tuple)) or not roll_ids:
        raise DomainError("roll_ids must be a non-empty list of roll numbers")
    ids = list(roll_ids)
    if any(not _is_int(rid) for rid in ids):
        raise DomainError("roll numbers must be integers")
    if len(set(ids)) != len(ids):
        raise DomainError("a roll can appear only once in a stocktake baseline")

    with write_tx(conn):
        existing = conn.execute(
            "SELECT id FROM stocktakes WHERE stocktake_no = ?", (number,)
        ).fetchone()
        if existing is not None:
            raise Conflict(f"stocktake {number!r} already exists")
        # Validate every roll before writing anything.
        loaded = [_require_stock_roll(conn, rid) for rid in ids]

        opened_event_id = record_event(conn, "open_stocktake")
        now = utcnow()
        cur = conn.execute(
            """
            INSERT INTO stocktakes(stocktake_no, status, opened_event_id,
                                   created_at)
            VALUES (?, 'open', ?, ?)
            """,
            (number, opened_event_id, now),
        )
        stocktake_id = int(cur.lastrowid)
        baseline: list[dict] = []
        for seq, (rid, (row, pieces)) in enumerate(zip(ids, loaded)):
            br = conn.execute(
                """
                INSERT INTO stocktake_baseline_rolls(
                    stocktake_id, roll_id, seq, length_mm)
                VALUES (?, ?, ?, ?)
                """,
                (stocktake_id, rid, seq, int(row["length_mm"])),
            )
            baseline_roll_id = int(br.lastrowid)
            for piece in pieces:
                conn.execute(
                    """
                    INSERT INTO stocktake_baseline_pieces(
                        baseline_roll_id, seq, position_mm, origin_roll_id,
                        origin_start_mm, length_mm)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        baseline_roll_id,
                        piece.seq,
                        piece.position_mm,
                        piece.origin_roll_id,
                        piece.origin_start_mm,
                        piece.length_mm,
                    ),
                )
            baseline.append(
                {
                    "baseline_roll_id": baseline_roll_id,
                    "roll_id": rid,
                    "seq": seq,
                    "length_mm": int(row["length_mm"]),
                    "pieces": [
                        {
                            "seq": p.seq,
                            "position_mm": p.position_mm,
                            "position_end_mm": p.position_end_mm,
                            "origin_roll_id": p.origin_roll_id,
                            "origin_start_mm": p.origin_start_mm,
                            "origin_end_mm": p.origin_end_mm,
                            "length_mm": p.length_mm,
                        }
                        for p in pieces
                    ],
                }
            )
        return {
            "stocktake_id": stocktake_id,
            "stocktake_no": number,
            "status": STOCKTAKE_OPEN,
            "opened_event_id": opened_event_id,
            "created_at": now,
            "baseline": baseline,
        }


def _stocktake_row(conn: sqlite3.Connection, number: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM stocktakes WHERE stocktake_no = ?", (number,)
    ).fetchone()
    if row is None:
        raise NotFound(f"stocktake {number!r} does not exist")
    return row


def _baseline_map(conn: sqlite3.Connection, stocktake_id: int) -> dict[int, dict]:
    rows = conn.execute(
        """
        SELECT br.id AS baseline_roll_id, br.roll_id AS roll_id, br.seq AS seq,
               br.length_mm AS length_mm
          FROM stocktake_baseline_rolls AS br
         WHERE br.stocktake_id = ?
         ORDER BY br.seq
        """,
        (stocktake_id,),
    ).fetchall()
    result: dict[int, dict] = {}
    for row in rows:
        piece_rows = conn.execute(
            """
            SELECT seq, position_mm, origin_roll_id, origin_start_mm, length_mm
              FROM stocktake_baseline_pieces
             WHERE baseline_roll_id = ?
             ORDER BY seq
            """,
            (int(row["baseline_roll_id"]),),
        ).fetchall()
        pieces = tuple(
            Piece(
                seq=int(p["seq"]),
                position_mm=int(p["position_mm"]),
                origin_roll_id=int(p["origin_roll_id"]),
                origin_start_mm=int(p["origin_start_mm"]),
                length_mm=int(p["length_mm"]),
            )
            for p in piece_rows
        )
        result[int(row["roll_id"])] = {
            "baseline_roll_id": int(row["baseline_roll_id"]),
            "roll_id": int(row["roll_id"]),
            "seq": int(row["seq"]),
            "length_mm": int(row["length_mm"]),
            "pieces": pieces,
        }
    return result


def _parse_reports(
    reports: object, baseline: dict[int, dict]
) -> list[tuple[int, int, int]]:
    """Validate raw report rows against the baseline.

    Returns ``(roll_id, start_mm, end_mm)`` rows in baseline coordinates.
    Overlap and order are deliberately accepted; the caller normalises them.
    """
    if not isinstance(reports, (list, tuple)):
        raise DomainError("reports must be a list of seen ranges")
    parsed: list[tuple[int, int, int]] = []
    for index, item in enumerate(reports):
        if not isinstance(item, dict):
            raise DomainError(f"report #{index} must be an object")
        roll_id = item.get("roll_id")
        start_mm = item.get("start_mm")
        end_mm = item.get("end_mm")
        if not _is_int(roll_id) or not _is_int(start_mm) or not _is_int(end_mm):
            raise DomainError(
                f"report #{index}: roll_id, start_mm and end_mm must be integers"
            )
        if start_mm < 0 or end_mm <= start_mm:
            raise DomainError(
                f"report #{index}: expected a non-empty half-open "
                "[start_mm, end_mm)"
            )
        entry = baseline.get(int(roll_id))
        if entry is None:
            raise DomainError(
                f"report #{index}: roll {roll_id} is not part of this stocktake"
            )
        if end_mm > entry["length_mm"]:
            raise DomainError(
                f"report #{index}: range [{start_mm}, {end_mm}) exceeds the "
                f"baseline length {entry['length_mm']} mm of roll {roll_id}"
            )
        parsed.append((int(roll_id), int(start_mm), int(end_mm)))
    return parsed


def _report_fingerprint(
    normalized: dict[int, list[tuple[int, int]]]
) -> str:
    """Canonical form of the seen ranges: per roll, merged, baseline order."""
    parts: list[str] = []
    for roll_id in sorted(normalized):
        for lo, hi in normalized[roll_id]:
            parts.append(f"{roll_id}:{lo}-{hi}")
    return "|".join(parts)


def _baseline_origin_amounts(
    baseline: dict[int, dict],
    intervals_by_roll: dict[int, list[tuple[int, int]]],
) -> list[tuple[int, int, int]]:
    """Project baseline-coordinate intervals onto origin intervals."""
    amounts: list[tuple[int, int, int]] = []
    for roll_id, intervals in intervals_by_roll.items():
        pieces = baseline[roll_id]["pieces"]
        for start_mm, end_mm in intervals:
            for amount in _project(pieces, start_mm, end_mm):
                amounts.append(
                    (
                        amount.origin_roll_id,
                        amount.origin_start_mm,
                        amount.length_mm,
                    )
                )
    return _merge_origin_amounts(amounts)


def _live_origin_amounts(conn: sqlite3.Connection) -> list[tuple[int, int, int]]:
    """Every origin interval currently held in stock, merged."""
    rows = conn.execute(
        """
        SELECT origin_roll_id, origin_start_mm, length_mm
          FROM pieces
         ORDER BY origin_roll_id, origin_start_mm
        """
    ).fetchall()
    return _merge_origin_amounts(
        [
            (int(r["origin_roll_id"]), int(r["origin_start_mm"]), int(r["length_mm"]))
            for r in rows
        ]
    )


def _amount_difference(
    minuend: list[tuple[int, int, int]],
    subtrahend: list[tuple[int, int, int]],
) -> list[tuple[int, int, int]]:
    """Set difference of merged origin-interval lists, keeping origin order."""
    by_origin: dict[int, list[tuple[int, int]]] = {}
    for origin_id, origin_start, length in minuend:
        by_origin.setdefault(origin_id, []).append(
            (origin_start, origin_start + length)
        )
    sub_by_origin: dict[int, list[tuple[int, int]]] = {}
    for origin_id, origin_start, length in subtrahend:
        sub_by_origin.setdefault(origin_id, []).append(
            (origin_start, origin_start + length)
        )
    out: list[tuple[int, int, int]] = []
    for origin_id in sorted(by_origin):
        remaining = list(by_origin[origin_id])
        for sub_lo, sub_hi in sub_by_origin.get(origin_id, []):
            next_remaining: list[tuple[int, int]] = []
            for lo, hi in remaining:
                if sub_hi <= lo or sub_lo >= hi:
                    next_remaining.append((lo, hi))
                else:
                    if lo < sub_lo:
                        next_remaining.append((lo, sub_lo))
                    if sub_hi < hi:
                        next_remaining.append((sub_hi, hi))
            remaining = next_remaining
        for lo, hi in remaining:
            out.append((origin_id, lo, hi - lo))
    return out


def _amount_intersection(
    left: list[tuple[int, int, int]],
    right: list[tuple[int, int, int]],
) -> list[tuple[int, int, int]]:
    right_by_origin: dict[int, list[tuple[int, int]]] = {}
    for origin_id, origin_start, length in right:
        right_by_origin.setdefault(origin_id, []).append(
            (origin_start, origin_start + length)
        )
    out: list[tuple[int, int, int]] = []
    for origin_id, origin_start, length in left:
        lo, hi = origin_start, origin_start + length
        for other_lo, other_hi in right_by_origin.get(origin_id, []):
            inter_lo = max(lo, other_lo)
            inter_hi = min(hi, other_hi)
            if inter_hi > inter_lo:
                out.append((origin_id, inter_lo, inter_hi - inter_lo))
    return _merge_origin_amounts(out)


def _ever_left_amounts(
    conn: sqlite3.Connection, opened_event_id: int
) -> list[tuple[int, int, int]]:
    """Material that left stock at or after this stocktake opened.

    Three audit facts qualify, all of them permanent:

    * an ordinary or work-order pick (even paper later returned through
      quarantine release does not re-enter this count's scope);
    * material currently sitting in quarantine;
    * material an earlier posted stocktake already wrote off.
    """
    rows = conn.execute(
        """
        SELECT pf.origin_roll_id AS origin_roll_id,
               pf.origin_start_mm AS origin_start_mm,
               pf.length_mm AS length_mm
          FROM pick_fragments AS pf
          JOIN picks AS p ON p.id = pf.pick_id
         WHERE p.event_id >= ?
        """,
        (opened_event_id,),
    ).fetchall()
    amounts: list[tuple[int, int, int]] = [
        (int(r["origin_roll_id"]), int(r["origin_start_mm"]), int(r["length_mm"]))
        for r in rows
    ]
    quarantine_rows = conn.execute(
        """
        SELECT origin_roll_id, origin_start_mm, length_mm
          FROM quarantine_pieces
        """
    ).fetchall()
    amounts.extend(
        (
            int(r["origin_roll_id"]),
            int(r["origin_start_mm"]),
            int(r["length_mm"]),
        )
        for r in quarantine_rows
    )
    variance_rows = conn.execute(
        """
        SELECT origin_roll_id, origin_start_mm, length_mm
          FROM stocktake_variances
        """
    ).fetchall()
    amounts.extend(
        (
            int(r["origin_roll_id"]),
            int(r["origin_start_mm"]),
            int(r["length_mm"]),
        )
        for r in variance_rows
    )
    return _merge_origin_amounts(amounts)


def _classify_exits(
    conn: sqlite3.Connection, exited: list[tuple[int, int, int]]
) -> list[dict]:
    """Explain why each baseline fragment is no longer in stock.

    Picked material is attributed to its pick; returned material currently in
    quarantine (including quarantine-restocked paper later sent back again) is
    attributed to the quarantine item.  Anything else is material an earlier
    stocktake already wrote off or that otherwise vanished from stock.
    """
    result: list[dict] = []
    for origin_id, origin_start, length in exited:
        origin_end = origin_start + length
        pick_rows = conn.execute(
            """
            SELECT pf.pick_id AS pick_id,
                   pf.origin_start_mm AS origin_start_mm,
                   pf.length_mm AS length_mm
              FROM pick_fragments AS pf
             WHERE pf.origin_roll_id = ?
               AND pf.origin_start_mm < ?
               AND pf.origin_start_mm + pf.length_mm > ?
             ORDER BY pf.pick_id
            """,
            (origin_id, origin_end, origin_start),
        ).fetchall()
        picks: list[dict] = []
        for row in pick_rows:
            lo = max(origin_start, int(row["origin_start_mm"]))
            hi = min(origin_end, int(row["origin_start_mm"]) + int(row["length_mm"]))
            if hi > lo:
                picks.append(
                    {
                        "pick_id": int(row["pick_id"]),
                        "origin_start_mm": lo,
                        "origin_end_mm": hi,
                        "length_mm": hi - lo,
                    }
                )
        quarantine_rows = conn.execute(
            """
            SELECT qp.item_id AS item_id,
                   qp.origin_start_mm AS origin_start_mm,
                   qp.length_mm AS length_mm
              FROM quarantine_pieces AS qp
             WHERE qp.origin_roll_id = ?
               AND qp.origin_start_mm < ?
               AND qp.origin_start_mm + qp.length_mm > ?
             ORDER BY qp.item_id
            """,
            (origin_id, origin_end, origin_start),
        ).fetchall()
        quarantine: list[dict] = []
        for row in quarantine_rows:
            lo = max(origin_start, int(row["origin_start_mm"]))
            hi = min(origin_end, int(row["origin_start_mm"]) + int(row["length_mm"]))
            if hi > lo:
                quarantine.append(
                    {
                        "quarantine_item_id": int(row["item_id"]),
                        "origin_start_mm": lo,
                        "origin_end_mm": hi,
                        "length_mm": hi - lo,
                    }
                )
        result.append(
            {
                "origin_roll_id": origin_id,
                "origin_start_mm": origin_start,
                "origin_end_mm": origin_end,
                "length_mm": length,
                "picks": picks,
                "quarantine_items": quarantine,
                "reason": (
                    "picked"
                    if picks and not quarantine
                    else "quarantine"
                    if quarantine and not picks
                    else "picked_and_quarantine"
                    if picks
                    else "already_gone"
                ),
            }
        )
    return result


def _consume_and_rewrite_rolls(
    conn: sqlite3.Connection,
    removal: list[tuple[int, int, int]],
    now: str,
) -> dict:
    """Remove the given origin material from the rolls that currently hold it.

    Each touched stock roll is consumed and its surviving pieces become fresh
    numbered rolls: one number per contiguous remainder, in the original
    order and with full provenance.  A gap is never bridged into one roll.
    Removal intervals that span several current rolls are handled per roll.
    """
    removal_by_origin: dict[int, list[tuple[int, int]]] = {}
    for origin_id, origin_start, length in removal:
        removal_by_origin.setdefault(origin_id, []).append(
            (origin_start, origin_start + length)
        )

    candidate_rows = conn.execute(
        """
        SELECT DISTINCT roll_id FROM pieces
         WHERE origin_roll_id IN (%s)
         ORDER BY roll_id
        """
        % ", ".join("?" for _ in removal_by_origin),
        tuple(removal_by_origin),
    ).fetchall()
    affected_rolls: list[dict] = []
    affected_seq = 0
    for candidate in candidate_rows:
        roll_id = int(candidate["roll_id"])
        stock_row, pieces = _require_stock_roll(conn, roll_id)
        cut_blocks: list[tuple[int, int]] = []
        for piece in pieces:
            for rem_lo, rem_hi in removal_by_origin.get(piece.origin_roll_id, []):
                if rem_hi <= piece.origin_start_mm or rem_lo >= piece.origin_end_mm:
                    continue
                lo = piece.position_mm + max(0, rem_lo - piece.origin_start_mm)
                hi = piece.position_mm + min(
                    piece.length_mm, rem_hi - piece.origin_start_mm
                )
                if hi > lo:
                    cut_blocks.append((lo, hi))
        if not cut_blocks:
            continue
        cut_blocks = _merge_blocks(cut_blocks)
        roll_length = int(stock_row["length_mm"])
        survivors: list[tuple[int, int]] = _free_gaps(cut_blocks, roll_length)

        affected_rolls.append(
            {
                "roll_id": roll_id,
                "kind": "consumed",
                "seq": affected_seq,
                "length_mm": roll_length,
                "pieces": list(pieces),
            }
        )
        affected_seq += 1
        _consume_roll(conn, roll_id, "stocktake_write_off", now)

        for lo, hi in survivors:
            remainder_pieces = _slice_pieces(pieces, lo, hi)
            if not remainder_pieces:
                continue
            new_id = _allocate_roll_ids(conn, 1)[0]
            _materialize_roll(conn, new_id, remainder_pieces, hi - lo, now)
            view = get_roll(conn, new_id)
            affected_rolls.append(
                {
                    "roll_id": new_id,
                    "kind": "remainder",
                    "seq": affected_seq,
                    "length_mm": hi - lo,
                    "pieces": list(view.pieces),
                }
            )
            affected_seq += 1
    return affected_rolls


def _live_reservation_fragments(
    conn: sqlite3.Connection, origin_filter: set[int] | None = None
) -> list[sqlite3.Row]:
    sql = (
        """
        SELECT wr.id AS reservation_id, wr.work_order_id AS work_order_id,
               wo.work_order_no AS work_order_no, wr.item_no AS item_no,
               wr.seq AS seq, wr.origin_roll_id AS origin_roll_id,
               wr.origin_start_mm AS origin_start_mm, wr.length_mm AS length_mm
          FROM work_order_reservations AS wr
          JOIN work_orders AS wo
            ON wo.id = wr.work_order_id AND wo.status = 'reserved'
         ORDER BY wr.work_order_id, wr.item_no, wr.seq
        """
    )
    rows = conn.execute(sql).fetchall()
    if origin_filter is None:
        return rows
    return [r for r in rows if int(r["origin_roll_id"]) in origin_filter]


def post_stocktake(
    conn: sqlite3.Connection, stocktake_no: object, reports: object
) -> dict:
    """Settle a stocktake against its baseline, atomically.

    The reported ranges are normalised (overlap and order do not matter) and
    validated against the frozen baseline.  Baseline material that left the
    warehouse after opening is excluded from the count; everything else is
    split into physically seen and physically missing.  Missing material is
    deducted from whichever rolls currently hold it, work-order reservations
    hit by a loss are marked short and their surviving paper is released, and
    the whole settlement -- voucher, stock changes and work-order changes --
    commits in one transaction.

    Retrying with the same effective seen ranges returns the stored result
    without touching stock again; a different report after posting is rejected.
    """
    number = _normalize_stocktake_no(stocktake_no)
    with write_tx(conn):
        row = _stocktake_row(conn, number)
        stocktake_id = int(row["id"])
        baseline = _baseline_map(conn, stocktake_id)
        raw = _parse_reports(reports, baseline)

        normalized: dict[int, list[tuple[int, int]]] = {}
        for roll_id, lo, hi in raw:
            normalized.setdefault(roll_id, []).append((lo, hi))
        for roll_id in list(normalized):
            normalized[roll_id] = _merge_blocks(normalized[roll_id])
        fingerprint = _report_fingerprint(normalized)

        if str(row["status"]) == STOCKTAKE_POSTED:
            if row["request_fingerprint"] != fingerprint:
                raise Conflict(
                    f"stocktake {number!r} is already posted; a different "
                    "report cannot change it"
                )
            return stocktake_json(conn, number)

        # Baseline scope in origin coordinates.
        baseline_intervals = {
            roll_id: [(0, entry["length_mm"])]
            for roll_id, entry in baseline.items()
        }
        scope_amounts = _baseline_origin_amounts(baseline, baseline_intervals)
        seen_amounts = _baseline_origin_amounts(baseline, normalized)
        live_amounts = _live_origin_amounts(conn)
        ever_left = _ever_left_amounts(conn, int(row["opened_event_id"]))

        in_scope_live = _amount_difference(
            _amount_intersection(scope_amounts, live_amounts), ever_left
        )
        excluded_amounts = _amount_difference(scope_amounts, in_scope_live)
        missing_amounts = _amount_difference(in_scope_live, seen_amounts)
        # The seen ranges may include material that has since left; only the
        # part still in scope and in stock counts as physically seen now.
        seen_live_amounts = _amount_intersection(seen_amounts, in_scope_live)

        # Sanity: seen + missing + excluded must reconstruct the whole scope.
        if _merge_origin_amounts(
            seen_live_amounts + missing_amounts + excluded_amounts
        ) != scope_amounts:
            raise Conflict(
                "internal error: stocktake settlement does not cover the baseline"
            )

        event_id = record_event(conn, "post_stocktake")
        now = utcnow()

        # ------------------------------------------------------------
        # stock deduction, driven purely by origin material identity
        # ------------------------------------------------------------
        rewrite = _consume_and_rewrite_rolls(conn, missing_amounts, now)
        affected_rolls = rewrite

        # ------------------------------------------------------------
        # work-order reservations hit by the loss
        # ------------------------------------------------------------
        missing_by_origin: dict[int, list[tuple[int, int]]] = {}
        for origin_id, origin_start, length in missing_amounts:
            missing_by_origin.setdefault(origin_id, []).append(
                (origin_start, origin_start + length)
            )
        # First identify every item that loses any fragment.  This scan only
        # reads fragments of the origins actually written off, but the second
        # pass below loads the whole affected item (a cross-joint reservation
        # can keep an intact fragment on another origin).
        candidate_rows = _live_reservation_fragments(
            conn, set(missing_by_origin) or None
        )
        affected_item_keys: set[tuple[int, int]] = set()
        for fragment in candidate_rows:
            origin_id = int(fragment["origin_roll_id"])
            frag_lo = int(fragment["origin_start_mm"])
            frag_hi = frag_lo + int(fragment["length_mm"])
            if any(
                miss_lo < frag_hi and miss_hi > frag_lo
                for miss_lo, miss_hi in missing_by_origin.get(origin_id, [])
            ):
                affected_item_keys.add(
                    (int(fragment["work_order_id"]), int(fragment["item_no"]))
                )
        reservation_rows = [
            fragment
            for fragment in _live_reservation_fragments(conn, None)
            if (
                int(fragment["work_order_id"]),
                int(fragment["item_no"]),
            )
            in affected_item_keys
        ]

        changes_by_item: dict[tuple[int, int], dict] = {}
        for fragment in reservation_rows:
            key = (
                int(fragment["work_order_id"]),
                int(fragment["item_no"]),
            )
            origin_id = int(fragment["origin_roll_id"])
            frag_lo = int(fragment["origin_start_mm"])
            frag_hi = frag_lo + int(fragment["length_mm"])
            missing_intervals = missing_by_origin.get(origin_id, [])
            change = changes_by_item.setdefault(
                key,
                {
                    "work_order_id": int(fragment["work_order_id"]),
                    "work_order_no": str(fragment["work_order_no"]),
                    "item_no": int(fragment["item_no"]),
                    "lost": [],
                    "released": [],
                },
            )

            lost_parts: list[tuple[int, int]] = []
            surviving = [(frag_lo, frag_hi)]
            for miss_lo, miss_hi in missing_intervals:
                inter_lo = max(frag_lo, miss_lo)
                inter_hi = min(frag_hi, miss_hi)
                if inter_hi > inter_lo:
                    lost_parts.append((inter_lo, inter_hi))
                next_surviving: list[tuple[int, int]] = []
                for lo, hi in surviving:
                    if miss_hi <= lo or miss_lo >= hi:
                        next_surviving.append((lo, hi))
                    else:
                        if lo < miss_lo:
                            next_surviving.append((lo, miss_lo))
                        if miss_hi < hi:
                            next_surviving.append((miss_hi, hi))
                surviving = next_surviving
            for lo, hi in _merge_blocks(lost_parts):
                change["lost"].append((origin_id, lo, hi - lo))
            for lo, hi in surviving:
                change["released"].append((origin_id, lo, hi - lo))

        work_order_changes: list[dict] = []
        change_seq = 0
        for (work_order_id, item_no), change in sorted(changes_by_item.items()):
            lost = _merge_origin_amounts(change["lost"])
            released = _merge_origin_amounts(change["released"])
            cur = conn.execute(
                """
                INSERT INTO stocktake_work_order_changes(
                    stocktake_id, work_order_id, work_order_no, item_no,
                    length_mm, seq)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    stocktake_id,
                    work_order_id,
                    change["work_order_no"],
                    item_no,
                    int(
                        conn.execute(
                            "SELECT length_mm FROM work_order_items "
                            "WHERE work_order_id = ? AND item_no = ?",
                            (work_order_id, item_no),
                        ).fetchone()["length_mm"]
                    ),
                    change_seq,
                ),
            )
            change_id = int(cur.lastrowid)
            fragment_seq = 0
            for kind, fragments in (("lost", lost), ("released", released)):
                for origin_id, origin_start, length in fragments:
                    conn.execute(
                        """
                        INSERT INTO stocktake_wo_change_fragments(
                            change_id, kind, seq, origin_roll_id,
                            origin_start_mm, length_mm)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (change_id, kind, fragment_seq, origin_id,
                         origin_start, length),
                    )
                    fragment_seq += 1
            # Release this item's whole reservation: its surviving paper goes
            # back to ordinary stock, the lost part is already deducted.
            conn.execute(
                """
                DELETE FROM work_order_reservations
                 WHERE work_order_id = ? AND item_no = ?
                """,
                (work_order_id, item_no),
            )
            conn.execute(
                """
                INSERT INTO work_order_short_items(
                    work_order_id, item_no, stocktake_id, marked_at)
                VALUES (?, ?, ?, ?)
                """,
                (work_order_id, item_no, stocktake_id, now),
            )
            conn.execute(
                "UPDATE work_orders SET updated_at = ? WHERE id = ?",
                (now, work_order_id),
            )
            work_order_changes.append(
                {
                    "work_order_id": work_order_id,
                    "work_order_no": change["work_order_no"],
                    "item_no": item_no,
                    "lost": [
                        {
                            "origin_roll_id": o,
                            "origin_start_mm": s,
                            "origin_end_mm": s + l,
                            "length_mm": l,
                        }
                        for o, s, l in lost
                    ],
                    "released": [
                        {
                            "origin_roll_id": o,
                            "origin_start_mm": s,
                            "origin_end_mm": s + l,
                            "length_mm": l,
                        }
                        for o, s, l in released
                    ],
                    "seq": change_seq,
                }
            )
            change_seq += 1

        # ------------------------------------------------------------
        # persist the immutable settlement record
        # ------------------------------------------------------------
        report_seq = 0
        for roll_id in sorted(normalized):
            entry = baseline[roll_id]
            for lo, hi in normalized[roll_id]:
                conn.execute(
                    """
                    INSERT INTO stocktake_reports(
                        stocktake_id, baseline_roll_id, seq, start_mm, end_mm)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (stocktake_id, entry["baseline_roll_id"], report_seq, lo, hi),
                )
                report_seq += 1
        for seq, (origin_id, origin_start, length) in enumerate(missing_amounts):
            conn.execute(
                """
                INSERT INTO stocktake_variances(
                    stocktake_id, seq, origin_roll_id, origin_start_mm, length_mm)
                VALUES (?, ?, ?, ?, ?)
                """,
                (stocktake_id, seq, origin_id, origin_start, length),
            )
        for kind, amounts in (
            ("seen", seen_live_amounts),
            ("excluded", excluded_amounts),
        ):
            for seq, (origin_id, origin_start, length) in enumerate(amounts):
                conn.execute(
                    """
                    INSERT INTO stocktake_settlement_amounts(
                        stocktake_id, kind, seq, origin_roll_id,
                        origin_start_mm, length_mm)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (stocktake_id, kind, seq, origin_id, origin_start, length),
                )
        for entry in affected_rolls:
            cur = conn.execute(
                """
                INSERT INTO stocktake_affected_rolls(
                    stocktake_id, roll_id, kind, seq, length_mm)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    stocktake_id,
                    entry["roll_id"],
                    entry["kind"],
                    entry["seq"],
                    entry["length_mm"],
                ),
            )
            affected_id = int(cur.lastrowid)
            for piece in entry["pieces"]:
                conn.execute(
                    """
                    INSERT INTO stocktake_affected_roll_pieces(
                        affected_roll_id, seq, position_mm, origin_roll_id,
                        origin_start_mm, length_mm)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        affected_id,
                        piece.seq,
                        piece.position_mm,
                        piece.origin_roll_id,
                        piece.origin_start_mm,
                        piece.length_mm,
                    ),
                )

        conn.execute(
            """
            UPDATE stocktakes
               SET status = 'posted', posted_event_id = ?,
                   request_fingerprint = ?, posted_at = ?
             WHERE id = ?
            """,
            (event_id, fingerprint, now, stocktake_id),
        )
        return stocktake_json(conn, number)


def stocktake_json(conn: sqlite3.Connection, number: object) -> dict:
    """Return the full, queryable settlement of a stocktake."""
    normalized_no = _normalize_stocktake_no(number)
    row = _stocktake_row(conn, normalized_no)
    stocktake_id = int(row["id"])
    baseline = _baseline_map(conn, stocktake_id)

    baseline_json = []
    for roll_id in sorted(baseline, key=lambda r: baseline[r]["seq"]):
        entry = baseline[roll_id]
        baseline_json.append(
            {
                "baseline_roll_id": entry["baseline_roll_id"],
                "roll_id": roll_id,
                "seq": entry["seq"],
                "length_mm": entry["length_mm"],
                "pieces": [
                    {
                        "seq": p.seq,
                        "position_mm": p.position_mm,
                        "position_end_mm": p.position_end_mm,
                        "origin_roll_id": p.origin_roll_id,
                        "origin_start_mm": p.origin_start_mm,
                        "origin_end_mm": p.origin_end_mm,
                        "length_mm": p.length_mm,
                    }
                    for p in entry["pieces"]
                ],
            }
        )

    report_rows = conn.execute(
        """
        SELECT br.roll_id AS roll_id, r.start_mm AS start_mm, r.end_mm AS end_mm
          FROM stocktake_reports AS r
          JOIN stocktake_baseline_rolls AS br
            ON br.id = r.baseline_roll_id
         WHERE r.stocktake_id = ?
         ORDER BY r.seq
        """,
        (stocktake_id,),
    ).fetchall()
    reports = [
        {
            "roll_id": int(r["roll_id"]),
            "start_mm": int(r["start_mm"]),
            "end_mm": int(r["end_mm"]),
        }
        for r in report_rows
    ]
    variances = [
        {
            "seq": int(r["seq"]),
            "origin_roll_id": int(r["origin_roll_id"]),
            "origin_start_mm": int(r["origin_start_mm"]),
            "origin_end_mm": int(r["origin_start_mm"]) + int(r["length_mm"]),
            "length_mm": int(r["length_mm"]),
        }
        for r in conn.execute(
            """
            SELECT seq, origin_roll_id, origin_start_mm, length_mm
              FROM stocktake_variances
             WHERE stocktake_id = ?
             ORDER BY seq
            """,
            (stocktake_id,),
        ).fetchall()
    ]

    affected_rows = conn.execute(
        """
        SELECT id, roll_id, kind, seq, length_mm
          FROM stocktake_affected_rolls
         WHERE stocktake_id = ?
         ORDER BY seq
        """,
        (stocktake_id,),
    ).fetchall()
    affected_rolls = []
    for ar in affected_rows:
        piece_rows = conn.execute(
            """
            SELECT seq, position_mm, origin_roll_id, origin_start_mm, length_mm
              FROM stocktake_affected_roll_pieces
             WHERE affected_roll_id = ?
             ORDER BY seq
            """,
            (int(ar["id"]),),
        ).fetchall()
        affected_rolls.append(
            {
                "roll_id": int(ar["roll_id"]),
                "kind": str(ar["kind"]),
                "seq": int(ar["seq"]),
                "length_mm": int(ar["length_mm"]),
                "pieces": [
                    {
                        "seq": int(p["seq"]),
                        "position_mm": int(p["position_mm"]),
                        "position_end_mm": int(p["position_mm"])
                        + int(p["length_mm"]),
                        "origin_roll_id": int(p["origin_roll_id"]),
                        "origin_start_mm": int(p["origin_start_mm"]),
                        "origin_end_mm": int(p["origin_start_mm"])
                        + int(p["length_mm"]),
                        "length_mm": int(p["length_mm"]),
                    }
                    for p in piece_rows
                ],
            }
        )

    change_rows = conn.execute(
        """
        SELECT id, work_order_id, work_order_no, item_no, length_mm, seq
          FROM stocktake_work_order_changes
         WHERE stocktake_id = ?
         ORDER BY seq
        """,
        (stocktake_id,),
    ).fetchall()
    work_order_changes = []
    for cr in change_rows:
        fragment_rows = conn.execute(
            """
            SELECT kind, seq, origin_roll_id, origin_start_mm, length_mm
              FROM stocktake_wo_change_fragments
             WHERE change_id = ?
             ORDER BY kind, seq
            """,
            (int(cr["id"]),),
        ).fetchall()
        fragments = {"lost": [], "released": []}
        for fr in fragment_rows:
            fragments[str(fr["kind"])].append(
                {
                    "seq": int(fr["seq"]),
                    "origin_roll_id": int(fr["origin_roll_id"]),
                    "origin_start_mm": int(fr["origin_start_mm"]),
                    "origin_end_mm": int(fr["origin_start_mm"])
                    + int(fr["length_mm"]),
                    "length_mm": int(fr["length_mm"]),
                }
            )
        work_order_changes.append(
            {
                "seq": int(cr["seq"]),
                "work_order_id": int(cr["work_order_id"]),
                "work_order_no": str(cr["work_order_no"]),
                "item_no": int(cr["item_no"]),
                "length_mm": int(cr["length_mm"]),
                "lost": fragments["lost"],
                "released": fragments["released"],
            }
        )

    result: dict = {
        "stocktake_id": stocktake_id,
        "stocktake_no": normalized_no,
        "status": str(row["status"]),
        "opened_event_id": int(row["opened_event_id"]),
        "posted_event_id": row["posted_event_id"],
        "created_at": row["created_at"],
        "posted_at": row["posted_at"],
        "request_fingerprint": row["request_fingerprint"],
        "baseline": baseline_json,
        "reports": reports,
    }
    if str(row["status"]) == STOCKTAKE_POSTED:
        amount_rows = conn.execute(
            """
            SELECT kind, seq, origin_roll_id, origin_start_mm, length_mm
              FROM stocktake_settlement_amounts
             WHERE stocktake_id = ?
             ORDER BY kind, seq
            """,
            (stocktake_id,),
        ).fetchall()
        seen_stored: list[tuple[int, int, int]] = []
        excluded_stored: list[tuple[int, int, int]] = []
        for ar in amount_rows:
            triple = (
                int(ar["origin_roll_id"]),
                int(ar["origin_start_mm"]),
                int(ar["length_mm"]),
            )
            if str(ar["kind"]) == "seen":
                seen_stored.append(triple)
            else:
                excluded_stored.append(triple)

        def amount_json(rows: list[tuple[int, int, int]]) -> list[dict]:
            return [
                {
                    "origin_roll_id": o,
                    "origin_start_mm": s,
                    "origin_end_mm": s + l,
                    "length_mm": l,
                }
                for o, s, l in rows
            ]

        result["settlement"] = {
            "variance_voucher": variances,
            "seen": amount_json(seen_stored),
            "excluded": _classify_exits(conn, excluded_stored),
            "missing": amount_json(
                [
                    (
                        v["origin_roll_id"],
                        v["origin_start_mm"],
                        v["length_mm"],
                    )
                    for v in variances
                ]
            ),
            "affected_rolls": affected_rolls,
            "remainder_rolls": [
                roll for roll in affected_rolls if roll["kind"] == "remainder"
            ],
            "work_order_changes": work_order_changes,
            "event_id": int(row["posted_event_id"]),
        }
    return result


def list_stocktakes(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT stocktake_no FROM stocktakes ORDER BY id"
    ).fetchall()
    return [stocktake_json(conn, r["stocktake_no"]) for r in rows]
