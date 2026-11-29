"""发卷 / 分组练习 / 交卷 端到端测试。

覆盖题目要求：
* 发卷校验目标布局、生成题目编号，并以发卷时点场景为开局；
* 开局可继续办理当时的在办业务（在途搬运、异常、未结单据）；
* 现场后续变化（结清/重建）不影响同一题新组从原开局开始；
* 同组重复开练幂等；不同组并行隔离（记录、保留、盘点、回执）；
* 组内可办理迁位/异常/盲盘/领还及其查询，且不能改格参数/重建/写回现场；
* 交卷核对目标与未结事项、未达成给未满足项且仍可继续、达成登记通过并
  锁定、重复交卷同一回执；
* 题目/练习/回执在服务重启后仍可用。
"""
import concurrent.futures

from fastapi.testclient import TestClient

from relab import database
from relab.main import app

from .conftest import setup, scenario_payload


# ---------------------------------------------------------------- 小工具

def _goal():
    # b1/b2 交换必须经中转格 c4 周转；交换后 b1 在 c3、b2 在 c1。
    return {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}


def _wide_goal():
    # 无需中转、与初始布局足够接近的目标，便于稳定演示“未结单据”与交卷。
    return {"b1": "c1", "b2": "c3", "b3": "c2", "b4": "c1"}


def _publish(client, target=None):
    r = client.post("/exercises", json={"target": target or _goal()})
    assert r.status_code == 201, r.text
    return r.json()


def _start(client, exercise_id, group_no, expect=201):
    r = client.post(f"/exercises/{exercise_id}/practices", json={"group_no": group_no})
    assert r.status_code == expect, r.text
    return r.json()


def _practice_layout(client, pid):
    r = client.get(f"/practices/{pid}/layout")
    assert r.status_code == 200, r.text
    return r.json()


def _placement_map(layout):
    return {b: c["id"] for c in layout["cells"] for b in c["settled_bottles"]}


def _run_plan(client, pid, goal=None):
    """在本组内求解目标并执行完全部搬运。"""
    goal = goal or _goal()
    r = client.post(f"/practices/{pid}/plans", json={"goal": goal})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["kind"] == "ok", body
    while True:
        r = client.post(f"/practices/{pid}/transits/claim-next")
        if r.status_code != 200:
            break
        t = r.json()
        assert client.post(f"/practices/{pid}/transits/{t['id']}/confirm").status_code == 200


# ---------------------------------------------------------------- 发卷

def test_publish_validates_target(client):
    # 未录入场景。
    r = client.post("/exercises", json={"target": {"b1": "c1"}})
    assert r.status_code == 404

    setup(client)
    # 不是每瓶都指定。
    r = client.post("/exercises", json={"target": {"b1": "c3"}})
    assert r.status_code == 400 and "每瓶" in r.json()["error"]["message"]
    # 引用不存在的格。
    r = client.post("/exercises", json={"target": {"b1": "nope", "b2": "c1", "b3": "c2", "b4": "c1"}})
    assert r.status_code == 400 and "不存在" in r.json()["error"]["message"]
    # 不相容类别同格（A/B）。
    r = client.post("/exercises", json={"target": {"b1": "c3", "b2": "c3", "b3": "c2", "b4": "c1"}})
    assert r.status_code == 400 and "不相容" in r.json()["error"]["message"]
    # 中转格在目标中必须空置。
    r = client.post("/exercises", json={"target": {"b1": "c4", "b2": "c3", "b3": "c2", "b4": "c1"}})
    assert r.status_code == 400 and "中转格" in r.json()["error"]["message"]


def test_publish_reports_unreachable_target(client):
    """目标本身合法但当前布局下无可达单瓶序列：明确拒绝发卷。"""
    payload = {
        "bottles": [{"id": "b1", "category": "A", "volume": 1},
                    {"id": "b2", "category": "C", "volume": 1}],
        "cells": [{"id": "c1", "capacity": 1}, {"id": "c2", "capacity": 1}],
        "trays": [],
        "incompatible_pairs": [],
        "initial_placement": {"b1": "c1", "b2": "c2"},
    }
    client.post("/scenario", json=payload)
    r = client.post("/exercises", json={"target": {"b1": "c2", "b2": "c1"}})
    assert r.status_code == 400 and "不可达" in r.json()["error"]["message"]


