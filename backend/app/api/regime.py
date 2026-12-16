"""市场环境(regime) API — 时序查询 + 手动重算。

装配逻辑在 app.services.regime_builder(纯函数)。
latest / history 读的是按 parquet mtime 物化好的行，请求路径不调用 polars。
"""
from __future__ import annotations

from datetime import date
from typing import Annotated, Any

import polars as pl
from fastapi import APIRouter, Query, Request

from app.market_time import cn_today
from app.services import regime_builder

router = APIRouter(prefix="/api/regime", tags=["regime"])


def invalidate_regime_cache() -> None:
    """清空 regime 查询缓存。批算/重算后调用。"""
    regime_builder.clear_regime_rows_cache()


def _data_dir(request: Request) -> Any:
    return request.app.state.repo.store.data_dir


def _df_to_records(df) -> list[dict]:
    """polars DataFrame → JSON 安全的 list[dict](date 转 ISO 字符串)。"""
    if df is None or df.is_empty():
        return []
    records = []
    for r in df.to_dicts():
        if "date" in r and r["date"] is not None:
            r["date"] = str(r["date"])
        records.append(r)
    return records


def _select_regime_rows(
    rows: list[dict],
    *,
    start: date | None,
    end: date | None,
    limit: int,
) -> list[dict]:
    """在已按日期升序的现成行上过滤。不碰 polars。"""
    if start is not None:
        start_text = start.isoformat()
        rows = [row for row in rows if (row.get("date") or "") >= start_text]
    if end is not None:
        end_text = end.isoformat()
        rows = [row for row in rows if (row.get("date") or "") <= end_text]
    # limit 仅在"最近 N 天"模式(未传 start/end)生效;
    # 日期范围模式(传了 start/end, 如"全部")应返回完整范围, 不截断。
    if start is None and end is None:
        rows = rows[-limit:]
    return rows


@router.get("/history")
def regime_history(
    request: Request,
    start: date | None = Query(None),
    end: date | None = Query(None),
    limit: int = Query(120, ge=1, le=1000),
):
    """历史环境时序(含状态/指标)。默认最近 N 天。"""
    rows = _select_regime_rows(
        regime_builder.load_regime_rows(_data_dir(request)),
        start=start,
        end=end,
        limit=limit,
    )
    return {"rows": rows, "total": len(rows)}


def pl_col_date(df, op: str, value: date):
    """polars 日期过滤辅助(避免重复 import)。"""
    import polars as pl

    col = pl.col("date")
    return col >= value if op == ">=" else col <= value


@router.get("/latest")
def regime_latest(request: Request):
    """最新一日环境(轻量)。命中 mtime 缓存时不调用 polars。"""
    rows = regime_builder.load_regime_rows(_data_dir(request))
    if not rows:
        return {"row": None}
    return {"row": rows[-1]}


@router.get("/states")
def regime_states(
    request: Request,
    days: int = Query(60, ge=1, le=1000),
):
    """状态分布统计(各状态天数/占比)。"""
    df = regime_builder.load_regime_history(_data_dir(request))
    if df.is_empty():
        return {"distribution": [], "days": 0}
    df = df.sort("date", descending=True).head(days)
    total = df.height
    counts = df.group_by("state").len().sort("len", descending=True)
    distribution = [
        {
            "state": r["state"],
            "label": regime_builder.STATE_LABELS.get(r["state"], r["state"]),
            "count": r["len"],
            "pct": round(r["len"] / total * 100, 1) if total else 0,
        }
        for r in counts.to_dicts()
    ]
    return {"distribution": distribution, "days": total}


@router.get("/coverage")
def regime_coverage(request: Request):
    """regime 数据覆盖元信息(供数据画像)。"""
    return regime_builder.get_regime_coverage(_data_dir(request))


# ───────────────────────── 市场宽度(R3) 风控提醒 ─────────────────────────
# 只读端点: 返回近日 v_breadth 序列 + 最新档位/建议仓位。来源见
# research/regime_sizing/REPORT_REGIME_SIZING.md; 仅"提醒", 不参与任何下单/配平。


