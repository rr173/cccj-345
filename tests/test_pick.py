"""Picking: single contiguous defect-free interval, best candidate, remainder."""

from __future__ import annotations

import sqlite3

from .conftest import (
    assert_piece_chain,
    cut,
    defect,
    join,
    ok,
    pick,
    register,
)


def test_pick_whole_roll_exact_length_consumes_it(client):
    roll = register(client, 500)
    result = ok(pick(client, 500))
    assert result["source_roll_id"] == roll["roll_id"]
    assert result["start_mm"] == 0
    assert result["end_mm"] == 500
    assert result["fragments"] == [
        {
            "seq": 0,
            "origin_roll_id": roll["roll_id"],
            "origin_start_mm": 0,
            "length_mm": 500,
        }
    ]
    assert result["remainders"] == []
    assert ok(client.get(f"/api/v1/rolls/{roll['roll_id']}"))["status"] == "consumed"


def test_pick_from_front_leaves_ordered_suffix_remainder(client):
    roll = register(client, 1000)
    result = ok(pick(client, 300))
    assert (result["start_mm"], result["end_mm"]) == (0, 300)
    assert len(result["remainders"]) == 1
    suffix = result["remainders"][0]
    assert suffix["length_mm"] == 700
    assert_piece_chain(suffix)
    assert suffix["pieces"][0]["origin_roll_id"] == roll["roll_id"]
    assert suffix["pieces"][0]["origin_start_mm"] == 300


def test_pick_from_middle_leaves_prefix_and_suffix(client):
    roll = register(client, 1000)
    defect(client, roll["roll_id"], 0, 200)
    defect(client, roll["roll_id"], 600, 1000)
    result = ok(pick(client, 300))
    assert (result["start_mm"], result["end_mm"]) == (200, 500)
    parts = {r["pieces"][0]["origin_start_mm"]: r for r in result["remainders"]}
    assert set(parts) == {0, 500}
    assert parts[0]["length_mm"] == 200
    assert parts[500]["length_mm"] == 500
    for remainder in result["remainders"]:
        assert_piece_chain(remainder)

    # The source number is consumed; both remainders are fresh numbers.
    consumed = ok(client.get(f"/api/v1/rolls/{roll['roll_id']}"))
    assert consumed["status"] == "consumed"
    stock_ids = {
        r["roll_id"] for r in ok(client.get("/api/v1/rolls"))
    }
    assert {r["roll_id"] for r in result["remainders"]} <= stock_ids
    assert roll["roll_id"] not in stock_ids


def test_pick_crosses_a_joint_inside_one_roll(client):
    a = register(client, 400)
    b = register(client, 400)
    joined = join(client, [a["roll_id"], b["roll_id"]])
    # Block everything before the joint, so the only 100 mm window that fits
    # must start before the joint and end after it.
    defect(client, a["roll_id"], 0, 350)
    result = ok(pick(client, 100))
    assert result["source_roll_id"] == joined["roll_id"]
    assert (result["start_mm"], result["end_mm"]) == (350, 450)
    origins = [
        (f["origin_roll_id"], f["origin_start_mm"], f["length_mm"])
        for f in result["fragments"]
    ]
    assert origins == [(a["roll_id"], 350, 50), (b["roll_id"], 0, 50)]


def test_pick_prefers_smallest_roll_number_then_smallest_start(client):
    big_a = register(client, 900)  # roll 1
    big_b = register(client, 900)  # roll 2
    first = ok(pick(client, 100))
    assert first["source_roll_id"] == big_a["roll_id"]
    assert first["start_mm"] == 0

    # The 800 mm remainder of roll 1 is renumbered (roll 3), so roll 2 is now
    # the lowest-numbered stock roll and is picked next.  Remainders do not
    # keep a lower number just because they came from one.
    remainder_id = first["remainders"][0]["roll_id"]
    assert remainder_id > big_b["roll_id"]
    second = ok(pick(client, 100))
    assert second["source_roll_id"] == big_b["roll_id"]
    assert second["start_mm"] == 0


def test_pick_skips_earlier_roll_that_cannot_fit(client):
    small = register(client, 50)
    big = register(client, 500)
    result = ok(pick(client, 100))
    assert result["source_roll_id"] == big["roll_id"]
    assert ok(client.get(f"/api/v1/rolls/{small['roll_id']}"))["status"] == "in_stock"


