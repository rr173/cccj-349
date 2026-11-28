"""盘点（逐格盲盘/封存/整组更正结案）端到端测试。"""
from fastapi.testclient import TestClient

from relab import database
from relab.main import app

from .conftest import setup, scenario_payload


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


def _count_all(client, round_id, lists: dict[str, list[str]]):
    for cid, bottles in lists.items():
        _count_cell(client, round_id, cid, bottles)


def _book_map(client):
    layout = client.get("/layout").json()
    out = {}
    for c in layout["cells"]:
        for b in c["settled_bottles"]:
            out[b] = c["id"]
    return out


def test_blind_count_does_not_reveal_expected_bottles(client):
    setup(client)
    rid = _start_round(client)
    r = client.post(f"/stocktake/rounds/{rid}/cells/c1/open")
    assert r.status_code == 201
    body = r.json()
    # 开启清点只回会话信息，不回应有瓶号。
    assert "expected" not in body and body["scanned_bottles"] == []
    outline = client.get(f"/stocktake/rounds/{rid}").json()
    c1 = next(c for c in outline["cells"] if c["cell_id"] == "c1")
    assert c1 == {
        "cell_id": "c1", "state": "open", "scanned_bottles": [],
        "needs_recount": False, "session_id": c1["session_id"],
        "baseline_version": 0, "submitted": False,
        "opened_at": c1["opened_at"], "submitted_at": None,
    }


def test_empty_list_is_a_valid_submission(client):
    setup(client)
    rid = _start_round(client)
    # c4 是中转格，初始为空，交空清单。
    res = _count_cell(client, rid, "c4", [])
    assert res["submitted"] is True and res["scanned_bottles"] == []
    outline = client.get(f"/stocktake/rounds/{rid}").json()
    c4 = next(c for c in outline["cells"] if c["cell_id"] == "c4")
    assert c4["state"] == "submitted"


def test_reservation_is_not_physical_in_blind_count(client):
    """目的保留不算实物：在途瓶只出现在 reserved_bottles，盲盘清单可不扫它。"""
    setup(client)
    client.post("/plans", json={"goal": {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}})
    t = client.post("/transits/claim-next").json()
    rid = _start_round(client)
    layout = client.get("/layout").json()
    # 严格按“已落位瓶”逐格扫，保留格的在途瓶不作为实物扫入。
    for c in layout["cells"]:
        _count_cell(client, rid, c["id"], c["settled_bottles"])
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200
    d = r.json()["discrepancies"]
    # 在途瓶既不算缺失，也不算在途被扫到。
    assert d["in_transit_scanned"] == []
    assert all(x.get("bottle_id") != t["bottle_id"] for x in d["registered_not_scanned"])
    assert r.json()["book_snapshot"]["transit_reservations"] == [
        {"bottle_id": t["bottle_id"], "cell_id": t["reserved_cell"]}
    ]


def test_registered_not_scanned_classification(client):
    """登记在格却未扫到：在途瓶未扫到不算缺失，只有已落位瓶算。"""
    setup(client)
    rid = _start_round(client)
    # 领取 b1 形成在途；其余瓶按账面全盘，但 c1 的 b4 故意漏扫。
    client.post("/plans", json={"goal": {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}})
    t = client.post("/transits/claim-next").json()
    moving = t["bottle_id"]
    layout = client.get("/layout").json()
    for c in layout["cells"]:
        scanned = [b for b in c["settled_bottles"] if b != "b4"]
        _count_cell(client, rid, c["id"], scanned)
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200
    d = r.json()["discrepancies"]
    assert d["registered_not_scanned"] == [{"bottle_id": "b4", "book_cell": "c1"}]
    # 在途瓶未扫到不出现在任何差异类中。
    flat = [x for items in d.values() for x in items]
    assert all(x.get("bottle_id") != moving for x in flat)


