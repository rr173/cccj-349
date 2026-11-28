"""业务服务层：所有状态变更都在 SQLite 立即事务 + 进程锁内完成。

关键建模：
* ``placements`` 记录每瓶“最近一次确认落位”的格；
* 存在未终结在途（in_transit / exception）的瓶不算已落位，其体积从来源格
  释放，并在目的格形成保留；
* 已领走未归还的瓶（kit_issues）也不算已落位，其原格形成归还保留
  （容量 + 类别隔离），直到原瓶实际归还；
* 在途目的保留与领用归还保留在冲突检查时被视为“虚拟已落位”，于是容量、
  同格、同托盘不相容检查一次覆盖已落位瓶与全部保留；
* 超时/重启不会自动回退在途瓶，只有显式确认、退回或异常处置才终结在途。
"""
from __future__ import annotations

import sqlite3

from . import database, kit, state
from .common import (  # noqa: F401  (ServiceError/OPEN_TRANSIT_STATUSES 供路由、测试复用)
    OPEN_TRANSIT_STATUSES,
    ServiceError,
    bump_cells,
    log_event,
    new_id,
    now_ts,
)
from .rules import check_layout, normalize_pair
from .solver import (
    NoSolutionError,
    SearchLimitExceeded,
    SolverError,
    SolverInput,
    solve,
    validate_endpoints,
)


def _now() -> str:
    return now_ts()


def _new_id(prefix: str) -> str:
    return new_id(prefix)


def _log(conn: sqlite3.Connection, kind: str, detail: str) -> None:
    log_event(conn, kind, detail)


# ---------------------------------------------------------------- 数据读取

def _load_static(conn: sqlite3.Connection) -> dict:
    """委托给 state 模块的统一静态数据视图。"""
    return state.load_static(conn)


def _open_transits(conn: sqlite3.Connection, exclude: str | None = None) -> list[sqlite3.Row]:
    return state.open_transits(conn, exclude=exclude)


def _effective_settled(
    conn: sqlite3.Connection,
    exclude_bottle: str | None = None,
    exclude_transit: str | None = None,
) -> dict[str, str]:
    """当前世界视图：已落位瓶 + 在途目的保留 + 领用归还保留（虚拟落位）。"""
    return state.effective_settled(
        conn, exclude_bottle=exclude_bottle, exclude_transit=exclude_transit
    )


def _view_dicts(static: dict) -> tuple[dict, dict, dict, frozenset, frozenset]:
    return state.view_dicts(static)


def _check_placement(
    conn: sqlite3.Connection,
    bottle_id: str,
    cell_id: str,
    exclude_transit: str | None = None,
) -> tuple[bool, str]:
    return state.check_placement(conn, bottle_id, cell_id, exclude_transit=exclude_transit)


def _guard_no_open_exceptions(conn: sqlite3.Connection) -> None:
    n = conn.execute("SELECT COUNT(*) AS n FROM exceptions WHERE status='open'").fetchone()["n"]
    if n:
        raise ServiceError("conflict", f"存在 {n} 条未处置异常，必须先处置才能继续该操作")


# ---------------------------------------------------------------- 场景录入

