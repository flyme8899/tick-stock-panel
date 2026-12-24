"""公众号「ETF领航者」的每日 ETF 申赎。

文章标题像「10月9日ETF基金申购和赎回」，正文是表格图片。标题里的日期是
交易日，文章在次日早晨约 07:xx 发布。主路径是搜狗微信文章搜索（type=2），
查询「ETF领航者 + 当天应有的标题」。账号搜索（type=1）从这个服务器 IP
搜出来是空的，不再用于当天采集。网易号列表经常晚几个小时，只在搜狗没有
这篇、额度用完或搜狗请求失败时兜底。不登录微信。

稿按标题里的统计日入库，发布时间通常是下一个交易日早晨，不是自然日次日。
周五的稿经常周一早晨才出现，周六不是缺失交易日，也不发「没发文」提醒；
周六若昨天开市，仍会安静看一眼，稿已经出现就入库。周一期待的是上一个
交易日（通常是周五），网易号里更早的旧稿不能充当天。交易日历不可用时，
周一到周五视作开市，不凭自然日把节假日猜成开市或休市。
07:30–08:30 每 10 分钟看一次，08:30–15:00 每 30 分钟再看。交易日早晨
11:00、15:00 若仍不能确认这篇是否已发布，提醒里写明是搜狗空页、页面
结构变化、验证码、网易列表过时还是正文错误，不把这些说成没发文。
已经发过提醒、后来把对应统计日的稿入库（含回补和原文链接）时，再发一条「已补采」。

也可以把 mp.weixin.qq.com 原文链接交进来补采。短链 /s/xxx 没有 sn，
要先还原成带 __biz/mid/idx/sn 的长链，否则解析会报「缺少 id」。

表格交给视觉模型。密钥只用 VISION_AI_*，不读取文本模型的 AI_API_KEY。
默认模型是 deepseek/deepseek-v4-flash-vision-exp。表格 OCR 保持思考，
max_tokens 至少 8192；关掉思考会让表格识别变差。glm-5.3-flash 的思考
不能关，默认力度是 max，会把预算占满导致 content 为空，所以对它传
reasoning_effort=low，并把上限提到 16384。空内容再试一次；若是长度截断，
再把 max_tokens 提高。content 为空但 reasoning_content 里有 JSON 时用那段。
主模型空内容、解析失败或 HTTP 错误后，换一个备用模型再试。超时和连接失败
不换模型。有两份结果时，正负号不一致的格子留空。

页面和图片下载大约 60 秒超时。视觉请求的读超时单独放到 240 秒，连接超时
保持较短。读超时再试 2 次。某一张图仍超时就跳过，已经抽出的其他图继续合并；
正负号确认超时则沿用第一次结果。全部图片都超时才算抽取失败。

搜狗给出的文章地址是 ``weixin.sogou.com/link``。这个地址现在经常返回 200
和一段跳转脚本，而不是 302。脚本用 ``url += '...'`` 把 ``mp.weixin.qq.com``
拆开拼出来。请求 ``/link`` 时带上搜索页刚下发的 Cookie 和 Referer，再按片段
把原文地址拼回去。拼出来的经常是带 src/signature 的临时链，没有 __biz/mid/sn。
请求临时链时换成微信内置浏览器的 UA，并带上搜狗 Referer 和 SUV/SNUID 等 Cookie，
才能从正文的 msg_link、og:url 或 biz/mid/sn 还原成长链。搜索结果里若只有一条
长链，也用那条。拼不出来，或页面仍然不是微信原文时，把长链交给 DeepSeek Fetch；
只有临时链时也把临时链交过去。两种地址都没有就改看网易号，不把这一轮直接判死。

微信稿还有一层 DeepSeek Fetch 兜底（``ETF_FLOW_FETCH_FALLBACK=true`` 且配置了
``DEEPSEEK_API_KEY``）：原文页抓不到、页里没有表格图片、或视觉抽取失败时，把
清洗过的长链（没有长链时用临时签名链）交给 DeepSeek，解析它识别出的表格。
网易号没有微信地址，不走兜底。
兜底结果通常缺全市场和宽基，``raw_json`` 里 ``via`` 记为 ``deepseek_fetch``。
"""

from __future__ import annotations

import base64
import html
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import httpx

from app.config import settings
from app.market_time import CN_TZ
from app.news.collectors import Item, parse_time
from app.news.config import vision_api_key, vision_base_url, vision_generation, vision_model
from app.news.extract import StructuredStock
from app.news.host_collector import send_dingtalk
from app.news.mp_fetch import (
    FetchFallbackError,
    deepseek_api_key,
    fallback_ready,
    fetch_article,
    fetchable_wechat_url,
    parse_flow_markdown,
    sanitize_wechat_url,
    signed_article_id,
    signed_wechat_url,
)

logger = logging.getLogger(__name__)

SOURCE = "etf_flow"
ACCOUNT = "ETF领航者"
NETEASE_MEDIA_URL = "https://www.163.com/dy/media/T1730214999977.html"
NETEASE_HOST = "www.163.com"
SOGOU_SEARCH_URL = "https://weixin.sogou.com/weixin"
WECHAT_HOST = "mp.weixin.qq.com"
POLL_START = dt_time(7, 30)
# 公众号大约 07:xx 发布。这个窗口里按标题轮询搜狗，网易号还没索引。
DISCOVERY_END = dt_time(8, 30)
SOFT_AT = dt_time(11, 0)
POLL_END = dt_time(15, 0)
POLL_EVERY = 10 * 60
POLL_EVERY_LATE = 30 * 60
SOGOU_DAILY_CAP = 8
SOGOU_MIN_GAP = timedelta(minutes=8)
# 发现窗口每次轮询都可以搜。08:30 之后网易号兜底，搜狗只再试两次。回补共用日额度。
LIVE_DISCOVERY_CAP = 6
LIVE_LATE_CAP = 2
MAX_VISION_IMAGES = 6
# 一张表大约 20 只 ETF。思考占掉 completion 预算，多张图叠在一次请求里会把正文挤空。
VISION_BATCH_SIZE = 1
VISION_EMPTY_RETRIES = 1
# 总览大表会把 8192 全部用在思考上，finish_reason=length 且 content 为空。
VISION_LENGTH_MAX_TOKENS = 16384
# glm 第一次已经用 16384。思考仍可能占满，截断后再抬一档。
VISION_GLM_LENGTH_MAX_TOKENS = 32768
_FALLBACK_VISION_MODELS = (
    "deepseek/deepseek-v4-flash-vision-exp",
    "mimo-v2.6-flash",
    "glm-5.3-flash",
)
# 页面、搜狗和图片下载。视觉模型不走这个超时。
PAGE_FETCH_TIMEOUT = 60.0
# 思考打开且 max_tokens>=8192 时，单张表经常超过 60 秒才返回。
VISION_READ_TIMEOUT = 240.0
VISION_CONNECT_TIMEOUT = 10.0
VISION_WRITE_TIMEOUT = 60.0
VISION_POOL_TIMEOUT = 10.0
VISION_HTTP_TIMEOUT = httpx.Timeout(
    connect=VISION_CONNECT_TIMEOUT,
    read=VISION_READ_TIMEOUT,
    write=VISION_WRITE_TIMEOUT,
    pool=VISION_POOL_TIMEOUT,
)
# 读超时后再试这么多次。第一次失败等 1 秒，第二次等 2 秒。
VISION_TIMEOUT_RETRIES = 2
VISION_TIMEOUT_BACKOFF_SECONDS = 1.0
# 单次抽取总时长预算（含多图视觉调用与重试）。预算耗尽优雅中止，
# 由 collect/backfill 按 pending/deferred 处理，不把半成品当权威稿入库。
EXTRACT_TIME_BUDGET_S = 360.0
MAX_STORED_IMAGES = 12
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_BROAD = 20
MAX_CATEGORY = 30
# 2026-12-16 实测单篇配图含 127 只 ETF（含 159928 等）。上限留出扩容余量，
# 同时防止模型异常输出无限膨胀；超过时保留前 MAX_ETF 行并打 WARNING。
MAX_ETF = 300
# 原始 JSON 序列化字符预算。旧的 18,000 在 127 只时已接近上限；放宽上限后
# 同步提到 64,000，仍保留兜底，超出预算按净申赎绝对值裁剪并告警。
_RAW_BUDGET = 64_000
# 单类行解析的安全上限：宽松到覆盖 300 只 ETF 及正常宽基/分类余量，
# 同时防止模型异常输出超长数组时全量物化。
_MAX_ROWS = MAX_BROAD + MAX_ETF
# DeepSeek fetch 兜底至少要解析出这么多行（分类 + ETF）才入库。
FETCH_MIN_ROWS = 10

_FLOW_TITLE = re.compile(r"(\d{1,2})月(\d{1,2})日ETF基金申购和赎回")
# 搜狗 /link 不返回 302，而是用 url += '...' 把微信原文地址拆开。
_SOGOU_URL_PART = re.compile(
    r"""(?<![A-Za-z0-9_])url\s*(\+)?=\s*(['"])((?:\\.|(?!\2).)*)\2""",
    re.S,
)
_JS_ESCAPE = re.compile(r"\\(u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|.)")
_DOC_COOKIE = re.compile(
    r"""document\.cookie\s*=\s*(['"])((?:\\.|(?!\1).)*)\1""",
    re.I | re.S,
)
_DOCID = re.compile(r"^[0-9A-Za-z]{8,24}$")
_IMAGE_HOSTS = {
    "nimg.ws.126.net",
    "dingyue.ws.126.net",
    "mmbiz.qpic.cn",
    "mmbiz.qlogo.cn",
}
# 网易图片代理没有扩展名。tokenhub 自己拉 nimg.ws.126.net 会 400，所以只接受这些类型。
_IMAGE_TYPES = {
    "image/jpeg": "image/jpeg",
    "image/jpg": "image/jpeg",
    "image/png": "image/png",
    "image/webp": "image/webp",
    "image/gif": "image/gif",
    "image/bmp": "image/bmp",
}
_WECHAT_FETCH_HOSTS = {"weixin.sogou.com", WECHAT_HOST}
_BROWSER = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
}
# 临时签名链用桌面 Chrome 会落到「参数错误」。微信内打开才会吐出带 sn 的正文。
_WECHAT_UA = (
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Version/4.0 Chrome/131.0.0.0 Mobile Safari/537.36 "
    "MicroMessenger/8.0.49.2600(0x28003151) WeChat/arm64 Weixin "
    "NetType/WIFI Language/zh_CN"
)
SOFT_EXTRACT_ALERT = "TSP 资讯采集：11:00 暂缺 ETF领航者当日申赎表格，继续采集到 15:00。"
EXTRACT_ALERT = "TSP 资讯采集：15:00 仍未完成 ETF领航者当日申赎表格抽取。"
RECOVERED_ALERT = "TSP 资讯采集：ETF领航者当日申赎已补采。"
TRANSPORT_ALERT = "TSP 资讯采集：ETF领航者申赎采集请求失败，不能据此判断没发文。"
_OUTCOME_TEXT = {
    "sogou_empty": "搜狗返回 200，但没有文章链接",
    "sogou_html_changed": "搜狗页面结构变了，没有解析出链接",
    "sogou_captcha": "搜狗要求验证码",
    "sogou_quota": "搜狗发现额度已用完",
    "netease_stale": "网易号列表仍是更早的统计日",
    "netease_error": "网易号列表没有打开",
    "wechat_captcha": "已发现链接，但打开后是微信验证码",
    "unconfirmed": "现有渠道没有看到这篇",
    "body_error": "正文或地址无效",
}
_MAJOR_ASSET_CLASSES = frozenset({"货币型", "债券型", "股票型", "海外型", "商品型"})
_CANONICAL_SUBCATEGORIES = frozenset(
    {"科技", "高端制造", "医药", "消费", "商品", "金融地产", "红利", "港股通"}
)
_CANONICAL_CATEGORIES = _MAJOR_ASSET_CLASSES | _CANONICAL_SUBCATEGORIES
_SECTION_HEADER_CATEGORIES = frozenset(f"{name}类" for name in _CANONICAL_SUBCATEGORIES)
_TRAD_TO_SIMP = str.maketrans(
    {
        "類": "类",
        "醫": "医",
        "藥": "药",
        "費": "费",
        "製": "制",
        "產": "产",
        "紅": "红",
        "貨": "货",
        "幣": "币",
        "債": "债",
        "體": "体",
        "計": "计",
        "匯": "汇",
        "彙": "汇",
        "總": "总",
        "場": "场",
        "兩": "两",
        "滬": "沪",
        "單": "单",
        "萬": "万",
        "億": "亿",
        "資": "资",
        "無": "无",
        "塊": "块",
        "國": "国",
        "銀": "银",
        "證": "证",
        "網": "网",
        "創": "创",
        "業": "业",
        "軍": "军",
        "電": "电",
        "車": "车",
        "機": "机",
        "軟": "软",
        "導": "导",
        "傳": "传",
    }
)
_FULLWIDTH_ALNUM = str.maketrans(
    {
        **{chr(0xFF10 + i): chr(ord("0") + i) for i in range(10)},
        **{chr(0xFF21 + i): chr(ord("A") + i) for i in range(26)},
        **{chr(0xFF41 + i): chr(ord("a") + i) for i in range(26)},
    }
)
_ALIGN_BRACKETS = str.maketrans("（）【】「」『』", "()[]\"\"''")
_WRAPPER_PAIRS = (
    ("【", "】"),
    ("「", "」"),
    ("『", "』"),
    ("《", "》"),
    ("[", "]"),
    ("(", ")"),
    ("（", "）"),
    ('"', '"'),
    ("'", "'"),
)
_TOTAL_ROW_UNIT_SUFFIX = re.compile(
    r"(?:\s*[（(]\s*(?:单位\s*[:：]\s*)?(?:亿元|亿份|万份|万元|亿|元|(?:rmb|cny)(?:\s*\d+[mkb]?)?)\s*[）)]"
    r"|\s*(?:单位\s*[:：]\s*)?(?:亿元|亿份|万份|万元|亿))+$",
    re.I,
)
_VALID_TOTAL_ROW_ZH = re.compile(
    r"^(?:全市场|市场|全部|所有|全体|沪深两市|沪深|两市)?(?:ETF|基金|市场)?(?:合计|总计|汇总|总和)$",
    re.I,
)
_VALID_TOTAL_ROW_EN = re.compile(
    r"^(?:(?:all(?:\s+market)?|market|grand)\s+)?total$",
    re.I,
)
_QUALIFIED_TOTAL_ROW_LABEL = re.compile(
    r"(?:全市场|市场|全部|所有|全体|沪深|两市|\ball\b|\bmarket\b|\bgrand\b)",
    re.I,
)
_DIRTY_CATEGORY_SUBTOTAL = re.compile(
    r"(?:类\s*[（(]?\s*(?:合计|总计|汇总|小计)\s*[）)]?|[（(]\s*(?:合计|总计|汇总|小计)\s*[）)])$"
)
_DIRTY_CATEGORY_ETF_FULL_HEADER = re.compile(r"类ETF(?:申购|赎回|统计)", re.I)
_CATEGORY_CLASS_ETF_SUFFIX = re.compile(r"^(?P<base>.+?)类ETF$", re.I)
_ZERO_WIDTH_CHARS = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff\u00ad]+")
_HAS_CJK = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_CJK_ADJACENT_SPACE = re.compile(
    r"(?<=[\u4e00-\u9fff\u3400-\u4dbf])\s+|\s+(?=[\u4e00-\u9fff\u3400-\u4dbf])"
)
_BROKEN_ETF_TOKEN = re.compile(r"(?<![A-Za-z])(?:E\s+TF|ET\s+F|E\s+T\s+F)(?![A-Za-z0-9])")
_BROKEN_CJK_PREFIX_ETF_TOKEN = re.compile(
    r"([\u4e00-\u9fff\u3400-\u4dbf][A-Z0-9]{1,4})(?:E\s+TF|ET\s+F|E\s+T\s+F)(?![A-Za-z0-9])"
)
_BROKEN_AI_ETF_TOKEN = re.compile(r"(?<![A-Za-z])AI(?:E\s+TF|ET\s+F|E\s+T\s+F)(?![A-Za-z0-9])")
_CJK_LETTER_DIGIT_SPACE = re.compile(r"([\u4e00-\u9fff\u3400-\u4dbf][A-Z])\s+(\d)")
_CJK_SHORT_ETF_SPACE = re.compile(
    r"([\u4e00-\u9fff\u3400-\u4dbf][A-Za-z0-9]{1,6})\s+(ETF(?![A-Za-z0-9]))"
)
_LEADING_SHORT_ETF_CJK_SPACE = re.compile(
    r"^([A-Z]?\d{1,4}|AI|5G)\s+(ETF[\u4e00-\u9fff\u3400-\u4dbf])"
)
_FLOW_SCHEMA_KEYS = frozenset(
    {"overview", "broad_index", "broad", "categories", "etfs", "broad_etfs", "rows", "items", "has_total_row", "total_row_label"}
)
_OVERVIEW_SUM_ABS_TOL = 1.0
_OVERVIEW_SUM_REL_TOL = 0.05

VISION_PROMPT = (
    "你是表格抽取器。下面这张图是公众号「ETF领航者」申赎表中的一张，正文几乎没有文字。\n"
    "只输出一个 JSON 对象，不要解释，不要编造看不清的数字。\n"
    "单位按图中印刷写入 unit（例如亿元、万份），不要把亿元换算成元。\n"
    "净申购用正数，净赎回用负数。每格都必须按图上印刷数字原样保留全部小数位与小数点后的 0；"
    "例如 0.01 必须写成 0.01，不得写成 0 或省略小数点后位；-0.01 必须保留负号，"
    "不得写成 0.01 或 null。不要四舍五入，不要归零，不要取绝对值。"
    "只有该格确实空白或完全被遮挡、无法辨认时才填 null。\n"
    "当日、5日、20日分别写入 net_1d、net_5d、net_20d。\n"
    "图上印的统计日写入 trade_date。只印了月和日就原样写成「M月D日」，不要补年份；"
    "印了完整年月日就写成 YYYY-MM-DD。看不清就留空字符串，不要猜。\n"
    "overview 仅在配图表格中明确印有「全市场合计」「市场合计」「合计」「总计」一行时才填写该行印刷的 "
    "net_1d、net_5d、net_20d，同时置 has_total_row 为 true、total_row_label 为图中印刷的该行名称"
    "（例如「全市场合计」）；若图上未印出合计或总计行，必须将 overview 的 net_1d、net_5d、net_20d "
    "全部填 null，has_total_row 填 false，total_row_label 填 null，"
    "严禁自行将货币型/债券型/股票型/海外型/商品型等各分类相加。\n"
    "broad_index 只放指数名称。categories 只放图表中实际数据行的资产大类或行业/主题名称，"
    "严禁把「科技类」「高端制造类」「医药类」「消费类」「商品类」「金融地产类」「红利类」「港股通类」"
    "等分区大标题行写入 categories。\n"
    "带 6 位基金代码的 ETF 写入 etfs，包括宽基 ETF。code 不是 6 位数字就留空字符串。"
    "名称字段不要在中文或英文简称中间插入多余空格（例如应写「科创AIETF」，不要拆成「科创AIE TF」）。\n"
    '{"trade_date":"YYYY-MM-DD","unit":"",'
    '"overview":{"has_total_row":false,"total_row_label":null,"net_1d":null,"net_5d":null,"net_20d":null},'
    '"broad_index":[{"name":"","code":"","net_1d":null,"net_5d":null,"net_20d":null}],'
    '"categories":[{"name":"","net_1d":null,"net_5d":null,"net_20d":null}],'
    '"etfs":[{"name":"","code":"","net_1d":null,"net_5d":null,"net_20d":null}]}'
)


class ArticleMissingError(Exception):
    """现有渠道没有确认到目标统计日的稿。不是「已经证实没发文」。"""

    def __init__(self, outcome: str = "unconfirmed", detail: str = "") -> None:
        self.outcome = outcome or "unconfirmed"
        self.detail = detail or self.outcome
        super().__init__(self.detail)


class ExtractFailedError(Exception):
    """稿件已出现，但图片或视觉结果不能入库。"""


class WechatCaptchaError(ExtractFailedError):
    """微信把正文转到验证码页。链接可以留着以后再试，不能绕过验证码。"""

    def __init__(self, message: str = "微信验证码拦住了正文") -> None:
        super().__init__(message)


class DateReviewError(ExtractFailedError):
    """标题和配图日期对不上，或配图之间互相冲突。先不入库。"""

    def __init__(self, message: str = "标题日期和配图日期对不上，未入库，待核对") -> None:
        super().__init__(message)


class VisionRequestTimeoutError(ExtractFailedError):
    """单张图的视觉请求超时，重试后仍失败。其余图片可以继续。"""


class ExtractBudgetExceededError(ExtractFailedError):
    """单次抽取超出总时长预算；本轮不写入，留给后续 pending/deferred 重试。"""


class EmptyVisionError(ValueError):
    """content 为空。思考占满了 max_tokens，或模型没有写出 JSON。"""


@dataclass(frozen=True)
class ArticleRef:
    article_id: str
    title: str
    url: str
    published_at: datetime
    channel: str


@dataclass(frozen=True)
class ArticlePage:
    article_id: str
    title: str
    url: str
    published_at: datetime
    images: list[str]
    channel: str
    body_dates: tuple[str, ...] = ()


def _clock(now: datetime) -> dt_time:
    return now.astimezone(CN_TZ).timetz().replace(tzinfo=None)


def _until(now: datetime, target: datetime) -> int:
    return max(30, int((target - now).total_seconds()))


