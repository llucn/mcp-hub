#!/usr/bin/env python3
"""
MCP Hub - Multi-MCP Service Gateway

统一的 MCP 服务入口，负责 HTTP 监听、路由和认证。
支持挂载多个独立的 MCP 服务到不同路径。
"""
import sys
import yaml
from pathlib import Path

# Windows 控制台/管道可能使用 GBK 编码，避免打印 emoji 时抛 UnicodeEncodeError
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")
from typing import Optional
from fastapi import FastAPI, HTTPException, Depends, Request, Response
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastmcp import FastMCP
from starlette.responses import StreamingResponse
import uvicorn
import asyncio

# 加载配置
config_path = Path(__file__).parent / "config" / "config.yml"
with open(config_path, 'r', encoding='utf-8') as f:
    config = yaml.safe_load(f)

# 创建 FastAPI 应用
app = FastAPI(
    title="MCP Hub",
    description="Multi-MCP Service Gateway",
    version="1.0.0"
)

# 认证依赖
security = HTTPBearer(auto_error=False)

def verify_token(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    access_token: Optional[str] = None
) -> bool:
    """
    验证访问令牌
    支持 Bearer token 或 query 参数
    """
    expected_token = config.get('mcp', {}).get('access_token')
    
    # 如果没有配置 token，则不需要验证
    if not expected_token:
        return True
    
    # 从 Bearer token 或 query 参数获取
    provided_token = None
    if credentials:
        provided_token = credentials.credentials
    elif access_token:
        provided_token = access_token
    
    if provided_token != expected_token:
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing access token"
        )
    
    return True


# 健康检查端点（无需认证）
@app.get("/health")
async def health_check():
    """健康检查"""
    return {
        "status": "healthy",
        "services": ["gotify", "mail", "mediawiki", "stringer-rss"]
    }


# 根路径信息（无需认证）
@app.get("/")
async def root():
    """服务信息"""
    return {
        "name": "MCP Hub",
        "version": "1.0.0",
        "mcp_services": [
            {
                "name": "Gotify Notification Service",
                "path": "/mcp/gotify",
                "description": "Send push notifications via Gotify"
            },
            {
                "name": "Mail Service",
                "path": "/mcp/mail",
                "description": "Read recent mails from configured IMAP accounts"
            },
            {
                "name": "MediaWiki Service",
                "path": "/mcp/mediawiki",
                "description": "Read and edit pages on a MediaWiki site"
            },
            {
                "name": "Stringer RSS Service",
                "path": "/mcp/stringer-rss",
                "description": "Read RSS feeds and stories from Stringer"
            }
        ],
        "workflows": [
            {
                "name": "Email Digest",
                "path": "/api/email-digest",
                "method": "POST",
                "description": "Fetch mails, summarize with LLM agents, publish to MediaWiki and notify via Gotify"
            },
            {
                "name": "RSS Brief",
                "path": "/api/rss-brief",
                "method": "POST",
                "description": "Fetch Stringer RSS stories, summarize with LLM agents, publish to MediaWiki and notify via Gotify"
            },
            {
                "name": "Upload Memory",
                "path": "/api/upload-memory",
                "method": "POST",
                "description": "Export Octop agent memories from SQLite to MediaWiki and notify via Gotify"
            }
        ]
    }


# 确保脚本所在目录在 sys.path 中（嵌入式 Python 不会自动添加）
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

# 导入 MCP 服务
from mcp_gotify import mcp as gotify_mcp
from mcp_mail import mcp as mail_mcp
from mcp_mediawiki import mcp as mediawiki_mcp
from mcp_stringer_rss import mcp as stringer_rss_mcp


def build_mcp_endpoint(provider: FastMCP, server_name: str, endpoint_path: str):
    """根据 FastMCP 服务构建标准的 MCP over HTTP 端点处理函数。"""

    async def endpoint(
        request: Request,
        authenticated: bool = Depends(verify_token)
    ):
        # 对于 GET 请求，返回 SSE 流
        if request.method == "GET":
            async def event_generator():
                import logging
                logger = logging.getLogger("uvicorn")
                logger.info("SSE connection established")

                # MCP SSE 初始化 - 发送端点信息
                yield f"event: endpoint\n"
                yield f"data: {endpoint_path}\n\n"
                logger.info("Sent endpoint event")

                # 不主动发送 initialize，等待客户端 POST
                # 保持连接，等待通过 POST 发来的请求响应
                try:
                    counter = 0
                    while True:
                        await asyncio.sleep(30)
                        counter += 1
                        logger.info(f"SSE keepalive #{counter}")
                        # 发送心跳
                        yield f": keepalive\n\n"
                except asyncio.CancelledError:
                    logger.info("SSE connection closed")
                    pass

            return StreamingResponse(
                event_generator(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    "Connection": "keep-alive",
                }
            )

        # 对于 POST 请求，处理 MCP JSON-RPC
        body = await request.json()
        method = body.get("method")
        params = body.get("params", {})
        request_id = body.get("id", 1)

        # 处理不同的 MCP 方法
        if method == "initialize":
            # 初始化握手
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {
                        "tools": {}
                    },
                    "serverInfo": {
                        "name": server_name,
                        "version": "1.0.0"
                    }
                }
            }

        elif method == "tools/list":
            # 获取 FastMCP 的工具列表
            tools = []
            for tool_name, tool_info in provider._tool_manager._tools.items():
                tools.append({
                    "name": tool_name,
                    "description": tool_info.description or "",
                    "inputSchema": tool_info.parameters or {
                        "type": "object",
                        "properties": {},
                        "required": []
                    }
                })

            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"tools": tools}
            }

        elif method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments", {})

            try:
                # 调用 FastMCP 工具
                result = await provider.call_tool(tool_name, arguments)
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": item.text
                            }
                            for item in result
                        ]
                    }
                }
            except Exception as e:
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": -32603,
                        "message": str(e)
                    }
                }

        else:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": -32601,
                    "message": f"Unknown method: {method}"
                }
            }

    return endpoint


