"""ETF领航者：网易列表、搜狗备份、视觉抽取和交易日早晨窗口。"""

from __future__ import annotations

import base64
import json
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.config import settings
from app.market_time import CN_TZ
from app.news import etf_flow as ef
from app.news.config import (
    VISION_OCR_MAX_TOKENS,
    source_configured,
    source_enabled,
    vision_base_url,
    vision_generation,
    vision_model,
)
from app.news.etf_flow import (
    MAX_ETF,
    MISSING_SOURCE,
    PAGE_FETCH_TIMEOUT,
    SOGOU_SEARCH_URL,
    VISION_HTTP_TIMEOUT,
    VISION_LENGTH_MAX_TOKENS,
    VISION_TIMEOUT_RETRIES,
    ArticleRef,
    ExtractFailedError,
    _call_vision,
    _fetch,
    _normalize_sogou_href,
    _page_client,
    _public_error,
    _unescape_url_fragment,
    _unique_long_link,
    _wechat_query_params,
    agree_flow_signs,
    apply_trade_date,
    backfill_dates,
    backfill_etf_flow,
    choose_flow_article,
    classify_sogou_page,
    collect_etf_flow,
    day_was_trading,
    etf_wait_seconds,
    expected_trade_day,
    expects_publication,
    flow_mentions,
    ingest_wechat_url,
    is_check_morning,
    main,
    merge_flows,
    next_business_day,
    normalize_flow,
    parse_netease_article,
    parse_netease_media,
    parse_sogou_account,
    parse_sogou_articles,
    parse_sogou_js_redirect,
    parse_vision_response,
    parse_wechat_article,
    previous_trading_day,
    resolve_wechat_article_url,
    select_stat_article,
    sogou_begin,
    trade_date_from_title,
    vision_payload,
    wechat_article_id,
    wechat_published_at,
)
from app.news.extract import Lexicon
from app.news.service import get_store, health_payload, hot_candidates, reset_store_for_tests

FIXTURES = Path(__file__).parent / "fixtures" / "etf_flow"
SATURDAY = datetime(2026, 10, 10, 7, 40, tzinfo=CN_TZ)
DEADLINE = datetime(2026, 10, 10, 11, 0, tzinfo=CN_TZ)
HARD_END = datetime(2026, 10, 10, 15, 0, tzinfo=CN_TZ)
MONDAY = datetime(2026, 10, 12, 7, 40, tzinfo=CN_TZ)
SUNDAY = datetime(2026, 10, 11, 8, 0, tzinfo=CN_TZ)
WECHAT_FINAL = "https://mp.weixin.qq.com/s?__biz=abc&mid=9&idx=1&sn=a1b2c3d4"


def _text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _vision() -> dict:
    payload = json.loads(_text("vision_ok.json"))
    message = payload["choices"][0]["message"]
    message["content"] = message["content"].replace(
        '"overview": {',
        '"overview": {"has_total_row": true, "total_row_label": "全市场合计", ',
        1,
    )
    return payload


class Resp:
    def __init__(self, text, url, status=200, headers=None, payload=None, content=None):
        self.text = text
        self.url = url
        self.status_code = status
        self.headers = headers or {}
        self._payload = payload
        if content is None:
            content = text.encode("utf-8") if isinstance(text, str) else b""
        self.content = content

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"http {self.status_code}")


class Client:
    def __init__(
        self,
        *,
        media: str,
        article: str = "",
        vision: dict | None = None,
        sogou: str = "",
        wechat: str = "",
    ):
        self.media = media
        self.article = article
        self.vision = vision if vision is not None else _vision()
        self.sogou = sogou
        self.wechat = wechat
        self.gets: list[str] = []
        self.params: list[dict | None] = []
        self.posts: list[tuple] = []

    def get(self, url, params=None, headers=None):
        self.gets.append(url)
        self.params.append(params)
        if url.startswith(("https://nimg.ws.126.net/", "https://mmbiz.qpic.cn/", "https://mmbiz.qlogo.cn/")):
            return Resp("", url, headers={"content-type": "image/jpeg"}, content=url.encode("ascii"))
        if url.startswith("https://www.163.com/dy/media/"):
            return Resp(self.media, url)
        if url.startswith("https://www.163.com/dy/article/"):
            return Resp(self.article, url)
        if url.startswith("https://weixin.sogou.com/weixin"):
            return Resp(self.sogou, url)
        if url.startswith("https://weixin.sogou.com/link"):
            return Resp("", url, status=302, headers={"location": WECHAT_FINAL})
        if url.startswith("https://mp.weixin.qq.com/"):
            return Resp(self.wechat, url)
        raise AssertionError(url)

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append((url, headers, json))
        return Resp("", url, payload=self.vision)


@pytest.fixture
def news_db(tmp_path, monkeypatch):
    reset_store_for_tests(tmp_path / "news.sqlite")
    monkeypatch.setenv("VISION_AI_API_KEY", "vision-test-key")
    monkeypatch.delenv("VISION_AI_BASE_URL", raising=False)
    monkeypatch.delenv("VISION_AI_MODEL", raising=False)
    monkeypatch.setattr(settings, "vision_ai_api_key", "vision-test-key")
    monkeypatch.setattr(settings, "vision_ai_base_url", "https://tokenhub.tencentmaas.com/v1")
    monkeypatch.setattr(settings, "vision_ai_model", "deepseek/deepseek-v4-flash-vision-exp")
    monkeypatch.setattr(settings, "ai_api_key", "deepseek-secret")
    monkeypatch.setattr(settings, "ai_model", "deepseek-chat")
    monkeypatch.setattr(settings, "ai_base_url", "https://api.deepseek.com/v1")
    monkeypatch.setattr(settings, "dingtalk_webhook_url", "")
    monkeypatch.setattr(settings, "dingtalk_secret", "")
    monkeypatch.setattr("app.news.service.get_lexicon", lambda repo=None: Lexicon([], []))
    monkeypatch.setattr(
        "app.news.service.cn_now", lambda: datetime(2026, 10, 10, 8, 30, tzinfo=CN_TZ)
    )
    return tmp_path


def _collect(client, tmp_path, now, **flags):
    return collect_etf_flow(client, now=now, data_dir=tmp_path, **flags)


def test_parsers_keep_flow_article_and_drop_foreign_images():
    refs = parse_netease_media(_text("netease_media.html"))
    chosen, reason = choose_flow_article(refs, day=date(2026, 10, 10), expect=True)
    assert reason == "today"
    assert chosen is not None
    assert chosen.article_id == "L8S4S48P0556ADVD"
    assert chosen.url == "https://www.163.com/dy/article/L8S4S48P0556ADVD.html"
    page = parse_netease_article(_text("netease_article.html"), chosen)
    assert page.images == ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"]

    sogou = parse_sogou_account(_text("sogou_account.html"), SATURDAY)
    assert [item.url for item in sogou] == [
        "https://weixin.sogou.com/link?url=article1",
        "https://weixin.sogou.com/link?url=old",
    ]
    today, why = choose_flow_article(sogou, day=date(2026, 10, 10), expect=True)
    assert why == "today"
    assert today is not None
    assert "article1" in today.url


def test_vision_response_normalizes_numbers_and_title_date_wins():
    parsed = parse_vision_response(_vision())
    assert parsed["overview"]["net_1d"] == 12.5
    assert parsed["overview"]["net_20d"] == -4.25
    assert parsed["unit"] == "亿元"
    assert parsed["trade_date"] == "1999-01-01"
    published = datetime(2026, 10, 10, 7, 38, tzinfo=CN_TZ)
    assert trade_date_from_title("10月9日ETF基金申购和赎回", published) == "2026-10-09"
    assert (
        trade_date_from_title(
            "12月31日ETF基金申购和赎回", datetime(2026, 1, 2, 7, 30, tzinfo=CN_TZ)
        )
        == "2025-12-31"
    )
    assert trade_date_from_title("2月31日ETF基金申购和赎回", published) == ""
    assert normalize_flow({"etfs": [{"name": "甲", "code": "1234567", "net_1d": "赎回2.5"}]})[
        "etfs"
    ] == [
        {"name": "甲", "code": "", "net_1d": -2.5, "net_5d": None, "net_20d": None},
    ]
    aliased = normalize_flow(
        {
            "broad_etfs": [
                {"name": "宽基甲", "code": "510300", "day": 1.25, "d5": "2", "d20": -0.5},
                {"name": "坏代码", "code": "51030", "day": 3},
                {"name": "七位", "code": "5103001", "day": 4},
            ]
        }
    )
    assert aliased["etfs"][0] == {
        "name": "宽基甲",
        "code": "510300",
        "net_1d": 1.25,
        "net_5d": 2.0,
        "net_20d": -0.5,
    }
    assert [row["code"] for row in aliased["etfs"]] == ["510300", "", ""]
    conflicted = normalize_flow(
        {"etfs": [{"name": "甲", "code": "510300", "net_1d": 1, "day": -1, "net_5d": 2}]}
    )
    assert conflicted["etfs"] == [
        {"name": "甲", "code": "510300", "net_1d": None, "net_5d": 2.0, "net_20d": None},
    ]
    broad_etfs = [
        {"name": f"宽基{i:02d}", "code": f"510{i:03d}", "net_1d": float(i + 1)} for i in range(20)
    ]
    broad_etfs.append({"name": "沪深300", "code": "000300", "net_1d": 9})
    moved = normalize_flow({"broad_index": broad_etfs})
    assert moved["broad_index"] == [
        {"name": "沪深300", "code": "000300", "net_1d": 9.0, "net_5d": None, "net_20d": None}
    ]
    assert len(moved["etfs"]) == 20
    assert all(len(row["code"]) == 6 for row in moved["etfs"])
    ranked, _sectors = flow_mentions(moved)
    assert len(ranked) == 8
    assert ranked[0].code == "510019"
    with pytest.raises(ValueError, match="没有抽出"):
        normalize_flow({"overview": {"net_1d": None}, "etfs": []})
    stocks, sectors = flow_mentions(parsed)
    assert [item.code for item in stocks] == [
        "510050",
        "159915",
        "159901",
        "512000",
        "512100",
        "510330",
        "510310",
        "510500",
    ]
    assert "510300" not in [item.code for item in stocks]
    assert sectors[:2] == ["沪深300", "中证500"]
    assert "科技" in sectors


def _data_url(url: str, content_type: str = "image/jpeg") -> str:
    return "data:" + content_type + ";base64," + base64.b64encode(url.encode("ascii")).decode("ascii")


class _ImageDownload:
    def get(self, url, params=None, headers=None):
        return Resp("", url, headers={"content-type": "image/jpeg"}, content=url.encode("ascii"))


def test_vision_payload_embeds_image_and_drops_other_hosts():
    jpeg = b"\xff\xd8\xff\xd9"

    class Images:
        def __init__(self):
            self.gets = []

        def get(self, url, params=None, headers=None):
            self.gets.append((url, headers))
            kind = "image/png" if "mmbiz" in url else "image/jpeg"
            body = b"\x89PNG" if kind == "image/png" else jpeg
            return Resp("", url, headers={"content-type": kind}, content=body)

    client = Images()
    body = vision_payload(
        client,
        ["https://nimg.ws.126.net/a.jpg", "https://evil.example/x.jpg", "http://127.0.0.1/secret"],
        model="glm-5.3-flash",
    )
    parts = body["messages"][0]["content"]
    urls = [part["image_url"]["url"] for part in parts if part["type"] == "image_url"]
    assert urls == ["data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")]
    assert urls[0].startswith("data:image/")
    assert client.gets == [("https://nimg.ws.126.net/a.jpg", client.gets[0][1])]
    assert client.gets[0][1]["Referer"] == "https://www.163.com/"
    wechat = vision_payload(client, ["https://mmbiz.qpic.cn/table.png"], model="glm-5.3-flash")
    wechat_url = next(
        part["image_url"]["url"]
        for part in wechat["messages"][0]["content"]
        if part["type"] == "image_url"
    )
    assert wechat_url.startswith("data:image/png;base64,")
    assert client.gets[-1][1]["Referer"] == "https://mp.weixin.qq.com/"

    class Down:
        def get(self, url, params=None, headers=None):
            raise RuntimeError("http 400")

    with pytest.raises(ExtractFailedError, match="下载失败"):
        vision_payload(Down(), ["https://nimg.ws.126.net/a.jpg"], model="glm-5.3-flash")

    class Html:
        def get(self, url, params=None, headers=None):
            return Resp("<html>", url, headers={"content-type": "text/html"}, content=b"<html>")

    with pytest.raises(ExtractFailedError, match="格式不支持"):
        vision_payload(Html(), ["https://nimg.ws.126.net/a"], model="glm-5.3-flash")

    class Big:
        def get(self, url, params=None, headers=None):
            return Resp(
                "",
                url,
                headers={"content-type": "image/jpeg"},
                content=b"x" * (5 * 1024 * 1024 + 1),
            )

    with pytest.raises(ExtractFailedError, match="过大"):
        vision_payload(Big(), ["https://nimg.ws.126.net/a.jpg"], model="glm-5.3-flash")
    assert body["model"] == "glm-5.3-flash"
    assert body["max_tokens"] >= 16384
    assert body["reasoning_effort"] == "low"
    assert body["temperature"] == 1
    assert "thinking" not in body
    assert "enable_thinking" not in body
    assert "deepseek" not in json.dumps(body)


