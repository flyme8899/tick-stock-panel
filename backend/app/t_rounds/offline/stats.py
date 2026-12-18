"""闸 3（P1）：按交易日聚类的有效样本量 / 块自助 / NW-HAC / Holm 校正。

**仅供研究，不构成投资建议；执行须人工确认。**

同一交易日的多轮 T 共享当日行情冲击，彼此并不独立；把它们当 iid 会把标准误
低估、把置信区间收窄。这里提供：

- `date_cluster_effective_n`：按交易日聚类的 `DEFF_date` 与 `n_eff = n / DEFF_date`；
- `moving_block_bootstrap_ci`：按交易日移动块自助（块长至少 5 个交易日）；
- `nw_hac_mean_ci`：Newey-West HAC（默认 lag=5）均值置信区间；
- `holm_bonferroni`：多重检验 Holm 校正；
- `clustered_inference`：把上述四件套成一个可报告的摘要。
"""
from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Final

MIN_BLOCK_DAYS: Final = 5
Z_95: Final = 1.959963984540054


@dataclass(frozen=True, slots=True)
class ClusterEffectiveN:
    n_rounds: int
    n_clusters: int
    deff_date: float | None
    n_eff: float
    mean: float | None
    cluster_se: float | None = None


@dataclass(frozen=True, slots=True)
class BootstrapCI:
    mean: float | None
    low: float | None
    high: float | None
    n_boot: int
    block_days: int
    n_days: int


@dataclass(frozen=True, slots=True)
class HacCI:
    mean: float | None
    se: float | None
    low: float | None
    high: float | None
    lag: int


@dataclass(frozen=True, slots=True)
class HolmResult:
    input_index: int
    raw_p: float
    adjusted: float
    rank: int
    reject: bool


@dataclass(frozen=True, slots=True)
class ClusteredInference:
    n_rounds: int
    n_clusters: int
    mean: float | None
    deff_date: float | None
    n_eff: float
    boot_ci: BootstrapCI | None
    hac_ci: HacCI | None
    nw_se: float | None


def _as_float_list(values: Iterable[float]) -> list[float]:
    out = [float(v) for v in values]
    if any(not math.isfinite(v) for v in out):
        raise ValueError("values 含非有限数")
    return out


