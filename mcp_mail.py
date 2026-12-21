#!/usr/bin/env python3
"""
Mail MCP Service

通过 IMAP 读取配置中的邮箱账号邮件，由 main.py 统一加载和挂载。
"""
import contextlib
import email
import email.header
import email.utils
import imaplib
import json
import os
import ssl
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

import yaml
from fastmcp import FastMCP

# python-socks 是可选依赖，没有时退回直连（仅在使用代理时提示）
try:
    from python_socks.sync import Proxy
    HAS_PYTHON_SOCKS = True
except ImportError:
    HAS_PYTHON_SOCKS = False

# 加载配置
config_path = Path(__file__).parent / "config" / "config.yml"
with open(config_path, "r", encoding="utf-8") as f:
    config = yaml.safe_load(f)

# 初始化 FastMCP 实例
mcp = FastMCP("Mail Service")

ACCOUNTS = config.get("mail", {}).get("accounts", []) or []
DEFAULT_LIMIT = 20
DEFAULT_HOURS = 24
IMAP_TIMEOUT = 30


# ── 代理支持 ──────────────────────────────────────────────────────────────────

def _system_proxy_url():
    """按优先级读取系统代理环境变量，返回代理 URL 或 None。"""
    for key in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy",
                "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    return None


def _build_proxy_url(scheme, host, port, user, password):
    """把代理地址和可选认证信息拼成完整 URL，认证信息做 percent-encode。"""
    if user:
        auth = quote(user, safe="")
        if password:
            auth += ":" + quote(password, safe="")
        return f"{scheme}://{auth}@{host}:{port}"
    return f"{scheme}://{host}:{port}"


def _proxied_socket(host, port, proxy_url, use_ssl):
    """通过 proxy_url 建立到 (host, port) 的 socket，use_ssl 时包一层 SSL。"""
    parsed = urlparse(proxy_url)
    scheme = parsed.scheme.lower()
    user = parsed.username or None
    password = parsed.password or None
    p_host, p_port = parsed.hostname, parsed.port

    if scheme in ("socks5", "socks5h"):
        full_url = _build_proxy_url("socks5", p_host, p_port, user, password)
        proxy = Proxy.from_url(full_url, rdns=(scheme == "socks5h"))
    elif scheme == "socks4":
        full_url = _build_proxy_url("socks4", p_host, p_port, user, None)
        proxy = Proxy.from_url(full_url)
    elif scheme in ("http", "https"):
        full_url = _build_proxy_url("http", p_host, p_port, user, password)
        proxy = Proxy.from_url(full_url)
    else:
        raise ValueError(f"Unsupported proxy scheme: {scheme}")

    sock = proxy.connect(dest_host=host, dest_port=port, timeout=IMAP_TIMEOUT)
    if use_ssl:
        ctx = ssl.create_default_context()
        sock = ctx.wrap_socket(sock, server_hostname=host)
    return sock


def _connect_imap(host, port, use_ssl):
    """建立 IMAP 连接：有代理环境变量且安装了 python-socks 时走代理。"""
    proxy_url = _system_proxy_url()
    if proxy_url:
        if not HAS_PYTHON_SOCKS:
            proxy_url = None
        else:
            pre_sock = _proxied_socket(host, port, proxy_url, use_ssl)

            class _IMAP4Proxied(imaplib.IMAP4):
                def _create_socket(self, timeout):
                    return pre_sock

            return _IMAP4Proxied(host, port, timeout=IMAP_TIMEOUT)

    if use_ssl:
        return imaplib.IMAP4_SSL(host, port, timeout=IMAP_TIMEOUT)
    return imaplib.IMAP4(host, port, timeout=IMAP_TIMEOUT)


# ── 邮件解析 ──────────────────────────────────────────────────────────────────

def _decode_header_value(raw):
    """解码邮件头（处理 =?utf-8?...?= 等编码）。"""
    if not raw:
        return ""
    parts = email.header.decode_header(raw)
    decoded = []
    for part, charset in parts:
        if isinstance(part, bytes):
            decoded.append(part.decode(charset or "utf-8", errors="replace"))
        else:
            decoded.append(part)
    return "".join(decoded)


def _parse_date_dt(date_str):
    """将邮件 Date 头解析为带时区的 datetime，解析失败返回 None。"""
    if not date_str:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(date_str)
    except Exception:
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _parse_date(date_str):
    """将邮件 Date 头转为 ISO-8601 字符串，解析失败返回原始字符串。"""
    dt = _parse_date_dt(date_str)
    if dt is None:
        return date_str.strip() if date_str else None
    return dt.astimezone(timezone.utc).isoformat()


