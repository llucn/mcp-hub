#!/usr/bin/env python3
"""
Upload Memory Workflow（LangGraph + LangChain + LangSmith 多步工作流）

把 agents_root 下所有 Octop agent 的 SQLite 记忆导出到 MediaWiki：
  1. discover_agents      纯代码：扫描 agent 目录，读取 .octop/memory.sqlite，
                          写 agent_{id}_memory.json
  2. upload_agent         每个 agent 启动一个上传 Agent（LangGraph Send 并行），
                          用 LangChain Document 承载 wikitext，调用
                          mcp_mediawiki.wiki_page_edit 上传该 agent 的索引页、
                          Atoms 页和实体页，写 agent_{id}_upload.json
  3. publish_global_index 纯代码：上传全局索引页 Octop Memory
  4. notify               纯代码：推送 Gotify，汇总 agent 数量与上传页面数量

由 main.py 挂载为 POST /api/upload-memory。
"""
import asyncio
import json
import operator
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Optional, TypedDict
from zoneinfo import ZoneInfo

import yaml
from langchain_core.documents import Document
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from langsmith import tracing_context

from mcp_gotify import push_notification
from mcp_mediawiki import wiki_page_edit

_BASE_DIR = Path(__file__).resolve().parent


# ── 配置 ────────────────────────────────────────────────────────────────

def _load_yaml(name: str) -> dict:
    with open(_BASE_DIR / "config" / name, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


_WORKFLOW_CONFIG = _load_yaml("workflow.yml")
WF_CONFIG = _WORKFLOW_CONFIG.get("upload_memory", {}) or {}

OUTPUT_DIR = Path(WF_CONFIG.get("output_dir", "/tmp/upload-memory"))
TZ = ZoneInfo(WF_CONFIG.get("timezone", "Asia/Shanghai"))
# 兼容把 agents_root 写在 workflow.yml 顶层的情况
AGENTS_ROOT = Path(
    WF_CONFIG.get("agents_root")
    or _WORKFLOW_CONFIG.get("agents_root")
    or "/home/lu/data/agents"
)
UPLOAD_CFG = WF_CONFIG.get("upload", {}) or {}
LANGSMITH_CFG = WF_CONFIG.get("langsmith", {}) or {}
WIKI_CFG = WF_CONFIG.get("wiki", {}) or {}
NOTIFY_CFG = WF_CONFIG.get("notify", {}) or {}

PAGE_PREFIX = str(WIKI_CFG.get("page_prefix", "Octop Memory")).strip("/") or "Octop Memory"


# ── 工具函数 ────────────────────────────────────────────────────────────

def _write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _now() -> datetime:
    return datetime.now(TZ)


def _step(step_name: str, started: float, status: str = "ok", **details) -> dict:
    return {
        "step": step_name,
        "status": status,
        "duration_ms": int((time.monotonic() - started) * 1000),
        **details,
    }


def _err(step: str, e: Exception, **extra) -> dict:
    return {"step": step, **extra, "error": f"{type(e).__name__}: {e}"}


def _safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(name))


# ── SQLite 读取 ─────────────────────────────────────────────────────────

def detect_prefix(cur: sqlite3.Cursor) -> Optional[str]:
    """自动识别 agent 表前缀（通过 agent_%_atoms 表名）。"""
    cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'agent_%_atoms'")
    rows = cur.fetchall()
    if not rows:
        return None
    # 取最短前缀，避开 FTS 影子表
    name = min(r[0] for r in rows)
    return name[: name.rfind("_atoms") + 1]


def load_agent_data(db_path: Path, agent_id: Optional[str] = None) -> Optional[dict]:
    """读取一个 agent 的 atoms / entities / entity_pages；无有效表时返回 None。"""
    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        pfx = detect_prefix(cur)
        if pfx is None:
            return None

        cur.execute(f"""
            SELECT id, assertion, verbatim_quote, confidence, importance,
                   occurred_at, created_at, superseded_by, deprecated_at
            FROM {pfx}atoms
            ORDER BY created_at DESC
        """)
        atoms = [dict(r) for r in cur.fetchall()]

        cur.execute(f"""
            SELECT id, entity_type, canonical_name
            FROM {pfx}entities
            ORDER BY canonical_name
        """)
        entities = [dict(r) for r in cur.fetchall()]

        cur.execute(f"""
            SELECT ep.id, ep.entity_id, ep.headline, ep.topics,
                   ep.summary_markdown, ep.updated_at,
                   e.canonical_name, e.entity_type
            FROM {pfx}entity_pages ep
            JOIN {pfx}entities e ON e.id = ep.entity_id
            ORDER BY e.canonical_name
        """)
        entity_pages = [dict(r) for r in cur.fetchall()]
        return {"atoms": atoms, "entities": entities, "entity_pages": entity_pages}
    finally:
        conn.close()


