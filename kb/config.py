"""分层配置:defaults ← profile ← <ws>/.kb/config.yaml(patch 层) ← 环境变量(DESIGN-v2 §9)。

现有环境变量名全部保留为覆盖层,部署零变化。`dump()` 带每个键的来源层,供 `kb dump-config` 观察。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml

PLUGINS = [            # 装载顺序即依赖
    "kb.providers.model_anthropic",   # 'model'
    "kb.sessionlog",                  # 'sessionlog'
    "kb.permissions",                 # 'permissions'
    "kb.pipeline",                    # 'llm' + llm.pre 钩子(权限、脱敏)
    "kb.compaction",                  # 'compaction'(压力裁剪/摘要、溢出恢复)
    "kb.agent",                       # 'tools' + tool.pre 权限钩子(agent loop)
]

DEFAULTS = {
    "model": "claude-opus-4-7",
    "plugins": PLUGINS,
    "context_budget": 150000,         # 一次 agent 运行的上下文预算(token);占用到 80% 开始压缩
    "redaction_enforce": False,       # False = dry-run:只在日志记命中,不改发送内容(§4.3)
    "invite_code": "200032",
    "admin_password": "0086",
    "api_key": "",                    # 仅 patch 层/环境变量;空 = 调用时读 ANTHROPIC_API_KEY
}
ENV = {   # 环境变量 → 配置键
    "KB_MODEL": "model", "KB_CONTEXT_BUDGET": "context_budget", "KB_REDACTION_ENFORCE": "redaction_enforce",
    "KB_INVITE_CODE": "invite_code", "KB_ADMIN_PASSWORD": "admin_password",
}
SECRET_KEYS = {"api_key", "admin_password", "invite_code"}


@dataclass(frozen=True)
class Config:
    workspace: Path | None
    profile: str                      # 'web' | 'cli' | 'headless'
    model: str
    plugins: list
    context_budget: int
    redaction_enforce: bool
    invite_code: str
    admin_password: str
    api_key: str
    sources: dict = field(default_factory=dict, compare=False)   # 键 → 来源层

    def dump(self) -> dict:
        out = {}
        for f in fields(self):
            if f.name == "sources":
                continue
            v = getattr(self, f.name)
            if f.name in SECRET_KEYS and v:
                v = "***"
            out[f.name] = {"value": str(v) if isinstance(v, Path) else v, "from": self.sources.get(f.name, "default")}
        return out


def patch_file(workspace: Path) -> Path:
    return workspace / ".kb" / "config.yaml"


def _bool(v) -> bool:
    return v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")


def load(profile: str = "web", workspace: Path | None = None) -> Config:
    vals, src = dict(DEFAULTS), {}
    if workspace and patch_file(workspace).exists():
        patch = yaml.safe_load(patch_file(workspace).read_text(encoding="utf-8")) or {}
        for k, v in patch.items():
            if k in DEFAULTS:
                vals[k] = v; src[k] = "patch"
    for env, k in ENV.items():
        if os.environ.get(env):
            vals[k] = os.environ[env]; src[k] = f"env:{env}"
    vals["redaction_enforce"] = _bool(vals["redaction_enforce"])
    vals["context_budget"] = int(vals["context_budget"])
    return Config(workspace=workspace, profile=profile, sources=src, **vals)


def write_patch(workspace: Path, **updates) -> None:
    """改 patch 层(管理员在界面改 key 等)。文件 0600。"""
    f = patch_file(workspace)
    f.parent.mkdir(parents=True, exist_ok=True)
    cur = (yaml.safe_load(f.read_text(encoding="utf-8")) or {}) if f.exists() else {}
    cur.update(updates)
    f.write_text(yaml.safe_dump(cur, allow_unicode=True), encoding="utf-8")
    try:
        f.chmod(0o600)
    except OSError:
        pass
