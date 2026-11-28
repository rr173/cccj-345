"""Customer recall: notification scope, dispositions, quarantine and release."""

from __future__ import annotations

import sqlite3

from .conftest import (
    cut,
    defect,
    disposition,
    get_recall,
    join,
    ok,
    pick,
    pick_to_customer,
    recall,
    register,
    release,
)


def segment_tuples(recall_view):
    return [
        (
            s["customer_id"],
            s["pick_id"],
            s["start_mm"],
            s["end_mm"],
            s["status"],
        )
        for s in recall_view["segments"]
    ]


# ---------------------------------------------------------------------------
# pick binding
# ---------------------------------------------------------------------------


def test_pick_with_customer_is_bound_and_plain_pick_still_works(client):
    roll = register(client, 1000)
    bound = pick_to_customer(client, 400, "CUST-A")
    plain = ok(pick(client, 300))
    assert bound["customer_id"] == "CUST-A"
    assert plain["customer_id"] is None
    fetched_bound = ok(client.get(f"/api/v1/picks/{bound['pick_id']}"))
    fetched_plain = ok(client.get(f"/api/v1/picks/{plain['pick_id']}"))
    assert fetched_bound["customer_id"] == "CUST-A"
    assert fetched_plain["customer_id"] is None
    # Both hand-overs remain ordinary chains in origin coordinates.
    assert fetched_bound["fragments"][0]["origin_roll_id"] == roll["roll_id"]


def test_blank_customer_id_is_rejected(client):
    register(client, 100)
    assert pick(client, 10, inspector=None).status_code == 201
    response = client.post(
        "/api/v1/picks", json={"length_mm": 10, "customer_id": "   "}
    )
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# creating a recall
# ---------------------------------------------------------------------------


def test_recall_lists_segments_for_customers_holding_the_defect_material(client):
    roll = register(client, 1000)
    # Two customer hand-overs and one ordinary pick, all from the same roll.
    first = pick_to_customer(client, 300, "CUST-A")     # origin [0,300)
    second = pick_to_customer(client, 300, "CUST-B")    # origin [300,600)
    ok(pick(client, 100))                               # origin [600,700)
    d = defect(client, roll["roll_id"], 100, 500)

    response = recall(client, d["defect_id"], created_by="qa")
    assert response.status_code == 201, response.text
    view = response.json()
    assert view["origin_roll_id"] == roll["roll_id"]
    assert (view["defect_start_mm"], view["defect_end_mm"]) == (100, 500)
    # CUST-A holds local [100,300); CUST-B holds local [0,200).  The ordinary
    # pick is not part of a customer recall.
    assert segment_tuples(view) == [
        ("CUST-A", first["pick_id"], 100, 300, "pending"),
        ("CUST-B", second["pick_id"], 0, 200, "pending"),
    ]


def test_recall_uses_pick_local_coordinates_after_cut_and_join(client):
    a = register(client, 400)
    b = register(client, 400)
    merged = join(client, [a["roll_id"], b["roll_id"]])
    picked = pick_to_customer(client, 500, "CUST-A")  # origin a[0,400)+b[0,100)
    assert picked["source_roll_id"] == merged["roll_id"]
    d = defect(client, b["roll_id"], 50, 100)
    view = ok(recall(client, d["defect_id"]))
    # b[50,100) sits at hand-over-local [450,500), not at origin 50.
    assert segment_tuples(view) == [("CUST-A", picked["pick_id"], 450, 500, "pending")]


def test_one_recall_per_defect_and_only_active_defects(client):
    roll = register(client, 100)
    pick_to_customer(client, 100, "CUST-A")
    d = defect(client, roll["roll_id"], 10, 20)
    first = recall(client, d["defect_id"])
    assert first.status_code == 201
    assert recall(client, d["defect_id"]).status_code == 409
    revoked = defect(client, roll["roll_id"], 30, 40, inspector="inspector-a")
    ok(client.post(
        f"/api/v1/defects/{revoked['defect_id']}/revoke",
        json={"inspector": "inspector-a"},
    ))
    assert recall(client, revoked["defect_id"]).status_code == 409
    assert recall(client, 9999).status_code == 404


def test_recall_with_no_customer_material_has_empty_scope(client):
    roll = register(client, 300)
    ok(pick(client, 200))  # ordinary pick, not customer-bound
    d = defect(client, roll["roll_id"], 0, 200)
    view = ok(recall(client, d["defect_id"]))
    assert view["segments"] == []


# ---------------------------------------------------------------------------
# dispositions
# ---------------------------------------------------------------------------


