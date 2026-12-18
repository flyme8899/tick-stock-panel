"""单腿「昨仓盘中风控卖点」反事实评估器（Item 22 Step 1）。

**仅供研究，不构成投资建议；执行须人工确认。**

## 评的是什么

面向**昨日持仓**（T+1 天然可卖）的单腿卖点：给定一个外部预注册的盘中触发
条件（只用 `INTRADAY_FEATURES` 白名单特征），在当日**首次触发 bar 的下一根**
按收盘价（`price`）卖出一次；与两个反事实基准比较：

| 基准 | 定义 | 用途 |
|---|---|---|
| 主基准 | 同日 14:57 价格（截点内最后一根 `price`） | 决定 KPI；`Δbp = (sell_px - bench_px) / sell_px * 10000` |
| 次基准 | 次日 09:30 开盘价（由调用方提供） | **只报不判** |

两支均只卖一次、纯价格差端点，不重复扣成本；风控分解：

- `avoided_drawdown_mean_bp = mean(max(0, Δbp))`：卖在 14:57 之上规避的下跌；
- `opportunity_cost_mean_bp = mean(max(0, -Δbp))`：卖后继续上涨的机会成本；
- 两者之差恒等于 `mean_delta_bp`。

## 硬约束

- **下一根成交**：`fill_idx = trigger_idx + 1`，绝不取触发 bar 自己收盘；
- **跌停锁死**：若成交 bar 的价格 `<= limit_down`（由 `app.price_limits` 精确
  计算，传了 `prev_close_map` 即严格生效），记为 `limit_locked=True`（跌停封死
  卖不出 = 被迫持有至 14:57 基准），强制 `delta_bp = 0.0`、`avoided_drawdown_bp = 0.0`、
  `opportunity_cost_bp = 0.0`、`delta_next_open_bp = None`；事件仍留在全样本与分母中
  （`hit_rate` 不计命中），绝不从均值/占比里剔除；
- **前视截断**：`assert_risk_sell_bar_lookahead` 从原始分钟帧按盘中 cutoff
  截断 → 重算特征 → 重跑评估，特征与触发 bar 之前的事件字段必须逐位一致；
  注入零延迟等反例必须抛 `RiskSellLookaheadError`；
- 统计推断用按交易日聚类 DEFF + 移动块自助（块长 >=5 交易日）+ NW-HAC
  （lag=5）95% CI，不只手报 iid SE。
"""
from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Final

import polars as pl

from app.market_time import CN_TZ

from ...strategy.intraday_features import INTRADAY_FEATURES
from .backtest import resolve_price_limits
from .features import build_offline_feature_frame
from .loader import prepare_loaded_minutes
from .lookahead_audit import assert_feature_frame_prefix_equal
from .stats import MIN_BLOCK_DAYS, clustered_inference

RISK_SELL_EXIT_CUTOFF: Final = time(14, 57)
RISK_SELL_BENCHMARK_BAR: Final = "same_day_1457"
RISK_SELL_NEXT_OPEN_NOTE: Final = "次日09:30开盘价只报不判, 不参与 hit_rate 判定"


class RiskSellLookaheadError(AssertionError):
    """单腿卖点评估器的因果顺序 / bar 级截断审计失败。"""


@dataclass(frozen=True, slots=True)
class TriggerSpec:
    """预注册触发条件：声明使用的白名单特征 + 求值函数。

    `condition(frame)` 返回 `pl.Series`（布尔）或 `pl.Expr`；传入的 frame 只含
    元列（symbol/date/datetime）与 `INTRADAY_FEATURES` 白名单列，不使用任何
    新造复杂指标。
    """

    name: str
    features: tuple[str, ...]
    condition: Callable[[pl.DataFrame], Any]

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("TriggerSpec.name 不能为空")
        if not callable(self.condition):
            raise TypeError("TriggerSpec.condition 必须可调用")
        allowed = set(INTRADAY_FEATURES)
        bad = sorted(set(self.features) - allowed)
        if bad:
            raise ValueError(
                f"触发条件引用了非 INTRADAY_FEATURES 白名单字段 {bad}; "
                f"白名单: {sorted(allowed)}"
            )


