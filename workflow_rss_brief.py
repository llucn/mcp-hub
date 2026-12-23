#!/usr/bin/env python3
"""
RSS Brief Workflow（LangGraph + LangChain + LangSmith 多 Agent 工作流）

流程：
  1. fetch_stories   纯代码：遍历 Stringer Feed 获取文章，写 feed_{ID}_raw.json
  2. summarize_agent 每个 raw 文件启动一个 Agent（LangGraph Send 并行，信号量限制同时运行数），
                     调用大模型生成中文标题、分类、2-3 句摘要，写 feed_{ID}_summary.json
  3. merge_agent     读取全部 summary，大模型分析话题/情绪/主线/风险机会，
                     代码拼装 Wiki，写 final_brief.wiki / main_topics.txt
  4. publish_wiki    纯代码：推送 MediaWiki，成功后写 mediawiki_success.flag
  5. notify          纯代码：推送 Gotify，成功后写 notification_sent.flag

由 main.py 挂载为 POST /api/rss-brief。
"""
import asyncio
import json
import operator
import os
import re
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Annotated, Any, Literal, Optional, TypedDict
from urllib.parse import quote
from zoneinfo import ZoneInfo

import yaml
from langchain_anthropic import ChatAnthropic
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from langsmith import tracing_context
from pydantic import BaseModel

from mcp_gotify import push_notification
from mcp_mediawiki import wiki_page_edit
from mcp_stringer_rss import get_feeds, get_stories

_BASE_DIR = Path(__file__).resolve().parent


# ── 配置 ────────────────────────────────────────────────────────────────

def _load_yaml(name: str) -> dict:
    with open(_BASE_DIR / "config" / name, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


APP_CONFIG = _load_yaml("config.yml")
WF_CONFIG = _load_yaml("workflow.yml").get("rss_brief", {}) or {}

OUTPUT_DIR = Path(WF_CONFIG.get("output_dir", "/tmp/rss-brief"))
TZ = ZoneInfo(WF_CONFIG.get("timezone", "Asia/Shanghai"))
FETCH_CFG = WF_CONFIG.get("fetch", {}) or {}
SUMMARIZE_CFG = WF_CONFIG.get("summarize", {}) or {}
LLM_CFG = WF_CONFIG.get("llm", {}) or {}
LANGSMITH_CFG = WF_CONFIG.get("langsmith", {}) or {}
WIKI_CFG = WF_CONFIG.get("wiki", {}) or {}
NOTIFY_CFG = WF_CONFIG.get("notify", {}) or {}
PROMPTS = WF_CONFIG.get("prompts", {}) or {}

CATEGORIES = ("财经", "技术", "其它")
EMPTY_TEXT = "今日暂无文章"


def _build_llm() -> ChatAnthropic:
    mcp_cfg = APP_CONFIG.get("mcp", {}) or {}
    base_url = mcp_cfg.get("anthropic_base_url")
    token = mcp_cfg.get("anthropic_auth_token")
    if not token:
        raise RuntimeError("config.yml 缺少 mcp.anthropic_auth_token")
    kwargs = dict(
        model=LLM_CFG.get("model", "claude-sonnet-5-6"),
        api_key=token,
        max_tokens=int(LLM_CFG.get("max_tokens", 8192)),
        timeout=LLM_CFG.get("timeout", 180),
        max_retries=int(LLM_CFG.get("max_retries", 2)),
    )
    if LLM_CFG.get("temperature") is not None:  # 部分新模型不支持自定义 temperature
        kwargs["temperature"] = LLM_CFG["temperature"]
    if base_url:
        kwargs["base_url"] = base_url
    return ChatAnthropic(**kwargs)


def _chain(system_key: str, user_key: str):
    prompt = ChatPromptTemplate.from_messages([
        ("system", PROMPTS[system_key]),
        ("human", PROMPTS[user_key]),
    ])
    return prompt | _build_llm() | StrOutputParser()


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


def _err(step: str, e: Exception, **extra) -> dict:
    return {"step": step, **extra, "error": f"{type(e).__name__}: {e}"}


def _local_hhmm(iso: Optional[str]) -> str:
    """Stringer 的 published 是不带时区的 UTC 时间，转成本地 HH:MM。"""
    if not iso:
        return "--:--"
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return "--:--"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ).strftime("%H:%M")