def test_return_creates_quarantine_with_origin_provenance(client):
    roll = register(client, 1000)
    p = pick_to_customer(client, 500, "CUST-A")
    d = defect(client, roll["roll_id"], 100, 300)
    r = ok(recall(client, d["defect_id"]))

    result = ok(disposition(client, r["recall_id"], "CUST-A", p["pick_id"], 100, 300))
    assert result["kind"] == "returned"
    assert result["settled_recall_ids"] == [r["recall_id"]]
    item = result["quarantine_item"]
    assert item["length_mm"] == 200
    assert item["status"] == "in_quarantine"
    assert item["pick_id"] == p["pick_id"]
    assert [(x["position_mm"], x["origin_roll_id"], x["origin_start_mm"], x["length_mm"])
            for x in item["pieces"]] == [(0, roll["roll_id"], 100, 200)]

    view = get_recall(client, r["recall_id"])
    assert segment_tuples(view) == [("CUST-A", p["pick_id"], 100, 300, "returned")]


def test_destroy_removes_material_without_creating_quarantine(client):
    roll = register(client, 500)
    p = pick_to_customer(client, 400, "CUST-A")
    d = defect(client, roll["roll_id"], 0, 400)
    r = ok(recall(client, d["defect_id"]))
    result = ok(
        disposition(client, r["recall_id"], "CUST-A", p["pick_id"], 0, 400, kind="destroyed")
    )
    assert result["quarantine_item_id"] is None
    assert ok(client.get("/api/v1/quarantine")) == []
    view = get_recall(client, r["recall_id"])
    assert view["segments"][0]["status"] == "destroyed"


def test_partial_disposition_splits_segment_and_keeps_notified_scope(client):
    roll = register(client, 600)
    p = pick_to_customer(client, 500, "CUST-A")
    d = defect(client, roll["roll_id"], 100, 300)
    r = ok(recall(client, d["defect_id"]))

    ok(disposition(client, r["recall_id"], "CUST-A", p["pick_id"], 100, 200,
                   kind="destroyed"))
    view = get_recall(client, r["recall_id"])
    assert segment_tuples(view) == [
        ("CUST-A", p["pick_id"], 100, 200, "destroyed"),
        ("CUST-A", p["pick_id"], 200, 300, "pending"),
    ]
    # Both children remember the original first-notified range.
    assert {(s["notified_start_mm"], s["notified_end_mm"]) for s in view["segments"]} == {
        (100, 300)
    }

    ok(disposition(client, r["recall_id"], "CUST-A", p["pick_id"], 200, 300,
                   kind="returned"))
    assert [s["status"] for s in get_recall(client, r["recall_id"])["segments"]] == [
        "destroyed",
        "returned",
    ]


def test_disposition_must_be_pending_for_this_recall(client):
    roll = register(client, 400)
    p = pick_to_customer(client, 300, "CUST-A")
    defect(client, roll["roll_id"], 0, 100)
    d2 = defect(client, roll["roll_id"], 200, 300)
    r2 = ok(recall(client, d2["defect_id"]))
    # [0,100) is not in this recall's pending scope.
    assert disposition(client, r2["recall_id"], "CUST-A", p["pick_id"], 0, 50).status_code == 409
    # Straddling the pending range is rejected as a whole.
    assert disposition(client, r2["recall_id"], "CUST-A", p["pick_id"], 150, 250).status_code == 409


def test_disposition_rejects_wrong_customer_and_invalid_interval(client):
    roll = register(client, 400)
    p = pick_to_customer(client, 300, "CUST-A")
    d = defect(client, roll["roll_id"], 0, 300)
    r = ok(recall(client, d["defect_id"]))
    assert disposition(client, r["recall_id"], "CUST-B", p["pick_id"], 0, 100).status_code == 409
    assert disposition(client, r["recall_id"], "CUST-A", p["pick_id"], 10, 10).status_code == 400
    assert disposition(client, r["recall_id"], "CUST-A", p["pick_id"], 0, 400).status_code == 400
    assert disposition(client, r["recall_id"], "CUST-A", 9999, 0, 100).status_code == 404
    assert disposition(
        client, r["recall_id"], "CUST-A", p["pick_id"], 0, 100, kind="lost"
    ).status_code == 400


