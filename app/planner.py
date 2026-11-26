"""排计划核心逻辑（纯函数，便于单测）。

规则：
- 必开场全部排入计划；
- 在“已用量 + 必开场预计用量”基础上，精确选出不超各件展品剩余额度的
  最多可选场次（多维背包，场次 <= 18，分支限界求解）；
- 同数量时按场次顺序优先保留排前的场次。
"""
from __future__ import annotations

EPS = 1e-9


def select_optional_sessions(
    optional: list[dict],
    base: dict[str, float],
    quotas: dict[str, float],
) -> list[str]:
    """从 optional（含 code/seq/estimates）中选出可开灯的最多场次编码。

    base: 各展品已被占用的量（已用量 + 必开场预计用量）。
    返回选中场次的 code 列表（按 seq 升序）。
    """
    exhibits = list(quotas)
    caps = [quotas[e] - base.get(e, 0.0) for e in exhibits]
    if any(c < -EPS for c in caps):
        # 必开场已超额（调用方负责撤计划），可选场一个也排不进
        return []

    items = sorted(optional, key=lambda s: s["seq"])
    vecs = [[float(s["estimates"].get(e, 0.0)) for e in exhibits] for s in items]
    n = len(items)

    best: list[int] = []
    chosen: list[int] = []
    used = [0.0] * len(exhibits)

    def dfs(i: int) -> None:
        nonlocal best
        # 即使把剩余场次全选也无法超过当前最优，剪枝
        if len(chosen) + (n - i) <= len(best):
            return
        if i == n:
            best = chosen.copy()
            return
        # 先走“选入”分支：同数量时自然偏向顺序靠前的场次
        fits = True
        for k, amount in enumerate(vecs[i]):
            if used[k] + amount > caps[k] + EPS:
                fits = False
                break
        if fits:
            for k, amount in enumerate(vecs[i]):
                used[k] += amount
            chosen.append(i)
            dfs(i + 1)
            chosen.pop()
            for k, amount in enumerate(vecs[i]):
                used[k] -= amount
        dfs(i + 1)

    dfs(0)
    return [items[i]["code"] for i in best]
