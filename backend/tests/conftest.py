"""Shared pytest fixtures for the backend tests.

Only non-autouse fixtures live here; tests opt in explicitly.

News retention: ``NewsStore.apply_retention()`` (called from ``ingest_items``
when something was inserted) compares ``published_at`` against the real wall
clock via ``app.news.store.datetime.now(CN_TZ)`` and deletes anything older
than 45 days.  Several news tests pin their fixture articles/posts to
2026-10-09..18 so that parse/format assertions can use exact ISO timestamps;
once the real clock is more than 45 days past those dates, retention deletes
the freshly-ingested rows and those tests fail for calendar reasons rather
than because of a code defect.

``news_store_clock`` freezes the store clock and the matching service clocks
(``app.news.service.datetime`` used by ``theme_board`` and
``app.news.service.cn_now`` used by window queries) to the same fixed anchor
inside that fixture window, so the two layers cannot drift 58 days apart.
Tests that build their timestamps relative to ``cn_now()`` do not use it.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

# Inside the pinned fixture window (2026-10-09..18); retention cutoff is
# 45 days earlier (~2026-09-04), so all fixture rows survive.
NEWS_FIXTURE_NOW = datetime.fromisoformat("2026-10-19T12:00:00+08:00")


@pytest.fixture
def news_store_clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """Freeze ``app.news.store`` + ``app.news.service`` clocks at one anchor."""
    from app.news import service as news_service
    from app.news import store as news_store

    fixed = NEWS_FIXTURE_NOW

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return fixed.replace(tzinfo=None)
            return fixed.astimezone(tz)

        @classmethod
        def utcnow(cls):
            return fixed.astimezone(timezone.utc).replace(tzinfo=None)

    monkeypatch.setattr(news_store, "datetime", _FrozenDateTime)
    # service.theme_board(days=...) 用 datetime.now(CN_TZ) 开窗；hot_candidates /
    # backfill_mentions / health as_of 等用 cn_now()。与 store 钉同一时刻，避免
    # 「保留期按 10-19、窗口按真实今天」的隐性 58 天错位。
    monkeypatch.setattr(news_service, "datetime", _FrozenDateTime)
    monkeypatch.setattr(news_service, "cn_now", lambda: fixed)
    return fixed
