"""按 OpenAPI / Swagger 规格调用系统接口(只读)。

  * 白名单就是规格本身:只放行规格里声明的 GET,路径必须匹配某个路径模板;base URL 只取自规格。
  * 规格随项目开发更新:缓存 SPEC_TTL 秒后重新拉取,新接口自动可用、删掉的接口自动不可用。
  * 请求只带配置里的只读 token;响应截断后交回模型(之后再过一遍管线脱敏)。
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

from . import kernel as K

SPEC_TTL = 300
TIMEOUT_S = 15
OUT_LIMIT = 12000
METHODS = ("get", "post", "put", "patch", "delete", "head", "options")
_cache: dict[str, tuple[float, dict]] = {}


def urls() -> list[str]:
    raw = getattr(K.current().cfg, "openapi_urls", "") or ""
    return [u.strip() for u in raw.split(",") if u.strip()]


def configured() -> bool:
    return bool(urls())


def _fetch(url: str) -> bytes:
    if not re.match(r"https?://", url):
        return Path(url).read_bytes()
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=TIMEOUT_S) as r:
        return r.read()


def spec(url: str) -> dict:
    hit = _cache.get(url)
    if hit and time.time() - hit[0] < SPEC_TTL:
        return hit[1]
    s = yaml.safe_load(_fetch(url)) or {}       # YAML 是 JSON 的超集,两种规格都能读
    _cache[url] = (time.time(), s)
    return s


def _base(s: dict, url: str) -> str:
    if s.get("servers"):                        # OpenAPI 3
        return urllib.parse.urljoin(url, s["servers"][0].get("url", "/"))
    if s.get("host"):                           # Swagger 2
        return f"{(s.get('schemes') or ['https'])[0]}://{s['host']}{s.get('basePath', '')}"
    return urllib.parse.urljoin(url, s.get("basePath", "/"))


def endpoints() -> list[dict]:
    out = []
    for url in urls():
        try:
            s = spec(url)
        except Exception as e:  # noqa: BLE001 — 某个规格拉不到,不影响其它项目
            out.append({"error": f"{url}: {type(e).__name__}: {e}"})
            continue
        title, base = (s.get("info") or {}).get("title") or url, _base(s, url)
        for path, ops in (s.get("paths") or {}).items():
            for m, op in (ops or {}).items():
                if m not in METHODS or not isinstance(op, dict):
                    continue
                params = [p for p in (ops.get("parameters") or []) + (op.get("parameters") or []) if isinstance(p, dict)]
                out.append({"api": title, "method": m.upper(), "path": path, "base": base,
                            "summary": op.get("summary") or op.get("description", "")[:80],
                            "tag": (op.get("tags") or ["其他"])[0], "params": params,
                            "re": re.compile("^" + re.sub(r"\\\{[^}]+\\\}", r"[^/?#]+", re.escape(path)) + "$")})
    return out


def _line(e: dict) -> str:
    ps = ", ".join(f"{p.get('name')}({p.get('in')}{'*' if p.get('required') else ''})" for p in e["params"] if p.get("name"))
    return f"{e['method']} {e['path']}  [{e['api']} · {e['tag']}] {e['summary']}" + (f"  参数: {ps}" if ps else "")


def find(keyword: str) -> str:
    eps = endpoints()
    errs = [e["error"] for e in eps if "error" in e]
    kws = [k.lower() for k in (keyword or "").split() if k]
    hits = [e for e in eps if "error" not in e and e["method"] == "GET"
            and all(k in f"{e['path']} {e['summary']} {e['tag']} {e['api']}".lower() for k in kws)]
    text = "\n".join(_line(e) for e in hits[:40]) or "(没有匹配的 GET 接口)"
    if len(hits) > 40:
        text += f"\n…还有 {len(hits) - 40} 个,换更具体的关键词"
    return text + ("\n\n规格拉取失败:" + "; ".join(errs) if errs else "")


def get(path: str, params: dict | None = None) -> str:
    path = (path or "").strip()
    if not path.startswith("/") or ".." in path or re.search(r"[?#\s]|%2e|%2f", path, re.I):
        raise ValueError("path 须是以 / 开头的接口路径(不含 ? # 空格 ..),查询参数放 params")
    eps = [e for e in endpoints() if "error" not in e]
    e = next((e for e in eps if e["method"] == "GET" and e["re"].match(path)), None)
    if e is None:
        same = [x for x in eps if x["re"].match(path)]
        why = f"这个路径只开放了 {', '.join(x['method'] for x in same)},只读模式只能调 GET" if same else "规格里没有这个 GET 接口"
        raise ValueError(f"{why}。可用 api_find 按关键词找接口。")
    url = e["base"].rstrip("/") + path
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
    headers = {"Accept": "application/json"}
    token = getattr(K.current().cfg, "api_token", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers, method="GET"), timeout=TIMEOUT_S) as r:
            body, status = r.read(OUT_LIMIT * 4), r.status
    except urllib.error.HTTPError as err:
        raise RuntimeError(f"HTTP {err.code}: {err.read(400).decode('utf-8', 'replace')}") from None
    text = body.decode("utf-8", "replace")
    try:
        text = json.dumps(json.loads(text), ensure_ascii=False, indent=1)
    except ValueError:
        pass
    if len(text) > OUT_LIMIT:
        text = text[:OUT_LIMIT] + "\n…(响应过长已截断,可加分页/过滤参数)"
    return f"HTTP {status} GET {path}\n{text}"
