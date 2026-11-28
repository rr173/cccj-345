"""Inbound, cut, join and provenance bookkeeping."""

from __future__ import annotations

from .conftest import (
    assert_piece_chain,
    cut,
    join,
    ok,
    register,
)


def test_register_creates_origin_identity(client):
    roll = register(client, 1000)
    assert roll["roll_id"] == 1
    assert roll["length_mm"] == 1000
    assert roll["status"] == "in_stock"
    assert roll["is_origin"] is True
    assert_piece_chain(roll)
    assert roll["pieces"][0]["origin_roll_id"] == 1
    assert roll["pieces"][0]["origin_start_mm"] == 0
    assert roll["pieces"][0]["length_mm"] == 1000


def test_register_rejects_non_positive_and_non_integer(client):
    assert client.post("/api/v1/rolls", json={"length_mm": 0}).status_code == 422
    assert client.post("/api/v1/rolls", json={"length_mm": -5}).status_code == 422
    assert client.post("/api/v1/rolls", json={"length_mm": 1.5}).status_code == 422
    assert client.post("/api/v1/rolls", json={"length_mm": "10"}).status_code == 422


def test_cut_into_adjacent_numbered_segments_and_consume_source(client):
    original = register(client, 900)
    segments = cut(client, original["roll_id"], [200, 300, 400])
    assert [s["roll_id"] for s in segments] == [2, 3, 4]
    assert [s["length_mm"] for s in segments] == [200, 300, 400]
    for segment in segments:
        assert segment["status"] == "in_stock"
        assert_piece_chain(segment)
        assert segment["pieces"][0]["origin_roll_id"] == original["roll_id"]

    # Origin offsets follow the source order.
    assert segments[0]["pieces"][0]["origin_start_mm"] == 0
    assert segments[1]["pieces"][0]["origin_start_mm"] == 200
    assert segments[2]["pieces"][0]["origin_start_mm"] == 500

    consumed = ok(client.get(f"/api/v1/rolls/{original['roll_id']}"))
    assert consumed["status"] == "consumed"
    assert consumed["pieces"] == []

    # Consumed numbers cannot be consumed again.
    again = client.post(
        f"/api/v1/rolls/{original['roll_id']}/cuts", json={"lengths_mm": [100, 800]}
    )
    assert again.status_code == 409


def test_cut_requires_lengths_to_sum_to_roll_length(client):
    roll = register(client, 100)
    bad = client.post(
        f"/api/v1/rolls/{roll['roll_id']}/cuts", json={"lengths_mm": [10, 20]}
    )
    assert bad.status_code == 400
    single = client.post(
        f"/api/v1/rolls/{roll['roll_id']}/cuts", json={"lengths_mm": [100]}
    )
    assert single.status_code == 422
    nonpos = client.post(
        f"/api/v1/rolls/{roll['roll_id']}/cuts", json={"lengths_mm": [100, 0]}
    )
    assert nonpos.status_code == 400
    # Nothing was consumed by the rejected attempts.
    assert ok(client.get(f"/api/v1/rolls/{roll['roll_id']}"))["status"] == "in_stock"


def test_cut_with_more_segments_and_fresh_numbers(client):
    roll = register(client, 50)
    parts = cut(client, roll["roll_id"], [5, 5, 5, 5, 5, 25])
    assert len({p["roll_id"] for p in parts}) == 6
    for part in parts:
        assert_piece_chain(part)


def test_join_keeps_given_order_and_provenance(client):
    a = register(client, 300)
    b = register(client, 200)
    joined = join(client, [b["roll_id"], a["roll_id"]])
    assert joined["length_mm"] == 500
    assert_piece_chain(joined)
    assert [p["origin_roll_id"] for p in joined["pieces"]] == [2, 1]
    assert [p["origin_start_mm"] for p in joined["pieces"]] == [0, 0]

    assert ok(client.get(f"/api/v1/rolls/{a['roll_id']}"))["status"] == "consumed"
    assert ok(client.get(f"/api/v1/rolls/{b['roll_id']}"))["status"] == "consumed"

    reuse = client.post(
        "/api/v1/joins", json={"roll_ids": [a["roll_id"], joined["roll_id"]]}
    )
    assert reuse.status_code == 409


def test_join_rejects_duplicates_and_single_roll(client):
    a = register(client, 100)
    b = register(client, 100)
    assert (
        client.post(
            "/api/v1/joins", json={"roll_ids": [a["roll_id"], a["roll_id"]]}
        ).status_code
        == 400
    )
    assert (
        client.post("/api/v1/joins", json={"roll_ids": [a["roll_id"]]}).status_code
        == 422
    )
    # The duplicate attempt must not have consumed anything.
    assert ok(client.get(f"/api/v1/rolls/{b['roll_id']}"))["status"] == "in_stock"


def test_cut_preserves_internal_piece_boundaries(client):
    a = register(client, 300)
    b = register(client, 200)
    joined = join(client, [a["roll_id"], b["roll_id"]])
    # Cut exactly across the joint.
    left, right = cut(client, joined["roll_id"], [250, 250])
    assert_piece_chain(left)
    assert_piece_chain(right)
    assert [(p["origin_roll_id"], p["origin_start_mm"], p["length_mm"]) for p in left["pieces"]] == [
        (1, 0, 250)
    ]
    assert [(p["origin_roll_id"], p["origin_start_mm"], p["length_mm"]) for p in right["pieces"]] == [
        (1, 250, 50),
        (2, 0, 200),
    ]


def test_repeated_join_cut_cycles_keep_origin_offsets(client):
    a = register(client, 400)
    b = register(client, 400)
    # a: [0,400) origin 1, b: [0,400) origin 2
    parts = cut(client, a["roll_id"], [100, 300])
    merged = join(client, [parts[1]["roll_id"], b["roll_id"], parts[0]["roll_id"]])
    assert [(p["origin_roll_id"], p["origin_start_mm"], p["length_mm"]) for p in merged["pieces"]] == [
        (1, 100, 300),
        (2, 0, 400),
        (1, 0, 100),
    ]
    assert_piece_chain(merged)
