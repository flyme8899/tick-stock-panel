"""DSA quant_evidence 时效门禁回归（20261216 P0 止血）。

覆盖：出厂 yaml 显式延期至 2027-04-06（越过旧 as_of+90 天界仍有效）、
env_label 在位（env_label_missing=False）、显式 expires_on 优先于天数规则、
北京时间取日边界、临期 14 天 warning（按天去重）、过期后仍 fail-closed 返回空串。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.custom.dsa import quant_evidence

_SHIPPED = Path(__file__).resolve().parents[1] / "app" / "custom" / "dsa" / "quant_evidence.yaml"


def _meta(**overrides):
    meta = {
        "as_of": "2026-10-08",
        "period": "2026-07-08 ~ 2026-10-08",
        "env_label": "弱势下行",
    }
    meta.update(overrides)
    return meta


def _yaml(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "ev.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_shipped_evidence_is_extended_to_april_2027() -> None:
    summary = quant_evidence.evidence_summary(_SHIPPED, today=date(2026, 12, 16))
    meta = summary["meta"]

    assert meta["as_of"] == "2026-10-08"  # 证据窗锚定日不变
    assert meta["expires_on"] == "2027-04-06"
    assert meta["env_label"]  # env_label 已在位，不应再报 env_label_missing
    assert meta["env_label_missing"] is False
    assert meta["freshness"]["expired"] is False
    assert meta["freshness"]["expiring_soon"] is False
    assert meta["freshness"]["expires_on_capped"] is False  # 2027-04-06 恰为 as_of+180 天上限内
    assert meta["freshness"]["days_until_expiry"] == (date(2027, 4, 6) - date(2026, 12, 16)).days
    assert date(2026, 10, 8) + timedelta(days=quant_evidence.MAX_EXPLICIT_EXPIRY_DAYS) == date(2027, 4, 6)
    # 旧 as_of+90 天界（2027-01-06）之后仍按显式 expires_on 保持有效
    after_old_boundary = quant_evidence.evidence_summary(_SHIPPED, today=date(2027, 3, 1))
    assert after_old_boundary["expired"] is False
    assert after_old_boundary["meta"]["freshness"]["reason"] == ""
    assert after_old_boundary["meta"]["freshness"]["days_until_expiry"] == 36
    # 显式延期不改样本闸：六族仍全部可注入
    assert all(item["injectable"] for item in after_old_boundary["skills"])


def test_shipped_evidence_injects_between_old_and_new_expiry() -> None:
    text = quant_evidence.render_skill_appendix("ma_golden_cross", _SHIPPED, today=date(2027, 3, 1))
    assert "量化回测参考" in text


def test_explicit_expires_on_overrides_age_rule() -> None:
    meta = _meta(expires_on="2027-04-06")
    fresh = quant_evidence.freshness(meta, today=date(2027, 3, 1))
    assert fresh["expired"] is False
    assert fresh["reason"] == ""
    assert fresh["age_days"] > 90  # 已越过 as_of+90 天的老规则，但显式 expires_on 未到
    assert fresh["days_until_expiry"] == 36
    assert fresh["expires_on_capped"] is False
    # 没设 expires_on 时仍走 as_of + 90 天老规则
    no_expiry = quant_evidence.freshness(_meta(), today=date(2027, 1, 7))
    assert no_expiry["expired"] is True
    assert no_expiry["reason"] == "age_exceeded"


def test_expires_on_beyond_180_day_cap_is_clamped_and_fails_closed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    quant_evidence._CAP_WARNED.clear()
    meta = _meta(expires_on="2099-01-01")  # 手滑写成永久有效，必须被 180 天硬上限拦住

    with caplog.at_level("WARNING", logger=quant_evidence.logger.name):
        on_cap = quant_evidence.freshness(meta, today=date(2027, 4, 6))
        before_cap = quant_evidence.freshness(meta, today=date(2027, 3, 1))
        after_cap = quant_evidence.freshness(meta, today=date(2027, 4, 7))
        far_future = quant_evidence.freshness(meta, today=date(2098, 12, 31))

    assert on_cap["expires_on_capped"] is True
    assert on_cap["expired"] is False
    assert on_cap["reason"] == ""
    assert on_cap["days_until_expiry"] == 0
    assert before_cap["age_days"] > 90
    assert before_cap["days_until_expiry"] == 36
    assert before_cap["expired"] is False
    assert after_cap["expired"] is True
    assert after_cap["reason"] == "age_exceeded"
    assert after_cap["days_until_expiry"] == -1
    assert after_cap["expiring_soon"] is False
    assert far_future["expired"] is True
    assert far_future["reason"] == "age_exceeded"
    cap_warnings = [
        record for record in caplog.records
        if record.levelname == "WARNING" and "硬上限" in record.getMessage()
    ]
    assert len(cap_warnings) == 1  # 同 (as_of, expires_on) 只告警一次
    assert "2099-01-01" in cap_warnings[0].getMessage()
    assert "2027-04-06" in cap_warnings[0].getMessage()


def test_expires_on_exactly_at_180_day_cap_is_not_capped() -> None:
    meta = _meta(expires_on="2027-04-06")
    fresh = quant_evidence.freshness(meta, today=date(2026, 12, 16))
    assert fresh["expires_on_capped"] is False
    assert fresh["expired"] is False
    # 2099 的配置越界的直查路径已在上一用例覆盖；恰好等于上限（180 天）合法
    assert quant_evidence.MAX_EXPLICIT_EXPIRY_DAYS == 180


def test_expiring_soon_window_is_14_days_and_warns_once_per_day(
    caplog: pytest.LogCaptureFixture,
) -> None:
    quant_evidence._EXPIRY_WARNED.clear()
    meta = _meta(expires_on="2027-04-06")

    with caplog.at_level("WARNING", logger=quant_evidence.logger.name):
        day_14 = quant_evidence.freshness(meta, today=date(2027, 3, 23))
        day_15 = quant_evidence.freshness(meta, today=date(2027, 3, 22))
        again = quant_evidence.freshness(meta, today=date(2027, 3, 23))

    assert day_14["days_until_expiry"] == 14
    assert day_14["expiring_soon"] is True
    assert day_14["expired"] is False
    assert day_15["days_until_expiry"] == 15
    assert day_15["expiring_soon"] is False
    assert again["expiring_soon"] is True
    warnings = [
        record for record in caplog.records
        if record.levelname == "WARNING" and "临期" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "2027-04-06" in warnings[0].getMessage()
    assert "14" in warnings[0].getMessage()


def test_expired_after_expires_on_still_fails_closed(tmp_path: Path) -> None:
    path = _yaml(
        tmp_path,
        """