# ── Agent 显示名 ────────────────────────────────────────────────────────

def agent_display_name(agent_dir: Path, agent_id: str) -> str:
    """优先取 SOUL.md（其次 USER.md）中的重要名称，回退到 agent_id。"""
    for fname in ("SOUL.md", "USER.md"):
        p = agent_dir / fname
        if not p.exists():
            continue
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue

        idx = 0
        # 跳过 YAML frontmatter，避免把 "---" 当成名称
        if lines and lines[0].strip() == "---":
            end = next((i for i in range(1, len(lines))
                        if lines[i].strip() == "---"), None)
            if end is not None:
                try:
                    meta = yaml.safe_load("\n".join(lines[1:end])) or {}
                    if isinstance(meta, dict) and str(meta.get("name") or "").strip():
                        return str(meta["name"]).strip()
                except yaml.YAMLError:
                    pass
                idx = end + 1

        for line in lines[idx:]:
            first = line.strip()
            if not first:
                continue
            m = re.search(r"\*\*([^*]+)\*\*", first)
            if m:
                return m.group(1).strip()
            if first.startswith("#"):
                name = first.lstrip("# ").strip()
                name = re.sub(r"\s*·\s*SOUL\s*$", "", name)
                if name:
                    return name
            break
    return agent_id


# ── Wikitext 生成 ───────────────────────────────────────────────────────

_WIKI_ENTITIES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", "[": "&#91;",
                  "]": "&#93;", "{": "&#123;", "}": "&#125;",
                  "|": "&#124;", "'": "&#39;", "~": "&#126;",
                  "=": "&#61;"}


def _wiki_text(text: Any) -> str:
    """转义为单行 Wiki 纯文本，避免 | [ ] { } 等破坏表格与链接结构。"""
    text = " ".join(str(text or "").split())
    return "".join(_WIKI_ENTITIES.get(ch, ch) for ch in text)


def safe_title(name: str) -> str:
    """清理 MediaWiki 页面标题中不允许的字符。"""
    name = re.sub(r"[#<>\[\]{|}]", "", str(name or ""))
    name = name.replace("/", "·")
    return name.strip()


def md_to_wiki(text: str) -> str:
    """轻量 Markdown → Wikitext 转换，用于实体摘要。"""
    lines = []
    for line in (text or "").splitlines():
        line = re.sub(r"^### (.+)", r"==== \1 ====", line)
        line = re.sub(r"^## (.+)", r"=== \1 ===", line)
        line = re.sub(r"^# (.+)", r"== \1 ==", line)
        line = re.sub(r"\*\*(.+?)\*\*", r"'''\1'''", line)
        line = re.sub(r"\*(.+?)\*", r"''\1''", line)
        line = re.sub(r"`(.+?)`", r"<code>\1</code>", line)
        lines.append(line)
    return "\n".join(lines)


def _parse_topics(raw: Any) -> list[str]:
    try:
        topics = json.loads(raw) if raw else []
    except (TypeError, json.JSONDecodeError):
        topics = []
    if not isinstance(topics, list):
        return []
    return [str(t) for t in topics if str(t).strip()]


def _latest_created(atoms: list[dict]) -> str:
    values = [a.get("created_at") for a in atoms if a.get("created_at")]
    return max(values)[:10] if values else "—"


