"""成套预订 / 领用 / 原格归还 端到端测试。"""
import concurrent.futures

from fastapi.testclient import TestClient

from relab import database
from relab.main import app

from .conftest import setup, scenario_payload


# ---------------------------------------------------------------- 小工具

def _create_order(client, items, expect=201):
    r = client.post("/kit-orders", json={"items": [{"categories": c} for c in items]})
    assert r.status_code == expect, r.text
    return r.json() if expect == 201 else r


def _claim(client, order_id, request_no, expect=200):
    r = client.post(f"/kit-orders/{order_id}/claim", json={"request_no": request_no})
    assert r.status_code == expect, r.text
    return r.json() if expect == 200 else r


def _return(client, order_id, request_no, bottles, expect=200):
    r = client.post(f"/kit-orders/{order_id}/returns",
                    json={"request_no": request_no, "bottles": bottles})
    assert r.status_code == expect, r.text
    return r.json() if expect == 200 else r


def _start_round(client):
    r = client.post("/stocktake/rounds")
    assert r.status_code == 201, r.text
    return r.json()["round_id"]


def _count_cell(client, round_id, cell_id, bottles):
    r = client.post(f"/stocktake/rounds/{round_id}/cells/{cell_id}/open")
    assert r.status_code == 201, r.text
    sid = r.json()["session_id"]
    r = client.post(
        f"/stocktake/rounds/{round_id}/sessions/{sid}/submit",
        json={"scanned_bottles": bottles},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _cell(client, cell_id):
    layout = client.get("/layout").json()
    return next(c for c in layout["cells"] if c["id"] == cell_id)


# ---------------------------------------------------------------- 预订校验

def test_create_order_validation(client):
    # 未录入场景。
    r = client.post("/kit-orders", json={"items": [{"categories": ["A"]}]})
    assert r.status_code == 404

    setup(client)
    # 空需求项列表 / 空类别集合 / 重复类别：参数校验 422。
    assert client.post("/kit-orders", json={"items": []}).status_code == 422
    assert client.post("/kit-orders", json={"items": [{"categories": []}]}).status_code == 422
    assert client.post("/kit-orders", json={"items": [{"categories": ["A", "A"]}]}).status_code == 422
    # 场景中不存在的类别：400。
    r = client.post("/kit-orders", json={"items": [{"categories": ["Z"]}]})
    assert r.status_code == 400 and "Z" in r.json()["error"]["message"]


def test_reservation_requires_joint_feasibility(client):
    """预订成功意味着当前所有未领用单能各自领齐；超出供给的第二单被拒。"""
    setup(client)
    # 场景里只有 b3、b4 两只 C 类瓶。
    _create_order(client, [["C"], ["C"]])
    r = client.post("/kit-orders", json={"items": [{"categories": ["C"]}]})
    assert r.status_code == 409 and "领齐" in r.json()["error"]["message"]
    # 同一单项不能同时吃掉两只瓶：b1 是唯一的 A。
    _create_order(client, [["A"]])
    r = client.post("/kit-orders", json={"items": [{"categories": ["A"]}]})
    assert r.status_code == 409
    # 取消第一张（C,C）单后 C 类供给释放，可以预订。
    orders = client.get("/kit-orders").json()
    client.post(f"/kit-orders/{orders[0]['id']}/cancel")
    _create_order(client, [["C"]])


def test_one_bottle_cannot_satisfy_two_items(client):
    """同一只瓶只能满足一项需求：两项都要 A，但只有一只 A 瓶。"""
    setup(client)
    r = client.post("/kit-orders",
                    json={"items": [{"categories": ["A"]}, {"categories": ["A"]}]})
    assert r.status_code == 409


def test_bottle_in_transit_cell_unavailable(client):
    """在中转格的瓶不可供领用。"""
    payload = scenario_payload(
        bottles=[{"id": "b1", "category": "A", "volume": 1},
                 {"id": "b2", "category": "C", "volume": 1}],
        initial_placement={"b1": "c1", "b2": "c4"},
    )
    setup(client, **payload)
    r = client.post("/kit-orders", json={"items": [{"categories": ["C"]}]})
    assert r.status_code == 409  # b2 在中转格，不可用
    _create_order(client, [["A"]])


def test_in_transit_bottle_unavailable(client):
    """在途瓶不可供领用；终结搬运重新落位后恢复可领。"""
    setup(client)
    client.post("/plans", json={"goal": {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}})
    t = client.post("/transits/claim-next").json()
    assert t["bottle_id"] == "b1"  # 该计划第一步搬 b1
    r = client.post("/kit-orders", json={"items": [{"categories": ["A"]}]})
    assert r.status_code == 409
    # 终结搬运后 b1 重新落位，可供领用。
    client.post(f"/transits/{t['id']}/confirm")
    _create_order(client, [["A"]])


# ---------------------------------------------------------------- 领用

def test_demo_sequence_multi_category_then_single(client):
    """示例主流程：先预订可多种类别的一单，再预订只接受其中一种的一单，
    按预订顺序把两单都领齐。"""
    setup(client)
    # 第一单：两个需求项都可接受多种类别。
    o1 = _create_order(client, [["A", "C"], ["B", "C"]])
    # 第二单：只接受 C。
    o2 = _create_order(client, [["C"]])
    assert o1["status"] == o2["status"] == "pending"

    # 按预订顺序领用：第一单一单发齐两只，具体瓶号此时才确定。
    r1 = _claim(client, o1["id"], "CLAIM-001")
    got1 = {i["item_no"]: (i["bottle_id"], i["category"], i["origin_cell"]) for i in r1["issued"]}
    assert got1 == {1: ("b1", "A", "c1"), 2: ("b2", "B", "c3")}
    # 第二单领齐一只 C。
    r2 = _claim(client, o2["id"], "CLAIM-002")
    assert [(i["bottle_id"], i["category"], i["origin_cell"]) for i in r2["issued"]] == [("b3", "C", "c2")]

    # 查询可见单据状态与实际发出的瓶号及其原格。
    d1 = client.get(f"/kit-orders/{o1['id']}").json()
    assert d1["status"] == "claimed"
    assert sorted((i["bottle_id"], i["origin_cell"]) for i in d1["issues"]) == [("b1", "c1"), ("b2", "c3")]
    assert d1["outstanding_bottles"] == ["b1", "b2"]
    d2 = client.get(f"/kit-orders/{o2['id']}").json()
    assert d2["status"] == "claimed" and d2["outstanding_bottles"] == ["b3"]

    # 领走瓶不再计入柜内实物，但原格保留其容量与类别。
    c1 = _cell(client, "c1")
    assert "b1" not in c1["settled_bottles"] and c1["settled_bottles"] == ["b4"]
    assert c1["return_reserved_bottles"] == ["b1"] and c1["return_reserved_volume"] == 2
    assert _cell(client, "c3")["return_reserved_bottles"] == ["b2"]
    assert _cell(client, "c2")["return_reserved_bottles"] == ["b3"]


def test_claim_idempotency(client):
    setup(client)
    o = _create_order(client, [["A", "C"]])
    r1 = _claim(client, o["id"], "REQ-1")
    r2 = _claim(client, o["id"], "REQ-1")
    assert r1 == r2  # 重复请求返回同一次发放结果
    # 同单不同请求号：拒绝重复发放。
    r = client.post(f"/kit-orders/{o['id']}/claim", json={"request_no": "REQ-2"})
    assert r.status_code == 409


def test_claim_not_required_in_reservation_order(client):
    """领用不必按预订顺序。"""
    setup(client)
    o1 = _create_order(client, [["A"]])
    o2 = _create_order(client, [["B"]])
    r2 = _claim(client, o2["id"], "R2")
    assert [i["bottle_id"] for i in r2["issued"]] == ["b2"]
    r1 = _claim(client, o1["id"], "R1")
    assert [i["bottle_id"] for i in r1["issued"]] == ["b1"]


def test_claim_assignment_keeps_others_feasible(client):
    """发瓶必须保证其余未领用单仍能领齐：不能贪心抢走别人唯一的瓶。"""
    payload = scenario_payload(
        bottles=[{"id": "b1", "category": "A", "volume": 1},
                 {"id": "b2", "category": "C", "volume": 1},
                 {"id": "b3", "category": "B", "volume": 1}],
        initial_placement={"b1": "c1", "b2": "c2", "b3": "c3"},
        incompatible_pairs=[],
    )
    setup(client, **payload)
    o1 = _create_order(client, [["A", "C"]])  # 可吃 b1 或 b2
    o2 = _create_order(client, [["C"]])       # 只能吃 b2
    r1 = _claim(client, o1["id"], "R1")
    # 必须发 b1(A)，把 b2(C) 留给第二单。
    assert [i["bottle_id"] for i in r1["issued"]] == ["b1"]
    r2 = _claim(client, o2["id"], "R2")
    assert [i["bottle_id"] for i in r2["issued"]] == ["b2"]


def test_cancel_rules(client):
    setup(client)
    o1 = _create_order(client, [["C"], ["C"]])
    # 已取消的单幂等返回。
    r = client.post(f"/kit-orders/{o1['id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    r = client.post(f"/kit-orders/{o1['id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    # 已取消不能领用。
    assert client.post(f"/kit-orders/{o1['id']}/claim", json={"request_no": "X"}).status_code == 409
    # 已领用不能取消。
    o2 = _create_order(client, [["A"]])
    _claim(client, o2["id"], "R1")
    assert client.post(f"/kit-orders/{o2['id']}/cancel").status_code == 409


# ---------------------------------------------------------------- 归还

def test_return_batches_and_original_cells(client):
    """分批归还；每瓶恢复到自己的原格；归还保留随实际归还解除。"""
    setup(client)
    o = _create_order(client, [["A", "C"], ["B", "C"]])
    _claim(client, o["id"], "C1")
    # 第一批：b1 回原格 c1。
    r = _return(client, o["id"], "RT-1", ["b1"])
    assert r["returned"] == [{"bottle_id": "b1", "origin_cell": "c1"}]
    assert r["outstanding_bottles"] == ["b2"] and r["all_returned"] is False
    c1 = _cell(client, "c1")
    assert "b1" in c1["settled_bottles"] and c1["return_reserved_bottles"] == []
    # 第二批：b2 回原格 c3。
    r = _return(client, o["id"], "RT-2", ["b2"])
    assert r["all_returned"] is True and r["outstanding_bottles"] == []
    assert _cell(client, "c3")["return_reserved_bottles"] == []
    assert "b2" in _cell(client, "c3")["settled_bottles"]


def test_return_batch_rejected_as_a_whole(client):
    """集合中有不属于该单或已归还的瓶时，本次整批拒绝。"""
    setup(client)
    o1 = _create_order(client, [["A"]])
    o2 = _create_order(client, [["B"]])
    _claim(client, o1["id"], "C1")
    _claim(client, o2["id"], "C2")
    # 混入他单的瓶：整批拒绝，b1 仍在外。
    r = client.post(f"/kit-orders/{o1['id']}/returns",
                    json={"request_no": "RT-1", "bottles": ["b1", "b2"]})
    assert r.status_code == 409 and "不属于本单" in r.json()["error"]["message"]
    assert client.get(f"/kit-orders/{o1['id']}").json()["outstanding_bottles"] == ["b1"]
    # 未登记瓶号同样整批拒绝。
    r = client.post(f"/kit-orders/{o1['id']}/returns",
                    json={"request_no": "RT-1", "bottles": ["b1", "ghost"]})
    assert r.status_code == 409
    # 正常归还后，再次归还同一瓶（新请求号）被拒。
    _return(client, o1["id"], "RT-1", ["b1"])
    r = client.post(f"/kit-orders/{o1['id']}/returns",
                    json={"request_no": "RT-2", "bottles": ["b1"]})
    assert r.status_code == 409 and "已归还" in r.json()["error"]["message"]
    # 空集合与重复瓶号：参数校验。
    assert client.post(f"/kit-orders/{o1['id']}/returns",
                       json={"request_no": "RT-3", "bottles": []}).status_code == 422
    assert client.post(f"/kit-orders/{o1['id']}/returns",
                       json={"request_no": "RT-3", "bottles": ["b1", "b1"]}).status_code == 422
    # 未领用的单没有可归还瓶。
    o3 = _create_order(client, [["C"]])
    assert client.post(f"/kit-orders/{o3['id']}/returns",
                       json={"request_no": "RT-9", "bottles": ["b3"]}).status_code == 409


def test_return_idempotency(client):
    """同一订单相同请求号提交同一组瓶返回原结果；同号不同组拒绝。"""
    setup(client)
    o = _create_order(client, [["A", "C"], ["B", "C"]])
    _claim(client, o["id"], "C1")
    r1 = _return(client, o["id"], "RT-1", ["b1"])
    r2 = _return(client, o["id"], "RT-1", ["b1"])
    assert r1 == r2 and r1["batch_id"] == r2["batch_id"]
    # 同号不同集合：拒绝。
    r = client.post(f"/kit-orders/{o['id']}/returns",
                    json={"request_no": "RT-1", "bottles": ["b1", "b2"]})
    assert r.status_code == 409 and "不一致" in r.json()["error"]["message"]
    # 不同请求号归还剩余瓶：正常。
    r3 = _return(client, o["id"], "RT-2", ["b2"])
    assert r3["all_returned"] is True


def test_returned_bottle_available_again(client):
    """归还原格后，该瓶重新落位，可被后续预订单领用。"""
    setup(client)
    o1 = _create_order(client, [["A"]])
    _claim(client, o1["id"], "C1")
    _return(client, o1["id"], "RT-1", ["b1"])
    o2 = _create_order(client, [["A"]])
    r = _claim(client, o2["id"], "C2")
    assert [i["bottle_id"] for i in r["issued"]] == ["b1"]
    assert r["issued"][0]["origin_cell"] == "c1"


# ---------------------------------------------------------------- 归还保留约束

def test_return_reservation_blocks_cell_close_and_shrink(client):
    """归还保留与在途目的保留共同约束容量与封闭：保留未解除前格不可封闭、
    容量不可调到保留体积以下。"""
    payload = scenario_payload(
        bottles=[{"id": "b1", "category": "A", "volume": 2},
                 {"id": "b2", "category": "C", "volume": 1}],
        initial_placement={"b1": "c1", "b2": "c2"},
    )
    setup(client, **payload)
    o = _create_order(client, [["A"]])
    _claim(client, o["id"], "C1")
    # 封闭有归还保留的格：拒绝。
    r = client.patch("/cells/c1", json={"closed": True})
    assert r.status_code == 409 and "归还保留" in r.json()["error"]["message"]
    # 容量调到保留体积（2）以下：拒绝；调到正好 2：允许。
    assert client.patch("/cells/c1", json={"capacity": 1}).status_code == 409
    r = client.patch("/cells/c1", json={"capacity": 2})
    assert r.status_code == 200 and r.json()["capacity"] == 2
    # 归还后保留解除，可封闭空格。
    _return(client, o["id"], "RT-1", ["b1"])
    # b1 已回到 c1（已落位），封闭仍被拒——但理由变为已落位瓶。
    assert client.patch("/cells/c1", json={"closed": True}).status_code == 409


def test_return_reservation_constrains_plan_goal(client):
    """借出瓶的目标须是其保留格；其保留占用容量与同托盘隔离。"""
    # 容量：c1 容量 2，b1(2) 借出后保留占满，b2 目标不能再进 c1。
    payload = scenario_payload(
        bottles=[{"id": "b1", "category": "A", "volume": 2},
                 {"id": "b2", "category": "C", "volume": 2},
                 {"id": "b3", "category": "D", "volume": 2}],
        cells=[{"id": "c1", "capacity": 2}, {"id": "c2", "capacity": 2},
               {"id": "c3", "capacity": 2}, {"id": "c4", "capacity": 4, "is_transit": True}],
        trays=[],
        incompatible_pairs=[],
        initial_placement={"b1": "c1", "b2": "c2", "b3": "c3"},
    )
    setup(client, **payload)
    o = _create_order(client, [["A"]])
    _claim(client, o["id"], "C1")
    # 借出瓶目标不是保留格：400。
    r = client.post("/plans", json={"goal": {"b1": "c3", "b2": "c2", "b3": "c1"}})
    assert r.status_code == 400 and "归还保留格" in r.json()["error"]["message"]
    # 其他瓶挤进保留格（容量 2+2>2）：目标非法。
    r = client.post("/plans", json={"goal": {"b1": "c1", "b2": "c1", "b3": "c3"}})
    assert r.status_code == 400
    # 合法目标：b2/b3 经中转格交换（c1 被保留占满，不能当中转）。
    r = client.post("/plans", json={"goal": {"b1": "c1", "b2": "c3", "b3": "c2"}})
    assert r.status_code == 201 and r.json()["kind"] == "ok"
    steps = r.json()["plan"]["steps"]
    assert steps and all(s["bottle_id"] != "b1" for s in steps)
    assert all(s["to_cell"] != "c1" for s in steps)


def test_return_reservation_constrains_tray_isolation(client):
    """归还保留参与同托盘隔离：B 不能落进与 A 保留格同托盘的格。"""
    payload = scenario_payload(
        bottles=[{"id": "b1", "category": "A", "volume": 1},
                 {"id": "b2", "category": "B", "volume": 1}],
        cells=[{"id": "c1", "capacity": 2}, {"id": "c2", "capacity": 2},
               {"id": "c3", "capacity": 2}],
        trays=[["c1", "c2"]],
        incompatible_pairs=[["A", "B"]],
        initial_placement={"b1": "c1", "b2": "c3"},
    )
    setup(client, **payload)
    o = _create_order(client, [["A"]])
    _claim(client, o["id"], "C1")
    r = client.post("/plans", json={"goal": {"b1": "c1", "b2": "c2"}})
    assert r.status_code == 400 and "托盘" in r.json()["error"]["message"]


# ---------------------------------------------------------------- 与迁位共存

def test_relocation_claim_blocked_when_bottle_needed(client):
    """领取搬运成功后仍须兑现未领用单：搬走被需要的瓶被拒，计划保持有效。"""
    payload = scenario_payload(
        bottles=[{"id": "b1", "category": "A", "volume": 1},
                 {"id": "b2", "category": "C", "volume": 1}],
        cells=[{"id": "c1", "capacity": 2}, {"id": "c2", "capacity": 2},
               {"id": "c3", "capacity": 2}],
        trays=[],
        incompatible_pairs=[],
        initial_placement={"b1": "c1", "b2": "c2"},
    )
    setup(client, **payload)
    o = _create_order(client, [["A"]])
    r = client.post("/plans", json={"goal": {"b1": "c3", "b2": "c2"}})
    assert r.status_code == 201 and r.json()["kind"] == "ok"
    # b1 是唯一的 A，搬入在途会使预订单无法兑现：拒绝且计划不作废。
    r = client.post("/transits/claim-next")
    assert r.status_code == 409 and "领齐" in r.json()["error"]["message"]
    assert client.get("/plans").json()["status"] == "active"
    # 取消预订单后即可领取。
    client.post(f"/kit-orders/{o['id']}/cancel")
    t = client.post("/transits/claim-next").json()
    assert t["bottle_id"] == "b1"


def test_relocation_allowed_when_orders_still_feasible(client):
    """场景内允许继续办理迁位：不影响兑现的搬运正常进行，预订单不被取消。"""
    setup(client)
    o = _create_order(client, [["B"]])  # 只需要 b2
    r = client.post("/plans", json={"goal": {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}})
    assert r.status_code == 201 and r.json()["kind"] == "ok"
    # 领取全部步骤：b2 被需要时对应步骤会被拒；这里逐步尝试，能领的都确认。
    progressed = True
    while progressed:
        progressed = False
        r = client.post("/transits/claim-next")
        if r.status_code == 200:
            client.post(f"/transits/{r.json()['id']}/confirm")
            progressed = True
    # 预订单仍在，未被迁位取消。
    assert client.get(f"/kit-orders/{o['id']}").json()["status"] == "pending"
    # 仍可领用（b2 无论落在哪都可领——只要不在中转格/在途）。
    layout = client.get("/layout").json()
    b2_cell = next(c["id"] for c in layout["cells"] if "b2" in c["settled_bottles"])
    assert b2_cell != "c4"  # 目标布局中转格必空，b2 已落位普通格
    r = _claim(client, o["id"], "C1")
    assert [i["bottle_id"] for i in r["issued"]] == ["b2"]
    assert r["issued"][0]["origin_cell"] == b2_cell


def test_out_bottle_cannot_be_claimed_by_plan_step(client):
    """还在外面的瓶不能作为可搬瓶：计划步骤领到借出瓶时被拒，归还后可继续。"""
    payload = scenario_payload(
        bottles=[{"id": "b1", "category": "A", "volume": 1},
                 {"id": "b2", "category": "C", "volume": 1}],
        cells=[{"id": "c1", "capacity": 2}, {"id": "c2", "capacity": 2},
               {"id": "c3", "capacity": 2}],
        trays=[],
        incompatible_pairs=[],
        initial_placement={"b1": "c1", "b2": "c2"},
    )
    setup(client, **payload)
    client.post("/plans", json={"goal": {"b1": "c1", "b2": "c3"}})
    o = _create_order(client, [["C"]])
    _claim(client, o["id"], "C1")  # b2 被领走
    r = client.post("/transits/claim-next")
    assert r.status_code == 409 and "归还前不能搬运" in r.json()["error"]["message"]
    assert client.get("/plans").json()["status"] == "active"
    # 归还后按原流程结清。
    _return(client, o["id"], "RT-1", ["b2"])
    t = client.post("/transits/claim-next").json()
    assert t["bottle_id"] == "b2"
    assert client.post(f"/transits/{t['id']}/confirm").status_code == 200


def test_claimed_transit_settles_after_kit_operations(client):
    """已经领取的搬运在领用/归还操作穿插后仍可按原流程结清。"""
    payload = scenario_payload(
        bottles=[{"id": "b1", "category": "A", "volume": 1},
                 {"id": "b2", "category": "C", "volume": 1}],
        cells=[{"id": "c1", "capacity": 2}, {"id": "c2", "capacity": 2},
               {"id": "c3", "capacity": 2}],
        trays=[],
        incompatible_pairs=[],
        initial_placement={"b1": "c1", "b2": "c2"},
    )
    setup(client, **payload)
    client.post("/plans", json={"goal": {"b1": "c3", "b2": "c2"}})
    t = client.post("/transits/claim-next").json()
    assert t["bottle_id"] == "b1" and t["status"] == "in_transit"
    # 穿插成套领用与归还：b2 出柜再回原格。
    o = _create_order(client, [["C"]])
    _claim(client, o["id"], "C1")
    assert _cell(client, "c2")["return_reserved_bottles"] == ["b2"]
    # 在途搬运按原流程确认到保留格。
    r = client.post(f"/transits/{t['id']}/confirm")
    assert r.status_code == 200 and r.json()["bottle_id"] == "b1"
    assert "b1" in _cell(client, "c3")["settled_bottles"]
    # 归还 b2，归还保留解除。
    _return(client, o["id"], "RT-1", ["b2"])
    assert _cell(client, "c2")["return_reserved_bottles"] == []
    assert "b2" in _cell(client, "c2")["settled_bottles"]


# ---------------------------------------------------------------- 与盘点共存

def test_stocktake_ignores_out_bottles_but_reports_scanned(client):
    """盲盘不把领走的瓶列为缺失；实际扫到则单列并阻止批准更正。"""
    setup(client)
    o = _create_order(client, [["A"]])
    _claim(client, o["id"], "C1")  # b1 出柜

    # 第一轮：按柜内实物盘点（c1 只有 b4），b1 不算缺失。
    rid = _start_round(client)
    _count_cell(client, rid, "c1", ["b4"])
    _count_cell(client, rid, "c2", ["b3"])
    _count_cell(client, rid, "c3", ["b2"])
    _count_cell(client, rid, "c4", [])
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200, r.text
    report = r.json()
    assert report["discrepancies"]["registered_not_scanned"] == []
    assert report["discrepancies"]["checked_out_scanned"] == []
    assert report["book_snapshot"]["return_reservations"] == [{"bottle_id": "b1", "cell_id": "c1"}]
    assert report["approvable"] is True

    # 第二轮：操作员在 c2 扫到了被领走的 b1 -> 单列并阻止批准。
    rid2 = _start_round(client)
    _count_cell(client, rid2, "c1", ["b4"])
    _count_cell(client, rid2, "c2", ["b3", "b1"])
    _count_cell(client, rid2, "c3", ["b2"])
    _count_cell(client, rid2, "c4", [])
    r = client.post(f"/stocktake/rounds/{rid2}/seal")
    assert r.status_code == 200
    report = r.json()
    assert report["discrepancies"]["checked_out_scanned"] == [
        {"bottle_id": "b1", "origin_cell": "c1", "scanned_cells": ["c2"]}
    ]
    assert report["approvable"] is False
    r = client.post(f"/stocktake/rounds/{rid2}/approve")
    assert r.status_code == 409


def test_claim_and_return_force_recount_of_involved_cells(client):
    """领用或归还后，涉及格已开启的清单须重数，其他格可继续使用。"""
    setup(client)
    rid = _start_round(client)
    _count_cell(client, rid, "c1", ["b1", "b4"])
    _count_cell(client, rid, "c2", ["b3"])
    o = _create_order(client, [["A"]])
    _claim(client, o["id"], "C1")  # b1 离开 c1
    outline = client.get(f"/stocktake/rounds/{rid}").json()
    states = {c["cell_id"]: c["state"] for c in outline["cells"]}
    assert states["c1"] == "stale"       # 涉及格须重数
    assert states["c2"] == "submitted"   # 其他格继续有效
    # 重数 c1（实物只剩 b4），随后归还 b1，c1 再次变动须重数。
    _count_cell(client, rid, "c1", ["b4"])
    _return(client, o["id"], "RT-1", ["b1"])
    outline = client.get(f"/stocktake/rounds/{rid}").json()
    c1 = next(c for c in outline["cells"] if c["cell_id"] == "c1")
    assert c1["needs_recount"] is True
    # 重数后封存成功。
    _count_cell(client, rid, "c1", ["b1", "b4"])
    _count_cell(client, rid, "c3", ["b2"])
    _count_cell(client, rid, "c4", [])
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200 and r.json()["approvable"] is True


def test_approve_correction_respects_return_reservation(client):
    """按盘点结论更正账面时，归还保留仍占用容量：更正后非法则拒绝。"""
    payload = scenario_payload(
        bottles=[{"id": "b1", "category": "A", "volume": 2},
                 {"id": "b2", "category": "C", "volume": 3},
                 {"id": "b3", "category": "D", "volume": 1}],
        cells=[{"id": "c1", "capacity": 4}, {"id": "c2", "capacity": 5},
               {"id": "c3", "capacity": 2}, {"id": "c4", "capacity": 2, "is_transit": True}],
        trays=[],
        incompatible_pairs=[],
        initial_placement={"b1": "c1", "b2": "c2", "b3": "c3"},
    )
    setup(client, **payload)
    o = _create_order(client, [["A"]])
    _claim(client, o["id"], "C1")  # b1(2) 出柜，c1 保留 2
    # 盲盘把 b2(3) 错格扫入 c1：更正后 c1 = 保留2 + b2(3) = 5 > 容量 4。
    rid = _start_round(client)
    _count_cell(client, rid, "c1", ["b2"])
    _count_cell(client, rid, "c2", [])
    _count_cell(client, rid, "c3", ["b3"])
    _count_cell(client, rid, "c4", [])
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200 and r.json()["approvable"] is True
    r = client.post(f"/stocktake/rounds/{rid}/approve")
    assert r.status_code == 409 and "不满足当前规则" in r.json()["error"]["message"]
    # 账面保持原样，归还保留未丢失。
    assert "b2" in _cell(client, "c2")["settled_bottles"]
    assert _cell(client, "c1")["return_reserved_bottles"] == ["b1"]


# ---------------------------------------------------------------- 重建 / 重启 / 并发

def test_rebuild_blocked_by_pending_orders_and_out_bottles(client):
    setup(client)
    o1 = _create_order(client, [["A"]])
    # 待领单阻止重建。
    r = client.post("/scenario", json=scenario_payload())
    assert r.status_code == 409 and "待领" in r.json()["error"]["message"]
    # 领用后（未归还）仍阻止重建。
    _claim(client, o1["id"], "C1")
    r = client.post("/scenario", json=scenario_payload())
    assert r.status_code == 409 and "归还" in r.json()["error"]["message"]
    # 再开一张待领单：两类原因都在。
    _create_order(client, [["B"]])
    r = client.post("/scenario", json=scenario_payload())
    assert r.status_code == 409
    # 归还 + 取消后允许重建。
    _return(client, o1["id"], "RT-1", ["b1"])
    o2 = client.get("/kit-orders", params={"status": "pending"}).json()[0]
    client.post(f"/kit-orders/{o2['id']}/cancel")
    r = client.post("/scenario", json=scenario_payload())
    assert r.status_code == 201


def test_kit_state_and_receipts_survive_restart(client):
    setup(client)
    o1 = _create_order(client, [["A", "C"], ["B", "C"]])
    r1 = _claim(client, o1["id"], "C1")
    b1 = _return(client, o1["id"], "RT-1", ["b1"])

    # 模拟重启：丢弃连接，从同一数据库文件恢复。
    database.get_conn().close()
    database._conn = None  # noqa: SLF001
    new_client = TestClient(app)

    # 单据状态与发放/归还回执仍可查。
    d = new_client.get(f"/kit-orders/{o1['id']}").json()
    assert d["status"] == "claimed" and d["outstanding_bottles"] == ["b2"]
    # 重复领用返回同一次发放结果。
    assert new_client.post(f"/kit-orders/{o1['id']}/claim", json={"request_no": "C1"}).json() == r1
    # 同请求号同集合归还返回原结果；同号不同集合拒绝。
    replay = new_client.post(f"/kit-orders/{o1['id']}/returns",
                             json={"request_no": "RT-1", "bottles": ["b1"]})
    assert replay.status_code == 200 and replay.json()["batch_id"] == b1["batch_id"]
    assert new_client.post(f"/kit-orders/{o1['id']}/returns",
                           json={"request_no": "RT-1", "bottles": ["b2"]}).status_code == 409
    # 归还保留仍在约束：c3（b2 原格）不可封闭。
    assert new_client.patch("/cells/c3", json={"closed": True}).status_code == 409


def test_concurrent_claims_never_double_issue(client):
    """并发领用：同一只瓶不会被重复领出，已接受的预订始终可兑现。"""
    payload = scenario_payload(
        bottles=[{"id": "b1", "category": "A", "volume": 1},
                 {"id": "b2", "category": "C", "volume": 1},
                 {"id": "b3", "category": "B", "volume": 1}],
        initial_placement={"b1": "c1", "b2": "c2", "b3": "c3"},
        incompatible_pairs=[],
    )
    setup(client, **payload)
    o1 = _create_order(client, [["A", "C"]])
    o2 = _create_order(client, [["C"]])
    o3 = _create_order(client, [["B"]])

    def claim(order_id, req):
        return client.post(f"/kit-orders/{order_id}/claim", json={"request_no": req})

    tasks = [(o1["id"], "C1")] * 4 + [(o2["id"], "C2")] * 4 + [(o3["id"], "C3")] * 4
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda t: claim(*t), tasks))
    ok = [r.json() for r in results if r.status_code == 200]
    assert len(ok) == 12  # 三单各 4 次重复请求都拿到同一次发放结果
    per_order = {}
    for body in ok:
        per_order.setdefault(body["order_id"], set()).add(
            tuple((i["item_no"], i["bottle_id"]) for i in body["issued"])
        )
    assert all(len(v) == 1 for v in per_order.values())  # 同单结果一致
    first_results = [next(x for x in ok if x["order_id"] == oid) for oid in per_order]
    all_issued = [i["bottle_id"] for body in first_results for i in body["issued"]]
    assert len(all_issued) == len(set(all_issued)) == 3  # 无重复领出
    # 归还保留完整：三只瓶的原格都有保留。
    layout = client.get("/layout").json()
    reserved = [b for c in layout["cells"] for b in c["return_reserved_bottles"]]
    assert sorted(reserved) == sorted(all_issued)

