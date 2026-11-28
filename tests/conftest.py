"""pytest 公共夹具：每个测试使用独立临时数据库与 TestClient。"""
import os
import tempfile

import pytest
from fastapi.testclient import TestClient

from relab import database
from relab.main import app


@pytest.fixture()
def client():
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    database.configure(tmp.name)
    # 触发建表。
    database.get_conn()
    with TestClient(app) as c:
        yield c
    database.get_conn().close()
    # 重置全局连接，避免下一个测试复用已关闭句柄。
    database._conn = None  # noqa: SLF001
    for suffix in ("", "-wal", "-shm"):
        path = tmp.name + suffix
        if os.path.exists(path):
            os.remove(path)


def scenario_payload(**overrides):
    """默认场景：4 瓶 3 类、4 格、托盘只含 c1，A/B 类不相容。"""
    payload = {
        "bottles": [
            {"id": "b1", "category": "A", "volume": 2},
            {"id": "b2", "category": "B", "volume": 2},
            {"id": "b3", "category": "C", "volume": 3},
            {"id": "b4", "category": "C", "volume": 1},
        ],
        "cells": [
            {"id": "c1", "capacity": 5},
            {"id": "c2", "capacity": 5},
            {"id": "c3", "capacity": 5},
            {"id": "c4", "capacity": 3, "is_transit": True},
        ],
        "trays": [["c1"]],
        "incompatible_pairs": [["A", "B"]],
        "initial_placement": {"b1": "c1", "b2": "c3", "b3": "c2", "b4": "c1"},
    }
    payload.update(overrides)
    return payload


def setup(client, **overrides):
    r = client.post("/scenario", json=scenario_payload(**overrides))
    assert r.status_code == 201, r.text
    return r.json()
