"""发卷、分组练习与交卷。

建模要点
========
* **发卷（题目）**：培训师给出每只瓶最终应在的普通格。服务用与迁位计划
  完全相同的规则引擎与求解器校验该目标布局（容量、封闭、隔离、托盘、
  中转格空置），并要求对当前场景存在安全单瓶迁位序列；校验通过才生成
  题目编号。发卷不改变现场任何业务状态。
* **开局快照**：发卷时把现场“当前场景”的在办业务整体复制到独立 SQLite
  文件（``exercises.snapshot_name``）。快照包含当时未完成的搬运与异常、
  已开或已封存的盘点轮与清单、待领与未归还的成套单据、当前布局与格参数；
  刻意不含现场审计流水，也不含重建前旧场景的历史。之后现场无论结清业务、
  继续迁位还是重建场景，快照都不变。
* **分组练习**：用（题目编号, 组号）开练。每个练习组把开局快照再复制成
  自己的独立数据库（``practices.db_name``），业务层通过
  ``database.using_conn`` 临时切到该库，因此迁位、异常处置、盲盘、领还
  与查询完全复用现场接口的实现，天然按组隔离：不同组即使开局单据编号
  相同，办理后的记录、保留、盘点状态与回执也只在本组生效。
* **交卷**：以本组实际落位核对目标布局，并要求不存在未结的搬运/异常、
  待领预订单与未归还的瓶。未达成时列出未满足项，练习仍可继续；达成时
  登记通过并锁定该组（``status='passed'``），之后只读、不能再办理业务。
  重复交卷返回同一通过回执。锁定与交卷在同一写事务内完成，并发办理要么
  先完成并纳入判定，要么在练习已锁定后被拒绝。
* 题目快照与全部练习组均持久化在磁盘，服务重启后仍可查询与继续办理。
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3

from . import database, state
from .common import OPEN_TRANSIT_STATUSES, ServiceError, new_id, now_ts
from .rules import check_layout


# ---------------------------------------------------------------- 路径

def _blob_dir() -> str:
    """题目快照与练习组数据库目录（与现场数据库同目录，随其迁移/清理）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(database.database_path())), "relab_blobs")
    os.makedirs(path, exist_ok=True)
    return path


def _practice_path(db_name: str) -> str:
    return os.path.join(_blob_dir(), db_name)


def _new_db_name(prefix: str) -> str:
    return f"{prefix}_{new_id('db')[3:]}.sqlite3"


# ---------------------------------------------------------------- 练习库访问

def _load_practice_meta(conn: sqlite3.Connection, practice_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM practices WHERE id=?", (practice_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", f"练习 {practice_id} 不存在", 404)
    return row


def _load_exercise_meta(conn: sqlite3.Connection, exercise_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM exercises WHERE id=?", (exercise_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", f"题目 {exercise_id} 不存在", 404)
    return row


def _open_practice(row: sqlite3.Row) -> sqlite3.Connection:
    path = _practice_path(row["db_name"])
    if not os.path.exists(path):
        # 练习库文件缺失属于服务端数据问题；明确报错而不是静默重建，
        # 以免把学员已办理的记录当成“新开局”。
        raise ServiceError("not_found", f"练习 {row['id']} 的数据文件缺失", 404)
    return database.open_db(path)


def _require_active(meta_row: sqlite3.Row) -> None:
    if meta_row["status"] == "passed":
        raise ServiceError(
            "conflict",
            f"练习 {meta_row['id']} 已交卷通过并锁定，只能查询，不能再办理业务",
        )


# ---------------------------------------------------------------- 发卷

def _normalize_target(target: dict[str, str]) -> dict[str, str]:
    return {str(b): str(c) for b, c in target.items()}


