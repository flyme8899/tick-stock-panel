"""全仓北京时间时钟回归测试。

覆盖:
- AST 守卫: backend/app 中除明确保留清单外, 不允许裸 ``date.today()`` /
  ``datetime.now()`` (无参数 = 宿主本地时钟), 防止 UTC/美西主机跨零点错日。
- 行为跨零点: UTC 20:00 = 北京次日 04:00 时, 日期落盘 / 默认窗口 / 查询
  校验均取北京日期; 需要 naive datetime 的地方保持 naive 但值为北京墙钟,
  避免 naive/aware TypeError。
"""
from __future__ import annotations

import ast
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl

from app.market_time import CN_TZ

APP_DIR = Path(__file__).resolve().parents[1] / "app"

# 明确保留不动: 这些位置的裸时钟不参与 A 股日期窗口 / 北京日期判断。
ALLOWED_HOST_CLOCK_FILES = {
    "api/analysis.py",
    "factors/store.py",
    "fund_flow/store.py",
    "services/ext_data.py",
    "services/regime_caliber.py",
    "strategy/paper.py",
    "strategy/paper_auto.py",
    "custom/dsa/news_bridge.py",
}


def _bare_host_clock_calls(source: str) -> list[tuple[int, str]]:
    """返回等价宿主本地 naive 时钟的 today()/now() 调用（含 now(None)/tz=None）。"""
    tree = ast.parse(source)
    hits: list[tuple[int, str]] = []

    def _is_none(node: ast.AST | None) -> bool:
        return isinstance(node, ast.Constant) and node.value is None

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr not in {"today", "now"}:
            continue
        if not isinstance(func.value, ast.Name):
            continue
        if func.value.id not in {"date", "datetime", "_date"}:
            continue
        args_are_naive = not node.args or all(_is_none(arg) for arg in node.args)
        kwargs_are_naive = not node.keywords or all(
            kw.arg == "tz" and _is_none(kw.value) for kw in node.keywords
        )
        if func.attr == "today":
            if args_are_naive and kwargs_are_naive:
                hits.append((node.lineno, f"{func.value.id}.{func.attr}()"))
        elif args_are_naive and kwargs_are_naive:
            # datetime.now() / datetime.now(None) / datetime.now(tz=None)
            # 都等价于宿主本地 naive 时钟；带真实时区对象才是合法 aware 调用。
            hits.append((node.lineno, f"{func.value.id}.{func.attr}()"))
    return hits


def test_backend_app_has_no_unguarded_host_local_clock() -> None:
    violations: list[str] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        rel = path.relative_to(APP_DIR).as_posix()
        if rel in ALLOWED_HOST_CLOCK_FILES:
            continue
        source = path.read_text(encoding="utf-8")
        for lineno, call in _bare_host_clock_calls(source):
            violations.append(f"{rel}:{lineno}: {call}")

    assert violations == [], (
        "backend/app 存在裸宿主时钟调用; 日期判断用 cn_today(), "
        "需要 naive datetime 用 cn_now().replace(tzinfo=None):\n"
        + "\n".join(violations)
    )


def test_clock_guard_detects_bare_calls_but_allows_aware_now() -> None:
    source = (
        "from datetime import date, datetime\n"
        "date.today()\n"
        "datetime.now()\n"
        "datetime.now(__import__('datetime').timezone.utc)\n"
        "datetime.now(None)\n"
        "datetime.now(tz=None)\n"
        "# date.today()\n"
    )
    hits = _bare_host_clock_calls(source)
    assert [hit[0] for hit in hits] == [2, 3, 5, 6]


def test_utc_2000_is_next_beijing_day() -> None:
    instant = datetime(2030, 1, 1, 20, 0, tzinfo=UTC)
    assert instant.astimezone(CN_TZ).date() == date(2030, 1, 2)
    assert instant.astimezone(CN_TZ).replace(tzinfo=None) == datetime(2030, 1, 2, 4, 0)


