"""跨模块共享的基础件：业务错误类型、时间/id 生成、审计日志、格变动版本。"""
from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timezone


class ServiceError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def now_ts() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def log_event(conn: sqlite3.Connection, kind: str, detail: str) -> None:
    """写一条审计事件。

    现场库使用普通的自增 id；题目快照/练习组沿用发卷时接续的 event_seq
    起点，使各组的审计 id 与现场、彼此之间都不重叠，逐组独立可追溯。
    """
    bound = conn.execute("SELECT value FROM meta WHERE key='event_seq'").fetchone()
    if bound is None:
        conn.execute(
            "INSERT INTO events(ts, kind, detail) VALUES (?,?,?)",
            (now_ts(), kind, detail),
        )
        return
    seq = int(bound["value"]) + 1
    conn.execute("UPDATE meta SET value=? WHERE key='event_seq'", (str(seq),))
    conn.execute(
        "INSERT INTO events(id, ts, kind, detail) VALUES (?,?,?,?)",
        (seq, now_ts(), kind, detail),
    )


# 未终结的在途状态：在途瓶不占已落位账面，目的格形成保留。
OPEN_TRANSIT_STATUSES = ("in_transit", "exception")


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