def test_duplicate_bottle_in_list_rejected(client):
    setup(client)
    rid = _start_round(client)
    r = client.post(f"/stocktake/rounds/{rid}/cells/c1/open")
    sid = r.json()["session_id"]
    r = client.post(
        f"/stocktake/rounds/{rid}/sessions/{sid}/submit",
        json={"scanned_bottles": ["b1", "b1"]},
    )
    assert r.status_code == 400
    # 未登记瓶号不在提交时拦截：封存报告才归类（盲盘要如实记录扫到的号码）。
    r = client.post(
        f"/stocktake/rounds/{rid}/sessions/{sid}/submit",
        json={"scanned_bottles": ["nope"]},
    )
    assert r.status_code == 200 and r.json()["scanned_bottles"] == ["nope"]


def test_seal_reports_missing_cells_all_at_once(client):
    setup(client)
    rid = _start_round(client)
    _count_cell(client, rid, "c1", ["b1", "b4"])
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 409
    msg = r.json()["error"]["message"]
    # 一次给出所有缺单格。
    assert "未交清单格" in msg
    for cid in ("c2", "c3", "c4"):
        assert cid in msg


def test_lists_unaffected_by_relocation_are_kept(client):
    """迁位只 bump 实际涉及格：未受影响格的清单继续有效，不用重数。"""
    setup(client)
    rid = _start_round(client)
    # 先按账面全盘一遍。
    before = _book_map(client)
    by_cell: dict[str, list[str]] = {"c1": [], "c2": [], "c3": [], "c4": []}
    for b, c in before.items():
        by_cell[c].append(b)
    _count_all(client, rid, by_cell)

    # 办理一次迁位：领取第一步（求解器可能先经中转格）。来源格与保留格变动。
    client.post("/plans", json={"goal": {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}})
    t = client.post("/transits/claim-next").json()
    affected = {t["from_cell"], t["reserved_cell"]}
    untouched = {"c1", "c2", "c3", "c4"} - affected

    outline = client.get(f"/stocktake/rounds/{rid}").json()
    state = {c["cell_id"]: c["state"] for c in outline["cells"]}
    for cid in affected:
        assert state[cid] == "stale"
    for cid in untouched:
        assert state[cid] == "submitted"

    # 封存被拒，只点名叫受影响格重数。
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 409
    msg = r.json()["error"]["message"]
    assert "须重数格" in msg
    for cid in affected:
        assert cid in msg
    for cid in untouched:
        assert cid not in msg

    # 终结该搬运并只重数受影响格，未受影响清单原样保留即可封存。
    client.post(f"/transits/{t['id']}/confirm")
    layout = client.get("/layout").json()
    for cid in affected:
        cell = next(c for c in layout["cells"] if c["id"] == cid)
        _count_cell(client, rid, cid, cell["settled_bottles"])
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200, r.text
    report = r.json()
    assert report["approvable"] is True
    assert all(len(v) == 0 for v in report["discrepancies"].values())


def test_bottle_leaving_and_returning_still_invalidates(client):
    """瓶离开又回来：版本两次前进，基线落后仍须重数。"""
    setup(client)
    rid = _start_round(client)
    _count_cell(client, rid, "c1", ["b1", "b4"])
    client.post("/plans", json={"goal": {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}})
    t = client.post("/transits/claim-next").json()
    # 退回来源：瓶回到 c1，但 c1 已两次变动。
    r = client.post(f"/transits/{t['id']}/return", json={})
    assert r.status_code == 200
    outline = client.get(f"/stocktake/rounds/{rid}").json()
    c1 = next(c for c in outline["cells"] if c["cell_id"] == "c1")
    assert c1["needs_recount"] is True
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 409 and "c1" in r.json()["error"]["message"]


