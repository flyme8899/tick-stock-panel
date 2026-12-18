"""Batch F2b 模拟盘修复回归测试 (P1-6 除权回合 / P2-1 涨跌停口径 / P2-2 去锁内全盘扫描)。

覆盖:
- round_trips 按台账顺序处理 corp_action (数量 × factor、批次总成本不变), 与
  replay_positions 同口径; 除权/送转/缩股后卖出完整配对, 回合/胜率/已实现盈亏一致;
- limit_pct / limit_prices 股票复用 app.price_limits 权威口径, ETF 按科创板
  588xxx 与名称口径 (科创/创业/双创) 区分 20%, 深市主板 ETF (159919/159928) 与
  沪市主板 ETF 保持 10%;
- load_orders 进程内缓存 (写入同步失效 + 目录/文件指纹校验) 与日K按 date= 分区
  精准裁剪 (目标/最近 1 个分区, 非分区布局安全回退)。
"""
from __future__ import annotations

import json as _stdlib_json
import math
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.market_time import CN_TZ  # noqa: F401 — 与其它 paper 测试保持同一时区常量导入约定
from app.strategy import paper
from app.tickflow.repository import DataStore, KlineRepository

SYM = "600519.SH"
DAY = date(2026, 9, 24)


# ── 测试夹具 ────────────────────────────────────────────
def _cap(tmp_path: Path, cash: float = 1_000_000.0):
    return paper.create_account(tmp_path, cash)


def _write_daily_rows(
    tmp_path: Path,
    symbol: str,
    rows: list[tuple[date, float, float]],
    *,
    asset_type: str = "stock",
) -> None:
    """按日期分区落盘日K: rows = [(date, open, close)] (raw 不复权)。"""
    repo = KlineRepository(DataStore(tmp_path))
    df = pl.DataFrame(
        {
            "symbol": [symbol] * len(rows),
            "date": [r[0] for r in rows],
            "open": [r[1] for r in rows],
            "high": [max(r[1], r[2]) for r in rows],
            "low": [min(r[1], r[2]) for r in rows],
            "close": [r[2] for r in rows],
            "volume": [10000.0] * len(rows),
            "amount": [r[2] * 10000.0 for r in rows],
        }
    )
    if asset_type == "etf":
        repo.append_etf_daily(df)
    else:
        repo.append_daily(df)


def _write_instrument_names(tmp_path: Path, sub: str, rows: list[tuple[str, str]]) -> None:
    path = tmp_path / sub / f"{sub}.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        {"symbol": [r[0] for r in rows], "name": [r[1] for r in rows]},
    ).write_parquet(path)


def _fill_row(
    seq: int,
    day: date,
    side: str,
    qty: int,
    price: float,
    fee: float,
    symbol: str = SYM,
) -> dict:
    return {
        "seq": seq, "ts": "", "date": day.isoformat(), "order_id": f"o{seq}",
        "symbol": symbol, "asset_type": "stock", "side": side,
        "qty": qty, "price": price, "fee": fee, "kind": "fill",
    }


def _corp_row(seq: int, day: date, factor: float, *, symbol: str = SYM, qty_before: int = 0) -> dict:
    return {
        "seq": seq, "ts": "", "date": day.isoformat(), "order_id": None,
        "symbol": symbol, "asset_type": "stock", "side": "corp_action",
        "kind": "corp_action", "factor": factor,
        "qty_before": qty_before, "cost_before": 0.0,
    }


def _spy_json_loads(monkeypatch: pytest.MonkeyPatch) -> dict:
    """统计 paper 模块里 json.loads 的调用次数 (只替换 paper.json, 不影响全局)。"""
    real = paper.json
    calls = {"loads": 0}

    def counting_loads(*args, **kwargs):
        calls["loads"] += 1
        return real.loads(*args, **kwargs)

    monkeypatch.setattr(paper, "json", SimpleNamespace(loads=counting_loads, dumps=real.dumps))
    return calls