def test_index_sync_daily_default_window_uses_naive_beijing_wall_clock(monkeypatch) -> None:
    from app.api import indices

    fake_now = datetime(2030, 1, 1, 20, 0, tzinfo=UTC).astimezone(CN_TZ)
    monkeypatch.setattr(indices, "cn_now", lambda: fake_now, raising=False)

    captured: dict[str, object] = {}

    class _Cap:
        def has(self, _cap) -> bool:
            return True

    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(repo=object(), capabilities=_Cap()),
        )
    )
    monkeypatch.setattr(indices.index_sync, "sync_index_instruments", lambda _repo: 1)

    def _capture(_repo, _capset, *, start_date=None, end_date=None):
        captured["start"] = start_date
        captured["end"] = end_date
        return 3

    monkeypatch.setattr(indices.index_sync, "sync_and_persist_index_daily", _capture)

    result = indices.sync_index_daily(request, days=10)

    assert result == {"status": "ok", "index_count": 1, "rows_written": 3}
    end = captured["end"]
    start = captured["start"]
    assert isinstance(end, datetime) and end.tzinfo is None
    assert isinstance(start, datetime) and start.tzinfo is None
    assert end == datetime(2030, 1, 2, 4, 0)
    assert start == end - timedelta(days=10)


def test_custom_provider_test_dataset_uses_naive_beijing_wall_clock(monkeypatch) -> None:
    from app.data_providers.custom import provider as provider_mod

    fake_now = datetime(2030, 1, 1, 20, 0, tzinfo=UTC).astimezone(CN_TZ)
    monkeypatch.setattr(provider_mod, "cn_now", lambda: fake_now, raising=False)

    provider = object.__new__(provider_mod.GenericHTTPProvider)
    cfg = SimpleNamespace(asset_type_param=None, freq_param=None)
    captured: dict[str, object] = {}

    def _fake_request(_cfg, **kwargs):
        captured.update(kwargs)
        return []

    provider._dataset = lambda _name: cfg
    provider._request_rows = _fake_request
    provider._mapped_frame = lambda _cfg, _rows: pl.DataFrame()
    provider.name = "custom"

    provider.test_dataset("daily")

    end = captured["end_time"]
    start = captured["start_time"]
    assert isinstance(end, datetime) and end.tzinfo is None
    assert isinstance(start, datetime) and start.tzinfo is None
    assert end == datetime(2030, 1, 2, 4, 0)
    assert start == end - timedelta(days=7)


def test_pool_cache_as_of_uses_beijing_today(monkeypatch, tmp_path: Path) -> None:
    from app.tickflow import pools

    fake_today = date(2030, 1, 2)
    symbols = [f"{i:06d}.SZ" for i in range(1, 1001)]
    monkeypatch.setattr(pools, "cn_today", lambda: fake_today, raising=False)
    monkeypatch.setattr(
        pools, "settings", SimpleNamespace(data_dir=tmp_path), raising=False
    )
    monkeypatch.setattr(pools, "_fetch_pool", lambda _pool_id: symbols)

    got = pools.get_pool("CN_Equity_A", refresh=True)

    assert got == symbols
    df = pl.read_parquet(tmp_path / "pools" / "CN_Equity_A.parquet")
    assert df["as_of"].to_list() == [fake_today] * len(symbols)


def test_repair_daily_validation_uses_beijing_today(monkeypatch) -> None:
    from app.jobs import daily_pipeline
    from app.services import repair_daily

    fake_today = date(2030, 1, 2)
    monkeypatch.setattr(repair_daily, "cn_today", lambda: fake_today, raising=False)
    monkeypatch.setattr(
        daily_pipeline,
        "run_now",
        lambda _repo, _capset, **kwargs: {"ok": True, "kwargs": kwargs},
    )

    result = repair_daily.run_repair_daily(object(), object(), fake_today)

    assert result == {
        "ok": True,
        "kwargs": {"on_progress": None, "override_start_date": fake_today},
    }
