#!/usr/bin/env python3
"""成套预订 / 领用 / 原格归还 接口调用示例。

仅用标准库，先在仓库根目录启动服务：
    RELAB_DB_PATH=./relab.db python3 -m uvicorn relab.main:app --port 8000
然后运行：
    python3 -I examples/kit_demo.py

演示主流程（题目要求）：先预订“可用多种类别”的一单，再预订“只接受其中
一种”的一单，并按预订顺序把两单都领齐；随后演示归还保留、分批归还与
幂等重放。全程只使用训练道具瓶号，不涉及真试剂。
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


# 0. 录入场景（现有场景里的虚构训练数据）：4 瓶 3 类、4 格、托盘只含 c1，
#    A/B 类不相容，c4 为指定中转格。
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

# 1. 第一张预订单：两个需求项，每项都可接受多种类别（A或C / B或C）。
status, o1 = call("POST", "/kit-orders", {
    "items": [{"categories": ["A", "C"]}, {"categories": ["B", "C"]}],
})
show("1. 预订一：两项分别可接受 [A,C] / [B,C]", status, o1)
assert status == 201

# 2. 第二张预订单：只接受其中一种类别（C）。
#    预订成功即承诺：当前全部未领用单都能各自领齐（b1/b2 留给第一单，
#    b3/b4 中的 C 留给第二单）。
status, o2 = call("POST", "/kit-orders", {"items": [{"categories": ["C"]}]})
show("2. 预订二：只接受 [C]（联合可兑现才受理）", status, o2)
assert status == 201

# 2b. 反例：再订一张“两项都只要 A”的单会被拒——b1 是唯一的 A 类瓶，
#     联合全部未领用单无法各自领齐时不予受理。
show("2b. 超供给预订被拒（两项都要唯一的 A）",
     *call("POST", "/kit-orders",
           {"items": [{"categories": ["A"]}, {"categories": ["A"]}]}))

# 3. 按预订顺序领用：服务一次发齐，具体瓶号此时才确定。
status, c1 = call("POST", f"/kit-orders/{o1['id']}/claim", {"request_no": "CLAIM-001"})
show("3. 领用第一单（一次发齐两只）", status, c1)
assert status == 200

status, c2 = call("POST", f"/kit-orders/{o2['id']}/claim", {"request_no": "CLAIM-002"})
show("4. 领用第二单（发齐一只 C）", status, c2)
assert status == 200

# 4b. 重复领用（同一请求号）返回同一次发放结果。
status, replay = call("POST", f"/kit-orders/{o1['id']}/claim", {"request_no": "CLAIM-001"})
show("4b. 重复领用返回同一次发放结果", status,
     {"same_as_first": replay == c1})

# 5. 查询单据：状态、实际发出的瓶号及其原格。
show("5. 查询第一单（状态/发出瓶号/原格）", *call("GET", f"/kit-orders/{o1['id']}"))

# 6. 布局：领走瓶不再计入柜内实物，但原格保留其容量与类别隔离条件。
status, layout = call("GET", "/layout")
show("6. 布局中的归还保留（return_reserved_*）", status, [
    {"id": c["id"],
     "settled_bottles": c["settled_bottles"],
     "return_reserved_bottles": c["return_reserved_bottles"],
     "return_reserved_volume": c["return_reserved_volume"]}
    for c in layout["cells"]
])

# 6b. 归还保留的约束：b1 的原格 c1 在归还前不可封闭。
show("6b. 封闭有归还保留的格被拒", *call("PATCH", "/cells/c1", {"closed": True}))

# 6c. 未归还的瓶在外面时，不能重建场景。
show("6c. 有瓶未归还时重建场景被拒", *call("POST", "/scenario", scenario))

# 7. 分批归还：第一单先还 b1（每瓶恢复到自己的原格）。
status, rt1 = call("POST", f"/kit-orders/{o1['id']}/returns",
                   {"request_no": "RET-001", "bottles": ["b1"]})
show("7. 第一批归还 b1（回到原格 c1）", status, rt1)
assert status == 200

# 7b. 幂等：同请求号同集合重放返回原结果；同号不同集合拒绝。
status, rt1_replay = call("POST", f"/kit-orders/{o1['id']}/returns",
                          {"request_no": "RET-001", "bottles": ["b1"]})
show("7b. 同号同集合重放返回原结果", status,
     {"same_batch": rt1_replay["batch_id"] == rt1["batch_id"]})
show("7c. 同号不同集合被拒", *call(
    "POST", f"/kit-orders/{o1['id']}/returns",
    {"request_no": "RET-001", "bottles": ["b1", "b2"]}))

# 7d. 整批校验：混入不属于本单的瓶，整批拒绝（b2 仍在外）。
show("7d. 混入他单瓶号整批拒绝", *call(
    "POST", f"/kit-orders/{o1['id']}/returns",
    {"request_no": "RET-002", "bottles": ["b2", "b3"]}))

# 8. 归还其余瓶：第一单还 b2，第二单还 b3。
show("8a. 第一单归还 b2", *call("POST", f"/kit-orders/{o1['id']}/returns",
                                {"request_no": "RET-002", "bottles": ["b2"]}))
show("8b. 第二单归还 b3", *call("POST", f"/kit-orders/{o2['id']}/returns",
                                {"request_no": "RET-003", "bottles": ["b3"]}))

# 9. 全部归还后：布局恢复实物，场景可以重建。
status, layout = call("GET", "/layout")
show("9. 归还后的布局（无归还保留）", status, [
    {"id": c["id"], "settled_bottles": c["settled_bottles"],
     "return_reserved_bottles": c["return_reserved_bottles"]}
    for c in layout["cells"]
])
show("10. 全部归还后重建场景", *call("POST", "/scenario", scenario))

print("\n成套预订/领用/归还演示完成。")