@dataclass(frozen=True, slots=True)
class RiskSellEvent:
    symbol: str
    trade_date: date
    trigger_ts: datetime
    trigger_idx: int
    fill_ts: datetime
    fill_idx: int
    sell_px: float
    bench_px: float
    delta_bp: float
    avoided_drawdown_bp: float
    opportunity_cost_bp: float
    limit_locked: bool = False
    limit_down: float | None = None
    next_open_px: float | None = None
    delta_next_open_bp: float | None = None


@dataclass(frozen=True, slots=True)
class RiskSellResult:
    event_name: str
    n_events: int
    n_days: int
    no_fill_count: int
    mean_delta_bp: float | None
    median_delta_bp: float | None
    p05_bp: float | None
    p95_bp: float | None
    hit_rate: float | None
    avoided_drawdown_mean_bp: float | None
    opportunity_cost_mean_bp: float | None
    limit_locked_count: int
    limit_locked_ratio: float | None
    deff_date: float | None
    n_eff: float
    ci_bootstrap_95: tuple[float, float] | None
    ci_hac_95: tuple[float, float] | None
    next_open_mean_delta_bp: float | None
    next_open_covered_count: int = 0
    events: tuple[RiskSellEvent, ...] = field(default=(), repr=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_name": self.event_name,
            "benchmark": RISK_SELL_BENCHMARK_BAR,
            "next_open_benchmark_note": RISK_SELL_NEXT_OPEN_NOTE,
            "n_events": self.n_events,
            "n_days": self.n_days,
            "no_fill_count": self.no_fill_count,
            "mean_delta_bp": self.mean_delta_bp,
            "median_delta_bp": self.median_delta_bp,
            "p05_bp": self.p05_bp,
            "p95_bp": self.p95_bp,
            "hit_rate": self.hit_rate,
            "avoided_drawdown_mean_bp": self.avoided_drawdown_mean_bp,
            "opportunity_cost_mean_bp": self.opportunity_cost_mean_bp,
            "limit_locked_count": self.limit_locked_count,
            "limit_locked_ratio": self.limit_locked_ratio,
            "deff_date": self.deff_date,
            "n_eff": self.n_eff,
            "ci_bootstrap_95": list(self.ci_bootstrap_95) if self.ci_bootstrap_95 else None,
            "ci_hac_95": list(self.ci_hac_95) if self.ci_hac_95 else None,
            "next_open_mean_delta_bp": self.next_open_mean_delta_bp,
            "next_open_covered_count": self.next_open_covered_count,
        }


def _restrict_trigger_frame(day: pl.DataFrame) -> pl.DataFrame:
    allowed = ["symbol", "date", "datetime", *INTRADAY_FEATURES.keys()]
    cols = [c for c in allowed if c in day.columns]
    return day.select(cols)


def _trigger_mask(eligible: pl.DataFrame, trigger: TriggerSpec | Callable[[pl.DataFrame], Any]) -> list[bool]:
    restricted = _restrict_trigger_frame(eligible)
    fn: Callable[[pl.DataFrame], Any] = (
        trigger.condition if isinstance(trigger, TriggerSpec) else trigger
    )
    if not callable(fn):
        raise TypeError("trigger 必须是 TriggerSpec 或可调用函数")
    result = fn(restricted)
    if isinstance(result, pl.Expr):
        result = restricted.select(result.alias("_trigger"))["_trigger"]
    if not isinstance(result, pl.Series):
        result = pl.Series(result)
    if result.len() != eligible.height:
        raise ValueError(
            f"触发条件返回长度 {result.len()} != bar 数 {eligible.height}"
        )
    return [bool(v) for v in result.fill_null(False).cast(pl.Boolean).to_list()]


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return float(sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac)


def _as_naive(dt: datetime) -> datetime:
    """将带时区时间戳先换算到北京墙钟（Asia/Shanghai）再摘掉 tzinfo，避免非北京时区偏移。"""
    return dt.astimezone(CN_TZ).replace(tzinfo=None) if dt.tzinfo is not None else dt


