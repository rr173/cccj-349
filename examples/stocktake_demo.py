#!/usr/bin/env python3
"""盘点（逐格盲盘/封存/整组更正结案）接口调用示例。

仅用标准库，先在仓库根目录启动服务：
    RELAB_DB_PATH=./relab.db python3 -m uvicorn relab.main:app --port 8000
然后运行：
    python3 -I examples/stocktake_demo.py

全程只录入/扫描训练道具瓶号，不涉及真试剂或外部扫码设备。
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


def count_cell(round_id, cell_id, bottles):
    status, opened = call("POST", f"/stocktake/rounds/{round_id}/cells/{cell_id}/open")
    assert status == 201, opened
    sid = opened["session_id"]
    status, res = call(
        "POST", f"/stocktake/rounds/{round_id}/sessions/{sid}/submit",
        {"scanned_bottles": bottles},
    )
    assert status == 200, res
    return res


def book_map():
    _, layout = call("GET", "/layout")
    return {b: c["id"] for c in layout["cells"] for b in c["settled_bottles"]}


def cell_ids():
    _, layout = call("GET", "/layout")
    return [c["id"] for c in layout["cells"]]


# 场景：4 瓶 5 格，c1/c2 同托盘，A/B 不相容，c4 中转格，c5 为无关普通格。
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
        {"id": "c5", "capacity": 5},
    ],
    "trays": [["c1", "c2"]],
    "incompatible_pairs": [["A", "B"]],
    "initial_placement": {"b1": "c1", "b2": "c3", "b3": "c2", "b4": "c1"},
}
show("0. 录入场景", *call("POST", "/scenario", scenario))
goal = {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}

# ================================================================
# 第一轮：演示“不受迁位影响的清单如何保留”
# ================================================================
status, rnd = call("POST", "/stocktake/rounds")
rid_a = rnd["round_id"]
show("A1. 开启盘点轮", status, {"round_id": rid_a, "cells": len(rnd["cells"])})

# 按当前账面逐格盲盘一遍（清点接口不返回任何应有瓶号）。
before = book_map()
lists = {cid: [] for cid in cell_ids()}
for b, c in before.items():
    lists[c].append(b)
for cid, bottles in lists.items():
    count_cell(rid_a, cid, bottles)
show("A2. 全盘清单已提交（盲盘，无应有瓶号）", 200,
     call("GET", f"/stocktake/rounds/{rid_a}")[1])

# 盘点期间不停办迁位：求解并领取第一步。
call("POST", "/plans", {"goal": goal})
status, t = call("POST", "/transits/claim-next")
affected = {t["from_cell"], t["reserved_cell"]}
show(f"A3. 盘点期间领取迁位（瓶 {t['bottle_id']}）", status,
     {"from": t["from_cell"], "reserved": t["reserved_cell"]})

# 只有实际涉及的两格变 stale，未受影响格的清单继续有效。
status, outline = call("GET", f"/stocktake/rounds/{rid_a}")
states = {c["cell_id"]: c["state"] for c in outline["cells"]}
show("A4. 受影响格须重数，其余清单保留", status, states)
assert all(states[c] == "stale" for c in affected)
assert all(states[c] == "submitted" for c in set(states) - affected)

# 先尝试封存：一次性点名所有需重数格。
show("A5. 封存被拒（一次给出须重数格）", *call("POST", f"/stocktake/rounds/{rid_a}/seal"))

# 终结该搬运，只重数受影响格（未受影响格不动）。
call("POST", f"/transits/{t['id']}/confirm")
_, layout = call("GET", "/layout")
for cid in affected:
    cell = next(c for c in layout["cells"] if c["id"] == cid)
    count_cell(rid_a, cid, cell["settled_bottles"])
status, report_a = call("POST", f"/stocktake/rounds/{rid_a}/seal")
show("A6. 重数后封存成功（账实相符，无差异）", status,
     {"approvable": report_a["approvable"],
      "discrepancies": report_a["discrepancies"],
      "report_id": report_a["report_id"]})

# ================================================================
# 第二轮：演示“一次整组更正如何结案”
# ================================================================
status, rnd = call("POST", "/stocktake/rounds")
rid_b = rnd["round_id"]
show("B1. 开启新一轮盘点（不同轮清单互不混用）", status, {"round_id": rid_b})

# 盲盘发现 b1 与 b2 互记错格（两瓶均已落位、实扫格唯一、无开放异常）。
current = book_map()
print(f"    更正前账面：{current}")
count_cell(rid_b, "c1", ["b2", "b4"])   # 实物扫到 b2、b4
count_cell(rid_b, "c2", ["b3"])
count_cell(rid_b, "c3", ["b1"])         # b1 实物在 c3
count_cell(rid_b, "c4", [])             # 空格交空清单
count_cell(rid_b, "c5", [])

status, report_b = call("POST", f"/stocktake/rounds/{rid_b}/seal")
show("B2. 封存报告：仅含唯一可确认错格", status,
     {"wrong_cell": report_b["discrepancies"]["settled_wrong_cell"],
      "approvable": report_b["approvable"],
      "reasons": report_b["not_approvable_reasons"]})

# 封存后、批准前，别处（守护集合之外的无关格 c5）的参数调整不阻碍更正。
show("B3. 封存后调整不相关格 c5（不阻碍）", *call("PATCH", "/cells/c5", {"capacity": 4}))

status, approved = call("POST", f"/stocktake/rounds/{rid_b}/approve")
show("B4. 管理员一次批准整组账面更正结案", status, approved["approval"])
print(f"    更正后账面：{book_map()}")

# 重复批准幂等：只返回原结案结果。
status, again = call("POST", f"/stocktake/rounds/{rid_b}/approve")
show("B5. 重复批准返回原结案结果", status,
     {"same_approved_at": again["approval"]["approved_at"]
      == approved["approval"]["approved_at"]})

# 报告快照供事后查阅，不被后续操作改写。
status, fetched = call("GET", f"/stocktake/rounds/{rid_b}/report")
show("B6. 事后查阅封存报告（结论固化）", status,
     {"report_id": fetched["report_id"],
      "wrong_cell": fetched["discrepancies"]["settled_wrong_cell"],
      "approval": fetched["approval"] is not None})

# ================================================================
# 第三轮：演示五类差异与开放搬运异常（不可批准）
# ================================================================
# 先造一个开放搬运异常：领取一瓶后，枚举格位报一个必然非法的位置。
new_goal = {"b1": "c2", "b2": "c3", "b3": "c1", "b4": "c5"}
call("POST", "/plans", {"goal": new_goal})
status, t = call("POST", "/transits/claim-next")
assert status == 200, t
moving = t["bottle_id"]
exception_cell = None
for cid in cell_ids():
    code, payload = call(
        "POST", f"/transits/{t['id']}/report-position", {"actual_cell": cid})
    if code == 409 and payload["error"]["code"] == "exception":
        exception_cell = cid
        break
    if code == 200:  # 该格合法，在途已终结，无法再制造异常
        break
assert exception_cell is not None, "应至少存在一个非法报位格"
show("C1. 制造开放搬运异常", 409,
     {"bottle": moving, "reported_cell": exception_cell})

status, rnd = call("POST", "/stocktake/rounds")
rid_c = rnd["round_id"]
# 按当前已落位账面逐格扫（在途瓶不计入），再做两处刻意改动：
#   1) 在保留格扫到在途瓶 -> 在途瓶被扫到；
#   2) 把未登记瓶号扫入一个空格 -> 未登记瓶号；
# 同时漏掉一个已落位瓶 -> 登记在格却未扫到。
_, layout = call("GET", "/layout")
per_cell = {c["id"]: list(c["settled_bottles"]) for c in layout["cells"]}
reserved_cell = t["reserved_cell"]
per_cell.setdefault(reserved_cell, []).append(moving)
empty_cell = next(cid for cid, bs in per_cell.items() if not bs)
per_cell[empty_cell] = ["ghost-007"]
# 再漏掉一个已落位瓶（非在途、非未登记号、不在未登记号所在格），
# 使其成为“登记在格却未扫到”。
missing_bottle = next(
    b for cid, bs in per_cell.items() for b in bs
    if b != moving and b != "ghost-007" and cid != empty_cell)
for cid in list(per_cell):
    per_cell[cid] = [b for b in per_cell[cid] if b != missing_bottle]
for cid, bottles in per_cell.items():
    count_cell(rid_c, cid, bottles)

status, report_c = call("POST", f"/stocktake/rounds/{rid_c}/seal")
show("C2. 封存报告：差异分类 + 开放异常（不可批准）", status,
     {"discrepancies": report_c["discrepancies"],
      "open_exceptions": len(report_c["open_exceptions"]),
      "approvable": report_c["approvable"],
      "reasons": report_c["not_approvable_reasons"]})
show("C3. 此时批准必须被拒", *call("POST", f"/stocktake/rounds/{rid_c}/approve"))

print("\n盘点演示完成。")
