"""回测 API — 信号回测 + 因子回测 + 策略回测。"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import threading
from dataclasses import asdict
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.market_time import cn_today
from app.services.json_safe import json_safe
from app.config import settings
from app.services.backtest import (
    BacktestConfig,
    BacktestService,
    VectorbtUnavailable,
)

logger = logging.getLogger(__name__)


class _SafeValidationRoute(APIRoute):
    """校验失败仍返回 422：错误详情含 NaN/Infinity 时先消毒再编码。

    FastAPI 默认 RequestValidationError 处理器直接 JSONResponse(exc.errors())，
    而 Starlette JSONResponse 的 allow_nan=False 遇到错误回显里的 NaN 会再抛
    ValueError → 入口 500。回测请求的数值边界必须把非有限数变 422，所以此处
    统一过 json_safe(coerce=True)。
    """

    def get_route_handler(self):
        original = super().get_route_handler()

        async def safe_handler(request: Request):
            try:
                return await original(request)
            except RequestValidationError as exc:
                return JSONResponse(
                    status_code=422,
                    content={"detail": json_safe(exc.errors(), coerce=True)},
                )

        return safe_handler


router = APIRouter(prefix="/api/backtest", tags=["backtest"], route_class=_SafeValidationRoute)

FACTOR_DEFAULT_DAYS = 180
STRATEGY_DEFAULT_DAYS = 365 * 3
BACKTEST_MAX_SERVER_DAYS = 186
FACTOR_MAX_SYMBOLS = 1000
# 公开回测请求模型数值边界：入口即拒绝 NaN/Infinity 与离谱费率/资金，
# 避免脏输入流入 Polars / 撮合引擎后才以 500 或静默怪结果暴露。
MAX_FEE_RATE = 0.05          # fees_pct / commission_pct / stamp_tax_pct 单边上限 5%
MAX_SLIPPAGE_BPS = 500.0     # 滑点上限 500bp (=5%)
MAX_HOLD_DAYS_LIMIT = 2500   # 最长持有 / 窗口（约 10 年交易日）
MAX_POSITIONS_LIMIT = 1000
MAX_INITIAL_CAPITAL = 1e12   # 初始资金上限 1 万亿
MAX_OVERLAY_WEIGHT = 100.0
MAX_MIN_CONFIRM = 100
BACKTEST_SERVER_GUARD_MESSAGE = (
    "当前服务器内存约 1.8GB，回测区间最多支持 6 个月；"
    "更长周期容易触发 OOM，建议在 8GB 以上内存环境或本机运行。"
)


def _reject_non_finite(value, *, where: str) -> None:
    """递归拒绝策略 params/overrides 等自由映射里的 NaN/Infinity（Pydantic Any 不校验内部 float）。"""
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{where} 不能包含 NaN/Infinity")
    if isinstance(value, dict):
        for key, item in value.items():
            _reject_non_finite(item, where=f"{where}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_non_finite(item, where=f"{where}[{index}]")


def _get_engine(request: Request):
    """获取或创建 BacktestEngine (单例，PanelCache 跨请求生效)。

    因子试算仍在进程内读面板。因子回测本身走子进程，不再借用这个引擎。
    """
    from app.backtest.engine import BacktestEngine
    engine = getattr(request.app.state, "backtest_engine", None)
    if engine is None:
        engine = BacktestEngine(request.app.state.repo)
        request.app.state.backtest_engine = engine
    return engine


def _resolve_start(req: BaseModel, end: date, default_days: int) -> date:
    """未传 start 使用默认区间；显式传 null/空值表示全部历史。"""
    start = getattr(req, "start")
    if start is not None:
        return start
    if "start" in req.model_fields_set:
        return date(1900, 1, 1)
    return end - timedelta(days=default_days)


def _guard_server_backtest_range(start: date, end: date):
    if not settings.backtest_range_guard:
        return
    days = (end - start).days + 1
    if days > BACKTEST_MAX_SERVER_DAYS:
        raise HTTPException(status_code=400, detail=BACKTEST_SERVER_GUARD_MESSAGE)


def _factor_jobs(request: Request):
    """优先用进程内单例；单测直接调函数时退回 data 目录上的临时管理器。"""
    app = getattr(request, "app", None)
    state = getattr(app, "state", None)
    manager = getattr(state, "factor_backtest_jobs", None)
    if manager is not None:
        return manager
    from app.services.factor_backtest_runs import FactorBacktestJobManager

    return FactorBacktestJobManager(settings.data_dir)


def _factor_username(request: Request) -> str | None:
    state = getattr(request, "state", None)
    name = getattr(state, "auth_user", None)
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _checked_factor_window(
    req: BaseModel, symbols: list[str] | None,
) -> tuple[date, date, list[str] | None]:
    end = req.end or cn_today()
    start = _resolve_start(req, end, FACTOR_DEFAULT_DAYS)
    _guard_server_backtest_range(start, end)
    cleaned = symbols if symbols else None
    if cleaned is not None and len(cleaned) > FACTOR_MAX_SYMBOLS:
        raise HTTPException(
            status_code=400,
            detail=f"指定标的最多支持 {FACTOR_MAX_SYMBOLS} 只，请缩小标的范围。",
        )
    return start, end, cleaned


# ================================================================
# 状态
# ================================================================

@router.get("/status")
def status():
    """前端可用此接口判断回测页是否要灰显。"""
    return {"available": True}


# ================================================================
# 信号回测 (现有接口，保持不变)
# ================================================================

class BacktestRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    symbols: list[str] = Field(..., min_length=1)
    start: date | None = None
    end: date | None = None
    entries: list[str] = []
    exits: list[str] = []
    stop_loss_pct: float | None = Field(None, ge=0, le=1)
    max_hold_days: int | None = Field(None, ge=1, le=MAX_HOLD_DAYS_LIMIT)
    # 无 stamp 旧端 / 已知缺口: 本口只有 fees_pct (双边佣金, 无印花税字段),
    # 20261103gfee 方案 A 不改此处语义 (fees_pct 仍是万2, 不等于已含印花);
    # 与拆分三元组 (commission/stamp/slippage) 对齐属方案 B, 另议。
    fees_pct: float = Field(0.0002, ge=0, le=MAX_FEE_RATE)
    slippage_bps: float = Field(5, ge=0, le=MAX_SLIPPAGE_BPS)
    matching: Literal["close_t", "open_t+1"] = "close_t"
    asset_type: str = "stock"


@router.post("/run")
def run(req: BacktestRequest, request: Request):
    """信号回测 — 现有接口，向后兼容。"""
    repo = request.app.state.repo
    svc = BacktestService(repo)
    end = req.end or cn_today()
    start = req.start or (end - timedelta(days=365 * 3))

    cfg = BacktestConfig(
        symbols=req.symbols,
        start=start,
        end=end,
        entries=req.entries,
        exits=req.exits,
        stop_loss_pct=req.stop_loss_pct,
        max_hold_days=req.max_hold_days,
        fees_pct=req.fees_pct,
        slippage_bps=req.slippage_bps,
        matching=req.matching,
        asset_type=req.asset_type,
    )
    try:
        result = svc.run(cfg)
    except VectorbtUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return asdict(result)


# ================================================================
# 因子回测
# ================================================================

class FactorColumnsResponse(BaseModel):
    columns: list[dict]


@router.get("/factor/columns")
def factor_columns(include_experimental: Annotated[bool, Query()] = False):
    """返回可用的因子列列表 (含运行期注册的自定义/复合因子)。

    Alpha158 实验组默认不返回。include_experimental=true 时才带上。
    """
    from app.factors.registry import factor_columns_view
    return {"columns": factor_columns_view(include_experimental=include_experimental)}


class FactorBacktestRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    factor_name: str = Field(..., min_length=1, max_length=64)
    symbols: list[str] | None = None
    start: date | None = None
    end: date | None = None
    n_groups: int = Field(5, ge=2, le=10)
    rebalance: Literal["daily", "weekly", "monthly"] = "monthly"
    weight: Literal["equal", "factor_weight"] = "equal"
    fees_pct: float = Field(0.0002, ge=0, le=MAX_FEE_RATE)
    slippage_bps: float = Field(5.0, ge=0, le=MAX_SLIPPAGE_BPS)
    asset_type: str = "stock"


def _factor_config_from_request(req: FactorBacktestRequest):
    from app.backtest.factor import FactorConfig
    from app.factors.registry import factor_columns_view

    allowed = {item["id"] for item in factor_columns_view(include_experimental=True)}
    if req.factor_name not in allowed:
        raise HTTPException(status_code=400, detail=f"不支持的因子: {req.factor_name}")
    start, end, symbols = _checked_factor_window(req, req.symbols)
    return FactorConfig(
        factor_name=req.factor_name,
        symbols=symbols,
        start=start,
        end=end,
        n_groups=req.n_groups,
        rebalance=req.rebalance,
        weight=req.weight,
        fees_pct=req.fees_pct,
        slippage_bps=req.slippage_bps,
        asset_type=req.asset_type,
    )


@router.post("/factor/run")
def factor_run(req: FactorBacktestRequest, request: Request):
    """因子回测 — IC/IR 分析 + 分层回测。同步返回结果，并写入历史。"""
    cfg = _factor_config_from_request(req)
    return _factor_jobs(request).run_blocking("factor", cfg, _factor_username(request))


class FactorBatchRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    # 稳定目录 77 + Alpha158 实验组 158 + 自定义余量。默认列清单仍不含实验组。
    factor_names: list[str] = Field(..., min_length=1, max_length=320)
    symbols: list[str] | None = None
    start: date | None = None
    end: date | None = None
    n_groups: int = Field(5, ge=2, le=10)
    rebalance: Literal["daily", "weekly", "monthly"] = "monthly"
    weight: Literal["equal", "factor_weight"] = "equal"
    fees_pct: float = Field(0.0002, ge=0, le=MAX_FEE_RATE)
    slippage_bps: float = Field(5.0, ge=0, le=MAX_SLIPPAGE_BPS)
    asset_type: str = "stock"


def _factor_batch_config_from_request(req: FactorBatchRequest):
    from app.backtest.factor import FactorBatchConfig
    from app.factors.registry import factor_columns_view

    factor_names = list(dict.fromkeys(req.factor_names))
    allowed = {item["id"] for item in factor_columns_view(include_experimental=True)}
    invalid = [name for name in factor_names if name not in allowed]
    if invalid:
        raise HTTPException(status_code=400, detail=f"不支持的因子: {', '.join(invalid)}")
    start, end, symbols = _checked_factor_window(req, req.symbols)
    return FactorBatchConfig(
        factor_names=factor_names,
        symbols=symbols,
        start=start,
        end=end,
        n_groups=req.n_groups,
        rebalance=req.rebalance,
        weight=req.weight,
        fees_pct=req.fees_pct,
        slippage_bps=req.slippage_bps,
        asset_type=req.asset_type,
    )


@router.post("/factor/batch")
def factor_batch(req: FactorBatchRequest, request: Request):
    """批量筛选因子, 同一批次只加载并计算一次数据面板。同步返回结果，并写入历史。"""
    cfg = _factor_batch_config_from_request(req)
    return _factor_jobs(request).run_blocking("batch", cfg, _factor_username(request))


class FactorJobRequest(BaseModel):
    """异步提交。kind=factor 用 factor_name，kind=batch 用 factor_names。"""

    model_config = ConfigDict(allow_inf_nan=False)

    kind: Literal["factor", "batch"]
    factor_name: str | None = Field(None, min_length=1, max_length=64)
    factor_names: list[str] | None = Field(None, min_length=1, max_length=320)
    symbols: list[str] | None = None
    start: date | None = None
    end: date | None = None
    n_groups: int = Field(5, ge=2, le=10)
    rebalance: Literal["daily", "weekly", "monthly"] = "monthly"
    weight: Literal["equal", "factor_weight"] = "equal"
    fees_pct: float = Field(0.0002, ge=0, le=MAX_FEE_RATE)
    slippage_bps: float = Field(5.0, ge=0, le=MAX_SLIPPAGE_BPS)
    asset_type: str = "stock"


def _raise_factor_run_error(exc: Exception) -> None:
    from app.services.factor_backtest_runs import (
        FactorRunBusyError,
        FactorRunStoreError,
        FactorRunValidationError,
    )

    if isinstance(exc, KeyError):
        raise HTTPException(status_code=404, detail="因子回测记录不存在") from exc
    if isinstance(exc, FactorRunBusyError):
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if isinstance(exc, FactorRunValidationError):
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if isinstance(exc, FactorRunStoreError):
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    raise exc


def _job_request_kwargs(req: FactorJobRequest) -> dict:
    """省略 start 与显式 null 语义不同，转成同步请求时保留 model_fields_set。"""
    fields = {
        "symbols": req.symbols,
        "end": req.end,
        "n_groups": req.n_groups,
        "rebalance": req.rebalance,
        "weight": req.weight,
        "fees_pct": req.fees_pct,
        "slippage_bps": req.slippage_bps,
        "asset_type": req.asset_type,
    }
    if "start" in req.model_fields_set:
        fields["start"] = req.start
    return fields


@router.post("/factor/runs")
def factor_runs_submit(req: FactorJobRequest, request: Request):
    """提交因子回测后立即返回 run_id。计算在子进程里排队，同一时间只跑一个。"""
    fields = _job_request_kwargs(req)
    if req.kind == "factor":
        if not req.factor_name:
            raise HTTPException(status_code=400, detail="请指定因子")
        cfg = _factor_config_from_request(
            FactorBacktestRequest(factor_name=req.factor_name, **fields),
        )
        kind = "factor"
    else:
        if not req.factor_names:
            raise HTTPException(status_code=400, detail="请指定因子列表")
        cfg = _factor_batch_config_from_request(
            FactorBatchRequest(factor_names=req.factor_names, **fields),
        )
        kind = "batch"
    try:
        return _factor_jobs(request).submit(kind, cfg, _factor_username(request))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — 存储错误映射为 HTTP 状态码
        _raise_factor_run_error(exc)


@router.get("/factor/runs")
def factor_runs_list(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=200)] = 200,
):
    """最近的因子回测记录，不含完整结果。"""
    try:
        return {"items": _factor_jobs(request).store.list_runs(limit=limit)}
    except Exception as exc:  # noqa: BLE001
        _raise_factor_run_error(exc)


@router.get("/factor/runs/{run_id}")
def factor_run_get(run_id: str, request: Request):
    """单条记录。进行中没有 result，完成后带上 IC、分层和全部结果。"""
    try:
        loaded = _factor_jobs(request).store.get(run_id, include_result=True)
    except Exception as exc:  # noqa: BLE001
        _raise_factor_run_error(exc)
    if loaded is None:
        raise HTTPException(status_code=404, detail="因子回测记录不存在")
    return loaded


@router.delete("/factor/runs/{run_id}")
def factor_run_delete(run_id: str, request: Request):
    try:
        _factor_jobs(request).store.delete(run_id)
    except Exception as exc:  # noqa: BLE001
        _raise_factor_run_error(exc)
    return {"ok": True}


# ================================================================
# 研究候选方案
# ================================================================

class CandidateCreateRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    kind: Literal["factor", "strategy"]
    name: str = Field(..., min_length=1, max_length=80)
    source_id: str = Field(..., min_length=1, max_length=120)
    config: dict = Field(default_factory=dict)
    metrics: dict = Field(default_factory=dict)
    data_as_of: date | None = None
    status: Literal["pending", "validated", "rejected"] = "pending"


class CandidateUpdateRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    name: str | None = Field(None, min_length=1, max_length=80)
    status: Literal["pending", "validated", "rejected"] | None = None


def _candidate_store():
    from app.backtest.candidates import CandidateStore

    return CandidateStore(settings.data_dir)


def _raise_candidate_error(exc: Exception) -> None:
    from app.backtest.candidates import CandidateValidationError

    status_code = 400 if isinstance(exc, CandidateValidationError) else 500
    raise HTTPException(status_code=status_code, detail=str(exc)) from exc


@router.get("/candidates")
def candidates_list():
    try:
        return {"items": _candidate_store().list()}
    except Exception as exc:
        _raise_candidate_error(exc)


@router.post("/candidates")
def candidate_create(req: CandidateCreateRequest):
    try:
        return _candidate_store().create(
            kind=req.kind,
            name=req.name,
            source_id=req.source_id,
            config=req.config,
            metrics=req.metrics,
            data_as_of=req.data_as_of.isoformat() if req.data_as_of else None,
            status=req.status,
        )
    except Exception as exc:
        _raise_candidate_error(exc)


@router.patch("/candidates/{candidate_id}")
def candidate_update(candidate_id: str, req: CandidateUpdateRequest):
    if req.name is None and req.status is None:
        raise HTTPException(status_code=400, detail="至少提供一个需要更新的字段")
    try:
        return _candidate_store().update(candidate_id, name=req.name, status=req.status)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="候选方案不存在") from exc
    except Exception as exc:
        _raise_candidate_error(exc)


@router.delete("/candidates/{candidate_id}")
def candidate_delete(candidate_id: str):
    try:
        _candidate_store().delete(candidate_id)
        return {"ok": True}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="候选方案不存在") from exc
    except Exception as exc:
        _raise_candidate_error(exc)


# ================================================================
# 策略回测
# ================================================================

class StrategyBacktestRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    strategy_id: str
    symbols: list[str] | None = None
    start: date | None = None
    end: date | None = None
    params: dict | None = None
    overrides: dict | None = None
    # matching 向后兼容; 显式传 entry_fill/exit_fill 时以二者为准。
    matching: Literal["close_t", "open_t+1"] = "open_t+1"
    entry_fill: Literal["close_t", "open_t+1"] | None = None
    exit_fill: Literal["close_t", "open_t+1", "signal_next_minute"] | None = None
    fees_pct: float = Field(0.0002, ge=0, le=MAX_FEE_RATE)
    # 20261103gfee 方案 A 默认三元组: 万2.5 + 印花万5(仅卖出) + 滑5
    # → 买7.5/卖12.5/来回20bp。注意: 默认撮合 20bp ≠ 研究闸锚 18.2bp。
    # 请求体仍可覆盖 (显式传值优先)。
    commission_pct: float | None = Field(0.00025, ge=0, le=MAX_FEE_RATE)
    stamp_tax_pct: float | None = Field(0.0005, ge=0, le=MAX_FEE_RATE)
    slippage_bps: float = Field(5.0, ge=0, le=MAX_SLIPPAGE_BPS)
    max_positions: int = Field(10, ge=1, le=MAX_POSITIONS_LIMIT)
    max_exposure_pct: float = Field(1.0, ge=0, le=1)
    initial_capital: float = Field(1_000_000.0, gt=0, le=MAX_INITIAL_CAPITAL)
    position_sizing: Literal["equal", "score_weight"] = "equal"
    mode: Literal["position", "full"] = "position"
    holding_days: int = Field(5, ge=1, le=MAX_HOLD_DAYS_LIMIT)
    asset_type: str = "stock"
    minute_fill: bool = False
    regime_filter: dict | None = None
    # 0 或省略 = 关闭。开启后单笔成交不超过当根成交量的该比例。
    volume_limit: float | None = Field(None, ge=0, le=1)
    benchmark_symbol: str = "000001.SH"
    # ── 回测当次临时叠加 (ephemeral overlay) ──
    # 非空即走叠加路径: 服务端在内存合成 composite 定义, 不落盘, strategy_id 被替换为
    # 占位 __ephemeral_overlay__。至少 2 个子策略; 任一子策略是 composite → 400。
    # merge_mode 默认 intersect (对齐 CompositeStrategyDialog 的默认)。
    # 见 app/backtest/overlay.py 模块说明。
    overlay_children: list[OverlayChild] | None = None
    merge_mode: Literal["union", "intersect"] = "intersect"
    min_confirm: int = Field(0, ge=0, le=MAX_MIN_CONFIRM)

    @field_validator("params", "overrides", "regime_filter", mode="before")
    @classmethod
    def _reject_non_finite_mappings(cls, value, info):
        if value is not None:
            _reject_non_finite(value, where=str(info.field_name))
        return value


class OverlayChild(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    strategy_id: str
    weight: float = Field(1.0, ge=0, le=MAX_OVERLAY_WEIGHT)


def _guard_minute_strategy_backtest(
    request: Request, strategy_id: str, start: date, asset_type: str,
) -> None:
    """分钟策略回测入口守卫: 仅 A 股 + 本地分钟K覆盖检查 (fail-fast)。"""
    engine = getattr(request.app.state, "strategy_engine", None)
    if engine is None:
        return
    try:
        s = engine.get(strategy_id)
    except ValueError:
        return
    if s is None or s.execution_backend != "minute_filter":
        return
    if asset_type != "stock":
        raise HTTPException(400, detail="分钟策略回测当前仅支持 A 股 (stock)")
    earliest = request.app.state.repo.earliest_minute_date()
    if earliest is None or start < earliest:
        have = f"最早到 {earliest}, " if earliest else ""
        raise HTTPException(
            400,
            detail=(
                f"本地分钟K{have}无法覆盖回测起始日 {start}。"
                "请先用「扩展分钟K历史」拉取更多数据, 或缩小回测区间"
            ),
        )


@router.post("/strategy/run")
def strategy_run(req: StrategyBacktestRequest, request: Request):
    """策略回测 — 复用 StrategyDef 体系做全周期回测。"""
    from app.backtest.strategy import StrategyBacktestConfig
    from app.backtest.worker import make_worker_task, run_worker_task

    end = req.end or cn_today()
    start = _resolve_start(req, end, FACTOR_DEFAULT_DAYS)
    _guard_server_backtest_range(start, end)
    _guard_minute_strategy_backtest(request, req.strategy_id, start, req.asset_type)

    cfg = StrategyBacktestConfig(
        strategy_id=req.strategy_id,
        symbols=req.symbols if req.symbols else None,
        start=start,
        end=end,
        params=req.params,
        overrides=req.overrides,
        matching=req.matching,
        entry_fill=req.entry_fill,
        exit_fill=req.exit_fill,
        fees_pct=req.fees_pct,
        commission_pct=req.commission_pct,
        stamp_tax_pct=req.stamp_tax_pct,
        slippage_bps=req.slippage_bps,
        max_positions=req.max_positions,
        max_exposure_pct=req.max_exposure_pct,
        initial_capital=req.initial_capital,
        position_sizing=req.position_sizing,
        mode=req.mode,
        holding_days=req.holding_days,
        asset_type=req.asset_type,
        minute_fill=req.minute_fill,
        regime_filter=req.regime_filter,
        volume_limit=_checked_volume_limit(req.volume_limit),
        benchmark_symbol=_checked_benchmark(req.benchmark_symbol),
        overlay_children=_overlay_children_payload(req.overlay_children),
        merge_mode=req.merge_mode,
        min_confirm=_checked_min_confirm(req.min_confirm, req.overlay_children),
    )
    task = make_worker_task("backtest", settings.data_dir, cfg)
    from app.services.heavy_job_limiter import shared_heavy_job_limiter

    with shared_heavy_job_limiter.slot("normal"):
        return run_worker_task(task)


# ── SSE 流式回测 (实时进度 + 可取消 + 支持重连) ───────────────────

import time
import hashlib


class _BacktestJob:
    """单个回测任务的状态, 存模块级供重连使用。"""
    __slots__ = ("key", "cancel_event", "progress", "result", "error", "done", "finish_ts")

    def __init__(self, key: str):
        self.key = key
        self.cancel_event = threading.Event()
        self.progress: list[dict] = []   # 进度历史 (新连接可回放)
        self.result = None               # 完成后的结果
        self.error: str | None = None
        self.done = False
        self.finish_ts: float = 0.0


# 模块级任务表: key -> _BacktestJob
_running_jobs: dict[str, _BacktestJob] = {}
_jobs_lock = threading.Lock()
_JOB_TTL = 300  # 完成后保留 5 分钟


def _cleanup_stale_jobs():
    """清理过期任务 (完成超过 TTL 的)。全程持 _jobs_lock: 迭代+pop 与其他访问互斥。"""
    now = time.time()
    with _jobs_lock:
        stale = [k for k, j in _running_jobs.items() if j.done and now - j.finish_ts > _JOB_TTL]
        for k in stale:
            _running_jobs.pop(k, None)


def _finish_job(job: _BacktestJob, *, result=None, error: str | None = None) -> None:
    """Publish the terminal state and proactively drop the reconnect entry after TTL."""
    finished_at = time.time()
    with _jobs_lock:
        job.result = result
        job.error = error
        job.done = True
        job.finish_ts = finished_at

    def _expire() -> None:
        with _jobs_lock:
            current = _running_jobs.get(job.key)
            if current is job and current.done and current.finish_ts == finished_at:
                _running_jobs.pop(job.key, None)

    timer = threading.Timer(_JOB_TTL, _expire)
    timer.daemon = True
    timer.start()


def _make_job_key(
    strategy_id: str, symbols: str | None, start: str | None, end: str | None,
    matching: str, entry_fill: str | None, exit_fill: str | None,
    fees_pct: float, slippage_bps: float,
    max_positions: int, max_exposure_pct: float, initial_capital: float, position_sizing: str,
    params: str | None, overrides: str | None,
    mode: str = "position", holding_days: int = 5,
    commission_pct: float | None = None, stamp_tax_pct: float | None = None,
    asset_type: str = "stock",
    minute_fill: bool = False,
    regime_filter: str | None = None,
    volume_limit: float | None = None,
    benchmark_symbol: str = "000001.SH",
    overlay_children: str | None = None,
    merge_mode: str = "intersect",
    min_confirm: int = 0,
) -> str:
    raw = (
        f"{strategy_id}|{symbols}|{start}|{end}|{matching}|{entry_fill}|{exit_fill}|{fees_pct}|{slippage_bps}"
        f"|{max_positions}|{max_exposure_pct}|{initial_capital}|{position_sizing}|{params}|{overrides}|{mode}"
        f"|{holding_days}|{commission_pct}|{stamp_tax_pct}|{asset_type}|{minute_fill}|{regime_filter}"
        f"|{volume_limit}|{benchmark_symbol}|{overlay_children}|{merge_mode}|{min_confirm}"
    )
    return hashlib.md5(raw.encode()).hexdigest()[:12]


def _checked_volume_limit(value: float | None) -> float | None:
    from app.backtest.liquidity import normalize_volume_limit

    try:
        return normalize_volume_limit(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _checked_benchmark(symbol: str | None) -> str:
    from app.backtest.strategy import BENCHMARK_NAMES, BENCHMARK_SYMBOL

    text = (symbol or BENCHMARK_SYMBOL).strip().upper()
    if text not in BENCHMARK_NAMES:
        allowed = "、".join(BENCHMARK_NAMES)
        raise HTTPException(status_code=400, detail=f"基准指数仅支持 {allowed}")
    return text


def _overlay_children_payload(
    children: list[OverlayChild] | None,
) -> list[dict] | None:
    """把请求里的叠加子策略转成 worker 可序列化的普通 dict; 非法即 400。

    只做结构与权重的快速校验 (走 overlay 模块的同一份解析), 真正的存在性/嵌套
    检查在 worker 子进程的引擎上做 —— 那里才是真正持有注册表的地方。
    """
    if not children:
        return None
    from app.backtest.overlay import OverlaySpecError, parse_overlay_children

    raw = [c.model_dump() for c in children]
    try:
        parse_overlay_children(raw)
    except OverlaySpecError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return raw


def _checked_min_confirm(value: int | None, children: list[OverlayChild] | None) -> int:
    confirm = int(value or 0)
    if confirm < 0:
        raise HTTPException(status_code=400, detail="min_confirm 不能为负")
    if children and confirm > len(children):
        raise HTTPException(
            status_code=400,
            detail=f"min_confirm 不能大于子策略数 ({len(children)})",
        )
    return confirm


def _parse_overlay_children_query(raw: str | None) -> list[dict] | None:
    """SSE/cancel 走 query string: `overlay_children` 是 JSON 字符串。

    解析失败按 400 处理, 不静默当成"没传" —— 静默吞掉会让用户以为跑了叠加,
    实际跑的是单选 (或者直接 unknown strategy), 属于最难查的一类假绿。
    """
    if not raw:
        return None
    from app.backtest.overlay import OverlaySpecError, parse_overlay_children

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"overlay_children 不是合法 JSON: {exc}") from exc
    if not isinstance(parsed, list):
        raise HTTPException(status_code=400, detail="overlay_children 必须是数组")
    try:
        parse_overlay_children(parsed)
    except OverlaySpecError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return parsed


def _checked_merge_mode(value: str | None) -> str:
    from app.strategy.composite import MERGE_MODES, normalize_merge_mode

    try:
        return normalize_merge_mode(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail=f"merge_mode 仅支持 {'、'.join(MERGE_MODES)}"
        ) from exc


def _checked_min_confirm_query(value: int | None, children: list[dict] | None) -> int:
    confirm = int(value or 0)
    if confirm < 0:
        raise HTTPException(status_code=400, detail="min_confirm 不能为负")
    if children and confirm > len(children):
        raise HTTPException(
            status_code=400,
            detail=f"min_confirm 不能大于子策略数 ({len(children)})",
        )
    return confirm


@router.get("/strategy/stream")
async def strategy_stream(
    request: Request,
    strategy_id: str,
    symbols: str | None = None,
    start: str | None = None,
    end: str | None = None,
    matching: str = "open_t+1",
    entry_fill: str | None = None,
    exit_fill: str | None = None,
    fees_pct: float = 0.0002,
    # 20261103gfee 方案 A 默认三元组, 与 StrategyBacktestRequest / MatcherConfig 一致:
    # 万2.5 + 印花万5(仅卖出) + 滑5 → 买7.5/卖12.5/来回20bp。默认撮合 20bp ≠ 闸锚 18.2bp。
    # 注意: cancel 侧 job_key 兜底须同值 (见 strategy_cancel), 否则任务 key 不对称。
    commission_pct: float | None = 0.00025,
    stamp_tax_pct: float | None = 0.0005,
    slippage_bps: float = 5.0,
    max_positions: int = 10,
    max_exposure_pct: float = 1.0,
    initial_capital: float = 1_000_000.0,
    position_sizing: str = "equal",
    params: str | None = None,
    overrides: str | None = None,
    mode: str = "position",
    holding_days: int = 5,
    asset_type: str = "stock",
    minute_fill: bool = False,
    regime_filter: str | None = None,
    volume_limit: float | None = None,
    benchmark_symbol: str = "000001.SH",
    overlay_children: str | None = None,
    merge_mode: str = "intersect",
    min_confirm: int = 0,
):
    """SSE 流式策略回测: 实时推送进度, 完成后推送结果, 支持重连 (刷新/切页后恢复)。

    - 相同参数的任务只启动一次, 多次连接订阅同一个任务
    - 断开连接不会取消任务 (除非显式调用 cancel)
    - 结果保留 5 分钟供重连

    `overlay_children` 为 JSON 字符串 (与 params/overrides 同风格):
    `[{"strategy_id": "ma_golden_cross", "weight": 1}]`, 至少 2 个; 传了就走
    ephemeral overlay 路径, 不落盘。

    事件类型:
      - progress: {day, total, date, equity}
      - done: {result} (完整回测结果)
      - error: {message}
    """
    from app.backtest.strategy import StrategyBacktestConfig
    from app.backtest.worker import make_worker_task, run_worker_task

    try:
        end_date = date.fromisoformat(end) if end else cn_today()
        start_date = date.fromisoformat(start) if start else None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"日期格式错误: {e}") from e
    if start_date is None:
        # 空 start = 全部历史: 用本地最早日K日期, 查不到再回退到默认窗口
        earliest = request.app.state.repo.earliest_daily_date()
        start_date = earliest or (end_date - timedelta(days=FACTOR_DEFAULT_DAYS))
    volume_limit = _checked_volume_limit(volume_limit)
    benchmark_symbol = _checked_benchmark(benchmark_symbol)
    overlay_payload = _parse_overlay_children_query(overlay_children)
    merge_mode = _checked_merge_mode(merge_mode)
    min_confirm = _checked_min_confirm_query(min_confirm, overlay_payload)
    _guard_minute_strategy_backtest(request, strategy_id, start_date, asset_type)

    # 服务端范围保护
    guard_violated = False
    if settings.backtest_range_guard:
        days = (end_date - start_date).days + 1
        if days > BACKTEST_MAX_SERVER_DAYS:
            guard_violated = True

    job_key = _make_job_key(
        strategy_id, symbols, start, end,
        matching, entry_fill, exit_fill,
        fees_pct, slippage_bps, max_positions, max_exposure_pct, initial_capital, position_sizing,
        params, overrides,
        mode, holding_days,
        commission_pct, stamp_tax_pct,
        asset_type=asset_type,
        minute_fill=minute_fill,
        regime_filter=regime_filter,
        volume_limit=volume_limit,
        benchmark_symbol=benchmark_symbol,
        # 叠加参数必须进 key: 否则两组不同子策略会命中同一个 job, 用户看到别人的结果。
        overlay_children=overlay_children,
        merge_mode=merge_mode,
        min_confirm=min_confirm,
    )

    _cleanup_stale_jobs()

    # 获取或创建任务
    with _jobs_lock:
        job = _running_jobs.get(job_key)
        if job is None:
            job = _BacktestJob(job_key)
            _running_jobs[job_key] = job
            is_new = True
        else:
            is_new = False

    async def event_generator():
        # 范围保护: 直接报错
        if guard_violated:
            yield f"event: error\ndata: {json.dumps({'message': BACKTEST_SERVER_GUARD_MESSAGE}, ensure_ascii=False)}\n\n"
            return

        # 分钟K精确回测: Pro+ 门控 + 数据范围检查
        if minute_fill:
            capset = request.app.state.capabilities
            from app.tickflow.capabilities import Cap
            if not capset.has(Cap.KLINE_MINUTE_BATCH):
                yield f"event: error\ndata: {json.dumps({'message': '分钟K精确回测需要 Pro+ 权限 (kline.minute.batch)'}, ensure_ascii=False)}\n\n"
                return
            # 检查本地分钟K历史是否覆盖回测区间
            repo = request.app.state.repo
            earliest_minute = repo.earliest_minute_date() if hasattr(repo, "earliest_minute_date") else None
            if earliest_minute is not None and start_date < earliest_minute:
                msg = (f"本地分钟K历史最早到 {earliest_minute}, 无法覆盖回测起始日 {start_date}。"
                       f"请先用「扩展分钟K历史」功能拉取更多数据, 或缩小回测区间。")
                yield f"event: error\ndata: {json.dumps({'message': msg}, ensure_ascii=False)}\n\n"
                return

        # 如果是新任务, 启动回测线程
        if is_new and not job.done:
            cfg = StrategyBacktestConfig(
                strategy_id=strategy_id,
                symbols=[s.strip() for s in symbols.split(",") if s.strip()] if symbols else None,
                start=start_date,
                end=end_date,
                params=json.loads(params) if params else None,
                overrides=json.loads(overrides) if overrides else None,
                matching=matching,
                entry_fill=entry_fill,
                exit_fill=exit_fill,
                fees_pct=fees_pct,
                commission_pct=commission_pct,
                stamp_tax_pct=stamp_tax_pct,
                slippage_bps=slippage_bps,
                max_positions=int(max_positions),
                max_exposure_pct=float(max_exposure_pct),
                initial_capital=float(initial_capital),
                position_sizing=position_sizing,
                mode=mode,
                holding_days=int(holding_days),
                asset_type=asset_type,
                minute_fill=minute_fill,
                regime_filter=json.loads(regime_filter) if regime_filter else None,
                volume_limit=volume_limit,
                benchmark_symbol=benchmark_symbol,
                overlay_children=overlay_payload,
                merge_mode=merge_mode,
                min_confirm=min_confirm,
            )

            def _run_backtest():
                from app.services.heavy_job_limiter import (
                    HeavyJobCancelledError,
                    shared_heavy_job_limiter,
                )

                try:
                    with shared_heavy_job_limiter.slot(
                        "normal",
                        cancel_event=job.cancel_event,
                    ):
                        task = make_worker_task("backtest", settings.data_dir, cfg)
                        result = run_worker_task(
                            task,
                            lambda d: job.progress.append(d),
                            job.cancel_event,
                        )
                    _finish_job(job, result=result)
                except HeavyJobCancelledError:
                    _finish_job(job, error="回测已取消")
                except Exception as e:
                    _finish_job(job, error=str(e))

            # 启动后台线程 (不阻塞事件循环)
            threading.Thread(target=_run_backtest, daemon=True).start()

        # 订阅进度: 用读指针读 job.progress 列表 (多连接互不干扰)
        cursor = 0
        tick = 0

        try:
            while True:
                # 已完成: 推送最终结果/错误并退出
                if job.done:
                    if job.error:
                        yield f"event: error\ndata: {json.dumps({'message': job.error}, ensure_ascii=False)}\n\n"
                    elif job.result is not None:
                        r = job.result
                        error = r.get("error") if isinstance(r, dict) else getattr(r, "error", None)
                        if error == "cancelled":
                            yield f"event: error\ndata: {json.dumps({'message': '回测已取消'}, ensure_ascii=False)}\n\n"
                        elif error:
                            yield f"event: error\ndata: {json.dumps({'message': error}, ensure_ascii=False)}\n\n"
                        else:
                            payload = r if isinstance(r, dict) else asdict(r)
                            yield f"event: done\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"
                    return

                # 断开检测: 每 4 轮检查一次 (降低 GIL 抢占频率)
                tick += 1
                if tick % 4 == 0 and await request.is_disconnected():
                    break

                # 推送新进度 (从 cursor 开始读)
                prog_list = job.progress
                while cursor < len(prog_list):
                    msg = prog_list[cursor]
                    cursor += 1
                    yield f"event: progress\ndata: {json.dumps(msg, ensure_ascii=False, default=str)}\n\n"

                await asyncio.sleep(0.5)

        except asyncio.CancelledError:
            raise

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.post("/strategy/cancel")
async def strategy_cancel(request: Request):
    """取消正在运行的回测任务 (前端传 query string, 后端算 job_key)。"""
    body = await request.json()
    qs = body.get("qs", "")
    # 解析 qs 得到参数
    from urllib.parse import parse_qs
    p = parse_qs(qs)
    def _get(key: str, default: str = "") -> str:
        return p.get(key, [default])[0]
    def _get_opt_float(key: str) -> float | None:
        # 可选成本参数: 缺省或空串 → None (与 stream 侧 float | None 口径一致, 保证 job_key 对齐)。
        v = _get(key)
        return float(v) if v else None
    def _get_cost_float(key: str, default: float) -> float | None:
        # 成本参数兜底: query 未带该键时取 /strategy/stream 的同名默认值。
        # 20261103gfee 起 commission_pct/stamp_tax_pct 默认不再是 None,
        # 若这里仍回落 None, cancel 算出的 job_key 会与 stream 不一致 → 取消失效。
        if key not in p:
            return default
        v = p.get(key, [default])[0]
        return float(v) if v else None
    job_key = _make_job_key(
        _get("strategy_id"),
        _get("symbols") or None,
        _get("start") or None,
        _get("end") or None,
        _get("matching", "open_t+1"),
        _get("entry_fill") or None,
        _get("exit_fill") or None,
        float(_get("fees_pct", "0.0002")),
        float(_get("slippage_bps", "5")),
        int(_get("max_positions", "10")),
        float(_get("max_exposure_pct", "1")),
        float(_get("initial_capital", "1000000")),
        _get("position_sizing", "equal"),
        _get("params") or None,
        _get("overrides") or None,
        _get("mode", "position"),
        int(_get("holding_days", "5")),
        commission_pct=_get_cost_float("commission_pct", 0.00025),
        stamp_tax_pct=_get_cost_float("stamp_tax_pct", 0.0005),
        asset_type=_get("asset_type", "stock"),
        minute_fill=_get("minute_fill").lower() in {"1", "true", "yes", "on"},
        regime_filter=_get("regime_filter") or None,
        volume_limit=_checked_volume_limit(_get_opt_float("volume_limit")),
        benchmark_symbol=_checked_benchmark(_get("benchmark_symbol") or None),
        overlay_children=_get("overlay_children") or None,
        merge_mode=_get("merge_mode", "intersect"),
        min_confirm=int(_get("min_confirm", "0") or 0),
    )
    # 持锁读任务表: 与 _cleanup_stale_jobs 的 pop、stream 的写入互斥
    with _jobs_lock:
        job = _running_jobs.get(job_key)
    if job and not job.done:
        job.cancel_event.set()
        return {"ok": True}
    return {"ok": False, "message": "任务不存在或已完成"}


# ══════════════════════════════════════════════════════════════
# 参数网格优化器 — 复用 _BacktestJob SSE 框架 (多组参数并行回测 + 排序)
# ══════════════════════════════════════════════════════════════

# 透传给每组回测的 StrategyBacktestConfig 字段 (作为 backtest_kwargs)。
_OPT_BT_FIELDS = [
    "matching", "fees_pct", "commission_pct", "stamp_tax_pct", "slippage_bps",
    "max_positions", "max_exposure_pct", "initial_capital", "position_sizing",
    "mode", "holding_days",
]


def _make_opt_job_key(
    strategy_id,
    symbols,
    start,
    end,
    param_grid,
    objective,
    direction,
    bt_sig,
    params=None,
    overrides=None,
    matrix_cache_max_mb=512,
) -> str:
    raw = (
        f"OPT|{strategy_id}|{symbols}|{start}|{end}|{param_grid}|{objective}|"
        f"{direction}|{bt_sig}|{params}|{overrides}|cache={matrix_cache_max_mb}"
    )
    return hashlib.md5(raw.encode()).hexdigest()[:12]


def _opt_backtest_kwargs(
    matching, fees_pct, commission_pct, stamp_tax_pct, slippage_bps,
    max_positions, max_exposure_pct, initial_capital, position_sizing, mode, holding_days,
) -> dict:
    return {
        "matching": matching,
        "fees_pct": fees_pct,
        "commission_pct": commission_pct,
        "stamp_tax_pct": stamp_tax_pct,
        "slippage_bps": slippage_bps,
        "max_positions": int(max_positions),
        "max_exposure_pct": float(max_exposure_pct),
        "initial_capital": float(initial_capital),
        "position_sizing": position_sizing,
        "mode": mode,
        "holding_days": int(holding_days),
    }


@router.get("/optimize/stream")
async def optimize_stream(
    request: Request,
    strategy_id: str,
    param_grid: str,                 # JSON: {param_id: [values] | {min,max,step}}
    objective: str = "sortino",
    direction: str | None = None,
    max_workers: int = 4,
    matrix_cache_max_mb: int = 512,
    params: str | None = None,       # JSON: 未扫描参数固定为用户当前值 (base_params)
    overrides: str | None = None,    # JSON: 策略当前的 basic_filter/signals/风控等覆盖
    symbols: str | None = None,
    start: str | None = None,
    end: str | None = None,
    matching: str = "open_t+1",
    fees_pct: float = 0.0002,
    # 20261103gfee 方案 A 默认三元组, 与 StrategyBacktestRequest / MatcherConfig 一致:
    # 万2.5 + 印花万5(仅卖出) + 滑5 → 买7.5/卖12.5/来回20bp。默认撮合 20bp ≠ 闸锚 18.2bp。
    commission_pct: float | None = 0.00025,
    stamp_tax_pct: float | None = 0.0005,
    slippage_bps: float = 5.0,
    max_positions: int = 10,
    max_exposure_pct: float = 1.0,
    initial_capital: float = 1_000_000.0,
    position_sizing: str = "equal",
    mode: str = "position",
    holding_days: int = 5,
):
    """SSE 流式参数优化: 并行跑各参数组回测, 按 objective 排序。

    事件类型:
      - progress: {type: "optimizer_progress", done, total, best_score}
      - done: {result} (含 best_params / results 排名)
      - error: {message}
    """
    from app.backtest.optimizer import OptimizeConfig
    from app.backtest.worker import make_worker_task, run_worker_task

    try:
        end_date = date.fromisoformat(end) if end else cn_today()
        start_date = date.fromisoformat(start) if start else None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"日期格式错误: {e}") from e
    if start_date is None:
        earliest = request.app.state.repo.earliest_daily_date()
        start_date = earliest or (end_date - timedelta(days=FACTOR_DEFAULT_DAYS))

    guard_violated = False
    if settings.backtest_range_guard and (end_date - start_date).days + 1 > BACKTEST_MAX_SERVER_DAYS:
        guard_violated = True

    # 空串归一为 None, 与 cancel 侧 `_get("direction") or None` 口径一致, 避免 job_key 失配。
    direction = direction or None
    bt_kwargs = _opt_backtest_kwargs(
        matching, fees_pct, commission_pct, stamp_tax_pct, slippage_bps,
        max_positions, max_exposure_pct, initial_capital, position_sizing, mode, holding_days,
    )
    bt_sig = "|".join(f"{k}={bt_kwargs[k]}" for k in _OPT_BT_FIELDS)
    job_key = _make_opt_job_key(
        strategy_id,
        symbols,
        start,
        end,
        param_grid,
        objective,
        direction,
        bt_sig,
        params,
        overrides,
        matrix_cache_max_mb,
    )

    _cleanup_stale_jobs()
    with _jobs_lock:
        job = _running_jobs.get(job_key)
        if job is None:
            job = _BacktestJob(job_key)
            _running_jobs[job_key] = job
            is_new = True
        else:
            is_new = False

    async def event_generator():
        # 首个事件回吐 job_key, 前端存下供 cancel 直接引用 (消除两侧重算契约)。
        yield f"event: job\ndata: {json.dumps({'key': job_key}, ensure_ascii=False)}\n\n"

        if guard_violated:
            yield f"event: error\ndata: {json.dumps({'message': BACKTEST_SERVER_GUARD_MESSAGE}, ensure_ascii=False)}\n\n"
            return

        if is_new and not job.done:
            try:
                grid = json.loads(param_grid)
            except (json.JSONDecodeError, TypeError):
                grid = None
            # grid 必须是非空 dict; null/[]/"" 等合法 JSON 但结构错误也在此拦下,
            # 否则会跳过线程启动却不置 done -> event_generator 永久空转、job 挂死。
            if not isinstance(grid, dict) or not grid:
                _finish_job(job, error="param_grid 必须是非空的参数网格对象")
                grid = None

            if grid is not None:
                # 未扫描参数固定为用户当前值 (base_params); overrides 让策略的 basic_filter/
                # 信号/风控按用户当前配置参与, 保证优化的就是用户实际回测的策略。
                try:
                    base_params = json.loads(params) if params else {}
                except (json.JSONDecodeError, TypeError):
                    # 静默降级会让"用户配置丢失"变成无声 bug: 至少 warn 供诊断 (前端应传合法 JSON)。
                    logger.warning("optimize: params JSON 解析失败, 降级为空 params: %r", params)
                    base_params = {}
                try:
                    ov = json.loads(overrides) if overrides else None
                except (json.JSONDecodeError, TypeError):
                    logger.warning("optimize: overrides JSON 解析失败, 降级为 None: %r", overrides)
                    ov = None
                ocfg = OptimizeConfig(
                    strategy_id=strategy_id,
                    symbols=[s.strip() for s in symbols.split(",") if s.strip()] if symbols else None,
                    start=start_date,
                    end=end_date,
                    param_grid=grid,
                    objective=objective,
                    direction=direction,
                    max_workers=int(max_workers),
                    matrix_cache_max_mb=int(matrix_cache_max_mb),
                    base_params=base_params if isinstance(base_params, dict) else {},
                    overrides=ov if isinstance(ov, dict) else None,
                    backtest_kwargs=bt_kwargs,
                )

                def _run_opt():
                    from app.services.heavy_job_limiter import (
                        HeavyJobCancelledError,
                        shared_heavy_job_limiter,
                    )

                    try:
                        with shared_heavy_job_limiter.slot(
                            "normal",
                            cancel_event=job.cancel_event,
                        ):
                            task = make_worker_task("optimize", settings.data_dir, ocfg)
                            result = run_worker_task(
                                task,
                                lambda d: job.progress.append(d),
                                job.cancel_event,
                            )
                        _finish_job(job, result=result)
                    except HeavyJobCancelledError:
                        _finish_job(job, error="优化已取消")
                    except Exception as e:
                        _finish_job(job, error=str(e))

                threading.Thread(target=_run_opt, daemon=True).start()

        cursor = 0
        tick = 0
        try:
            while True:
                if job.done:
                    if job.error:
                        yield f"event: error\ndata: {json.dumps({'message': job.error}, ensure_ascii=False)}\n\n"
                    elif job.cancel_event.is_set():
                        # 取消时优化器把每组记为 cancelled 并正常返回, 需在此分流为取消提示而非"完成"。
                        yield f"event: error\ndata: {json.dumps({'message': '优化已取消'}, ensure_ascii=False)}\n\n"
                    elif job.result is not None:
                        yield f"event: done\ndata: {json.dumps(json_safe(job.result), ensure_ascii=False, default=str)}\n\n"
                    return
                tick += 1
                if tick % 4 == 0 and await request.is_disconnected():
                    break
                while cursor < len(job.progress):
                    msg = job.progress[cursor]
                    cursor += 1
                    yield f"event: progress\ndata: {json.dumps(msg, ensure_ascii=False, default=str)}\n\n"
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            raise

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.post("/optimize/cancel")
async def optimize_cancel(request: Request):
    """取消优化任务 — 前端传 stream 首事件回吐的 job_key, 后端直接查表。

    不再让 cancel 侧重算 job_key: 两侧重算必须逐字段一致的脆弱契约(PR3 C1 / direction
    空串失配都源于此)在此彻底消除。stream 首个 SSE 事件把后端算出的 key 回吐给前端,
    cancel 原样传回即可。
    """
    body = await request.json()
    job_key = body.get("job_key", "")
    job = _running_jobs.get(job_key)
    if job and not job.done:
        job.cancel_event.set()
        return {"ok": True}
    return {"ok": False, "message": "任务不存在或已完成"}


# ══════════════════════════════════════════════════════════════
# Walk-forward 优化 — 每折训练区间优化 + 测试区间 OOS 验证 (复用优化器 + job_key 回吐)
# ══════════════════════════════════════════════════════════════

def _make_wf_job_key(
    strategy_id,
    symbols,
    start,
    end,
    param_grid,
    objective,
    direction,
    windows,
    bt_sig,
    params=None,
    overrides=None,
    matrix_cache_max_mb=512,
) -> str:
    raw = (
        f"WF|{strategy_id}|{symbols}|{start}|{end}|{param_grid}|{objective}|"
        f"{direction}|{windows}|{bt_sig}|{params}|{overrides}|cache={matrix_cache_max_mb}"
    )
    return hashlib.md5(raw.encode()).hexdigest()[:12]


@router.get("/walkforward/stream")
async def walkforward_stream(
    request: Request,
    strategy_id: str,
    param_grid: str,
    objective: str = "sortino",
    direction: str | None = None,
    train_days: int = 252,
    test_days: int = 63,
    step_days: int = 63,
    max_workers: int = 4,
    matrix_cache_max_mb: int = 512,
    params: str | None = None,       # JSON: 未扫描参数固定为用户当前值 (base_params)
    overrides: str | None = None,    # JSON: 策略当前的 basic_filter/signals/风控等覆盖
    symbols: str | None = None,
    start: str | None = None,
    end: str | None = None,
    matching: str = "open_t+1",
    fees_pct: float = 0.0002,
    # 20261103gfee 方案 A 默认三元组, 与 StrategyBacktestRequest / MatcherConfig 一致:
    # 万2.5 + 印花万5(仅卖出) + 滑5 → 买7.5/卖12.5/来回20bp。默认撮合 20bp ≠ 闸锚 18.2bp。
    commission_pct: float | None = 0.00025,
    stamp_tax_pct: float | None = 0.0005,
    slippage_bps: float = 5.0,
    max_positions: int = 10,
    max_exposure_pct: float = 1.0,
    initial_capital: float = 1_000_000.0,
    position_sizing: str = "equal",
    mode: str = "position",
    holding_days: int = 5,
):
    """SSE 流式 walk-forward: 每折训练区间网格优化 -> 测试区间 OOS 回测。

    事件: job {key} / progress {type:walkforward_progress,done,total,fold} / done {result} / error {message}
    """
    from app.backtest.walkforward import WalkForwardConfig
    from app.backtest.worker import make_worker_task, run_worker_task

    direction = direction or None

    try:
        end_date = date.fromisoformat(end) if end else cn_today()
        start_date = date.fromisoformat(start) if start else None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"日期格式错误: {e}") from e
    if start_date is None:
        earliest = request.app.state.repo.earliest_daily_date()
        start_date = earliest or (end_date - timedelta(days=STRATEGY_DEFAULT_DAYS))

    bt_kwargs = _opt_backtest_kwargs(
        matching, fees_pct, commission_pct, stamp_tax_pct, slippage_bps,
        max_positions, max_exposure_pct, initial_capital, position_sizing, mode, holding_days,
    )
    bt_sig = "|".join(f"{k}={bt_kwargs[k]}" for k in _OPT_BT_FIELDS)
    windows = f"{train_days}/{test_days}/{step_days}"
    job_key = _make_wf_job_key(
        strategy_id,
        symbols,
        start,
        end,
        param_grid,
        objective,
        direction,
        windows,
        bt_sig,
        params,
        overrides,
        matrix_cache_max_mb,
    )

    # guard 作用于单折窗口 (每折训练/测试各是一次回测), 而非总区间 —— WF 总区间可长达数年,
    # 按总区间拦会误杀; 真正的 OOM 风险在单折窗口过大。
    wf_guard_violated = (
        settings.backtest_range_guard
        and max(int(train_days), int(test_days)) > BACKTEST_MAX_SERVER_DAYS
    )

    _cleanup_stale_jobs()
    with _jobs_lock:
        job = _running_jobs.get(job_key)
        if job is None:
            job = _BacktestJob(job_key)
            _running_jobs[job_key] = job
            is_new = True
        else:
            is_new = False

    async def event_generator():
        yield f"event: job\ndata: {json.dumps({'key': job_key}, ensure_ascii=False)}\n\n"

        if wf_guard_violated:
            msg = f"单折窗口最多 {BACKTEST_MAX_SERVER_DAYS} 天 (当前 train/test 更大), 请减小训练/测试窗口或在更大内存环境运行。"
            yield f"event: error\ndata: {json.dumps({'message': msg}, ensure_ascii=False)}\n\n"
            return

        if is_new and not job.done:
            try:
                grid = json.loads(param_grid)
            except (json.JSONDecodeError, TypeError):
                grid = None
            if not isinstance(grid, dict) or not grid:
                job.error = "param_grid 必须是非空的参数网格对象"
                job.done = True
                job.finish_ts = time.time()
                grid = None

            if grid is not None:
                try:
                    base_params = json.loads(params) if params else {}
                except (json.JSONDecodeError, TypeError):
                    # 静默降级会让"用户配置丢失"变成无声 bug: 至少 warn 供诊断 (前端应传合法 JSON)。
                    logger.warning("walkforward: params JSON 解析失败, 降级为空 params: %r", params)
                    base_params = {}
                try:
                    ov = json.loads(overrides) if overrides else None
                except (json.JSONDecodeError, TypeError):
                    logger.warning("walkforward: overrides JSON 解析失败, 降级为 None: %r", overrides)
                    ov = None
                wf_cfg = WalkForwardConfig(
                    strategy_id=strategy_id,
                    symbols=[s.strip() for s in symbols.split(",") if s.strip()] if symbols else None,
                    start=start_date,
                    end=end_date,
                    param_grid=grid,
                    objective=objective,
                    direction=direction,
                    train_days=int(train_days),
                    test_days=int(test_days),
                    step_days=int(step_days),
                    max_workers=int(max_workers),
                    base_params=base_params if isinstance(base_params, dict) else {},
                    overrides=ov if isinstance(ov, dict) else None,
                    backtest_kwargs=bt_kwargs,
                    matrix_cache_max_mb=int(matrix_cache_max_mb),
                )

                def _run_wf():
                    from app.services.heavy_job_limiter import (
                        HeavyJobCancelledError,
                        shared_heavy_job_limiter,
                    )

                    try:
                        with shared_heavy_job_limiter.slot(
                            "normal",
                            cancel_event=job.cancel_event,
                        ):
                            task = make_worker_task("walkforward", settings.data_dir, wf_cfg)
                            result = run_worker_task(
                                task,
                                lambda d: job.progress.append(d),
                                job.cancel_event,
                            )
                        _finish_job(job, result=result)
                    except HeavyJobCancelledError:
                        _finish_job(job, error="walk-forward 已取消")
                    except Exception as e:
                        _finish_job(job, error=str(e))

                threading.Thread(target=_run_wf, daemon=True).start()

        cursor = 0
        tick = 0
        try:
            while True:
                if job.done:
                    if job.error:
                        yield f"event: error\ndata: {json.dumps({'message': job.error}, ensure_ascii=False)}\n\n"
                    elif job.cancel_event.is_set():
                        yield f"event: error\ndata: {json.dumps({'message': 'walk-forward 已取消'}, ensure_ascii=False)}\n\n"
                    elif job.result is not None:
                        yield f"event: done\ndata: {json.dumps(json_safe(job.result), ensure_ascii=False, default=str)}\n\n"
                    return
                tick += 1
                if tick % 4 == 0 and await request.is_disconnected():
                    break
                while cursor < len(job.progress):
                    msg = job.progress[cursor]
                    cursor += 1
                    yield f"event: progress\ndata: {json.dumps(msg, ensure_ascii=False, default=str)}\n\n"
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            raise

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.post("/walkforward/cancel")
async def walkforward_cancel(request: Request):
    """取消 walk-forward 任务 — 传 stream 首事件回吐的 job_key。"""
    body = await request.json()
    job_key = body.get("job_key", "")
    job = _running_jobs.get(job_key)
    if job and not job.done:
        job.cancel_event.set()
        return {"ok": True}
    return {"ok": False, "message": "任务不存在或已完成"}