def test_short_vision_tasks_disable_thinking_without_touching_ocr():
    ocr_models = (
        "deepseek/deepseek-v4-flash-vision-exp",
        "glm-5.3-flash",
        "mimo-v2.6-flash",
    )
    for model in ocr_models:
        body = vision_payload(_ImageDownload(), ["https://nimg.ws.126.net/a.jpg"], model=model)
        assert body["max_tokens"] >= 8192
        assert "thinking" not in body
        if "glm-5.3-flash" in model:
            assert body["reasoning_effort"] == "low"
            assert body["temperature"] == 1
            assert vision_generation(model, ocr=True)["max_tokens"] == body["max_tokens"]
        else:
            assert "reasoning_effort" not in body
            assert body["temperature"] == 0
            assert vision_generation(model, ocr=True) == {"max_tokens": body["max_tokens"]}
    deepseek = vision_generation("deepseek/deepseek-v4-flash-vision-exp", ocr=False)
    assert deepseek["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in deepseek
    assert deepseek["max_tokens"] < 8192
    glm = vision_generation("glm-5.3-flash", ocr=False)
    assert glm == {"max_tokens": deepseek["max_tokens"], "reasoning_effort": "low"}
    assert "thinking" not in glm
    mimo = vision_generation("mimo-v2.6-flash", ocr=False)
    assert mimo["thinking"] == {"type": "disabled"}
    unknown = vision_generation("other-vision", ocr=False)
    assert unknown["max_tokens"] >= 8192
    assert "thinking" not in unknown
    assert "reasoning_effort" not in unknown


def _completion(content) -> dict:
    return {"choices": [{"message": {"content": content, "reasoning_content": "思考"}}]}


def test_vision_call_batches_one_image_and_retries_empty_content(news_db):
    answers = [
        _completion(None),
        _vision(),
        _completion(
            json.dumps(
                {
                    "etfs": [
                        {"name": "宽基甲", "code": "510880", "day": 0.4, "d5": 1, "d20": -2},
                        {"name": "坏代码", "code": "1234567", "day": 9},
                    ]
                },
                ensure_ascii=False,
            )
        ),
        _completion(
            json.dumps(
                {
                    "etfs": [
                        {"name": "宽基甲", "code": "510880", "day": 0.4, "d5": 1, "d20": -2},
                        {"name": "坏代码", "code": "1234567", "day": 9},
                    ]
                },
                ensure_ascii=False,
            )
        ),
    ]

    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append((url, headers, json))
            return Resp("", url, payload=answers[len(self.posts) - 1])

    client = Seq()
    extracted = _call_vision(
        client,
        [
            "https://nimg.ws.126.net/a.jpg",
            "https://nimg.ws.126.net/b.jpg",
            "https://evil.example/skip.jpg",
        ],
    )
    assert len(client.posts) == 4
    sent = []
    for _url, _headers, body in client.posts:
        assert body["max_tokens"] >= 8192
        assert "thinking" not in body
        assert "enable_thinking" not in body
        assert "reasoning_effort" not in body
        urls = [
            part["image_url"]["url"]
            for part in body["messages"][0]["content"]
            if part["type"] == "image_url"
        ]
        assert urls
        sent.extend(urls)
    assert sent == [
        _data_url("https://nimg.ws.126.net/a.jpg"),
        _data_url("https://nimg.ws.126.net/a.jpg"),
        _data_url("https://nimg.ws.126.net/b.jpg"),
        _data_url("https://nimg.ws.126.net/b.jpg"),
    ]
    assert all(url.startswith("data:image/") for url in sent)
    assert extracted["overview"]["net_1d"] == 12.5
    by_name = {row["name"]: row for row in extracted["etfs"]}
    assert by_name["宽基甲"]["code"] == "510880"
    assert by_name["宽基甲"]["net_1d"] == 0.4
    assert by_name["宽基甲"]["net_20d"] == -2
    assert by_name["坏代码"]["code"] == ""
    assert "510050" in by_name["最大申购"]["code"]


def test_empty_content_retries_once_then_skips_that_image(news_db):
    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            if len(self.posts) <= 2:
                return Resp("", url, payload=_completion("  "))
            return Resp("", url, payload=_vision())

    client = Seq()
    extracted = _call_vision(
        client,
        ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"],
    )
    # 第一张图主模型两次空内容后，备用模型抽出数字并再核对一次，第二张图仍走主模型。
    assert len(client.posts) == 6
    assert extracted["overview"]["net_1d"] == 12.5
    assert [body["messages"][0]["content"][1]["image_url"]["url"] for body in client.posts] == [
        _data_url("https://nimg.ws.126.net/a.jpg"),
        _data_url("https://nimg.ws.126.net/a.jpg"),
        _data_url("https://nimg.ws.126.net/a.jpg"),
        _data_url("https://nimg.ws.126.net/a.jpg"),
        _data_url("https://nimg.ws.126.net/b.jpg"),
        _data_url("https://nimg.ws.126.net/b.jpg"),
    ]
    assert client.posts[2]["model"] != client.posts[0]["model"]


def test_empty_content_on_the_only_image_fails_after_one_retry(news_db):
    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            return Resp("", url, payload=_completion(""))

    client = Seq()
    with pytest.raises(ExtractFailedError, match="没有返回内容"):
        _call_vision(client, ["https://nimg.ws.126.net/a.jpg"])
    assert len(client.posts) == 4
    assert [body["max_tokens"] for body in client.posts] == [VISION_OCR_MAX_TOKENS] * 4


def _length_cutoff() -> dict:
    return {
        "choices": [
            {
                "finish_reason": "length",
                "message": {"content": "", "reasoning_content": "思考占满了预算"},
            }
        ]
    }


def test_length_cutoff_retries_once_at_higher_max_tokens(news_db):
    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            if len(self.posts) == 1:
                return Resp("", url, payload=_length_cutoff())
            return Resp("", url, payload=_vision())

    client = Seq()
    extracted = _call_vision(client, ["https://nimg.ws.126.net/a.jpg"])
    assert extracted["overview"]["net_1d"] == 12.5
    assert [body["max_tokens"] for body in client.posts] == [
        VISION_OCR_MAX_TOKENS,
        VISION_LENGTH_MAX_TOKENS,
    ]
    assert all("thinking" not in body and "reasoning_effort" not in body for body in client.posts)
    assert client.posts[1]["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/")


def test_length_cutoff_does_not_retry_past_the_higher_budget(news_db):
    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            return Resp("", url, payload=_length_cutoff())

    client = Seq()
    with pytest.raises(ExtractFailedError, match="没有返回内容"):
        _call_vision(client, ["https://nimg.ws.126.net/a.jpg"])
    assert [body["max_tokens"] for body in client.posts] == [
        VISION_OCR_MAX_TOKENS,
        VISION_LENGTH_MAX_TOKENS,
        VISION_OCR_MAX_TOKENS,
        VISION_LENGTH_MAX_TOKENS,
    ]


def _silence_backoff(monkeypatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr("app.news.etf_flow.time.sleep", lambda seconds: slept.append(seconds))
    return slept


def _posted_image(body: dict) -> str:
    return next(
        part["image_url"]["url"]
        for part in body["messages"][0]["content"]
        if part["type"] == "image_url"
    )


def test_reasoning_content_json_is_used_when_content_is_empty(news_db):
    raw = _vision()
    text = raw["choices"][0]["message"]["content"]
    raw["choices"][0]["message"]["content"] = ""
    raw["choices"][0]["message"]["reasoning_content"] = "先看全市场。\n" + text

    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            return Resp("", url, payload=raw)

    extracted = _call_vision(Seq(), ["https://nimg.ws.126.net/a.jpg"])
    assert extracted["overview"]["net_1d"] == 12.5


def test_glm_http_error_falls_back_without_leaking_the_key(news_db, monkeypatch):
    monkeypatch.setattr(settings, "vision_ai_model", "glm-5.3-flash")

    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            if json["model"] == "glm-5.3-flash":
                request = httpx.Request("POST", url)
                response = httpx.Response(
                    400,
                    request=request,
                    text='{"error":{"message":"Bearer vision-test-key temperature"}}',
                )
                raise httpx.HTTPStatusError("bad", request=request, response=response)
            return Resp("", url, payload=_vision())

    client = Seq()
    extracted = _call_vision(client, ["https://nimg.ws.126.net/a.jpg"])
    assert extracted["overview"]["net_1d"] == 12.5
    assert client.posts[0]["model"] == "glm-5.3-flash"
    assert client.posts[0]["reasoning_effort"] == "low"
    assert client.posts[0]["temperature"] == 1
    assert "deepseek" in client.posts[1]["model"]
    assert "vision-test-key" not in json.dumps(client.posts)

    class Both(Seq):
        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            request = httpx.Request("POST", url)
            response = httpx.Response(
                400,
                request=request,
                text='{"error":{"message":"vision-test-key rejected"}}',
            )
            raise httpx.HTTPStatusError("bad", request=request, response=response)

    failed = Both()
    with pytest.raises(ExtractFailedError, match=r"HTTP 400") as raised:
        _call_vision(failed, ["https://nimg.ws.126.net/a.jpg"])
    assert "vision-test-key" not in str(raised.value)
    assert len(failed.posts) == 2


def test_page_client_keeps_fetch_timeout_and_vision_read_is_longer():
    client = _page_client()
    try:
        assert client.timeout == httpx.Timeout(PAGE_FETCH_TIMEOUT)
        assert client.timeout.read == 60.0
        assert client.follow_redirects is False
    finally:
        client.close()
    assert VISION_HTTP_TIMEOUT.read == 240.0
    assert 180.0 <= VISION_HTTP_TIMEOUT.read <= 300.0
    assert VISION_HTTP_TIMEOUT.connect == 10.0
    assert VISION_HTTP_TIMEOUT.connect < VISION_HTTP_TIMEOUT.read
    assert VISION_TIMEOUT_RETRIES == 2


def test_vision_read_timeout_retries_then_succeeds(news_db, monkeypatch):
    slept = _silence_backoff(monkeypatch)

    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []
            self.timeouts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            self.timeouts.append(timeout)
            if len(self.posts) <= VISION_TIMEOUT_RETRIES:
                raise httpx.ReadTimeout("The read operation timed out")
            return Resp("", url, payload=_vision())

    client = Seq()
    extracted = _call_vision(client, ["https://nimg.ws.126.net/a.jpg"])
    assert extracted["overview"]["net_1d"] == 12.5
    # 第一次读超时两次后成功，正负号确认再成功一次。
    assert len(client.posts) == VISION_TIMEOUT_RETRIES + 2
    assert slept == [1.0, 2.0]
    assert all(timeout is VISION_HTTP_TIMEOUT for timeout in client.timeouts)
    assert all(timeout.read == 240.0 and timeout.connect == 10.0 for timeout in client.timeouts)


def test_vision_timeout_on_one_image_keeps_the_others(news_db, monkeypatch):
    slept = _silence_backoff(monkeypatch)
    slow = _data_url("https://nimg.ws.126.net/a.jpg")

    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            assert timeout is VISION_HTTP_TIMEOUT
            if _posted_image(json) == slow:
                raise httpx.ReadTimeout("The read operation timed out")
            return Resp("", url, payload=_vision())

    client = Seq()
    extracted = _call_vision(
        client,
        ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"],
    )
    assert extracted["overview"]["net_1d"] == 12.5
    assert len(client.posts) == VISION_TIMEOUT_RETRIES + 1 + 2
    assert [_posted_image(body) for body in client.posts[: VISION_TIMEOUT_RETRIES + 1]] == [slow] * (
        VISION_TIMEOUT_RETRIES + 1
    )
    assert _posted_image(client.posts[-1]) == _data_url("https://nimg.ws.126.net/b.jpg")
    assert slept == [1.0, 2.0]


def test_confirm_read_timeout_keeps_the_first_extraction(news_db, monkeypatch):
    slept = _silence_backoff(monkeypatch)

    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            if len(self.posts) == 1:
                return Resp("", url, payload=_vision())
            raise httpx.ReadTimeout("The read operation timed out")

    client = Seq()
    extracted = _call_vision(client, ["https://nimg.ws.126.net/a.jpg"])
    assert extracted["overview"]["net_1d"] == 12.5
    assert len(client.posts) == 1 + VISION_TIMEOUT_RETRIES + 1
    assert slept == [1.0, 2.0]


def test_every_image_timing_out_fails_the_round(news_db, monkeypatch):
    slept = _silence_backoff(monkeypatch)

    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = 0

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts += 1
            raise httpx.TimeoutException("The read operation timed out")

    client = Seq()
    with pytest.raises(ExtractFailedError, match="视觉模型请求失败"):
        _call_vision(
            client,
            ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"],
        )
    assert client.posts == 2 * (VISION_TIMEOUT_RETRIES + 1)
    assert slept == [1.0, 2.0, 1.0, 2.0]


def test_vision_connect_error_is_not_retried(news_db, monkeypatch):
    slept = _silence_backoff(monkeypatch)

    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = 0

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts += 1
            raise httpx.ConnectError("connection refused")

    client = Seq()
    with pytest.raises(ExtractFailedError, match="视觉模型请求失败"):
        _call_vision(
            client,
            ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"],
        )
    assert client.posts == 1
    assert slept == []


def test_non_empty_garbage_is_not_retried(news_db):
    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            return Resp("", url, payload=_completion("不是表格"))

    client = Seq()
    with pytest.raises(ExtractFailedError, match="没有抽出"):
        _call_vision(client, ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"])
    assert len(client.posts) == 2
    assert client.posts[0]["model"] != client.posts[1]["model"]


def test_sign_mismatch_across_retries_clears_only_that_cell(news_db):
    first = {
        "overview": {
            "has_total_row": True,
            "total_row_label": "全市场合计",
            "net_1d": 1.0,
            "net_5d": 2.0,
            "net_20d": -3.0,
        },
        "etfs": [
            {"name": "甲", "code": "510300", "net_1d": 4.0, "net_5d": -1.0, "net_20d": 0.2},
            {"name": "坏代码", "code": "12345", "net_1d": 8},
        ],
    }
    second = {
        "overview": {
            "has_total_row": True,
            "total_row_label": "全市场合计",
            "net_1d": -1.0,
            "net_5d": 2.5,
            "net_20d": -3.0,
        },
        "etfs": [
            {"name": "甲", "code": "510300.SH", "net_1d": -4.0, "net_5d": -1.2, "net_20d": 0.2},
        ],
    }
    third = {
        "overview": {
            "has_total_row": True,
            "total_row_label": "全市场合计",
            "net_1d": 2.0,
            "net_5d": 2.0,
            "net_20d": -3.0,
        },
        "etfs": [
            {"name": "甲", "code": "510300", "net_1d": 5.0, "net_5d": -1.0, "net_20d": 0.2},
        ],
    }

    answers = [
        _completion(json.dumps(first, ensure_ascii=False)),
        _completion(json.dumps(second, ensure_ascii=False)),
        _completion(json.dumps(third, ensure_ascii=False)),
    ]

    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            return Resp("", url, payload=answers[len(self.posts) - 1])

    client = Seq()
    extracted = _call_vision(client, ["https://nimg.ws.126.net/a.jpg"])
    assert len(client.posts) == 3
    assert extracted["overview"]["net_1d"] is None
    assert extracted["overview"]["net_5d"] == 2.0
    assert extracted["overview"]["net_20d"] == -3.0
    row = next(item for item in extracted["etfs"] if item["name"] == "甲")
    assert row["code"] == "510300"
    assert row["net_1d"] is None
    assert row["net_5d"] == -1.0
    assert row["net_20d"] == 0.2
    assert all(item["code"] == "" or len(item["code"]) == 6 for item in extracted["etfs"])


JS_WECHAT_URL = (
    "https://mp.weixin.qq.com/s?__biz=MzkzMjYzNDk5NQ%3D%3D&mid=2247490079&idx=1"
    "&sn=2c4167ebf6a527f91b54fb5c3668ba60&chksm=deadbeef&scene=27#rd"
)


def test_sogou_js_redirect_fixture_builds_wechat_url():
    html = _text("sogou_link_js.html")
    assert parse_sogou_js_redirect(html) == JS_WECHAT_URL
    assert parse_sogou_js_redirect("url += 'https://evil.example/s?sn=1';") == ""
    assert parse_sogou_js_redirect("url += 'http://mp.weixin.qq.com/s?sn=1';") == ""
    assert "mp.weixin.qq.com" not in html


JS_WECHAT_URL_WITH_TIMESTAMP = (
    "https://mp.weixin.qq.com/s?__biz=MzkzMjYzNDk5NQ%3D%3D&mid=2247490079&idx=1"
    "&sn=2c4167ebf6a527f91b54fb5c3668ba60&timestamp=1729490000&src=11&signature=deadbeef"
)

# html.unescape 会把 &timestamp 解成 ×tamp 的所有证据串
_ENTITY_DAMAGE = ("\u00d7", "%C3%97", "%c3%97", "&times;", "\u00d7tamp")


def _assert_no_entity_damage(url: str) -> None:
    for bad in _ENTITY_DAMAGE:
        assert bad not in url, f"URL 被实体解码破坏（出现 {bad!r}）: {url}"
    # 查询串里的每个键都必须是完整的 key=value，不能出现被吃掉的 &times
    query = url.split("?", 1)[-1]
    for part in query.split("&"):
        key = part.split("=", 1)[0]
        assert "\u00d7" not in key, f"参数名被解坏: {key}"


def test_unescape_url_fragment_keeps_timestamp():
    """html.unescape('&timestamp=1') == '×tamp=1'，安全解码不能这么干。"""
    import html as _html

    # 先证明坑是真的，避免将来有人"优化"回 html.unescape
    assert _html.unescape("&timestamp=1") == "\u00d7tamp=1"

    assert _unescape_url_fragment("&timestamp=1") == "&timestamp=1"
    assert _unescape_url_fragment("&src=11") == "&src=11"
    assert _unescape_url_fragment("&signature=abc") == "&signature=abc"
    # 真正需要解的仍然解
    assert _unescape_url_fragment("&amp;timestamp=1") == "&timestamp=1"
    assert _unescape_url_fragment("&amp;amp;mid=1") == "&mid=1"
    assert _unescape_url_fragment(r"\u0026sn=abc") == "&sn=abc"
    assert _unescape_url_fragment(r"\x26sn=abc") == "&sn=abc"
    assert _unescape_url_fragment(r"https:\/\/mp.weixin.qq.com\/s") == "https://mp.weixin.qq.com/s"
    # 其余命名实体原样保留（不解 &nbsp; &lt; &times; 等）
    assert _unescape_url_fragment("&times;=1") == "&times;=1"
    assert _unescape_url_fragment("&nbsp;") == "&nbsp;"


def test_sogou_js_redirect_keeps_literal_timestamp():
    """回归：字面量 &timestamp= 的跳转片段不能被解成 ×tamp。"""
    html = _text("sogou_link_js_timestamp.html")
    url = parse_sogou_js_redirect(html)
    assert url == JS_WECHAT_URL_WITH_TIMESTAMP
    assert "timestamp=" in url
    _assert_no_entity_damage(url)


def test_sogou_js_redirect_inline_timestamp_variants():
    """内联片段：&timestamp / &src / &signature 三种都必须原样保留。"""
    for query in (
        "&timestamp=1729490000",
        "&src=11&signature=deadbeef",
        "&timestamp=1729490000&src=11&signature=deadbeef",
    ):
        frag = (
            "<script>var url = '';"
            "url += 'https://mp.weixin.qq.com/s?__biz=MzkzMjYzNDk5NQ%3D%3D';"
            f"url += '&mid=2247490079&idx=1&sn=2c4167ebf6a527f91b54fb5c3668ba60{query}';"
            "</script>"
        )
        url = parse_sogou_js_redirect(frag)
        assert url.startswith("https://mp.weixin.qq.com/s?")
        for key in ("timestamp", "src", "signature"):
            if f"{key}=" in query:
                assert f"{key}=" in url, f"{key} 丢失: {url}"
        _assert_no_entity_damage(url)
        # 拼接后的地址必须仍能解析出合法微信 id
        assert wechat_article_id(url) == "2c4167ebf6a527f91b54fb5c3668ba60"


def test_sogou_js_redirect_url_survives_resolve_and_id():
    """跳转 → 落地页 → resolve_wechat_article_url 仍能得到合法 id。"""
    url = parse_sogou_js_redirect(_text("sogou_link_js_timestamp.html"))
    article_html = _text("wechat_article.html")
    resolved = resolve_wechat_article_url(article_html, url)
    assert resolved.startswith("https://mp.weixin.qq.com/s?__biz=")
    assert wechat_article_id(resolved) == "2c4167ebf6a527f91b54fb5c3668ba60"
    # resolve 只保留 __biz/mid/idx/sn，不把 timestamp 带进稳定地址
    assert "timestamp" not in resolved
    _assert_no_entity_damage(resolved)


def test_wechat_query_params_keeps_sn_next_to_timestamp():
    """resolve 内部按 query 取 __biz/mid/idx/sn 时也不能被 html.unescape 吃掉 sn。

    &sn=xxx&timestamp=... 整段 unescape 会变成 &sn=xxx×tamp=..., sn 的值被吞，
    结果只剩 __biz/mid/idx，id 退化成 mid。
    """
    url = JS_WECHAT_URL_WITH_TIMESTAMP
    params = _wechat_query_params(url)
    assert params["sn"] == "2c4167ebf6a527f91b54fb5c3668ba60"
    assert params["mid"] == "2247490079"
    # &amp; 形态照旧能解
    assert _wechat_query_params(
        "https://mp.weixin.qq.com/s?__biz=MzkzAjE0MDA=&amp;mid=9&amp;idx=1&amp;sn=abcdef"
    ) == {"__biz": "MzkzAjE0MDA=", "mid": "9", "idx": "1", "sn": "abcdef"}


def test_normalize_sogou_href_keeps_literal_timestamp():
    """列表 href 里塞了带 &timestamp= 的微信长链，同样不能被解坏。"""
    inner = (
        "https://mp.weixin.qq.com/s?__biz=MzkzMjYzNDk5NQ%3D%3D&mid=2247490079&idx=1"
        "&sn=2c4167ebf6a527f91b54fb5c3668ba60&timestamp=1729490000&src=11"
    )
    href = "https://weixin.sogou.com/link?url=" + inner
    got = _normalize_sogou_href(href)
    assert got == href
    _assert_no_entity_damage(got)
    assert "timestamp=" in got


def test_normalize_sogou_href_decodes_amp_only():
    """&amp; 形态照旧还原成 &，且不会被过度解码。"""
    href = "https://weixin.sogou.com/link?url=https://mp.weixin.qq.com/s?a=1&amp;mid=2247490079"
    assert _normalize_sogou_href(href) == (
        "https://weixin.sogou.com/link?url=https://mp.weixin.qq.com/s?a=1&mid=2247490079"
    )
    assert _normalize_sogou_href("https://evil.example/link?url=x") == ""


def test_sogou_js_redirect_rejects_non_wechat():
    """安全解码不影响原有的域名校验。"""
    assert parse_sogou_js_redirect("url += 'https://evil.example/s?sn=1';") == ""
    assert parse_sogou_js_redirect("url += 'http://mp.weixin.qq.com/s?sn=1';") == ""


def test_sogou_link_sends_search_cookie_and_referer(news_db):
    from urllib.parse import urlencode

    epoch = int(datetime(2026, 10, 10, 7, 32, tzinfo=CN_TZ).timestamp())
    search_html = (
        _sogou_hit("10月9日ETF基金申购和赎回", epoch)
        + '<script>document.cookie="ABTEST=9; path=/"</script>'
    )

    class LinkClient(Client):
        def __init__(self):
            super().__init__(
                media=_text("netease_media_stale.html"),
                sogou=search_html,
                wechat=_text("wechat_article.html"),
            )
            self.header_log: list[tuple[str, dict]] = []

        def get(self, url, params=None, headers=None):
            self.header_log.append((url, headers or {}))
            if url.startswith("https://weixin.sogou.com/weixin"):
                self.gets.append(url)
                self.params.append(params)
                return Resp(
                    self.sogou,
                    url,
                    headers={"set-cookie": "SNUID=sogou-snuid; Path=/; HttpOnly"},
                )
            if url.startswith("https://weixin.sogou.com/link"):
                self.gets.append(url)
                self.params.append(params)
                return Resp(_text("sogou_link_js.html"), url)
            if url.startswith("https://mp.weixin.qq.com/"):
                self.gets.append(url)
                self.params.append(params)
                return Resp(self.wechat, url)
            return super().get(url, params=params, headers=headers)

    client = LinkClient()
    saved = _collect(client, news_db, SATURDAY, today_trading=False, yesterday_trading=True)
    assert saved["inserted"] == 1
    link_headers = next(headers for url, headers in client.header_log if "/link?" in url)
    assert link_headers["Cookie"] == "SNUID=sogou-snuid; ABTEST=9"
    assert link_headers["Referer"] == SOGOU_SEARCH_URL + "?" + urlencode(
        {"type": "2", "query": "ETF领航者 10月9日ETF基金申购和赎回", "ie": "utf8"}
    )
    assert any(url.startswith(JS_WECHAT_URL.split("#", 1)[0]) for url in client.gets)
    row = get_store()._conn.execute("SELECT source_id, url FROM news_items").fetchone()
    assert row["source_id"] == "wechat:2c4167ebf6a527f91b54fb5c3668ba60"
    assert "sn=2c4167ebf6a527f91b54fb5c3668ba60" in row["url"]


SIGNED_WECHAT_URL = (
    "https://mp.weixin.qq.com/s?src=11&timestamp=1729000000&ver=4746"
    "&signature=AbCdEfGhIjKlMnOpQrStUvWxYz012345&new=1"
)
PERMANENT_WECHAT_URL = (
    "https://mp.weixin.qq.com/s?__biz=MzkzMjYzNDk5NQ%3D%3D&mid=2247490079&idx=1"
    "&sn=2c4167ebf6a527f91b54fb5c3668ba60"
)


def test_signed_redirect_fixture_exposes_permanent_params():
    assert parse_sogou_js_redirect(_text("sogou_link_signed.html")) == SIGNED_WECHAT_URL
    resolved = resolve_wechat_article_url(_text("wechat_signed_article.html"), SIGNED_WECHAT_URL)
    assert "sn=2c4167ebf6a527f91b54fb5c3668ba60" in resolved
    assert "__biz=" in resolved
    assert "mid=2247490079" in resolved
    one = (
        "https://mp.weixin.qq.com/s?__biz=MzkzMjYzNDk5NQ==&amp;mid=2247490079&amp;idx=1"
        "&amp;sn=2c4167ebf6a527f91b54fb5c3668ba60"
    )
    assert _unique_long_link(f'<a href="{one}">') == PERMANENT_WECHAT_URL
    other = one.replace("2c4167ebf6a527f91b54fb5c3668ba60", "a" * 32).replace(
        "mid=2247490079", "mid=2247490080"
    )
    assert _unique_long_link(f'<a href="{one}"></a><a href="{other}"></a>') == ""


def test_signed_link_with_wechat_headers_stores_permanent_url(news_db):
    from urllib.parse import urlencode

    epoch = int(datetime(2026, 10, 10, 7, 32, tzinfo=CN_TZ).timestamp())
    search_html = (
        _sogou_hit("10月9日ETF基金申购和赎回", epoch)
        + '<script>document.cookie="SUV=sogou-suv; path=/"</script>'
    )
    referer = (
        SOGOU_SEARCH_URL
        + "?"
        + urlencode({"type": "2", "query": "ETF领航者 10月9日ETF基金申购和赎回", "ie": "utf8"})
    )

    class SignedClient(Client):
        def __init__(self):
            super().__init__(
                media=_text("netease_media_stale.html"),
                sogou=search_html,
                wechat=_text("wechat_signed_article.html"),
            )
            self.header_log: list[tuple[str, dict]] = []

        def get(self, url, params=None, headers=None):
            sent = headers or {}
            self.header_log.append((url, sent))
            if url.startswith("https://weixin.sogou.com/weixin"):
                self.gets.append(url)
                self.params.append(params)
                return Resp(
                    self.sogou,
                    url,
                    headers={"set-cookie": "SNUID=sogou-snuid; Path=/; HttpOnly"},
                )
            if url.startswith("https://weixin.sogou.com/link"):
                self.gets.append(url)
                self.params.append(params)
                return Resp(_text("sogou_link_signed.html"), url)
            if url.startswith("https://mp.weixin.qq.com/"):
                self.gets.append(url)
                self.params.append(params)
                cookie = sent.get("Cookie") or ""
                served = (
                    "MicroMessenger" in (sent.get("User-Agent") or "")
                    and "SUV=sogou-suv" in cookie
                    and "SNUID=sogou-snuid" in cookie
                    and "weixin.sogou.com" in (sent.get("Referer") or "")
                )
                body = "wechat_signed_article.html" if served else "wechat_param_error.html"
                return Resp(_text(body), url)
            return super().get(url, params=params, headers=headers)

    client = SignedClient()
    saved = _collect(client, news_db, SATURDAY, today_trading=False, yesterday_trading=True)
    assert saved["inserted"] == 1
    signed_headers = next(headers for url, headers in client.header_log if "signature=" in url)
    assert "MicroMessenger" in signed_headers["User-Agent"]
    assert "SUV=sogou-suv" in signed_headers["Cookie"]
    assert "SNUID=sogou-snuid" in signed_headers["Cookie"]
    assert signed_headers["Referer"] == referer
    link_headers = next(headers for url, headers in client.header_log if "/link?" in url)
    assert "MicroMessenger" not in link_headers["User-Agent"]
    row = get_store()._conn.execute("SELECT source_id, url FROM news_items").fetchone()
    assert row["source_id"] == "wechat:2c4167ebf6a527f91b54fb5c3668ba60"
    assert "sn=2c4167ebf6a527f91b54fb5c3668ba60" in row["url"]
    assert not any("signature=" in url and "sn=" in url for url in client.gets)


def test_search_html_long_link_is_fetched_when_signed_page_has_no_id(news_db):
    epoch = int(datetime(2026, 10, 10, 7, 32, tzinfo=CN_TZ).timestamp())
    search_html = _sogou_hit("10月9日ETF基金申购和赎回", epoch) + (
        f'<script>var msg_link = "{PERMANENT_WECHAT_URL}";</script>'
    )

    class SearchLinkClient(Client):
        def __init__(self):
            super().__init__(media=_text("netease_media_stale.html"), sogou=search_html)
            self.long_hits: list[str] = []

        def get(self, url, params=None, headers=None):
            if url.startswith("https://weixin.sogou.com/weixin"):
                self.gets.append(url)
                self.params.append(params)
                return Resp(self.sogou, url, headers={"set-cookie": "SNUID=sogou-snuid"})
            if url.startswith("https://weixin.sogou.com/link"):
                self.gets.append(url)
                self.params.append(params)
                return Resp(_text("sogou_link_signed.html"), url)
            if url.startswith("https://mp.weixin.qq.com/") and "signature=" in url:
                self.gets.append(url)
                self.params.append(params)
                return Resp(_text("wechat_param_error.html"), url)
            if "sn=2c4167ebf6a527f91b54fb5c3668ba60" in url:
                self.gets.append(url)
                self.params.append(params)
                self.long_hits.append(url)
                return Resp(_text("wechat_article.html"), url)
            return super().get(url, params=params, headers=headers)

    client = SearchLinkClient()
    saved = _collect(client, news_db, SATURDAY, today_trading=False, yesterday_trading=True)
    assert saved["inserted"] == 1
    assert client.long_hits == [PERMANENT_WECHAT_URL]
    row = get_store()._conn.execute("SELECT source_id, url FROM news_items").fetchone()
    assert row["source_id"] == "wechat:2c4167ebf6a527f91b54fb5c3668ba60"
    assert "sn=2c4167ebf6a527f91b54fb5c3668ba60" in row["url"]


def test_invalid_sogou_link_falls_through_to_netease(news_db):
    epoch = int(datetime(2026, 10, 10, 7, 32, tzinfo=CN_TZ).timestamp())

    class NoScript(Client):
        def get(self, url, params=None, headers=None):
            if url.startswith("https://weixin.sogou.com/link"):
                self.gets.append(url)
                self.params.append(params)
                return Resp("<html><script>var url = '';</script></html>", url)
            return super().get(url, params=params, headers=headers)

    client = NoScript(
        media=_text("netease_media.html"),
        article=_text("netease_article.html"),
        sogou=_sogou_hit("10月9日ETF基金申购和赎回", epoch),
    )
    saved = _collect(client, news_db, SATURDAY, today_trading=False, yesterday_trading=True)
    assert saved["inserted"] == 1
    assert saved["found"] is True
    assert "error" not in saved
    row = get_store()._conn.execute("SELECT source_id FROM news_items").fetchone()
    assert row["source_id"].startswith("netease:")


def test_redirect_stops_before_leaving_allowlist():
    class RedirectClient:
        def __init__(self):
            self.gets = []

        def get(self, url, params=None, headers=None):
            self.gets.append(url)
            return Resp("", url, status=302, headers={"location": "http://127.0.0.1/secret"})

    client = RedirectClient()
    with pytest.raises(RuntimeError, match="允许的站点"):
        _fetch(
            client,
            "https://weixin.sogou.com/link?url=1",
            allow_hosts={"weixin.sogou.com", "mp.weixin.qq.com"},
        )
    assert client.gets == ["https://weixin.sogou.com/link?url=1"]


def test_schedule_includes_saturday_after_friday_and_skips_sunday():
    # 缺稿提醒只在交易日早晨。周六不是缺失交易日；昨天开市时仍会安静看一眼。
    assert expects_publication(SATURDAY, False) is False
    assert expects_publication(SATURDAY, None) is False
    assert expects_publication(MONDAY, True) is True
    assert expects_publication(MONDAY, None) is True
    assert expects_publication(MONDAY, False) is False
    assert expects_publication(datetime(2026, 10, 13, 8, 0, tzinfo=CN_TZ), None) is True
    assert is_check_morning(SATURDAY, False, True) is True
    assert is_check_morning(SUNDAY, False, False) is False
    assert is_check_morning(MONDAY, True, False) is True
    morning = datetime(2026, 10, 10, 8, 0, tzinfo=CN_TZ)
    assert etf_wait_seconds(morning, pending=True) == 10 * 60
    late = datetime(2026, 10, 10, 8, 20, tzinfo=CN_TZ)
    assert etf_wait_seconds(late, pending=True) == 10 * 60
    almost = datetime(2026, 10, 10, 8, 29, 50, tzinfo=CN_TZ)
    assert etf_wait_seconds(almost, pending=True) == 30
    early = datetime(2026, 10, 10, 7, 0, tzinfo=CN_TZ)
    assert etf_wait_seconds(early, pending=False) == 30 * 60
    done = datetime(2026, 10, 10, 7, 40, tzinfo=CN_TZ)
    nxt = datetime(2026, 10, 11, 7, 30, tzinfo=CN_TZ)
    assert etf_wait_seconds(done, pending=False) == int((nxt - done).total_seconds())
    after_discovery = datetime(2026, 10, 10, 8, 50, tzinfo=CN_TZ)
    assert etf_wait_seconds(after_discovery, pending=True) == 30 * 60
    nine = datetime(2026, 10, 10, 9, 0, tzinfo=CN_TZ)
    assert etf_wait_seconds(nine, pending=True) == 30 * 60
    afternoon = datetime(2026, 10, 10, 14, 20, tzinfo=CN_TZ)
    assert etf_wait_seconds(afternoon, pending=True) == 30 * 60
    near_end = datetime(2026, 10, 10, 14, 40, tzinfo=CN_TZ)
    assert etf_wait_seconds(near_end, pending=True) == int((HARD_END - near_end).total_seconds())
    almost_hard = datetime(2026, 10, 10, 14, 59, 50, tzinfo=CN_TZ)
    assert etf_wait_seconds(almost_hard, pending=True) == 30
    after = datetime(2026, 10, 10, 15, 10, tzinfo=CN_TZ)
    assert etf_wait_seconds(after, pending=True) == int((nxt - after).total_seconds())
    assert etf_wait_seconds(after, pending=False) == int((nxt - after).total_seconds())


def test_weekend_probe_does_not_ask_calendar(monkeypatch):
    calls = []
    monkeypatch.setattr("app.news.etf_flow._fuyao_contains", lambda day: calls.append(day) or None)
    assert day_was_trading(date(2026, 10, 10)) is False
    assert calls == []
    assert day_was_trading(date(2026, 10, 9)) is None
    assert calls == [date(2026, 10, 9)]


def test_sogou_budget_caps_a_day_and_resets(tmp_path):
    path = tmp_path / "budget.json"
    start = datetime(2026, 10, 10, 8, 0, tzinfo=CN_TZ)
    opened = [sogou_begin(path, start + timedelta(minutes=21 * i)) for i in range(9)]
    assert opened == [True, True, True, True, True, True, True, True, False]
    assert sogou_begin(path, start + timedelta(minutes=10)) is False
    assert sogou_begin(path, datetime(2026, 10, 12, 8, 0, tzinfo=CN_TZ)) is True


def test_source_stays_off_without_vision_key(monkeypatch):
    monkeypatch.delenv("VISION_AI_API_KEY", raising=False)
    monkeypatch.setattr(settings, "vision_ai_api_key", "")
    monkeypatch.setenv("NEWS_ETF_FLOW_ENABLED", "true")
    assert source_configured("etf_flow") is False
    assert source_enabled("etf_flow") is False
    monkeypatch.setenv("VISION_AI_API_KEY", "vision-test-key")
    assert source_configured("etf_flow") is True
    assert source_enabled("etf_flow") is True
    monkeypatch.setenv("NEWS_ETF_FLOW_ENABLED", "false")
    assert source_enabled("etf_flow") is False
    monkeypatch.setenv("VISION_AI_BASE_URL", "https://vision.example.test/v1/")
    monkeypatch.setenv("VISION_AI_MODEL", "glm-from-env")
    monkeypatch.setattr(settings, "ai_base_url", "https://api.deepseek.com/v1")
    monkeypatch.setattr(settings, "ai_model", "deepseek-chat")
    assert vision_base_url() == "https://vision.example.test/v1"
    assert vision_model() == "glm-from-env"
    monkeypatch.delenv("VISION_AI_MODEL", raising=False)
    monkeypatch.setattr(settings, "vision_ai_model", "")
    assert vision_model() == "deepseek/deepseek-v4-flash-vision-exp"


def test_netease_ingest_feeds_hot_and_dsa_without_text_llm(news_db, monkeypatch):
    monkeypatch.setenv("NEWS_ETF_FLOW_ENABLED", "true")
    client = Client(media=_text("netease_media.html"), article=_text("netease_article.html"))
    saved = _collect(client, news_db, SATURDAY, today_trading=False, yesterday_trading=True)
    assert saved["inserted"] == 1
    assert saved["found"] is True
    assert saved["pending"] is False
    assert len(client.posts) == 4
    assert any("163.com" in url for url in client.gets)
    assert any(
        params and params.get("type") == "2" and "10月9日" in str(params.get("query") or "")
        for params in client.params
    )
    images = []
    for url, headers, body in client.posts:
        assert url == "https://tokenhub.tencentmaas.com/v1/chat/completions"
        assert headers["Authorization"] == "Bearer vision-test-key"
        encoded = json.dumps({"url": url, "headers": headers, "body": body}, ensure_ascii=False)
        assert "deepseek-secret" not in encoded
        assert "deepseek-chat" not in encoded
        assert body["model"] == "deepseek/deepseek-v4-flash-vision-exp"
        assert body["max_tokens"] >= 8192
        assert "thinking" not in body
        assert "enable_thinking" not in body
        assert "reasoning_effort" not in body
        parts = [
            part["image_url"]["url"]
            for part in body["messages"][0]["content"]
            if part["type"] == "image_url"
        ]
        assert len(parts) == 1
        images.extend(parts)
    assert images == [
        _data_url("https://nimg.ws.126.net/a.jpg"),
        _data_url("https://nimg.ws.126.net/a.jpg"),
        _data_url("https://nimg.ws.126.net/b.jpg"),
        _data_url("https://nimg.ws.126.net/b.jpg"),
    ]
    assert all(url.startswith("data:image/") for url in images)

    row = (
        get_store()
        ._conn.execute(
            "SELECT source_id, title, url, media_ids, raw_json, clean_text FROM news_items"
        )
        .fetchone()
    )
    assert row["source_id"] == "netease:L8S4S48P0556ADVD"
    assert row["title"] == "10月9日ETF基金申购和赎回"
    assert row["url"] == "https://www.163.com/dy/article/L8S4S48P0556ADVD.html"
    assert json.loads(row["media_ids"]) == [
        "https://nimg.ws.126.net/a.jpg",
        "https://nimg.ws.126.net/b.jpg",
    ]
    raw = json.loads(row["raw_json"])
    assert raw["channel"] == "netease"
    assert raw["trade_date"] == "2026-10-09"
    assert raw["extracted"]["overview"]["net_1d"] == 12.5
    assert "12.5亿元" in row["clean_text"]
    assert "evil.example" not in row["raw_json"]

    fetched = len(client.gets)
    again = _collect(client, news_db, SATURDAY, today_trading=False, yesterday_trading=True)
    assert again["found"] is True
    assert again["inserted"] == 0
    assert len(client.posts) == 4
    assert len(client.gets) == fetched

    monkeypatch.setattr("app.news.config.feed_token", lambda: "feed-secret")
    from app.api.news import dsa_feed

    feed = dsa_feed(source="etf_flow", limit=10, header_token="feed-secret")
    assert feed["name"] == "ETF领航者"
    item = feed["items"][0]
    assert item["symbols"][0] == "510050.SH"
    assert "159915.SZ" in item["symbols"]
    assert "510500.SH" in item["symbols"]
    assert "510300.SH" not in item["symbols"]
    assert len(item["symbols"]) == 8
    assert item["sectors"][:2] == ["沪深300", "中证500"]
    assert "科技" in item["sectors"]
    assert "12.5" in item["summary"]
    # 510050 以 51 开头，热榜归到 ETF。
    ranked = hot_candidates(kind="etf", limit=20)
    assert any(row.key == "510050.SH" for row in ranked)
    sectors = hot_candidates(kind="sector", limit=20)
    assert any(row.key == "科技" for row in sectors)
    ids = [source["id"] for source in health_payload()["sources"]]
    assert "etf_flow" in ids


def test_sogou_title_search_is_primary_when_netease_is_late(news_db):
    epoch = int(datetime(2026, 10, 10, 7, 32, tzinfo=CN_TZ).timestamp())
    client = Client(
        media=_text("netease_media_stale.html"),
        sogou=_sogou_hit("10月9日ETF基金申购和赎回", epoch),
        wechat=_text("wechat_article.html"),
    )
    saved = _collect(client, news_db, SATURDAY, today_trading=False, yesterday_trading=True)
    assert saved["inserted"] == 1
    assert any(
        params and params.get("type") == "2" and "10月9日" in str(params.get("query") or "")
        for params in client.params
    )
    assert any(url.startswith("https://mp.weixin.qq.com/") for url in client.gets)
    assert not any("163.com" in url for url in client.gets)
    assert not any(params and params.get("type") == "1" for params in client.params)
    row = (
        get_store()
        ._conn.execute("SELECT source_id, url, media_ids, raw_json FROM news_items")
        .fetchone()
    )
    assert row["source_id"] == "wechat:a1b2c3d4"
    assert "sn=a1b2c3d4" in row["url"]
    assert json.loads(row["media_ids"]) == [
        "https://mmbiz.qpic.cn/table1.jpg",
        "https://mmbiz.qpic.cn/table2.jpg",
    ]
    assert json.loads(row["raw_json"])["channel"] == "wechat"
    assert "not-content" not in row["raw_json"]


def test_sogou_budget_blocks_backup_before_deadline(news_db):
    budget = news_db / "news" / "etf_sogou_budget.json"
    budget.parent.mkdir(parents=True)
    budget.write_text(
        json.dumps(
            {
                "date": "2026-10-10",
                "count": 8,
                "last_at": "2026-10-10T07:00:00+08:00",
            }
        ),
        encoding="utf-8",
    )
    client = Client(media=_text("netease_media_stale.html"), sogou=_text("sogou_account.html"))
    saved = _collect(
        client,
        news_db,
        datetime(2026, 10, 10, 8, 0, tzinfo=CN_TZ),
        today_trading=False,
        yesterday_trading=True,
    )
    assert saved["found"] is False
    assert saved["pending"] is True
    assert not any("sogou.com" in url for url in client.gets)
    assert client.posts == []


def test_missing_article_alerts_at_deadline_without_numbers(news_db, monkeypatch):
    sent = []
    monkeypatch.setattr(
        settings, "dingtalk_webhook_url", "https://oapi.dingtalk.com/robot/send?access_token=test"
    )
    monkeypatch.setattr(
        "app.news.etf_flow.send_dingtalk", lambda *args, **kwargs: sent.append(args)
    )
    client = Client(media=_text("netease_media_stale.html"), sogou="<ul class='news-list2'></ul>")
    saturday = _collect(
        client,
        news_db,
        HARD_END,
        today_trading=False,
        yesterday_trading=True,
    )
    assert saturday["pending"] is False
    assert sent == []
    assert "没发文" not in json.dumps(saturday, ensure_ascii=False)
    early = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 8, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert early["pending"] is True
    assert sent == []
    nine = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 9, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert nine["pending"] is True
    assert sent == []
    soft = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 11, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert soft["found"] is False
    assert soft["pending"] is True
    assert len(sent) == 1
    assert "11:00" in sent[0][2]
    assert "尚未确认" in sent[0][2]
    assert "没发文" not in sent[0][2]
    assert "当日文章缺失" not in sent[0][2]
    assert "http" not in sent[0][2]
    rows = {row["source"]: row for row in get_store().health_rows()}
    assert "搜狗" in rows["etf_flow"]["last_error"]
    later = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 12, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert later["pending"] is True
    assert len(sent) == 1
    hard = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 15, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert hard["found"] is False
    assert hard["pending"] is False
    assert len(sent) == 2
    message = sent[1][2]
    assert "仍未确认" in message
    assert "15:00" in message
    assert "不能据此判断没发文" in message
    assert "当日文章缺失" not in message
    assert "510300" not in message
    assert "http" not in message
    rows = {row["source"]: row for row in get_store().health_rows()}
    assert "不能据此判断没发文" not in rows["etf_flow"]["last_error"]
    assert "网易" in rows["etf_flow"]["last_error"] or "搜狗" in rows["etf_flow"]["last_error"]
    _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 15, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert len(sent) == 2


def test_vision_failure_retries_then_alerts_extract(news_db, monkeypatch):
    sent = []
    monkeypatch.setattr(
        settings, "dingtalk_webhook_url", "https://oapi.dingtalk.com/robot/send?access_token=test"
    )
    monkeypatch.setattr(
        "app.news.etf_flow.send_dingtalk", lambda *args, **kwargs: sent.append(args)
    )
    client = Client(
        media=_text("netease_media.html"),
        article=_text("netease_article.html"),
        vision={"choices": [{"message": {"content": "不是表格"}}]},
    )
    early = _collect(client, news_db, SATURDAY, today_trading=False, yesterday_trading=True)
    assert early["found"] is False
    assert early["pending"] is True
    assert get_store()._conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 0
    assert sent == []
    soft = _collect(client, news_db, DEADLINE, today_trading=False, yesterday_trading=True)
    assert soft["pending"] is True
    assert "暂缺" in sent[0][2]
    assert "12.5" not in sent[0][2]
    late = _collect(client, news_db, HARD_END, today_trading=False, yesterday_trading=True)
    assert late["pending"] is False
    assert len(sent) == 2
    assert "表格抽取" in sent[1][2]
    assert "12.5" not in sent[1][2]


def test_monday_catchup_skips_sogou_and_known_article(news_db):
    client = Client(media=_text("netease_media.html"), article=_text("netease_article.html"))
    first = _collect(client, news_db, MONDAY, today_trading=True, yesterday_trading=False)
    assert first["inserted"] == 1
    assert any(
        params and params.get("type") == "2" and "10月9日" in str(params.get("query") or "")
        for params in client.params
    )
    posts = len(client.posts)
    article_gets = [url for url in client.gets if "/dy/article/" in url]
    second = _collect(client, news_db, MONDAY, today_trading=True, yesterday_trading=False)
    assert second["found"] is True
    assert second["inserted"] == 0
    assert len(client.posts) == posts
    assert [url for url in client.gets if "/dy/article/" in url] == article_gets


def test_closed_morning_and_early_window_do_not_fetch(news_db):
    class Boom:
        def get(self, *args, **kwargs):
            raise AssertionError("should not fetch")

        def post(self, *args, **kwargs):
            raise AssertionError("should not fetch")

    sunday = _collect(Boom(), news_db, SUNDAY, today_trading=False, yesterday_trading=False)
    assert sunday["skipped"] is True
    assert sunday["pending"] is False
    early = _collect(
        Boom(),
        news_db,
        datetime(2026, 10, 10, 7, 0, tzinfo=CN_TZ),
        today_trading=False,
        yesterday_trading=True,
    )
    assert early["skipped"] is True


def test_missing_vision_key_does_not_fetch(news_db, monkeypatch):
    monkeypatch.delenv("VISION_AI_API_KEY", raising=False)
    monkeypatch.setattr(settings, "vision_ai_api_key", "")

    class Boom:
        def get(self, *args, **kwargs):
            raise AssertionError("should not fetch")

    result = _collect(Boom(), news_db, SATURDAY, today_trading=False, yesterday_trading=True)
    assert result["skipped"] is True
    assert "VISION_AI_API_KEY" in result["error"]


def test_run_due_routes_etf_flow(monkeypatch):
    monkeypatch.setattr(
        "app.news.service.collect_etf_flow", lambda: {"found": True, "pending": False}
    )
    from app.news.service import run_due

    assert run_due("etf_flow")["found"] is True


def test_choose_catchup_keeps_latest_flow_when_today_is_absent():
    older = ArticleRef(
        "old",
        "10月8日ETF基金申购和赎回",
        "https://www.163.com/dy/article/OLDARTICLE123456.html",
        datetime(2026, 10, 9, 7, 36, tzinfo=CN_TZ),
        "netease",
    )
    newer = ArticleRef(
        "new",
        "10月9日ETF基金申购和赎回",
        "https://www.163.com/dy/article/L8S4S48P0556ADVD.html",
        datetime(2026, 10, 10, 7, 38, tzinfo=CN_TZ),
        "netease",
    )
    chosen, reason = choose_flow_article([older, newer], day=date(2026, 10, 12), expect=False)
    assert reason == "catchup"
    assert chosen is not None and chosen.article_id == "new"
    missing, why = choose_flow_article([older, newer], day=date(2026, 10, 12), expect=True)
    assert missing is None and why == "missing"


def test_sogou_month_day_does_not_land_in_the_future():
    html = """
    <ul><li>
      <a href="https://weixin.sogou.com/link?url=acct">ETF领航者</a>
      <a href="https://weixin.sogou.com/link?url=article1">12月31日ETF基金申购和赎回</a>
      <span>12月31日</span>
    </li></ul>
    """
    now = datetime(2026, 1, 2, 8, 0, tzinfo=CN_TZ)
    refs = parse_sogou_account(html, now)
    assert len(refs) == 1
    assert refs[0].published_at.date() == date(2025, 12, 31)
    assert refs[0].published_at.timetz().replace(tzinfo=None) >= datetime(2026, 1, 2, 7, 30).time()


def test_model_trade_date_after_publish_is_dropped_when_title_has_no_day():
    published = datetime(2026, 10, 10, 7, 38, tzinfo=CN_TZ)
    kept = apply_trade_date("无关标题", published, {"trade_date": "2026-10-11", "unit": "亿元"})
    assert kept["trade_date"] == ""
    titled = apply_trade_date(
        "10月9日ETF基金申购和赎回", published, {"trade_date": "2026-10-11"}
    )
    assert titled["trade_date"] == "2026-10-09"


def test_public_error_redacts_vision_key_and_dingtalk_token(monkeypatch):
    monkeypatch.setattr(settings, "vision_ai_api_key", "vision-test-key")
    monkeypatch.setenv("VISION_AI_API_KEY", "vision-test-key")
    text = _public_error(
        RuntimeError(
            "Bearer vision-test-key failed "
            "https://oapi.dingtalk.com/robot/send?access_token=sekret&sign=abc123"
        )
    )
    assert "vision-test-key" not in text
    assert "sekret" not in text
    assert "abc123" not in text
    assert "access_token=***" in text


def test_monday_extract_failure_does_not_alert(news_db, monkeypatch):
    sent = []
    monkeypatch.setattr(
        settings, "dingtalk_webhook_url", "https://oapi.dingtalk.com/robot/send?access_token=test"
    )
    monkeypatch.setattr(
        "app.news.etf_flow.send_dingtalk", lambda *args, **kwargs: sent.append(args)
    )
    client = Client(
        media=_text("netease_media.html"),
        article=_text("netease_article.html"),
        vision={"choices": [{"message": {"content": "不是表格"}}]},
    )
    soft = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 9, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert soft["found"] is False
    assert soft["pending"] is True
    assert sent == []
    late = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 15, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert late["found"] is False
    assert late["pending"] is False
    assert len(sent) == 1
    assert "表格" in sent[0][2]
    assert "没发文" not in sent[0][2]
    assert "当日文章缺失" not in sent[0][2]
    rows = {row["source"]: row for row in get_store().health_rows()}
    assert rows["etf_flow"]["last_error"]


def _article(title: str) -> str:
    return (
        f"<h1 class=\"post_title\">{title}</h1>"
        "<div class=\"post_body\"><img src=\"https://nimg.ws.126.net/a.jpg\"/></div>"
    )


def _media_item(docid: str, title: str, published: str) -> str:
    return (
        "<li class=\"js-item item\">"
        f"<a href=\"https://www.163.com/dy/article/{docid}.html\" class=\"title\">{title}</a>"
        f"<span class=\"time\">{published}</span>"
        "</li>"
    )


_ARCHIVE_MEDIA = (
    "<ul>"
    + _media_item("JULY07ART123456", "7月7日ETF基金申购和赎回", "2026-07-08 07:40")
    + _media_item("JUNE30ART123456", "6月30日ETF基金申购和赎回", "2026-07-01 07:40")
    + "</ul>"
)


def _sogou_hit(title: str, epoch: int) -> str:
    return (
        "<ul><li>"
        f"<a href=\"/link?url=oldarticle\">"
        f"<em><!--red_beg-->{title}<!--red_end--></em></a>"
        f"<span class=\"all-time-y2\">ETF领航者</span>"
        f"<script>document.write(timeConvert('{epoch}'))</script>"
        "</li></ul>"
    )


def _wechat(title: str) -> str:
    return (
        "<h1 id=\"activity-name\">"
        f"{title}</h1><div id=\"js_content\">"
        "<img data-src=\"https://mmbiz.qpic.cn/table.jpg\" /></div>"
    )


class ArchiveClient:
    def __init__(self, *, sogou_html: str = "<ul></ul>", wechat_html: str = ""):
        self.sogou_html = sogou_html
        self.wechat_html = wechat_html
        self.gets: list[tuple[str, dict | None]] = []
        self.posts: list = []

    def get(self, url, params=None, headers=None):
        self.gets.append((url, params))
        if url.startswith(("https://nimg.ws.126.net/", "https://mmbiz.qpic.cn/")):
            return Resp("", url, headers={"content-type": "image/jpeg"}, content=b"img")
        if url.startswith("https://www.163.com/dy/media/"):
            return Resp(_ARCHIVE_MEDIA, url)
        if "/dy/article/JULY07" in url:
            return Resp(_article("7月7日ETF基金申购和赎回"), url)
        if "/dy/article/JUNE30" in url:
            return Resp(_article("6月30日ETF基金申购和赎回"), url)
        if url.startswith("https://weixin.sogou.com/weixin"):
            return Resp(self.sogou_html, url)
        if url.startswith("https://weixin.sogou.com/link"):
            return Resp("", url, status=302, headers={"location": WECHAT_FINAL})
        if url.startswith("https://mp.weixin.qq.com/"):
            return Resp(self.wechat_html, url)
        raise AssertionError(url)

    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append(url)
        return Resp("", url, payload=_vision())


def test_backfill_dates_include_days_before_2026_07_08():
    days = backfill_dates(since="2026-06-30", until="2026-07-08")
    assert days[0] == "2026-06-30"
    assert "2026-07-07" in days
    assert "2026-07-08" in days
    assert "2026-07-04" not in days
    explicit = backfill_dates(dates="2026-07-07,2026-02-27")
    assert explicit == ["2026-07-07", "2026-02-27"]


def test_backfill_reads_netease_archive_before_2026_07_08(news_db):
    client = ArchiveClient()
    summary = backfill_etf_flow(
        client,
        dates=["2026-07-07", "2026-06-30"],
        now=datetime(2026, 10, 11, 12, 0, tzinfo=CN_TZ),
        data_dir=news_db,
    )
    assert summary["errors"] == []
    assert summary["missing"] == []
    assert summary["inserted"] == 2
    assert not any("sogou.com" in url for url, _params in client.gets)
    titles = {row["title"] for row in get_store().recent_for_feed("etf_flow", 10)}
    assert "7月7日ETF基金申购和赎回" in titles
    assert "6月30日ETF基金申购和赎回" in titles


def test_backfill_uses_wechat_archive_and_marks_missing_source(news_db):
    epoch = int(datetime(2026, 2, 28, 7, 40, tzinfo=CN_TZ).timestamp())
    client = ArchiveClient(
        sogou_html=_sogou_hit("2月27日ETF基金申购和赎回", epoch),
        wechat_html=_wechat("2月27日ETF基金申购和赎回"),
    )
    found = backfill_etf_flow(
        client,
        dates=["2026-02-27"],
        now=datetime(2026, 10, 11, 12, 0, tzinfo=CN_TZ),
        data_dir=news_db,
    )
    assert found["inserted"] == 1
    assert found["missing"] == []
    titles = {row["title"] for row in get_store().recent_for_feed("etf_flow", 10)}
    assert "2月27日ETF基金申购和赎回" in titles
    assert any(
        (params or {}).get("type") == "2" and "2月27日" in (params or {}).get("query", "")
        for _url, params in client.gets
    )
    refs = parse_sogou_articles(client.sogou_html, datetime(2026, 10, 11, tzinfo=CN_TZ))
    assert refs[0].title == "2月27日ETF基金申购和赎回"

    absent = ArchiveClient()
    later = datetime(2026, 10, 11, 13, 0, tzinfo=CN_TZ)
    missing = backfill_etf_flow(
        absent,
        dates=["2026-01-05"],
        now=later,
        data_dir=news_db,
    )
    assert missing["missing"] == ["2026-01-05"]
    status = json.loads((news_db / "news" / "etf_flow_backfill.json").read_text(encoding="utf-8"))
    assert status["dates"]["2026-01-05"] == MISSING_SOURCE
    again = ArchiveClient()

    def boom(self, url, params=None, headers=None):
        raise AssertionError(url)

    again.get = boom.__get__(again, ArchiveClient)  # type: ignore[method-assign]
    skipped = backfill_etf_flow(
        again,
        dates=["2026-01-05"],
        now=later + timedelta(hours=1),
        data_dir=news_db,
    )
    assert skipped["skipped"] == ["2026-01-05"]
    assert skipped["missing"] == []


def test_backfill_cli_passes_dates_before_floor(news_db, monkeypatch, capsys):
    captured: dict = {}

    def fake(**kwargs):
        captured.update(kwargs)
        return {"inserted": 0, "duplicate": 0, "missing": [], "deferred": [], "errors": [], "skipped": []}

    monkeypatch.setattr("app.news.etf_flow.backfill_etf_flow", fake)
    code = main(["--data-dir", str(news_db), "--since", "2026-06-30", "--until", "2026-07-07"])
    assert code == 0
    assert "2026-06-30" in captured["dates"]
    assert "2026-07-07" in captured["dates"]
    assert "2026-07-04" not in captured["dates"]
    assert captured["retry_missing"] is False
    printed = json.loads(capsys.readouterr().out)
    assert printed["errors"] == []
    assert printed["missing"] == []


def test_discovery_polls_today_title_until_the_sogou_cap(news_db):
    client = Client(media=_text("netease_media_stale.html"), sogou="<ul></ul>")
    slots = ((7, 30), (7, 40), (7, 50), (8, 0), (8, 10), (8, 20))
    for hour, minute in slots:
        saved = _collect(
            client,
            news_db,
            datetime(2026, 10, 10, hour, minute, tzinfo=CN_TZ),
            today_trading=False,
            yesterday_trading=True,
        )
        assert saved["pending"] is True
    queries = [params for params in client.params if params and params.get("type") == "2"]
    dated = [item for item in queries if "10月9日ETF基金申购和赎回" in str(item.get("query") or "")]
    broad = [item for item in queries if item.get("query") == "ETF领航者 ETF基金申购和赎回"]
    assert len(queries) == 6
    assert len(dated) == 5
    assert len(broad) == 1
    assert not any(params and params.get("type") == "1" for params in client.params)
    for hour, minute in ((8, 30), (9, 0)):
        saved = _collect(
            client,
            news_db,
            datetime(2026, 10, 10, hour, minute, tzinfo=CN_TZ),
            today_trading=False,
            yesterday_trading=True,
        )
        assert saved["pending"] is True
    late = [params for params in client.params if params and params.get("type") == "2"]
    assert len(late) == 8
    blocked = _collect(
        client,
        news_db,
        datetime(2026, 10, 10, 9, 40, tzinfo=CN_TZ),
        today_trading=False,
        yesterday_trading=True,
    )
    assert blocked["pending"] is True
    assert len([params for params in client.params if params and params.get("type") == "2"]) == 8
    assert any("163.com" in url for url in client.gets)


def test_soft_miss_then_recovered_notice(news_db, monkeypatch):
    sent = []
    monkeypatch.setattr(
        settings, "dingtalk_webhook_url", "https://oapi.dingtalk.com/robot/send?access_token=test"
    )
    monkeypatch.setattr(
        "app.news.etf_flow.send_dingtalk", lambda *args, **kwargs: sent.append(args)
    )
    client = Client(media=_text("netease_media_stale.html"), sogou="<ul class='news-list2'></ul>")
    soft = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 11, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert soft["pending"] is True
    assert len(sent) == 1
    assert "尚未确认" in sent[0][2]
    assert "没发文" not in sent[0][2]
    client.media = _text("netease_media.html")
    client.article = _text("netease_article.html")
    saved = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 12, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert saved["inserted"] == 1
    assert len(sent) == 2
    assert "已补采" in sent[1][2]
    assert "12.5" not in sent[1][2]
    assert "http" not in sent[1][2]
    again = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 13, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert again["found"] is True
    assert again["inserted"] == 0
    assert len(sent) == 2


def test_recovery_when_sogou_clock_is_the_trade_date(news_db, monkeypatch):
    sent = []
    monkeypatch.setattr(
        settings, "dingtalk_webhook_url", "https://oapi.dingtalk.com/robot/send?access_token=test"
    )
    monkeypatch.setattr(
        "app.news.etf_flow.send_dingtalk", lambda *args, **kwargs: sent.append(args)
    )
    client = Client(media=_text("netease_media_stale.html"), sogou="<ul></ul>")
    soft = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 11, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert soft["pending"] is True
    assert len(sent) == 1
    epoch = int(datetime(2026, 10, 9, 7, 40, tzinfo=CN_TZ).timestamp())
    client.sogou = _sogou_hit("10月9日ETF基金申购和赎回", epoch)
    client.wechat = _text("wechat_article.html")
    budget = json.loads((news_db / "news" / "etf_sogou_budget.json").read_text(encoding="utf-8"))
    budget["broad"] = True
    budget["broad_pending"] = False
    (news_db / "news" / "etf_sogou_budget.json").write_text(
        json.dumps(budget), encoding="utf-8"
    )
    saved = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 12, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert saved["inserted"] == 1
    assert len(sent) == 2
    assert "已补采" in sent[1][2]
    published = get_store()._conn.execute("SELECT published_at FROM news_items").fetchone()
    assert published["published_at"].startswith("2026-10-09")


def test_backfill_after_alert_sends_recovery(news_db, monkeypatch):
    sent = []
    monkeypatch.setattr(
        settings, "dingtalk_webhook_url", "https://oapi.dingtalk.com/robot/send?access_token=test"
    )
    monkeypatch.setattr(
        "app.news.etf_flow.send_dingtalk", lambda *args, **kwargs: sent.append(args)
    )
    client = Client(media=_text("netease_media_stale.html"), sogou="<ul></ul>")
    _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 11, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert len(sent) == 1
    filler = Client(media=_text("netease_media.html"), article=_text("netease_article.html"))
    summary = backfill_etf_flow(
        filler,
        dates=["2026-10-09"],
        now=datetime(2026, 10, 10, 12, 0, tzinfo=CN_TZ),
        data_dir=news_db,
    )
    assert summary["inserted"] == 1
    assert summary["errors"] == []
    assert len(sent) == 2
    assert "已补采" in sent[1][2]
    assert "12.5" not in sent[1][2]


def _short_wechat_html(*, published: datetime) -> str:
    ct = str(int(published.timestamp()))
    return (
        "<h1 id=\"activity-name\">10月9日ETF基金申购和赎回</h1>"
        "<script>"
        "var msg_link = \"https://mp.weixin.qq.com/s?__biz=MzAbCdEf&amp;mid=9&amp;idx=1\";"
        f"var sn = \"a1b2c3d4\"; var ct = \"{ct}\";"
        "</script>"
        "<div id=\"js_content\"><img data-src=\"https://mmbiz.qpic.cn/table1.jpg\" /></div>"
    )


def test_short_wechat_link_restores_sn_before_parse():
    short = "https://mp.weixin.qq.com/s/AbCdEfGhIj"
    html = _short_wechat_html(published=datetime(2026, 10, 10, 7, 31, tzinfo=CN_TZ))
    ref = ArticleRef("", "10月9日ETF基金申购和赎回", short, SATURDAY, "wechat")
    with pytest.raises(ExtractFailedError, match="缺少 id"):
        parse_wechat_article(html, short, ref)
    resolved = resolve_wechat_article_url(html, short)
    assert "__biz=MzAbCdEf" in resolved
    assert "mid=9" in resolved
    assert "idx=1" in resolved
    assert "sn=a1b2c3d4" in resolved
    page = parse_wechat_article(html, resolved, ref)
    assert page.article_id == "a1b2c3d4"
    assert page.images == ["https://mmbiz.qpic.cn/table1.jpg"]
    kept = resolve_wechat_article_url(
        "var sn = \"ffffffff\";",
        "https://mp.weixin.qq.com/s?__biz=abc&mid=9&idx=1&sn=a1b2c3d4",
    )
    assert "sn=a1b2c3d4" in kept
    assert "ffffffff" not in kept


def test_template_wechat_url_yields_to_real_sn_and_create_time():
    """正文先出现 ${window.*} 模板时，不能挡住后面的真实 sn 和 create_time。"""
    html = """
    <em id="publish_time" class="rich_media_meta rich_media_meta_text"></em>
    <script>
    var msg_link = "https://mp.weixin.qq.com/s?__biz=${window.biz}&mid=${window.mid}&idx=${window.idx}&sn=${window.sn}";
    biz: 'MzAbCdEf',
    mid: '2247490079',
    idx: '1',
    sn: '2c4167ebf6a527f91b54fb5c3668ba60',
    create_time: '2026-10-14 07:31'
    </script>
    """
    short = "https://mp.weixin.qq.com/s/BCGKcAs8apIND10N5QFwwA"
    resolved = resolve_wechat_article_url(html, short)
    assert "window." not in resolved
    assert "%24%7B" not in resolved
    assert "__biz=MzAbCdEf" in resolved
    assert "mid=2247490079" in resolved
    assert "idx=1" in resolved
    assert wechat_article_id(resolved) == "2c4167ebf6a527f91b54fb5c3668ba60"
    placeholder = (
        "https://mp.weixin.qq.com/s?__biz=${window.biz}&mid=${window.mid}"
        "&idx=${window.idx}&sn=${window.sn}"
    )
    overridden = resolve_wechat_article_url(html, placeholder)
    assert wechat_article_id(overridden) == "2c4167ebf6a527f91b54fb5c3668ba60"
    assert "window." not in overridden
    published = wechat_published_at(html)
    assert published == datetime(2026, 10, 14, 7, 31, tzinfo=CN_TZ)


# ── 微信 URL 补采: httpx 被挡时 curl_cffi 一次回退 ──────────────────────────
# 微信对数据中心 IP 会回 200 的「环境异常」页: 正文壳子在, 发布时间读不出来。
# 产线在此处只报「缺少发布时间」, 用户没有任何自救办法 —— 本拍加一次 curl 回退。


def _blocked_wechat_html() -> str:
    """读不出 publish_time / ct / create_time 的拦截页（结构同微信环境异常页）。"""
    return (
        "<html><body><div class=\"weui-msg\">"
        "<p>环境异常</p><p>完成验证后即可继续访问</p>"
        "</div></body></html>"
    )


def test_ingest_wechat_url_curl_cffi_fallback_stores(news_db, monkeypatch):
    """httpx 缺发布时间 → curl_cffi 补一次 → 照常入库（走 _store_page 整条后段）。"""
    published = datetime(2026, 10, 10, 7, 31, tzinfo=CN_TZ)
    client = Client(media="", wechat=_blocked_wechat_html())
    calls: list[str] = []

    def fake_curl(url: str):
        calls.append(url)
        return _short_wechat_html(published=published), url

    monkeypatch.setattr("app.news.etf_flow._fetch_wechat_html_via_curl_cffi", fake_curl)
    short = "https://mp.weixin.qq.com/s/AbCdEfGhIj"
    saved = ingest_wechat_url(short, client, now=published + timedelta(hours=3), data_dir=news_db)

    assert len(calls) == 1, "回退只允许一次"
    assert saved["inserted"] == 1
    assert saved["found"] is True
    row = get_store()._conn.execute(
        "SELECT source_id, url, published_at, raw_json FROM news_items"
    ).fetchone()
    # 入库结果与「httpx 一次就成功」的短链测完全一致: 回退不改变后段语义。
    assert row["source_id"] == "wechat:a1b2c3d4"
    assert "sn=a1b2c3d4" in row["url"]
    assert row["published_at"].startswith("2026-10-10T07:31:00")
    assert json.loads(row["raw_json"])["trade_date"] == "2026-10-09"
    status = json.loads((news_db / "news" / "etf_flow_backfill.json").read_text(encoding="utf-8"))
    assert status["dates"]["2026-10-09"] == "已入库"


def test_ingest_wechat_url_curl_cffi_fallback_still_extract_fail(news_db, monkeypatch):
    """curl 也拿不到发布时间 → 仍然 EXTRACT_FAIL，且**不入库**（不假绿）。"""
    client = Client(media="", wechat=_blocked_wechat_html())
    calls: list[str] = []

    def fake_curl(url: str):
        calls.append(url)
        return _blocked_wechat_html(), url

    monkeypatch.setattr("app.news.etf_flow._fetch_wechat_html_via_curl_cffi", fake_curl)
    with pytest.raises(ExtractFailedError, match=r"缺少发布时间[\s\S]*curl_cffi 回退失败"):
        ingest_wechat_url("https://mp.weixin.qq.com/s/AbCdEfGhIj", client, data_dir=news_db)

    assert len(calls) == 1
    assert get_store()._conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 0


def test_ingest_wechat_url_curl_cffi_fallback_exception_not_swallowed(news_db, monkeypatch):
    """curl 自己抛错（网络/指纹不支持）不能吞成「HTTP 200 无事发生」。"""
    client = Client(media="", wechat=_blocked_wechat_html())

    def boom(url: str):
        raise ExtractFailedError("curl_cffi 请求失败: Could not resolve host")

    monkeypatch.setattr("app.news.etf_flow._fetch_wechat_html_via_curl_cffi", boom)
    with pytest.raises(ExtractFailedError, match=r"缺少发布时间[\s\S]*curl_cffi 回退失败"):
        ingest_wechat_url("https://mp.weixin.qq.com/s/AbCdEfGhIj", client, data_dir=news_db)
    assert get_store()._conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 0


def test_ingest_wechat_url_skips_curl_when_httpx_already_has_published(news_db, monkeypatch):
    """httpx 已经读出发布时间就不重拉：能用就别多打一次外部请求。"""
    published = datetime(2026, 10, 10, 7, 31, tzinfo=CN_TZ)
    client = Client(media="", wechat=_short_wechat_html(published=published))
    calls: list[str] = []

    monkeypatch.setattr(
        "app.news.etf_flow._fetch_wechat_html_via_curl_cffi",
        lambda url: calls.append(url) or (_ for _ in ()).throw(AssertionError("不该回退")),
    )
    saved = ingest_wechat_url(
        "https://mp.weixin.qq.com/s/AbCdEfGhIj", client, now=published + timedelta(hours=3), data_dir=news_db
    )
    assert calls == []
    assert saved["inserted"] == 1


def test_curl_wechat_helper_rejects_foreign_host(monkeypatch):
    """curl 只服务 mp.weixin.qq.com；别的域名一律拒，避免做成通用抓取通道。"""
    from app.news.etf_flow import _fetch_wechat_html_via_curl_cffi

    monkeypatch.setattr(
        "curl_cffi.requests.get",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该发请求")),
    )
    with pytest.raises(ExtractFailedError, match=r"地址无效"):
        _fetch_wechat_html_via_curl_cffi("https://evil.example/s/abc")


def test_manual_short_link_stores_like_daily_article(news_db):
    published = datetime(2026, 10, 10, 7, 31, tzinfo=CN_TZ)
    client = Client(media="", wechat=_short_wechat_html(published=published))
    short = "https://mp.weixin.qq.com/s/AbCdEfGhIj"
    saved = ingest_wechat_url(
        short,
        client,
        now=published + timedelta(hours=3),
        data_dir=news_db,
    )
    assert saved["inserted"] == 1
    assert saved["found"] is True
    row = get_store()._conn.execute(
        "SELECT source_id, title, url, media_ids, raw_json, published_at FROM news_items"
    ).fetchone()
    assert row["source_id"] == "wechat:a1b2c3d4"
    assert row["title"] == "10月9日ETF基金申购和赎回"
    assert "sn=a1b2c3d4" in row["url"]
    assert "__biz=MzAbCdEf" in row["url"]
    assert "mid=9" in row["url"]
    assert "idx=1" in row["url"]
    raw = json.loads(row["raw_json"])
    assert raw["channel"] == "wechat"
    assert raw["trade_date"] == "2026-10-09"
    assert raw["extracted"]["overview"]["net_1d"] == 12.5
    assert json.loads(row["media_ids"]) == ["https://mmbiz.qpic.cn/table1.jpg"]
    assert row["published_at"].startswith("2026-10-10T07:31:00")
    status = json.loads((news_db / "news" / "etf_flow_backfill.json").read_text(encoding="utf-8"))
    assert status["dates"]["2026-10-09"] == "已入库"
    again = ingest_wechat_url(short, client, now=published + timedelta(hours=4), data_dir=news_db)
    assert again["found"] is True
    assert again["inserted"] == 0
    with pytest.raises(ExtractFailedError, match=r"mp\.weixin\.qq\.com"):
        ingest_wechat_url("https://evil.example/s/abc", client, data_dir=news_db)


def test_cli_url_ingests_short_link(news_db, monkeypatch, capsys):
    seen: dict = {}

    def fake(url, client=None, **kwargs):
        seen["url"] = url
        seen["data_dir"] = kwargs.get("data_dir")
        return {"found": True, "pending": False, "inserted": 1, "duplicate": 0}

    monkeypatch.setattr("app.news.etf_flow.ingest_wechat_url", fake)
    code = main(["--data-dir", str(news_db), "--url", "https://mp.weixin.qq.com/s/AbCdEfGhIj"])
    assert code == 0
    assert seen["url"] == "https://mp.weixin.qq.com/s/AbCdEfGhIj"
    assert seen["data_dir"] == news_db
    assert json.loads(capsys.readouterr().out)["inserted"] == 1
    mixed = main(
        ["--data-dir", str(news_db), "--url", "https://mp.weixin.qq.com/s/x", "--dates", "2026-10-09"]
    )
    assert mixed == 2


def test_etf_flow_ingest_api_rejects_foreign_host_and_accepts_url(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.news import router
    from app.services.api_gateway import required_scope

    assert required_scope("POST", "/api/news/etf-flow/ingest") is None
    app = FastAPI()
    app.include_router(router)
    http = TestClient(app)
    rejected = http.post("/api/news/etf-flow/ingest", json={"url": "https://evil.example/s/abc"})
    assert rejected.status_code == 400
    assert "mp.weixin.qq.com" in rejected.json()["detail"]

    seen: dict = {}

    def fake(url, client=None, **kwargs):
        seen["url"] = url
        return {"found": True, "pending": False, "inserted": 1, "duplicate": 0}

    monkeypatch.setattr("app.news.etf_flow.ingest_wechat_url", fake)
    accepted = http.post(
        "/api/news/etf-flow/ingest",
        json={"url": "https://mp.weixin.qq.com/s/AbCdEfGhIj"},
    )
    assert accepted.status_code == 200
    assert accepted.json()["inserted"] == 1
    assert seen["url"] == "https://mp.weixin.qq.com/s/AbCdEfGhIj"


# 已核对的发布节奏，只作离线对照，不请求这些地址。
_KNOWN_PUBLICATION = (
    ("2026-11-13", "2026-11-16T07:21:00+08:00", "https://mp.weixin.qq.com/s/9xcmKUL6IA6kwUidN7udxA"),
    ("2026-11-18", "2026-11-19T07:30:00+08:00", "https://mp.weixin.qq.com/s/5Ri_kKOXT9nznTwGG2x1eA"),
    ("2026-11-19", "2026-11-20T07:30:00+08:00", "https://mp.weixin.qq.com/s/L7AB-TWGapeo_haD5EJZrQ"),
)
MONDAY_DUE = datetime(2026, 10, 12, 7, 40, tzinfo=CN_TZ)


def test_stat_date_follows_next_business_morning_not_saturday():
    assert day_was_trading(date(2026, 11, 14)) is False
    assert previous_trading_day(date(2026, 11, 16)) == date(2026, 11, 13)
    assert next_business_day(date(2026, 11, 13)) == date(2026, 11, 16)
    assert expected_trade_day(datetime(2026, 11, 16, 7, 40, tzinfo=CN_TZ)) == date(2026, 11, 13)
    assert expected_trade_day(datetime(2026, 11, 24, 7, 40, tzinfo=CN_TZ)) == date(2026, 11, 23)
    for stat, published, url in _KNOWN_PUBLICATION:
        assert url.startswith("https://mp.weixin.qq.com/s/")
        moment = datetime.fromisoformat(published)
        title = (
            f"{date.fromisoformat(stat).month}月{date.fromisoformat(stat).day}日ETF基金申购和赎回"
        )
        assert trade_date_from_title(title, moment) == stat
        assert next_business_day(date.fromisoformat(stat)) == moment.date()
        assert moment.date() != date(2026, 11, 14)


def test_holiday_expects_the_prior_open_day(monkeypatch):
    closed = {date(2026, 10, 14)}

    def fake(day):
        if day in closed:
            return False
        return None

    monkeypatch.setattr("app.news.etf_flow._fuyao_contains", fake)
    thursday = datetime(2026, 10, 15, 7, 40, tzinfo=CN_TZ)
    assert previous_trading_day(thursday.date()) == date(2026, 10, 13)
    assert expects_publication(datetime(2026, 10, 14, 8, 0, tzinfo=CN_TZ), False) is False
    assert is_check_morning(datetime(2026, 10, 14, 8, 0, tzinfo=CN_TZ), False, True) is True


def test_sogou_empty_and_html_change_are_not_unpublished(news_db):
    assert classify_sogou_page("<ul class='news-list2'></ul>") == "empty"
    changed = "<html><body><div>10月9日ETF基金申购和赎回</div></body></html>"
    assert classify_sogou_page(changed) == "html_changed"
    empty = _collect(
        Client(media=_text("netease_media_stale.html"), sogou="<ul class='news-list2'></ul>"),
        news_db,
        MONDAY_DUE,
        today_trading=True,
        yesterday_trading=False,
    )
    assert empty["inserted"] == 0
    assert "sogou_empty" in empty["outcome"]
    assert "netease_stale" in empty["outcome"]
    assert get_store()._conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 0
    changed_result = _collect(
        Client(media=_text("netease_media_stale.html"), sogou=changed),
        news_db,
        datetime(2026, 10, 13, 8, 0, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=True,
    )
    assert "sogou_html_changed" in changed_result["outcome"]


def test_captcha_keeps_url_and_quota_exhaustion_retries_it(news_db):
    epoch = int(datetime(2026, 10, 12, 7, 32, tzinfo=CN_TZ).timestamp())

    class CaptchaClient(Client):
        def get(self, url, params=None, headers=None):
            if url.startswith("https://weixin.sogou.com/link"):
                self.gets.append(url)
                self.params.append(params)
                return Resp(
                    "",
                    url,
                    status=302,
                    headers={"location": "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?id=1"},
                )
            return super().get(url, params=params, headers=headers)

    client = CaptchaClient(
        media=_text("netease_media_stale.html"),
        sogou=_sogou_hit("10月9日ETF基金申购和赎回", epoch),
    )
    saved = _collect(client, news_db, MONDAY_DUE, today_trading=True, yesterday_trading=False)
    assert saved["inserted"] == 0
    assert saved["outcome"] == "wechat_captcha"
    assert "缺少 id" not in json.dumps(saved, ensure_ascii=False)
    discovered = json.loads(
        (news_db / "news" / "etf_flow_discovered.json").read_text(encoding="utf-8")
    )
    stored_url = discovered["items"]["2026-10-09"]["url"]
    assert "link" in stored_url
    searches = [params for params in client.params if params and params.get("type") == "2"]
    assert len(searches) == 1

    budget = news_db / "news" / "etf_sogou_budget.json"
    state = json.loads(budget.read_text(encoding="utf-8"))
    state["count"] = 8
    state["live_discovery"] = 6
    state["live_late"] = 2
    budget.write_text(json.dumps(state), encoding="utf-8")
    client.wechat = _text("wechat_article.html")

    def article_get(self, url, params=None, headers=None):
        if url.startswith("https://weixin.sogou.com/link"):
            self.gets.append(url)
            self.params.append(params)
            return Resp("", url, status=302, headers={"location": WECHAT_FINAL})
        return Client.get(self, url, params=params, headers=headers)

    client.get = article_get.__get__(client, CaptchaClient)
    retry = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 8, 10, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert retry["inserted"] == 1
    assert len([params for params in client.params if params and params.get("type") == "2"]) == 1
    row = get_store()._conn.execute("SELECT source_id, raw_json FROM news_items").fetchone()
    assert row["source_id"].startswith("wechat:")
    raw = json.loads(row["raw_json"])
    assert raw["account"] == "ETF领航者"
    assert raw["trade_date"] == "2026-10-09"
    assert raw["discover_via"] == "discovered"


def test_stale_netease_and_cross_source_same_stat_day(news_db):
    older = ArticleRef(
        "old",
        "10月8日ETF基金申购和赎回",
        "https://www.163.com/dy/article/OLDARTICLE123456.html",
        datetime(2026, 10, 9, 7, 36, tzinfo=CN_TZ),
        "netease",
    )
    friday = ArticleRef(
        "new",
        "10月9日ETF基金申购和赎回",
        "https://www.163.com/dy/article/L8S4S48P0556ADVD.html",
        datetime(2026, 10, 10, 7, 38, tzinfo=CN_TZ),
        "netease",
    )
    picked = select_stat_article([older], date(2026, 10, 9))
    assert picked is None
    picked = select_stat_article([older, friday], date(2026, 10, 9))
    assert picked is not None and picked.article_id == "new"

    epoch = int(datetime(2026, 10, 12, 7, 32, tzinfo=CN_TZ).timestamp())
    client = Client(
        media=_text("netease_media_stale.html"),
        sogou=_sogou_hit("10月9日ETF基金申购和赎回", epoch),
        wechat=_text("wechat_article.html"),
    )
    first = _collect(client, news_db, MONDAY_DUE, today_trading=True, yesterday_trading=False)
    assert first["inserted"] == 1
    posts = len(client.posts)
    client.sogou = "<ul class='news-list2'></ul>"
    client.media = _text("netease_media.html")
    client.article = _text("netease_article.html")
    second = _collect(
        client,
        news_db,
        datetime(2026, 10, 12, 8, 10, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=False,
    )
    assert second["found"] is True
    assert second["inserted"] == 0
    assert len(client.posts) == posts
    assert get_store()._conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 1


def test_request_success_does_not_advance_new_article_time(news_db, monkeypatch):
    clock = {"at": datetime(2026, 10, 12, 8, 0, tzinfo=CN_TZ)}

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            moment = clock["at"]
            if tz is None:
                return moment.replace(tzinfo=None)
            return moment.astimezone(tz)

    monkeypatch.setattr("app.news.store.datetime", Frozen)
    monkeypatch.setattr("app.news.etf_flow._cn_now", lambda: clock["at"])
    stale = _collect(
        Client(media=_text("netease_media_stale.html"), sogou="<ul></ul>"),
        news_db,
        clock["at"],
        today_trading=True,
        yesterday_trading=False,
    )
    assert stale["inserted"] == 0
    rows = {row["source"]: row for row in get_store().health_rows()}
    assert rows.get("etf_flow") is None or not rows["etf_flow"]["last_ok_at"]
    probe = json.loads((news_db / "news" / "etf_flow_probe.json").read_text(encoding="utf-8"))
    assert probe["last_request_ok"] is True
    assert "last_article_at" not in probe

    clock["at"] = datetime(2026, 10, 12, 8, 10, tzinfo=CN_TZ)
    epoch = int(clock["at"].timestamp())
    inserted = _collect(
        Client(
            media=_text("netease_media.html"),
            article=_text("netease_article.html"),
            sogou=_sogou_hit("10月9日ETF基金申购和赎回", epoch),
            wechat=_text("wechat_article.html"),
        ),
        news_db,
        clock["at"],
        today_trading=True,
        yesterday_trading=False,
    )
    assert inserted["inserted"] == 1
    rows = {row["source"]: row for row in get_store().health_rows()}
    stamped = rows["etf_flow"]["last_ok_at"]
    assert stamped.startswith("2026-10-12T08:10")
    probe = json.loads((news_db / "news" / "etf_flow_probe.json").read_text(encoding="utf-8"))
    assert probe["last_article_at"].startswith("2026-10-12T08:10")

    clock["at"] = datetime(2026, 10, 12, 9, 0, tzinfo=CN_TZ)
    again = _collect(
        Client(media=_text("netease_media.html"), article=_text("netease_article.html")),
        news_db,
        clock["at"],
        today_trading=True,
        yesterday_trading=False,
    )
    assert again["inserted"] == 0
    assert again["found"] is True
    rows = {row["source"]: row for row in get_store().health_rows()}
    assert rows["etf_flow"]["last_ok_at"] == stamped
    probe = json.loads((news_db / "news" / "etf_flow_probe.json").read_text(encoding="utf-8"))
    assert probe["last_article_at"].startswith("2026-10-12T08:10")


def test_manual_url_still_ingests_and_dedups_same_stat_day(news_db):
    published = datetime(2026, 10, 10, 7, 31, tzinfo=CN_TZ)
    client = Client(media="", wechat=_short_wechat_html(published=published))
    saved = ingest_wechat_url(
        "https://mp.weixin.qq.com/s/AbCdEfGhIj",
        client,
        now=published + timedelta(hours=3),
        data_dir=news_db,
    )
    assert saved["inserted"] == 1
    posts = len(client.posts)
    netease = Client(
        media=_text("netease_media.html"),
        article=_text("netease_article.html"),
        sogou="<ul></ul>",
    )
    again = _collect(
        netease,
        news_db,
        MONDAY_DUE,
        today_trading=True,
        yesterday_trading=False,
    )
    assert again["found"] is True
    assert again["inserted"] == 0
    assert netease.posts == []
    assert len(client.posts) == posts
    assert get_store()._conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 1


def _vision_on(day: str) -> dict:
    payload = _vision()
    message = payload["choices"][0]["message"]
    message["content"] = message["content"].replace("1999-01-01", day)
    return payload


def test_resolve_stat_date_covers_title_images_and_calendar_edges():
    from app.news.etf_flow import resolve_stat_date

    published = datetime(2026, 10, 10, 7, 38, tzinfo=CN_TZ)
    agreed = resolve_stat_date(
        "10月9日ETF基金申购和赎回",
        published,
        ["2026-10-09", "2026-10-09"],
        [],
    )
    assert agreed["trade_date"] == "2026-10-09"
    assert agreed["basis"] == "title_and_images"
    assert agreed["review"] is False

    one_image = resolve_stat_date(
        "10月9日ETF基金申购和赎回",
        published,
        ["2026-10-08"],
        [],
    )
    assert one_image["trade_date"] == "2026-10-09"
    assert one_image["basis"] == "title"
    assert one_image["image_trade_dates"] == ["2026-10-08"]

    missing = resolve_stat_date("10月9日ETF基金申购和赎回", published, ["", "not-a-date"], [])
    assert missing["trade_date"] == "2026-10-09"
    assert missing["basis"] == "title"

    conflict = resolve_stat_date(
        "10月9日ETF基金申购和赎回",
        published,
        ["2026-10-08", "2026-10-08", "2026-10-07", "2026-10-07"],
        [],
    )
    assert conflict["review"] is True
    assert conflict["trade_date"] == ""

    monday = datetime(2026, 11, 16, 7, 21, tzinfo=CN_TZ)
    friday = resolve_stat_date("11月13日ETF基金申购和赎回", monday, [], [])
    assert friday["trade_date"] == "2026-11-13"
    assert friday["trade_date"] != "2026-11-15"

    new_year = datetime(2026, 1, 2, 7, 40, tzinfo=CN_TZ)
    rolled = resolve_stat_date("12月31日ETF基金申购和赎回", new_year, ["2026-12-31", "2026-12-31"], [])
    assert rolled["trade_date"] == "2025-12-31"
    assert rolled["basis"] == "title"

    holiday_publish = datetime(2026, 10, 8, 7, 30, tzinfo=CN_TZ)
    holiday = resolve_stat_date("9月30日ETF基金申购和赎回", holiday_publish, [], [])
    assert holiday["trade_date"] == "2026-09-30"
    assert holiday["trade_date"] != "2026-10-07"


def test_wrong_july_title_keeps_november_image_date_and_audit(news_db):
    from app.news.etf_flow import ArticlePage, DateReviewError, _store_page, _stored_flow_dates

    published = datetime(2026, 11, 24, 7, 30, tzinfo=CN_TZ)
    page = ArticlePage(
        article_id="c7b9e4de756424ae3f82f70033759bff",
        title="7月3日ETF基金申购和赎回",
        url=(
            "https://mp.weixin.qq.com/s?__biz=abc&mid=2247490369"
            "&idx=1&sn=c7b9e4de756424ae3f82f70033759bff"
        ),
        published_at=published,
        images=[
            "https://mmbiz.qpic.cn/table1.jpg",
            "https://mmbiz.qpic.cn/table2.jpg",
            "https://mmbiz.qpic.cn/table3.jpg",
            "https://mmbiz.qpic.cn/table5.jpg",
        ],
        channel="wechat",
    )
    client = Client(media="", vision=_vision_on("2026-11-23"))
    saved = _store_page(client, page, root=news_db, discover_via="manual_url")
    assert saved["inserted"] == 1
    row = get_store()._conn.execute(
        "SELECT title, raw_json FROM news_items"
    ).fetchone()
    assert row["title"] == "7月3日ETF基金申购和赎回"
    raw = json.loads(row["raw_json"])
    assert raw["trade_date"] == "2026-11-23"
    assert raw["stat_decision"]["basis"] == "image_consensus"
    assert raw["stat_decision"]["title_trade_date"] == "2026-07-03"
    assert raw["stat_decision"]["image_trade_dates"].count("2026-11-23") == 4
    assert "2026-11-23" in _stored_flow_dates()
    assert "2026-07-03" not in _stored_flow_dates()

    bare = ArticlePage(
        article_id="another-sn",
        title="7月3日ETF基金申购和赎回",
        url="https://mp.weixin.qq.com/s?__biz=abc&mid=1&idx=1&sn=another-sn",
        published_at=published,
        images=["https://mmbiz.qpic.cn/table1.jpg", "https://mmbiz.qpic.cn/table2.jpg"],
        channel="wechat",
    )
    with pytest.raises(DateReviewError, match="待核对"):
        _store_page(
            Client(media="", vision=_vision_on("1999-01-01")),
            bare,
            root=news_db,
            discover_via="manual_url",
        )
    assert get_store()._conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 1


def test_neighbor_article_links_do_not_replace_this_mid():
    html = """
    <a id="js_preview_article_prev" href="https://mp.weixin.qq.com/s?__biz=abc&amp;mid=111&amp;idx=1&amp;sn=aaaaaaaa">上一篇</a>
    <h1 id="activity-name">11月20日ETF基金申购和赎回</h1>
    <script>var mid = "2247490359"; var sn = "e1f08dab755711062595f0552c8a6f2f";</script>
    <div id="js_content">统计日见配图</div>
    <a id="js_preview_article_next" href="https://mp.weixin.qq.com/s?__biz=abc&amp;mid=999&amp;idx=1&amp;sn=bbbbbbbb">下一篇 7月3日</a>
    """
    resolved = resolve_wechat_article_url(html, "https://mp.weixin.qq.com/s/xR91IFVkRvK-iPR5OsuVfA")
    assert "mid=2247490359" in resolved
    assert "sn=e1f08dab755711062595f0552c8a6f2f" in resolved
    assert "mid=111" not in resolved
    assert "mid=999" not in resolved
    published = datetime(2026, 11, 23, 7, 21, tzinfo=CN_TZ)
    from app.news.etf_flow import body_trade_dates

    assert body_trade_dates(html, published) == []


def test_broad_sogou_search_can_confirm_a_mistitled_article(news_db):
    published = datetime(2026, 11, 24, 7, 40, tzinfo=CN_TZ)
    epoch = int(published.timestamp())
    wrong = _sogou_hit("7月3日ETF基金申购和赎回", epoch)

    class Switch(Client):
        def get(self, url, params=None, headers=None):
            query = str((params or {}).get("query") or "")
            if "7月" in query or query == "ETF领航者 ETF基金申购和赎回":
                self.sogou = wrong if query.split(" ", 1)[-1] == "ETF基金申购和赎回" else "<ul></ul>"
                if query == "ETF领航者 ETF基金申购和赎回":
                    self.sogou = wrong
                elif "11月23日" in query:
                    self.sogou = "<ul class='news-list2'></ul>"
            return super().get(url, params=params, headers=headers)

    client = Switch(
        media=_text("netease_media_stale.html"),
        sogou="<ul class='news-list2'></ul>",
        wechat=_text("wechat_article.html").replace("10月9日", "7月3日"),
        vision=_vision_on("2026-11-23"),
    )
    morning = datetime(2026, 11, 24, 7, 30, tzinfo=CN_TZ)
    first = _collect(client, news_db, morning, today_trading=True, yesterday_trading=True)
    assert first["inserted"] == 0
    later = _collect(
        client,
        news_db,
        datetime(2026, 11, 24, 7, 40, tzinfo=CN_TZ),
        today_trading=True,
        yesterday_trading=True,
    )
    assert later["inserted"] == 1
    row = get_store()._conn.execute("SELECT title, raw_json FROM news_items").fetchone()
    assert row["title"] == "7月3日ETF基金申购和赎回"
    raw = json.loads(row["raw_json"])
    assert raw["trade_date"] == "2026-11-23"
    assert raw["stat_decision"]["basis"] == "image_consensus"
    queries = [params.get("query") for params in client.params if params and params.get("type") == "2"]
    assert "ETF领航者 11月23日ETF基金申购和赎回" in queries
    assert "ETF领航者 ETF基金申购和赎回" in queries


def _vision_message(trade_date) -> dict:
    """线上视觉接口的 chat completion 形状。日期用模型会回的原文，不预填 ISO。"""
    body = {
        "trade_date": trade_date,
        "unit": "亿元",
        "overview": {
            "has_total_row": True,
            "total_row_label": "全市场合计",
            "net_1d": 1.5,
            "net_5d": 2,
            "net_20d": -1,
        },
        "broad_index": [],
        "categories": [{"name": "科技", "net_1d": 1, "net_5d": 1, "net_20d": 1}],
        "etfs": [{"name": "规模甲", "code": "510300", "net_1d": 1, "net_5d": 1, "net_20d": 1}],
    }
    return {"choices": [{"message": {"content": json.dumps(body, ensure_ascii=False)}}]}


def test_printed_month_day_survives_vision_parse_and_store(news_db):
    from app.news.etf_flow import (
        ArticlePage,
        DateReviewError,
        _call_vision,
        _store_page,
        parse_vision_response,
    )

    payload = _vision_message("11月23日")
    parsed = parse_vision_response(payload)
    assert parsed["trade_date"] == "11月23日"
    assert parsed["overview"]["net_1d"] == 1.5

    published = datetime(2026, 11, 24, 7, 30, tzinfo=CN_TZ)
    images = [f"https://mmbiz.qpic.cn/table{index}.jpg" for index in (1, 2, 3, 5)]
    client = Client(media="", vision=payload)
    seen = _call_vision(client, images)
    assert seen["image_trade_dates"] == ["11月23日"] * 4
    assert "2026-11-23" not in seen["image_trade_dates"]

    page = ArticlePage(
        article_id="c7b9e4de756424ae3f82f70033759bff",
        title="7月3日ETF基金申购和赎回",
        url=(
            "https://mp.weixin.qq.com/s?__biz=abc&mid=2247490369"
            "&idx=1&sn=c7b9e4de756424ae3f82f70033759bff"
        ),
        published_at=published,
        images=images,
        channel="wechat",
    )
    saved = _store_page(Client(media="", vision=payload), page, root=news_db, discover_via="manual_url")
    assert saved["inserted"] == 1
    row = get_store()._conn.execute("SELECT title, raw_json FROM news_items").fetchone()
    assert row["title"] == "7月3日ETF基金申购和赎回"
    raw = json.loads(row["raw_json"])
    assert raw["trade_date"] == "2026-11-23"
    assert raw["stat_decision"]["basis"] == "image_consensus"
    assert raw["stat_decision"]["image_date_text"] == ["11月23日"] * 4
    assert raw["stat_decision"]["image_trade_dates"] == ["2026-11-23"] * 4
    assert raw["stat_decision"]["title_trade_date"] == "2026-07-03"
    assert "2026-07-03" not in raw["trade_date"]

    blank = _vision_message(None)
    lone = ArticlePage(
        article_id="blank-sn",
        title="7月3日ETF基金申购和赎回",
        url="https://mp.weixin.qq.com/s?__biz=abc&mid=1&idx=1&sn=blank-sn",
        published_at=published,
        images=images[:2],
        channel="wechat",
    )
    with pytest.raises(DateReviewError, match="待核对"):
        _store_page(Client(media="", vision=blank), lone, root=news_db, discover_via="manual_url")
    assert get_store()._conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 1

    class Split(Client):
        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append((url, headers, json))
            # 每张图请求两次。前两张都回 11月23日，后两张都回 11月20日。
            image_index = (len(self.posts) - 1) // 2
            day = "11月23日" if image_index < 2 else "11月20日"
            return Resp("", url, payload=_vision_message(day))

    clash = ArticlePage(
        article_id="clash-sn",
        title="7月3日ETF基金申购和赎回",
        url="https://mp.weixin.qq.com/s?__biz=abc&mid=1&idx=1&sn=clash-sn",
        published_at=published,
        images=images,
        channel="wechat",
    )
    with pytest.raises(DateReviewError, match="待核对"):
        _store_page(Split(media=""), clash, root=news_db, discover_via="manual_url")
    assert get_store()._conn.execute("SELECT COUNT(*) FROM news_items").fetchone()[0] == 1


def test_call_vision_stops_remaining_images_when_total_budget_exhausted(monkeypatch):
    from app.news import etf_flow as ef

    clock = {"t": 100.0}
    monkeypatch.setattr(ef.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(ef, "EXTRACT_TIME_BUDGET_S", 5.0)
    monkeypatch.setattr(ef, "vision_api_key", lambda: "vision-test-key")
    calls: list[str] = []

    def fake_batch(client, images, key, *, deadline=None):
        calls.append(images[0])
        clock["t"] += 6.0
        return {
            "trade_date": "",
            "unit": "亿元",
            "overview": {"net_1d": 1.0, "net_5d": None, "net_20d": None},
            "broad_index": [],
            "categories": [],
            "etfs": [],
        }, False

    monkeypatch.setattr(ef, "_vision_batch", fake_batch)
    with pytest.raises(ef.ExtractBudgetExceededError, match="预算"):
        ef._call_vision(
            object(),
            ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"],
        )
    assert calls == ["https://nimg.ws.126.net/a.jpg"]


def test_post_vision_budget_prevents_retry_sleep(monkeypatch):
    from app.news import etf_flow as ef

    clock = {"t": 100.0}
    monkeypatch.setattr(ef.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(
        ef.time,
        "sleep",
        lambda seconds: (_ for _ in ()).throw(AssertionError(f"should not sleep {seconds}")),
    )

    class Slow:
        def post(self, *args, **kwargs):
            raise httpx.ReadTimeout("slow")

    with pytest.raises(ef.ExtractBudgetExceededError):
        ef._post_vision(Slow(), {}, "test-key", deadline=101.0)


def test_collect_etf_flow_time_budget_returns_pending(news_db, monkeypatch):
    from app.news import etf_flow as ef

    def exhausted(*args, **kwargs):
        raise ef.ExtractBudgetExceededError("单次抽取超出总时长预算")

    monkeypatch.setattr(ef, "_pull", exhausted)
    result = _collect(
        Client(media=""), news_db, MONDAY,
        today_trading=True, yesterday_trading=True,
    )
    assert result["pending"] is True
    assert result["outcome"] == "time_budget"
    assert "预算" in result["error"]


def test_backfill_time_budget_defers_day(news_db, monkeypatch):
    from app.news import etf_flow as ef

    day = "2026-10-09"
    ref = ArticleRef(
        "budget-id",
        "10月9日ETF基金申购和赎回",
        "https://www.163.com/dy/article/BUDGETID.html",
        datetime(2026, 10, 10, 8, 0, tzinfo=CN_TZ),
        "netease",
    )
    monkeypatch.setattr(ef, "_netease_refs", lambda client: ([ref], None))
    monkeypatch.setattr(
        ef,
        "_ingest_ref",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            ef.ExtractBudgetExceededError("单次抽取超出总时长预算")
        ),
    )
    summary = ef.backfill_etf_flow(
        Client(media=""),
        dates=[day],
        now=datetime(2026, 10, 10, 9, 0, tzinfo=CN_TZ),
        data_dir=news_db,
    )
    assert summary["deferred"] == [day]
    assert summary["errors"] == []
    assert summary["missing"] == []


def test_missing_source_same_day_cooldown_retries_and_limits(news_db, monkeypatch):
    from app.news import etf_flow as ef

    base = datetime(2026, 10, 10, 10, 0, tzinfo=CN_TZ)
    day = "2026-10-10"
    calls: list[str] = []

    def no_refs(client):
        calls.append("refs")
        return ([], None)

    monkeypatch.setattr(ef, "_netease_refs", no_refs)
    monkeypatch.setattr(ef, "_search_wechat_archive", lambda *args, **kwargs: (None, False))

    first = ef.backfill_etf_flow(
        Client(media=""), dates=[day], now=base, data_dir=news_db,
    )
    assert first["missing"] == [day]
    status_path = Path(news_db) / "news" / "etf_flow_backfill.json"
    doc = json.loads(status_path.read_text(encoding="utf-8"))
    assert doc["dates"][day] == ef.MISSING_SOURCE
    assert doc["missing_retries"][day]["recorded_date"] == "2026-10-10"
    assert doc["missing_retries"][day]["retries"] == 0

    calls.clear()
    within = ef.backfill_etf_flow(
        Client(media=""), dates=[day], now=base + timedelta(hours=1), data_dir=news_db,
    )
    assert within["skipped"] == [day]
    assert within["missing"] == []
    assert calls == []

    calls.clear()
    retry1 = ef.backfill_etf_flow(
        Client(media=""), dates=[day],
        now=base + timedelta(hours=2, seconds=1), data_dir=news_db,
    )
    assert retry1["missing"] == [day] and retry1["skipped"] == []
    assert calls == ["refs"]
    doc = json.loads(status_path.read_text(encoding="utf-8"))
    assert doc["missing_retries"][day]["retries"] == 1

    retry2 = ef.backfill_etf_flow(
        Client(media=""), dates=[day],
        now=base + timedelta(hours=4, seconds=2), data_dir=news_db,
    )
    assert retry2["missing"] == [day]
    doc = json.loads(status_path.read_text(encoding="utf-8"))
    assert doc["missing_retries"][day]["retries"] == ef.MISSING_SOURCE_MAX_RETRIES

    calls.clear()
    limited = ef.backfill_etf_flow(
        Client(media=""), dates=[day],
        now=base + timedelta(hours=6, seconds=2), data_dir=news_db,
    )
    assert limited["skipped"] == [day]
    assert calls == []

    calls.clear()
    next_day = ef.backfill_etf_flow(
        Client(media=""), dates=[day],
        now=base + timedelta(days=1), data_dir=news_db,
    )
    assert next_day["skipped"] == [day]
    assert calls == []


def test_missing_source_retry_success_clears_cooldown_state(news_db, monkeypatch):
    from app.news import etf_flow as ef

    base = datetime(2026, 10, 10, 10, 0, tzinfo=CN_TZ)
    day = "2026-10-10"
    monkeypatch.setattr(ef, "_netease_refs", lambda client: ([], None))
    monkeypatch.setattr(ef, "_search_wechat_archive", lambda *args, **kwargs: (None, False))
    ef.backfill_etf_flow(Client(media=""), dates=[day], now=base, data_dir=news_db)

    ref = ArticleRef(
        "retry-ok",
        "10月10日ETF基金申购和赎回",
        "https://www.163.com/dy/article/RETRYOK.html",
        datetime(2026, 10, 10, 8, 0, tzinfo=CN_TZ),
        "netease",
    )
    monkeypatch.setattr(ef, "_netease_refs", lambda client: ([ref], None))
    monkeypatch.setattr(ef, "_ingest_ref", lambda *args, **kwargs: {"inserted": 1, "duplicate": 0})

    summary = ef.backfill_etf_flow(
        Client(media=""), dates=[day],
        now=base + timedelta(hours=2, seconds=1), data_dir=news_db,
    )
    assert summary["inserted"] == 1
    doc = json.loads(
        (Path(news_db) / "news" / "etf_flow_backfill.json").read_text(encoding="utf-8")
    )
    assert doc["dates"][day] == "已入库"
    assert day not in doc.get("missing_retries", {})


def test_post_vision_clamps_request_timeout_to_remaining_budget(monkeypatch):
    from app.news import etf_flow as ef

    clock = {"t": 100.0}
    monkeypatch.setattr(ef.time, "monotonic", lambda: clock["t"])
    captured = []

    class Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    class Capture:
        def post(self, url, headers=None, json=None, timeout=None):
            captured.append(timeout)
            return Resp()

    payload = ef._post_vision(Capture(), {"model": "test-model"}, "test-key", deadline=130.0)
    assert payload == {"ok": True}
    assert len(captured) == 1
    timeout = captured[0]
    assert timeout is not ef.VISION_HTTP_TIMEOUT
    assert timeout.read <= 30.0
    assert timeout.connect <= 10.0
    assert timeout.write <= 30.0
    assert timeout.pool <= 10.0


def _etf_rows(count: int, *, start: int = 0) -> list[dict]:
    rows = []
    for n in range(start, start + count):
        code = "159928" if n == 0 else f"159{n:03d}"
        rows.append(
            {
                "name": f"测试ETF{n:03d}",
                "code": code,
                "net_1d": round((n + 1) * 0.13, 2),
                "net_5d": round(-(n + 1) * 0.21, 2),
                "net_20d": round((n + 1) * 0.34, 2),
            }
        )
    return rows


def _etf_payload(count: int, *, start: int = 0) -> dict:
    return {
        "trade_date": "2026-10-09",
        "unit": "亿元",
        "overview": {"net_1d": 12.5, "net_5d": 20.0, "net_20d": -3.0},
        "broad_index": [
            {"name": "沪深300", "code": "000300", "net_1d": 9.0, "net_5d": None, "net_20d": None}
        ],
        "categories": [
            {"name": f"测试分类{i}", "net_1d": float(i + 1), "net_5d": None, "net_20d": None}
            for i in range(8)
        ],
        "etfs": _etf_rows(count, start=start),
    }


def _vision_answer(payload: dict) -> dict:
    return {
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": json.dumps(payload, ensure_ascii=False)},
            }
        ]
    }


def test_etf_flow_keeps_127_etfs_through_vision_and_ingest(news_db, monkeypatch):
    payload = _etf_payload(127)
    answer = _vision_answer(payload)

    normalized = normalize_flow(payload)
    assert len(normalized["etfs"]) == 127
    assert "159928" in {row["code"] for row in normalized["etfs"]}
    assert len(parse_vision_response(answer)["etfs"]) == 127

    monkeypatch.setenv("NEWS_ETF_FLOW_ENABLED", "true")
    client = Client(
        media=_text("netease_media.html"),
        article=_text("netease_article.html"),
        vision=answer,
    )
    saved = _collect(client, news_db, SATURDAY, today_trading=False, yesterday_trading=True)
    assert saved["inserted"] == 1

    row = get_store()._conn.execute("SELECT raw_json FROM news_items").fetchone()
    raw = json.loads(row["raw_json"])
    stored = raw["extracted"]["etfs"]
    assert len(stored) == 127
    by_code = {item["code"]: item for item in stored}
    assert by_code["159928"]["net_1d"] == 0.13
    assert by_code["159928"]["net_5d"] == -0.21
    assert by_code["159928"]["net_20d"] == 0.34

    from app.fund_flow.etf_inflow import _extracted_flows

    mapped = _extracted_flows(raw["extracted"])
    assert mapped["159928"] == {"net_1d": 0.13, "net_5d": -0.21, "net_20d": 0.34}


def test_etf_cap_truncates_above_max_etf_with_warning(news_db, caplog):
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    count = MAX_ETF + 20
    payload = _etf_payload(count)
    extracted = normalize_flow(payload)
    assert len(extracted["etfs"]) == MAX_ETF
    assert extracted["etfs"][0]["code"] == "159928"
    assert extracted["etfs"][-1]["code"] == _etf_rows(count)[MAX_ETF - 1]["code"]
    assert f"抽取到 {count} 只 ETF" in caplog.text
    assert f"MAX_ETF={MAX_ETF}" in caplog.text

    caplog.clear()
    left = _etf_payload(MAX_ETF)
    right = _etf_payload(MAX_ETF, start=6)
    agreed = agree_flow_signs(left, right)
    assert len(agreed["etfs"]) == MAX_ETF
    assert f"超过上限 MAX_ETF={MAX_ETF}" in caplog.text

    caplog.clear()
    merged = merge_flows([_etf_payload(count)])
    assert len(merged["etfs"]) == MAX_ETF
    assert f"抽取到 {count} 只 ETF" in caplog.text


def test_partial_truncated_etf_json_retries_with_higher_budget(news_db):
    partial = {
        "choices": [
            {
                "finish_reason": "length",
                "message": {
                    "content": '{"trade_date":"2026-10-09","unit":"亿元","overview":{"net_1d":1.0},"etfs":[{"name":"测试ETF000","code":"159928","net_1d":0.',
                    "reasoning_content": "思考",
                },
            }
        ]
    }
    full = _vision_answer(_etf_payload(127))

    class Seq(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            return Resp("", url, payload=partial if len(self.posts) == 1 else full)

    client = Seq()
    extracted = _call_vision(client, ["https://nimg.ws.126.net/a.jpg"])
    assert len(extracted["etfs"]) == 127
    assert len(client.posts) == 2
    assert [body["max_tokens"] for body in client.posts] == [
        VISION_OCR_MAX_TOKENS,
        VISION_LENGTH_MAX_TOKENS,
    ]
    assert client.posts[0]["model"] == client.posts[1]["model"]


_ETF_IMAGE_URLS = [
    "https://nimg.ws.126.net/image?url=https%3A%2F%2Fmmbiz.qpic.cn%2Fmmbiz_jpg%2F"
    f"etfflowtest{i}.jpg&thumbnail=660x2147483647&quality=80&type=jpg"
    for i in range(12)
]


def _raw_for_etf_flow(count: int) -> dict:
    return {
        "article_id": "TESTARTICLE123456",
        "channel": "netease",
        "account": "ETF领航者",
        "discover_via": "网易财经",
        "title": "10月9日ETF基金申购和赎回",
        "trade_date": "2026-10-09",
        "stat_decision": {
            "title_trade_date": "2026-10-09",
            "vision_trade_date": "2026-10-09",
            "review": False,
            "title_reliable": True,
        },
        "images": list(_ETF_IMAGE_URLS),
        "via": "vision",
        "extracted": normalize_flow(_etf_payload(count)),
    }


def test_etf_flow_300_etfs_survive_fit_raw_store_and_sqlite_json_extract(news_db):
    from app.fund_flow import etf_inflow
    from app.news import etf_flow as ef

    raw = _raw_for_etf_flow(300)
    fitted = ef._fit_raw(raw)
    encoded = json.dumps(fitted, ensure_ascii=False)
    assert len(encoded) <= ef._RAW_BUDGET
    assert len(fitted["extracted"]["etfs"]) == 300

    store = get_store()
    status = store.insert_item(
        source="etf_flow",
        source_id="netease:TESTARTICLE123456",
        published_at=datetime(2026, 10, 9, 7, 40, tzinfo=CN_TZ),
        author="ETF领航者",
        title="10月9日ETF基金申购和赎回",
        clean_text="ETF 申赎摘要",
        raw=fitted,
        content_hash="hash-300-etf",
        url="https://www.163.com/dy/article/TESTARTICLE123456.html",
        level="flow",
        media_ids=list(_ETF_IMAGE_URLS),
        extra={},
        mentions=[],
    )
    assert status == "inserted"

    row = store._conn.execute(
        "SELECT raw_json FROM news_items WHERE source_id = ?",
        ("netease:TESTARTICLE123456",),
    ).fetchone()
    assert row is not None
    raw_json = row["raw_json"]
    # 真实 300 只 ETF 整条 raw 超过旧 24,000 上限；这里同时验证没有被 store 切片。
    assert len(raw_json) > 24_000
    stored = json.loads(raw_json)
    assert len(stored["extracted"]["etfs"]) == 300
    assert {item["code"] for item in stored["extracted"]["etfs"]} == {
        item["code"] for item in _etf_rows(300)
    }

    rows = etf_inflow._navigator_rows(store._conn, "2026-10-09")
    assert len(rows) == 1
    loaded = etf_inflow._load_raw(rows[0]["raw_json"])
    assert loaded is not None
    mapped = etf_inflow._extracted_flows(loaded["extracted"])
    assert {item["code"] for item in _etf_rows(300)} <= set(mapped)
    assert len(mapped) >= 300
    assert mapped["159928"] == {"net_1d": 0.13, "net_5d": -0.21, "net_20d": 0.34}


def test_fit_raw_measures_whole_clone_and_shrinks_to_budget(news_db, monkeypatch, caplog):
    from app.news import etf_flow as ef

    caplog.set_level("WARNING", logger="app.news.etf_flow")
    raw = _raw_for_etf_flow(300)
    monkeypatch.setattr(ef, "_RAW_BUDGET", 6_000)

    fitted = ef._fit_raw(raw)
    encoded = json.dumps(fitted, ensure_ascii=False)
    assert len(encoded) <= 6_000
    assert json.loads(encoded) == fitted
    assert 0 < len(fitted["extracted"]["etfs"]) < 300
    assert "159299" in {item["code"] for item in fitted["extracted"]["etfs"]}
    assert "超过预算" in caplog.text
    assert "从 300 只缩到" in caplog.text


def test_fit_raw_when_clearing_etfs_still_exceeds_budget_keeps_valid_json(
    news_db, monkeypatch, caplog
):
    from app.news import etf_flow as ef

    caplog.set_level("WARNING", logger="app.news.etf_flow")
    raw = _raw_for_etf_flow(300)
    monkeypatch.setattr(ef, "_RAW_BUDGET", 2_000)

    fitted = ef._fit_raw(raw)
    encoded = json.dumps(fitted, ensure_ascii=False)
    assert json.loads(encoded) == fitted
    assert len(encoded) <= 2_000
    assert fitted["extracted"]["etfs"] == []
    assert "清空 etfs 后仍超过预算" in caplog.text


def test_raw_budget_fits_store_limit_for_etf_flow():
    from app.news import etf_flow as ef
    from app.news import store as news_store

    limit = news_store._raw_limit_for("etf_flow")
    assert limit >= 80_000
    assert limit >= ef._RAW_BUDGET
    assert news_store._raw_limit_for("cls") == 24_000


def test_normalize_flow_keeps_duplicate_named_categories_and_broad():
    payload = _etf_payload(1)
    payload["broad_index"] = [
        {"name": "沪深300", "net_1d": 1.0, "net_5d": None, "net_20d": None},
        {"name": "沪深300", "net_1d": 2.0, "net_5d": None, "net_20d": None},
    ]
    payload["categories"] = [
        {"name": "宽基指数", "net_1d": 3.0, "net_5d": None, "net_20d": None},
        {"name": "宽基指数", "net_1d": 4.0, "net_5d": None, "net_20d": None},
    ]

    extracted = normalize_flow(payload)
    assert [row["net_1d"] for row in extracted["broad_index"]] == [1.0, 2.0]
    assert [row["net_1d"] for row in extracted["categories"]] == [3.0, 4.0]


def test_rows_parse_has_generous_bounded_limit():
    from app.news import etf_flow as ef

    parsed = ef._rows(_etf_rows(5_000), with_code=True)
    assert len(parsed) == ef.MAX_BROAD + ef.MAX_ETF
    assert len(normalize_flow(_etf_payload(ef.MAX_ETF))["etfs"]) == ef.MAX_ETF


def test_cap_etfs_warning_reports_deduped_count(caplog):
    from app.news import etf_flow as ef

    caplog.set_level("WARNING", logger="app.news.etf_flow")
    unique = _etf_rows(ef.MAX_ETF + 10)
    rows = unique + [dict(row) for row in unique[:10]]
    capped = ef._cap_etfs(rows)

    assert len(capped) == ef.MAX_ETF
    assert f"去重后抽取到 {ef.MAX_ETF + 10} 只 ETF" in caplog.text
    assert f"去重前 {len(rows)} 行" in caplog.text


_CONFLICT_NAMES = {
    "512980": "传媒ETF",
    "159905": "深红利ETF",
    "159859": "生物医药ETF",
    "510230": "金融ETF",
}


def _conflict_doc(values: dict[str, dict]) -> dict:
    """构造已规范化的 ETF 抽取结果；非冲突字段保持同值，避免额度裁剪干扰。"""
    etfs = []
    for code, fields in values.items():
        row = {
            "name": _CONFLICT_NAMES.get(code, f"ETF{code}"),
            "code": code,
            "net_1d": None,
            "net_5d": -1.0,
            "net_20d": -2.0,
        }
        row.update(fields)
        etfs.append(row)
    return {
        "trade_date": "2026-12-22",
        "unit": "亿元",
        "overview": {"net_1d": 5.0, "net_5d": 6.0, "net_20d": 7.0},
        "broad_index": [],
        "categories": [],
        "etfs": etfs,
    }


def _flow_by_code(extracted: dict) -> dict[str, dict]:
    return {row["code"]: row for row in extracted["etfs"]}


def _patch_reads(monkeypatch, answers):
    calls: list[dict] = []

    def fake(client, images, key, model, *, max_tokens=None, deadline=None):
        index = len(calls)
        calls.append({"model": model, "max_tokens": max_tokens, "deadline": deadline})
        item = answers[index] if index < len(answers) else answers[-1]
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, tuple):
            return item
        return item, False, False

    monkeypatch.setattr(ef, "_read_vision", fake)
    return calls


def _conflict_warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING" and "ETF申赎核对冲突" in record.getMessage()
    ]


def test_values_conflict_rules():
    assert ef._values_conflict(None, None) is False
    assert ef._values_conflict(None, -0.01) is False
    assert ef._values_conflict(-0.01, None) is False
    assert ef._values_conflict(0.0, 0.0) is False
    assert ef._values_conflict(0.01, 0.01) is False
    assert ef._values_conflict(0.01, 0.0100000001) is False
    assert ef._values_conflict(0.0, 0.01) is True
    assert ef._values_conflict(0.01, 0.0) is True
    assert ef._values_conflict(0.0, -0.04) is True
    assert ef._values_conflict(0.01, -0.01) is True
    assert ef._values_conflict(0.01, 0.07) is True
    assert ef._values_conflict("0.0", "0.01") is True
    assert ef._values_conflict(float("nan"), 0.01) is False
    assert ef._values_conflict(float("inf"), 0.01) is False
    assert ef._values_conflict("坏值", 0.01) is False


def test_agree_fields_flags_zero_and_magnitude_conflicts():
    agreed = ef._agree_fields({"net_1d": 0.0}, {"net_1d": 0.01})
    assert agreed["net_1d"] is None
    agreed = ef._agree_fields({"net_1d": 0.0}, {"net_1d": -0.04})
    assert agreed["net_1d"] is None
    agreed = ef._agree_fields({"net_1d": None}, {"net_1d": -0.01})
    assert agreed["net_1d"] == -0.01
    agreed = ef._agree_fields({"net_1d": 0.01}, {"net_1d": 0.07})
    assert agreed["net_1d"] is None
    agreed = ef._agree_fields({"net_1d": 0.01}, {"net_1d": 0.0100000001})
    assert agreed["net_1d"] == 0.01
    agreed = ef._agree_fields({"net_1d": 0.0}, {"net_1d": 0.0})
    assert agreed["net_1d"] == 0.0


def test_pick_num_rejects_tiny_value_conflicts():
    assert ef._pick_num({"net_1d": 0, "day": 0.01}, "net_1d", "day") is None
    assert ef._pick_num({"net_1d": 1, "day": -1}, "net_1d", "day") is None
    assert ef._pick_num({"net_1d": 0.0, "day": -0.04}, "net_1d", "day") is None
    assert ef._pick_num({"net_1d": 0.01, "day": 0.01}, "net_1d", "day") == 0.01
    assert ef._pick_num({"net_1d": 0, "day": 0}, "net_1d", "day") == 0.0


def test_majority_value_requires_two_matching_votes():
    assert ef._majority_value([0.0, 0.0, 0.01]) == 0.0
    assert ef._majority_value([0.0, 0.01, 0.01]) == 0.01
    assert ef._majority_value([0.01, -0.01, -0.01]) == -0.01
    assert ef._majority_value([0.01, 0.07, 0.07]) == 0.07
    assert ef._majority_value([0.0, 0.01, None]) is None
    assert ef._majority_value([0.01, -0.01, None]) is None
    assert ef._majority_value([0.01, 0.07, None]) is None
    assert ef._majority_value([0.01, 0.07, 0.02]) is None
    assert ef._majority_value([None, None, None]) is None
    assert ef._majority_value([0.01, None, None]) is None
    assert ef._majority_value([0.01, 0.0100000001, 0.07]) == 0.01


def test_majority_value_never_votes_conflicting_tiny_values():
    assert ef._majority_value([0.0, 1e-10]) is None
    assert ef._majority_value([0.0, 1e-10, 5.0]) is None
    assert ef._majority_value([0.0, 1e-10, 1e-10]) == 1e-10
    assert ef._majority_value([1e-10, -1e-10]) is None
    assert ef._majority_value([1e-10, -1e-10, 5.0]) is None
    assert ef._majority_value([1e-10, -1e-10, -1e-10]) == -1e-10
    assert ef._majority_value([-0.0, 0.0]) == 0.0
    assert repr(ef._majority_value([-0.0, 0.0])) == "0.0"


@pytest.mark.parametrize(
    ("first", "second", "third", "expected"),
    [
        (0.0, 1e-10, None, None),
        (0.0, 1e-10, 5.0, None),
        (0.0, 1e-10, 1e-10, 1e-10),
        (1e-10, -1e-10, None, None),
        (1e-10, -1e-10, 5.0, None),
        (1e-10, -1e-10, -1e-10, -1e-10),
    ],
)
def test_agree_flow_reads_tiny_value_conflict_end_to_end(first, second, third, expected):
    left = _conflict_doc({"512980": {"net_1d": first}})
    right = _conflict_doc({"512980": {"net_1d": second}})
    left["overview"]["net_1d"] = first
    right["overview"]["net_1d"] = second
    if third is None:
        agreed, conflicts = ef.agree_flow_reads(left, right)
    else:
        third_doc = _conflict_doc({"512980": {"net_1d": third}})
        third_doc["overview"]["net_1d"] = third
        agreed, conflicts = ef.agree_flow_reads(left, right, third_doc)
    assert _flow_by_code(agreed)["512980"]["net_1d"] == expected
    assert agreed["overview"]["net_1d"] == expected
    last = [item for item in conflicts if item["field"] == "net_1d"]
    assert {item["section"] for item in last} == {"overview", "etfs"}
    assert all(item["value"] == expected for item in last)


def test_agree_cleans_non_numeric_and_negative_zero():
    for bad in (float("nan"), True, "N/A"):
        agreed = ef._agree_fields({"net_1d": bad}, {"net_1d": 0.01})
        assert agreed["net_1d"] == 0.01
        merged = ef._agree_one_with_conflicts(
            {"name": "A", "code": "512980", "net_1d": bad},
            {"name": "A", "code": "512980", "net_1d": 0.01},
            None,
            section="etfs",
            conflicts=None,
        )
        assert merged["net_1d"] == 0.01
    agreed_zero = ef._agree_fields({"net_1d": -0.0}, {"net_1d": 0.0})
    assert repr(agreed_zero["net_1d"]) == "0.0"
    left = _conflict_doc({"512980": {"net_1d": None}})
    right = _conflict_doc({"512980": {"net_1d": 0.01}})
    left["overview"]["net_1d"] = float("nan")
    right["overview"]["net_1d"] = 0.01
    agreed, _ = ef.agree_flow_reads(left, right)
    assert agreed["overview"]["net_1d"] == 0.01
    assert _flow_by_code(agreed)["512980"]["net_1d"] == 0.01


def test_agree_rows_dedupes_left_duplicate_identity():
    left = [
        {"code": "512980", "name": "A", "net_1d": 1.0},
        {"code": "512980", "name": "A", "net_1d": 2.0},
    ]
    right = [{"code": "512980", "name": "A", "net_1d": 1.0}]
    third = [{"code": "512980", "name": "A", "net_1d": 2.0}]
    conflicts: list[dict] = []
    agreed = ef._agree_rows_with_conflicts(
        left, right, third, section="etfs", conflicts=conflicts
    )
    assert len(agreed) == 1
    assert agreed[0]["net_1d"] == 1.0
    assert conflicts == []


def test_pick_num_requires_explicit_period_keys():
    assert ef._pick_num({"net_1d": 1.0, "net_5d": 2.0}, ("net_1d",)) == 1.0
    assert ef._pick_num({"net_1d": 1.0, "net_5d": 2.0}, "net_1d") == 1.0
    assert ef._pick_num({"net_1d": 1.0, "net_5d": 2.0}) is None
    assert ef._pick_num({"net_1d": 1.0, "day": 2.0}, "net_1d", "day") is None
    assert ef._pick_num({"net_1d": 1.0, "day": 1.0}, "net_1d", "day") == 1.0


def test_agree_flow_reads_collects_conflicts_and_third_votes():
    first = _conflict_doc(
        {
            "512980": {"net_1d": 0.0},
            "159905": {"net_1d": 0.0},
            "159859": {"net_1d": None},
            "510230": {"net_1d": 0.0},
        }
    )
    second = _conflict_doc(
        {
            "512980": {"net_1d": 0.01},
            "159905": {"net_1d": 0.07},
            "159859": {"net_1d": -0.01},
            "510230": {"net_1d": -0.04},
        }
    )
    third = _conflict_doc(
        {
            "512980": {"net_1d": 0.01},
            "159905": {"net_1d": 0.07},
            "159859": {"net_1d": 0.99},
            "510230": {"net_1d": -0.04},
        }
    )

    agreed, conflicts = ef.agree_flow_reads(first, second, third)
    rows = _flow_by_code(agreed)
    assert rows["512980"]["net_1d"] == 0.01
    assert rows["159905"]["net_1d"] == 0.07
    assert rows["159859"]["net_1d"] == -0.01
    assert rows["510230"]["net_1d"] == -0.04
    assert {(item["code"], item["field"]) for item in conflicts} == {
        ("512980", "net_1d"),
        ("159905", "net_1d"),
        ("510230", "net_1d"),
    }
    assert all(item["value"] is not None for item in conflicts)

    agreed_two, conflicts_two = ef.agree_flow_reads(first, second)
    rows_two = _flow_by_code(agreed_two)
    assert rows_two["512980"]["net_1d"] is None
    assert rows_two["159905"]["net_1d"] is None
    assert rows_two["159859"]["net_1d"] == -0.01
    assert rows_two["510230"]["net_1d"] is None
    assert len(conflicts_two) == 3
    assert all(item["value"] is None for item in conflicts_two)
    assert all(len(item["candidates"]) == 3 for item in conflicts_two)

    signs = ef.agree_flow_signs(first, second)
    signs_rows = _flow_by_code(signs)
    assert signs_rows["512980"]["net_1d"] is None
    assert signs_rows["159905"]["net_1d"] is None
    assert signs_rows["159859"]["net_1d"] == -0.01
    assert signs_rows["510230"]["net_1d"] is None


def test_vision_batch_one_without_conflicts_calls_vision_twice(news_db, monkeypatch, caplog):
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    first = _conflict_doc(
        {
            "512980": {"net_1d": 0.01},
            "159859": {"net_1d": None},
            "510230": {"net_1d": -0.04},
        }
    )
    second = _conflict_doc(
        {
            "512980": {"net_1d": 0.0100000001},
            "159859": {"net_1d": -0.01},
            "510230": {"net_1d": -0.04},
        }
    )
    calls = _patch_reads(monkeypatch, [first, second, AssertionError("不应有第三次读取")])

    result, empty = ef._vision_batch_one(
        object(),
        ["https://nimg.ws.126.net/a.jpg"],
        "vision-test-key",
        "test-model",
    )
    assert len(calls) == 2
    assert empty is False
    rows = _flow_by_code(result)
    assert rows["512980"]["net_1d"] == 0.01
    assert rows["159859"]["net_1d"] == -0.01
    assert rows["510230"]["net_1d"] == -0.04
    assert _conflict_warnings(caplog) == []


def test_vision_batch_one_resolves_conflict_cells_with_third_read(news_db, monkeypatch, caplog):
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    first = _conflict_doc(
        {
            "512980": {"net_1d": 0.0},
            "159905": {"net_1d": 0.0},
            "159859": {"net_1d": None},
            "510230": {"net_1d": 0.0},
        }
    )
    second = _conflict_doc(
        {
            "512980": {"net_1d": 0.01},
            "159905": {"net_1d": 0.07},
            "159859": {"net_1d": -0.01},
            "510230": {"net_1d": -0.04},
        }
    )
    third = _conflict_doc(
        {
            "512980": {"net_1d": 0.01},
            "159905": {"net_1d": 0.07},
            "159859": {"net_1d": 0.99},
            "510230": {"net_1d": -0.04},
        }
    )
    calls = _patch_reads(monkeypatch, [first, second, third])

    result, empty = ef._vision_batch_one(
        object(),
        ["https://nimg.ws.126.net/a.jpg"],
        "vision-test-key",
        "test-model",
    )
    assert len(calls) == 3
    assert empty is False
    rows = _flow_by_code(result)
    assert rows["512980"]["net_1d"] == 0.01
    assert rows["159905"]["net_1d"] == 0.07
    assert rows["159859"]["net_1d"] == -0.01
    assert rows["510230"]["net_1d"] == -0.04
    assert _conflict_warnings(caplog) == []


def test_vision_batch_one_third_empty_clears_conflicts_and_warns(news_db, monkeypatch, caplog):
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    first = _conflict_doc(
        {
            "512980": {"net_1d": 0.0},
            "159905": {"net_1d": 0.0},
            "159859": {"net_1d": None},
            "510230": {"net_1d": 0.0},
        }
    )
    second = _conflict_doc(
        {
            "512980": {"net_1d": 0.01},
            "159905": {"net_1d": 0.07},
            "159859": {"net_1d": -0.01},
            "510230": {"net_1d": -0.04},
        }
    )
    calls = _patch_reads(monkeypatch, [first, second, (None, True, False)])

    result, empty = ef._vision_batch_one(
        object(),
        ["https://nimg.ws.126.net/a.jpg"],
        "vision-test-key",
        "test-model",
    )
    assert len(calls) == 3
    assert empty is False
    rows = _flow_by_code(result)
    assert rows["512980"]["net_1d"] is None
    assert rows["159905"]["net_1d"] is None
    assert rows["159859"]["net_1d"] == -0.01
    assert rows["510230"]["net_1d"] is None

    warnings = _conflict_warnings(caplog)
    assert len(warnings) == 3
    for code in ("512980", "159905", "510230"):
        text = next(message for message in warnings if f"code={code}" in message)
        assert "field=net_1d" in text
        assert "candidates=[0.0," in text
        assert "reason=third_read_empty" in text
    assert "https://" not in caplog.text
    assert "vision-test-key" not in caplog.text
    assert "Bearer" not in caplog.text


def test_vision_batch_one_third_failure_clears_conflicts_without_retry(
    news_db, monkeypatch, caplog
):
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    first = _conflict_doc({"512980": {"net_1d": 0.0}, "159859": {"net_1d": None}})
    second = _conflict_doc({"512980": {"net_1d": 0.01}, "159859": {"net_1d": -0.01}})
    calls = _patch_reads(
        monkeypatch,
        [first, second, ef.ExtractFailedError("vision upstream HTTP 502 token=secret")],
    )

    result, empty = ef._vision_batch_one(
        object(),
        ["https://nimg.ws.126.net/a.jpg?token=secret"],
        "vision-test-key",
        "test-model",
    )
    assert len(calls) == 3
    assert empty is False
    rows = _flow_by_code(result)
    assert rows["512980"]["net_1d"] is None
    assert rows["159859"]["net_1d"] == -0.01
    warnings = _conflict_warnings(caplog)
    assert len(warnings) == 1
    assert "code=512980" in warnings[0]
    assert "field=net_1d" in warnings[0]
    assert "candidates=[0.0, 0.01, None]" in warnings[0]
    assert "reason=third_read_failed" in warnings[0]
    assert "token=secret" not in caplog.text
    assert "https://" not in caplog.text
    assert "vision-test-key" not in caplog.text


def test_vision_batch_one_third_budget_error_clears_conflicts_without_retry(
    news_db, monkeypatch, caplog
):
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    first = _conflict_doc({"510230": {"net_1d": 0.0}})
    second = _conflict_doc({"510230": {"net_1d": -0.04}})
    calls = _patch_reads(
        monkeypatch,
        [first, second, ef.ExtractBudgetExceededError("单次抽取超出总时长预算")],
    )

    result, _empty = ef._vision_batch_one(
        object(),
        ["https://nimg.ws.126.net/a.jpg"],
        "vision-test-key",
        "test-model",
    )
    assert len(calls) == 3
    assert _flow_by_code(result)["510230"]["net_1d"] is None
    warnings = _conflict_warnings(caplog)
    assert len(warnings) == 1
    assert "code=510230" in warnings[0]
    assert "candidates=[0.0, -0.04, None]" in warnings[0]
    assert "reason=budget_exhausted" in warnings[0]


def test_vision_batch_one_budget_exhausted_before_third_clears_conflicts(
    news_db, monkeypatch, caplog
):
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    first = _conflict_doc({"159905": {"net_1d": 0.0}, "159859": {"net_1d": None}})
    second = _conflict_doc({"159905": {"net_1d": 0.07}, "159859": {"net_1d": -0.01}})
    calls = _patch_reads(monkeypatch, [first, second, AssertionError("预算耗尽不应读第三次")])

    result, _empty = ef._vision_batch_one(
        object(),
        ["https://nimg.ws.126.net/a.jpg"],
        "vision-test-key",
        "test-model",
        deadline=time.monotonic() - 1.0,
    )
    assert len(calls) == 2
    rows = _flow_by_code(result)
    assert rows["159905"]["net_1d"] is None
    assert rows["159859"]["net_1d"] == -0.01
    warnings = _conflict_warnings(caplog)
    assert len(warnings) == 1
    assert "code=159905" in warnings[0]
    assert "field=net_1d" in warnings[0]
    assert "candidates=[0.0, 0.07, None]" in warnings[0]
    assert "reason=budget_exhausted" in warnings[0]


def test_vision_prompt_keeps_tiny_decimals_and_negative_signs():
    prompt = ef.VISION_PROMPT
    assert "必须按图上印刷数字原样保留全部小数位与小数点后的 0" in prompt
    assert "0.01 必须写成 0.01" in prompt
    assert "不得写成 0 或省略小数点后位" in prompt
    assert "-0.01 必须保留负号" in prompt
    assert "不得写成 0.01 或 null" in prompt
    assert "不要四舍五入，不要归零，不要取绝对值" in prompt
    assert "只有该格确实空白或完全被遮挡、无法辨认时才填 null" in prompt
    assert '"etfs":[{"name":"","code":"","net_1d":null,"net_5d":null,"net_20d":null}]' in prompt


def _major_five_categories() -> list[dict]:
    """2026-12-23 总览图 5 大资产分类（净申赎合计：当日 217.51，5日 3378.06，20日 7124.27）。"""
    return [
        {"name": "货币型", "net_1d": 120.10, "net_5d": 1500.00, "net_20d": 3200.00},
        {"name": "债券型", "net_1d": 45.20, "net_5d": 800.06, "net_20d": 1900.27},
        {"name": "股票型", "net_1d": 30.11, "net_5d": 650.00, "net_20d": 1400.00},
        {"name": "海外型", "net_1d": 15.05, "net_5d": 280.00, "net_20d": 420.00},
        {"name": "商品型", "net_1d": 7.05, "net_5d": 148.00, "net_20d": 204.00},
    ]


def _sub_eight_categories() -> list[dict]:
    return [
        {"name": "科技", "net_1d": -9.17, "net_5d": 12.30, "net_20d": 40.50},
        {"name": "高端制造", "net_1d": 3.40, "net_5d": 8.10, "net_20d": 15.20},
        {"name": "医药", "net_1d": 1.25, "net_5d": -2.10, "net_20d": -5.60},
        {"name": "消费", "net_1d": 2.23, "net_5d": 4.50, "net_20d": -1.80},
        {"name": "商品", "net_1d": 0.90, "net_5d": 3.20, "net_20d": 6.40},
        {"name": "金融地产", "net_1d": 5.60, "net_5d": 11.00, "net_20d": 22.00},
        {"name": "红利", "net_1d": -1.10, "net_5d": 2.40, "net_20d": 9.80},
        {"name": "港股通", "net_1d": 4.30, "net_5d": 7.60, "net_20d": 18.90},
    ]


def test_vision_prompt_guards_overview_categories_and_ocr_spaces():
    prompt = ef.VISION_PROMPT
    assert "has_total_row" in prompt
    assert "total_row_label" in prompt
    assert "严禁自行将货币型/债券型/股票型/海外型/商品型等各分类相加" in prompt
    assert "严禁把「科技类」「高端制造类」「医药类」「消费类」" in prompt
    assert "科创AIETF" in prompt
    assert "科创AIE TF" in prompt


def test_2026_12_23_regression_three_bugs_end_to_end(caplog):
    """复现 2026-12-23 (id=259956) 三类解析缺陷的端到端归一化与合并回归。"""
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    overview_img = {
        "trade_date": "12月23日",
        "unit": "亿元",
        "overview": {
            "has_total_row": False,
            "total_row_label": None,
            "net_1d": 217.51,
            "net_5d": 2378.06,
            "net_20d": 7124.27,
        },
        "broad_index": [{"name": "沪深 300", "code": "000300", "net_1d": 12.3, "net_5d": 30.0, "net_20d": 80.0}],
        "categories": _major_five_categories(),
        "etfs": [],
    }
    category_img = {
        "trade_date": "12月23日",
        "unit": "亿元",
        "overview": {"has_total_row": False, "total_row_label": None, "net_1d": None, "net_5d": None, "net_20d": None},
        "broad_index": [],
        "categories": [
            *_sub_eight_categories(),
            {"name": "科技类", "net_1d": -9.2, "net_5d": 12.0, "net_20d": 40.0},
            {"name": "高端制造类", "net_1d": 3.5, "net_5d": 8.0, "net_20d": 15.0},
            {"name": "医药类", "net_1d": 1.2, "net_5d": -2.0, "net_20d": -5.5},
            {"name": "消费类", "net_1d": 2.15, "net_5d": 4.4, "net_20d": -1.7},
        ],
        "etfs": [
            {"name": "科创AIE TF", "code": "588790", "net_1d": 0.36, "net_5d": 1.58, "net_20d": 0.88},
            {"name": "中证 500 ETF", "code": "510500", "net_1d": 2.10, "net_5d": 5.00, "net_20d": 10.00},
        ],
    }

    part1 = parse_vision_response(_completion(json.dumps(overview_img, ensure_ascii=False)))
    part2 = parse_vision_response(_completion(json.dumps(category_img, ensure_ascii=False)))
    merged = merge_flows([part1, part2])

    # 漏洞 1：无合计行时 overview 全部置 None
    assert part1["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}
    assert merged["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}
    assert "清空无合计行确认的 overview" in caplog.text

    # 漏洞 2：17 条分类精确清洗为 13 条（5 大类 + 8 细分），4 条 XX类 分区标题剔除且留痕
    cat_names = [row["name"] for row in merged["categories"]]
    assert len(cat_names) == 13
    assert set(cat_names) == {row["name"] for row in _major_five_categories()} | {
        row["name"] for row in _sub_eight_categories()
    }
    for dirty in ("科技类", "高端制造类", "医药类", "消费类"):
        assert dirty not in cat_names
        assert f"name={dirty}" in caplog.text
    by_cat = {row["name"]: row for row in merged["categories"]}
    assert by_cat["科技"]["net_1d"] == -9.17
    assert by_cat["消费"]["net_1d"] == 2.23

    # 漏洞 3：OCR 断词空格清洗
    etfs = {row["code"]: row for row in merged["etfs"]}
    assert etfs["588790"]["name"] == "科创AIETF"
    assert etfs["510500"]["name"] == "中证500ETF"
    assert merged["broad_index"][0]["name"] == "沪深300"

    # 内部临时标记不污染持久化载荷，摘要与提及正常
    assert "_overview_has_total_row" not in merged
    assert "_overview_total_row_label" not in merged
    dated = apply_trade_date(
        "12月23日ETF基金申购和赎回",
        datetime(2026, 12, 24, 7, 35, tzinfo=CN_TZ),
        part1,
    )
    assert "_overview_has_total_row" not in dated
    assert "_overview_total_row_label" not in dated
    summary = ef.flow_summary("12月23日ETF基金申购和赎回", merged)
    assert "当日 —，5日 —，20日 —" in summary
    stocks, sectors = flow_mentions(merged)
    assert any(item.code == "588790" and item.name == "科创AIETF" for item in stocks)
    assert not any(name.endswith("类") for name in sectors)


def test_overview_valid_total_row_is_preserved_and_outlier_warns(caplog):
    """图中明确印有合法合计行时完整保留数值；与五大类之和明显离群时告警但不误删。"""
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    consistent = {
        "trade_date": "2026-12-23",
        "unit": "亿元",
        "overview": {
            "has_total_row": True,
            "total_row_label": "全市场合计",
            "net_1d": 217.51,
            "net_5d": 3378.06,
            "net_20d": 7124.27,
        },
        "categories": _major_five_categories(),
        "etfs": [],
    }
    parsed = parse_vision_response(_completion(json.dumps(consistent, ensure_ascii=False)))
    assert parsed["overview"] == {"net_1d": 217.51, "net_5d": 3378.06, "net_20d": 7124.27}
    assert "明显偏离" not in caplog.text

    # 兼容其他合法标签、顶层字段与带空格标签
    for label in ("市场合计", "合计", "总计", "全市场汇总", " 全 市 场 合 计 "):
        top_level = {
            "has_total_row": True,
            "total_row_label": label,
            "overview": {"net_1d": 12.5, "net_5d": 20.0, "net_20d": -3.0},
            "categories": [{"name": "科技", "net_1d": 1.0}],
        }
        assert normalize_flow(top_level)["overview"] == {
            "net_1d": 12.5,
            "net_5d": 20.0,
            "net_20d": -3.0,
        }

    # 合法合计行但 5 日明显离群（2378.06 vs 3378.06）：保留真实值 + 仅在合并/落盘层打一次 WARNING
    caplog.clear()
    outlier = {
        "trade_date": "2026-12-23",
        "unit": "亿元",
        "overview": {
            "has_total_row": True,
            "total_row_label": "全市场合计",
            "net_1d": 217.51,
            "net_5d": 2378.06,
            "net_20d": 7124.27,
        },
        "categories": _major_five_categories(),
        "etfs": [],
    }
    parsed_outlier = parse_vision_response(_completion(json.dumps(outlier, ensure_ascii=False)))
    assert parsed_outlier["overview"] == {"net_1d": 217.51, "net_5d": 2378.06, "net_20d": 7124.27}
    assert "ETF申赎全市场合计与五大类之和明显偏离" not in caplog.text
    merged_outlier = merge_flows([parsed_outlier])
    assert merged_outlier["overview"] == {"net_1d": 217.51, "net_5d": 2378.06, "net_20d": 7124.27}
    outlier_msgs = [
        rec.getMessage()
        for rec in caplog.records
        if "ETF申赎全市场合计与五大类之和明显偏离" in rec.getMessage()
    ]
    assert len(outlier_msgs) == 1
    assert "field=net_5d" in outlier_msgs[0]

    # 多图合并：总览图有合法合计行 + 行业 ETF 图 has_total_row=False，总览数值必须保留
    etf_part = normalize_flow(
        {
            "overview": {"has_total_row": False, "total_row_label": None, "net_1d": None, "net_5d": None, "net_20d": None},
            "etfs": [{"name": "半导体ETF", "code": "512480", "net_1d": 1.2}],
        }
    )
    merged = merge_flows([parsed, etf_part])
    assert merged["overview"] == {"net_1d": 217.51, "net_5d": 3378.06, "net_20d": 7124.27}


def test_overview_rejects_false_flag_invalid_labels_and_unattested_major5(caplog):
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    base_cats = [{"name": "科技", "net_1d": 1.0}]
    bad_overviews = [
        {"has_total_row": False, "total_row_label": "全市场合计", "net_1d": 10.0},
        {"has_total_row": "false", "total_row_label": "全市场合计", "net_1d": 10.0},
        {"has_total_row": "0", "total_row_label": "全市场合计", "net_1d": 10.0},
        {"has_total_row": 0, "total_row_label": "全市场合计", "net_1d": 10.0},
        {"has_total_row": True, "total_row_label": None, "net_1d": 10.0},
        {"has_total_row": True, "total_row_label": "", "net_1d": 10.0},
        {"has_total_row": True, "total_row_label": "股票型", "net_1d": 10.0},
        {"has_total_row": True, "total_row_label": "无合计行", "net_1d": 10.0},
        {"has_total_row": True, "total_row_label": "五大类合计估算", "net_1d": 10.0},
        {"has_total_row": True, "total_row_label": 123, "net_1d": 10.0},
        {"has_total_row": True, "total_row_label": float("nan"), "net_1d": 10.0},
        {"has_total_row": True, "total_row_label": ["全市场合计"], "net_1d": 10.0},
        {"has_total_row": "yes", "total_row_label": "全市场合计", "net_1d": 10.0},
        {"has_total_row": 2, "total_row_label": "全市场合计", "net_1d": 10.0},
        {"has_total_row": None, "total_row_label": "全市场合计", "net_1d": 10.0},
        {"has_total_row": float("nan"), "total_row_label": "全市场合计", "net_1d": 10.0},
    ]
    for bad in bad_overviews:
        caplog.clear()
        extracted = normalize_flow({"overview": bad, "categories": base_cats})
        assert extracted["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}
        assert "清空无合计行确认的 overview" in caplog.text
        resolved, vote, _label = ef._resolve_overview({"overview": bad}, [])
        assert resolved == {"net_1d": None, "net_5d": None, "net_20d": None}
        assert vote is False

    # 视觉解析入口统一 strict_overview=True：无论是否含 5 大类，缺总计声明字段均清空 overview
    for unattested in (
        {
            "trade_date": "12月23日",
            "unit": "亿元",
            "overview": {"net_1d": 217.51, "net_5d": 2378.06, "net_20d": 7124.27},
            "categories": _major_five_categories(),
        },
        {
            "trade_date": "12月23日",
            "unit": "亿元",
            "overview": {"net_1d": 99.0, "net_5d": 100.0, "net_20d": 200.0},
            "etfs": [{"name": "半导体ETF", "code": "512480", "net_1d": 1.2}],
        },
        {
            "trade_date": "12月23日",
            "unit": "亿元",
            "overview": {"net_1d": 88.0},
            "broad_index": [{"name": "沪深300", "code": "000300", "net_1d": 5.0}],
        },
    ):
        caplog.clear()
        parsed = parse_vision_response(_completion(json.dumps(unattested, ensure_ascii=False)))
        assert parsed["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}
        assert "missing_total_row_meta" in caplog.text

    # merge_flows 直接收到未规范化的 has_total_row=False 载荷时也不漏过
    caplog.clear()
    raw_part = {
        "overview": {"has_total_row": False, "net_1d": 99.0, "net_5d": 100.0, "net_20d": 200.0},
        "categories": base_cats,
    }
    assert merge_flows([raw_part])["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}
    assert "丢弃无合计行确认的 overview" in caplog.text


def test_legacy_db_payload_without_total_row_meta_is_preserved():
    """历史已入库记录不含 has_total_row / total_row_label 时，兼容归一化与合并不得误清。"""
    legacy = {
        "trade_date": "2026-10-09",
        "unit": "亿元",
        "overview": {"net_1d": 217.51, "net_5d": 3378.06, "net_20d": 7124.27},
        "broad_index": [{"name": "沪深300", "code": "000300", "net_1d": 9.0, "net_5d": None, "net_20d": None}],
        "categories": _major_five_categories(),
        "etfs": [{"name": "沪深300ETF", "code": "510300", "net_1d": 5.2, "net_5d": 10.0, "net_20d": 20.0}],
    }
    normalized = normalize_flow(legacy)
    assert normalized["overview"] == {"net_1d": 217.51, "net_5d": 3378.06, "net_20d": 7124.27}
    assert "_overview_has_total_row" not in normalized
    assert merge_flows([legacy])["overview"] == {"net_1d": 217.51, "net_5d": 3378.06, "net_20d": 7124.27}
    assert "217.51亿元" in ef.flow_summary("10月9日ETF基金申购和赎回", normalized)
    # 显式开启严格视觉模式时则拒绝缺少声明字段的 overview
    strict = normalize_flow(legacy, strict_overview=True)
    assert strict["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}


def test_multiread_total_row_disagreement_prevents_single_hallucination(news_db, monkeypatch, caplog):
    """多读对「是否存在合计行」分歧时：双读保守清空并触发第三读多数决。"""
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    hallucinated = normalize_flow(
        {
            "trade_date": "12月23日",
            "unit": "亿元",
            "overview": {
                "has_total_row": True,
                "total_row_label": "全市场合计",
                "net_1d": 217.51,
                "net_5d": 2378.06,
                "net_20d": 7124.27,
            },
            "categories": _major_five_categories(),
        }
    )
    clean_no_total = normalize_flow(
        {
            "trade_date": "12月23日",
            "unit": "亿元",
            "overview": {
                "has_total_row": False,
                "total_row_label": None,
                "net_1d": None,
                "net_5d": None,
                "net_20d": None,
            },
            "categories": _major_five_categories(),
        }
    )

    # 双读分歧：不让单次幻觉穿透
    agreed_two, conflicts_two = ef.agree_flow_reads(hallucinated, clean_no_total)
    assert agreed_two["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}
    assert any(item["section"] == "overview" and item["field"] == "has_total_row" for item in conflicts_two)

    # 三读多数决 [True, False, False] → 彻底拦住单次幻觉
    calls = _patch_reads(monkeypatch, [hallucinated, clean_no_total, clean_no_total])
    result, _empty = ef._vision_batch_one(
        object(),
        ["https://nimg.ws.126.net/a.jpg"],
        "vision-test-key",
        "test-model",
    )
    assert len(calls) == 3
    assert result["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}
    assert _conflict_warnings(caplog) == []

    # 三读多数决 [True, False, True] → 2/3 确认存在合计行时保留一致格，冲突格仍留空
    real_third = normalize_flow(
        {
            "trade_date": "12月23日",
            "unit": "亿元",
            "overview": {
                "has_total_row": True,
                "total_row_label": "全市场合计",
                "net_1d": 217.51,
                "net_5d": 3378.06,
                "net_20d": 7124.27,
            },
            "categories": _major_five_categories(),
        }
    )
    caplog.clear()
    calls = _patch_reads(monkeypatch, [hallucinated, clean_no_total, real_third])
    confirmed, _empty = ef._vision_batch_one(
        object(),
        ["https://nimg.ws.126.net/a.jpg"],
        "vision-test-key",
        "test-model",
    )
    assert len(calls) == 3
    assert confirmed["overview"] == {"net_1d": 217.51, "net_5d": None, "net_20d": 7124.27}
    assert any("field=net_5d" in msg for msg in _conflict_warnings(caplog))

    # 第三读失败时保持保守清空并打冲突告警
    caplog.clear()
    calls = _patch_reads(monkeypatch, [hallucinated, clean_no_total, (None, True, False)])
    fallback, _empty = ef._vision_batch_one(
        object(),
        ["https://nimg.ws.126.net/a.jpg"],
        "vision-test-key",
        "test-model",
    )
    assert len(calls) == 3
    assert fallback["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}
    assert any("field=has_total_row" in msg for msg in _conflict_warnings(caplog))


def test_category_section_header_cleanup_and_legitimate_preservation(caplog):
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    # 单图有基类时：带空格/全角空格/括号/繁体的分区标题先规范化再剔除；合法分类零误伤
    single = normalize_flow(
        {
            "categories": [
                *_major_five_categories(),
                *_sub_eight_categories(),
                {"name": "科技 类", "net_1d": -9.20},
                {"name": "高 端 制 造\u3000类", "net_1d": 3.50},
                {"name": "医药\u00a0类", "net_1d": 1.20},
                {"name": "消\t费\n类", "net_1d": 2.15},
                {"name": "【科技類】：", "net_1d": -9.30},
                {"name": "科技类合计", "net_1d": -9.20},
                {"name": "消费类（合计）", "net_1d": 2.15},
                {"name": "科技类ETF", "net_1d": -9.20},
                {"name": "科技板块", "net_1d": -9.20},
                {"name": "另类", "net_1d": 0.50},
                {"name": "固收类", "net_1d": 2.20},
                {"name": "权益类", "net_1d": 3.30},
                {"name": "大类资产", "net_1d": 1.10},
                {"name": "宽基指数", "net_1d": 8.80},
            ]
        }
    )
    names = [row["name"] for row in single["categories"]]
    assert names == [
        "货币型",
        "债券型",
        "股票型",
        "海外型",
        "商品型",
        "科技",
        "高端制造",
        "医药",
        "消费",
        "商品",
        "金融地产",
        "红利",
        "港股通",
        "另类",
        "固收类",
        "权益类",
        "大类资产",
        "宽基指数",
    ]
    for dropped in ("科技类", "高端制造类", "医药类", "消费类", "科技类合计", "消费类（合计）", "科技类ETF", "科技板块"):
        assert f"name={dropped}" in caplog.text

    # 跨图合并清洗：新主题「机器人」在图 1、「机器人类」在图 2，以及「股票类」撞「股票型」
    caplog.clear()
    part_a = normalize_flow(
        {"categories": [{"name": "股票型", "net_1d": 30.0}, {"name": "机器人", "net_1d": 2.5}]}
    )
    part_b = normalize_flow(
        {"categories": [{"name": "机器人类", "net_1d": 2.4}, {"name": "股票类", "net_1d": 29.0}]}
    )
    merged = merge_flows([part_a, part_b])
    assert [row["name"] for row in merged["categories"]] == ["股票型", "机器人"]
    assert "name=机器人类" in caplog.text
    assert "name=股票类" in caplog.text


def test_clean_name_ocr_spaces_and_non_string_defense():
    assert ef._clean_name("科创AIE TF") == "科创AIETF"
    assert ef._clean_name("科创 AI E T F") == "科创AIETF"
    assert ef._clean_name("中证 500 ETF") == "中证500ETF"
    assert ef._clean_name("标普 500") == "标普500"
    assert ef._clean_name("科技 类") == "科技类"
    assert ef._clean_name("  \u3000科创\u00a0AI\u200bETF\t\n ") == "科创AIETF"
    assert ef._clean_name("科创\u2060ＡＩ\u3000ＥＴＦ") == "科创AIETF"
    assert ef._clean_name("5G 通信 E TF") == "5G通信ETF"
    assert ef._clean_name("H 股 ETF") == "H股ETF"
    # 纯英文、中英混排与正常单词左边界保护
    assert ef._clean_name("S&P 500") == "S&P 500"
    assert ef._clean_name("MSCI China") == "MSCI China"
    assert ef._clean_name("Tech ETF") == "Tech ETF"
    assert ef._clean_name("S&P 500 E TF") == "S&P 500 ETF"
    assert ef._clean_name("TARGET F") == "TARGET F"
    assert ef._clean_name("SPACE TF") == "SPACE TF"
    assert ef._clean_name("易方达 MSCI China A50 ETF") == "易方达MSCI China A50 ETF"
    assert ef._clean_name("300") == "300"
    # 非字符串 / NaN / None / 空白防御
    for bad in (None, True, False, 123, float("nan"), float("inf"), ["科创AIETF"], {"a": 1}, " \u3000\u00a0\t\n "):
        assert ef._clean_name(bad) == ""

    # _rows 遇到非字符串/NaN 名称安全跳过，并正确清洗合法行（含纯数字字符串与先清洗再 [:40] 截断）
    padded = "  " + "科 创 " + "AIE TF"
    normalized = normalize_flow(
        {
            "etfs": [
                {"name": None, "code": "588790", "net_1d": 1.0},
                {"name": float("nan"), "code": "588791", "net_1d": 1.0},
                {"name": 12345, "code": "588792", "net_1d": 1.0},
                {"name": ["bad"], "code": "588793", "net_1d": 1.0},
                {"name": padded, "code": "588790", "net_1d": 0.36},
                {"name": "S&P 500", "code": "513500", "net_1d": 0.50},
                {"name": "300", "code": "", "net_1d": 1.10},
            ]
        }
    )
    assert [(row["code"], row["name"]) for row in normalized["etfs"]] == [
        ("588790", "科创AIETF"),
        ("513500", "S&P 500"),
        ("", "300"),
    ]


def test_p2_1_merge_flows_prefers_verified_overview_whole_group():
    """[P2-1] 未声明合计的图不得覆盖或混拼已声明合计图的 overview 周期。"""
    unflagged_first = {
        "overview": {"net_1d": 999.0, "net_5d": 888.0, "net_20d": 777.0},
        "etfs": [{"name": "半导体ETF", "code": "512480", "net_1d": 1.0}],
    }
    verified_second = normalize_flow(
        {
            "overview": {
                "has_total_row": True,
                "total_row_label": "全市场合计",
                "net_1d": 56.0,
                "net_5d": None,
                "net_20d": 120.0,
            },
            "categories": [{"name": "科技", "net_1d": 2.0}],
        }
    )
    merged = merge_flows([unflagged_first, verified_second])
    assert merged["overview"] == {"net_1d": 56.0, "net_5d": None, "net_20d": 120.0}

    # 顺序反过来同样绝不从 unflagged 图补齐 verified 图缺省的 net_5d
    merged_rev = merge_flows([verified_second, unflagged_first])
    assert merged_rev["overview"] == {"net_1d": 56.0, "net_5d": None, "net_20d": 120.0}


def test_p2_2_total_row_label_whole_string_whitelist_and_adversarial_rejects():
    """[P2-2] total_row_label 仅放行剥离单位/标点与繁转简后的全市场总计白名单，拒绝一切分项小计。"""
    cats = [{"name": "科技", "net_1d": 1.0}]
    accepted_labels = [
        "全市场合计",
        "市场合计",
        "合计",
        "总计",
        "汇总",
        "总和",
        "全市场总计",
        "全市场汇总",
        "全市场ETF合计",
        "全市场基金合计",
        "全部ETF合计",
        "所有ETF总计",
        "全体基金汇总",
        "合計",
        "總計",
        "總計（億元）",
        "全市场合计（亿元）",
        "全市场合计(亿元)",
        "全市场合计亿元",
        "【全市场合计】：",
        "Total",
        "TOTAL",
        "Total (亿元)",
        "Market Total",
        "Grand Total",
    ]
    for label in accepted_labels:
        res = normalize_flow(
            {
                "overview": {"has_total_row": True, "total_row_label": label, "net_1d": 12.5},
                "categories": cats,
            }
        )
        assert res["overview"]["net_1d"] == 12.5, f"合法标签被误杀: {label!r}"

    rejected_labels = [
        "科技类合计",
        "股票型合计",
        "宽基合计",
        "行业合计",
        "本页合计",
        "五大类合计",
        "各分类合计",
        "计算合计",
        "估计合计",
        "非货币ETF合计",
        "全市场合计(不含货币)",
        "全市场合计（不含货币）",
        "小计",
        "科技小计",
        "无合计行",
        "全市场",
    ]
    for label in rejected_labels:
        res = normalize_flow(
            {
                "overview": {"has_total_row": True, "total_row_label": label, "net_1d": 12.5},
                "categories": cats,
            }
        )
        assert res["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}, (
            f"非法分项/自算标签未拦截: {label!r}"
        )


def test_p2_3_has_total_row_truthy_orphan_xx_class_and_empty_image_skip(news_db, caplog):
    """[P2-3] has_total_row 白名单真值、无基类 XX类 跨图安全消解、单图清洗变空跳过不中止整篇。"""
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    cats = [{"name": "科技", "net_1d": 1.0}]
    for truthy in (True, "true", " TRUE ", "1", " 1 ", 1):
        res = normalize_flow(
            {
                "overview": {"has_total_row": truthy, "total_row_label": "全市场合计", "net_1d": 15.0},
                "categories": cats,
            }
        )
        assert res["overview"]["net_1d"] == 15.0, f"真值 {truthy!r} 不应被清"

    # 跨图 XX类 安全消解：图 1 只有「科技类(-9.2)」，图 2 有真实「科技(-9.17)」→ 合并后删脏行保真实行
    img_dirty_first = parse_vision_response(
        _completion(
            json.dumps(
                {
                    "overview": {"has_total_row": False, "total_row_label": None},
                    "categories": [{"name": "科技类", "net_1d": -9.2}],
                },
                ensure_ascii=False,
            )
        )
    )
    img_real_second = parse_vision_response(
        _completion(
            json.dumps(
                {
                    "overview": {"has_total_row": False, "total_row_label": None},
                    "categories": [{"name": "科技", "net_1d": -9.17}],
                },
                ensure_ascii=False,
            )
        )
    )
    merged_cross = merge_flows([img_dirty_first, img_real_second])
    assert merged_cross["categories"] == [
        {"name": "科技", "net_1d": -9.17, "net_5d": None, "net_20d": None}
    ]

    # 全图无对应基类时：已知分区名「科技类」去「类」保留，自带类字的「固收类/权益类/另类」原样保留
    img_etf_only = parse_vision_response(
        _completion(
            json.dumps(
                {
                    "overview": {"has_total_row": False, "total_row_label": None},
                    "categories": [
                        {"name": "固收类", "net_1d": 1.0},
                        {"name": "权益类", "net_1d": 2.0},
                        {"name": "另类", "net_1d": 0.5},
                    ],
                    "etfs": [{"name": "半导体ETF", "code": "512480", "net_1d": 1.2}],
                },
                ensure_ascii=False,
            )
        )
    )
    merged_orphan = merge_flows([img_dirty_first, img_etf_only])
    assert [row["name"] for row in merged_orphan["categories"]] == ["科技", "固收类", "权益类", "另类"]
    # 单图独立调用 normalize_flow 无基类时同样去「类」保留
    single_orphan = normalize_flow({"categories": [{"name": "医药类", "net_1d": 1.5}]})
    assert single_orphan["categories"] == [
        {"name": "医药", "net_1d": 1.5, "net_5d": None, "net_20d": None}
    ]

    # 多图文章中图 1 清洗后无有效数值（仅幻觉总览 + 脏标题）→ 打 WARNING 跳过并继续提取图 2
    caplog.clear()
    empty_after_clean = _completion(
        json.dumps(
            {
                "trade_date": "12月23日",
                "unit": "亿元",
                "overview": {"has_total_row": False, "total_row_label": None, "net_1d": 217.51},
                "categories": [{"name": "科技类合计", "net_1d": -9.2}],
                "etfs": [],
            },
            ensure_ascii=False,
        )
    )
    valid_etf_img = _completion(
        json.dumps(
            {
                "trade_date": "12月23日",
                "unit": "亿元",
                "overview": {"has_total_row": False, "total_row_label": None},
                "etfs": [{"name": "科创AIE TF", "code": "588790", "net_1d": 0.36}],
            },
            ensure_ascii=False,
        )
    )

    class TwoImg(_ImageDownload):
        def __init__(self):
            self.posts = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.posts.append(json)
            img = _posted_image(json)
            if img == _data_url("https://nimg.ws.126.net/a.jpg"):
                return Resp("", url, payload=empty_after_clean)
            return Resp("", url, payload=valid_etf_img)

    client = TwoImg()
    extracted = _call_vision(
        client,
        ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"],
    )
    assert extracted["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}
    assert extracted["etfs"] == [
        {"name": "科创AIETF", "code": "588790", "net_1d": 0.36, "net_5d": None, "net_20d": None}
    ]
    assert "清洗后无有效数值，跳过" in caplog.text


def test_p2_4_overview_only_image_no_total_row_participates_in_third_read(news_db):
    """[P2-4] 仅含总览的图上，合法 has_total_row=false 回复作为有效投票触发第三读多数决。"""
    ov_yes = _completion(
        json.dumps(
            {
                "trade_date": "12月23日",
                "unit": "亿元",
                "overview": {
                    "has_total_row": True,
                    "total_row_label": "全市场合计",
                    "net_1d": 217.51,
                    "net_5d": 3378.06,
                    "net_20d": 7124.27,
                },
                "broad_index": [],
                "categories": [],
                "etfs": [],
            },
            ensure_ascii=False,
        )
    )
    ov_no = _completion(
        json.dumps(
            {
                "trade_date": "12月23日",
                "unit": "亿元",
                "overview": {
                    "has_total_row": False,
                    "total_row_label": None,
                    "net_1d": None,
                    "net_5d": None,
                    "net_20d": None,
                },
                "broad_index": [],
                "categories": [],
                "etfs": [],
            },
            ensure_ascii=False,
        )
    )
    etf_img = _completion(
        json.dumps(
            {
                "trade_date": "12月23日",
                "unit": "亿元",
                "overview": {"has_total_row": False, "total_row_label": None},
                "etfs": [{"name": "半导体ETF", "code": "512480", "net_1d": 1.2}],
            },
            ensure_ascii=False,
        )
    )

    # 读 1 有合计 vs 读 2 无合计 → 必须触发读 3；读 3 无合计 → 主模型无数值后继续尝试备用模型，全部无合计则跳过图 1 继续图 2
    class RejectClient(_ImageDownload):
        def __init__(self):
            self.a_by_model: dict[str, int] = {}

        def post(self, url, headers=None, json=None, timeout=None):
            if _posted_image(json) == _data_url("https://nimg.ws.126.net/a.jpg"):
                model = str(json["model"])
                count = self.a_by_model.get(model, 0) + 1
                self.a_by_model[model] = count
                primary = ef.vision_model_chain()[0]
                if model == primary and count == 1:
                    return Resp("", url, payload=ov_yes)
                return Resp("", url, payload=ov_no)
            return Resp("", url, payload=etf_img)

    c1 = RejectClient()
    res_reject = _call_vision(
        c1,
        ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"],
    )
    primary_model = ef.vision_model_chain()[0]
    assert c1.a_by_model[primary_model] == 3
    assert len(c1.a_by_model) == 2
    assert res_reject["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}
    assert res_reject["etfs"][0]["code"] == "512480"

    # 读 1 有合计 vs 读 2 无合计 → 触发读 3；读 3 有合计 → 多数决保留真实总览
    class ConfirmClient(_ImageDownload):
        def __init__(self):
            self.a_calls = 0

        def post(self, url, headers=None, json=None, timeout=None):
            if _posted_image(json) == _data_url("https://nimg.ws.126.net/a.jpg"):
                self.a_calls += 1
                return Resp("", url, payload=ov_no if self.a_calls == 2 else ov_yes)
            return Resp("", url, payload=etf_img)

    c2 = ConfirmClient()
    res_confirm = _call_vision(
        c2,
        ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"],
    )
    assert c2.a_calls == 3
    assert res_confirm["overview"] == {"net_1d": 217.51, "net_5d": 3378.06, "net_20d": 7124.27}


def test_p3_row_alignment_dead_overview_removed_and_single_outlier_warning(news_db, caplog):
    """[P3-3/4/5] 无代码名称对齐键、死代码 _overview 已删除、两读+合并离群告警仅打一次。"""
    assert not hasattr(ef, "_overview")

    # P3-3: 无 6 位代码按去空格+半/全角括号归一化对齐，不拆成两行
    left = {
        "broad_index": [
            {"name": "HS 300", "code": "", "net_1d": 10.0},
            {"name": "A500 ETF", "code": "", "net_1d": 5.0},
            {"name": "沪深300（LOF）", "code": "", "net_1d": 3.0},
        ],
        "categories": [],
        "etfs": [],
    }
    right = {
        "broad_index": [
            {"name": "HS300", "code": "", "net_1d": 10.0},
            {"name": "A500ETF", "code": "", "net_1d": 5.0},
            {"name": "沪深300(LOF)", "code": "", "net_1d": 3.0},
        ],
        "categories": [],
        "etfs": [],
    }
    agreed, conflicts = ef.agree_flow_reads(left, right)
    assert conflicts == []
    assert len(agreed["broad_index"]) == 3
    merged = merge_flows([left, right])
    assert len(merged["broad_index"]) == 3

    # P3-5: 同一笔异常合计经完整双读 + merge_flows 全流程仅打一次离群告警
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    caplog.clear()
    outlier_completion = _completion(
        json.dumps(
            {
                "trade_date": "12月23日",
                "unit": "亿元",
                "overview": {
                    "has_total_row": True,
                    "total_row_label": "全市场合计",
                    "net_1d": 217.51,
                    "net_5d": 2378.06,
                    "net_20d": 7124.27,
                },
                "categories": _major_five_categories(),
                "etfs": [],
            },
            ensure_ascii=False,
        )
    )

    class SameOutlier(_ImageDownload):
        def post(self, url, headers=None, json=None, timeout=None):
            return Resp("", url, payload=outlier_completion)

    extracted = _call_vision(SameOutlier(), ["https://nimg.ws.126.net/a.jpg"])
    assert extracted["overview"]["net_5d"] == 2378.06
    outlier_msgs = [
        rec.getMessage()
        for rec in caplog.records
        if "ETF申赎全市场合计与五大类之和明显偏离" in rec.getMessage()
    ]
    assert len(outlier_msgs) == 1


def test_r3_p2_primary_empty_skeleton_falls_back_to_backup_model(news_db, caplog):
    """[P2-新1] 主模型返回空骨架/全 null ETF/1:1 第三读失败时必须继续尝试备用模型；全模型无合计才跳过。"""
    caplog.set_level("WARNING", logger="app.news.etf_flow")
    primary, backup = ef.vision_model_chain()[:2]
    empty_skeleton = _completion(
        json.dumps(
            {
                "trade_date": "12月23日",
                "unit": "亿元",
                "overview": {"has_total_row": False, "total_row_label": None},
                "broad_index": [],
                "categories": [],
                "etfs": [{"name": "芯片ETF", "code": "159995", "net_1d": None, "net_5d": None, "net_20d": None}],
            },
            ensure_ascii=False,
        )
    )
    img1_backup_etf = _completion(
        json.dumps(
            {
                "trade_date": "12月23日",
                "unit": "亿元",
                "overview": {"has_total_row": False, "total_row_label": None},
                "etfs": [{"name": "芯片ETF", "code": "159995", "net_1d": 1.88}],
            },
            ensure_ascii=False,
        )
    )
    img2_etf = _completion(
        json.dumps(
            {
                "trade_date": "12月23日",
                "unit": "亿元",
                "overview": {"has_total_row": False, "total_row_label": None},
                "etfs": [{"name": "半导体ETF", "code": "512480", "net_1d": 0.96}],
            },
            ensure_ascii=False,
        )
    )

    # 场景 1：图 1 主模型返回全 null ETF 空骨架，备用模型返回正常 ETF，图 2 正常
    class SkeletonFallbackClient(_ImageDownload):
        def __init__(self):
            self.img1_models: list[str] = []

        def post(self, url, headers=None, json=None, timeout=None):
            if _posted_image(json) == _data_url("https://nimg.ws.126.net/a.jpg"):
                model = str(json["model"])
                self.img1_models.append(model)
                return Resp("", url, payload=empty_skeleton if model == primary else img1_backup_etf)
            return Resp("", url, payload=img2_etf)

    c1 = SkeletonFallbackClient()
    res1 = _call_vision(c1, ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"])
    assert primary in c1.img1_models and backup in c1.img1_models
    assert {row["code"] for row in res1["etfs"]} == {"159995", "512480"}

    # 场景 2：纯总览图主模型真/假 1:1 且第三读失败，备用模型成功读出数据 → 必须回落到备用模型
    ov_yes = _completion(
        json.dumps(
            {
                "trade_date": "12月23日",
                "unit": "亿元",
                "overview": {
                    "has_total_row": True,
                    "total_row_label": "全市场合计",
                    "net_1d": 217.51,
                    "net_5d": 3378.06,
                    "net_20d": 7124.27,
                },
                "broad_index": [],
                "categories": [],
                "etfs": [],
            },
            ensure_ascii=False,
        )
    )
    ov_no = _completion(
        json.dumps(
            {
                "trade_date": "12月23日",
                "unit": "亿元",
                "overview": {"has_total_row": False, "total_row_label": None},
                "broad_index": [],
                "categories": [],
                "etfs": [],
            },
            ensure_ascii=False,
        )
    )

    class TieThirdFailFallback(_ImageDownload):
        def __init__(self):
            self.primary_calls = 0
            self.backup_calls = 0

        def post(self, url, headers=None, json=None, timeout=None):
            model = str(json["model"])
            if model == primary:
                self.primary_calls += 1
                if self.primary_calls == 1:
                    return Resp("", url, payload=ov_yes)
                if self.primary_calls == 2:
                    return Resp("", url, payload=ov_no)
                return Resp("", url, payload=_completion(""))
            self.backup_calls += 1
            return Resp("", url, payload=ov_yes)

    c2 = TieThirdFailFallback()
    res2 = _call_vision(c2, ["https://nimg.ws.126.net/a.jpg"])
    assert c2.primary_calls == 3
    assert c2.backup_calls == 2
    assert res2["overview"] == {"net_1d": 217.51, "net_5d": 3378.06, "net_20d": 7124.27}

    # 场景 3：主备模型全部合法返回 has_total_row=false 空总览图 + 图 2 正常 → 安全跳过图 1 不中止整篇
    caplog.clear()

    class BothModelsNoTotal(_ImageDownload):
        def __init__(self):
            self.img1_models: set[str] = set()

        def post(self, url, headers=None, json=None, timeout=None):
            if _posted_image(json) == _data_url("https://nimg.ws.126.net/a.jpg"):
                self.img1_models.add(str(json["model"]))
                return Resp("", url, payload=ov_no)
            return Resp("", url, payload=img2_etf)

    c3 = BothModelsNoTotal()
    res3 = _call_vision(c3, ["https://nimg.ws.126.net/a.jpg", "https://nimg.ws.126.net/b.jpg"])
    assert c3.img1_models == {primary, backup}
    assert res3["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}
    assert res3["etfs"][0]["code"] == "512480"
    assert "清洗后无有效数值，跳过" in caplog.text


def test_r3_p3a_etf_token_followed_by_cjk_fund_company():
    """[P3-A] ETF 断词正则右边界支持紧跟中文基金公司名，同时保护正常英文单词。"""
    assert ef._clean_name("科创AIE TF华夏") == "科创AIETF华夏"
    assert ef._clean_name("沪深300E TF易方达") == "沪深300ETF易方达"
    assert ef._clean_name("沪深300 ETF华夏") == "沪深300ETF华夏"
    assert ef._clean_name("中证A500E TF易方达") == "中证A500ETF易方达"
    assert ef._clean_name("TARGET F") == "TARGET F"
    assert ef._clean_name("SPACE TF") == "SPACE TF"
    assert ef._clean_name("易方达 MSCI China A50 ETF") == "易方达MSCI China A50 ETF"


def test_r3_p3b_total_row_label_trad_market_variants_and_unit_suffixes():
    """[P3-B] 扩充繁转简、两市/沪深/All Market Total 白名单与单位后缀剥离。"""
    cats = [{"name": "科技", "net_1d": 1.0}]
    for label in (
        "全市場彙總",
        "兩市合計",
        "两市合计",
        "沪深合计",
        "沪深两市合计",
        "沪深两市ETF总计",
        "All Market Total",
        "Total (RMB 100M)",
        "全市场合计（单位：亿元）",
        "全市场合计(单位:亿元)",
        "全市场合计(亿份)",
        "全市場合計（單位：億元）",
    ):
        res = normalize_flow(
            {
                "overview": {"has_total_row": True, "total_row_label": label, "net_1d": 25.0},
                "categories": cats,
            }
        )
        assert res["overview"]["net_1d"] == 25.0, f"合法标签未放行: {label!r}"

    for bad_label in (
        "非货币ETF合计",
        "科技类合计",
        "股票型合计",
        "本页合计",
        "小计",
        "全市场合计(不含货币)",
        "Tech Total",
    ):
        res = normalize_flow(
            {
                "overview": {"has_total_row": True, "total_row_label": bad_label, "net_1d": 25.0},
                "categories": cats,
            }
        )
        assert res["overview"] == {"net_1d": None, "net_5d": None, "net_20d": None}, (
            f"非法标签未拦截: {bad_label!r}"
        )


def test_r3_p3c_merge_flows_prefers_qualified_market_total_over_bare_total():
    """[P3-C] merge_flows 优先采信带全市场/市场/两市限定的合计行，不被前面裸「合计」抢占。"""
    bare_first = normalize_flow(
        {
            "overview": {"has_total_row": True, "total_row_label": "合计", "net_1d": 10.0, "net_5d": 20.0},
            "categories": [{"name": "科技", "net_1d": 1.0}],
        }
    )
    market_second = normalize_flow(
        {
            "overview": {
                "has_total_row": True,
                "total_row_label": "全市场合计",
                "net_1d": 217.51,
                "net_5d": None,
                "net_20d": 7124.27,
            },
            "categories": [{"name": "医药", "net_1d": 2.0}],
        }
    )
    assert merge_flows([bare_first, market_second])["overview"] == {
        "net_1d": 217.51,
        "net_5d": None,
        "net_20d": 7124.27,
    }
    assert merge_flows([market_second, bare_first])["overview"] == {
        "net_1d": 217.51,
        "net_5d": None,
        "net_20d": 7124.27,
    }

    bare_en = normalize_flow(
        {
            "overview": {"has_total_row": True, "total_row_label": "Total", "net_1d": 5.0},
            "categories": [{"name": "科技", "net_1d": 1.0}],
        }
    )
    all_market_en = normalize_flow(
        {
            "overview": {"has_total_row": True, "total_row_label": "All Market Total", "net_1d": 88.0},
            "categories": [{"name": "医药", "net_1d": 2.0}],
        }
    )
    assert merge_flows([bare_en, all_market_en])["overview"]["net_1d"] == 88.0


def test_r3_p3d_orphan_sector_and_class_etf_category_variants(caplog):
    """[P3-D] 科技板块/医药板块/消费类ETF/科技类ETF：有基类时丢弃，全图无基类时去后缀归一保留；小计类始终丢弃。"""
    caplog.set_level("WARNING", logger="app.news.etf_flow")

    # 无基类单图归一化：科技板块→科技、医药板块→医药、消费类ETF→消费；科技类合计/消费类（合计）仍丢弃
    orphan_single = normalize_flow(
        {
            "categories": [
                {"name": "科技板块", "net_1d": -9.2},
                {"name": "医药板块", "net_1d": 1.25},
                {"name": "消费类ETF", "net_1d": 2.15},
                {"name": "科技类合计", "net_1d": -9.9},
                {"name": "消费类（合计）", "net_1d": 2.9},
            ]
        }
    )
    assert [(row["name"], row["net_1d"]) for row in orphan_single["categories"]] == [
        ("科技", -9.2),
        ("医药", 1.25),
        ("消费", 2.15),
    ]
    assert "去后缀保留 raw=科技板块 normalized=科技" in caplog.text
    assert "去后缀保留 raw=消费类ETF normalized=消费" in caplog.text
    assert "name=科技类合计" in caplog.text

    # 跨图有基类：图 1 只有「科技板块(-9.2)」与「消费类ETF(2.15)」，图 2 有真实「科技(-9.17)」与「消费(2.23)」→ 丢脏行保真实行
    caplog.clear()
    part1 = parse_vision_response(
        _completion(
            json.dumps(
                {
                    "overview": {"has_total_row": False, "total_row_label": None},
                    "categories": [
                        {"name": "科技板块", "net_1d": -9.2},
                        {"name": "消费类ETF", "net_1d": 2.15},
                        {"name": "医药板块", "net_1d": 1.25},
                    ],
                },
                ensure_ascii=False,
            )
        )
    )
    part2 = parse_vision_response(
        _completion(
            json.dumps(
                {
                    "overview": {"has_total_row": False, "total_row_label": None},
                    "categories": [
                        {"name": "科技", "net_1d": -9.17},
                        {"name": "消费", "net_1d": 2.23},
                    ],
                },
                ensure_ascii=False,
            )
        )
    )
    merged = merge_flows([part1, part2])
    assert {row["name"]: row["net_1d"] for row in merged["categories"]} == {
        "科技": -9.17,
        "消费": 2.23,
        "医药": 1.25,
    }
    assert "name=科技板块" in caplog.text
    assert "name=消费类ETF" in caplog.text
    assert "去后缀保留 raw=医药板块 normalized=医药" in caplog.text
