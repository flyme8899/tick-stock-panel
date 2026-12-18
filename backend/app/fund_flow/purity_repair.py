"""个股资金流源纯度自愈（独立状态机，不接自动主循环）。

判据：``store.stock_null_ratio(frame) > PURITY_NULL_LIMIT``。只处理同花顺
空列造成的脏分区 —— 东财三个来源（``eastmoney_sz_main`` / ``eastmoney_bj`` /
``akshare_em_rank``）三列齐全，不会误触发。状态写在 ``status.json`` 的独立
``kinds.purity_repair``，绝不触碰 ``kinds.stock``。

限流边界：
- 每日期最多 ``PURITY_MAX_TRIES_PER_DAY`` 次尝试，**尝试前先落盘 tries+1**；
- 同一日期两次尝试间隔 ``PURITY_RETRY_GAP_S``（6 小时）；
- 单轮最多处理 ``PURITY_MAX_DAYS_PER_ROUND`` 天（默认 1 天），默认扫描窗口
  ``PURITY_SCAN_DAYS``（5 天），避免把 45 天历史一次塞进一轮；
- 单日完整性闸：数据中心返回行数不足 ``store.FULL_MARKET_MIN`` 或缺整段
  A 股板块时绝不写盘，记 ``skipped_incomplete`` 并停止该日期重试；
- 满足完整性后才 ``store.write_rows`` 合并写盘（绝不删掉数据中心当天未返回的
  残留同花顺行），并调用 ``factors.clear_cache()``；写后仍超过阈值记
  ``residual`` 并停止重试。历史治愈会改变 ``main_net`` 与 ``ff_main_net_*``
  滚动因子口径，属于预期影响。

CLI::

    python -m app.fund_flow.purity_repair --from 2026-10-13 --to 2026-10-17 \
        --data-dir /app/data [--max-days 1] [--dry-run]
"""
from __future__ import annotations

import argparse
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from app.fund_flow import datacenter, factors, store
from app.market_time import CN_TZ, cn_now

logger = logging.getLogger(__name__)

PURITY_NULL_LIMIT = 0.02
PURITY_MAX_TRIES_PER_DAY = 2
PURITY_RETRY_GAP_S = 6 * 3600
PURITY_MAX_DAYS_PER_ROUND = 1
PURITY_SCAN_DAYS = 5
PURITY_KIND = "purity_repair"
TERMINAL_OUTCOMES = frozenset({"skipped_incomplete", "residual"})

Fetch = Callable[[str], list[dict]]


def _parse_stamp(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CN_TZ)
    return parsed


