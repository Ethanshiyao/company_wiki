"""上下文压缩。对齐 deepseek-harness 的 compaction seam 与 Claude Code 的 auto-compact / microcompact:

  * 压力在「每一步成功之后」检查(不是每轮一次)—— 工具密集的一轮自己就会把上下文撑大。
  * 先裁剪后摘要:保留段之外的大块工具结果先原地裁掉(不调模型);裁完已解压就不再调模型。
  * 保留走查从尾往头:原样留下约 预算×0.16 的尾部;切点必须「工具配对平衡」——
    绝不把 tool_result 和它的 tool_use 拆开;最新的不可分单元永远保留。
  * 头部锚定、只留一个检查点:旧检查点和新压掉的历史合并成一段,以 user 消息放在最前。
  * 摘要必须比被它替换的内容小,否则放弃这次压缩。
  * 模型报上下文溢出 → 走强制路径:只留最新单元做一次最大裁减,调用方重试一次;没有实际变化就不重试。

对外是内核服务 'compaction'(可整体替换);摘要调用同样走统一 LLM 管线(purpose=compaction)。
"""

from __future__ import annotations

import json

from . import kernel as K
from . import llm

THRESHOLD = 0.8          # 占用 ≥ 预算 × 0.8 才动
RETAIN = 0.16            # 压缩后原样保留的尾部 ≈ 预算 × 0.16
PRUNE_OVER = 2000        # 保留段之外,工具结果超过这么多字 → 只留开头
PRUNE_KEEP = 300
SUMMARY_MAX_TOKENS = 2000
CHECKPOINT = "<此前内容的摘要(检查点)>\n"

SYSTEM = """\
你在为一段较长的「用户 ↔ 知识库助手」工作过程写接续用的检查点摘要,之后的对话只能看到这份摘要。
必须保留:
- 用户的原始请求和后续追加的要求(尽量原话);用户的偏好。
- 已经查到的结论及其依据:保留 [来源 N] 编号和文档路径。
- 已经对哪些文档做了哪些修改(路径 + 改了什么)。
- 还没做完的事、下一步打算。
若开头已经有一段检查点摘要,把它和新内容合并成一段,不要丢旧结论。
用条目,简洁;不要编造过程里没有的内容。
"""


def _blocks(m: dict) -> list[dict]:
    c = m["content"]
    if isinstance(c, str):
        return [{"type": "text", "text": c}]
    return [b if isinstance(b, dict) else b.model_dump(exclude_none=True) for b in c]   # SDK 内容块 → dict


def _text(c) -> str:
    if isinstance(c, str):
        return c
    return "\n".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in (c or []))


def _is_results(m: dict) -> bool:
    return m["role"] == "user" and not isinstance(m["content"], str) \
        and any(b.get("type") == "tool_result" for b in _blocks(m))


def render(msgs: list[dict], cap: int = 4000) -> str:
    """消息 → 纯文本(给摘要模型读,也用来估大小)。思考块不进摘要。"""
    out = []
    for m in msgs:
        for b in _blocks(m):
            t = b.get("type")
            if t == "text" and b.get("text"):
                out.append(f"{m['role']}: {b['text']}")
            elif t == "tool_use":
                out.append(f"assistant 调用工具 {b.get('name')}: {json.dumps(b.get('input'), ensure_ascii=False)[:500]}")
            elif t == "tool_result":
                out.append(f"工具结果: {_text(b.get('content'))[:cap]}")
    return "\n".join(out)


def estimate(msgs: list[dict], system: str = "") -> int:
    # ponytail: 按字数估 token(中文约 1 字 1 token,÷1.5 偏保守)。agent loop 里优先用上一次调用的真实 usage;
    # 要更准再接 messages.count_tokens。
    return int((len(system) + len(render(msgs, cap=10 ** 9))) / 1.5)


def cut_point(msgs: list[dict], retain: float) -> int:
    """从尾往头的保留走查:返回 cut,msgs[cut:] 原样保留,msgs[:cut] 可压。"""
    cut, acc = len(msgs), 0
    for i in range(len(msgs) - 1, -1, -1):
        acc += estimate([msgs[i]])
        if acc > retain and cut < len(msgs):      # 最新一条无条件保留
            break
        cut = i
    while 0 < cut < len(msgs) and _is_results(msgs[cut]):   # 保留段不能以孤立的 tool_result 开头 → 扩到配对的 tool_use
        cut -= 1
    return cut


def prune(msgs: list[dict], cut: int) -> tuple[list[dict], int]:
    """不调模型的裁剪:保留段之外的大块工具结果只留开头(需要时模型可以重新调工具)。"""
    out, n = [], 0
    for i, m in enumerate(msgs):
        if i < cut and _is_results(m):
            bs = []
            for b in _blocks(m):
                c = _text(b.get("content"))
                if b.get("type") == "tool_result" and len(c) > PRUNE_OVER:
                    b = {**b, "content": c[:PRUNE_KEEP] + f"\n…(已裁剪 {len(c) - PRUNE_KEEP} 字;需要可重新调用工具)"}
                    n += 1
                bs.append(b)
            m = {**m, "content": bs}
        out.append(m)
    return out, n


class Compaction:
    def if_needed(self, msgs: list[dict], *, used: int, budget: int, trigger: str = "pressure",
                  session: str | None = None, doc: str | None = None) -> dict | None:
        """trigger='pressure':占用过阈值才动。trigger='context-overflow':模型已拒收,强制做一次最大裁减。
        没有产生任何变化 → None(调用方据此决定不重试);否则返回新消息列表和这次做了什么。"""
        if trigger == "pressure" and used < THRESHOLD * budget:
            return None
        cut = cut_point(msgs, RETAIN * budget if trigger == "pressure" else 0)
        before = estimate(msgs)
        out, pruned = prune(msgs, cut)
        summary = None
        relieved = trigger == "pressure" and pruned and used - (before - estimate(out)) < THRESHOLD * budget
        if cut > 0 and not relieved:
            head = out[:cut]
            s = llm.complete(SYSTEM, render(head)[-60000:], effort="low", max_tokens=SUMMARY_MAX_TOKENS,
                             purpose="compaction", session=session, doc=doc)
            if s and estimate([{"role": "user", "content": s}]) < estimate(head):   # 摘要必须真的变小
                summary = s
                out = [{"role": "user", "content": CHECKPOINT + s}] + out[cut:]
        if not pruned and summary is None:
            return None
        return {"messages": out, "summary": summary, "keep": len(msgs) - cut, "pruned": pruned,
                "trigger": trigger, "before": before, "after": estimate(out)}


def register(kernel: K.Kernel) -> None:
    kernel.provide("compaction", Compaction())
