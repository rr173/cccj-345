"""Stocktake (inventory count / write-off) end-to-end behaviour.

The warehouse never closes: a stocktake opens against a frozen baseline of
in-stock rolls, ordinary operations continue, and posting settles in the
baseline's origin coordinates.
"""

from __future__ import annotations

import pytest

from .conftest import (
    assert_piece_chain,
    create_work_order,
    cut,
    defect,
    disposition,
    get_stocktake,
    get_work_order,
    join,
    ok,
    open_stocktake,
    pick,
    pick_to_customer,
    pick_work_order,
    post_stocktake,
    recall,
    register,
    release,
    re_reserve_work_order,
    seen,
)


# ---------------------------------------------------------------------------
# opening and the immutable baseline
# ---------------------------------------------------------------------------


def test_open_snapshots_roll_lengths_and_provenance(client):
    roll = register(client, 1000)
    view = ok(open_stocktake(client, "ST-1", [roll["roll_id"]]))
    assert view["status"] == "open"
    assert view["stocktake_no"] == "ST-1"
    baseline = view["baseline"]
    assert [b["roll_id"] for b in baseline] == [roll["roll_id"]]
    piece = baseline[0]["pieces"][0]
    assert (
        piece["origin_roll_id"],
        piece["origin_start_mm"],
        piece["length_mm"],
    ) == (roll["roll_id"], 0, 1000)
    # An open stocktake has no settlement yet.
    assert "settlement" not in view


def test_open_accepts_several_rolls_and_keeps_input_order(client):
    a = register(client, 100)
    b = register(client, 200)
    view = ok(open_stocktake(client, "ST", [b["roll_id"], a["roll_id"]]))
    assert [b["roll_id"] for b in view["baseline"]] == [b["roll_id"], a["roll_id"]]


def test_same_stocktake_number_opens_only_once(client):
    roll = register(client, 100)
    ok(open_stocktake(client, "ST", [roll["roll_id"]]))
    again = open_stocktake(client, "ST", [roll["roll_id"]])
    assert again.status_code == 409
    # Nothing was duplicated.
    listed = ok(client.get("/api/v1/stocktakes"))
    assert [s["stocktake_no"] for s in listed] == ["ST"]


def test_open_validates_its_inputs(client):
    roll = register(client, 100)
    assert open_stocktake(client, "ST", []).status_code == 422
    assert open_stocktake(client, "ST", [999]).status_code == 404
    assert open_stocktake(client, "ST", [roll["roll_id"], roll["roll_id"]]).status_code == 400
    assert open_stocktake(client, "   ", [roll["roll_id"]]).status_code == 400
    # A consumed roll cannot be baselined.
    ok(pick(client, 100))
    assert open_stocktake(client, "ST2", [roll["roll_id"]]).status_code == 409


def test_integer_stocktake_number_is_accepted_and_normalised(client):
    register(client, 100)
    view = ok(open_stocktake(client, 77, [1]))
    assert view["stocktake_no"] == "77"
    assert get_stocktake(client, 77)["stocktake_id"] == view["stocktake_id"]


# ---------------------------------------------------------------------------
# basic posting and the variance voucher
# ---------------------------------------------------------------------------


def test_posting_splits_baseline_into_seen_and_missing_and_deducts(client):
    register(client, 1000)
    ok(open_stocktake(client, "ST", [1]))
    result = ok(
        post_stocktake(client, "ST", [seen(1, 0, 500)])
    )
    settlement = result["settlement"]
    assert settlement["missing"] == [
        {
            "origin_roll_id": 1,
            "origin_start_mm": 500,
            "origin_end_mm": 1000,
            "length_mm": 500,
        }
    ]
    assert settlement["seen"] == [
        {
            "origin_roll_id": 1,
            "origin_start_mm": 0,
            "origin_end_mm": 500,
            "length_mm": 500,
        }
    ]
    assert settlement["excluded"] == []
    # The source roll is consumed and the surviving prefix is a fresh roll.
    kinds = {(a["roll_id"], a["kind"]) for a in settlement["affected_rolls"]}
    assert (1, "consumed") in kinds
    stock = ok(client.get("/api/v1/rolls"))
    assert len(stock) == 1
    remainder = stock[0]
    assert remainder["length_mm"] == 500
    assert_piece_chain(remainder)
    assert remainder["pieces"][0]["origin_start_mm"] == 0
    assert remainder["pieces"][0]["origin_end_mm"] == 500