def evaluate_risk_sell(
    feature_frame: pl.DataFrame,
    trigger: TriggerSpec | Callable[[pl.DataFrame], Any],
    *,
    prev_close_map: Mapping[tuple[str, date], float] | None = None,
    name_map: Mapping[str, str] | None = None,
    st_lookup: Callable[[str, date], bool]
    | Mapping[tuple[str, date], bool]
    | None = None,
    listing_date_map: Mapping[str, date] | None = None,
    next_open_map: Mapping[tuple[str, date], float] | None = None,
    exit_cutoff: time = RISK_SELL_EXIT_CUTOFF,
    n_boot: int = 2000,
    seed: int = 0,
    alpha: float = 0.05,
) -> RiskSellResult:
    """在特征帧上评估单腿卖点（首次触发 → 下一根成交 vs 同日 14:57 基准）。"""
    if isinstance(trigger, TriggerSpec):
        event_name = trigger.name
    else:
        event_name = getattr(trigger, "__name__", "custom_trigger")
    if feature_frame is None or feature_frame.is_empty():
        return RiskSellResult(
            event_name=event_name,
            n_events=0,
            n_days=0,
            no_fill_count=0,
            mean_delta_bp=None,
            median_delta_bp=None,
            p05_bp=None,
            p95_bp=None,
            hit_rate=None,
            avoided_drawdown_mean_bp=None,
            opportunity_cost_mean_bp=None,
            limit_locked_count=0,
            limit_locked_ratio=None,
            deff_date=None,
            n_eff=0.0,
            ci_bootstrap_95=None,
            ci_hac_95=None,
            next_open_mean_delta_bp=None,
        )

    events: list[RiskSellEvent] = []
    no_fill_count = 0
    for (symbol_key, trade_date), day in feature_frame.group_by(
        ["symbol", "date"], maintain_order=True
    ):
        symbol = str(symbol_key)
        if not isinstance(trade_date, date):
            raise TypeError(f"date 列必须是 pl.Date, 收到 {type(trade_date)!r}")
        day_sorted = day.sort("datetime")
        eligible = day_sorted.filter(pl.col("datetime").dt.time() <= exit_cutoff)
        if eligible.is_empty():
            continue
        mask = _trigger_mask(eligible, trigger)
        first_true = next((i for i, hit in enumerate(mask) if hit), None)
        if first_true is None:
            continue
        fill_idx = first_true + 1
        if fill_idx >= eligible.height:
            no_fill_count += 1
            continue
        timestamps = eligible["datetime"].to_list()
        prices = [float(v) for v in eligible["price"].to_list()]
        fill_px = prices[fill_idx]
        if not math.isfinite(fill_px) or fill_px <= 0:
            no_fill_count += 1
            continue
        bench_px = prices[-1]
        if not math.isfinite(bench_px) or bench_px <= 0:
            continue
        limit_down: float | None = None
        limit_locked = False
        if prev_close_map is not None:
            _, limit_down = resolve_price_limits(
                symbol,
                trade_date,
                prev_close_map=prev_close_map,
                name_map=name_map,
                st_lookup=st_lookup,
                listing_date_map=listing_date_map,
            )
            if limit_down is not None and fill_px <= limit_down + 1e-9:
                limit_locked = True
        if limit_locked:
            # 跌停封死卖不出 = 被迫持有至 14:57 基准：主终点与分解项全部归零，
            # 不计命中（delta_bp == 0 不满足 > 0），且不计次日开盘价差（未实际卖出）。
            delta_bp = 0.0
            avoided = 0.0
            opportunity = 0.0
        else:
            delta_bp = (fill_px - bench_px) / fill_px * 10_000.0
            avoided = max(0.0, delta_bp)
            opportunity = max(0.0, -delta_bp)
        next_open_px: float | None = None
        delta_next: float | None = None
        if next_open_map is not None:
            raw_next = next_open_map.get((symbol, trade_date))
            if raw_next is not None and math.isfinite(float(raw_next)) and float(raw_next) > 0:
                next_open_px = float(raw_next)
                if not limit_locked:
                    delta_next = (fill_px - next_open_px) / fill_px * 10_000.0
        events.append(
            RiskSellEvent(
                symbol=symbol,
                trade_date=trade_date,
                trigger_ts=timestamps[first_true],
                trigger_idx=first_true,
                fill_ts=timestamps[fill_idx],
                fill_idx=fill_idx,
                sell_px=fill_px,
                bench_px=bench_px,
                delta_bp=delta_bp,
                avoided_drawdown_bp=avoided,
                opportunity_cost_bp=opportunity,
                limit_locked=limit_locked,
                limit_down=limit_down,
                next_open_px=next_open_px,
                delta_next_open_bp=delta_next,
            )
        )

    n = len(events)
    if n == 0:
        return RiskSellResult(
            event_name=event_name,
            n_events=0,
            n_days=0,
            no_fill_count=no_fill_count,
            mean_delta_bp=None,
            median_delta_bp=None,
            p05_bp=None,
            p95_bp=None,
            hit_rate=None,
            avoided_drawdown_mean_bp=None,
            opportunity_cost_mean_bp=None,
            limit_locked_count=0,
            limit_locked_ratio=None,
            deff_date=None,
            n_eff=0.0,
            ci_bootstrap_95=None,
            ci_hac_95=None,
            next_open_mean_delta_bp=None,
            events=tuple(events),
        )

    values = [e.delta_bp for e in events]
    dates = [e.trade_date for e in events]
    sorted_values = sorted(values)
    mean_val = sum(values) / n
    inf = clustered_inference(
        values,
        dates,
        block_days=MIN_BLOCK_DAYS,
        lag=5,
        n_boot=n_boot,
        seed=seed,
        alpha=alpha,
    )
    ci_boot = (
        (inf.boot_ci.low, inf.boot_ci.high)
        if inf.boot_ci is not None
        and inf.boot_ci.low is not None
        and inf.boot_ci.high is not None
        else None
    )
    ci_hac = (
        (inf.hac_ci.low, inf.hac_ci.high)
        if inf.hac_ci is not None
        and inf.hac_ci.low is not None
        and inf.hac_ci.high is not None
        else None
    )
    limit_count = sum(1 for e in events if e.limit_locked)
    next_vals = [e.delta_next_open_bp for e in events if e.delta_next_open_bp is not None]
    return RiskSellResult(
        event_name=event_name,
        n_events=n,
        n_days=len(set(dates)),
        no_fill_count=no_fill_count,
        mean_delta_bp=mean_val,
        median_delta_bp=_quantile(sorted_values, 0.5),
        p05_bp=_quantile(sorted_values, 0.05),
        p95_bp=_quantile(sorted_values, 0.95),
        hit_rate=sum(1 for v in values if v > 0) / n,
        avoided_drawdown_mean_bp=sum(e.avoided_drawdown_bp for e in events) / n,
        opportunity_cost_mean_bp=sum(e.opportunity_cost_bp for e in events) / n,
        limit_locked_count=limit_count,
        limit_locked_ratio=limit_count / n,
        deff_date=inf.deff_date,
        n_eff=inf.n_eff,
        ci_bootstrap_95=ci_boot,
        ci_hac_95=ci_hac,
        next_open_mean_delta_bp=(sum(next_vals) / len(next_vals)) if next_vals else None,
        next_open_covered_count=len(next_vals),
        events=tuple(events),
    )


