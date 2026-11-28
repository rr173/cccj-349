"""成套预订、领用与原格归还。

建模要点
========
* 一张预订单（``kit_orders``）有一到多个需求项（``kit_order_items``），
  每项列出可接受类别并需要一只瓶；具体瓶号在领用时才确定。
* 可领用瓶 = 已落位在普通柜格（非中转格）且不在途、未借出的瓶。
  同一只瓶同一时刻只能满足一项需求。
* 预订/领用/迁位类操作共同维护一条不变式：**当前全部未领用单都能各自
  领齐**（存在“需求项 -> 可用瓶”的完备匹配）。预订创建与领用发放都在
  同一事务内做匹配校验；领用时对全部未领用单做一次联合匹配，本单按
  匹配发齐，其余单的可兑现性由同一匹配见证。
* 领走瓶不再计入柜内实物，但 ``kit_issues`` 未归还记录在原格形成
  **归还保留**（容量 + 类别隔离），与在途目的保留一起进入
  ``state.effective_settled`` 统一约束后续所有操作。
* 幂等：领用以 (订单, claim_request_no) 去重，重复请求返回同一次发放
  结果；归还批次以 (订单, request_no) 去重，同号同集合返回原结果，
  同号不同集合拒绝。全部状态持久化在 SQLite，重启后回执仍可重放。
"""
from __future__ import annotations

import json
import sqlite3

from . import database, state
from .common import ServiceError, bump_cells, log_event, new_id, now_ts


# ---------------------------------------------------------------- 匹配

def _pending_items(conn: sqlite3.Connection) -> list[dict]:
    """全部未领用单的需求项：[{key, order_id, item_no, categories}]。"""
    rows = conn.execute(
        "SELECT i.id, i.order_id, i.item_no, i.categories FROM kit_order_items i "
        "JOIN kit_orders o ON o.id = i.order_id WHERE o.status='pending' "
        "ORDER BY i.id"
    ).fetchall()
    return [
        {
            "key": r["id"],
            "order_id": r["order_id"],
            "item_no": r["item_no"],
            "categories": tuple(json.loads(r["categories"])),
        }
        for r in rows
    ]


def available_bottles(
    conn: sqlite3.Connection,
    *,
    positions: dict[str, str] | None = None,
    unavailable_extra=frozenset(),
) -> dict[str, str]:
    """可领用瓶 -> 类别。

    只有已落位在普通柜格（非中转格）的瓶可供领用；在途、已领走和
    ``unavailable_extra`` 指定的瓶不可用。``positions`` 缺省为当前账面，
    可传入模拟账面（如盘点更正后的布局）做前瞻校验。
    """
    static = state.load_static(conn)
    cats = {b: c for b, (c, _v) in static["bottles"].items()}
    moving = {t["bottle_id"] for t in state.open_transits(conn)}
    out = state.out_bottle_cells(conn)
    transit_cells = {cid for cid, row in static["cells"].items() if row["is_transit"]}
    skip = moving | set(out) | set(unavailable_extra)
    if positions is None:
        positions = {
            r["bottle_id"]: r["cell_id"]
            for r in conn.execute("SELECT bottle_id, cell_id FROM placements")
        }
    return {
        b: cats[b]
        for b, cell in positions.items()
        if b not in skip and cell not in transit_cells and b in cats
    }


def _match(items: list[dict], avail: dict[str, str]) -> dict[int, str] | None:
    """需求项 -> 瓶 的完备匹配（增广路算法，确定性）。

    每项按 (可选瓶数, key) 排序依次匹配，瓶按编号序尝试；返回
    {item_key: bottle_id} 覆盖全部需求项，不可完备匹配时返回 None。
    """
    cand: dict[int, list[str]] = {}
    for it in items:
        c = sorted(b for b, cat in avail.items() if cat in it["categories"])
        if not c:
            return None
        cand[it["key"]] = c
    order = sorted(cand, key=lambda k: (len(cand[k]), k))
    holder: dict[str, int] = {}   # 瓶 -> 需求项 key
    result: dict[int, str] = {}

    def augment(key: int, seen: set[str]) -> bool:
        for b in cand[key]:
            if b in seen:
                continue
            seen.add(b)
            if b not in holder or augment(holder[b], seen):
                holder[b] = key
                result[key] = b
                return True
        return False

    for key in order:
        if not augment(key, set()):
            return None
    return result


def all_pending_feasible(
    conn: sqlite3.Connection,
    *,
    positions: dict[str, str] | None = None,
    unavailable_extra=frozenset(),
) -> bool:
    items = _pending_items(conn)
    if not items:
        return True
    avail = available_bottles(conn, positions=positions, unavailable_extra=unavailable_extra)
    return _match(items, avail) is not None


