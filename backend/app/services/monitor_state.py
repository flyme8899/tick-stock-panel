"""监控冷却状态持久化 — data/user_data/monitor_state.json。

只持久化 MonitorRuleEngine._last_fire（引擎 15 个状态容器中唯一重启会丢冷却的）。
其余状态容器天然 fail-closed（每轮重建或需要边缘跳变），不落盘。

纪律（参照 custom/dsa/sniper_alerts.py）:
  - 独立 JSON 文件，不混入 alert_store 的 JSONL 日志
  - atomic_write_text 原子替换 + 模块级锁，ensure_ascii=False
  - 文件损坏/结构非法/版本不合法 → WARNING + 空状态启动，绝不阻断启动
  - 键为 ``<rule_id>\\x1f<symbol>\\x1f<event_type>``，支持中文 event_type
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from app.market_time import CN_TZ
from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

STATE_VERSION = 1
STATE_FILENAME = "monitor_state.json"
KEY_SEP = "\x1f"
# 允许的时钟抖动上限：fired_at 超过 now + 60s 视为时钟回拨产生的未来时间戳并剪除。
FUTURE_TIMESTAMP_TOLERANCE_SECONDS = 60.0

_lock = threading.Lock()


def user_data_dir(data_dir: Path | str | None = None) -> Path:
    """项目统一的 user_data 目录: <data_dir>/user_data (缺省取 settings.data_dir)。"""
    if data_dir is None:
        from app.config import settings

        data_dir = settings.data_dir
    return Path(data_dir) / "user_data"


def state_path(data_dir: Path | str | None = None) -> Path:
    """冷却状态文件路径: <data_dir>/user_data/monitor_state.json。"""
    return user_data_dir(data_dir) / STATE_FILENAME


def encode_key(rule_id: str, symbol: str, event_type: str) -> str:
    return KEY_SEP.join((str(rule_id), str(symbol), str(event_type)))


def decode_key(key: str) -> tuple[str, str, str] | None:
    parts = str(key).split(KEY_SEP)
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


def load(path: Path) -> dict[tuple[str, str, str], float]:
    """读取 _last_fire；缺文件返回空，损坏/非法结构记 WARNING 并返回空。"""
    target = Path(path)
    with _lock:
        try:
            raw = target.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError):
            logger.warning("监控状态文件不可读或编码损坏，按空状态启动: %s", target, exc_info=True)
            return {}
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("监控状态文件不是合法 JSON，按空状态启动: %s", target)
        return {}
    if not isinstance(payload, dict):
        logger.warning("监控状态文件结构不合法，按空状态启动: %s", target)
        return {}
    version = payload.get("version")
    if isinstance(version, bool) or version != STATE_VERSION:
        logger.warning(
            "监控状态文件版本不受支持 (%r)，按空状态启动: %s",
            payload.get("version"), target,
        )
        return {}
    raw_fire = payload.get("last_fire")
    if not isinstance(raw_fire, dict):
        logger.warning("监控状态文件 last_fire 字段不合法，按空状态启动: %s", target)
        return {}

    state: dict[tuple[str, str, str], float] = {}
    for raw_key, raw_value in raw_fire.items():
        key = decode_key(raw_key) if isinstance(raw_key, str) else None
        if key is None:
            logger.warning("监控状态文件含非法键，已忽略: %r", raw_key)
            continue
        if (
            isinstance(raw_value, bool)
            or not isinstance(raw_value, (int, float))
            or not math.isfinite(float(raw_value))
        ):
            logger.warning("监控状态文件含非法时间戳，已忽略: %r", raw_key)
            continue
        state[key] = float(raw_value)
    return state


def save(path: Path, last_fire: Mapping[tuple[str, str, str], float]) -> None:
    """原子写入 _last_fire 状态。"""
    target = Path(path)
    payload = {
        "version": STATE_VERSION,
        "last_fire": {
            encode_key(rule_id, symbol, event_type): float(fired_at)
            for (rule_id, symbol, event_type), fired_at in last_fire.items()
        },
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    with _lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, text)


def prune(
    last_fire: Mapping[tuple[str, str, str], float],
    active_cooldowns: Mapping[str, float | None],
    now: float | None = None,
) -> dict[tuple[str, str, str], float]:
    """按当前活跃规则集与 cooldown 剪枝冷却条目。

    仅保留同时满足:
      - ``rule_id`` 在 ``active_cooldowns`` 中且 cooldown > 0
      - ``now - fired_at < cooldown_seconds`` (缩短 cooldown 后的过期项会被清掉)
      - ``fired_at <= now + 60s`` (时钟回拨产生的未来时间戳剪除，不永久保留)
      - date 规则的 ``_date_YYYY-MM-DD`` 键必须属于当前北京日期（跨日失效清掉）
    """
    moment = time.time() if now is None else float(now)
    today_iso = datetime.fromtimestamp(moment, tz=CN_TZ).date().isoformat()
    kept: dict[tuple[str, str, str], float] = {}
    # 先 snapshot: set_rules 在 API 线程调用时, 评估线程可能正往同一 dict 插入键。
    for key, raw_fired in list(last_fire.items()):
        if not isinstance(key, tuple) or len(key) != 3:
            continue
        rule_id, symbol, _event_type = key
        cooldown = active_cooldowns.get(rule_id)
        try:
            cooldown_s = float(cooldown)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if not math.isfinite(cooldown_s) or cooldown_s <= 0:
            continue
        if str(symbol).startswith("_date_") and str(symbol) != f"_date_{today_iso}":
            continue
        try:
            fired = float(raw_fired)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(fired):
            continue
        if fired > moment + FUTURE_TIMESTAMP_TOLERANCE_SECONDS:
            continue
        if moment - fired < cooldown_s:
            kept[key] = fired
    return kept
