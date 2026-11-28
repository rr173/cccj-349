"""逐格盲盘与盘点结案服务。

设计要点
========
* 一轮盘点（``stocktake_rounds``）覆盖当前场景的全部柜格；重建场景产生新的
  ``scenario_id``，旧轮的清单与未批准报告不能用于新场景，但旧封存报告仍可
  按 id 查阅（stocktake_* 表不参与场景重置清空）。
* 操作员对某格先“开启清点”（session），再提交实际扫到的训练道具瓶号集合；
  清点接口只回显已提交的清单，绝不返回应有瓶号（盲盘）。
* 同格可重数：每次开启生成新 session 并把旧 session 标记 superseded；
  只有当前 session 接受清单提交，晚到的旧清单直接被拒，不能覆盖新清单。
* 格变动序号（``stocktake_cell_changes``）：开启后该格的已落位瓶、目的保留、
  异常报位或格参数每次变化都 +1；session 记录开启时的基线版本，封存时
  基线落后即判“需重数”。瓶离开又回来产生两次 +1，不会被当成未变动。
* 封存时固化同一时点的账面与全部清单，差异分类一次性写入报告快照，
  后续操作和重启都不改写当时结论。
* 批准只允许“已落位瓶唯一可确认的错格”这一类差异，且封存时无开放搬运
  异常；批准前复核封存到批准之间相关格（含同托盘格）未再变动，并用当前
  容量、封闭、隔离、在途保留规则整体核验更正后的账面。
"""
from __future__ import annotations

import json
import sqlite3

from . import database
from .common import OPEN_TRANSIT_STATUSES, ServiceError, log_event, new_id, now_ts
from .rules import check_layout


# ---------------------------------------------------------------- 基础查询

def _scenario_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key='scenario_id'").fetchone()
    if row is None:
        raise ServiceError("not_found", "尚未录入场景", 404)
    return row["value"]


def _active_round(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """当前场景仍处于 open 的盘点轮（同一场景至多一个；sealed 轮等待结案，
    不阻塞开启新一轮）。"""
    sid = _scenario_id(conn)
    return conn.execute(
        "SELECT * FROM stocktake_rounds WHERE scenario_id=? AND status='open' "
        "ORDER BY rowid DESC LIMIT 1",
        (sid,),
    ).fetchone()


def bump_cells(conn: sqlite3.Connection, cell_ids) -> None:
    """推进这些格的变动版本。

    * 全局版本 ``cell_state_versions`` 无条件 +1：不随盘点轮封存冻结，
      供批准时对比“封存到批准之间”守护格是否变动；
    * 对 open 盘点轮再维护轮内序号：封存时用它判断哪些清单须重数。
      sealed/approved 轮不再累积轮内序号。

    仅在已持有写事务时调用。
    """
    cells = {c for c in cell_ids if c}
    if not cells:
        return
    for cid in cells:
        conn.execute(
            "INSERT INTO cell_state_versions(cell_id, version) VALUES (?,1) "
            "ON CONFLICT(cell_id) DO UPDATE SET version=version+1",
            (cid,),
        )
    # 轮内序号只推进“当前场景”的 open 轮；重建前的旧轮不再累积。
    sid_row = conn.execute("SELECT value FROM meta WHERE key='scenario_id'").fetchone()
    if sid_row is None:
        return
    open_rounds = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM stocktake_rounds WHERE status='open' AND scenario_id=?",
            (sid_row["value"],),
        ).fetchall()
    ]
    for rid in open_rounds:
        for cid in cells:
            conn.execute(
                "INSERT INTO stocktake_cell_changes(round_id, cell_id, version) VALUES (?,?,1) "
                "ON CONFLICT(round_id, cell_id) DO UPDATE SET version=version+1",
                (rid, cid),
            )


def _global_versions(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        r["cell_id"]: r["version"]
        for r in conn.execute("SELECT cell_id, version FROM cell_state_versions")
    }