def ensure_all_pending_feasible(
    conn: sqlite3.Connection,
    *,
    positions: dict[str, str] | None = None,
    unavailable_extra=frozenset(),
    context: str = "",
) -> None:
    """守护不变式：全部未领用预订单仍能各自领齐，否则拒绝该操作。"""
    if not all_pending_feasible(conn, positions=positions, unavailable_extra=unavailable_extra):
        suffix = f"（{context}）" if context else ""
        raise ServiceError(
            "conflict",
            f"该操作会使未领用预订单无法各自领齐{suffix}，已拒绝",
        )


# ---------------------------------------------------------------- 单据查询

def _order_items(conn: sqlite3.Connection, order_id: str) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM kit_order_items WHERE order_id=? ORDER BY item_no", (order_id,)
    ).fetchall())


def _order_issues(conn: sqlite3.Connection, order_id: str) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM kit_issues WHERE order_id=? ORDER BY id", (order_id,)
    ).fetchall())


def _order_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    items = _order_items(conn, row["id"])
    issues = _order_issues(conn, row["id"])
    issue_by_item = {i["item_id"]: i for i in issues}
    item_no_by_id = {it["id"]: it["item_no"] for it in items}
    static = state.load_static(conn)
    batches = [
        {
            "batch_id": b["id"],
            "request_no": b["request_no"],
            "bottles": json.loads(b["bottles"]),
            "created_at": b["created_at"],
        }
        for b in conn.execute(
            "SELECT * FROM kit_return_batches WHERE order_id=? ORDER BY rowid", (row["id"],)
        ).fetchall()
    ]
    item_dicts = []
    for it in items:
        iss = issue_by_item.get(it["id"])
        item_dicts.append({
            "item_no": it["item_no"],
            "categories": json.loads(it["categories"]),
            "issued_bottle": (
                {"bottle_id": iss["bottle_id"], "origin_cell": iss["origin_cell"]}
                if iss else None
            ),
        })
    return {
        "id": row["id"],
        "status": row["status"],
        "created_at": row["created_at"],
        "claimed_at": row["claimed_at"],
        "cancelled_at": row["cancelled_at"],
        "claim_request_no": row["claim_request_no"],
        "items": item_dicts,
        "issues": [
            {
                "item_no": item_no_by_id[iss["item_id"]],
                "bottle_id": iss["bottle_id"],
                "category": static["bottles"][iss["bottle_id"]][0]
                if iss["bottle_id"] in static["bottles"] else None,
                "origin_cell": iss["origin_cell"],
                "status": iss["status"],
                "issued_at": iss["issued_at"],
                "returned_at": iss["returned_at"],
            }
            for iss in issues
        ],
        "outstanding_bottles": sorted(i["bottle_id"] for i in issues if i["status"] == "out"),
        "return_batches": batches,
    }


def _get_order_row(conn: sqlite3.Connection, order_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM kit_orders WHERE id=?", (order_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", f"预订单 {order_id} 不存在", 404)
    return row


def get_order(order_id: str) -> dict:
    with database.transaction() as conn:
        return _order_dict(conn, _get_order_row(conn, order_id))


def list_orders(status: str | None = None) -> list[dict]:
    with database.transaction() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM kit_orders WHERE status=? ORDER BY created_at, rowid", (status,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM kit_orders ORDER BY created_at, rowid").fetchall()
        return [_order_dict(conn, r) for r in rows]


# ---------------------------------------------------------------- 预订

def create_order(payload) -> dict:
    with database.transaction() as conn:
        static = state.load_static(conn)
        if not static["bottles"]:
            raise ServiceError("not_found", "尚未录入场景", 404)
        known_categories = {cat for cat, _v in static["bottles"].values()}
        for item in payload.items:
            unknown = sorted(set(item.categories) - known_categories)
            if unknown:
                raise ServiceError(
                    "invalid", f"需求项引用了场景中不存在的类别：{unknown}", 400
                )

        order_id = new_id("ko")
        conn.execute(
            "INSERT INTO kit_orders(id, status, created_at) VALUES (?, 'pending', ?)",
            (order_id, now_ts()),
        )
        for no, item in enumerate(payload.items, start=1):
            conn.execute(
                "INSERT INTO kit_order_items(order_id, item_no, categories) VALUES (?,?,?)",
                (order_id, no, json.dumps(list(item.categories), ensure_ascii=False)),
            )
        # 预订成功的前提：包含本单在内的全部未领用单都能各自领齐。
        ensure_all_pending_feasible(conn, context=f"预订单 {order_id} 超出当前可领用瓶供给")
        log_event(
            conn, "kit.order_create",
            f"{order_id} {len(payload.items)} 项 "
            f"{[list(i.categories) for i in payload.items]}",
        )
        return _order_dict(conn, _get_order_row(conn, order_id))