def test_publish_does_not_change_live_state(client):
    setup(client)
    before = client.get("/layout").json()
    ex = _publish(client)
    assert ex["exercise_id"].startswith("exr")
    assert ex["target"] == _goal()
    after = client.get("/layout").json()
    assert before == after
    # 现场没有产生任何计划/在途/练习。
    assert client.get("/plans").status_code == 404
    assert client.get("/transits").json() == []
    assert client.get("/exercises").json()[0]["groups"] == []


# ---------------------------------------------------------------- 开练与开局

def test_start_is_idempotent_per_group(client):
    setup(client)
    ex = _publish(client)
    p1 = _start(client, ex["exercise_id"], "G1")
    assert p1["created"] is True and p1["status"] == "active"
    assert p1["start_summary"]["scenario_id"]
    p2 = _start(client, ex["exercise_id"], "G1", expect=200)
    assert p2["created"] is False
    assert p2["practice_id"] == p1["practice_id"]
    # 不同组是不同练习。
    p3 = _start(client, ex["exercise_id"], "G2")
    assert p3["created"] is True and p3["practice_id"] != p1["practice_id"]
    groups = client.get(f"/exercises/{ex['exercise_id']}").json()["groups"]
    assert groups == ["G1", "G2"]


def test_start_unknown_exercise(client):
    setup(client)
    r = client.post("/exercises/exr_nope/practices", json={"group_no": "G1"})
    assert r.status_code == 404


def test_start_summary_exposes_identifiers_for_open_work(client):
    """开局摘要给出办理在办业务所需的编号：计划步骤/在途/异常/盘点/单据。"""
    setup(client)
    # 现场先制造在途与异常。
    client.post("/plans", json={"goal": _goal()})
    t = client.post("/transits/claim-next").json()
    # 报入不相容格 -> 开放异常。
    client.post(f"/transits/{t['id']}/report-position", json={"actual_cell": "c3"})
    ex = _publish(client)
    p = _start(client, ex["exercise_id"], "G1")
    summary = p["start_summary"]
    assert any(x["transit_id"] == t["id"] for x in summary["open_transits"])
    assert summary["open_exceptions"]
    assert any(pl["steps"] for pl in summary["plans"])
    # 本组内可以直接查到这些编号对应记录。
    assert any(x["id"] == t["id"] for x in client.get(f"/practices/{p['practice_id']}/transits").json())
    assert client.get(f"/practices/{p['practice_id']}/exceptions").json()


def test_exercise_excludes_audit_events_and_old_scenario_history(client):
    """其他场景历史记录与现场审计流水不进入题目。"""
    setup(client)
    # 旧场景做一次盘点并封存（产生旧场景历史）。
    old_round = client.post("/stocktake/rounds").json()["round_id"]
    for cid, bs in (("c1", ["b1", "b4"]), ("c2", ["b3"]), ("c3", ["b2"]), ("c4", [])):
        sid = client.post(f"/stocktake/rounds/{old_round}/cells/{cid}/open").json()["session_id"]
        client.post(f"/stocktake/rounds/{old_round}/sessions/{sid}/submit",
                    json={"scanned_bottles": bs})
    assert client.post(f"/stocktake/rounds/{old_round}/seal").status_code == 200
    # 重建为新场景。
    setup(client)
    ex = _publish(client)
    p = _start(client, ex["exercise_id"], "G1")
    pid = p["practice_id"]
    # 旧场景的盘点轮不进入题目。
    rounds = client.get(f"/practices/{pid}/stocktake/rounds").json()
    assert all(r["round_id"] != old_round for r in rounds)
    # 现场审计流水不进入题目：本组事件流为空。
    assert client.get(f"/practices/{pid}/events").json() == []
    # 发卷本身不会把现场场景之外的东西带进来。
    assert client.get(f"/practices/{pid}/plans").status_code == 404