def date_cluster_effective_n(
    values: Sequence[float], dates: Sequence[date]
) -> ClusterEffectiveN:
    """按交易日聚类计算 `DEFF_date` 与有效样本量 `n_eff = n / DEFF_date`。"""
    vals = _as_float_list(values)
    dts = list(dates)
    if len(vals) != len(dts):
        raise ValueError(f"values({len(vals)}) 与 dates({len(dts)}) 长度不一致")
    n = len(vals)
    if n == 0:
        return ClusterEffectiveN(0, 0, None, 0.0, None, None)
    groups: dict[date, list[float]] = defaultdict(list)
    for v, d in zip(vals, dts, strict=True):
        groups[d].append(v)
    day_keys = sorted(groups)
    g_count = len(day_keys)
    day_sums = [math.fsum(groups[d]) for d in day_keys]
    day_cnts = [len(groups[d]) for d in day_keys]
    mean = math.fsum(day_sums) / n
    if n < 2 or g_count < 2:
        return ClusterEffectiveN(n, g_count, 1.0, float(n), mean, None)

    s2 = math.fsum((v - mean) ** 2 for d in day_keys for v in groups[d]) / (n - 1)
    var_iid_mean = s2 / n
    cluster_sum_sq = math.fsum(
        (s - c * mean) ** 2 for s, c in zip(day_sums, day_cnts, strict=True)
    )
    var_cluster_mean = cluster_sum_sq * (g_count / (g_count - 1)) / (n * n)
    if var_iid_mean <= 0.0 or not math.isfinite(var_iid_mean):
        deff = 1.0
    else:
        deff = var_cluster_mean / var_iid_mean
        if not math.isfinite(deff) or deff <= 0.0:
            deff = 1.0
    return ClusterEffectiveN(
        n_rounds=n,
        n_clusters=g_count,
        deff_date=deff,
        n_eff=n / deff,
        mean=mean,
        cluster_se=math.sqrt(var_cluster_mean) if var_cluster_mean >= 0 else None,
    )


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    if not sorted_values:
        raise ValueError("empty")
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def moving_block_bootstrap_ci(
    values: Sequence[float],
    dates: Sequence[date],
    *,
    block_days: int = MIN_BLOCK_DAYS,
    n_boot: int = 2000,
    seed: int = 0,
    alpha: float = 0.05,
) -> BootstrapCI:
    """按交易日移动块自助的均值 95% CI；块长必须 >= 5 个交易日。"""
    if block_days < MIN_BLOCK_DAYS:
        raise ValueError(f"block_days 不得小于 {MIN_BLOCK_DAYS} 个交易日, 收到 {block_days}")
    if n_boot <= 0:
        raise ValueError(f"n_boot 必须为正, 收到 {n_boot}")
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"alpha 必须在 (0,1), 收到 {alpha}")
    vals = _as_float_list(values)
    dts = list(dates)
    if len(vals) != len(dts):
        raise ValueError(f"values({len(vals)}) 与 dates({len(dts)}) 长度不一致")
    if not vals:
        return BootstrapCI(None, None, None, n_boot, block_days, 0)

    day_vals: dict[date, list[float]] = defaultdict(list)
    for v, d in zip(vals, dts, strict=True):
        day_vals[d].append(v)
    day_keys = sorted(day_vals)
    g = len(day_keys)
    sums = [math.fsum(day_vals[d]) for d in day_keys]
    cnts = [len(day_vals[d]) for d in day_keys]
    mean = math.fsum(sums) / len(vals)
    # 标准不回绕移动块要求 g > block_days（至少存在 2 个不同起点），
    # 当 block_days >= g 时拒绝输出零宽假 CI，返回 low=high=None。
    if g <= block_days:
        return BootstrapCI(mean, None, None, n_boot, block_days, g)

    rng = random.Random(seed)
    n_starts = g - block_days + 1
    n_blocks = max(1, math.ceil(g / block_days))
    means: list[float] = []
    for _ in range(n_boot):
        total = 0.0
        count = 0
        taken = 0
        for _ in range(n_blocks):
            start = rng.randrange(n_starts)
            for k in range(block_days):
                if taken >= g:
                    break
                idx = start + k
                total += sums[idx]
                count += cnts[idx]
                taken += 1
        if count > 0:
            means.append(total / count)
    if not means:
        return BootstrapCI(mean, None, None, n_boot, block_days, g)
    means.sort()
    return BootstrapCI(
        mean=mean,
        low=_percentile(means, alpha / 2.0),
        high=_percentile(means, 1.0 - alpha / 2.0),
        n_boot=n_boot,
        block_days=block_days,
        n_days=g,
    )


def nw_hac_mean_ci(
    values: Sequence[float], *, lag: int = 5, alpha: float = 0.05
) -> HacCI:
    """Newey-West HAC（Bartlett 核，默认 lag=5）均值置信区间。"""
    if not isinstance(lag, int) or isinstance(lag, bool) or lag < 0:
        raise ValueError(f"lag 必须是非负整数, 收到 {lag!r}")
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"alpha 必须在 (0,1), 收到 {alpha}")
    vals = _as_float_list(values)
    n = len(vals)
    if n == 0:
        return HacCI(None, None, None, None, lag)
    mean = sum(vals) / n
    e = [v - mean for v in vals]
    gamma0 = sum(x * x for x in e) / n
    lrv = gamma0
    usable_lag = min(lag, n - 1)
    for k in range(1, usable_lag + 1):
        gamma_k = sum(e[t] * e[t - k] for t in range(k, n)) / n
        weight = 1.0 - k / (usable_lag + 1.0)
        lrv += 2.0 * weight * gamma_k
    if lrv < 0.0 or not math.isfinite(lrv):
        lrv = gamma0
    se = math.sqrt(max(lrv, 0.0) / n)
    z = _z_for_alpha(alpha)
    return HacCI(mean=mean, se=se, low=mean - z * se, high=mean + z * se, lag=lag)


def _z_for_alpha(alpha: float) -> float:
    if abs(alpha - 0.05) < 1e-12:
        return Z_95
    # 正态分位常用近似（Abramowitz & Stegun 26.2.23 的二分查找实现不依赖 scipy）
    lo, hi = 0.0, 10.0
    target = 1.0 - alpha / 2.0
    for _ in range(80):
        mid = lo + (hi - lo) / 2.0
        cdf = 0.5 * (1.0 + math.erf(mid / math.sqrt(2.0)))
        if cdf < target:
            lo = mid
        else:
            hi = mid
    return lo + (hi - lo) / 2.0