def _validate_target(conn: sqlite3.Connection, target: dict[str, str]) -> None:
    """校验目标布局（复用规则引擎与求解器）。

    * 目标必须为当前场景每只瓶指定格位，且只能落在普通格；
    * 容量、封闭、同格/同托盘隔离都必须合法；
    * 若发卷时现场是“完全结清”的干净布局（无未结搬运/异常/借出瓶），
      额外证明存在安全的单瓶迁位序列；若开局本身带在办业务（在途、异常、
      未归还单据），目标的可达性取决于学员如何结清这些事项，此时只校验
      目标布局本身合法。
    """
    static = state.load_static(conn)
    if not static["bottles"]:
        raise ServiceError("not_found", "尚未录入场景", 404)
    if set(target.keys()) != set(static["bottles"].keys()):
        raise ServiceError("invalid", "目标布局必须为每瓶指定格位", 400)
    unknown = set(target.values()) - set(static["cells"].keys())
    if unknown:
        raise ServiceError("invalid", f"目标布局引用不存在的格：{sorted(unknown)}", 400)

    # 目标只允许落在普通格：中转格在目标布局中必须空置。
    transit = {cid for cid, row in static["cells"].items() if row["is_transit"]}
    occupied_transit = sorted(c for c in target.values() if c in transit)
    if occupied_transit:
        raise ServiceError(
            "invalid", f"目标布局中的中转格必须空置，被占用：{occupied_transit}", 400
        )

    cats, vols, caps, closed, _transit = state.view_dicts(static)
    goal = {b: target[b] for b in static["bottles"]}
    violations = check_layout(
        goal, cats, vols, caps, static["cell_tray"], static["incompat"], closed
    )
    if violations:
        raise ServiceError(
            "invalid", "目标布局不合法：" + "; ".join(v.detail for v in violations), 400
        )

    # 只有干净布局才做可达性证明；开局带在办业务时无法先行确定终点状态。
    moving = state.open_transits(conn)
    out_map = state.out_bottle_cells(conn)
    open_exc = conn.execute("SELECT COUNT(*) AS n FROM exceptions WHERE status='open'").fetchone()["n"]
    if moving or out_map or open_exc:
        return

    from .solver import (  # 局部导入避免循环依赖
        NoSolutionError, SearchLimitExceeded, SolverInput, solve,
    )

    current = {r["bottle_id"]: r["cell_id"] for r in conn.execute("SELECT bottle_id, cell_id FROM placements")}
    data = SolverInput.build(
        cats, vols, caps, static["cell_tray"], list(static["incompat"]),
        closed, transit, current, goal,
    )
    try:
        solve(data)
    except NoSolutionError as exc:
        raise ServiceError("invalid", f"目标合法但不可达：{exc}", 400) from exc
    except SearchLimitExceeded as exc:  # pragma: no cover - 规模上限内不应触发
        raise ServiceError("conflict", str(exc), 503) from exc


def publish_exercise(target: dict[str, str]) -> dict:
    """发卷：校验目标布局、生成题目编号、把当前场景留作该题开局。"""
    target = _normalize_target(target)
    with database.transaction() as conn:
        static = state.load_static(conn)
        if not static["bottles"]:
            raise ServiceError("not_found", "尚未录入场景", 404)
        _validate_target(conn, target)

        scenario_id = conn.execute("SELECT value FROM meta WHERE key='scenario_id'").fetchone()
        scenario_id = scenario_id["value"] if scenario_id else ""

        exercise_id = new_id("exr")
        db_name = _new_db_name("snap")
        snap_path = _practice_path(db_name)
        try:
            snap = database.open_db(snap_path)
            try:
                database.export_scenario(snap)
                # 关闭前把 WAL 归并进主文件，开局快照即为单个可复制的 SQLite 文件。
                snap.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                snap.close()

            conn.execute(
                "INSERT INTO exercises(id, scenario_id, target_json, snapshot_name, created_at) "
                "VALUES (?,?,?,?,?)",
                (exercise_id, scenario_id,
                 json.dumps(target, ensure_ascii=False, sort_keys=True),
                 db_name, now_ts()),
            )
        except Exception:
            # 发卷失败时清理半成品快照文件，避免留下无主 blob。
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(snap_path + suffix):
                    os.remove(snap_path + suffix)
            raise
        return _exercise_dict(conn, conn.execute("SELECT * FROM exercises WHERE id=?", (exercise_id,)).fetchone())


# ---------------------------------------------------------------- 题目查询

def _exercise_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    groups = [
        r["group_no"]
        for r in conn.execute(
            "SELECT group_no FROM practices WHERE exercise_id=? ORDER BY created_at, rowid",
            (row["id"],),
        ).fetchall()
    ]
    return {
        "exercise_id": row["id"],
        "scenario_id": row["scenario_id"],
        "created_at": row["created_at"],
        "target": json.loads(row["target_json"]),
        "groups": groups,
    }


