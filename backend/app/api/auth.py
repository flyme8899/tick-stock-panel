"""访问认证 API。

端点:
  GET  /api/auth/status        — 是否已设密码、当前会话是否有效
  POST /api/auth/setup         — 首次设置密码(仅限本机/内网, 防公网抢占)
  POST /api/auth/login         — 登录(用户名+密码 → 会话 token, 含限流)
  POST /api/auth/logout        — 注销当前会话
  POST /api/auth/change-password — 改密码(需已登录)

安全:
  - setup 端点只接受本机/内网请求(request.client.host), 公网请求 403。
    否则黑客可比用户更早扫到域名, 抢先设密码, 反客为主。
  - login 限流: 同一来源 IP 或同一用户名连续失败 5 次, 锁 5 分钟(内存计数)。
  - 会话 token 通过 HttpOnly cookie 下发, 前端无需手动管理。
  - 多用户账号与旧版共享密码登录后权限相同。
"""
from __future__ import annotations

import logging
import os
import time
from collections import defaultdict
from threading import Lock
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.services import auth, user_accounts
from app.services.api_gateway import (
    explicit_cors_origins as _explicit_cors_origins,
    is_local_network as _is_local_network,
    is_loopback as _is_loopback,
    parse_ip as _parse_ip,
    resolve_client_ip as _resolve_client_ip,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

COOKIE_NAME = "tf_session"
_COOKIE_MAX_AGE = 30 * 24 * 3600  # 与 SESSION_TTL 一致


def _cookie_secure() -> bool:
    """会话 cookie 是否带 ``Secure`` 标志。由 ``TSP_COOKIE_SECURE`` 控制, **默认 False**。

    默认 False 是刻意的: 这个面板的典型部署是「自托管 + 局域网 http://」。一旦默认
    ``Secure``, 浏览器会拒绝在纯 http 下存这个 cookie —— 表现是"登录成功但立刻又跳回
    登录页", 而且没有任何报错。那会把所有现有部署升级后锁在门外, 代价远大于收益。

    反代加了 HTTPS 的部署应当显式打开: ``TSP_COOKIE_SECURE=1``。开启后浏览器只在
    https 连接上回传该 cookie, 挡掉明文链路上的会话劫持。
    """
    raw = os.environ.get("TSP_COOKIE_SECURE", "").strip().lower()
    return raw in ("1", "true", "yes", "on")

# 限流: { "ip:..." 或 "user:...": (fail_count, lock_until_ts) }
_fail_counter: dict[str, tuple[int, float]] = defaultdict(lambda: (0, 0.0))
_fail_lock = Lock()
_MAX_FAILS = 5
_LOCK_SECONDS = 300


_PROXY_FORWARD_HEADERS = frozenset({
    "forwarded",
    "via",
    "x-real-ip",
    "cf-connecting-ip",
    "true-client-ip",
    "x-client-ip",
})


def _client_ip(request: Request) -> str:
    """取真实客户端 IP。

    安全关键: 仅当直连 peer(request.client.host)位于显式可信代理集合
    (TRUSTED_PROXY_IPS, 默认仅本机回环) 时, 才按从右向左剥离可信代理取首个不可信
    跳点; 防止公网/局域网客户端在 X-Forwarded-For 左端伪造 127.0.0.1 绕过门禁与限流。
    """
    direct = request.client.host if request.client else ""
    xff_values = request.headers.getlist("x-forwarded-for")
    return _resolve_client_ip(direct, xff_values)


def _is_strict_loopback_host_header(request: Request) -> bool:
    """直接核验原始 Host 头为单一纯回环 host[:port]。

    拒绝缺失、空值、多 Host 头、空白字符、userinfo(@)、路径分隔符及非回环主机名。
    """
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        return False
    raw = hosts[0]
    if not raw or any(ch.isspace() for ch in raw) or any(ch in raw for ch in "@/?#\\"):
        return False
    lowered = raw.lower()
    if lowered == "localhost":
        return True
    if lowered.startswith("localhost:"):
        port = raw.split(":", 1)[1]
        return port.isascii() and port.isdigit() and 1 <= int(port) <= 65535
    if raw.count(":") > 1 and not raw.startswith("["):
        return False
    addr = _parse_ip(raw)
    return addr is not None and addr.is_loopback


def is_direct_loopback(request: Request) -> bool:
    """是否本机回环直连请求 (用于本机 MCP 专用令牌隔离)。

    严格拒绝任何代理转发痕迹:
      1. 直连 peer 必须本身是回环 IP (127.0.0.0/8, ::1, ::ffff:127.x), 不看 XFF;
      2. 请求不得携带任何代理转发头 (X-Forwarded-*, Forwarded, Via, X-Real-IP 等);
      3. 原始 Host 头必须唯一且为纯本机回环 host[:port] (防反代去头直转或 DNS 重绑定)。
    """
    direct = request.client.host if request.client else ""
    peer_addr = _parse_ip(direct)
    if peer_addr is None or not peer_addr.is_loopback:
        return False
    for name in request.headers.keys():
        lowered = name.lower()
        if lowered in _PROXY_FORWARD_HEADERS or lowered.startswith("x-forwarded-"):
            return False
    return _is_strict_loopback_host_header(request)


def _url_matches_same_origin_or_allowed(
    raw_url: str,
    host: str,
    concrete_allowed: set[str],
) -> bool:
    """校验 Origin / Referer URL 是否同源或命中显式非 '*' 白名单。"""
    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return False
    origin_norm = f"{parsed.scheme}://{parsed.netloc}".lower()
    if origin_norm in concrete_allowed:
        return True
    return bool(host) and parsed.netloc.lower() == host


def is_cross_origin_request(
    request: Request,
    allowed_origins: tuple[str, ...] | list[str] = (),
) -> bool:
    """判断浏览器请求是否来自非同源/跨站上下文。

    通配符 '*' 绝不视为可信 CSRF 来源, 不能放行非 Bearer 跨站写操作。
    Origin 与 Sec-Fetch-Site 均缺失时, 使用 Referer 做来源兜底校验。
    """
    concrete_allowed = {
        o.strip().rstrip("/").lower()
        for o in allowed_origins
        if o and o.strip() and o.strip() != "*" and o.strip().lower() != "null"
    }
    hosts = request.headers.getlist("host")
    host = hosts[0].strip().lower() if len(hosts) == 1 else ""
    origin = (request.headers.get("origin") or "").strip()
    origin_norm = origin.rstrip("/").lower()
    if origin:
        if origin_norm in concrete_allowed:
            return False
        if not _url_matches_same_origin_or_allowed(origin, host, concrete_allowed):
            return True
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        return not (origin_norm and origin_norm in concrete_allowed)
    if not origin and not sec_fetch_site:
        referer = (request.headers.get("referer") or "").strip()
        if referer and not _url_matches_same_origin_or_allowed(referer, host, concrete_allowed):
            return True
    return False


def require_management(request: Request) -> None:
    """高危管理操作统一显式门禁 (Token 管理、密钥配置、插件装卸、策略代码写入/删除、清空数据等)。

    纵深防御:
      - 永远拒绝携带 Authorization 头的请求 (API Token / MCP Token 一律 403);
      - 强制同源或显式非 '*' CORS 白名单来源, 拒绝跨站 Origin / Sec-Fetch-Site / Referer (403);
      - 已设密码 → 必须具备有效面板 UI 会话 cookie (401);
      - 未设密码 → 仅允许本机回环直连访问 (局域网须先设密码并登录, 403)。
    """
    if request.headers.get("authorization"):
        raise HTTPException(status_code=403, detail="管理操作仅供面板管理会话使用")
    if is_cross_origin_request(request, _explicit_cors_origins()):
        raise HTTPException(status_code=403, detail="管理操作需要同源访问")
    if auth.is_configured():
        token = request.cookies.get(COOKIE_NAME, "")
        if not token or not auth.is_valid_session(token):
            raise HTTPException(status_code=401, detail="请先登录")
        return
    if not _is_loopback(_client_ip(request)) or not _is_strict_loopback_host_header(request):
        raise HTTPException(
            status_code=403,
            detail="请先设置访问密码并登录，或通过本机访问此管理功能",
        )


def _rate_keys(ip: str, username: str) -> tuple[str, str]:
    """来源 IP 与用户名各算一份失败次数。

    空用户名和 admin 共用用户名桶, 避免旧版登录留空用户名绕过限流。
    任一桶达到阈值都会锁住对应的 IP 或用户名。
    """
    name = username.strip().casefold() or auth.LEGACY_USERNAME
    return f"ip:{ip}", f"user:{name}"


def _check_login_rate_limit(ip: str, username: str = "") -> None:
    """登录失败限流检查, 触发则抛 429。锁定过期后重置计数(重新给 5 次机会)。"""
    keys = _rate_keys(ip, username)
    with _fail_lock:
        now = time.time()
        locked_until = 0.0
        for key in keys:
            _, until = _fail_counter.get(key, (0, 0.0))
            if until > now:
                locked_until = max(locked_until, until)
            elif until and until <= now:
                # 锁定已过期: 清除旧计数, 否则之后每失败一次都会立刻再锁 5 分钟
                _fail_counter.pop(key, None)
        if locked_until > now:
            wait = max(1, int(locked_until - now))
            raise HTTPException(
                status_code=429,
                detail=f"登录失败次数过多, 请 {wait} 秒后重试",
            )


def _record_login_fail(ip: str, username: str = "") -> None:
    """记录一次登录失败, 达阈值则锁定来源 IP 和该用户名。"""
    keys = _rate_keys(ip, username)
    with _fail_lock:
        # 防内存膨胀: 条目过多时清掉已过锁定期的记录
        if len(_fail_counter) > 1000:
            now = time.time()
            for stale in [k for k, (_, u) in _fail_counter.items() if u <= now]:
                _fail_counter.pop(stale, None)
        now = time.time()
        for key in keys:
            count, until = _fail_counter.get(key, (0, 0.0))
            if until and until <= now:
                count = 0
                until = 0.0
            count += 1
            if count >= _MAX_FAILS:
                until = now + _LOCK_SECONDS
                logger.warning("auth login locked for %s after %d fails", key, count)
            _fail_counter[key] = (count, until)


def _clear_login_fails(ip: str, username: str = "") -> None:
    """登录成功后清除该 IP 和用户名的失败计数。"""
    with _fail_lock:
        for key in _rate_keys(ip, username):
            _fail_counter.pop(key, None)


# ================================================================
# 端点
# ================================================================

class PasswordIn(BaseModel):
    password: str = Field(min_length=6, max_length=128)


class LoginIn(BaseModel):
    username: str = Field(default="", max_length=64)
    password: str = Field(min_length=1, max_length=128)


class ChangePasswordIn(BaseModel):
    old_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)
    confirm_password: str = Field(min_length=1, max_length=128)
    # 只允许缺省或等于当前会话。传了别人的用户名就拒绝，避免误改。
    username: str | None = Field(default=None, max_length=64)


