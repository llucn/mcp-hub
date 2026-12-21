#!/usr/bin/env python3
"""
MediaWiki MCP Service

通过 MediaWiki API 读写配置中的 wiki，由 main.py 统一加载和挂载。
"""
import json
from pathlib import Path

import requests
import yaml
from fastmcp import FastMCP

# 加载配置
config_path = Path(__file__).parent / "config" / "config.yml"
with open(config_path, "r", encoding="utf-8") as f:
    config = yaml.safe_load(f)

# 初始化 FastMCP 实例
mcp = FastMCP("MediaWiki Service")

WIKI_CONFIG = config.get("mediawiki", {}) or {}
API_URL = WIKI_CONFIG.get("url", "").rstrip("/") + "/api.php"
USERNAME = WIKI_CONFIG.get("username", "")
PASSWORD = WIKI_CONFIG.get("password", "")
TIMEOUT = 30


class MediaWikiClient:
    """带登录态和 CSRF token 缓存的 MediaWiki API 客户端。"""

    def __init__(self, api_url: str, username: str, password: str):
        self.api_url = api_url
        self.username = username
        self.password = password
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "MCP-Hub-MediaWiki/1.0"
        self._logged_in = False
        self._logging_in = False
        self._csrf_token = None

    def login(self) -> None:
        """获取 login token 并登录。"""
        self._logging_in = True
        try:
            result = self._get({
                "action": "query",
                "meta": "tokens",
                "type": "login",
            })
        finally:
            self._logging_in = False
        login_token = result["query"]["tokens"]["logintoken"]
        result = self._post({
            "action": "login",
            "lgname": self.username,
            "lgpassword": self.password,
            "lgtoken": login_token,
        })
        if result.get("login", {}).get("result") != "Success":
            raise RuntimeError(f"MediaWiki login failed: {result}")
        self._logged_in = True
        self._csrf_token = None

    def _raise_api_error(self, result: dict) -> None:
        if "error" in result:
            err = result["error"]
            raise RuntimeError(f"MediaWiki API error: {err.get('code')}: {err.get('info')}")

    def _get(self, params: dict) -> dict:
        # 该 wiki 私有（readapidenied），读取前也需要先登录
        if not self._logged_in and not self._logging_in:
            self.login()
        r = self.session.get(self.api_url, params={**params, "format": "json"}, timeout=TIMEOUT)
        r.raise_for_status()
        result = r.json()
        self._raise_api_error(result)
        return result

    def _post(self, data: dict) -> dict:
        r = self.session.post(self.api_url, data={**data, "format": "json"}, timeout=TIMEOUT)
        r.raise_for_status()
        result = r.json()
        self._raise_api_error(result)
        return result

    def csrf_token(self) -> str:
        if not self._logged_in:
            self.login()
        if not self._csrf_token:
            result = self._get({"action": "query", "meta": "tokens"})
            self._csrf_token = result["query"]["tokens"]["csrftoken"]
        return self._csrf_token

    def authed_post(self, data: dict) -> dict:
        """带 CSRF token 的 POST，遇到 token 失效时重新登录重试一次。"""
        for attempt in range(2):
            try:
                return self._post({**data, "token": self.csrf_token()})
            except RuntimeError as e:
                msg = str(e)
                if attempt == 0 and ("badtoken" in msg or "notloggedin" in msg):
                    self._logged_in = False
                    self._csrf_token = None
                    continue
                raise

    def raw_page(self, title: str = None, pageid: int = None) -> str:
        if not self._logged_in and not self._logging_in:
            self.login()
        params = {"action": "raw"}
        if title:
            params["title"] = title
        else:
            params["curid"] = str(pageid)
        r = self.session.get(self.api_url, params=params, timeout=TIMEOUT)
        r.raise_for_status()
        return r.text


_client = None


def _get_client() -> MediaWikiClient:
    global _client
    if _client is None:
        _client = MediaWikiClient(API_URL, USERNAME, PASSWORD)
    return _client


