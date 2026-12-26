"""把 TSP 个股上下文和价位登记接进 DSA。

DSA 进程启动时由 dsa_bootstrap 调用 install()。不改 vendor 文件。
令牌或网络失败只记日志，分析照常进行。
"""
from __future__ import annotations

import logging
import math
import os
import re
import unicodedata
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger("tsp.dsa.analysis_bridge")

CN = timezone(timedelta(hours=8))
_CONTEXT_PATH = "/api/dsa/stock-context"
_SNIPER_PATH = "/api/dsa/sniper-lines"
_ALLOWED_HOSTS = {"localhost", "127.0.0.1", "::1", "host.docker.internal", "app", "tsp"}
_LEVEL_KEYS = ("ideal_buy", "stop_loss", "take_profit")
_ALL_SNIPER_KEYS = ("ideal_buy", "secondary_buy", "stop_loss", "take_profit")
_MAX_BLOCK = 2000
_CONTEXT_TIMEOUT = 3

_PLACEHOLDER_STRINGS = frozenset({"", "-", "—", "--", "无", "n/a", "na", "null", "none"})
_NON_FINITE_OR_BOOL_TOKENS = frozenset({"nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity", "true", "false"})
_UNICODE_MINUS_TRANSLATION = str.maketrans({
    "\u2212": "-",  # Unicode minus sign −
    "\u2013": "-",  # en dash –
    "\uff0d": "-",  # fullwidth hyphen-minus －
})
_EXACT_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?$")
_AMBIGUOUS_NUMBER_RE = re.compile(
    r"(?:\d_\d|\d+\.\d+\.\d+)"
)
_SPACED_MINUS_BEFORE_NUM_RE = re.compile(r"(?<![0-9A-Za-z_.])-\s+(?=\d|\.\d)")
_THOUSANDS_COMMA_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
_NUMBER_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.+-])([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?)")
_SCALE_SUFFIX_RE = re.compile(r"^(?:[万亿千百]|[kmbwKMBW](?![A-Za-z]))")
_TRUTHY_STRINGS = frozenset({"true", "1", "yes"})
_NON_BUY_ACTION_VALUES = frozenset(
    {"sell", "reduce", "avoid", "wait", "watch", "hold", "alert", "cash", "strong_sell", "trim", "exit", "clear"}
)
_HARD_NON_BUY_ADVICE_ZH = (
    "卖出",
    "减仓",
    "减持",
    "清仓",
    "空仓",
    "回避",
    "建议离场",
    "暂不买入",
    "不建议买入",
    "不宜买入",
    "不应买入",
    "禁止买入",
    "不要买入",
    "避免买入",
    "别买",
    "勿买",
    "先不买",
)
_HARD_EXIT_ADVICE_ZH_RE = re.compile(r"(?<!止损)离场")
_NEGATED_BUY_ADVICE_ZH_RE = re.compile(
    r"(?:(?:暂不|不建议|不宜|不应|禁止|不要|避免|别|勿|先不|切忌|切勿)[^，,。；;！!？?\r\n]{0,12}(?:买入|加仓|建仓|增持|买)|(?<!买)不买(?:入)?)"
)
_CHASE_CAUTION_ZH_RE = re.compile(
    r"(?:暂不|不建议|不宜|不应|禁止|不要|避免|别|勿|先不|切忌|切勿)[^，,。；;！!？?\r\n]{0,8}(?:追高|追涨)"
)
_PASSIVE_ADVICE_ZH = ("观望", "等待", "持有")
_BUY_ADVICE_ZH = ("买入", "加仓", "建仓", "增持", "逢低买")
_HARD_NON_BUY_ADVICE_EN_RE = re.compile(
    r"(?<![a-z0-9_])("
    r"do\s+not\s+buy|don['’]t\s+buy|not\s+(?:recommended|advised|suggested)\s+to\s+buy|"
    r"avoid\s+buy(?:ing)?|never\s+buy|no\s+buy|"
    r"strong\s+sell|sell|reduce|trim|avoid"
    r")(?![a-z0-9_])",
    re.IGNORECASE,
)
_PASSIVE_ADVICE_EN_RE = re.compile(r"(?<![a-z0-9_])(?:wait|hold|watch)(?![a-z0-9_])", re.IGNORECASE)
_BUY_ADVICE_EN_RE = re.compile(r"(?<![a-z0-9_])(?:strong\s+buy|buy|add|accumulate)(?![a-z0-9_])", re.IGNORECASE)


def feed_base_url() -> str:
    raw = (os.environ.get("TSP_NEWS_BASE_URL") or "http://127.0.0.1:3018").strip().rstrip("/")
    return raw


def feed_token() -> str:
    return (os.environ.get("NEWS_DSA_FEED_TOKEN") or "").strip()


def _allowed(url: str, path: str) -> bool:
    parsed = urlparse(url)
    if (parsed.path or "").rstrip("/") != path:
        return False
    host = (parsed.hostname or "").lower()
    allowed = set(_ALLOWED_HOSTS)
    extra = urlparse(feed_base_url()).hostname
    if extra:
        allowed.add(extra.lower())
    return host in allowed


def context_url() -> str:
    return f"{feed_base_url()}{_CONTEXT_PATH}"


def sniper_url() -> str:
    return f"{feed_base_url()}{_SNIPER_PATH}"


def merge_news(existing: str | None, block: str | None) -> str | None:
    text = (block or "").strip()
    if not text:
        return existing
    if len(text) > _MAX_BLOCK:
        text = text[: _MAX_BLOCK - 1].rstrip() + "…"
    if existing and text in existing:
        return existing
    if existing:
        return f"{text}\n\n{existing}"
    return text


def sniper_payload(result: Any, *, query_id: str = "", history_id: int = 0) -> dict | None:
    if result is None or getattr(result, "success", True) is False:
        return None
    points = _sniper_points(result)
    validation = validate_sniper_levels(points, source=result)
    levels = validation["levels"]
    if validation["inverted"]:
        logger.warning(
            "拒收倒挂狙击价位 %s：%s",
            str(getattr(result, "code", "") or ""),
            ",".join(validation["rejected_reasons"]),
        )
        return None
    if not any(levels[key] is not None for key in _ALL_SNIPER_KEYS):
        if validation["rejected_reasons"]:
            logger.info(
                "跳过无有效价位的狙击登记 %s：%s",
                str(getattr(result, "code", "") or ""),
                ",".join(validation["rejected_reasons"]),
            )
        return None
    analysis_id = (
        str(history_id)
        if isinstance(history_id, int) and not isinstance(history_id, bool) and history_id > 0
        else str(query_id or "")
    )
    payload: dict[str, Any] = {
        "symbol": str(getattr(result, "code", "") or "")[:32],
        "name": str(getattr(result, "name", "") or "")[:40],
        "analysis_id": analysis_id[:64],
        "analyzed_at": datetime.now(CN).isoformat(timespec="seconds"),
        "ideal_buy": levels["ideal_buy"],
        "stop_loss": levels["stop_loss"],
        "take_profit": levels["take_profit"],
    }
    if levels["secondary_buy"] is not None:
        payload["secondary_buy"] = levels["secondary_buy"]
    if validation["rejected_reasons"]:
        payload["rejected_reasons"] = list(validation["rejected_reasons"])
    return payload


def fetch_context_text(symbol: str, *, getter=None) -> str:
    payload = getter(symbol) if getter is not None else _get_json(context_url(), {"symbol": symbol})
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("text") or "")


