"""预注册的指数 regime 摆动规则（10% 摆动，双 regime）。

**仅供研究，不构成投资建议；执行须人工确认。**

规则在跑样本前钉死，不由回测数字反推：

- 以首个交易日收盘为初始参照（`neutral`）；
- `neutral` 状态下，收盘相对初始参照累计涨幅 `>= +10%` 切 `up`，`<= -10%` 切 `down`；
- `up` 状态下，收盘自本轮峰值回撤 `<= -10%` 切 `down`；
- `down` 状态下，收盘自本轮谷值反弹 `>= +10%` 切 `up`；
- 未达阈值的过渡日标 `neutral`（报表里归入 `flat` 桶）。

阈值固定 `10.0%`（对应 Item 22 生产盘点里 000001.SH / 000300.SH 的双 regime 区间）。
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Final

import polars as pl

INDEX_REGIME_SWING_THRESHOLD_PCT: Final = 10.0
INDEX_REGIME_RULE: Final = (
    "指数收盘 10% 摆动规则: 相对上一确认峰值/谷值回撤或反弹 >= 10.0% 时在 "
    "up / down 间切换; 未达阈值记 neutral; 阈值预先钉死 10%, 不由回测数字反推"
)
REGIME_LABELS: Final = ("up", "down", "neutral")


def _close_series(index_closes: Mapping[date, float] | pl.DataFrame) -> list[tuple[date, float]]:
    if isinstance(index_closes, pl.DataFrame):
        if not {"date", "close"}.issubset(index_closes.columns):
            raise ValueError("index_closes DataFrame 需要 date / close 两列")
        pairs = [
            (row["date"], float(row["close"]))
            for row in index_closes.sort("date").iter_rows(named=True)
        ]
    elif isinstance(index_closes, Mapping):
        pairs = [(d, float(v)) for d, v in sorted(index_closes.items())]
    else:
        raise TypeError(f"index_closes 需要 Mapping 或 DataFrame, 收到 {type(index_closes).__name__}")
    for d, v in pairs:
        if not isinstance(d, date):
            raise ValueError(f"index_closes 的日期非法: {d!r}")
        if not (v == v) or v <= 0:  # NaN 或非正
            raise ValueError(f"index_closes 收盘价非法: {d} {v!r}")
    return pairs


def classify_index_regime(
    index_closes: Mapping[date, float] | pl.DataFrame | None,
    *,
    threshold_pct: float = INDEX_REGIME_SWING_THRESHOLD_PCT,
) -> dict[date, str]:
    """按预注册 10% 摆动规则给出每个交易日的 `up` / `down` / `neutral` 标签。"""
    if index_closes is None:
        return {}
    threshold = float(threshold_pct) / 100.0
    if threshold <= 0 or threshold >= 1:
        raise ValueError(f"threshold_pct 必须在 (0,100), 收到 {threshold_pct}")
    pairs = _close_series(index_closes)
    if not pairs:
        return {}
    first_date, first_close = pairs[0]
    labels: dict[date, str] = {first_date: "neutral"}
    state = "neutral"
    reference = first_close
    extreme = first_close
    for d, close in pairs[1:]:
        if state == "neutral":
            ret = close / reference - 1.0
            if ret >= threshold:
                state = "up"
                extreme = close
            elif ret <= -threshold:
                state = "down"
                extreme = close
            labels[d] = state
            continue
        if state == "up":
            extreme = max(extreme, close)
            if close / extreme - 1.0 <= -threshold:
                state = "down"
                extreme = close
            labels[d] = state
            continue
        # state == "down"
        extreme = min(extreme, close)
        if close / extreme - 1.0 >= threshold:
            state = "up"
            extreme = close
        labels[d] = state
    return labels


__all__ = [
    "INDEX_REGIME_RULE",
    "INDEX_REGIME_SWING_THRESHOLD_PCT",
    "REGIME_LABELS",
    "classify_index_regime",
]