def _dump(data) -> str:
    return json.dumps(data, ensure_ascii=False)


# ── MCP 工具 ──────────────────────────────────────────────────────────────────

@mcp.tool()
def wiki_page_edit(
    title: str = None,
    pageid: int = None,
    text: str = None,
    summary: str = None,
    section: str = None,
    sectiontitle: str = None,
    appendtext: str = None,
    prependtext: str = None,
    minor: bool = False,
    bot: bool = True,
    createonly: bool = False,
    nocreate: bool = False,
) -> str:
    """Edit or create a MediaWiki page.

    Args:
        title: Title of the page to edit
        pageid: Page ID of the page to edit (alternative to title)
        text: Complete page content (replaces existing content)
        summary: Edit summary describing the changes
        section: Section identifier (0 for top, 'new' for new section)
        sectiontitle: Title for new section when section='new'
        appendtext: Text to append to the page or section
        prependtext: Text to prepend to the page or section
        minor: Mark this edit as a minor edit
        bot: Mark this edit as a bot edit (default True)
        createonly: Don't edit if the page exists already
        nocreate: Don't create the page if it doesn't exist

    Returns:
        JSON object with the edit result
    """
    if not title and not pageid:
        raise ValueError("Either title or pageid must be provided")

    data = {"action": "edit"}
    if title:
        data["title"] = title
    if pageid:
        data["pageid"] = str(pageid)
    if text is not None:
        data["text"] = text
    if summary:
        data["summary"] = summary
    if section is not None:
        data["section"] = str(section)
    if sectiontitle:
        data["sectiontitle"] = sectiontitle
    if appendtext is not None:
        data["appendtext"] = appendtext
    if prependtext is not None:
        data["prependtext"] = prependtext
    if minor:
        data["minor"] = "1"
    if bot:
        data["bot"] = "1"
    if createonly:
        data["createonly"] = "1"
    if nocreate:
        data["nocreate"] = "1"

    result = _get_client().authed_post(data)
    return _dump(result.get("edit", result))


@mcp.tool()
def wiki_page_get(
    title: str = None,
    pageid: int = None,
    method: str = "revisions",
    format: str = "wikitext",
    sentences: int = None,
    chars: int = None,
) -> str:
    """Get the content of a MediaWiki page.

    Args:
        title: Title of the page to retrieve
        pageid: Page ID of the page to retrieve (alternative to title)
        method: Retrieval method: 'revisions' (default, wikitext),
                'parse' (wikitext/html), 'raw' (plain wikitext), 'extracts' (plain text)
        format: Content format: 'wikitext' (default), 'html' (parse method),
                'text' (extracts method)
        sentences: Number of sentences to extract (extracts method only)
        chars: Character limit for extract (extracts method only)

    Returns:
        JSON object with page title, pageid and content
    """
    if not title and not pageid:
        raise ValueError("Either title or pageid must be provided")

    client = _get_client()

    if method == "raw":
        content = client.raw_page(title=title, pageid=pageid)
        return _dump({"title": title or f"Page ID {pageid}", "method": "raw", "content": content})

    if method == "parse":
        params = {"action": "parse", "formatversion": "2"}
        if title:
            params["page"] = title
        else:
            params["pageid"] = str(pageid)
        params["prop"] = "text" if format == "html" else "wikitext"
        result = client._get(params)
        parse_data = result.get("parse", {})
        key = "text" if format == "html" else "wikitext"
        return _dump({
            "title": parse_data.get("title"),
            "pageid": parse_data.get("pageid"),
            "method": "parse",
            "format": format,
            "content": parse_data.get(key, ""),
        })

    if method == "extracts":
        params = {
            "action": "query",
            "formatversion": "2",
            "prop": "extracts",
            "exlimit": "1",
        }
        if title:
            params["titles"] = title
        else:
            params["pageids"] = str(pageid)
        if sentences:
            params["exsentences"] = str(sentences)
        elif chars:
            params["exchars"] = str(chars)
        if format == "text":
            params["explaintext"] = "1"
        result = client._get(params)
        pages = result.get("query", {}).get("pages", [])
        if not pages:
            raise RuntimeError(f"Page not found: {title or pageid}")
        page_data = pages[0]
        if page_data.get("missing"):
            raise RuntimeError(f"Page not found: {title or pageid}")
        return _dump({
            "title": page_data.get("title"),
            "pageid": page_data.get("pageid"),
            "method": "extracts",
            "format": format,
            "content": page_data.get("extract", ""),
        })

    # default: revisions
    params = {
        "action": "query",
        "formatversion": "2",
        "prop": "revisions",
        "rvslots": "*",
        "rvprop": "content|timestamp|user",
    }
    if title:
        params["titles"] = title
    else:
        params["pageids"] = str(pageid)
    result = client._get(params)
    pages = result.get("query", {}).get("pages", [])
    if not pages:
        raise RuntimeError(f"Page not found: {title or pageid}")
    page_data = pages[0]
    if page_data.get("missing"):
        raise RuntimeError(f"Page not found: {title or pageid}")

    content = ""
    timestamp = None
    user = None
    revisions = page_data.get("revisions") or []
    if revisions:
        revision = revisions[0]
        timestamp = revision.get("timestamp")
        user = revision.get("user")
        content = (revision.get("slots", {}).get("main", {}) or {}).get("content", "")

    return _dump({
        "title": page_data.get("title"),
        "pageid": page_data.get("pageid"),
        "method": "revisions",
        "format": "wikitext",
        "timestamp": timestamp,
        "user": user,
        "content": content,
    })


