#!/usr/bin/env python3
"""
fetch_mail.py — 从 YAML 配置文件中读取邮箱账号，依次收取最近 50 封邮件，
结果以 JSON 格式输出到控制台。连接/认证失败时标注原因并跳过。

代理支持：
    自动读取环境变量 ALL_PROXY / HTTPS_PROXY / HTTP_PROXY（优先级从高到低）。
    支持 socks5:// socks5h:// socks4:// http:// 代理。
    需要安装：pip install pyyaml python-socks

用法：
    python fetch_mail.py [--config /path/to/config.yml] [--limit 50]
    ALL_PROXY=socks5://127.0.0.1:1080 python fetch_mail.py
"""

import argparse
import imaplib
import json
import email
import email.header
import email.utils
import os
import socket
import ssl
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import yaml

# python-socks 是可选依赖，没有时退回直连并打印警告
try:
    from python_socks.sync import Proxy
    HAS_PYTHON_SOCKS = True
except ImportError:
    HAS_PYTHON_SOCKS = False


# ── 默认配置文件路径（与脚本同目录）──────────────────────────────────────────
DEFAULT_CONFIG = Path(__file__).parent / "fetch_mails.yml"
DEFAULT_LIMIT = 50


# ── 代理工具 ──────────────────────────────────────────────────────────────────

def get_system_proxy_url():
    """
    按优先级读取系统代理环境变量：
    ALL_PROXY > HTTPS_PROXY > HTTP_PROXY（及其小写变体）
    返回代理 URL 字符串，或 None（不使用代理）。
    """
    for key in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy",
                "HTTP_PROXY", "http_proxy"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    return None


def _build_proxy_url(scheme, host, port, user, password):
    """把代理地址和可选认证信息拼成完整 URL，认证信息做 percent-encode。"""
    from urllib.parse import quote
    if user:
        auth = quote(user, safe="")
        if password:
            auth += ":" + quote(password, safe="")
        return "{}://{}@{}:{}".format(scheme, auth, host, port)
    return "{}://{}:{}".format(scheme, host, port)


def build_proxied_socket(host, port, proxy_url, use_ssl):
    """
    通过 proxy_url 指定的代理建立到 (host, port) 的 socket。
    use_ssl=True 时在 socket 上包一层 SSL。
    """
    parsed = urlparse(proxy_url)
    scheme = parsed.scheme.lower()          # socks5, socks5h, socks4, http
    proxy_host = parsed.hostname
    proxy_port = parsed.port
    proxy_user = parsed.username or None
    proxy_pass = parsed.password or None

    # socks5h 表示让代理解析 DNS，python-socks 用 rdns 参数控制
    # 认证信息必须拼进 URL，不能作为额外 kwargs 传入（from_url 会展开位置参数导致重复）
    if scheme in ("socks5", "socks5h"):
        full_url = _build_proxy_url("socks5", proxy_host, proxy_port, proxy_user, proxy_pass)
        rdns = scheme == "socks5h"
        proxy = Proxy.from_url(full_url, rdns=rdns)
    elif scheme == "socks4":
        full_url = _build_proxy_url("socks4", proxy_host, proxy_port, proxy_user, None)
        proxy = Proxy.from_url(full_url)
    elif scheme in ("http", "https"):
        full_url = _build_proxy_url("http", proxy_host, proxy_port, proxy_user, proxy_pass)
        proxy = Proxy.from_url(full_url)
    else:
        raise ValueError("Unsupported proxy scheme: {}".format(scheme))

    raw_sock = proxy.connect(dest_host=host, dest_port=port)

    if use_ssl:
        ctx = ssl.create_default_context()
        raw_sock = ctx.wrap_socket(raw_sock, server_hostname=host)

    return raw_sock


# ── imaplib 代理注入 ──────────────────────────────────────────────────────────

def _make_proxied_imap(host, port, use_ssl, proxy_url):
    """
    覆盖 _create_socket，让 imaplib 正常走 __init__ / open() 流程，
    只在建 socket 时替换成代理 socket，避免 open() 参数签名问题。
    """
    pre_sock = build_proxied_socket(host, port, proxy_url, use_ssl)

    if use_ssl:
        # IMAP4_SSL 的 _create_socket 会再包一层 SSL，我们已经包好了，
        # 所以继承 IMAP4（不是 IMAP4_SSL），自己持有已 wrap 的 SSL socket。
        class _IMAP4Proxied(imaplib.IMAP4):
            def _create_socket(self, timeout):
                return pre_sock
    else:
        class _IMAP4Proxied(imaplib.IMAP4):
            def _create_socket(self, timeout):
                return pre_sock

    return _IMAP4Proxied(host, port)


