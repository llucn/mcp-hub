#!/usr/bin/env python3
"""
Email Digest Workflow（LangGraph + LangChain + LangSmith 多 Agent 工作流）

流程：
  1. fetch_mails     纯代码：遍历邮箱账号获取邮件，写 account_{ID}_raw.json
  2. summarize_agent 每个 raw 文件启动一个 Agent（LangGraph Send 并行），
                     调用大模型逐封生成 2-3 句中文摘要，写 account_{ID}_summary.json
  3. merge_agent     读取全部 summary，代码统计 + 大模型提炼主要话题，
                     写 wiki_draft.txt / main_topics.txt
  4. publish_wiki    纯代码：推送 MediaWiki，成功后写 wiki_published.flag
  5. notify          纯代码：推送 Gotify

由 main.py 挂载为 POST /api/email-digest。
"""
import asyncio
import email.utils
import json
import operator
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Optional, TypedDict
from zoneinfo import ZoneInfo

import yaml
from langchain_anthropic import ChatAnthropic
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from langsmith import tracing_context

from mcp_gotify import push_notification
from mcp_mail import get_accounts, get_mails
from mcp_mediawiki import wiki_page_edit

_BASE_DIR = Path(__file__).resolve().parent


# ── 配置 ────────────────────────────────────────────────────────────────

def _load_yaml(name: str) -> dict:
    with open(_BASE_DIR / "config" / name, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


APP_CONFIG = _load_yaml("config.yml")
WF_CONFIG = _load_yaml("workflow.yml").get("email_digest", {}) or {}

OUTPUT_DIR = Path(WF_CONFIG.get("output_dir", "/tmp/email-digest"))
TZ = ZoneInfo(WF_CONFIG.get("timezone", "Asia/Shanghai"))
FETCH_CFG = WF_CONFIG.get("fetch", {}) or {}
LLM_CFG = WF_CONFIG.get("llm", {}) or {}
LANGSMITH_CFG = WF_CONFIG.get("langsmith", {}) or {}
WIKI_CFG = WF_CONFIG.get("wiki", {}) or {}
NOTIFY_CFG = WF_CONFIG.get("notify", {}) or {}
PROMPTS = WF_CONFIG.get("prompts", {}) or {}


def _build_llm(max_tokens: Optional[int] = None) -> ChatAnthropic:
    mcp_cfg = APP_CONFIG.get("mcp", {}) or {}
    base_url = mcp_cfg.get("anthropic_base_url")
    token = mcp_cfg.get("anthropic_auth_token")
    if not token:
        raise RuntimeError("config.yml 缺少 mcp.anthropic_auth_token")
    kwargs = dict(
        model=LLM_CFG.get("model", "claude-sonnet-5-6"),
        api_key=token,
        max_tokens=int(max_tokens or LLM_CFG.get("max_tokens", 4096)),
        timeout=LLM_CFG.get("timeout", 120),
        max_retries=int(LLM_CFG.get("max_retries", 2)),
    )
    if LLM_CFG.get("temperature") is not None:  # 部分新模型不支持自定义 temperature
        kwargs["temperature"] = LLM_CFG["temperature"]
    if base_url:
        kwargs["base_url"] = base_url
    return ChatAnthropic(**kwargs)


def _prompt(system_key: str, user_key: str) -> ChatPromptTemplate:
    return ChatPromptTemplate.from_messages([
        ("system", PROMPTS[system_key]),
        ("human", PROMPTS[user_key]),
    ])


# ── 工具函数 ────────────────────────────────────────────────────────────

def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _now() -> datetime:
    return datetime.now(TZ)


def _step(name: str, started: float, status: str = "ok", **details) -> dict:
    return {
        "step": name,
        "status": status,
        "duration_ms": int((time.monotonic() - started) * 1000),
        **details,
    }


def _recipients(to_header: str) -> list[str]:
    return [addr for _, addr in email.utils.getaddresses([to_header or ""]) if addr]


def _sender_display(from_header: str) -> str:
    name, addr = email.utils.parseaddr(from_header or "")
    return name or addr or (from_header or "").strip() or "(未知发件人)"


def _local_hhmm(iso: Optional[str]) -> str:
    if not iso:
        return "--:--"
    try:
        return datetime.fromisoformat(iso).astimezone(TZ).strftime("%H:%M")
    except ValueError:
        return "--:--"


# 只拦截真正会被 MediaWiki 解析的片段：内链/模板/外链、粗斜体、HTML 标签、签名、魔术字，
# 以及标题首尾的 =（会破坏 === 标题 ===）。普通的 | : [ ] 等字符原样输出。
_WIKI_SPECIAL = re.compile(
    r"\[\[|\]\]|\{\{|\}\}|\{\||\[(?:https?|ftp|mailto)://|''|~~~|__[A-Z]+__|<[A-Za-z/!]|^=|=$"
)


def _wiki_safe(text: str) -> str:
    """含 Wiki 标记字符的文本用 <nowiki> 包裹，避免破坏排版。"""
    text = " ".join((text or "").split())  # 去掉换行，保持单行
    if not _WIKI_SPECIAL.search(text):
        return text
    return "<nowiki>" + re.sub(r"(?i)</nowiki>", "&lt;/nowiki&gt;", text) + "</nowiki>"


def _parse_summary_output(text: str) -> tuple[str, bool]:
    """解析模型输出的 JSON；解析失败时把原始文本当作摘要。"""
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned)
    match = re.search(r"\{.*\}", cleaned, re.S)
    if match:
        try:
            data = json.loads(match.group(0))
            summary = str(data.get("summary", "")).strip()
            important = data.get("important", False)
            if isinstance(important, str):
                important = important.strip().lower() in ("true", "yes", "1", "是")
            if summary:
                return summary, bool(important)
        except json.JSONDecodeError:
            pass
    return " ".join(cleaned.split())[:300], False