def _spy_scan_parquet(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """记录 paper 模块每次 pl.scan_parquet(source) 的 source 路径。"""
    calls: list[str] = []
    real_scan = paper.pl.scan_parquet

    def spy_scan(source, *args, **kwargs):
        calls.append(source if isinstance(source, str) else str(source))
        return real_scan(source, *args, **kwargs)

    monkeypatch.setattr(paper.pl, "scan_parquet", spy_scan)
    return calls


# ── P1-6: round_trips 处理 corp_action ──────────────────
def test_round_trips_applies_corp_action_before_sell(tmp_path):
    """买入 1000 @ 20 → 10 送 10 (factor=2) → 卖出 2000 @ 11: 完整一回合不丢."""
    buy_day, ex_day, sell_day = date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3)
    _cap(tmp_path)
    buy_fee = paper.buy_fee(1000, 20.0, paper.DEFAULT_COMMISSION_PCT)
    sell_fee = paper.sell_fee(2000, 11.0, paper.DEFAULT_COMMISSION_PCT, paper.DEFAULT_STAMP_TAX_PCT)
    for row in (
        _fill_row(1, buy_day, "buy", 1000, 20.0, buy_fee),
        _corp_row(2, ex_day, 2.0, qty_before=1000),
        _fill_row(3, sell_day, "sell", 2000, 11.0, sell_fee),
    ):
        paper._append_fill(tmp_path, row)

    rounds = paper.round_trips(tmp_path)
    assert len(rounds) == 1  # 除权后 2000 股完整配对, 不丢回合
    r = rounds[0]
    assert r["qty"] == 2000
    assert r["open_date"] == buy_day.isoformat()
    assert r["close_date"] == sell_day.isoformat()

    total_cost = 1000 * 20.0 + buy_fee  # 除权只改数量/单位成本, 总成本不变
    expected_pnl = 2000 * 11.0 - sell_fee - total_cost
    assert r["pnl"] == pytest.approx(expected_pnl, abs=0.01)
    assert r["pnl_pct"] == pytest.approx(expected_pnl / total_cost * 100, abs=0.01)

    st = paper.stats(tmp_path)
    assert st["rounds"] == 1
    assert st["win_rate"] == 100.0
    assert st["realized_pnl"] == pytest.approx(expected_pnl, abs=0.01)
    assert st["profit_loss_ratio"] is None and st["avg_holding_days"] == 2.0

    # 与 replay_positions / 现金变化一致
    positions, cash = paper.replay_positions(tmp_path)
    assert positions[SYM]["qty"] == 0
    assert cash == pytest.approx(1_000_000 + expected_pnl, abs=0.01)
    assert st["realized_pnl"] == pytest.approx(cash - 1_000_000, abs=0.01)