def assert_risk_sell_causal_order(
    feature_frame: pl.DataFrame,
    result: RiskSellResult,
    *,
    trigger: TriggerSpec | Callable[[pl.DataFrame], Any] | None = None,
    exit_cutoff: time = RISK_SELL_EXIT_CUTOFF,
) -> None:
    """验证每个事件的 `fill_idx == trigger_idx + 1` 与时刻/价格对齐。"""
    grouped_days: dict[tuple[str, date], pl.DataFrame] = {}
    if feature_frame is not None and not feature_frame.is_empty():
        for (sym_key, dt_key), grp in feature_frame.group_by(
            ["symbol", "date"], maintain_order=True
        ):
            grouped_days[(str(sym_key), dt_key)] = grp.sort("datetime")

    problems: list[str] = []
    for ev in result.events:
        day = grouped_days.get((ev.symbol, ev.trade_date))
        if day is None or day.is_empty():
            problems.append(f"{ev.symbol} {ev.trade_date}: 特征帧无当日 bar")
            continue
        ts = [_as_naive(t) for t in day["datetime"].to_list()]
        trig_ts = _as_naive(ev.trigger_ts)
        fill_ts = _as_naive(ev.fill_ts)
        if trig_ts not in ts:
            problems.append(f"{ev.symbol} {ev.trade_date}: trigger_ts 不在 bar 序列")
            continue
        if fill_ts not in ts:
            problems.append(f"{ev.symbol} {ev.trade_date}: fill_ts 不在 bar 序列")
            continue
        t_idx = ts.index(trig_ts)
        f_idx = ts.index(fill_ts)
        if t_idx != ev.trigger_idx:
            problems.append(
                f"{ev.symbol} {ev.trade_date}: trigger_idx={ev.trigger_idx} != 实际 {t_idx}"
            )
        if f_idx != ev.fill_idx:
            problems.append(
                f"{ev.symbol} {ev.trade_date}: fill_idx={ev.fill_idx} != 实际 {f_idx}"
            )
        if f_idx != t_idx + 1:
            problems.append(
                f"{ev.symbol} {ev.trade_date}: fill_idx={f_idx} != trigger_idx({t_idx}) + 1"
            )
        if not (fill_ts > trig_ts):
            problems.append(f"{ev.symbol} {ev.trade_date}: fill_ts 不晚于 trigger_ts")
        if fill_ts.time() > exit_cutoff:
            problems.append(f"{ev.symbol} {ev.trade_date}: fill_ts 晚于截点 {exit_cutoff}")
        fill_price = float(day["price"][f_idx])
        if abs(fill_price - ev.sell_px) > 1e-9 * max(1.0, abs(fill_price)):
            problems.append(
                f"{ev.symbol} {ev.trade_date}: sell_px={ev.sell_px} != 成交 bar price={fill_price}"
            )
        if trigger is not None:
            eligible = day.filter(pl.col("datetime").dt.time() <= exit_cutoff)
            mask = _trigger_mask(eligible, trigger)
            if not mask[t_idx]:
                problems.append(
                    f"{ev.symbol} {ev.trade_date}: trigger_idx={t_idx} 处条件不为真"
                )
            if any(mask[:t_idx]):
                problems.append(
                    f"{ev.symbol} {ev.trade_date}: trigger_idx={t_idx} 之前已有更早触发"
                )
    if problems:
        raise RiskSellLookaheadError(
            "单腿卖点因果顺序审计失败: " + "; ".join(problems[:8])
            + (f" (共 {len(problems)} 条)" if len(problems) > 8 else "")
        )