# ── State ───────────────────────────────────────────────────────────────

class DigestState(TypedDict, total=False):
    run_id: str
    run_dir: str
    date: str
    raw_files: list[dict]                               # [{account_id, account_name, path, count}]
    summary_files: Annotated[list[dict], operator.add]  # 各摘要 Agent 并行追加
    steps: Annotated[list[dict], operator.add]
    errors: Annotated[list[dict], operator.add]
    stats: dict
    wiki_draft_path: str
    main_topics_path: str
    main_topics: str
    wiki_title: str
    wiki_result: dict
    notify_result: str
    options: dict


class SummarizeTask(TypedDict):
    run_dir: str
    account_id: Any
    account_name: str
    raw_path: str


# ── 步骤 1：获取邮件（纯代码） ──────────────────────────────────────────

async def fetch_mails(state: DigestState) -> dict:
    started = time.monotonic()
    run_dir = Path(state["run_dir"])
    run_dir.mkdir(parents=True, exist_ok=True)

    limit = int(FETCH_CFG.get("limit", 20))
    hours = int(FETCH_CFG.get("hours", 24))
    accounts = json.loads(get_accounts())

    async def fetch_one(acc: dict):
        acc_id = acc.get("id")
        mails = json.loads(await asyncio.to_thread(get_mails, acc_id, limit, hours))
        path = run_dir / f"account_{acc_id}_raw.json"
        _write_json(path, {
            "account": acc,
            "fetched_at": _now().isoformat(),
            "limit": limit,
            "hours": hours,
            "mails": mails,
        })
        return {"account_id": acc_id, "account_name": acc.get("name", ""),
                "path": str(path), "count": len(mails)}

    results = await asyncio.gather(*(fetch_one(a) for a in accounts), return_exceptions=True)

    raw_files, errors = [], []
    for acc, res in zip(accounts, results):
        if isinstance(res, Exception):
            errors.append({"step": "fetch_mails", "account_id": acc.get("id"),
                           "error": f"{type(res).__name__}: {res}"})
        else:
            raw_files.append(res)

    status = "ok" if not errors else ("partial" if raw_files else "failed")
    return {
        "raw_files": raw_files,
        "errors": errors,
        "steps": [_step("fetch_mails", started, status,
                        accounts=len(accounts),
                        mails=sum(r["count"] for r in raw_files),
                        files=[r["path"] for r in raw_files])],
    }


def dispatch_summarizers(state: DigestState):
    """根据 raw 文件数量启动对应数量的摘要 Agent。"""
    raw_files = state.get("raw_files") or []
    if not raw_files:
        return "merge_agent"
    return [
        Send("summarize_agent", SummarizeTask(
            run_dir=state["run_dir"],
            account_id=r["account_id"],
            account_name=r["account_name"],
            raw_path=r["path"],
        ))
        for r in raw_files
    ]


