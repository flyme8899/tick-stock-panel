#!/usr/bin/env python3
"""``quant_evidence.yaml`` 确定性 schema / 契约校验器（只读，零回测）。

用法::

    python scripts/check_quant_evidence.py [--json] [path]

默认校验仓库内 ``backend/app/custom/dsa/quant_evidence.yaml``；退出码
``0`` 通过、``1`` 有错误。只读 YAML 文本，不跑全市场回测、不联网。
CI 通过 ``backend/tests/test_dsa_quant_evidence_schema.py`` 自动校验出厂文件。

规则（与 ``backend/app/custom/dsa/quant_evidence.py`` 的时效/样本门禁一致）：

* 每个 skill 的 ``matched`` / ``returns`` / ``sample_sizes`` 都是非空列表且
  三者等长；``matched`` 为非空字符串、``returns`` 为有限数值、``sample_sizes`` 为整数；
* 顶层键必须是字符串（``2026:`` 这类会被显式报错，不静默跳过）；
* 任一 ``sample_sizes < MIN_SAMPLE_FOR_GUIDANCE``（100）时不得填非空 ``guidance``；
* ``verdict`` ∈ ``ALLOWED_VERDICTS``；
* ``_meta.as_of`` 可解析为 ``YYYY-MM-DD`` 日期，且等于 ``_meta.period`` 右端；
* 若填了 ``_meta.expires_on``，必须可解析且 ``<= as_of + MAX_EXPLICIT_EXPIRY_DAYS``（180 天）；
* ``_meta.universe`` 为正整数、``_meta.env_label`` 非空、
  ``_meta.l5_entry_exit_status`` ∈ ``{"pending", "pinned"}``。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PATH = ROOT / "backend" / "app" / "custom" / "dsa" / "quant_evidence.yaml"

MIN_SAMPLE_FOR_GUIDANCE = 100
MAX_EXPLICIT_EXPIRY_DAYS = 180
ALLOWED_VERDICTS = frozenset(
    {"strongly_negative", "negative", "mixed", "positive", "strongly_positive"}
)
ALLOWED_L5_STATUSES = frozenset({"pending", "pinned"})

_SKILL_LIST_FIELDS = ("matched", "returns", "sample_sizes")


@dataclass
class Report:
    path: str
    ok: bool = True
    errors: list[str] = field(default_factory=list)

    def fail(self, message: str) -> None:
        self.ok = False
        self.errors.append(message)


def _parse_iso_date(raw: object) -> date | None:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _period_end(period: object) -> date | None:
    if not isinstance(period, str) or "~" not in period:
        return None
    return _parse_iso_date(period.rsplit("~", 1)[1].strip())


def _validate_skill(name: str, body: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    values: dict[str, list[Any]] = {}
    for key in _SKILL_LIST_FIELDS:
        raw = body.get(key)
        if not isinstance(raw, list):
            errors.append(f"{name}.{key} 必须是非空列表")
            values[key] = []
            continue
        if not raw:
            errors.append(f"{name}.{key} 必须是非空列表")
        values[key] = raw

    lengths = {key: len(values[key]) for key in _SKILL_LIST_FIELDS}
    if len(set(lengths.values())) > 1:
        detail = " / ".join(f"{key}={lengths[key]}" for key in _SKILL_LIST_FIELDS)
        errors.append(f"{name}.matched / returns / sample_sizes 长度必须相等：{detail}")

    matched = values["matched"]
    returns = values["returns"]
    sizes = values["sample_sizes"]

    for index, item in enumerate(matched):
        if not isinstance(item, str) or not item.strip():
            errors.append(f"{name}.matched[{index}] 必须是非空字符串：{item!r}")
    for index, item in enumerate(returns):
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            errors.append(f"{name}.returns[{index}] 必须是数值：{item!r}")
        elif isinstance(item, float) and not math.isfinite(item):
            errors.append(f"{name}.returns[{index}] 必须是有限数值：{item!r}")
    for index, item in enumerate(sizes):
        if isinstance(item, bool) or not isinstance(item, int):
            errors.append(f"{name}.sample_sizes[{index}] 必须是整数：{item!r}")

    verdict = body.get("verdict")
    if not isinstance(verdict, str) or verdict not in ALLOWED_VERDICTS:
        errors.append(f"{name}.verdict 不在允许集合：{verdict!r}")

    guidance = body.get("guidance")
    if guidance is not None and not isinstance(guidance, str):
        errors.append(f"{name}.guidance 必须是字符串")
    guidance_text = guidance.strip() if isinstance(guidance, str) else ""
    numeric_sizes = [
        item for item in sizes if isinstance(item, int) and not isinstance(item, bool)
    ]
    if numeric_sizes and min(numeric_sizes) < MIN_SAMPLE_FOR_GUIDANCE and guidance_text:
        errors.append(
            f"{name}.sample_sizes 最小 {min(numeric_sizes)} < {MIN_SAMPLE_FOR_GUIDANCE}，"
            "不得带非空 guidance"
        )
    return errors


def validate_document(document: object) -> list[str]:
    """纯函数：返回全部确定性 schema 错误（空列表即通过）。"""
    if not isinstance(document, dict):
        return ["顶层必须是 YAML 映射"]

    errors: list[str] = []
    meta = document.get("_meta")
    if not isinstance(meta, dict):
        errors.append("缺 _meta 映射（或类型不对）")
        meta = {}

    as_of_raw = meta.get("as_of")
    as_of = _parse_iso_date(as_of_raw)
    if as_of is None:
        errors.append(f"_meta.as_of 无法解析为日期：{as_of_raw!r}")

    period = meta.get("period")
    period_end = _period_end(period)
    if period_end is None:
        errors.append(f"_meta.period 无法解析右端日期：{period!r}")
    elif as_of is not None and period_end != as_of:
        errors.append(
            f"_meta.as_of（{as_of.isoformat()}）必须等于 _meta.period 右端（{period_end.isoformat()}）"
        )

    expires_raw = meta.get("expires_on")
    if expires_raw not in (None, ""):
        expires_on = _parse_iso_date(expires_raw)
        if expires_on is None:
            errors.append(f"_meta.expires_on 无法解析为日期：{expires_raw!r}")
        elif as_of is not None:
            cap = as_of + timedelta(days=MAX_EXPLICIT_EXPIRY_DAYS)
            if expires_on > cap:
                errors.append(
                    f"_meta.expires_on（{expires_on.isoformat()}）超过 _meta.as_of + "
                    f"{MAX_EXPLICIT_EXPIRY_DAYS} 天（{cap.isoformat()}）"
                )

    universe = meta.get("universe")
    if isinstance(universe, bool) or not isinstance(universe, int) or universe <= 0:
        errors.append(f"_meta.universe 必须是正整数：{universe!r}")

    env_label = meta.get("env_label")
    if not isinstance(env_label, str) or not env_label.strip():
        errors.append(f"_meta.env_label 必须是非空字符串：{env_label!r}")

    l5_status = meta.get("l5_entry_exit_status")
    if not isinstance(l5_status, str) or l5_status not in ALLOWED_L5_STATUSES:
        errors.append(
            f"_meta.l5_entry_exit_status 必须是 pending/pinned 之一：{l5_status!r}"
        )

    for name, body in document.items():
        if not isinstance(name, str):
            errors.append(f"顶层键必须是字符串：{name!r}")
            continue
        if name.startswith("_"):
            continue
        if not isinstance(body, dict):
            errors.append(f"skill {name} 必须是映射")
            continue
        errors.extend(_validate_skill(name, body))
    return errors


def validate_file(path: Path) -> Report:
    report = Report(path=str(path))
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        report.fail(f"无法读取 {path}：{exc}")
        return report
    try:
        import yaml
    except ImportError:
        report.fail("缺少 PyYAML；请用 backend 虚拟环境的 python 运行本脚本")
        return report
    try:
        document = yaml.safe_load(text)
    except Exception as exc:  # noqa: BLE001 - 坏 YAML 要变成可读错误
        report.fail(f"YAML 解析失败：{exc}")
        return report
    for message in validate_document(document):
        report.fail(message)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="quant_evidence.yaml 确定性 schema 校验（只读）")
    parser.add_argument(
        "path",
        nargs="?",
        default=str(DEFAULT_PATH),
        help="quant_evidence.yaml 路径，默认仓内出厂文件",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    report = validate_file(Path(args.path))
    if args.json:
        payload = {"ok": report.ok, "path": report.path, "errors": report.errors}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif report.ok:
        print(f"OK quant_evidence schema 校验通过：{report.path}")
    else:
        print("FAIL quant_evidence schema 校验未通过：")
        for message in report.errors:
            print(f"  - {message}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