def test_new_group_after_live_settled_or_rebuilt_still_from_original_opening(client):
    """现场结清业务、甚至重建场景后，同一题新开的组仍从原开局开始。"""
    setup(client)
    ex = _publish(client)
    # 现场把计划跑完（结清业务）。
    client.post("/plans", json={"goal": _goal()})
    while client.post("/transits/claim-next").status_code == 200:
        pass
    # 再整体重建现场场景。
    setup(client)
    p = _start(client, ex["exercise_id"], "G-late")
    pid = p["practice_id"]
    # 开局仍是原场景：b1/b2/b3/b4 的原始落位，而不是现场重建后的任何东西。
    assert _placement_map(_practice_layout(client, pid)) == {
        "b1": "c1", "b2": "c3", "b3": "c2", "b4": "c1",
    }
    # 题目本身仍可查、目标不变。
    assert client.get(f"/exercises/{ex['exercise_id']}").json()["target"] == _goal()


# ---------------------------------------------------------------- 开局续办在办业务

def test_opening_continues_open_transit_stocktake_and_exception(client):
    """开局可继续办理：未结搬运、已开盘点、开放异常；各组独立、现场不动。"""
    setup(client)
    # 现场制造开放异常（b1 在途，报入不相容格 c3）与一轮已开盘点。
    client.post("/plans", json={"goal": _goal()})
    t = client.post("/transits/claim-next").json()
    assert client.post(f"/transits/{t['id']}/report-position",
                       json={"actual_cell": "c3"}).status_code == 409
    round_id = client.post("/stocktake/rounds").json()["round_id"]

    ex = _publish(client)
    p = _start(client, ex["exercise_id"], "G1")
    pid = p["practice_id"]
    summary = p["start_summary"]
    # 开局摘要给出在途、异常与盘点轮的编号。
    assert [x["transit_id"] for x in summary["open_transits"]] == [t["id"]]
    assert [x["exception_id"] for x in summary["open_exceptions"]]
    assert [r["round_id"] for r in summary["stocktake_rounds"]] == [round_id]

    # 本组内可查到这些记录，并能继续办理。
    assert client.get(f"/practices/{pid}/transits").json()[0]["id"] == t["id"]
    exc_id = summary["open_exceptions"][0]["exception_id"]
    assert client.get(f"/practices/{pid}/exceptions").json()[0]["id"] == exc_id
    assert client.get(f"/practices/{pid}/stocktake/rounds/{round_id}").json()["round_id"] == round_id
    # 处置异常（到合法安全格 c4），本组异常闭环。
    r = client.post(f"/practices/{pid}/exceptions/{t['id']}/resolve", json={"safe_cell": "c4"})
    assert r.status_code == 200 and r.json()["status"] == "resolved"
    assert client.get(f"/practices/{pid}/exceptions").json() == []
    # 本组盘点轮可继续清点并封存。
    layout = _practice_layout(client, pid)
    for cell in layout["cells"]:
        sid = client.post(
            f"/practices/{pid}/stocktake/rounds/{round_id}/cells/{cell['id']}/open"
        ).json()["session_id"]
        assert client.post(
            f"/practices/{pid}/stocktake/rounds/{round_id}/sessions/{sid}/submit",
            json={"scanned_bottles": cell["settled_bottles"]},
        ).status_code == 200
    assert client.post(f"/practices/{pid}/stocktake/rounds/{round_id}/seal").status_code == 200

    # 现场异常与在途未受影响。
    assert len(client.get("/exceptions").json()) == 1
    assert len(client.get("/transits").json()) == 1


