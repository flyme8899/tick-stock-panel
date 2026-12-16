"""``quant_evidence.yaml`` 确定性 schema 校验器回归（零回测、只读文件）。

``scripts/check_quant_evidence.py`` 既给 CI 用（本文件在 pytest 里校验仓内
真实 ``backend/app/custom/dsa/quant_evidence.yaml``），也给人工离线用：

    python scripts/check_quant_evidence.py [--json] [path]

覆盖规则：

* 每个 skill 的 ``matched`` / ``returns`` / ``sample_sizes`` 非空且等长；
* 任一 ``sample_sizes`` < 100（``MIN_SAMPLE_FOR_GUIDANCE``）时不得带 ``guidance``；
* ``verdict`` 必须在允许集合；
* ``_meta.as_of`` 可解析为日期且等于 ``_meta.period`` 右端；
* 显式 ``_meta.expires_on`` 不得超过 ``as_of + 180``（``MAX_EXPLICIT_EXPIRY_DAYS``）；
* ``_meta.universe`` 为正整数、``_meta.env_label`` 非空、
  ``_meta.l5_entry_exit_status`` ∈ {"pending", "pinned"}。
"""
from __future__ import annotations

import importlib.util
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "check_quant_evidence.py"
_SHIPPED = _ROOT / "backend" / "app" / "custom" / "dsa" / "quant_evidence.yaml"

_VALID = """\
_meta:
  source: "探针回测"
  report: "探针报告"
  period: "2026-07-08 ~ 2026-10-08"
  universe: 5000
  benchmark_return: "-4.00%"
  updated: "2026-10-08"
  as_of: "2026-10-08"
  expires_on: "2027-04-06"
  env_label: "弱势下行（上证同期 -4.00%）"
  l5_entry_exit_status: "pending"
probe_skill:
  matched: ["形态A", "形态B"]
  returns: [-12.5, 3.2]
  sample_sizes: [120, 100]
  verdict: mixed
  note: "探针"
  guidance: |
    1. 保持谨慎
"""


@contextmanager
def _validator() -> Iterator[object]:
    spec = importlib.util.spec_from_file_location("tsp_check_quant_evidence_probe", _SCRIPT)
    assert spec is not None and spec.loader is not None, f"找不到校验脚本 {_SCRIPT}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


def _write(tmp_path: Path, text: str, name: str = "ev.yaml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _mutate(old: str, new: str) -> str:
    assert old in _VALID, f"用例模板里找不到片段：{old!r}"
    return _VALID.replace(old, new, 1)


# ===== 仓内真实 yaml 必须通过（CI 自动执行）=====


def test_shipped_quant_evidence_passes_schema_validation() -> None:
    with _validator() as module:
        report = module.validate_file(_SHIPPED)

    assert report.ok is True, report.errors
    assert report.errors == []


def test_shipped_quant_evidence_passes_cli_exit_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with _validator() as module:
        code = module.main([str(_SHIPPED)])
    captured = capsys.readouterr()
    assert code == 0, captured.out + captured.err
    assert "OK" in captured.out


def test_validator_thresholds_match_quant_evidence_module() -> None:
    from app.custom.dsa import quant_evidence

    with _validator() as module:
        assert module.MIN_SAMPLE_FOR_GUIDANCE == quant_evidence.MIN_SAMPLE_FOR_GUIDANCE
        assert module.MAX_EXPLICIT_EXPIRY_DAYS == quant_evidence.MAX_EXPLICIT_EXPIRY_DAYS
        assert module.DEFAULT_PATH.resolve() == _SHIPPED.resolve()


def test_valid_template_passes(tmp_path: Path) -> None:
    path = _write(tmp_path, _VALID)
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is True, report.errors


# ===== CLI 行为 =====


def test_cli_json_reports_errors_and_nonzero_exit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = _write(tmp_path, _mutate("verdict: mixed", "verdict: buy"))
    with _validator() as module:
        code = module.main(["--json", str(bad)])

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["ok"] is False
    assert any("verdict" in item for item in payload["errors"])


def test_cli_missing_file_is_a_readable_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "absent.yaml"
    with _validator() as module:
        code = module.main(["--json", str(missing)])

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["ok"] is False
    assert payload["errors"]


def test_malformed_yaml_is_a_readable_failure(tmp_path: Path) -> None:
    bad = _write(tmp_path, "_meta: [未闭合\n")
    with _validator() as module:
        report = module.validate_file(bad)
    assert report.ok is False
    assert report.errors


def test_missing_meta_is_reported(tmp_path: Path) -> None:
    text = _VALID.replace("_meta:\n", "meta_typo:\n", 1)
    path = _write(tmp_path, text)
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any("_meta" in item for item in report.errors)


# ===== 规则 1：matched / returns / sample_sizes 非空列表且等长 =====


@pytest.mark.parametrize(
    "old,new,expected",
    [
        ('matched: ["形态A", "形态B"]', "matched: []", "matched"),
        ("returns: [-12.5, 3.2]", "returns: []", "returns"),
        ("sample_sizes: [120, 100]", "sample_sizes: []", "sample_sizes"),
        ('matched: ["形态A", "形态B"]', 'matched: ["形态A"]', "长度"),
        ("returns: [-12.5, 3.2]", "returns: [-12.5, 3.2, -1.0]", "长度"),
    ],
)
def test_arrays_must_be_non_empty_and_same_length(
    tmp_path: Path, old: str, new: str, expected: str
) -> None:
    path = _write(tmp_path, _mutate(old, new))
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any(expected in item for item in report.errors), report.errors


# ===== 规则 2：样本不足不得带 guidance =====


def test_low_sample_with_guidance_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _mutate("sample_sizes: [120, 100]", "sample_sizes: [120, 99]"))
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any("guidance" in item and "100" in item for item in report.errors), report.errors


