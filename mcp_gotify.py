#!/usr/bin/env python3
"""
Gotify MCP Service

专注于 Gotify 推送通知业务逻辑，不包含服务器启动代码。
由 main.py 统一加载和挂载。
"""
import yaml
import requests
from pathlib import Path
from fastmcp import FastMCP

# 加载配置
config_path = Path(__file__).parent / "config" / "config.yml"
with open(config_path, 'r', encoding='utf-8') as f:
    config = yaml.safe_load(f)

# 初始化 FastMCP 实例
mcp = FastMCP("Gotify Notification Service")

# Gotify 配置
GOTIFY_URL = config['gotify']['url']
GOTIFY_KEY = config['gotify']['key']
DEFAULT_PRIORITY = config['gotify']['default_priority']


@mcp.tool()
def push_notification(title: str, message: str, priority: int = None) -> str:
    """
    Push a notification to Gotify
    
    Args:
        title: Notification title (max 50 characters, will be truncated)
        message: Notification message (max 200 characters, will be truncated)
        priority: Priority level 0-9 (optional, defaults to config value)
    
    Returns:
        Success message with Gotify response
    """
    # Truncate title and message to max length
    title = title[:50] if title else ""
    message = message[:200] if message else ""

    # Gotify 要求 message 非空，否则返回 400 Bad Request
    if not message.strip():
        return "❌ Failed to send notification: message is empty"
    
    # Use default priority from config if not provided
    if priority is None:
        priority = DEFAULT_PRIORITY
    
    # Validate priority range
    if not isinstance(priority, int) or priority < 0 or priority > 9:
        priority = DEFAULT_PRIORITY
    
    # Prepare request
    url = f"{GOTIFY_URL}/message"
    headers = {
        "X-Gotify-Key": GOTIFY_KEY
    }
    data = {
        "title": title,
        "message": message,
        "priority": priority
    }
    
    try:
        # Send notification to Gotify
        response = requests.post(url, headers=headers, data=data, timeout=10)
        if response.status_code >= 400:
            detail = (response.text or "").strip().replace("\n", " ")[:300]
            return (f"❌ Failed to send notification: {response.status_code} "
                    f"for url: {url}" + (f" ({detail})" if detail else ""))
        response.raise_for_status()
        
        result = response.json()
        return f"✅ Notification sent successfully! ID: {result.get('id', 'unknown')}, Priority: {priority}"
    
    except requests.exceptions.RequestException as e:
        return f"❌ Failed to send notification: {str(e)}"