def test_missing_middle_leaves_two_separate_remainders_with_a_gap(client):
    register(client, 1000)
    ok(open_stocktake(client, "ST", [1]))
    result = ok(
        post_stocktake(
            client,
            "ST",
            [seen(1, 0, 200), seen(1, 800, 1000)],
        )
    )
    remainders = result["settlement"]["remainder_rolls"]
    # The gap is never bridged into one roll.
    assert [r["length_mm"] for r in remainders] == [200, 200]
    origins = [
        (r["pieces"][0]["origin_start_mm"], r["pieces"][0]["origin_end_mm"])
        for r in remainders
    ]
    assert origins == [(0, 200), (800, 1000)]
    for remainder in remainders:
        assert_piece_chain(remainder)
    stock = ok(client.get("/api/v1/rolls"))
    assert sorted(r["roll_id"] for r in stock) == sorted(
        r["roll_id"] for r in remainders
    )


def test_reporting_everything_seen_writes_nothing_off(client):
    register(client, 500)
    ok(open_stocktake(client, "ST", [1]))
    result = ok(post_stocktake(client, "ST", [seen(1, 0, 500)]))
    assert result["settlement"]["missing"] == []
    assert result["settlement"]["variance_voucher"] == []
    stock = ok(client.get("/api/v1/rolls"))
    assert [r["roll_id"] for r in stock] == [1]
    assert stock[0]["length_mm"] == 500


def test_reporting_nothing_seen_writes_the_whole_baseline_off(client):
    register(client, 300)
    ok(open_stocktake(client, "ST", [1]))
    result = ok(post_stocktake(client, "ST", []))
    missing = result["settlement"]["missing"]
    assert [(m["origin_start_mm"], m["origin_end_mm"]) for m in missing] == [(0, 300)]
    assert ok(client.get("/api/v1/rolls")) == []


def test_overlapping_unordered_ranges_are_normalised(client):
    register(client, 1000)
    ok(open_stocktake(client, "ST", [1]))
    result = ok(
        post_stocktake(
            client,
            "ST",
            [
                seen(1, 600, 900),
                seen(1, 0, 300),
                seen(1, 200, 700),  # overlaps both, union is [0,900)
            ],
        )
    )
    missing = result["settlement"]["missing"]
    assert [(m["origin_start_mm"], m["origin_end_mm"]) for m in missing] == [
        (900, 1000)
    ]


def test_missing_whole_roll_is_allowed(client):
    register(client, 400)
    ok(open_stocktake(client, "ST", [1]))
    result = ok(post_stocktake(client, "ST", []))
    assert result["settlement"]["missing"][0]["length_mm"] == 400
    assert ok(client.get("/api/v1/rolls")) == []


# ---------------------------------------------------------------------------
# report validation against the baseline
# ---------------------------------------------------------------------------


def test_report_outside_the_baseline_is_rejected_and_writes_nothing(client):
    register(client, 100)
    other = register(client, 100)
    ok(open_stocktake(client, "ST", [1]))
    response = post_stocktake(client, "ST", [seen(other["roll_id"], 0, 10)])
    assert response.status_code == 400
    response = post_stocktake(client, "ST", [seen(1, 0, 101)])
    assert response.status_code == 400
    response = post_stocktake(client, "ST", [seen(1, 50, 50)])
    assert response.status_code == 400
    # The stocktake is still open and stock is untouched.
    assert get_stocktake(client, "ST")["status"] == "open"
    assert ok(client.get("/api/v1/rolls/1"))["status"] == "in_stock"