def build_atoms_page(agent_name: str, atoms: list[dict]) -> str:
    active = [a for a in atoms if not a.get("deprecated_at")]
    deprecated = [a for a in atoms if a.get("deprecated_at")]
    base = f"{PAGE_PREFIX}/{safe_title(agent_name)}"

    lines = [
        f"== {_wiki_text(agent_name)} — Memory Atoms ==",
        f"''Total: {len(atoms)} ({len(active)} active, {len(deprecated)} deprecated)''",
        "",
        "=== Active ===",
        '{| class="wikitable sortable" style="width:100%"',
        "! Assertion !! Confidence !! Importance !! Occurred !! ID",
    ]
    for a in active:
        occ = (a.get("occurred_at") or "")[:19].replace("T", " ")
        aid = str(a.get("id") or "")[:8]
        lines += [
            "|-",
            f'| {_wiki_text(a.get("assertion"))} || {_wiki_text(a.get("confidence"))}'
            f' || {_wiki_text(a.get("importance"))} || {_wiki_text(occ)}'
            f' || <code>{_wiki_text(aid)}</code>',
        ]
    lines.append("|}")

    if deprecated:
        lines += [
            "",
            "=== Deprecated ===",
            '{| class="wikitable" style="width:100%"',
            "! Assertion !! Deprecated at",
        ]
        for a in deprecated:
            dep = (a.get("deprecated_at") or "")[:19].replace("T", " ")
            lines += [
                "|-",
                f'| <s>{_wiki_text(a.get("assertion"))}</s> || {_wiki_text(dep)}',
            ]
        lines.append("|}")

    lines += ["", f"[[{base}|← Back to {_wiki_text(agent_name)}]]"]
    return "\n".join(lines)


def build_entity_page(agent_name: str, ep: dict) -> str:
    topics = _parse_topics(ep.get("topics"))
    updated = (ep.get("updated_at") or "")[:19].replace("T", " ")
    summary = ep.get("summary_markdown") or "_No summary available._"
    base = f"{PAGE_PREFIX}/{safe_title(agent_name)}"

    lines = [
        f"== {_wiki_text(ep.get('canonical_name'))} ==",
        f"'''Type:''' {_wiki_text(ep.get('entity_type'))}",
        "",
    ]
    if topics:
        lines += [f"'''Topics:''' {', '.join(_wiki_text(t) for t in topics)}", ""]
    lines += [
        md_to_wiki(summary),
        "",
        f"''Last updated: {_wiki_text(updated)}''",
        "",
        f"[[{base}|← Back to {_wiki_text(agent_name)}]]",
    ]
    return "\n".join(lines)


def build_agent_index(agent_name: str, data: dict) -> str:
    atoms = data.get("atoms") or []
    entity_pages = data.get("entity_pages") or []
    active_atoms = [a for a in atoms if not a.get("deprecated_at")]
    base = f"{PAGE_PREFIX}/{safe_title(agent_name)}"

    lines = [
        f"== {_wiki_text(agent_name)} ==",
        "",
        f"* '''Atoms:''' {len(active_atoms)} active / {len(atoms)} total"
        f"  → [[{base}/Atoms]]",
        f"* '''Entities:''' {len(entity_pages)}",
        "",
        "=== Entities ===",
        '{| class="wikitable"',
        "! Entity !! Type !! Summary",
    ]
    for ep in entity_pages:
        name = ep.get("canonical_name") or ""
        page = f"{base}/{safe_title(name)}"
        lines += [
            "|-",
            f'| [[{page}|{_wiki_text(name)}]] || {_wiki_text(ep.get("entity_type"))}'
            f' || {_wiki_text(ep.get("headline") or "")}',
        ]
    lines += [
        "|}",
        "",
        "=== Recent Atoms ===",
        '{| class="wikitable" style="width:100%"',
        "! Assertion !! Confidence !! Occurred",
    ]
    for a in active_atoms[:10]:
        occ = (a.get("occurred_at") or "")[:19].replace("T", " ")
        lines += [
            "|-",
            f'| {_wiki_text(a.get("assertion"))} || {_wiki_text(a.get("confidence"))}'
            f' || {_wiki_text(occ)}',
        ]
    lines += [
        "|}",
        "",
        f"[[{PAGE_PREFIX}|← Back to {_wiki_text(PAGE_PREFIX)}]]",
    ]
    return "\n".join(lines)