def test_duplicate_disposition_changes_nothing(client):
    roll = register(client, 400)
    p = pick_to_customer(client, 300, "CUST-A")
    d = defect(client, roll["roll_id"], 0, 300)
    r = ok(recall(client, d["defect_id"]))
    ok(disposition(client, r["recall_id"], "CUST-A", p["pick_id"], 0, 100))
    before = get_recall(client, r["recall_id"])
    assert disposition(client, r["recall_id"], "CUST-A", p["pick_id"], 0, 100).status_code == 409
    assert get_recall(client, r["recall_id"]) == before
    assert len(ok(client.get("/api/v1/quarantine"))) == 1


def test_disposition_settles_overlapping_parts_of_other_recalls(client):
    roll = register(client, 400)
    p = pick_to_customer(client, 300, "CUST-A")
    d1 = defect(client, roll["roll_id"], 0, 200)
    d2 = defect(client, roll["roll_id"], 100, 300)
    r1 = ok(recall(client, d1["defect_id"]))
    r2 = ok(recall(client, d2["defect_id"]))

    # r1 notifies [0,200); one act can settle material that two recalls
    # notified, so r2's overlapping [100,200) is settled too.
    result = ok(disposition(client, r1["recall_id"], "CUST-A", p["pick_id"], 50, 200))
    assert sorted(result["settled_recall_ids"]) == sorted(
        [r1["recall_id"], r2["recall_id"]]
    )
    assert segment_tuples(get_recall(client, r1["recall_id"])) == [
        ("CUST-A", p["pick_id"], 0, 50, "pending"),
        ("CUST-A", p["pick_id"], 50, 200, "returned"),
    ]
    # r2 only notified [100,300); only its overlap is settled, [200,300)
    # remains pending.
    assert segment_tuples(get_recall(client, r2["recall_id"])) == [
        ("CUST-A", p["pick_id"], 100, 200, "returned"),
        ("CUST-A", p["pick_id"], 200, 300, "pending"),
    ]


def test_material_already_disposed_cannot_be_disposed_again_elsewhere(client):
    roll = register(client, 400)
    p = pick_to_customer(client, 300, "CUST-A")
    d1 = defect(client, roll["roll_id"], 0, 200)
    d2 = defect(client, roll["roll_id"], 200, 300)
    r1 = ok(recall(client, d1["defect_id"]))
    # r2's clamp uses d2 but make it independent for this check.
    r2 = ok(recall(client, d2["defect_id"]))
    ok(disposition(client, r1["recall_id"], "CUST-A", p["pick_id"], 0, 200))
    # [200,300) belongs to both notifications; it is still pending under r2
    # and can be destroyed.  But [0,200) is no longer in the customer's hands.
    assert disposition(client, r2["recall_id"], "CUST-A", p["pick_id"], 100, 300).status_code == 409
    ok(disposition(client, r2["recall_id"], "CUST-A", p["pick_id"], 200, 300))
    assert len(ok(client.get("/api/v1/quarantine"))) == 2


# ---------------------------------------------------------------------------
# revocation
# ---------------------------------------------------------------------------


def test_revoking_defect_stops_only_unresolved_recall_parts(client):
    roll = register(client, 1000)
    p = pick_to_customer(client, 800, "CUST-A")
    d = defect(client, roll["roll_id"], 100, 500)
    r = ok(recall(client, d["defect_id"]))
    ok(disposition(client, r["recall_id"], "CUST-A", p["pick_id"], 100, 200))
    ok(client.post(
        f"/api/v1/defects/{d['defect_id']}/revoke",
        json={"inspector": "inspector-a"},
    ))
    view = get_recall(client, r["recall_id"])
    assert segment_tuples(view) == [
        ("CUST-A", p["pick_id"], 100, 200, "returned"),
        ("CUST-A", p["pick_id"], 200, 500, "stopped"),
    ]
    # Nothing left to pursue: a new disposition is rejected.
    assert disposition(
        client, r["recall_id"], "CUST-A", p["pick_id"], 200, 300
    ).status_code == 409
    # The returned material is still real quarantine.
    assert len(ok(client.get("/api/v1/quarantine"))) == 1


def test_revocation_does_not_touch_other_recalls(client):
    roll = register(client, 400)
    p = pick_to_customer(client, 300, "CUST-A")
    d1 = defect(client, roll["roll_id"], 0, 100, inspector="alice")
    d2 = defect(client, roll["roll_id"], 0, 300, inspector="bob")
    r1 = ok(recall(client, d1["defect_id"]))
    r2 = ok(recall(client, d2["defect_id"]))
    ok(client.post(f"/api/v1/defects/{d1['defect_id']}/revoke", json={"inspector": "alice"}))
    assert [s["status"] for s in get_recall(client, r1["recall_id"])["segments"]] == ["stopped"]
    assert [s["status"] for s in get_recall(client, r2["recall_id"])["segments"]] == ["pending"]


