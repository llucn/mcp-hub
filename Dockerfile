FROM python:3.12-slim

# 设置工作目录
WORKDIR /app

# 安装依赖
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用文件
COPY main.py .
COPY mcp_gotify.py .
COPY mcp_mail.py .
COPY mcp_mediawiki.py .
COPY mcp_stringer_rss.py .
COPY workflow_email_digest.py .
COPY workflow_rss_brief.py .
COPY workflow_upload_memory.py .
COPY config/ config/

# 暴露端口
EXPOSE 8080

# 健康检查
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
  CMD python -c "import requests; requests.get('http://localhost:8080/health', timeout=5)"

# 启动应用
CMD ["python", "main.py"]
