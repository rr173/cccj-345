"""Production work orders: whole-order reservation and hand-over.

The end-to-end API use case:

1. stock arrives;
2. a work order is created and every item is reserved at once;
3. ordinary picking shares the unreserved paper;
4. inspection / cutting / joining happen while the reservation stays put;
5. blocked orders can be re-reserved;
6. the whole order is picked out in one hand-over.
"""

from __future__ import annotations

import sqlite3

from .conftest import (
    assert_piece_chain,
    cancel_work_order,
    create_work_order,
    cut,
    defect,
    get_work_order,
    item_spans,
    join,
    ok,
    pick,
    pick_work_order,
    re_reserve_work_order,
    register,
)


def revoke_defect(client, defect_id, inspector="inspector-a"):
    return ok(
        client.post(
            f"/api/v1/defects/{defect_id}/revoke", json={"inspector": inspector}
        )
    )


# ---------------------------------------------------------------------------
# creation and the lexicographically smallest whole-order plan
# ---------------------------------------------------------------------------


def test_create_reserves_every_item_on_one_roll_in_item_order(client):
    roll = register(client, 1000)
    view = ok(create_work_order(client, "WO-1", [300, 200]))
    assert view["work_order_no"] == "WO-1"
    assert view["status"] == "reserved"
    assert view["item_count"] == 2
    # Items are numbered by input order and both come from the one roll.
    assert item_spans(view) == [(roll["roll_id"], 0, 300), (roll["roll_id"], 300, 500)]
    assert [i["item_no"] for i in view["items"]] == [1, 2]
    for item in view["items"]:
        assert item["fragments"][0]["origin_roll_id"] == roll["roll_id"]


def test_create_rejects_duplicate_work_order_number(client):
    register(client, 1000)
    first = ok(create_work_order(client, "WO-1", [10]))
    assert first["work_order_no"] == "WO-1"
    again = create_work_order(client, "WO-1", [10])
    assert again.status_code == 409
    # The same number cannot be used for a second order, and the rejected
    # request wrote nothing.
    assert client.get("/api/v1/work-orders").json() == [first]
    other = ok(create_work_order(client, "WO-2", [10]))
    assert item_spans(other) == [(1, 10, 20)]


def test_item_count_and_length_validation(client):
    register(client, 1000)
    assert create_work_order(client, "WO", []).status_code == 422
    assert create_work_order(client, " WO2", [0]).status_code == 400
    assert create_work_order(client, " WO3", [-1]).status_code == 400
    assert create_work_order(client, " WO4", [1.5]).status_code == 422
    too_many = create_work_order(client, "WO5", [1] * 13)
    assert too_many.status_code == 422
    assert create_work_order(client, "  ", [1]).status_code == 400
    # The whole rejected set wrote nothing.
    assert client.get("/api/v1/work-orders").json() == []


def test_create_accepts_structured_items(client):
    roll = register(client, 100)
    view = ok(create_work_order(client, "WO", [{"length_mm": 30}]))
    assert item_spans(view) == [(roll["roll_id"], 0, 30)]
    assert view["items"][0]["length_mm"] == 30


def test_twelve_items_are_accepted(client):
    roll = register(client, 120)
    view = ok(create_work_order(client, "WO", [10] * 12))
    assert len(view["items"]) == 12
    assert item_spans(view) == [
        (roll["roll_id"], i * 10, (i + 1) * 10) for i in range(12)
    ]


def test_reservation_may_cross_a_joint_inside_one_roll(client):
    a = register(client, 400)
    b = register(client, 400)
    joined = join(client, [a["roll_id"], b["roll_id"]])
    # Block the first 350 mm so item 1 must straddle the joint.
    defect(client, a["roll_id"], 0, 350)
    view = ok(create_work_order(client, "WO", [100]))
    item = view["items"][0]
    assert (item["roll_id"], item["start_mm"], item["end_mm"]) == (
        joined["roll_id"],
        350,
        450,
    )
    assert [
        (f["origin_roll_id"], f["origin_start_mm"], f["length_mm"])
        for f in item["fragments"]
    ] == [(a["roll_id"], 350, 50), (b["roll_id"], 0, 50)]


