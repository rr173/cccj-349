"""只读世界视图：已落位 + 在途目的保留 + 领用归还保留 的统一查询。

三类占用在任何冲突检查中等效：
* 已落位瓶（``placements`` 且不在途、未借出）；
* 在途瓶的目的保留（``transits`` 未终结记录，虚拟落位于保留格）；
* 已领走瓶的归还保留（``kit_issues`` 未归还记录，虚拟落位于原格）——
  瓶虽不在柜内，原格仍保留其容量与类别隔离条件，直到原瓶实际归还。

本模块只读不写；所有调用方须在 ``database.transaction()`` 内使用。
"""
from __future__ import annotations

import sqlite3

from .common import OPEN_TRANSIT_STATUSES
from .rules import can_place_in_cell


def load_static(conn: sqlite3.Connection) -> dict:
    bottles = {r["id"]: (r["category"], r["volume"]) for r in conn.execute("SELECT * FROM bottles")}
    cells = {r["id"]: r for r in conn.execute("SELECT * FROM cells")}
    cell_tray = {r["cell_id"]: r["tray_id"] for r in conn.execute("SELECT * FROM cell_trays")}
    incompat = frozenset((r["category_a"], r["category_b"]) for r in conn.execute("SELECT * FROM incompatible_pairs"))
    return {"bottles": bottles, "cells": cells, "cell_tray": cell_tray, "incompat": incompat}


def open_transits(conn: sqlite3.Connection, exclude: str | None = None) -> list[sqlite3.Row]:
    sql = f"SELECT * FROM transits WHERE status IN {OPEN_TRANSIT_STATUSES}"
    params: tuple = ()
    if exclude:
        sql += " AND id != ?"
        params = (exclude,)
    return list(conn.execute(sql, params).fetchall())


def out_bottle_cells(conn: sqlite3.Connection) -> dict[str, str]:
    """已领走未归还的瓶 -> 其归还保留格（领用时的原格）。"""
    return {
        r["bottle_id"]: r["origin_cell"]
        for r in conn.execute("SELECT bottle_id, origin_cell FROM kit_issues WHERE status='out'")
    }


def effective_settled(
    conn: sqlite3.Connection,
    exclude_bottle: str | None = None,
    exclude_transit: str | None = None,
) -> dict[str, str]:
    """当前世界视图：已落位瓶 + 在途目的保留 + 领用归还保留（后两者为虚拟落位）。"""
    moving = {t["bottle_id"] for t in open_transits(conn)}
    out = out_bottle_cells(conn)
    settled: dict[str, str] = {}
    for r in conn.execute("SELECT bottle_id, cell_id FROM placements"):
        bottle_id = r["bottle_id"]
        if bottle_id in moving or bottle_id in out:
            continue
        settled[bottle_id] = r["cell_id"]
    # 在途瓶按其保留目的格占位。
    for t in open_transits(conn, exclude=exclude_transit):
        settled[t["bottle_id"]] = t["reserved_cell"]
    # 已领走瓶按归还保留在原格占位。
    for bottle_id, origin_cell in out.items():
        settled[bottle_id] = origin_cell
    if exclude_bottle:
        settled.pop(exclude_bottle, None)
    return settled


def view_dicts(static: dict) -> tuple[dict, dict, dict, frozenset, frozenset]:
    bottle_categories = {b: c for b, (c, _v) in static["bottles"].items()}
    bottle_volumes = {b: v for b, (_c, v) in static["bottles"].items()}
    cell_capacity = {cid: row["capacity"] for cid, row in static["cells"].items()}
    closed = frozenset(cid for cid, row in static["cells"].items() if row["closed"])
    transit_cells = frozenset(cid for cid, row in static["cells"].items() if row["is_transit"])
    return bottle_categories, bottle_volumes, cell_capacity, closed, transit_cells


def check_placement(
    conn: sqlite3.Connection,
    bottle_id: str,
    cell_id: str,
    exclude_transit: str | None = None,
) -> tuple[bool, str]:
    """检查把 bottle_id 放入 cell_id 是否合法（已落位 + 在途保留 + 归还保留统一约束）。"""
    static = load_static(conn)
    cats, vols, caps, closed, _ = view_dicts(static)
    if cell_id not in caps:
        return False, f"格 {cell_id} 不存在"
    view = effective_settled(conn, exclude_bottle=bottle_id, exclude_transit=exclude_transit)
    return can_place_in_cell(
        bottle_id, cell_id, view, cats, vols, caps, static["cell_tray"], static["incompat"], closed
    )