def post_sniper(body: dict, *, poster=None) -> None:
    if poster is not None:
        poster(body)
        return
    _post_json(sniper_url(), body)


def wrap_context_loader(original, fetch):
    def wrapped(self, *, code, stock_name, market, limit=6):
        base = original(self, code=code, stock_name=stock_name, market=market, limit=limit)
        try:
            block = fetch(code)
        except Exception:  # noqa: BLE001 — 上下文失败不能挡住分析
            logger.warning("读取 TSP 个股上下文失败 %s", code, exc_info=True)
            return base
        return merge_news(base, block)

    wrapped._tsp_stock_context = True  # type: ignore[attr-defined]
    return wrapped


def wrap_history_save(original, post):
    def wrapped(self, result, query_id, report_type, news_content, context_snapshot=None, save_snapshot=True):
        saved = original(
            self,
            result,
            query_id,
            report_type,
            news_content,
            context_snapshot=context_snapshot,
            save_snapshot=save_snapshot,
        )
        try:
            history_id = saved if isinstance(saved, int) and not isinstance(saved, bool) else 0
            body = sniper_payload(result, query_id=str(query_id or ""), history_id=history_id)
            if body:
                post(body)
        except Exception:  # noqa: BLE001 — 登记失败不能挡住分析保存
            logger.warning("登记 DSA 价位失败", exc_info=True)
        return saved

    wrapped._tsp_sniper = True  # type: ignore[attr-defined]
    return wrapped