def setup_scenario(payload) -> dict:
    with database.transaction() as conn:
        bottle_ids = [b.id for b in payload.bottles]
        cell_ids = [c.id for c in payload.cells]
        if len(bottle_ids) != len(set(bottle_ids)):
            raise ServiceError("invalid", "瓶编号存在重复", 400)
        if len(cell_ids) != len(set(cell_ids)):
            raise ServiceError("invalid", "格编号存在重复", 400)
        if not (1 <= len(bottle_ids) <= 8):
            raise ServiceError("invalid", "每次求解至多 8 瓶", 400)
        if not (1 <= len(cell_ids) <= 10):
            raise ServiceError("invalid", "每次求解至多 10 格", 400)

        cell_set = set(cell_ids)
        # 托盘：格必须存在且不得跨托盘重复。
        seen_in_tray: set[str] = set()
        trays: list[list[str]] = []
        for idx, members in enumerate(payload.trays):
            tray_id = f"tray_{idx + 1}"
            if len(members) != len(set(members)):
                raise ServiceError("invalid", f"托盘 {tray_id} 内格重复", 400)
            for m in members:
                if m not in cell_set:
                    raise ServiceError("invalid", f"托盘 {tray_id} 引用了不存在的格 {m}", 400)
                if m in seen_in_tray:
                    raise ServiceError("invalid", f"格 {m} 同时属于多个托盘", 400)
                seen_in_tray.add(m)
            trays.append(members)

        if set(payload.initial_placement.keys()) != set(bottle_ids):
            raise ServiceError("invalid", "初始布局必须为每瓶指定格位", 400)
        unknown = set(payload.initial_placement.values()) - cell_set
        if unknown:
            raise ServiceError("invalid", f"初始布局引用不存在的格：{sorted(unknown)}", 400)

        # 未取消的待领单或尚未归还的领用瓶会阻止重建场景。
        kit.ensure_scenario_rebuildable(conn)

        database.reset_database()

        for b in payload.bottles:
            conn.execute("INSERT INTO bottles(id, category, volume) VALUES (?,?,?)", (b.id, b.category, b.volume))
        for c in payload.cells:
            conn.execute(
                "INSERT INTO cells(id, capacity, is_transit, closed) VALUES (?,?,?,0)",
                (c.id, c.capacity, 1 if c.is_transit else 0),
            )
        for idx, members in enumerate(trays):
            tray_id = f"tray_{idx + 1}"
            for m in members:
                conn.execute("INSERT INTO cell_trays(cell_id, tray_id) VALUES (?,?)", (m, tray_id))
        for a, b in payload.incompatible_pairs:
            x, y = normalize_pair(a, b)
            conn.execute(
                "INSERT OR IGNORE INTO incompatible_pairs(category_a, category_b) VALUES (?,?)", (x, y)
            )
        for bottle_id, cell_id in payload.initial_placement.items():
            conn.execute("INSERT INTO placements(bottle_id, cell_id) VALUES (?,?)", (bottle_id, cell_id))

        # 用同一套规则引擎校验初始布局。
        static = _load_static(conn)
        cats, vols, caps, closed, _ = _view_dicts(static)
        violations = check_layout(
            payload.initial_placement, cats, vols, caps, static["cell_tray"], static["incompat"], closed
        )
        if violations:
            raise ServiceError(
                "invalid", "初始布局不合法：" + "; ".join(v.detail for v in violations), 400
            )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('scenario_created_at', ?)", (_now(),)
        )
        scenario_id = new_id("scn")
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('scenario_id', ?)", (scenario_id,)
        )
        _log(conn, "scenario.setup", f"{scenario_id} {len(bottle_ids)} 瓶 / {len(cell_ids)} 格")
        return {"scenario_id": scenario_id, "bottles": len(bottle_ids),
                "cells": len(cell_ids), "trays": len(trays)}


# ---------------------------------------------------------------- 计划求解

def _build_solver_input(conn: sqlite3.Connection, goal: dict[str, str]) -> SolverInput:
    static = _load_static(conn)
    cats, vols, caps, closed, transit_cells = _view_dicts(static)
    current = {r["bottle_id"]: r["cell_id"] for r in conn.execute("SELECT bottle_id, cell_id FROM placements")}
    # 已领走瓶不可搬：其归还保留在求解中作为固定占位。
    fixed = state.out_bottle_cells(conn)
    return SolverInput.build(
        cats, vols, caps, static["cell_tray"], list(static["incompat"]),
        closed, transit_cells, current, goal, fixed_bottles=fixed,
    )