def test_lexicographic_minimum_uses_roll_number_then_start(client):
    a = register(client, 100)  # roll 1
    b = register(client, 100)  # roll 2
    view = ok(create_work_order(client, "WO", [100, 100]))
    # Item 1 takes the smallest possible (roll, start); item 2 continues there.
    assert item_spans(view) == [(a["roll_id"], 0, 100), (b["roll_id"], 0, 100)]


def test_first_choice_is_backtracked_instead_of_reporting_shortage(client):
    # The naive greedy: item 1 takes roll 1 (12 mm at start 0), leaving only 4
    # mm segments on both rolls for a 10 mm item.  A complete search must
    # instead give item 1 the 4 mm roll and item 2 the 10 mm on roll 1.
    small = register(client, 12)
    big = register(client, 4)
    view = ok(create_work_order(client, "WO", [4, 10]))
    assert item_spans(view) == [(2, 0, 4), (1, 0, 10)]


def test_repeated_rolls_and_starts_tie_break_in_item_order(client):
    # Two identical 100 mm rolls.  Items 1 and 2 both 50 mm: lexicographic
    # minimum is item1 (roll1,0), item2 (roll1,50) -- not (roll1,0),(roll2,0).
    register(client, 100)
    register(client, 100)
    view = ok(create_work_order(client, "WO", [50, 50]))
    assert item_spans(view) == [(1, 0, 50), (1, 50, 100)]


def test_shortage_leaves_no_partial_reservation(client):
    roll = register(client, 1000)
    assert create_work_order(client, "WO", [400, 400, 400]).status_code == 409
    # Nothing was reserved and the roll is still fully free for ordinary use.
    assert ok(pick(client, 1000))["start_mm"] == 0


def test_defect_shapes_the_plan_and_shortage_respects_it(client):
    roll = register(client, 1000)
    defect(client, roll["roll_id"], 100, 250)
    # Two 500 mm items cannot fit: free gaps are [0,100), [250,1000) (750).
    assert create_work_order(client, "WO", [500, 500]).status_code == 409
    # A 700 mm item fits in [250,1000); a 100 mm item then fits in [0,100).
    view = ok(create_work_order(client, "WO2", [700, 100]))
    assert item_spans(view) == [(roll["roll_id"], 250, 950), (roll["roll_id"], 0, 100)]


# ---------------------------------------------------------------------------
# ordinary picking shares unreserved paper, keeps its old order
# ---------------------------------------------------------------------------


def test_ordinary_pick_skips_reservation_but_keeps_smallest_start(client):
    roll = register(client, 1000)
    ok(create_work_order(client, "WO", [200]))
    # Item 1 reserved roll 1 [0,200).  Ordinary pick takes [200, ...).
    picked = ok(pick(client, 100))
    assert picked["source_roll_id"] == roll["roll_id"]
    assert picked["start_mm"] == 200


def test_ordinary_pick_prefers_lower_roll_not_reserved(client):
    first = register(client, 100)
    second = register(client, 200)
    ok(create_work_order(client, "WO", [100]))  # reserves roll 1 [0,100)
    picked = ok(pick(client, 100))
    assert picked["source_roll_id"] == second["roll_id"]
    assert picked["start_mm"] == 0
    assert ok(client.get(f"/api/v1/rolls/{first['roll_id']}"))["status"] == "in_stock"


def test_ordinary_pick_cannot_take_reserved_paper_even_when_it_is_all_that_fits(client):
    roll = register(client, 300)
    ok(create_work_order(client, "WO", [200]))  # reserves [0,200)
    # Only [200,300) is unreserved, so a 250 mm ordinary pick must fail.
    assert pick(client, 250).status_code == 409
    assert ok(pick(client, 100))["start_mm"] == 200


def test_two_work_orders_never_overlap(client):
    roll = register(client, 100)
    first = ok(create_work_order(client, "WO-1", [40]))
    second = ok(create_work_order(client, "WO-2", [40]))
    assert item_spans(first) == [(roll["roll_id"], 0, 40)]
    assert item_spans(second) == [(roll["roll_id"], 40, 80)]
    # A third 40 mm order can still use [80,100).
    third = ok(create_work_order(client, "WO-3", [20]))
    assert item_spans(third) == [(roll["roll_id"], 80, 100)]
    assert create_work_order(client, "WO-4", [20]).status_code == 409


# ---------------------------------------------------------------------------
# location after cutting and joining
# ---------------------------------------------------------------------------


