"""Concurrency of stocktakes with picks, returns, other stocktakes and work orders.

Every writer runs in ``BEGIN IMMEDIATE``, so SQLite serialises them.  These
tests drive the repository layer directly on real SQLite connections, the same
way the rest of the race suite does, and check that each result corresponds to
one complete submission order.
"""

from __future__ import annotations

import threading

import pytest

from app import repo
from app.db import connect, init_db
from app.model import Conflict


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "stocktake-race.db"
    init_db(path)
    return path


def _run_threads(targets):
    threads = [threading.Thread(target=t) for t in targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
        assert not t.is_alive()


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

    _run_threads(
        [lambda i=i, f=f: run(i, f) for i, f in enumerate(functions)]
    )
    return outcomes


def test_two_postings_of_one_stocktake_deduct_only_once(db_path):
    path = str(db_path)
    conn = connect(path)
    try:
        repo.register_roll(conn, 1000)
        repo.open_stocktake(conn, "ST", [1])
    finally:
        conn.close()

    def do_post(conn):
        return repo.post_stocktake(
            conn, "ST", [{"roll_id": 1, "start_mm": 0, "end_mm": 500}]
        )

    outcomes = _race(path, [do_post, do_post])
    successes = [o for o in outcomes if not isinstance(o, Exception)]
    # Both calls return a settlement, but the retry is idempotent: exactly one
    # posting event and one deduction.
    assert len(successes) == 2
    assert successes[0]["settlement"] == successes[1]["settlement"]

    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT kind FROM events WHERE kind = 'post_stocktake'"
        ).fetchall()
        assert len(rows) == 1
        stock = repo.list_rolls(conn)
        assert len(stock) == 1 and stock[0].length_mm == 500
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM stocktake_variances"
            ).fetchone()[0]
            == 1
        )
    finally:
        conn.close()


def test_concurrent_open_with_same_number_succeeds_once(db_path):
    path = str(db_path)
    conn = connect(path)
    try:
        repo.register_roll(conn, 100)
    finally:
        conn.close()

    def open_it(conn):
        return repo.open_stocktake(conn, "ST", [1])

    outcomes = _race(path, [open_it, open_it])
    winners = [o for o in outcomes if not isinstance(o, Exception)]
    losers = [o for o in outcomes if isinstance(o, Exception)]
    assert len(winners) == 1
    assert isinstance(losers[0], Conflict)

    conn = connect(path)
    try:
        assert (
            conn.execute("SELECT COUNT(*) FROM stocktakes").fetchone()[0] == 1
        )
    finally:
        conn.close()


def test_posting_vs_pick_have_one_serialisable_outcome(db_path):
    """A pick and a write-off that target the same paper never double-apply.

    The baseline reports the prefix as seen, so the write-off removes the
    suffix.  A concurrent ordinary pick takes the smallest free interval.
    Whichever commits first, the final stock plus exits must reconcile exactly.
    """
    path = str(db_path)
    for _ in range(15):
        conn = connect(path)
        try:
            roll = repo.register_roll(conn, 1000)
            repo.open_stocktake(conn, f"ST-{roll.roll_id}", [roll.roll_id])
            number = f"ST-{roll.roll_id}"
        finally:
            conn.close()

        def do_post(conn):
            return repo.post_stocktake(
                conn,
                number,
                [{"roll_id": roll.roll_id, "start_mm": 0, "end_mm": 500}],
            )

        def do_pick(conn):
            return repo.pick(conn, 100)

        outcomes = _race(path, [do_post, do_pick])
        assert not any(isinstance(o, Exception) and not isinstance(o, Conflict)
                       for o in outcomes), outcomes
        post_outcome, pick_outcome = outcomes
        # The posting always succeeds; the pick may succeed or find no room.
        assert not isinstance(post_outcome, Exception)

        conn = connect(path)
        try:
            # Reconciliation: stock length + picked length + written-off length
            # must equal the original 1000 mm, with no double counting.
            stock_total = sum(
                r.length_mm for r in repo.list_rolls(conn)
            )
            picked_total = sum(
                int(r["length_mm"])
                for r in conn.execute("SELECT length_mm FROM picks")
            )
            written_off = sum(
                int(r["length_mm"])
                for r in conn.execute(
                    "SELECT length_mm FROM stocktake_variances"
                )
            )
            # Only consider rows belonging to this iteration's origin.
            origin_total_written = conn.execute(
                "SELECT COALESCE(SUM(length_mm), 0) FROM stocktake_variances "
                "WHERE origin_roll_id = ?",
                (roll.roll_id,),
            ).fetchone()[0]
            origin_picked = conn.execute(
                "SELECT COALESCE(SUM(pf.length_mm), 0) FROM pick_fragments pf "
                "WHERE pf.origin_roll_id = ?",
                (roll.roll_id,),
            ).fetchone()[0]
            origin_in_stock = conn.execute(
                "SELECT COALESCE(SUM(length_mm), 0) FROM pieces "
                "WHERE origin_roll_id = ?",
                (roll.roll_id,),
            ).fetchone()[0]
            assert (
                origin_in_stock + origin_picked + origin_total_written == 1000
            )
            assert stock_total >= 0
            assert picked_total >= 0
            assert written_off >= 0
        finally:
            conn.close()


