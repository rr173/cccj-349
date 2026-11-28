"""SQLite 持久化层。

单进程内使用一个共享连接 + 一把可重入锁（``state_lock``）保证所有写操作
串行化；FastAPI 的同步端点运行在线程池中，因此不能依赖单线程假设。

重启后所有数据仍在同一个数据库文件中，在途（transit）记录不会因为超时
或进程重启被自动退回来源格——只有显式确认/退回/异常处置才改变状态。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

DEFAULT_DB_PATH = os.environ.get(
    "RELAB_DB_PATH", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "relab.db")
)

# 进程内全局锁：所有对共享状态的读改写事务都必须持有。
state_lock = threading.RLock()

_conn: sqlite3.Connection | None = None
_db_path: str = DEFAULT_DB_PATH


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- 场景元数据（当前系统只有一个活动场景；重建场景即整体重置）。
CREATE TABLE IF NOT EXISTS meta(
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 试剂瓶：固定体积、类别、唯一编号。
CREATE TABLE IF NOT EXISTS bottles(
    id       TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    volume   REAL NOT NULL CHECK(volume > 0)
);

-- 柜格：容量；closed=1 表示封闭，任何瓶不得进入（已在其中的瓶不受影响）。
-- is_transit=1 表示指定空闲中转格，目标布局中必须保持空置。
CREATE TABLE IF NOT EXISTS cells(
    id         TEXT PRIMARY KEY,
    capacity   REAL NOT NULL CHECK(capacity >= 0),
    is_transit INTEGER NOT NULL DEFAULT 0,
    closed     INTEGER NOT NULL DEFAULT 0
);

-- 防泄漏托盘：每个格至多属于一个托盘（tray_id 为 NULL 表示不属任何托盘）。
CREATE TABLE IF NOT EXISTS cell_trays(
    cell_id TEXT PRIMARY KEY REFERENCES cells(id) ON DELETE CASCADE,
    tray_id TEXT NOT NULL
);

-- 不相容类别对（无向；录入时规范化为字典序，只存一份）。
CREATE TABLE IF NOT EXISTS incompatible_pairs(
    category_a TEXT NOT NULL,
    category_b TEXT NOT NULL,
    PRIMARY KEY(category_a, category_b)
);

-- 当前已落位布局：一瓶一行。在途瓶的“当前位置”以 transits 表为准，
-- 确认落位时才写回/改写这里。
CREATE TABLE IF NOT EXISTS placements(
    bottle_id TEXT PRIMARY KEY REFERENCES bottles(id) ON DELETE CASCADE,
    cell_id   TEXT NOT NULL REFERENCES cells(id) ON DELETE RESTRICT
);

-- 迁位计划。
CREATE TABLE IF NOT EXISTS plans(
    id         TEXT PRIMARY KEY,
    status     TEXT NOT NULL CHECK(status IN ('active','completed','voided')),
    reason     TEXT NOT NULL DEFAULT '',
    node_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- 计划步骤：一次只搬一瓶。
CREATE TABLE IF NOT EXISTS plan_steps(
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id   TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    step_no   INTEGER NOT NULL,
    bottle_id TEXT NOT NULL REFERENCES bottles(id) ON DELETE CASCADE,
    from_cell TEXT NOT NULL,
    to_cell   TEXT NOT NULL,
    status    TEXT NOT NULL CHECK(status IN ('pending','claimed','done','void')),
    transit_id TEXT,
    UNIQUE(plan_id, step_no)
);

-- 在途记录：领取即产生，直到确认/退回/异常处置。
-- reserved_cell 为目的格保留容量与类别隔离；reserved_tray 为其所在托盘
-- （可能为 NULL），托盘级冲突同样被保留。
CREATE TABLE IF NOT EXISTS transits(
    id            TEXT PRIMARY KEY,
    plan_id       TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    step_id       INTEGER NOT NULL REFERENCES plan_steps(id) ON DELETE CASCADE,
    bottle_id     TEXT NOT NULL REFERENCES bottles(id) ON DELETE CASCADE,
    from_cell     TEXT NOT NULL,
    reserved_cell TEXT NOT NULL,
    reserved_tray TEXT,
    status        TEXT NOT NULL CHECK(status IN ('in_transit','confirmed','returned','exception')),
    claimed_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

-- 异常登记：报告实际位置但不符合隔离时，保持异常待处置。
CREATE TABLE IF NOT EXISTS exceptions(
    id           TEXT PRIMARY KEY,
    transit_id   TEXT NOT NULL REFERENCES transits(id) ON DELETE CASCADE,
    bottle_id    TEXT NOT NULL,
    reported_cell TEXT NOT NULL,
    reason       TEXT NOT NULL,
    status       TEXT NOT NULL CHECK(status IN ('open','resolved')),
    created_at   TEXT NOT NULL,
    resolved_at  TEXT
);

-- 审计事件流（便于重启后追溯与演示）。
CREATE TABLE IF NOT EXISTS events(
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    kind    TEXT NOT NULL,
    detail  TEXT NOT NULL
);

-- 盘点轮：一轮覆盖该场景的全部柜格。scenario_id 标识所属场景，
-- 重建场景会产生新的 scenario_id，旧轮/旧清单因此不能用于新场景，
-- 但旧报告仍可按 id 查阅（这些表不参与 reset_database 清空）。
CREATE TABLE IF NOT EXISTS stocktake_rounds(
    id          TEXT PRIMARY KEY,
    scenario_id TEXT NOT NULL,
    status      TEXT NOT NULL CHECK(status IN ('open','sealed','approved')),
    created_at  TEXT NOT NULL,
    sealed_at   TEXT,
    approved_at TEXT
);

-- 逐格清点会话：同格可重数，rowid 最大的一条为当前会话；旧会话被
-- superseded=1 标记后，其晚到的清单不能覆盖新会话的清单。
CREATE TABLE IF NOT EXISTS stocktake_sessions(
    id                 TEXT PRIMARY KEY,
    round_id           TEXT NOT NULL,
    cell_id            TEXT NOT NULL,
    baseline_version   INTEGER NOT NULL,
    submitted          INTEGER NOT NULL DEFAULT 0,
    scanned_bottles    TEXT NOT NULL DEFAULT '[]',
    superseded         INTEGER NOT NULL DEFAULT 0,
    opened_at          TEXT NOT NULL,
    submitted_at       TEXT,
    UNIQUE(round_id, cell_id, id)
);

-- 格变动序号：盘点开启后，该格的已落位瓶/目的保留/异常报位/格参数
-- 每次发生变化即 +1。瓶离开又回来会产生两次变动，版本同样前进，
-- 因此“回来”不会被误判为未变动。
CREATE TABLE IF NOT EXISTS stocktake_cell_changes(
    round_id    TEXT NOT NULL,
    cell_id     TEXT NOT NULL,
    version     INTEGER NOT NULL,
    PRIMARY KEY(round_id, cell_id)
);

-- 全局格状态版本：不随盘点轮封存而冻结，任何格状态变化都 +1。
-- 封存时快照、批准时对比，用于发现“封存到批准之间”守护格的变动。
CREATE TABLE IF NOT EXISTS cell_state_versions(
    cell_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 0
);

-- 封存/结案报告快照：封存时一次性固化账面、清单与差异结论，
-- 之后任何操作（含重启）都不改写；approval 字段记录批准结案结果。
CREATE TABLE IF NOT EXISTS stocktake_reports(
    id           TEXT PRIMARY KEY,
    round_id     TEXT NOT NULL,
    scenario_id  TEXT NOT NULL,
    sealed_at    TEXT NOT NULL,
    report_json  TEXT NOT NULL,
    approval_json TEXT
);

-- 成套预订单：一张单有一到多个需求项；预订成功即承诺“当前全部未领用单
-- 都能各自领齐”。具体瓶号在领用时才确定并写入 kit_issues。
CREATE TABLE IF NOT EXISTS kit_orders(
    id               TEXT PRIMARY KEY,
    status           TEXT NOT NULL CHECK(status IN ('pending','claimed','cancelled')),
    claim_request_no TEXT,
    created_at       TEXT NOT NULL,
    claimed_at       TEXT,
    cancelled_at     TEXT
);

-- 需求项：每项列出可接受类别（JSON 数组），需要一只瓶。
CREATE TABLE IF NOT EXISTS kit_order_items(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   TEXT NOT NULL REFERENCES kit_orders(id) ON DELETE CASCADE,
    item_no    INTEGER NOT NULL,
    categories TEXT NOT NULL,
    UNIQUE(order_id, item_no)
);

-- 发放记录：领用时确定瓶号与原格；status='out' 期间原格形成归还保留。
CREATE TABLE IF NOT EXISTS kit_issues(
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    TEXT NOT NULL REFERENCES kit_orders(id) ON DELETE CASCADE,
    item_id     INTEGER NOT NULL REFERENCES kit_order_items(id) ON DELETE CASCADE,
    bottle_id   TEXT NOT NULL REFERENCES bottles(id) ON DELETE CASCADE,
    origin_cell TEXT NOT NULL,
    status      TEXT NOT NULL CHECK(status IN ('out','returned')),
    issued_at   TEXT NOT NULL,
    returned_at TEXT,
    UNIQUE(order_id, item_id)
);

-- 同一只瓶同一时刻至多一条未归还发放（并发的兜底约束；正常流程由
-- 事务内匹配保证不会重复领出）。
CREATE UNIQUE INDEX IF NOT EXISTS idx_kit_issues_out
    ON kit_issues(bottle_id) WHERE status='out';

-- 归还批次：同一订单内 request_no 唯一，用于幂等重放；批次记录瓶号集合，
-- 同号不同集合即拒绝。
CREATE TABLE IF NOT EXISTS kit_return_batches(
    id         TEXT PRIMARY KEY,
    order_id   TEXT NOT NULL REFERENCES kit_orders(id) ON DELETE CASCADE,
    request_no TEXT NOT NULL,
    bottles    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(order_id, request_no)
);

CREATE INDEX IF NOT EXISTS idx_stocktake_sessions_round
    ON stocktake_sessions(round_id, cell_id, superseded);
CREATE INDEX IF NOT EXISTS idx_stocktake_reports_round ON stocktake_reports(round_id);
"""


