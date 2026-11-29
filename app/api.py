"""HTTP layer for the paper roll warehouse service."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt
from starlette.requests import Request

from . import repo
from .db import connect, init_db
from .model import DomainError, RollView


DEFAULT_DB_PATH = "warehouse.db"


# --------------------------------------------------------------------------
# request bodies
# --------------------------------------------------------------------------


class RegisterRollIn(BaseModel):
    length_mm: StrictInt = Field(gt=0, description="原卷长度，整数毫米")


class CutIn(BaseModel):
    lengths_mm: list[StrictInt] = Field(
        min_length=2, description="按顺序切出的相邻段长度，整数毫米"
    )


class JoinIn(BaseModel):
    roll_ids: list[StrictInt] = Field(
        min_length=2, description="按首尾顺序拼接的在库卷编号"
    )


class DefectIn(BaseModel):
    origin_roll_id: StrictInt
    start_mm: StrictInt = Field(ge=0, description="半开区间起点（含）")
    end_mm: StrictInt = Field(gt=0, description="半开区间终点（不含）")
    inspector: str = Field(min_length=1)


class RevokeIn(BaseModel):
    inspector: str = Field(min_length=1)


class PickIn(BaseModel):
    length_mm: StrictInt = Field(gt=0)
    inspector: str | None = None
    customer_id: str | None = Field(
        default=None,
        description="客户编号；提供时该次交接可被客户召回，缺省仍是普通领料",
    )


class RecallIn(BaseModel):
    defect_id: StrictInt
    created_by: str | None = None


class DispositionIn(BaseModel):
    customer_id: str = Field(min_length=1)
    pick_id: StrictInt
    start_mm: StrictInt = Field(ge=0, description="交接内坐标，半开区间起点（含）")
    end_mm: StrictInt = Field(gt=0, description="交接内坐标，半开区间终点（不含）")
    kind: str = Field(description="returned（实际退回）或 destroyed（客户确认销毁）")
    actor: str | None = None


class ReleaseIn(BaseModel):
    start_mm: StrictInt = Field(ge=0, description="隔离品内坐标，半开区间起点（含）")
    end_mm: StrictInt = Field(gt=0, description="隔离品内坐标，半开区间终点（不含）")
    inspector: str | None = None


class WorkOrderItemIn(BaseModel):
    length_mm: StrictInt = Field(gt=0, description="该项用料长度，整数毫米")


class WorkOrderIn(BaseModel):
    work_order_no: StrictInt | str = Field(description="调用方提供的工单编号")
    items: list[StrictInt | WorkOrderItemIn] = Field(
        min_length=1,
        max_length=repo.MAX_WORK_ORDER_ITEMS,
        description=(
            "按输入顺序编号的用料，每项为正整数毫米；"
            "可写作 [10, 20] 或 [{\"length_mm\": 10}, ...]"
        ),
    )


class StocktakeOpenIn(BaseModel):
    stocktake_no: StrictInt | str = Field(description="库管自定的盘点号，全局唯一")
    roll_ids: list[StrictInt] = Field(
        min_length=1, description="开盘时在库、纳入本次盘点的卷号"
    )


class StocktakeReportIn(BaseModel):
    roll_id: StrictInt = Field(description="底稿卷号（开盘时的在库卷编号）")
    start_mm: StrictInt = Field(ge=0, description="卷内半开区间起点（含）")
    end_mm: StrictInt = Field(gt=0, description="卷内半开区间终点（不含）")


class StocktakePostIn(BaseModel):
    reports: list[StocktakeReportIn] = Field(
        description=(
            "按底稿卷号和卷内半开毫米区间标注的全部实见范围；"
            "允许漏报整卷、区间重叠或乱序"
        )
    )


# --------------------------------------------------------------------------
# serialisation
# --------------------------------------------------------------------------


def _piece_json(piece: Any) -> dict:
    return {
        "seq": piece.seq,
        "position_mm": piece.position_mm,
        "position_end_mm": piece.position_end_mm,
        "origin_roll_id": piece.origin_roll_id,
        "origin_start_mm": piece.origin_start_mm,
        "origin_end_mm": piece.origin_end_mm,
        "length_mm": piece.length_mm,
    }


def roll_json(view: RollView) -> dict:
    return {
        "roll_id": view.roll_id,
        "length_mm": view.length_mm,
        "status": view.status,
        "is_origin": view.is_origin,
        "pieces": [_piece_json(p) for p in view.pieces],
    }


def defect_json(row: dict) -> dict:
    return {
        "defect_id": int(row["id"]),
        "origin_roll_id": int(row["origin_roll_id"]),
        "start_mm": int(row["start_mm"]),
        "end_mm": int(row["end_mm"]),
        "inspector": row["inspector"],
        "active": bool(row["active"]),
        "created_at": row["created_at"],
        "revoked_at": row["revoked_at"],
        "revoked_by": row["revoked_by"],
    }


def hit_json(hit: Any) -> dict:
    return {
        "roll_id": hit.roll_id,
        "position_start_mm": hit.position_start_mm,
        "position_end_mm": hit.position_end_mm,
        "origin_roll_id": hit.origin_roll_id,
        "origin_start_mm": hit.origin_start_mm,
        "origin_end_mm": hit.origin_end_mm,
        "defect_id": hit.defect_id,
        "defect_start_mm": hit.defect_start_mm,
        "defect_end_mm": hit.defect_end_mm,
    }


# --------------------------------------------------------------------------
# app factory
# --------------------------------------------------------------------------


def create_app(db_path: str = DEFAULT_DB_PATH) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        init_db(db_path)
        yield

    app = FastAPI(
        title="纸品工坊仓库服务",
        version="1.0.0",
        description=(
            "原卷入库、切分/拼接、缺陷登记与撤销、按缺陷区间查询现存命中、"
            "单卷连续无缺陷领料，以及生产工单整单备料与开工一次领齐。"
            "长度与位置一律为整数毫米。"
        ),
        lifespan=lifespan,
    )
    app.state.db_path = db_path

    @app.exception_handler(DomainError)
    async def domain_error_handler(_: Request, exc: DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.code, "detail": exc.message},
        )

    def db():
        conn = connect(db_path)
        try:
            yield conn
        finally:
            conn.close()

    router = APIRouter(prefix="/api/v1")

    @router.post("/rolls", status_code=201)
    def register_roll(body: RegisterRollIn, conn=Depends(db)):
        return roll_json(repo.register_roll(conn, body.length_mm))

    @router.get("/rolls")
    def list_rolls(
        include_consumed: bool = Query(False),
        conn=Depends(db),
    ):
        return [
            roll_json(v)
            for v in repo.list_rolls(conn, include_consumed=include_consumed)
        ]

    @router.get("/rolls/{roll_id}")
    def get_roll(roll_id: int, conn=Depends(db)):
        return roll_json(repo.get_roll(conn, roll_id))

    @router.post("/rolls/{roll_id}/cuts", status_code=201)
    def cut_roll(roll_id: int, body: CutIn, conn=Depends(db)):
        return [roll_json(v) for v in repo.cut_roll(conn, roll_id, body.lengths_mm)]

    @router.post("/joins", status_code=201)
    def join_rolls(body: JoinIn, conn=Depends(db)):
        return roll_json(repo.join_rolls(conn, body.roll_ids))

    @router.post("/defects", status_code=201)
    def register_defect(body: DefectIn, conn=Depends(db)):
        return defect_json(
            repo.register_defect(
                conn,
                origin_roll_id=body.origin_roll_id,
                start_mm=body.start_mm,
                end_mm=body.end_mm,
                inspector=body.inspector,
            )
        )

    @router.get("/defects")
    def query_defects(
        origin_roll_id: int = Query(...),
        start_mm: int = Query(..., ge=0),
        end_mm: int = Query(..., gt=0),
        conn=Depends(db),
    ):
        hits = repo.query_defects(conn, origin_roll_id, start_mm, end_mm)
        return {
            "origin_roll_id": origin_roll_id,
            "start_mm": start_mm,
            "end_mm": end_mm,
            "hits": [hit_json(h) for h in hits],
        }

    @router.post("/defects/{defect_id}/revoke")
    def revoke_defect(defect_id: int, body: RevokeIn, conn=Depends(db)):
        return defect_json(repo.revoke_defect(conn, defect_id, body.inspector))

    @router.post("/picks", status_code=201)
    def pick(body: PickIn, conn=Depends(db)):
        result = repo.pick(conn, body.length_mm, body.inspector, body.customer_id)
        result = dict(result)
        result["remainders"] = [roll_json(v) for v in result["remainders"]]
        return jsonable_encoder(result)

    @router.get("/picks/{pick_id}")
    def get_pick(pick_id: int, conn=Depends(db)):
        row = conn.execute("SELECT * FROM picks WHERE id = ?", (pick_id,)).fetchone()
        return _pick_json(conn, row)

    @router.get("/picks")
    def list_picks(conn=Depends(db)):
        rows = conn.execute("SELECT * FROM picks ORDER BY id").fetchall()
        return [_pick_json(conn, r) for r in rows]

    # ------------------------------------------------------------------
    # customer recalls
    # ------------------------------------------------------------------

    @router.post("/recalls", status_code=201)
    def create_recall(body: RecallIn, conn=Depends(db)):
        return repo.create_recall(conn, body.defect_id, body.created_by)

    @router.get("/recalls")
    def list_recalls(conn=Depends(db)):
        return repo.list_recalls(conn)

    @router.get("/recalls/{recall_id}")
    def get_recall(recall_id: int, conn=Depends(db)):
        return repo.recall_json(conn, recall_id)

    @router.post("/recalls/{recall_id}/dispositions", status_code=201)
    def register_disposition(recall_id: int, body: DispositionIn, conn=Depends(db)):
        return repo.register_disposition(
            conn,
            recall_id=recall_id,
            customer_id=body.customer_id,
            pick_id=body.pick_id,
            start_mm=body.start_mm,
            end_mm=body.end_mm,
            kind=body.kind,
            actor=body.actor,
        )

    @router.get("/quarantine")
    def list_quarantine(
        status: str | None = Query(None), conn=Depends(db)
    ):
        return repo.list_quarantine_items(conn, status)

    @router.get("/quarantine/{item_id}")
    def get_quarantine(item_id: int, conn=Depends(db)):
        return repo.get_quarantine_item(conn, item_id)

    @router.post("/quarantine/{item_id}/releases", status_code=201)
    def release_quarantine(item_id: int, body: ReleaseIn, conn=Depends(db)):
        result = repo.release_quarantine(
            conn, item_id, body.start_mm, body.end_mm, body.inspector
        )
        result = dict(result)
        result["roll"] = roll_json(result["roll"])
        return jsonable_encoder(result)

    # ------------------------------------------------------------------
    # production work orders
    # ------------------------------------------------------------------

    @router.post("/work-orders", status_code=201)
    def create_work_order(body: WorkOrderIn, conn=Depends(db)):
        lengths = [
            item if isinstance(item, int) else item.length_mm
            for item in body.items
        ]
        return repo.create_work_order(conn, body.work_order_no, lengths)

    @router.get("/work-orders")
    def list_work_orders(conn=Depends(db)):
        return repo.list_work_orders(conn)

    @router.get("/work-orders/{work_order_no}")
    def get_work_order(work_order_no: str, conn=Depends(db)):
        return repo.get_work_order(conn, work_order_no)

    @router.post("/work-orders/{work_order_no}/cancel")
    def cancel_work_order(work_order_no: str, conn=Depends(db)):
        return repo.cancel_work_order(conn, work_order_no)

    @router.post("/work-orders/{work_order_no}/re-reserve")
    def re_reserve_work_order(work_order_no: str, conn=Depends(db)):
        return repo.re_reserve_work_order(conn, work_order_no)

    @router.post("/work-orders/{work_order_no}/pick", status_code=201)
    def pick_work_order(work_order_no: str, conn=Depends(db)):
        result = repo.pick_work_order(conn, work_order_no)
        for handover in result["handovers"]:
            handover["remainders"] = [
                roll_json(v) for v in handover["remainders"]
            ]
        return jsonable_encoder(result)

    # ------------------------------------------------------------------
    # stocktakes (inventory count / write-off)
    # ------------------------------------------------------------------

    @router.post("/stocktakes", status_code=201)
    def open_stocktake(body: StocktakeOpenIn, conn=Depends(db)):
        return repo.open_stocktake(conn, body.stocktake_no, body.roll_ids)

    @router.get("/stocktakes")
    def list_stocktakes(conn=Depends(db)):
        return repo.list_stocktakes(conn)

    @router.get("/stocktakes/{stocktake_no}")
    def get_stocktake(stocktake_no: str, conn=Depends(db)):
        return repo.stocktake_json(conn, stocktake_no)

    @router.post("/stocktakes/{stocktake_no}/posting")
    def post_stocktake(stocktake_no: str, body: StocktakePostIn, conn=Depends(db)):
        reports = [
            {
                "roll_id": item.roll_id,
                "start_mm": item.start_mm,
                "end_mm": item.end_mm,
            }
            for item in body.reports
        ]
        return repo.post_stocktake(conn, stocktake_no, reports)

    app.include_router(router)
    return app


def _pick_json(conn, row) -> dict:
    from .model import NotFound

    if row is None:
        raise NotFound("pick does not exist")
    fragments = conn.execute(
        """
        SELECT seq, origin_roll_id, origin_start_mm, length_mm
          FROM pick_fragments WHERE pick_id = ? ORDER BY seq
        """,
        (int(row["id"]),),
    ).fetchall()
    remainders = conn.execute(
        """
        SELECT roll_id, part FROM pick_remainders
         WHERE pick_id = ? ORDER BY id
        """,
        (int(row["id"]),),
    ).fetchall()
    return {
        "pick_id": int(row["id"]),
        "event_id": int(row["event_id"]),
        "source_roll_id": int(row["source_roll_id"]),
        "start_mm": int(row["start_mm"]),
        "end_mm": int(row["start_mm"]) + int(row["length_mm"]),
        "length_mm": int(row["length_mm"]),
        "customer_id": row["customer_id"],
        "created_at": row["created_at"],
        "fragments": [
            {
                "seq": int(f["seq"]),
                "origin_roll_id": int(f["origin_roll_id"]),
                "origin_start_mm": int(f["origin_start_mm"]),
                "length_mm": int(f["length_mm"]),
            }
            for f in fragments
        ],
        "remainder_roll_ids": [int(r["roll_id"]) for r in remainders],
    }