def _stamp(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def day_stats(data_dir: Path, day: str) -> dict:
    """只读：这一天的行数、空值率与是否达到脏阈值。"""
    frame = store.read_partition(data_dir, "stock", day)
    ratio = store.stock_null_ratio(frame)
    return {
        "trade_date": day,
        "rows": frame.height,
        "null_ratio": ratio,
        "dirty": ratio > PURITY_NULL_LIMIT,
    }


def _candidate_dates(
    data_dir: Path,
    *,
    start: str | None,
    end: str | None,
    dates: list[str] | None,
    scan_days: int,
) -> list[str]:
    all_days = store.list_dates(data_dir, "stock")
    if dates is not None:
        wanted = set(dates)
        return [day for day in all_days if day in wanted]
    if start is not None or end is not None:
        return [
            day for day in all_days
            if (start is None or day >= start) and (end is None or day <= end)
        ]
    if scan_days <= 0:
        return []
    return all_days[-scan_days:]


def scan(
    data_dir: Path,
    *,
    start: str | None = None,
    end: str | None = None,
    dates: list[str] | None = None,
    scan_days: int = PURITY_SCAN_DAYS,
) -> list[dict]:
    """只读扫描候选日期的纯度统计。"""
    picked = _candidate_dates(
        data_dir, start=start, end=end, dates=dates, scan_days=scan_days,
    )
    return [day_stats(data_dir, day) for day in picked]


def _update_day_state(
    data_dir: Path,
    day: str,
    *,
    now: datetime,
    **fields: object,
) -> None:
    stamp = _stamp(now)

    def mutate(payload: dict) -> None:
        kinds = payload.setdefault("kinds", {})
        raw = kinds.get(PURITY_KIND)
        if not isinstance(raw, dict):
            raw = {}
        days = raw.get("days")
        if not isinstance(days, dict):
            days = {}
        entry = dict(days.get(day) or {})
        entry.update(fields)
        entry["updated_at"] = stamp
        days[day] = entry
        raw["days"] = days
        raw["updated_at"] = stamp
        if "outcome" in fields:
            raw["last_outcome"] = fields["outcome"]
            raw["last_date"] = day
        kinds[PURITY_KIND] = raw

    store.mutate_state(data_dir, mutate)


def _integrity_problem(data_dir: Path, rows: list[dict]) -> str | None:
    if not isinstance(rows, list) or len(rows) < store.FULL_MARKET_MIN:
        count = len(rows) if isinstance(rows, list) else 0
        return f"rows={count}<{store.FULL_MARKET_MIN}"
    probe = store.frame_of("stock", rows)
    expected, full = store.board_coverage(data_dir)
    missing = store.missing_boards(probe, expected=expected, full=full)
    if missing:
        return f"missing_boards={','.join(missing)}"
    return None


def _attempt_day(
    data_dir: Path,
    day: str,
    *,
    fetch: Fetch,
    now: datetime,
) -> tuple[str, int]:
    try:
        rows = fetch(day)
    except Exception as exc:  # noqa: BLE001
        logger.warning("纯度修复 %s 拉取失败: %s", day, exc)
        _update_day_state(data_dir, day, now=now, outcome="error", last_error=str(exc)[:300])
        return "error", 0
    problem = _integrity_problem(data_dir, rows)
    if problem is not None:
        logger.warning("纯度修复 %s 数据不完整（%s），不写盘并停止该日重试", day, problem)
        _update_day_state(
            data_dir, day, now=now, outcome="skipped_incomplete", last_error=problem,
        )
        return "skipped_incomplete", 0
    wrote = store.write_rows(data_dir, "stock", day, rows)
    factors.clear_cache()
    ratio = store.stock_null_ratio(store.read_partition(data_dir, "stock", day))
    if ratio > PURITY_NULL_LIMIT:
        logger.warning(
            "纯度修复 %s 写盘后仍有残留空值行：null_ratio=%.2f%%，停止重试", day, ratio * 100,
        )
        _update_day_state(
            data_dir, day, now=now, outcome="residual",
            null_ratio=round(ratio, 6), wrote=wrote,
        )
        return "residual", wrote
    logger.info("纯度修复 %s 完成：写入 %d 行后 null_ratio=%.2f%%", day, wrote, ratio * 100)
    _update_day_state(
        data_dir, day, now=now, outcome="repaired",
        null_ratio=round(ratio, 6), wrote=wrote,
    )
    return "repaired", wrote


def run_round(
    data_dir: Path,
    *,
    start: str | None = None,
    end: str | None = None,
    dates: list[str] | None = None,
    max_days: int = PURITY_MAX_DAYS_PER_ROUND,
    scan_days: int = PURITY_SCAN_DAYS,
    fetch: Fetch | None = None,
    now: datetime | None = None,
) -> dict:
    """扫描最近/指定范围内脏分区，按状态机修复最多 ``max_days`` 天。"""
    root = Path(data_dir)
    current = now or cn_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=CN_TZ)
    picked = _candidate_dates(
        root, start=start, end=end, dates=dates, scan_days=scan_days,
    )
    scanned = [day_stats(root, day) for day in picked]
    dirty = [item["trade_date"] for item in scanned if item["dirty"]]
    result: dict = {
        "scanned": scanned,
        "dirty": dirty,
        "attempted": [],
        "outcomes": {},
        "wrote": {},
    }
    state = store.load_state(root)
    saved = (state.get("kinds") or {}).get(PURITY_KIND) or {}
    days_state = saved.get("days") if isinstance(saved, dict) else {}
    if not isinstance(days_state, dict):
        days_state = {}
    budget = max(0, int(max_days))
    getter = fetch or datacenter.fetch_market_day
    for day in dirty:
        if budget <= 0:
            break
        entry = days_state.get(day) or {}
        if not isinstance(entry, dict):
            entry = {}
        if str(entry.get("outcome") or "") in TERMINAL_OUTCOMES:
            continue
        try:
            tries = int(entry.get("tries") or 0)
        except (TypeError, ValueError):
            tries = 0
        if tries >= PURITY_MAX_TRIES_PER_DAY:
            continue
        last = _parse_stamp(entry.get("last_attempt_at"))
        if last is not None and (current - last).total_seconds() < PURITY_RETRY_GAP_S:
            continue
        budget -= 1
        # 尝试前先把 tries+1 落盘：中途崩了也算用过一次，宁可少拉不可多拉。
        _update_day_state(
            root,
            day,
            now=current,
            tries=tries + 1,
            last_attempt_at=_stamp(current),
            outcome="attempting",
        )
        result["attempted"].append(day)
        outcome, wrote = _attempt_day(root, day, fetch=getter, now=current)
        result["outcomes"][day] = outcome
        if wrote:
            result["wrote"][day] = wrote
    return result


def _data_dir(raw: str | None) -> Path:
    if raw:
        return Path(raw)
    from app.config import settings

    return Path(settings.data_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="修复个股资金流源纯度（同花顺空列 → 东财数据中心）",
    )
    parser.add_argument("--from", dest="start", required=True, help="起始交易日 YYYY-MM-DD")
    parser.add_argument("--to", dest="end", default=None, help="结束交易日 YYYY-MM-DD，默认今天")
    parser.add_argument("--data-dir", default=None, help="数据目录，默认 settings.data_dir")
    parser.add_argument("--max-days", type=int, default=PURITY_MAX_DAYS_PER_ROUND)
    parser.add_argument("--dry-run", action="store_true", help="只输出纯度统计，严格零写盘")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if args.max_days < 1:
        print("--max-days 要大于 0")
        return 2
    end = args.end or cn_now().date().isoformat()
    if end < args.start:
        print("--to 早于 --from")
        return 2
    data_dir = _data_dir(args.data_dir)
    if args.dry_run:
        scanned = scan(data_dir, start=args.start, end=end)
        for item in scanned:
            mark = "dirty" if item["dirty"] else "clean"
            print(
                f"{item['trade_date']} rows={item['rows']} "
                f"null_ratio={item['null_ratio']:.2%} {mark}"
            )
        dirty = sum(1 for item in scanned if item["dirty"])
        print(f"dry-run scanned={len(scanned)} dirty={dirty}")
        return 0
    result = run_round(data_dir, start=args.start, end=end, max_days=args.max_days)
    for item in result["scanned"]:
        mark = "dirty" if item["dirty"] else "clean"
        print(
            f"{item['trade_date']} rows={item['rows']} "
            f"null_ratio={item['null_ratio']:.2%} {mark}"
        )
    for day in result["attempted"]:
        print(
            f"{day} outcome={result['outcomes'].get(day)} "
            f"wrote={result['wrote'].get(day, 0)}"
        )
    print(
        f"done scanned={len(result['scanned'])} dirty={len(result['dirty'])} "
        f"attempted={len(result['attempted'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