def etf_wait_seconds(now: datetime, *, pending: bool) -> int:
    """pending 时 07:30–08:30 每 10 分钟，08:30–15:00 每 30 分钟；否则等到下一个 07:30。"""
    now = now.astimezone(CN_TZ)
    clock = _clock(now)
    start = datetime.combine(now.date(), POLL_START, tzinfo=CN_TZ)
    discovery = datetime.combine(now.date(), DISCOVERY_END, tzinfo=CN_TZ)
    end = datetime.combine(now.date(), POLL_END, tzinfo=CN_TZ)
    if clock < POLL_START:
        return _until(now, start)
    if pending and clock < POLL_END:
        if clock < DISCOVERY_END:
            step = POLL_EVERY
            boundary = discovery
        else:
            step = POLL_EVERY_LATE
            boundary = end
        nxt = now + timedelta(seconds=step)
        if nxt >= boundary:
            return _until(now, boundary)
        return step
    return _until(now, start + timedelta(days=1))


def day_was_trading(day: date) -> bool | None:
    """周末直接否。工作日只问富尧日历，不问行情探针，避免改写「今天是否开市」的缓存。"""
    if day.weekday() >= 5:
        return False
    return _fuyao_contains(day)


def expects_publication(now: datetime, today_trading: bool | None) -> bool:
    """缺稿提醒只发生在交易日早晨。周末和已知休市不是缺失交易日。

    第二个参数是「今天是否开市」，不是昨天。日历未知时，周一到周五视作开市。
    """
    if today_trading is False:
        return False
    if today_trading is True:
        return True
    return now.astimezone(CN_TZ).weekday() < 5


def is_check_morning(
    now: datetime,
    today_trading: bool | None,
    yesterday_trading: bool | None,
) -> bool:
    """交易日早晨要看上一交易日的稿。休市日不告警；昨天开市时仍安静看一眼。"""
    if expects_publication(now, today_trading):
        return True
    if today_trading is False and yesterday_trading is True:
        return True
    if today_trading is None and yesterday_trading is None:
        return now.astimezone(CN_TZ).weekday() < 5
    return False


def previous_trading_day(day: date, *, limit: int = 12) -> date | None:
    """从 day 的前一天往回找最近一个交易日。周末直接跳过。

    工作日只有日历明确说休市才跳过。日历没接上时，工作日视作开市，
    不把节假日猜成休市，也不把周六猜成交易日。
    """
    cursor = day
    for _ in range(limit):
        cursor -= timedelta(days=1)
        flag = day_was_trading(cursor)
        if flag is True or (flag is None and cursor.weekday() < 5):
            return cursor
    return None


def next_business_day(day: date, *, limit: int = 12) -> date | None:
    """统计日之后的第一个交易日早晨。周五的下一交易日是周一，不是周六。"""
    cursor = day
    for _ in range(limit):
        cursor += timedelta(days=1)
        flag = day_was_trading(cursor)
        if flag is True or (flag is None and cursor.weekday() < 5):
            return cursor
    return None


def _fuyao_contains(day: date) -> bool | None:
    try:
        from app.data_providers import custom as custom_sources

        if not custom_sources.is_custom_provider("fuyao"):
            return None
        provider = custom_sources.get_provider("fuyao")
        days = provider.trading_days()
        if not days:
            return None
        return day in days
    except Exception:  # noqa: BLE001 — 日历失败按未知，不挡住别的资讯源
        return None


def trade_date_from_title(title: str, published: datetime) -> str:
    match = _FLOW_TITLE.search(_plain(title))
    if not match:
        return ""
    month, day = int(match.group(1)), int(match.group(2))
    year = published.astimezone(CN_TZ).year
    try:
        guessed = date(year, month, day)
    except ValueError:
        return ""
    if guessed > published.astimezone(CN_TZ).date():
        try:
            guessed = date(year - 1, month, day)
        except ValueError:
            return ""
    return guessed.isoformat()


# 统计日应落在发布日当天或之前的这段日子里。周五稿周一见是 3 天，长假大约两周。
# 更早的日期（例如把 11 月稿标成 7 月 3 日）不能单靠标题写进库。
MAX_STAT_LAG_DAYS = 21
DATE_REVIEW_ALERT = (
    "TSP 资讯采集：ETF领航者标题日期和配图日期对不上，未入库，待人工核对。"
    "不能据此判断没发文。"
)
_NEIGHBOR_BLOCK = re.compile(
    r"<(?:div|section|a)\b[^>]*\b(?:id|class)\s*=\s*['\"][^'\"]*"
    r"(?:pre_article|next_article|preview_article)[^'\"]*['\"][^>]*>.*?</(?:div|section|a)>",
    re.I | re.S,
)


def _stat_within_lag(day: date, published: datetime) -> bool:
    publish_day = published.astimezone(CN_TZ).date()
    if day > publish_day:
        return False
    return (publish_day - day).days <= MAX_STAT_LAG_DAYS


def _coerce_stat_date(value: str, published: datetime) -> str:
    """只收下不晚于发布日、并且离发布日不太远的日期。不拿发布日减一天来填。

    模型若只回了图上的「M月D日」，年份按标题同一套规则从发布日推，不另猜一天。
    """
    token = _vision_date_token(value)
    if not token:
        return ""
    if _trade_date(token):
        parsed = date.fromisoformat(token)
    else:
        iso = trade_date_from_title(f"{token}ETF基金申购和赎回", published)
        if not iso:
            return ""
        parsed = date.fromisoformat(iso)
    if not _stat_within_lag(parsed, published):
        return ""
    return parsed.isoformat()


def body_trade_dates(html_text: str, published: datetime) -> list[str]:
    """只从正文区域读日期。上一篇/下一篇链接里的月日不算这篇的统计日。"""
    text = _NEIGHBOR_BLOCK.sub(" ", html_text or "")
    region = _region(
        text,
        'id="js_content"',
        ('id="js_tags"', 'id="js_pc_qr_code"', 'class="rich_media_tool"'),
    )
    if not region:
        region = ""
        match = re.search(r'<div class="post_body">(.*?)</div>', text, re.S)
        if match:
            region = match.group(1)
    plain = re.sub(r"<[^>]+>", " ", region)
    found: list[str] = []
    for match in re.finditer(r"(20\d{2})-(\d{2})-(\d{2})", plain):
        coerced = _coerce_stat_date(
            f"{match.group(1)}-{match.group(2)}-{match.group(3)}",
            published,
        )
        if coerced:
            found.append(coerced)
    for match in re.finditer(r"(\d{1,2})月(\d{1,2})日", plain):
        synthetic = f"{match.group(1)}月{match.group(2)}日ETF基金申购和赎回"
        coerced = _coerce_stat_date(trade_date_from_title(synthetic, published), published)
        if coerced:
            found.append(coerced)
    return found


def resolve_stat_date(
    title: str,
    published: datetime,
    image_dates: list[str] | None = None,
    body_dates: list[str] | None = None,
) -> dict:
    """决定统计日，并留下标题、配图和正文各自看到的日期。

    至少两张配图写成同一个合法日期时，这个日期可以盖过错误标题。
    只有一张图给出不同日期时，当成模型幻觉，不盖过落在发布窗口里的标题。
    配图彼此冲突，或标题离发布日太远又没有配图共识时，待核，不写日期。
    不用「发布日减一天」。
    """
    raw_title = trade_date_from_title(title, published)
    title_date = ""
    if raw_title and _stat_within_lag(date.fromisoformat(raw_title), published):
        title_date = raw_title
    image_text = [_vision_date_token(raw) for raw in (image_dates or [])]
    images = [
        coerced
        for token in image_text
        if token and (coerced := _coerce_stat_date(token, published))
    ]
    body = [
        coerced
        for raw in (body_dates or [])
        if (coerced := _coerce_stat_date(str(raw or ""), published))
    ]
    counts: dict[str, int] = {}
    for item in images:
        counts[item] = counts.get(item, 0) + 1
    consensus = [day for day, count in counts.items() if count >= 2]
    decision = {
        "title": title,
        "title_trade_date": raw_title,
        "image_date_text": [token for token in image_text if token],
        "image_trade_dates": images,
        "body_trade_dates": body,
        "basis": "undated",
        "trade_date": "",
        "review": False,
    }
    if len(consensus) > 1:
        decision["basis"] = "image_conflict"
        decision["review"] = True
        return decision
    if len(consensus) == 1:
        chosen = consensus[0]
        if body and any(item != chosen for item in body):
            decision["basis"] = "body_conflict"
            decision["review"] = True
            return decision
        if title_date and title_date != chosen:
            decision["basis"] = "image_consensus"
        elif title_date == chosen and body:
            decision["basis"] = "title_images_body"
        elif title_date == chosen:
            decision["basis"] = "title_and_images"
        elif body:
            decision["basis"] = "images_and_body"
        else:
            decision["basis"] = "image_consensus"
        decision["trade_date"] = chosen
        return decision
    if title_date:
        decision["trade_date"] = title_date
        decision["basis"] = "title"
        return decision
    distinct = list(dict.fromkeys(images))
    if len(distinct) == 1:
        decision["trade_date"] = distinct[0]
        decision["basis"] = "vision_single"
        return decision
    if len(distinct) > 1:
        decision["basis"] = "image_conflict"
        decision["review"] = True
        return decision
    if raw_title and not title_date:
        decision["basis"] = "title_too_far"
        decision["review"] = True
    return decision


def apply_trade_date(title: str, published: datetime, extracted: dict) -> dict:
    """统计日以配图共识为准；标题只在没有可信冲突时使用。

    调用方传入 ``image_trade_dates`` 时按每张图计票。没传时，把抽取结果里的
    单个 ``trade_date`` 当作一张图的日期，因此一张图改不了标题。
    """
    image_dates = extracted.get("image_trade_dates")
    if not isinstance(image_dates, list):
        image_dates = [str(extracted.get("trade_date") or "")]
    body_dates = extracted.get("body_trade_dates")
    if not isinstance(body_dates, list):
        body_dates = []
    decision = resolve_stat_date(title, published, image_dates, body_dates)
    out = {
        key: value
        for key, value in extracted.items()
        if key not in {
            "image_trade_dates",
            "body_trade_dates",
            "_stat_decision",
            "_overview_has_total_row",
            "_overview_total_row_label",
            "_cleaned_empty",
        }
    }
    out["trade_date"] = "" if decision["review"] else decision["trade_date"]
    out["_stat_decision"] = decision
    return out


def flow_title_for(day: date) -> str:
    return f"{day.month}月{day.day}日ETF基金申购和赎回"


def expected_trade_day(now: datetime) -> date:
    """今早这篇的统计日是上一个交易日，不是自然日昨天。"""
    found = previous_trading_day(now.astimezone(CN_TZ).date())
    if found is not None:
        return found
    return now.astimezone(CN_TZ).date() - timedelta(days=1)


def select_stat_article(refs: list[ArticleRef], stat_day: date) -> ArticleRef | None:
    """只收标题统计日正好是 stat_day 的稿。更早的列表项不能冒充这一天。"""
    wanted = stat_day.isoformat()
    matched = [
        ref
        for ref in refs
        if trade_date_from_title(ref.title, ref.published_at) == wanted
    ]
    if not matched:
        return None
    matched.sort(key=lambda ref: ref.published_at, reverse=True)
    return matched[0]


def newest_flow_stat(refs: list[ArticleRef]) -> str:
    days = [
        day
        for ref in refs
        if (day := trade_date_from_title(ref.title, ref.published_at))
    ]
    return max(days) if days else ""


def classify_sogou_page(html_text: str) -> str:
    """搜狗 HTTP 200 但没有解析出目标稿时，区分空结果和页面结构变化。

    返回 empty、html_changed 或 captcha。已经解析出稿件时不要调用。
    """
    text = html_text or ""
    if "antispider" in text or "请输入验证码" in text:
        return "captcha"
    plain = _plain(text)
    has_title = bool(_FLOW_TITLE.search(plain))
    has_link = "weixin.sogou.com/link" in text or "/link?" in text
    recognizable = "news-list" in text or "all-time-y2" in text or "<ul" in text.lower()
    if has_title and not has_link:
        return "html_changed"
    if has_title and has_link:
        return "html_changed"
    if recognizable:
        return "empty"
    return "html_changed"


def choose_flow_article(
    refs: list[ArticleRef],
    *,
    day: date,
    expect: bool,
) -> tuple[ArticleRef | None, str]:
    """期待新稿时不拿旧稿充数。不期待时用最新一篇做补抓。"""
    flows = [ref for ref in refs if _FLOW_TITLE.search(_plain(ref.title))]
    today = [ref for ref in flows if _on_day(ref.published_at, day)]
    if today:
        today.sort(key=lambda ref: ref.published_at, reverse=True)
        return today[0], "today"
    if expect or not flows:
        return None, "missing"
    flows.sort(key=lambda ref: ref.published_at, reverse=True)
    return flows[0], "catchup"


def parse_netease_media(html_text: str) -> list[ArticleRef]:
    refs: list[ArticleRef] = []
    for block in re.findall(r'<li class="js-item item">(.*?)</li>', html_text, re.S):
        link = re.search(
            r'href="(https://www\.163\.com/dy/article/([0-9A-Za-z]+)\.html[^"]*)"',
            block,
        )
        title_match = re.search(r'class="title"[^>]*>([^<]+)</a>', block)
        time_match = re.search(r'class="time"[^>]*>([^<]+)</span>', block)
        if not link or not title_match or not time_match:
            continue
        docid = link.group(2)
        published = parse_time(html.unescape(time_match.group(1)).strip())
        if published is None or not _DOCID.match(docid):
            continue
        refs.append(
            ArticleRef(
                article_id=docid,
                title=html.unescape(title_match.group(1)).strip(),
                url=f"https://www.163.com/dy/article/{docid}.html",
                published_at=published,
                channel="netease",
            )
        )
    return refs


def parse_netease_article(html_text: str, ref: ArticleRef) -> ArticlePage:
    doc = re.search(r'data-docid="([0-9A-Za-z]+)"', html_text)
    if doc and doc.group(1) != ref.article_id:
        raise ExtractFailedError("文章 id 不一致")
    title = _h1(html_text) or ref.title
    if not _FLOW_TITLE.search(_plain(title)):
        raise ExtractFailedError("文章标题不是申购赎回")
    body = re.search(r'<div class="post_body">(.*?)</div>', html_text, re.S)
    images = _image_urls(body.group(1) if body else "")
    return ArticlePage(
        article_id=ref.article_id,
        title=title,
        url=ref.url,
        published_at=ref.published_at,
        images=images[:MAX_STORED_IMAGES],
        channel="netease",
        body_dates=tuple(body_trade_dates(html_text, ref.published_at)),
    )


def parse_sogou_account(html_text: str, now: datetime) -> list[ArticleRef]:
    if "antispider" in html_text or "请输入验证码" in html_text:
        raise RuntimeError("搜狗微信搜索需要验证码")
    refs: list[ArticleRef] = []
    for block in re.findall(r"<li\b[^>]*>(.*?)</li>", html_text, re.S | re.I):
        anchors = re.findall(r"<a\b[^>]*>(.*?)</a>", block, re.S | re.I)
        if ACCOUNT not in {_plain(item) for item in anchors}:
            continue
        for match in re.finditer(
            r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            block,
            re.S | re.I,
        ):
            title = _plain(match.group(2))
            if not _FLOW_TITLE.search(title):
                continue
            href = _normalize_sogou_href(match.group(1))
            if not href:
                continue
            published = _sogou_time(block[match.end() : match.end() + 240], now)
            if published is None:
                continue
            refs.append(
                ArticleRef(
                    article_id="",
                    title=title,
                    url=href,
                    published_at=published,
                    channel="wechat",
                )
            )
    return refs


def parse_sogou_articles(html_text: str, now: datetime) -> list[ArticleRef]:
    """搜狗微信文章搜索（type=2）。只收公众号「ETF领航者」的申赎稿。"""
    if "antispider" in html_text or "请输入验证码" in html_text:
        raise RuntimeError("搜狗微信搜索需要验证码")
    refs: list[ArticleRef] = []
    for block in re.findall(r"<li\b[^>]*>(.*?)</li>", html_text, re.S | re.I):
        account = re.search(r'class="all-time-y2"[^>]*>([^<]*)', block)
        if account is None or _plain(account.group(1)) != ACCOUNT:
            continue
        published = _sogou_time(block, now)
        if published is None:
            continue
        for match in re.finditer(
            r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
            block,
            re.S | re.I,
        ):
            title = _plain(match.group(2))
            if not _FLOW_TITLE.search(title):
                continue
            href = _normalize_sogou_href(match.group(1))
            if not href:
                continue
            refs.append(
                ArticleRef(
                    article_id="",
                    title=title,
                    url=href,
                    published_at=published,
                    channel="wechat",
                )
            )
            break
    return refs


def parse_sogou_js_redirect(html_text: str) -> str:
    """从搜狗跳转页的 ``url += '...'`` 片段拼出 mp.weixin.qq.com 原文地址。

    拼出来的地址不是 https 的微信原文时返回空字符串，调用方不要跟着跳。
    """
    found = ""
    parts: list[str] = []
    for match in _SOGOU_URL_PART.finditer(html_text or ""):
        # 不能用 html.unescape: 会把 &timestamp= 解成 ×tamp=（见 _unescape_url_fragment）
        fragment = _unescape_url_fragment(match.group(3))
        if match.group(1) != "+":
            found = _mp_article_url("".join(parts)) or found
            parts = [fragment] if fragment else []
            continue
        if fragment:
            parts.append(fragment)
    return _mp_article_url("".join(parts)) or found


def _js_unescape(value: str) -> str:
    def repl(match: re.Match) -> str:
        token = match.group(1)
        if len(token) == 5 and token[0] == "u":
            return chr(int(token[1:], 16))
        if len(token) == 3 and token[0] == "x":
            return chr(int(token[1:], 16))
        return {
            "n": "\n",
            "r": "\r",
            "t": "\t",
            "\\": "\\",
            "'": "'",
            '"': '"',
            "/": "/",
        }.get(token, token)

    return _JS_ESCAPE.sub(repl, value or "")


def _unescape_url_fragment(value: str) -> str:
    """解码可能拼进 URL 的 JS 字符串片段。只解 ``&amp;`` 和 ``\\uXXXX`` / ``\\xXX``。

    不能用 ``html.unescape``。HTML5 的命名实体允许省略分号，``&timestamp=`` 里的
    ``&times`` 会被当成 ``&times``（乘号）解成 ``×``，查询串就变成 ``×tamp=``
    （``×`` 编码后是 ``%C3%97``）。同一个坑还有 ``&times;`` 本身、``&sect`` 之类：
    任何形如 ``&`` + 实体名 + 尾随字符的查询参数都可能被吃掉。

    这里只做两种在 URL 里确定无歧义的转换：

    * ``&amp;`` → ``&``，循环到稳定（``&amp;amp;`` 可能层层转义）
    * 已有的 ``_js_unescape``（``\\u0026`` / ``\\x26`` / ``\\/`` 等）

    其余实体一律原样保留。少解一个实体最多让参数名多出 ``&amp;`` 字样（调用方按
    字面量 ``&`` 切分时仍能拿到正确的键），而多解一个就会把 URL 解坏。
    """
    text = value or ""
    for _ in range(4):
        decoded = text.replace("&amp;", "&")
        if decoded == text:
            break
        text = decoded
    return _js_unescape(text)