class _TextExtractor(HTMLParser):
    """把 HTML 正文转成纯文本，丢弃 script/style。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "svg", "noscript"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "svg", "noscript") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _html_to_text(html: Optional[str]) -> str:
    if not html:
        return ""
    parser = _TextExtractor()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        return " ".join(re.sub(r"<[^>]+>", " ", html).split())
    return " ".join(" ".join(parser.parts).split())


# 字符串值内部未转义的英文双引号：前一个字符不是 JSON 结构符，后一个字符也不是
_INNER_QUOTE = re.compile(r'(?<=[^\s\[{:,\\])"(?=[^\s:,}\]])')


def _parse_json(text: str, kind: type):
    """从模型输出中取出 JSON 数组或对象（容忍 Markdown 代码块、前后多余文字和
    字符串内未转义的英文双引号）。"""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    open_ch, close_ch = ("[", "]") if kind is list else ("{", "}")
    start, end = cleaned.find(open_ch), cleaned.rfind(close_ch)
    if start < 0 or end <= start:
        raise ValueError("模型输出中没有 JSON")
    body = cleaned[start:end + 1]
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        data = json.loads(_INNER_QUOTE.sub("\u201d", body))  # 把内部引号换成中文引号再试
    if not isinstance(data, kind):
        raise ValueError(f"模型输出不是 JSON {kind.__name__}")
    return data


class _Article(BaseModel):
    id: int
    title: str
    category: Literal["财经", "技术", "其它"]
    summary: str


class _FeedSummary(BaseModel):
    """Feed 中每篇文章的中文标题、分类和摘要。"""
    articles: list[_Article]


async def _summarize_structured(inputs: dict, config: dict) -> list[dict]:
    """备用路径：文本 JSON 解析失败时，改用工具调用强制结构化输出。"""
    system = PROMPTS["summarize_system"].split("只输出一个 JSON 数组")[0]
    prompt = ChatPromptTemplate.from_messages([("system", system), ("human", PROMPTS["summarize_user"])])
    chain = prompt | _build_llm().with_structured_output(_FeedSummary, method="function_calling")
    result = await chain.ainvoke(inputs, config=config)
    return [a.model_dump() for a in result.articles]


_WIKI_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "[": "&#91;", "]": "&#93;",
                  "{": "&#123;", "}": "&#125;", "|": "&#124;", "'": "&#39;", "~": "&#126;",
                  "=": "&#61;"}


def _wiki_text(text: Any) -> str:
    """转义为单行 Wiki 纯文本：| [ ] 等字符在表格和外链里会破坏结构，统一转成实体。"""
    text = " ".join(str(text or "").split())
    return "".join(_WIKI_ENTITIES.get(ch, ch) for ch in text)


def _wiki_link(url: Optional[str], title: str) -> str:
    label = _wiki_text(title)
    if not url or not re.match(r"^https?://", url):
        return label
    safe_url = quote(url.strip(), safe=":/?#@!$&()*+,;=%-._~")  # 转义空格、[ ] | 等
    return f"[{safe_url} {label}]"


# ── State ───────────────────────────────────────────────────────────────

class BriefState(TypedDict, total=False):
    run_id: str
    run_dir: str
    date: str
    options: dict
    raw_files: list[dict]                               # [{feed_id, feed_name, path, count}]
    summary_files: Annotated[list[dict], operator.add]  # 各摘要 Agent 并行追加
    steps: Annotated[list[dict], operator.add]
    errors: Annotated[list[dict], operator.add]
    stats: dict
    analysis: dict
    final_brief_path: str
    main_topics_path: str
    main_topics: str
    wiki_title: str
    wiki_result: dict
    notify_result: str


class SummarizeTask(TypedDict):
    run_dir: str
    feed_id: Any
    feed_name: str
    raw_path: str


# 限制同时运行的摘要 Agent 数，每次运行时按配置重建
_AGENT_SEMAPHORE: Optional[asyncio.Semaphore] = None


# ── 步骤 1：获取文章（纯代码） ──────────────────────────────────────────

async def fetch_stories(state: BriefState) -> dict:
    started = time.monotonic()
    run_dir = Path(state["run_dir"])
    run_dir.mkdir(parents=True, exist_ok=True)

    limit = int(FETCH_CFG.get("limit", 20))
    hours = int(state.get("options", {}).get("hours") or FETCH_CFG.get("hours", 24))
    exclude = set(FETCH_CFG.get("exclude_feeds") or [])
    sem = asyncio.Semaphore(int(FETCH_CFG.get("max_concurrency", 4)))

    try:
        feeds = [f for f in json.loads(await asyncio.to_thread(get_feeds))
                 if f.get("id") not in exclude]
    except Exception as e:
        return {"raw_files": [], "errors": [_err("fetch_stories", e)],
                "steps": [_step("fetch_stories", started, "failed")]}

    async def fetch_one(feed: dict):
        async with sem:
            stories = json.loads(await asyncio.to_thread(get_stories, feed["id"], limit, hours))
        if not stories:
            return None
        path = run_dir / f"feed_{feed['id']}_raw.json"
        _write_json(path, {
            "feed": feed,
            "fetched_at": _now().isoformat(),
            "limit": limit,
            "hours": hours,
            "stories": stories,
        })
        return {"feed_id": feed["id"], "feed_name": feed.get("name", ""),
                "path": str(path), "count": len(stories)}

    results = await asyncio.gather(*(fetch_one(f) for f in feeds), return_exceptions=True)

    raw_files, errors = [], []
    for feed, res in zip(feeds, results):
        if isinstance(res, Exception):
            errors.append(_err("fetch_stories", res, feed_id=feed.get("id")))
        elif res:
            raw_files.append(res)

    status = "ok" if not errors else ("partial" if len(errors) < len(feeds) else "failed")
    return {
        "raw_files": raw_files,
        "errors": errors,
        "steps": [_step("fetch_stories", started, status,
                        feeds=len(feeds), feeds_with_stories=len(raw_files),
                        excluded=sorted(exclude), hours=hours,
                        stories=sum(r["count"] for r in raw_files),
                        files=[r["path"] for r in raw_files])],
    }


def dispatch_summarizers(state: BriefState):
    """根据 raw 文件数量启动对应数量的摘要 Agent。"""
    raw_files = state.get("raw_files") or []
    if not raw_files:
        return "merge_agent"
    return [
        Send("summarize_agent", SummarizeTask(
            run_dir=state["run_dir"],
            feed_id=r["feed_id"],
            feed_name=r["feed_name"],
            raw_path=r["path"],
        ))
        for r in raw_files
    ]


# ── 步骤 2：摘要 Agent（每个 raw 文件一个实例） ─────────────────────────

async def summarize_agent(task: SummarizeTask) -> dict:
    step_name = f"summarize_agent[feed_{task['feed_id']}]"
    async with _AGENT_SEMAPHORE:
        started = time.monotonic()
        raw = _read_json(Path(task["raw_path"]))
        stories = raw.get("stories", [])
        feed_name = raw.get("feed", {}).get("name") or task["feed_name"]
        max_body = int(SUMMARIZE_CFG.get("max_body_chars", 1500))

        articles = "\n\n".join(
            f"[{i}] 标题：{s.get('title') or '(无标题)'}\n"
            f"正文：{_html_to_text(s.get('body'))[:max_body] or '(无正文)'}"
            for i, s in enumerate(stories)
        )

        errors, by_id, method = [], {}, "json"
        inputs = {"feed": feed_name, "count": len(stories), "articles": articles}
        config = {"run_name": step_name, "tags": ["rss-brief", "summarize"],
                  "metadata": {"feed_id": task["feed_id"]}}
        try:
            try:
                out = await _chain("summarize_system", "summarize_user").ainvoke(inputs, config=config)
                parsed = _parse_json(out, list)
            except ValueError:  # 含 JSONDecodeError：模型输出不是合法 JSON
                method = "structured"
                parsed = await _summarize_structured(
                    inputs, {**config, "run_name": step_name + ".structured"})
            for pos, item in enumerate(parsed):
                if not isinstance(item, dict):
                    continue
                idx = item.get("id", pos)
                by_id[int(idx) if str(idx).isdigit() else pos] = item
        except Exception as e:
            errors.append(_err(step_name, e))

        items, missing = [], 0
        for i, s in enumerate(stories):
            got = by_id.get(i)
            if got and str(got.get("summary", "")).strip():
                category = got.get("category") if got.get("category") in CATEGORIES else "其它"
                title = str(got.get("title") or s.get("title") or "(无标题)").strip()
                summary = " ".join(str(got["summary"]).split())
            else:
                missing += 1
                category, title, summary = "其它", s.get("title") or "(无标题)", "(摘要生成失败)"
            items.append({
                "title": title,
                "category": category,
                "link": s.get("permalink") or "",
                "time": _local_hhmm(s.get("published")),
                "feed": s.get("feed_name") or feed_name,
                "summary": summary,
            })
        if missing and not errors:
            errors.append({"step": step_name, "error": f"{missing} 篇文章缺少摘要"})

        path = Path(task["run_dir"]) / f"feed_{task['feed_id']}_summary.json"
        _write_json(path, items)

        status = "ok" if not missing else ("partial" if missing < len(items) else "failed")
        return {
            "summary_files": [{"feed_id": task["feed_id"], "path": str(path), "count": len(items)}],
            "errors": errors,
            "steps": [_step(step_name, started, status, stories=len(items),
                            missing=missing, method=method, file=str(path))],
        }


# ── 步骤 3：合并 Agent ──────────────────────────────────────────────────

def _numbered(items: list[str]) -> list[str]:
    items = [i for i in items if str(i).strip()]
    return [f"# {_wiki_text(i)}" for i in items] or ["暂无。"]


def _table(articles: list[dict]) -> list[str]:
    if not articles:
        return ["暂无文章。"]
    lines = ['{| class="wikitable sortable"', "! 时间 !! 标题 !! 来源 !! 摘要"]
    for a in articles:
        lines += ["|-", f"| {a['time']} || {_wiki_link(a.get('link'), a['title'])}"
                        f" || {_wiki_text(a['feed'])} || {_wiki_text(a['summary'])}"]
    lines.append("|}")
    return lines


def _render_brief(date: str, groups: dict, analysis: dict, generated: str) -> str:
    total = sum(len(v) for v in groups.values())
    a = analysis
    sentiment = a.get("sentiment") or "中性"
    lines = [
        "== 今日主要话题 ==",
        _wiki_text(a.get("topics")),
        "",
        "== 财经动态 ==",
        "=== 市场情绪 ===",
        f"{_wiki_text(sentiment)} — {_wiki_text(a.get('sentiment_drivers') or '暂无')}"
        if groups["财经"] else "暂无财经文章。",
        "",
        "=== 主要主线 ===",
        *_numbered(a.get("finance_threads") or []),
        "",
        "=== 风险与机会 ===",
        *([f"* '''风险：'''{_wiki_text(r)}" for r in a.get("risks") or [] if str(r).strip()]
          or ["* '''风险：'''暂无"]),
        *([f"* '''机会：'''{_wiki_text(o)}" for o in a.get("opportunities") or [] if str(o).strip()]
          or ["* '''机会：'''暂无"]),
        "",
        "=== 文章列表 ===",
        *_table(groups["财经"]),
        "",
        "== 技术热点 ==",
        "=== 核心议题 ===",
        *_numbered(a.get("tech_topics") or []),
        "",
        "=== 文章列表 ===",
        *_table(groups["技术"]),
        "",
        "== 其它内容 ==",
        *_table(groups["其它"]),
        "",
        "----",
        f"''生成：{generated} | 总数：{total}篇"
        f"（财经{len(groups['财经'])}/技术{len(groups['技术'])}/其它{len(groups['其它'])}）''",
    ]
    return "\n".join(lines) + "\n"


async def merge_agent(state: BriefState) -> dict:
    started = time.monotonic()
    run_dir = Path(state["run_dir"])
    date = state["date"]

    articles = []
    for path in sorted(run_dir.glob("*_summary.json")):
        articles.extend(_read_json(path))

    groups = {c: [] for c in CATEGORIES}
    for a in articles:
        groups[a.get("category") if a.get("category") in CATEGORIES else "其它"].append(a)
    for items in groups.values():
        items.sort(key=lambda a: a.get("time") or "", reverse=True)
    total = len(articles)

    errors, analysis = [], {}
    if total == 0:
        topics, brief = EMPTY_TEXT, EMPTY_TEXT + "\n"
    else:
        def digest(items):
            return "\n".join(f"- {a['title']}（{a['feed']}）：{a['summary']}" for a in items) or "（无）"
        try:
            out = await _chain("analyze_system", "analyze_user").ainvoke(
                {"date": date, "total": total, "finance": digest(groups["财经"]),
                 "tech": digest(groups["技术"]), "other": digest(groups["其它"])},
                config={"run_name": "merge_agent.analyze", "tags": ["rss-brief", "merge"]},
            )
            analysis = _parse_json(out, dict)
        except Exception as e:  # 分析失败不阻断晨报，只保留文章列表
            errors.append(_err("merge_agent", e))
        topics = " ".join(str(analysis.get("topics") or "").split()) or (
            f"今日共 {total} 篇文章：财经 {len(groups['财经'])} 篇，"
            f"技术 {len(groups['技术'])} 篇，其它 {len(groups['其它'])} 篇。")
        analysis["topics"] = topics
        brief = _render_brief(date, groups, analysis, _now().strftime("%Y-%m-%d %H:%M"))

    brief_path = run_dir / "final_brief.wiki"
    topics_path = run_dir / "main_topics.txt"
    brief_path.write_text(brief, encoding="utf-8")
    topics_path.write_text(topics + "\n", encoding="utf-8")

    stats = {"total": total, **{c: len(groups[c]) for c in CATEGORIES}}
    return {
        "stats": stats,
        "analysis": analysis,
        "main_topics": topics,
        "final_brief_path": str(brief_path),
        "main_topics_path": str(topics_path),
        "errors": errors,
        "steps": [_step("merge_agent", started, "partial" if errors else "ok",
                        **stats, files=[str(brief_path), str(topics_path)])],
    }


# ── 步骤 4：保存到 MediaWiki（纯代码） ──────────────────────────────────

def _skip_reason(state: BriefState, option: str) -> Optional[str]:
    if not state.get("options", {}).get(option, True):
        return "disabled by request"
    if any(s["step"] == "fetch_stories" and s["status"] == "failed" for s in state.get("steps", [])):
        return "fetch_stories failed"
    return None


async def publish_wiki(state: BriefState) -> dict:
    started = time.monotonic()
    date = state["date"]
    title = WIKI_CFG.get("title", "Generated/RSS-Brief/{date}").format(date=date)
    if reason := _skip_reason(state, "publish_wiki"):
        return {"wiki_title": title,
                "steps": [_step("publish_wiki", started, "skipped", reason=reason)]}

    text = Path(state["final_brief_path"]).read_text(encoding="utf-8")
    summary = WIKI_CFG.get("summary", "每日 RSS 晨报 — {date}").format(date=date)
    try:
        result = json.loads(await asyncio.to_thread(
            wiki_page_edit, title=title, text=text, summary=summary))
        if result.get("result") != "Success":
            raise RuntimeError(f"MediaWiki edit failed: {result}")
    except Exception as e:
        return {"wiki_title": title, "errors": [_err("publish_wiki", e)],
                "steps": [_step("publish_wiki", started, "failed", title=title)]}

    flag = Path(state["run_dir"]) / "mediawiki_success.flag"
    flag.write_text(_now().isoformat() + "\n", encoding="utf-8")
    return {
        "wiki_title": title,
        "wiki_result": result,
        "steps": [_step("publish_wiki", started, "ok", title=title,
                        newrevid=result.get("newrevid"), nochange="nochange" in result,
                        flag=str(flag))],
    }


# ── 步骤 5：推送 Gotify（纯代码） ───────────────────────────────────────

async def notify(state: BriefState) -> dict:
    started = time.monotonic()
    if reason := _skip_reason(state, "push_notification"):
        return {"steps": [_step("notify", started, "skipped", reason=reason)]}

    title = NOTIFY_CFG.get("title", "RSS 晨报 — {date}").format(date=state["date"])
    message = Path(state["main_topics_path"]).read_text(encoding="utf-8").strip()
    max_chars = int(NOTIFY_CFG.get("max_chars", 200))
    if len(message) > max_chars:  # 自行截断并加省略号，避免被 mcp_gotify 硬截断
        message = message[:max_chars - 1].rstrip("，、；, ") + "…"
    result = await asyncio.to_thread(push_notification, title, message, NOTIFY_CFG.get("priority"))
    if result.startswith("❌"):
        return {"notify_result": result, "errors": [{"step": "notify", "error": result}],
                "steps": [_step("notify", started, "failed", title=title, result=result)]}

    flag = Path(state["run_dir"]) / "notification_sent.flag"
    flag.write_text(_now().isoformat() + "\n", encoding="utf-8")
    return {"notify_result": result,
            "steps": [_step("notify", started, "ok", title=title, result=result, flag=str(flag))]}


# ── 构建图 ──────────────────────────────────────────────────────────────

def build_graph():
    g = StateGraph(BriefState)
    g.add_node("fetch_stories", fetch_stories)
    g.add_node("summarize_agent", summarize_agent)
    g.add_node("merge_agent", merge_agent)
    g.add_node("publish_wiki", publish_wiki)
    g.add_node("notify", notify)

    g.add_edge(START, "fetch_stories")
    g.add_conditional_edges("fetch_stories", dispatch_summarizers, ["summarize_agent", "merge_agent"])
    g.add_edge("summarize_agent", "merge_agent")
    g.add_edge("merge_agent", "publish_wiki")
    g.add_edge("publish_wiki", "notify")
    g.add_edge("notify", END)
    return g.compile()


GRAPH = build_graph()
_RUN_LOCK = asyncio.Lock()


def is_running() -> bool:
    return _RUN_LOCK.locked()


async def run_rss_brief(publish_wiki: bool = True, push_notification: bool = True,
                        hours: Optional[int] = None) -> dict:
    """执行一次 RSS 晨报工作流，返回结果与过程数据。同一时间只允许一个实例运行。"""
    global _AGENT_SEMAPHORE
    async with _RUN_LOCK:
        _AGENT_SEMAPHORE = asyncio.Semaphore(max(1, int(SUMMARIZE_CFG.get("max_agents", 4))))
        now = _now()
        run_id = now.strftime("%Y-%m-%d %H:%M:%S")
        run_dir = OUTPUT_DIR / run_id
        initial: BriefState = {
            "run_id": run_id,
            "run_dir": str(run_dir),
            "date": now.strftime("%Y-%m-%d"),
            "options": {"publish_wiki": publish_wiki, "push_notification": push_notification,
                        "hours": hours},
            "summary_files": [], "steps": [], "errors": [],
        }

        tracing = bool(LANGSMITH_CFG.get("enabled")) and bool(os.environ.get("LANGSMITH_API_KEY"))
        started = time.monotonic()
        with tracing_context(enabled=tracing,
                             project_name=LANGSMITH_CFG.get("project", "rss-brief"),
                             tags=["rss-brief"], metadata={"run_id": run_id}):
            try:
                final = await GRAPH.ainvoke(
                    initial, config={"run_name": "rss-brief", "recursion_limit": 50})
            except Exception as e:
                return {
                    "status": "failed",
                    "run_id": run_id,
                    "run_dir": str(run_dir),
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "error": f"{type(e).__name__}: {e}",
                }

        steps = final.get("steps", [])
        failed_core = any(s["step"] in ("fetch_stories", "merge_agent") and s["status"] == "failed"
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
            "analysis": final.get("analysis", {}),
            "wiki": {
                "title": final.get("wiki_title"),
                "published": (run_dir / "mediawiki_success.flag").exists(),
                "result": final.get("wiki_result"),
            },
            "notification": {
                "sent": (run_dir / "notification_sent.flag").exists(),
                "result": final.get("notify_result"),
            },
            "steps": steps,
            "errors": final.get("errors", []),
            "files": files,
        }