def test_round_trips_corp_action_then_two_sells_keep_fifo_lots(tmp_path):
    """两批买入 → 送转 factor=2 → 分两笔卖出: 调整后 FIFO 批次逐笔配对, 胜率/盈亏比准确."""
    d1, d2, ex, s1, s2 = (
        date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3),
        date(2026, 9, 4), date(2026, 9, 7),
    )
    _cap(tmp_path)
    costs = []
    for seq, day, qty, price in ((1, d1, 1000, 20.0), (2, d2, 500, 24.0)):
        fee = paper.buy_fee(qty, price, paper.DEFAULT_COMMISSION_PCT)
        costs.append(qty * price + fee)
        paper._append_fill(tmp_path, _fill_row(seq, day, "buy", qty, price, fee))
    paper._append_fill(tmp_path, _corp_row(3, ex, 2.0, qty_before=1500))

    sell_rows = ((4, s1, 2000, 11.0), (5, s2, 1000, 12.5))
    sell_fees = []
    for seq, day, qty, price in sell_rows:
        fee = paper.sell_fee(qty, price, paper.DEFAULT_COMMISSION_PCT, paper.DEFAULT_STAMP_TAX_PCT)
        sell_fees.append(fee)
        paper._append_fill(tmp_path, _fill_row(seq, day, "sell", qty, price, fee))

    rounds = paper.round_trips(tmp_path)
    assert len(rounds) == 2
    # 送转后: 第一批 1000→2000 股 (date=d1), 第二批 500→1000 股 (date=d2)
    assert [r["qty"] for r in rounds] == [2000, 1000]
    assert [r["open_date"] for r in rounds] == [d1.isoformat(), d2.isoformat()]
    assert [r["close_date"] for r in rounds] == [s1.isoformat(), s2.isoformat()]

    pnl1 = 2000 * 11.0 - sell_fees[0] - costs[0]
    pnl2 = 1000 * 12.5 - sell_fees[1] - costs[1]
    assert rounds[0]["pnl"] == pytest.approx(pnl1, abs=0.01)
    assert rounds[1]["pnl"] == pytest.approx(pnl2, abs=0.01)
    assert rounds[0]["pnl_pct"] == pytest.approx(pnl1 / costs[0] * 100, abs=0.01)
    assert rounds[1]["pnl_pct"] == pytest.approx(pnl2 / costs[1] * 100, abs=0.01)

    st = paper.stats(tmp_path)
    assert st["rounds"] == 2 and st["win_rate"] == 100.0
    assert st["realized_pnl"] == pytest.approx(pnl1 + pnl2, abs=0.01)

    positions, cash = paper.replay_positions(tmp_path)
    assert positions[SYM]["qty"] == 0
    assert cash == pytest.approx(1_000_000 + pnl1 + pnl2, abs=0.01)


def test_round_trips_corp_action_reverse_split_keeps_total_cost(tmp_path):
    """缩股 (factor=0.5): 1000→500 股, 总成本不变; 卖出 500 股完整配对."""
    d1, ex, s1 = date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3)
    _cap(tmp_path)
    buy_fee = paper.buy_fee(1000, 10.0, paper.DEFAULT_COMMISSION_PCT)
    sell_fee = paper.sell_fee(500, 22.0, paper.DEFAULT_COMMISSION_PCT, paper.DEFAULT_STAMP_TAX_PCT)
    paper._append_fill(tmp_path, _fill_row(1, d1, "buy", 1000, 10.0, buy_fee))
    paper._append_fill(tmp_path, _corp_row(2, ex, 0.5, qty_before=1000))
    paper._append_fill(tmp_path, _fill_row(3, s1, "sell", 500, 22.0, sell_fee))

    rounds = paper.round_trips(tmp_path)
    assert len(rounds) == 1 and rounds[0]["qty"] == 500
    expected = 500 * 22.0 - sell_fee - (1000 * 10.0 + buy_fee)
    assert rounds[0]["pnl"] == pytest.approx(expected, abs=0.01)


def test_round_trips_ignores_non_finite_corp_action_factor(tmp_path):
    """corp_action factor 为 NaN/inf 时忽略, 不污染批次与 /api/paper/stats (不产 NaN)."""
    d1, ex, s1 = date(2026, 9, 1), date(2026, 9, 2), date(2026, 9, 3)
    _cap(tmp_path)
    buy_fee = paper.buy_fee(1000, 20.0, paper.DEFAULT_COMMISSION_PCT)
    sell_fee = paper.sell_fee(1000, 21.0, paper.DEFAULT_COMMISSION_PCT, paper.DEFAULT_STAMP_TAX_PCT)
    paper._append_fill(tmp_path, _fill_row(1, d1, "buy", 1000, 20.0, buy_fee))
    for seq, bad in ((2, float("nan")), (3, float("inf")), (4, float("-inf"))):
        row = _corp_row(seq, ex, 1.0)
        row["factor"] = bad
        paper._append_fill(tmp_path, row)
    paper._append_fill(tmp_path, _fill_row(5, s1, "sell", 1000, 21.0, sell_fee))

    rounds = paper.round_trips(tmp_path)
    assert len(rounds) == 1
    r = rounds[0]
    assert r["qty"] == 1000
    expected_pnl = 1000 * 21.0 - sell_fee - (1000 * 20.0 + buy_fee)
    assert math.isfinite(r["pnl"])
    assert r["pnl"] == pytest.approx(expected_pnl, abs=0.01)
    st = paper.stats(tmp_path)
    assert math.isfinite(st["realized_pnl"])
    assert st["realized_pnl"] == pytest.approx(expected_pnl, abs=0.01)