def holm_bonferroni(p_values: Sequence[float], *, alpha: float = 0.05) -> list[HolmResult]:
    """Holm-Bonferroni 逐步下降校正；返回顺序与输入一致。"""
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"alpha 必须在 (0,1), 收到 {alpha}")
    ps: list[float] = []
    for p in p_values:
        pf = float(p)
        if not math.isfinite(pf) or pf < 0.0 or pf > 1.0:
            raise ValueError(f"p 值必须在 [0,1], 收到 {p!r}")
        ps.append(pf)
    m = len(ps)
    if m == 0:
        return []
    order = sorted(range(m), key=lambda i: (ps[i], i))
    results: list[HolmResult | None] = [None] * m
    running = 0.0
    for rank, idx in enumerate(order, start=1):
        adj = (m - rank + 1) * ps[idx]
        running = max(running, adj)
        adjusted = min(1.0, running)
        results[idx] = HolmResult(
            input_index=idx,
            raw_p=ps[idx],
            adjusted=adjusted,
            rank=rank,
            reject=adjusted <= alpha,
        )
    return [r for r in results if r is not None]


def _daily_influence_series(
    values: Sequence[float], dates: Sequence[date]
) -> tuple[list[float], float | None]:
    """按交易日升序构造日级影响函数伪观测序列，使 NW-HAC 严格按交易日计 lag。

    令每日合计 `S_d = sum_{i in d} v_i`、轮数 `n_d`、总样本 `N = sum n_d`、总体均值
    `overall_mean = (sum S_d) / N`，日级中心化影响函数为 `e_d = S_d - n_d * overall_mean`。
    构造伪观测 `z_d = overall_mean + (G / N) * e_d`（`G` 为交易日数）：
    - `mean(z) == overall_mean`；
    - 对 `z_1..z_G` 做 `lag` 阶 Bartlett NW-HAC 所得 SE 精确等于
      `sqrt(sum(e_d^2) + 2 * sum_{k=1..L} w_k * sum(e_d * e_{d-k})) / N`，
      与总样本量 `N` 量纲精确一致、与日内轮次顺序无关。
    """
    vals = _as_float_list(values)
    dts = list(dates)
    if len(vals) != len(dts):
        raise ValueError(f"values({len(vals)}) 与 dates({len(dts)}) 长度不一致")
    n = len(vals)
    if n == 0:
        return [], None
    day_vals: dict[date, list[float]] = defaultdict(list)
    for v, d in zip(vals, dts, strict=True):
        day_vals[d].append(v)
    day_keys = sorted(day_vals)
    g = len(day_keys)
    day_sums = [math.fsum(day_vals[d]) for d in day_keys]
    day_cnts = [len(day_vals[d]) for d in day_keys]
    overall_mean = math.fsum(day_sums) / n
    scale = g / n
    pseudo = [
        overall_mean + scale * (s - c * overall_mean)
        for s, c in zip(day_sums, day_cnts, strict=True)
    ]
    return pseudo, overall_mean


def clustered_inference(
    values: Sequence[float],
    dates: Sequence[date],
    *,
    block_days: int = MIN_BLOCK_DAYS,
    lag: int = 5,
    n_boot: int = 2000,
    seed: int = 0,
    alpha: float = 0.05,
) -> ClusteredInference:
    """一次性产出 DEFF / n_eff / 块自助 CI / 按交易日聚合 NW-HAC CI 的报告摘要。"""
    eff = date_cluster_effective_n(values, dates)
    boot = moving_block_bootstrap_ci(
        values, dates, block_days=block_days, n_boot=n_boot, seed=seed, alpha=alpha
    )
    daily_pseudo, overall_mean = _daily_influence_series(values, dates)
    if not daily_pseudo:
        hac: HacCI | None = None
    elif len(daily_pseudo) < 2:
        hac = HacCI(mean=overall_mean, se=None, low=None, high=None, lag=lag)
    else:
        hac = nw_hac_mean_ci(daily_pseudo, lag=lag, alpha=alpha)
    return ClusteredInference(
        n_rounds=eff.n_rounds,
        n_clusters=eff.n_clusters,
        mean=eff.mean,
        deff_date=eff.deff_date,
        n_eff=eff.n_eff,
        boot_ci=boot if eff.n_rounds else None,
        hac_ci=hac,
        nw_se=hac.se if hac is not None else None,
    )


__all__ = [
    "MIN_BLOCK_DAYS",
    "Z_95",
    "BootstrapCI",
    "ClusterEffectiveN",
    "ClusteredInference",
    "HacCI",
    "HolmResult",
    "clustered_inference",
    "date_cluster_effective_n",
    "holm_bonferroni",
    "moving_block_bootstrap_ci",
    "nw_hac_mean_ci",
]