@mcp.tool()
def wiki_page_move(
    from_title: str = None,
    to: str = None,
    fromid: int = None,
    reason: str = None,
    movetalk: bool = False,
    movesubpages: bool = False,
    noredirect: bool = False,
    watchlist: str = None,
    ignorewarnings: bool = False,
    tags: list[str] = None,
) -> str:
    """Move (rename) a MediaWiki page.

    Args:
        from_title: Title of the page to rename
        to: New title for the page (required)
        fromid: Page ID of the page to rename (alternative to from_title)
        reason: Reason for the rename
        movetalk: Rename the talk page, if it exists
        movesubpages: Rename subpages, if applicable
        noredirect: Don't create a redirect
        watchlist: Watchlist behavior: 'nochange', 'preferences', 'unwatch', 'watch'
        ignorewarnings: Ignore any warnings
        tags: Change tags to apply to the move log

    Returns:
        JSON object with the move result
    """
    if not from_title and not fromid:
        raise ValueError("Either from_title or fromid must be provided")
    if not to:
        raise ValueError("to parameter is required")

    data = {"action": "move", "to": to}
    if from_title:
        data["from"] = from_title
    if fromid:
        data["fromid"] = str(fromid)
    if reason:
        data["reason"] = reason
    if movetalk:
        data["movetalk"] = "1"
    if movesubpages:
        data["movesubpages"] = "1"
    if noredirect:
        data["noredirect"] = "1"
    if watchlist:
        data["watchlist"] = watchlist
    if ignorewarnings:
        data["ignorewarnings"] = "1"
    if tags:
        data["tags"] = "|".join(tags)

    result = _get_client().authed_post(data)
    return _dump(result.get("move", result))