def test_stale_session_submission_then_reopen_keeps_latest(client):
    """同格重数：旧会话晚到的清单不能覆盖新会话。"""
    setup(client)
    rid = _start_round(client)
    r1 = client.post(f"/stocktake/rounds/{rid}/cells/c2/open")
    old_sid = r1.json()["session_id"]
    r2 = client.post(f"/stocktake/rounds/{rid}/cells/c2/open")
    new_sid = r2.json()["session_id"]
    assert old_sid != new_sid
    # 旧会话提交被拒。
    r = client.post(
        f"/stocktake/rounds/{rid}/sessions/{old_sid}/submit",
        json={"scanned_bottles": ["b3"]},
    )
    assert r.status_code == 409 and "拒绝覆盖" in r.json()["error"]["message"]
    # 新会话提交生效。
    r = client.post(
        f"/stocktake/rounds/{rid}/sessions/{new_sid}/submit",
        json={"scanned_bottles": ["b3"]},
    )
    assert r.status_code == 200 and r.json()["scanned_bottles"] == ["b3"]


def test_cell_parameter_change_forces_recount(client):
    setup(client)
    rid = _start_round(client)
    _count_cell(client, rid, "c1", ["b1", "b4"])
    r = client.patch("/cells/c1", json={"capacity": 4})
    assert r.status_code == 200
    outline = client.get(f"/stocktake/rounds/{rid}").json()
    assert next(c for c in outline["cells"] if c["cell_id"] == "c1")["needs_recount"] is True


