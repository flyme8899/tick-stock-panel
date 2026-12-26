"""日 K 异常与待修状态持久化（100% 纯 MIT 净室实现，零外部引擎依赖）。

核心契约：
- 待修异常落盘于 `<data_dir>/.state/daily_health.json`，不因进程重启、取消任务或
  缩小复检范围而丢失；
- 同一记录只有在「原始日 K 校验通过 (`needs_raw=False`)」且「衍生 enriched 与依赖缓存
  重算完成 (`complete(...)`)」后才会被移除；
- 热路径读取 (`snapshot` / `revision` / `assert_usable`) 仅执行一次 `stat` + 内存缓存小 JSON，
  严禁扫描 Parquet；
- 全部状态写入受进程内 RLock + `partition_writer` 跨进程文件锁 + `atomic_write_text` 保护。
"""
from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import date
from pathlib import Path
from typing import Any

from app.services.fs_utils import atomic_write_text, partition_writer

logger = logging.getLogger(__name__)

ASSET_LABELS: dict[str, str] = {
    "stock": "股票",
    "etf": "ETF",
    "index": "指数",
}

_STATE_VERSION = 1
_STATE_FILENAME = "daily_health.json"
_LOCK = threading.RLock()
# (resolved_path_str) -> ((mtime_ns, size, ino) | None, payload)
_CACHE: dict[str, tuple[tuple[int, int, int] | None, dict[str, Any]]] = {}


class DailyIntegrityError(RuntimeError):
    """存在尚未修复或尚未重算完成的日 K 异常时抛出。"""


def _path(root: Path | str) -> Path:
    return Path(root) / ".state" / _STATE_FILENAME


def _default_state() -> dict[str, Any]:
    return {
        "version": _STATE_VERSION,
        "entries": [],
        "revisions": {asset: "0" for asset in ASSET_LABELS},
    }