def _cell_versions(conn: sqlite3.Connection, round_id: str) -> dict[str, int]:
    return {
        r["cell_id"]: r["version"]
        for r in conn.execute(
            "SELECT cell_id, version FROM stocktake_cell_changes WHERE round_id=?", (round_id,)
        )
    }


def _current_sessions(conn: sqlite3.Connection, round_id: str) -> dict[str, sqlite3.Row]:
    """每格当前（最新、未作废）的清点会话。"""
    rows = conn.execute(
        "SELECT * FROM stocktake_sessions WHERE round_id=? AND superseded=0", (round_id,)
    ).fetchall()
    return {r["cell_id"]: r for r in rows}


def _session_dict(row: sqlite3.Row, stale: bool) -> dict:
    return {
        "session_id": row["id"],
        "cell_id": row["cell_id"],
        "baseline_version": row["baseline_version"],
        "submitted": bool(row["submitted"]),
        "scanned_bottles": json.loads(row["scanned_bottles"]),
        "needs_recount": stale,
        "opened_at": row["opened_at"],
        "submitted_at": row["submitted_at"],
    }


def _round_outline(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    cell_ids = [r["id"] for r in conn.execute("SELECT id FROM cells ORDER BY id")]
    sessions = _current_sessions(conn, row["id"])
    versions = _cell_versions(conn, row["id"])
    cells = []
    for cid in cell_ids:
        s = sessions.get(cid)
        if s is None:
            cells.append({"cell_id": cid, "state": "not_started", "scanned_bottles": [],
                          "needs_recount": False})
        else:
            stale = versions.get(cid, 0) > s["baseline_version"]
            d = _session_dict(s, stale)
            d["state"] = "stale" if stale else ("submitted" if s["submitted"] else "open")
            cells.append(d)
    return {
        "round_id": row["id"],
        "scenario_id": row["scenario_id"],
        "status": row["status"],
        "created_at": row["created_at"],
        "sealed_at": row["sealed_at"],
        "approved_at": row["approved_at"],
        "cells": cells,
    }


# ---------------------------------------------------------------- 开启盘点轮

def open_round() -> dict:
    with database.transaction() as conn:
        sid = _scenario_id(conn)
        existing = _active_round(conn)
        if existing is not None:
            raise ServiceError(
                "conflict",
                f"盘点轮 {existing['id']} 仍在进行中：须先封存该轮（或重数至全部有效）后才能开启新一轮",
            )
        round_id = new_id("stk")
        now = now_ts()
        conn.execute(
            "INSERT INTO stocktake_rounds(id, scenario_id, status, created_at) VALUES (?,?, 'open', ?)",
            (round_id, sid, now),
        )
        # 每个柜格的变动序号从 0 开始（无记录即视为 0）。
        log_event(conn, "stocktake.round_open", f"{round_id} 场景 {sid}")
        row = conn.execute("SELECT * FROM stocktake_rounds WHERE id=?", (round_id,)).fetchone()
        return _round_outline(conn, row)


# ---------------------------------------------------------------- 开启/重数某格

def open_count(round_id: str, cell_id: str) -> dict:
    with database.transaction() as conn:
        round_row = _load_round_in_current_scenario(conn, round_id)
        if round_row["status"] != "open":
            raise ServiceError("conflict", f"盘点轮 {round_id} 已{round_row['status']}，不能再开启清点")
        if conn.execute("SELECT 1 FROM cells WHERE id=?", (cell_id,)).fetchone() is None:
            raise ServiceError("not_found", f"格 {cell_id} 不存在", 404)

        # 作废旧会话（无论是否已提交）。
        conn.execute(
            "UPDATE stocktake_sessions SET superseded=1 WHERE round_id=? AND cell_id=? AND superseded=0",
            (round_id, cell_id),
        )
        version = _cell_versions(conn, round_id).get(cell_id, 0)
        session_id = new_id("ses")
        now = now_ts()
        conn.execute(
            "INSERT INTO stocktake_sessions(id, round_id, cell_id, baseline_version, opened_at) "
            "VALUES (?,?,?,?,?)",
            (session_id, round_id, cell_id, version, now),
        )
        log_event(conn, "stocktake.count_open", f"{round_id} 格 {cell_id} 基线版本 {version}")
        return {
            "round_id": round_id,
            "session_id": session_id,
            "cell_id": cell_id,
            "baseline_version": version,
            "submitted": False,
            "scanned_bottles": [],
            "needs_recount": False,
        }


def submit_count(round_id: str, session_id: str, scanned_bottles: list[str]) -> dict:
    with database.transaction() as conn:
        round_row = _load_round_in_current_scenario(conn, round_id)
        if round_row["status"] != "open":
            raise ServiceError("conflict", f"盘点轮 {round_id} 已{round_row['status']}，不能再提交清单")
        session = conn.execute(
            "SELECT * FROM stocktake_sessions WHERE id=? AND round_id=?", (session_id, round_id)
        ).fetchone()
        if session is None:
            raise ServiceError("not_found", f"清点会话 {session_id} 不属于盘点轮 {round_id}", 404)
        if session["superseded"]:
            raise ServiceError(
                "conflict",
                f"格 {session['cell_id']} 已开启更新的清点，旧会话 {session_id} 的清单拒绝覆盖新清单",
            )

        bottles = list(scanned_bottles)
        if len(bottles) != len(set(bottles)):
            raise ServiceError("invalid", "同一清单内瓶号不得重复（一瓶在一格只能扫到一次）", 400)
        # 盲盘允许扫到未登记瓶号：不在此拒绝，封存时归入 unregistered_bottle 差异。

        now = now_ts()
        conn.execute(
            "UPDATE stocktake_sessions SET submitted=1, scanned_bottles=?, submitted_at=? WHERE id=?",
            (json.dumps(bottles), now, session_id),
        )
        versions = _cell_versions(conn, round_id)
        stale = versions.get(session["cell_id"], 0) > session["baseline_version"]
        log_event(conn, "stocktake.count_submit",
                  f"{round_id} 格 {session['cell_id']} {len(bottles)} 瓶 stale={int(stale)}")
        return _session_dict(
            conn.execute("SELECT * FROM stocktake_sessions WHERE id=?", (session_id,)).fetchone(),
            stale,
        )


# ---------------------------------------------------------------- 查询

def _load_round_in_current_scenario(conn: sqlite3.Connection, round_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM stocktake_rounds WHERE id=?", (round_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", f"盘点轮 {round_id} 不存在", 404)
    sid = _scenario_id(conn)
    if row["scenario_id"] != sid:
        raise ServiceError(
            "conflict",
            f"盘点轮 {round_id} 属于已重建的旧场景，旧清单不能用于当前场景",
        )
    return row


def get_round(round_id: str) -> dict:
    with database.transaction() as conn:
        row = _load_round_in_current_scenario(conn, round_id)
        return _round_outline(conn, row)


def list_rounds() -> list[dict]:
    with database.transaction() as conn:
        sid = _scenario_id(conn)
        rows = conn.execute(
            "SELECT * FROM stocktake_rounds ORDER BY rowid DESC"
        ).fetchall()
        out = []
        for r in rows:
            item = {
                "round_id": r["id"],
                "scenario_id": r["scenario_id"],
                "current_scenario": r["scenario_id"] == sid,
                "status": r["status"],
                "created_at": r["created_at"],
                "sealed_at": r["sealed_at"],
                "approved_at": r["approved_at"],
            }
            if r["scenario_id"] == sid:
                item["cells"] = _round_outline(conn, r)["cells"]
            out.append(item)
        return out


# ---------------------------------------------------------------- 封存

def seal_round(round_id: str) -> dict:
    with database.transaction() as conn:
        round_row = _load_round_in_current_scenario(conn, round_id)
        if round_row["status"] == "sealed":
            # 重复封存：直接返回已固化的报告。
            return _load_report_response(conn, round_id)
        if round_row["status"] != "open":
            raise ServiceError("conflict", f"盘点轮 {round_id} 已结案，不能再封存")

        cell_ids = [r["id"] for r in conn.execute("SELECT id FROM cells ORDER BY id")]
        sessions = _current_sessions(conn, round_id)
        versions = _cell_versions(conn, round_id)

        missing_cells: list[str] = []
        recount_cells: list[str] = []
        for cid in cell_ids:
            s = sessions.get(cid)
            if s is None or not s["submitted"]:
                missing_cells.append(cid)
            elif versions.get(cid, 0) > s["baseline_version"]:
                recount_cells.append(cid)

        if missing_cells or recount_cells:
            raise ServiceError(
                "conflict",
                "封存失败："
                + (f"未交清单格 {missing_cells}；" if missing_cells else "")
                + (f"开启后发生变动须重数格 {recount_cells}" if recount_cells else ""),
            )

        report = _build_report(conn, round_row, sessions, versions, cell_ids)
        report_id = new_id("rpt")
        now = now_ts()
        conn.execute(
            "INSERT INTO stocktake_reports(id, round_id, scenario_id, sealed_at, report_json) "
            "VALUES (?,?,?,?,?)",
            (report_id, round_id, round_row["scenario_id"], now, json.dumps(report, ensure_ascii=False)),
        )
        conn.execute(
            "UPDATE stocktake_rounds SET status='sealed', sealed_at=? WHERE id=?", (now, round_id)
        )
        log_event(
            conn, "stocktake.seal",
            f"{round_id} 报告 {report_id} 差异 "
            f"{sum(len(report['discrepancies'][k]) for k in report['discrepancies'])} 条 "
            f"开放异常 {len(report['open_exceptions'])} 条",
        )
        return _load_report_response(conn, round_id)


def _book_view(conn: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str], set[str]]:
    """封存时点账面：已落位瓶 -> 格；在途保留（虚拟落位）瓶 -> 保留格；在途瓶集合。"""
    moving_rows = conn.execute(
        f"SELECT bottle_id, reserved_cell FROM transits WHERE status IN {OPEN_TRANSIT_STATUSES}"
    ).fetchall()
    moving = {r["bottle_id"] for r in moving_rows}
    settled_book: dict[str, str] = {}
    for r in conn.execute("SELECT bottle_id, cell_id FROM placements"):
        if r["bottle_id"] not in moving:
            settled_book[r["bottle_id"]] = r["cell_id"]
    reserved_book = {r["bottle_id"]: r["reserved_cell"] for r in moving_rows}
    return settled_book, reserved_book, moving


