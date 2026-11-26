"""排计划核心逻辑（纯函数，便于单测）。

规则：
- 必开场全部排入计划；
- 在“已用量 + 必开场预计用量”基础上，精确选出不超各件展品剩余额度的
  最多可选场次（多维背包，场次 <= 18，分支限界求解）；
- 同数量时按场次顺序优先保留排前的场次。

连续更正优化（PlanCache / BreakpointTable）：
- 展务常连续更正同一件展品的实测读数；当待排场次与其他展品余量都没变时，
  首次求解后把“其他展品约束下的全部可行可选场子集”按该展品的消耗量整理成
  断点表缓存起来；
- 之后该展品余量再变，只需按新余量在断点表上二分查表，不再搜索场次组合，
  选出的仍是当时条件下的最优计划（最多场次、同数量场序优先）；
- 场次或其他展品余量变动后条件指纹改变，缓存自动不命中并按新数据重建。
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
from bisect import bisect_right
from dataclasses import dataclass

EPS = 1e-9


def _lex_better(mask: int, other: int) -> bool:
    """场序字典序比较：两者场次数量相同时，掩码 mask 是否比 other 更优。

    位 j 对应按 seq 升序的第 j 个可选场，靠前台次优先入选。两个掩码
    popcount 相同，故在“最低差异位”上为 1 的一方，是在更靠前的场次取得
    入选、并在更靠后处对称地让出一个席位，字典序更优。不能直接比较整数
    大小：同 popcount 下整数大小与字典序方向并不一致（如 0b1001101 与
    0b0011110，前者整数大却更优）。
    """
    if mask == other:
        return False
    low = (mask ^ other) & -(mask ^ other)  # 最低差异位
    return bool(mask & low)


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


# ------------------------------------------------- 单展品连续更正的断点表缓存


@dataclass(frozen=True)
class CacheKey:
    day: str
    variable: str
    fingerprint: str


def cache_fingerprint(
    day: str,
    variable: str,
    pending_sessions: list[dict],
    quotas: dict[str, float],
    used: dict[str, float],
) -> str:
    """条件指纹：待排场次（含顺序/必开/预计用量）、各件额度、其他展品已用量。

    变量展品自身的已用量（即其剩余余量）不进指纹——它正是连续更正中反复
    变化的查询参数；其余任一条件变化都会改变指纹从而使缓存失效。
    """
    payload = {
        "day": day,
        "variable": variable,
        "sessions": [
            [
                s["code"],
                s["seq"],
                1 if s["mandatory"] else 0,
                sorted((c, float(v)) for c, v in s["estimates"].items()),
            ]
            for s in sorted(pending_sessions, key=lambda s: s["seq"])
        ],
        "quotas": sorted((c, float(v)) for c, v in quotas.items()),
        "used_other": sorted(
            (c, float(u)) for c, u in used.items() if c != variable
        ),
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


class BreakpointTable:
    """变量展品不同剩余余量下的最优可选场子集断点表（按场次数量分层）。

    对每个可行的场次数量 k，按变量展品消耗量分档（thresholds[k] 递增），
    并预计算 prefix_best[k][j]：消耗量不超过 thresholds[k][j] 的全部数量为 k
    的可行子集中，字典序最优的位掩码（位 j 对应按 seq 升序的第 j 个可选场，
    靠前台次优先，规则见 _lex_better）。
    查询时对各层二分定位余量允许的最后一档、取其前缀最优，再选场次数量
    最大的一层——与 select_optional_sessions 的“最多场次、同数量场序优先”
    规则完全等价，且查询只做二分、不再扫描场次组合。
    """

    def __init__(
        self,
        per_count: list[tuple[list[float], list[int]]],
        codes: list[str],
    ):
        self.per_count = per_count  # 下标 k = 场次数量，元素 = (消耗量档, 前缀最优掩码)
        self.codes = codes

    def query(self, cap: float) -> list[str]:
        """按变量展品的剩余余量 cap 返回最优可选场 code（按 seq 升序）。"""
        if cap < -EPS:
            return []
        best_mask = 0
        for thresholds, prefix_best in self.per_count:
            if not thresholds:
                continue  # 该数量不可行，继续尝试更大的数量
            # 该层（固定场次数量）内余量允许的最后一个消耗量档
            j = bisect_right(thresholds, cap + EPS) - 1
            if j < 0:
                break  # 数量更大的层最小消耗量只增不减，后续均不可行
            best_mask = prefix_best[j]  # 逐层向上，场次数量更大即更优
        return [
            self.codes[j]
            for j in range(len(self.codes))
            if best_mask & (1 << j)
        ]


def build_breakpoint_table(
    optional: list[dict],
    exhibits: list[str],
    variable: str,
    caps: dict[str, float],
) -> BreakpointTable:
    """枚举“其他展品容量约束”下的全部可行可选场子集，建变量展品断点表。

    枚举时只检查非变量展品的容量（变量展品的余量是查询参数，不参与剪枝）；
    可选场 <= 18，子集数上限 2^18 ≈ 26 万，一次建表与一次背包搜索同量级。
    """
    items = sorted(optional, key=lambda s: s["seq"])
    n = len(items)
    vi = exhibits.index(variable)
    fixed_idx = [k for k, e in enumerate(exhibits) if e != variable]
    vecs = [[float(s["estimates"].get(e, 0.0)) for e in exhibits] for s in items]

    # rows[k]：数量为 k 的全部可行子集 (变量展品消耗量, 掩码)
    rows: list[list[tuple[float, int]]] = [[] for _ in range(n + 1)]
    chosen: list[int] = []
    used = [0.0] * len(exhibits)

    def dfs(i: int) -> None:
        if i == n:
            # math.fsum 保证同一组用量的求和结果确定，便于按等值分组
            cost = math.fsum(vecs[j][vi] for j in chosen)
            mask = 0
            for j in chosen:
                mask |= 1 << j
            rows[len(chosen)].append((cost, mask))
            return
        vec = vecs[i]
        fits = True
        for k in fixed_idx:
            if used[k] + vec[k] > caps[exhibits[k]] + EPS:
                fits = False
                break
        if fits:
            for k in fixed_idx:
                used[k] += vec[k]
            chosen.append(i)
            dfs(i + 1)
            chosen.pop()
            for k in fixed_idx:
                used[k] -= vec[k]
        dfs(i + 1)

    dfs(0)

    # 每个数量层独立建断点：按变量展品消耗量分档收集可行掩码，再预计算
    # 前缀字典序最优——某掩码虽非本档最优，却可能在更大余量下成为全局最优
    # （同档存在更省量但字典序更差的组合时），故前缀链要保留每次更优点。
    # 查询时二分定位余量档、直接取前缀最优，不再扫描场次组合。
    per_count: list[tuple[list[float], list[int]]] = []
    for k in range(n + 1):
        layer = rows[k]
        if not layer:
            per_count.append(([], []))
            continue
        layer.sort(key=lambda r: r[0])
        thresholds: list[float] = []
        prefix_best: list[int] = []
        best_so_far: int | None = None
        i = 0
        while i < len(layer):
            t = layer[i][0]
            j = i
            while j < len(layer) and layer[j][0] == t:
                m = layer[j][1]
                if best_so_far is None or _lex_better(m, best_so_far):
                    best_so_far = m
                j += 1
            thresholds.append(t)
            prefix_best.append(best_so_far)
            i = j
        per_count.append((thresholds, prefix_best))

    return BreakpointTable(per_count, [s["code"] for s in items])


class _CacheView:
    """事务内缓存视图：本事务新建的表先暂存，提交后才并入全局缓存。"""

    def __init__(self, cache: "PlanCache"):
        self._cache = cache
        self._staged: dict[CacheKey, BreakpointTable] = {}
        self.hits = 0
        self.builds = 0

    def get_or_build(
        self, key: CacheKey, builder
    ) -> tuple[BreakpointTable, bool]:
        """返回 (断点表, 是否命中缓存)。未命中则调用 builder 建表并暂存。"""
        table = self._staged.get(key)
        if table is None:
            table = self._cache._get(key)
        if table is not None:
            self.hits += 1
            return table, True
        table = builder()
        self._staged[key] = table
        self.builds += 1
        return table, False

    def _discard(self) -> None:
        self._staged.clear()


class PlanCache:
    """进程内断点表缓存（一次服务运行期间有效）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tables: dict[CacheKey, BreakpointTable] = {}
        self.total_hits = 0
        self.total_builds = 0

    def view(self) -> _CacheView:
        return _CacheView(self)

    def _get(self, key: CacheKey) -> BreakpointTable | None:
        with self._lock:
            return self._tables.get(key)

    def commit_view(self, view: _CacheView) -> None:
        """事务成功后：暂存的断点表并入全局，命中/建表计数一并入账。"""
        with self._lock:
            for key, table in view._staged.items():
                self._tables[key] = table
            self.total_hits += view.hits
            self.total_builds += view.builds
        view._staged.clear()

    def discard_view(self, view: _CacheView) -> None:
        """事务失败：暂存表与本次统计全部丢弃，失败请求不影响后续排程。"""
        view._discard()

    def clear(self) -> None:
        with self._lock:
            self._tables.clear()

    def stats(self) -> dict:
        with self._lock:
            return {
                "tables": len(self._tables),
                "total_hits": self.total_hits,
                "total_builds": self.total_builds,
            }
