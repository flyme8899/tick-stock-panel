"""闸 4（P0）bar 级前视截断审计与日内因果顺序强断言。

**仅供研究，不构成投资建议；执行须人工确认。**

## 为什么必须从**原始分钟帧**按盘中时刻截断

按 `date` 截断对"按日模拟"的离线引擎是数学恒等式：只要 `t` 是整天边界，
截断前后看到的就是同一批交易日，夹具无法发现任何日内前视。所以这里从
**原始分钟帧**按盘中 `cutoff_ts`（如 10:15 / 11:00 / 14:00）裁到
`datetime <= cutoff_ts`，重算 `build_offline_feature_frame` 并重跑模拟：

1. 截断后重算的特征帧必须与全天特征帧在 `datetime <= cutoff_ts` 部分**逐位一致**
   （任何列不等都说明某根 bar 用了未来数据）；
2. 全天运行里 `leg1_ts <= cutoff_ts` 的轮次必须在截断运行中存在且
   `leg1_ts` / `leg1_price` 等入场字段一致；
3. 全天里在 `cutoff_ts` 内完成的轮次必须在截断运行中同样完成，`leg2_ts` /
   `leg2_price` / 价差字段一致；
4. 每条已成交记录再走一遍日内因果顺序强断言：`fill_idx == confirm_idx + 1`，
   出场触发严格晚于成交 bar，且出场按 `exit_delay_bars` 落在触发 bar 之后
   （默认下一根）。

## 注入反例

审计函数接受可替换的 `feature_builder` / `runner`，测试可注入"特征偷看未来"、
"入场取确认 bar 自己收盘"或"出场零延迟"的故障实现；三种都必须抛
`BarLookaheadAuditError`。通过只代表"这批 cutoff 下未检出跨截断点前视"，
不代表"已无前视"。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

import polars as pl

from app.market_time import CN_TZ

from .backtest import _EXIT_CUTOFF, BacktestSummary, entry_side, run_mode_a_backtest
from .features import OfflineFeatureResult, build_offline_feature_frame
from .loader import prepare_loaded_minutes

MIN_BAR_LEVEL_CUTOFFS: Final = 1
"""至少给一个盘中 cutoff —— 一个都不给就没有审计内容。"""


class BarLookaheadAuditError(AssertionError):
    """bar 级截断重放 / 日内因果顺序审计失败。"""


@dataclass(frozen=True, slots=True)
class BarLookaheadAuditReport:
    """一次 bar 级审计的汇总（仅说明比了多少，不替代证据）。"""

    cutoffs: tuple[datetime, ...]
    n_feature_rows_compared: int
    n_rounds_compared: int
    n_completed_compared: int


def _naive_cn(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(CN_TZ).replace(tzinfo=None)
    return value


def _record_path(record: Any) -> str:
    meta = record.metadata or {}
    path = meta.get("gate_path")
    if isinstance(path, str) and path:
        return path
    ref = str(getattr(record, "trigger_layer_ref", "") or "")
    if ref.startswith("offline/"):
        return ref.split("/", 1)[1]
    raise BarLookaheadAuditError(f"记录 {getattr(record, 't_round_id', '?')!r} 取不到 path")


def _record_confirm_ts(record: Any) -> datetime:
    meta = record.metadata or {}
    raw = meta.get("confirm_ts")
    if raw is None:
        ref = str(getattr(record, "feature_frame_ref", "") or "")
        raw = ref.rsplit("/", 1)[-1] if "/" in ref else None
    if not raw:
        raise BarLookaheadAuditError(
            f"记录 {getattr(record, 't_round_id', '?')!r} 缺 metadata.confirm_ts，"
            "无法核对 fill_idx == confirm_idx + 1"
        )
    try:
        return _naive_cn(datetime.fromisoformat(str(raw)))
    except ValueError as exc:
        raise BarLookaheadAuditError(f"confirm_ts 不可解析: {raw!r}") from exc


def _day_series(frame: pl.DataFrame, record: Any) -> tuple[list[datetime], list[Any], list[Any]]:
    symbol = str(record.symbol)
    trade_date = record.trade_date
    day = frame.filter(
        (pl.col("symbol") == symbol) & (pl.col("date") == trade_date)
    ).sort("datetime")
    if day.is_empty():
        raise BarLookaheadAuditError(f"{symbol} {trade_date} 在特征帧里没有 bar")
    return (
        day["datetime"].to_list(),
        day["price"].to_list() if "price" in day.columns else [None] * day.height,
        day["vwap"].to_list() if "vwap" in day.columns else [None] * day.height,
    )


def _index_of(ts_list: list[datetime], target: datetime, *, what: str) -> int:
    target_naive = _naive_cn(target)
    try:
        return ts_list.index(target_naive)
    except ValueError as exc:
        raise BarLookaheadAuditError(
            f"{what} {target_naive.isoformat()} 不在当日 bar 序列内"
        ) from exc


def _first_exit_trigger(
    ts_list: list[datetime],
    prices: list[Any],
    vwaps: list[Any],
    *,
    start_idx: int,
    side: str,
) -> int | None:
    for idx in range(start_idx, len(ts_list)):
        if ts_list[idx].time() > _EXIT_CUTOFF:
            return None
        px = prices[idx]
        vw = vwaps[idx]
        if px is None or vw is None or vw <= 0:
            continue
        offset = (float(px) - float(vw)) / float(vw)
        crossed = offset <= 0.0 if side == "up" else offset >= 0.0
        if crossed:
            return idx
    return None


def assert_intraday_causal_order(
    frame: pl.DataFrame,
    records: Iterable[Any],
    *,
    exit_delay_bars: int = 1,
) -> None:
    """对每笔已成交轮次强制验证日内因果顺序（失败抛 `BarLookaheadAuditError`）。

    检查：

    1. `fill_idx == confirm_idx + 1`（入场不能取确认 bar 自己，也不能跳过一根）；
    2. 出场触发 bar 严格晚于成交 bar（`exit_trigger_idx > fill_idx`）；
    3. 已完成轮次的出场 idx 必须等于 `exit_trigger_idx + exit_delay_bars`，
       且 `exit_idx > fill_idx`（默认下一根；零延迟对照只在显式
       `exit_delay_bars=0` 时成立）。
    """
    if not isinstance(exit_delay_bars, int) or isinstance(exit_delay_bars, bool):
        raise BarLookaheadAuditError(f"exit_delay_bars 必须是整数: {exit_delay_bars!r}")
    if exit_delay_bars < 0:
        raise BarLookaheadAuditError(f"exit_delay_bars 不得为负: {exit_delay_bars}")
    problems: list[str] = []
    for rec in records:
        if getattr(rec, "leg1_ts", None) is None or getattr(rec, "leg1_price", None) is None:
            continue
        try:
            path = _record_path(rec)
            confirm_ts = _record_confirm_ts(rec)
            identify = f"{rec.symbol} {rec.trade_date} {rec.mode}/{path}"
            ts_list, prices, vwaps = _day_series(frame, rec)
            confirm_idx = _index_of(ts_list, confirm_ts, what=f"{identify} 确认 bar")
            fill_idx = _index_of(ts_list, rec.leg1_ts, what=f"{identify} leg1_ts")
        except BarLookaheadAuditError as exc:
            problems.append(str(exc))
            continue
        if fill_idx != confirm_idx + 1:
            problems.append(
                f"{identify}: fill_idx={fill_idx} != confirm_idx+1={confirm_idx + 1}"
            )
        if getattr(rec, "round_status", None) != "completed":
            continue
        leg2_ts = getattr(rec, "leg2_ts", None)
        if leg2_ts is None:
            continue
        try:
            exit_idx = _index_of(ts_list, leg2_ts, what=f"{identify} leg2_ts")
        except BarLookaheadAuditError as exc:
            problems.append(str(exc))
            continue
        if exit_idx <= fill_idx:
            problems.append(f"{identify}: exit_idx={exit_idx} 未严格晚于 fill_idx={fill_idx}")
            continue
        side = entry_side(rec.mode, path)
        trace = (rec.metadata or {}).get("sim_trace") or {}
        trigger_idx = trace.get("exit_trigger_idx")
        if trigger_idx is None:
            trigger_idx = _first_exit_trigger(
                ts_list, prices, vwaps, start_idx=fill_idx + 1, side=side
            )
        if trigger_idx is None:
            problems.append(f"{identify}: 已完成轮次找不到出场触发 bar")
            continue
        trigger_idx = int(trigger_idx)
        if trigger_idx <= fill_idx:
            problems.append(
                f"{identify}: exit_trigger_idx={trigger_idx} 未严格晚于 fill_idx={fill_idx}"
            )
        if exit_idx != trigger_idx + exit_delay_bars:
            problems.append(
                f"{identify}: exit_idx={exit_idx} != trigger_idx({trigger_idx}) + "
                f"exit_delay_bars({exit_delay_bars})"
            )
        # trace 与由记录字段重建的索引自洽（防止 trace 被旧结果/注入覆盖）
        if trace and trace.get("fill_idx") is not None and int(trace["fill_idx"]) != fill_idx:
            problems.append(
                f"{identify}: metadata.sim_trace.fill_idx={trace['fill_idx']} != {fill_idx}"
            )
    if problems:
        raise BarLookaheadAuditError(
            "日内因果顺序审计失败: " + "; ".join(problems[:8])
            + (f" (共 {len(problems)} 条)" if len(problems) > 8 else "")
        )


def _record_key(rec: Any) -> tuple[Any, ...]:
    return (str(rec.symbol), rec.trade_date, rec.mode, _record_path(rec))


def _entry_mismatch(left: Any, right: Any) -> list[str]:
    diffs: list[str] = []
    for field in ("leg1_side", "leg1_price", "leg1_qty", "leg1_source_lot"):
        if getattr(left, field, None) != getattr(right, field, None):
            diffs.append(f"{field}: full={getattr(left, field, None)!r} trunc={getattr(right, field, None)!r}")
    if _naive_cn(left.leg1_ts) != _naive_cn(right.leg1_ts):
        diffs.append(f"leg1_ts: full={left.leg1_ts!r} trunc={right.leg1_ts!r}")
    return diffs


def _same_float(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is right
    scale = max(abs(float(left)), abs(float(right)), 1.0)
    return abs(float(left) - float(right)) <= 1e-9 * scale


def _completion_mismatch(full: Any, trunc: Any) -> list[str]:
    diffs: list[str] = []
    for field in ("leg2_price", "leg2_qty", "leg2_source_lot", "round_status"):
        if getattr(full, field, None) != getattr(trunc, field, None):
            diffs.append(f"{field}: full={getattr(full, field, None)!r} trunc={getattr(trunc, field, None)!r}")
    if full.leg2_ts is None or trunc.leg2_ts is None or _naive_cn(full.leg2_ts) != _naive_cn(trunc.leg2_ts):
        diffs.append(f"leg2_ts: full={full.leg2_ts!r} trunc={trunc.leg2_ts!r}")
    for field in ("gross_spread", "net_spread"):
        if not _same_float(getattr(full, field, None), getattr(trunc, field, None)):
            diffs.append(f"{field}: full={getattr(full, field, None)!r} trunc={getattr(trunc, field, None)!r}")
    return diffs


def _assert_feature_frames_equal(
    full_slice: pl.DataFrame,
    trunc: pl.DataFrame,
    *,
    cutoff: datetime,
) -> int:
    if full_slice.columns != trunc.columns:
        raise BarLookaheadAuditError(
            f"cutoff={cutoff}: 特征帧列不一致: full={full_slice.columns} trunc={trunc.columns}"
        )
    left = full_slice.sort(["symbol", "datetime"])
    right = trunc.sort(["symbol", "datetime"])
    if left.height != right.height:
        raise BarLookaheadAuditError(
            f"cutoff={cutoff}: 特征帧行数不一致: full={left.height} trunc={right.height}"
        )
    for col in left.columns:
        if not left[col].equals(right[col]):
            diff_rows = [
                i for i in range(left.height) if left[col][i] != right[col][i]
            ]
            sample = diff_rows[0] if diff_rows else 0
            raise BarLookaheadAuditError(
                f"cutoff={cutoff}: 特征列 {col!r} 在 {len(diff_rows) or left.height} 行不一致; "
                f"首差行 symbol={left['symbol'][sample]} datetime={left['datetime'][sample]} "
                f"full={left[col][sample]!r} trunc={right[col][sample]!r}"
            )
    return right.height


def assert_feature_frame_prefix_equal(
    full_frame: pl.DataFrame,
    trunc_frame: pl.DataFrame,
    *,
    cutoff: datetime,
) -> int:
    """截断后重算的特征帧必须与全天特征帧 `datetime <= cutoff` 部分逐位一致。"""
    full_slice = full_frame.filter(pl.col("datetime") <= _naive_cn(cutoff))
    return _assert_feature_frames_equal(full_slice, trunc_frame, cutoff=cutoff)


def assert_bar_level_lookahead(
    raw_minute_frame: pl.DataFrame,
    *,
    cutoffs: Sequence[datetime],
    exit_delay_bars: int = 1,
    feature_builder: Callable[[Any], OfflineFeatureResult] = build_offline_feature_frame,
    runner: Callable[..., BacktestSummary] = run_mode_a_backtest,
    prev_close: Mapping[str, float] | None = None,
) -> BarLookaheadAuditReport:
    """从原始分钟帧按盘中 cutoff 截断重放，验证特征 / 入场 / 完成逐位一致。"""
    if not cutoffs:
        raise BarLookaheadAuditError("至少给一个盘中 cutoff；空列表没有审计内容")
    if raw_minute_frame is None or raw_minute_frame.is_empty():
        raise BarLookaheadAuditError("原始分钟帧为空，无法做 bar 级前向截断审计")

    full_loaded = prepare_loaded_minutes(raw_minute_frame)
    def _build(loaded: Any) -> OfflineFeatureResult:
        if feature_builder is build_offline_feature_frame:
            return feature_builder(loaded, prev_close=prev_close)
        return feature_builder(loaded)

    full_features = _build(full_loaded).frame
    if "datetime" not in full_features.columns:
        raise BarLookaheadAuditError("特征帧缺 datetime 列，无法按盘中时刻比对")
    full_summary = runner(full_features, exit_delay_bars=exit_delay_bars)
    assert_intraday_causal_order(
        full_features, full_summary.records, exit_delay_bars=exit_delay_bars
    )

    normalized_cutoffs = tuple(_naive_cn(c) for c in cutoffs)
    n_features = 0
    n_rounds = 0
    n_completed = 0
    for cutoff in normalized_cutoffs:
        trunc_raw = raw_minute_frame.filter(pl.col("datetime") <= cutoff)
        if trunc_raw.height == 0:
            raise BarLookaheadAuditError(f"cutoff={cutoff}: 截断后无任何 bar")
        if trunc_raw.height == raw_minute_frame.height:
            raise BarLookaheadAuditError(
                f"cutoff={cutoff}: 截断没有裁掉任何未来 bar —— 审计窗失效"
            )
        trunc_loaded = prepare_loaded_minutes(trunc_raw)
        trunc_features_result = _build(trunc_loaded)
        trunc_features = trunc_features_result.frame
        full_slice = full_features.filter(pl.col("datetime") <= cutoff)
        n_features += _assert_feature_frames_equal(
            full_slice, trunc_features, cutoff=cutoff
        )
        trunc_summary = runner(trunc_features, exit_delay_bars=exit_delay_bars)
        assert_intraday_causal_order(
            trunc_features, trunc_summary.records, exit_delay_bars=exit_delay_bars
        )

        full_by_key = {_record_key(r): r for r in full_summary.records if r.leg1_ts is not None}
        trunc_by_key = {_record_key(r): r for r in trunc_summary.records if r.leg1_ts is not None}
        if len(full_by_key) != len(full_summary.records) or len(trunc_by_key) != len(trunc_summary.records):
            raise BarLookaheadAuditError(f"cutoff={cutoff}: 记录身份键重复")

        in_window_full = {
            key: rec for key, rec in full_by_key.items() if _naive_cn(rec.leg1_ts) <= cutoff
        }
        for key, full_rec in in_window_full.items():
            trunc_rec = trunc_by_key.get(key)
            if trunc_rec is None:
                raise BarLookaheadAuditError(
                    f"cutoff={cutoff}: 全天已入场轮次 {key} 在截断运行中缺失"
                )
            diffs = _entry_mismatch(full_rec, trunc_rec)
            if diffs:
                raise BarLookaheadAuditError(
                    f"cutoff={cutoff}: {key} 入场字段不一致: {diffs}"
                )
            if full_rec.round_status == "completed" and full_rec.leg2_ts is not None and _naive_cn(full_rec.leg2_ts) <= cutoff:
                if trunc_rec.round_status != "completed":
                    raise BarLookaheadAuditError(
                        f"cutoff={cutoff}: {key} 全天已完成且 leg2_ts<=cutoff，"
                        f"截断运行却是 {trunc_rec.round_status}"
                    )
                cdiffs = _completion_mismatch(full_rec, trunc_rec)
                if cdiffs:
                    raise BarLookaheadAuditError(
                        f"cutoff={cutoff}: {key} 完成字段不一致: {cdiffs}"
                    )
                n_completed += 1
        for key, trunc_rec in trunc_by_key.items():
            if key not in full_by_key:
                raise BarLookaheadAuditError(
                    f"cutoff={cutoff}: 截断运行出现全天运行没有的轮次 {key}"
                )
            if trunc_rec.round_status == "completed":
                full_rec = full_by_key[key]
                if full_rec.round_status != "completed":
                    raise BarLookaheadAuditError(
                        f"cutoff={cutoff}: 截断运行 completed 但全天运行为 {full_rec.round_status}: {key}"
                    )
                if full_rec.leg2_ts is None or _naive_cn(full_rec.leg2_ts) > cutoff:
                    raise BarLookaheadAuditError(
                        f"cutoff={cutoff}: 截断运行 completed 但全天 leg2_ts 晚于 cutoff: {key}"
                    )
        n_rounds += len(trunc_by_key)

    return BarLookaheadAuditReport(
        cutoffs=normalized_cutoffs,
        n_feature_rows_compared=n_features,
        n_rounds_compared=n_rounds,
        n_completed_compared=n_completed,
    )


def build_bar_replay_rows(
    raw_minute_frame: pl.DataFrame,
    cutoff_ts: datetime,
    *,
    exit_delay_bars: int = 1,
) -> tuple[dict[str, Any], ...]:
    """给 `lookahead_fixture` 的 bar 级入口：截断原始分钟帧 → 特征 → 回测行。

    只返回 `record_to_row` 形状的字典；时间戳入口的 `t` 必须带时区（由夹具校验）。
    """
    from app.backtest.lookahead_fixture.entries import records_to_rows

    cutoff_naive = _naive_cn(cutoff_ts)
    trunc_raw = raw_minute_frame.filter(pl.col("datetime") <= cutoff_naive)
    if trunc_raw.height >= raw_minute_frame.height or trunc_raw.height == 0:
        raise BarLookaheadAuditError(
            f"bar 截断未生效: raw={raw_minute_frame.height} trunc={trunc_raw.height}"
        )
    loaded = prepare_loaded_minutes(trunc_raw)
    features = build_offline_feature_frame(loaded)
    summary = run_mode_a_backtest(features.frame, exit_delay_bars=exit_delay_bars)
    rows = records_to_rows(summary.records)
    return tuple(
        sorted(
            rows,
            key=lambda r: (str(r["path"]), str(r["mode"]), str(r["leg1_ts"]), str(r["symbol"])),
        )
    )


__all__ = [
    "BarLookaheadAuditError",
    "BarLookaheadAuditReport",
    "assert_bar_level_lookahead",
    "assert_feature_frame_prefix_equal",
    "assert_intraday_causal_order",
    "build_bar_replay_rows",
]