def _build_report(
    conn: sqlite3.Connection,
    round_row: sqlite3.Row,
    sessions: dict[str, sqlite3.Row],
    versions: dict[str, int],
    cell_ids: list[str],
) -> dict:
    static = {
        "bottles": {r["id"]: (r["category"], r["volume"]) for r in conn.execute("SELECT * FROM bottles")},
        "cells": {r["id"]: dict(r) for r in conn.execute("SELECT * FROM cells")},
        "cell_tray": {r["cell_id"]: r["tray_id"] for r in conn.execute("SELECT * FROM cell_trays")},
    }
    settled_book, reserved_book, moving = _book_view(conn)

    # 清单视图：瓶 -> 扫到的格们；格 -> 瓶号清单。
    scanned_at: dict[str, list[str]] = {}
    cell_lists: dict[str, list[str]] = {}
    for cid in cell_ids:
        lst = json.loads(sessions[cid]["scanned_bottles"])
        cell_lists[cid] = lst
        for b in lst:
            scanned_at.setdefault(b, []).append(cid)

    discrepancies = {
        # 登记在格却未扫到（在途瓶未扫到不算缺失，故只看已落位账面）。
        "registered_not_scanned": [],
        # 已落位瓶扫到另一个格（唯一可批准更正的错格）。
        "settled_wrong_cell": [],
        # 在多格扫到。
        "scanned_in_multiple_cells": [],
        # 未登记瓶号。
        "unregistered_bottle": [],
        # 在途瓶被扫到（目的保留不当实物，单独成类）。
        "in_transit_scanned": [],
    }

    all_registered = set(static["bottles"].keys())
    for b in sorted(all_registered):
        cells_scanned = sorted(scanned_at.get(b, []))
        if b in moving:
            if cells_scanned:
                discrepancies["in_transit_scanned"].append({
                    "bottle_id": b,
                    "reserved_cell": reserved_book[b],
                    "scanned_cells": cells_scanned,
                })
            # 在途瓶未扫到：不算缺失，也不在任何分类中出现。
            continue
        book_cell = settled_book.get(b)
        if not cells_scanned:
            if book_cell is not None:
                discrepancies["registered_not_scanned"].append({
                    "bottle_id": b,
                    "book_cell": book_cell,
                })
            continue
        if len(cells_scanned) > 1:
            discrepancies["scanned_in_multiple_cells"].append({
                "bottle_id": b,
                "book_cell": book_cell,
                "scanned_cells": cells_scanned,
            })
            continue
        scanned_cell = cells_scanned[0]
        if book_cell is not None and scanned_cell != book_cell:
            discrepancies["settled_wrong_cell"].append({
                "bottle_id": b,
                "book_cell": book_cell,
                "scanned_cell": scanned_cell,
            })

    for b in sorted(scanned_at):
        if b not in all_registered:
            discrepancies["unregistered_bottle"].append({
                "bottle_id": b,
                "scanned_cells": sorted(scanned_at[b]),
            })

    open_exceptions = [
        {
            "exception_id": r["id"],
            "transit_id": r["transit_id"],
            "bottle_id": r["bottle_id"],
            "reported_cell": r["reported_cell"],
            "reason": r["reason"],
            "created_at": r["created_at"],
        }
        for r in conn.execute(
            "SELECT * FROM exceptions WHERE status='open' ORDER BY created_at"
        ).fetchall()
    ]

    # 可批准条件预判：差异全是错格、每个实扫格只被一个错格瓶指向、无开放异常。
    wrong = discrepancies["settled_wrong_cell"]
    target_cells = [w["scanned_cell"] for w in wrong]
    only_wrong_cell = all(len(v) == 0 for k, v in discrepancies.items() if k != "settled_wrong_cell")
    approvable_now = (
        only_wrong_cell
        and len(target_cells) == len(set(target_cells))
        and not open_exceptions
    )
    if not approvable_now:
        reasons = []
        if open_exceptions:
            reasons.append("封存时存在开放搬运异常")
        non_wrong = [k for k, v in discrepancies.items()
                     if k != "settled_wrong_cell" and v]
        if non_wrong:
            reasons.append(f"存在不可整组更正的差异类型：{non_wrong}")
        if len(target_cells) != len(set(target_cells)):
            reasons.append("同一实扫格被多个错格瓶指向，无法唯一确认更正")
    else:
        reasons = []

    global_versions = _global_versions(conn)
    return {
        "round_id": round_row["id"],
        "scenario_id": round_row["scenario_id"],
        "sealed_at": now_ts(),
        "book_snapshot": {
            "settled_placements": [
                {"bottle_id": b, "cell_id": c} for b, c in sorted(settled_book.items())
            ],
            "transit_reservations": [
                {"bottle_id": b, "cell_id": c} for b, c in sorted(reserved_book.items())
            ],
        },
        "submitted_lists": [
            {"cell_id": cid, "scanned_bottles": cell_lists[cid]} for cid in cell_ids
        ],
        "cell_versions_at_seal": {cid: versions.get(cid, 0) for cid in cell_ids},
        "global_versions_at_seal": {cid: global_versions.get(cid, 0) for cid in cell_ids},
        "discrepancies": discrepancies,
        "open_exceptions": open_exceptions,
        "approvable": approvable_now,
        "not_approvable_reasons": reasons,
    }


