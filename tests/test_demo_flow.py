"""重放 examples/api_demo.py 的完整调用序列（ASGI 内存客户端，无需开放端口）。"""
from fastapi.testclient import TestClient

from relab import database
from relab.main import app

from .conftest import scenario_payload


def test_demo_flow_sequence(client):
    c = client
    scenario = scenario_payload()
    # 默认场景是 4 瓶；示例用 3 瓶，这里裁剪。
    scenario["bottles"] = [b for b in scenario["bottles"] if b["id"] in ("b1", "b2", "b3")]
    scenario["initial_placement"] = {"b1": "c1", "b2": "c3", "b3": "c2"}

    r = c.post("/scenario", json=scenario)
    assert r.status_code == 201

    # 求解：b1/b2 交换，须经中转格 c4。
    r = c.post("/plans", json={"goal": {"b1": "c3", "b2": "c1", "b3": "c2"}})
    assert r.status_code == 201 and r.json()["kind"] == "ok"
    assert r.json()["plan"]["node_count"] == 3

    # 领取 -> 在途保留。
    r = c.post("/transits/claim-next")
    assert r.status_code == 200
    t = r.json()
    tid = t["id"]
    layout = c.get("/layout").json()
    reserved_cell = next(x for x in layout["cells"] if x["id"] == t["reserved_cell"])
    assert t["bottle_id"] in reserved_cell["reserved_bottles"]

    # 错格报告被拒并产生异常。
    r = c.post(f"/transits/{tid}/report-position", json={"actual_cell": "c3"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "exception"
    assert len(c.get("/exceptions").json()) == 1

    # 处置到经校验的安全格（该瓶的保留格），异常闭环。
    safe = t["reserved_cell"]
    r = c.post(f"/exceptions/{tid}/resolve", json={"safe_cell": safe})
    assert r.status_code == 200 and r.json()["status"] == "resolved"
    assert c.get("/exceptions").json() == []

    # 重新求解并执行到完成。
    r = c.post("/plans", json={"goal": {"b1": "c3", "b2": "c1", "b3": "c2"}})
    assert r.status_code == 201 and r.json()["kind"] == "ok"
    plan_id = r.json()["plan"]["id"]
    while True:
        r = c.post("/transits/claim-next")
        if r.status_code != 200:
            break
        assert c.post(f"/transits/{r.json()['id']}/confirm").status_code == 200
    assert c.get(f"/plans/{plan_id}").json()["status"] == "completed"

    # 退回来源流程：新计划领取第一步后退回。
    r = c.post("/plans", json={"goal": {"b1": "c2", "b2": "c3", "b3": "c1"}})
    if r.json().get("kind") == "ok" and r.json()["plan"]["steps"]:
        r = c.post("/transits/claim-next")
        assert r.status_code == 200
        tid = r.json()["id"]
        r = c.post(f"/transits/{tid}/return", json={"note": "实际未搬"})
        assert r.status_code == 200 and r.json()["status"] == "returned"

    # 最终布局无在途、无异常。
    final = c.get("/layout").json()
    assert final["open_exception_count"] == 0
    assert c.get("/transits").json() == []