def test_cut_outside_reservation_can_still_be_performed(client):
    roll = register(client, 100)
    ok(create_work_order(client, "WO", [40]))  # reserved [0,40)
    pieces = cut(client, roll["roll_id"], [40, 60])
    # The reserved span is exactly the first piece.
    view = get_work_order(client, "WO")
    assert item_spans(view) == [(pieces[0]["roll_id"], 0, 40)]
    assert view["status"] == "reserved"


def test_cut_inside_reservation_is_rejected_and_writes_nothing(client):
    roll = register(client, 100)
    ok(create_work_order(client, "WO", [40]))  # reserved [0,40)
    inside = client.post(
        f"/api/v1/rolls/{roll['roll_id']}/cuts", json={"lengths_mm": [20, 80]}
    )
    assert inside.status_code == 409
    assert ok(client.get(f"/api/v1/rolls/{roll['roll_id']}"))["status"] == "in_stock"
    # A cut exactly at the reservation boundary is fine.
    assert client.post(
        f"/api/v1/rolls/{roll['roll_id']}/cuts", json={"lengths_mm": [40, 60]}
    ).status_code == 201


def test_join_keeps_same_material_and_reports_new_position(client):
    a = register(client, 50)
    b = register(client, 50)
    ok(create_work_order(client, "WO", [50]))  # reserve a [0,50)
    joined = join(client, [a["roll_id"], b["roll_id"]])
    view = get_work_order(client, "WO")
    assert item_spans(view) == [(joined["roll_id"], 0, 50)]
    assert view["items"][0]["fragments"][0]["origin_roll_id"] == a["roll_id"]


def test_pick_of_neighbouring_paper_renumbers_roll_and_keeps_reservation(client):
    roll = register(client, 300)
    ok(create_work_order(client, "WO", [100]))  # reserved [0,100)
    picked = ok(pick(client, 100))
    assert picked["start_mm"] == 100
    remainder = picked["remainders"][0]
    view = get_work_order(client, "WO")
    # Same material [0,100), now the remainder roll after the ordinary pick.
    assert item_spans(view) == [(remainder["roll_id"], 0, 100)]
    assert view["items"][0]["fragments"][0]["origin_start_mm"] == 0


def test_pick_out_works_after_join_renumbering(client):
    a = register(client, 50)
    b = register(client, 50)
    ok(create_work_order(client, "WO", [50]))
    joined = join(client, [a["roll_id"], b["roll_id"]])
    result = ok(pick_work_order(client, "WO"))
    handover = result["handovers"][0]
    assert handover["source_roll_id"] == joined["roll_id"]
    assert (handover["start_mm"], handover["end_mm"], handover["length_mm"]) == (
        0,
        50,
        50,
    )


# ---------------------------------------------------------------------------
# defects: blocked status, restoration and re-reservation
# ---------------------------------------------------------------------------


def test_defect_on_reservation_blocks_but_keeps_the_reservation(client):
    roll = register(client, 200)
    ok(create_work_order(client, "WO", [100, 100]))
    d = defect(client, roll["roll_id"], 10, 20)  # hits item 1
    view = get_work_order(client, "WO")
    assert view["status"] == "blocked"
    assert view["blocked"] is True
    assert view["stored_status"] == "reserved"
    assert view["items"][0]["blocked"] is True
    assert view["items"][0]["blocking_defects"][0]["defect_id"] == d["defect_id"]
    assert view["items"][1]["blocked"] is False
    # The reservation itself is unchanged.
    assert item_spans(view) == [(roll["roll_id"], 0, 100), (roll["roll_id"], 100, 200)]
    # A blocked order cannot be picked out.
    assert pick_work_order(client, "WO").status_code == 409
    # And its paper is not open to ordinary picking.
    assert pick(client, 400).status_code == 409


def test_revoking_the_defect_restores_pickability(client):
    roll = register(client, 200)
    ok(create_work_order(client, "WO", [100]))
    d = defect(client, roll["roll_id"], 0, 50)
    assert get_work_order(client, "WO")["status"] == "blocked"
    revoke_defect(client, d["defect_id"])
    view = get_work_order(client, "WO")
    assert view["status"] == "reserved"
    assert view["blocked"] is False
    assert ok(pick_work_order(client, "WO"))["status"] == "picked"