def get_exercise(exercise_id: str) -> dict:
    with database.transaction() as conn:
        row = _load_exercise_meta(conn, exercise_id)
        return _exercise_dict(conn, row)


def list_exercises() -> list[dict]:
    with database.transaction() as conn:
        rows = conn.execute("SELECT * FROM exercises ORDER BY created_at, rowid").fetchall()
        return [_exercise_dict(conn, r) for r in rows]


# ---------------------------------------------------------------- 开练

def _practice_dict(conn: sqlite3.Connection, meta_row: sqlite3.Row) -> dict:
    exercise = conn.execute(
        "SELECT * FROM exercises WHERE id=?", (meta_row["exercise_id"],)
    ).fetchone()
    passed = meta_row["status"] == "passed" or bool(meta_row["pass_json"])
    out = {
        "practice_id": meta_row["id"],
        "exercise_id": meta_row["exercise_id"],
        "group_no": meta_row["group_no"],
        "status": meta_row["status"],
        "passed": passed,
        "created_at": meta_row["created_at"],
        "passed_at": meta_row["passed_at"],
        "pass_receipt": json.loads(meta_row["pass_json"]) if meta_row["pass_json"] else None,
        "start_summary": json.loads(meta_row["start_summary_json"]),
    }
    if exercise is not None:
        out["target"] = json.loads(exercise["target_json"])
    return out


def _start_summary(conn: sqlite3.Connection) -> dict:
    """开局摘要：给出学员办理各项在办业务所需的编号与记录（本组可见）。"""
    scenario_row = conn.execute("SELECT value FROM meta WHERE key='scenario_id'").fetchone()
    plans = [
        {
            "plan_id": r["id"],
            "status": r["status"],
            "reason": r["reason"],
            "steps": [
                {
                    "step_no": s["step_no"],
                    "bottle_id": s["bottle_id"],
                    "from_cell": s["from_cell"],
                    "to_cell": s["to_cell"],
                    "status": s["status"],
                    "transit_id": s["transit_id"],
                }
                for s in conn.execute(
                    "SELECT * FROM plan_steps WHERE plan_id=? ORDER BY step_no", (r["id"],)
                ).fetchall()
            ],
        }
        for r in conn.execute("SELECT * FROM plans ORDER BY created_at, rowid").fetchall()
    ]
    transits = [
        {
            "transit_id": r["id"],
            "bottle_id": r["bottle_id"],
            "from_cell": r["from_cell"],
            "reserved_cell": r["reserved_cell"],
            "status": r["status"],
        }
        for r in conn.execute(
            f"SELECT * FROM transits WHERE status IN {OPEN_TRANSIT_STATUSES} ORDER BY claimed_at"
        ).fetchall()
    ]
    exceptions = [
        {
            "exception_id": r["id"],
            "transit_id": r["transit_id"],
            "bottle_id": r["bottle_id"],
            "reported_cell": r["reported_cell"],
            "status": r["status"],
        }
        for r in conn.execute(
            "SELECT * FROM exceptions WHERE status='open' ORDER BY created_at"
        ).fetchall()
    ]
    rounds = [
        {
            "round_id": r["id"],
            "status": r["status"],
            "sealed_at": r["sealed_at"],
            "approved_at": r["approved_at"],
        }
        for r in conn.execute("SELECT * FROM stocktake_rounds ORDER BY created_at, rowid").fetchall()
    ]
    kit_orders = [
        {
            "order_id": r["id"],
            "status": r["status"],
            "items": [
                {"item_no": i["item_no"], "categories": json.loads(i["categories"])}
                for i in conn.execute(
                    "SELECT * FROM kit_order_items WHERE order_id=? ORDER BY item_no", (r["id"],)
                ).fetchall()
            ],
            "outstanding_bottles": sorted(
                x["bottle_id"]
                for x in conn.execute(
                    "SELECT bottle_id FROM kit_issues WHERE order_id=? AND status='out'", (r["id"],)
                ).fetchall()
            ),
        }
        for r in conn.execute("SELECT * FROM kit_orders ORDER BY created_at, rowid").fetchall()
    ]
    return {
        "scenario_id": scenario_row["value"] if scenario_row else "",
        "plans": plans,
        "open_transits": transits,
        "open_exceptions": exceptions,
        "stocktake_rounds": rounds,
        "kit_orders": kit_orders,
    }


