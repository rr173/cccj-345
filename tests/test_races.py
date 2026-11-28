"""Competition between inspection and picking.

FastAPI's TestClient is synchronous, so these tests drive the repository layer
directly with real SQLite connections and threads.  That exercises the same
``BEGIN IMMEDIATE`` serialisation the HTTP service uses.

The ordering rule being verified:

* if a defect is committed before a pick's transaction starts, the pick may
  not hand out material covered by it;
* if a pick commits first, its hand-over record is final and a later defect
  cannot change it.
"""

from __future__ import annotations

import sqlite3
import threading

import pytest

from app import repo
from app.db import connect, init_db
from app.model import Conflict


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "race.db"
    init_db(path)
    return path


def _register(path, length):
    conn = connect(path)
    try:
        return repo.register_roll(conn, length)
    finally:
        conn.close()


def _run_threads(targets):
    threads = [threading.Thread(target=t) for t in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
        assert not t.is_alive()


def test_defect_committed_first_is_respected_by_pick(db_path):
    path = str(db_path)
    roll = _register(path, 500)

    conn = connect(path)
    try:
        repo.register_defect(conn, roll.roll_id, 0, 100, "alice")
    finally:
        conn.close()

    conn = connect(path)
    try:
        picked = repo.pick(conn, 100)
        assert picked["source_roll_id"] == roll.roll_id
        assert picked["start_mm"] == 100
        assert picked["fragments"] == [
            {
                "seq": 0,
                "origin_roll_id": roll.roll_id,
                "origin_start_mm": 100,
                "length_mm": 100,
            }
        ]
    finally:
        conn.close()


def test_pick_committed_first_record_is_unchanged_by_late_defect(db_path):
    path = str(db_path)
    roll = _register(path, 500)

    conn = connect(path)
    try:
        picked = repo.pick(conn, 100)
        assert picked["start_mm"] == 0
    finally:
        conn.close()

    conn = connect(path)
    try:
        repo.register_defect(conn, roll.roll_id, 0, 100, "alice")
        row = conn.execute(
            "SELECT source_roll_id, start_mm, length_mm FROM picks WHERE id = ?",
            (picked["pick_id"],),
        ).fetchone()
        assert tuple(row) == (roll.roll_id, 0, 100)
        # The handed-over material is gone from stock, so the origin query no
        # longer reports it anywhere: [0,100) lives only in the pick record,
        # and [100,500) is defect-free.
        assert repo.query_defects(conn, roll.roll_id, 0, 100) == []
        assert repo.query_defects(conn, roll.roll_id, 0, 500) == []
        # The stock remainder is real; a defect on its material is reported.
        repo.register_defect(conn, roll.roll_id, 200, 250, "alice")
        hits = repo.query_defects(conn, roll.roll_id, 0, 500)
        assert [(h.position_start_mm, h.position_end_mm) for h in hits] == [(100, 150)]
    finally:
        conn.close()


def test_concurrent_pick_and_defect_never_hand_out_flagged_material(db_path):
    """Stress both interleavings and check the global invariant afterwards.

    The invariant is read straight from the audit trail: no pick fragment may
    overlap a defect whose event was recorded *before* the pick's event.
    """
    path = str(db_path)
    attempts = 25
    starts: list[tuple[int, int | None]] = []

    for _ in range(attempts):
        roll = _register(path, 1000)
        outcome: dict[str, object] = {}
        barrier = threading.Barrier(2)

        def picker():
            conn = connect(path)
            try:
                barrier.wait(timeout=10)
                outcome["pick"] = repo.pick(conn, 100)
            except Exception as exc:  # noqa: BLE001 - recorded
                outcome["pick"] = exc
            finally:
                conn.close()

        def inspector():
            conn = connect(path)
            try:
                barrier.wait(timeout=10)
                outcome["defect"] = repo.register_defect(
                    conn, roll.roll_id, 0, 100, "alice"
                )
            except Exception as exc:  # noqa: BLE001 - recorded
                outcome["defect"] = exc
            finally:
                conn.close()

        _run_threads([picker, inspector])
        assert not isinstance(outcome["defect"], Exception)
        picked = outcome["pick"]
        assert not isinstance(picked, Exception), picked
        starts.append((picked["pick_id"], picked["start_mm"]))

    conn = connect(path)
    try:
        # Every pick fragment must be free of all earlier-committed defects.
        offenders = conn.execute(
            """
            SELECT p.id AS pick_id, f.origin_start_mm, f.length_mm,
                   d.id AS defect_id, d.start_mm, d.end_mm
              FROM pick_fragments AS f
              JOIN picks AS p        ON p.id = f.pick_id
              JOIN defects AS d      ON d.origin_roll_id = f.origin_roll_id
                                    AND d.event_id < p.event_id
             WHERE f.origin_start_mm < d.end_mm
               AND f.origin_start_mm + f.length_mm > d.start_mm
            """
        ).fetchall()
        assert offenders == []

        # In each pair, a pick that starts at 0 means it won the race; one
        # that starts at 100 means the defect committed first.  Anything else
        # would indicate a partial or inconsistent view.
        assert all(start in (0, 100) for _, start in starts)

        # The two post-conditions of each successful pair:
        # - the pick is recorded exactly once per attempt;
        # - the defect exists and is active.
        assert (
            conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0] == attempts
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM defects WHERE active = 1"
            ).fetchone()[0]
            == attempts
        )
    finally:
        conn.close()


