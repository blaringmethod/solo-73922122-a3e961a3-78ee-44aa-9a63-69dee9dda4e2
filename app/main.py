"""FastAPI 续洗服务。

接口
----
POST /orders                 开单（记录槽内染料与换水额度，全单 <=8 块布、<=3 种染料）
GET  /orders/{order_id}      查看进度与当下可做动作清单
POST /orders/{order_id}/wash      开洗某块布（必须在清单内；入槽后暂停）
POST /orders/{order_id}/report    回报出槽结果（须匹配预填某组，新增染料累加进槽）
POST /orders/{order_id}/change    换水（有残留、有额度且在清单内）
GET  /healthz                健康检查

所有会改进度的请求先在事务内按"当前清单"校验，任一条件不满足则抛 4xx 并回滚，
拒收的请求保留原进度。布入槽（awaiting_report）期间开洗/换水一律暂停。

计数格式
--------
染料内部一律存为"名称 -> 份数"（不逐份展开），因此单种染料百万份也能照常
校验与落库。请求里旧格式（逐份名称列表）与计数格式（名称到份数映射）都可直接
使用，同一单可交替使用。响应格式由查询参数或请求体字段 `format=counts` 指定：
指定时槽况、预填组、可做清单里的出槽组和流水中的染料组都返回计数映射；
未指定时沿用旧默认（名称列表）。开单与回报都以
`?format=counts` 沿路径传递，这样同一单的后续动作仍返回计数格式。
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Literal, Optional, Tuple

from fastapi import FastAPI, HTTPException, Query

from . import db
from .formatting import render_any, render_group
from .planner import Planner, add_groups, counts_to_map, normalize_counts
from .schemas import ChangeIn, OrderIn, ReportIn, WashIn

Format = Optional[Literal["counts"]]


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="旧染布续洗服务",
    description="逐块漂洗，有限换水额度；清单只列无论出槽结果如何都能在额度内洗完的动作。"
                "染料请求可用逐份名称列表或名称到份数的计数映射；"
                "响应加 `format=counts` 时按计数映射返回。",
    version="1.1.0",
    lifespan=lifespan,
)


@app.get("/healthz")
def healthz() -> Dict[str, str]:
    return {"status": "ok"}


def _resolve_format(body_format: Format, query_format: Format) -> bool:
    """请求体字段优先，查询参数其次；都没有则沿用旧默认格式。"""
    chosen = body_format or query_format
    return chosen == "counts"


def _event_detail(detail: Dict[str, Any], counts_response: bool) -> Dict[str, Any]:
    """事件流里的染料组按同一响应格式改写；不改动其他字段。"""
    out = dict(detail)
    for key in ("initial_tank", "tank_before", "added_dyes", "tank_after", "cleared_dyes"):
        if key in out:
            out[key] = render_any(out[key], counts_response)
    return out


# ---- 状态组装 ---------------------------------------------------------------

def _build_state(conn, order_id: str, counts_response: bool = False) -> Dict[str, Any]:
    row = db.get_order_row(conn, order_id)
    if row is None:
        raise HTTPException(status_code=404, detail="订单不存在")
    piece_rows = db.get_pieces(conn, order_id)

    planner = Planner({r["piece_id"]: db.row_to_spec(r) for r in piece_rows})
    tank = db.row_to_tank(row)
    quota = row["quota_left"]
    remaining = frozenset(r["piece_id"] for r in piece_rows if not r["washed"])

    pieces_view: List[Dict[str, Any]] = []
    for r in piece_rows:
        spec = db.row_to_spec(r)
        pieces_view.append({
            "piece_id": spec.piece_id,
            "compatible_dyes": sorted(spec.compatible),
            "outcome_groups": [render_group(g, counts_response) for g in spec.groups],
            "washed": bool(r["washed"]),
        })

    blocked_reason: str | None = None
    safe_actions: List[Dict[str, Any]] = []
    if row["status"] == "awaiting_report":
        blocked_reason = (
            f"布 {row['pending_piece']} 已入槽，暂停开洗和换水，"
            "请先调用 /report 回报该布的出槽结果"
        )
    elif remaining:
        safe_actions = [dict(a) for a in planner.safe_actions(tank, quota, remaining)]
        for action in safe_actions:
            if "possible_outcomes" in action:
                action["possible_outcomes"] = [
                    render_any(g, counts_response)
                    for g in action["possible_outcomes"]
                ]
        if not safe_actions:
            blocked_reason = "未洗完且无路可走：停洗（当前没有任何能保证在额度内洗完的动作）"
    # remaining 为空即 done，清单为空属正常

    events = [
        {"at": e["at"], "kind": e["kind"],
         "detail": _event_detail(json.loads(e["detail"]), counts_response)}
        for e in db.get_events(conn, order_id)
    ]

    return {
        "order_id": order_id,
        "status": row["status"],
        "tank_dyes": render_group(tank, counts_response),
        "water_changes_left": quota,
        "pending_piece": row["pending_piece"],
        "pieces": pieces_view,
        "remaining_piece_ids": sorted(remaining),
        "safe_actions": safe_actions,
        "blocked_reason": blocked_reason,
        "events": events,
    }


# ---- 开单 -------------------------------------------------------------------

@app.post("/orders", status_code=201)
def create_order(
    payload: OrderIn,
    format: Format = Query(default=None, description="响应格式；counts 表示计数映射"),
) -> Dict[str, Any]:
    counts_response = _resolve_format(None, format)
    tank = normalize_counts(payload.initial_tank)
    specs = payload.to_specs()
    with db.transaction() as conn:
        order_id = db.create_order(conn, tank, payload.water_changes, specs)
        return _build_state(conn, order_id, counts_response)


# ---- 查询 -------------------------------------------------------------------

@app.get("/orders/{order_id}")
def get_order(
    order_id: str,
    format: Format = Query(default=None, description="响应格式；counts 表示计数映射"),
) -> Dict[str, Any]:
    with db.transaction() as conn:
        return _build_state(conn, order_id, _resolve_format(None, format))


# ---- 开洗 -------------------------------------------------------------------

@app.post("/orders/{order_id}/wash")
def wash(
    order_id: str,
    payload: WashIn,
    format: Format = Query(default=None, description="响应格式；counts 表示计数映射"),
) -> Dict[str, Any]:
    counts_response = _resolve_format(payload.format, format)
    with db.transaction() as conn:
        row = db.get_order_row(conn, order_id)
        if row is None:
            raise HTTPException(404, "订单不存在")
        if row["status"] == "awaiting_report":
            raise HTTPException(
                409, f"布 {row['pending_piece']} 在槽中，暂停开洗，请先回报出槽结果")
        if row["status"] == "done":
            raise HTTPException(409, "订单已洗完，无需再洗")

        piece_rows = db.get_pieces(conn, order_id)
        piece_map = {r["piece_id"]: r for r in piece_rows}
        target = piece_map.get(payload.piece_id)
        if target is None:
            raise HTTPException(404, f"订单内没有布 {payload.piece_id}")
        if target["washed"]:
            raise HTTPException(409, f"布 {payload.piece_id} 已经洗过")

        planner = Planner({r["piece_id"]: db.row_to_spec(r) for r in piece_rows})
        tank = db.row_to_tank(row)
        remaining = frozenset(r["piece_id"] for r in piece_rows if not r["washed"])
        safe = planner.safe_actions(tank, row["quota_left"], remaining)
        if not any(a["type"] == "wash" and a["piece_id"] == payload.piece_id
                   for a in safe):
            # 区分两种拒收原因，便于排障；进度不变
            spec = db.row_to_spec(target)
            if any(dye not in spec.compatible for dye, _ in tank):
                raise HTTPException(
                    422,
                    f"不能洗 {payload.piece_id}：槽内存在它不能接触的染料 "
                    f"{sorted({d for d, _ in tank if d not in spec.compatible})}；"
                    "且该动作不在当前可做清单内，进度未改动")
            raise HTTPException(
                422,
                f"洗 {payload.piece_id} 不在当前可做清单内：存在某种出槽结果会导致"
                "无法在剩余换水额度内洗完，进度未改动")

        conn.execute(
            "UPDATE orders SET status = 'awaiting_report', pending_piece = ?, "
            "updated_at = ? WHERE order_id = ?",
            (payload.piece_id, db._now(), order_id),
        )
        db.log_event(conn, order_id, "wash", {"piece_id": payload.piece_id,
                                              "tank_before": counts_to_map(tank)})
        return _build_state(conn, order_id, counts_response)


# ---- 回报 -------------------------------------------------------------------

@app.post("/orders/{order_id}/report")
def report(
    order_id: str,
    payload: ReportIn,
    format: Format = Query(default=None, description="响应格式；counts 表示计数映射"),
) -> Dict[str, Any]:
    counts_response = _resolve_format(payload.format, format)
    with db.transaction() as conn:
        row = db.get_order_row(conn, order_id)
        if row is None:
            raise HTTPException(404, "订单不存在")
        if row["status"] != "awaiting_report":
            raise HTTPException(409, "当前没有入槽待回报的布，回报被拒收（进度未改动）")
        if payload.piece_id != row["pending_piece"]:
            raise HTTPException(
                422,
                f"当前在槽的是布 {row['pending_piece']}，不能替布 "
                f"{payload.piece_id} 回报；进度未改动")

        piece_rows = db.get_pieces(conn, order_id)
        target = next((r for r in piece_rows if r["piece_id"] == payload.piece_id), None)
        spec = db.row_to_spec(target)
        observed = payload.to_counts()

        if observed not in spec.groups:
            prefill = [render_group(g, counts_response) for g in spec.groups]
            raise HTTPException(
                422,
                f"回报 {render_group(observed, counts_response)} 与布 "
                f"{payload.piece_id} 预填的任何一组都不相同"
                f"（预填：{prefill}），拒收且进度未改动")

        tank = db.row_to_tank(row)
        new_tank = add_groups(tank, observed)
        db.update_tank(conn, order_id, new_tank)
        conn.execute(
            "UPDATE pieces SET washed = 1 WHERE order_id = ? AND piece_id = ?",
            (order_id, payload.piece_id),
        )
        remaining = [r for r in piece_rows
                     if not r["washed"] and r["piece_id"] != payload.piece_id]
        new_status = "done" if not remaining else "active"
        conn.execute(
            "UPDATE orders SET status = ?, pending_piece = NULL, updated_at = ? "
            "WHERE order_id = ?",
            (new_status, db._now(), order_id),
        )
        db.log_event(conn, order_id, "report", {
            "piece_id": payload.piece_id,
            "added_dyes": counts_to_map(observed),
            "tank_after": counts_to_map(new_tank),
        })
        return _build_state(conn, order_id, counts_response)


# ---- 换水 -------------------------------------------------------------------

@app.post("/orders/{order_id}/change")
def change_water(
    order_id: str,
    payload: ChangeIn | None = None,
    format: Format = Query(default=None, description="响应格式；counts 表示计数映射"),
) -> Dict[str, Any]:
    counts_response = _resolve_format(payload.format if payload else None, format)
    with db.transaction() as conn:
        row = db.get_order_row(conn, order_id)
        if row is None:
            raise HTTPException(404, "订单不存在")
        if row["status"] == "awaiting_report":
            raise HTTPException(
                409, f"布 {row['pending_piece']} 在槽中，暂停换水，请先回报出槽结果")
        if row["status"] == "done":
            raise HTTPException(409, "订单已洗完，无需换水")

        tank = db.row_to_tank(row)
        if not tank:
            raise HTTPException(422, "槽内没有残留染料，不能换水（进度未改动）")
        if row["quota_left"] <= 0:
            raise HTTPException(422, "换水额度已用完（进度未改动）")

        piece_rows = db.get_pieces(conn, order_id)
        planner = Planner({r["piece_id"]: db.row_to_spec(r) for r in piece_rows})
        remaining = frozenset(r["piece_id"] for r in piece_rows if not r["washed"])
        safe = planner.safe_actions(tank, row["quota_left"], remaining)
        if not any(a["type"] == "change" for a in safe):
            raise HTTPException(
                422, "换水不在当前可做清单内：换水后仍无法保证在额度内洗完，"
                     "已拒收且进度未改动")

        db.update_tank(conn, order_id, ())
        conn.execute(
            "UPDATE orders SET quota_left = quota_left - 1, updated_at = ? "
            "WHERE order_id = ?",
            (db._now(), order_id),
        )
        db.log_event(conn, order_id, "change", {
            "cleared_dyes": counts_to_map(tank),
            "quota_left": row["quota_left"] - 1,
        })
        return _build_state(conn, order_id, counts_response)