def test_a_second_still_active_defect_keeps_the_order_blocked(client):
    roll = register(client, 200)
    ok(create_work_order(client, "WO", [100]))
    d1 = defect(client, roll["roll_id"], 0, 50, inspector="alice")
    defect(client, roll["roll_id"], 60, 80, inspector="bob")
    revoke_defect(client, d1["defect_id"], inspector="alice")
    # The overlapping bob defect still hits the reservation.
    view = get_work_order(client, "WO")
    assert view["status"] == "blocked"
    assert view["items"][0]["blocking_defects"][0]["origin_roll_id"] == roll["roll_id"]


def test_defect_on_unreserved_paper_does_not_block(client):
    roll = register(client, 200)
    ok(create_work_order(client, "WO", [100]))
    defect(client, roll["roll_id"], 150, 180)
    assert get_work_order(client, "WO")["status"] == "reserved"


def test_re_reserve_succeeds_using_the_orders_own_paper(client):
    a = register(client, 10)
    b = register(client, 10)
    ok(create_work_order(client, "WO", [5, 5]))
    # Both items were placed on roll 1; roll 2 is spare.
    assert item_spans(get_work_order(client, "WO")) == [(a["roll_id"], 0, 5), (a["roll_id"], 5, 10)]
    d = defect(client, a["roll_id"], 0, 5)  # blocks item 1
    assert get_work_order(client, "WO")["status"] == "blocked"
    # Re-reserve may use the order's own paper, so item 2 stays on roll 1 and
    # item 1 moves to the lowest usable placement, roll 2.
    view = ok(re_reserve_work_order(client, "WO"))
    assert view["status"] == "reserved"
    assert item_spans(view) == [(a["roll_id"], 5, 10), (b["roll_id"], 0, 5)]
    assert ok(pick_work_order(client, "WO"))["status"] == "picked"


def test_re_reserve_failure_keeps_the_old_reservation_entirely(client):
    roll = register(client, 10)
    ok(create_work_order(client, "WO", [10]))
    d = defect(client, roll["roll_id"], 0, 10)
    before = get_work_order(client, "WO")
    response = re_reserve_work_order(client, "WO")
    assert response.status_code == 409
    after = get_work_order(client, "WO")
    assert item_spans(after) == item_spans(before)
    assert after["items"][0]["fragments"] == before["items"][0]["fragments"]
    assert after["status"] == "blocked"
    # Revocation then makes the untouched original reservation usable again.
    revoke_defect(client, d["defect_id"])
    assert ok(pick_work_order(client, "WO"))["status"] == "picked"


def test_re_reserve_rejects_finished_orders(client):
    register(client, 100)
    ok(create_work_order(client, "WO", [10]))
    ok(cancel_work_order(client, "WO"))
    assert re_reserve_work_order(client, "WO").status_code == 409


# ---------------------------------------------------------------------------
# cancellation
# ---------------------------------------------------------------------------


def test_cancel_releases_the_whole_reservation(client):
    roll = register(client, 300)
    ok(create_work_order(client, "WO", [100, 100]))
    view = ok(cancel_work_order(client, "WO"))
    assert view["status"] == "cancelled"
    # The whole 300 mm is free again.
    assert ok(pick(client, 300))["start_mm"] == 0
    # Double cancel is rejected, and cancelled orders cannot be picked.
    assert cancel_work_order(client, "WO").status_code == 409
    assert pick_work_order(client, "WO").status_code == 409


def test_cancel_does_not_touch_other_orders(client):
    roll = register(client, 300)
    ok(create_work_order(client, "WO-1", [100]))
    ok(create_work_order(client, "WO-2", [100]))
    ok(cancel_work_order(client, "WO-1"))
    assert item_spans(get_work_order(client, "WO-2")) == [(roll["roll_id"], 100, 200)]
    assert pick_work_order(client, "WO-2").status_code == 201


# ---------------------------------------------------------------------------
# picking the whole order out
# ---------------------------------------------------------------------------