# ---------------------------------------------------------------------------
# quarantine release
# ---------------------------------------------------------------------------


def _return_whole(client, length, customer="CUST-A"):
    roll = register(client, length)
    p = pick_to_customer(client, length, customer)
    d = defect(client, roll["roll_id"], 0, length)
    r = ok(recall(client, d["defect_id"]))
    result = ok(disposition(client, r["recall_id"], customer, p["pick_id"], 0, length))
    return roll, p, d, r, result


def test_release_refuses_material_hitting_an_active_defect(client):
    roll, p, d, r, result = _return_whole(client, 200)
    item_id = result["quarantine_item_id"]
    assert release(client, item_id, 0, 200).status_code == 409
    # Still intact.
    assert ok(client.get(f"/api/v1/quarantine/{item_id}"))["status"] == "in_quarantine"


def test_release_after_revocation_creates_stock_with_origin_provenance(client):
    roll, p, d, r, result = _return_whole(client, 200)
    item_id = result["quarantine_item_id"]
    ok(client.post(
        f"/api/v1/defects/{d['defect_id']}/revoke",
        json={"inspector": "inspector-a"},
    ))

    released = ok(release(client, item_id, 20, 120, inspector="qa"))
    new_roll = released["roll"]
    assert new_roll["status"] == "in_stock"
    assert new_roll["length_mm"] == 100
    assert [(x["origin_roll_id"], x["origin_start_mm"], x["length_mm"])
            for x in new_roll["pieces"]] == [(roll["roll_id"], 20, 100)]

    # The source item is closed; prefix and suffix stay quarantined.
    assert ok(client.get(f"/api/v1/quarantine/{item_id}"))["status"] == "closed"
    remainder_items = released["remainder_items"]
    assert sorted(i["length_mm"] for i in remainder_items) == [20, 80]
    assert all(i["status"] == "in_quarantine" for i in remainder_items)
    assert all(i["pieces"][0]["origin_roll_id"] == roll["roll_id"] for i in remainder_items)

    # The released roll can be picked normally.
    picked = ok(pick(client, 100))
    assert picked["source_roll_id"] == new_roll["roll_id"]
    assert picked["fragments"][0]["origin_start_mm"] == 20


def test_release_cannot_hit_a_newer_active_defect(client):
    roll, p, d, r, result = _return_whole(client, 200)
    item_id = result["quarantine_item_id"]
    ok(client.post(
        f"/api/v1/defects/{d['defect_id']}/revoke",
        json={"inspector": "inspector-a"},
    ))
    newer = defect(client, roll["roll_id"], 80, 90, inspector="bob")
    hit = release(client, item_id, 50, 100)
    assert hit.status_code == 409
    # A segment clear of it is still releasable.
    ok(release(client, item_id, 0, 50))
    assert ok(client.get(f"/api/v1/quarantine/{item_id}"))["status"] == "closed"
    assert newer["active"] is True


def test_release_validates_segment_and_item_state(client):
    roll, p, d, r, result = _return_whole(client, 200)
    item_id = result["quarantine_item_id"]
    ok(client.post(
        f"/api/v1/defects/{d['defect_id']}/revoke",
        json={"inspector": "inspector-a"},
    ))
    assert release(client, item_id, 150, 250).status_code == 400
    assert release(client, item_id, 10, 10).status_code == 400
    assert release(client, 9999, 0, 10).status_code == 404
    ok(release(client, item_id, 0, 50))
    # The released part is no longer in quarantine, and the closed parent
    # cannot be released from again.
    assert release(client, item_id, 0, 50).status_code == 409
    suffix = [i for i in ok(client.get("/api/v1/quarantine")) if i["status"] == "in_quarantine"]
    assert len(suffix) == 1
    suffix_id = suffix[0]["quarantine_item_id"]
    assert suffix[0]["length_mm"] == 150
    # Releasing from a remainder item uses that item's own zero-based
    # coordinates; the original defect was revoked, so all of it can go.
    released_tail = ok(release(client, suffix_id, 0, suffix[0]["length_mm"]))
    assert released_tail["roll"]["length_mm"] == 150
    assert released_tail["remainder_items"] == []


