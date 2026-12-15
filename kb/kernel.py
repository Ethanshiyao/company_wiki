"""插件内核:只做三件事 —— 插件装载、服务注册表、同步事件分发(DESIGN-v2 §2.1)。

不碰 HTTP / git / LLM / 认证;无线程、无 async、无队列。事件总线刻意同步:
写入走存储库事务(kb/store.py);模型调用永远在写锁之外。
"""

from __future__ import annotations

import contextvars
import importlib
from dataclasses import dataclass
from typing import Any, Callable


class ContextOverflow(RuntimeError):
    """模型因上下文超限拒收请求。由模型适配器归一化抛出;agent loop 据此做一次强制压缩后重试。"""


class Denied(Exception):
    """事件 handler 拒绝(权限/配额)。web 映射为 403,CLI 报错退出。"""


@dataclass
class Ctx:
    event: str
    data: dict            # handler 可就地改写(pre 段的改写语义)


@dataclass(frozen=True)
class CallCtx:
    """调用上下文:谁、什么角色、从哪来。经 contextvars 贯通 web 与 CLI。"""
    user: str
    role: str                         # 'viewer' | 'trainer' | 'admin'
    origin: str                       # 'web' | 'api' | 'cli' | 'system'
    session: str | None = None
    doc: str | None = None
    depth: int = 0                    # agent 嵌套深度:0=主 agent,子 agent 递增


# 设置点只有两处:web 的 current_user 依赖、cli 的 main()。
# 读取方在未设置时 LookupError → 立刻炸,不悄悄产生无主的模型调用。
CALL_CTX: contextvars.ContextVar[CallCtx] = contextvars.ContextVar("kb_call_ctx")

# 流式输出:web 端点把一个回调放进来,模型的文字增量和 agent 的进度事件经它推给浏览器;没设就什么都不发。
STREAM: contextvars.ContextVar = contextvars.ContextVar("kb_stream", default=None)


def stream(ev: dict) -> None:
    cb = STREAM.get()
    if cb:
        cb(ev)


class Kernel:
    def __init__(self) -> None:
        self._services: dict[str, Any] = {}
        self._handlers: dict[str, list[tuple[int, Callable[[Ctx], None]]]] = {}
        self.plugins: list[str] = []
        self.cfg: Any = None

    def load(self, cfg: Any) -> "Kernel":
        """按 cfg.plugins 顺序 import 并调各模块级 register(kernel)。顺序即依赖。
        不用 entry_points:一等公民插件要确定性加载顺序,且不能依赖安装元数据才能启动。"""
        self.cfg = cfg
        for name in cfg.plugins:
            importlib.import_module(name).register(self)
            self.plugins.append(name)
        return self

    def provide(self, name: str, obj: Any, *, replace: bool = False) -> None:
        if name in self._services and not replace:
            raise RuntimeError(f"服务『{name}』已注册(要替换请显式 replace=True)")
        self._services[name] = obj

    def get(self, name: str) -> Any:
        return self._services[name]   # 未注册即 KeyError:启动期 fail-fast

    def has(self, name: str) -> bool:
        return name in self._services

    def on(self, event: str, handler: Callable[[Ctx], None], *, priority: int = 100) -> None:
        hs = self._handlers.setdefault(event, [])
        hs.append((priority, handler))
        hs.sort(key=lambda t: t[0])   # 稳定排序:同优先级按注册顺序

    def emit(self, event: str, ctx: Ctx) -> Ctx:
        # ponytail: 同步总线,吞吐瓶颈出现再上队列
        for _, h in self._handlers.get(event, []):
            h(ctx)
        return ctx


_KERNEL: Kernel | None = None


def boot(cfg: Any) -> Kernel:
    """装配并设为当前内核(web 的 create_app、cli 的 main 各调一次)。"""
    global _KERNEL
    _KERNEL = Kernel().load(cfg)
    return _KERNEL


def current() -> Kernel:
    """当前内核;没人 boot 过(库方式直接调命令/测试)则按默认配置装一个。"""
    if _KERNEL is None:
        from . import config
        boot(config.load("headless"))
    return _KERNEL
