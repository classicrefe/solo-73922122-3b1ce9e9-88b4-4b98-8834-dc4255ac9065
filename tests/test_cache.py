"""连续更正优化测试：断点表缓存、跳过搜索、条件变动重排、失败回滚、等价性。"""
from __future__ import annotations

import random

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app import planner as planner_mod
from app.planner import (
    BreakpointTable,
    build_breakpoint_table,
    cache_fingerprint,
    select_optional_sessions,
)

DAY = "2026-11-26"


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def setup_basic(client: TestClient):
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
    # S1 先按预计量记账：A、B 同时变化 → 走完整背包搜索，不建缓存
    r = client.post(f"/lighting-records?day={DAY}", json={"session_code": "S1"})
    assert r.status_code == 201, r.text


def optional_codes(client):
    plan = client.get(f"/plan/current?day={DAY}").json()
    assert plan is not None
    return [i["session_code"] for i in plan["items"] if i["kind"] == "optional"]


def stats(client):
    return client.app.state.plan_cache.stats()


def correct(client, amounts):
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S1", "amounts": amounts},
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_repeated_correction_skips_search_after_first_solve(client, monkeypatch):
    setup_basic(client)
    build_calls = {"n": 0}
    real_build = planner_mod.build_breakpoint_table

    def counting_build(*args, **kwargs):
        build_calls["n"] += 1
        return real_build(*args, **kwargs)

    monkeypatch.setattr(planner_mod, "build_breakpoint_table", counting_build)
    # main 模块内是直接引用，需同步替换
    monkeypatch.setattr("app.main.build_breakpoint_table", counting_build)

    before = stats(client)
    # 首次只更正 A（B 读数不变）：建一次断点表（一次枚举），之后不再搜索
    correct(client, {"A": 35, "B": 10})
    after_first = stats(client)
    assert build_calls["n"] == 1
    assert after_first["total_builds"] == before["total_builds"] + 1
    assert after_first["total_hits"] == before["total_hits"]
    assert optional_codes(client) == ["S3", "S5"]

    # 继续更正 A，跨过选场门槛：A 余量被压到 25，S3/S4 均排不进，只剩 S5
    correct(client, {"A": 55, "B": 10})
    assert build_calls["n"] == 1  # 没有再搜索场次组合
    assert stats(client)["total_hits"] == after_first["total_hits"] + 1
    assert stats(client)["total_builds"] == after_first["total_builds"]
    assert optional_codes(client) == ["S5"]

    # 读数回落，计划恢复为 S3、S5，仍然只查表
    correct(client, {"A": 10, "B": 10})
    assert build_calls["n"] == 1
    assert stats(client)["total_hits"] == after_first["total_hits"] + 2
    assert optional_codes(client) == ["S3", "S5"]


def test_condition_change_forces_new_solve(client):
    setup_basic(client)
    correct(client, {"A": 35, "B": 10})  # 为 A 建表
    after_a = stats(client)

    # 更正另一件展品 B：变量不同，按新条件建 B 的断点表
    correct(client, {"A": 35, "B": 30})
    after_b = stats(client)
    assert after_b["total_builds"] == after_a["total_builds"] + 1
    # B 已用 30 + 必开 S2 占 10 = 40，余 10：S3(B10)+S5(B5)=15 超 → 只能选 S3
    assert optional_codes(client) == ["S3"]

    # 同时更正 A、B 两件展品：不满足“单件变化”，回退完整背包搜索
    before = stats(client)
    correct(client, {"A": 20, "B": 15})
    after = stats(client)
    assert after["total_hits"] == before["total_hits"]
    assert after["total_builds"] == before["total_builds"]
    assert optional_codes(client) == ["S3", "S5"]


def test_pending_sessions_change_invalidates_cached_fingerprint(client, monkeypatch):
    setup_basic(client)
    correct(client, {"A": 35, "B": 10})  # A 建表
    # 再登记一场可选场（当天 5 场 -> 6 场，未超 18 上限）
    r = client.post(
        f"/sessions?day={DAY}",
        json=[{"code": "S6", "seq": 6, "mandatory": False, "estimates": {"A": 5, "B": 5}}],
    )
    assert r.status_code == 201, r.text

    build_calls = {"n": 0}
    real_build = planner_mod.build_breakpoint_table

    def counting_build(*args, **kwargs):
        build_calls["n"] += 1
        return real_build(*args, **kwargs)

    monkeypatch.setattr("app.main.build_breakpoint_table", counting_build)
    # 待排场次已变 → 指纹不命中，必须按新数据重建
    correct(client, {"A": 40, "B": 10})
    assert build_calls["n"] == 1
    # 新场次 S6 参与排程：A 余 40、B 余 30，S3+S5+S6 = A45 超，S5+S6 可排，
    # 而 S3+S5 两场更优 → 仍最多两场 S3、S5（验证按新条件精确求解）
    assert optional_codes(client) == ["S3", "S5"]