def test_new_handover_after_release_keeps_earlier_dispositions_final(client):
    roll, p, d, r, result = _return_whole(client, 300)
    item_id = result["quarantine_item_id"]
    ok(client.post(
        f"/api/v1/defects/{d['defect_id']}/revoke",
        json={"inspector": "inspector-a"},
    ))
    released = ok(release(client, item_id, 0, 300))
    new_roll = released["roll"]

    # A later hand-over of the released roll and a new defect do not rewrite
    # the recall's recorded disposition.
    later_pick = pick_to_customer(client, 100, "CUST-B")
    assert later_pick["source_roll_id"] == new_roll["roll_id"]
    defect(client, roll["roll_id"], 0, 50)
    assert segment_tuples(get_recall(client, r["recall_id"])) == [
        ("CUST-A", p["pick_id"], 0, 300, "returned")
    ]
    assert ok(client.get(f"/api/v1/quarantine/{item_id}"))["status"] == "closed"


# ---------------------------------------------------------------------------
# schema guards
# ---------------------------------------------------------------------------


def test_recall_and_disposition_records_are_immutable(client):
    from app.db import connect

    roll, p, d, r, result = _return_whole(client, 100)
    conn = connect(client.app.state.db_path)
    try:
        for statement, params in [
            ("UPDATE recalls SET defect_start_mm = 0 WHERE id = ?", (r["recall_id"],)),
            ("DELETE FROM recalls WHERE id = ?", (r["recall_id"],)),
            ("UPDATE dispositions SET end_mm = 1 WHERE id = ?", (result["disposition_id"],)),
            ("DELETE FROM dispositions WHERE id = ?", (result["disposition_id"],)),
            ("DELETE FROM quarantine_pieces WHERE item_id = ?",
             (result["quarantine_item_id"],)),
        ]:
            try:
                conn.execute(statement, params)
            except sqlite3.DatabaseError:
                pass
            else:  # pragma: no cover
                raise AssertionError(f"statement unexpectedly allowed: {statement}")
    finally:
        conn.close()


def test_pick_bound_after_partial_consumption_still_recallable(client):
    roll = register(client, 500)
    parts = cut(client, roll["roll_id"], [200, 300])
    p = pick_to_customer(client, 150, "CUST-A")  # from roll 2, origin [0,150)
    assert p["source_roll_id"] == parts[0]["roll_id"]
    d = defect(client, roll["roll_id"], 100, 200)
    view = ok(recall(client, d["defect_id"]))
    assert segment_tuples(view) == [("CUST-A", p["pick_id"], 100, 150, "pending")]


def test_pre_recall_database_is_migrated_and_history_stays_ordinary(tmp_path):
    """A database created before this feature keeps working unchanged."""
    import sqlite3

    from app.api import create_app
    from app.db import init_db

    path = tmp_path / "legacy.db"
    legacy = sqlite3.connect(str(path), isolation_level=None)
    try:
        legacy.execute(
            """
            CREATE TABLE picks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_roll_id INTEGER NOT NULL,
                start_mm INTEGER NOT NULL,
                length_mm INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                event_id INTEGER NOT NULL
            )
            """
        )
        legacy.execute(
            "INSERT INTO picks(source_roll_id, start_mm, length_mm, created_at, event_id) "
            "VALUES (1, 0, 100, 'then', 1)"
        )
    finally:
        legacy.close()

    init_db(path)
    conn = sqlite3.connect(str(path))
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(picks)")}
        assert "customer_id" in columns
        assert conn.execute("SELECT customer_id FROM picks").fetchone()[0] is None
    finally:
        conn.close()


def test_recall_scope_excludes_already_disposed_material(client):
    roll = register(client, 500)
    p = pick_to_customer(client, 400, "CUST-A")
    d1 = defect(client, roll["roll_id"], 0, 400)
    r1 = ok(recall(client, d1["defect_id"]))
    ok(disposition(client, r1["recall_id"], "CUST-A", p["pick_id"], 100, 300,
                   kind="destroyed"))

    # A second, distinct defect over the same material: the destroyed part is
    # no longer in the customer's hands and is not notified again.
    d2 = defect(client, roll["roll_id"], 0, 400, inspector="inspector-a")
    r2 = ok(recall(client, d2["defect_id"]))
    assert segment_tuples(r2) == [
        ("CUST-A", p["pick_id"], 0, 100, "pending"),
        ("CUST-A", p["pick_id"], 300, 400, "pending"),
    ]


def test_disposition_rejects_ordinary_unbound_pick(client):
    roll = register(client, 300)
    p = ok(pick(client, 200))
    d = defect(client, roll["roll_id"], 0, 100)
    r = ok(recall(client, d["defect_id"]))
    assert r["segments"] == []
    assert disposition(client, r["recall_id"], "CUST-A", p["pick_id"], 0, 100).status_code == 409
    assert ok(client.get("/api/v1/quarantine")) == []