def create_plan(goal: dict[str, str], max_nodes: int = 300_000) -> dict:
    with database.transaction() as conn:
        _guard_no_open_exceptions(conn)
        if _open_transits(conn):
            raise ServiceError("conflict", "存在在途瓶，须先终结全部在途才能基于新目标求解")

        static = _load_static(conn)
        if not static["bottles"]:
            raise ServiceError("not_found", "尚未录入场景", 404)
        if set(goal.keys()) != set(static["bottles"].keys()):
            raise ServiceError("invalid", "目标布局必须为每瓶指定格位", 400)
        unknown = set(goal.values()) - set(static["cells"].keys())
        if unknown:
            raise ServiceError("invalid", f"目标布局引用不存在的格：{sorted(unknown)}", 400)

        # 全量目标仍收全量瓶号；借出瓶的目标须是其归还保留格。
        out_map = state.out_bottle_cells(conn)
        bad_out = {b: goal.get(b) for b, origin in out_map.items() if goal.get(b) != origin}
        if bad_out:
            detail = ", ".join(f"{b} 应为 {out_map[b]}（收到 {g}）" for b, g in sorted(bad_out.items()))
            raise ServiceError("invalid", f"借出瓶的目标格必须是其归还保留格：{detail}", 400)

        data = _build_solver_input(conn, goal)
        try:
            violations = validate_endpoints(data)
        except SolverError as exc:
            raise ServiceError("invalid", str(exc), 400) from exc
        if violations:
            raise ServiceError(
                "invalid", "目标布局不合法：" + "; ".join(v.detail for v in violations), 400
            )

        try:
            moves = solve(data, max_nodes=max_nodes)
        except NoSolutionError as exc:
            _log(conn, "plan.no_solution", str(exc))
            return {"kind": "no_solution", "message": str(exc), "steps": []}
        except SearchLimitExceeded as exc:
            raise ServiceError("conflict", str(exc), 503) from exc

        # 作废旧活动计划（此时不存在在途瓶）。
        conn.execute("UPDATE plans SET status='voided', reason='被新计划取代' WHERE status='active'")
        conn.execute(
            "UPDATE plan_steps SET status='void' WHERE plan_id IN "
            "(SELECT id FROM plans WHERE status='voided' AND reason='被新计划取代')"
        )

        plan_id = _new_id("plan")
        conn.execute(
            "INSERT INTO plans(id, status, reason, node_count, created_at) VALUES (?,?,?,?,?)",
            (plan_id, "active", "", len(moves), _now()),
        )
        for i, m in enumerate(moves, start=1):
            conn.execute(
                "INSERT INTO plan_steps(plan_id, step_no, bottle_id, from_cell, to_cell, status) "
                "VALUES (?,?,?,?,?,'pending')",
                (plan_id, i, m.bottle_id, m.from_cell, m.to_cell),
            )
        _log(conn, "plan.create", f"{plan_id} 共 {len(moves)} 步")
        return {"kind": "ok", "plan": _plan_dict(conn, plan_id)}


def _plan_dict(conn: sqlite3.Connection, plan_id: str) -> dict:
    plan = conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if plan is None:
        raise ServiceError("not_found", f"计划 {plan_id} 不存在", 404)
    steps = conn.execute(
        "SELECT * FROM plan_steps WHERE plan_id=? ORDER BY step_no", (plan_id,)
    ).fetchall()
    return {
        "id": plan["id"],
        "status": plan["status"],
        "reason": plan["reason"],
        "node_count": plan["node_count"],
        "steps": [
            {
                "step_no": s["step_no"],
                "bottle_id": s["bottle_id"],
                "from_cell": s["from_cell"],
                "to_cell": s["to_cell"],
                "status": s["status"],
                "transit_id": s["transit_id"],
            }
            for s in steps
        ],
    }


def get_plan(plan_id: str | None = None) -> dict:
    with database.transaction() as conn:
        if plan_id is None:
            row = conn.execute("SELECT id FROM plans WHERE status='active' ORDER BY created_at DESC LIMIT 1").fetchone()
            if row is None:
                raise ServiceError("not_found", "没有活动计划", 404)
            plan_id = row["id"]
        plan = _plan_dict(conn, plan_id)
        plan["revalidation"] = _revalidate(conn, plan_id)
        return plan


def _revalidate(conn: sqlite3.Connection, plan_id: str) -> dict:
    """领取前重核：检查待执行步骤的前置状态是否仍与现状一致。"""
    moving = {t["bottle_id"] for t in _open_transits(conn)}
    current = {r["bottle_id"]: r["cell_id"] for r in conn.execute("SELECT bottle_id, cell_id FROM placements")}
    for s in conn.execute(
        "SELECT * FROM plan_steps WHERE plan_id=? AND status='pending' ORDER BY step_no", (plan_id,)
    ):
        if s["bottle_id"] in moving:
            return {"stale": True, "step_no": s["step_no"], "reason": "该瓶已在途"}
        if current.get(s["bottle_id"]) != s["from_cell"]:
            return {
                "stale": True,
                "step_no": s["step_no"],
                "reason": f"瓶 {s['bottle_id']} 现位于 {current.get(s['bottle_id'])}，"
                          f"计划假设在 {s['from_cell']}",
            }
    return {"stale": False}


# ---------------------------------------------------------------- 领取/在途

def _active_plan(conn: sqlite3.Connection, plan_id: str | None) -> sqlite3.Row:
    if plan_id is None:
        row = conn.execute("SELECT * FROM plans WHERE status='active' ORDER BY created_at DESC LIMIT 1").fetchone()
    else:
        row = conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", "没有可用计划", 404)
    if row["status"] != "active":
        raise ServiceError("conflict", f"计划 {row['id']} 状态为 {row['status']}，不可领取")
    return row