def test_post_unknown_stocktake_returns_404(client):
    assert post_stocktake(client, "NOPE", []).status_code == 404


# ---------------------------------------------------------------------------
# cuts and joins between opening and posting never move material out of scope
# ---------------------------------------------------------------------------


def test_cut_and_join_keep_material_in_scope_and_settlement_uses_origin_coords(client):
    a = register(client, 400)
    b = register(client, 400)
    ok(open_stocktake(client, "ST", [a["roll_id"], b["roll_id"]]))
    left, right = cut(client, a["roll_id"], [200, 200])
    merged = join(client, [right["roll_id"], b["roll_id"]])
    # Baseline coords: report roll a [0,200) seen (the left remainder) and
    # all of roll b seen.  Origin a[200,400) is therefore missing even though
    # it currently lives inside the joined roll.
    result = ok(
        post_stocktake(
            client,
            "ST",
            [seen(a["roll_id"], 0, 200), seen(b["roll_id"], 0, 400)],
        )
    )
    missing = result["settlement"]["missing"]
    assert [(m["origin_roll_id"], m["origin_start_mm"], m["origin_end_mm"]) for m in missing] == [
        (a["roll_id"], 200, 400)
    ]
    # The joined roll is consumed; its surviving piece (all of origin b)
    # becomes a standalone remainder keeping b's provenance.
    stock = ok(client.get("/api/v1/rolls"))
    by_origin = {
        p["origin_roll_id"]: roll
        for roll in stock
        for p in roll["pieces"]
    }
    assert left["roll_id"] in {r["roll_id"] for r in stock}
    assert by_origin[b["roll_id"]]["length_mm"] == 400
    assert by_origin[b["roll_id"]]["pieces"][0]["origin_roll_id"] == b["roll_id"]
    assert merged["roll_id"] not in {r["roll_id"] for r in stock}


def test_missing_piece_inside_joined_roll_deducts_from_actual_roll(client):
    register(client, 1000)
    ok(open_stocktake(client, "ST", [1]))
    parts = cut(client, 1, [250, 250, 250, 250])
    # Join the second and fourth quarters: origins [250,500) and [750,1000).
    joined = join(client, [parts[1]["roll_id"], parts[3]["roll_id"]])
    result = ok(
        post_stocktake(
            client,
            "ST",
            [seen(1, 0, 250), seen(1, 250, 500)],
        )
    )
    missing = result["settlement"]["missing"]
    assert [(m["origin_start_mm"], m["origin_end_mm"]) for m in missing] == [
        (500, 1000)
    ]
    affected = {a["roll_id"]: a["kind"] for a in result["settlement"]["affected_rolls"]}
    assert affected[joined["roll_id"]] == "consumed"
    stock = ok(client.get("/api/v1/rolls"))
    # Surviving quarters [0,250) and [250,500) are separate numbered rolls.
    survivors = sorted(
        (p["origin_start_mm"], roll["length_mm"])
        for roll in stock
        for p in roll["pieces"]
    )
    assert survivors == [(0, 250), (250, 250)]


# ---------------------------------------------------------------------------
# material that left the scope after opening
# ---------------------------------------------------------------------------


def test_picked_material_after_opening_is_excluded_not_missing(client):
    register(client, 1000)
    ok(open_stocktake(client, "ST", [1]))
    picked = ok(pick(client, 300))  # origin [0,300) leaves stock
    # Report the whole baseline as seen anyway.
    result = ok(post_stocktake(client, "ST", [seen(1, 0, 1000)]))
    excluded = result["settlement"]["excluded"]
    assert [(e["origin_start_mm"], e["origin_end_mm"], e["reason"]) for e in excluded] == [
        (0, 300, "picked")
    ]
    assert excluded[0]["picks"][0]["pick_id"] == picked["pick_id"]
    assert result["settlement"]["missing"] == []
    # The post-open pick's remainder is untouched.
    stock = ok(client.get("/api/v1/rolls"))
    assert [r["length_mm"] for r in stock] == [700]