@router.get("/status")
def auth_status(request: Request) -> dict:
    """认证状态: 是否已设密码 + 当前请求是否已登录。"""
    token = request.cookies.get(COOKIE_NAME, "")
    username = auth.session_username(token) if token else None
    return {
        "configured": auth.is_configured(),
        "authenticated": username is not None,
        "username": username,
    }


@router.post("/setup")
def setup_password(req: PasswordIn, request: Request) -> dict:
    """首次设置访问密码。仅限本机/内网同源(或显式非 '*' CORS 白名单)请求。

    若已设置过密码, 返回 409(改密码走 /change-password)。
    """
    if is_cross_origin_request(request, _explicit_cors_origins()):
        raise HTTPException(status_code=403, detail="首次设置密码需要同源访问")
    # 关键: 限制只有服务器主人(本机/内网)能设密码
    client_ip = _client_ip(request)
    if not _is_local_network(client_ip):
        logger.warning("setup rejected from non-local ip: %s", client_ip)
        raise HTTPException(
            status_code=403,
            detail="首次设置密码仅允许本机或内网访问,请通过 SSH/本地浏览器操作",
        )

    if auth.is_configured():
        raise HTTPException(status_code=409, detail="密码已设置,如需修改请登录后使用改密码功能")

    auth.set_password(req.password)
    logger.info("access password set up from %s", client_ip)
    return {"ok": True, "configured": True}


