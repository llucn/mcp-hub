#!/usr/bin/env python3
"""
RSS Feed Stories Fetcher
从 PostgreSQL 数据库抓取最近24小时的 stories 并标记为已读
"""

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Dict, Any
import yaml
import psycopg
from psycopg.rows import dict_row

def load_config(config_path: Path) -> dict:
    """加载配置文件"""
    if not config_path.exists():
        raise FileNotFoundError(f"配置文件不存在: {config_path}")
    
    with open(config_path, 'r', encoding='utf-8') as f:
        return yaml.safe_load(f)


def connect_db(config: dict):
    pg_config = config['postgres']
    return psycopg.connect(
        host=pg_config['hostname'],
        dbname=pg_config['db'],
        user=pg_config['user'],
        password=pg_config['password'],
        row_factory=dict_row
    )


def fetch_feed_stories(conn, feed_id: int, limit: int) -> List[Dict[str, Any]]:
    time_threshold = datetime.now() - timedelta(hours=24)

    with conn.cursor() as cursor:
        cursor.execute("""
            SELECT s.id, s.feed_id, f.name AS feed_name,
                   s.title, s.permalink, s.body,
                   s.published, s.entry_id
            FROM stories s
            JOIN feeds f ON f.id = s.feed_id
            WHERE s.feed_id = %s
              AND s.created_at >= %s
            ORDER BY s.published DESC
            LIMIT %s
        """, (feed_id, time_threshold, limit))
        stories = cursor.fetchall()

        if stories:
            story_ids = [story['id'] for story in stories]
            cursor.execute("""
                UPDATE stories
                SET is_read = TRUE, updated_at = NOW()
                WHERE id = ANY(%s)
                  AND is_read = FALSE
            """, (story_ids,))
            conn.commit()

        result = []
        for story in stories:
            story_dict = dict(story)
            for key, value in story_dict.items():
                if isinstance(value, datetime):
                    story_dict[key] = value.isoformat()
            result.append(story_dict)

        return result


def main():
    # 解析命令行参数
    parser = argparse.ArgumentParser(
        description='从 PostgreSQL 数据库抓取 RSS feed stories',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
配置文件示例:

  tech.yml    - 技术类新闻配置
  eco.yml     - 财经类新闻配置

使用示例:

  # 使用默认配置 (fetch_feeds_tech.yml)
  python3 fetch_feeds.py

  # 使用指定配置文件
  python3 fetch_feeds.py --config fetch_feeds_eco.yml
  python3 fetch_feeds.py -c eco
  
  # 使用绝对路径
  python3 fetch_feeds.py --config /path/to/my_config.yml
        """
    )
    
    parser.add_argument(
        '-c', '--config',
        type=str,
        default='fetch_feeds_tech.yml',
        help='配置文件路径或名称。支持: 完整文件名、简写名称(自动补全路径和后缀)、绝对路径。默认: fetch_feeds_tech.yml'
    )
    
    args = parser.parse_args()
    
    # 处理配置文件路径
    config_path = Path(args.config)
    
    # 如果不是绝对路径，在脚本目录下查找
    if not config_path.is_absolute():
        script_dir = Path(__file__).parent
        
        # 如果用户只提供了简写名称（如 "tech" 或 "eco"），自动补全
        if not args.config.endswith('.yml') and not args.config.endswith('.yaml'):
            config_path = script_dir / f"fetch_feeds_{args.config}.yml"
        else:
            config_path = script_dir / args.config
    
    try:
        config = load_config(config_path)
        # print(f"# 使用配置: {config_path}", file=sys.stderr)
        
        conn = connect_db(config)

        results = {
            'timestamp': datetime.now().isoformat(),
            'config_file': str(config_path),
            'feeds': []
        }

        for feed_config in config['feeds']:
            feed_id = feed_config['feed_id']
            limit = feed_config['limit']

            stories = fetch_feed_stories(conn, feed_id, limit)

            results['feeds'].append({
                'feed_id': feed_id,
                'feed_name': feed_config.get('name', f'Feed {feed_id}'),
                'stories_count': len(stories),
                'stories': stories
            })

        conn.close()
        print(json.dumps(results, ensure_ascii=False, indent=2))

    except FileNotFoundError as e:
        print(json.dumps({
            'error': f'配置文件未找到: {str(e)}',
            'timestamp': datetime.now().isoformat(),
            'tried_path': str(config_path)
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(json.dumps({
            'error': str(e),
            'timestamp': datetime.now().isoformat(),
            'config_file': str(config_path)
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