def configure(db_path: str) -> None:
    """配置数据库文件路径（必须在首次 get_conn 之前调用，主要用于测试）。"""
    global _db_path, _conn
    with state_lock:
        if _conn is not None:
            _conn.close()
            _conn = None
        _db_path = db_path


def get_conn() -> sqlite3.Connection:
    """获取进程内共享连接（幂等）。"""
    global _conn
    with state_lock:
        if _conn is None:
            conn = sqlite3.connect(_db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript(SCHEMA)
            conn.commit()
            _conn = conn
        return _conn


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """在全局锁内开启一个立即事务（BEGIN IMMEDIATE）。"""
    conn = get_conn()
    with state_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def commit_safepoint() -> None:
    """提交当前事务并立即重开一个，使已写入记录在随后抛出业务错误时不被回滚。

    仅允许在 ``transaction()`` 内部调用。
    """
    conn = get_conn()
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")


def reset_database() -> None:
    """清空当前场景的全部业务表（仅用于重建场景/测试）。

    可在已持有的事务内调用：仅做 DELETE，不自行 BEGIN/COMMIT。

    盘点相关表（stocktake_*）刻意不清空：重建后旧封存报告仍可事后查阅，
    旧轮通过 scenario_id 与新场景隔离，业务层拒绝把旧清单/未批准报告
    用到新场景。
    """
    conn = get_conn()
    for table in (
        "events", "exceptions", "transits", "plan_steps", "plans",
        "kit_return_batches", "kit_issues", "kit_order_items", "kit_orders",
        "placements", "incompatible_pairs", "cell_trays", "cells", "bottles", "meta",
        "cell_state_versions",
    ):
        conn.execute(f"DELETE FROM {table}")