def test_defect_and_pick_can_serialise_without_deadlock_or_lost_update(db_path):
    """A picker that runs while a writer holds the lock waits, then sees it."""
    path = str(db_path)
    roll = _register(path, 400)

    outcome: dict[str, object] = {}
    defect_written = threading.Event()

    # This connection holds the write lock while it inserts a defect.  The
    # picker below must block in BEGIN IMMEDIATE until this commits.
    writer = sqlite3.connect(path, timeout=30.0, isolation_level=None)
    writer.row_factory = sqlite3.Row
    writer.execute("PRAGMA busy_timeout = 30000")
    writer.execute("BEGIN IMMEDIATE")
    writer.execute(
        "INSERT INTO events(kind, created_at) VALUES ('register_defect', 'now')"
    )
    event_id = writer.execute("SELECT last_insert_rowid()").fetchone()[0]
    writer.execute(
        """
        INSERT INTO defects(origin_roll_id, start_mm, end_mm, inspector,
                            active, created_at, event_id)
        VALUES (?, 0, 100, 'alice', 1, 'now', ?)
        """,
        (roll.roll_id, event_id),
    )
    defect_written.set()

    def picker():
        conn = connect(path)
        try:
            outcome["pick"] = repo.pick(conn, 50)
        except Exception as exc:  # noqa: BLE001
            outcome["pick"] = exc
        finally:
            conn.close()

    thread = threading.Thread(target=picker)
    thread.start()
    assert defect_written.wait(timeout=5)
    # Give the picker a moment to reach BEGIN IMMEDIATE and block.
    thread.join(timeout=0.2)
    assert thread.is_alive(), "picker did not block behind the write lock"

    writer.execute("COMMIT")
    writer.close()
    thread.join(timeout=30)
    assert not thread.is_alive()

    picked = outcome["pick"]
    assert not isinstance(picked, Exception), picked
    assert picked["start_mm"] == 100


def test_schema_rejects_editing_handed_over_material(db_path):
    conn = connect(str(db_path))
    try:
        repo.register_roll(conn, 200)
        picked = repo.pick(conn, 50)
        for statement, params in [
            ("UPDATE picks SET start_mm = 10 WHERE id = ?", (picked["pick_id"],)),
            (
                "UPDATE pick_fragments SET length_mm = 1 WHERE pick_id = ?",
                (picked["pick_id"],),
            ),
            (
                "UPDATE pick_remainders SET part = 'suffix' WHERE pick_id = ?",
                (picked["pick_id"],),
            ),
            ("DELETE FROM picks WHERE id = ?", (picked["pick_id"],)),
            ("DELETE FROM pick_fragments WHERE pick_id = ?", (picked["pick_id"],)),
        ]:
            with pytest.raises(sqlite3.DatabaseError):
                conn.execute(statement, params)
        assert conn.execute("SELECT COUNT(*) FROM picks").fetchone()[0] == 1
    finally:
        conn.close()


