# 企业知识库平台 — 生产镜像
# 存储在 MySQL(DB_HOST/DB_PORT/DB_USER/DB_PASSWORD/KB_STORE_DB);附件字节在 /data 卷里。
FROM python:3.12-slim

WORKDIR /app
COPY pyproject.toml ./
COPY kb ./kb
RUN pip install --no-cache-dir -e '.[server,llm,db]'

# 本地目录:附件字节、配置补丁
ENV KB_WORKSPACE=/data/kb-workspace
# 生产建议把这两个用 secret 注入,而不是写进镜像:
#   ANTHROPIC_API_KEY=...    (LLM)
#   KB_SECRET=...            (会话签名密钥;不设则自动生成并存进库里)
VOLUME ["/data"]
EXPOSE 8000

# TLS 由前置反代终止
CMD ["sh", "-c", "mkdir -p $KB_WORKSPACE && kb init $KB_WORKSPACE && kb serve --host 0.0.0.0 --port 8000"]