def test_two_stocktakes_posting_concurrently_are_both_consistent(db_path):
    """Two disjoint stocktakes over different rolls serialise cleanly."""
    path = str(db_path)
    conn = connect(path)
    try:
        a = repo.register_roll(conn, 500)
        b = repo.register_roll(conn, 500)
        repo.open_stocktake(conn, "ST-A", [a.roll_id])
        repo.open_stocktake(conn, "ST-B", [b.roll_id])
    finally:
        conn.close()

    def post_a(conn):
        return repo.post_stocktake(
            conn, "ST-A", [{"roll_id": a.roll_id, "start_mm": 0, "end_mm": 250}]
        )

    def post_b(conn):
        return repo.post_stocktake(
            conn, "ST-B", [{"roll_id": b.roll_id, "start_mm": 0, "end_mm": 250}]
        )

    outcomes = _race(path, [post_a, post_b])
    assert all(not isinstance(o, Exception) for o in outcomes), outcomes

    conn = connect(path)
    try:
        stock = sorted((r.roll_id, r.length_mm) for r in repo.list_rolls(conn))
        # Each roll loses its suffix; two 250 mm remainders survive.
        assert [length for _, length in stock] == [250, 250]
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM stocktakes WHERE status = 'posted'"
            ).fetchone()[0]
            == 2
        )
    finally:
        conn.close()


def test_work_order_pick_and_stocktake_posting_serialise(db_path):
    """A work-order hand-over and a write-off cannot both consume reserved paper."""
    path = str(db_path)
    for _ in range(15):
        conn = connect(path)
        try:
            roll = repo.register_roll(conn, 300)
            repo.create_work_order(conn, f"WO-{roll.roll_id}", [100])
            repo.open_stocktake(conn, f"ST-{roll.roll_id}", [roll.roll_id])
            number = f"ST-{roll.roll_id}"
            wo_number = f"WO-{roll.roll_id}"
        finally:
            conn.close()

        # The stocktake reports nothing as seen in the reserved region.
        def do_post(conn):
            return repo.post_stocktake(conn, number, [])

        def do_pick(conn):
            return repo.pick_work_order(conn, wo_number)

        outcomes = _race(path, [do_post, do_pick])
        post_outcome, pick_outcome = outcomes
        assert not isinstance(post_outcome, Exception)

        conn = connect(path)
        try:
            wo = repo.work_order_json(conn, wo_number)
            if isinstance(pick_outcome, Exception):
                # The write-off committed first: the reserved paper is gone and
                # the order is marked short, so it cannot be picked.
                assert wo["status"] == "short"
                assert wo["short_item_nos"] == [1]
            else:
                # The hand-over committed first: the order is picked, and the
                # stocktake must exclude the handed-over material rather than
                # write it off again.
                assert wo["stored_status"] == "picked"
        finally:
            conn.close()