def test_schema_rejects_defect_rewrite_but_allows_revocation(db_path):
    conn = connect(str(db_path))
    try:
        roll = repo.register_roll(conn, 200)
        d = repo.register_defect(conn, roll.roll_id, 10, 20, "alice")
        for statement, params in [
            ("UPDATE defects SET start_mm = 0 WHERE id = ?", (d["id"],)),
            ("UPDATE defects SET origin_roll_id = 999 WHERE id = ?", (d["id"],)),
            ("DELETE FROM defects WHERE id = ?", (d["id"],)),
        ]:
            with pytest.raises(sqlite3.DatabaseError):
                conn.execute(statement, params)
        revoked = repo.revoke_defect(conn, d["id"], "alice")
        assert revoked["active"] == 0
        with pytest.raises(Conflict):
            repo.revoke_defect(conn, d["id"], "alice")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# customer recall races
# ---------------------------------------------------------------------------


def _hand_over(path, length, customer="CUST-A"):
    conn = connect(path)
    try:
        roll = repo.register_roll(conn, length + 100)
        picked = repo.pick(conn, length, customer_id=customer)
        return roll, picked
    finally:
        conn.close()


def _setup_recall(path, defect_start, defect_end, length=300, customer="CUST-A"):
    conn = connect(path)
    try:
        repo.register_roll(conn, length + 100)
        picked = repo.pick(conn, length, customer_id=customer)
        # Address the defect in the origin coordinates of the handed-over
        # material, whatever stock roll the picker happened to choose.
        fragment = picked["fragments"][0]
        origin_id = fragment["origin_roll_id"]
        base = fragment["origin_start_mm"]
        defect = repo.register_defect(
            conn, origin_id, base + defect_start, base + defect_end, "alice"
        )
        recall = repo.create_recall(conn, defect["id"], "qa")
        return origin_id, base, picked, defect, recall
    finally:
        conn.close()


def _race(path, functions):
    barrier = threading.Barrier(len(functions))
    outcomes: list[object] = [None] * len(functions)

    def run(index, fn):
        conn = connect(path)
        try:
            barrier.wait(timeout=10)
            outcomes[index] = fn(conn)
        except Exception as exc:  # noqa: BLE001 - recorded
            outcomes[index] = exc
        finally:
            conn.close()

    _run_threads([lambda i=i, f=f: run(i, f) for i, f in enumerate(functions)])
    return outcomes


def test_concurrent_duplicate_returns_create_exactly_one_quarantine_item(db_path):
    path = str(db_path)
    successes = 0
    for _ in range(20):
        _, _, picked, _, recall = _setup_recall(path, 0, 300)
        recall_id = recall["recall_id"]

        def do_return(conn):
            return repo.register_disposition(
                conn, recall_id, "CUST-A", picked["pick_id"], 0, 300, "returned"
            )

        outcomes = _race(path, [do_return, do_return])
        ok_count = sum(not isinstance(o, Exception) for o in outcomes)
        assert ok_count == 1, outcomes
        successes += 1

    conn = connect(path)
    try:
        assert (
            conn.execute("SELECT COUNT(*) FROM dispositions").fetchone()[0]
            == successes
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM quarantine_items").fetchone()[0]
            == successes
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM recall_segments WHERE status = 'returned'"
            ).fetchone()[0]
            == successes
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM recall_segments WHERE status = 'pending'"
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()