@router.get("/breadth")
def regime_breadth(
    request: Request,
    days: int = Query(60, ge=1, le=500),
):
    """市场宽度(R3_breadth)时序: 20 日涨跌家数比 + 档位 + 建议仓位(提醒用)。

    信号定义与 research/regime_sizing 一致; 阈值冻结为研究前段分位。
    时点: t 日收盘后可算 → t+1 生效, 调用方按 t 日收盘价解读。
    """
    result = regime_builder.compute_breadth_latest(_data_dir(request), days=days)
    # 确认天数只加在轻量横幅接口上，时序响应保持原字段。
    result.pop("confirm_days", None)
    result["note"] = "研究备注 · 非交易信号"
    result["thresholds"] = {
        "q1": regime_builder.BREADTH_THRESHOLDS[0],
        "q2": regime_builder.BREADTH_THRESHOLDS[1],
        "pos": regime_builder.BREADTH_POS,
    }
    return result


@router.get("/breadth/latest")
def regime_breadth_latest(request: Request):
    """最新一日的市场宽度档位(轻量, 供横幅卡片)。

    原有 latest / note / threshold_source 不变。新增 confirm_days：
    新档位连续未满 3 个交易日时为已持续天数（1 或 2）；不在确认期时为 null
    （档位未变、已连续满 3 日，或确认期内切回原档位）。null 不是 0。
    latest.bucket 与 suggested_pos 仍是当天档位，本字段只给横幅加标注。
    """
    result = regime_builder.compute_breadth_latest(_data_dir(request), days=1)
    return {
        "latest": result["latest"],
        "note": "研究备注 · 非交易信号",
        "threshold_source": result["threshold_source"],
        "confirm_days": result.get("confirm_days"),
    }


@router.post("/recompute")
def regime_recompute(request: Request, start: date | None = None, end: date | None = None):
    """手动触发重算(全量或指定区间)。管理员操作。

    - 不传 start: 强制全量重算(enriched 最早日 ~ 今天), 覆盖所有已有行。
      与 daily_pipeline 的增量补差(compute_regime_incremental)不同 —— 此接口面向
      人工「我要重新算一遍」的预期, 必须真正重算而非增量补缺口。
    - 传 start: 仅重算 [start, end] 区间。
    - 重算后统一重标情绪周期阶段(refresh_phase_labels)并回填主线
      (概念+行业, 概念成分为当前快照回看历史, 早年有归属漂移)。
    """
    repo = request.app.state.repo
    data_dir = _data_dir(request)
    end = end or cn_today()
    full_recompute = start is None
    if start is None:
        # 全量: 从 enriched 最早日强制重算到今天
        earliest = regime_builder.earliest_enriched_date(repo)
        if earliest is None:
            invalidate_regime_cache()
            return {"ok": True, "computed": 0, "caliber_stamped": False}
        start = earliest
    new_rows = regime_builder.run_regime_batch(repo, start=start, end=end)
    if not new_rows.is_empty():
        regime_builder.upsert_regime_history(data_dir, new_rows)
    phase_days = regime_builder.refresh_phase_labels(data_dir)

    from app.services import market_mainline

    mainline_rows = 0
    for kind in ("concept", "industry"):
        rows = market_mainline.compute_mainline_range(repo, data_dir, start, end, kind=kind)
        if not rows.is_empty():
            market_mainline.upsert_mainline_history(data_dir, rows)
            mainline_rows += rows.height

    invalidate_regime_cache()
    # 只有**全量**重算完才写 stamp: 那是"整张表已经统一到当前口径"的唯一时刻。
    # 区间重算(start 传了)只覆盖一段, 表里仍是混合口径 —— 这时写 stamp 等于撒谎,
    # 下一次启动会把"口径一致"当作事实, 混算就此被永久掩盖。
    caliber_written = False
    if full_recompute:
        from app.services import regime_caliber

        regime_caliber.write_stamp(data_dir, reason="POST /api/regime/recompute 全量重算")
        caliber_written = True
    return {
        "ok": True,
        "computed": new_rows.height if not new_rows.is_empty() else 0,
        "phase_days": phase_days,
        "mainline_rows": mainline_rows,
        "caliber_stamped": caliber_written,
    }


