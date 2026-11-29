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


def pick_to_customer(client, length, customer_id, inspector=None):
    body = {"length_mm": length, "customer_id": customer_id}
    if inspector:
        body["inspector"] = inspector
    return ok(client.post("/api/v1/picks", json=body))


def recall(client, defect_id, created_by=None):
    body = {"defect_id": defect_id}
    if created_by:
        body["created_by"] = created_by
    return client.post("/api/v1/recalls", json=body)


def get_recall(client, recall_id):
    return ok(client.get(f"/api/v1/recalls/{recall_id}"))


def disposition(client, recall_id, customer_id, pick_id, start, end, kind="returned", actor=None):
    body = {
        "customer_id": customer_id,
        "pick_id": pick_id,
        "start_mm": start,
        "end_mm": end,
        "kind": kind,
    }
    if actor:
        body["actor"] = actor
    return client.post(f"/api/v1/recalls/{recall_id}/dispositions", json=body)


def release(client, item_id, start, end, inspector=None):
    body = {"start_mm": start, "end_mm": end}
    if inspector:
        body["inspector"] = inspector
    return client.post(f"/api/v1/quarantine/{item_id}/releases", json=body)


def create_work_order(client, work_order_no, items):
    return client.post(
        "/api/v1/work-orders",
        json={"work_order_no": work_order_no, "items": items},
    )


def get_work_order(client, work_order_no):
    return ok(client.get(f"/api/v1/work-orders/{work_order_no}"))


def cancel_work_order(client, work_order_no):
    return client.post(f"/api/v1/work-orders/{work_order_no}/cancel")


def re_reserve_work_order(client, work_order_no):
    return client.post(f"/api/v1/work-orders/{work_order_no}/re-reserve")


def pick_work_order(client, work_order_no):
    return client.post(f"/api/v1/work-orders/{work_order_no}/pick")


def item_spans(work_order_view):
    return [
        (item["roll_id"], item["start_mm"], item["end_mm"])
        for item in work_order_view["items"]
    ]


def open_stocktake(client, stocktake_no, roll_ids):
    return client.post(
        "/api/v1/stocktakes",
        json={"stocktake_no": stocktake_no, "roll_ids": roll_ids},
    )


def post_stocktake(client, stocktake_no, reports):
    return client.post(
        f"/api/v1/stocktakes/{stocktake_no}/posting",
        json={"reports": reports},
    )


def seen(roll_id, start, end):
    return {"roll_id": roll_id, "start_mm": start, "end_mm": end}


def get_stocktake(client, stocktake_no):
    return ok(client.get(f"/api/v1/stocktakes/{stocktake_no}"))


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
