from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "warehouse.db"))
    with TestClient(app) as c:
        yield c


def ok(response):
    assert response.status_code < 400, response.text
    return response.json()


def register(client, length):
    return ok(client.post("/api/v1/rolls", json={"length_mm": length}))


def cut(client, roll_id, lengths):
    return ok(client.post(f"/api/v1/rolls/{roll_id}/cuts", json={"lengths_mm": lengths}))


def join(client, roll_ids):
    return ok(client.post("/api/v1/joins", json={"roll_ids": roll_ids}))


def defect(client, origin, start, end, inspector="inspector-a"):
    return ok(
        client.post(
            "/api/v1/defects",
            json={
                "origin_roll_id": origin,
                "start_mm": start,
                "end_mm": end,
                "inspector": inspector,
            },
        )
    )


def query(client, origin, start, end):
    return ok(
        client.get(
            "/api/v1/defects",
            params={"origin_roll_id": origin, "start_mm": start, "end_mm": end},
        )
    )


def pick(client, length, inspector=None):
    body = {"length_mm": length}
    if inspector:
        body["inspector"] = inspector
    return client.post("/api/v1/picks", json=body)


def assert_piece_chain(roll):
    """Pieces are ordered, contiguous in-position and cover the roll length."""
    position = 0
    for seq, piece in enumerate(roll["pieces"]):
        assert piece["seq"] == seq
        assert piece["position_mm"] == position
        assert piece["length_mm"] > 0
        position += piece["length_mm"]
    assert position == roll["length_mm"]
    assert len(roll["pieces"]) >= 1
