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
    "kb.providers.model_gemini",      # 'model' 包一层:主模型失败时切到 Gemini 备用
    "kb.sessionlog",                  # 'sessionlog'
    "kb.permissions",                 # 'permissions'
    "kb.pipeline",                    # 'llm' + llm.pre 钩子(权限、脱敏)
    "kb.compaction",                  # 'compaction'(压力裁剪/摘要、溢出恢复)
    "kb.agent",                       # 'tools' + tool.pre 权限钩子(agent loop)
]

DEFAULTS = {
    "model": "claude-sonnet-5-5",
    "fallback_model": "gemini-4-neon",   # 主模型调用失败时的备用(需 GEMINI_API_KEY);空 = 不用备用
    "plugins": PLUGINS,
    "context_budget": 150000,         # 一次 agent 运行的上下文预算(token);占用到 80% 开始压缩
    "max_steps": 20,                  # 一次 agent 运行最多几步(一步 = 一次模型调用 + 它要的工具);只为防死循环
    "redaction_enforce": True,        # 发给模型前脱敏;False = dry-run(只记命中,不改发送内容)
    "mysql_dsn": "",                  # mysql://只读账号:密码@host:3306/库名;空 = 不提供 sql_query
    "openapi_urls": "",               # 逗号分隔的 OpenAPI/Swagger 规格地址或文件;空 = 不提供接口工具
    "api_token": "",                  # 调接口时带的 Authorization: Bearer(只读 token)
    "refresh_hours": 6,
    "interpret_hours": 24,            # 每隔多少小时把全部表/接口文档让模型重读一遍;0 = 只重读有变化的
    "sandbox": "docker",              # 统计分析沙箱:docker = 本机有 docker 就提供 run_python;off = 不提供
    "sandbox_image": "kb-sandbox:1",               # 表结构 / 接口清单文档的自动刷新间隔(小时);0 = 关
    "sql_mask": r"pass|pwd|secret|token|salt|id_?card|id_?no|identity|身份证|phone|mobile|tel$|mail|bank|card_?no|addr",
    "email_domain": "tolead.com",     # 只允许这个域名的邮箱自助注册
    "smtp_host": "", "smtp_port": 465, "smtp_user": "", "smtp_password": "", "smtp_from": "",   # 发验证码;465 = SSL,587 = STARTTLS
    "admin_password": "0086",
    "api_key": "",                    # 仅 patch 层/环境变量;空 = 调用时读 ANTHROPIC_API_KEY
}
ENV = {   # 环境变量 → 配置键
    "KB_MODEL": "model", "KB_FALLBACK_MODEL": "fallback_model", "KB_CONTEXT_BUDGET": "context_budget", "KB_MAX_STEPS": "max_steps", "KB_REDACTION_ENFORCE": "redaction_enforce",
    "KB_EMAIL_DOMAIN": "email_domain", "KB_ADMIN_PASSWORD": "admin_password",
    "KB_SMTP_HOST": "smtp_host", "KB_SMTP_PORT": "smtp_port", "KB_SMTP_USER": "smtp_user", "KB_SMTP_PASSWORD": "smtp_password", "KB_SMTP_FROM": "smtp_from",
    "KB_MYSQL_DSN": "mysql_dsn", "KB_OPENAPI_URLS": "openapi_urls", "KB_API_TOKEN": "api_token",
    "KB_REFRESH_HOURS": "refresh_hours", "KB_INTERPRET_HOURS": "interpret_hours", "KB_SQL_MASK": "sql_mask",
    "KB_SANDBOX": "sandbox", "KB_SANDBOX_IMAGE": "sandbox_image",
}
SECRET_KEYS = {"api_key", "admin_password", "smtp_password", "mysql_dsn", "api_token"}


@dataclass(frozen=True)
class Config:
    workspace: Path | None
    profile: str                      # 'web' | 'cli' | 'headless'
    model: str
    fallback_model: str
    max_steps: int
    plugins: list
    context_budget: int
    redaction_enforce: bool
    email_domain: str
    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    smtp_from: str
    admin_password: str
    api_key: str
    mysql_dsn: str
    openapi_urls: str
    api_token: str
    refresh_hours: float
    interpret_hours: float
    sql_mask: str
    sandbox: str
    sandbox_image: str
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
    vals["max_steps"] = int(vals["max_steps"])
    vals["smtp_port"] = int(vals["smtp_port"])
    vals["refresh_hours"] = float(vals["refresh_hours"])
    vals["interpret_hours"] = float(vals["interpret_hours"])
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