def build_global_index(agent_summaries: list[dict]) -> str:
    lines = [
        f"== {_wiki_text(PAGE_PREFIX)} ==",
        "",
        "All agent memories exported from Octop SQLite databases.",
        "",
        '{| class="wikitable sortable"',
        "! Agent !! Atoms !! Entities !! Last Updated",
    ]
    for s in sorted(agent_summaries, key=lambda x: x.get("name") or ""):
        page = f"{PAGE_PREFIX}/{safe_title(s.get('name'))}"
        lines += [
            "|-",
            f'| [[{page}|{_wiki_text(s.get("name"))}]] || {int(s.get("atoms") or 0)}'
            f' || {int(s.get("entities") or 0)} || {_wiki_text(s.get("updated") or "—")}',
        ]
    lines += ["|}", ""]
    return "\n".join(lines)


def build_agent_pages(agent_name: str, data: dict) -> list[Document]:
    """生成一个 agent 的全部 MediaWiki 页面（LangChain Document）。"""
    base = f"{PAGE_PREFIX}/{safe_title(agent_name)}"
    pages = [
        Document(page_content=build_agent_index(agent_name, data),
                 metadata={"title": base}),
        Document(page_content=build_atoms_page(agent_name, data.get("atoms") or []),
                 metadata={"title": f"{base}/Atoms"}),
    ]
    seen = {d.metadata["title"] for d in pages}
    for ep in data.get("entity_pages") or []:
        title = f"{base}/{safe_title(ep.get('canonical_name') or '')}"
        if title in seen:  # 清理后标题冲突时只保留第一页
            continue
        seen.add(title)
        pages.append(Document(page_content=build_entity_page(agent_name, ep),
                              metadata={"title": title}))
    return pages


# ── State ───────────────────────────────────────────────────────────────

class UploadMemoryState(TypedDict, total=False):
    run_id: str
    run_dir: str
    date: str
    options: dict
    agents: list[dict]                                  # 已发现的 agent 摘要
    upload_files: Annotated[list[dict], operator.add]   # 各上传 Agent 并行追加
    steps: Annotated[list[dict], operator.add]
    errors: Annotated[list[dict], operator.add]
    wiki_title: str
    wiki_result: dict
    global_attempted: bool
    global_uploaded: bool
    notify_result: str


class UploadTask(TypedDict):
    run_dir: str
    agent_id: str
    name: str
    memory_path: str
    date: str
    publish_wiki: bool


# ── 步骤 1：发现 agent 并读取记忆（纯代码） ──────────────────────────────

async def discover_agents(state: UploadMemoryState) -> dict:
    started = time.monotonic()
    run_dir = Path(state["run_dir"])
    run_dir.mkdir(parents=True, exist_ok=True)

    only_agent = (state.get("options") or {}).get("agent_id")
    if not AGENTS_ROOT.exists():
        e = FileNotFoundError(f"agents_root 不存在: {AGENTS_ROOT}")
        return {
            "agents": [],
            "errors": [_err("discover_agents", e)],
            "steps": [_step("discover_agents", started, "failed",
                            agents_root=str(AGENTS_ROOT))],
        }

    agents, errors = [], []
    for entry in sorted(AGENTS_ROOT.iterdir()):
        if not entry.is_dir():
            continue
        if only_agent and entry.name != only_agent:
            continue
        db_path = entry / ".octop" / "memory.sqlite"
        if not db_path.exists():
            continue
        try:
            display_name = agent_display_name(entry, entry.name)
            data = await asyncio.to_thread(load_agent_data, db_path)
            if data is None:
                errors.append({"step": "discover_agents", "agent_id": entry.name,
                               "error": "No recognizable tables found"})
                continue
            path = run_dir / f"agent_{_safe_filename(entry.name)}_memory.json"
            _write_json(path, {
                "agent_id": entry.name,
                "name": display_name,
                "db_path": str(db_path),
                "loaded_at": _now().isoformat(),
                **data,
            })
            agents.append({
                "agent_id": entry.name,
                "name": display_name,
                "path": str(path),
                "atoms": len(data["atoms"]),
                "active_atoms": sum(1 for a in data["atoms"]
                                    if not a.get("deprecated_at")),
                "entities": len(data["entity_pages"]),
            })
        except Exception as e:
            errors.append(_err("discover_agents", e, agent_id=entry.name))

    if not agents and not errors:
        errors.append({"step": "discover_agents",
                       "error": f"未找到包含 .octop/memory.sqlite 的 agent: {AGENTS_ROOT}"})

    status = "ok" if not errors else ("partial" if agents else "failed")
    return {
        "agents": agents,
        "errors": errors,
        "steps": [_step("discover_agents", started, status,
                        agents_root=str(AGENTS_ROOT),
                        agents=len(agents),
                        skipped=[e.get("agent_id") for e in errors
                                 if e.get("agent_id")])],
    }