# MCP 端点 - 挂载各 FastMCP 服务
gotify_mcp_endpoint = build_mcp_endpoint(gotify_mcp, "Gotify Notification Service", "/mcp/gotify")
mail_mcp_endpoint = build_mcp_endpoint(mail_mcp, "Mail Service", "/mcp/mail")
mediawiki_mcp_endpoint = build_mcp_endpoint(mediawiki_mcp, "MediaWiki Service", "/mcp/mediawiki")
stringer_rss_mcp_endpoint = build_mcp_endpoint(stringer_rss_mcp, "Stringer RSS Service", "/mcp/stringer-rss")

app.add_api_route("/mcp/gotify", gotify_mcp_endpoint, methods=["GET", "POST"])
app.add_api_route("/mcp/mail", mail_mcp_endpoint, methods=["GET", "POST"])
app.add_api_route("/mcp/mediawiki", mediawiki_mcp_endpoint, methods=["GET", "POST"])
app.add_api_route("/mcp/stringer-rss", stringer_rss_mcp_endpoint, methods=["GET", "POST"])


# Workflow 端点
from pydantic import BaseModel, Field
from workflow_email_digest import run_email_digest, is_running as email_digest_running


class EmailDigestRequest(BaseModel):
    publish_wiki: bool = True
    push_notification: bool = True


@app.post("/api/email-digest")
async def email_digest_endpoint(
    body: Optional[EmailDigestRequest] = None,
    authenticated: bool = Depends(verify_token)
):
    """启动邮件日报工作流，执行完成后返回结果和过程数据。"""
    if email_digest_running():
        raise HTTPException(status_code=409, detail="Email digest workflow is already running")
    body = body or EmailDigestRequest()
    return await run_email_digest(
        publish_wiki=body.publish_wiki,
        push_notification=body.push_notification,
    )


from workflow_rss_brief import run_rss_brief, is_running as rss_brief_running


class RssBriefRequest(BaseModel):
    publish_wiki: bool = True
    push_notification: bool = True
    hours: Optional[int] = Field(default=None, ge=1, le=720)  # 覆盖 workflow.yml 中的 fetch.hours


@app.post("/api/rss-brief")
async def rss_brief_endpoint(
    body: Optional[RssBriefRequest] = None,
    authenticated: bool = Depends(verify_token)
):
    """启动 RSS 晨报工作流，执行完成后返回结果和过程数据。"""
    if rss_brief_running():
        raise HTTPException(status_code=409, detail="RSS brief workflow is already running")
    body = body or RssBriefRequest()
    return await run_rss_brief(
        publish_wiki=body.publish_wiki,
        push_notification=body.push_notification,
        hours=body.hours,
    )


from workflow_upload_memory import run_upload_memory, is_running as upload_memory_running


class UploadMemoryRequest(BaseModel):
    publish_wiki: bool = True
    push_notification: bool = True
    agent_id: Optional[str] = None  # 仅上传指定 agent（agent 目录名）


@app.post("/api/upload-memory")
async def upload_memory_endpoint(
    body: Optional[UploadMemoryRequest] = None,
    authenticated: bool = Depends(verify_token)
):
    """启动 Octop 记忆上传工作流，执行完成后返回结果和过程数据。"""
    if upload_memory_running():
        raise HTTPException(status_code=409, detail="Upload memory workflow is already running")
    body = body or UploadMemoryRequest()
    return await run_upload_memory(
        publish_wiki=body.publish_wiki,
        push_notification=body.push_notification,
        agent_id=body.agent_id,
    )


# 未来可以添加更多 MCP 服务端点
# @app.get("/mcp/other")
# @app.post("/mcp/other")
# async def other_mcp_endpoint(...):
#     ...


if __name__ == "__main__":
    # 从配置读取端口
    port = config.get('mcp', {}).get('port', 8080)
    
    print(f"""
╔══════════════════════════════════════════════════════════════════╗
║                         MCP Hub Starting                          ║
╚══════════════════════════════════════════════════════════════════╝

📍 Server Address: http://0.0.0.0:{port}
🔗 MCP Services:
   • Gotify: http://localhost:{port}/mcp/gotify (SSE)
   • Mail:   http://localhost:{port}/mcp/mail (SSE)
   • Wiki:   http://localhost:{port}/mcp/mediawiki (SSE)
   • RSS:    http://localhost:{port}/mcp/stringer-rss (SSE)
   
🔐 Authentication: {'Enabled' if config.get('mcp', {}).get('access_token') else 'Disabled'}
📊 Health Check: http://localhost:{port}/health

═══════════════════════════════════════════════════════════════════
""")
    
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        log_level="info"
    )