# ── 步骤 2：摘要 Agent（每个 raw 文件一个实例） ─────────────────────────

async def summarize_agent(task: SummarizeTask) -> dict:
    started = time.monotonic()
    step_name = f"summarize_agent[account_{task['account_id']}]"
    raw = _read_json(Path(task["raw_path"]))
    mails = raw.get("mails", [])
    max_body = int(LLM_CFG.get("max_body_chars", 8000))

    inputs = [{
        "account_name": task["account_name"],
        "subject": m.get("subject") or "(无主题)",
        "sender": m.get("from") or "",
        "to": m.get("to") or "",
        "date": m.get("date") or "",
        "attachments": "、".join(m.get("attachments") or []) or "无",
        "body": (m.get("body") or "(无纯文本正文)")[:max_body],
    } for m in mails]

    errors = []
    outputs: list = []
    if inputs:
        chain = _prompt("summarize_system", "summarize_user") | _build_llm() | StrOutputParser()
        outputs = await chain.abatch(
            inputs,
            config={
                "max_concurrency": int(LLM_CFG.get("max_concurrency", 4)),
                "run_name": step_name,
                "tags": ["email-digest", "summarize"],
                "metadata": {"account_id": task["account_id"]},
            },
            return_exceptions=True,
        )

    items = []
    for m, out in zip(mails, outputs):
        if isinstance(out, Exception):
            errors.append({"step": step_name, "uid": m.get("uid"),
                           "error": f"{type(out).__name__}: {out}"})
            summary, important, ok = "(摘要生成失败)", False, False
        else:
            summary, important = _parse_summary_output(out)
            ok = True
        recipients = _recipients(m.get("to"))
        items.append({
            "uid": m.get("uid"),
            "subject": m.get("subject") or "(无主题)",
            "from": m.get("from") or "",
            "to": recipients,
            "recipient_count": len(recipients),
            "date": m.get("date"),
            "attachments": m.get("attachments") or [],
            "summary": summary,
            "important": important,
            "summary_ok": ok,
        })

    path = Path(task["run_dir"]) / f"account_{task['account_id']}_summary.json"
    _write_json(path, {
        "account": raw.get("account", {"id": task["account_id"], "name": task["account_name"]}),
        "generated_at": _now().isoformat(),
        "mails": items,
    })

    status = "ok" if not errors else ("partial" if len(errors) < len(items) else "failed")
    return {
        "summary_files": [{"account_id": task["account_id"], "path": str(path), "count": len(items)}],
        "errors": errors,
        "steps": [_step(step_name, started, status, mails=len(items), file=str(path))],
    }


# ── 步骤 3：合并 Agent ──────────────────────────────────────────────────