def test_seal_classifies_all_discrepancy_kinds_and_open_exception(client):
    """一轮覆盖五类差异 + 开放搬运异常；在途瓶未扫到不算缺失。"""
    # 专用场景：b1(A)/b2(B) 不相容，b3(C)；b1 计划 c1->c3（c3 现有 b2(B)），
    # 报入 c3 确定性地产生开放异常。c4 为中转格。
    payload = {
        "bottles": [
            {"id": "b1", "category": "A", "volume": 1},
            {"id": "b2", "category": "B", "volume": 1},
            {"id": "b3", "category": "C", "volume": 1},
        ],
        "cells": [
            {"id": "c1", "capacity": 5},
            {"id": "c2", "capacity": 5},
            {"id": "c3", "capacity": 5},
            {"id": "c4", "capacity": 3, "is_transit": True},
        ],
        "trays": [],
        "incompatible_pairs": [["A", "B"]],
        "initial_placement": {"b1": "c1", "b2": "c3", "b3": "c2"},
    }
    client.post("/scenario", json=payload)
    rid = _start_round(client)

    client.post("/plans", json={"goal": {"b1": "c3", "b2": "c1", "b3": "c2"}})
    t = client.post("/transits/claim-next").json()
    moving_bottle = t["bottle_id"]
    reserved = t["reserved_cell"]
    r = client.post(f"/transits/{t['id']}/report-position", json={"actual_cell": "c3"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "exception"

    # 封存时点账面：b2->c3、b3->c2 已落位；b1 在途（保留格），不在已落位账面。
    layout = client.get("/layout").json()
    settled_at = {c["id"]: list(c["settled_bottles"]) for c in layout["cells"]}
    assert moving_bottle not in {b for bs in settled_at.values() for b in bs}

    # 构造清单（每个瓶的差异分类互斥，错格瓶与多格瓶分开）：
    # c1（账面空）：扫到 b2 => b2 错格（c3->c1），只在 c1 出现
    # c2（账面 b3）：扫到 b3；b3 同时还在 c4 被扫到 => 多格
    # c3（账面 b2，在途 b1 保留于此）：只扫到 b1 => 在途瓶被扫到；
    #     b2 已在 c1 扫到 => 同时构成“登记在 c3 却未在 c3 扫到”，但按错格归类
    # c4（空）：扫到 b3 与未登记瓶号 ghost
    _count_cell(client, rid, "c1", ["b2"])
    _count_cell(client, rid, "c2", ["b3"])
    _count_cell(client, rid, "c3", ["b1"])
    _count_cell(client, rid, "c4", ["b3", "ghost"])

    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200, r.text
    report = r.json()
    d = report["discrepancies"]

    assert d["settled_wrong_cell"] == [{
        "bottle_id": "b2", "book_cell": "c3", "scanned_cell": "c1",
    }]
    assert d["scanned_in_multiple_cells"] == [{
        "bottle_id": "b3", "book_cell": "c2", "scanned_cells": ["c2", "c4"],
    }]
    assert d["unregistered_bottle"] == [{
        "bottle_id": "ghost", "scanned_cells": ["c4"],
    }]
    assert d["in_transit_scanned"] == [{
        "bottle_id": moving_bottle, "reserved_cell": reserved, "scanned_cells": ["c3"],
    }]
    # 没有“登记未扫”瓶（b2 按错格归类、b3 按多格归类）；在途瓶不算缺失。
    assert d["registered_not_scanned"] == []
    assert all(x["bottle_id"] != moving_bottle for x in d["registered_not_scanned"])

    assert len(report["open_exceptions"]) == 1
    assert report["open_exceptions"][0]["bottle_id"] == moving_bottle
    assert report["approvable"] is False
    assert any("开放搬运异常" in x for x in report["not_approvable_reasons"])

    # 封存后结论固化：处置异常不改写报告。
    r = client.post(f"/transits/{t['id']}/report-position", json={"actual_cell": "c4"})
    assert r.status_code == 200
    again = client.get(f"/stocktake/rounds/{rid}/report").json()
    assert again["discrepancies"] == d
    assert len(again["open_exceptions"]) == 1
    # 有非错格差异，批准被拒且账面不变。
    before = _book_map(client)
    r = client.post(f"/stocktake/rounds/{rid}/approve")
    assert r.status_code == 409
    assert _book_map(client) == before


def test_report_snapshot_survives_restart(client):
    setup(client)
    rid = _start_round(client)
    before = _book_map(client)
    by_cell: dict[str, list[str]] = {"c1": [], "c2": [], "c3": [], "c4": []}
    for b, c in before.items():
        by_cell[c].append(b)
    _count_all(client, rid, by_cell)
    client.post(f"/stocktake/rounds/{rid}/seal")

    database.get_conn().close()
    database._conn = None  # noqa: SLF001
    new_client = TestClient(app)
    r = new_client.get(f"/stocktake/rounds/{rid}/report")
    assert r.status_code == 200
    assert r.json()["round_id"] == rid


def test_group_correction_approve_and_close(client):
    """两瓶互记错格：封存后一次整组更正结案，不生成搬运步骤。"""
    setup(client)
    # 直接用盲盘清单声明实物与账面互错（盘点的意义正是发现账实差异，
    # 实物无需先经过迁位流程摆放；批准只做账面补记，不生成搬运步骤）。
    # 账面：b1->c1, b4->c1, b2->c3, b3->c2；清单声明 b1/b2 互错。
    rid = _start_round(client)
    _count_cell(client, rid, "c1", ["b2", "b4"])
    _count_cell(client, rid, "c2", ["b3"])
    _count_cell(client, rid, "c3", ["b1"])
    _count_cell(client, rid, "c4", [])

    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200
    report = r.json()
    wrong = {(w["bottle_id"], w["book_cell"], w["scanned_cell"])
             for w in report["discrepancies"]["settled_wrong_cell"]}
    assert wrong == {("b1", "c1", "c3"), ("b2", "c3", "c1")}
    assert report["approvable"] is True

    # 封存后、批准前，不相关格 c4 的参数调整不阻碍更正（c4 不在守护集合内）。
    assert client.patch("/cells/c4", json={"capacity": 2}).status_code == 200

    r = client.post(f"/stocktake/rounds/{rid}/approve")
    assert r.status_code == 200, r.text
    approved = r.json()
    assert approved["approval"] is not None
    assert len(approved["approval"]["corrections"]) == 2
    # 账面已补记为清单实物；没有新搬运步骤（活动计划直接作废）。
    assert _book_map(client) == {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}
    assert client.get("/plans").status_code == 404

    # 重复批准幂等：只返回原结案结果。
    r2 = client.post(f"/stocktake/rounds/{rid}/approve")
    assert r2.status_code == 200
    assert r2.json()["approval"]["approved_at"] == approved["approval"]["approved_at"]
    outline = client.get(f"/stocktake/rounds/{rid}").json()
    assert outline["status"] == "approved"


def test_approve_blocked_when_guard_cell_changes_after_seal(client):
    """封存到批准之间，错格瓶账面格/实扫格（含同托盘格）变动 => 拒绝，原样不动。"""
    setup(client)
    rid = _start_round(client)
    # b3(C) 错格扫入 c1（c1 当前 b1(A)+b4(C)，加入 b3(C) 后体积 2+1+3=6 > 容量 5，
    # 但封存不校验规则；批准前把 c1 容量调回 6 以隔离“变动拦截”与“规则拦截”）。
    _count_cell(client, rid, "c1", ["b3", "b1", "b4"])
    _count_cell(client, rid, "c2", [])
    _count_cell(client, rid, "c3", ["b2"])
    _count_cell(client, rid, "c4", [])
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200 and r.json()["approvable"] is True
    # 先让更正后布局在规则上可行（容量 6 足够），再通过同值参数改写触发版本变动。
    assert client.patch("/cells/c1", json={"capacity": 6}).status_code == 200
    before = _book_map(client)
    r = client.post(f"/stocktake/rounds/{rid}/approve")
    assert r.status_code == 409 and "须重新盘点" in r.json()["error"]["message"]
    assert _book_map(client) == before
    # 轮仍是封存态。
    assert client.get(f"/stocktake/rounds/{rid}").json()["status"] == "sealed"


def test_approve_guard_covers_tray_sibling_cells(client):
    """守护范围包含账面格/实扫格所属托盘内的其他格：托盘兄弟格变动也拦截。"""
    # 托盘 tray_1 含 c1、c2；错格 b3: c2 -> c1，两格都在同一托盘。
    payload = {
        "bottles": [
            {"id": "b1", "category": "A", "volume": 1},
            {"id": "b2", "category": "B", "volume": 1},
            {"id": "b3", "category": "C", "volume": 1},
        ],
        "cells": [
            {"id": "c1", "capacity": 5},
            {"id": "c2", "capacity": 5},
            {"id": "c3", "capacity": 5},
        ],
        "trays": [["c1", "c2"]],
        "incompatible_pairs": [],
        "initial_placement": {"b1": "c1", "b2": "c3", "b3": "c2"},
    }
    client.post("/scenario", json=payload)
    rid = _start_round(client)
    _count_cell(client, rid, "c1", ["b1", "b3"])  # b3 错格 c2->c1
    _count_cell(client, rid, "c2", [])
    _count_cell(client, rid, "c3", ["b2"])
    assert client.post(f"/stocktake/rounds/{rid}/seal").status_code == 200
    # 改动托盘内兄弟格 c2 的容量（不影响更正后规则，只触发守护版本对比）。
    client.patch("/cells/c2", json={"capacity": 4})
    r = client.post(f"/stocktake/rounds/{rid}/approve")
    assert r.status_code == 409 and "c2" in r.json()["error"]["message"]


def test_approve_blocked_when_correction_violates_current_rules(client):
    """更正后整体账面违反当前规则（容量）则拒绝，账面保持原样。

    封存后不改动任何守护格，因此拦截点必须是规则核验而非版本守护。
    """
    # c1 容量 1，现仅 b1(体积1)；把 b2(体积1) 错格扫入 c1，补记后总体积 2 > 1。
    payload = {
        "bottles": [
            {"id": "b1", "category": "A", "volume": 1},
            {"id": "b2", "category": "B", "volume": 1},
            {"id": "b3", "category": "C", "volume": 1},
        ],
        "cells": [
            {"id": "c1", "capacity": 1},
            {"id": "c2", "capacity": 5},
            {"id": "c3", "capacity": 5},
        ],
        "trays": [],
        "incompatible_pairs": [],
        "initial_placement": {"b1": "c1", "b2": "c3", "b3": "c2"},
    }
    client.post("/scenario", json=payload)

    rid = _start_round(client)
    # b2 错格扫入 c1（封存不核验规则，只固化差异）。
    _count_cell(client, rid, "c1", ["b1", "b2"])
    _count_cell(client, rid, "c2", ["b3"])
    _count_cell(client, rid, "c3", [])
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200 and r.json()["approvable"] is True

    before = _book_map(client)
    r = client.post(f"/stocktake/rounds/{rid}/approve")
    assert r.status_code == 409 and "不满足当前规则" in r.json()["error"]["message"]
    assert _book_map(client) == before
    # 报告与轮状态保持，可重新盘点。
    assert client.get(f"/stocktake/rounds/{rid}").json()["status"] == "sealed"


def test_approve_blocked_when_two_wrong_bottles_target_same_cell(client):
    """同一实扫格被两个错格瓶指向：无法唯一确认，封存即判不可批准。"""
    payload = {
        "bottles": [
            {"id": "b1", "category": "A", "volume": 1},
            {"id": "b2", "category": "B", "volume": 1},
            {"id": "b3", "category": "C", "volume": 1},
        ],
        "cells": [
            {"id": "c1", "capacity": 5},
            {"id": "c2", "capacity": 5},
            {"id": "c3", "capacity": 5},
        ],
        "trays": [],
        "incompatible_pairs": [],
        "initial_placement": {"b1": "c1", "b2": "c2", "b3": "c3"},
    }
    client.post("/scenario", json=payload)
    rid = _start_round(client)
    # b2、b3 都被扫到 c1（c1 账面 b1 未扫到）。
    _count_cell(client, rid, "c1", ["b2", "b3"])
    _count_cell(client, rid, "c2", [])
    _count_cell(client, rid, "c3", [])
    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200
    report = r.json()
    assert report["approvable"] is False
    assert any("唯一确认" in x for x in report["not_approvable_reasons"])
    r = client.post(f"/stocktake/rounds/{rid}/approve")
    assert r.status_code == 409
    assert _book_map(client) == {"b1": "c1", "b2": "c2", "b3": "c3"}


def test_claimed_transit_still_confirmed_after_group_correction(client):
    """结案作废余下计划，但已领取的在途搬运仍能继续确认。"""
    setup(client)
    # 领取一步形成在途（保留格以接口返回为准，不硬编码求解路径）。
    client.post("/plans", json={"goal": {"b1": "c3", "b2": "c1", "b3": "c2", "b4": "c1"}})
    t = client.post("/transits/claim-next").json()
    moving_bottle = t["bottle_id"]
    reserved = t["reserved_cell"]

    # 对其余已落位瓶盘点：选一个当前空格承接 b3 的错格，且保证更正后规则合法。
    layout = client.get("/layout").json()
    settled_map = {b: c["id"] for c in layout["cells"] for b in c["settled_bottles"]}
    target_cell = next(
        c["id"] for c in layout["cells"]
        if not c["settled_bottles"] and not c["reserved_bottles"]
    )
    rid = _start_round(client)
    for c in layout["cells"]:
        scanned = [b for b in c["settled_bottles"] if b != "b3"]
        if c["id"] == target_cell:
            scanned.append("b3")
        _count_cell(client, rid, c["id"], scanned)

    r = client.post(f"/stocktake/rounds/{rid}/seal")
    assert r.status_code == 200 and r.json()["approvable"] is True
    r = client.post(f"/stocktake/rounds/{rid}/approve")
    assert r.status_code == 200
    # b3 账面补记到 target_cell；在途瓶仍可确认到其保留格。
    assert _book_map(client).get("b3") == target_cell
    r = client.post(f"/transits/{t['id']}/confirm")
    assert r.status_code == 200
    assert _book_map(client)[moving_bottle] == reserved


def test_rebuild_scenario_keeps_old_report_but_blocks_old_round_use(client):
    setup(client)
    rid = _start_round(client)
    _count_cell(client, rid, "c1", ["b1", "b4"])
    _count_cell(client, rid, "c2", ["b3"])
    _count_cell(client, rid, "c3", ["b2"])
    _count_cell(client, rid, "c4", [])
    client.post(f"/stocktake/rounds/{rid}/seal")
    report_before = client.get(f"/stocktake/rounds/{rid}/report").json()

    # 重建场景（瓶号相同也属于新场景）。
    r = client.post("/scenario", json=scenario_payload())
    assert r.status_code == 201
    new_sid = r.json()["scenario_id"]
    assert new_sid != report_before["scenario_id"]

    # 旧报告仍可查，内容不变。
    old = client.get(f"/stocktake/rounds/{rid}/report")
    assert old.status_code == 200 and old.json()["sealed_at"] == report_before["sealed_at"]
    # 旧轮不能继续操作。
    r = client.post(f"/stocktake/rounds/{rid}/cells/c1/open")
    assert r.status_code == 409 and "旧场景" in r.json()["error"]["message"]
    r = client.post(f"/stocktake/rounds/{rid}/approve")
    assert r.status_code == 409 and "旧场景" in r.json()["error"]["message"]
    # 新一轮与旧轮 id 不同，且清单从零开始。
    r = client.post("/stocktake/rounds")
    assert r.status_code == 201
    new_rid = r.json()["round_id"]
    assert new_rid != rid
    outline = client.get(f"/stocktake/rounds/{new_rid}").json()
    assert all(c["state"] == "not_started" for c in outline["cells"])
    # 列表里两轮都在，旧轮标记为非当前场景且不带清单。
    rounds = client.get("/stocktake/rounds").json()
    flags = {x["round_id"]: x["current_scenario"] for x in rounds}
    assert flags[rid] is False and flags[new_rid] is True
    old_item = next(x for x in rounds if x["round_id"] == rid)
    assert "cells" not in old_item


def test_only_one_open_round_per_scenario(client):
    setup(client)
    _start_round(client)
    r = client.post("/stocktake/rounds")
    assert r.status_code == 409

    # 封存后即可开启新一轮；封存轮等待管理员批准，不阻塞新盘点。
    rounds = client.get("/stocktake/rounds").json()
    open_rid = rounds[0]["round_id"]
    before = _book_map(client)
    by_cell: dict[str, list[str]] = {"c1": [], "c2": [], "c3": [], "c4": []}
    for b, c in before.items():
        by_cell[c].append(b)
    _count_all(client, open_rid, by_cell)
    assert client.post(f"/stocktake/rounds/{open_rid}/seal").status_code == 200
    r = client.post("/stocktake/rounds")
    assert r.status_code == 201 and r.json()["round_id"] != open_rid


def test_submit_unknown_session_and_sealed_round_guard(client):
    setup(client)
    rid = _start_round(client)
    r = client.post(f"/stocktake/rounds/{rid}/sessions/ses_nope/submit", json={"scanned_bottles": []})
    assert r.status_code == 404
    r = client.post(f"/stocktake/rounds/{rid}/cells/nope/open")
    assert r.status_code == 404

    before = _book_map(client)
    by_cell: dict[str, list[str]] = {"c1": [], "c2": [], "c3": [], "c4": []}
    for b, c in before.items():
        by_cell[c].append(b)
    _count_all(client, rid, by_cell)
    assert client.post(f"/stocktake/rounds/{rid}/seal").status_code == 200
    # 封存后不能再开启/提交。
    r = client.post(f"/stocktake/rounds/{rid}/cells/c1/open")
    assert r.status_code == 409
    # 重复封存返回同一份报告。
    a = client.post(f"/stocktake/rounds/{rid}/seal").json()
    b = client.get(f"/stocktake/rounds/{rid}/report").json()
    assert a["report_id"] == b["report_id"]