@router.get("/caliber")
def regime_caliber_status(request: Request):
    """当前口径与历史表口径是否一致(只读)。

    ``match=False`` + ``reason="changed"`` 表示口径常量变过、表里可能混着两套口径 ——
    前端据此在 Regime 页挂一条提示, 引导用户点「重算」。``reason="missing"`` 是从来没
    登记过(本特性上线前的历史数据), 只提示、不拦。

    请求路径不读 parquet, 只读一个几百字节的 stamp 文件。
    """
    from app.services import regime_caliber

    report = regime_caliber.check_caliber(_data_dir(request))
    return {
        "match": report["match"],
        "reason": report["reason"],
        "changed": report["changed"],
        "version": report["current"]["version"],
        "fingerprint": report["current"]["fingerprint"],
        "stamped_version": (report["stamped"] or {}).get("version"),
        "stamped_at": (report["stamped"] or {}).get("written_at"),
        "message": regime_caliber.describe_drift(report),
    }


@router.get("/phases")
def regime_phases(
    request: Request,
    start: date | None = None,
    end: date | None = None,
):
    """情绪周期阶段段列表: 连续同阶段合段, 附段内均值指标与主导主线。

    直接回答「什么阶段走什么主升」: 主升/高潮段的主导主线即该段行情主线。
    主线按段内进入当日 top5 的天数与累计分排序, 取前 3。
    """
    from app.services.market_mainline import load_mainline_history
    from app.services.market_phase import PHASE_LABELS

    data_dir = _data_dir(request)
    df = regime_builder.load_regime_history(data_dir)
    if df.is_empty() or "phase" not in df.columns:
        return {"segments": [], "total": 0}
    if start:
        df = df.filter(pl_col_date(df, ">=", start))
    if end:
        df = df.filter(pl_col_date(df, "<=", end))
    df = df.sort("date")
    if df.is_empty():
        return {"segments": [], "total": 0}

    mainline = load_mainline_history(data_dir, "concept")

    segments: list[dict] = []
    cur: dict | None = None
    for r in df.iter_rows(named=True):
        phase = r.get("phase")
        if cur is None or cur["phase"] != phase:
            cur = {
                "phase": phase,
                "label": PHASE_LABELS.get(phase, phase),
                "start": str(r["date"]),
                "end": str(r["date"]),
                "days": 0,
                "_height": 0.0,
                "_first_board": 0.0,
                "_ge2": 0.0,
                "_promo_sum": 0.0,
                "_promo_n": 0,
                "_seal": 0.0,
            }
            segments.append(cur)
        cur["end"] = str(r["date"])
        cur["days"] += 1
        cur["_height"] += float(r.get("max_consecutive") or 0)
        cur["_first_board"] += float(r.get("first_board") or 0)
        cur["_ge2"] += float(r.get("ge2_count") or 0)
        promo = r.get("promo_rate")
        if promo is not None:
            cur["_promo_sum"] += float(promo)
            cur["_promo_n"] += 1
        cur["_seal"] += float(r.get("seal_rate") or 0)

    for seg in segments:
        n = seg["days"]
        seg["avg_height"] = round(seg.pop("_height") / n, 1)
        seg["avg_first_board"] = round(seg.pop("_first_board") / n, 1)
        seg["avg_ge2"] = round(seg.pop("_ge2") / n, 1)
        seg["avg_promo"] = (
            round(seg.pop("_promo_sum") / seg["_promo_n"], 3) if seg["_promo_n"] else None
        )
        seg.pop("_promo_n")
        seg["avg_seal_rate"] = round(seg.pop("_seal") / n, 3)
        seg["top_mainlines"] = _segment_mainlines(
            mainline, date.fromisoformat(seg["start"]), date.fromisoformat(seg["end"])
        )

    return {"segments": segments, "total": len(segments)}