def test_concurrent_return_and_destroy_produce_one_outcome(db_path):
    path = str(db_path)
    returned = 0
    destroyed = 0
    for _ in range(20):
        _, _, picked, _, recall = _setup_recall(path, 0, 300)
        recall_id = recall["recall_id"]

        def do_return(conn):
            return repo.register_disposition(
                conn, recall_id, "CUST-A", picked["pick_id"], 0, 300, "returned"
            )

        def do_destroy(conn):
            return repo.register_disposition(
                conn, recall_id, "CUST-A", picked["pick_id"], 0, 300, "destroyed"
            )

        outcomes = _race(path, [do_return, do_destroy])
        winners = [o for o in outcomes if not isinstance(o, Exception)]
        assert len(winners) == 1, outcomes
        if winners[0]["kind"] == "returned":
            returned += 1
        else:
            destroyed += 1

    conn = connect(path)
    try:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM recall_segments WHERE status = 'returned'"
            ).fetchone()[0]
            == returned
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM recall_segments WHERE status = 'destroyed'"
            ).fetchone()[0]
            == destroyed
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM dispositions").fetchone()[0]
            == returned + destroyed
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM quarantine_items").fetchone()[0]
            == returned
        )
    finally:
        conn.close()


def test_concurrent_releases_of_same_segment_release_once(db_path):
    path = str(db_path)
    for _ in range(20):
        origin_id, base, picked, defect, recall = _setup_recall(path, 0, 300)
        conn = connect(path)
        try:
            item = repo.register_disposition(
                conn, recall["recall_id"], "CUST-A", picked["pick_id"],
                0, 300, "returned",
            )["quarantine_item_id"]
            repo.revoke_defect(conn, defect["id"], "alice")
        finally:
            conn.close()

        def do_release(conn):
            return repo.release_quarantine(conn, item, 0, 300)

        outcomes = _race(path, [do_release, do_release])
        winners = [o for o in outcomes if not isinstance(o, Exception)]
        assert len(winners) == 1, outcomes
        losers = [o for o in outcomes if isinstance(o, Exception)]
        assert isinstance(losers[0], Conflict)

    conn = connect(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM releases").fetchone()[0] == 20
        assert (
            conn.execute("SELECT COUNT(*) FROM quarantine_items").fetchone()[0]
            == 20
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM quarantine_items "
                "WHERE status = 'in_quarantine'"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM rolls WHERE status = 'in_stock' "
                "AND is_origin = 0"
            ).fetchone()[0]
            == 20
        )
    finally:
        conn.close()


def test_concurrent_new_defect_and_release_never_let_flagged_material_out(db_path):
    """A release and a later defect race; the outcome is consistent either way.

    Invariant: if the defect's event precedes the release's event, the
    released piece does not overlap that defect.
    """
    path = str(db_path)
    for _ in range(20):
        origin_id, base, picked, defect, recall = _setup_recall(path, 0, 300)
        conn = connect(path)
        try:
            item = repo.register_disposition(
                conn, recall["recall_id"], "CUST-A", picked["pick_id"],
                0, 300, "returned",
            )["quarantine_item_id"]
            repo.revoke_defect(conn, defect["id"], "alice")
        finally:
            conn.close()

        def do_release(conn):
            return repo.release_quarantine(conn, item, 0, 300)

        def do_defect(conn):
            return repo.register_defect(
                conn, origin_id, base + 100, base + 200, "bob"
            )

        outcomes = _race(path, [do_release, do_defect])
        released, new_defect = outcomes
        assert not isinstance(new_defect, Exception), new_defect

    conn = connect(path)
    try:
        offenders = conn.execute(
            """
            SELECT r.id
              FROM releases AS r
              JOIN quarantine_pieces AS qp
                ON qp.item_id = r.quarantine_item_id
              JOIN defects AS d
                ON d.origin_roll_id = qp.origin_roll_id
               AND d.active = 1
               AND d.event_id < r.event_id
             WHERE qp.origin_start_mm < d.end_mm
               AND qp.origin_start_mm + qp.length_mm > d.start_mm
            """
        ).fetchall()
        assert offenders == []
    finally:
        conn.close()
