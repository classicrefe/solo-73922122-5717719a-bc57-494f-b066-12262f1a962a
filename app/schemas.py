"""请求/响应模型（Pydantic）。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class OrderCreate(BaseModel):
    """录入核定单：起终时刻、各段最短耗时、必经站序列。"""

    athlete_name: str = Field(min_length=1, max_length=100, examples=["张三"])
    start_time: int = Field(ge=0, description="起跑时刻（整秒）", examples=[0])
    end_time: int = Field(ge=0, description="到达终点时刻（整秒）", examples=[1900])
    station_sequence: list[int] = Field(
        min_length=1, max_length=12, description="必经站序列（同站可重复，最多 12 次过站）",
        examples=[[101, 102, 103, 102, 104]],
    )
    segment_min_times: list[int] = Field(
        min_length=2, max_length=13,
        description="各段最短耗时（正整数秒）：起点→第1站→…→末站→终点，共 过站次数+1 段",
        examples=[[300, 350, 300, 300, 300, 300]],
    )

    @field_validator("station_sequence")
    @classmethod
    def stations_positive(cls, v: list[int]) -> list[int]:
        if any(s < 1 for s in v):
            raise ValueError("站号须为正整数")
        return v

    @field_validator("segment_min_times")
    @classmethod
    def segments_positive(cls, v: list[int]) -> list[int]:
        if any(d < 1 for d in v):
            raise ValueError("各段最短耗时须为正整数秒")
        return v

    @model_validator(mode="after")
    def check_lengths(self):
        if len(self.segment_min_times) != len(self.station_sequence) + 1:
            raise ValueError(
                f"段数须等于过站次数+1：{len(self.station_sequence)} 次过站应有 "
                f"{len(self.station_sequence) + 1} 段，实收 {len(self.segment_min_times)} 段"
            )
        if self.end_time < self.start_time:
            raise ValueError("终点时刻不能早于起跑时刻")
        return self


class PunchCreate(BaseModel):
    """录入电子打卡：站号 + 整秒时刻。"""

    station: int = Field(ge=1, examples=[101])
    time: int = Field(ge=0, examples=[300])


class SlipCreate(BaseModel):
    """录入纸签：站号 + 整秒闭区间。"""

    station: int = Field(ge=1, examples=[103])
    start: int = Field(ge=0, examples=[950])
    end: int = Field(ge=0, examples=[1000])

    @model_validator(mode="after")
    def check_range(self):
        if self.end < self.start:
            raise ValueError("纸签区间终点不能早于起点")
        return self


class FailureWindowSet(BaseModel):
    """设置/更正某站故障时段（整秒闭区间）。"""

    start: int = Field(ge=0, examples=[900])
    end: int = Field(ge=0, examples=[1600])

    @model_validator(mode="after")
    def check_range(self):
        if self.end < self.start:
            raise ValueError("故障时段终点不能早于起点")
        return self


class CredentialRef(BaseModel):
    """一条凭据的引用：kind=punch（电子打卡）或 slip（纸签）+ 记录 id。"""

    kind: Literal["punch", "slip"]
    id: int = Field(ge=1)


class ApproveRequest(BaseModel):
    """裁判按站序指定凭据（条数须等于过站次数）。"""

    credentials: list[CredentialRef] = Field(min_length=1, max_length=12)