def _extract_plain_body(msg):
    """提取邮件纯文本正文（优先 text/plain，没有则返回 None）。"""
    if msg.is_multipart():
        for part in msg.walk():
            if "attachment" in (part.get("Content-Disposition") or ""):
                continue
            if part.get_content_type() != "text/plain":
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            return payload.decode(charset, errors="replace")
        return None
    if msg.get_content_type() == "text/html":
        return None
    payload = msg.get_payload(decode=True)
    if payload is None:
        return None
    charset = msg.get_content_charset() or "utf-8"
    return payload.decode(charset, errors="replace")


def _extract_attachments(msg):
    """返回附件文件名列表（不下载内容）。"""
    names = []
    if msg.is_multipart():
        for part in msg.walk():
            if "attachment" in (part.get("Content-Disposition") or ""):
                raw_name = part.get_filename()
                names.append(_decode_header_value(raw_name) if raw_name else "(unnamed)")
    return names


# ── 核心：收取单个账号 ────────────────────────────────────────────────────────

def _fetch_messages(account, limit, hours=DEFAULT_HOURS):
    """连接单个 IMAP 账号，返回最近 hours 小时内最新的 limit 封邮件（最新的在前）。"""
    host = account.get("host", "")
    use_ssl = account.get("ssl", True)
    port = int(account.get("port", 993 if use_ssl else 143))
    username = account.get("username", "")
    password = str(account.get("password", ""))
    mailbox = account.get("mailbox", "INBOX")

    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

    mail = _connect_imap(host, port, use_ssl)
    try:
        mail.login(username, password)

        status, data = mail.select(mailbox, readonly=True)
        if status != "OK":
            raise RuntimeError(f"SELECT {mailbox} failed: {data}")

        # IMAP SINCE 只精确到日期，先粗筛，再按 Date 头精确过滤
        since_date = cutoff.strftime("%d-%b-%Y")
        status, data = mail.search(None, "SINCE", since_date)
        if status != "OK":
            raise RuntimeError(f"SEARCH failed: {data}")

        all_ids = data[0].split()

        messages = []
        for uid in reversed(all_ids):  # 最新的先输出
            if len(messages) >= limit:
                break
            status, msg_data = mail.fetch(uid, "(RFC822)")
            if status != "OK" or not msg_data or msg_data[0] is None:
                continue

            msg = email.message_from_bytes(msg_data[0][1])
            sent_at = _parse_date_dt(msg.get("Date"))
            if sent_at is None or sent_at < cutoff:
                continue
            messages.append({
                "uid": uid.decode(),
                "subject": _decode_header_value(msg.get("Subject")),
                "from": _decode_header_value(msg.get("From")),
                "to": _decode_header_value(msg.get("To")),
                "date": sent_at.astimezone(timezone.utc).isoformat(),
                "attachments": _extract_attachments(msg),
                "body": _extract_plain_body(msg),
            })
        return messages
    finally:
        with contextlib.suppress(Exception):
            mail.close()
        with contextlib.suppress(Exception):
            mail.logout()


# ── MCP 工具 ──────────────────────────────────────────────────────────────────

@mcp.tool()
def get_accounts() -> str:
    """Get all configured mail accounts.

    Returns:
        JSON array of {id, name} objects
    """
    accounts = [
        {"id": acc.get("id"), "name": acc.get("name", acc.get("username", ""))}
        for acc in ACCOUNTS
    ]
    return json.dumps(accounts, ensure_ascii=False)


@mcp.tool()
def get_mails(account_id: int, limit: int = DEFAULT_LIMIT, hours: int = DEFAULT_HOURS) -> str:
    """Fetch recent mails from a mailbox account.

    Args:
        account_id: Account id from get_accounts (required)
        limit: Maximum number of mails to return (optional, defaults to 20)
        hours: Only return mails sent within the last N hours (optional, defaults to 24)

    Returns:
        JSON array of mails, newest first. Each mail has:
        uid, subject, from, to, date, attachments, body (plain text or null)
    """
    account = next((acc for acc in ACCOUNTS if acc.get("id") == account_id), None)
    if account is None:
        raise ValueError(f"Unknown account_id: {account_id}")

    if limit is None or limit <= 0:
        limit = DEFAULT_LIMIT
    if hours is None or hours <= 0:
        hours = DEFAULT_HOURS

    messages = _fetch_messages(account, limit, hours)
    return json.dumps(messages, ensure_ascii=False)
