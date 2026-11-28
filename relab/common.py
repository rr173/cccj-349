"""跨模块共享的基础件：业务错误类型、时间/id 生成、审计日志。"""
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
    conn.execute(
        "INSERT INTO events(ts, kind, detail) VALUES (?,?,?)",
        (now_ts(), kind, detail),
    )


# 未终结的在途状态：在途瓶不占已落位账面，目的格形成保留。
OPEN_TRANSIT_STATUSES = ("in_transit", "exception")