def _mp_article_url(url: str) -> str:
    text = (url or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return ""
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or parsed.password or host != WECHAT_HOST:
        return ""
    return text


def index_flow_refs(refs: list[ArticleRef]) -> dict[str, ArticleRef]:
    """按标题里的交易日索引。同一天保留发布时间更晚的一篇。"""
    found: dict[str, ArticleRef] = {}
    for ref in refs:
        day = trade_date_from_title(ref.title, ref.published_at)
        if not day:
            continue
        previous = found.get(day)
        if previous is None or ref.published_at >= previous.published_at:
            found[day] = ref
    return found


MISSING_SOURCE = "源缺失"
# 当日 MISSING_SOURCE 的有限冷却重试：仅当日有效，冷却后可再探测有限次数。
MISSING_SOURCE_RETRY_COOLDOWN_S = 2 * 3600
MISSING_SOURCE_MAX_RETRIES = 2
_BACKFILL_NAME = "etf_flow_backfill.json"
_DISCOVERED_NAME = "etf_flow_discovered.json"
_PROBE_NAME = "etf_flow_probe.json"
_DATE_TEXT = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def backfill_dates(
    *,
    dates: str = "",
    since: str = "",
    until: str = "",
    today: date | None = None,
) -> list[str]:
    """指定日期，或 ``since`` 到 ``until`` 的工作日。没有 2026-07-08 下限。

    区间跳过周六日。``--dates`` 里的日期按原样保留，用来补单个交易日。
    """
    picked: list[str] = []
    for part in dates.replace("，", ",").split(","):
        text = part.strip()
        if not text:
            continue
        if not _DATE_TEXT.match(text):
            raise ValueError(f"日期格式应为 YYYY-MM-DD: {text}")
        date.fromisoformat(text)
        picked.append(text)
    if since or until:
        if not since:
            raise ValueError("填写了 until 时也要填写 since")
        if not _DATE_TEXT.match(since):
            raise ValueError(f"日期格式应为 YYYY-MM-DD: {since}")
        start = date.fromisoformat(since)
        if until:
            if not _DATE_TEXT.match(until):
                raise ValueError(f"日期格式应为 YYYY-MM-DD: {until}")
            end = date.fromisoformat(until)
        else:
            end = today or _cn_now().date()
        if end < start:
            raise ValueError("since 不能晚于 until")
        cursor = start
        while cursor <= end:
            if cursor.weekday() < 5:
                picked.append(cursor.isoformat())
            cursor += timedelta(days=1)
    ordered: list[str] = []
    seen: set[str] = set()
    for day in picked:
        if day in seen:
            continue
        seen.add(day)
        ordered.append(day)
    return ordered


def backfill_etf_flow(
    client: httpx.Client | None = None,
    *,
    dates: list[str],
    now: datetime | None = None,
    data_dir: Path | None = None,
    retry_missing: bool = False,
) -> dict:
    """回补指定交易日的申赎稿。

    先读网易号列表。列表目前包含早于 2026-07-08 的稿，这些日期不另设下限。
    列表里没有的日期再按标题搜微信归档。两边都没有文章时记「源缺失」，
    历史日期默认不再重试；记录当天的 MISSING_SOURCE 可按冷却窗口有限重试，
    次数用尽后停止。搜狗额度用尽时留到下次，不写成源缺失。
    """
    now = (now or _cn_now()).astimezone(CN_TZ)
    root = data_dir or settings.data_dir
    status = _load_backfill_status(root)
    retries = _load_missing_retries(root)
    stored = _stored_flow_dates()
    missing: list[str] = []
    deferred: list[str] = []
    errors: list[str] = []
    skipped: list[str] = []
    inserted = 0
    duplicate = 0
    pending: list[str] = []
    retrying: set[str] = set()
    today = now.date().isoformat()
    for day in dates:
        if not _DATE_TEXT.match(day):
            errors.append(f"{day}: 日期格式应为 YYYY-MM-DD")
            continue
        if day in stored:
            skipped.append(day)
            continue
        if status.get(day) == MISSING_SOURCE and not retry_missing:
            entry = retries.get(day) or {}
            if str(entry.get("recorded_date") or "") != today:
                skipped.append(day)
                continue
            try:
                retry_count = int(entry.get("retries") or 0)
            except (TypeError, ValueError):
                retry_count = 0
            if retry_count >= MISSING_SOURCE_MAX_RETRIES:
                skipped.append(day)
                continue
            next_at = _parse_backfill_time(entry.get("next_retry_at"))
            if next_at is not None and now < next_at:
                skipped.append(day)
                continue
            retrying.add(day)
            pending.append(day)
            continue
        pending.append(day)
    summary = {
        "inserted": inserted,
        "duplicate": duplicate,
        "missing": missing,
        "deferred": deferred,
        "errors": errors,
        "skipped": skipped,
    }
    if not pending:
        return summary
    own = client is None
    client = client or _page_client()
    try:
        refs, netease_error = _netease_refs(client)
        indexed = index_flow_refs(refs)
        for day in pending:
            ref = indexed.get(day)
            if ref is None:
                try:
                    found, blocked = _search_wechat_archive(
                        client, now, root, date.fromisoformat(day),
                    )
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{day}: {_public_error(exc) or '微信归档搜索失败'}")
                    deferred.append(day)
                    continue
                if blocked:
                    deferred.append(day)
                    continue
                if found is None:
                    if netease_error is not None:
                        errors.append(f"{day}: {_public_error(netease_error)}")
                        deferred.append(day)
                        continue
                    _record_missing_retry(
                        root, status, day, now, retried=day in retrying,
                    )
                    missing.append(day)
                    continue
                ref = found
            if not vision_api_key():
                errors.append(f"{day}: 未配置 VISION_AI_API_KEY")
                deferred.append(day)
                continue
            try:
                saved = _ingest_ref(client, ref)
            except ExtractBudgetExceededError:
                logger.warning("ETF领航者回补 %s 超出单次抽取预算，留待下次", day)
                deferred.append(day)
                continue
            except Exception as exc:  # noqa: BLE001 — 单日失败不能挡住其余日期
                errors.append(f"{day}: {_public_error(exc) or '采集失败'}")
                continue
            inserted += int(saved.get("inserted") or 0)
            duplicate += int(saved.get("duplicate") or 0)
            _remember_backfill(root, status, day, "已入库")
            _note_stored_recovery(root)
    finally:
        if own:
            client.close()
    summary["inserted"] = inserted
    summary["duplicate"] = duplicate
    return summary


def _search_wechat_archive(
    client,
    now: datetime,
    root: Path,
    day: date,
) -> tuple[ArticleRef | None, bool]:
    """返回 (稿件, 是否因额度没搜)。搜过但没有稿件时是 (None, False)。"""
    budget = root / "news" / "etf_sogou_budget.json"
    if not sogou_begin(budget, now):
        return None, True
    title = flow_title_for(day)
    html_text, _final = _fetch(
        client,
        SOGOU_SEARCH_URL,
        allow_hosts={"weixin.sogou.com"},
        params={"type": "2", "query": f"{ACCOUNT} {title}", "ie": "utf8"},
    )
    wanted = day.isoformat()
    for ref in parse_sogou_articles(html_text, now):
        if trade_date_from_title(ref.title, ref.published_at) == wanted:
            return ref, False
    return None, False


def _stored_flow_dates() -> set[str]:
    """已入库的统计日。优先用当初判定写下的 trade_date，标题写错时不再算成另一个日子。"""
    from app.news.service import get_store

    found: set[str] = set()
    for title, published_at, raw_text in get_store().source_flow_rows(SOURCE):
        try:
            payload = json.loads(raw_text) if raw_text else {}
        except json.JSONDecodeError:
            payload = {}
        day = _trade_date(payload.get("trade_date")) if isinstance(payload, dict) else ""
        if day:
            found.add(day)
            continue
        published = parse_time(published_at)
        if published is None:
            continue
        titled = trade_date_from_title(title, published)
        if titled:
            found.add(titled)
    return found


def _backfill_path(root: Path) -> Path:
    return root / "news" / _BACKFILL_NAME


def _load_backfill_status(root: Path) -> dict[str, str]:
    payload = _load_backfill_document(root)
    raw = payload.get("dates")
    if not isinstance(raw, dict):
        return {}
    return {str(key): str(value) for key, value in raw.items() if _DATE_TEXT.match(str(key))}


def _load_backfill_document(root: Path) -> dict:
    payload = _load_budget(_backfill_path(root))
    return payload if isinstance(payload, dict) else {}


def _load_missing_retries(root: Path) -> dict[str, dict]:
    raw = _load_backfill_document(root).get("missing_retries")
    if not isinstance(raw, dict):
        return {}
    return {
        str(key): dict(value)
        for key, value in raw.items()
        if _DATE_TEXT.match(str(key)) and isinstance(value, dict)
    }


def _write_backfill_document(
    root: Path, status: dict[str, str], retries: dict[str, dict],
) -> None:
    payload: dict = {"dates": status}
    if retries:
        payload["missing_retries"] = retries
    path = _backfill_path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError as exc:
        logger.warning("ETF领航者回补状态写不进去: %s", _public_error(exc))


def _remember_backfill(root: Path, status: dict[str, str], day: str, value: str) -> None:
    status[day] = value
    retries = _load_missing_retries(root)
    if value != MISSING_SOURCE:
        retries.pop(day, None)
    _write_backfill_document(root, status, retries)


def _parse_backfill_time(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CN_TZ)
    return moment.astimezone(CN_TZ)


def _record_missing_retry(
    root: Path,
    status: dict[str, str],
    day: str,
    now: datetime,
    *,
    retried: bool,
) -> None:
    """记 MISSING_SOURCE 并维护当日有限冷却重试元数据（历史日期不自动重试）。"""
    retries = _load_missing_retries(root)
    entry = retries.get(day) or {}
    today = now.date().isoformat()
    prior_recorded = str(entry.get("recorded_date") or "")
    if retried and prior_recorded == today:
        try:
            count = int(entry.get("retries") or 0) + 1
        except (TypeError, ValueError):
            count = 1
    else:
        count = 0
    next_at = ""
    if count < MISSING_SOURCE_MAX_RETRIES:
        next_at = (
            now + timedelta(seconds=max(0.0, MISSING_SOURCE_RETRY_COOLDOWN_S))
        ).isoformat(timespec="seconds")
    retries[day] = {
        "recorded_date": today,
        "retries": count,
        "last_attempt_at": now.isoformat(timespec="seconds"),
        "next_retry_at": next_at,
    }
    status[day] = MISSING_SOURCE
    _write_backfill_document(root, status, retries)


def main(argv: list[str] | None = None) -> int:
    """命令行回补，或用一篇微信原文补采。``--since`` 可以早于 2026-07-08。"""
    import argparse

    parser = argparse.ArgumentParser(description="回补 ETF领航者指定交易日的申赎稿，或用微信原文链接补采")
    parser.add_argument("--data-dir", default="", help="TSP data 目录，默认 DATA_DIR 或 ./data")
    parser.add_argument("--dates", default="", help="逗号分隔的交易日，如 2026-07-07,2026-06-30")
    parser.add_argument("--since", default="", help="回补起点（含）。可以早于 2026-07-08")
    parser.add_argument("--until", default="", help="回补终点（含）。默认今天（北京时间）")
    parser.add_argument("--retry-missing", action="store_true", help="重新查找已经标成源缺失的日期")
    parser.add_argument(
        "--url",
        default="",
        help="直接采集一篇 mp.weixin.qq.com 文章，支持 /s/ 短链",
    )
    parser.add_argument(
        "--fetch-check",
        default="",
        help="只走 DeepSeek Fetch 兜底解析一篇微信长链并打印结果，不入库",
    )
    args = parser.parse_args(argv)
    root = _cli_data_dir(args.data_dir)
    if args.fetch_check.strip():
        return _fetch_check(args.fetch_check, root)
    if args.url.strip():
        if args.dates.strip() or args.since.strip() or args.until.strip() or args.retry_missing:
            print("--url 不要和回补日期一起用。")
            return 2
        try:
            result = ingest_wechat_url(args.url, data_dir=root)
        except ExtractFailedError as exc:
            print(_public_error(exc) or "采集失败")
            return 1
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result.get("found") else 1
    try:
        days = backfill_dates(dates=args.dates, since=args.since, until=args.until)
    except ValueError as exc:
        print(str(exc))
        return 2
    if not days:
        print("没有要回补的日期。用 --dates、--since，或 --url。")
        return 2
    summary = backfill_etf_flow(dates=days, data_dir=root, retry_missing=args.retry_missing)
    print(json.dumps(summary, ensure_ascii=False))
    return 1 if summary.get("errors") else 0


def _cli_data_dir(raw: str) -> Path:
    import os

    from app.config import settings

    if raw:
        return Path(raw)
    env = os.environ.get("DATA_DIR") or ""
    if env:
        return Path(env)
    return Path(settings.data_dir)


def parse_wechat_article(html_text: str, final_url: str, ref: ArticleRef) -> ArticlePage:
    article_id = wechat_article_id(final_url)
    if not article_id:
        raise ExtractFailedError("微信文章缺少 id")
    title = _activity_title(html_text) or ref.title
    if not _FLOW_TITLE.search(_plain(title)):
        raise ExtractFailedError("文章标题不是申购赎回")
    fragment = _region(
        html_text,
        'id="js_content"',
        ('id="js_tags"', 'id="js_pc_qr_code"', 'class="rich_media_tool"'),
    )
    return ArticlePage(
        article_id=article_id,
        title=title,
        url=_clean_wechat_url(final_url),
        published_at=ref.published_at,
        images=_image_urls(fragment)[:MAX_STORED_IMAGES],
        channel="wechat",
        body_dates=tuple(body_trade_dates(html_text, ref.published_at)),
    )


def _clean_wechat_url(url: str) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    pairs = []
    for key in ("__biz", "mid", "idx", "sn"):
        values = query.get(key)
        if values and values[0]:
            pairs.append((key, values[0]))
    if not pairs:
        return url.split("#", 1)[0][:500]
    return "https://mp.weixin.qq.com/s?" + urlencode(pairs)


def wechat_article_id(url: str) -> str:
    query = parse_qs(urlparse(url).query)
    sn = (query.get("sn") or [""])[0].strip()
    if re.fullmatch(r"[0-9A-Za-z_-]{6,128}", sn):
        return sn
    mid = (query.get("mid") or [""])[0].strip()
    if mid.isdigit():
        return mid
    return ""


def resolve_wechat_article_url(html_text: str, final_url: str) -> str:
    """短链 /s/xxx 没有 sn。从长链和正文里补齐 __biz、mid、idx、sn。

    正文模板里的 ``${window.sn}`` 不是合法参数。真实 JS 赋值可以盖过这种占位。
    跳转地址上已经合格的 sn 不被另一条链接覆盖。
    """
    params = _wechat_query_params(final_url)
    text = html.unescape(html_text or "")
    text = text.replace("\\u0026", "&").replace("\\/", "/")
    # 先用这篇自己的 var mid/sn。上一篇、下一篇链接里的 mid 只补空缺，不能盖过。
    for key, value in _wechat_js_params(_NEIGHBOR_BLOCK.sub(" ", text)).items():
        _fill_param(params, key, value)
    for match in re.finditer(
        r"https://mp\.weixin\.qq\.com/s\?[^\"'\s<>\\]+",
        _NEIGHBOR_BLOCK.sub(" ", text),
        re.I,
    ):
        for key, value in _wechat_query_params(match.group(0)).items():
            _fill_param(params, key, value)
    if not params.get("sn") and not (params.get("mid") or "").isdigit():
        return (final_url or "").split("#", 1)[0][:500]
    if params.get("mid") and not params.get("idx"):
        params["idx"] = "1"
    pairs = [(key, params[key]) for key in ("__biz", "mid", "idx", "sn") if params.get(key)]
    if not pairs:
        return (final_url or "").split("#", 1)[0][:500]
    return "https://mp.weixin.qq.com/s?" + urlencode(pairs)


def wechat_published_at(html_text: str) -> datetime | None:
    """微信正文里的发布时间。短链补采没有列表时间，只能读页面。

    ``publish_time`` 节点经常是空的，由前端再填。没有它、也没有 unix ``ct`` 时，
    读 ``create_time: 'YYYY-MM-DD HH:MM'``，按北京时间理解。
    """
    text = html.unescape(html_text or "")
    match = re.search(r"""id=["']publish_time["'][^>]*>([^<]+)""", text)
    if match:
        parsed = _parse_cn_clock(match.group(1))
        if parsed is not None:
            return parsed
    ct = re.search(r"""(?<![A-Za-z0-9_])ct\s*[:=]\s*["'](\d{10})["']""", text)
    if ct:
        try:
            return datetime.fromtimestamp(int(ct.group(1)), tz=CN_TZ)
        except (OSError, OverflowError, ValueError):
            pass
    created = re.search(
        r"""(?<![A-Za-z0-9_])(?:ori_create_time|create_time)\s*[:=]\s*["']"""
        r"""(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?)["']""",
        text,
    )
    if not created:
        return None
    return parse_time(created.group(1).replace("T", " "))


def _wechat_query_params(url: str) -> dict[str, str]:
    # 这里同样不能 html.unescape: 微信地址常带 &timestamp=, 整段解码后 &sn=xxx&timestamp=
    # 会变成 &sn=xxx×tamp=, sn 的值被吃掉, 只剩 __biz/mid/idx, 于是又落回「缺少 id」。
    query = parse_qs(urlparse(_unescape_url_fragment(url or "")).query)
    found: dict[str, str] = {}
    for key in ("__biz", "mid", "idx", "sn"):
        values = query.get(key) or []
        if not values:
            continue
        _fill_param(found, key, str(values[0]))
    return found


def _fill_param(params: dict[str, str], key: str, value: str) -> None:
    """空缺或占位才写入。已经合格的值保持不动。"""
    cleaned = _clean_param(key, value)
    if not cleaned:
        return
    current = params.get(key) or ""
    if current and _clean_param(key, current):
        return
    params[key] = cleaned


def _clean_param(key: str, value: str) -> str:
    name = "biz" if key == "__biz" else key
    return _valid_js_value(name, (value or "").strip())


def _wechat_js_params(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    biz = _grab_js(text, "biz") or _grab_js(text, "__biz")
    if biz:
        found["__biz"] = biz
    for key in ("mid", "idx", "sn"):
        value = _grab_js(text, key)
        if value:
            found[key] = value
    return found


def _grab_js(text: str, name: str) -> str:
    pattern = rf"""(?<![A-Za-z0-9_])["']?{re.escape(name)}["']?\s*[:=]\s*["']([^"']*)["']"""
    for match in re.finditer(pattern, text):
        value = _valid_js_value(name, match.group(1).strip())
        if value:
            return value
    return ""


def _valid_js_value(name: str, value: str) -> str:
    # ${window.sn} 这类模板会出现在正文链接里，不能当成已经解析出的参数。
    if not value or any(mark in value for mark in ("$", "{", "}")):
        return ""
    if name in {"mid", "idx"}:
        return value if value.isdigit() else ""
    if name == "sn":
        return value if re.fullmatch(r"[0-9A-Za-z_-]{6,128}", value) else ""
    if name in {"biz", "__biz"}:
        return value if re.fullmatch(r"[0-9A-Za-z_=+/-]{4,128}", value) else ""
    return ""


def _parse_cn_clock(raw: str) -> datetime | None:
    match = re.search(
        r"(?P<y>\d{4})\s*年\s*(?P<m>\d{1,2})\s*月\s*(?P<d>\d{1,2})\s*日"
        r"(?:\s*(?P<h>\d{1,2})\s*:\s*(?P<min>\d{2}))?",
        raw or "",
    )
    if not match:
        return parse_time(raw)
    try:
        return datetime(
            int(match.group("y")),
            int(match.group("m")),
            int(match.group("d")),
            int(match.group("h") or 0),
            int(match.group("min") or 0),
            tzinfo=CN_TZ,
        )
    except ValueError:
        return None


def vision_payload(
    client,
    images: list[str],
    *,
    model: str,
    max_tokens: int | None = None,
) -> dict:
    """一次请求只放一张表。表格 OCR 不关思考。

    image_url 用 data URL。tokenhub 拉不到 nimg.ws.126.net，远程地址会 400。
    max_tokens 只在长度截断后的那一次重试里提高，不关掉思考。
    """
    content: list[dict] = [{"type": "text", "text": VISION_PROMPT}]
    kept = 0
    for url in images:
        normalized = _normalize_image(url)
        if not normalized:
            continue
        content.append({"type": "image_url", "image_url": {"url": _image_data_url(client, normalized)}})
        kept += 1
        if kept >= VISION_BATCH_SIZE:
            break
    body = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
    }
    body.update(vision_generation(model, ocr=True))
    if "temperature" not in body:
        body["temperature"] = 0
    if max_tokens is not None:
        body["max_tokens"] = max(int(max_tokens), body["max_tokens"])
    return body


def _message_text(payload: dict) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("视觉模型没有返回内容")
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        content = "".join(parts)
    if isinstance(content, str) and content.strip():
        return content
    # glm 思考占满预算时，JSON 可能只写在 reasoning_content 里。
    reasoning = message.get("reasoning_content") if isinstance(message, dict) else None
    blob = _json_object_text(reasoning if isinstance(reasoning, str) else "")
    if blob:
        return blob
    raise EmptyVisionError("视觉模型没有返回内容")


def _json_object_text(text: str) -> str:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return ""
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    return text[start : end + 1]


def _stopped_for_length(payload: dict) -> bool:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return False
    reason = choices[0].get("finish_reason")
    return isinstance(reason, str) and reason.strip().lower() == "length"


def parse_vision_response(payload: dict, *, allow_cleaned_empty: bool = False) -> dict:
    parsed = parse_json_object(_message_text(payload))
    return normalize_flow(
        parsed,
        strict_overview=True,
        defer_orphan_category_suffix=True,
        warn_outlier=False,
        allow_cleaned_empty=allow_cleaned_empty,
    )


def parse_json_object(text: str) -> dict:
    raw = re.sub(r"^```(?:json)?\s*", "", text.strip())
    raw = re.sub(r"\s*```$", "", raw)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("视觉模型没有返回 JSON") from None
        payload = json.loads(raw[start : end + 1])
    if not isinstance(payload, dict):
        raise ValueError("视觉模型返回的不是对象")
    return payload


def normalize_flow(
    payload: dict,
    *,
    strict_overview: bool = False,
    defer_orphan_category_suffix: bool = False,
    warn_outlier: bool = True,
    allow_cleaned_empty: bool = False,
) -> dict:
    payload = _canonicalize_payload(payload)
    has_flow_shape = any(key in payload for key in _FLOW_SCHEMA_KEYS)
    broad = _rows(payload.get("broad_index"), with_code=True)
    raw_categories = _rows(payload.get("categories"), with_code=False)
    categories = _filter_category_section_headers(
        raw_categories,
        defer_orphan_suffix=defer_orphan_category_suffix,
    )
    dropped_dirty_categories = len(categories) < len(raw_categories)
    etfs = _rows(payload.get("etfs"), with_code=True)
    kept_broad: list[dict] = []
    for row in broad:
        if _is_fund_code(str(row.get("code") or "")):
            etfs.append(row)
        else:
            kept_broad.append(row)
    overview, overview_vote, overview_label = _resolve_overview(
        payload,
        categories,
        strict=strict_overview,
        warn_outlier=warn_outlier,
    )
    extracted: dict = {
        "trade_date": _vision_date_token(payload.get("trade_date")),
        "unit": _unit(payload.get("unit")),
        "overview": overview,
        "broad_index": _cap_rows(
            kept_broad, MAX_BROAD, label="宽基", cap_name="MAX_BROAD", dedupe=False
        ),
        "categories": _cap_rows(
            categories, MAX_CATEGORY, label="分类", cap_name="MAX_CATEGORY", dedupe=False
        ),
        "etfs": _cap_etfs(etfs),
    }
    if overview_vote is not None:
        extracted["_overview_has_total_row"] = overview_vote
        if overview_label:
            extracted["_overview_total_row_label"] = overview_label
    if not _has_number(extracted):
        if (
            allow_cleaned_empty
            and has_flow_shape
            and (overview_vote is False or dropped_dirty_categories)
        ):
            extracted["_cleaned_empty"] = True
            return _shrink(extracted)
        raise ValueError("视觉模型没有抽出申赎数字")
    return _shrink(extracted)


def _month_day_key(token: str) -> tuple[int, int] | None:
    text = _vision_date_token(token)
    iso = _trade_date(text)
    if iso:
        parsed = date.fromisoformat(iso)
        return parsed.month, parsed.day
    match = re.fullmatch(r"(\d{1,2})月(\d{1,2})日", text)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _agreed_vision_date(left, right) -> str:
    """两次读图的日期不一致时，这张图不投票。只有月日和完整日期指同一天则保留。"""
    first = _vision_date_token(left)
    second = _vision_date_token(right)
    if not first or not second or first == second:
        return first or second
    if _month_day_key(first) and _month_day_key(first) == _month_day_key(second):
        return first
    return ""


def agree_flow_reads(
    left: dict,
    right: dict,
    third: dict | None = None,
    *,
    defer_orphan_category_suffix: bool = False,
) -> tuple[dict, list[dict]]:
    """合并两次抽取并逐格收集冲突。第三次只对冲突格多数决，不引入新行。"""
    third_present = isinstance(third, dict)
    conflicts: list[dict] = []
    overview, overview_vote, overview_label = _agree_overview(
        left, right, third, conflicts=conflicts
    )
    third_broad = (third.get("broad_index") or []) if third_present else None
    third_categories = (third.get("categories") or []) if third_present else None
    third_etfs = (third.get("etfs") or []) if third_present else None
    agreed_categories = _filter_category_section_headers(
        _agree_rows_with_conflicts(
            left.get("categories") or [],
            right.get("categories") or [],
            third_categories,
            section="categories",
            conflicts=conflicts,
        ),
        defer_orphan_suffix=defer_orphan_category_suffix,
    )
    extracted: dict = {
        "trade_date": _agreed_vision_date(left.get("trade_date"), right.get("trade_date")),
        "unit": left.get("unit") or right.get("unit") or "",
        "overview": overview,
        "broad_index": _cap_rows(
            _agree_rows_with_conflicts(
                left.get("broad_index") or [],
                right.get("broad_index") or [],
                third_broad,
                section="broad_index",
                conflicts=conflicts,
            ),
            MAX_BROAD,
            label="宽基",
            cap_name="MAX_BROAD",
        ),
        "categories": _cap_rows(
            agreed_categories,
            MAX_CATEGORY,
            label="分类",
            cap_name="MAX_CATEGORY",
        ),
        "etfs": _cap_etfs(
            _agree_rows_with_conflicts(
                left.get("etfs") or [],
                right.get("etfs") or [],
                third_etfs,
                section="etfs",
                conflicts=conflicts,
            )
        ),
    }
    if overview_vote is not None:
        extracted["_overview_has_total_row"] = overview_vote
        if overview_label:
            extracted["_overview_total_row_label"] = overview_label
    return _shrink(extracted), conflicts


def agree_flow_signs(left: dict, right: dict) -> dict:
    """两次抽取对同一格数值冲突时，该格留空；无冲突时保持首读优先。"""
    extracted, _conflicts = agree_flow_reads(left, right)
    if not _has_number(extracted):
        raise ValueError("两次结果正负号不一致")
    return extracted


def merge_flows(parts: list[dict]) -> dict:
    """把每张表的抽取结果按代码拼起来。同一只基金只留先看到的一行。"""
    if not parts:
        raise ValueError("视觉模型没有抽出申赎数字")
    verified_overview: dict | None = None
    verified_label = ""
    verified_priority = 0
    legacy_overview: dict | None = None
    trade_date = ""
    unit = ""
    buckets: dict[str, list] = {key: [] for key in ("broad_index", "categories", "etfs")}
    for part in parts:
        if not isinstance(part, dict):
            continue
        if not trade_date and part.get("trade_date"):
            trade_date = str(part["trade_date"])
        if not unit and part.get("unit"):
            unit = str(part["unit"])
        vote, label = _read_total_row_vote(part)
        raw_ov = _raw_overview_nums(part.get("overview"))
        if vote is False:
            if _overview_has_number(raw_ov):
                logger.warning(
                    "ETF申赎合并阶段丢弃无合计行确认的 overview label=%s dropped=%s",
                    label or "-",
                    raw_ov,
                )
        elif vote is True:
            if _overview_has_number(raw_ov):
                priority = 2 if _is_qualified_market_total_label(label) else 1
                if verified_overview is None or priority > verified_priority:
                    verified_overview = dict(raw_ov)
                    verified_label = label
                    verified_priority = priority
        elif _overview_has_number(raw_ov):
            if legacy_overview is None:
                legacy_overview = dict(raw_ov)
            else:
                for key in ("net_1d", "net_5d", "net_20d"):
                    if legacy_overview[key] is None and raw_ov[key] is not None:
                        legacy_overview[key] = raw_ov[key]
        for key in buckets:
            for row in part.get(key) or []:
                cleaned = _normalize_row_name(row)
                if cleaned is not None:
                    buckets[key].append(cleaned)
    if verified_overview is not None:
        overview = verified_overview
        merged_label = verified_label
    elif legacy_overview is not None:
        overview = legacy_overview
        merged_label = ""
    else:
        overview = _empty_overview()
        merged_label = ""
    merged_categories = _cap_rows(
        _filter_category_section_headers(buckets["categories"], defer_orphan_suffix=False),
        MAX_CATEGORY,
        label="分类",
        cap_name="MAX_CATEGORY",
    )
    _warn_overview_major_sum_outlier(overview, merged_categories, label=merged_label)
    extracted = {
        "trade_date": trade_date,
        "unit": unit,
        "overview": overview,
        "broad_index": _cap_rows(buckets["broad_index"], MAX_BROAD, label="宽基", cap_name="MAX_BROAD"),
        "categories": merged_categories,
        "etfs": _cap_etfs(buckets["etfs"]),
    }
    if not _has_number(extracted):
        raise ValueError("视觉模型没有抽出申赎数字")
    return _shrink(extracted)


def flow_mentions(extracted: dict) -> tuple[list[StructuredStock], list[str]]:
    sectors: list[str] = []
    for row in list(extracted.get("broad_index") or []) + list(extracted.get("categories") or []):
        name = str(row.get("name") or "").strip()
        if name and name not in sectors:
            sectors.append(name)
        if len(sectors) >= 6:
            break
    stocks: list[StructuredStock] = []
    for row in _ranked_etfs(extracted):
        code = str(row.get("code") or "")
        if not code:
            continue
        stocks.append(StructuredStock(name=str(row.get("name") or code), code=code))
        if len(stocks) >= 8:
            break
    return stocks, sectors


def flow_summary(title: str, extracted: dict) -> str:
    unit = str(extracted.get("unit") or "")
    overview = extracted.get("overview") or {}
    lines = [title]
    if extracted.get("trade_date"):
        lines.append(f"交易日 {extracted['trade_date']}")
    lines.append(
        "全市场净申购 当日 {day}，5日 {five}，20日 {twenty}".format(
            day=_fmt(overview.get("net_1d"), unit),
            five=_fmt(overview.get("net_5d"), unit),
            twenty=_fmt(overview.get("net_20d"), unit),
        )
    )
    broad = _bits(list(extracted.get("broad_index") or [])[:6], unit, with_code=False)
    categories = _bits(list(extracted.get("categories") or [])[:6], unit, with_code=False)
    etfs = _bits(_ranked_etfs(extracted)[:8], unit, with_code=True)
    if broad:
        lines.append("宽基 " + "；".join(broad))
    if categories:
        lines.append("分类 " + "；".join(categories))
    if etfs:
        lines.append("ETF " + "；".join(etfs))
    return "\n".join(lines)[:4000]


def sogou_begin(path: Path, now: datetime) -> bool:
    """一次搜索算一次。一天最多 8 次，两次至少隔 8 分钟。"""
    now = now.astimezone(CN_TZ)
    state = _load_budget(path)
    day = now.date().isoformat()
    if state.get("date") != day:
        state = {"date": day, "count": 0, "last_at": ""}
    try:
        count = int(state.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    if count >= SOGOU_DAILY_CAP:
        return False
    if state.get("last_at"):
        last = parse_time(state.get("last_at"))
        if last is None or now - last < SOGOU_MIN_GAP:
            return False
    state["count"] = count + 1
    state["last_at"] = now.isoformat(timespec="seconds")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except OSError:
        return False
    return True


def _consume_live_sogou(root: Path, now: datetime) -> bool:
    """发现窗口里每次轮询都可以搜标题。08:30 之后最多再搜两次。

    和回补共用一天 8 次、两次至少隔 8 分钟。阶段次数用完不再打搜狗，改看网易号。
    """
    now = now.astimezone(CN_TZ)
    budget = root / "news" / "etf_sogou_budget.json"
    discovery = _clock(now) < DISCOVERY_END
    phase = "live_discovery" if discovery else "live_late"
    cap = LIVE_DISCOVERY_CAP if discovery else LIVE_LATE_CAP
    state = _load_budget(budget)
    if state.get("date") == now.date().isoformat():
        try:
            used = int(state.get(phase) or 0)
        except (TypeError, ValueError):
            used = 0
        if used >= cap:
            return False
    if not sogou_begin(budget, now):
        return False
    state = _load_budget(budget)
    try:
        state[phase] = int(state.get(phase) or 0) + 1
    except (TypeError, ValueError):
        state[phase] = 1
    try:
        budget.parent.mkdir(parents=True, exist_ok=True)
        budget.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except OSError:
        logger.warning("ETF领航者搜狗次数写不进去")
    return True


def _outcome_detail(outcomes: list[str], *, newest: str = "") -> str:
    parts: list[str] = []
    for item in outcomes:
        text = _OUTCOME_TEXT.get(item, item)
        if item == "netease_stale" and newest:
            text = f"网易号列表仍停在统计日 {newest}"
        if text and text not in parts:
            parts.append(text)
    return "；".join(parts) or _OUTCOME_TEXT["unconfirmed"]


def _unconfirmed_alert(stat: date, detail: str, *, hard: bool) -> str:
    label = f"{stat.month}月{stat.day}日"
    if hard:
        return (
            f"TSP 资讯采集：15:00 仍未确认 ETF领航者{label}申赎是否已发布"
            f"（{detail}）。不能据此判断没发文。"
        )
    return (
        f"TSP 资讯采集：11:00 尚未确认 ETF领航者{label}申赎是否已发布"
        f"（{detail}），继续采集到 15:00。"
    )


def _discovered_path(root: Path) -> Path:
    return root / "news" / _DISCOVERED_NAME


def _probe_path(root: Path) -> Path:
    return root / "news" / _PROBE_NAME


def _load_discovered(root: Path) -> dict[str, dict]:
    payload = _load_budget(_discovered_path(root))
    raw = payload.get("items")
    if not isinstance(raw, dict):
        return {}
    found: dict[str, dict] = {}
    for key, value in raw.items():
        if _DATE_TEXT.match(str(key)) and isinstance(value, dict):
            found[str(key)] = value
    return found


def _write_json(path: Path, payload: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.warning("ETF领航者状态写不进去: %s", _public_error(exc))


def _remember_url(
    root: Path,
    ref: ArticleRef,
    stat: str,
    *,
    via: str,
    error: str = "",
) -> None:
    """发现到的地址按统计日留下。重试正文不再占用搜狗发现额度。"""
    if not stat or not ref.url:
        return
    items = _load_discovered(root)
    previous = items.get(stat) or {}
    items[stat] = {
        "trade_date": stat,
        "account": ACCOUNT,
        "title": ref.title,
        "url": ref.url,
        "channel": ref.channel,
        "article_id": ref.article_id,
        "via": via or str(previous.get("via") or ref.channel),
        "discovered_at": str(previous.get("discovered_at") or _cn_now().isoformat(timespec="seconds")),
        "published_at": ref.published_at.astimezone(CN_TZ).isoformat(timespec="seconds"),
        "last_error": error,
    }
    _write_json(_discovered_path(root), {"items": items})


def _discovered_ref(root: Path, stat: str) -> ArticleRef | None:
    raw = _load_discovered(root).get(stat)
    if not raw:
        return None
    url = str(raw.get("url") or "")
    title = str(raw.get("title") or "")
    if not url or not title:
        return None
    published = (
        parse_time(raw.get("published_at"))
        or parse_time(raw.get("discovered_at"))
        or _cn_now()
    )
    return ArticleRef(
        article_id=str(raw.get("article_id") or ""),
        title=title,
        url=url,
        published_at=published,
        channel=str(raw.get("channel") or "wechat"),
    )


def _note_probe(
    root: Path,
    *,
    request_ok: bool,
    outcome: str,
    stat: str = "",
    article: bool = False,
) -> None:
    """请求是否成功写在探针文件。只有真正新增一行才写 last_article_at。"""
    path = _probe_path(root)
    state = _load_budget(path)
    now = _cn_now().isoformat(timespec="seconds")
    state["last_request_at"] = now
    state["last_request_ok"] = bool(request_ok)
    state["last_outcome"] = outcome
    if stat:
        state["stat_date"] = stat
    if article:
        state["last_article_at"] = now
        state["last_article_trade_date"] = stat
    _write_json(path, state)


def _looks_like_wechat_captcha(url: str, html_text: str) -> bool:
    """只认验证码页。环境异常页仍走原来的补采回退，这里不把它们算进去。"""
    blob = f"{url or ''}\n{(html_text or '')[:8000]}".lower()
    return "wappoc_appmsgcaptcha" in blob or "appmsgcaptcha" in blob


def collect_etf_flow(
    client: httpx.Client | None = None,
    *,
    now: datetime | None = None,
    today_trading: bool | None = None,
    yesterday_trading: bool | None = None,
    data_dir: Path | None = None,
) -> dict:
    now = (now or _cn_now()).astimezone(CN_TZ)
    root = data_dir or settings.data_dir
    if _clock(now) < POLL_START:
        return _result(skipped=True)
    today_flag, yesterday_flag = _trading_flags(now, today_trading, yesterday_trading)
    expect = expects_publication(now, today_flag)
    if not is_check_morning(now, today_flag, yesterday_flag):
        return _result(skipped=True)
    if not vision_api_key():
        _mark_err("未配置 VISION_AI_API_KEY")
        return _result(skipped=True, error="未配置 VISION_AI_API_KEY")
    stat = expected_trade_day(now)
    if _collection_satisfied(now, expect):
        _mark_present()
        _note_stored_recovery(root)
        return _result(found=True)
    own = client is None
    client = client or _page_client()
    try:
        return _pull(client, now, root, expect, stat)
    except ArticleMissingError as exc:
        return _missing(now, root, expect, stat, exc.outcome, exc.detail)
    except WechatCaptchaError as exc:
        return _captcha_result(now, root, expect, stat, exc)
    except DateReviewError as exc:
        return _date_review(now, root, expect, stat, exc)
    except ExtractBudgetExceededError as exc:
        message = _public_error(exc) or "单次抽取超出总时长预算"
        logger.warning("ETF领航者抽取超出单次预算，留待下次: %s", message)
        _mark_err(message)
        _note_probe(root, request_ok=True, outcome="time_budget", stat=stat.isoformat())
        if expect and _hard_deadline(now):
            _alert(root, now.date(), EXTRACT_ALERT, kind="hard")
        elif expect and _soft_due(now):
            _alert(root, now.date(), SOFT_EXTRACT_ALERT, kind="soft")
        return _result(error=message, pending=True, outcome="time_budget")
    except ExtractFailedError as exc:
        message = _public_error(exc) or "表格抽取失败"
        logger.warning("ETF领航者表格抽取失败: %s", message)
        _mark_err(message)
        _note_probe(root, request_ok=True, outcome="body_error", stat=stat.isoformat())
        # 稿已经出现但表格没抽出来。这和「没发文」不是一回事，休市日也不把它说成缺交易日。
        if _hard_deadline(now):
            _alert(root, now.date(), EXTRACT_ALERT, kind="hard")
            return _result(error=message, outcome="body_error")
        if _soft_due(now):
            _alert(root, now.date(), SOFT_EXTRACT_ALERT, kind="soft")
        return _result(error=message, pending=True, outcome="body_error")
    except Exception as exc:  # noqa: BLE001 — 单源失败不能拖垮其他资讯轮询
        message = _public_error(exc) or "采集失败"
        logger.warning("ETF领航者采集失败: %s", message)
        _mark_err(message)
        _note_probe(root, request_ok=False, outcome="body_error", stat=stat.isoformat())
        if expect and _hard_deadline(now):
            _alert(root, now.date(), TRANSPORT_ALERT, kind="hard")
            return _result(error=message, outcome="body_error")
        if expect and _soft_due(now):
            _alert(root, now.date(), TRANSPORT_ALERT, kind="soft")
        return _result(error=message, pending=not _hard_deadline(now), outcome="body_error")
    finally:
        if own:
            client.close()


def _captcha_result(
    now: datetime,
    root: Path,
    expect: bool,
    stat: date,
    exc: WechatCaptchaError,
) -> dict:
    detail = _OUTCOME_TEXT["wechat_captcha"]
    logger.warning("ETF领航者微信验证码拦住正文：%s", _public_error(exc))
    _note_probe(root, request_ok=True, outcome="wechat_captcha", stat=stat.isoformat())
    if not expect:
        return _result(pending=not _hard_deadline(now), outcome="wechat_captcha")
    _mark_err(detail)
    if _hard_deadline(now):
        _alert(root, now.date(), _unconfirmed_alert(stat, detail, hard=True), kind="hard")
        return _result(outcome="wechat_captcha")
    if _soft_due(now):
        _alert(root, now.date(), _unconfirmed_alert(stat, detail, hard=False), kind="soft")
    return _result(pending=True, outcome="wechat_captcha")


def _date_review(
    now: datetime,
    root: Path,
    expect: bool,
    stat: date,
    exc: DateReviewError,
) -> dict:
    detail = _public_error(exc) or "标题日期和配图日期对不上，未入库，待核对"
    logger.warning("ETF领航者统计日待核：%s", detail)
    _note_probe(root, request_ok=True, outcome="date_review", stat=stat.isoformat())
    if not expect:
        return _result(pending=not _hard_deadline(now), outcome="date_review")
    _mark_err(detail)
    if _hard_deadline(now):
        _alert(root, now.date(), DATE_REVIEW_ALERT, kind="hard")
        return _result(outcome="date_review")
    if _soft_due(now):
        _alert(root, now.date(), DATE_REVIEW_ALERT, kind="soft")
    return _result(pending=True, outcome="date_review")


def _pull(client, now: datetime, root: Path, expect: bool, stat: date) -> dict:
    ref, reason = _resolve_ref(client, now, root, expect, stat)
    try:
        result = _ingest_ref(
            client,
            ref,
            root=root,
            stat_day=stat,
            discover_via=reason,
            allow_title_mismatch=reason == "sogou_broad",
        )
    except WechatCaptchaError:
        _remember_url(root, ref, stat.isoformat(), via=reason or ref.channel, error="wechat_captcha")
        alt = _netease_for_stat(client, stat)
        if alt is None:
            raise
        result = _ingest_ref(client, alt, root=root, stat_day=stat, discover_via="netease")
    except ExtractFailedError as exc:
        # 搜狗链接没还原成微信原文时，改看同一统计日的网易号。旧稿不拿来顶上。
        if reason not in {"sogou", "discovered"} or "微信文章地址无效" not in str(exc):
            raise
        logger.warning("ETF领航者微信原文地址无效，改看网易号: %s", _public_error(exc))
        alt = _netease_for_stat(client, stat)
        if alt is not None:
            result = _ingest_ref(client, alt, root=root, stat_day=stat, discover_via="netease")
        elif reason == "discovered":
            found, note = _search_live_sogou(client, now, root, stat)
            if found is None:
                raise ArticleMissingError(note or "body_error", _outcome_detail([note or "body_error"])) from exc
            _remember_url(root, found, stat.isoformat(), via="sogou")
            result = _ingest_ref(client, found, root=root, stat_day=stat, discover_via="sogou")
        else:
            raise ArticleMissingError("body_error", _outcome_detail(["body_error"])) from exc
    _note_stored_recovery(root)
    return result


def _netease_for_stat(client, stat: date) -> ArticleRef | None:
    """只收标题统计日正好是 stat 的网易稿。"""
    refs, error = _netease_refs(client)
    if error is not None and not refs:
        return None
    return select_stat_article(refs, stat)


# 微信正文页被风控挡住时的特征词。只用于「判断要不要再试一次」，不参与解析。
# 词表刻意收窄：这些是微信验证页/环境异常页实际会出现的句子，放宽会把正常
# 文章里提到「验证码」的段落也误判成拦截页。
_WECHAT_BLOCK_MARKERS = (
    "antispider",
    "请输入验证码",
    "环境异常",
    "完成验证后即可继续访问",
)

# curl_cffi 的浏览器指纹。用 curl 发请求时 TLS/JA3 与 httpx 明显不同，微信对
# 裸 TLS 的握手更敏感；这里只是把客户端伪装成常规 Chrome，不改任何 header 语义。
_WECHAT_CURL_IMPERSONATE = "chrome"


def _wechat_html_looks_blocked(html_text: str) -> bool:
    """页面像验证页/环境异常页吗。

    只是**软触发**的辅助判断：硬触发是「读不出发布时间」（见 ``ingest_wechat_url``），
    因为微信换过几次拦截页模板，特征词不可能覆盖全。
    """
    text = html_text or ""
    return any(marker in text for marker in _WECHAT_BLOCK_MARKERS)


def _fetch_wechat_html_via_curl_cffi(url: str) -> tuple[str, str]:
    """用 curl_cffi 重拉一次微信正文页。

    只在 ``ingest_wechat_url`` 里被调用，且**最多一次**。两个要求：

    1. host 闸前后都校验 ``WECHAT_HOST``：这是唯一允许 curl 出手的站点，
       别的域名一律走原 httpx 路径，免得把「一次回退」做成通用抓取通道。
    2. 返回 ``(html, final_url)`` 与原 ``_fetch`` 同形，调用方可以无差别续用。

    失败一律抛 ``ExtractFailedError``，由调用方决定是降级还是照常报错 ——
    这里不吞异常，也不返回空串假装成功。
    """
    from curl_cffi import requests as curl_requests

    if (urlparse(url).hostname or "").lower() != WECHAT_HOST:
        raise ExtractFailedError("微信文章地址无效")
    try:
        response = curl_requests.get(
            url,
            impersonate=_WECHAT_CURL_IMPERSONATE,
            timeout=PAGE_FETCH_TIMEOUT,
            allow_redirects=True,
        )
    except Exception as exc:  # curl_cffi 的异常类型随版本变，统一收敛
        raise ExtractFailedError(f"curl_cffi 请求失败: {_public_error(exc) or exc}") from exc
    final = str(getattr(response, "url", url) or url)
    if (urlparse(final).hostname or "").lower() != WECHAT_HOST:
        raise ExtractFailedError("微信文章地址无效")
    return (getattr(response, "text", "") or "")[:2_000_000], final


def ingest_wechat_url(
    url: str,
    client: httpx.Client | None = None,
    *,
    now: datetime | None = None,
    data_dir: Path | None = None,
) -> dict:
    """用一篇 mp.weixin.qq.com 原文补采。短链先还原 sn，入库和每日采集相同。"""
    now = (now or _cn_now()).astimezone(CN_TZ)
    root = data_dir or settings.data_dir
    target = _normalize_wechat_input(url)
    if not vision_api_key():
        raise ExtractFailedError("未配置 VISION_AI_API_KEY")
    own = client is None
    client = client or _page_client()
    tried_curl = False
    try:
        html_text, final = _fetch(client, target, allow_hosts={WECHAT_HOST})
        if (urlparse(final).hostname or "").lower() != WECHAT_HOST:
            raise ExtractFailedError("微信文章地址无效")
        if _looks_like_wechat_captcha(final, html_text):
            raise WechatCaptchaError()

        # 微信对数据中心 IP 时常回一个「环境异常」页：HTTP 200、正文完整、就是没有
        # 发布时间。读不出 publish 就等于拿不到 trade_date，往下走必然失败，所以在
        # 这里再试一次 curl_cffi —— **仅一次**，命中就用它的 HTML 续跑原流程。
        # 验证码页不走这次回退，也不交给付费的 DeepSeek Fetch。
        # 反过来，如果页面看起来被挡、但 httpx 已经读出了发布时间，就不再重拉：
        # 结果已经能用，多一次外部请求只会增加失败面。
        if wechat_published_at(html_text) is None or _wechat_html_looks_blocked(html_text):
            tried_curl = True
            retry_url = final if (urlparse(final).hostname or "").lower() == WECHAT_HOST else target
            try:
                html_text, final = _fetch_wechat_html_via_curl_cffi(retry_url)
                if (urlparse(final).hostname or "").lower() != WECHAT_HOST:
                    raise ExtractFailedError("微信文章地址无效")
                logger.info("ETF领航者微信补采 via=curl_cffi url=%s", final)
            except ExtractFailedError as exc:
                # host 被重定向走了属于硬错，不能拿原 HTML 硬撑。
                if "地址无效" in str(exc):
                    raise
                logger.warning("ETF领航者微信补采 curl_cffi 回退失败: %s", _public_error(exc))

        if (urlparse(final).hostname or "").lower() != WECHAT_HOST:
            raise ExtractFailedError("微信文章地址无效")
        resolved = resolve_wechat_article_url(html_text, final)
        published = wechat_published_at(html_text)
        if published is None:
            # 不假绿：回退过就说回退过，让命令行/接口能看出是「挡了」而不是「没写时间」。
            message = "微信文章缺少发布时间"
            if tried_curl:
                message += "（curl_cffi 回退失败）"
            raise ExtractFailedError(message)
        ref = ArticleRef(
            article_id="",
            title=_activity_title(html_text),
            url=resolved,
            published_at=published,
            channel="wechat",
        )
        page = parse_wechat_article(html_text, resolved, ref)
        result = _store_page(client, page, root=root, discover_via="manual_url")
        _mark_manual_backfill(root, page)
        _note_stored_recovery(root)
        return result
    except ExtractFailedError:
        raise
    except Exception as exc:  # 补采失败要带回给命令行和接口
        raise ExtractFailedError(_public_error(exc) or "采集失败") from exc
    finally:
        if own:
            client.close()


def _normalize_wechat_input(url: str) -> str:
    text = (url or "").strip()
    if len(text) > 800:
        raise ExtractFailedError("文章地址过长")
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or host != WECHAT_HOST
        or not (path == "/s" or path.startswith("/s/"))
    ):
        raise ExtractFailedError("只接受 mp.weixin.qq.com 的文章地址")
    return text.split("#", 1)[0]


def _ingest_ref(
    client,
    ref: ArticleRef,
    *,
    root: Path | None = None,
    stat_day: date | None = None,
    discover_via: str = "",
    allow_title_mismatch: bool = False,
) -> dict:
    stat = trade_date_from_title(ref.title, ref.published_at)
    if (
        stat_day is not None
        and stat
        and stat != stat_day.isoformat()
        and not allow_title_mismatch
    ):
        raise ArticleMissingError("netease_stale", _outcome_detail(["netease_stale"], newest=stat))
    if stat and stat in _stored_flow_dates():
        return _result(found=True, duplicate=1)
    if ref.channel == "netease" and ref.article_id and _known(f"netease:{ref.article_id}"):
        return _result(found=True, duplicate=1)
    try:
        page = _load_page(client, ref)
    except WechatCaptchaError:
        raise
    except Exception as exc:
        # 标题不对说明拿到的不是申赎稿，不能拿列表标题去兜底。
        # 验证码不交给 DeepSeek Fetch：那是收费接口，也绕不过验证码。
        page = None if "标题" in str(exc) else _fallback_page(ref, exc)
        if page is None:
            raise
    return _store_page(
        client,
        page,
        root=root,
        discover_via=discover_via or ref.channel,
        expected_stat="" if stat_day is None or not allow_title_mismatch else stat_day.isoformat(),
    )


def _fallback_page(ref: ArticleRef, exc: BaseException) -> ArticlePage | None:
    """微信原文页打不开时，用长链和标题拼一页，图片留空，交给兜底。

    列表里的搜狗 ``/link`` 不是微信长链。跳转脚本恢复出的地址挂在异常上。
    没有 __biz/mid/sn 时，改用 src/signature 临时链。
    """
    if isinstance(exc, WechatCaptchaError) or ref.channel != "wechat" or not fallback_ready():
        return None
    carried = str(getattr(exc, "article_url", "") or "")
    url = sanitize_wechat_url(ref.url) or sanitize_wechat_url(carried)
    article_id = wechat_article_id(url) if url else ""
    if not url:
        # 临时链没有 sn。清洗成长链会得到空串，DeepSeek 仍可以按签名地址抓。
        url = signed_wechat_url(carried) or signed_wechat_url(ref.url)
        article_id = signed_article_id(url) if url else ""
    if not article_id or not _FLOW_TITLE.search(_plain(ref.title)):
        return None
    logger.warning("ETF领航者微信原文页打不开，改走 DeepSeek fetch: %s", _public_error(exc))
    return ArticlePage(
        article_id=article_id,
        title=ref.title,
        url=url,
        published_at=ref.published_at,
        images=[],
        channel="wechat",
    )


def _extract_page(client, page: ArticlePage) -> tuple[dict, str]:
    """先走视觉模型。没有图片或视觉失败时，微信稿再试 DeepSeek fetch。"""
    try:
        if not page.images:
            raise ExtractFailedError("文章没有可抽取的表格图片")
        extracted = _call_vision(client, page.images)
        extracted["body_trade_dates"] = list(page.body_dates)
        return apply_trade_date(page.title, page.published_at, extracted), "vision"
    except ExtractBudgetExceededError:
        raise
    except ExtractFailedError as exc:
        fallback = _fetch_fallback(client, page, reason=_public_error(exc))
        if fallback is None:
            raise
        return fallback, "deepseek_fetch"


def _fetch_fallback(client, page: ArticlePage, *, reason: str = "") -> dict | None:
    """DeepSeek fetch 兜底。没开、不是微信稿或结果太少时返回 None，由调用方报原错。"""
    if page.channel != "wechat" or not fallback_ready():
        return None
    logger.warning("ETF领航者改用 DeepSeek fetch 兜底，原因: %s", reason or "无")
    try:
        fetched = fetch_article(page.url, client)
    except FetchFallbackError as exc:
        logger.warning("ETF领航者 DeepSeek fetch 没有拿到正文: %s", _public_error(exc))
        return None
    fetched_title = _plain(fetched.get("title") or "")
    if (
        fetched_title
        and _plain(page.title)
        and _FLOW_TITLE.search(fetched_title)
        and trade_date_from_title(fetched_title, page.published_at)
        != trade_date_from_title(page.title, page.published_at)
    ):
        logger.warning("ETF领航者 DeepSeek fetch 标题和原稿交易日不一致，丢弃")
        return None
    try:
        extracted = normalize_flow(parse_flow_markdown(fetched.get("content") or ""))
    except (ValueError, KeyError, TypeError):
        logger.warning("ETF领航者 DeepSeek fetch 正文没有解析出申赎表")
        return None
    rows = len(extracted.get("etfs") or []) + len(extracted.get("categories") or [])
    if rows < FETCH_MIN_ROWS:
        logger.warning("ETF领航者 DeepSeek fetch 只解析出 %s 行，太少，丢弃", rows)
        return None
    logger.info(
        "ETF领航者 DeepSeek fetch 兜底解析出分类 %s 行、ETF %s 行",
        len(extracted.get("categories") or []),
        len(extracted.get("etfs") or []),
    )
    return apply_trade_date(page.title, page.published_at, extracted)


def _fetch_check(url: str, root: Path) -> int:
    """命令行自检：清洗链接后只走兜底解析，打印行数和结果，不写库。"""
    target = fetchable_wechat_url(url)
    if not target:
        print("只接受带 __biz/mid/idx/sn 的微信长链，或带 src/signature 的临时链")
        return 2
    if not deepseek_api_key():
        print("未配置 DEEPSEEK_API_KEY")
        return 1
    client = _page_client()
    try:
        fetched = fetch_article(target, client, data_dir=root)
    except FetchFallbackError as exc:
        print(_public_error(exc))
        return 1
    finally:
        client.close()
    title = fetched.get("title") or ""
    try:
        extracted = normalize_flow(parse_flow_markdown(fetched.get("content") or ""))
    except ValueError as exc:
        print(_public_error(exc))
        return 1
    extracted = apply_trade_date(title, _cn_now(), extracted)
    decision = extracted.get("_stat_decision")
    # 这条命令没有文章发布时间，不能把早于今天的标题当成「离发布日太远」。
    if (
        isinstance(decision, dict)
        and decision.get("basis") == "title_too_far"
        and decision.get("title_trade_date")
    ):
        extracted["trade_date"] = decision["title_trade_date"]
    print(
        json.dumps(
            {
                "article_id": wechat_article_id(target) or signed_article_id(target),
                "title": title,
                "trade_date": extracted.get("trade_date") or "",
                "categories": len(extracted.get("categories") or []),
                "etfs": len(extracted.get("etfs") or []),
                "extracted": extracted,
            },
            ensure_ascii=False,
        )
    )
    return 0


def _store_page(
    client,
    page: ArticlePage,
    *,
    root: Path | None = None,
    discover_via: str = "",
    expected_stat: str = "",
) -> dict:
    source_id = f"{page.channel}:{page.article_id}"
    stat = trade_date_from_title(page.title, page.published_at)
    # 同一篇文章或标题已经对上的统计日直接跳过，避免再打视觉模型。
    # 标题离发布日太远时不能靠它跳过，否则错标题会挡住真正的统计日。
    title_reliable = bool(stat) and _stat_within_lag(date.fromisoformat(stat), page.published_at)
    if _known(source_id) or (title_reliable and stat in _stored_flow_dates()):
        return _result(found=True, duplicate=1)
    extracted, via = _extract_page(client, page)
    decision = extracted.pop("_stat_decision", None)
    if not isinstance(decision, dict):
        decision = {}
    if decision.get("review") or (expected_stat and extracted.get("trade_date") != expected_stat):
        raise DateReviewError(
            "标题日期和配图日期对不上，未入库，待核对："
            f"标题 {decision.get('title_trade_date') or '无'}，"
            f"判定 {extracted.get('trade_date') or '无'}"
        )
    stocks, sectors = flow_mentions(extracted)
    images = page.images[:MAX_STORED_IMAGES]
    trade_date = str(extracted.get("trade_date") or "")
    if trade_date and trade_date in _stored_flow_dates():
        return _result(found=True, duplicate=1)
    raw = _fit_raw(
        {
            "article_id": page.article_id,
            "channel": page.channel,
            "account": ACCOUNT,
            "discover_via": discover_via or page.channel,
            "title": page.title,
            "trade_date": trade_date,
            "stat_decision": decision,
            "images": images,
            "via": via,
            "extracted": extracted,
        }
    )
    from app.news.service import ingest_items

    saved = ingest_items(
        [
            Item(
                source=SOURCE,
                source_id=source_id,
                published_at=page.published_at,
                author=ACCOUNT,
                title=page.title,
                text=flow_summary(page.title, extracted),
                url=page.url,
                level="flow",
                media_ids=images,
                stocks=stocks,
                sectors=sectors,
                raw=raw,
            )
        ]
    )
    inserted = int(saved.get("inserted") or 0)
    if inserted:
        _mark_ok()
        if root is not None and trade_date:
            _note_probe(
                root,
                request_ok=True,
                outcome="inserted",
                stat=trade_date,
                article=True,
            )
    return _result(
        found=True,
        inserted=inserted,
        duplicate=int(saved.get("duplicate") or 0),
    )


def _resolve_ref(
    client,
    now: datetime,
    root: Path,
    expect: bool,
    stat: date,
) -> tuple[ArticleRef, str]:
    """已发现的链接先重试正文，不占搜狗额度。没有链接时才搜标题。

    网易号只收同一统计日。列表更旧时记成过时，不用来冒充这一天。
    ``expect`` 只决定稍后要不要告警，不改变选稿。
    """
    del expect
    saved = _discovered_ref(root, stat.isoformat())
    if saved is not None:
        return saved, "discovered"
    if _broad_ready(root, now):
        broad = _search_broad_sogou(client, now, root, stat)
        if broad is not None:
            _remember_url(root, broad, stat.isoformat(), via="sogou_broad")
            return broad, "sogou_broad"
        refs, netease_error = _netease_refs(client)
        chosen = select_stat_article(refs, stat)
        if chosen is not None:
            _remember_url(root, chosen, stat.isoformat(), via="netease")
            return chosen, "netease"
        notes = ["sogou_empty"]
        newest = newest_flow_stat(refs)
        if newest and newest < stat.isoformat():
            notes.append("netease_stale")
        elif netease_error is not None:
            notes.append("netease_error")
        raise ArticleMissingError("+".join(notes), _outcome_detail(notes, newest=newest))
    sogou_error: Exception | None = None
    sogou_note = ""
    try:
        found, sogou_note = _search_live_sogou(client, now, root, stat)
    except Exception as exc:  # noqa: BLE001 — 搜狗失败改看网易号
        sogou_error = exc
        found = None
        sogou_note = "sogou_error"
    if found is not None:
        _remember_url(root, found, stat.isoformat(), via="sogou")
        return found, "sogou"
    if sogou_note == "sogou_empty":
        _mark_broad_pending(root, now)
    refs, netease_error = _netease_refs(client)
    chosen = select_stat_article(refs, stat)
    if chosen is not None:
        _remember_url(root, chosen, stat.isoformat(), via="netease")
        return chosen, "netease"
    notes = [item for item in (sogou_note,) if item and item not in {"sogou_hit", "sogou_error"}]
    newest = newest_flow_stat(refs)
    if newest and newest < stat.isoformat():
        notes.append("netease_stale")
    elif netease_error is not None:
        notes.append("netease_error")
    if not notes:
        notes.append("unconfirmed")
    detail = _outcome_detail(notes, newest=newest)
    if netease_error is not None and sogou_error is not None:
        raise RuntimeError(f"{_public_error(netease_error)}；{_public_error(sogou_error)}") from sogou_error
    if sogou_error is not None and "netease_stale" not in notes and chosen is None and not refs:
        raise sogou_error
    if netease_error is not None and not notes:
        raise netease_error
    raise ArticleMissingError("+".join(notes), detail)


def _search_live_sogou(
    client,
    now: datetime,
    root: Path,
    trade_day: date,
) -> tuple[ArticleRef | None, str]:
    """按「公众号 + 标题」搜文章。额度用完时不发请求。

    返回 (稿件, 结果类别)。类别用来区分 200 空页、页面改版、验证码和额度。
    """
    if not _consume_live_sogou(root, now):
        return None, "sogou_quota"
    title = flow_title_for(trade_day)
    html_text, _final = _fetch(
        client,
        SOGOU_SEARCH_URL,
        allow_hosts={"weixin.sogou.com"},
        params={"type": "2", "query": f"{ACCOUNT} {title}", "ie": "utf8"},
    )
    wanted = trade_day.isoformat()
    try:
        parsed = parse_sogou_articles(html_text, now)
    except RuntimeError as exc:
        if "验证码" in str(exc):
            return None, "sogou_captcha"
        raise
    matches = [
        ref
        for ref in parsed
        if trade_date_from_title(ref.title, ref.published_at) == wanted
    ]
    if matches:
        matches.sort(key=lambda ref: ref.published_at, reverse=True)
        return matches[0], "sogou_hit"
    kind = classify_sogou_page(html_text)
    if kind == "captcha":
        return None, "sogou_captcha"
    if kind == "html_changed":
        return None, "sogou_html_changed"
    return None, "sogou_empty"


def _budget_state(root: Path) -> dict:
    return _load_budget(root / "news" / "etf_sogou_budget.json")


def _broad_ready(root: Path, now: datetime) -> bool:
    """上一轮日期搜索是空的，并且已经隔开最小间隔，才用这一轮名额做一次不带日期的搜索。"""
    state = _budget_state(root)
    today = now.astimezone(CN_TZ).date().isoformat()
    if state.get("date") != today or not state.get("broad_pending") or state.get("broad"):
        return False
    last = parse_time(state.get("last_at"))
    if last is None:
        return False
    return now.astimezone(CN_TZ) - last >= SOGOU_MIN_GAP


def _mark_broad_pending(root: Path, now: datetime) -> None:
    path = root / "news" / "etf_sogou_budget.json"
    state = _load_budget(path)
    today = now.astimezone(CN_TZ).date().isoformat()
    if state.get("date") != today or state.get("broad"):
        return
    state["broad_pending"] = True
    _write_json(path, state)


def _mark_broad_used(root: Path, now: datetime) -> None:
    path = root / "news" / "etf_sogou_budget.json"
    state = _load_budget(path)
    today = now.astimezone(CN_TZ).date().isoformat()
    if state.get("date") != today:
        return
    state["broad"] = True
    state["broad_pending"] = False
    _write_json(path, state)


def _search_broad_sogou(client, now: datetime, root: Path, stat: date) -> ArticleRef | None:
    """日期标题没搜到时，隔一轮再用一次额度搜不带日期的申赎稿。

    只留下发布时间落在今天的一篇。标题对不上目标统计日时仍交给配图判定，
    对不上就不入库。搜狗不返回这篇，或额度不够，就维持未确认。
    """
    del stat
    if not _consume_live_sogou(root, now):
        return None
    _mark_broad_used(root, now)
    html_text, _final = _fetch(
        client,
        SOGOU_SEARCH_URL,
        allow_hosts={"weixin.sogou.com"},
        params={"type": "2", "query": f"{ACCOUNT} ETF基金申购和赎回", "ie": "utf8"},
    )
    try:
        parsed = parse_sogou_articles(html_text, now)
    except RuntimeError:
        return None
    today = [
        ref
        for ref in parsed
        if _on_day(ref.published_at, now.astimezone(CN_TZ).date())
        and _FLOW_TITLE.search(_plain(ref.title))
    ]
    if len(today) != 1:
        return None
    return today[0]


def _netease_refs(client) -> tuple[list[ArticleRef], Exception | None]:
    try:
        html_text, _final = _fetch(client, NETEASE_MEDIA_URL, allow_hosts={NETEASE_HOST})
    except Exception as exc:  # noqa: BLE001 — 主源失败改走搜狗，不在这里结束
        return [], exc
    return parse_netease_media(html_text), None


def _load_page(client, ref: ArticleRef) -> ArticlePage:
    if ref.channel == "netease":
        html_text, final = _fetch(client, ref.url, allow_hosts={NETEASE_HOST})
        if (urlparse(final).hostname or "").lower() != NETEASE_HOST:
            raise ExtractFailedError("网易文章地址无效")
        return parse_netease_article(html_text, ref)
    try:
        html_text, final = _fetch(client, ref.url, allow_hosts=_WECHAT_FETCH_HOSTS)
    except ExtractFailedError as exc:
        _attach_article_url(exc, _recovered_url(client))
        raise
    except Exception as exc:  # 原文地址已拼出时，网络失败也交给兜底
        recovered = _recovered_url(client)
        if not recovered:
            raise
        raise _invalid_wechat(recovered) from exc
    if (urlparse(final).hostname or "").lower() != WECHAT_HOST:
        raise _invalid_wechat(_recovered_url(client))
    if _looks_like_wechat_captcha(final, html_text):
        exc = WechatCaptchaError()
        _attach_article_url(exc, ref.url or _recovered_url(client))
        raise exc
    try:
        page = parse_wechat_article(html_text, resolve_wechat_article_url(html_text, final), ref)
    except ExtractFailedError as exc:
        if "缺少 id" in str(exc) and _looks_like_wechat_captcha(final, html_text):
            captcha = WechatCaptchaError()
            _attach_article_url(captcha, ref.url or _recovered_url(client))
            raise captcha from exc
        _attach_article_url(exc, _recovered_url(client) or final)
        raise
    # 搜狗时间有时是标题里的交易日。页面上的发布时间才是告警日那天的早晨。
    clock = wechat_published_at(html_text)
    if clock is None:
        return page
    return ArticlePage(
        article_id=page.article_id,
        title=page.title,
        url=page.url,
        published_at=clock,
        images=page.images,
        channel=page.channel,
    )


def _extract_budget_s() -> float:
    """单次抽取总时长预算（秒）；支持 ETF_FLOW_EXTRACT_BUDGET_S 覆盖测试/部署。"""
    raw = os.environ.get("ETF_FLOW_EXTRACT_BUDGET_S", "").strip()
    try:
        value = float(raw) if raw else float(EXTRACT_TIME_BUDGET_S)
    except (TypeError, ValueError):
        value = 360.0
    return value if value > 0 else float(EXTRACT_TIME_BUDGET_S)


def _deadline_expired(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _call_vision(client, images: list[str], *, budget_s: float | None = None) -> dict:
    usable = [url for url in images if _normalize_image(url)][:MAX_VISION_IMAGES]
    if not usable:
        raise ExtractFailedError("文章没有可抽取的表格图片")
    key = vision_api_key()
    if not key:
        raise ExtractFailedError("未配置 VISION_AI_API_KEY")
    budget = _extract_budget_s() if budget_s is None else float(budget_s)
    deadline = time.monotonic() + max(0.0, budget)
    parts: list[dict] = []
    saw_empty = False
    timed_out = False
    for index, url in enumerate(usable):
        if _deadline_expired(deadline):
            logger.warning(
                "ETF申赎视觉抽取超出单次预算 %.1fs，停止剩余 %d 张图片",
                budget,
                len(usable) - index,
            )
            raise ExtractBudgetExceededError("单次抽取超出总时长预算")
        try:
            parsed, empty = _vision_batch(client, [url], key, deadline=deadline)
        except ExtractBudgetExceededError:
            logger.warning(
                "ETF申赎视觉抽取超出单次预算 %.1fs，停止剩余图片", budget,
            )
            raise
        except VisionRequestTimeoutError as exc:
            timed_out = True
            logger.warning(
                "ETF申赎单张图片视觉请求超时，继续其余图片: %s",
                _public_error(exc),
            )
            continue
        saw_empty = saw_empty or empty
        if parsed is not None:
            if _has_number(parsed):
                parts.append(parsed)
            else:
                logger.warning("ETF申赎单张图片清洗后无有效数值，跳过继续其余图片")
    if not parts:
        if timed_out:
            raise ExtractFailedError("视觉模型请求失败")
        if saw_empty:
            raise ExtractFailedError("视觉模型没有返回内容")
        raise ExtractFailedError("视觉模型没有抽出申赎数字")
    try:
        merged = merge_flows(parts)
    except (ValueError, KeyError, TypeError) as exc:
        raise ExtractFailedError("视觉模型没有抽出申赎数字") from exc
    merged["image_trade_dates"] = [str(part.get("trade_date") or "") for part in parts]
    return merged


def vision_model_chain() -> list[str]:
    """主模型失败时只再试一个备用模型，避免一张表打满三个模型。"""
    primary = vision_model()
    chain = [primary] if primary else []
    for name in _FALLBACK_VISION_MODELS:
        if name not in chain:
            chain.append(name)
            break
    return chain or [_FALLBACK_VISION_MODELS[0]]


def _length_budget(model: str) -> int:
    if "glm-5.3-flash" in (model or "").lower():
        return VISION_GLM_LENGTH_MAX_TOKENS
    return VISION_LENGTH_MAX_TOKENS


def _vision_batch(
    client, images: list[str], key: str, *, deadline: float | None = None,
) -> tuple[dict | None, bool]:
    """空内容、解析失败或 HTTP 错误时换备用模型。超时和连接失败不换。"""
    last_error: ExtractFailedError | None = None
    saw_empty = False
    cleaned_empty_fallback: dict | None = None
    cleaned_empty_flag = False
    for index, model in enumerate(vision_model_chain()):
        if _deadline_expired(deadline):
            raise ExtractBudgetExceededError("单次抽取超出总时长预算")
        if index:
            logger.warning("ETF申赎改用备用视觉模型 %s", model.rsplit("/", 1)[-1])
        try:
            parsed, empty = _vision_batch_one(client, images, key, model, deadline=deadline)
        except ExtractBudgetExceededError:
            raise
        except VisionRequestTimeoutError:
            raise
        except ExtractFailedError as exc:
            # 连接失败的文案没有 HTTP 状态。换模型还是打同一个网关，不再试。
            if str(exc) == "视觉模型请求失败":
                raise
            last_error = exc
            if _deadline_expired(deadline):
                raise ExtractBudgetExceededError("单次抽取超出总时长预算") from exc
            continue
        if parsed is not None:
            if _has_number(parsed):
                return parsed, empty or saw_empty
            if cleaned_empty_fallback is None:
                cleaned_empty_fallback = parsed
            cleaned_empty_flag = cleaned_empty_flag or empty
            continue
        saw_empty = True
    if cleaned_empty_fallback is not None:
        return cleaned_empty_fallback, cleaned_empty_flag or saw_empty
    if last_error is not None and not saw_empty:
        raise last_error
    return None, True


def _warn_unresolved_flow_conflict(conflict: dict, reason: str) -> None:
    logger.warning(
        "ETF申赎核对冲突未定 section=%s code=%s name=%s field=%s candidates=%s reason=%s",
        conflict.get("section") or "",
        conflict.get("code") or "-",
        conflict.get("name") or "-",
        conflict.get("field") or "",
        conflict.get("candidates"),
        reason,
    )


def _resolve_flow_conflicts(
    client,
    images: list[str],
    key: str,
    model: str,
    first: dict,
    second: dict,
    agreed: dict,
    conflicts: list[dict],
    *,
    deadline: float | None,
) -> dict:
    """第三次读取只对冲突格多数决。读不到第三份或无多数时冲突格留空并告警。"""
    third = None
    reason = "budget_exhausted"
    if not _deadline_expired(deadline):
        try:
            third, _third_empty, _third_stop = _read_vision(
                client, images, key, model, deadline=deadline,
            )
        except ExtractBudgetExceededError:
            reason = "budget_exhausted"
        except ExtractFailedError:
            reason = "third_read_failed"
        except Exception:  # noqa: BLE001 - 第三读任何异常都按冲突落空，不沿用首读值
            reason = "third_read_failed"
        else:
            reason = "third_read_empty" if third is None else ""
    if third is None:
        for conflict in conflicts:
            _warn_unresolved_flow_conflict(conflict, reason)
        return agreed
    resolved, resolved_conflicts = agree_flow_reads(
        first, second, third, defer_orphan_category_suffix=True
    )
    for conflict in resolved_conflicts:
        if conflict.get("value") is None:
            _warn_unresolved_flow_conflict(conflict, "no_majority")
    return resolved


def _vision_batch_one(
    client, images: list[str], key: str, model: str, *, deadline: float | None = None,
) -> tuple[dict | None, bool]:
    """空内容再试一次。第一次已有数字或合法无合计投票时，再用一次结果核对。"""
    first, empty, length_stop = _read_vision(
        client, images, key, model, deadline=deadline,
    )
    if first is None:
        if not empty:
            return None, False
        bumped = _length_budget(model)
        second = None
        for _extra in range(VISION_EMPTY_RETRIES):
            if _deadline_expired(deadline):
                raise ExtractBudgetExceededError("单次抽取超出总时长预算")
            if length_stop:
                logger.warning(
                    "ETF申赎视觉输出被长度截断，提高到 %s 再试一次",
                    bumped,
                )
                second, _again, _stop = _read_vision(
                    client, images, key, model, max_tokens=bumped, deadline=deadline,
                )
            else:
                logger.warning("ETF申赎视觉模型返回空内容，重试一次")
                second, _again, _stop = _read_vision(
                    client, images, key, model, deadline=deadline,
                )
            if second is not None:
                break
        if second is None:
            logger.warning("ETF申赎视觉模型重试后仍无内容")
            return None, True
        return second, True
    try:
        second, confirm_empty, _confirm_stop = _read_vision(
            client, images, key, model, deadline=deadline,
        )
    except ExtractBudgetExceededError:
        raise
    except ExtractFailedError as exc:
        logger.warning("ETF申赎正负号确认失败，沿用第一次结果: %s", _public_error(exc))
        return first, empty
    if second is None:
        logger.warning("ETF申赎正负号确认没有内容，沿用第一次结果")
        return first, True
    agreed, conflicts = agree_flow_reads(
        first, second, defer_orphan_category_suffix=True
    )
    if conflicts:
        agreed = _resolve_flow_conflicts(
            client, images, key, model, first, second, agreed, conflicts,
            deadline=deadline,
        )
    if not _has_number(agreed):
        cleaned_empty_consensus = (
            agreed.get("_overview_has_total_row") is False
            and not (agreed.get("broad_index") or agreed.get("categories") or agreed.get("etfs"))
        ) or (not _has_number(first) and not _has_number(second))
        if cleaned_empty_consensus:
            return agreed, empty or confirm_empty
        logger.warning("ETF申赎两次结果正负号不一致")
        return None, empty or confirm_empty
    return agreed, empty or confirm_empty


def _read_vision(
    client,
    images: list[str],
    key: str,
    model: str,
    *,
    max_tokens: int | None = None,
    deadline: float | None = None,
) -> tuple[dict | None, bool, bool]:
    payload = _post_vision(
        client,
        vision_payload(client, images, model=model, max_tokens=max_tokens),
        key,
        deadline=deadline,
    )
    try:
        return parse_vision_response(payload, allow_cleaned_empty=True), False, False
    except EmptyVisionError:
        return None, True, _stopped_for_length(payload)
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        # finish_reason=length 且正文只写了一半时也按长度截断处理，
        # 由上层提高 max_tokens 重试，而不是带着半截 JSON 去换备用模型。
        if _stopped_for_length(payload):
            return None, True, True
        raise ExtractFailedError("视觉模型没有抽出申赎数字") from exc


def _page_client() -> httpx.Client:
    """页面、搜狗和图片下载。视觉 POST 在请求上单独加长读超时。"""
    return httpx.Client(timeout=PAGE_FETCH_TIMEOUT, follow_redirects=False)


def _vision_request_timeout(remaining: float | None) -> httpx.Timeout:
    """按剩余预算收紧单次视觉请求超时；预算充足时沿用共享常量对象。"""
    if remaining is None or remaining >= VISION_READ_TIMEOUT:
        return VISION_HTTP_TIMEOUT
    return httpx.Timeout(
        connect=min(VISION_CONNECT_TIMEOUT, remaining),
        read=min(VISION_READ_TIMEOUT, remaining),
        write=min(VISION_WRITE_TIMEOUT, remaining),
        pool=min(VISION_POOL_TIMEOUT, remaining),
    )


def _post_vision(
    client, body: dict, key: str, *, deadline: float | None = None,
) -> dict:
    attempts = VISION_TIMEOUT_RETRIES + 1
    for attempt in range(attempts):
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            raise ExtractBudgetExceededError("单次抽取超出总时长预算")
        request_timeout = _vision_request_timeout(remaining)
        try:
            response = client.post(
                f"{vision_base_url()}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=body,
                timeout=request_timeout,
            )
            raiser = getattr(response, "raise_for_status", None)
            if raiser:
                raiser()
            payload = response.json()
        except ExtractFailedError:
            raise
        except httpx.HTTPStatusError as exc:
            message = _vision_status_message(str(body.get("model") or ""), exc)
            logger.warning("ETF申赎视觉模型失败: %s", message)
            raise ExtractFailedError(message) from exc
        except httpx.TimeoutException as exc:
            if attempt + 1 >= attempts:
                logger.warning("ETF申赎视觉模型失败: %s", _public_error(exc))
                raise VisionRequestTimeoutError("视觉模型请求失败") from exc
            delay = VISION_TIMEOUT_BACKOFF_SECONDS * (attempt + 1)
            if deadline is not None and time.monotonic() + delay >= deadline:
                raise ExtractBudgetExceededError("单次抽取超出总时长预算") from exc
            logger.warning(
                "ETF申赎视觉模型超时，稍后重试 (%s/%s): %s",
                attempt + 1,
                attempts,
                _public_error(exc),
            )
            time.sleep(delay)
            continue
        except Exception as exc:
            logger.warning("ETF申赎视觉模型失败: %s", _public_error(exc))
            raise ExtractFailedError("视觉模型请求失败") from exc
        if not isinstance(payload, dict):
            raise ExtractFailedError("视觉模型没有抽出申赎数字")
        return payload
    raise VisionRequestTimeoutError("视觉模型请求失败")


def _missing(
    now: datetime,
    root: Path,
    expect: bool,
    stat: date,
    outcome: str,
    detail: str,
) -> dict:
    """交易日早晨才提醒。文案写明卡在哪一步，不把未确认说成没发文。"""
    text = detail or _OUTCOME_TEXT["unconfirmed"]
    level = logging.WARNING if expect else logging.INFO
    logger.log(level, "ETF领航者申赎尚未确认是否发布：%s", text)
    _note_probe(root, request_ok=True, outcome=outcome or "unconfirmed", stat=stat.isoformat())
    if not expect:
        return _result(pending=not _hard_deadline(now), outcome=outcome)
    if _hard_deadline(now):
        _mark_err(text)
        _alert(root, now.date(), _unconfirmed_alert(stat, text, hard=True), kind="hard")
        return _result(outcome=outcome)
    if _soft_due(now):
        _mark_err(text)
        _alert(root, now.date(), _unconfirmed_alert(stat, text, hard=False), kind="soft")
    return _result(pending=True, outcome=outcome)


def _fetch(
    client,
    url: str,
    *,
    allow_hosts: set[str],
    params: dict | None = None,
) -> tuple[str, str]:
    if _is_sogou_link(url):
        _set_client_attr(client, "_sogou_recovered_url", "")
    response, final = _open(client, url, allow_hosts=allow_hosts, params=params)
    text = (getattr(response, "text", "") or "")[:2_000_000]
    _remember_sogou_search(client, response, url, params, final, text)
    if _is_sogou_link(final):
        # 200 的跳转页不是微信原文。拼出地址再请求一次，失败时把地址留给兜底。
        target = parse_sogou_js_redirect(text)
        if not target:
            _set_client_attr(client, "_sogou_recovered_url", "")
            return text, final
        _set_client_attr(client, "_sogou_recovered_url", target)
        try:
            response, landed = _open(client, target, allow_hosts=allow_hosts)
        except ExtractFailedError:
            raise
        except Exception as exc:  # 原文地址已拼出，这一跳失败交给兜底
            raise _invalid_wechat(target) from exc
        if (urlparse(landed).hostname or "").lower() != WECHAT_HOST:
            raise _invalid_wechat(target)
        text = (getattr(response, "text", "") or "")[:2_000_000]
        final = landed
    if _is_signed_wechat_url(final):
        return _follow_signed_article(client, text, final, allow_hosts)
    return text, final


def _follow_signed_article(
    client,
    html_text: str,
    landed: str,
    allow_hosts: set[str],
) -> tuple[str, str]:
    """临时链换成永久长链。正文里已经有 sn 就不再请求；否则用搜索页里唯一的一条。"""
    permanent = sanitize_wechat_url(resolve_wechat_article_url(html_text, landed))
    if permanent:
        _set_client_attr(client, "_sogou_recovered_url", permanent)
        return html_text, landed
    from_search = _unique_long_link(_search_html(client))
    if not from_search:
        return html_text, landed
    _set_client_attr(client, "_sogou_recovered_url", from_search)
    try:
        response, final = _open(client, from_search, allow_hosts=allow_hosts)
    except (RuntimeError, httpx.HTTPError, OSError):
        return html_text, landed
    if (urlparse(final).hostname or "").lower() != WECHAT_HOST:
        return html_text, landed
    page = (getattr(response, "text", "") or "")[:2_000_000]
    return page, final


def _unique_long_link(html_text: str) -> str:
    """搜索结果里只有一篇的长链才采用。多篇 sn 不用，避免把别的稿套进来。"""
    text = html.unescape(html_text or "").replace("\\u0026", "&").replace("\\/", "/")
    found: dict[str, str] = {}
    for match in re.finditer(r"https://mp\.weixin\.qq\.com/s\?[^\"'\s<>\\]+", text, re.I):
        clean = sanitize_wechat_url(match.group(0))
        article_id = wechat_article_id(clean) if clean else ""
        if article_id:
            found[article_id] = clean
    if len(found) == 1:
        return next(iter(found.values()))
    if found:
        return ""
    return sanitize_wechat_url(resolve_wechat_article_url(text, ""))


def _open(
    client,
    url: str,
    *,
    allow_hosts: set[str],
    params: dict | None = None,
):
    current = url
    query = params
    for _hop in range(4):
        _check_url(current, allow_hosts)
        response = client.get(current, params=query, headers=_headers(current, client))
        query = None
        status = int(getattr(response, "status_code", 200) or 200)
        if status in {301, 302, 303, 307, 308}:
            location = _location(response)
            if not location:
                raise RuntimeError("重定向缺少地址")
            current = urljoin(current, location)
            continue
        if status >= 400:
            raiser = getattr(response, "raise_for_status", None)
            if raiser:
                raiser()
            raise RuntimeError(f"http {status}")
        return response, current
    raise RuntimeError("重定向次数过多")


def _image_data_url(client, url: str) -> str:
    try:
        response, _final = _open(client, url, allow_hosts=_IMAGE_HOSTS)
        media = _image_media_type(response)
        body = getattr(response, "content", None)
        if not isinstance(body, (bytes, bytearray)) or not body:
            raise ExtractFailedError("表格图片下载失败")
        if len(body) > MAX_IMAGE_BYTES:
            raise ExtractFailedError("表格图片过大")
    except ExtractFailedError:
        raise
    except Exception as exc:  # 下载失败不能把远程地址交给视觉模型
        logger.warning("ETF申赎表格图片下载失败: %s", _public_error(exc))
        raise ExtractFailedError("表格图片下载失败") from exc
    encoded = base64.b64encode(body).decode("ascii")
    return f"data:{media};base64,{encoded}"


def _image_media_type(response) -> str:
    headers = getattr(response, "headers", None) or {}
    getter = getattr(headers, "get", None)
    raw = ""
    if getter is not None:
        raw = str(getter("content-type") or getter("Content-Type") or "")
    media = raw.split(";", 1)[0].strip().lower()
    mapped = _IMAGE_TYPES.get(media)
    if not mapped:
        raise ExtractFailedError("表格图片格式不支持")
    return mapped


def _check_url(url: str, allow_hosts: set[str]) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or host not in allow_hosts:
        raise RuntimeError("地址不在允许的站点里")


def _is_sogou_link(url: str) -> bool:
    parsed = urlparse(url or "")
    return (parsed.hostname or "").lower() == "weixin.sogou.com" and (parsed.path or "").startswith(
        "/link"
    )


def _is_signed_wechat_url(url: str) -> bool:
    """src + signature、且没有 sn 的 /s 地址。永久长链不走这套微信头。"""
    parsed = urlparse(url or "")
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or (parsed.hostname or "").lower() != WECHAT_HOST
        or parsed.path != "/s"
    ):
        return False
    query = parse_qs(parsed.query)
    src = (query.get("src") or [""])[0].strip()
    signature = (query.get("signature") or [""])[0].strip()
    sn = (query.get("sn") or [""])[0].strip()
    return bool(src and signature and not sn)


def _invalid_wechat(url: str) -> ExtractFailedError:
    exc = ExtractFailedError("微信文章地址无效")
    exc.article_url = url or ""
    return exc


def _attach_article_url(exc: ExtractFailedError, url: str) -> None:
    if getattr(exc, "article_url", "") or not url:
        return
    exc.article_url = url


def _recovered_url(client) -> str:
    return str(getattr(client, "_sogou_recovered_url", "") or "")


def _search_html(client) -> str:
    return str(getattr(client, "_sogou_search_html", "") or "")


def _set_client_attr(client, name: str, value) -> None:
    try:
        setattr(client, name, value)
    except (AttributeError, TypeError):
        return


def _remember_sogou_search(client, response, url: str, params, final: str, text: str) -> None:
    """记下搜索页的 Cookie 和完整地址，后面打开 /link 时一起带上。"""
    parsed = urlparse(final or url)
    host = (parsed.hostname or "").lower()
    if host != "weixin.sogou.com" or (parsed.path or "").startswith("/link"):
        return
    referer = url
    if params:
        query = urlencode(params)
        if query:
            referer = url + ("&" if "?" in url else "?") + query
    _set_client_attr(
        client,
        "_sogou_link_context",
        {"referer": referer, "cookie": _cookie_header(response, text)},
    )
    _set_client_attr(client, "_sogou_search_html", (text or "")[:500_000])


def _cookie_header(response, html_text: str) -> str:
    pairs: dict[str, str] = {}
    cookies = getattr(response, "cookies", None)
    if cookies is not None:
        try:
            for key, value in cookies.items():
                _take_cookie(str(key), str(value), pairs)
        except (AttributeError, TypeError, ValueError):
            pass
    for raw in _set_cookie_values(response):
        piece = str(raw).split(";", 1)[0]
        if "=" not in piece:
            continue
        name, value = piece.split("=", 1)
        _take_cookie(name, value, pairs)
    for match in _DOC_COOKIE.finditer(html_text or ""):
        piece = _js_unescape(html.unescape(match.group(2))).split(";", 1)[0]
        if "=" not in piece:
            continue
        name, value = piece.split("=", 1)
        _take_cookie(name, value, pairs)
    return "; ".join(f"{name}={value}" for name, value in pairs.items())


def _set_cookie_values(response) -> list[str]:
    headers = getattr(response, "headers", None) or {}
    get_list = getattr(headers, "get_list", None)
    if callable(get_list):
        try:
            values = [str(item) for item in get_list("set-cookie") if item]
        except (AttributeError, TypeError, ValueError):
            values = []
        if values:
            return values
    getter = getattr(headers, "get", None)
    if not callable(getter):
        return []
    raw = getter("set-cookie")
    if raw is None:
        raw = getter("Set-Cookie")
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw if item]
    if raw:
        return [str(raw)]
    return []


def _take_cookie(name: str, value: str, pairs: dict[str, str]) -> None:
    key = (name or "").strip()
    if not key or not all(ch.isalnum() or ch in {"_", "-"} for ch in key):
        return
    cleaned = (value or "").replace("\r", "").replace("\n", "").strip()
    if cleaned:
        pairs[key] = cleaned


def _headers(url: str, client=None) -> dict[str, str]:
    headers = dict(_BROWSER)
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("sogou.com"):
        headers["Referer"] = "https://weixin.sogou.com/"
        if _is_sogou_link(url):
            ctx = getattr(client, "_sogou_link_context", None) if client is not None else None
            if isinstance(ctx, dict):
                referer = str(ctx.get("referer") or "")
                cookie = str(ctx.get("cookie") or "")
                if referer:
                    headers["Referer"] = referer
                if cookie:
                    headers["Cookie"] = cookie
    elif host == WECHAT_HOST and _is_signed_wechat_url(url):
        headers["User-Agent"] = _WECHAT_UA
        headers["Referer"] = "https://weixin.sogou.com/"
        ctx = getattr(client, "_sogou_link_context", None) if client is not None else None
        if isinstance(ctx, dict):
            referer = str(ctx.get("referer") or "")
            cookie = str(ctx.get("cookie") or "")
            if referer:
                headers["Referer"] = referer
            if cookie:
                headers["Cookie"] = cookie
    elif host == "nimg.ws.126.net":
        headers["Referer"] = "https://www.163.com/"
    elif host.endswith("163.com"):
        headers["Referer"] = NETEASE_MEDIA_URL
    elif host.startswith("mmbiz."):
        headers["Referer"] = "https://mp.weixin.qq.com/"
    return headers


def _location(response) -> str:
    headers = getattr(response, "headers", None) or {}
    getter = getattr(headers, "get", None)
    if getter is None:
        return ""
    return str(getter("location") or getter("Location") or "")


def _alert(root: Path, day: date, message: str, *, kind: str) -> None:
    path = _alert_path(root, day, kind)
    if path.is_file():
        return
    try:
        send_dingtalk(settings.dingtalk_webhook_url, settings.dingtalk_secret, message)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ETF申赎提醒发送失败: %s", _public_error(exc))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(day.isoformat(), encoding="utf-8")


def _alert_path(root: Path, day: date, kind: str) -> Path:
    return root / "news" / "health" / f"alert-etf_flow-{kind}-{day.isoformat()}.txt"


def _alert_sent(root: Path, day: date, kind: str) -> bool:
    return _alert_path(root, day, kind).is_file()


def _article_alert_day(title: str, published: datetime) -> date:
    """告警记在发布日早晨。搜狗若把标题里的交易日当成发布时间，告警日是下一交易日。"""
    days = _recovery_days(title, published)
    return min(days) if days else published.astimezone(CN_TZ).date()


def _recovery_days(title: str, published: datetime) -> set[date]:
    """提醒文件可能记在实际发布日，也可能记在统计日之后的下一个交易日早晨。"""
    if published.tzinfo is None:
        published = published.replace(tzinfo=CN_TZ)
    published_day = published.astimezone(CN_TZ).date()
    days = {published_day}
    trade = trade_date_from_title(title, published)
    if not trade:
        return days
    trade_day = date.fromisoformat(trade)
    due = next_business_day(trade_day)
    if due is not None:
        days.add(due)
    if published_day <= trade_day:
        days.add(trade_day + timedelta(days=1))
    return days


def _note_stored_recovery(root: Path) -> None:
    """暂缺或失败之后，对应统计日的稿已经入库，就补发一条不带数字的「已补采」。

    回补和原文链接不经过当轮 ``inserted`` 判断。告警若记在下一交易日早晨，
    列表时间落在统计日或发布日时仍能对上。
    """
    from app.news.service import get_store

    for row in get_store().recent_for_feed(SOURCE, 16):
        published = parse_time(row["published_at"])
        if published is None:
            continue
        for day in _recovery_days(str(row["title"] or ""), published):
            if not (_alert_sent(root, day, "soft") or _alert_sent(root, day, "hard")):
                continue
            _alert(root, day, RECOVERED_ALERT, kind="recovered")


def _collection_satisfied(now: datetime, expect: bool) -> bool:
    """目标统计日已经有这一公众号的稿，才算这一轮不用再抓。"""
    del expect
    return expected_trade_day(now).isoformat() in _stored_flow_dates()


def _vision_status_message(model: str, exc: httpx.HTTPStatusError) -> str:
    code = getattr(getattr(exc, "response", None), "status_code", None)
    status = f" HTTP {code}" if code else ""
    response = getattr(exc, "response", None)
    snippet = ""
    if response is not None:
        try:
            snippet = str(getattr(response, "text", "") or "")
        except Exception:  # noqa: BLE001 — 错误正文读不到就只留状态码
            snippet = ""
    redacted = _public_error(RuntimeError(snippet[:500]))
    if redacted:
        logger.warning("ETF申赎视觉模型响应: %s", redacted[:160])
    label = (model or "视觉模型").rsplit("/", 1)[-1]
    return f"视觉模型请求失败（{label}{status}）"


def _mark_manual_backfill(root: Path, page: ArticlePage) -> None:
    day = trade_date_from_title(page.title, page.published_at)
    if not day:
        return
    status = _load_backfill_status(root)
    _remember_backfill(root, status, day, "已入库")


def _trading_flags(
    now: datetime,
    today_trading: bool | None,
    yesterday_trading: bool | None,
) -> tuple[bool | None, bool | None]:
    if today_trading is None:
        today_trading = day_was_trading(now.date())
    if yesterday_trading is None:
        yesterday_trading = day_was_trading(now.date() - timedelta(days=1))
    return today_trading, yesterday_trading


def _hard_deadline(now: datetime) -> bool:
    return _clock(now) >= POLL_END


def _soft_due(now: datetime) -> bool:
    clock = _clock(now)
    return SOFT_AT <= clock < POLL_END


def _result(
    *,
    found: bool = False,
    pending: bool = False,
    skipped: bool = False,
    inserted: int = 0,
    duplicate: int = 0,
    error: str = "",
    outcome: str = "",
) -> dict:
    payload = {
        "found": found,
        "pending": pending,
        "inserted": inserted,
        "duplicate": duplicate,
    }
    if skipped:
        payload["skipped"] = True
    if error:
        payload["error"] = error
    if outcome:
        payload["outcome"] = outcome
    return payload


def _known(source_id: str) -> bool:
    from app.news.service import get_store

    return bool(source_id) and source_id in get_store().existing_ids(SOURCE, [source_id])


def _mark_ok() -> None:
    from app.news.service import get_store

    get_store().mark_health(SOURCE, ok=True, auth_state="ok", advance_ok=True)


def _mark_present() -> None:
    """统计日已经在库里。清掉上一轮错误，但不把 last_ok_at 推进成「又入库了一篇」。"""
    from app.news.service import get_store

    get_store().mark_health(SOURCE, ok=True, auth_state="ok", advance_ok=False)


def _mark_err(message: str) -> None:
    from app.news.service import get_store

    get_store().mark_health(SOURCE, ok=False, error=message, auth_state="n/a")


def _cn_now() -> datetime:
    from app.market_time import cn_now

    return cn_now()


def _load_budget(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _public_error(exc: BaseException) -> str:
    text = str(exc).replace("\n", " ")
    for key in (vision_api_key(), deepseek_api_key()):
        if key and len(key) >= 6:
            text = text.replace(key, "***")
    text = re.sub(r"Bearer\s+\S+", "Bearer ***", text)
    text = re.sub(r"(?i)(access_token=)[^&\s\"']+", r"\1***", text)
    text = re.sub(r"(?i)([?&]sign=)[^&\s\"']+", r"\1***", text)
    return text[:200]


def _on_day(when: datetime, day: date) -> bool:
    if when.tzinfo is None:
        when = when.replace(tzinfo=CN_TZ)
    return when.astimezone(CN_TZ).date() == day


def _plain(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", "", fragment or "")
    return html.unescape(re.sub(r"\s+", "", text))


def _h1(html_text: str) -> str:
    match = re.search(r"<h1[^>]*>(.*?)</h1>", html_text, re.S)
    if not match:
        return ""
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", match.group(1)))).strip()


def _activity_title(html_text: str) -> str:
    match = re.search(r'id="activity-name"[^>]*>(.*?)</h1>', html_text, re.S)
    if match:
        title = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", match.group(1)))).strip()
        if title:
            return title
    og = re.search(r'property="og:title"\s+content="([^"]+)"', html_text)
    return html.unescape(og.group(1)).strip() if og else ""


def _region(html_text: str, start: str, ends: tuple[str, ...]) -> str:
    pos = html_text.find(start)
    if pos < 0:
        return ""
    pos += len(start)
    end = len(html_text)
    for marker in ends:
        found = html_text.find(marker, pos)
        if found != -1:
            end = min(end, found)
    return html_text[pos:end]


def _image_urls(fragment: str) -> list[str]:
    found: list[str] = []
    for tag in re.findall(r"<img\b[^>]*>", fragment, re.I):
        data = re.search(r"""data-src\s*=\s*["']([^"']+)["']""", tag, re.I)
        src = re.search(r"""src\s*=\s*["']([^"']+)["']""", tag, re.I)
        raw = data.group(1) if data else (src.group(1) if src else "")
        url = _normalize_image(raw)
        if url and url not in found:
            found.append(url)
    return found


def _normalize_image(raw: str) -> str:
    text = html.unescape((raw or "").strip())
    if text.startswith("//"):
        text = "https:" + text
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.username or host not in _IMAGE_HOSTS:
        return ""
    return text


def _normalize_sogou_href(href: str) -> str:
    # 列表页的 href 是 URL, 同样不能走 html.unescape。搜狗会把微信长链整段塞进
    # link?url=, 其中若带字面量 &timestamp= / &src= / &signature=, 整段 unescape
    # 会把 &times 吃成 ×, 后续按 & 切分内层参数时 mid/sn 就丢了。
    text = _unescape_url_fragment((href or "").strip())
    if text.startswith("//"):
        text = "https:" + text
    elif text.startswith("/"):
        text = "https://weixin.sogou.com" + text
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in _WECHAT_FETCH_HOSTS:
        return ""
    return text


def _sogou_time(text: str, now: datetime) -> datetime | None:
    epoch = re.search(r"timeConvert\('(\d{10})'\)", text)
    if epoch:
        return datetime.fromtimestamp(int(epoch.group(1)), CN_TZ)
    full = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", text)
    if full:
        return _safe_dt(int(full.group(1)), int(full.group(2)), int(full.group(3)))
    month_day = re.search(r"(\d{1,2})月(\d{1,2})日", text)
    if month_day:
        # 搜狗有时只给月日。跨年时用今年会落到未来，入库后会排到最新并提前暴露。
        year = now.astimezone(CN_TZ).year
        month, day = int(month_day.group(1)), int(month_day.group(2))
        guessed = _safe_dt(year, month, day)
        today = now.astimezone(CN_TZ).date()
        if guessed is not None and guessed.date() > today:
            guessed = _safe_dt(year - 1, month, day)
        return guessed
    parsed = parse_time(text.strip())
    return parsed


def _safe_dt(year: int, month: int, day: int) -> datetime | None:
    try:
        # 只有日期时按轮询窗口起点记，不写成窗口打开之前的时刻。
        return datetime(year, month, day, POLL_START.hour, POLL_START.minute, tzinfo=CN_TZ)
    except ValueError:
        return None


def _canonicalize_payload(payload: dict) -> dict:
    data = dict(payload)
    if not isinstance(data.get("broad_index"), list) and isinstance(data.get("broad"), list):
        data["broad_index"] = data["broad"]
    if not isinstance(data.get("etfs"), list):
        for key in ("broad_etfs", "rows", "items"):
            if isinstance(data.get(key), list):
                data["etfs"] = data[key]
                break
    if not isinstance(data.get("overview"), dict) and any(
        key in data for key in ("day", "d5", "d20", "net_1d", "net_5d", "net_20d")
    ):
        data["overview"] = {
            "net_1d": data.get("net_1d", data.get("day")),
            "net_5d": data.get("net_5d", data.get("d5")),
            "net_20d": data.get("net_20d", data.get("d20")),
        }
    return data


def _clean_name(value) -> str:
    """清洗 ETF/分类/宽基名称中的异常空白、全角字母数字与 OCR 断词空格。"""
    if not isinstance(value, str):
        return ""
    text = _ZERO_WIDTH_CHARS.sub("", value).translate(_FULLWIDTH_ALNUM)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    if _HAS_CJK.search(text):
        text = _CJK_ADJACENT_SPACE.sub("", text)
        text = _BROKEN_CJK_PREFIX_ETF_TOKEN.sub(r"\1ETF", text)
        text = _BROKEN_ETF_TOKEN.sub("ETF", text)
        text = _BROKEN_AI_ETF_TOKEN.sub("AIETF", text)
        text = _CJK_LETTER_DIGIT_SPACE.sub(r"\1\2", text)
        text = _CJK_SHORT_ETF_SPACE.sub(r"\1\2", text)
        text = _LEADING_SHORT_ETF_CJK_SPACE.sub(r"\1\2", text)
    else:
        text = _BROKEN_ETF_TOKEN.sub("ETF", text)
        text = _BROKEN_AI_ETF_TOKEN.sub("AIETF", text)
    return text.strip()


def _strip_outer_wrappers(text: str) -> str:
    current = text.strip()
    for _ in range(4):
        updated = current.strip("：:;；·•—- \t")
        for left, right in _WRAPPER_PAIRS:
            if len(updated) >= 2 and updated.startswith(left) and updated.endswith(right):
                updated = updated[len(left) : -len(right)].strip()
        if updated == current:
            break
        current = updated
    return current


def _normalize_row_name(row) -> dict | None:
    if not isinstance(row, dict):
        return None
    name = _clean_name(row.get("name"))[:40]
    if not name:
        return None
    if name == row.get("name"):
        return row
    return {**row, "name": name}


def _name_align_key(value) -> str:
    text = _clean_name(value)[:40]
    if not text:
        return ""
    return re.sub(r"\s+", "", text.translate(_ALIGN_BRACKETS)).lower()


def _clean_total_row_label(value) -> str:
    text = _clean_name(value)
    if not text or text.lower() in {"null", "none", "n/a", "false", "true", "-", "—"}:
        return ""
    text = _strip_outer_wrappers(text.translate(_TRAD_TO_SIMP))
    text = _TOTAL_ROW_UNIT_SUFFIX.sub("", text).strip()
    text = _strip_outer_wrappers(text)
    return text[:40]


def _is_valid_total_row_label(label: str) -> bool:
    if not label or len(label) > 20:
        return False
    return bool(_VALID_TOTAL_ROW_ZH.fullmatch(label) or _VALID_TOTAL_ROW_EN.fullmatch(label))


def _is_qualified_market_total_label(label: str) -> bool:
    return bool(label and _QUALIFIED_TOTAL_ROW_LABEL.search(label))


def _parse_has_total_row(value) -> bool:
    """严格白名单解析 has_total_row：True / "true" / "1" / 1 视为真，其余一律假。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1"}
    return False


def _empty_overview() -> dict:
    return {"net_1d": None, "net_5d": None, "net_20d": None}


def _raw_overview_nums(value) -> dict:
    row = value if isinstance(value, dict) else {}
    return {
        "net_1d": _pick_num(row, "net_1d", "day", "d1"),
        "net_5d": _pick_num(row, "net_5d", "d5"),
        "net_20d": _pick_num(row, "net_20d", "d20"),
    }


def _overview_has_number(overview: dict) -> bool:
    return any(overview.get(key) is not None for key in ("net_1d", "net_5d", "net_20d"))


def _extract_total_row_meta(payload: dict) -> tuple[bool, bool | None, str]:
    """提取总计行声明元数据，返回 (has_meta, has_total_row, label)。

    优先读取 overview 子对象字段，兼容顶层字段；两者皆缺席时返回 (False, None, "")，
    供历史已入库载荷保持向后兼容。
    """
    if not isinstance(payload, dict):
        return False, None, ""
    raw_overview = payload.get("overview")
    ov_dict = raw_overview if isinstance(raw_overview, dict) else {}
    has_flag_key = "has_total_row" in ov_dict or "has_total_row" in payload
    has_label_key = "total_row_label" in ov_dict or "total_row_label" in payload
    if not has_flag_key and not has_label_key:
        return False, None, ""
    raw_flag = (
        ov_dict["has_total_row"]
        if "has_total_row" in ov_dict
        else payload.get("has_total_row")
    )
    raw_label = (
        ov_dict["total_row_label"]
        if "total_row_label" in ov_dict
        else payload.get("total_row_label")
    )
    label = _clean_total_row_label(raw_label)
    flag = _parse_has_total_row(raw_flag) if has_flag_key else _is_valid_total_row_label(label)
    return True, flag, label


def _read_total_row_vote(doc: dict) -> tuple[bool | None, str]:
    if not isinstance(doc, dict):
        return None, ""
    if "_overview_has_total_row" in doc:
        raw_vote = doc.get("_overview_has_total_row")
        label = _clean_total_row_label(doc.get("_overview_total_row_label"))
        if raw_vote is True and _is_valid_total_row_label(label):
            return True, label
        if isinstance(raw_vote, bool):
            return False, ""
        return None, ""
    has_meta, flag, label = _extract_total_row_meta(doc)
    if not has_meta:
        return None, ""
    if flag is True and _is_valid_total_row_label(label):
        return True, label
    return False, ""


def _effective_overview(doc: dict, vote: bool | None) -> dict:
    if vote is False:
        return _empty_overview()
    return _raw_overview_nums(doc.get("overview") if isinstance(doc, dict) else None)


def _major_asset_sums(categories: list[dict]) -> dict[str, float]:
    by_name: dict[str, dict] = {}
    for row in categories:
        if not isinstance(row, dict):
            continue
        name = _clean_name(row.get("name"))
        if name in _MAJOR_ASSET_CLASSES and name not in by_name:
            by_name[name] = row
    if len(by_name) < len(_MAJOR_ASSET_CLASSES):
        return {}
    sums: dict[str, float] = {}
    for field in ("net_1d", "net_5d", "net_20d"):
        values = [_clean_num(by_name[name].get(field)) for name in _MAJOR_ASSET_CLASSES]
        if all(value is not None for value in values):
            sums[field] = round(sum(values), 6)
    return sums


def _warn_overview_major_sum_outlier(
    overview: dict,
    categories: list[dict],
    *,
    label: str = "",
) -> list[str]:
    if not isinstance(overview, dict) or not isinstance(categories, list):
        return []
    sums = _major_asset_sums(categories)
    if not sums:
        return []
    outliers: list[str] = []
    for field, major_sum in sums.items():
        ov_val = _clean_num(overview.get(field))
        if ov_val is None:
            continue
        diff = abs(ov_val - major_sum)
        scale = max(abs(ov_val), abs(major_sum))
        tol = max(_OVERVIEW_SUM_ABS_TOL, _OVERVIEW_SUM_REL_TOL * scale)
        if diff > tol:
            outliers.append(field)
            logger.warning(
                "ETF申赎全市场合计与五大类之和明显偏离 field=%s overview=%.4f major5_sum=%.4f diff=%.4f label=%s",
                field,
                ov_val,
                major_sum,
                diff,
                label or "-",
            )
    return outliers


def _resolve_overview(
    payload: dict,
    categories: list[dict],
    *,
    strict: bool = False,
    warn_outlier: bool = True,
) -> tuple[dict, bool | None, str]:
    raw_ov = _raw_overview_nums(payload.get("overview"))
    has_meta, flag, label = _extract_total_row_meta(payload)
    if has_meta:
        if flag is True and _is_valid_total_row_label(label):
            if warn_outlier:
                _warn_overview_major_sum_outlier(raw_ov, categories, label=label)
            return raw_ov, True, label
        reason = "has_total_row_false" if flag is not True else "invalid_total_row_label"
        if _overview_has_number(raw_ov):
            logger.warning(
                "ETF申赎清空无合计行确认的 overview reason=%s label=%s dropped=%s",
                reason,
                label or "-",
                raw_ov,
            )
        return _empty_overview(), False, ""
    if strict:
        if _overview_has_number(raw_ov):
            logger.warning(
                "ETF申赎清空无合计行确认的 overview reason=missing_total_row_meta label=- dropped=%s",
                raw_ov,
            )
        return _empty_overview(), False, ""
    if warn_outlier:
        _warn_overview_major_sum_outlier(raw_ov, categories)
    return raw_ov, None, ""


def _agree_overview_cells(
    left_overview: dict,
    right_overview: dict,
    third_overview: dict,
    *,
    third_present: bool,
    conflicts: list[dict],
) -> dict:
    overview = {}
    for key in ("net_1d", "net_5d", "net_20d"):
        lv, rv = _clean_num(left_overview.get(key)), _clean_num(right_overview.get(key))
        if _values_conflict(lv, rv):
            tv = third_overview.get(key) if third_present else None
            candidates = [lv, rv, _clean_num(tv)]
            value = _majority_value(candidates) if third_present else None
            conflicts.append(
                {
                    "section": "overview",
                    "code": "",
                    "name": "overview",
                    "field": key,
                    "candidates": candidates,
                    "value": value,
                }
            )
            overview[key] = value
        elif lv is not None:
            overview[key] = lv
        else:
            overview[key] = rv
    return overview


def _agree_overview(
    left: dict,
    right: dict,
    third: dict | None,
    *,
    conflicts: list[dict],
) -> tuple[dict, bool | None, str]:
    third_present = isinstance(third, dict)
    lv_vote, left_label = _read_total_row_vote(left)
    rv_vote, right_label = _read_total_row_vote(right)
    tv_vote, third_label = _read_total_row_vote(third) if third_present else (None, "")
    left_ov = _effective_overview(left, lv_vote)
    right_ov = _effective_overview(right, rv_vote)
    third_ov = _effective_overview(third, tv_vote) if third_present else _empty_overview()

    if lv_vote is None and rv_vote is None:
        return (
            _agree_overview_cells(
                left_ov, right_ov, third_ov, third_present=third_present, conflicts=conflicts
            ),
            None,
            "",
        )
    if lv_vote is False and rv_vote is False:
        return _empty_overview(), False, ""
    if lv_vote is True and rv_vote is True:
        return (
            _agree_overview_cells(
                left_ov, right_ov, third_ov, third_present=third_present, conflicts=conflicts
            ),
            True,
            left_label or right_label,
        )
    if (lv_vote is False and rv_vote is None and not _overview_has_number(right_ov)) or (
        rv_vote is False and lv_vote is None and not _overview_has_number(left_ov)
    ):
        return _empty_overview(), False, ""

    votes = [lv_vote, rv_vote, tv_vote if third_present else None]
    if not third_present:
        conflicts.append(
            {
                "section": "overview",
                "code": "",
                "name": "overview",
                "field": "has_total_row",
                "candidates": votes,
                "value": None,
            }
        )
        return _empty_overview(), False, ""

    true_votes = sum(1 for vote in votes if vote is True)
    false_votes = sum(1 for vote in votes if vote is False)
    if true_votes >= 2:
        chosen_label = next(
            (
                label
                for vote, label in (
                    (lv_vote, left_label),
                    (rv_vote, right_label),
                    (tv_vote, third_label),
                )
                if vote is True and label
            ),
            "",
        )
        conflicts.append(
            {
                "section": "overview",
                "code": "",
                "name": "overview",
                "field": "has_total_row",
                "candidates": votes,
                "value": True,
            }
        )
        supporting = [
            ov
            for ov, vote in ((left_ov, lv_vote), (right_ov, rv_vote), (third_ov, tv_vote))
            if vote is True
        ]
        agreed_ov = _agree_overview_cells(
            supporting[0],
            supporting[1],
            _empty_overview(),
            third_present=False,
            conflicts=conflicts,
        )
        return agreed_ov, True, chosen_label

    conflicts.append(
        {
            "section": "overview",
            "code": "",
            "name": "overview",
            "field": "has_total_row",
            "candidates": votes,
            "value": False if false_votes >= 2 else None,
        }
    )
    return _empty_overview(), False, ""


def _normalize_category_name(value) -> str:
    text = _clean_name(value)
    if not text:
        return ""
    text = _strip_outer_wrappers(text.translate(_TRAD_TO_SIMP))
    return text[:40]


def _is_category_subtotal_header(name: str, existing_names: set[str]) -> bool:
    if _DIRTY_CATEGORY_SUBTOTAL.search(name):
        return True
    if len(name) >= 3 and name.endswith(("合计", "总计", "汇总", "小计")):
        base = name[:-2]
        if base in _CANONICAL_CATEGORIES or base in existing_names:
            return True
    return False


def _extract_category_variant_base(name: str) -> tuple[str, str]:
    if _DIRTY_CATEGORY_ETF_FULL_HEADER.search(name):
        return "", "section_etf_header"
    match = _CATEGORY_CLASS_ETF_SUFFIX.fullmatch(name)
    if match:
        return match.group("base"), "section_etf_header"
    if len(name) >= 3 and name.endswith("板块"):
        return name[:-2], "section_sector_header"
    if len(name) >= 2 and name.endswith("类"):
        return name[:-1], "matches_existing_category"
    return "", ""


def _filter_category_section_headers(
    rows: list[dict],
    *,
    defer_orphan_suffix: bool = False,
) -> list[dict]:
    """剔除分区大标题/小计变体脏行；全图无对应基类时将已知分区变体去后缀保留。"""
    if not rows:
        return []
    cleaned_rows: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = _normalize_category_name(row.get("name"))
        if not name:
            continue
        cleaned_rows.append(row if name == row.get("name") else {**row, "name": name})
    existing_names = {
        row["name"]
        for row in cleaned_rows
        if row["name"]
        and not _is_category_subtotal_header(row["name"], set())
        and not _extract_category_variant_base(row["name"])[1]
    }
    kept: list[dict] = []
    for row in cleaned_rows:
        name = row["name"]
        if _is_category_subtotal_header(name, existing_names):
            logger.warning(
                "ETF申赎剔除分类分区标题脏行 name=%s reason=section_subtotal_header net_1d=%s net_5d=%s net_20d=%s",
                name,
                row.get("net_1d"),
                row.get("net_5d"),
                row.get("net_20d"),
            )
            continue
        base, reason = _extract_category_variant_base(name)
        if reason:
            if not base:
                logger.warning(
                    "ETF申赎剔除分类分区标题脏行 name=%s reason=%s net_1d=%s net_5d=%s net_20d=%s",
                    name,
                    reason,
                    row.get("net_1d"),
                    row.get("net_5d"),
                    row.get("net_20d"),
                )
                continue
            if base in existing_names:
                logger.warning(
                    "ETF申赎剔除分类分区标题脏行 name=%s reason=%s net_1d=%s net_5d=%s net_20d=%s",
                    name,
                    reason,
                    row.get("net_1d"),
                    row.get("net_5d"),
                    row.get("net_20d"),
                )
                continue
            if f"{base}型" in _MAJOR_ASSET_CLASSES and f"{base}型" in existing_names:
                logger.warning(
                    "ETF申赎剔除分类分区标题脏行 name=%s reason=matches_major_asset_class net_1d=%s net_5d=%s net_20d=%s",
                    name,
                    row.get("net_1d"),
                    row.get("net_5d"),
                    row.get("net_20d"),
                )
                continue
            if base in _CANONICAL_SUBCATEGORIES:
                if not defer_orphan_suffix:
                    logger.warning(
                        "ETF申赎全图无对应基类，将已知分区名去后缀保留 raw=%s normalized=%s",
                        name,
                        base,
                    )
                    kept.append({**row, "name": base})
                    continue
            elif reason == "section_etf_header":
                logger.warning(
                    "ETF申赎剔除分类分区标题脏行 name=%s reason=%s net_1d=%s net_5d=%s net_20d=%s",
                    name,
                    reason,
                    row.get("net_1d"),
                    row.get("net_5d"),
                    row.get("net_20d"),
                )
                continue
        kept.append(row)
    return kept


def _rows(value, limit: int | None = None, *, with_code: bool) -> list[dict]:
    rows: list[dict] = []
    if not isinstance(value, list):
        return rows
    cap = _MAX_ROWS if limit is None else min(max(limit, 0), _MAX_ROWS)
    if cap == 0:
        return rows
    for item in value:
        if not isinstance(item, dict):
            continue
        if len(rows) >= cap:
            break
        name = _clean_name(item.get("name"))[:40]
        if not name:
            continue
        row = {
            "name": name,
            "net_1d": _pick_num(item, "net_1d", "day", "d1"),
            "net_5d": _pick_num(item, "net_5d", "d5"),
            "net_20d": _pick_num(item, "net_20d", "d20"),
        }
        if with_code:
            row["code"] = _code(item.get("code"))
        if row["net_1d"] is None and row["net_5d"] is None and row["net_20d"] is None:
            continue
        rows.append(row)
    return rows


def _cap_rows(
    rows: list[dict], limit: int, *, label: str, cap_name: str, dedupe: bool = True
) -> list[dict]:
    """去重后按上限截断；真的截断时留下可排查的 WARNING，返回结构不变。"""
    deduped = _dedupe_rows(rows) if dedupe else list(rows)
    if len(deduped) <= limit:
        return deduped
    logger.warning(
        "ETF申赎%s抽取到 %d 行，超过上限 %s=%d，截断保留前 %d 行",
        label,
        len(deduped),
        cap_name,
        limit,
        limit,
    )
    return deduped[:limit]


def _cap_etfs(rows: list[dict]) -> list[dict]:
    deduped = _dedupe_rows(rows)
    if len(deduped) <= MAX_ETF:
        return deduped
    logger.warning(
        "ETF申赎去重后抽取到 %d 只 ETF（去重前 %d 行），超过上限 MAX_ETF=%d，截断保留前 %d 只",
        len(deduped),
        len(rows),
        MAX_ETF,
        MAX_ETF,
    )
    return deduped[:MAX_ETF]


def _direction(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return 0
    if value > 0:
        return 1
    if value < 0:
        return -1
    return 0


def _signs_disagree(left, right) -> bool:
    left_sign = _direction(left)
    right_sign = _direction(right)
    if left_sign == 0 or right_sign == 0:
        return False
    return left_sign != right_sign


_VOTE_TOL = 1e-9


def _clean_num(value):
    """_num 清洗并把 -0.0 归一为 0.0。"""
    number = _num(value)
    if number is None:
        return None
    return 0.0 if number == 0.0 else number


def _values_conflict(left, right) -> bool:
    """两格数值是否冲突：含 0 与非 0、异号、同号量级差；None 仍保持有值胜空值。"""
    lv = _clean_num(left)
    rv = _clean_num(right)
    if lv is None or rv is None:
        return False
    if _signs_disagree(lv, rv):
        return True
    if (lv == 0.0) != (rv == 0.0):
        return True
    return lv != 0.0 and abs(lv - rv) > _VOTE_TOL


def _majority_value(candidates):
    """至少两个候选值互不冲突(1e-9 内一致)才取该值；单次有值或三者各异均返回 None。"""
    values = []
    for candidate in candidates:
        number = _clean_num(candidate)
        if number is not None:
            values.append(number)
    if len(values) < 2:
        return None
    for value in values:
        if sum(1 for other in values if not _values_conflict(other, value)) >= 2:
            return value
    return None


def _pick_num(row: dict, *keys: str):
    """按显式 keys 顺序取首个数值；同周期别名冲突时返回 None。"""
    if len(keys) == 1 and isinstance(keys[0], (tuple, list)):
        keys = tuple(keys[0])
    if not keys:
        return None
    found = []
    for key in keys:
        if key not in row:
            continue
        number = _clean_num(row.get(key))
        if number is not None:
            found.append(number)
    if not found:
        return None
    if any(_values_conflict(found[0], item) for item in found[1:]):
        return None
    return found[0]


def _agree_fields(left: dict, right: dict) -> dict:
    agreed = {}
    for key in ("net_1d", "net_5d", "net_20d"):
        lv, rv = _clean_num(left.get(key)), _clean_num(right.get(key))
        if _values_conflict(lv, rv):
            agreed[key] = None
        elif lv is not None:
            agreed[key] = lv
        else:
            agreed[key] = rv
    return agreed


def _row_identity(row: dict) -> str:
    code = str(row.get("code") or "")
    if re.fullmatch(r"\d{6}", code):
        return f"c:{code}"
    return f"n:{_name_align_key(row.get('name'))}"


def _agree_one(left: dict, right: dict) -> dict:
    return _agree_one_with_conflicts(
        left, right, None, section="", conflicts=None
    )


def _agree_one_with_conflicts(
    left: dict,
    right: dict,
    third: dict | None,
    *,
    section: str,
    conflicts: list[dict] | None,
) -> dict:
    name = _clean_name(left.get("name"))[:40] or _clean_name(right.get("name"))[:40]
    merged: dict = {"name": name}
    if "code" in left or "code" in right:
        code = str(left.get("code") or right.get("code") or "")
        merged["code"] = code if re.fullmatch(r"\d{6}", code) else ""
    third_present = isinstance(third, dict)
    for key in ("net_1d", "net_5d", "net_20d"):
        lv, rv = _clean_num(left.get(key)), _clean_num(right.get(key))
        if _values_conflict(lv, rv):
            tv = third.get(key) if third_present else None
            candidates = [lv, rv, _clean_num(tv)]
            value = _majority_value(candidates) if third_present else None
            if conflicts is not None:
                conflicts.append(
                    {
                        "section": section,
                        "code": str(merged.get("code") or ""),
                        "name": str(merged.get("name") or ""),
                        "field": key,
                        "candidates": candidates,
                        "value": value,
                    }
                )
            merged[key] = value
        elif lv is not None:
            merged[key] = lv
        else:
            merged[key] = rv
    return merged


def _row_has_flow(row: dict) -> bool:
    return any(row.get(key) is not None for key in ("net_1d", "net_5d", "net_20d"))


def _agree_rows(left_rows: list, right_rows: list) -> list[dict]:
    return _agree_rows_with_conflicts(
        left_rows, right_rows, None, section="", conflicts=None
    )


def _agree_rows_with_conflicts(
    left_rows: list,
    right_rows: list,
    third_rows: list | None,
    *,
    section: str,
    conflicts: list[dict] | None,
) -> list[dict]:
    right_map: dict[str, dict] = {}
    for row in right_rows:
        if isinstance(row, dict):
            right_map.setdefault(_row_identity(row), row)
    third_map: dict[str, dict] = {}
    if third_rows is not None:
        for row in third_rows:
            if isinstance(row, dict):
                third_map.setdefault(_row_identity(row), row)
    seen: set[str] = set()
    agreed: list[dict] = []
    for row in left_rows:
        if not isinstance(row, dict):
            continue
        key = _row_identity(row)
        if key in seen:
            continue
        seen.add(key)
        other = right_map.get(key)
        if other is None:
            merged = _normalize_row_name(row)
            if merged is None:
                continue
        else:
            third_row = third_map.get(key) if third_rows is not None else None
            merged = _agree_one_with_conflicts(
                row, other, third_row, section=section, conflicts=conflicts
            )
            if not merged.get("name"):
                continue
        if _row_has_flow(merged):
            agreed.append(merged)
    for row in right_rows:
        if not isinstance(row, dict):
            continue
        key = _row_identity(row)
        if key in seen or not _row_has_flow(row):
            continue
        cleaned = _normalize_row_name(row)
        if cleaned is not None:
            agreed.append(cleaned)
    return agreed


def _is_fund_code(code: str) -> bool:
    """沪深 ETF 基金代码。指数代码（如 000300）留在宽基名称里，不进个股提及。"""
    return bool(re.fullmatch(r"(?:15|16|51|56|58)\d{4}", code))


def _dedupe_rows(rows: list[dict]) -> list[dict]:
    seen: set[str] = set()
    kept: list[dict] = []
    for row in rows:
        code = str(row.get("code") or "")
        key = f"c:{code}" if code else f"n:{_name_align_key(row.get('name'))}"
        if key in seen:
            continue
        seen.add(key)
        kept.append(row)
    return kept


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        return float(value)
    text = str(value).strip().replace(",", "").replace("，", "").replace("−", "-")
    if text.lower() in {"", "null", "none", "n/a", "-", "—", "nan"}:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    number = float(match.group(0))
    if number < 0:
        return number
    if "赎回" in text and "申购" not in text:
        return -number
    return number


def _code(value) -> str:
    match = re.search(r"(?<!\d)(\d{6})(?!\d)", str(value or ""))
    return match.group(1) if match else ""


def _trade_date(value) -> str:
    text = str(value or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return ""
    try:
        date.fromisoformat(text)
    except ValueError:
        return ""
    return text


def _vision_date_token(value) -> str:
    """保留模型从图上读到的日期原文形态。

    申赎图通常只印「M月D日」，不是 YYYY-MM-DD。这里只规范化，不补年份。
    完整日期收成 ISO；只有月日时收成「M月D日」。对不上这两种就丢掉。
    """
    if value is None or isinstance(value, bool):
        return ""
    text = str(value).strip().replace(" ", "").replace("　", "")
    if not text or text.lower() in {"null", "none", "n/a", "无", "空"}:
        return ""
    iso = _trade_date(text.replace("/", "-").replace(".", "-"))
    if iso:
        return iso
    full = re.fullmatch(r"(\d{4})年(\d{1,2})月(\d{1,2})日", text)
    if full:
        return _trade_date(f"{int(full.group(1)):04d}-{int(full.group(2)):02d}-{int(full.group(3)):02d}")
    month_day = re.fullmatch(r"(\d{1,2})月(\d{1,2})日", text)
    if not month_day:
        return ""
    month, day = int(month_day.group(1)), int(month_day.group(2))
    try:
        date(2020, month, day)
    except ValueError:
        return ""
    return f"{month}月{day}日"


def _unit(value) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 8 or any(ch in text for ch in "\n\r{}[]"):
        return ""
    return text


def _has_number(extracted: dict) -> bool:
    overview = extracted.get("overview") or {}
    if any(overview.get(key) is not None for key in ("net_1d", "net_5d", "net_20d")):
        return True
    for key in ("broad_index", "categories", "etfs"):
        for row in extracted.get(key) or []:
            if any(row.get(field) is not None for field in ("net_1d", "net_5d", "net_20d")):
                return True
    return False


def _json_len(value) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _shrink(extracted: dict, *, measure=None) -> dict:
    etfs = extracted.get("etfs")
    if not isinstance(etfs, list):
        return extracted
    total = len(etfs)

    def current_len() -> int:
        return measure() if measure is not None else _json_len(extracted)

    while etfs and current_len() > _RAW_BUDGET:
        etfs.sort(key=_abs_flow)
        etfs.pop(0)
    if len(etfs) < total:
        logger.warning(
            "ETF申赎原始 JSON 超过预算 %d 字符，ETF 从 %d 只缩到 %d 只",
            _RAW_BUDGET,
            total,
            len(etfs),
        )
    extracted["etfs"] = etfs
    return extracted


def _ranked_etfs(extracted: dict) -> list[dict]:
    rows = list(extracted.get("etfs") or [])
    rows.sort(key=_abs_flow, reverse=True)
    return rows


def _abs_flow(row: dict) -> float:
    value = row.get("net_1d")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return abs(float(value))
    return -1.0


def _bits(rows: list[dict], unit: str, *, with_code: bool) -> list[str]:
    bits = []
    for row in rows:
        name = str(row.get("name") or "")
        if with_code and row.get("code"):
            name = f"{name}({row['code']})"
        bits.append(f"{name} 当日 {_fmt(row.get('net_1d'), unit)}")
    return bits


def _fmt(value, unit: str) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "—"
    text = f"{float(value):.4f}".rstrip("0").rstrip(".")
    if text in {"", "-0"}:
        text = "0"
    return f"{text}{unit}"


def _trim_nested_strings(value, max_len: int):
    if isinstance(value, str):
        return value[:max_len]
    if isinstance(value, list):
        return [_trim_nested_strings(item, max_len) for item in value]
    if isinstance(value, dict):
        return {key: _trim_nested_strings(item, max_len) for key, item in value.items()}
    return value


def _clip_nested_lists(value, max_items: int):
    if isinstance(value, list):
        return [_clip_nested_lists(item, max_items) for item in value[:max_items]]
    if isinstance(value, dict):
        return {key: _clip_nested_lists(item, max_items) for key, item in value.items()}
    return value


def _fit_raw(raw: dict) -> dict:
    clone = json.loads(json.dumps(raw, ensure_ascii=False))
    extracted = clone.get("extracted")
    if isinstance(extracted, dict):
        # 按待入库整条 clone 的序列化长度校验预算，含图片 URL 与包装字段，
        # 而不是只看 extracted；否则整条 raw 仍可能超过 store 的切片上限。
        clone["extracted"] = _shrink(extracted, measure=lambda: _json_len(clone))
    if _json_len(clone) <= _RAW_BUDGET:
        return clone
    logger.warning(
        "ETF申赎原始 JSON 清空 etfs 后仍超过预算 %d 字符（当前 %d），"
        "继续裁剪其他字段以保持合法 JSON",
        _RAW_BUDGET,
        _json_len(clone),
    )
    # 极限情况：包装字段自身过长。按字符串/列表逐级收紧，结构保持合法 JSON。
    for max_str, max_items in ((512, 12), (128, 8), (64, 4), (32, 2), (16, 1), (8, 0)):
        clone = _clip_nested_lists(_trim_nested_strings(clone, max_str), max_items)
        if _json_len(clone) <= _RAW_BUDGET:
            return clone
    for max_str in (4, 2, 1):
        clone = _trim_nested_strings(clone, max_str)
        if _json_len(clone) <= _RAW_BUDGET:
            return clone
    return clone