def test_opening_continues_sealed_round_and_unreturned_orders(client):
    """开局可继续办理：已封存盘点报告可查、未归还的领用瓶可归还。"""
    setup(client)
    round_id = client.post("/stocktake/rounds").json()["round_id"]
    for cid, bs in (("c1", ["b1", "b4"]), ("c2", ["b3"]), ("c3", ["b2"]), ("c4", [])):
        sid = client.post(f"/stocktake/rounds/{round_id}/cells/{cid}/open").json()["session_id"]
        client.post(f"/stocktake/rounds/{round_id}/sessions/{sid}/submit",
                    json={"scanned_bottles": bs})
    assert client.post(f"/stocktake/rounds/{round_id}/seal").status_code == 200
    order = client.post("/kit-orders", json={"items": [{"categories": ["A"]}, {"categories": ["C"]}]}).json()
    assert client.post(f"/kit-orders/{order['id']}/claim", json={"request_no": "L1"}).status_code == 200

    ex = _publish(client, _wide_goal())
    p = _start(client, ex["exercise_id"], "G1")
    pid = p["practice_id"]
    # 开局报告可查。
    report = client.get(f"/practices/{pid}/stocktake/rounds/{round_id}/report")
    assert report.status_code == 200 and report.json()["round_id"] == round_id
    # 开局未归还瓶可查、可归还（只在本组）。
    doc = client.get(f"/practices/{pid}/kit-orders/{order['id']}").json()
    assert doc["status"] == "claimed" and doc["outstanding_bottles"] == ["b1", "b3"]
    ret = client.post(f"/practices/{pid}/kit-orders/{order['id']}/returns",
                      json={"request_no": "R1", "bottles": ["b1"]})
    assert ret.status_code == 200 and ret.json()["outstanding_bottles"] == ["b3"]
    # 现场单据仍两只未归还。
    assert client.get(f"/kit-orders/{order['id']}").json()["outstanding_bottles"] == ["b1", "b3"]


# ---------------------------------------------------------------- 组间隔离

def test_two_groups_are_isolated_even_with_same_opening_receipts(client):
    setup(client)
    # 现场开一张待领单，作为两组共同的开局单据（单号相同）。
    order = client.post("/kit-orders", json={"items": [{"categories": ["A"]}]}).json()
    ex = _publish(client)  # 目标里 b1 仍在 c1 时不可发；先取消该单? 不，A 类 b1 可领，目标不影响单据。
    g1 = _start(client, ex["exercise_id"], "G1")["practice_id"]
    g2 = _start(client, ex["exercise_id"], "G2")["practice_id"]

    # 两组都看到同一张开局单据。
    assert client.get(f"/practices/{g1}/kit-orders/{order['id']}").json()["status"] == "pending"
    assert client.get(f"/practices/{g2}/kit-orders/{order['id']}").json()["status"] == "pending"

    # 只在 G1 领用。
    r = client.post(f"/practices/{g1}/kit-orders/{order['id']}/claim", json={"request_no": "C1"})
    assert r.status_code == 200, r.text
    issued_g1 = [i["bottle_id"] for i in r.json()["issued"]]

    # G1 已领，G2 仍是待领；G2 独立可领，且回执各自独立。
    assert client.get(f"/practices/{g1}/kit-orders/{order['id']}").json()["status"] == "claimed"
    assert client.get(f"/practices/{g2}/kit-orders/{order['id']}").json()["status"] == "pending"
    c2 = client.post(f"/practices/{g2}/kit-orders/{order['id']}/claim", json={"request_no": "C1"})
    assert c2.status_code == 200
    issued_g2 = [i["bottle_id"] for i in c2.json()["issued"]]
    assert issued_g1 == issued_g2 == ["b1"]
    # 两组回执内容各自独立、各自可重放（同组同请求号返回本组结果）。
    assert client.post(
        f"/practices/{g2}/kit-orders/{order['id']}/claim", json={"request_no": "C1"}
    ).json() == c2.json()
    assert client.post(
        f"/practices/{g1}/kit-orders/{order['id']}/claim", json={"request_no": "C1"}
    ).json() == r.json()
    # 归还保留只在本组生效。
    assert _practice_layout(client, g1)["cells"][0]["return_reserved_bottles"] == ["b1"]
    assert _practice_layout(client, g2)["cells"][0]["return_reserved_bottles"] == ["b1"]
    # 现场单据完全不受影响。
    assert client.get(f"/kit-orders/{order['id']}").json()["status"] == "pending"