@mcp.tool()
def wiki_page_delete(
    title: str = None,
    pageid: int = None,
    reason: str = None,
    tags: list[str] = None,
    deletetalk: bool = False,
    watchlist: str = None,
    oldimage: str = None,
) -> str:
    """Delete a MediaWiki page.

    Args:
        title: Title of the page to delete
        pageid: Page ID of the page to delete (alternative to title)
        reason: Reason for the deletion
        tags: Change tags to apply to the deletion log
        deletetalk: Delete the talk page, if it exists
        watchlist: Watchlist behavior: 'nochange', 'preferences', 'unwatch', 'watch'
        oldimage: Name of the old file image to delete

    Returns:
        JSON object with the delete result
    """
    if not title and not pageid:
        raise ValueError("Either title or pageid must be provided")

    data = {"action": "delete"}
    if title:
        data["title"] = title
    if pageid:
        data["pageid"] = str(pageid)
    if reason:
        data["reason"] = reason
    if tags:
        data["tags"] = "|".join(tags)
    if deletetalk:
        data["deletetalk"] = "1"
    if watchlist:
        data["watchlist"] = watchlist
    if oldimage:
        data["oldimage"] = oldimage

    result = _get_client().authed_post(data)
    return _dump(result.get("delete", result))


@mcp.tool()
def wiki_page_undelete(
    title: str,
    reason: str = None,
    tags: list[str] = None,
    timestamps: list[str] = None,
    fileids: list[int] = None,
    undeletetalk: bool = False,
    watchlist: str = None,
) -> str:
    """Undelete (restore) the revisions of a deleted MediaWiki page.

    Args:
        title: Title of the page to undelete (required)
        reason: Reason for restoring
        tags: Change tags to apply to the deletion log
        timestamps: Timestamps of the revisions to restore
        fileids: IDs of the file revisions to restore
        undeletetalk: Restore all revisions of the associated talk page
        watchlist: Watchlist behavior: 'nochange', 'preferences', 'unwatch', 'watch'

    Returns:
        JSON object with the undelete result
    """
    data = {"action": "undelete", "title": title}
    if reason:
        data["reason"] = reason
    if tags:
        data["tags"] = "|".join(tags)
    if timestamps:
        data["timestamps"] = "|".join(timestamps)
    if fileids:
        data["fileids"] = "|".join(str(fid) for fid in fileids)
    if undeletetalk:
        data["undeletetalk"] = "1"
    if watchlist:
        data["watchlist"] = watchlist

    result = _get_client().authed_post(data)
    return _dump(result.get("undelete", result))


@mcp.tool()
def wiki_search(
    query: str,
    namespaces: list[int] = None,
    limit: int = 10,
    offset: int = 0,
    what: str = "text",
) -> str:
    """Search MediaWiki pages by title or content.

    Args:
        query: Search query string (required)
        namespaces: Namespace IDs to search in (default [0] main namespace)
        limit: Maximum number of results (1-500, default 10)
        offset: Search result offset for pagination (default 0)
        what: Search type: 'text', 'title', 'nearmatch' (default 'text')

    Returns:
        JSON object with search info and results
    """
    if not query:
        raise ValueError("Search query is required")

    if namespaces is None:
        namespaces = [0]
    params = {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "srlimit": str(max(1, min(500, limit))),
        "srinfo": "totalhits|suggestion|rewrittenquery",
        "srprop": "size|wordcount|timestamp|snippet",
    }
    if namespaces:
        params["srnamespace"] = "|".join(str(ns) for ns in namespaces)
    if offset > 0:
        params["sroffset"] = str(offset)
    if what in ("text", "title", "nearmatch"):
        params["srwhat"] = what

    result = _get_client()._get(params)
    return _dump(result.get("query", result))


@mcp.tool()
def wiki_meta_siteinfo(siprop: list[str] = None) -> str:
    """Get overall site information from MediaWiki.

    Args:
        siprop: Information to get, e.g. ['general', 'statistics', 'namespaces',
                'usergroups', 'extensions', 'skins', 'languages']. Default ['general']

    Returns:
        JSON object with the requested site information
    """
    if siprop is None:
        siprop = ["general"]
    params = {"action": "query", "meta": "siteinfo", "siprop": "|".join(siprop)}
    result = _get_client()._get(params)
    return _dump(result.get("query", result))
