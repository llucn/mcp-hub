# MCP Hub

多 MCP 服务网关 - 统一管理和路由多个 MCP 服务。

## 架构

```
main.py                 # 统一入口：HTTP 监听、路由、认证
├── /mcp/gotify        # Gotify 推送通知服务
├── /mcp/other         # 其他 MCP 服务 (待添加)
└── /health            # 健康检查

mcp_gotify.py          # Gotify 业务逻辑
mcp_other.py           # 其他 MCP 业务逻辑 (待添加)
```

## 特性

- **统一入口**: `main.py` 处理所有 HTTP 请求和认证
- **模块化**: 每个 MCP 服务独立实现，易于扩展
- **独立路由**: 每个 MCP 挂载到独立路径 (`/mcp/<service>`)
- **认证支持**: 可选的 access_token 认证
- **健康检查**: `/health` 端点

## 快速启动

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 配置

编辑 `config/config.yml`:

```yaml
mcp:
  port: 8080
  access_token: your_token_here  # 可选，留空则不启用认证
gotify:
  url: https://push.example.com
  key: your_gotify_key
  default_priority: 5
```

### 3. 启动服务

```bash
python main.py
```

服务将在 `http://localhost:8080` 启动。

## 使用 MCP 服务

### Gotify 推送通知

**端点**: `http://localhost:8080/mcp/gotify`

**工具**: `push_notification(title, message, priority)`

**示例**:

```bash
# 获取配置中的 token
TOKEN="b5acc0a1e7134420b2b7fc6d23d9dcf2"

# Bearer Token 认证
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8080/mcp/gotify/push_notification?title=Test&message=Hello&priority=5"

# Query 参数认证
curl -X POST \
  "http://localhost:8080/mcp/gotify/push_notification?access_token=$TOKEN&title=Test&message=Hello&priority=5"

# 响应
# {"result":"✅ Notification sent successfully! ID: 61, Priority: 5"}
```

## Docker 部署

### 构建镜像

```bash
docker build -t mcp-hub:latest .
```

### 运行容器

```bash
docker run -d \
  --name mcp-hub \
  -p 8080:8080 \
  -v $(pwd)/config:/app/config:ro \
  mcp-hub:latest
```

### 查看日志

```bash
docker logs -f mcp-hub
```

### 健康检查

```bash
curl http://localhost:8080/health
```

## 添加新的 MCP 服务

### 1. 创建 MCP 模块

创建 `mcp_other.py`（纯业务函数，不含服务器代码）:

```python
def your_tool(param: str) -> str:
    """工具描述"""
    # 实现业务逻辑
    return "result"
```

### 2. 在 main.py 中注册端点

```python
from mcp_other import your_tool

@app.get("/mcp/other")
async def other_info(authenticated: bool = Depends(verify_token)):
    return {"name": "Other Service", "tools": [...]}

@app.post("/mcp/other/your_tool")
async def other_tool_endpoint(
    param: str,
    authenticated: bool = Depends(verify_token)
):
    return {"result": your_tool(param=param)}
```

### 3. 重启服务

```bash
python main.py
```

新服务将在 `http://localhost:8080/mcp/other/your_tool` 可用。

## 认证

### 启用认证

在 `config/config.yml` 中设置 `access_token`:

```yaml
mcp:
  access_token: your_secret_token
```

### 使用认证

**方式 1: Authorization Header (推荐)**

```bash
curl -H "Authorization: Bearer your_secret_token" \
  http://localhost:8080/mcp/gotify
```

**方式 2: Query 参数**

```bash
curl "http://localhost:8080/mcp/gotify?access_token=your_secret_token"
```

### 禁用认证

删除或注释 `access_token` 配置项。

## API 端点

| 路径 | 方法 | 描述 |
|------|------|------|
| `/` | GET | 服务信息和可用 MCP 列表 |
| `/health` | GET | 健康检查 (无需认证) |
| `/mcp/gotify` | SSE | Gotify 推送通知服务 |

## 项目结构

```
mcp-hub/
├── main.py              # 服务入口 (HTTP 监听、路由、认证)
├── mcp_gotify.py        # Gotify 业务逻辑
├── config/
│   └── config.yml       # 配置文件
├── requirements.txt     # Python 依赖
├── Dockerfile           # Docker 镜像定义
├── .gitignore          # Git 忽略规则
└── README.md           # 本文件
```

## 技术栈

- **Python**: 3.12
- **FastMCP**: 0.4.0 - MCP 服务框架
- **FastAPI**: 0.115.0 - HTTP 路由和认证
- **Uvicorn**: 0.34.0 - ASGI 服务器

## 故障排除

### 端口被占用

修改 `config/config.yml` 中的 `port`。

### 认证失败

检查：
1. `config.yml` 中的 `access_token` 是否正确
2. 请求是否包含正确的 token
3. token 格式是否正确 (Bearer 前缀或 query 参数)

### Gotify 推送失败

检查：
1. `config.yml` 中的 Gotify URL 和 key
2. 网络连接是否正常
3. Gotify 服务器是否可达

## 许可证

根据项目需求设置。