def claim_next(plan_id: str | None = None) -> dict:
    with database.transaction() as conn:
        _guard_no_open_exceptions(conn)
        plan = _active_plan(conn, plan_id)
        step = conn.execute(
            "SELECT * FROM plan_steps WHERE plan_id=? AND status='pending' ORDER BY step_no LIMIT 1",
            (plan["id"],),
        ).fetchone()
        if step is None:
            raise ServiceError("conflict", "计划中没有待执行步骤")

        # 重核当前状态：瓶必须仍在来源格且不在途。
        moving = {t["bottle_id"] for t in _open_transits(conn)}
        current = conn.execute(
            "SELECT cell_id FROM placements WHERE bottle_id=?", (step["bottle_id"],)
        ).fetchone()
        if step["bottle_id"] in moving or current is None or current["cell_id"] != step["from_cell"]:
            _void_plan(conn, plan["id"], "领取前重核发现计划与实际布局不符，需按实际布局重新求解")
            database.commit_safepoint()
            raise ServiceError(
                "conflict",
                f"步骤 {step['step_no']} 前置状态已变化（瓶 {step['bottle_id']} 不在 {step['from_cell']}），"
                "原计划已作废，请重新求解",
            )

        # 已领走未归还的瓶不能作为可搬瓶；瓶归还后该步骤可继续领取（计划不作废）。
        out_map = state.out_bottle_cells(conn)
        if step["bottle_id"] in out_map:
            raise ServiceError(
                "conflict",
                f"瓶 {step['bottle_id']} 已被领用（归还保留格 {out_map[step['bottle_id']]}），"
                "归还前不能搬运；计划保持有效",
            )

        ok, reason = _check_placement(conn, step["bottle_id"], step["to_cell"])
        if not ok:
            _void_plan(conn, plan["id"], f"目的格 {step['to_cell']} 不再满足接收条件：{reason}")
            database.commit_safepoint()
            raise ServiceError("conflict", f"目的格保留失败：{reason}，原计划已作废，请重新求解")

        # 该瓶进入在途后不再可供领用：不得使未领用预订单无法兑现（计划不作废）。
        kit.ensure_all_pending_feasible(
            conn,
            unavailable_extra={step["bottle_id"]},
            context=f"瓶 {step['bottle_id']} 进入在途后可供领用的瓶不足",
        )

        static = _load_static(conn)
        tray = static["cell_tray"].get(step["to_cell"])
        transit_id = _new_id("tr")
        now = _now()
        conn.execute(
            "INSERT INTO transits(id, plan_id, step_id, bottle_id, from_cell, reserved_cell, "
            "reserved_tray, status, claimed_at, updated_at) VALUES (?,?,?,?,?,?,?, 'in_transit', ?, ?)",
            (transit_id, plan["id"], step["id"], step["bottle_id"], step["from_cell"],
             step["to_cell"], tray, now, now),
        )
        conn.execute(
            "UPDATE plan_steps SET status='claimed', transit_id=? WHERE id=?", (transit_id, step["id"])
        )
        # 盘点视角：来源格已落位瓶离开、目的格新增保留。
        bump_cells(conn, {step["from_cell"], step["to_cell"]})
        _log(conn, "transit.claim", f"{transit_id} 瓶 {step['bottle_id']} {step['from_cell']}->{step['to_cell']}")
        return _transit_dict(
            conn.execute("SELECT * FROM transits WHERE id=?", (transit_id,)).fetchone(), step["step_no"]
        )


def _void_plan(conn: sqlite3.Connection, plan_id: str, reason: str) -> None:
    conn.execute("UPDATE plans SET status='voided', reason=? WHERE id=?", (reason, plan_id))
    conn.execute("UPDATE plan_steps SET status='void' WHERE plan_id=? AND status='pending'", (plan_id,))


def _transit_dict(row: sqlite3.Row, step_no: int) -> dict:
    return {
        "id": row["id"],
        "plan_id": row["plan_id"],
        "step_no": step_no,
        "bottle_id": row["bottle_id"],
        "from_cell": row["from_cell"],
        "reserved_cell": row["reserved_cell"],
        "reserved_tray": row["reserved_tray"],
        "status": row["status"],
        "claimed_at": row["claimed_at"],
        "updated_at": row["updated_at"],
    }


