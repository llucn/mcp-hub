# MCP Hub - 快速启动指南

## 🚀 5 步启动

### 1. 安装依赖
```bash
cd /data/.octop/agents/devops/mcp-hub
pip install -r requirements.txt
```

### 2. 检查配置
```bash
cat config/config.yml
```

### 3. 启动服务
```bash
python main.py
```

### 4. 测试健康检查
```bash
curl http://localhost:8080/health
```

### 5. 测试 Gotify 推送
```bash
# 无认证
fastmcp call http://localhost:8080/mcp/gotify push_notification \
  title="测试" \
  message="Hello from MCP Hub" \
  priority=5 \
  --json

# 有认证
fastmcp call http://localhost:8080/mcp/gotify push_notification \
  title="测试" \
  message="Hello from MCP Hub" \
  --header "Authorization: Bearer ****dcf2" \
  --json
```

## 🐳 Docker 快速启动

### 构建并运行
```bash
docker build -t mcp-hub .
docker run -d -p 8080:8080 --name mcp-hub mcp-hub
```

### 查看日志
```bash
docker logs -f mcp-hub
```

### 测试
```bash
curl http://localhost:8080/health
```

## 📊 验证服务

### 查看服务列表
```bash
curl http://localhost:8080/
```

预期输出：
```json
{
  "name": "MCP Hub",
  "version": "1.0.0",
  "mcp_services": [
    {
      "name": "Gotify Notification Service",
      "path": "/mcp/gotify",
      "description": "Send push notifications via Gotify"
    }
  ]
}
```

### 列出 Gotify 工具
```bash
fastmcp list http://localhost:8080/mcp/gotify --json
```

## 🔧 常见问题

### Q: 端口被占用？
修改 `config/config.yml` 中的 `port: 8080` 为其他端口。

### Q: 如何启用认证？
在 `config/config.yml` 中设置 `mcp.access_token`。

### Q: 如何添加新的 MCP 服务？
参考 README.md 的"添加新的 MCP 服务"部分。

## 📁 项目结构

```
mcp-hub/
├── main.py              # 🚪 服务入口
├── mcp_gotify.py        # 📮 Gotify 业务
├── config/config.yml    # ⚙️  配置文件
├── Dockerfile           # 🐳 Docker 镜像
├── requirements.txt     # 📦 依赖列表
└── README.md            # 📖 完整文档
```

## 🎯 核心端点

| 路径 | 描述 |
|------|------|
| `http://localhost:8080/` | 服务信息 |
| `http://localhost:8080/health` | 健康检查 |
| `http://localhost:8080/mcp/gotify` | Gotify MCP 服务 |

---

完整文档请查看 [README.md](README.md)