# ── P2-1: 涨跌停口径统一 app.price_limits ────────────────
def test_limit_pct_stock_board_authority():
    # 北交所全号段 30%: 43/83/87/92 旧段 + 82x/88x 新段
    for sym in ("430047.BJ", "830799.BJ", "871981.BJ", "920002.BJ", "889999.BJ", "820001.BJ"):
        assert paper.limit_pct(sym, "stock") == pytest.approx(0.30), sym
    # 创业板/科创板 20%
    for sym in ("300750.SZ", "301236.SZ", "302132.SZ", "688981.SH", "689009.SH"):
        assert paper.limit_pct(sym, "stock") == pytest.approx(0.20), sym
    # 主板 10%
    for sym in ("600519.SH", "000001.SZ", "002594.SZ"):
        assert paper.limit_pct(sym, "stock") == pytest.approx(0.10), sym


def test_limit_pct_st_name_only_on_main_board_before_cutoff():
    # 主板 ST: 2026-07-06 前 5%, 当日起 10%
    assert paper.limit_pct("600519.SH", "stock", name="*ST某某", trade_date=date(2025, 6, 2)) == pytest.approx(0.05)
    assert paper.limit_pct("600519.SH", "stock", name="*ST某某", trade_date=date(2026, 7, 6)) == pytest.approx(0.10)
    assert paper.limit_pct("000001.SZ", "stock", name="ST某某", trade_date=date(2025, 6, 2)) == pytest.approx(0.05)
    # 创业板/科创板 ST 仍 20%, 北交所 ST 仍 30%
    assert paper.limit_pct("300750.SZ", "stock", name="*ST创业", trade_date=date(2025, 6, 2)) == pytest.approx(0.20)
    assert paper.limit_pct("830799.BJ", "stock", name="*ST北交", trade_date=date(2025, 6, 2)) == pytest.approx(0.30)
    # 未传 name/日期: 按板块默认 (不破坏旧签名)
    assert paper.limit_pct("600519.SH", "stock", trade_date=date(2025, 6, 2)) == pytest.approx(0.10)


def test_limit_pct_etf_growth_and_main_board():
    # 科创板 ETF 588xxx 一律 20%
    for sym in ("588000.SH", "588200.SH", "588020.SH"):
        assert paper.limit_pct(sym, "etf") == pytest.approx(0.20), sym
    # 主板 ETF 10%: 沪市 510300/510500 与 深市 159919/159928 (不能把 159 一刀切)
    for sym in ("510300.SH", "510500.SH", "159919.SZ", "159928.SZ"):
        assert paper.limit_pct(sym, "etf") == pytest.approx(0.10), sym
    assert paper.limit_pct("159919.SZ", "etf", name="沪深300ETF嘉实") == pytest.approx(0.10)
    assert paper.limit_pct("159928.SZ", "etf", name="消费ETF") == pytest.approx(0.10)
    # 深市创业板/双创主题 ETF (名称口径) 20%
    assert paper.limit_pct("159915.SZ", "etf", name="创业板ETF易方达") == pytest.approx(0.20)
    assert paper.limit_pct("159781.SZ", "etf", name="双创50ETF") == pytest.approx(0.20)
    assert paper.limit_pct("159783.SZ", "etf", name="科创创业50ETF") == pytest.approx(0.20)
    # 债券 ETF (科创债ETF) 不因名称含「科创」误判 20%
    assert paper.limit_pct("159118.SZ", "etf", name="科创债ETF") == pytest.approx(0.10)
    # 价格口径同源
    up, down = paper.limit_prices(1.0, "588000.SH", "etf")
    assert (up, down) == pytest.approx((1.2, 0.8))
    up, down = paper.limit_prices(10.0, "510300.SH", "etf")
    assert (up, down) == pytest.approx((11.0, 9.0))