def dispatch_uploaders(state: UploadMemoryState):
    """为每个 agent 启动一个上传 Agent。"""
    agents = state.get("agents") or []
    if not agents:
        return "publish_global_index"
    options = state.get("options") or {}
    return [
        Send("upload_agent", UploadTask(
            run_dir=state["run_dir"],
            agent_id=a["agent_id"],
            name=a["name"],
            memory_path=a["path"],
            date=state.get("date") or _now().strftime("%Y-%m-%d"),
            publish_wiki=bool(options.get("publish_wiki", True)),
        ))
        for a in agents
    ]


# ── 步骤 2：上传单个 agent 的页面（每个 agent 一个实例） ─────────────────

_WIKI_LOCK: Optional[asyncio.Lock] = None
_AGENT_SEMAPHORE: Optional[asyncio.Semaphore] = None


def _skip_reason(state: UploadMemoryState, option: str) -> Optional[str]:
    options = state.get("options") or {}
    steps = state.get("steps") or []
    if option == "publish_wiki":
        if not options.get("publish_wiki", True):
            return "disabled by request"
        if any(s["step"] == "discover_agents" and s["status"] == "failed"
               for s in steps):
            return "discover_agents failed"
        return None
    if option == "push_notification":
        if not options.get("publish_wiki", True):
            return "publish_wiki disabled"
        if not options.get("push_notification", True):
            return "disabled by request"
        if any(s["step"] == "discover_agents" and s["status"] == "failed"
               for s in steps):
            return "discover_agents failed"
    return None


async def _edit_page(title: str, text: str, summary: str) -> dict:
    lock = _WIKI_LOCK or asyncio.Lock()
    async with lock:
        raw = await asyncio.to_thread(
            wiki_page_edit, title=title, text=text, summary=summary)
    result = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(result, dict) or result.get("result") != "Success":
        raise RuntimeError(f"MediaWiki edit failed for '{title}': {result}")
    return result


async def upload_agent(task: UploadTask) -> dict:
    step_name = f"upload_agent[{task['agent_id']}]"
    started = time.monotonic()
    sem = _AGENT_SEMAPHORE or asyncio.Semaphore(1)
    async with sem:
        mem = _read_json(Path(task["memory_path"]))
        name = mem.get("name") or task["name"]
        data = {
            "atoms": mem.get("atoms") or [],
            "entities": mem.get("entities") or [],
            "entity_pages": mem.get("entity_pages") or [],
        }
        pages = build_agent_pages(name, data)
        publish = bool(task.get("publish_wiki", True))

        summary = WIKI_CFG.get(
            "summary", "Bot: upload Octop agent memory {date}").format(
            date=task.get("date", ""))

        errors, uploaded, failed = [], 0, 0
        page_titles = [d.metadata["title"] for d in pages]
        for doc in pages:
            title = doc.metadata["title"]
            if not publish:
                continue
            try:
                await _edit_page(title, doc.page_content, summary)
                uploaded += 1
            except Exception as e:
                failed += 1
                errors.append(_err(step_name, e, title=title))

        active_atoms = [a for a in data["atoms"] if not a.get("deprecated_at")]
        entry = {
            "agent_id": task["agent_id"],
            "name": name,
            "path": task["memory_path"],
            "atoms": len(active_atoms),
            "entities": len(data["entity_pages"]),
            "updated": _latest_created(data["atoms"]),
            "pages": len(pages),
            "uploaded": uploaded,
            "failed": failed,
            "page_titles": page_titles,
        }
        result_path = Path(task["run_dir"]) / (
            f"agent_{_safe_filename(task['agent_id'])}_upload.json")
        _write_json(result_path, {
            "generated_at": _now().isoformat(),
            **entry,
        })

        if not publish:
            status = "skipped"
        elif failed == 0:
            status = "ok"
        elif uploaded:
            status = "partial"
        else:
            status = "failed"
        return {
            "upload_files": [entry],
            "errors": errors,
            "steps": [_step(step_name, started, status,
                            agent_id=task["agent_id"], name=name,
                            pages=len(pages), uploaded=uploaded,
                            failed=failed, file=str(result_path))],
        }