def install() -> None:
    if not feed_token():
        logger.info("未配置 NEWS_DSA_FEED_TOKEN，DSA 不注入个股上下文")
        return
    try:
        import src.core.pipeline as pipeline
        import src.storage as storage
    except ImportError:
        logger.info("当前不是 DSA 进程，跳过个股上下文")
        return
    pipeline_cls = getattr(pipeline, "StockAnalysisPipeline", None)
    history_cls = getattr(storage, "DatabaseManager", None)
    if pipeline_cls is None or history_cls is None:
        logger.info("DSA 分析入口不完整，跳过个股上下文")
        return
    current = pipeline_cls._load_persisted_intelligence_context
    if not getattr(current, "_tsp_stock_context", False):
        pipeline_cls._load_persisted_intelligence_context = wrap_context_loader(current, fetch_context_text)
    saver = history_cls.save_analysis_history
    if not getattr(saver, "_tsp_sniper", False):
        history_cls.save_analysis_history = wrap_history_save(saver, post_sniper)
    logger.info("已安装个股上下文与价位登记：%s", feed_base_url())


def _sniper_points(result: Any) -> dict:
    getter = getattr(result, "get_sniper_points", None)
    if callable(getter):
        raw = getter() or {}
        if isinstance(raw, Mapping) and _has_any_supplied_point(raw):
            return dict(raw)
    dashboard = getattr(result, "dashboard", None)
    if isinstance(dashboard, Mapping):
        battle = dashboard.get("battle_plan")
        if isinstance(battle, Mapping) and isinstance(battle.get("sniper_points"), Mapping):
            return dict(battle["sniper_points"])
    return {}


def _has_any_supplied_point(points: Mapping[str, Any]) -> bool:
    return any(not is_placeholder_value(points.get(key)) for key in _ALL_SNIPER_KEYS)


def _has_price(points: Mapping[str, Any]) -> bool:
    return any(parse_positive_price(points.get(key)) is not None for key in _ALL_SNIPER_KEYS)


def is_placeholder_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _PLACEHOLDER_STRINGS
    return False


def is_positive_finite(value: Any) -> bool:
    """严格判定正有限实数：显式拒收 bool / NaN / Inf / 非正数。"""
    if isinstance(value, bool) or value is None:
        return False
    if not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return math.isfinite(number) and number > 0


def validate_positive_finite(value: Any, *, field_name: str = "value") -> float:
    """校验告警/价位数值阈值：严禁 bool、NaN、Inf、非正数或不可解析文本。"""
    if isinstance(value, bool):
        raise ValueError(f"invalid {field_name}: bool is not allowed")
    if value is None:
        raise ValueError(f"invalid {field_name}: None")
    if isinstance(value, str):
        text = value.strip()
        if not text or text.lower() in _NON_FINITE_OR_BOOL_TOKENS:
            raise ValueError(f"invalid {field_name}: {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid {field_name}: {value!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field_name} must be finite")
    if number <= 0:
        raise ValueError(f"{field_name} must be > 0")
    return number