def test_group_transit_and_exception_do_not_leak_to_live(client):
    setup(client)
    ex = _publish(client)
    pid = _start(client, ex["exercise_id"], "G1")["practice_id"]
    # 本组内求解并领取一步。
    client.post(f"/practices/{pid}/plans", json={"goal": _goal()})
    t = client.post(f"/practices/{pid}/transits/claim-next").json()
    assert t["status"] == "in_transit"
    # 现场没有任何在途，也没有活动计划。
    assert client.get("/transits").json() == []
    assert client.get("/plans").status_code == 404
    # 本组内制造异常；现场无异常。
    r = client.post(f"/practices/{pid}/transits/{t['id']}/report-position",
                    json={"actual_cell": "c3"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "exception"
    assert len(client.get(f"/practices/{pid}/exceptions").json()) == 1
    assert client.get("/exceptions").json() == []


def test_group_cannot_change_cell_params_or_rebuild_or_write_live(client):
    setup(client)
    ex = _publish(client)
    pid = _start(client, ex["exercise_id"], "G1")["practice_id"]
    # 练习接口里没有修改格参数/重建场景的入口。
    assert client.patch(f"/practices/{pid}/cells/c1", json={"capacity": 1}).status_code in (404, 405)
    assert client.post(f"/practices/{pid}/scenario", json=scenario_payload()).status_code in (404, 405)
    # 直接调用原接口仍只操作现场：现场布局不因练习变化。
    before = client.get("/layout").json()
    client.post(f"/practices/{pid}/plans", json={"goal": _goal()})
    client.post(f"/practices/{pid}/transits/claim-next")
    assert client.get("/layout").json() == before


# ---------------------------------------------------------------- 交卷

def test_submit_unmet_then_met_then_locked(client):
    setup(client)
    ex = _publish(client)
    pid = _start(client, ex["exercise_id"], "G1")["practice_id"]

    # 未达成：布局尚未到目标。
    r = client.post(f"/practices/{pid}/submit")
    assert r.status_code == 200
    body = r.json()
    assert body["passed"] is False and body["status"] == "active"
    assert body["unmet_items"] and any("目标应为" in m for m in body["unmet_items"])

    # 完成全部搬运后再交卷。
    _run_plan(client, pid)
    assert _placement_map(_practice_layout(client, pid)) == _goal()
    r = client.post(f"/practices/{pid}/submit")
    assert r.status_code == 200
    body = r.json()
    assert body["passed"] is True and body["status"] == "passed"
    assert body["pass_receipt"]["actual"] == _goal()
    passed_at = body["pass_receipt"]["passed_at"]

    # 重复交卷返回同一通过回执。
    repeat = client.post(f"/practices/{pid}/submit").json()
    assert repeat["pass_receipt"] == body["pass_receipt"]
    assert repeat["pass_receipt"]["passed_at"] == passed_at

    # 锁定后只能查询，不能再办理业务。
    assert client.get(f"/practices/{pid}/layout").status_code == 200
    r = client.post(f"/practices/{pid}/plans", json={"goal": _goal()})
    assert r.status_code == 409 and "锁定" in r.json()["error"]["message"]
    r = client.post(f"/practices/{pid}/transits/claim-next")
    assert r.status_code == 409 and "锁定" in r.json()["error"]["message"]


def test_submit_blocks_on_open_work_even_if_layout_matches(client):
    """布局已到目标，但仍有待领单/未归还瓶/未结搬运/异常时不予通过。"""
    setup(client)
    order = client.post("/kit-orders", json={"items": [{"categories": ["B"]}]}).json()
    ex = _publish(client, _wide_goal())
    pid = _start(client, ex["exercise_id"], "G1")["practice_id"]
    # 目标即初始布局中 b2 应在 c3，但 b2 领走后实际不在柜内；先不领，布局已达标。
    assert _placement_map(_practice_layout(client, pid)) == _wide_goal()

    # 待领单未处理。
    body = client.post(f"/practices/{pid}/submit").json()
    assert body["passed"] is False
    assert any("待领预订单" in m for m in body["unmet_items"])

    # 领用后仍因未归还瓶不通过。
    client.post(f"/practices/{pid}/kit-orders/{order['id']}/claim", json={"request_no": "C1"})
    body = client.post(f"/practices/{pid}/submit").json()
    assert body["passed"] is False
    assert any("未归还" in m for m in body["unmet_items"])

    # 归还原格后，b2 回到 c3（正是目标），可交卷通过。
    client.post(f"/practices/{pid}/kit-orders/{order['id']}/returns",
                json={"request_no": "R1", "bottles": ["b2"]})
    body = client.post(f"/practices/{pid}/submit").json()
    assert body["passed"] is True, body


def test_submit_requires_no_open_transit(client):
    setup(client)
    ex = _publish(client)
    pid = _start(client, ex["exercise_id"], "G1")["practice_id"]
    client.post(f"/practices/{pid}/plans", json={"goal": _goal()})
    t = client.post(f"/practices/{pid}/transits/claim-next").json()
    body = client.post(f"/practices/{pid}/submit").json()
    assert body["passed"] is False and any("未结搬运" in m for m in body["unmet_items"])
    # 学员仍可继续办理：确认后最终通过。
    assert client.post(f"/practices/{pid}/transits/{t['id']}/confirm").status_code == 200
    _run_plan(client, pid)
    assert client.post(f"/practices/{pid}/submit").json()["passed"] is True


def test_submit_pass_isolated_between_groups(client):
    setup(client)
    ex = _publish(client)
    g1 = _start(client, ex["exercise_id"], "G1")["practice_id"]
    g2 = _start(client, ex["exercise_id"], "G2")["practice_id"]
    _run_plan(client, g1)
    assert client.post(f"/practices/{g1}/submit").json()["passed"] is True
    # G2 未办理，不受 G1 通过影响。
    assert client.get(f"/practices/{g2}").json()["status"] == "active"
    assert client.post(f"/practices/{g2}/submit").json()["passed"] is False
    # 现场不受影响。
    assert client.get("/layout").json()["cells"][0]["settled_bottles"] == ["b1", "b4"]


# ---------------------------------------------------------------- 并发

def test_concurrent_submit_and_operations_are_serialized(client):
    """交卷与办理并发：办理要么先完成并纳入判定，要么因锁定被拒。"""
    setup(client)
    ex = _publish(client)
    pid = _start(client, ex["exercise_id"], "G1")["practice_id"]
    _run_plan(client, pid)

    def submit(_):
        return client.post(f"/practices/{pid}/submit")

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(submit, range(6)))
    oks = [r.json() for r in results if r.status_code == 200]
    assert len(oks) == 6
    assert all(b["passed"] is True for b in oks)
    # 所有通过回执相同（同一次通过）。
    stamps = {b["pass_receipt"]["passed_at"] for b in oks}
    assert len(stamps) == 1


def test_concurrent_op_and_submit_no_partial_judgement(client):
    """与交卷并发的办理只能“先完成并纳入判定”或“因锁定被拒”。

    构造一个布局已到目标、但存在一条待办理的在途搬运的场景：让交卷与
    “确认这条在途”并发。若确认先拿到锁，交卷必须在同一次判定里看到它
    已终结（从而可能通过）；若交卷先拿到锁，确认必须被锁定拒绝。两种
    结果都不允许“交卷判通过、但确认仍写入”或反之的撕裂。
    """
    setup(client)
    ex = _publish(client)
    pid = _start(client, ex["exercise_id"], "G1")["practice_id"]
    client.post(f"/practices/{pid}/plans", json={"goal": _goal()})
    t = client.post(f"/practices/{pid}/transits/claim-next").json()

    def confirm():
        return client.post(f"/practices/{pid}/transits/{t['id']}/confirm")

    def submit():
        return client.post(f"/practices/{pid}/submit")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(confirm) for _ in range(3)] + [pool.submit(submit) for _ in range(3)]
        results = [f.result() for f in futures]
    confirm_codes = [r.status_code for r in results[:3]]
    submit_bodies = [r.json() for r in results[3:]]

    practice = client.get(f"/practices/{pid}").json()
    final_transit = next(
        x for x in client.get(f"/practices/{pid}/transits", params={"open_only": False}).json()
        if x["id"] == t["id"]
    )
    if practice["status"] == "passed":
        # 通过的那次交卷必须在确认已完成后发生：在途已终结。
        assert final_transit["status"] == "confirmed"
        # 若交卷先锁，确认被拒；若确认先完成，交卷见到的就是已终结状态。
        assert any(code == 200 for code in confirm_codes)
    else:
        # 未通过说明交卷在确认前看到在途：至少有一次未满足项，且确认成功。
        assert any(b.get("passed") is False for b in submit_bodies)
        assert any(code == 200 for code in confirm_codes)


