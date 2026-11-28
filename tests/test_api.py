"""API 端到端测试：领取/确认/退回/错格/交错/重规划/格变更/重启。"""
from fastapi.testclient import TestClient

from relab import database
from relab.main import app

from .conftest import setup


def _goal_simple():
    # b1: c1->c3, b2: c3->c1（交换），b3/b4 不动；c4 为中转。
    return {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}


def test_full_happy_path(client):
    setup(client)
    r = client.post("/plans", json={"goal": _goal_simple()})
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["kind"] == "ok"
    steps = plan["plan"]["steps"]
    assert steps, "交换需要中转步骤"
    plan_id = plan["plan"]["id"]

    executed = 0
    while True:
        r = client.post("/transits/claim-next")
        if r.status_code == 404:
            break  # 计划已全部完成，没有活动计划/待执行步骤
        if r.status_code == 409:
            break
        assert r.status_code == 200, r.text
        t = r.json()
        assert t["status"] == "in_transit"
        # 来源格体积已释放、目的格出现保留。
        layout = client.get("/layout").json()
        cell_from = next(c for c in layout["cells"] if c["id"] == t["from_cell"])
        cell_to = next(c for c in layout["cells"] if c["id"] == t["reserved_cell"])
        assert t["bottle_id"] not in cell_from["settled_bottles"]
        assert t["bottle_id"] in cell_to["reserved_bottles"]
        r = client.post(f"/transits/{t['id']}/confirm")
        assert r.status_code == 200, r.text
        executed += 1
    assert executed == len(steps)
    final = client.get("/layout").json()
    final_map = {}
    for c in final["cells"]:
        for b in c["settled_bottles"]:
            final_map[b] = c["id"]
    assert final_map == _goal_simple()
    assert client.get(f"/plans/{plan_id}").json()["status"] == "completed"


def test_no_solution_reported_explicitly(client):
    # 两格容量 1、无中转：交换无解。
    payload = {
        "bottles": [{"id": "b1", "category": "A", "volume": 1},
                    {"id": "b2", "category": "C", "volume": 1}],
        "cells": [{"id": "c1", "capacity": 1}, {"id": "c2", "capacity": 1}],
        "trays": [],
        "incompatible_pairs": [],
        "initial_placement": {"b1": "c1", "b2": "c2"},
    }
    client.post("/scenario", json=payload)
    r = client.post("/plans", json={"goal": {"b1": "c2", "b2": "c1"}})
    assert r.status_code == 201
    body = r.json()
    assert body["kind"] == "no_solution"
    assert body["steps"] == []


def test_invalid_goal_returns_400(client):
    setup(client)
    # b1(A) 与 b2(B) 不相容，目标让二者同处 c3。
    r = client.post("/plans", json={"goal": {"b1": "c3", "b2": "c3", "b3": "c2", "b4": "c1"}})
    assert r.status_code == 400
    assert "不相容" in r.json()["error"]["message"]


