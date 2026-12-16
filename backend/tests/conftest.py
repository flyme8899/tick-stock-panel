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

``news_store_clock`` freezes only the store clock at a fixed anchor inside
that fixture window.  Tests that build their timestamps relative to
``cn_now()`` do not use it.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

# Inside the pinned fixture window (2026-10-09..18); retention cutoff is
# 45 days earlier (~2026-09-04), so all fixture rows survive.
NEWS_FIXTURE_NOW = datetime.fromisoformat("2026-10-19T12:00:00+08:00")


@pytest.fixture
def news_store_clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    """Freeze ``app.news.store``'s wall clock (retention / ingested_at)."""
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
    return fixed