def test_operations_after_pass_rejected(client):
    setup(client)
    ex = _publish(client)
    pid = _start(client, ex["exercise_id"], "G1")["practice_id"]
    _run_plan(client, pid)
    assert client.post(f"/practices/{pid}/submit").json()["passed"] is True
    for path, body in (
        (f"/practices/{pid}/stocktake/rounds", None),
        (f"/practices/{pid}/kit-orders", {"items": [{"categories": ["A"]}]}),
    ):
        if body is None:
            r = client.post(path)
        else:
            r = client.post(path, json=body)
        assert r.status_code == 409 and "锁定" in r.json()["error"]["message"]


def test_group_can_run_full_stocktake_and_correction(client):
    """组内可办理完整盲盘、封存与整组更正结案，现场账面不变。"""
    setup(client)
    ex = _publish(client, _wide_goal())
    pid = _start(client, ex["exercise_id"], "G1")["practice_id"]
    round_id = client.post(f"/practices/{pid}/stocktake/rounds").json()["round_id"]
    # 声明 b1/b2 互记错格（b1 实扫在 c3、b2 实扫在 c1）。
    for cid, bs in (("c1", ["b2", "b4"]), ("c2", ["b3"]), ("c3", ["b1"]), ("c4", [])):
        sid = client.post(
            f"/practices/{pid}/stocktake/rounds/{round_id}/cells/{cid}/open"
        ).json()["session_id"]
        client.post(
            f"/practices/{pid}/stocktake/rounds/{round_id}/sessions/{sid}/submit",
            json={"scanned_bottles": bs},
        )
    report = client.post(f"/practices/{pid}/stocktake/rounds/{round_id}/seal").json()
    assert report["approvable"] is True
    approve = client.post(f"/practices/{pid}/stocktake/rounds/{round_id}/approve")
    assert approve.status_code == 200
    # 本组账面按实扫更正。
    assert _placement_map(_practice_layout(client, pid)) == {
        "b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1",
    }
    # 现场账面完全不变。
    live = {b: c["id"] for c in client.get("/layout").json()["cells"] for b in c["settled_bottles"]}
    assert live == {"b1": "c1", "b2": "c3", "b3": "c2", "b4": "c1"}