def cancel_order(order_id: str) -> dict:
    with database.transaction() as conn:
        row = _get_order_row(conn, order_id)
        if row["status"] == "cancelled":
            return _order_dict(conn, row)  # 幂等：重复取消返回原状态
        if row["status"] != "pending":
            raise ServiceError("conflict", f"预订单 {order_id} 已领用，不能取消；须先归还全部瓶")
        conn.execute(
            "UPDATE kit_orders SET status='cancelled', cancelled_at=? WHERE id=?",
            (now_ts(), order_id),
        )
        log_event(conn, "kit.order_cancel", order_id)
        return _order_dict(conn, _get_order_row(conn, order_id))


# ---------------------------------------------------------------- 领用

def _claim_result(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """发放回执：只含发放时确定的事实（瓶号/类别/原格），重启后可原样重放。"""
    items = _order_items(conn, row["id"])
    issues = _order_issues(conn, row["id"])
    static = state.load_static(conn)
    item_no = {it["id"]: it["item_no"] for it in items}
    return {
        "order_id": row["id"],
        "request_no": row["claim_request_no"],
        "status": row["status"],
        "claimed_at": row["claimed_at"],
        "issued": [
            {
                "item_no": item_no[iss["item_id"]],
                "bottle_id": iss["bottle_id"],
                "category": static["bottles"][iss["bottle_id"]][0],
                "origin_cell": iss["origin_cell"],
            }
            for iss in issues
        ],
    }


def claim_order(order_id: str, request_no: str) -> dict:
    with database.transaction() as conn:
        row = _get_order_row(conn, order_id)
        if row["status"] == "cancelled":
            raise ServiceError("conflict", f"预订单 {order_id} 已取消，不能领用")
        if row["status"] == "claimed":
            if row["claim_request_no"] == request_no:
                return _claim_result(conn, row)  # 重复请求：返回同一次发放结果
            raise ServiceError(
                "conflict",
                f"预订单 {order_id} 已凭请求号 {row['claim_request_no']} 领用，"
                f"不同请求号 {request_no} 拒绝重复发放",
            )

        # 对全部未领用单做联合匹配：本单按匹配一次发齐，其余单的可兑现性
        # 由同一匹配见证（事务内串行，并发不会重复领出同一只瓶）。
        items = _pending_items(conn)
        avail = available_bottles(conn)
        matched = _match(items, avail)
        if matched is None:
            raise ServiceError(
                "conflict", "当前可领用瓶不足以让全部未领用预订单各自领齐，本次领用被拒绝"
            )
        positions = {
            r["bottle_id"]: r["cell_id"]
            for r in conn.execute("SELECT bottle_id, cell_id FROM placements")
        }
        own_items = [it for it in items if it["order_id"] == order_id]
        now = now_ts()
        origin_cells = set()
        for it in own_items:
            bottle_id = matched[it["key"]]
            origin = positions[bottle_id]
            origin_cells.add(origin)
            conn.execute(
                "INSERT INTO kit_issues(order_id, item_id, bottle_id, origin_cell, status, issued_at) "
                "VALUES (?,?,?,?, 'out', ?)",
                (order_id, it["key"], bottle_id, origin, now),
            )
        conn.execute(
            "UPDATE kit_orders SET status='claimed', claim_request_no=?, claimed_at=? WHERE id=?",
            (request_no, now, order_id),
        )
        # 盘点视角：原格实物离开（留下归还保留），已开启的清单须重数。
        bump_cells(conn, origin_cells)
        log_event(
            conn, "kit.claim",
            f"{order_id} 请求号 {request_no} 发出 "
            f"{[(matched[it['key']], positions[matched[it['key']]]) for it in own_items]}",
        )
        return _claim_result(conn, _get_order_row(conn, order_id))


# ---------------------------------------------------------------- 归还

def _batch_result(conn: sqlite3.Connection, batch: sqlite3.Row) -> dict:
    """批次回执：由批次历史确定性重建（重启后重放结果一致）。"""
    order_id = batch["order_id"]
    issued = [r["bottle_id"] for r in conn.execute(
        "SELECT bottle_id FROM kit_issues WHERE order_id=? ORDER BY id", (order_id,)
    ).fetchall()]
    prior = conn.execute(
        "SELECT bottles FROM kit_return_batches WHERE order_id=? AND rowid<=? ORDER BY rowid",
        (order_id, batch["rowid"]),
    ).fetchall()
    returned_so_far = {b for p in prior for b in json.loads(p["bottles"])}
    outstanding = sorted(b for b in issued if b not in returned_so_far)
    issues = {
        r["bottle_id"]: r["origin_cell"]
        for r in conn.execute(
            "SELECT bottle_id, origin_cell FROM kit_issues WHERE order_id=?", (order_id,)
        ).fetchall()
    }
    bottles = json.loads(batch["bottles"])
    return {
        "batch_id": batch["id"],
        "order_id": order_id,
        "request_no": batch["request_no"],
        "returned_at": batch["created_at"],
        "returned": [
            {"bottle_id": b, "origin_cell": issues[b]} for b in bottles
        ],
        "outstanding_bottles": outstanding,
        "all_returned": not outstanding,
    }


def return_bottles(order_id: str, request_no: str, bottles: list[str]) -> dict:
    with database.transaction() as conn:
        row = _get_order_row(conn, order_id)
        wanted = sorted(set(bottles))

        # 幂等重放：同一订单同一请求号，同集合返回原结果，不同集合拒绝。
        existing = conn.execute(
            "SELECT rowid, * FROM kit_return_batches WHERE order_id=? AND request_no=?",
            (order_id, request_no),
        ).fetchone()
        if existing is not None:
            if sorted(json.loads(existing["bottles"])) == wanted:
                return _batch_result(conn, existing)
            raise ServiceError(
                "conflict",
                f"请求号 {request_no} 已用于本单另一组归还瓶 "
                f"{sorted(json.loads(existing['bottles']))}，与本次 {wanted} 不一致，已拒绝",
            )

        if row["status"] != "claimed":
            raise ServiceError(
                "conflict", f"预订单 {order_id} 状态为 {row['status']}，没有可归还的瓶"
            )

        # 整批校验：任何不属于本单或已归还的瓶都使整批拒绝（不落任何部分结果）。
        issues = {
            r["bottle_id"]: r for r in conn.execute(
                "SELECT * FROM kit_issues WHERE order_id=?", (order_id,)
            ).fetchall()
        }
        foreign = [b for b in wanted if b not in issues]
        already = [b for b in wanted if b in issues and issues[b]["status"] == "returned"]
        if foreign or already:
            parts = []
            if foreign:
                parts.append(f"不属于本单的瓶 {foreign}")
            if already:
                parts.append(f"已归还的瓶 {already}")
            raise ServiceError("conflict", "整批拒绝：" + "；".join(parts))

        # 防御性复核：归还保留保证了原格仍可接收，此处按当前规则再确认一次。
        for b in wanted:
            origin = issues[b]["origin_cell"]
            ok, reason = state.check_placement(conn, b, origin)
            if not ok:
                raise ServiceError(
                    "conflict",
                    f"瓶 {b} 的原格 {origin} 当前无法接收（{reason}），本批未登记，请稍后重试",
                )

        now = now_ts()
        batch_id = new_id("krt")
        conn.execute(
            "INSERT INTO kit_return_batches(id, order_id, request_no, bottles, created_at) "
            "VALUES (?,?,?,?,?)",
            (batch_id, order_id, request_no, json.dumps(wanted, ensure_ascii=False), now),
        )
        origin_cells = set()
        for b in wanted:
            origin = issues[b]["origin_cell"]
            origin_cells.add(origin)
            conn.execute(
                "UPDATE kit_issues SET status='returned', returned_at=? WHERE id=?",
                (now, issues[b]["id"]),
            )
            # 借出期间 placements 始终指向原格（借出瓶不可搬），防御性复位。
            conn.execute(
                "INSERT INTO placements(bottle_id, cell_id) VALUES (?,?) "
                "ON CONFLICT(bottle_id) DO UPDATE SET cell_id=excluded.cell_id",
                (b, origin),
            )
        # 盘点视角：原格实物回到柜内，已开启的清单须重数。
        bump_cells(conn, origin_cells)
        log_event(conn, "kit.return", f"{order_id} 批次 {batch_id} 请求号 {request_no} 瓶 {wanted}")
        batch = conn.execute(
            "SELECT rowid, * FROM kit_return_batches WHERE id=?", (batch_id,)
        ).fetchone()
        return _batch_result(conn, batch)


# ---------------------------------------------------------------- 场景重建守护

def ensure_scenario_rebuildable(conn: sqlite3.Connection) -> None:
    """未取消的待领单或尚未归还的瓶会阻止重建场景。"""
    pending = conn.execute(
        "SELECT COUNT(*) AS n FROM kit_orders WHERE status='pending'"
    ).fetchone()["n"]
    out = conn.execute(
        "SELECT COUNT(*) AS n FROM kit_issues WHERE status='out'"
    ).fetchone()["n"]
    if pending or out:
        parts = []
        if pending:
            parts.append(f"{pending} 张未取消的待领预订单")
        if out:
            parts.append(f"{out} 只尚未归还的领用瓶")
        raise ServiceError("conflict", "存在" + "和".join(parts) + "，不能重建场景")