@router.post("/login")
def login(req: LoginIn, request: Request, response: Response) -> dict:
    """登录: 用户名 + 密码 → 会话 token(写 HttpOnly cookie)。含失败限流。

    用户名可省略, 此时只校验旧版共享密码(AUTH_PASSWORD / auth.json)。
    """
    ip = _client_ip(request)
    username = req.username.strip()
    _check_login_rate_limit(ip, username)

    if not auth.is_configured():
        raise HTTPException(status_code=409, detail="尚未设置访问密码")

    token = auth.verify_and_create_session(req.password, username)
    if not token:
        _record_login_fail(ip, username)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    _clear_login_fails(ip, username)
    # HttpOnly: 防 XSS 窃取; SameSite=Lax: 防 CSRF; Path=/: 全站生效
    # Secure: 由 TSP_COOKIE_SECURE 控制, 默认 False —— 理由见 `_cookie_secure`。
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=_COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        path="/",
        secure=_cookie_secure(),
    )
    return {
        "ok": True,
        "authenticated": True,
        "username": auth.session_username(token),
    }


@router.post("/logout")
def logout(request: Request, response: Response) -> dict:
    """注销当前会话。"""
    token = request.cookies.get(COOKIE_NAME)
    if token:
        auth.revoke_session(token)
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"ok": True}


