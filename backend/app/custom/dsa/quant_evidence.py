"""TSP mechanical-backtest notes for DSA skill prompts.

The numbers live in ``quant_evidence.yaml`` next to this module. Rendering
never raises: a missing file, a bad type, or an unknown skill yields an empty
appendix so skill loading keeps working.

时效（P-qe）
------------
证据是**有保质期**的。这里加三道闸，任何一道不过就**不注入**：

1. ``_meta.as_of``：证据窗锚定日；缺了按 ``updated`` 兜底，两者都缺即视为
   无法判断时效 → 视为过期（fail-closed，宁可少注一条也不注入陈货）。
2. 过期：显式 ``expires_on`` 优先（设了它就只按 ``expires_on`` 判过期），但相对
   ``as_of`` 有 ``MAX_EXPLICIT_EXPIRY_DAYS``（默认 180 日历日）硬上限 —— 超过上限的
   ``expires_on`` 会被 clamp 到上限并打 warning，仍按 ``age_exceeded`` fail-closed，
   防止写死 2099 绕过门禁。没设 ``expires_on`` 时 ``as_of`` 距今超过 ``EXPIRY_DAYS``
   （默认 90 日历日）→ ``expired=True``；``render_skill_appendix`` 返回空串并计数。
   距过期不超过 ``EXPIRY_WARN_DAYS``（默认 14 天）时 ``freshness`` 返回
   ``expiring_soon=True`` 并按天打 warning 日志。「今天」一律取北京时间
   （``cn_now().date()``），不用服务器本地时区，避免 UTC 机器跨零点差一天。
3. 样本门槛：该 skill 的 ``sample_sizes`` **任一项** < ``MIN_SAMPLE_FOR_GUIDANCE``
   （默认 100）→ 该条 guidance 不注入，``summary`` 标 ``sample_below_threshold``。
   单条 59 笔的结论推不出「这类形态负期望」这种量级的判断。

环境标签（``_meta.env_label``）用来表达证据窗所处的行情环境。缺标签时
summary 会标 ``env_label_missing``，**不允许**把无标签的证据当「全环境适用」。

L5 表述歧义：yaml 文首「次日开盘建仓 / 信号日收盘清仓」与上游回测报告原文
是否一致**尚未定性**，``_meta.l5_entry_exit_status`` 记录该状态；未定性前
禁止当已核口径引用。

仅供研究，不构成投资建议；执行须人工确认。
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 项目统一北京时间（UTC+8，无夏令时）。后端进程内用 app.market_time.cn_now；
# DSA sidecar 以单文件 importlib 方式装载本模块、环境里没有 app 包，退化为同定义。
_CN_TZ = timezone(timedelta(hours=8))
try:
    from app.market_time import cn_now as _cn_now
except ImportError:  # pragma: no cover - sidecar 单文件装载路径
    def _cn_now() -> datetime:
        return datetime.now(_CN_TZ)

_OFF = {"", "off", "0", "false", "none"}
CAVEAT = (
    "TSP 是「机械执行」（打分选前 N 只 → 次日开盘买入 → 等权持有），"
    "DSA 是「主观精选」。负收益说明该形态在无差别执行下是负期望，"
    "是要跑赢的基准线，不是禁用令。"
)

# ===== 时效门禁（P-qe）=====
MIN_SAMPLE_FOR_GUIDANCE: int = 100
EXPIRY_DAYS: int = 90
EXPIRY_WARN_DAYS: int = 14
# 显式 expires_on 相对 as_of 的硬上限（日历日）。2026-10-08 + 180 天 = 2027-04-06，
# 正好覆盖本次显式延期；超过上限（如 2099-01-01）一律 clamp 到上限并打 warning。
MAX_EXPLICIT_EXPIRY_DAYS: int = 180
# 临期 warning 已记录的 (截止日, 今天)；按天去重，避免每次渲染/请求都刷日志。
_EXPIRY_WARNED: set[tuple[str, str]] = set()
# expires_on 超硬上限 warning 已记录的 (as_of, 配置的 expires_on)。
_CAP_WARNED: set[tuple[str, str]] = set()
ENV_LABEL_MISSING: str = ""
L5_STATUS_PINNED: str = "pinned"
L5_STATUS_UNPINNED: str = "未定性·勿引用"


def _parse_iso_date(raw: object) -> date | None:
    """``YYYY-MM-DD`` 或可被 ``fromisoformat`` 吃下的日期串；否则 ``None``。"""
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _period_end(period: object) -> date | None:
    """``"2026-07-08 ~ 2026-10-08"`` 的右端。"""
    text = str(period or "")
    if "~" not in text:
        return None
    return _parse_iso_date(text.rsplit("~", 1)[1].strip())


def resolve_as_of(meta: dict[str, Any]) -> date | None:
    """证据窗锚定日：``as_of`` → ``period`` 右端 → ``updated``。"""
    for key in ("as_of",):
        parsed = _parse_iso_date(meta.get(key))
        if parsed is not None:
            return parsed
    parsed = _period_end(meta.get("period"))
    if parsed is not None:
        return parsed
    return _parse_iso_date(meta.get("updated"))


def _warn_expiring(*, deadline: date, today: date, days_left: int) -> None:
    key = (deadline.isoformat(), today.isoformat())
    if key in _EXPIRY_WARNED:
        return
    _EXPIRY_WARNED.add(key)
    logger.warning(
        "量化证据临期：距 %s 过期还有 %d 天（今天 %s）。请重跑回测更新 quant_evidence.yaml；"
        "过期后 render_skill_appendix 返回空串、DSA 不再注入量化证据。",
        deadline.isoformat(),
        days_left,
        today.isoformat(),
    )


def _warn_capped_expiry(*, as_of: date, configured: date, cap: date) -> None:
    key = (as_of.isoformat(), configured.isoformat())
    if key in _CAP_WARNED:
        return
    _CAP_WARNED.add(key)
    logger.warning(
        "量化证据 expires_on=%s 超过硬上限 as_of(%s)+%d 天=%s；已按上限判有效期（防手滑永久有效）。",
        configured.isoformat(),
        as_of.isoformat(),
        MAX_EXPLICIT_EXPIRY_DAYS,
        cap.isoformat(),
    )


def freshness(meta: dict[str, Any], *, today: date | None = None, expiry_days: int = EXPIRY_DAYS) -> dict[str, Any]:
    """时效判定。**判不出来就是过期**，不给「也许还行」。

    显式 ``expires_on`` 设了就以它为准（优先于 ``as_of + expiry_days`` 天数规则），
    但晚于 ``as_of + MAX_EXPLICIT_EXPIRY_DAYS``（默认 180 天）时 clamp 到上限并打
    warning；没设时才按 ``as_of`` 对 ``expiry_days`` 判。返回里另带只读观测字段：
    ``days_until_expiry``（距有效截止日的天数，已过期为负）与 ``expiring_soon``
    （尚未过期且剩余不超过 ``EXPIRY_WARN_DAYS`` 天，命中时打 warning 日志）以及
    ``expires_on_capped``（配置的 expires_on 是否被 180 天上限截断）。
    ``today`` 缺省用北京时间日期（``cn_now().date()``），不用服务器本地时区。
    """
    moment = today or _cn_now().date()
    as_of = resolve_as_of(meta)
    expires_on = _parse_iso_date(meta.get("expires_on"))
    if as_of is None:
        return {
            "as_of": "",
            "expires_on": "" if expires_on is None else expires_on.isoformat(),
            "age_days": None,
            "expiry_days": int(expiry_days),
            "expired": True,
            "reason": "as_of_missing",
            "days_until_expiry": None,
            "expiring_soon": False,
            "expires_on_capped": False,
        }
    age_days = (moment - as_of).days
    capped = False
    if expires_on is not None:
        cap = as_of + timedelta(days=MAX_EXPLICIT_EXPIRY_DAYS)
        if expires_on > cap:
            _warn_capped_expiry(as_of=as_of, configured=expires_on, cap=cap)
            deadline = cap
            expired = moment > cap
            reason = "age_exceeded" if expired else ""
            capped = True
        else:
            deadline = expires_on
            expired = moment > expires_on
            reason = "past_expires_on" if expired else ""
    else:
        deadline = as_of + timedelta(days=int(expiry_days))
        expired = age_days > int(expiry_days)
        reason = "age_exceeded" if expired else ""
    days_until_expiry = (deadline - moment).days
    expiring_soon = (not expired) and days_until_expiry <= EXPIRY_WARN_DAYS
    if expiring_soon:
        _warn_expiring(deadline=deadline, today=moment, days_left=days_until_expiry)
    return {
        "as_of": as_of.isoformat(),
        "expires_on": "" if expires_on is None else expires_on.isoformat(),
        "age_days": age_days,
        "expiry_days": int(expiry_days),
        "expired": expired,
        "reason": reason,
        "days_until_expiry": days_until_expiry,
        "expiring_soon": expiring_soon,
        "expires_on_capped": capped,
    }


def sample_gate(sizes: list[int], *, threshold: int = MIN_SAMPLE_FOR_GUIDANCE) -> dict[str, Any]:
    """样本门槛：**任一项**不足即不过闸（不取平均、不取最大）。"""
    if not sizes:
        return {
            "threshold": int(threshold),
            "min_size": None,
            "passed": False,
            "reason": "sample_sizes_missing",
        }
    worst = min(sizes)
    passed = worst >= int(threshold)
    return {
        "threshold": int(threshold),
        "min_size": worst,
        "passed": passed,
        "reason": "" if passed else "sample_below_threshold",
    }


def shipped_evidence_path() -> Path:
    return Path(__file__).with_name("quant_evidence.yaml")


def evidence_path_from_env() -> Path | None:
    """Path selected by ``TSP_QUANT_EVIDENCE_FILE``.

    Unset means the caller should use the shipped file. ``off`` / empty
    disables injection and the decision-page summary.
    """
    if "TSP_QUANT_EVIDENCE_FILE" not in os.environ:
        return shipped_evidence_path()
    raw = os.environ.get("TSP_QUANT_EVIDENCE_FILE", "").strip()
    if raw.lower() in _OFF:
        return None
    return Path(raw)


def load_evidence(path: Path | None = None) -> dict[str, Any]:
    target = shipped_evidence_path() if path is None else path
    try:
        import yaml
    except Exception as exc:  # noqa: BLE001 - 缺解析器时只是不注入
        logger.debug("量化证据未读取：%s", exc)
        return {}
    try:
        with target.open("r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 - 坏文件不能打断技能加载或页面
        logger.debug("量化证据读取失败(%s): %s", target, exc)
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def render_skill_appendix(
    skill_name: str, path: Path | None = None, *, today: date | None = None
) -> str:
    try:
        return _render_skill_appendix(skill_name, path, today=today)
    except Exception as exc:  # noqa: BLE001 - 渲染失败时保持原技能文本
        logger.debug("量化证据渲染失败(%s): %s", skill_name, exc)
        return ""

def evidence_gate(
    skill_name: str,
    body: dict[str, Any],
    meta: dict[str, Any],
    *,
    today: date | None = None,
) -> dict[str, Any]:
    """单条证据是否可用。三道闸任一不过即不可注入。"""
    fresh = freshness(meta, today=today)
    gate = sample_gate(_int_list(body.get("sample_sizes")))
    return {
        "injectable": (not fresh["expired"]) and gate["passed"],
        "freshness": fresh,
        "sample": gate,
    }


def evidence_summary(path: Path | None = None, *, today: date | None = None) -> dict[str, Any]:
    """JSON-ready summary for the decision page. Never raises."""
    selected = evidence_path_from_env() if path is None else path
    if selected is None:
        return {"available": False, "meta": _empty_meta(), "caveat": CAVEAT, "skills": []}
    data = load_evidence(selected)
    meta_raw = data.get("_meta")
    meta_dict = meta_raw if isinstance(meta_raw, dict) else {}
    meta = _meta(meta_dict)
    fresh = freshness(meta_dict, today=today)
    meta["freshness"] = fresh
    meta["env_label_missing"] = not meta["env_label"]
    meta["l5_entry_exit_status"] = meta["l5_entry_exit_status"] or L5_STATUS_UNPINNED
    skills: list[dict[str, Any]] = []
    for name, body in data.items():
        if not isinstance(name, str) or name.startswith("_") or not isinstance(body, dict):
            continue
        gate = evidence_gate(name, body, meta_dict, today=today)
        skills.append(
            {
                "name": name,
                "matched": _str_list(body.get("matched")),
                "returns": _float_list(body.get("returns")),
                "sample_sizes": _int_list(body.get("sample_sizes")),
                "verdict": str(body.get("verdict") or ""),
                "note": _collapse(body.get("note")),
                "guidance": _collapse(body.get("guidance")),
                "injectable": gate["injectable"],
                "sample_below_threshold": not gate["sample"]["passed"],
                "min_sample": gate["sample"]["min_size"],
                "sample_threshold": gate["sample"]["threshold"],
            }
        )
    return {
        "available": bool(skills),
        "meta": meta,
        "caveat": CAVEAT,
        "skills": skills,
        "expired": fresh["expired"],
        "sample_below_threshold": bool(skills) and not any(item["injectable"] for item in skills),
        "min_sample_for_guidance": MIN_SAMPLE_FOR_GUIDANCE,
    }


def _render_skill_appendix(skill_name: str, path: Path | None, *, today: date | None = None) -> str:
    data = load_evidence(shipped_evidence_path() if path is None else path)
    body = data.get(skill_name)
    if not isinstance(body, dict):
        return ""
    meta_raw = data.get("_meta")
    meta = meta_raw if isinstance(meta_raw, dict) else {}

    gate = evidence_gate(skill_name, body, meta, today=today)
    if not gate["injectable"]:
        reason = gate["freshness"]["reason"] or gate["sample"]["reason"] or "not_injectable"
        logger.info(
            "量化证据未注入 %s：%s（as_of=%s age=%s sample_min=%s）",
            skill_name,
            reason,
            gate["freshness"]["as_of"] or "-",
            gate["freshness"]["age_days"],
            gate["sample"]["min_size"],
        )
        return ""

    matched = _str_list(body.get("matched"))
    returns = body.get("returns") if isinstance(body.get("returns"), list) else []
    sizes = body.get("sample_sizes") if isinstance(body.get("sample_sizes"), list) else []

    lines = ["**量化回测参考**（来自 TSP 全市场机械回测，非本策略自身业绩）"]
    scope: list[str] = []
    period = meta.get("period")
    universe = meta.get("universe")
    benchmark = meta.get("benchmark_return")
    if period:
        scope.append(str(period))
    if isinstance(universe, int) and not isinstance(universe, bool):
        scope.append(f"全市场 {universe} 只")
    if benchmark:
        scope.append(f"同期基准 {benchmark}")
    if scope:
        lines.append(f"- 口径：{'；'.join(scope)}")
    if matched:
        pairs: list[str] = []
        for index, label in enumerate(matched):
            segment = f"「{label}」"
            if index < len(returns):
                rendered = _format_return(returns[index])
                if rendered:
                    segment += f" {rendered}"
            if index < len(sizes):
                rendered_size = _format_size(sizes[index])
                if rendered_size:
                    segment += f"（{rendered_size}）"
            pairs.append(segment)
        lines.append("- 对应 TSP 策略表现：" + "、".join(pairs))
    note = _collapse(body.get("note"))
    if note:
        lines.append(f"- 证据：{note}")
    guidance = body.get("guidance")
    if isinstance(guidance, str) and guidance.strip():
        lines.append("- 使用指引：")
        for raw in guidance.strip().splitlines():
            line = raw.strip()
            if line:
                lines.append(f"  {line}")
    lines.append(f"> {CAVEAT}")
    return "\n".join(lines)


def _format_return(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return ""
    return f"{float(value):+.2f}%"


def _format_size(value: object) -> str:
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return f"{value} 笔"
    if isinstance(value, float) and value.is_integer():
        return f"{int(value)} 笔"
    return ""


def _str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if item is not None and not isinstance(item, (dict, list))]


def _float_list(value: object) -> list[float]:
    if not isinstance(value, list):
        return []
    numbers: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            continue
        numbers.append(float(item))
    return numbers


def _int_list(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    numbers: list[int] = []
    for item in value:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            numbers.append(item)
        elif isinstance(item, float) and item.is_integer():
            numbers.append(int(item))
    return numbers


def _collapse(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _empty_meta() -> dict[str, Any]:
    return {
        "source": "",
        "report": "",
        "period": "",
        "universe": None,
        "benchmark_return": "",
        "updated": "",
        "as_of": "",
        "env_label": "",
        "expires_on": "",
        "l5_entry_exit_status": L5_STATUS_UNPINNED,
        "freshness": {
            "as_of": "",
            "expires_on": "",
            "age_days": None,
            "expiry_days": EXPIRY_DAYS,
            "expired": True,
            "reason": "as_of_missing",
            "days_until_expiry": None,
            "expiring_soon": False,
            "expires_on_capped": False,
        },
        "env_label_missing": True,
    }


def _meta(raw: dict[str, Any]) -> dict[str, Any]:
    universe = raw.get("universe")
    universe_value = universe if isinstance(universe, int) and not isinstance(universe, bool) else None
    return {
        "source": str(raw.get("source") or ""),
        "report": str(raw.get("report") or ""),
        "period": str(raw.get("period") or ""),
        "universe": universe_value,
        "benchmark_return": str(raw.get("benchmark_return") or ""),
        "updated": str(raw.get("updated") or ""),
        "as_of": str(raw.get("as_of") or ""),
        "env_label": str(raw.get("env_label") or ENV_LABEL_MISSING),
        "expires_on": str(raw.get("expires_on") or ""),
        "l5_entry_exit_status": str(raw.get("l5_entry_exit_status") or ""),
    }