def test_picked_then_released_back_material_stays_excluded(client):
    register(client, 1000)
    ok(open_stocktake(client, "ST", [1]))
    picked = pick_to_customer(client, 100, "CUST-A")
    d = defect(client, 1, 0, 50)
    r = ok(recall(client, d["defect_id"]))
    ok(
        disposition(
            client,
            r["recall_id"],
            "CUST-A",
            picked["pick_id"],
            0,
            50,
            kind="returned",
        )
    )
    quarantine = ok(client.get("/api/v1/quarantine"))[0]
    ok(client.post(
        f"/api/v1/defects/{d['defect_id']}/revoke",
        json={"inspector": "inspector-a"},
    ))
    released = ok(
        release(client, quarantine["quarantine_item_id"], 0, 50)
    )
    result = ok(post_stocktake(client, "ST", [seen(1, 0, 1000)]))
    excluded = result["settlement"]["excluded"]
    # The whole picked span [0,100) is out of this count, including the 50 mm
    # that came back through quarantine release.
    assert [(e["origin_start_mm"], e["origin_end_mm"]) for e in excluded] == [
        (0, 100)
    ]
    assert result["settlement"]["missing"] == []
    stock = ok(client.get("/api/v1/rolls"))
    assert released["roll"]["roll_id"] in {r["roll_id"] for r in stock}


def test_material_written_off_by_an_earlier_stocktake_is_already_gone(client):
    register(client, 1000)
    ok(open_stocktake(client, "ST-1", [1]))
    ok(post_stocktake(client, "ST-1", [seen(1, 0, 500)]))
    remainder = ok(client.get("/api/v1/rolls"))[0]  # origin [0,500)
    ok(open_stocktake(client, "ST-2", [remainder["roll_id"]]))
    result = ok(post_stocktake(client, "ST-2", [seen(remainder["roll_id"], 0, 250)]))
    assert [(m["origin_start_mm"], m["origin_end_mm"]) for m in result["settlement"]["missing"]] == [
        (250, 500)
    ]
    assert result["settlement"]["excluded"] == []


def test_material_inbound_after_opening_is_not_counted(client):
    register(client, 500)
    ok(open_stocktake(client, "ST", [1]))
    later = register(client, 500)  # arrives after the baseline
    result = ok(post_stocktake(client, "ST", [seen(1, 0, 500)]))
    assert result["settlement"]["missing"] == []
    stock = ok(client.get("/api/v1/rolls"))
    assert later["roll_id"] in {r["roll_id"] for r in stock}
    # The later roll is absent from every settlement amount.
    settlement_origins = {
        x["origin_roll_id"]
        for key in ("seen", "missing")
        for x in result["settlement"][key]
    }
    assert later["roll_id"] not in settlement_origins


# ---------------------------------------------------------------------------
# idempotency and the immutable posting
# ---------------------------------------------------------------------------


def test_equivalent_report_retry_returns_the_settlement_and_does_not_deduct_again(client):
    register(client, 1000)
    ok(open_stocktake(client, "ST", [1]))
    first = ok(post_stocktake(client, "ST", [seen(1, 0, 500)]))
    stock_after_first = ok(client.get("/api/v1/rolls"))
    second = ok(
        post_stocktake(
            client,
            "ST",
            [
                seen(1, 0, 300),
                seen(1, 200, 500),  # overlapping, same effective union
            ],
        )
    )
    assert second["settlement"] == first["settlement"]
    assert ok(client.get("/api/v1/rolls")) == stock_after_first


