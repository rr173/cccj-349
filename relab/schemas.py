"""Pydantic 请求/响应模型。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


# ---------- 场景录入 ----------

class BottleIn(BaseModel):
    id: str = Field(..., min_length=1, description="瓶唯一编号")
    category: str = Field(..., min_length=1)
    volume: float = Field(..., gt=0)


class CellIn(BaseModel):
    id: str = Field(..., min_length=1)
    capacity: float = Field(..., ge=0)
    is_transit: bool = False


class ScenarioIn(BaseModel):
    bottles: list[BottleIn]
    cells: list[CellIn]
    # 每个托盘是一组格 id；同一格至多出现在一个托盘中。
    trays: list[list[str]] = Field(default_factory=list)
    # 不相容类别对（无向）。
    incompatible_pairs: list[tuple[str, str]] = Field(default_factory=list)
    # 初始布局：bottle_id -> cell_id，必须覆盖全部瓶。
    initial_placement: dict[str, str]

    @field_validator("incompatible_pairs")
    @classmethod
    def _pair_distinct(cls, v: list[tuple[str, str]]) -> list[tuple[str, str]]:
        for a, b in v:
            if a == b:
                raise ValueError("不相容类别对必须是两个不同类别")
        return v


# ---------- 计划 ----------

class PlanRequest(BaseModel):
    # 全部目标格位：bottle_id -> cell_id，必须覆盖全部瓶。
    goal: dict[str, str]


class StepOut(BaseModel):
    step_no: int
    bottle_id: str
    from_cell: str
    to_cell: str
    status: str
    transit_id: str | None = None


class PlanOut(BaseModel):
    id: str
    status: str
    reason: str
    node_count: int
    steps: list[StepOut]


# ---------- 在途/操作 ----------

class ClaimOut(BaseModel):
    transit_id: str
    plan_id: str
    step_no: int
    bottle_id: str
    from_cell: str
    reserved_cell: str
    reserved_tray: str | None
    status: str


class ConfirmResponse(BaseModel):
    transit_id: str
    bottle_id: str
    cell_id: str
    plan_id: str
    plan_status: str
    step_status: str


class ReturnRequest(BaseModel):
    note: str = ""


class ReportPositionRequest(BaseModel):
    actual_cell: str = Field(..., min_length=1)


class ResolveExceptionRequest(BaseModel):
    safe_cell: str = Field(..., min_length=1)


class CellPatch(BaseModel):
    capacity: float | None = Field(default=None, ge=0)
    closed: bool | None = None


# ---------- 盘点 ----------

class CountSubmit(BaseModel):
    # 本次实际扫到的训练道具瓶号集合；空格交空清单。
    scanned_bottles: list[str] = Field(default_factory=list)

    @field_validator("scanned_bottles")
    @classmethod
    def _nonempty_ids(cls, v: list[str]) -> list[str]:
        if any(not isinstance(b, str) or not b.strip() for b in v):
            raise ValueError("瓶号必须为非空字符串")
        return v


# ---------- 成套预订 / 领用 / 归还 ----------

def _validate_ids(v: list[str], what: str) -> list[str]:
    if any(not isinstance(x, str) or not x.strip() for x in v):
        raise ValueError(f"{what}必须为非空字符串")
    if len(set(v)) != len(v):
        raise ValueError(f"{what}不得重复")
    return v


class KitItemIn(BaseModel):
    # 一个需求项：可接受的类别集合（取其一即满足），需要一只瓶。
    categories: list[str] = Field(..., min_length=1)

    @field_validator("categories")
    @classmethod
    def _valid_categories(cls, v: list[str]) -> list[str]:
        return _validate_ids(v, "可接受类别")


class KitOrderCreate(BaseModel):
    # 一张预订单：一到多个需求项。
    items: list[KitItemIn] = Field(..., min_length=1)


class KitClaimIn(BaseModel):
    # 幂等请求号：同一订单重复领用返回同一次发放结果。
    request_no: str = Field(..., min_length=1)


class KitReturnIn(BaseModel):
    # 一次归还的非空瓶号集合；request_no 为幂等请求号。
    request_no: str = Field(..., min_length=1)
    bottles: list[str] = Field(..., min_length=1)

    @field_validator("bottles")
    @classmethod
    def _valid_bottles(cls, v: list[str]) -> list[str]:
        return _validate_ids(v, "归还瓶号")


# ---------- 练习（发卷 / 分组练习 / 交卷） ----------

class ExerciseCreate(BaseModel):
    # 目标布局：bottle_id -> cell_id，必须覆盖当前场景全部瓶，且只能落在普通格。
    target: dict[str, str] = Field(...)


class PracticeStartIn(BaseModel):
    group_no: str = Field(..., min_length=1, description="学员组号")


# ---------- 查询 ----------

class BottleOut(BaseModel):
    id: str
    category: str
    volume: float


class CellOut(BaseModel):
    id: str
    capacity: float
    is_transit: bool
    closed: bool
    tray_id: str | None
    settled_bottles: list[str]
    settled_volume: float
    reserved_bottles: list[str]
    reserved_volume: float
    # 已领走瓶在原格的归还保留（容量与类别隔离仍被占用）。
    return_reserved_bottles: list[str]
    return_reserved_volume: float


class TransitOut(BaseModel):
    id: str
    plan_id: str
    step_no: int
    bottle_id: str
    from_cell: str
    reserved_cell: str
    reserved_tray: str | None
    status: str
    claimed_at: str
    updated_at: str


class ExceptionOut(BaseModel):
    id: str
    transit_id: str
    bottle_id: str
    reported_cell: str
    reason: str
    status: str
    created_at: str
    resolved_at: str | None


class ViolationOut(BaseModel):
    code: str
    cell_id: str
    detail: str


class LayoutOut(BaseModel):
    bottles: list[BottleOut]
    cells: list[CellOut]
    incompatible_pairs: list[tuple[str, str]]
    active_plan_id: str | None
    open_exception_count: int


ResultKind = Literal["ok", "no_solution", "invalid", "conflict", "not_found"]