def parse_positive_price(value: Any, *, round_digits: int | None = None) -> float | None:
    """严格解析正有限价格，拒收 bool / NaN / Inf / <=0 / Unicode或带空格负数 / 歧义串（1_000, 3.2万, 12.5.6）/ 纯百分比。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:
            return None
        if math.isfinite(number) and number > 0:
            return round(number, round_digits) if round_digits is not None else number
        return None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or raw.lower() in _PLACEHOLDER_STRINGS or raw.lower() in _NON_FINITE_OR_BOOL_TOKENS:
        return None
    normalized = unicodedata.normalize("NFKC", raw).translate(_UNICODE_MINUS_TRANSLATION).strip()
    if not normalized or normalized.lower() in _PLACEHOLDER_STRINGS or normalized.lower() in _NON_FINITE_OR_BOOL_TOKENS:
        return None
    if _AMBIGUOUS_NUMBER_RE.search(normalized):
        return None
    cleaned = (
        normalized.replace("元", "")
        .replace("¥", "")
        .replace("￥", "")
        .replace("$", "")
        .strip()
    )
    cleaned = _THOUSANDS_COMMA_RE.sub("", cleaned)
    cleaned = _SPACED_MINUS_BEFORE_NUM_RE.sub("-", cleaned)
    lowered = cleaned.lower()
    if not cleaned or lowered in _PLACEHOLDER_STRINGS or lowered in _NON_FINITE_OR_BOOL_TOKENS:
        return None
    if _EXACT_NUMBER_RE.fullmatch(cleaned):
        try:
            number = float(cleaned)
        except (ValueError, OverflowError):
            return None
        if math.isfinite(number) and number > 0:
            return round(number, round_digits) if round_digits is not None else number
        return None
    if re.search(r"(?<![A-Za-z0-9_])(?:nan|inf|infinity)(?![A-Za-z0-9_])", lowered):
        return None
    for match in _NUMBER_TOKEN_RE.finditer(cleaned):
        start, end = match.span(1)
        if start >= 2 and cleaned[start - 2 : start].upper() == "MA":
            continue
        trailing_raw = cleaned[end:]
        if trailing_raw.startswith(("_", ".")):
            return None
        trailing = trailing_raw.lstrip()
        if trailing.startswith(("%", "％")):
            continue
        if _SCALE_SUFFIX_RE.match(trailing):
            return None
        try:
            number = float(match.group(1))
        except (ValueError, OverflowError):
            return None
        if math.isfinite(number) and number > 0:
            return round(number, round_digits) if round_digits is not None else number
        return None
    return None


def _parse_price(value: Any) -> float | None:
    return parse_positive_price(value)


def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY_STRINGS
    return False


def _classify_non_buy_text(text: str) -> bool:
    cleaned = text.strip()
    if not cleaned:
        return False
    if any(marker in cleaned for marker in _HARD_NON_BUY_ADVICE_ZH):
        return True
    if _HARD_EXIT_ADVICE_ZH_RE.search(cleaned):
        return True
    if _NEGATED_BUY_ADVICE_ZH_RE.search(cleaned):
        return True
    if _HARD_NON_BUY_ADVICE_EN_RE.search(cleaned):
        return True
    has_buy_zh = any(marker in cleaned for marker in _BUY_ADVICE_ZH)
    has_buy_en = bool(_BUY_ADVICE_EN_RE.search(cleaned))
    if not has_buy_zh and _CHASE_CAUTION_ZH_RE.search(cleaned):
        return True
    if not has_buy_zh and any(marker in cleaned for marker in _PASSIVE_ADVICE_ZH):
        return True
    if not has_buy_en and not has_buy_zh and _PASSIVE_ADVICE_EN_RE.search(cleaned):
        return True
    return False


def _extract_attr_or_key(source: Any, key: str) -> Any:
    if isinstance(source, Mapping):
        return source.get(key)
    return getattr(source, key, None)


def _collect_guardrail_sources(source: Any) -> tuple[Any, ...]:
    if source is None:
        return ()
    layers: list[Any] = [source]
    dashboard = _extract_attr_or_key(source, "dashboard")
    if isinstance(dashboard, Mapping):
        layers.append(dashboard)
        for subkey in ("risk_control", "guardrail", "daily_market_context_guardrail", "core_conclusion"):
            sub = dashboard.get(subkey)
            if isinstance(sub, Mapping):
                layers.append(sub)
    for subkey in ("risk_control", "guardrail", "daily_market_context_guardrail"):
        sub = _extract_attr_or_key(source, subkey)
        if isinstance(sub, Mapping):
            layers.append(sub)
    return tuple(layers)


def detect_non_buy_or_downgraded(source: Any) -> tuple[bool, str | None]:
    """检测显式风控否决、护栏降档或非买/观望动作，避免产生矛盾买入告警。

    对不携带动作/风控元数据的合法旧输出返回 ``(False, None)``，保持 100% 向后兼容。
    """
    if source is None:
        return False, None
    layers = _collect_guardrail_sources(source)

    for layer in layers:
        veto = _extract_attr_or_key(layer, "risk_veto")
        if isinstance(veto, Mapping) and _is_truthy_flag(veto.get("veto")):
            return True, "risk_veto"
        if _is_truthy_flag(veto):
            return True, "risk_veto"
        trigger = str(_extract_attr_or_key(layer, "trigger") or "").strip().lower()
        if trigger == "risk_veto":
            return True, "risk_veto"
        if trigger == "risk_downgrade":
            return True, "risk_downgrade"
        for flag in ("risk_downgraded", "guardrail_downgraded", "buy_softened"):
            if _is_truthy_flag(_extract_attr_or_key(layer, flag)):
                return True, "risk_downgrade"
        adjustments = _extract_attr_or_key(layer, "adjustments")
        if isinstance(adjustments, (list, tuple, set)):
            lowered_adj = {str(item).strip().lower() for item in adjustments}
            if any("buy_softened" in item or "downgrade" in item for item in lowered_adj):
                return True, "risk_downgrade"

    for layer in layers:
        for field in ("action", "decision_type"):
            raw_action = _extract_attr_or_key(layer, field)
            if not isinstance(raw_action, str):
                continue
            cleaned = raw_action.strip()
            if not cleaned:
                continue
            token = cleaned.lower().replace("-", "_").replace(" ", "_")
            if token in _NON_BUY_ACTION_VALUES:
                return True, f"non_buy_action:{token}"
            if _classify_non_buy_text(cleaned):
                return True, f"non_buy_action:{cleaned}"

    for layer in layers:
        advice = _extract_attr_or_key(layer, "operation_advice")
        if not isinstance(advice, str) or not advice.strip():
            continue
        if _classify_non_buy_text(advice):
            return True, "non_buy_advice"

    return False, None


def validate_sniper_levels(
    raw_levels: Mapping[str, Any],
    *,
    source: Any = None,
) -> dict[str, Any]:
    """对狙击点位做严格数值校验、多头倒挂拦截与护栏动作一致性校验。

    所有大小比较均在原始未截断浮点上执行，避免四舍五入导致的精度反转或误判。
    """
    parsed: dict[str, float | None] = {}
    rejected_reasons: list[str] = []

    for key in _ALL_SNIPER_KEYS:
        raw_val = raw_levels.get(key)
        price = parse_positive_price(raw_val, round_digits=None)
        parsed[key] = price
        if price is None and not is_placeholder_value(raw_val):
            rejected_reasons.append(f"invalid_price:{key}")

    ideal_buy = parsed["ideal_buy"]
    secondary_buy = parsed["secondary_buy"]
    stop_loss = parsed["stop_loss"]
    take_profit = parsed["take_profit"]

    inverted = False
    if stop_loss is not None and ideal_buy is not None and stop_loss >= ideal_buy:
        rejected_reasons.append("inverted:stop_loss>=ideal_buy")
        inverted = True
    if stop_loss is not None and secondary_buy is not None and stop_loss >= secondary_buy:
        rejected_reasons.append("inverted:stop_loss>=secondary_buy")
        inverted = True
    if secondary_buy is not None and ideal_buy is not None and secondary_buy > ideal_buy:
        rejected_reasons.append("inverted:secondary_buy>ideal_buy")
        inverted = True
    if take_profit is not None and ideal_buy is not None and take_profit <= ideal_buy:
        rejected_reasons.append("inverted:take_profit<=ideal_buy")
        inverted = True
    if take_profit is not None and secondary_buy is not None and take_profit <= secondary_buy:
        rejected_reasons.append("inverted:take_profit<=secondary_buy")
        inverted = True
    if take_profit is not None and stop_loss is not None and take_profit <= stop_loss:
        rejected_reasons.append("inverted:take_profit<=stop_loss")
        inverted = True

    guardrail_blocked = False
    check_target = source if source is not None else raw_levels
    blocked, block_reason = detect_non_buy_or_downgraded(check_target)
    if blocked and not inverted:
        if parsed["ideal_buy"] is not None or parsed["secondary_buy"] is not None:
            parsed["ideal_buy"] = None
            parsed["secondary_buy"] = None
            guardrail_blocked = True
            rejected_reasons.append(f"guardrail_suppressed_buy:{block_reason}")

    has_any = any(value is not None for value in parsed.values())
    return {
        "valid": (not inverted) and has_any,
        "inverted": inverted,
        "guardrail_blocked": guardrail_blocked,
        "non_buy_or_downgraded": blocked,
        "non_buy_reason": block_reason,
        "levels": parsed,
        "rejected_reasons": rejected_reasons,
    }


def _headers() -> dict:
    return {"X-News-Feed-Token": feed_token(), "User-Agent": "tsp-dsa-analysis/1.0"}


def _get_json(url: str, params: dict) -> dict:
    import requests

    if not feed_token() or not _allowed(url, _CONTEXT_PATH):
        return {}
    response = requests.get(url, params=params, headers=_headers(), timeout=_CONTEXT_TIMEOUT)
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else {}


def _post_json(url: str, body: dict) -> None:
    import requests

    if not feed_token() or not _allowed(url, _SNIPER_PATH):
        return
    response = requests.post(url, json=body, headers=_headers(), timeout=8)
    response.raise_for_status()