@dataclass(frozen=True, slots=True)
class RiskSellAuditReport:
    cutoffs: tuple[datetime, ...]
    n_feature_rows_compared: int
    n_events_compared: int


def assert_risk_sell_bar_lookahead(
    raw_minute_frame: pl.DataFrame,
    *,
    cutoffs: Sequence[datetime],
    trigger: TriggerSpec | Callable[[pl.DataFrame], Any],
    evaluator: Callable[..., RiskSellResult] = evaluate_risk_sell,
    prev_close_map: Mapping[tuple[str, date], float] | None = None,
    name_map: Mapping[str, str] | None = None,
    st_lookup: Callable[[str, date], bool]
    | Mapping[tuple[str, date], bool]
    | None = None,
    listing_date_map: Mapping[str, date] | None = None,
    exit_cutoff: time = RISK_SELL_EXIT_CUTOFF,
) -> RiskSellAuditReport:
    """从原始分钟帧按盘中 cutoff 截断重放，验证特征与卖点事件逐位一致。"""
    if not cutoffs:
        raise RiskSellLookaheadError("至少给一个盘中 cutoff")
    if raw_minute_frame is None or raw_minute_frame.is_empty():
        raise RiskSellLookaheadError("原始分钟帧为空")
    full_loaded = prepare_loaded_minutes(raw_minute_frame)
    full_features = build_offline_feature_frame(full_loaded).frame
    eval_kwargs: dict[str, Any] = {
        "prev_close_map": prev_close_map,
        "name_map": name_map,
        "st_lookup": st_lookup,
        "listing_date_map": listing_date_map,
        "exit_cutoff": exit_cutoff,
    }
    full_res = evaluator(full_features, trigger, **eval_kwargs)
    assert_risk_sell_causal_order(full_features, full_res, trigger=trigger, exit_cutoff=exit_cutoff)

    normalized_cutoffs = tuple(_as_naive(c) for c in cutoffs)
    n_features = 0
    n_events = 0
    for cutoff in normalized_cutoffs:
        trunc_raw = raw_minute_frame.filter(pl.col("datetime") <= cutoff)
        if trunc_raw.height == 0:
            raise RiskSellLookaheadError(f"cutoff={cutoff}: 截断后无 bar")
        if trunc_raw.height == raw_minute_frame.height:
            raise RiskSellLookaheadError(f"cutoff={cutoff}: 截断没有裁掉未来 bar")
        trunc_loaded = prepare_loaded_minutes(trunc_raw)
        trunc_features = build_offline_feature_frame(trunc_loaded).frame
        n_features += assert_feature_frame_prefix_equal(
            full_features, trunc_features, cutoff=cutoff
        )
        trunc_res = evaluator(trunc_features, trigger, **eval_kwargs)
        assert_risk_sell_causal_order(
            trunc_features, trunc_res, trigger=trigger, exit_cutoff=exit_cutoff
        )
        full_map = {
            (e.symbol, e.trade_date, _as_naive(e.trigger_ts)): e
            for e in full_res.events
            if _as_naive(e.trigger_ts) <= cutoff and _as_naive(e.fill_ts) <= cutoff
        }
        trunc_map = {
            (e.symbol, e.trade_date, _as_naive(e.trigger_ts)): e
            for e in trunc_res.events
        }
        for key, full_ev in full_map.items():
            if key not in trunc_map:
                raise RiskSellLookaheadError(
                    f"cutoff={cutoff}: 全天已成交事件 {key} 在截断运行中缺失"
                )
            trunc_ev = trunc_map[key]
            for field_name in (
                "trigger_idx",
                "fill_idx",
                "fill_ts",
                "sell_px",
                "limit_locked",
            ):
                left = getattr(full_ev, field_name)
                right = getattr(trunc_ev, field_name)
                if isinstance(left, float) and isinstance(right, float):
                    same = abs(left - right) <= 1e-9 * max(1.0, abs(left), abs(right))
                else:
                    same = left == right
                if not same:
                    raise RiskSellLookaheadError(
                        f"cutoff={cutoff}: 事件 {key} 的 {field_name} 不一致: "
                        f"full={left!r} trunc={right!r}"
                    )
        for key in trunc_map:
            if key not in full_map:
                raise RiskSellLookaheadError(
                    f"cutoff={cutoff}: 截断运行出现全天运行没有的事件 {key}"
                )
        n_events += len(trunc_map)
    return RiskSellAuditReport(
        cutoffs=normalized_cutoffs,
        n_feature_rows_compared=n_features,
        n_events_compared=n_events,
    )


__all__ = [
    "RISK_SELL_BENCHMARK_BAR",
    "RISK_SELL_EXIT_CUTOFF",
    "RISK_SELL_NEXT_OPEN_NOTE",
    "RiskSellAuditReport",
    "RiskSellEvent",
    "RiskSellLookaheadError",
    "RiskSellResult",
    "TriggerSpec",
    "assert_risk_sell_bar_lookahead",
    "assert_risk_sell_causal_order",
    "evaluate_risk_sell",
]
