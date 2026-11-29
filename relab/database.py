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

# 现场（主）数据库文件与连接。练习组使用各自独立的数据库文件，见
# ``using_conn`` 上下文；同一时刻进程内只有一个连接被业务层使用。
_base_conn: sqlite3.Connection | None = None


def _open(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def base_conn() -> sqlite3.Connection:
    """现场数据库连接（全局唯一，服务重启后从同一文件恢复）。"""
    global _base_conn
    with state_lock:
        if _base_conn is None:
            _base_conn = _open(_db_path)
        else:
            # 连接可能被测试/运维显式关闭；此时重新打开同一数据库文件。
            try:
                _base_conn.execute("SELECT 1")
            except sqlite3.ProgrammingError:
                _base_conn = _open(_db_path)
        return _base_conn


def open_db(db_path: str) -> sqlite3.Connection:
    """打开（必要时新建）一个完整结构的独立数据库（题目快照 / 练习组副本）。"""
    with state_lock:
        return _open(db_path)


@contextmanager
def using_conn(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """把当前连接临时切换为 `conn`（练习组库），退出后恢复原连接。

    业务层所有 ``get_conn()`` 调用因此作用在练习组自己的数据库文件上，
    不需要感知“现场 / 练习”的差异。
    """
    global _conn
    with state_lock:
        previous = _conn
        _conn = conn
        try:
            yield conn
        finally:
            _conn = previous


def database_path() -> str:
    """现场数据库文件路径。"""
    return _db_path


# 当前业务连接与现场数据库路径；``_conn`` 在 using_conn 期间指向练习库。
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

-- 同一只瓶同一时刻至多一条未归还发放（并发的兜底约束；正常流程由
-- 事务内匹配保证不会重复领出）。
CREATE UNIQUE INDEX IF NOT EXISTS idx_kit_issues_out
    ON kit_issues(bottle_id) WHERE status='out';

-- 题目（发卷）：目标布局 + 发卷时点的场景快照。
-- 只含当时当前场景的业务数据（不含现场审计流水与旧场景历史）。
CREATE TABLE IF NOT EXISTS exercises(
    id            TEXT PRIMARY KEY,
    scenario_id   TEXT NOT NULL,
    target_json   TEXT NOT NULL,
    snapshot_name TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- 练习组：每个（题目, 组号）一条。练习数据同样在独立 SQLite 文件中，
-- 开局为发卷快照的再复制；通过后 status='passed' 并保存交卷回执。
-- 这两张表不参与 reset_database，重建现场场景后题目/练习/回执仍可查。
CREATE TABLE IF NOT EXISTS practices(
    id                 TEXT PRIMARY KEY,
    exercise_id        TEXT NOT NULL REFERENCES exercises(id) ON DELETE RESTRICT,
    group_no           TEXT NOT NULL,
    status             TEXT NOT NULL CHECK(status IN ('active','passed')),
    db_name            TEXT NOT NULL,
    start_summary_json TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    passed_at          TEXT,
    pass_json          TEXT,
    UNIQUE(exercise_id, group_no)
);

CREATE INDEX IF NOT EXISTS idx_stocktake_sessions_round
    ON stocktake_sessions(round_id, cell_id, superseded);
CREATE INDEX IF NOT EXISTS idx_stocktake_reports_round ON stocktake_reports(round_id);
CREATE INDEX IF NOT EXISTS idx_practices_exercise ON practices(exercise_id);
"""


def configure(db_path: str) -> None:
    """配置数据库文件路径（必须在首次 get_conn 之前调用，主要用于测试）。"""
    global _db_path, _conn, _base_conn
    with state_lock:
        if _conn is not None:
            _conn.close()
            _conn = None
        if _base_conn is not None:
            _base_conn.close()
            _base_conn = None
        _db_path = db_path


def get_conn() -> sqlite3.Connection:
    """当前业务连接；未切换时即现场连接（幂等）。"""
    global _conn
    with state_lock:
        if _conn is None:
            _conn = base_conn()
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
    用到新场景。题目与练习登记表（exercises/practices）同理保留：
    发卷后即使现场场景被重建，已发题目与该题下的练习不受影响。
    返回被清空的数据表名列表（供快照只复制这些表）。
    """
    conn = get_conn()
    tables = (
        "events", "exceptions", "transits", "plan_steps", "plans",
        "kit_return_batches", "kit_issues", "kit_order_items", "kit_orders",
        "placements", "incompatible_pairs", "cell_trays", "cells", "bottles", "meta",
        "cell_state_versions",
    )
    for table in tables:
        conn.execute(f"DELETE FROM {table}")
    return list(tables)


# 发卷快照/练习开局需要携带的“当前场景”业务数据表。刻意不含现场审计
# 流水（events）与不属于当前场景的旧盘点轮/旧报告：题目只保留当时场景的
# 在办业务（未完成搬运与异常、已开或已封存的盘点、待领与未归还的单据）。
SNAPSHOT_TABLES = (
    "bottles", "cells", "cell_trays", "incompatible_pairs", "placements",
    "plans", "plan_steps", "transits", "exceptions",
    "kit_orders", "kit_order_items", "kit_issues", "kit_return_batches",
    "stocktake_rounds", "stocktake_reports", "cell_state_versions",
)

# 这些表按 scenario_id 过滤，只复制当前场景的行（旧场景历史不进入题目）。
_SCENARIO_SCOPED_TABLES = frozenset({"stocktake_rounds", "stocktake_reports"})

# 快照需要的列（排除 AUTOINCREMENT 的 rowid 列，保留逻辑主键与外键关系）。
_SNAPSHOT_COLUMNS = {
    "bottles": ("id", "category", "volume"),
    "cells": ("id", "capacity", "is_transit", "closed"),
    "cell_trays": ("cell_id", "tray_id"),
    "incompatible_pairs": ("category_a", "category_b"),
    "placements": ("bottle_id", "cell_id"),
    "plans": ("id", "status", "reason", "node_count", "created_at"),
    "plan_steps": ("id", "plan_id", "step_no", "bottle_id", "from_cell", "to_cell", "status", "transit_id"),
    "transits": ("id", "plan_id", "step_id", "bottle_id", "from_cell", "reserved_cell",
                 "reserved_tray", "status", "claimed_at", "updated_at"),
    "exceptions": ("id", "transit_id", "bottle_id", "reported_cell", "reason", "status",
                   "created_at", "resolved_at"),
    "kit_orders": ("id", "status", "claim_request_no", "created_at", "claimed_at", "cancelled_at"),
    "kit_order_items": ("id", "order_id", "item_no", "categories"),
    "kit_issues": ("id", "order_id", "item_id", "bottle_id", "origin_cell", "status",
                   "issued_at", "returned_at"),
    "kit_return_batches": ("id", "order_id", "request_no", "bottles", "created_at"),
    "stocktake_rounds": ("id", "scenario_id", "status", "created_at", "sealed_at", "approved_at"),
    "stocktake_sessions": ("id", "round_id", "cell_id", "baseline_version", "submitted",
                           "scanned_bottles", "superseded", "opened_at", "submitted_at"),
    "stocktake_cell_changes": ("round_id", "cell_id", "version"),
    "stocktake_reports": ("id", "round_id", "scenario_id", "sealed_at", "report_json", "approval_json"),
    "cell_state_versions": ("cell_id", "version"),
}


def export_scenario(dst: sqlite3.Connection) -> None:
    """把当前连接里的“当前场景”业务数据复制到 `dst` 快照库。

    只复制 SNAPSHOT_TABLES（不含现场审计流水、不含重建前旧场景的盘点历史），
    并显式写入 event_seq（复制时点的现场审计流水最大序号，作为该快照
    “现场流水起点”的边界，后续快照/练习的审计沿用同一单调序号空间）。
    调用方须在事务内使用。
    """
    src = get_conn()
    # 场景标识等元数据随快照带走，练习组里的盘点/格变动逻辑因此能识别场景。
    for key in ("scenario_id", "scenario_created_at"):
        row = src.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if row is not None:
            dst.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", (key, row["value"])
            )
    sid_row = src.execute("SELECT value FROM meta WHERE key='scenario_id'").fetchone()
    sid = sid_row["value"] if sid_row else ""
    for table in SNAPSHOT_TABLES:
        cols = _SNAPSHOT_COLUMNS[table]
        col_sql = ", ".join(cols)
        placeholders = ", ".join("?" for _ in cols)
        if table in _SCENARIO_SCOPED_TABLES:
            # 盘点轮/报告属于具体场景：只带当前场景的，旧场景历史不进入题目。
            rows = src.execute(f"SELECT {col_sql} FROM {table} WHERE scenario_id=?", (sid,)).fetchall()
        else:
            rows = src.execute(f"SELECT {col_sql} FROM {table}").fetchall()
        for row in rows:
            dst.execute(
                f"INSERT INTO {table}({col_sql}) VALUES ({placeholders})",
                tuple(row[c] for c in cols),
            )
    # 当前场景各盘点轮（含已封存）的逐格清单与变动序号：开局的盘点可直接续办。
    round_ids = [r["id"] for r in src.execute(
        "SELECT id FROM stocktake_rounds WHERE scenario_id=?", (sid,)
    ).fetchall()]
    if round_ids:
        marks = ",".join("?" for _ in round_ids)
        for table in ("stocktake_sessions", "stocktake_cell_changes"):
            cols = _SNAPSHOT_COLUMNS[table]
            col_sql = ", ".join(cols)
            placeholders = ", ".join("?" for _ in cols)
            for row in src.execute(
                f"SELECT {col_sql} FROM {table} WHERE round_id IN ({marks})", round_ids
            ).fetchall():
                dst.execute(
                    f"INSERT INTO {table}({col_sql}) VALUES ({placeholders})",
                    tuple(row[c] for c in cols),
                )
    # 审计序号边界：快照里的 events 从边界之后开始编号。
    boundary = src.execute("SELECT COALESCE(MAX(id), 0) AS n FROM events").fetchone()["n"]
    dst.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('event_seq', ?)", (str(boundary),)
    )
    dst.commit()
