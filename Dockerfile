# 企业知识库平台 — 生产镜像
# 存储是 git + markdown(无数据库)。知识库工作区用 volume 挂载进来。
FROM python:3.12-slim

# git 是版本引擎的依赖(纯本地,不是 GitHub)
RUN apt-get update && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml ./
COPY kb ./kb
RUN pip install --no-cache-dir -e '.[server,llm]'

# 知识库工作区(挂载一个 git 仓库到这里)
ENV KB_WORKSPACE=/data/kb-workspace
# 生产建议把这两个用 secret 注入,而不是写进镜像:
#   ANTHROPIC_API_KEY=...    (LLM)
#   KB_SECRET=...            (会话签名密钥;不设则在工作区 .kb/secret 自动生成)
VOLUME ["/data"]
EXPOSE 8000

# 单 worker(git 写串行化在进程内的锁里);TLS 由前置反代终止
CMD ["sh", "-c", "kb serve --host 0.0.0.0 --port 8000"]