def connect_imap(host, port, use_ssl, proxy_url):
    """
    建立 IMAP 连接：有代理走代理 socket，没有代理走标准路径。
    返回 imaplib.IMAP4 实例。
    """
    if proxy_url:
        if not HAS_PYTHON_SOCKS:
            raise RuntimeError(
                "检测到代理配置 ({}) 但未安装 python-socks。"
                "请运行：pip install python-socks".format(proxy_url)
            )
        return _make_proxied_imap(host, port, use_ssl, proxy_url)
    else:
        if use_ssl:
            return imaplib.IMAP4_SSL(host, port)
        else:
            return imaplib.IMAP4(host, port)


# ── 邮件解析工具 ──────────────────────────────────────────────────────────────

def decode_header_value(raw):
    """解码邮件头（处理 =?utf-8?...?= 等编码）"""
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


def parse_date(date_str):
    """将邮件 Date 头转为 ISO-8601 字符串，解析失败返回原始字符串"""
    if not date_str:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(date_str)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return date_str.strip()


def parse_date_dt(date_str):
    """
    将邮件 Date 头解析为带时区的 datetime 对象（UTC）。
    解析失败返回 None。
    邮件 Date 头可能带任意时区偏移，统一转成 UTC 再比较。
    """
    if not date_str:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(date_str)
        # parsedate_to_datetime 返回的 datetime 可能是 naive（无时区）或 aware
        # 若是 naive，按 UTC 处理（极少见，部分旧邮件服务器行为）
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def extract_body(msg):
    """提取邮件正文（优先 text/plain，备选 text/html）"""
    plain, html = None, None
    if msg.is_multipart():
        for part in msg.walk():
            ct = part.get_content_type()
            cd = part.get("Content-Disposition", "")
            if "attachment" in cd:
                continue
            charset = part.get_content_charset() or "utf-8"
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            text = payload.decode(charset, errors="replace")
            if ct == "text/plain" and plain is None:
                plain = text
            elif ct == "text/html" and html is None:
                html = text
    else:
        charset = msg.get_content_charset() or "utf-8"
        payload = msg.get_payload(decode=True)
        text = payload.decode(charset, errors="replace") if payload else ""
        if msg.get_content_type() == "text/html":
            html = text
        else:
            plain = text

    return {"plain": plain, "html": html}


def extract_attachments(msg):
    """返回附件文件名列表（不下载内容）"""
    names = []
    if msg.is_multipart():
        for part in msg.walk():
            cd = part.get("Content-Disposition", "")
            if "attachment" in cd:
                raw_name = part.get_filename()
                name = decode_header_value(raw_name) if raw_name else "(unnamed)"
                names.append(name)
    return names


# ── 核心：收取单个账号 ────────────────────────────────────────────────────────