def start_practice(exercise_id: str, group_no: str) -> tuple[dict, bool]:
    """开练：同组重复开练返回已有练习（created=False）。"""
    group_no = str(group_no)
    if not group_no.strip():
        raise ServiceError("invalid", "组号不能为空", 400)
    with database.transaction() as conn:
        exercise = _load_exercise_meta(conn, exercise_id)
        existing = conn.execute(
            "SELECT * FROM practices WHERE exercise_id=? AND group_no=?",
            (exercise_id, group_no),
        ).fetchone()
        if existing is not None:
            return _practice_dict(conn, existing), False

        practice_id = new_id("prc")
        db_name = _new_db_name("prc")
        dst_path = _practice_path(db_name)
        src_path = _practice_path(exercise["snapshot_name"])
        if not os.path.exists(src_path):
            raise ServiceError("not_found", f"题目 {exercise_id} 的开局快照缺失", 404)

        # 从开局快照再复制一份：即使现场后来结清业务或重建场景，本组仍从
        # 原开局开始；各组之间也互不影响。
        shutil.copyfile(src_path, dst_path)
        practice_conn = database.open_db(dst_path)
        try:
            with database.using_conn(practice_conn):
                summary = _start_summary(practice_conn)
            # 练习登记写在外层现场登记库（blob 副本没有 exercises 行，
            # 且登记本身必须与题目在同一持久库中）。
            conn.execute(
                "INSERT INTO practices(id, exercise_id, group_no, status, db_name, "
                "start_summary_json, created_at) VALUES (?,?,?, 'active', ?,?,?)",
                (practice_id, exercise_id, group_no, db_name,
                 json.dumps(summary, ensure_ascii=False), now_ts()),
            )
        except Exception:
            practice_conn.close()
            for suffix in ("", "-wal", "-shm"):
                if os.path.exists(dst_path + suffix):
                    os.remove(dst_path + suffix)
            raise
        practice_conn.close()

        meta = conn.execute("SELECT * FROM practices WHERE id=?", (practice_id,)).fetchone()
        out = _practice_dict(conn, meta)
        return out, True


def get_practice(practice_id: str) -> dict:
    with database.transaction() as conn:
        meta = _load_practice_meta(conn, practice_id)
        return _practice_dict(conn, meta)


def list_practices(exercise_id: str | None = None, group_no: str | None = None) -> list[dict]:
    with database.transaction() as conn:
        sql = "SELECT * FROM practices"
        clauses, params = [], []
        if exercise_id:
            clauses.append("exercise_id=?")
            params.append(exercise_id)
        if group_no:
            clauses.append("group_no=?")
            params.append(group_no)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at, rowid"
        return [_practice_dict(conn, r) for r in conn.execute(sql, params).fetchall()]


# ---------------------------------------------------------------- 按练习办理业务

def call_in_practice(practice_id: str, fn, *args, **kwargs):
    """在练习组自己的数据库上执行一个业务动作（复用现场实现）。

    * 先在外层（现场登记库）事务里解析练习并确认未锁定；
    * 再切到练习库执行动作——业务函数自己持有 ``database.transaction()``，
      因此动作与提交原子完成。交卷在同一把进程锁内检查锁定，故与交卷
      并发的办理要么先完成并被纳入判定，要么看到已锁定而被拒。
    """
    with database.transaction() as conn:
        meta = _load_practice_meta(conn, practice_id)
        _require_active(meta)
        practice_conn = _open_practice(meta)
        try:
            with database.using_conn(practice_conn):
                return fn(*args, **kwargs)
        finally:
            practice_conn.close()


def read_in_practice(practice_id: str, fn, *args, **kwargs):
    with database.transaction() as conn:
        meta = _load_practice_meta(conn, practice_id)
        practice_conn = _open_practice(meta)
        try:
            with database.using_conn(practice_conn):
                return fn(*args, **kwargs)
        finally:
            practice_conn.close()


def practice_layout(practice_id: str) -> dict:
    from . import service
    return read_in_practice(practice_id, service.get_layout)


def practice_events(practice_id: str, limit: int) -> list[dict]:
    from . import service
    return read_in_practice(practice_id, service.list_events, limit)


# ---------------------------------------------------------------- 交卷