def _get_open_transit(conn: sqlite3.Connection, transit_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM transits WHERE id=?", (transit_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", f"在途记录 {transit_id} 不存在", 404)
    if row["status"] not in OPEN_TRANSIT_STATUSES:
        raise ServiceError("conflict", f"在途记录 {transit_id} 已终结（{row['status']}）")
    return row


def _step_no_of(conn: sqlite3.Connection, transit: sqlite3.Row) -> int:
    return conn.execute("SELECT step_no FROM plan_steps WHERE id=?", (transit["step_id"],)).fetchone()["step_no"]


def _complete_plan_if_done(conn: sqlite3.Connection, plan_id: str) -> None:
    left = conn.execute(
        "SELECT COUNT(*) AS n FROM plan_steps WHERE plan_id=? AND status IN ('pending','claimed')",
        (plan_id,),
    ).fetchone()["n"]
    if left == 0:
        conn.execute("UPDATE plans SET status='completed' WHERE id=? AND status='active'", (plan_id,))


def _resolve_open_exception(conn: sqlite3.Connection, transit_id: str) -> None:
    conn.execute(
        "UPDATE exceptions SET status='resolved', resolved_at=? WHERE transit_id=? AND status='open'",
        (_now(), transit_id),
    )


# ---------------------------------------------------------------- 确认落位

def _confirm_locked(conn: sqlite3.Connection, transit: sqlite3.Row, dest: str) -> dict:
    """事务内确认落位（调用方已持有 transaction）。"""
    ok, reason = _check_placement(conn, transit["bottle_id"], dest, exclude_transit=transit["id"])
    if not ok:
        raise ServiceError(
            "conflict",
            f"目的格 {dest} 当前已不能安全接收该瓶：{reason}；在途保留维持，请改报安全格或退回",
        )
    conn.execute(
        "INSERT INTO placements(bottle_id, cell_id) VALUES (?,?) "
        "ON CONFLICT(bottle_id) DO UPDATE SET cell_id=excluded.cell_id",
        (transit["bottle_id"], dest),
    )
    conn.execute(
        "UPDATE transits SET status='confirmed', updated_at=? WHERE id=?", (_now(), transit["id"])
    )
    conn.execute("UPDATE plan_steps SET status='done' WHERE id=?", (transit["step_id"],))
    _resolve_open_exception(conn, transit["id"])
    _complete_plan_if_done(conn, transit["plan_id"])
    # 盘点视角：目的格落位、来源格保留消失。
    bump_cells(conn, {dest, transit["from_cell"], transit["reserved_cell"]})
    _log(conn, "transit.confirm", f"{transit['id']} 瓶 {transit['bottle_id']} 落位 {dest}")
    return _terminal_result(conn, transit)


def _guard_transit_not_exception(conn: sqlite3.Connection, transit: sqlite3.Row, action: str) -> None:
    if transit["status"] == "exception":
        raise ServiceError(
            "conflict",
            f"该瓶处于异常待处置状态，不能直接{action}；请用 report-position 报告合法实际位置，"
            "或用 exceptions/.../resolve 显式处置后才能继续",
        )


def confirm(transit_id: str) -> dict:
    with database.transaction() as conn:
        transit = _get_open_transit(conn, transit_id)
        _guard_transit_not_exception(conn, transit, "确认落位")
        return _confirm_locked(conn, transit, transit["reserved_cell"])


def _terminal_result(conn: sqlite3.Connection, transit: sqlite3.Row) -> dict:
    plan = conn.execute("SELECT * FROM plans WHERE id=?", (transit["plan_id"],)).fetchone()
    step = conn.execute("SELECT * FROM plan_steps WHERE id=?", (transit["step_id"],)).fetchone()
    return {
        "transit_id": transit["id"],
        "bottle_id": transit["bottle_id"],
        "cell_id": transit["reserved_cell"],
        "plan_id": transit["plan_id"],
        "plan_status": plan["status"],
        "step_status": step["status"],
    }


# ---------------------------------------------------------------- 退回来源

