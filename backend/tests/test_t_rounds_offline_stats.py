"""闸 3：按交易日聚类 DEFF / 移动块自助 / NW-HAC / Holm-Bonferroni 统计推断。

**仅供研究，不构成投资建议；执行须人工确认。**
"""
from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from app.t_rounds.offline.stats import (
    HolmResult,
    clustered_inference,
    date_cluster_effective_n,
    holm_bonferroni,
    moving_block_bootstrap_ci,
    nw_hac_mean_ci,
)


def _days(n: int) -> list[date]:
    start = date(2026, 1, 5)
    return [start + timedelta(days=i) for i in range(n)]


def test_date_cluster_effective_n_detects_within_day_correlation() -> None:
    """日内完全同值（强聚类）时 DEFF 必须明显 > 1，n_eff = n / deff。"""
    days = _days(20)
    values: list[float] = []
    dates: list[date] = []
    for i, d in enumerate(days):
        v = 10.0 if i % 2 == 0 else -10.0
        for _ in range(10):  # 每天 10 轮完全同值 → 日内强相关
            values.append(v)
            dates.append(d)
    eff = date_cluster_effective_n(values, dates)
    assert eff.n_rounds == 200
    assert eff.n_clusters == 20
    assert eff.deff_date is not None and eff.deff_date > 3.0
    assert eff.n_eff == pytest.approx(eff.n_rounds / eff.deff_date)
    assert eff.n_eff < 80


def test_date_cluster_effective_n_independent_series_near_one() -> None:
    days = _days(30)
    values: list[float] = []
    dates: list[date] = []
    for i, d in enumerate(days):
        for j in range(4):
            values.append(float((i * 7 + j * 3) % 11 - 5))
            dates.append(d)
    eff = date_cluster_effective_n(values, dates)
    assert eff.deff_date is not None
    assert 0.0 < eff.deff_date <= 2.0
    assert eff.n_eff == pytest.approx(eff.n_rounds / eff.deff_date)


def test_date_cluster_effective_n_edge_cases() -> None:
    empty = date_cluster_effective_n([], [])
    assert empty.deff_date is None and empty.n_eff == 0.0
    one = date_cluster_effective_n([1.0], [date(2026, 1, 5)])
    assert one.n_rounds == 1
    assert one.deff_date == 1.0
    assert one.n_eff == 1.0
    same = date_cluster_effective_n([5.0, 5.0, 5.0], [date(2026, 1, 5)] * 3)
    assert same.deff_date == 1.0 and same.n_eff == 3.0


def test_moving_block_bootstrap_ci_requires_block_at_least_5_days() -> None:
    days = _days(10)
    vals = [float(i) for i in range(10)]
    with pytest.raises(ValueError, match="5"):
        moving_block_bootstrap_ci(vals, days, block_days=4)


def test_moving_block_bootstrap_ci_is_seeded_and_contains_mean() -> None:
    days = _days(24)
    values: list[float] = []
    dates: list[date] = []
    for i, d in enumerate(days):
        for j in range(3):
            # 周期取 7（避免与 block_days=5 同周期导致非回绕块和退化为常量）
            values.append(float((i % 7) - 3 + 0.1 * j))
            dates.append(d)
    a = moving_block_bootstrap_ci(values, dates, block_days=5, n_boot=400, seed=11)
    b = moving_block_bootstrap_ci(values, dates, block_days=5, n_boot=400, seed=11)
    c = moving_block_bootstrap_ci(values, dates, block_days=5, n_boot=400, seed=12)
    assert a == b, "同 seed 必须逐位可复现"
    assert a.low is not None and a.high is not None
    assert a.low <= a.mean <= a.high
    assert a != c, "不同 seed 不应恰好相同（检验确实在自助抽样）"


def test_moving_block_bootstrap_ci_empty() -> None:
    ci = moving_block_bootstrap_ci([], [], block_days=5)
    assert ci.mean is None and ci.low is None and ci.high is None


def test_nw_hac_mean_ci_wider_for_positive_autocorrelation() -> None:
    n = 120
    # 强持续性序列：AR(1) 近似 cos 慢波，自相关为正
    values = [math.sin(i / 12.0) * 10.0 for i in range(n)]
    hac = nw_hac_mean_ci(values, lag=5)
    assert hac.lag == 5
    assert hac.se is not None and hac.se > 0
    assert hac.low < hac.mean < hac.high
    naive_se = (sum((x - hac.mean) ** 2 for x in values) / (n - 1)) ** 0.5 / n**0.5
    assert hac.se > naive_se, "正自相关序列的 NW-HAC SE 应大于 iid SE"


def test_nw_hac_mean_ci_edge_cases() -> None:
    empty = nw_hac_mean_ci([], lag=5)
    assert empty.mean is None and empty.se is None and empty.low is None
    one = nw_hac_mean_ci([1.0, 2.0, 3.0], lag=5)
    assert one.mean == pytest.approx(2.0)
    assert one.se is not None and one.se >= 0.0
    with pytest.raises(ValueError):
        nw_hac_mean_ci([1.0, 2.0], lag=-1)