def test_low_sample_without_guidance_is_allowed(tmp_path: Path) -> None:
    text = _mutate("sample_sizes: [120, 100]", "sample_sizes: [120, 59]")
    text = text.split("  guidance: |", 1)[0]
    path = _write(tmp_path, text)
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is True, report.errors


def test_low_sample_with_blank_guidance_is_allowed(tmp_path: Path) -> None:
    text = _mutate("sample_sizes: [120, 100]", "sample_sizes: [120, 59]")
    text = text.split("  guidance: |", 1)[0] + '  guidance: "   "\n'
    path = _write(tmp_path, text)
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is True, report.errors


# ===== 规则 3：verdict 允许集合 =====


@pytest.mark.parametrize("value", ["strongly_negative", "negative", "mixed", "positive", "strongly_positive"])
def test_allowed_verdicts_pass(tmp_path: Path, value: str) -> None:
    path = _write(tmp_path, _mutate("verdict: mixed", f"verdict: {value}"))
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is True, report.errors


@pytest.mark.parametrize("value", ["buy", "strongly_neg", "", "STRONGLY_NEGATIVE"])
def test_unknown_verdict_is_rejected(tmp_path: Path, value: str) -> None:
    rendered = f'"{value}"' if value == "" else value
    path = _write(tmp_path, _mutate("verdict: mixed", f"verdict: {rendered}"))
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any("verdict" in item for item in report.errors), report.errors


# ===== 规则 4：as_of 与 period 右端一致 =====


def test_invalid_as_of_date_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _mutate('as_of: "2026-10-08"', 'as_of: "2026-13-40"'))
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any("as_of" in item for item in report.errors), report.errors


def test_as_of_must_equal_period_end(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        _mutate('period: "2026-07-08 ~ 2026-10-08"', 'period: "2026-07-08 ~ 2026-10-09"'),
    )
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any("period" in item or "as_of" in item for item in report.errors), report.errors


def test_unparseable_period_end_is_rejected(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        _mutate('period: "2026-07-08 ~ 2026-10-08"', 'period: "2026-07-08 ~ 待重跑"'),
    )
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any("period" in item for item in report.errors), report.errors


# ===== 规则 5：expires_on 180 天硬上限 =====


def test_expires_on_at_180_day_cap_passes(tmp_path: Path) -> None:
    # 2026-10-08 + 180 天 = 2027-04-06，模板就是这个边界值。
    path = _write(tmp_path, _VALID)
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is True, report.errors


def test_expires_on_beyond_180_day_cap_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _mutate('expires_on: "2027-04-06"', 'expires_on: "2027-04-07"'))
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any("expires_on" in item and "180" in item for item in report.errors), report.errors


def test_invalid_expires_on_date_is_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _mutate('expires_on: "2027-04-06"', 'expires_on: "2027-02-30"'))
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any("expires_on" in item for item in report.errors), report.errors


# ===== 规则 6：_meta.universe / env_label / l5_entry_exit_status =====