def test_etf_growth_fill_not_rejected_at_15pct_move(tmp_path):
    """创业板 ETF (159915, 名称含创业板) +15% 不应被 10% 涨停误拒."""
    prev = DAY - timedelta(days=1)
    _write_daily_rows(tmp_path, "159915.SZ", [(prev, 1.0, 1.0), (DAY, 1.15, 1.15)], asset_type="etf")
    _write_instrument_names(tmp_path, "instruments_etf", [("159915.SZ", "创业板ETF易方达")])
    _cap(tmp_path)
    order, err = paper.create_order(
        tmp_path, "159915.SZ", "buy", qty=1000, order_type="next_open", asset_type="etf", ref_price=1.0,
    )
    assert err is None
    summary = paper.settle_day(tmp_path, DAY.isoformat())
    assert summary["filled"] == 1 and summary["expired"] == 0
    assert paper.get_order(tmp_path, order["id"])["status"] == "filled"


def test_etf_main_board_fill_still_rejects_at_10pct_limit(tmp_path):
    """深市主板 ETF (159928 消费ETF) 仍按 10%: +15% 开盘买不进 → 拒单留痕."""
    prev = DAY - timedelta(days=1)
    _write_daily_rows(tmp_path, "159928.SZ", [(prev, 1.0, 1.0), (DAY, 1.15, 1.15)], asset_type="etf")
    _write_instrument_names(tmp_path, "instruments_etf", [("159928.SZ", "消费ETF")])
    _cap(tmp_path)
    order, err = paper.create_order(
        tmp_path, "159928.SZ", "buy", qty=1000, order_type="next_open", asset_type="etf", ref_price=1.0,
    )
    assert err is None
    summary = paper.settle_day(tmp_path, DAY.isoformat())
    assert summary["filled"] == 0 and summary["expired"] == 1
    got = paper.get_order(tmp_path, order["id"])
    assert got["status"] == "expired" and "涨停" in got["reason"]


