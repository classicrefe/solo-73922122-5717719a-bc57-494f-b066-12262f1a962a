"""SQLite 表结构（SQLModel）。所有历史记录只增不删，原记录照留。"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import Column, JSON
from sqlmodel import Field, SQLModel


class Order(SQLModel, table=True):
    """核定单：一名选手的一次完赛核定。"""

    __tablename__ = "orders"

    id: Optional[int] = Field(default=None, primary_key=True)
    athlete_name: str
    start_time: int  # 起跑时刻（整秒）
    end_time: int  # 到达终点时刻（整秒）
    station_sequence: list = Field(default_factory=list, sa_column=Column(JSON))  # 必经站序列（<=12）
    segment_min_times: list = Field(default_factory=list, sa_column=Column(JSON))  # 各段最短耗时（站数+1 段）
    status: str = Field(default="OPEN", index=True)  # OPEN / APPROVED / PENDING_REVIEW
    solution: Optional[dict] = Field(default=None, sa_column=Column(JSON))  # 最近一次求解结果
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class Punch(SQLModel, table=True):
    """电子打卡：某站某整秒时刻。每单最多 60 条。"""

    __tablename__ = "punches"

    id: Optional[int] = Field(default=None, primary_key=True)
    order_id: int = Field(foreign_key="orders.id", index=True)
    station: int
    time: int


class PaperSlip(SQLModel, table=True):
    """纸签：某站的一段整秒闭区间。每单最多 12 张。"""

    __tablename__ = "paper_slips"

    id: Optional[int] = Field(default=None, primary_key=True)
    order_id: int = Field(foreign_key="orders.id", index=True)
    station: int
    start: int
    end: int


class FailureWindow(SQLModel, table=True):
    """故障时段：每站一段整秒闭区间。更正时旧版本保留（active=False）。"""

    __tablename__ = "failure_windows"

    id: Optional[int] = Field(default=None, primary_key=True)
    order_id: int = Field(foreign_key="orders.id", index=True)
    station: int
    start: int
    end: int
    version: int = 1
    active: bool = True
    created_at: datetime = Field(default_factory=datetime.utcnow)


class Approval(SQLModel, table=True):
    """核准记录：裁判按站序指定凭据、验过后留存（含逐站可行时刻）。"""

    __tablename__ = "approvals"

    id: Optional[int] = Field(default=None, primary_key=True)
    order_id: int = Field(foreign_key="orders.id", index=True)
    plan: list = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=datetime.utcnow)


class ReviewLog(SQLModel, table=True):
    """复核日志：更正故障时段后，用原核准凭据重验的结果。"""

    __tablename__ = "review_logs"

    id: Optional[int] = Field(default=None, primary_key=True)
    order_id: int = Field(foreign_key="orders.id", index=True)
    approval_id: int = Field(foreign_key="approvals.id")
    trigger: str  # 触发原因（哪站故障时段更正为哪段）
    result: str  # VALID（核准仍有效） / PENDING_REVIEW（待复核）
    detail: str
    created_at: datetime = Field(default_factory=datetime.utcnow)
