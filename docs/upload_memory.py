#!/usr/bin/env python3
"""
upload_memory.py — Export all Octop agent memories to MediaWiki.

Page structure:
  Octop Memory/                          → global index
  Octop Memory/<AgentName>/              → per-agent index
  Octop Memory/<AgentName>/Atoms         → all atoms as a table
  Octop Memory/<AgentName>/<EntityName>  → entity summary page

Usage:
  python3 upload_memory.py [--config /data/tools/upload_memory.yml]
                           [--agent <id>]   # limit to one agent
                           [--dry-run]       # print wikitext, don't upload
"""

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import timezone
from pathlib import Path

import requests
import yaml

# ─────────────────────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────────────────────

AGENTS_ROOT = Path("/data/.octop/agents")
CONFIG_DEFAULT = Path("/data/tools/upload_memory.yml")


def load_config(path: Path) -> dict:
    """Load YAML or KEY=VALUE config file."""
    text = path.read_text()
    # Try YAML first; fall back to dotenv-style KEY=VALUE
    try:
        cfg = yaml.safe_load(text)
        if isinstance(cfg, dict):
            return cfg
    except yaml.YAMLError:
        pass
    cfg = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            k, _, v = line.partition("=")
            cfg[k.strip()] = v.strip()
    return cfg


# ─────────────────────────────────────────────────────────────────────────────
# MediaWiki API client
# ─────────────────────────────────────────────────────────────────────────────

class MediaWikiClient:
    def __init__(self, url: str, username: str, password: str):
        self.api = url.rstrip("/") + "/api.php"
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "OctopMemoryUploader/1.0"
        self._login(username, password)

    def _login(self, username: str, password: str):
        # Step 1: get login token (action=login style, works without BotPasswords)
        r = self.session.get(self.api, params={
            "action": "query",
            "meta": "tokens",
            "type": "login",
            "format": "json",
        })
        r.raise_for_status()
        token = r.json()["query"]["tokens"]["logintoken"]

        # Step 2: action=login (legacy but widely compatible)
        r = self.session.post(self.api, data={
            "action": "login",
            "lgname": username,
            "lgpassword": password,
            "lgtoken": token,
            "format": "json",
        })
        r.raise_for_status()
        result = r.json()
        status = result.get("login", {}).get("result")
        if status != "Success":
            raise RuntimeError(f"MediaWiki login failed: {result}")
        print(f"  Logged in as {username}")

    def _csrf_token(self) -> str:
        r = self.session.get(self.api, params={
            "action": "query",
            "meta": "tokens",
            "format": "json",
        })
        r.raise_for_status()
        return r.json()["query"]["tokens"]["csrftoken"]

    def edit(self, title: str, content: str, summary: str = "Octop memory sync"):
        token = self._csrf_token()
        r = self.session.post(self.api, data={
            "action": "edit",
            "title": title,
            "text": content,
            "summary": summary,
            "bot": "1",
            "format": "json",
            "token": token,
        })
        r.raise_for_status()
        result = r.json()
        if result.get("edit", {}).get("result") != "Success":
            raise RuntimeError(f"Edit failed for '{title}': {result}")
        return result["edit"]


# ─────────────────────────────────────────────────────────────────────────────
# SQLite helpers
# ─────────────────────────────────────────────────────────────────────────────

def detect_prefix(cur: sqlite3.Cursor) -> str | None:
    """Auto-detect the agent table prefix by finding the atoms table."""
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'agent_%_atoms'")
    rows = cur.fetchall()
    if not rows:
        return None
    # Pick the shortest prefix (avoids FTS shadow tables)
    name = min(r[0] for r in rows)
    return name[: name.rfind("_atoms") + 1]  # e.g. "agent_devops_"