def return_transit(transit_id: str, note: str = "") -> dict:
    with database.transaction() as conn:
        transit = _get_open_transit(conn, transit_id)
        _guard_transit_not_exception(conn, transit, "退回来源")
        source = transit["from_cell"]
        ok, reason = _check_placement(conn, transit["bottle_id"], source, exclude_transit=transit_id)
        if not ok:
            raise ServiceError(
                "conflict",
                f"来源格 {source} 现在已不能接收该瓶：{reason}；瓶保持在途，请另选安全格（报告实际位置）",
            )
        #  placements 中该瓶仍记录来源格，无需改写；仅终结在途并把步骤退回待执行。
        conn.execute(
            "UPDATE transits SET status='returned', updated_at=? WHERE id=?", (_now(), transit_id)
        )
        conn.execute(
            "UPDATE plan_steps SET status='pending', transit_id=NULL WHERE id=?", (transit["step_id"],)
        )
        _resolve_open_exception(conn, transit_id)
        # 盘点视角：来源格重新落位、目的格保留撤销。
        bump_cells(conn, {source, transit["reserved_cell"]})
        _log(conn, "transit.return", f"{transit_id} 瓶 {transit['bottle_id']} 退回 {source} 备注={note!r}")
        return {
            "transit_id": transit_id,
            "bottle_id": transit["bottle_id"],
            "cell_id": source,
            "status": "returned",
            "step_no": _step_no_of(conn, transit),
        }


# ---------------------------------------------------------------- 报告实际位置

def report_actual_position(transit_id: str, actual_cell: str) -> dict:
    with database.transaction() as conn:
        transit = _get_open_transit(conn, transit_id)
        bottle_id = transit["bottle_id"]

        if actual_cell == transit["reserved_cell"]:
            # 与保留一致：按正常确认处理。
            result = _confirm_locked(conn, transit, transit["reserved_cell"])
            result["registration"] = "confirmed_at_reserved"
            return result

        ok, reason = _check_placement(conn, bottle_id, actual_cell, exclude_transit=transit_id)
        if not ok:
            # 拒绝登记正常落位，建立/保留异常，瓶保持异常待处置。
            exists = conn.execute(
                "SELECT id FROM exceptions WHERE transit_id=? AND status='open'", (transit_id,)
            ).fetchone()
            if exists is None:
                conn.execute(
                    "INSERT INTO exceptions(id, transit_id, bottle_id, reported_cell, reason, status, created_at) "
                    "VALUES (?,?,?,?,?, 'open', ?)",
                    (_new_id("ex"), transit_id, bottle_id, actual_cell, reason, _now()),
                )
            else:
                conn.execute(
                    "UPDATE exceptions SET reported_cell=?, reason=? WHERE id=?",
                    (actual_cell, reason, exists["id"]),
                )
            conn.execute("UPDATE transits SET status='exception', updated_at=? WHERE id=?", (_now(), transit_id))
            # 盘点视角：异常报位改写涉及实际报位格与原保留格。
            bump_cells(conn, {actual_cell, transit["reserved_cell"]})
            _log(conn, "transit.exception", f"{transit_id} 瓶 {bottle_id} 报位于 {actual_cell} 被拒：{reason}")
            # 先提交异常记录，再抛业务错误，避免回滚把异常一并撤销。
            database.commit_safepoint()
            raise ServiceError(
                "exception",
                f"实际位置 {actual_cell} 不符合隔离/容量规则（{reason}），已拒绝登记并保持异常待处置；"
                "不得通过修改计划伪造安全落位",
            )

        # 合法的非计划落位：如实登记，作废余下计划，要求按实际布局重新求解。
        conn.execute(
            "INSERT INTO placements(bottle_id, cell_id) VALUES (?,?) "
            "ON CONFLICT(bottle_id) DO UPDATE SET cell_id=excluded.cell_id",
            (bottle_id, actual_cell),
        )
        conn.execute("UPDATE transits SET status='confirmed', updated_at=? WHERE id=?", (_now(), transit_id))
        conn.execute("UPDATE plan_steps SET status='done' WHERE id=?", (transit["step_id"],))
        _resolve_open_exception(conn, transit_id)
        _void_plan(
            conn,
            transit["plan_id"],
            f"瓶 {bottle_id} 实际落位于 {actual_cell}（非计划保留格 {transit['reserved_cell']}），余计划作废",
        )
        # 盘点视角：实际格新增落位、保留格与来源格状态变化。
        bump_cells(conn, {actual_cell, transit["reserved_cell"], transit["from_cell"]})
        _log(conn, "transit.report_legal", f"{transit_id} 瓶 {bottle_id} 实际落位 {actual_cell}，计划作废")
        return {
            "transit_id": transit_id,
            "bottle_id": bottle_id,
            "cell_id": actual_cell,
            "plan_id": transit["plan_id"],
            "plan_status": "voided",
            "step_status": "done",
            "registration": "recorded_plan_voided_replan_required",
        }