# ── P2-2: 订单缓存 + 日K分区裁剪 ────────────────────────
def test_load_orders_cached_and_invalidated_on_save(tmp_path, monkeypatch):
    _cap(tmp_path)
    a, _ = paper.create_order(tmp_path, SYM, "buy", qty=100, ref_price=10.0)
    b, _ = paper.create_order(tmp_path, "000001.SZ", "buy", qty=200, ref_price=5.0)
    orders_dir = paper._orders_dir(tmp_path)

    calls = _spy_json_loads(monkeypatch)
    first = paper.load_orders(tmp_path)
    assert {o["id"] for o in first} == {a["id"], b["id"]}
    parsed_once = calls["loads"]
    assert parsed_once == 2  # 每个订单文件只解析一次

    # 重复调用不再解析 JSON
    for _ in range(5):
        assert len(paper.load_orders(tmp_path)) == 2
    assert calls["loads"] == parsed_once

    # 返回副本: 调用方改字典不污染缓存
    first[0]["qty"] = 777777
    assert all(o["qty"] != 777777 for o in paper.load_orders(tmp_path))

    # 外部直接改写 order 文件 (不经 save_order) → 目录/文件指纹校验立刻发现
    path_a = orders_dir / f"{a['id']}.json"
    raw = _stdlib_json.loads(path_a.read_text(encoding="utf-8"))
    raw["qty"] = 12345
    path_a.write_text(_stdlib_json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    reloaded = {o["id"]: o for o in paper.load_orders(tmp_path)}
    assert reloaded[a["id"]]["qty"] == 12345

    # 外部新增订单文件也被发现
    extra = dict(raw, id="order_external_new")
    (orders_dir / "order_external_new.json").write_text(
        _stdlib_json.dumps(extra, ensure_ascii=False), encoding="utf-8",
    )
    assert "order_external_new" in {o["id"] for o in paper.load_orders(tmp_path)}

    # 写入路径 save_order 同步失效 → 立即读到新值
    paper.save_order(tmp_path, {**raw, "qty": 123})
    got = {o["id"]: o for o in paper.load_orders(tmp_path)}
    assert got[a["id"]]["qty"] == 123

    # 全部撤单后 evaluate_intraday 多次: 零重复 JSON 解析
    for o in paper.load_orders(tmp_path):
        if o["status"] == "pending":
            paper.cancel_order(tmp_path, o["id"])
    paper.load_orders(tmp_path)  # 预热缓存
    calls["loads"] = 0
    assert paper.evaluate_intraday(tmp_path, {SYM: 10.0, "000001.SZ": 5.0}) == []
    assert paper.evaluate_intraday(tmp_path, {SYM: 10.0, "000001.SZ": 5.0}) == []
    assert calls["loads"] == 0


def test_read_daily_bar_and_prev_close_scan_single_partition(tmp_path, monkeypatch):
    """50 个历史分区 + 最早分区损坏: 只读目标/最近 1 个分区, 不扫全量 **/*.parquet."""
    days = [DAY - timedelta(days=49 - i) for i in range(50)]
    rows = [(d, 10.0 + i, 10.5 + i) for i, d in enumerate(days)]
    _write_daily_rows(tmp_path, SYM, rows)
    # 最早分区写坏: 若仍全量 scan 会读到坏文件而失败
    (tmp_path / "kline_daily" / f"date={days[0].isoformat()}" / "part.parquet").write_bytes(b"bad-parquet")

    calls = _spy_scan_parquet(monkeypatch)
    bar = paper.read_daily_bar(tmp_path, SYM, "stock", DAY.isoformat())
    assert bar is not None
    assert bar["open"] == pytest.approx(rows[-1][1])
    assert bar["close"] == pytest.approx(rows[-1][2])
    assert len(calls) == 1
    assert f"date={DAY.isoformat()}" in calls[0] and "**" not in calls[0]

    calls.clear()
    prev = paper._prev_close(tmp_path, SYM, "stock", DAY.isoformat())
    assert prev == pytest.approx(rows[-2][2])
    assert len(calls) == 1
    assert f"date={days[-2].isoformat()}" in calls[0] and "**" not in calls[0]

    # 缺分区: 目标日无数据 → None 且零扫描; 最早日之前无分区 → None 且零扫描
    calls.clear()
    assert paper.read_daily_bar(tmp_path, SYM, "stock", (DAY + timedelta(days=1)).isoformat()) is None
    assert paper._prev_close(tmp_path, SYM, "stock", days[0].isoformat()) is None
    assert calls == []


def test_prev_close_backtracks_past_suspended_partition(tmp_path, monkeypatch):
    """停牌复牌首日: 最近分区无该股 (聚合空帧) 时必须继续向更早分区回溯."""
    t0, t1, t2 = DAY - timedelta(days=2), DAY - timedelta(days=1), DAY
    _write_daily_rows(tmp_path, SYM, [(t0, 10.0, 10.0), (t2, 11.0, 11.0)])
    _write_daily_rows(tmp_path, "000001.SZ", [(t0, 5.0, 5.0), (t1, 5.5, 5.5), (t2, 6.0, 6.0)])

    calls = _spy_scan_parquet(monkeypatch)
    assert paper._prev_close(tmp_path, SYM, "stock", t2.isoformat()) == pytest.approx(10.0)
    assert len(calls) == 2
    assert f"date={t1.isoformat()}" in calls[0] and "**" not in calls[0]
    assert f"date={t0.isoformat()}" in calls[1] and "**" not in calls[1]

    # 正常未停牌股仍只扫最近 1 个分区
    calls.clear()
    assert paper._prev_close(tmp_path, "000001.SZ", "stock", t2.isoformat()) == pytest.approx(5.5)
    assert len(calls) == 1
    assert f"date={t1.isoformat()}" in calls[0] and "**" not in calls[0]


def test_latest_close_prices_prunes_partitions_and_stops_when_all_found(tmp_path, monkeypatch):
    """50 个分区 + 最早分区损坏: 倒序只扫最近分区, 停牌股自动回退前一日, 找齐即停."""
    days = [DAY - timedelta(days=49 - i) for i in range(50)]
    rows = [(d, 10.0 + i, 10.0 + i) for i, d in enumerate(days)]
    _write_daily_rows(tmp_path, SYM, rows)
    _write_daily_rows(tmp_path, "000001.SZ", [(days[-2], 5.0, 5.0)])
    (tmp_path / "kline_daily" / f"date={days[0].isoformat()}" / "part.parquet").write_bytes(b"bad-parquet")

    calls = _spy_scan_parquet(monkeypatch)
    prices = paper.latest_close_prices(tmp_path, {SYM: "stock", "000001.SZ": "stock"})
    assert prices == pytest.approx({SYM: rows[-1][2], "000001.SZ": 5.0})
    assert len(calls) == 2
    assert f"date={days[-1].isoformat()}" in calls[0]
    assert f"date={days[-2].isoformat()}" in calls[1]
    assert all("**" not in c for c in calls)


def test_daily_reader_falls_back_for_flat_layout(tmp_path):
    """非 date= 分区布局 (平铺 parquet) 安全回退全量 scan, 行为不变."""
    base = tmp_path / "kline_daily"
    base.mkdir(parents=True)
    pl.DataFrame(
        {
            "symbol": [SYM, SYM],
            "date": [DAY - timedelta(days=1), DAY],
            "open": [10.0, 10.2],
            "high": [10.1, 10.6],
            "low": [9.9, 10.1],
            "close": [10.0, 10.5],
            "volume": [1.0, 1.0],
            "amount": [1.0, 1.0],
        }
    ).write_parquet(base / "part.parquet")
    bar = paper.read_daily_bar(tmp_path, SYM, "stock", DAY.isoformat())
    assert bar is not None
    assert bar["open"] == pytest.approx(10.2)
    assert bar["close"] == pytest.approx(10.5)
    assert paper._prev_close(tmp_path, SYM, "stock", DAY.isoformat()) == pytest.approx(10.0)
    assert paper.latest_close_prices(tmp_path, {SYM: "stock"}) == pytest.approx({SYM: 10.5})


def test_index_close_uses_exact_partition(tmp_path, monkeypatch):
    rows = [(DAY - timedelta(days=1), 4000.0), (DAY, 4050.0)]
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_index_daily(
        pl.DataFrame(
            {
                "symbol": ["000300.SH"] * 2,
                "date": [r[0] for r in rows],
                "open": [r[1] for r in rows],
                "high": [r[1] for r in rows],
                "low": [r[1] for r in rows],
                "close": [r[1] for r in rows],
                "volume": [1.0, 1.0],
                "amount": [1.0, 1.0],
            }
        )
    )
    old = tmp_path / "kline_index_daily" / f"date={(DAY - timedelta(days=2)).isoformat()}"
    old.mkdir(parents=True, exist_ok=True)
    (old / "part.parquet").write_bytes(b"bad-parquet")

    calls = _spy_scan_parquet(monkeypatch)
    assert paper._index_close(tmp_path, DAY.isoformat()) == pytest.approx(4050.0)
    assert len(calls) == 1
    assert f"date={DAY.isoformat()}" in calls[0] and "**" not in calls[0]