def _segment_mainlines(mainline: pl.DataFrame, start: date, end: date, top: int = 3) -> list[dict]:
    """段内主导主线: 按进入当日 top5 的天数与累计分排序。"""
    if mainline.is_empty():
        return []
    seg = mainline.filter(
        (pl.col("date") >= start) & (pl.col("date") <= end) & (pl.col("rank") <= 5)
    )
    if seg.is_empty():
        return []
    ranked = (
        seg.group_by("member")
        .agg(
            pl.col("date").n_unique().alias("top5_days"),
            pl.col("score").sum().alias("score_sum"),
            pl.col("max_boards").max().alias("max_boards"),
            pl.col("leader_symbol").first().alias("leader_symbol"),
        )
        .sort(["top5_days", "score_sum"], descending=[True, True])
        .head(top)
    )
    return [
        {
            "member": r["member"],
            "top5_days": r["top5_days"],
            "score_sum": round(r["score_sum"], 1),
            "max_boards": r["max_boards"],
            "leader_symbol": r["leader_symbol"],
        }
        for r in ranked.to_dicts()
    ]


@router.post("/mainline/recompute")
def mainline_recompute(request: Request):
    """全量重算主线(概念+行业), 应用当前过滤配置。窄扫描, 秒级。

    修改过滤配置(preferences mainline-filter)后调用本接口生效,
    无需触发较重的 regime 全量重算。
    """
    from app.services import market_mainline

    repo = request.app.state.repo
    data_dir = _data_dir(request)
    earliest = regime_builder.earliest_enriched_date(repo)
    if earliest is None:
        return {"ok": True, "rows": 0}
    rows = 0
    for kind in ("concept", "industry"):
        computed = market_mainline.compute_mainline_range(
            repo, data_dir, earliest, cn_today(), kind=kind
        )
        if not computed.is_empty():
            market_mainline.upsert_mainline_history(data_dir, computed)
            rows += computed.height
    return {"ok": True, "rows": rows}


@router.get("/mainline")
def regime_mainline(
    request: Request,
    start: date | None = None,
    end: date | None = None,
    top: Annotated[int, Query(ge=1, le=30)] = 10,
    kind: Annotated[str, Query(pattern="^(concept|industry)$")] = "concept",
):
    """每日主线排行(截 rank<=top) + 窗口内持续性汇总。

    membership_note 说明概念成分口径(当前快照回看历史)。
    """
    from app.services.market_mainline import MEMBERSHIP_NOTE, load_mainline_history

    try:
        from app.services import preferences

        filter_cfg = preferences.get_mainline_filter_config()
    except Exception:
        filter_cfg = {"min_members": 4, "max_members": 600, "blacklist": []}
    df = load_mainline_history(_data_dir(request), kind)
    if df.is_empty():
        return {"rows": [], "leaders": [], "membership_note": MEMBERSHIP_NOTE, "filter": filter_cfg}
    if start:
        df = df.filter(pl_col_date(df, ">=", start))
    if end:
        df = df.filter(pl_col_date(df, "<=", end))
    df = df.sort(["date", "rank"])
    rows_df = df.filter(pl.col("rank") <= top)
    leaders = (
        df.filter(pl.col("rank") == 1)
        .group_by("member")
        .agg(
            pl.col("date").n_unique().alias("top1_days"),
            pl.col("score").mean().round(1).alias("avg_score"),
            pl.col("max_boards").max().alias("max_boards"),
        )
        .sort(["top1_days", "avg_score"], descending=[True, True])
        .head(10)
    )
    return {
        "rows": _df_to_records(rows_df),
        "leaders": leaders.to_dicts(),
        "membership_note": MEMBERSHIP_NOTE,
        "filter": filter_cfg,
    }