def test_pick_out_returns_per_item_handover_with_provenance_and_remainders(client):
    roll = register(client, 1000)
    ok(create_work_order(client, "WO", [300, 200]))
    result = ok(pick_work_order(client, "WO"))
    assert result["status"] == "picked"
    handovers = result["handovers"]
    assert [h["item_no"] for h in handovers] == [1, 2]
    assert handovers[0]["source_roll_id"] == roll["roll_id"]
    assert (handovers[0]["start_mm"], handovers[0]["end_mm"]) == (0, 300)
    assert handovers[0]["fragments"] == [
        {
            "seq": 0,
            "origin_roll_id": roll["roll_id"],
            "origin_start_mm": 0,
            "length_mm": 300,
        }
    ]
    assert handovers[0]["remainders"][0]["pieces"][0]["origin_start_mm"] == 300
    # Item 2 comes out of the fresh remainder that item 1 left behind.
    assert handovers[1]["length_mm"] == 200
    assert handovers[1]["start_mm"] == 0
    assert handovers[1]["fragments"][0]["origin_start_mm"] == 300
    for handover in handovers:
        for remainder in handover["remainders"]:
            assert_piece_chain(remainder)


def test_pick_out_is_single_internal_handover_and_cannot_repeat(client):
    register(client, 200)
    ok(create_work_order(client, "WO", [100]))
    result = ok(pick_work_order(client, "WO"))
    assert result["handovers"][0]["customer_id"] is None
    pick_id = result["handovers"][0]["pick_id"]
    stored = ok(client.get(f"/api/v1/picks/{pick_id}"))
    assert stored["customer_id"] is None
    assert stored["fragments"][0]["origin_start_mm"] == 0
    # Picking out a second time is rejected; the order is finished.
    assert pick_work_order(client, "WO").status_code == 409
    # The audit hand-over row cannot be duplicated at the API either.
    assert client.get(f"/api/v1/picks/{pick_id}").status_code == 200
    assert ok(client.get("/api/v1/work-orders"))[0]["status"] == "picked"


def test_pick_out_leaves_other_orders_reservation_on_remainder(client):
    roll = register(client, 500)
    ok(create_work_order(client, "WO-1", [100]))
    ok(create_work_order(client, "WO-2", [100]))  # reserved [100,200)
    result = ok(pick_work_order(client, "WO-1"))
    remainder = result["handovers"][0]["remainders"][0]
    view = get_work_order(client, "WO-2")
    # WO-2's paper is now the prefix of the remainder roll, starting at 0.
    assert item_spans(view) == [(remainder["roll_id"], 0, 100)]
    assert remainder["length_mm"] == 400
    assert ok(pick_work_order(client, "WO-2"))["status"] == "picked"


def test_pick_out_fails_completely_when_one_item_is_blocked(client):
    roll = register(client, 200)
    ok(create_work_order(client, "WO", [100, 100]))
    d = defect(client, roll["roll_id"], 150, 160)  # only item 2
    response = pick_work_order(client, "WO")
    assert response.status_code == 409
    # No item was handed over and the order still stands as reserved.
    view = get_work_order(client, "WO")
    assert view["status"] == "blocked"
    assert item_spans(view) == [(roll["roll_id"], 0, 100), (roll["roll_id"], 100, 200)]
    assert client.get("/api/v1/picks").json() == []
    revoke_defect(client, d["defect_id"])
    assert ok(pick_work_order(client, "WO"))["status"] == "picked"


def test_work_order_lookup_and_list(client):
    register(client, 100)
    ok(create_work_order(client, "A", [10]))
    ok(create_work_order(client, "B", [20]))
    listed = ok(client.get("/api/v1/work-orders"))
    assert [w["work_order_no"] for w in listed] == ["A", "B"]
    assert client.get("/api/v1/work-orders/NOPE").status_code == 404


def test_work_order_records_are_immutable(client):
    from app.db import connect

    register(client, 100)
    ok(create_work_order(client, "WO", [10]))
    conn = connect(client.app.state.db_path)
    try:
        for statement, params in [
            ("UPDATE work_orders SET work_order_no = 'X' WHERE work_order_no = 'WO'", ()),
            ("DELETE FROM work_order_items WHERE work_order_id = 1", ()),
            ("DELETE FROM work_orders WHERE id = 1", ()),
        ]:
            try:
                conn.execute(statement, params)
            except sqlite3.DatabaseError:
                pass
            else:  # pragma: no cover - triggers must fire
                raise AssertionError(f"write was unexpectedly allowed: {statement}")
        assert conn.execute("SELECT status FROM work_orders").fetchone()[0] == "reserved"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# additional cross-roll and interaction cases
# ---------------------------------------------------------------------------