async def merge_agent(state: DigestState) -> dict:
    started = time.monotonic()
    run_dir = Path(state["run_dir"])
    date = state["date"]

    accounts, mails = [], []
    for path in sorted(run_dir.glob("*_summary.json")):
        data = _read_json(path)
        acc = data.get("account", {})
        accounts.append(acc)
        for m in data.get("mails", []):
            mails.append({**m, "account_id": acc.get("id"), "account_name": acc.get("name", "")})
    mails.sort(key=lambda m: m.get("date") or "", reverse=True)

    total = len(mails)
    important = sum(1 for m in mails if m.get("important"))
    with_attach = sum(1 for m in mails if m.get("attachments"))
    single = [m for m in mails if m.get("recipient_count") == 1]

    errors = []
    if total == 0:
        topics = "今日无新邮件。"
    else:
        digest = "\n".join(
            f"- {'[重点] ' if m.get('important') else ''}{m['subject']}"
            f"（{_sender_display(m.get('from'))}）：{m['summary']}"
            for m in mails
        )
        try:
            # 话题提炼是思考型模型的短输出任务：若 max_tokens 偏小，思考会耗尽预算，
            # 返回 stop_reason=max_tokens 且没有 text 块，解析结果为空串。这里留足预算并重试。
            topics_tokens = max(int(LLM_CFG.get("max_tokens", 4096)), 4096)
            chain = (_prompt("topics_system", "topics_user")
                     | _build_llm(max_tokens=topics_tokens) | StrOutputParser())
            topics = ""
            for _ in range(3):
                out = await chain.ainvoke(
                    {"date": date, "total": total, "digest": digest,
                     "max_chars": int(PROMPTS.get("topics_max_chars", 120))},
                    config={"run_name": "merge_agent.topics", "tags": ["email-digest", "merge"]},
                )
                topics = " ".join((out or "").split())
                if topics:
                    break
            if not topics:
                raise RuntimeError("模型未返回有效话题（可能被 max_tokens 截断）")
        except Exception as e:  # 话题提炼失败不阻断日报
            errors.append({"step": "merge_agent", "error": f"{type(e).__name__}: {e}"})
            topics = f"今日共 {total} 封邮件，其中重点 {important} 封。"

    def render(items: list[dict]) -> list[str]:
        if not items:
            return ["* 无"]
        out = []
        for m in items:
            attach = f"附件 {len(m['attachments'])} 个" if m.get("attachments") else "无附件"
            flag = "⭐ " if m.get("important") else ""
            out += [
                f"=== {flag}{_wiki_safe(m['subject'])} ===",
                f"* {_wiki_safe(_sender_display(m.get('from')))} | 时间 {_local_hhmm(m.get('date'))}"
                f" | 账号 {m.get('account_id')} | {attach} | 摘要：{_wiki_safe(m['summary'])}",
            ]
        return out

    others = [m for m in mails if m.get("recipient_count") != 1]
    lines = [
        f"= 📧 邮件日报 — {date} =",
        "== 📊 汇总 ==",
        f"* 共 {total} 封（{len(accounts)} 账号）| 重点 {len(single)} 封 | 附件 {with_attach} 封"
        f" | 主要话题：{_wiki_safe(topics)}",
        "----",
        "== ⚠️ 重点邮件 ==",
        "''收件人（To）只有一人的邮件''",
        *render(single),
        "== 📋 其他邮件 ==",
        *render(others),
    ]
    draft = "\n".join(lines) + "\n"

    draft_path = run_dir / "wiki_draft.txt"
    topics_path = run_dir / "main_topics.txt"
    draft_path.write_text(draft, encoding="utf-8")
    topics_path.write_text(topics + "\n", encoding="utf-8")

    stats = {"total": total, "accounts": len(accounts), "important": important,
             "with_attachments": with_attach, "single_recipient": len(single)}
    return {
        "stats": stats,
        "main_topics": topics,
        "wiki_draft_path": str(draft_path),
        "main_topics_path": str(topics_path),
        "errors": errors,
        "steps": [_step("merge_agent", started, "partial" if errors else "ok",
                        **stats, files=[str(draft_path), str(topics_path)])],
    }


# ── 步骤 4：推送 MediaWiki（纯代码） ────────────────────────────────────

def _skip_reason(state: DigestState, option: str) -> Optional[str]:
    if not state.get("options", {}).get(option, True):
        return "disabled by request"
    if any(s["step"] == "fetch_mails" and s["status"] == "failed" for s in state.get("steps", [])):
        return "fetch_mails failed for all accounts"
    return None


async def publish_wiki(state: DigestState) -> dict:
    started = time.monotonic()
    date = state["date"]
    title = WIKI_CFG.get("title", "Generated/Email-Digest/{date}").format(date=date)
    if reason := _skip_reason(state, "publish_wiki"):
        return {"wiki_title": title,
                "steps": [_step("publish_wiki", started, "skipped", reason=reason)]}

    text = Path(state["wiki_draft_path"]).read_text(encoding="utf-8")
    summary = WIKI_CFG.get("summary", "Bot: 自动生成 {date} 邮件日报").format(date=date)
    try:
        result = json.loads(await asyncio.to_thread(
            wiki_page_edit, title=title, text=text, summary=summary))
        if result.get("result") != "Success":
            raise RuntimeError(f"MediaWiki edit failed: {result}")
    except Exception as e:
        return {
            "wiki_title": title,
            "errors": [{"step": "publish_wiki", "error": f"{type(e).__name__}: {e}"}],
            "steps": [_step("publish_wiki", started, "failed", title=title)],
        }

    flag = Path(state["run_dir"]) / "wiki_published.flag"
    flag.write_text(_now().isoformat() + "\n", encoding="utf-8")
    return {
        "wiki_title": title,
        "wiki_result": result,
        "steps": [_step("publish_wiki", started, "ok", title=title,
                        newrevid=result.get("newrevid"), nochange="nochange" in result,
                        flag=str(flag))],
    }


