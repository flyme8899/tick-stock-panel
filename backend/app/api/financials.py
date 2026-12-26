"""财务数据 API — 独立路由, Cap.FINANCIAL 门控。"""
from __future__ import annotations

from datetime import date, datetime
import logging
import math
from pathlib import Path

import polars as pl
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.services.financial_sync import FINANCIAL_TABLES, get_financial_df
from app.services.financial_analyzer import analyze_financials_stream
from app.services.financial_versions import ReportConflictError, select_reports
from app.services import ai_reports
from app.services.ndjson_heartbeat import with_heartbeat
from app.tickflow.capabilities import Cap

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/financials", tags=["financials"])


def _financial_allowed(capset) -> bool:
    """是否有财务数据访问权限 (TickFlow FINANCIAL 套餐 或 custom 财务源)。"""
    if capset.has(Cap.FINANCIAL):
        return True
    from app.services.financial_sync import _financial_is_custom
    return _financial_is_custom()


def _require_financial(capset) -> None:
    """_require_financial(capset) 的 custom 感知版本。"""
    if not _financial_allowed(capset):
        from app.tickflow.capabilities import CapabilityDenied
        raise CapabilityDenied(Cap.FINANCIAL)



def _require_symbol(symbol: str | None) -> str:
    """财务表必须按股票查。

    五张表是全市场宽表（单表 8 万+ 行、序列化 61~262MB）。不带 symbol 直接
    to_dicts() 会把整表塞成 JSON，一次请求就能把内存打满/把容器打 OOM。
    前端所有调用点都带 symbol，这里把"省略即全表"的隐式行为改成显式报错。
    """
    text = str(symbol or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="必须提供 symbol 参数")
    return text


@router.get("/status")
def financial_status(request: Request):
    """返回各财务表的同步状态。无需 FINANCIAL 权限（前端根据 available 决定是否展示）。"""
    capset = request.app.state.capabilities
    if not _financial_allowed(capset):
        return {"available": False, "tables": {}}

    data_dir = request.app.state.repo.store.data_dir
    tables = {}

    for table in FINANCIAL_TABLES:
        path = data_dir / "financials" / table / "part.parquet"
        if path.exists():
            try:
                df = pl.read_parquet(path, columns=["symbol"])
                tables[table] = {
                    "rows": len(df),
                    "symbols": df["symbol"].n_unique() if not df.is_empty() else 0,
                }
            except Exception:
                tables[table] = {"rows": 0, "symbols": 0}
        else:
            tables[table] = {"rows": 0, "symbols": 0}

    fs = getattr(request.app.state, "financial_scheduler", None)
    last_sync = fs.last_sync if fs else {}

    return {
        "available": True,
        "tables": tables,
        "last_sync": last_sync,
        # 服务端是否正在同步(手动触发)——前端据此显示"同步中"并防重复点击,
        # 且刷新页面后仍能正确反映服务端状态。
        "syncing": bool(fs and fs.is_syncing),
    }


def _query_financial_table(
    data_dir: Path,
    table: str,
    symbol: str,
    *,
    as_of: date | None = None,
    periods: int | None = None,
) -> list[dict]:
    df = get_financial_df(data_dir, table)
    if df.is_empty():
        return []
    try:
        selected = select_reports(df, symbol, table, periods=periods, as_of=as_of)
    except ReportConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if selected.is_empty():
        return []
    rows: list[dict] = []
    for rec in selected.to_dicts():
        clean: dict = {}
        for k, v in rec.items():
            if isinstance(v, (date, datetime)):
                clean[k] = v.isoformat()
            elif isinstance(v, float) and not math.isfinite(v):
                clean[k] = None
            else:
                clean[k] = v
        rows.append(clean)
    return rows


@router.get("/metrics")
def get_metrics(
    request: Request,
    symbol: str | None = None,
    as_of: date | None = None,
    periods: int | None = None,
):
    """查询核心财务指标（支持 as_of PIT 公告选版）。"""
    capset = request.app.state.capabilities
    _require_financial(capset)

    code = _require_symbol(symbol)
    return {
        "data": _query_financial_table(
            request.app.state.repo.store.data_dir,
            "metrics",
            code,
            as_of=as_of,
            periods=periods,
        )
    }


@router.get("/income")
def get_income(
    request: Request,
    symbol: str | None = None,
    as_of: date | None = None,
    periods: int | None = None,
):
    """查询利润表（支持 as_of PIT 公告选版）。"""
    capset = request.app.state.capabilities
    _require_financial(capset)

    code = _require_symbol(symbol)
    return {
        "data": _query_financial_table(
            request.app.state.repo.store.data_dir,
            "income",
            code,
            as_of=as_of,
            periods=periods,
        )
    }


