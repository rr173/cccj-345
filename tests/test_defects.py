"""Defect registration, revocation and origin-scoped queries."""

from __future__ import annotations

from .conftest import cut, defect, join, ok, query, register


def test_query_finds_defect_after_cut_even_though_origin_consumed(client):
    original = register(client, 1000)
    left, right = cut(client, original["roll_id"], [400, 600])
    defect(client, original["roll_id"], 350, 450)

    response = query(client, original["roll_id"], 350, 450)
    assert response["origin_roll_id"] == original["roll_id"]
    hits = response["hits"]
    # The defect straddles the cut and therefore appears in both children.
    assert {h["roll_id"] for h in hits} == {left["roll_id"], right["roll_id"]}
    left_hit = next(h for h in hits if h["roll_id"] == left["roll_id"])
    right_hit = next(h for h in hits if h["roll_id"] == right["roll_id"])
    assert (left_hit["position_start_mm"], left_hit["position_end_mm"]) == (350, 400)
    assert (right_hit["position_start_mm"], right_hit["position_end_mm"]) == (0, 50)
    assert (left_hit["origin_start_mm"], left_hit["origin_end_mm"]) == (350, 400)
    assert (right_hit["origin_start_mm"], right_hit["origin_end_mm"]) == (400, 450)


def test_query_after_join_reports_stock_offsets(client):
    a = register(client, 300)
    b = register(client, 200)
    joined = join(client, [a["roll_id"], b["roll_id"]])
    defect(client, a["roll_id"], 100, 150)
    defect(client, b["roll_id"], 20, 40)

    hits = query(client, a["roll_id"], 100, 150)["hits"]
    assert len(hits) == 1
    assert hits[0]["roll_id"] == joined["roll_id"]
    assert (hits[0]["position_start_mm"], hits[0]["position_end_mm"]) == (100, 150)

    hits = query(client, b["roll_id"], 0, 200)["hits"]
    assert len(hits) == 1
    # b starts at stock position 300 in the joined roll.
    assert (hits[0]["position_start_mm"], hits[0]["position_end_mm"]) == (320, 340)


def test_query_only_touches_current_stock_of_that_origin(client):
    a = register(client, 500)
    a_left, a_right = cut(client, a["roll_id"], [200, 300])
    b = register(client, 500)
    cut(client, b["roll_id"], [250, 250])
    defect(client, a["roll_id"], 10, 20)
    defect(client, b["roll_id"], 10, 20)

    hits = query(client, a["roll_id"], 0, 500)["hits"]
    # The defect is at origin 10..20, so only the first child contains it.
    assert {h["roll_id"] for h in hits} == {a_left["roll_id"]}
    assert all(h["origin_roll_id"] == a["roll_id"] for h in hits)
    # a_right (a current roll of origin a) is not reported because it does not
    # hold any of the requested defect material.
    assert a_right["roll_id"] not in {h["roll_id"] for h in hits}

    hits_b = query(client, b["roll_id"], 0, 500)["hits"]
    assert hits_b
    assert all(h["origin_roll_id"] == b["roll_id"] for h in hits_b)


def test_query_reports_only_current_rolls_not_consumed_ones(client):
    original = register(client, 600)
    left, right = cut(client, original["roll_id"], [300, 300])
    merged = join(client, [right["roll_id"], left["roll_id"]])
    defect(client, original["roll_id"], 0, 600)

    hits = query(client, original["roll_id"], 0, 600)["hits"]
    assert hits
    assert {h["roll_id"] for h in hits} == {merged["roll_id"]}
    # right(300..600) is stock 0..300; left(0..300) is stock 300..600.  The
    # defect covers both, but they are not one contiguous origin interval, so
    # they are reported as two stock intervals rather than one misleading span.
    assert [(h["position_start_mm"], h["position_end_mm"]) for h in hits] == [
        (0, 300),
        (300, 600),
    ]