# ── 步骤 5：推送 Gotify（纯代码） ───────────────────────────────────────

async def notify(state: DigestState) -> dict:
    started = time.monotonic()
    if reason := _skip_reason(state, "push_notification"):
        return {"steps": [_step("notify", started, "skipped", reason=reason)]}

    title = NOTIFY_CFG.get("title", "邮件日报 — {date}").format(date=state["date"])
    message = Path(state["main_topics_path"]).read_text(encoding="utf-8").strip()
    if not message:  # Gotify 要求 message 非空，空消息会返回 400
        stats = state.get("stats") or {}
        message = (f"今日共 {stats.get('total', 0)} 封邮件，"
                   f"其中重点 {stats.get('important', 0)} 封。")
    max_chars = int(NOTIFY_CFG.get("max_chars", 200))
    if len(message) > max_chars:  # 自行截断并加省略号，避免被 mcp_gotify 硬截断
        message = message[:max_chars - 1].rstrip("，、；, ") + "…"
    result = await asyncio.to_thread(push_notification, title, message, NOTIFY_CFG.get("priority"))
    ok = not result.startswith("❌")
    return {
        "notify_result": result,
        "errors": [] if ok else [{"step": "notify", "error": result}],
        "steps": [_step("notify", started, "ok" if ok else "failed", title=title, result=result)],
    }


# ── 构建图 ──────────────────────────────────────────────────────────────

def build_graph():
    g = StateGraph(DigestState)
    g.add_node("fetch_mails", fetch_mails)
    g.add_node("summarize_agent", summarize_agent)
    g.add_node("merge_agent", merge_agent)
    g.add_node("publish_wiki", publish_wiki)
    g.add_node("notify", notify)

    g.add_edge(START, "fetch_mails")
    g.add_conditional_edges("fetch_mails", dispatch_summarizers, ["summarize_agent", "merge_agent"])
    g.add_edge("summarize_agent", "merge_agent")
    g.add_edge("merge_agent", "publish_wiki")
    g.add_edge("publish_wiki", "notify")
    g.add_edge("notify", END)
    return g.compile()


GRAPH = build_graph()
_RUN_LOCK = asyncio.Lock()


def is_running() -> bool:
    return _RUN_LOCK.locked()


async def run_email_digest(publish_wiki: bool = True, push_notification: bool = True) -> dict:
    """执行一次邮件日报工作流，返回结果与过程数据。同一时间只允许一个实例运行。"""
    async with _RUN_LOCK:
        now = _now()
        run_id = now.strftime("%Y-%m-%d %H:%M:%S")
        run_dir = OUTPUT_DIR / run_id
        initial: DigestState = {
            "run_id": run_id,
            "run_dir": str(run_dir),
            "date": now.strftime("%Y-%m-%d"),
            "options": {"publish_wiki": publish_wiki, "push_notification": push_notification},
            "summary_files": [], "steps": [], "errors": [],
        }

        tracing = bool(LANGSMITH_CFG.get("enabled")) and bool(os.environ.get("LANGSMITH_API_KEY"))
        started = time.monotonic()
        with tracing_context(enabled=tracing,
                             project_name=LANGSMITH_CFG.get("project", "email-digest"),
                             tags=["email-digest"], metadata={"run_id": run_id}):
            try:
                final = await GRAPH.ainvoke(
                    initial, config={"run_name": "email-digest", "recursion_limit": 50})
            except Exception as e:
                return {
                    "status": "failed",
                    "run_id": run_id,
                    "run_dir": str(run_dir),
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "error": f"{type(e).__name__}: {e}",
                }

        steps = final.get("steps", [])
        failed_core = any(s["step"] in ("fetch_mails", "merge_agent") and s["status"] == "failed"
                          for s in steps)
        status = "failed" if failed_core else ("partial" if final.get("errors") else "success")
        files = sorted(str(p) for p in run_dir.glob("*")) if run_dir.exists() else []
        return {
            "status": status,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "date": final.get("date"),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "langsmith_tracing": tracing,
            "stats": final.get("stats", {}),
            "main_topics": final.get("main_topics"),
            "wiki": {
                "title": final.get("wiki_title"),
                "published": (run_dir / "wiki_published.flag").exists(),
                "result": final.get("wiki_result"),
            },
            "notification": final.get("notify_result"),
            "steps": steps,
            "errors": final.get("errors", []),
            "files": files,
        }