def test_different_report_after_posting_is_rejected(client):
    register(client, 1000)
    ok(open_stocktake(client, "ST", [1]))
    ok(post_stocktake(client, "ST", [seen(1, 0, 500)]))
    response = post_stocktake(client, "ST", [seen(1, 0, 600)])
    assert response.status_code == 409
    stock = ok(client.get("/api/v1/rolls"))
    assert [r["length_mm"] for r in stock] == [500]


def test_settlement_is_queryable_by_stocktake_number(client):
    register(client, 300)
    ok(open_stocktake(client, "ST", [1]))
    ok(post_stocktake(client, "ST", [seen(1, 0, 100)]))
    view = get_stocktake(client, "ST")
    assert view["status"] == "posted"
    assert view["posted_event_id"] is not None
    assert view["request_fingerprint"] == "1:0-100"
    assert view["reports"] == [{"roll_id": 1, "start_mm": 0, "end_mm": 100}]
    assert view["settlement"]["missing"][0]["length_mm"] == 200


# ---------------------------------------------------------------------------
# work-order reservations
# ---------------------------------------------------------------------------


def test_shortage_marks_reserved_item_short_and_releases_its_surviving_paper(client):
    register(client, 200)
    ok(create_work_order(client, "WO", [200]))  # reserves the whole roll
    ok(open_stocktake(client, "ST", [1]))
    result = ok(post_stocktake(client, "ST", [seen(1, 0, 100)]))
    change = result["settlement"]["work_order_changes"][0]
    assert change["work_order_no"] == "WO"
    assert change["item_no"] == 1
    assert [(f["origin_start_mm"], f["origin_end_mm"]) for f in change["lost"]] == [
        (100, 200)
    ]
    assert [(f["origin_start_mm"], f["origin_end_mm"]) for f in change["released"]] == [
        (0, 100)
    ]
    view = get_work_order(client, "WO")
    assert view["status"] == "short"
    assert view["short_item_nos"] == [1]
    assert view["items"][0]["short"] is True
    assert view["items"][0]["roll_id"] is None
    # The surviving 100 mm went back to ordinary stock as its own roll.
    stock = ok(client.get("/api/v1/rolls"))
    assert [(r["length_mm"], r["pieces"][0]["origin_start_mm"]) for r in stock] == [
        (100, 0)
    ]


def test_short_work_order_cannot_be_picked_even_without_defects(client):
    register(client, 200)
    ok(create_work_order(client, "WO", [100, 100]))
    ok(open_stocktake(client, "ST", [1]))
    # Only item 1's paper [0,100) is seen; item 2 [100,200) is lost.
    ok(post_stocktake(client, "ST", [seen(1, 0, 100)]))
    assert pick_work_order(client, "WO").status_code == 409


def test_other_items_and_other_orders_keep_their_reservations(client):
    register(client, 300)
    ok(create_work_order(client, "WO-1", [100]))  # [0,100)
    ok(create_work_order(client, "WO-2", [100]))  # [100,200)
    ok(open_stocktake(client, "ST", [1]))
    # Lose [100,200): WO-2's item, while WO-1 stays intact.
    ok(
        post_stocktake(
            client,
            "ST",
            [seen(1, 0, 100), seen(1, 200, 300)],
        )
    )
    wo1 = get_work_order(client, "WO-1")
    assert wo1["status"] == "reserved"
    assert wo1["short_item_nos"] == []
    assert wo1["items"][0]["fragments"][0]["origin_start_mm"] == 0
    wo2 = get_work_order(client, "WO-2")
    assert wo2["status"] == "short"
    assert wo2["short_item_nos"] == [1]