def test_query_intersection_is_clipped_to_requested_interval(client):
    roll = register(client, 1000)
    defect(client, roll["roll_id"], 100, 500)
    hits = query(client, roll["roll_id"], 300, 350)["hits"]
    assert len(hits) == 1
    h = hits[0]
    assert (h["origin_start_mm"], h["origin_end_mm"]) == (300, 350)
    assert (h["position_start_mm"], h["position_end_mm"]) == (300, 350)
    assert (h["defect_start_mm"], h["defect_end_mm"]) == (100, 500)


def test_query_returns_empty_when_no_overlap(client):
    roll = register(client, 1000)
    defect(client, roll["roll_id"], 100, 200)
    assert query(client, roll["roll_id"], 200, 300)["hits"] == []
    assert query(client, roll["roll_id"], 0, 100)["hits"] == []


def test_query_validates_arguments(client):
    roll = register(client, 1000)
    assert (
        client.get(
            "/api/v1/defects",
            params={"origin_roll_id": roll["roll_id"], "start_mm": 10, "end_mm": 10},
        ).status_code
        == 400
    )
    assert (
        client.get(
            "/api/v1/defects",
            params={"origin_roll_id": 9999, "start_mm": 0, "end_mm": 10},
        ).status_code
        == 404
    )


def test_register_defect_beyond_origin_length_is_rejected(client):
    roll = register(client, 100)
    response = client.post(
        "/api/v1/defects",
        json={
            "origin_roll_id": roll["roll_id"],
            "start_mm": 90,
            "end_mm": 101,
            "inspector": "qa",
        },
    )
    assert response.status_code == 400


def test_revoke_only_own_defect_and_other_overlaps_survive(client):
    roll = register(client, 1000)
    d1 = defect(client, roll["roll_id"], 100, 300, inspector="alice")
    d2 = defect(client, roll["roll_id"], 200, 400, inspector="bob")

    # Bob cannot revoke Alice's defect.
    response = client.post(
        f"/api/v1/defects/{d1['defect_id']}/revoke", json={"inspector": "bob"}
    )
    assert response.status_code == 409

    revoked = ok(
        client.post(
            f"/api/v1/defects/{d1['defect_id']}/revoke", json={"inspector": "alice"}
        )
    )
    assert revoked["active"] is False
    assert revoked["revoked_by"] == "alice"

    hits = query(client, roll["roll_id"], 0, 1000)["hits"]
    assert [h["defect_id"] for h in hits] == [d2["defect_id"]]

    # A defect cannot be revoked twice, nor by a different inspector later.
    assert (
        client.post(
            f"/api/v1/defects/{d1['defect_id']}/revoke", json={"inspector": "alice"}
        ).status_code
        == 409
    )


def test_revoked_defect_stays_revoked_in_database(client):
    roll = register(client, 100)
    d = defect(client, roll["roll_id"], 0, 10)
    ok(
        client.post(
            f"/api/v1/defects/{d['defect_id']}/revoke",
            json={"inspector": "inspector-a"},
        )
    )
    # Client-level attempts to flip it back on are not part of the API; the
    # schema itself rejects reactivation, which is what a competing writer
    # would have to get past.
    import sqlite3

    from app.db import connect

    conn = connect(client.app.state.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE defects SET active = 1 WHERE id = ?", (d["defect_id"],)
            )
        except sqlite3.IntegrityError:
            pass
        else:  # pragma: no cover - the trigger must fire
            raise AssertionError("reactivation was unexpectedly allowed")
        finally:
            conn.execute("ROLLBACK")
        assert (
            conn.execute(
                "SELECT active FROM defects WHERE id = ?", (d["defect_id"],)
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()


def test_revoking_one_defect_keeps_identical_interval_defect_active(client):
    roll = register(client, 100)
    d1 = defect(client, roll["roll_id"], 10, 20, inspector="alice")
    d2 = defect(client, roll["roll_id"], 10, 20, inspector="bob")
    ok(client.post(f"/api/v1/defects/{d1['defect_id']}/revoke", json={"inspector": "alice"}))
    hits = query(client, roll["roll_id"], 0, 100)["hits"]
    assert [h["defect_id"] for h in hits] == [d2["defect_id"]]