def fetch_account(account, limit, proxy_url, since_dt=None):
    """
    连接单个 IMAP 账号，取最近 limit 封邮件。

    account 字段（均从 YAML 读取）：
        name        显示名（可选）
        host        IMAP 服务器地址
        port        端口，默认 993（SSL）/ 143（非 SSL）
        ssl         是否使用 SSL，默认 true
        username    登录用户名
        password    登录密码
        mailbox     要读取的邮箱文件夹，默认 INBOX

    since_dt    若不为 None，只保留 date >= since_dt 的邮件（UTC aware datetime）。
                日期无法解析的邮件视为通过过滤（不丢弃）。
    """
    name = account.get("name", account.get("username", "unknown"))
    result = {
        "account": name,
        "host": account.get("host"),
        "username": account.get("username"),
        "proxy": proxy_url,
        "status": "ok",
        "error": None,
        "fetched": 0,
        "messages": [],
    }

    host = account.get("host", "")
    use_ssl = account.get("ssl", True)
    port = int(account.get("port", 993 if use_ssl else 143))
    username = account.get("username", "")
    password = str(account.get("password", ""))
    mailbox = account.get("mailbox", "INBOX")

    try:
        mail = connect_imap(host, port, use_ssl, proxy_url)

        mail.login(username, password)

        status, data = mail.select(mailbox, readonly=True)
        if status != "OK":
            raise RuntimeError("SELECT {} failed: {}".format(mailbox, data))

        status, data = mail.search(None, "ALL")
        if status != "OK":
            raise RuntimeError("SEARCH failed: {}".format(data))

        all_ids = data[0].split()
        ids_to_fetch = all_ids[-limit:]  # 最新的在列表末尾

        messages = []
        for uid in reversed(ids_to_fetch):  # 最新的先输出
            try:
                status, msg_data = mail.fetch(uid, "(RFC822)")
                if status != "OK" or not msg_data or msg_data[0] is None:
                    continue

                raw = msg_data[0][1]
                msg = email.message_from_bytes(raw)

                date_raw = msg.get("Date")
                date_iso = parse_date(date_raw)

                # 时间过滤：date 可解析且早于 since_dt 时跳过
                # date 无法解析时保留（不因格式问题丢弃邮件）
                if since_dt is not None:
                    msg_dt = parse_date_dt(date_raw)
                    if msg_dt is not None and msg_dt < since_dt:
                        continue

                messages.append({
                    "uid": uid.decode(),
                    "subject": decode_header_value(msg.get("Subject")),
                    "from": decode_header_value(msg.get("From")),
                    "to": decode_header_value(msg.get("To")),
                    "date": date_iso,
                    "message_id": msg.get("Message-ID", "").strip(),
                    "attachments": extract_attachments(msg),
                    "body": extract_body(msg),
                })
            except Exception as e:
                uid_str = uid.decode() if isinstance(uid, bytes) else str(uid)
                messages.append({"uid": uid_str, "parse_error": str(e)})

        mail.close()
        mail.logout()

        result["fetched"] = len(messages)
        result["messages"] = messages

    except imaplib.IMAP4.error as e:
        result["status"] = "error"
        result["error"] = "IMAP error: {}".format(e)
    except OSError as e:
        result["status"] = "error"
        result["error"] = "Connection error: {}".format(e)
    except Exception as e:
        result["status"] = "error"
        result["error"] = "{}: {}".format(type(e).__name__, e)

    return result


# ── 主流程 ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Fetch recent emails via IMAP and output JSON.")
    parser.add_argument(
        "--config", "-c",
        default=str(DEFAULT_CONFIG),
        help="YAML 配置文件路径（默认: 脚本同目录的 config.yml）",
    )
    parser.add_argument(
        "--limit", "-n",
        type=int,
        default=DEFAULT_LIMIT,
        help="每个邮箱最多收取邮件数（默认: 50）",
    )
    parser.add_argument(
        "--hours",
        type=float,
        default=None,
        metavar="N",
        help="只保留最近 N 小时内的邮件（按邮件 Date 头过滤，支持小数，例如 --hours=24）",
    )
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.exists():
        print(json.dumps({"error": "Config file not found: {}".format(config_path)}, ensure_ascii=False))
        sys.exit(1)

    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f)

    accounts = config.get("accounts", [])
    if not accounts:
        print(json.dumps({"error": "No accounts found in config"}, ensure_ascii=False))
        sys.exit(1)

    # 计算时间过滤基准点（UTC aware）
    since_dt = None
    if args.hours is not None:
        from datetime import timedelta
        since_dt = datetime.now(timezone.utc) - timedelta(hours=args.hours)

    proxy_url = get_system_proxy_url()

    # 如果有代理但缺少 python-socks，给一个明确的警告（输出到 stderr 不污染 JSON）
    if proxy_url and not HAS_PYTHON_SOCKS:
        print(
            "WARNING: proxy {} detected but python-socks is not installed. "
            "Falling back to direct connection. Run: pip install python-socks".format(proxy_url),
            file=sys.stderr,
        )
        proxy_url = None

    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "limit_per_account": args.limit,
        "hours_filter": args.hours,
        "since": since_dt.isoformat() if since_dt else None,
        "proxy": proxy_url,
        "accounts": [],
    }

    for account in accounts:
        result = fetch_account(account, args.limit, proxy_url, since_dt=since_dt)
        output["accounts"].append(result)

    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