# ── 步骤 3：上传全局索引（纯代码） ──────────────────────────────────────

async def publish_global_index(state: UploadMemoryState) -> dict:
    started = time.monotonic()
    date = state["date"]
    if reason := _skip_reason(state, "publish_wiki"):
        return {
            "wiki_title": PAGE_PREFIX,
            "global_attempted": False,
            "global_uploaded": False,
            "steps": [_step("publish_global_index", started, "skipped",
                            reason=reason)],
        }

    summaries = [
        {"name": f.get("name"), "atoms": f.get("atoms", 0),
         "entities": f.get("entities", 0), "updated": f.get("updated", "—")}
        for f in (state.get("upload_files") or [])
        if int(f.get("uploaded") or 0) > 0
    ]
    if not summaries:
        return {
            "wiki_title": PAGE_PREFIX,
            "global_attempted": False,
            "global_uploaded": False,
            "steps": [_step("publish_global_index", started, "skipped",
                            reason="no agent pages uploaded")],
        }

    text = build_global_index(summaries)
    summary = WIKI_CFG.get(
        "summary", "Bot: upload Octop agent memory {date}").format(date=date)
    try:
        result = await _edit_page(PAGE_PREFIX, text, summary)
    except Exception as e:
        return {
            "wiki_title": PAGE_PREFIX,
            "global_attempted": True,
            "global_uploaded": False,
            "errors": [_err("publish_global_index", e)],
            "steps": [_step("publish_global_index", started, "failed",
                            title=PAGE_PREFIX)],
        }

    flag = Path(state["run_dir"]) / "wiki_published.flag"
    flag.write_text(_now().isoformat() + "\n", encoding="utf-8")
    return {
        "wiki_title": PAGE_PREFIX,
        "wiki_result": result,
        "global_attempted": True,
        "global_uploaded": True,
        "steps": [_step("publish_global_index", started, "ok",
                        title=PAGE_PREFIX, agents=len(summaries),
                        newrevid=result.get("newrevid"),
                        nochange="nochange" in result,
                        flag=str(flag))],
    }


# ── 步骤 4：推送 Gotify（纯代码） ───────────────────────────────────────

def _counts(state: UploadMemoryState) -> dict:
    files = state.get("upload_files") or []
    agents_total = len(state.get("agents") or [])
    agents_uploaded = sum(1 for f in files if int(f.get("uploaded") or 0) > 0)
    pages_agent_total = sum(int(f.get("pages") or 0) for f in files)
    pages_agent_uploaded = sum(int(f.get("uploaded") or 0) for f in files)
    pages_failed = sum(int(f.get("failed") or 0) for f in files)
    global_uploaded = bool(state.get("global_uploaded"))
    if state.get("global_attempted") and not global_uploaded:
        pages_failed += 1
    return {
        "agents": agents_uploaded,
        "agents_discovered": agents_total,
        "pages": pages_agent_total + (1 if agents_total else 0),
        "pages_uploaded": pages_agent_uploaded + (1 if global_uploaded else 0),
        "pages_failed": pages_failed,
    }


