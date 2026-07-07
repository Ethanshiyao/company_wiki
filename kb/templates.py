"""Document skeletons for `kb new` (inlined to avoid package-data lookups)."""

from __future__ import annotations

import datetime as _dt


def _today() -> str:
    return _dt.date.today().isoformat()


def experience(slug: str, owner: str) -> str:
    return f"""\
---
owner: {owner}
author: {owner}        # 亲历者(单人具名;答案只在他脑子里)
source_type: 亲历      # 亲历 | 二手 | 推断
date: {_today()}
confidence: 中          # 高 | 中 | 低
validation: 未验证      # 未验证 | 被N个项目复用 | 被推翻
status: Draft
entities: []           # 挂载的 canonical 决策点
---

## 情境快照
（项目 / 团队规模 / 时间 / 约束。空信息写 "N/A 因为…",不要省略。）

## 关键决策
- 决策项 | 选了什么 | 否掉了什么

## 为什么这么决
（因果链。显式写 "当时的假设:…"。）

## 结果
（可观测,带数字或具体事件。禁止 "效果不错"。）

## 可复用教训
- [规律] <一句话祈使式规律>
  - [事实] <可独立核实的证据>
  - 边界: <一句话>

## 适用边界
- 前提: <成立依赖什么>
- 失效信号: <出现什么迹象说明不再适用>
- 已知不适用: <明确反例场景>
"""


def engineering(slug: str, owner: str, source_experience: str = "") -> str:
    return f"""\
---
owner: {owner}
status: Draft
source_experience: {source_experience}
date: {_today()}
---

## 背景与理由(不喂 agent)
（自然语言只配出现在这一段;导出时会被剔除。）

## 数据契约
```json
// JSON Schema 或 SQL DDL。实体/字段/类型/约束。
```

## API 契约
```yaml
# 内联 OpenAPI 片段:method/path/请求/响应/错误码。
```

## 不变量与边界
- GIVEN … WHEN … THEN …

## 验收用例
（可执行断言:请求 -> 期望响应。标注"先据此写测试,再写实现"。）

TODO(human): 这个接口的 p99 延迟预算? 并发量级?
"""


def research(slug: str, owner: str) -> str:
    return f"""\
---
owner: {owner}
author: {owner}
source_type: 调研      # 调研 | 访谈 | 二手资料
date: {_today()}
status: Draft
entities: []           # 可挂载的 canonical 决策点
---

## 调研背景与目的
（为什么做这次调研、想回答什么问题、范围与边界。）

## 现状描述
（客观事实:涉及的流程/系统/角色/数据流。按"环节 → 现状"组织,尽量给具体名词/编号/数量。）

## 关键发现
- （对后续决策有价值的结论性发现,一句话一条,可被追问、可被引用。）

## 涉及系统 / 数据 / 角色
- （相关系统名 / 接口 / 数据对象 / 干系人,便于后续工程转化对齐。）

## 待确认问题
- （调研暴露、尚无定论、需相关方确认的问题;客观陈述,不编答案。）

## 参考与来源
（访谈对象 / 样本 / 文档 / 数据出处;没有写"(未记录)"。）
"""


def canonical(name: str, owner: str) -> str:
    return f"""\
---
owner: {owner}
status: active
date: {_today()}
---

## 当前结论(单一事实源)
（一句话。别处一律引用本结论,不复制。）

## 状态与 owner
- owner: {owner}

## 挂载列表
- [支持] [[doc]] — 一句话立场

## supersede 历史
（B 取代 A 的时间线;不删旧结论。）
"""


def contract(cid: str, owner: str) -> str:
    return f"""\
---
summary: <一句话:这个契约是什么>
owner: {owner}
status: frozen
date: {_today()}
---

# 共享契约: {cid}

（被多个 spec 引用的公共实体 / API / 可复用模块。spec 用 `@contract:{cid}` 引用,
导出时自动内联本文件全文。）

```json
// 契约定义
```
"""