# ---------------------------------------------------------------- 报告查阅

def _load_report_row(conn: sqlite3.Connection, round_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM stocktake_reports WHERE round_id=? ORDER BY rowid DESC LIMIT 1", (round_id,)
    ).fetchone()
    if row is None:
        raise ServiceError("not_found", f"盘点轮 {round_id} 尚无封存报告", 404)
    return row


def _load_report_response(conn: sqlite3.Connection, round_id: str) -> dict:
    row = _load_report_row(conn, round_id)
    report = json.loads(row["report_json"])
    report["report_id"] = row["id"]
    report["approval"] = json.loads(row["approval_json"]) if row["approval_json"] else None
    return report


def get_report(round_id: str) -> dict:
    """查阅封存报告。重建场景后旧报告仍可查：不校验 scenario_id。"""
    with database.transaction() as conn:
        return _load_report_response(conn, round_id)


# ---------------------------------------------------------------- 批准结案

def approve_report(round_id: str) -> dict:
    with database.transaction() as conn:
        round_row = conn.execute(
            "SELECT * FROM stocktake_rounds WHERE id=?", (round_id,)
        ).fetchone()
        if round_row is None:
            raise ServiceError("not_found", f"盘点轮 {round_id} 不存在", 404)
        report_row = _load_report_row(conn, round_id)

        # 重复批准：原样返回既有结案结果，不产生任何新写入。
        if report_row["approval_json"]:
            return _load_report_response(conn, round_id)
        if round_row["status"] != "sealed":
            raise ServiceError("conflict", f"盘点轮 {round_id} 状态为 {round_row['status']}，无可批准报告")
        if round_row["scenario_id"] != _scenario_id(conn):
            raise ServiceError(
                "conflict", "该报告属于已重建的旧场景，未批准报告不能用于新场景"
            )

        report = json.loads(report_row["report_json"])

        # 1. 封存时结论层面的可批准性（快照中已预判，再核对当前开放异常）。
        blockers: list[str] = []
        if not report["approvable"]:
            blockers.extend(report["not_approvable_reasons"] or ["报告差异不满足整组更正条件"])
        open_exc = conn.execute(
            "SELECT COUNT(*) AS n FROM exceptions WHERE status='open'"
        ).fetchone()["n"]
        if open_exc:
            blockers.append(f"当前存在 {open_exc} 条开放搬运异常")
        if blockers:
            log_event(conn, "stocktake.approve_rejected", f"{round_id}：{'；'.join(blockers)}")
            raise ServiceError("conflict", "整组账面更正未获批准：" + "；".join(blockers))

        # 2. 封存到批准之间，错格瓶的账面格、实扫格及这些格所属托盘内的格
        #    均未发生变动（用封存时固化的版本快照对比当前版本）。变动须重盘，
        #    单独拦截，与“更正后账面非法”区分开。
        guard_cells: set[str] = set()
        for w in report["discrepancies"]["settled_wrong_cell"]:
            guard_cells.add(w["book_cell"])
            guard_cells.add(w["scanned_cell"])
        cell_tray = {r["cell_id"]: r["tray_id"] for r in conn.execute("SELECT * FROM cell_trays")}
        guard_trays = {cell_tray[c] for c in guard_cells if c in cell_tray}
        for cid, tray in cell_tray.items():
            if tray in guard_trays:
                guard_cells.add(cid)
        current_global = _global_versions(conn)
        sealed_global = report["global_versions_at_seal"]
        changed = sorted(
            c for c in guard_cells
            if current_global.get(c, 0) != sealed_global.get(c, 0)
        )
        missing_guard = sorted(c for c in guard_cells
                               if conn.execute("SELECT 1 FROM cells WHERE id=?", (c,)).fetchone() is None)
        if changed or missing_guard:
            msg = []
            if changed:
                msg.append(f"封存后以下相关格发生变动，须重新盘点：{changed}")
            if missing_guard:
                msg.append(f"相关格已不存在：{missing_guard}")
            log_event(conn, "stocktake.approve_rejected", f"{round_id}：{'；'.join(msg)}")
            raise ServiceError("conflict", "整组账面更正未获批准：" + "；".join(msg))

        # 3. 用当前容量、封闭、隔离与在途保留规则核验更正后的整体账面。
        corrections = [
            (w["bottle_id"], w["book_cell"], w["scanned_cell"])
            for w in report["discrepancies"]["settled_wrong_cell"]
        ]
        static = {
            "bottles": {r["id"]: (r["category"], r["volume"])
                        for r in conn.execute("SELECT * FROM bottles")},
            "cells": {r["id"]: r for r in conn.execute("SELECT * FROM cells")},
        }
        cats = {b: c for b, (c, _v) in static["bottles"].items()}
        vols = {b: v for b, (_c, v) in static["bottles"].items()}
        caps = {cid: row["capacity"] for cid, row in static["cells"].items()}
        closed = frozenset(cid for cid, row in static["cells"].items() if row["closed"])
        incompat = frozenset(
            (r["category_a"], r["category_b"]) for r in conn.execute("SELECT * FROM incompatible_pairs")
        )

        settled_book, reserved_book, moving = _book_view(conn)
        # 错格瓶必须当前仍是已落位瓶：若它在封存后进入在途，其账面格/实扫格
        # 必然已发生变动，正常应由第 2 步版本守护拦截；这里再做显式防御。
        correction_bottles = {b for b, _book, _scanned in corrections}
        drifted = sorted(correction_bottles & moving)
        if drifted:
            raise ServiceError(
                "conflict",
                f"整组账面更正未获批准：错格瓶 {drifted} 已处于在途，账面前提变化，须重新盘点",
            )
        corrected = dict(settled_book)
        for bottle_id, _book_cell, scanned_cell in corrections:
            corrected[bottle_id] = scanned_cell
        # 在途目的保留作为虚拟落位一并纳入整体核验。
        effective_view = dict(corrected)
        for b, c in reserved_book.items():
            effective_view.setdefault(b, c)

        violations = check_layout(
            effective_view, cats, vols, caps, cell_tray, incompat, closed
        )
        if violations:
            detail = "; ".join(v.detail for v in violations)
            log_event(conn, "stocktake.approve_rejected", f"{round_id}：更正后账面非法：{detail}")
            raise ServiceError(
                "conflict", f"更正后的整体账面不满足当前规则，账面与计划保持原样：{detail}"
            )

        # 4. 条件全部满足：实落位补记、余下计划作废、结案结果同时生效。
        active_plan_ids = [
            r["id"] for r in conn.execute("SELECT id FROM plans WHERE status='active'").fetchall()
        ]
        for bottle_id, _book_cell, scanned_cell in corrections:
            conn.execute(
                "INSERT INTO placements(bottle_id, cell_id) VALUES (?,?) "
                "ON CONFLICT(bottle_id) DO UPDATE SET cell_id=excluded.cell_id",
                (bottle_id, scanned_cell),
            )
        void_reason = f"盘点轮 {round_id} 整组更正结案，余计划作废"
        if active_plan_ids:
            conn.execute(
                f"UPDATE plans SET status='voided', reason=? WHERE id IN "
                f"({','.join('?' for _ in active_plan_ids)})",
                (void_reason, *active_plan_ids),
            )
            conn.execute(
                f"UPDATE plan_steps SET status='void' WHERE plan_id IN "
                f"({','.join('?' for _ in active_plan_ids)}) AND status='pending'",
                (*active_plan_ids,),
            )

        now = now_ts()
        approval = {
            "approved_at": now,
            "corrections": [
                {"bottle_id": b, "from_cell": book, "to_cell": scanned}
                for b, book, scanned in corrections
            ],
            "plans_voided": True,
            "note": "仅补记已摆放结果，不生成搬运步骤；已领取的在途搬运仍可继续确认",
        }
        conn.execute(
            "UPDATE stocktake_reports SET approval_json=? WHERE id=?",
            (json.dumps(approval, ensure_ascii=False), report_row["id"]),
        )
        conn.execute(
            "UPDATE stocktake_rounds SET status='approved', approved_at=? WHERE id=?", (now, round_id)
        )
        log_event(
            conn, "stocktake.approve",
            f"{round_id} 整组更正 {len(corrections)} 瓶："
            + ", ".join(f"{b}:{book}->{scanned}" for b, book, scanned in corrections),
        )
        return _load_report_response(conn, round_id)