@pytest.mark.parametrize("value", ["0", "-1", "3.5", '"5000"', "true"])
def test_universe_must_be_positive_integer(tmp_path: Path, value: str) -> None:
    path = _write(tmp_path, _mutate("universe: 5000", f"universe: {value}"))
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any("universe" in item for item in report.errors), report.errors


@pytest.mark.parametrize("value", ["''", "'   '"])
def test_env_label_must_be_non_empty(tmp_path: Path, value: str) -> None:
    path = _write(tmp_path, _mutate('env_label: "弱势下行（上证同期 -4.00%）"', f"env_label: {value}"))
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any("env_label" in item for item in report.errors), report.errors


@pytest.mark.parametrize("value", ["pending", "pinned"])
def test_allowed_l5_statuses_pass(tmp_path: Path, value: str) -> None:
    path = _write(
        tmp_path,
        _mutate('l5_entry_exit_status: "pending"', f'l5_entry_exit_status: "{value}"'),
    )
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is True, report.errors


@pytest.mark.parametrize("value", ["unknown", "PENDING", "''"])
def test_invalid_l5_status_is_rejected(tmp_path: Path, value: str) -> None:
    rendered = value if value == "''" else f'"{value}"'
    path = _write(
        tmp_path,
        _mutate('l5_entry_exit_status: "pending"', f"l5_entry_exit_status: {rendered}"),
    )
    with _validator() as module:
        report = module.validate_file(path)
    assert report.ok is False
    assert any("l5_entry_exit_status" in item for item in report.errors), report.errors


# ===== 每条规则的反例：CLI 退出码必须非零 =====

_CLI_NONZERO_CASES = [
    pytest.param(
        'matched: ["形态A", "形态B"]', "matched: []", "matched", id="array-shape"
    ),
    pytest.param(
        "sample_sizes: [120, 100]", "sample_sizes: [120, 99]", "guidance", id="sample-guidance"
    ),
    pytest.param("verdict: mixed", "verdict: buy", "verdict", id="verdict"),
    pytest.param(
        'period: "2026-07-08 ~ 2026-10-08"',
        'period: "2026-07-08 ~ 2026-10-09"',
        "period",
        id="as-of-period",
    ),
    pytest.param(
        'expires_on: "2027-04-06"', 'expires_on: "2027-04-07"', "expires_on", id="expires-on"
    ),
    pytest.param("universe: 5000", "universe: 0", "universe", id="universe"),
    pytest.param(
        'env_label: "弱势下行（上证同期 -4.00%）"',
        'env_label: ""',
        "env_label",
        id="env-label",
    ),
    pytest.param(
        'l5_entry_exit_status: "pending"',
        'l5_entry_exit_status: "unknown"',
        "l5_entry_exit_status",
        id="l5-status",
    ),
]


@pytest.mark.parametrize("old,new,expected", _CLI_NONZERO_CASES)
def test_each_rule_negative_returns_nonzero_cli_exit(
    tmp_path: Path, old: str, new: str, expected: str
) -> None:
    path = _write(tmp_path, _mutate(old, new))

    with _validator() as module:
        code = module.main([str(path)])

    assert code == 1, f"反例应返回退出码 1（规则 {expected}）"


# ===== 66 复核收口：非哈希值 / 非有限 returns / 非字符串顶层键 =====


@pytest.mark.parametrize("value", ["[pending]", "{pending: true}", "1", "null"])
def test_non_string_l5_status_keeps_json_cli_alive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    path = _write(
        tmp_path,
        _mutate('l5_entry_exit_status: "pending"', f"l5_entry_exit_status: {value}"),
    )

    with _validator() as module:
        code = module.main(["--json", str(path)])

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["ok"] is False
    assert any("l5_entry_exit_status" in item for item in payload["errors"]), payload["errors"]


@pytest.mark.parametrize("value", [".nan", ".inf", "-.inf"])
def test_non_finite_returns_keeps_json_cli_alive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    path = _write(tmp_path, _mutate("returns: [-12.5, 3.2]", f"returns: [-12.5, {value}]"))

    with _validator() as module:
        code = module.main(["--json", str(path)])

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["ok"] is False
    assert any("returns" in item for item in payload["errors"]), payload["errors"]


def test_top_level_non_string_key_keeps_json_cli_alive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path, _VALID + "\n2026:\n  matched: [x]\n")

    with _validator() as module:
        code = module.main(["--json", str(path)])

    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["ok"] is False
    assert any("顶层键" in item and "2026" in item for item in payload["errors"]), payload["errors"]