def test_holm_bonferroni_adjusts_and_preserves_order() -> None:
    res = holm_bonferroni([0.04, 0.01, 0.03], alpha=0.05)
    assert [r.adjusted for r in res] == pytest.approx([0.06, 0.03, 0.06])
    assert [r.reject for r in res] == [False, True, False]
    # 单调性：原始 p 越小，adjusted 不应更大
    assert all(isinstance(r, HolmResult) for r in res)
    assert [r.input_index for r in res] == [0, 1, 2]
    none = holm_bonferroni([0.2, 0.8])
    assert not any(r.reject for r in none)
    with pytest.raises(ValueError):
        holm_bonferroni([0.1, 1.2])
    with pytest.raises(ValueError):
        holm_bonferroni([-0.1])


def test_clustered_inference_summary_combines_deff_boot_hac() -> None:
    days = _days(20)
    values: list[float] = []
    dates: list[date] = []
    for i, d in enumerate(days):
        for j in range(5):
            values.append(float(i % 4 + 0.2 * j))
            dates.append(d)
    out = clustered_inference(values, dates, block_days=5, lag=5, n_boot=300, seed=3)
    assert out.n_rounds == 100
    assert out.n_clusters == 20
    assert out.deff_date is not None and out.deff_date >= 1.0
    assert out.n_eff == pytest.approx(out.n_rounds / out.deff_date)
    assert out.mean == pytest.approx(sum(values) / len(values))
    assert out.boot_ci is not None
    assert out.hac_ci is not None
    assert out.boot_ci.low <= out.mean <= out.boot_ci.high
    assert out.nw_se is not None and out.nw_se > 0


def test_clustered_inference_invariant_to_within_day_order() -> None:
    """打乱同一交易日内部轮次顺序，ci_hac_95 与 ci_bootstrap_95 必须严格不变。"""
    import random

    days = _days(15)
    values: list[float] = []
    dates: list[date] = []
    for i, d in enumerate(days):
        day_base = math.sin(i / 3.0) * 5.0
        for j in range(6):
            values.append(day_base + (j - 2.5) * 3.0)
            dates.append(d)

    base = clustered_inference(values, dates, block_days=5, lag=5, n_boot=300, seed=19)
    assert base.n_clusters == 15
    assert base.hac_ci is not None and base.hac_ci.se is not None and base.hac_ci.se > 0
    assert base.boot_ci is not None and base.boot_ci.low is not None

    # 1. 打乱每天内部的轮次顺序
    rng = random.Random(42)
    shuf_vals: list[float] = []
    shuf_dates: list[date] = []
    for day_idx in range(len(days)):
        chunk = list(range(day_idx * 6, (day_idx + 1) * 6))
        rng.shuffle(chunk)
        for idx in chunk:
            shuf_vals.append(values[idx])
            shuf_dates.append(dates[idx])
    res_within = clustered_inference(
        shuf_vals, shuf_dates, block_days=5, lag=5, n_boot=300, seed=19
    )
    assert res_within.n_clusters == base.n_clusters
    assert res_within.hac_ci == base.hac_ci
    assert res_within.nw_se == base.nw_se
    assert res_within.boot_ci == base.boot_ci

    # 2. 全局打乱 (value, date) 配对顺序，仍须严格不变
    pairs = list(zip(values, dates, strict=True))
    rng.shuffle(pairs)
    res_global = clustered_inference(
        [v for v, _ in pairs],
        [d for _, d in pairs],
        block_days=5,
        lag=5,
        n_boot=300,
        seed=19,
    )
    assert res_global.hac_ci == base.hac_ci
    assert res_global.boot_ci == base.boot_ci


def test_moving_block_bootstrap_no_wrap_and_none_ci_when_block_ge_days() -> None:
    """block_days >= n_days 时不产出零宽假 CI；有效时采用标准不回绕移动块。"""
    for n_days in (1, 3, 5):
        days = _days(n_days)
        vals = [float(i * 2 + 1) for i in range(n_days)]
        ci = moving_block_bootstrap_ci(vals, days, block_days=5, n_boot=200, seed=1)
        assert ci.n_days == n_days
        assert ci.mean == pytest.approx(sum(vals) / len(vals))
        assert ci.low is None and ci.high is None, f"n_days={n_days} 不得产出零宽假 CI"

    # 非回绕校验：6 天序列 [100, 0, 0, 0, 0, 100]，block_days=5。
    # 合法起点仅有 0 和 1，任何单块都不可能同时包含首尾两个 100，
    # 故 2 块截取前 6 天的样本均值上界严格 <= 200/6 (回绕时可达 300/6=50)。
    days6 = _days(6)
    vals6 = [100.0, 0.0, 0.0, 0.0, 0.0, 100.0]
    ci6 = moving_block_bootstrap_ci(vals6, days6, block_days=5, n_boot=500, seed=7)
    assert ci6.low is not None and ci6.high is not None
    assert ci6.high <= 200.0 / 6.0 + 1e-9


def test_nw_hac_bartlett_uses_usable_lag_denominator() -> None:
    """样本长度 n <= lag 时，Bartlett 核分母应为 usable_lag + 1 而非 lag + 1。"""
    # values = [1, 2, 3], mean = 2, e = [-1, 0, 1], n = 3, lag = 5 -> usable_lag = 2
    # gamma0 = 2/3, gamma1 = 0, gamma2 = -1/3
    # weight(k=2) = 1 - 2/(2+1) = 1/3 -> lrv = 2/3 + 2*(1/3)*(-1/3) = 4/9
    # se = sqrt((4/9) / 3) = sqrt(4/27)
    hac = nw_hac_mean_ci([1.0, 2.0, 3.0], lag=5)
    assert hac.se == pytest.approx(math.sqrt(4.0 / 27.0))
