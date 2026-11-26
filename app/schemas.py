"""请求/响应模型（带 Swagger 示例，方便从 /docs 直接演示）。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class ExhibitIn(BaseModel):
    code: str = Field(min_length=1, max_length=64, examples=["scroll-a"])
    name: str = Field(min_length=1, max_length=200, examples=["山水画卷 A"])
    daily_quota: float = Field(ge=0, examples=[100.0], description="当天光照额度（如 lux·h）")


class SessionIn(BaseModel):
    code: str = Field(min_length=1, max_length=64, examples=["S1"])
    seq: int = Field(ge=1, le=18, examples=[1], description="场次顺序 1-18")
    mandatory: bool = Field(default=False, examples=[True], description="是否必开灯")
    estimates: dict[str, float] = Field(
        default_factory=dict,
        examples=[{"scroll-a": 20.0, "album-b": 10.0}],
        description="全程亮灯对每件展品的预计用量，键为展品编码",
    )


class LightingRecordIn(BaseModel):
    session_code: str = Field(min_length=1, examples=["S1"])
    amounts: dict[str, float] | None = Field(
        default=None,
        examples=[{"scroll-a": 25.0, "album-b": 8.0}],
        description="实测读数；缺省表示按该场预计用量记账",
    )
    note: str | None = Field(default=None, examples=["补录：开馆前实测"])


class SessionOut(BaseModel):
    code: str
    seq: int
    mandatory: bool
    estimates: dict[str, float]
    status: str  # completed / pending
    in_plan: str | None  # mandatory / optional / None


class ExhibitStatus(BaseModel):
    code: str
    name: str
    daily_quota: float
    used: float
    committed_mandatory: float
    remaining: float
    over_quota: bool


class PlanItem(BaseModel):
    session_code: str
    seq: int
    kind: str  # mandatory / optional


class PlanOut(BaseModel):
    id: int
    day: str
    status: str
    reason: str | None
    items: list[PlanItem]


class PlanResult(BaseModel):
    plan_status: str  # active / withdrawn
    plan: PlanOut | None
    over_quota_exhibits: list[ExhibitStatus]
