"""统计分析沙箱:在一次性 Docker 容器里跑模型写的 Python(pandas / numpy / scipy)。

数据怎么进去:宿主先用只读账号执行 queries(同一套语句白名单 + 列打码),每条结果写成 /data/q1.csv、q2.csv…,
只读挂进容器。容器里拿不到数据库连接串、接口 token、知识库工作区,也没有网络。
容器限制:--network none、只读根文件系统、/tmp 为 64M tmpfs、512M 内存、1 CPU、128 进程、非 root、
去掉全部 capabilities、no-new-privileges、TIMEOUT_S 秒超时(容器内 timeout + 宿主 docker kill 兜底)。
只返回 stdout / stderr(截断);输出交回模型前还会再过一遍管线脱敏。
"""

from __future__ import annotations

import csv
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from . import kernel as K
from . import sqltool

TIMEOUT_S = 60
MAX_ROWS = 100_000
OUT_LIMIT = 8000


def _cfg(name, default=""):
    return getattr(K.current().cfg, name, default)


def available() -> bool:
    return _cfg("sandbox") == "docker" and shutil.which("docker") is not None


def docker_cmd(data_dir: str, name: str) -> list[str]:
    return ["docker", "run", "--rm", "--name", name, "--network", "none", "--read-only",
            "--tmpfs", "/tmp:rw,size=64m", "--memory", "512m", "--memory-swap", "512m", "--cpus", "1",
            "--pids-limit", "128", "--user", "65534:65534", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "-e", "MPLCONFIGDIR=/tmp", "-e", "HOME=/tmp",
            "-v", f"{data_dir}:/data:ro", "-w", "/tmp", _cfg("sandbox_image", "kb-sandbox:1"),
            "timeout", str(TIMEOUT_S), "python", "-I", "/data/main.py"]


def run(code: str, queries: list[str] | None = None) -> str:
    notes = []
    with tempfile.TemporaryDirectory(prefix="kb-sb-") as d:
        Path(d).chmod(0o755)                    # 容器里是 nobody,要读得到
        for i, sql in enumerate(queries or [], 1):
            if not sqltool.configured():
                raise ValueError("没有配置数据库,queries 不可用;把数据直接写进代码里")
            cols, rows, hidden = sqltool.fetch(sql, MAX_ROWS)
            f = Path(d) / f"q{i}.csv"
            with f.open("w", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                w.writerow(cols)
                w.writerows(rows[:MAX_ROWS])
            f.chmod(0o644)
            notes.append(f"/data/q{i}.csv: {min(len(rows), MAX_ROWS)} 行" + ("(已截断到上限)" if len(rows) > MAX_ROWS else "")
                         + (f",打码列 {', '.join(hidden)}" if hidden else ""))
        main = Path(d) / "main.py"
        main.write_text(code, encoding="utf-8")
        main.chmod(0o644)
        name = f"kb-sb-{uuid.uuid4().hex[:12]}"
        try:
            p = subprocess.run(docker_cmd(d, name), capture_output=True, text=True, timeout=TIMEOUT_S + 30)
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "kill", name], capture_output=True)
            raise RuntimeError(f"分析超时(>{TIMEOUT_S}s),请减少数据量或简化计算") from None
    out = (p.stdout or "") + (f"\n[stderr]\n{p.stderr}" if p.stderr.strip() else "")
    if p.returncode == 124:
        out += f"\n(超时 {TIMEOUT_S}s 被终止)"
    elif p.returncode == 125 and "Unable to find image" in p.stderr + p.stdout:
        raise RuntimeError(f"沙箱镜像不存在,管理员需先构建:docker build -t {_cfg('sandbox_image', 'kb-sandbox:1')} "
                           f"-f deploy/sandbox.Dockerfile deploy")
    elif p.returncode:
        out += f"\n(退出码 {p.returncode})"
    if len(out) > OUT_LIMIT:
        out = out[:OUT_LIMIT] + "\n…(输出过长已截断,只 print 结论和汇总表)"
    return ("\n".join(notes) + "\n\n" if notes else "") + (out.strip() or "(没有输出:记得用 print 打印结果)")