def test_pick_chooses_smallest_start_within_the_chosen_roll(client):
    roll = register(client, 1000)
    defect(client, roll["roll_id"], 100, 200)
    defect(client, roll["roll_id"], 400, 450)
    result = ok(pick(client, 150))
    # Free gaps: [0,100) too short, [200,400) fits at 200, [450,1000) at 450.
    assert (result["start_mm"], result["end_mm"]) == (200, 350)


def test_pick_never_stitches_non_adjacent_intervals(client):
    roll = register(client, 1000)
    # Two 100 mm free gaps with 100 mm of defect between them.  Total free is
    # 200 mm but no single contiguous 200 mm interval exists.
    defect(client, roll["roll_id"], 100, 900)
    assert pick(client, 200).status_code == 409
    # 100 mm still works on both sides; smallest start wins.
    result = ok(pick(client, 100))
    assert (result["start_mm"], result["end_mm"]) == (0, 100)


def test_pick_fails_when_defect_covers_entire_stock(client):
    roll = register(client, 100)
    defect(client, roll["roll_id"], 0, 100)
    assert pick(client, 10).status_code == 409
    # Unrelated roll still usable.
    other = register(client, 100)
    result = ok(pick(client, 10))
    assert result["source_roll_id"] == other["roll_id"]


def test_pick_avoids_defect_registered_after_cut_and_join(client):
    a = register(client, 400)
    b = register(client, 400)
    left, right = cut(client, a["roll_id"], [200, 200])
    merged = join(client, [right["roll_id"], b["roll_id"]])
    defect(client, a["roll_id"], 150, 250)

    # On `merged`, the defect occupies stock [0, 50) (right = origin 200..400
    # starts at stock 0).  Free interval starts at 50.
    result = ok(pick(client, 400))
    assert result["source_roll_id"] == merged["roll_id"]
    assert result["start_mm"] == 50
    assert result["fragments"][0] == {
        "seq": 0,
        "origin_roll_id": a["roll_id"],
        "origin_start_mm": 250,
        "length_mm": 150,
    }
    assert result["fragments"][1] == {
        "seq": 1,
        "origin_roll_id": b["roll_id"],
        "origin_start_mm": 0,
        "length_mm": 250,
    }
    # left (roll 3) was lower-numbered and in stock, but could not fit 400.
    assert ok(client.get(f"/api/v1/rolls/{left['roll_id']}"))["status"] == "in_stock"


def test_pick_validates_length(client):
    assert client.post("/api/v1/picks", json={"length_mm": 0}).status_code == 422
    assert client.post("/api/v1/picks", json={"length_mm": -1}).status_code == 422
    assert client.post("/api/v1/picks", json={"length_mm": 1.5}).status_code == 422
    assert client.post("/api/v1/picks", json={"length_mm": 5}).status_code == 409


def test_pick_remainder_numbers_are_fresh_and_never_reused(client):
    roll = register(client, 300)
    result = ok(pick(client, 100))
    remainder = result["remainders"][0]
    assert remainder["roll_id"] != roll["roll_id"]
    second = ok(pick(client, 100))
    assert second["remainders"][0]["roll_id"] > remainder["roll_id"]


def test_pick_record_is_immutable(client):
    roll = register(client, 300)
    result = ok(pick(client, 100))
    from app.db import connect

    conn = connect(client.app.state.db_path)
    try:
        try:
            conn.execute("UPDATE picks SET length_mm = 999 WHERE id = ?", (result["pick_id"],))
        except sqlite3.DatabaseError:
            pass
        else:  # pragma: no cover
            raise AssertionError("pick record was mutable")
        try:
            conn.execute(
                "DELETE FROM pick_fragments WHERE pick_id = ?", (result["pick_id"],)
            )
        except sqlite3.DatabaseError:
            pass
        else:  # pragma: no cover
            raise AssertionError("pick fragments were deletable")
    finally:
        conn.close()

    fetched = ok(client.get(f"/api/v1/picks/{result['pick_id']}"))
    assert fetched["length_mm"] == 100
