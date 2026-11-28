#!/usr/bin/env python3
"""演示脚本：纸签补证 + 更正后待复核（对应 /docs 的手工演示流程）。

用法：先启动服务（docker compose up 或 uvicorn app.main:app），再运行
    python scripts/demo.py [base_url]
"""
import json
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"


def step(title, resp):
    body = resp.json()
    print(f"\n=== {title} ===")
    print(f"HTTP {resp.status_code}")
    print(json.dumps(body, ensure_ascii=False, indent=2))
    return body


def main():
    c = httpx.Client(base_url=BASE, timeout=10)

    # 1. 录入核定单：5 次过站（站102 经过两次），6 段最短耗时
    order = step("1. 录入核定单", c.post("/orders", json={
        "athlete_name": "张三",
        "start_time": 0,
        "end_time": 1900,
        "station_sequence": [101, 102, 103, 102, 104],
        "segment_min_times": [300, 350, 300, 300, 300, 300],
    }))
    oid = order["id"]

    # 2. 录入电子打卡（103、104 两站打卡机故障，无打卡记录）
    punch_ids = []
    for station, t in [(101, 300), (102, 650), (102, 1300)]:
        body = step(f"2. 录入电子打卡 站{station}@{t}",
                    c.post(f"/orders/{oid}/punches", json={"station": station, "time": t}))
        punch_ids.append(body["id"])

    # 3. 登记故障时段
    step("3. 登记站103故障时段 [900,1600]",
         c.put(f"/orders/{oid}/failure-windows/103", json={"start": 900, "end": 1600}))
    step("3. 登记站104故障时段 [1500,2000]",
         c.put(f"/orders/{oid}/failure-windows/104", json={"start": 1500, "end": 2000}))

    # 4. 补证前求解 → 凭据不足
    step("4. 补证前求解 → 凭据不足", c.post(f"/orders/{oid}/solve"))

    # 5. 纸签补证
    s1 = step("5. 纸签补证 站103 [950,1000]",
              c.post(f"/orders/{oid}/slips", json={"station": 103, "start": 950, "end": 1000}))
    s2 = step("5. 纸签补证 站104 [1600,1800]",
              c.post(f"/orders/{oid}/slips", json={"station": 104, "start": 1600, "end": 1800}))

    # 6. 再求解 → 最少 2 张纸签的完赛方案
    step("6. 补证后求解 → 最少纸签方案", c.post(f"/orders/{oid}/solve"))

    # 7. 裁判按站序指定凭据核准
    step("7. 按站序指定凭据核准", c.post(f"/orders/{oid}/approve", json={
        "credentials": [
            {"kind": "punch", "id": punch_ids[0]},
            {"kind": "punch", "id": punch_ids[1]},
            {"kind": "slip", "id": s1["id"]},
            {"kind": "punch", "id": punch_ids[2]},
            {"kind": "slip", "id": s2["id"]},
        ]
    }))

    # 8. 更正站104故障时段：原凭据仍满足 → 核准仍有效
    step("8. 更正站104故障时段为 [1550,2000] → 核准仍有效",
         c.put(f"/orders/{oid}/failure-windows/104", json={"start": 1550, "end": 2000}))

    # 9. 更正站103故障时段：纸签1 区间不再落在故障时段内 → 待复核
    step("9. 更正站103故障时段为 [1100,1600] → 待复核",
         c.put(f"/orders/{oid}/failure-windows/103", json={"start": 1100, "end": 1600}))

    # 10. 查看核定单：原核准、复核日志、旧故障时段全部留档
    step("10. 核定单详情（原记录照留）", c.get(f"/orders/{oid}"))


if __name__ == "__main__":
    main()