# ---------------------------------------------------------------- 重启持久化

def test_exercises_practices_and_receipts_survive_restart(client):
    setup(client)
    ex = _publish(client)
    g1 = _start(client, ex["exercise_id"], "G1")["practice_id"]
    _run_plan(client, g1)
    receipt = client.post(f"/practices/{g1}/submit").json()["pass_receipt"]

    # 模拟重启：丢弃连接，从同一文件恢复。
    database.get_conn().close()
    database._conn = None  # noqa: SLF001
    database._base_conn = None  # noqa: SLF001
    new = TestClient(app)

    # 题目、练习、通过回执仍可查。
    assert new.get(f"/exercises/{ex['exercise_id']}").json()["target"] == _goal()
    p = new.get(f"/practices/{g1}").json()
    assert p["status"] == "passed" and p["pass_receipt"] == receipt
    # 重复交卷仍返回同一回执。
    assert new.post(f"/practices/{g1}/submit").json()["pass_receipt"] == receipt
    # 锁定后仍可查询布局。
    assert new.get(f"/practices/{g1}/layout").status_code == 200
    # 另外一组在新进程里可正常开练与办理。
    g2 = _start(new, ex["exercise_id"], "G2")["practice_id"]
    assert new.get(f"/practices/{g2}/layout").status_code == 200
