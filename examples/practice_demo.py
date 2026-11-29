#!/usr/bin/env python3
"""发卷 / 分组练习 / 交卷 接口调用示例（仅用标准库）。

先在仓库根目录启动服务：
    RELAB_DB_PATH=./relab.db python3 -m uvicorn relab.main:app --port 8000
然后运行：
    python3 -I examples/practice_demo.py

演示重点（题目要求）：同一开局的两组学员，各自独立处理同一张开局时
未结的预订单，再按题目目标完成迁位并交卷；两组的记录、保留与回执互不
影响，现场业务完全不被改动。全程只使用虚构训练道具瓶号。
"""
import json
import os
import urllib.error
import urllib.request

BASE = os.environ.get("RELAB_BASE_URL", "http://127.0.0.1:8000")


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


# 0. 录入虚构训练场景：4 瓶 3 类、4 格、托盘只含 c1，A/B 不相容，c4 中转格。
scenario = {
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
show("0. 录入场景", *call("POST", "/scenario", scenario))

# 1. 现场先开一张待领预订单：这就是两组开局时共同面对的“未结单据”。
status, order = call("POST", "/kit-orders", {"items": [{"categories": ["A"]}]})
show("1. 现场开一张待领单（开局未结单据）", status, order)
assert status == 201, order
order_id = order["id"]

# 2. 培训师发卷：目标布局为 b1/b2 经 c4 周转的交换。
#    发卷只校验目标并留取开局，不改变现场任何业务状态。
target = {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}
status, exercise = call("POST", "/exercises", {"target": target})
show("2. 发卷（校验目标、生成题目编号、留取开局）", status, exercise)
assert status == 201, exercise
exercise_id = exercise["exercise_id"]

# 3. 两个学员组用同一题目开练。每组得到一份独立开局副本。
status, g1 = call("POST", f"/exercises/{exercise_id}/practices", {"group_no": "G1"})
show("3a. G1 开练", status, {"practice_id": g1.get("practice_id"),
                              "status": g1.get("status"), "created": g1.get("created")})
status, g2 = call("POST", f"/exercises/{exercise_id}/practices", {"group_no": "G2"})
show("3b. G2 开练", status, {"practice_id": g2.get("practice_id"),
                              "status": g2.get("status"), "created": g2.get("created")})
p1, p2 = g1["practice_id"], g2["practice_id"]

# 4. 两组在各自组内都能查到同一张开局单据的编号与状态。
show("4a. G1 组内查看开局单据", *call("GET", f"/practices/{p1}/kit-orders/{order_id}"))
show("4b. G2 组内查看同一张开局单据", *call("GET", f"/practices/{p2}/kit-orders/{order_id}"))

# 5. G1 领用该单：发齐 b1。G2 完全不受影响，仍看到它待领。
status, claim1 = call("POST", f"/practices/{p1}/kit-orders/{order_id}/claim",
                      {"request_no": "CLAIM-G1"})
show("5a. G1 领用未结单据", status, claim1)
g1_bottles = [i["bottle_id"] for i in claim1["issued"]]
show("5b. G2 组内该单仍待领", *call("GET", f"/practices/{p2}/kit-orders/{order_id}"))
status, claim2 = call("POST", f"/practices/{p2}/kit-orders/{order_id}/claim",
                      {"request_no": "CLAIM-G2"})
show("5c. G2 独立领用同一只瓶（同单号、同瓶号，回执各自独立）", status, claim2)
g2_bottles = [i["bottle_id"] for i in claim2["issued"]]

# 6. 现场单据仍是待领：练习不写回现场。
show("6. 现场该单仍为 pending（练习与现场隔离）",
     *call("GET", f"/kit-orders/{order_id}"))

# 7. 两组各自归还原格（本组归还保留只在本组生效）。
show("7a. G1 归还原格", *call(
    "POST", f"/practices/{p1}/kit-orders/{order_id}/returns",
    {"request_no": "RET-G1", "bottles": g1_bottles}))
show("7b. G2 归还原格", *call(
    "POST", f"/practices/{p2}/kit-orders/{order_id}/returns",
    {"request_no": "RET-G2", "bottles": g2_bottles}))

# 8. 未完成目标前交卷：返回未满足项，练习仍可继续。
status, early = call("POST", f"/practices/{p1}/submit")
show("8. G1 提前交卷：列出未满足项，仍可继续", status,
     {"passed": early["passed"], "unmet_items": early["unmet_items"]})

# 9. 两组分别在组内求解并执行目标迁位（b1/b2 交换，经 c4 周转）。
for label, pid in (("G1", p1), ("G2", p2)):
    status, plan = call("POST", f"/practices/{pid}/plans", {"goal": target})
    show(f"9{label}. {label} 组内求解目标", status,
         {"kind": plan.get("kind"), "steps": plan.get("plan", {}).get("steps")})
    while True:
        status, t = call("POST", f"/practices/{pid}/transits/claim-next")
        if status != 200:
            break
        call("POST", f"/practices/{pid}/transits/{t['id']}/confirm")

# 10. 两组交卷：以本组实际落位核对目标，达成即登记通过并锁定。
status, pass1 = call("POST", f"/practices/{p1}/submit")
show("10a. G1 交卷通过", status,
     {"status": pass1["status"], "passed": pass1["passed"],
      "pass_receipt": pass1["pass_receipt"]})
status, pass2 = call("POST", f"/practices/{p2}/submit")
show("10b. G2 交卷通过（独立回执）", status,
     {"status": pass2["status"], "passed": pass2["passed"],
      "pass_receipt": pass2["pass_receipt"]})
assert pass1["pass_receipt"]["practice_id"] != pass2["pass_receipt"]["practice_id"]

# 11. 锁定的组只能查询；重复交卷返回同一通过回执。
show("11a. G1 锁定后再求解被拒", *call(
    "POST", f"/practices/{p1}/plans", {"goal": target}))
status, replay = call("POST", f"/practices/{p1}/submit")
show("11b. G1 重复交卷返回同一回执", status,
     {"same_receipt": replay["pass_receipt"] == pass1["pass_receipt"]})
show("11c. G1 仍可查询布局", *call("GET", f"/practices/{p1}/layout"))

# 12. 现场布局自始至终未被练习题改动。
show("12. 现场布局（未被练习写回）", *call("GET", "/layout"))

print("\n发卷 / 分组练习 / 交卷 演示完成。")
