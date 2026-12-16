"""服务层缓存状态/读写的归属与兼容再导出测试。"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from app.api import data as data_api
from app.api import overview as overview_api
from app.api import screener as screener_api
from app.api import watchlist as watchlist_api
from app.services import data_status_cache, ext_value_maps, overview_cache


@pytest.fixture(autouse=True)
def _clear_cache_service_state():
    data_status_cache.invalidate_data_cache()
    overview_cache.invalidate_overview_cache()
    yield
    data_status_cache.invalidate_data_cache()
    overview_cache.invalidate_overview_cache()


def test_data_status_cache_owns_state_and_api_reexports_invalidation() -> None:
    assert data_api.invalidate_data_cache is data_status_cache.invalidate_data_cache
    assert data_api.invalidate_storage_cache is data_status_cache.invalidate_storage_cache


def test_data_status_cache_table_read_write_and_invalidate() -> None:
    data_status_cache.invalidate_data_cache()
    calls = {"n": 0}

    def fetch():
        calls["n"] += 1
        return {"rows": calls["n"]}

    first = data_status_cache.get_table_stats("daily", fetch)
    second = data_status_cache.get_table_stats("daily", fetch)
    assert first == second == {"rows": 1}
    assert calls["n"] == 1

    data_status_cache.invalidate_data_cache("daily")
    third = data_status_cache.get_table_stats("daily", fetch)
    assert third == {"rows": 2}
    assert calls["n"] == 2


def test_data_status_cache_storage_read_write_and_invalidate(tmp_path: Path) -> None:
    data_status_cache.invalidate_storage_cache()
    calls = {"n": 0}

    def compute(path: Path) -> dict:
        assert path == tmp_path
        calls["n"] += 1
        return {"total_size_mb": float(calls["n"])}

    first = data_status_cache.get_storage(tmp_path, compute)
    second = data_status_cache.get_storage(tmp_path, compute)
    assert first == second == {"total_size_mb": 1.0}
    assert calls["n"] == 1

    data_status_cache.invalidate_storage_cache()
    third = data_status_cache.get_storage(tmp_path, compute)
    assert third == {"total_size_mb": 2.0}
    assert calls["n"] == 2


def test_data_status_cache_clears_last_finished_cache_on_invalidate() -> None:
    data_status_cache.invalidate_data_cache()
    assert data_status_cache._last_finished_cache is None

    data_status_cache._last_finished_cache = {"pipeline": "2030-01-02T15:35:00"}
    data_status_cache.invalidate_data_cache("daily")
    assert data_status_cache._last_finished_cache == {
        "pipeline": "2030-01-02T15:35:00"
    }

    data_status_cache.invalidate_data_cache()
    assert data_status_cache._last_finished_cache is None


def test_overview_cache_service_read_write_expiry_and_api_reexport() -> None:
    assert overview_api.invalidate_overview_cache is overview_cache.invalidate_overview_cache

    overview_cache.invalidate_overview_cache()
    assert overview_cache.read_overview_cache("latest", now=1000.0) is None

    overview_cache.write_overview_cache("latest", {"value": 1}, now=1000.0)
    assert overview_cache.read_overview_cache("latest", now=1004.9) == {"value": 1}
    assert overview_cache.read_overview_cache("other", now=1004.9) is None
    assert overview_cache.read_overview_cache("latest", now=1005.0) is None

    overview_cache.invalidate_overview_cache()
    overview_cache.write_overview_cache("latest", {"value": 2}, now=2000.0)
    assert overview_cache.read_overview_cache("latest", now=2001.0) == {"value": 2}

    assert overview_cache._cache_lock is not None
    assert isinstance(overview_cache._cache_ts, float)
    assert overview_cache._cache_ts < time.time() + 1


def test_ext_value_maps_service_is_reexported_for_existing_api_callers() -> None:
    assert screener_api._load_ext_value_maps is ext_value_maps._load_ext_value_maps
    assert screener_api._parse_ext_columns is ext_value_maps._parse_ext_columns
    assert screener_api._ext_parquet_signature is ext_value_maps._ext_parquet_signature
    assert screener_api._ext_value_map_cache is ext_value_maps._ext_value_map_cache
    assert screener_api._safe_ext_value is ext_value_maps._safe_ext_value
    assert watchlist_api._parse_ext_columns is ext_value_maps._parse_ext_columns


def test_ext_value_maps_parse_columns_still_rejects_malicious_config_id() -> None:
    assert ext_value_maps._parse_ext_columns("evil'; DROP--.field") == []
    assert ext_value_maps._parse_ext_columns("normal.field") == [("normal", "field")]
    assert ext_value_maps._parse_ext_columns("a.field,b.other") == [
        ("a", "field"),
        ("b", "other"),
    ]