# ---------------------------------------------------------------- 异常处置闭环

def resolve_exception(transit_id: str, safe_cell: str) -> dict:
    """处置开放异常：把瓶登记到一个当前确实合法的安全格并终结在途。

    与 report_actual_position 的区别在于语义：这是异常待处置状态下的显式
    处置动作，仍必须通过同一套隔离/容量检查，不能凭登记动作本身宣布安全。
    """
    with database.transaction() as conn:
        transit = _get_open_transit(conn, transit_id)
        open_exc = conn.execute(
            "SELECT * FROM exceptions WHERE transit_id=? AND status='open'", (transit_id,)
        ).fetchone()
        if open_exc is None:
            raise ServiceError("conflict", f"在途 {transit_id} 没有待处置的开放异常")

        bottle_id = transit["bottle_id"]
        ok, reason = _check_placement(conn, bottle_id, safe_cell, exclude_transit=transit_id)
        if not ok:
            raise ServiceError(
                "exception",
                f"处置失败：安全格 {safe_cell} 仍不满足规则（{reason}），异常保持开放",
            )
        conn.execute(
            "INSERT INTO placements(bottle_id, cell_id) VALUES (?,?) "
            "ON CONFLICT(bottle_id) DO UPDATE SET cell_id=excluded.cell_id",
            (bottle_id, safe_cell),
        )
        conn.execute(
            "UPDATE transits SET status='confirmed', updated_at=? WHERE id=?", (_now(), transit_id)
        )
        conn.execute("UPDATE plan_steps SET status='done' WHERE id=?", (transit["step_id"],))
        conn.execute(
            "UPDATE exceptions SET status='resolved', resolved_at=? WHERE id=?",
            (_now(), open_exc["id"]),
        )
        _void_plan(conn, transit["plan_id"], f"异常处置：瓶 {bottle_id} 登记于安全格 {safe_cell}，余计划作废")
        # 盘点视角：结清时先前涉及的格（报位格、来源格、保留格）都算变动。
        open_exc_cell = open_exc["reported_cell"]
        bump_cells(conn, {safe_cell, open_exc_cell, transit["reserved_cell"], transit["from_cell"]})
        _log(conn, "exception.resolve", f"{open_exc['id']} 瓶 {bottle_id} -> {safe_cell}")
        return {
            "exception_id": open_exc["id"],
            "transit_id": transit_id,
            "bottle_id": bottle_id,
            "cell_id": safe_cell,
            "status": "resolved",
            "plan_id": transit["plan_id"],
            "plan_status": "voided",
        }


# ---------------------------------------------------------------- 格参数变更
def patch_cell(cell_id: str, capacity: float | None, closed: bool | None) -> dict:
    with database.transaction() as conn:
        cell = conn.execute("SELECT * FROM cells WHERE id=?", (cell_id,)).fetchone()
        if cell is None:
            raise ServiceError("not_found", f"格 {cell_id} 不存在", 404)

        static = _load_static(conn)
        moving = {t["bottle_id"] for t in _open_transits(conn)}
        settled_rows = conn.execute("SELECT bottle_id, cell_id FROM placements").fetchall()
        out_map = state.out_bottle_cells(conn)

        settled_here = [r["bottle_id"] for r in settled_rows
                        if r["cell_id"] == cell_id and r["bottle_id"] not in moving
                        and r["bottle_id"] not in out_map]
        reserved_here = [t["bottle_id"] for t in _open_transits(conn) if t["reserved_cell"] == cell_id]
        # 已领走瓶的归还保留同样占用该格容量与隔离条件，直到原瓶实际归还。
        return_reserved_here = sorted(b for b, c in out_map.items() if c == cell_id)

        if closed is True and not cell["closed"]:
            if settled_here or reserved_here or return_reserved_here:
                raise ServiceError(
                    "conflict",
                    f"格 {cell_id} 仍有已落位瓶 {settled_here}、在途保留 {reserved_here} 或"
                    f"归还保留 {return_reserved_here}，封闭会使其变非法，已拒绝",
                )
            pending = conn.execute(
                "SELECT COUNT(*) AS n FROM plan_steps ps WHERE ps.to_cell=? AND ps.status IN ('pending','claimed')",
                (cell_id,),
            ).fetchone()["n"]
            if pending:
                raise ServiceError("conflict", f"格 {cell_id} 仍被未完成计划步骤引用，封闭已拒绝")

        new_capacity = cell["capacity"] if capacity is None else capacity
        if capacity is not None and capacity < cell["capacity"]:
            vols = {b: v for b, (_c, v) in static["bottles"].items()}
            need = (sum(vols[b] for b in settled_here) + sum(vols[b] for b in reserved_here)
                    + sum(vols[b] for b in return_reserved_here))
            if need > new_capacity + 1e-9:
                raise ServiceError(
                    "conflict",
                    f"调小后容量 {new_capacity:g} 小于已落位+在途保留+归还保留体积 {need:g}，会使现状非法，已拒绝",
                )

        if closed is not None:
            conn.execute("UPDATE cells SET closed=? WHERE id=?", (1 if closed else 0, cell_id))
        if capacity is not None:
            conn.execute("UPDATE cells SET capacity=? WHERE id=?", (new_capacity, cell_id))
        # 盘点视角：柜格参数变化，该格清单必须重数。
        bump_cells(conn, {cell_id})
        _log(conn, "cell.patch", f"{cell_id} capacity={new_capacity} closed={closed}")
        row = conn.execute("SELECT * FROM cells WHERE id=?", (cell_id,)).fetchone()
        return {"id": cell_id, "capacity": row["capacity"], "closed": bool(row["closed"])}