def _stat_key(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except FileNotFoundError:
        return None


def _normalize_state(raw: Any) -> dict[str, Any]:
    state = _default_state()
    if not isinstance(raw, dict):
        return state
    revs = raw.get("revisions")
    if isinstance(revs, dict):
        for asset in ASSET_LABELS:
            val = revs.get(asset)
            if isinstance(val, str) and val:
                state["revisions"][asset] = val
    entries = raw.get("entries")
    if isinstance(entries, list):
        clean: list[dict[str, Any]] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            asset = item.get("asset_type")
            day = item.get("day")
            if asset not in ASSET_LABELS or not isinstance(day, str) or not day:
                continue
            symbol = item.get("symbol")
            clean.append(
                {
                    "asset_type": asset,
                    "day": day,
                    "symbol": str(symbol) if symbol is not None else None,
                    "needs_raw": bool(item.get("needs_raw", True)),
                    "needs_enriched": bool(item.get("needs_enriched", True)),
                    "kind": str(item.get("kind") or "unknown"),
                    "reason": str(item.get("reason") or ""),
                }
            )
        clean.sort(key=lambda e: (e["asset_type"], e["day"], e["symbol"] or ""))
        state["entries"] = clean
    return state


def _read(root: Path | str) -> dict[str, Any]:
    """读取持久化状态（按 stat 缓存，零 Parquet 扫描）。"""
    path = _path(root)
    cache_key = str(path.resolve())
    st_key = _stat_key(path)
    with _LOCK:
        cached = _CACHE.get(cache_key)
        if cached is not None and cached[0] == st_key:
            return {
                "version": cached[1]["version"],
                "entries": [dict(e) for e in cached[1]["entries"]],
                "revisions": dict(cached[1]["revisions"]),
            }
    if st_key is None:
        state = _default_state()
    else:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            state = _normalize_state(raw)
        except (OSError, ValueError) as exc:
            logger.warning("日K健康状态文件读取失败 %s: %s", path, exc)
            state = _default_state()
    with _LOCK:
        _CACHE[cache_key] = (st_key, state)
    return {
        "version": state["version"],
        "entries": [dict(e) for e in state["entries"]],
        "revisions": dict(state["revisions"]),
    }


def snapshot(root: Path | str) -> dict[str, Any]:
    """返回当前日 K 待修状态的只读快照（热路径仅 stat + 缓存小 JSON）。"""
    return _read(root)


def invalidate_cache(root: Path | str | None = None) -> None:
    """清理内存缓存（测试或外部替换状态文件时使用）。"""
    with _LOCK:
        if root is None:
            _CACHE.clear()
        else:
            _CACHE.pop(str(_path(root).resolve()), None)


def pending_entries(root: Path | str, *, asset_type: str | None = None) -> list[dict[str, Any]]:
    entries = snapshot(root)["entries"]
    if asset_type is None:
        return entries
    return [e for e in entries if e["asset_type"] == asset_type]


def revision(root: Path | str, asset_type: str = "stock") -> str:
    revisions = snapshot(root).get("revisions", {})
    own = revisions.get(asset_type, "0")
    benchmark = revisions.get("index", "0") if asset_type in {"stock", "etf"} else "0"
    return f"{own}:{benchmark}" if benchmark != "0" else own


def assert_usable(root: Path | str, asset_type: str = "stock") -> None:
    """若指定资产存在未修复或未重算完成的异常，抛出 DailyIntegrityError。"""
    entries = pending_entries(root, asset_type=asset_type)
    if not entries:
        return
    days = sorted({e["day"] for e in entries})
    label = ASSET_LABELS.get(asset_type, asset_type)
    preview = "、".join(days[:5]) + (" 等" if len(days) > 5 else "")
    raise DailyIntegrityError(
        f"{label}日K存在 {len(entries)} 条待修/待重算异常（日期: {preview}），请先完成修复"
    )


def _key(entry: dict[str, Any]) -> tuple[str, str, str | None]:
    return entry["asset_type"], entry["day"], entry["symbol"]


def _save(root: Path | str, old: dict[str, Any], entries: list[dict[str, Any]]) -> dict[str, Any]:
    entries = [dict(e) for e in entries]
    entries.sort(key=lambda e: (e["asset_type"], e["day"], e["symbol"] or ""))
    if entries == old["entries"]:
        return old
    revisions = dict(old.get("revisions", {}))
    for asset in ASSET_LABELS:
        if [e for e in entries if e["asset_type"] == asset] != [
            e for e in old["entries"] if e["asset_type"] == asset
        ]:
            revisions[asset] = uuid.uuid4().hex
    payload = {
        "version": _STATE_VERSION,
        "entries": entries,
        "revisions": revisions,
    }
    path = _path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
    invalidate_cache(root)
    return payload


def _issue_entries(issues) -> dict[tuple[str, str, str | None], dict[str, Any]]:
    from app.services.data_integrity import TABLE_FAMILY

    found: dict[tuple[str, str, str | None], dict[str, Any]] = {}
    for issue in issues:
        if getattr(issue, "kind", "") == "unconfirmed":
            continue
        asset = TABLE_FAMILY.get(issue.table)
        if asset is None:
            continue
        symbols = getattr(issue, "symbols", ()) or (None,)
        reason = getattr(issue, "reason", "") or issue.kind
        for symbol in symbols:
            entry = {
                "asset_type": asset,
                "day": issue.day.isoformat(),
                "symbol": symbol,
                "needs_raw": True,
                "needs_enriched": True,
                "kind": issue.kind,
                "reason": reason,
            }
            found[_key(entry)] = entry
    return found


def record_issues(root: Path | str, issues) -> dict[str, Any]:
    """增量登记新发现的异常，绝不清除未复检的旧待修记录。"""
    found = _issue_entries(issues)
    if not found:
        return snapshot(root)
    root_path = Path(root)
    with _LOCK, partition_writer(root_path, "state:daily_health", retry_s=0.1, attempts=10, on_busy="info"):
        old = _read(root_path)
        entries = [e for e in old["entries"] if _key(e) not in found]
        entries.extend(found.values())
        return _save(root_path, old, entries)


def record_scan(
    root: Path | str,
    issues,
    *,
    assets: list[str],
    start: date,
    end: date,
    checked: set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """登记复检结果：仅对本次实际核对过的 `(asset, day)` 解除 `needs_raw`，未检查旧记录完整保留。"""
    found = _issue_entries(issues)
    root_path = Path(root)
    with _LOCK, partition_writer(root_path, "state:daily_health", retry_s=0.1, attempts=10, on_busy="info"):
        old = _read(root_path)
        entries: list[dict[str, Any]] = []
        for entry in old["entries"]:
            key = _key(entry)
            if key in found:
                continue
            item = dict(entry)
            verified = (
                key[:2] in checked
                if checked is not None
                else (
                    item["asset_type"] in assets
                    and start.isoformat() <= item["day"] <= end.isoformat()
                )
            )
            if verified:
                item["needs_raw"] = False
            entries.append(item)
        entries.extend(found.values())
        return _save(root_path, old, entries)


def mark_raw_ready(
    root: Path | str,
    asset_type: str,
    *,
    day: date,
    symbols: list[str] | None,
) -> dict[str, Any]:
    """仅对本次实际修复校验通过的 `(asset_type, day, symbol)` 解除 `needs_raw`，不误改同日其他未修标的。"""
    day_iso = day.isoformat()
    symbol_set = set(symbols) if symbols is not None else None
    root_path = Path(root)
    with _LOCK, partition_writer(root_path, "state:daily_health", retry_s=0.1, attempts=10, on_busy="info"):
        old = _read(root_path)
        entries: list[dict[str, Any]] = []
        for item in old["entries"]:
            entry = dict(item)
            if (
                entry["asset_type"] == asset_type
                and entry["day"] == day_iso
                and (symbol_set is None or entry["symbol"] in symbol_set)
            ):
                entry["needs_raw"] = False
            entries.append(entry)
        return _save(root_path, old, entries)


def mark_enriched_ready(
    root: Path | str,
    asset_type: str,
    *,
    start: date,
    symbols: list[str] | None,
    days: set[date] | None = None,
) -> dict[str, Any]:
    """标记受影响资产的基础 enriched 已发布；待全部依赖刷新完毕再调 `complete`。"""
    selected_days = {d.isoformat() for d in days} if days is not None else None
    symbol_set = set(symbols) if symbols is not None else None
    root_path = Path(root)
    with _LOCK, partition_writer(root_path, "state:daily_health", retry_s=0.1, attempts=10, on_busy="info"):
        old = _read(root_path)
        entries: list[dict[str, Any]] = []
        for item in old["entries"]:
            entry = dict(item)
            if (
                entry["asset_type"] == asset_type
                and entry["day"] >= start.isoformat()
                and (selected_days is None or entry["day"] in selected_days)
                and (symbol_set is None or entry["symbol"] in symbol_set)
            ):
                entry["needs_raw"] = False
                entry["needs_enriched"] = False
            entries.append(entry)
        return _save(root_path, old, entries)


def complete(
    root: Path | str,
    asset_type: str,
    *,
    start: date,
    symbols: list[str] | None,
    days: set[date] | None = None,
) -> dict[str, Any]:
    """原始日K与依赖重算全部完成后移除对应待修记录。"""
    selected_days = {d.isoformat() for d in days} if days is not None else None
    symbol_set = set(symbols) if symbols is not None else None
    root_path = Path(root)
    with _LOCK, partition_writer(root_path, "state:daily_health", retry_s=0.1, attempts=10, on_busy="info"):
        old = _read(root_path)
        entries = [
            e
            for e in old["entries"]
            if not (
                e["asset_type"] == asset_type
                and e["day"] >= start.isoformat()
                and (selected_days is None or e["day"] in selected_days)
                and (symbol_set is None or e["symbol"] in symbol_set)
            )
        ]
        return _save(root_path, old, entries)


def clear_assets(root: Path | str, assets: set[str] | None = None) -> dict[str, Any]:
    """仅随显式清库或用户确认清理指定资产的健康状态。"""
    target = set(ASSET_LABELS) if assets is None else (set(assets) & set(ASSET_LABELS))
    root_path = Path(root)
    with _LOCK, partition_writer(root_path, "state:daily_health", retry_s=0.1, attempts=10, on_busy="info"):
        if target == set(ASSET_LABELS):
            payload = {
                "version": _STATE_VERSION,
                "entries": [],
                "revisions": {asset: uuid.uuid4().hex for asset in ASSET_LABELS},
            }
            path = _path(root_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
            invalidate_cache(root_path)
            return payload
        old = _read(root_path)
        return _save(root_path, old, [e for e in old["entries"] if e["asset_type"] not in target])
