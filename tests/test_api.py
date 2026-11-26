"""关键流程测试：排计划、记账、补录替换、超额撤计划、18 场上限。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.planner import select_optional_sessions

DAY = "2026-11-26"


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def setup_basic(client: TestClient):
    """两件展品 + 5 场（2 必开 3 可选）。"""
    assert client.post("/exhibits", json={"code": "A", "name": "画卷A", "daily_quota": 100}).status_code == 201
    assert client.post("/exhibits", json={"code": "B", "name": "古籍B", "daily_quota": 50}).status_code == 201
    sessions = [
        {"code": "S1", "seq": 1, "mandatory": True, "estimates": {"A": 20, "B": 10}},
        {"code": "S2", "seq": 2, "mandatory": True, "estimates": {"A": 20, "B": 10}},
        {"code": "S3", "seq": 3, "mandatory": False, "estimates": {"A": 30, "B": 10}},
        {"code": "S4", "seq": 4, "mandatory": False, "estimates": {"A": 30, "B": 25}},
        {"code": "S5", "seq": 5, "mandatory": False, "estimates": {"A": 10, "B": 5}},
    ]
    r = client.post(f"/sessions?day={DAY}", json=sessions)
    assert r.status_code == 201, r.text
    return r


def planned(client, kind=None):
    plan = client.get(f"/plan/current?day={DAY}").json()
    assert plan is not None
    items = plan["items"]
    if kind:
        items = [i for i in items if i["kind"] == kind]
    return [i["session_code"] for i in items]


def test_initial_plan_fills_mandatory_then_max_optional(client):
    r = setup_basic(client)
    plan = r.json()["plan_result"]["plan"]
    kinds = {i["session_code"]: i["kind"] for i in plan["items"]}
    # 必开排足
    assert kinds["S1"] == kinds["S2"] == "mandatory"
    # 必开占 A40/B20，余 A60/B30；S3+S4 需 A60/B35 超 B，S3+S5=A40/B15、S4+S5=A40/B30 均可，
    # 最多可选 2 场，同数量时优先顺序靠前 → S3、S5
    assert planned(client, "optional") == ["S3", "S5"]
    assert planned(client, "mandatory") == ["S1", "S2"]


def test_record_deducts_estimate_and_removes_from_plan(client):
    setup_basic(client)
    r = client.post(f"/lighting-records?day={DAY}", json={"session_code": "S1"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["kind"] == "estimated"
    assert body["applied_amounts"] == {"A": 20.0, "B": 10.0}
    assert body["usage_after"] == {"A": 20.0, "B": 10.0}
    # S1 已亮 → 移出计划
    assert "S1" not in planned(client)
    # 已用 A20/B10 + 必开 S2 A20/B10 → 余 A60/B30，可选仍 S3+S5
    assert planned(client, "optional") == ["S3", "S5"]


def test_correction_replaces_original_deduction(client):
    setup_basic(client)
    client.post(f"/lighting-records?day={DAY}", json={"session_code": "S1"})
    # 更正实测：A 实际 35（原扣 20），B 实际 5（原扣 10）
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S1", "amounts": {"A": 35, "B": 5}, "note": "更正实测"},
    )
    body = r.json()
    assert body["kind"] == "actual"
    assert body["replaced"]["amounts"] == {"A": 20.0, "B": 10.0}
    assert body["usage_after"] == {"A": 35.0, "B": 5.0}
    # 旧记录留痕且不再计入
    records = client.get(f"/lighting-records?day={DAY}").json()
    assert len(records) == 2
    assert [r["active"] for r in records] == [False, True]
    # 已用 A35/B5 + 必开 S2 A20/B10 → 余 A45/B35；S3+S4=A60 超 → 最优 S4+S5=A40/B30 或 S3+S5=A40/B15
    assert len(planned(client, "optional")) == 2


def test_over_quota_keeps_record_and_withdraws_plan(client):
    setup_basic(client)
    # S1 实测爆表：已用 A95 + 剩余必开 S2 预计 A20 = 115 > 100
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S1", "amounts": {"A": 95, "B": 10}},
    )
    body = r.json()
    # 照常记账
    assert body["usage_after"] == {"A": 95.0, "B": 10.0}
    # 撤下旧计划并指出超额展品
    assert body["plan_result"]["plan_status"] == "withdrawn"
    over = body["plan_result"]["over_quota_exhibits"]
    assert [o["code"] for o in over] == ["A"]
    assert over[0]["used"] == 95.0 and over[0]["committed_mandatory"] == 20.0
    assert client.get(f"/plan/current?day={DAY}").json() is None
    # 总览同样指出超额
    status = client.get(f"/status?day={DAY}").json()
    assert [o["code"] for o in status["over_quota_exhibits"]] == ["A"]
    # 更正回正常值后重新排出计划
    r2 = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S1", "amounts": {"A": 20, "B": 10}},
    )
    assert r2.json()["plan_result"]["plan_status"] == "active"
    assert planned(client, "mandatory") == ["S2"]


def test_session_cap_18(client):
    client.post("/exhibits", json={"code": "A", "name": "a", "daily_quota": 10000})
    sessions = [
        {"code": f"S{i}", "seq": i, "mandatory": False, "estimates": {"A": 1}}
        for i in range(1, 19)
    ]
    assert client.post(f"/sessions?day={DAY}", json=sessions).status_code == 201
    r = client.post(
        f"/sessions?day={DAY}",
        json=[{"code": "S19", "seq": 18, "mandatory": False, "estimates": {"A": 1}}],
    )
    # seq 18 已被占用且总数超限
    assert r.status_code == 400
    r = client.post(
        f"/sessions?day={DAY}",
        json=[{"code": "S19", "seq": 19, "mandatory": False, "estimates": {"A": 1}}],
    )
    assert r.status_code == 422  # seq 上限校验


def test_unknown_exhibit_rejected(client):
    client.post("/exhibits", json={"code": "A", "name": "a", "daily_quota": 10})
    r = client.post(
        f"/sessions?day={DAY}",
        json=[{"code": "S1", "seq": 1, "mandatory": True, "estimates": {"ZZ": 1}}],
    )
    assert r.status_code == 400


def test_planner_exact_max_count():
    # 4 可选，容量 10：单件 6，两两组合 12 超 → 最多 1 件
    opts = [{"code": f"o{i}", "seq": i, "estimates": {"A": 6}} for i in range(1, 5)]
    assert select_optional_sessions(opts, {}, {"A": 10}) == ["o1"]
    # 混合：容量 10，[6,4,4,6] → 最多 2 件，优先靠前 → o1? 6+4=10 → o1,o2
    opts = [
        {"code": "o1", "seq": 1, "estimates": {"A": 6}},
        {"code": "o2", "seq": 2, "estimates": {"A": 4}},
        {"code": "o3", "seq": 3, "estimates": {"A": 4}},
        {"code": "o4", "seq": 4, "estimates": {"A": 6}},
    ]
    assert select_optional_sessions(opts, {}, {"A": 10}) == ["o1", "o2"]
    # 多维约束：A、B 双额度
    opts = [
        {"code": "o1", "seq": 1, "estimates": {"A": 5, "B": 5}},
        {"code": "o2", "seq": 2, "estimates": {"A": 5}},
        {"code": "o3", "seq": 3, "estimates": {"B": 5}},
    ]
    assert select_optional_sessions(opts, {}, {"A": 10, "B": 5}) == ["o1", "o2"]
    # 必开已超额 → 空
    assert select_optional_sessions(opts, {"A": 99}, {"A": 10, "B": 5}) == []