_meta:
  as_of: "2026-10-08"
  expires_on: "2027-04-06"
  env_label: "弱势下行"
ma_golden_cross:
  matched: ["MA金叉"]
  returns: [-45.24]
  sample_sizes: [150]
  note: 够样本
""",
    )
    meta = quant_evidence.load_evidence(path)["_meta"]

    last_day = quant_evidence.freshness(meta, today=date(2027, 4, 6))
    assert last_day["expired"] is False
    assert last_day["expiring_soon"] is True
    assert last_day["days_until_expiry"] == 0
    assert "量化回测参考" in quant_evidence.render_skill_appendix(
        "ma_golden_cross", path, today=date(2027, 4, 6)
    )

    day_after = quant_evidence.freshness(meta, today=date(2027, 4, 7))
    assert day_after["expired"] is True
    assert day_after["reason"] == "past_expires_on"
    assert day_after["expiring_soon"] is False
    assert day_after["days_until_expiry"] == -1
    assert quant_evidence.render_skill_appendix(
        "ma_golden_cross", path, today=date(2027, 4, 7)
    ) == ""


def test_freshness_default_uses_beijing_date(monkeypatch: pytest.MonkeyPatch) -> None:
    # UTC 2026-12-16 16:30 == 北京 2026-12-17 00:30；UTC 还是 16 号、北京已是 17 号。
    utc_moment = datetime(2026, 12, 16, 16, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(quant_evidence, "_cn_now", lambda: utc_moment.astimezone(quant_evidence._CN_TZ))
    meta = _meta(expires_on="2026-12-16")

    expired_in_beijing = quant_evidence.freshness(meta)
    assert expired_in_beijing["expired"] is True
    assert expired_in_beijing["reason"] == "past_expires_on"

    # 北京时间 2026-12-16 23:30（UTC 15:30）仍然没过期
    monkeypatch.setattr(
        quant_evidence,
        "_cn_now",
        lambda: datetime(2026, 12, 16, 23, 30, tzinfo=quant_evidence._CN_TZ),
    )
    still_valid = quant_evidence.freshness(meta)
    assert still_valid["expired"] is False
    assert still_valid["expiring_soon"] is True
    assert still_valid["days_until_expiry"] == 0