@router.get("/balance-sheet")
def get_balance_sheet(
    request: Request,
    symbol: str | None = None,
    as_of: date | None = None,
    periods: int | None = None,
):
    """查询资产负债表（支持 as_of PIT 公告选版）。"""
    capset = request.app.state.capabilities
    _require_financial(capset)

    code = _require_symbol(symbol)
    return {
        "data": _query_financial_table(
            request.app.state.repo.store.data_dir,
            "balance_sheet",
            code,
            as_of=as_of,
            periods=periods,
        )
    }


@router.get("/cash-flow")
def get_cash_flow(
    request: Request,
    symbol: str | None = None,
    as_of: date | None = None,
    periods: int | None = None,
):
    """查询现金流量表（支持 as_of PIT 公告选版）。"""
    capset = request.app.state.capabilities
    _require_financial(capset)

    code = _require_symbol(symbol)
    return {
        "data": _query_financial_table(
            request.app.state.repo.store.data_dir,
            "cash_flow",
            code,
            as_of=as_of,
            periods=periods,
        )
    }


@router.get("/shares")
def get_shares(
    request: Request,
    symbol: str | None = None,
    as_of: date | None = None,
    periods: int | None = None,
):
    """查询历史股本表（支持 as_of PIT 公告选版）。"""
    capset = request.app.state.capabilities
    _require_financial(capset)

    code = _require_symbol(symbol)
    return {
        "data": _query_financial_table(
            request.app.state.repo.store.data_dir,
            "shares",
            code,
            as_of=as_of,
            periods=periods,
        )
    }


@router.post("/sync/{table}")
def sync_table(request: Request, table: str):
    """手动触发同步(立即返回,后台异步执行)。

    table: metrics / income / balance_sheet / cash_flow / shares / all
    同步在后台线程执行,全量同步需数分钟。本接口立即返回 started 状态,
    前端通过轮询 GET /status 的 syncing 字段观察进度。
    """
    capset = request.app.state.capabilities
    _require_financial(capset)

    valid_tables = {*FINANCIAL_TABLES, "all"}
    if table not in valid_tables:
        raise HTTPException(400, f"invalid table: {table}, expected one of {valid_tables}")

    fs = getattr(request.app.state, "financial_scheduler", None)
    if not fs:
        return {"status": "error", "message": "FinancialScheduler not available"}

    target = None if table == "all" else table
    result = fs.trigger(target)

    return {"status": "ok", "synced": result}


class AnalyzeRequest(BaseModel):
    """AI 财务分析请求。"""
    symbol: str
    focus: str = ""  # 可选:用户追加的分析关注点
    as_of: date | None = None  # 可选:PIT 截止日期


@router.post("/analyze")
async def analyze_financials(request: Request, req: AnalyzeRequest):
    """AI 财务分析 — SSE 流式返回。

    后端读取该标的财务报表与股本表 → 注入 CFA 分析师级提示词 → 流式调用 LLM →
    逐 chunk 以 SSE 形式推给前端(JSON per line, 非 text/event-stream,
    以便前端用 ReadableStream 逐行解析,更简单可靠)。
    """
    capset = request.app.state.capabilities
    _require_financial(capset)

    if not req.symbol:
        raise HTTPException(400, "symbol 不能为空")

    data_dir = request.app.state.repo.store.data_dir

    async def stream_gen():
        async for chunk in with_heartbeat(
            analyze_financials_stream(data_dir, req.symbol, req.focus, as_of=req.as_of)
        ):
            yield chunk + "\n"

    return StreamingResponse(
        stream_gen(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ================================================================
# AI 报告 CRUD(历史报告持久化)
# ================================================================

class SaveReportRequest(BaseModel):
    """保存一条 AI 财务分析报告。"""
    symbol: str
    name: str = ""
    focus: str = ""
    content: str
    periods: int | None = None
    summary: str = ""


@router.get("/reports")
def list_reports(request: Request):
    """获取全部历史报告(按时间降序,后端已裁剪到上限)。无需 FINANCIAL 能力读取列表元信息。"""
    capset = request.app.state.capabilities
    if not _financial_allowed(capset):
        return {"reports": []}
    return {"reports": ai_reports.list_reports()}


@router.post("/reports")
def save_report(request: Request, req: SaveReportRequest):
    """保存一条报告。"""
    capset = request.app.state.capabilities
    _require_financial(capset)
    report = ai_reports.save_report({
        "symbol": req.symbol,
        "name": req.name,
        "focus": req.focus,
        "content": req.content,
        "periods": req.periods,
        "summary": req.summary,
    })
    return {"ok": True, "report": report}


@router.delete("/reports/{report_id}")
def delete_report(request: Request, report_id: str):
    """删除一条报告。"""
    capset = request.app.state.capabilities
    _require_financial(capset)
    ok = ai_reports.delete_report(report_id)
    return {"ok": ok}
