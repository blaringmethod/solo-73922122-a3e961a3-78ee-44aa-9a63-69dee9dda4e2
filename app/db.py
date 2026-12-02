"""SQLite 持久化层。

一个订单一行主记录；槽内染料以"染料名 -> 份数"的 JSON 对象存储，
布的静态规格（可接触染料、预填结果组）与运行时状态分表存放。
计数格式的份数按种保存，百万份只占一个整数，不再逐份展开。
所有写操作在单连接事务内完成，校验失败即回滚，拒收请求保留原进度。

兼容旧库：旧版把槽内染料与预填组存成逐份名称的 JSON 数组；
读取时统一经 `normalize_counts` 兼容两种形态，新写入一律用计数对象，
旧订单照常可读可续洗。
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

from .planner import (
    Counts, PieceSpec, counts_to_map, counts_to_names, normalize_counts,
)

MAX_PIECES = 8
MAX_DYES = 3
MAX_QUOTA = 8

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    order_id      TEXT PRIMARY KEY,
    tank_json     TEXT NOT NULL,          -- 槽内残留染料（计数对象；旧库可能是名称数组）
    quota_left    INTEGER NOT NULL,
    status        TEXT NOT NULL,          -- active | awaiting_report | done
    pending_piece TEXT,                   -- awaiting_report 时入槽的布
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pieces (
    order_id   TEXT NOT NULL,
    piece_id   TEXT NOT NULL,
    idx        INTEGER NOT NULL,          -- 开单时的布序号（1 起）
    compatible_json TEXT NOT NULL,        -- 可接触染料 JSON 数组
    groups_json TEXT NOT NULL,            -- 预填各组结果（计数对象数组；旧库可能是名称数组的数组）
    washed     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (order_id, piece_id),
    FOREIGN KEY (order_id) REFERENCES orders(order_id)
);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    at      TEXT NOT NULL,
    kind    TEXT NOT NULL,                -- create | wash | report | change
    detail  TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def db_path() -> str:
    return os.environ.get("DYE_DB_PATH", "/data/dye.db")


def connect() -> sqlite3.Connection:
    path = db_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def log_event(conn: sqlite3.Connection, order_id: str, kind: str, detail: Dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO events(order_id, at, kind, detail) VALUES (?, ?, ?, ?)",
        (order_id, _now(), kind, json.dumps(detail, ensure_ascii=False)),
    )


# ---- 订单创建 ---------------------------------------------------------------

def create_order(conn: sqlite3.Connection, tank: Counts, quota: int,
                 piece_specs: List[PieceSpec]) -> str:
    order_id = uuid.uuid4().hex
    now = _now()
    conn.execute(
        "INSERT INTO orders(order_id, tank_json, quota_left, status, pending_piece, "
        "created_at, updated_at) VALUES (?, ?, ?, 'active', NULL, ?, ?)",
        (order_id, json.dumps(counts_to_map(tank), ensure_ascii=False), quota, now, now),
    )
    for idx, p in enumerate(piece_specs, start=1):
        conn.execute(
            "INSERT INTO pieces(order_id, piece_id, idx, compatible_json, groups_json, washed) "
            "VALUES (?, ?, ?, ?, ?, 0)",
            (order_id, p.piece_id, idx,
             json.dumps(sorted(p.compatible), ensure_ascii=False),
             json.dumps([counts_to_map(g) for g in p.groups], ensure_ascii=False)),
        )
    log_event(conn, order_id, "create", {
        "initial_tank": counts_to_map(tank),
        "quota": quota,
        "pieces": [p.piece_id for p in piece_specs],
    })
    return order_id


# ---- 读取 -------------------------------------------------------------------

def get_order_row(conn: sqlite3.Connection, order_id: str) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM orders WHERE order_id = ?", (order_id,)
    ).fetchone()


def get_pieces(conn: sqlite3.Connection, order_id: str) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM pieces WHERE order_id = ? ORDER BY idx", (order_id,)
    ).fetchall()


def get_events(conn: sqlite3.Connection, order_id: str) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT at, kind, detail FROM events WHERE order_id = ? ORDER BY id",
        (order_id,),
    ).fetchall()


def _stored_to_counts(value: Any) -> Counts:
    """兼容旧库的逐份名称数组与新库的计数对象，统一成计数元组。"""
    return normalize_counts(value)


def row_to_tank(row: sqlite3.Row) -> Counts:
    return _stored_to_counts(json.loads(row["tank_json"]))


def row_to_spec(row: sqlite3.Row) -> PieceSpec:
    return PieceSpec(
        piece_id=row["piece_id"],
        compatible=frozenset(json.loads(row["compatible_json"])),
        groups=tuple(_stored_to_counts(g) for g in json.loads(row["groups_json"])),
    )


def update_tank(conn: sqlite3.Connection, order_id: str, tank: Counts) -> None:
    conn.execute(
        "UPDATE orders SET tank_json = ?, updated_at = ? WHERE order_id = ?",
        (json.dumps(counts_to_map(tank), ensure_ascii=False), _now(), order_id),
    )


__all__ = [
    "MAX_PIECES", "MAX_DYES", "MAX_QUOTA", "init_db", "transaction",
    "create_order", "get_order_row", "get_pieces", "get_events",
    "row_to_tank", "row_to_spec", "update_tank", "log_event", "_now",
    "counts_to_names",
]
