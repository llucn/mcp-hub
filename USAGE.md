# MCP Hub - 使用指南

## 🎯 两种使用方式

MCP Hub 支持两种调用方式：

### 1. 标准 MCP 协议 (JSON-RPC)

**适用场景**: Chatbox、Claude Desktop 等 MCP 客户端

**端点**: `POST http://localhost:8080/mcp/gotify`

**示例 - 列出工具**:
```bash
curl -X POST -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":1}' \
  http://localhost:8080/mcp/gotify
```

**示例 - 调用工具**:
```bash
curl -X POST -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc":"2.0",
    "method":"tools/call",
    "params":{
      "name":"push_notification",
      "arguments":{
        "title":"测试",
        "message":"Hello MCP",
        "priority":5
      }
    },
    "id":2
  }' \
  http://localhost:8080/mcp/gotify
```

**响应**:
```json
{
  "jsonrpc": "2.0",
  "id": 2,
  "result": {
    "content": [
      {
        "type": "text",
        "text": "✅ Notification sent successfully! ID: 62, Priority: 5"
      }
    ]
  }
}
```

### 2. 直接 HTTP API

**适用场景**: 脚本、CI/CD、其他系统集成

**端点**: `POST http://localhost:8080/mcp/gotify/push_notification`

**示例**:
```bash
TOKEN="b5acc0a1e7134420b2b7fc6d23d9dcf2"

curl -X POST -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8080/mcp/gotify/push_notification?title=Test&message=Hello&priority=5"
```

**响应**:
```json
{
  "result": "✅ Notification sent successfully! ID: 62, Priority: 5"
}
```

---

## 🔐 认证

**获取 Token**: 从 `config/config.yml` 的 `mcp.access_token`

**认证方式**:

1. **Bearer Token (推荐)**:
   ```bash
   curl -H "Authorization: Bearer <token>" ...
   ```

2. **Query 参数**:
   ```bash
   curl "http://...?access_token=<token>"
   ```

---

## 📱 在 Chatbox 中使用

### 1. 添加 MCP 服务器

在 Chatbox 设置中添加 MCP 服务器：

- **名称**: Gotify Notification
- **URL**: `http://localhost:8080/mcp/gotify`
- **认证**: Bearer Token
- **Token**: `b5acc0a1e7134420b2b7fc6d23d9dcf2`

### 2. 使用工具

在对话中让 AI 调用 `push_notification` 工具：

```
请帮我发送一条 Gotify 通知：
标题：会议提醒
内容：下午3点开会
优先级：8
```

AI 将自动调用 MCP 工具完成推送。

---

## 🧪 测试

### 测试 MCP 协议

```bash
TOKEN="b5acc0a1e7134420b2b7fc6d23d9dcf2"

# 列出工具
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":1}' \
  http://localhost:8080/mcp/gotify

# 调用工具
curl -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc":"2.0",
    "method":"tools/call",
    "params":{
      "name":"push_notification",
      "arguments":{"title":"Test","message":"Hello","priority":5}
    },
    "id":2
  }' \
  http://localhost:8080/mcp/gotify
```

### 测试 HTTP API

```bash
TOKEN="b5acc0a1e7134420b2b7fc6d23d9dcf2"

curl -X POST -H "Authorization: Bearer $TOKEN" \
  "http://localhost:8080/mcp/gotify/push_notification?title=Test&message=Hello&priority=5"
```

---

## 🚀 快速启动

```bash
# 安装依赖
pip install -r requirements.txt

# 启动服务
python main.py

# 服务将在 http://0.0.0.0:8080 启动
```

---

## 📊 API 端点

| 端点 | 方法 | 描述 | 认证 |
|------|------|------|------|
| `/` | GET | 服务信息 | 否 |
| `/health` | GET | 健康检查 | 否 |
| `/mcp/gotify` | GET | Gotify 信息 | 是 |
| `/mcp/gotify` | POST | MCP JSON-RPC 端点 | 是 |
| `/mcp/gotify/push_notification` | POST | 直接推送 API | 是 |

---

## 🛠️ MCP 协议支持

### 支持的方法

- `tools/list` - 列出所有可用工具
- `tools/call` - 调用指定工具

### 工具参数

**push_notification**:
- `title` (string, 必须): 标题，最多 50 字符
- `message` (string, 必须): 消息，最多 200 字符
- `priority` (integer, 可选): 优先级 0-9，默认 5

---

## 🐳 Docker 部署

```bash
docker build -t mcp-hub .
docker run -d -p 8080:8080 --name mcp-hub mcp-hub
```

---

## 📝 故障排除

### Chatbox 连接失败

检查：
1. 服务是否启动：`curl http://localhost:8080/health`
2. Token 是否正确
3. URL 是否正确：`http://localhost:8080/mcp/gotify`

### 认证失败

确认 Token 正确：
```bash
# 查看配置
cat config/config.yml | grep access_token
```

### 工具调用失败

检查服务器日志中的错误信息。

---

更多信息请查看 [README.md](README.md)
