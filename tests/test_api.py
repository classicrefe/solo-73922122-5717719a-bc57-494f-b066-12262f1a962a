"""核定 API 端到端测试（内存 SQLite）。"""
import os

os.environ["DATABASE_URL"] = "sqlite://"  # 不落盘；测试用独立内存引擎

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.db import get_session
from app.main import app

engine = create_engine(
    "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
)
SQLModel.metadata.create_all(engine)


def get_test_session():
    with Session(engine) as session:
        yield session


app.dependency_overrides[get_session] = get_test_session
client = TestClient(app)


@pytest.fixture(autouse=True)
def clean_db():
    for table in reversed(SQLModel.metadata.sorted_tables):
        with Session(engine) as s:
            s.execute(table.delete())
            s.commit()
    yield


# ---------------------------------------------------------------- 工具

def make_order(**over):
    body = {
        "athlete_name": "张三",
        "start_time": 0,
        "end_time": 1900,
        "station_sequence": [101, 102, 103, 102, 104],
        "segment_min_times": [300, 350, 300, 300, 300, 300],
    }
    body.update(over)
    r = client.post("/orders", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def add_punch(oid, station, time):
    r = client.post(f"/orders/{oid}/punches", json={"station": station, "time": time})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def add_slip(oid, station, start, end):
    r = client.post(f"/orders/{oid}/slips", json={"station": station, "start": start, "end": end})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def set_window(oid, station, start, end):
    r = client.put(f"/orders/{oid}/failure-windows/{station}", json={"start": start, "end": end})
    assert r.status_code == 200, r.text
    return r.json()


def demo_order():
    """演示场景：5 次过站，103/104 两站打卡机故障，需纸签补证。"""
    oid = make_order()
    add_punch(oid, 101, 300)
    add_punch(oid, 102, 650)
    add_punch(oid, 102, 1300)
    set_window(oid, 103, 900, 1600)
    set_window(oid, 104, 1500, 2000)
    return oid


# ---------------------------------------------------------------- 录入校验

def test_create_order_ok():
    oid = make_order()
    detail = client.get(f"/orders/{oid}").json()
    assert detail["status"] == "OPEN"
    assert detail["status_label"] == "待核定"
    assert detail["station_sequence"] == [101, 102, 103, 102, 104]


def test_create_order_rejects_bad_segment_count():
    r = client.post("/orders", json={
        "athlete_name": "李四", "start_time": 0, "end_time": 100,
        "station_sequence": [1, 2], "segment_min_times": [10, 10],  # 应为 3 段
    })
    assert r.status_code == 422


def test_create_order_rejects_too_many_visits():
    r = client.post("/orders", json={
        "athlete_name": "李四", "start_time": 0, "end_time": 100,
        "station_sequence": [1] * 13, "segment_min_times": [1] * 14,
    })
    assert r.status_code == 422


def test_create_order_rejects_non_positive_segment():
    r = client.post("/orders", json={
        "athlete_name": "李四", "start_time": 0, "end_time": 100,
        "station_sequence": [1], "segment_min_times": [10, 0],
    })
    assert r.status_code == 422


def test_punch_limit_60():
    oid = make_order()
    for i in range(60):
        add_punch(oid, 101, 100 + i)
    r = client.post(f"/orders/{oid}/punches", json={"station": 101, "time": 999})
    assert r.status_code == 409


def test_slip_limit_12():
    oid = make_order()
    for i in range(12):
        add_slip(oid, 103, 100 + i, 200 + i)
    r = client.post(f"/orders/{oid}/slips", json={"station": 103, "start": 1, "end": 2})
    assert r.status_code == 409


def test_slip_range_validated():
    oid = make_order()
    r = client.post(f"/orders/{oid}/slips", json={"station": 103, "start": 200, "end": 100})
    assert r.status_code == 422


# ---------------------------------------------------------------- 求解

def test_solve_insufficient_credentials():
    oid = demo_order()  # 103、104 两站只有故障时段、没有任何凭据
    r = client.post(f"/orders/{oid}/solve")
    assert r.status_code == 200
    body = r.json()
    assert body["solvable"] is False
    assert body["message"] == "凭据不足"
    usable = {d["visit"]: d["usable_credentials"] for d in body["detail"]}
    assert usable[3] == 0 and usable[5] == 0


def test_solve_min_papers_after_supplement():
    oid = demo_order()
    s1 = add_slip(oid, 103, 950, 1000)   # 纸签补证
    s2 = add_slip(oid, 104, 1600, 1800)
    body = client.post(f"/orders/{oid}/solve").json()
    assert body["solvable"] is True
    assert body["min_papers"] == 2
    visits = body["visits"]
    assert [v["time"] for v in visits] == [300, 650, 950, 1300, 1600]
    assert [v["kind"] for v in visits] == ["punch", "punch", "slip", "punch", "slip"]
    assert visits[2]["credential_id"] == s1
    assert visits[4]["credential_id"] == s2


def test_solve_prefers_punch_over_slip():
    """同一站既有打卡又有纸签时，应优先用打卡（纸签最少）。"""
    oid = make_order(station_sequence=[7], segment_min_times=[100, 100], end_time=500)
    add_punch(oid, 7, 120)
    add_slip(oid, 7, 100, 200)
    set_window(oid, 7, 0, 500)
    body = client.post(f"/orders/{oid}/solve").json()
    assert body["solvable"] is True
    assert body["min_papers"] == 0
    assert body["visits"][0]["kind"] == "punch"


def test_slip_not_reused_across_visits():
    """同一纸签只能用一次：一站过两次、只有一张覆盖区间够大的纸签时无解。"""
    oid = make_order(station_sequence=[5, 5], segment_min_times=[1, 1, 1], end_time=10)
    add_slip(oid, 5, 0, 100)
    set_window(oid, 5, 0, 100)
    body = client.post(f"/orders/{oid}/solve").json()
    assert body["solvable"] is False
    assert body["message"] == "凭据不足"
    # 再补一张后可行，且两张各用一次
    add_slip(oid, 5, 0, 100)
    body = client.post(f"/orders/{oid}/solve").json()
    assert body["solvable"] is True
    assert body["min_papers"] == 2
    ids = {v["credential_id"] for v in body["visits"]}
    assert len(ids) == 2


def test_slip_requires_failure_window():
    """未设故障时段的站，纸签不可用。"""
    oid = make_order(station_sequence=[9], segment_min_times=[10, 10], end_time=100)
    add_slip(oid, 9, 5, 50)
    body = client.post(f"/orders/{oid}/solve").json()
    assert body["solvable"] is False


def test_segment_min_time_enforced():
    """打卡间隔小于段最短耗时 → 无解。"""
    oid = make_order(station_sequence=[1, 2], segment_min_times=[100, 100, 100], end_time=1000)
    add_punch(oid, 1, 100)
    add_punch(oid, 2, 150)  # 距上一站仅 50 秒 < 100
    body = client.post(f"/orders/{oid}/solve").json()
    assert body["solvable"] is False


# ---------------------------------------------------------------- 核准与更正

def approve_demo(oid):
    r = client.post(f"/orders/{oid}/approve", json={
        "credentials": [
            {"kind": "punch", "id": 1},
            {"kind": "punch", "id": 2},
            {"kind": "slip", "id": 1},
            {"kind": "punch", "id": 3},
            {"kind": "slip", "id": 2},
        ]
    })
    assert r.status_code == 200, r.text
    return r.json()


def test_approve_flow():
    oid = demo_order()
    add_slip(oid, 103, 950, 1000)
    add_slip(oid, 104, 1600, 1800)
    body = approve_demo(oid)
    assert body["status"] == "APPROVED"
    assert body["status_label"] == "已核准"
    assert [p["time"] for p in body["plan"]] == [300, 650, 950, 1300, 1600]


def test_approve_rejects_wrong_station_credential():
    oid = demo_order()
    add_slip(oid, 103, 950, 1000)
    add_slip(oid, 104, 1600, 1800)
    r = client.post(f"/orders/{oid}/approve", json={
        "credentials": [
            {"kind": "punch", "id": 2},  # 站102 的打卡错放到第 1 次过站（站101）
            {"kind": "punch", "id": 1},
            {"kind": "slip", "id": 1},
            {"kind": "punch", "id": 3},
            {"kind": "slip", "id": 2},
        ]
    })
    assert r.status_code == 400
    assert "站号不符" in str(r.json()["detail"])


def test_approve_rejects_reused_credential():
    oid = make_order(station_sequence=[5, 5], segment_min_times=[1, 1, 1], end_time=10)
    add_slip(oid, 5, 0, 100)
    set_window(oid, 5, 0, 100)
    r = client.post(f"/orders/{oid}/approve", json={
        "credentials": [{"kind": "slip", "id": 1}, {"kind": "slip", "id": 1}]
    })
    assert r.status_code == 400
    assert "重复使用" in str(r.json()["detail"])


def test_approve_rejects_segment_violation():
    oid = make_order(station_sequence=[1, 2], segment_min_times=[100, 100, 100], end_time=1000)
    add_punch(oid, 1, 100)
    add_punch(oid, 2, 150)
    r = client.post(f"/orders/{oid}/approve", json={
        "credentials": [{"kind": "punch", "id": 1}, {"kind": "punch", "id": 2}]
    })
    assert r.status_code == 400
    assert "最短耗时" in str(r.json()["detail"])


def test_correction_keeps_valid_approval():
    """更正后原凭据仍满足 → 核准仍有效。"""
    oid = demo_order()
    add_slip(oid, 103, 950, 1000)
    add_slip(oid, 104, 1600, 1800)
    approve_demo(oid)
    resp = set_window(oid, 104, 1550, 2000)  # 纸签2 [1600,1800] 仍落在故障时段内
    assert resp["review"]["result"] == "VALID"
    assert resp["review"]["result_label"] == "核准仍有效"
    assert resp["order_status"] == "APPROVED"


def test_correction_triggers_pending_review_and_keeps_records():
    """更正后原凭据不再满足 → 待复核；原核准与旧故障时段记录照留。"""
    oid = demo_order()
    add_slip(oid, 103, 950, 1000)
    add_slip(oid, 104, 1600, 1800)
    approve_demo(oid)
    resp = set_window(oid, 103, 1100, 1600)  # 纸签1 [950,1000] 与新故障时段无交集
    assert resp["review"]["result"] == "PENDING_REVIEW"
    assert resp["review"]["result_label"] == "待复核"
    assert resp["order_status"] == "PENDING_REVIEW"

    detail = client.get(f"/orders/{oid}").json()
    assert detail["status_label"] == "待复核"
    assert len(detail["approvals"]) == 1            # 原核准记录照留
    assert len(detail["reviews"]) == 1
    history = detail["failure_window_history"]
    assert len([w for w in history if w["station"] == 103]) == 2  # 旧版本保留
    old = [w for w in history if w["station"] == 103 and not w["active"]]
    assert old and (old[0]["start"], old[0]["end"]) == (900, 1600)


def test_reapprove_after_correction():
    """待复核后裁判换用新凭据可重新核准。"""
    oid = make_order(end_time=2100)
    add_punch(oid, 101, 300)
    add_punch(oid, 102, 650)
    add_punch(oid, 102, 1300)
    set_window(oid, 103, 900, 1600)
    set_window(oid, 104, 1500, 2000)
    add_slip(oid, 103, 950, 1000)   # 纸签#1
    add_slip(oid, 104, 1600, 1800)  # 纸签#2
    approve_demo(oid)
    set_window(oid, 103, 1100, 1600)  # → 待复核，纸签#1 失效
    # 选手补交新纸签；第 4 次过站（站102）相应改用更晚的打卡
    new_slip = add_slip(oid, 103, 1100, 1150)
    late_punch = add_punch(oid, 102, 1400)
    r = client.post(f"/orders/{oid}/approve", json={
        "credentials": [
            {"kind": "punch", "id": 1},
            {"kind": "punch", "id": 2},
            {"kind": "slip", "id": new_slip},
            {"kind": "punch", "id": late_punch},
            {"kind": "slip", "id": 2},
        ]
    })
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "APPROVED"
    assert [p["time"] for p in r.json()["plan"]] == [300, 650, 1100, 1400, 1700]
    detail = client.get(f"/orders/{oid}").json()
    assert len(detail["approvals"]) == 2  # 两次核准都留档


def test_approve_wrong_count():
    oid = demo_order()
    r = client.post(f"/orders/{oid}/approve", json={
        "credentials": [{"kind": "punch", "id": 1}]
    })
    assert r.status_code == 400


def test_missing_order_404():
    assert client.get("/orders/999").status_code == 404
    assert client.post("/orders/999/solve").status_code == 404