# ---------------------------------------------------------------- 查询

def get_layout() -> dict:
    with database.transaction() as conn:
        static = _load_static(conn)
        if not static["bottles"]:
            raise ServiceError("not_found", "尚未录入场景", 404)
        moving = {t["bottle_id"] for t in _open_transits(conn)}
        out_map = state.out_bottle_cells(conn)
        placements = conn.execute("SELECT * FROM placements").fetchall()
        open_transits = _open_transits(conn)

        cells_out = []
        for cid, row in static["cells"].items():
            settled_b = [r["bottle_id"] for r in placements
                         if r["cell_id"] == cid and r["bottle_id"] not in moving
                         and r["bottle_id"] not in out_map]
            reserved_b = [t["bottle_id"] for t in open_transits if t["reserved_cell"] == cid]
            return_reserved_b = [b for b, c in out_map.items() if c == cid]
            vols = {b: v for b, (_c, v) in static["bottles"].items()}
            cells_out.append({
                "id": cid,
                "capacity": row["capacity"],
                "is_transit": bool(row["is_transit"]),
                "closed": bool(row["closed"]),
                "tray_id": static["cell_tray"].get(cid),
                "settled_bottles": sorted(settled_b),
                "settled_volume": sum(vols[b] for b in settled_b),
                "reserved_bottles": sorted(reserved_b),
                "reserved_volume": sum(vols[b] for b in reserved_b),
                "return_reserved_bottles": sorted(return_reserved_b),
                "return_reserved_volume": sum(vols[b] for b in return_reserved_b),
            })

        active = conn.execute("SELECT id FROM plans WHERE status='active' ORDER BY created_at DESC LIMIT 1").fetchone()
        exc_n = conn.execute("SELECT COUNT(*) AS n FROM exceptions WHERE status='open'").fetchone()["n"]
        return {
            "bottles": [
                {"id": b, "category": c, "volume": v}
                for b, (c, v) in sorted(static["bottles"].items())
            ],
            "cells": cells_out,
            "incompatible_pairs": [list(p) for p in sorted(static["incompat"])],
            "active_plan_id": active["id"] if active else None,
            "open_exception_count": exc_n,
        }


def list_transits(open_only: bool) -> list[dict]:
    with database.transaction() as conn:
        if open_only:
            rows = conn.execute(
                f"SELECT * FROM transits WHERE status IN {OPEN_TRANSIT_STATUSES} ORDER BY claimed_at"
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM transits ORDER BY claimed_at").fetchall()
        return [_transit_dict(r, _step_no_of(conn, r)) for r in rows]


def list_exceptions(open_only: bool) -> list[dict]:
    with database.transaction() as conn:
        sql = "SELECT * FROM exceptions"
        if open_only:
            sql += " WHERE status='open'"
        sql += " ORDER BY created_at"
        return [dict(r) for r in conn.execute(sql).fetchall()]


def list_events(limit: int) -> list[dict]:
    with database.transaction() as conn:
        rows = conn.execute("SELECT ts, kind, detail FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
