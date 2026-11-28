#!/usr/bin/env python3
"""接口调用示例（仅用标准库，可 `python3 -I examples/api_demo.py` 运行）。

前提：先在仓库根目录启动服务
    RELAB_DB_PATH=./relab.db python3 -m uvicorn relab.main:app --port 8000
"""
import json
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"


def call(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def show(title, status, payload):
    print(f"\n=== {title} -> HTTP {status} ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


# 1. 录入场景：3 瓶 4 格，c1/c2 同托盘，A/B 不相容，c4 为中转格。
scenario = {
    "bottles": [
        {"id": "b1", "category": "A", "volume": 2},
        {"id": "b2", "category": "B", "volume": 2},
        {"id": "b3", "category": "C", "volume": 3},
    ],
    "cells": [
        {"id": "c1", "capacity": 5},
        {"id": "c2", "capacity": 5},
        {"id": "c3", "capacity": 5},
        {"id": "c4", "capacity": 3, "is_transit": True},
    ],
    "trays": [["c1", "c2"]],
    "incompatible_pairs": [["A", "B"]],
    "initial_placement": {"b1": "c1", "b2": "c3", "b3": "c2"},
}
show("1. 录入场景", *call("POST", "/scenario", scenario))

# 2. 提交全部目标格位，求最少步数方案（b1/b2 交换，必须经 c4 中转）。
show("2. 求解计划", *call("POST", "/plans", {"goal": {"b1": "c3", "b2": "c1", "b3": "c2"}}))

# 3. 领取下一步 -> 在途，来源释放、目的保留。
status, claimed = call("POST", "/transits/claim-next")
show("3. 领取下一步", status, claimed)
tid = claimed["id"]

# 4. 领取期间查询布局：可见 reserved_bottles。
show("4. 查询布局（含保留）", *call("GET", "/layout"))

# 5. 报告一个不相容的错格 -> 拒绝登记并产生异常。
show("5. 错格报告（应被拒）", *call("POST", f"/transits/{tid}/report-position", {"actual_cell": "c3"}))
show("5b. 异常查询", *call("GET", "/exceptions"))

# 6. 显式处置：把瓶登记到经校验的安全格（保留格 c4），异常闭环。
show("6. 异常处置到安全格", *call("POST", f"/exceptions/{tid}/resolve", {"safe_cell": "c4"}))

# 7. 重新求解并完整执行剩余搬运。
status, plan = call("POST", "/plans", {"goal": {"b1": "c3", "b2": "c1", "b3": "c2"}})
show("7. 重新求解", status, {"kind": plan["kind"], "steps": plan["plan"]["steps"]})
while True:
    status, t = call("POST", "/transits/claim-next")
    if status != 200:
        break
    show("  领取", status, t)
    show("  确认", *call("POST", f"/transits/{t['id']}/confirm"))

# 8. 退回来源示例（新计划第一步领取后退回）。
status, plan = call("POST", "/plans", {"goal": {"b1": "c2", "b2": "c3", "b3": "c1"}})
if plan.get("kind") == "ok" and plan["plan"]["steps"]:
    status, t = call("POST", "/transits/claim-next")
    show("8. 领取后退回来源", *call("POST", f"/transits/{t['id']}/return", {"note": "实际未搬"}))

show("9. 最终布局", *call("GET", "/layout"))
print("\n演示完成。")