def test_failed_request_rolls_back_and_keeps_cache_clean(client):
    setup_basic(client)
    correct(client, {"A": 35, "B": 10})
    before = stats(client)
    records_before = len(client.get(f"/lighting-records?day={DAY}").json())
    plan_before = client.get(f"/plan/current?day={DAY}").json()["id"]

    # 引用未登记展品 → 400，事务整体回滚
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S1", "amounts": {"A": 60, "ZZ": 1}},
    )
    assert r.status_code == 400
    # 失败请求不写入记录、不改计划、不污染缓存统计
    assert len(client.get(f"/lighting-records?day={DAY}").json()) == records_before
    assert client.get(f"/plan/current?day={DAY}").json()["id"] == plan_before
    assert stats(client) == before

    # 后续更正仍按当前真实数据排程（缓存命中不受失败请求影响）
    correct(client, {"A": 55, "B": 10})
    assert optional_codes(client) == ["S5"]
    assert stats(client)["total_hits"] == before["total_hits"] + 1


def test_over_quota_then_recovery_uses_cache_afterwards(client):
    setup_basic(client)
    # 更正到超额：A95 + 必开 S2 预计 20 = 115 > 100，撤计划且不查缓存
    r = correct(client, {"A": 95, "B": 10})
    assert r["plan_result"]["plan_status"] == "withdrawn"
    assert client.get(f"/plan/current?day={DAY}").json() is None
    over_stats = stats(client)
    # 更正回额度内：单件变化，建表并恢复计划
    r = correct(client, {"A": 20, "B": 10})
    assert r["plan_result"]["plan_status"] == "active"
    assert stats(client)["total_builds"] == over_stats["total_builds"] + 1
    assert [
        i["session_code"]
        for i in client.get(f"/plan/current?day={DAY}").json()["items"]
        if i["kind"] == "mandatory"
    ] == ["S2"]
    # 再更正直接命中
    correct(client, {"A": 30, "B": 10})
    assert stats(client)["total_hits"] >= 1


def test_fingerprint_changes_with_other_exhibit_usage():
    pending = [
        {"code": "S3", "seq": 3, "mandatory": False, "estimates": {"A": 30, "B": 10}},
    ]
    quotas = {"A": 100.0, "B": 50.0}
    fp1 = cache_fingerprint(DAY, "A", pending, quotas, {"A": 20.0, "B": 10.0})
    # 变量展品 A 自身用量变化不影响指纹（它是查询参数）
    fp2 = cache_fingerprint(DAY, "A", pending, quotas, {"A": 55.0, "B": 10.0})
    assert fp1 == fp2
    # 其他展品 B 的用量变化 → 指纹变化
    fp3 = cache_fingerprint(DAY, "A", pending, quotas, {"A": 20.0, "B": 12.0})
    assert fp3 != fp1
    # 待排场次变化 → 指纹变化
    pending2 = pending + [
        {"code": "S4", "seq": 4, "mandatory": False, "estimates": {"A": 30, "B": 25}}
    ]
    assert cache_fingerprint(DAY, "A", pending2, quotas, {"A": 20.0, "B": 10.0}) != fp1


def test_breakpoint_table_matches_reference_planner_randomized():
    """随机实例：断点表在任意变量展品余量下都与原背包求解结果一致。"""
    rng = random.Random(20261126)
    for trial in range(300):
        n_ex = rng.randint(1, 3)
        exhibits = [chr(ord("A") + k) for k in range(n_ex)]
        quotas = {e: float(rng.randint(20, 120)) for e in exhibits}
        n_sess = rng.randint(0, 12)
        optional = [
            {
                "code": f"o{i}",
                "seq": i + 1,
                "estimates": {
                    e: float(rng.randint(0, 15)) for e in exhibits if rng.random() > 0.3
                },
            }
            for i in range(n_sess)
        ]
        for variable in exhibits:
            # 其他展品给一个随机的已占用量（固定约束），变量展品留作扫描
            base = {
                e: (float(rng.randint(0, 20)) if e != variable else 0.0)
                for e in exhibits
            }
            caps = {e: quotas[e] - base[e] for e in exhibits}
            if any(c < 0 for c in caps.values()):
                continue
            table: BreakpointTable = build_breakpoint_table(
                optional, exhibits, variable, caps
            )
            var_cap = max(0.0, caps[variable])
            # 扫描变量展品在建表 cap 以内的非负余量（真实流程中负余量走超额
            # 撤计划，不查断点表）：0、各子集消耗量附近、cap 的若干比例档
            probe_caps = [0.0, 0.5, var_cap]
            for s in optional:
                v = float(s["estimates"].get(variable, 0.0))
                if v <= var_cap + 1e-9:
                    probe_caps.append(v)
            probe_caps += [var_cap * f for f in (0.25, 0.5, 0.75, 1.0)]
            for cv in probe_caps:
                got = table.query(cv)
                # 对照：变量展品 cap 直接取 cv（base 中变量占用保持 0），
                # 其他展品的固定 cap 与建表完全一致
                ref_base = dict(base)
                ref_base[variable] = quotas[variable] - cv
                expected = select_optional_sessions(optional, ref_base, quotas)
                assert got == expected, (
                    f"trial={trial} variable={variable} cap={cv} "
                    f"got={got} expected={expected}"
                )
