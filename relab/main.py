"""FastAPI 路由与应用入口。

启动方式：
    python -m uvicorn relab.main:app --host 0.0.0.0 --port 8000
数据库文件可用环境变量 RELAB_DB_PATH 指定，重启后数据保留。
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse

from . import database, kit, service, stocktake
from .schemas import (
    CellPatch,
    CountSubmit,
    ExceptionOut,
    KitClaimIn,
    KitOrderCreate,
    KitReturnIn,
    LayoutOut,
    PlanOut,
    PlanRequest,
    ReportPositionRequest,
    ResolveExceptionRequest,
    ReturnRequest,
    ScenarioIn,
    TransitOut,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 启动即连接并建表；连接在进程内复用，重启进程后从同一数据库文件恢复。
    database.get_conn()
    yield


app = FastAPI(
    title="试剂瓶柜格迁位模拟后端",
    version="1.0.0",
    description=(
        "规则完全由录入的训练数据提供（容量、不相容类别对、托盘集合），"
        "系统不内置也不推断任何真实化学安全知识。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(service.ServiceError)
def _service_error_handler(_request, exc: service.ServiceError) -> JSONResponse:
    return JSONResponse(status_code=exc.http_status, content={"error": {"code": exc.code, "message": exc.message}})


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


# ---------------- 场景 ----------------

@app.post("/scenario", status_code=201)
def setup_scenario(payload: ScenarioIn) -> dict:
    """录入/重建场景（瓶、格、托盘、不相容类别对、初始布局）。"""
    return service.setup_scenario(payload)


@app.get("/layout", response_model=LayoutOut)
def get_layout() -> dict:
    """查询当前布局：已落位、在途保留、容量占用、活动计划与异常计数。"""
    return service.get_layout()


@app.patch("/cells/{cell_id}")
def patch_cell(cell_id: str, payload: CellPatch) -> dict:
    """封闭/解封格或调整容量；不得使已落位与在途保留变非法。"""
    if payload.capacity is None and payload.closed is None:
        raise service.ServiceError("invalid", "至少提供 capacity 或 closed 之一", 400)
    return service.patch_cell(cell_id, payload.capacity, payload.closed)


# ---------------- 计划 ----------------

@app.post("/plans", status_code=201)
def create_plan(payload: PlanRequest) -> dict:
    """校验全部目标格位并求最少步数迁位序列；无解时返回 kind=no_solution。"""
    return service.create_plan(payload.goal)


@app.get("/plans", response_model=PlanOut)
def get_active_plan() -> dict:
    plan = service.get_plan(None)
    plan.pop("revalidation", None)
    return plan


@app.get("/plans/{plan_id}", response_model=PlanOut)
def get_plan(plan_id: str) -> dict:
    plan = service.get_plan(plan_id)
    plan.pop("revalidation", None)
    return plan


# ---------------- 在途操作 ----------------

@app.post("/plans/{plan_id}/claim", response_model=TransitOut)
def claim_from_plan(plan_id: str) -> dict:
    return service.claim_next(plan_id)


@app.post("/transits/claim-next", response_model=TransitOut)
def claim_next() -> dict:
    """操作员领取活动计划的下一步，该瓶立即进入在途并保留目的格。"""
    return service.claim_next(None)


@app.post("/transits/{transit_id}/confirm")
def confirm_transit(transit_id: str) -> dict:
    """确认放到保留目的格，完成一步。"""
    return service.confirm(transit_id)


@app.post("/transits/{transit_id}/return")
def return_transit(transit_id: str, payload: ReturnRequest) -> dict:
    """报告实际未搬、退回来源；来源不再可接收时维持在途并要求另选安全格。"""
    return service.return_transit(transit_id, payload.note)


@app.post("/transits/{transit_id}/report-position")
def report_position(transit_id: str, payload: ReportPositionRequest) -> dict:
    """报告实际放置位置：合法则登记并作废余计划；非法则拒绝并保持异常。"""
    return service.report_actual_position(transit_id, payload.actual_cell)


@app.get("/transits", response_model=list[TransitOut])
def list_transits(open_only: bool = Query(True, description="仅返回未终结在途/异常")) -> list[dict]:
    return service.list_transits(open_only)


# ---------------- 异常与审计 ----------------

@app.get("/exceptions", response_model=list[ExceptionOut])
def list_exceptions(open_only: bool = Query(True)) -> list[dict]:
    return service.list_exceptions(open_only)


@app.post("/exceptions/{transit_id}/resolve")
def resolve_exception(transit_id: str, payload: ResolveExceptionRequest) -> dict:
    """处置开放异常：将瓶登记到经校验的安全格，异常闭环并作废余计划。"""
    return service.resolve_exception(transit_id, payload.safe_cell)


@app.get("/events")
def list_events(limit: int = Query(100, ge=1, le=1000)) -> list[dict]:
    return service.list_events(limit)


# ---------------- 逐格盲盘与结案 ----------------

@app.post("/stocktake/rounds", status_code=201)
def open_stocktake_round() -> dict:
    """开启一轮盘点，覆盖当前场景全部柜格（盘点期间不用停办迁位）。"""
    return stocktake.open_round()


@app.get("/stocktake/rounds")
def list_stocktake_rounds() -> list[dict]:
    """列出各轮盘点；属于已重建旧场景的轮只给概要，旧清单不返回。"""
    return stocktake.list_rounds()


@app.get("/stocktake/rounds/{round_id}")
def get_stocktake_round(round_id: str) -> dict:
    """逐格清点进度与已提交清单（盲盘：不返回任何应有瓶号）。"""
    return stocktake.get_round(round_id)


@app.post("/stocktake/rounds/{round_id}/cells/{cell_id}/open", status_code=201)
def open_cell_count(round_id: str, cell_id: str) -> dict:
    """开启某格的清点；同格重数会作废旧会话，旧清单晚到不能覆盖新清单。"""
    return stocktake.open_count(round_id, cell_id)


@app.post("/stocktake/rounds/{round_id}/sessions/{session_id}/submit")
def submit_cell_count(round_id: str, session_id: str, payload: CountSubmit) -> dict:
    """提交该格本次实际扫到的瓶号集合，空格交空清单。"""
    return stocktake.submit_count(round_id, session_id, payload.scanned_bottles)


@app.post("/stocktake/rounds/{round_id}/seal")
def seal_stocktake_round(round_id: str) -> dict:
    """整轮封存：一次性给出缺单/需重数格；全部有效时固化同点账面比对报告。"""
    return stocktake.seal_round(round_id)


@app.get("/stocktake/rounds/{round_id}/report")
def get_stocktake_report(round_id: str) -> dict:
    """查阅封存报告快照；重建场景后旧报告仍可查，结论不被后续操作改写。"""
    return stocktake.get_report(round_id)


@app.post("/stocktake/rounds/{round_id}/approve")
def approve_stocktake_report(round_id: str) -> dict:
    """管理员按报告一次批准整组账面更正；重复批准只返回原结案结果。"""
    return stocktake.approve_report(round_id)


# ---------------- 成套预订 / 领用 / 归还 ----------------

@app.post("/kit-orders", status_code=201)
def create_kit_order(payload: KitOrderCreate) -> dict:
    """创建成套预订单：每项列出可接受类别并需要一只瓶。

    预订成功即承诺当前全部未领用单都能各自领齐（具体瓶号领用时才确定）。
    """
    return kit.create_order(payload)


@app.get("/kit-orders")
def list_kit_orders(status: str | None = Query(None, description="按状态过滤 pending/claimed/cancelled")) -> list[dict]:
    """列出预订单（含需求项、实际发出的瓶号及其原格、归还批次）。"""
    return kit.list_orders(status)


@app.get("/kit-orders/{order_id}")
def get_kit_order(order_id: str) -> dict:
    """查询单据状态与实际发出的瓶号及其原格。"""
    return kit.get_order(order_id)


@app.post("/kit-orders/{order_id}/cancel")
def cancel_kit_order(order_id: str) -> dict:
    """取消未领用的预订单（已领用单须先归还，不能取消）。"""
    return kit.cancel_order(order_id)


@app.post("/kit-orders/{order_id}/claim")
def claim_kit_order(order_id: str, payload: KitClaimIn) -> dict:
    """领用：一次发齐全单需求；重复请求（同请求号）返回同一次发放结果。"""
    return kit.claim_order(order_id, payload.request_no)


@app.post("/kit-orders/{order_id}/returns")
def return_kit_bottles(order_id: str, payload: KitReturnIn) -> dict:
    """提交本单一次归还的非空瓶号集合（可分批）；每瓶恢复到自己的原格。

    集合中有不属于本单或已归还的瓶时整批拒绝；同请求号同集合重放返回
    原结果，同号不同集合拒绝。
    """
    return kit.return_bottles(order_id, payload.request_no, payload.bottles)