def test_cut_between_two_items_puts_each_in_its_own_roll(client):
    roll = register(client, 100)
    ok(create_work_order(client, "WO", [40, 30]))  # [0,40) and [40,70)
    pieces = cut(client, roll["roll_id"], [40, 60])
    view = get_work_order(client, "WO")
    assert item_spans(view) == [
        (pieces[0]["roll_id"], 0, 40),
        (pieces[1]["roll_id"], 0, 30),
    ]
    result = ok(pick_work_order(client, "WO"))
    assert [h["source_roll_id"] for h in result["handovers"]] == [
        pieces[0]["roll_id"],
        pieces[1]["roll_id"],
    ]
    assert [h["start_mm"] for h in result["handovers"]] == [0, 0]


def test_cut_checks_reservations_of_every_order(client):
    roll = register(client, 100)
    first = ok(create_work_order(client, "WO-1", [20]))  # [0,20)
    second = ok(create_work_order(client, "WO-2", [20]))  # [20,40)
    # A cut at 10 mm falls inside WO-1's item even though it is outside WO-2's.
    inside = client.post(
        f"/api/v1/rolls/{roll['roll_id']}/cuts", json={"lengths_mm": [10, 90]}
    )
    assert inside.status_code == 409
    # A cut at 20 mm is a boundary of both items and is allowed.
    assert client.post(
        f"/api/v1/rolls/{roll['roll_id']}/cuts", json={"lengths_mm": [20, 80]}
    ).status_code == 201
    pieces = ok(client.get("/api/v1/rolls"))
    assert len(pieces) >= 2
    assert item_spans(get_work_order(client, "WO-1"))[0][1:] == (0, 20)
    assert item_spans(get_work_order(client, "WO-2"))[0][1:] == (0, 20)


def test_re_reserve_cannot_take_another_orders_paper(client):
    roll = register(client, 100)
    blocking = ok(create_work_order(client, "WO-A", [50]))  # [0,50)
    other = ok(create_work_order(client, "WO-B", [50]))  # [50,100)
    d = defect(client, roll["roll_id"], 0, 50)  # blocks WO-A only
    assert get_work_order(client, "WO-A")["status"] == "blocked"
    assert get_work_order(client, "WO-B")["status"] == "reserved"
    response = re_reserve_work_order(client, "WO-A")
    # WO-A's own paper is blocked and WO-B's paper is not available, so this
    # must fail and leave both reservations untouched.
    assert response.status_code == 409
    assert item_spans(get_work_order(client, "WO-A")) == [(roll["roll_id"], 0, 50)]
    assert item_spans(get_work_order(client, "WO-B")) == [(roll["roll_id"], 50, 100)]


def test_re_reserve_after_revocation_is_idempotent_on_reserved_order(client):
    roll = register(client, 200)
    view = ok(create_work_order(client, "WO", [100, 100]))
    again = ok(re_reserve_work_order(client, "WO"))
    # Nothing changed: the same physical plan is reproduced.
    assert item_spans(again) == item_spans(view)


def test_work_order_can_be_queried_by_integer_number(client):
    register(client, 100)
    view = ok(create_work_order(client, 7, [10]))
    assert view["work_order_no"] == "7"
    assert ok(client.get("/api/v1/work-orders/7"))["work_order_no"] == "7"


def test_items_on_different_rolls_are_picked_out_together(client):
    a = register(client, 50)
    b = register(client, 50)
    view = ok(create_work_order(client, "WO", [50, 50]))
    assert item_spans(view) == [(a["roll_id"], 0, 50), (b["roll_id"], 0, 50)]
    result = ok(pick_work_order(client, "WO"))
    assert [h["source_roll_id"] for h in result["handovers"]] == [
        a["roll_id"],
        b["roll_id"],
    ]
    assert all(not h["remainders"] for h in result["handovers"])


def test_blocked_work_order_still_reported_after_other_pick(client):
    roll = register(client, 500)
    view = ok(create_work_order(client, "WO", [200]))
    ok(pick(client, 100))  # takes [200,300) because [0,200) is reserved
    assert item_spans(get_work_order(client, "WO"))[0][1:] == (0, 200)
    d = defect(client, roll["roll_id"], 150, 160)
    assert get_work_order(client, "WO")["status"] == "blocked"
    assert pick_work_order(client, "WO").status_code == 409
    revoke_defect(client, d["defect_id"])
    assert ok(pick_work_order(client, "WO"))["status"] == "picked"