def _reject_other_username(session_username: str, requested: str | None) -> None:
    """请求里若点名了账号，必须就是当前会话。不能替别人改密码。"""
    name = (requested or "").strip()
    if not name:
        return
    try:
        wanted = user_accounts.normalize_username(name)
        current = user_accounts.normalize_username(session_username)
    except ValueError:
        raise HTTPException(status_code=403, detail="只能修改自己的密码") from None
    if wanted != current:
        raise HTTPException(status_code=403, detail="只能修改自己的密码")


@router.post("/change-password")
def change_password(req: ChangePasswordIn, request: Request, response: Response) -> dict:
    """修改当前登录账号的密码。成功后该账号全部会话失效，需要重新登录。

    当前浏览器也退出，不再单独补发令牌。多用户账号靠 rev + 1 作废已签发会话；
    旧版共享密码沿用 set_password，只作废 legacy 会话，不影响其他账号。
    当前密码错误与登录失败共用限流（同一 IP 或同一用户名 5 次锁 5 分钟）。
    """
    token = request.cookies.get(COOKIE_NAME, "")
    info = auth.session_info(token)
    if info is None:
        raise HTTPException(status_code=401, detail="请先登录")

    if not auth.is_configured():
        raise HTTPException(status_code=409, detail="尚未设置访问密码")

    ip = _client_ip(request)
    username = str(info.get("username") or "")
    _check_login_rate_limit(ip, username)
    _reject_other_username(username, req.username)

    kind = info.get("kind")
    if kind == "user":
        old_ok = user_accounts.verify_user(username, req.old_password) is not None
    elif kind == "legacy":
        # 空用户名只校验旧版共享密码，避免同名 admin 账号把 owner 会话带偏。
        old_ok = auth.authenticate(req.old_password) is not None
    else:
        raise HTTPException(status_code=401, detail="请先登录")
    if not old_ok:
        _record_login_fail(ip, username)
        raise HTTPException(status_code=401, detail="旧密码错误")

    if req.confirm_password != req.new_password:
        raise HTTPException(status_code=400, detail="两次输入的新密码不一致")
    try:
        user_accounts.validate_replacement_password(req.new_password, req.old_password)
        if kind == "user":
            user_accounts.set_user_password(username, req.new_password)
        else:
            auth.set_password(req.new_password)
    except user_accounts.UsersSourceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if kind == "user":
        auth.revoke_user_sessions(username)
    _clear_login_fails(ip, username)
    response.delete_cookie(key=COOKIE_NAME, path="/")
    return {"ok": True, "message": "密码已修改, 请重新登录"}
