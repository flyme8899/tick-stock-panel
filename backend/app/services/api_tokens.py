"""API Token 域模块 — 外部调用方的第二认证通道 (与访问密码并行)。

设计 (docs/open-platform-plan.md §4.1):
  - 存储: data/user_data/api_tokens.json (0600), 只存 SHA-256 哈希;
    明文 Token (tsp_ + 32B hex) 仅在创建响应中出现一次。
  - scope: 固定只读 + 数据写入档, 见 SCOPES; 管理接口与交易类 scope 均不开放,
    Token 永远进不去模拟盘下单通道。
  - last_used_at 节流落盘 (≥60s 才写一次), 避免热路径每请求写文件。
进程内写互斥沿用域模块惯例 (PAPER_LOCK 模式); 读取无锁 (json 小文件)。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import secrets
import threading
from datetime import datetime
from pathlib import Path

from app.market_time import cn_now
from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

# 对外开放的 scope 全集 (admin 刻意不存在 — 管理面永不开放给 Token)
# 交易类 scope 不在其列: Token 通道不承载任何下单能力, 模拟盘只走 UI 会话。
SCOPES = (
    "read:market",
    "read:ext",
    "write:ext",
    "read:analysis",
    "run:backtest",
)

# 永久禁用的 scope — 即使未来有人往 SCOPES 里加, 这几个也不会被签发。
# 前缀命中即拒, 兜住 trade:xxx / order:xxx 一类"扩展时不小心放开"的口子。
FORBIDDEN_SCOPE_PREFIXES = ("paper:", "trade:", "order:")
FORBIDDEN_SCOPES = ("paper:trade",)


def _forbidden(scopes: list[str]) -> list[str]:
    """命中禁用集合的 scope 列表 (精确名或前缀任一命中)。"""
    return [
        s for s in scopes
        if s in FORBIDDEN_SCOPES or any(s.startswith(p) for p in FORBIDDEN_SCOPE_PREFIXES)
    ]

TOKEN_PREFIX = "tsp_"
# 本机 MCP 专用令牌前缀: 与普通 Open API 令牌不重叠, 旧版网关不认识时自动 fail-closed,
# 且前缀参与 SHA-256 哈希, 防止前缀伪造。
MCP_TOKEN_PREFIX = "tspmcp_"


def is_mcp_token_plaintext(plaintext: str) -> bool:
    """判断明文令牌是否带有本机 MCP 专用前缀。"""
    return plaintext.startswith(MCP_TOKEN_PREFIX)


def is_mcp_token_record(record: dict) -> bool:
    """判断持久化记录是否标记为本机 MCP 专用令牌 (兼容旧记录无该字段)。"""
    return bool(record.get("mcp_only") or record.get("local_mcp"))

_LOCK = threading.Lock()
# last_used_at 落盘节流: (token_id, 上次落盘时间); 内存即可, 重启丢失无害
_last_persist: dict[str, datetime] = {}


def _tokens_path(data_dir: Path) -> Path:
    return Path(data_dir) / "user_data" / "api_tokens.json"


def load_tokens(data_dir: Path) -> list[dict]:
    p = _tokens_path(data_dir)
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return raw.get("tokens", [])
    except Exception as e:
        logger.warning("api_tokens.json 解析失败 (视为无 Token): %s", e)
        return []


def _save(data_dir: Path, tokens: list[dict]) -> None:
    p = _tokens_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(p, json.dumps({"tokens": tokens}, ensure_ascii=False, indent=2))
    # Windows 权限模型不同, 尽力而为
    with contextlib.suppress(OSError):
        os.chmod(p, 0o600)


def _hash(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def list_tokens(data_dir: Path) -> list[dict]:
    """管理列表视图: 去掉哈希, 附加 scope 有效性 (未知 scope 标 invalid)。"""
    out = []
    for t in load_tokens(data_dir):
        out.append({
            "id": t["id"],
            "name": t["name"],
            "scopes": t["scopes"],
            "mcp_only": is_mcp_token_record(t),
            "created_at": t["created_at"],
            "last_used_at": t.get("last_used_at"),
            "revoked": bool(t.get("revoked")),
        })
    return out


def create_token(
    data_dir: Path,
    name: str,
    scopes: list[str],
    *,
    mcp_only: bool = False,
    local_mcp: bool = False,
) -> tuple[dict, str]:
    """创建 Token。返回 (记录视图, 明文) — 明文只此一次, 调用方负责展示。

    交易类 scope (paper:* / trade:* / order:*) 一律拒绝: Token 通道只读 + 数据写入,
    模拟盘下单/撤单仅限面板 UI 会话。
    mcp_only=True (兼容别名 local_mcp=True) 时签发 tspmcp_ 前缀的本机回环专用令牌。
    """
    banned = _forbidden(scopes)
    if banned:
        raise ValueError(
            f"scope 不可用于 Token 通道: {banned} — 模拟盘仅面板 UI 会话可用, 不经 Token"
        )
    bad = [s for s in scopes if s not in SCOPES]
    if bad:
        raise ValueError(f"未知 scope: {bad} (可用: {list(SCOPES)})")
    is_mcp = bool(mcp_only or local_mcp)
    prefix = MCP_TOKEN_PREFIX if is_mcp else TOKEN_PREFIX
    plaintext = prefix + secrets.token_hex(32)
    record = {
        "id": f"tok_{secrets.token_hex(4)}",
        "name": name.strip() or "未命名",
        "token_hash": _hash(plaintext),
        "scopes": sorted(set(scopes)),
        "mcp_only": is_mcp,
        "created_at": cn_now().isoformat(timespec="seconds"),
        "last_used_at": None,
        "revoked": False,
    }
    with _LOCK:
        tokens = load_tokens(data_dir)
        tokens.append(record)
        _save(data_dir, tokens)
    view = {k: v for k, v in record.items() if k != "token_hash"}
    return view, plaintext


def revoke_token(data_dir: Path, token_id: str) -> bool:
    with _LOCK:
        tokens = load_tokens(data_dir)
        hit = False
        for t in tokens:
            if t["id"] == token_id:
                t["revoked"] = True
                hit = True
        if hit:
            _save(data_dir, tokens)
        return hit


def verify_token(data_dir: Path, plaintext: str) -> dict | None:
    """明文 → 有效记录 (revoked/不匹配/哈希对不上 → None)。

    命中时节流更新 last_used_at (内存立即, 落盘 ≥60s 一次)。
    """
    if not (plaintext.startswith(TOKEN_PREFIX) or plaintext.startswith(MCP_TOKEN_PREFIX)):
        return None
    h = _hash(plaintext)
    for t in load_tokens(data_dir):
        if t.get("token_hash") == h and not t.get("revoked"):
            now = cn_now()
            if _should_persist(t["id"], now):
                _touch(data_dir, t, now)
            return t
    return None


def _should_persist(token_id: str, now: datetime) -> bool:
    last = _last_persist.get(token_id)
    if last is None or (now - last).total_seconds() >= 60:
        _last_persist[token_id] = now
        return True
    return False


def _touch(data_dir: Path, record: dict, now: datetime) -> None:
    record["last_used_at"] = now.isoformat(timespec="seconds")
    try:
        with _LOCK:
            tokens = load_tokens(data_dir)
            for t in tokens:
                if t["id"] == record["id"]:
                    t["last_used_at"] = record["last_used_at"]
            _save(data_dir, tokens)
    except Exception as e:
        logger.warning("api_tokens last_used_at 落盘失败 (忽略): %s", e)