def test_re_reserve_keeps_healthy_items_and_repapers_only_short_item(client):
    register(client, 300)  # roll 1
    register(client, 200)  # roll 2, spare
    ok(create_work_order(client, "WO", [100, 100]))
    ok(open_stocktake(client, "ST", [1, 2]))
    ok(
        post_stocktake(
            client,
            "ST",
            [seen(1, 0, 100), seen(2, 0, 200)],
        )
    )
    view = ok(re_reserve_work_order(client, "WO"))
    assert view["status"] == "reserved"
    assert view["short_item_nos"] == []
    # Item 1 keeps its original paper; item 2 is re-papered onto the spare.
    item1, item2 = view["items"]
    assert (item1["roll_id"], item1["start_mm"], item1["end_mm"]) == (3, 0, 100)
    assert item2["roll_id"] == 2
    assert (item2["start_mm"], item2["end_mm"]) == (0, 100)
    assert ok(pick_work_order(client, "WO"))["status"] == "picked"


def test_re_reserve_failure_keeps_the_short_state_and_all_other_reservations(client):
    register(client, 200)
    ok(create_work_order(client, "WO", [100, 100]))
    ok(open_stocktake(client, "ST", [1]))
    ok(post_stocktake(client, "ST", [seen(1, 0, 100)]))
    before = get_work_order(client, "WO")
    response = re_reserve_work_order(client, "WO")
    assert response.status_code == 409
    after = get_work_order(client, "WO")
    assert after["short_item_nos"] == [2]
    # Item 1's reservation is untouched; item 2 stays short with no location.
    assert after["items"][0] == before["items"][0]
    assert after["items"][1]["short"] is True
    assert after["items"][1]["fragments"] == []


def test_blocking_defect_still_judges_repapered_order_by_existing_rules(client):
    register(client, 300)
    spare = register(client, 200)
    ok(create_work_order(client, "WO", [100, 100]))
    ok(open_stocktake(client, "ST", [1, spare["roll_id"]]))
    ok(
        post_stocktake(
            client,
            "ST",
            [seen(1, 0, 100), seen(spare["roll_id"], 0, 200)],
        )
    )
    view = ok(re_reserve_work_order(client, "WO"))
    assert view["status"] == "reserved"
    # A later defect on the re-papered paper blocks under the ordinary rules.
    repaper_origin = view["items"][1]["fragments"][0]["origin_roll_id"]
    d = defect(client, repaper_origin, 0, 100)
    assert get_work_order(client, "WO")["status"] == "blocked"
    assert pick_work_order(client, "WO").status_code == 409
    # Revoking the defect restores pickability without another reservation.
    ok(client.post(
        f"/api/v1/defects/{d['defect_id']}/revoke",
        json={"inspector": "inspector-a"},
    ))
    assert ok(pick_work_order(client, "WO"))["status"] == "picked"


def test_cross_joint_reservation_partially_lost_releases_intact_fragment(client):
    a = register(client, 400)
    b = register(client, 400)
    # Force the only usable 100 mm window to straddle the joint.
    defect(client, a["roll_id"], 0, 350)
    joined = join(client, [a["roll_id"], b["roll_id"]])
    ok(create_work_order(client, "WO", [100]))  # a[350,400) + b[0,50)
    ok(open_stocktake(client, "ST", [joined["roll_id"]]))
    # Lose everything from joined position 400 on, including b[0,50).
    result = ok(
        post_stocktake(client, "ST", [seen(joined["roll_id"], 0, 400)])
    )
    change = result["settlement"]["work_order_changes"][0]
    assert [(f["origin_roll_id"], f["origin_start_mm"], f["origin_end_mm"]) for f in change["lost"]] == [
        (b["roll_id"], 0, 50)
    ]
    # The intact a-side fragment is released back to ordinary stock.
    assert [(f["origin_roll_id"], f["origin_start_mm"], f["origin_end_mm"]) for f in change["released"]] == [
        (a["roll_id"], 350, 400)
    ]
    assert get_work_order(client, "WO")["short_item_nos"] == [1]


