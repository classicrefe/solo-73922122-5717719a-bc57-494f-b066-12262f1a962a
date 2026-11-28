"""定向赛打卡机故障 · 纸签核定 API。

裁判录入核定单（起终时刻、各段最短耗时、必经站序列）、电子打卡、纸签与各站故障时段；
系统求出用纸签最少的完赛方案；裁判按站序指定凭据核准；更正故障时段后用原核准凭据重验。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from sqlmodel import Session, select

from .db import get_session, init_db
from .models import Approval, FailureWindow, Order, PaperSlip, Punch, ReviewLog
from .schemas import (
    ApproveRequest,
    FailureWindowSet,
    OrderCreate,
    PunchCreate,
    SlipCreate,
)
from .solver import build_options, solve_course, verify_assignment

MAX_VISITS = 12
MAX_PUNCHES = 60
MAX_SLIPS = 12

STATUS_LABELS = {
    "OPEN": "待核定",
    "APPROVED": "已核准",
    "PENDING_REVIEW": "待复核",
}
REVIEW_LABELS = {
    "VALID": "核准仍有效",
    "PENDING_REVIEW": "待复核",
}
KIND_LABELS = {"punch": "电子打卡", "slip": "纸签"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="定向赛纸签核定 API",
    description=(
        "打卡机故障时，裁判用纸签核定选手是否按路线完赛。\n\n"
        "演示流程（纸签补证 + 更正后待复核）见 README 或 scripts/demo.py。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
def index():
    return RedirectResponse("/docs")


# ---------------------------------------------------------------- 工具

def _get_order(order_id: int, session: Session) -> Order:
    order = session.get(Order, order_id)
    if order is None:
        raise HTTPException(404, f"核定单 #{order_id} 不存在")
    return order


def _punches(order_id: int, session: Session) -> list[Punch]:
    return list(session.exec(select(Punch).where(Punch.order_id == order_id).order_by(Punch.id)))


def _slips(order_id: int, session: Session) -> list[PaperSlip]:
    return list(session.exec(select(PaperSlip).where(PaperSlip.order_id == order_id).order_by(PaperSlip.id)))


def _active_windows(order_id: int, session: Session) -> dict[int, FailureWindow]:
    rows = session.exec(
        select(FailureWindow).where(FailureWindow.order_id == order_id, FailureWindow.active.is_(True))
    )
    return {w.station: w for w in rows}


def _latest_approval(order_id: int, session: Session) -> Approval | None:
    return session.exec(
        select(Approval).where(Approval.order_id == order_id).order_by(Approval.id.desc())
    ).first()


def _touch(order: Order) -> None:
    order.updated_at = datetime.utcnow()


def _credential_label(kind: str, cid: int) -> str:
    return f"{KIND_LABELS[kind]}#{cid}"


def _resolve_windows(order: Order, refs, session: Session):
    """把按站序指定的凭据折算成逐站可用区间。refs 为 (kind, id) 序列。

    返回 (errors, windows, entries)。
    """
    punches_by_id = {p.id: p for p in _punches(order.id, session)}
    slips_by_id = {s.id: s for s in _slips(order.id, session)}
    windows_by_station = _active_windows(order.id, session)

    errors: list[str] = []
    windows: list[tuple[int, int]] = []
    entries: list[dict] = []
    seen: set[tuple[str, int]] = set()

    for i, ref in enumerate(refs):
        kind, cid = ref[0], ref[1]
        station = order.station_sequence[i]
        label = _credential_label(kind, cid)
        pos = f"第{i + 1}次过站（站{station}）"
        if (kind, cid) in seen:
            errors.append(f"{pos}：{label} 重复使用，同一凭据只能用一次")
            continue
        seen.add((kind, cid))

        if kind == "punch":
            p = punches_by_id.get(cid)
            if p is None:
                errors.append(f"{pos}：电子打卡#{cid} 不存在")
                continue
            if p.station != station:
                errors.append(f"{pos}：电子打卡#{p.id} 属于站{p.station}，站号不符")
                continue
            windows.append((p.time, p.time))
            entries.append({"kind": "punch", "credential_id": p.id, "station": station})
        else:
            s = slips_by_id.get(cid)
            if s is None:
                errors.append(f"{pos}：纸签#{cid} 不存在")
                continue
            if s.station != station:
                errors.append(f"{pos}：纸签#{s.id} 属于站{s.station}，站号不符")
                continue
            fw = windows_by_station.get(station)
            if fw is None:
                errors.append(f"{pos}：站{station}未设故障时段，纸签#{s.id} 不可用")
                continue
            lo, hi = max(s.start, fw.start), min(s.end, fw.end)
            if lo > hi:
                errors.append(
                    f"{pos}：纸签#{s.id} 区间[{s.start},{s.end}]与故障时段"
                    f"[{fw.start},{fw.end}]无交集"
                )
                continue
            windows.append((lo, hi))
            entries.append({"kind": "slip", "credential_id": s.id, "station": station})
    return errors, windows, entries


def _reverify_approval(order: Order, approval: Approval, session: Session) -> tuple[bool, str]:
    """更正故障时段后，只用原核准凭据按当前条件重验。"""
    refs = [(e["kind"], e["credential_id"]) for e in approval.plan]
    errors, windows, _ = _resolve_windows(order, refs, session)
    if not errors:
        outcome = verify_assignment(
            order.start_time, order.end_time, order.segment_min_times,
            order.station_sequence, windows,
        )
        errors = outcome.errors
    if errors:
        return False, "；".join(errors)
    return True, "原核准凭据在当前故障时段下仍满足全部条件"


# ---------------------------------------------------------------- 核定单

@app.post("/orders", status_code=201, tags=["核定单"], summary="录入核定单")
def create_order(body: OrderCreate, session: Session = Depends(get_session)):
    order = Order(
        athlete_name=body.athlete_name,
        start_time=body.start_time,
        end_time=body.end_time,
        station_sequence=body.station_sequence,
        segment_min_times=body.segment_min_times,
    )
    session.add(order)
    session.commit()
    session.refresh(order)
    return get_order(order.id, session)


@app.get("/orders", tags=["核定单"], summary="核定单列表")
def list_orders(session: Session = Depends(get_session)):
    orders = session.exec(select(Order).order_by(Order.id)).all()
    return [
        {
            "id": o.id,
            "athlete_name": o.athlete_name,
            "visits": len(o.station_sequence),
            "status": o.status,
            "status_label": STATUS_LABELS[o.status],
            "created_at": o.created_at,
        }
        for o in orders
    ]


@app.get("/orders/{order_id}", tags=["核定单"], summary="核定单详情（含凭据、故障时段、核准与复核记录）")
def get_order(order_id: int, session: Session = Depends(get_session)):
    order = _get_order(order_id, session)
    all_windows = session.exec(
        select(FailureWindow).where(FailureWindow.order_id == order_id).order_by(FailureWindow.id)
    ).all()
    approvals = session.exec(
        select(Approval).where(Approval.order_id == order_id).order_by(Approval.id)
    ).all()
    reviews = session.exec(
        select(ReviewLog).where(ReviewLog.order_id == order_id).order_by(ReviewLog.id)
    ).all()
    return {
        "id": order.id,
        "athlete_name": order.athlete_name,
        "start_time": order.start_time,
        "end_time": order.end_time,
        "station_sequence": order.station_sequence,
        "segment_min_times": order.segment_min_times,
        "status": order.status,
        "status_label": STATUS_LABELS[order.status],
        "punches": [{"id": p.id, "station": p.station, "time": p.time} for p in _punches(order_id, session)],
        "slips": [
            {"id": s.id, "station": s.station, "start": s.start, "end": s.end}
            for s in _slips(order_id, session)
        ],
        "failure_windows": [
            {"station": w.station, "start": w.start, "end": w.end, "version": w.version}
            for w in all_windows if w.active
        ],
        "failure_window_history": [
            {
                "station": w.station, "start": w.start, "end": w.end,
                "version": w.version, "active": w.active, "created_at": w.created_at,
            }
            for w in all_windows
        ],
        "solution": order.solution,
        "approvals": [
            {"id": a.id, "plan": a.plan, "created_at": a.created_at} for a in approvals
        ],
        "reviews": [
            {
                "id": r.id,
                "approval_id": r.approval_id,
                "trigger": r.trigger,
                "result": r.result,
                "result_label": REVIEW_LABELS[r.result],
                "detail": r.detail,
                "created_at": r.created_at,
            }
            for r in reviews
        ],
        "created_at": order.created_at,
        "updated_at": order.updated_at,
    }


# ---------------------------------------------------------------- 凭据录入

@app.post("/orders/{order_id}/punches", status_code=201, tags=["凭据"], summary="录入电子打卡（每单最多 60 条）")
def add_punch(order_id: int, body: PunchCreate, session: Session = Depends(get_session)):
    _get_order(order_id, session)
    if len(_punches(order_id, session)) >= MAX_PUNCHES:
        raise HTTPException(409, f"电子打卡最多 {MAX_PUNCHES} 条")
    punch = Punch(order_id=order_id, station=body.station, time=body.time)
    session.add(punch)
    session.commit()
    session.refresh(punch)
    return {"id": punch.id, "station": punch.station, "time": punch.time}


@app.post("/orders/{order_id}/slips", status_code=201, tags=["凭据"], summary="录入纸签（每单最多 12 张）")
def add_slip(order_id: int, body: SlipCreate, session: Session = Depends(get_session)):
    _get_order(order_id, session)
    if len(_slips(order_id, session)) >= MAX_SLIPS:
        raise HTTPException(409, f"纸签最多 {MAX_SLIPS} 张")
    slip = PaperSlip(order_id=order_id, station=body.station, start=body.start, end=body.end)
    session.add(slip)
    session.commit()
    session.refresh(slip)
    return {"id": slip.id, "station": slip.station, "start": slip.start, "end": slip.end}


# ---------------------------------------------------------------- 故障时段

@app.put(
    "/orders/{order_id}/failure-windows/{station}",
    tags=["故障时段"],
    summary="设置/更正某站故障时段；若已核准则立即用原核准凭据重验",
)
def set_failure_window(
    order_id: int, station: int, body: FailureWindowSet, session: Session = Depends(get_session)
):
    if station < 1:
        raise HTTPException(422, "站号须为正整数")
    order = _get_order(order_id, session)
    old = _active_windows(order_id, session).get(station)
    if old is not None:
        old.active = False  # 原记录照留
        session.add(old)
    window = FailureWindow(
        order_id=order_id,
        station=station,
        start=body.start,
        end=body.end,
        version=(old.version + 1) if old else 1,
        active=True,
    )
    session.add(window)

    review = None
    approval = _latest_approval(order_id, session)
    if approval is not None:
        ok, detail = _reverify_approval(order, approval, session)
        result = "VALID" if ok else "PENDING_REVIEW"
        order.status = "APPROVED" if ok else "PENDING_REVIEW"
        log = ReviewLog(
            order_id=order_id,
            approval_id=approval.id,
            trigger=f"更正站{station}故障时段为[{body.start},{body.end}]（v{window.version}）",
            result=result,
            detail=detail,
        )
        session.add(log)
        review = {
            "approval_id": approval.id,
            "result": result,
            "result_label": REVIEW_LABELS[result],
            "detail": detail,
        }

    _touch(order)
    session.add(order)
    session.commit()
    session.refresh(window)
    return {
        "window": {
            "id": window.id,
            "station": window.station,
            "start": window.start,
            "end": window.end,
            "version": window.version,
        },
        "order_status": order.status,
        "order_status_label": STATUS_LABELS[order.status],
        "review": review,
    }


# ---------------------------------------------------------------- 求解与核准

@app.post(
    "/orders/{order_id}/solve",
    tags=["核定"],
    summary="求用纸签最少的完赛方案（无解则报凭据不足）",
)
def solve_order(order_id: int, session: Session = Depends(get_session)):
    order = _get_order(order_id, session)
    stations: list[int] = order.station_sequence

    punches_by_station: dict[int, list[tuple[int, int]]] = {}
    for p in _punches(order_id, session):
        punches_by_station.setdefault(p.station, []).append((p.id, p.time))

    slips_by_station: dict[int, list[tuple[int, int, int, int]]] = {}
    for gidx, s in enumerate(_slips(order_id, session)):
        slips_by_station.setdefault(s.station, []).append((gidx, s.id, s.start, s.end))

    windows = _active_windows(order_id, session)
    options = [
        build_options(
            st,
            punches_by_station.get(st, []),
            slips_by_station.get(st, []),
            (windows[st].start, windows[st].end) if st in windows else None,
        )
        for st in stations
    ]

    result = solve_course(
        order.start_time, order.end_time, order.segment_min_times, stations, options
    )
    if result.solvable:
        solution = {
            "solvable": True,
            "min_papers": result.min_papers,
            "visits": [
                {
                    "visit": v.visit,
                    "station": v.station,
                    "kind": v.kind,
                    "kind_label": KIND_LABELS[v.kind],
                    "credential_id": v.credential_id,
                    "time": v.time,
                }
                for v in result.visits
            ],
            "solved_at": datetime.utcnow().isoformat() + "Z",
        }
    else:
        solution = {
            "solvable": False,
            "message": "凭据不足",
            "detail": [
                {
                    "visit": i + 1,
                    "station": st,
                    "usable_credentials": len(options[i]),
                }
                for i, st in enumerate(stations)
            ],
            "solved_at": datetime.utcnow().isoformat() + "Z",
        }
    order.solution = solution
    _touch(order)
    session.add(order)
    session.commit()
    return solution


@app.post(
    "/orders/{order_id}/approve",
    tags=["核定"],
    summary="裁判按站序指定凭据，按当前条件验过后核准",
)
def approve_order(order_id: int, body: ApproveRequest, session: Session = Depends(get_session)):
    order = _get_order(order_id, session)
    stations: list[int] = order.station_sequence
    if len(body.credentials) != len(stations):
        raise HTTPException(
            400,
            f"凭据条数（{len(body.credentials)}）须与过站次数（{len(stations)}）一致，按站序一一对应",
        )

    refs = [(c.kind, c.id) for c in body.credentials]
    errors, windows, entries = _resolve_windows(order, refs, session)
    if not errors:
        outcome = verify_assignment(
            order.start_time, order.end_time, order.segment_min_times, stations, windows
        )
        errors = outcome.errors
    if errors:
        raise HTTPException(400, detail={"message": "凭据核验未通过，不予核准", "errors": errors})

    plan = [
        {
            "visit": i + 1,
            "station": e["station"],
            "kind": e["kind"],
            "kind_label": KIND_LABELS[e["kind"]],
            "credential_id": e["credential_id"],
            "time": outcome.times[i],
        }
        for i, e in enumerate(entries)
    ]
    approval = Approval(order_id=order_id, plan=plan)
    session.add(approval)
    order.status = "APPROVED"
    _touch(order)
    session.add(order)
    session.commit()
    session.refresh(approval)
    return {
        "approval_id": approval.id,
        "status": order.status,
        "status_label": STATUS_LABELS[order.status],
        "plan": plan,
    }