def test_return_to_source_when_still_safe(client):
    setup(client)
    client.post("/plans", json={"goal": _goal_simple()})
    t = client.post("/transits/claim-next").json()
    r = client.post(f"/transits/{t['id']}/return", json={"note": "没搬动"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "returned"
    # 步骤回到 pending，可再次领取同一瓶。
    t2 = client.post("/transits/claim-next").json()
    assert t2["bottle_id"] == t["bottle_id"]
    client.post(f"/transits/{t2['id']}/confirm")


def test_return_blocked_when_source_no_longer_safe(client):
    # 构造：b1(A) 与 b3(C) 不相容；b1 在途离开 c1 后，把 b3 合法登记进 c1，
    # 则 b1 退回 c1 必须被拒，瓶保持在途并要求另选安全格。
    payload = {
        "bottles": [
            {"id": "b1", "category": "A", "volume": 1},
            {"id": "b2", "category": "B", "volume": 1},
            {"id": "b3", "category": "C", "volume": 1},
        ],
        "cells": [
            {"id": "c1", "capacity": 3},
            {"id": "c2", "capacity": 3},
            {"id": "c3", "capacity": 3},
        ],
        "trays": [],
        "incompatible_pairs": [["A", "C"]],
        "initial_placement": {"b1": "c1", "b2": "c2", "b3": "c3"},
    }
    client.post("/scenario", json=payload)
    goal = {"b1": "c3", "b2": "c2", "b3": "c1"}
    client.post("/plans", json={"goal": goal})
    t = client.post("/transits/claim-next").json()
    assert t["bottle_id"] == "b1"
    # 领取下一步（b3 计划 c3->c1，此时 c1 已无 A，合法），正常确认。
    t2 = client.post("/transits/claim-next").json()
    assert t2["bottle_id"] == "b3"
    r = client.post(f"/transits/{t2['id']}/confirm")
    assert r.status_code == 200, r.text
    # b1 仍在途保留 c3；尝试退回来源 c1，应因 A/C 不相容被拒。
    r = client.post(f"/transits/{t['id']}/return", json={"note": "想退回"})
    assert r.status_code == 409
    assert "不能接收" in r.json()["error"]["message"]
    # 仍处于在途，可改报安全格 c2（c2 的 B 与 A 相容）。
    r = client.post(f"/transits/{t['id']}/report-position", json={"actual_cell": "c2"})
    assert r.status_code == 200
    # c2 可能正是该瓶的保留格（等同确认），也可能是非计划合法落位（计划作废）。
    assert r.json()["registration"] in (
        "confirmed_at_reserved",
        "recorded_plan_voided_replan_required",
    )
    # 在途已终结，无遗留异常。
    assert client.get("/transits").json() == []
    assert client.get("/exceptions").json() == []


def test_report_illegal_position_creates_exception(client):
    setup(client)
    client.post("/plans", json={"goal": _goal_simple()})
    t = client.post("/transits/claim-next").json()
    # b1(A) 报告放进 c3，而 c3 现有 b2(B)：不相容，拒绝。
    r = client.post(f"/transits/{t['id']}/report-position", json={"actual_cell": "c3"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "exception"
    excs = client.get("/exceptions").json()
    assert len(excs) == 1 and excs[0]["status"] == "open"
    # 在途保持为 exception，不能靠新建计划伪造安全。
    open_transits = client.get("/transits").json()
    assert any(x["id"] == t["id"] and x["status"] == "exception" for x in open_transits)
    r2 = client.post("/plans", json={"goal": _goal_simple()})
    assert r2.status_code == 409 and "异常" in r2.json()["error"]["message"]
    # 处置：改报一个合法格（当前空置且无 B 的格），登记并解决异常。
    layout = client.get("/layout").json()
    safe = next(c["id"] for c in layout["cells"]
                if not c["settled_bottles"] and not c["reserved_bottles"]
                and c["id"] != t["reserved_cell"])
    r = client.post(f"/transits/{t['id']}/report-position", json={"actual_cell": safe})
    assert r.status_code == 200
    assert r.json()["registration"] == "recorded_plan_voided_replan_required"
    assert client.get("/exceptions").json() == []


def test_reservation_blocks_other_operations(client):
    setup(client)
    client.post("/plans", json={"goal": _goal_simple()})
    t = client.post("/transits/claim-next").json()
    reserved = t["reserved_cell"]
    # 另一瓶也想领去同一目的（计划下一步不会同目的，故用错格报告模拟挤入）。
    t2 = client.post("/transits/claim-next").json()
    r = client.post(f"/transits/{t2['id']}/report-position", json={"actual_cell": reserved})
    # 容量或隔离必然使其中至少一次非法；若恰好合法则计划已作废，需保证不破坏保留语义。
    if r.status_code == 200:
        layout = client.get("/layout").json()
        cell = next(c for c in layout["cells"] if c["id"] == reserved)
        # 已落位 + 保留体积不得超容量。
        assert cell["settled_volume"] + cell["reserved_volume"] <= cell["capacity"] + 1e-9
    else:
        assert r.status_code == 409


def test_interleaving_independent_bottles(client):
    setup(client)
    plan = client.post("/plans", json={"goal": _goal_simple()}).json()["plan"]
    claimed = []
    # 连续领取多步（涉及不同瓶时允许交错）。
    for _ in range(min(2, len(plan["steps"]))):
        r = client.post("/transits/claim-next")
        if r.status_code == 200:
            claimed.append(r.json())
    bottles = [t["bottle_id"] for t in claimed]
    assert len(bottles) == len(set(bottles))
    # 逆序确认也应全部成功。
    for t in reversed(claimed):
        r = client.post(f"/transits/{t['id']}/confirm")
        assert r.status_code == 200, r.text


def test_replan_requires_no_open_transit(client):
    setup(client)
    client.post("/plans", json={"goal": _goal_simple()})
    client.post("/transits/claim-next")
    r = client.post("/plans", json={"goal": _goal_simple()})
    assert r.status_code == 409
    assert "在途" in r.json()["error"]["message"]


def test_stale_plan_voided_on_claim(client):
    setup(client)
    client.post("/plans", json={"goal": _goal_simple()})
    t = client.post("/transits/claim-next").json()
    # 找一个当前空置且非保留格的合法格，作为“放错但合法”的实际位置。
    layout = client.get("/layout").json()
    empty_cells = [c["id"] for c in layout["cells"]
                   if not c["settled_bottles"] and not c["reserved_bottles"]
                   and c["id"] != t["reserved_cell"]]
    assert empty_cells, "测试场景需要至少一个空闲合法格"
    other = empty_cells[0]
    r = client.post(f"/transits/{t['id']}/report-position", json={"actual_cell": other})
    assert r.status_code == 200
    assert r.json()["registration"] == "recorded_plan_voided_replan_required"
    r = client.post("/transits/claim-next")
    assert r.status_code == 404  # 活动计划已作废，无可领取计划
    # 按实际布局重新求解可达。
    r = client.post("/plans", json={"goal": _goal_simple()})
    assert r.status_code == 201 and r.json()["kind"] == "ok"


def test_cell_close_and_capacity_guards(client):
    setup(client)
    # 封闭有瓶格被拒。
    r = client.patch("/cells/c1", json={"closed": True})
    assert r.status_code == 409
    # 容量调小到低于现状被拒。
    r = client.patch("/cells/c1", json={"capacity": 1})
    assert r.status_code == 409
    # 合法调小可以。
    r = client.patch("/cells/c1", json={"capacity": 4})
    assert r.status_code == 200 and r.json()["capacity"] == 4
    # 空中转格可封闭。
    r = client.patch("/cells/c4", json={"closed": True})
    assert r.status_code == 200 and r.json()["closed"] is True


def test_transit_survives_restart(client):
    setup(client)
    client.post("/plans", json={"goal": _goal_simple()})
    t = client.post("/transits/claim-next").json()
    db_path = database._db_path  # noqa: SLF001
    # 模拟重启：丢弃连接与 app 状态，重新连接同一文件。
    database.get_conn().close()
    database._conn = None  # noqa: SLF001
    new_client = TestClient(app)
    r = new_client.post(f"/transits/{t['id']}/confirm")
    assert r.status_code == 200, r.text
    assert r.json()["bottle_id"] == t["bottle_id"]
    # 超时不会被自动退回：在途列表仍可查到历史，且该记录已是 confirmed 而非 returned。
    history = new_client.get("/transits", params={"open_only": False}).json()
    rec = next(x for x in history if x["id"] == t["id"])
    assert rec["status"] == "confirmed"


def test_exception_blocks_confirm_and_return(client):
    setup(client)
    client.post("/plans", json={"goal": _goal_simple()})
    t = client.post("/transits/claim-next").json()
    # 制造开放异常。
    r = client.post(f"/transits/{t['id']}/report-position", json={"actual_cell": "c3"})
    assert r.status_code == 409
    # 异常状态下不能直接确认或退回绕过处置。
    assert client.post(f"/transits/{t['id']}/confirm").status_code == 409
    assert client.post(f"/transits/{t['id']}/return", json={}).status_code == 409
    # 异常仍开放。
    assert len(client.get("/exceptions").json()) == 1


def test_exception_resolution_endpoint(client):
    setup(client)
    client.post("/plans", json={"goal": _goal_simple()})
    t = client.post("/transits/claim-next").json()
    # 报入不相容格 -> 开放异常。
    r = client.post(f"/transits/{t['id']}/report-position", json={"actual_cell": "c3"})
    assert r.status_code == 409
    # 处置到一个不安全的格仍被拒，异常保持开放。
    r = client.post(f"/exceptions/{t['id']}/resolve", json={"safe_cell": "c3"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "exception"
    assert len(client.get("/exceptions").json()) == 1
    # 处置到合法格，异常闭环、计划作废。
    layout = client.get("/layout").json()
    safe = next(c["id"] for c in layout["cells"]
                if not c["settled_bottles"] and not c["reserved_bottles"]
                and c["id"] != t["reserved_cell"])
    r = client.post(f"/exceptions/{t['id']}/resolve", json={"safe_cell": safe})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "resolved"
    assert client.get("/exceptions").json() == []
    assert client.get("/transits").json() == []
    # 可按实际布局重新求解。
    r = client.post("/plans", json={"goal": _goal_simple()})
    assert r.status_code == 201 and r.json()["kind"] == "ok"


def test_concurrent_claims_serialized(client):
    """并发领取必须串行化：同一瓶不会被两个在途同时持有，保留互不冲突。"""
    import concurrent.futures

    setup(client)
    plan = client.post("/plans", json={"goal": _goal_simple()}).json()["plan"]

    def claim(_):
        return client.post("/transits/claim-next")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(claim, range(8)))
    transits = [r.json() for r in results if r.status_code == 200]
    # 同一瓶至多一个在途。
    bottles = [t["bottle_id"] for t in transits]
    assert len(bottles) == len(set(bottles))
    # 全部保留在当前布局下仍满足容量与隔离。
    layout = client.get("/layout").json()
    for cell in layout["cells"]:
        assert cell["settled_volume"] + cell["reserved_volume"] <= cell["capacity"] + 1e-9
    # 终结全部在途。
    for t in transits:
        assert client.post(f"/transits/{t['id']}/confirm").status_code == 200


def test_tray_level_incompatibility_enforced(client):
    payload = {
        "bottles": [
            {"id": "b1", "category": "A", "volume": 1},
            {"id": "b2", "category": "B", "volume": 1},
        ],
        "cells": [
            {"id": "c1", "capacity": 2},
            {"id": "c2", "capacity": 2},
            {"id": "c3", "capacity": 2},
        ],
        "trays": [["c1", "c2"]],
        "incompatible_pairs": [["A", "B"]],
        "initial_placement": {"b1": "c1", "b2": "c3"},
    }
    client.post("/scenario", json=payload)
    # 目标把 B 放进 c2：与 c1 的 A 同托盘，非法。
    r = client.post("/plans", json={"goal": {"b1": "c1", "b2": "c2"}})
    assert r.status_code == 400
    assert "托盘" in r.json()["error"]["message"]
