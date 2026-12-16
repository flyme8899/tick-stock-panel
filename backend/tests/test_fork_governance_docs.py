"""``docs/fork-governance.md`` 硬分叉治理指南的口径守卫。

指南是给人看的流程，但下面几条不能靠自觉：

* 篇幅 80–120 行（精炼，不注水）；
* 明确本仓与上游的硬分叉定位、禁止整仓合并、只做单项移植；
* 写明 ``backend/app/custom/``、``frontend/src/custom/``、冻结的
  ``vendor/daily_stock_analysis/`` 与 sidecar 只读挂载契约；
* 给出 ``quant_evidence.yaml`` 校验命令、架构守卫测试与升级检查清单；
* 保留合规脚注（仅供研究 / 不构成投资建议 / 人工确认 / 红涨绿跌）。
"""
from __future__ import annotations

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_DOC = _ROOT / "docs" / "fork-governance.md"


def _text() -> str:
    assert _DOC.is_file(), "缺少 docs/fork-governance.md"
    return _DOC.read_text(encoding="utf-8")


def test_governance_doc_has_compact_length() -> None:
    lines = _text().splitlines()
    assert 80 <= len(lines) <= 120, f"docs/fork-governance.md 行数应在 80–120：{len(lines)}"


def test_governance_doc_names_repos_and_no_wholesale_merge() -> None:
    text = _text()
    assert "flyme8899/tick-stock-panel" in text
    assert "shy3130/tick-stock-panel" in text
    assert "硬分叉" in text
    assert "禁止整仓合并" in text or "不得整仓合并" in text
    assert "单项移植" in text


def test_governance_doc_covers_custom_and_vendor_boundaries() -> None:
    text = _text()
    for needle in (
        "backend/app/custom/",
        "frontend/src/custom/",
        "vendor/daily_stock_analysis/",
        "只读",
        "entrypoint",
    ):
        assert needle in text, f"治理指南缺边界说明：{needle}"


def test_governance_doc_lists_validation_commands_and_guards() -> None:
    text = _text()
    for needle in (
        "scripts/check_quant_evidence.py",
        "scripts/dsa_upgrade_check.py",
        "test_architecture_boundaries.py",
        "test_dsa_upgrade_compose.py",
        "test_dsa_quant_evidence_schema.py",
        "uv run pytest tests -q",
    ):
        assert needle in text, f"治理指南缺校验命令/守卫：{needle}"


def test_governance_doc_keeps_research_disclaimer() -> None:
    text = _text()
    for needle in ("仅供研究", "不构成投资建议", "人工确认", "红涨绿跌"):
        assert needle in text, f"治理指南缺合规脚注：{needle}"