async def notify(state: UploadMemoryState) -> dict:
    started = time.monotonic()
    if reason := _skip_reason(state, "push_notification"):
        return {"steps": [_step("notify", started, "skipped", reason=reason)]}

    counts = _counts(state)
    title = NOTIFY_CFG.get(
        "title",
        "Octop memory uploaded {date}").format(
        date=state["date"])
    message = (f"已上传 {counts['agents']} 个 Agent 的记忆，"
               f"共 {counts['pages_uploaded']} 个页面到 MediaWiki。")
    if counts["pages_failed"]:
        message += f"（失败 {counts['pages_failed']} 个页面）"
    max_chars = int(NOTIFY_CFG.get("max_chars", 200))
    if len(message) > max_chars:
        message = message[:max_chars - 1].rstrip("，、；, ") + "…"
    result = await asyncio.to_thread(
        push_notification, title, message, NOTIFY_CFG.get("priority"))
    if result.startswith("❌"):
        return {
            "notify_result": result,
            "errors": [{"step": "notify", "error": result}],
            "steps": [_step("notify", started, "failed",
                            title=title, result=result)],
        }
    flag = Path(state["run_dir"]) / "notification_sent.flag"
    flag.write_text(_now().isoformat() + "\n", encoding="utf-8")
    return {
        "notify_result": result,
        "steps": [_step("notify", started, "ok", title=title,
                        message=message, result=result, flag=str(flag))],
    }


# ── 构建图 ──────────────────────────────────────────────────────────────

def build_graph():
    g = StateGraph(UploadMemoryState)
    g.add_node("discover_agents", discover_agents)
    g.add_node("upload_agent", upload_agent)
    g.add_node("publish_global_index", publish_global_index)
    g.add_node("notify", notify)

    g.add_edge(START, "discover_agents")
    g.add_conditional_edges(
        "discover_agents", dispatch_uploaders,
        ["upload_agent", "publish_global_index"])
    g.add_edge("upload_agent", "publish_global_index")
    g.add_edge("publish_global_index", "notify")
    g.add_edge("notify", END)
    return g.compile()


GRAPH = build_graph()
_RUN_LOCK = asyncio.Lock()


def is_running() -> bool:
    return _RUN_LOCK.locked()


async def run_upload_memory(publish_wiki: bool = True,
                            push_notification: bool = True,
                            agent_id: Optional[str] = None) -> dict:
    """执行一次 Octop 记忆上传工作流，返回结果与过程数据。同一时间只允许一个实例运行。"""
    global _WIKI_LOCK, _AGENT_SEMAPHORE
    async with _RUN_LOCK:
        _WIKI_LOCK = asyncio.Lock()
        _AGENT_SEMAPHORE = asyncio.Semaphore(
            max(1, int(UPLOAD_CFG.get("max_agents", 2))))
        options = {
            "publish_wiki": publish_wiki,
            "push_notification": push_notification,
            "agent_id": agent_id,
        }
        now = _now()
        run_id = now.strftime("%Y-%m-%d %H:%M:%S")
        run_dir = OUTPUT_DIR / run_id
        initial: UploadMemoryState = {
            "run_id": run_id,
            "run_dir": str(run_dir),
            "date": now.strftime("%Y-%m-%d"),
            "options": options,
            "upload_files": [],
            "steps": [],
            "errors": [],
        }

        tracing = bool(LANGSMITH_CFG.get("enabled")) and bool(
            os.environ.get("LANGSMITH_API_KEY"))
        started = time.monotonic()
        with tracing_context(enabled=tracing,
                             project_name=LANGSMITH_CFG.get("project", "upload-memory"),
                             tags=["upload-memory"], metadata={"run_id": run_id}):
            try:
                final = await GRAPH.ainvoke(
                    initial, config={"run_name": "upload-memory",
                                     "recursion_limit": 50})
            except Exception as e:
                return {
                    "status": "failed",
                    "run_id": run_id,
                    "run_dir": str(run_dir),
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "error": f"{type(e).__name__}: {e}",
                }

        steps = final.get("steps", [])
        failed_core = any(
            s["step"] == "discover_agents" and s["status"] == "failed"
            for s in steps)
        status = "failed" if failed_core else (
            "partial" if final.get("errors") else "success")
        stats = _counts(final)
        files = sorted(str(p) for p in run_dir.glob("*")) if run_dir.exists() else []
        return {
            "status": status,
            "run_id": run_id,
            "run_dir": str(run_dir),
            "date": final.get("date"),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "langsmith_tracing": tracing,
            "stats": stats,
            "agents": final.get("agents", []),
            "wiki": {
                "title": final.get("wiki_title"),
                "published": (run_dir / "wiki_published.flag").exists(),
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