def load_agent_data(db_path: Path, agent_id: str) -> dict | None:
    """
    Returns dict with keys: atoms, entities, entity_pages
    or None if the DB has no recognizable tables.
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    pfx = detect_prefix(cur)

    if pfx is None:
        conn.close()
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

    conn.close()
    return {"atoms": atoms, "entities": entities, "entity_pages": entity_pages}


# ─────────────────────────────────────────────────────────────────────────────
# Agent display name
# ─────────────────────────────────────────────────────────────────────────────

def agent_display_name(agent_dir: Path, agent_id: str) -> str:
    """Read agent name from SOUL.md first line, fall back to agent_id."""
    for fname in ("SOUL.md", "USER.md"):
        p = agent_dir / fname
        if p.exists():
            first = p.read_text(encoding="utf-8").splitlines()[0].strip()
            # Extract name from "You are **Name**," or "# Name" patterns
            m = re.search(r"\*\*([^*]+)\*\*", first)
            if m:
                return m.group(1).strip()
            if first.startswith("#"):
                return first.lstrip("# ").strip()
    return agent_id


# ─────────────────────────────────────────────────────────────────────────────
# Wikitext generators
# ─────────────────────────────────────────────────────────────────────────────




def safe_title(name: str) -> str:
    """Remove/replace characters not allowed in MediaWiki page titles."""
    name = re.sub(r'[#<>\[\]{|}]', '', name)
    name = name.replace("/", "·")
    return name.strip()


def build_atoms_page(agent_name: str, atoms: list[dict]) -> str:
    """Wikitext for the Atoms sub-page."""
    active = [a for a in atoms if not a.get("deprecated_at")]
    deprecated = [a for a in atoms if a.get("deprecated_at")]

    lines = [
        f"== {agent_name} — Memory Atoms ==",
        f"''Total: {len(atoms)} ({len(active)} active, {len(deprecated)} deprecated)''",
        "",
        "=== Active ===",
        '{| class="wikitable sortable" style="width:100%"',
        "! Assertion !! Confidence !! Importance !! Occurred !! ID",
    ]
    for a in active:
        occ = (a["occurred_at"] or "")[:19].replace("T", " ")
        aid = a["id"][:8]
        lines += [
            "|-",
            f'| {a["assertion"]} || {a["confidence"]} || {a["importance"]} || {occ} || <code>{aid}</code>',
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
            dep = (a["deprecated_at"] or "")[:19].replace("T", " ")
            lines += ["|-", f'| <s>{a["assertion"]}</s> || {dep}']
        lines.append("|}")

    lines += ["", f"[[Octop Memory/{safe_title(agent_name)}|← Back to {agent_name}]]"]
    return "\n".join(lines)


def build_entity_page(agent_name: str, ep: dict) -> str:
    """Wikitext for one entity page."""
    topics = json.loads(ep["topics"]) if ep.get("topics") else []
    updated = (ep.get("updated_at") or "")[:19].replace("T", " ")
    summary = ep.get("summary_markdown") or "_No summary available._"

    # Convert basic markdown to wikitext
    summary = md_to_wiki(summary)

    lines = [
        f"== {ep['canonical_name']} ==",
        f"'''Type:''' {ep['entity_type']}",
        "",
    ]
    if topics:
        lines += [f"'''Topics:''' {', '.join(topics)}", ""]
    lines += [
        summary,
        "",
        f"''Last updated: {updated}''",
        "",
        f"[[Octop Memory/{safe_title(agent_name)}|← Back to {agent_name}]]",
    ]
    return "\n".join(lines)


def build_agent_index(agent_name: str, data: dict) -> str:
    """Wikitext for the per-agent index page."""
    atoms = data["atoms"]
    entity_pages = data["entity_pages"]
    active_atoms = [a for a in atoms if not a.get("deprecated_at")]
    base = f"Octop Memory/{safe_title(agent_name)}"

    lines = [
        f"== {agent_name} ==",
        "",
        f"* '''Atoms:''' {len(active_atoms)} active / {len(atoms)} total  → [[{base}/Atoms]]",
        f"* '''Entities:''' {len(entity_pages)}",
        "",
        "=== Entities ===",
        '{| class="wikitable"',
        "! Entity !! Type !! Summary",
    ]
    for ep in entity_pages:
        name = ep["canonical_name"]
        etype = ep["entity_type"]
        headline = ep.get("headline") or ""
        page = f"{base}/{safe_title(name)}"
        lines += [
            "|-",
            f'| [[{page}|{name}]] || {etype} || {headline}',
        ]
    lines += [
        "|}",
        "",
        "=== Recent Atoms ===",
        '{| class="wikitable" style="width:100%"',
        "! Assertion !! Confidence !! Occurred",
    ]
    for a in active_atoms[:10]:
        occ = (a["occurred_at"] or "")[:19].replace("T", " ")
        lines += ["|-", f'| {a["assertion"]} || {a["confidence"]} || {occ}']
    lines += [
        "|}",
        "",
        "[[Octop Memory|← Back to Octop Memory]]",
    ]
    return "\n".join(lines)


def build_global_index(agent_summaries: list[dict]) -> str:
    """Wikitext for the top-level Octop Memory index page."""
    lines = [
        "== Octop Memory ==",
        "",
        "All agent memories exported from Octop SQLite databases.",
        "",
        '{| class="wikitable sortable"',
        "! Agent !! Atoms !! Entities !! Last Updated",
    ]
    for s in sorted(agent_summaries, key=lambda x: x["name"]):
        page = f"Octop Memory/{safe_title(s['name'])}"
        lines += [
            "|-",
            f'| [[{page}|{s["name"]}]] || {s["atoms"]} || {s["entities"]} || {s["updated"]}',
        ]
    lines += ["|}", ""]
    return "\n".join(lines)


def md_to_wiki(text: str) -> str:
    """Very lightweight Markdown → Wikitext conversion for summaries."""
    lines = []
    for line in text.splitlines():
        # Headers
        line = re.sub(r'^### (.+)', r'==== \1 ====', line)
        line = re.sub(r'^## (.+)',  r'=== \1 ===',  line)
        line = re.sub(r'^# (.+)',   r'== \1 ==',    line)
        # Bold / italic
        line = re.sub(r'\*\*(.+?)\*\*', r"'''\1'''", line)
        line = re.sub(r'\*(.+?)\*',     r"''\1''",   line)
        # Inline code
        line = re.sub(r'`(.+?)`', r'<code>\1</code>', line)
        # Bullet lists (keep as-is; MediaWiki uses * too)
        lines.append(line)
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Upload Octop memories to MediaWiki")
    parser.add_argument("--config", default=str(CONFIG_DEFAULT), help="Path to config file")
    parser.add_argument("--agent", default=None, help="Only process this agent ID")
    parser.add_argument("--dry-run", action="store_true", help="Print wikitext without uploading")
    args = parser.parse_args()

    # Load config
    cfg = load_config(Path(args.config))
    wiki_url  = cfg.get("MEDIA_WIKI_URL", "").rstrip("/")
    wiki_user = cfg.get("MEDIA_WIKI_USERNAME", "")
    wiki_pass = cfg.get("MEDIA_WIKI_PASSWORD", "")

    if not all([wiki_url, wiki_user, wiki_pass]):
        print("ERROR: MEDIA_WIKI_URL, MEDIA_WIKI_USERNAME, MEDIA_WIKI_PASSWORD required in config")
        sys.exit(1)

    # Connect to wiki
    if not args.dry_run:
        print(f"Connecting to {wiki_url} ...")
        wiki = MediaWikiClient(wiki_url, wiki_user, wiki_pass)
    else:
        wiki = None
        print("[DRY RUN] No pages will be uploaded.\n")

    def upload(title: str, content: str):
        print(f"  → Uploading: {title}")
        if wiki:
            result = wiki.edit(title, content)
            status = result.get("result", "?")
            new = " (new)" if result.get("new") is not None else ""
            print(f"    {status}{new}")
        else:
            # Dry run: print first 5 lines
            preview = "\n    ".join(content.splitlines()[:5])
            print(f"    {preview}\n    ...")

    # Discover agents
    agent_ids = []
    if args.agent:
        agent_ids = [args.agent]
    else:
        for entry in sorted(AGENTS_ROOT.iterdir()):
            if entry.is_dir() and (entry / ".octop" / "memory.sqlite").exists():
                agent_ids.append(entry.name)

    agent_summaries = []

    for agent_id in agent_ids:
        db_path = AGENTS_ROOT / agent_id / ".octop" / "memory.sqlite"
        if not db_path.exists():
            print(f"[SKIP] {agent_id}: memory.sqlite not found")
            continue

        print(f"\nProcessing agent: {agent_id}")
        agent_dir = AGENTS_ROOT / agent_id
        display_name = agent_display_name(agent_dir, agent_id)
        print(f"  Display name: {display_name}")

        data = load_agent_data(db_path, agent_id)
        if data is None:
            print(f"  [SKIP] No recognizable tables found")
            continue

        atoms = data["atoms"]
        entity_pages = data["entity_pages"]
        active_atoms = [a for a in atoms if not a.get("deprecated_at")]
        updated = max(
            (a["created_at"] for a in atoms),
            default="—"
        )[:10]

        agent_summaries.append({
            "name": display_name,
            "atoms": len(active_atoms),
            "entities": len(entity_pages),
            "updated": updated,
        })

        base = f"Octop Memory/{safe_title(display_name)}"

        # 1. Per-agent index
        upload(base, build_agent_index(display_name, data))

        # 2. Atoms page
        upload(f"{base}/Atoms", build_atoms_page(display_name, atoms))

        # 3. Entity pages
        for ep in entity_pages:
            page_title = f"{base}/{safe_title(ep['canonical_name'])}"
            upload(page_title, build_entity_page(display_name, ep))

    # Global index
    print("\nUploading global index ...")
    upload("Octop Memory", build_global_index(agent_summaries))

    print("\nDone.")


if __name__ == "__main__":
    main()
