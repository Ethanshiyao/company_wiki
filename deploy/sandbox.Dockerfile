# 统计分析沙箱镜像(kb/sandbox.py 用)。构建:docker build -t kb-sandbox:1 -f deploy/sandbox.Dockerfile deploy
FROM python:3.12-slim
RUN pip install --no-cache-dir "pandas>=2.2" "numpy>=1.26" "scipy>=1.13" && rm -rf /root/.cache
USER 65534:65534