def _unmet_items(conn: sqlite3.Connection, target: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    static = state.load_static(conn)
    bottle_ids = set(static["bottles"].keys())
    moving = {t["bottle_id"]: t for t in state.open_transits(conn)}
    out_map = state.out_bottle_cells(conn)
    actual = {
        r["bottle_id"]: r["cell_id"]
        for r in conn.execute("SELECT bottle_id, cell_id FROM placements")
        if r["bottle_id"] in bottle_ids
    }

    unmet: list[str] = []

    # 1) 未结搬运与异常。
    for b, t in sorted(moving.items()):
        unmet.append(
            f"存在未结搬运：瓶 {b} 在途（目的保留 {t['reserved_cell']}，状态 {t['status']}）"
        )
    for r in conn.execute(
        "SELECT bottle_id FROM exceptions WHERE status='open' ORDER BY created_at"
    ).fetchall():
        unmet.append(f"存在未处置开放异常：瓶 {r['bottle_id']}")

    # 2) 待领预订单与未归还的瓶。
    for r in conn.execute(
        "SELECT id FROM kit_orders WHERE status='pending' ORDER BY created_at, rowid"
    ).fetchall():
        unmet.append(f"存在待领预订单：{r['id']}")
    for r in conn.execute(
        "SELECT bottle_id, order_id, origin_cell FROM kit_issues WHERE status='out' ORDER BY id"
    ).fetchall():
        unmet.append(
            f"存在未归还的领用瓶：{r['bottle_id']}（单 {r['order_id']}，原格 {r['origin_cell']}）"
        )

    # 3) 实际落位与目标布局逐瓶核对（在途/未归还瓶没有实际落位，已在上面
    #    单列为未结事项，此处不重复计为错位）。
    for b in sorted(bottle_ids):
        if b in moving or b in out_map:
            continue
        want, got = target.get(b), actual.get(b)
        if got != want:
            unmet.append(f"瓶 {b} 实际位于 {got}，目标应为 {want}")
    return unmet, actual


def _submit(practice_id: str) -> tuple[dict, bool]:
    """交卷主体：调用方须已切换（或在现场登记库）并持有写事务。

    这里刻意在**现场登记库**上完成锁定判断与锁定写入，练习库只做只读核对：
    在 SQLite 中 ``BEGIN IMMEDIATE`` 取得写锁后，同一时刻只有一个连接能进入
    本函数，所以并发办理要么在本函数之前完成并被纳入判定，要么在本函数
    提交锁定之后看到 ``status='passed'`` 而被拒。
    """
    conn = database.get_conn()
    meta = _load_practice_meta(conn, practice_id)
    if meta["status"] == "passed":
        return _practice_dict(conn, meta), False
    exercise = conn.execute("SELECT * FROM exercises WHERE id=?", (meta["exercise_id"],)).fetchone()
    target = json.loads(exercise["target_json"]) if exercise else {}

    practice_conn = _open_practice(meta)
    try:
        with database.using_conn(practice_conn):
            unmet, actual = _unmet_items(practice_conn, target)
        if unmet:
            return {
                "practice_id": practice_id,
                "exercise_id": meta["exercise_id"],
                "group_no": meta["group_no"],
                "status": "active",
                "passed": False,
                "unmet_items": unmet,
            }, False

        now = now_ts()
        receipt = {
            "practice_id": practice_id,
            "exercise_id": meta["exercise_id"],
            "group_no": meta["group_no"],
            "status": "passed",
            "passed": True,
            "passed_at": now,
            "target": target,
            "actual": {b: c for b, c in sorted(actual.items())},
        }
        conn.execute(
            "UPDATE practices SET status='passed', passed_at=?, pass_json=? WHERE id=?",
            (now, json.dumps(receipt, ensure_ascii=False), practice_id),
        )
        conn.commit()
        practice_conn.execute(
            "INSERT INTO events(ts, kind, detail) VALUES (?,?,?)",
            (now, "practice.pass", f"{practice_id} 组 {meta['group_no']} 交卷通过"),
        )
        practice_conn.commit()
        stored = conn.execute("SELECT * FROM practices WHERE id=?", (practice_id,)).fetchone()
        return _practice_dict(conn, stored), True
    finally:
        practice_conn.close()


def submit_practice(practice_id: str) -> tuple[dict, bool]:
    """交卷：核对目标与在办事项。未达成返回未满足项；达成登记通过并锁定。

    返回 (结果, 是否本次新通过)。重复交卷返回同一通过回执。
    """
    with database.transaction() as conn:
        return _submit(practice_id)
