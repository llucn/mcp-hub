#!/usr/bin/env python3
"""
Stringer RSS MCP Service

通过 PostgreSQL 读取 Stringer RSS 的 feeds / stories 数据，
由 main.py 统一加载和挂载。
"""
import json
from datetime import datetime
from pathlib import Path

import yaml
from fastmcp import FastMCP

# 加载配置
config_path = Path(__file__).parent / "config" / "config.yml"
with open(config_path, "r", encoding="utf-8") as f:
    config = yaml.safe_load(f)

# 初始化 FastMCP 实例
mcp = FastMCP("Stringer RSS Service")

RSS_CONFIG = config.get("stringer_rss", {}) or {}
DB_HOST = RSS_CONFIG.get("database_hostname", "")
DB_NAME = RSS_CONFIG.get("database_name", "")
DB_USER = RSS_CONFIG.get("database_user", "")
DB_PASSWORD = RSS_CONFIG.get("database_password", "")

DEFAULT_LIMIT = 20
DEFAULT_HOURS = 24


def _connect():
    """建立 PostgreSQL 连接。驱动延迟导入，未安装时不影响其他服务启动。"""
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as e:
        raise RuntimeError(
            "psycopg is not installed. Run: pip install 'psycopg[binary]'"
        ) from e

    return psycopg.connect(
        host=DB_HOST,
        dbname=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
        row_factory=dict_row,
        connect_timeout=10,
    )


def _dump(data) -> str:
    return json.dumps(data, ensure_ascii=False)


def _jsonable(row) -> dict:
    """把 datetime 等值转成可 JSON 序列化的形式。"""
    result = dict(row)
    for key, value in result.items():
        if isinstance(value, datetime):
            result[key] = value.isoformat()
    return result


# ── MCP 工具 ──────────────────────────────────────────────────────────────────

@mcp.tool()
def get_feeds() -> str:
    """Get all configured RSS feeds.

    Returns:
        JSON array of {id, name, url} objects
    """
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, name, url FROM feeds ORDER BY id")
            feeds = [_jsonable(row) for row in cursor.fetchall()]
    return _dump(feeds)


@mcp.tool()
def get_stories(feedId: int, limit: int = DEFAULT_LIMIT, hours: int = DEFAULT_HOURS) -> str:
    """Fetch recent stories of a feed and mark them as read.

    Args:
        feedId: Feed id from get_feeds (required)
        limit: Maximum number of stories to return (optional, defaults to 20)
        hours: Only return stories created within the last N hours (optional, defaults to 24)

    Returns:
        JSON array of stories, newest first. Each story has:
        id, feed_id, feed_name, title, permalink, body, published, entry_id
    """
    if limit is None or limit <= 0:
        limit = DEFAULT_LIMIT
    if hours is None or hours <= 0:
        hours = DEFAULT_HOURS

    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT s.id, s.feed_id, f.name AS feed_name,
                       s.title, s.permalink, s.body,
                       s.published, s.entry_id
                FROM stories s
                JOIN feeds f ON f.id = s.feed_id
                WHERE s.feed_id = %s
                  AND s.created_at >= NOW() - (%s * INTERVAL '1 hour')
                ORDER BY s.published DESC
                LIMIT %s
            """, (feedId, hours, limit))
            stories = cursor.fetchall()

            if stories:
                story_ids = [story["id"] for story in stories]
                cursor.execute("""
                    UPDATE stories
                    SET is_read = TRUE, updated_at = NOW()
                    WHERE id = ANY(%s)
                      AND is_read = FALSE
                """, (story_ids,))
        conn.commit()

    return _dump([_jsonable(story) for story in stories])


@mcp.tool()
def set_all_read() -> str:
    """Mark all unread stories as read.

    Returns:
        JSON object with the number of stories updated
    """
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                UPDATE stories
                SET is_read = TRUE, updated_at = NOW()
                WHERE is_read = FALSE
            """)
            updated = cursor.rowcount
        conn.commit()
    return _dump({"updated": updated})
