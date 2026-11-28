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
                customer_id=customer_id,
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