def test_re_reserve_on_order_without_short_items_behaves_as_before(client):
    roll = register(client, 1000)
    ok(create_work_order(client, "WO", [100]))
    view = ok(re_reserve_work_order(client, "WO"))
    assert view["status"] == "reserved"
    assert (
        view["items"][0]["roll_id"],
        view["items"][0]["start_mm"],
        view["items"][0]["end_mm"],
    ) == (roll["roll_id"], 0, 100)


# ---------------------------------------------------------------------------
# audit immutability
# ---------------------------------------------------------------------------


def test_pre_stocktake_database_is_migrated_without_losing_old_data(tmp_path):
    import sqlite3

    from app.db import init_db

    path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(str(path), isolation_level=None)
    try:
        legacy.executescript(
            """
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
                created_at TEXT NOT NULL);
            CREATE TABLE rolls (
                id INTEGER PRIMARY KEY AUTOINCREMENT, length_mm INTEGER NOT NULL,
                status TEXT NOT NULL, is_origin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, consumed_at TEXT, consumed_reason TEXT);
            CREATE TABLE origins (
                id INTEGER PRIMARY KEY, length_mm INTEGER NOT NULL,
                created_at TEXT NOT NULL);
            CREATE TABLE pieces (
                id INTEGER PRIMARY KEY AUTOINCREMENT, roll_id INTEGER NOT NULL,
                seq INTEGER NOT NULL, position_mm INTEGER NOT NULL,
                origin_roll_id INTEGER NOT NULL, origin_start_mm INTEGER NOT NULL,
                length_mm INTEGER NOT NULL, UNIQUE(roll_id, seq));
            INSERT INTO events(kind, created_at) VALUES ('register_roll', 'then');
            INSERT INTO rolls(id, length_mm, status, is_origin, created_at)
                VALUES (1, 100, 'in_stock', 1, 'then');
            INSERT INTO origins(id, length_mm, created_at) VALUES (1, 100, 'then');
            INSERT INTO pieces(roll_id, seq, position_mm, origin_roll_id,
                               origin_start_mm, length_mm)
                VALUES (1, 0, 0, 1, 0, 100);
            """
        )
    finally:
        legacy.close()

    init_db(path)
    conn = sqlite3.connect(str(path))
    try:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "stocktakes" in tables
        assert "work_order_short_items" in tables
        assert "stocktake_settlement_amounts" in tables
        assert conn.execute(
            "SELECT length_mm FROM rolls WHERE id = 1"
        ).fetchone()[0] == 100
    finally:
        conn.close()


def test_stocktake_records_are_immutable(client):
    import sqlite3

    from app.db import connect

    register(client, 100)
    ok(create_work_order(client, "WO", [100]))  # reservation hits the write-off
    ok(open_stocktake(client, "ST", [1]))
    ok(post_stocktake(client, "ST", [seen(1, 0, 40)]))  # partial: populates every audit table
    conn = connect(client.app.state.db_path)
    try:
        statements = [
            "DELETE FROM stocktakes WHERE stocktake_no = 'ST'",
            "UPDATE stocktakes SET status = 'open' WHERE stocktake_no = 'ST'",
            "DELETE FROM stocktake_baseline_rolls",
            "UPDATE stocktake_baseline_pieces SET length_mm = 1",
            "DELETE FROM stocktake_reports",
            "UPDATE stocktake_reports SET start_mm = 1",
            "DELETE FROM stocktake_variances",
            "UPDATE stocktake_variances SET length_mm = 1",
            "DELETE FROM stocktake_settlement_amounts",
            "DELETE FROM stocktake_affected_rolls",
            "UPDATE stocktake_affected_roll_pieces SET length_mm = 1",
            "DELETE FROM stocktake_work_order_changes",
            "UPDATE stocktake_wo_change_fragments SET length_mm = 1",
        ]
        for statement in statements:
            with pytest.raises(sqlite3.DatabaseError):
                conn.execute(statement)
        assert get_stocktake(client, "ST")["status"] == "posted"
    finally:
        conn.close()
