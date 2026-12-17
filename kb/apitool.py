"""按 OpenAPI / Swagger 规格调用系统接口(只读)。

  * 白名单就是规格本身:只放行规格里声明的 GET,路径必须匹配某个路径模板;base URL 只取自规格。
  * 规格随项目开发更新:缓存 SPEC_TTL 秒后重新拉取,新接口自动可用、删掉的接口自动不可用。
  * 请求只带配置里的只读 token;响应截断后交回模型(之后再过一遍管线脱敏)。
"""

from __future__ import annotations

import http.cookiejar
from concurrent.futures import ThreadPoolExecutor
import json
import os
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


_DOCWORDS = {"docs", "doc", "doc.html", "swagger-ui.html", "swagger-ui", "api-docs", "openapi.json", "v2", "v3", "api", "redoc"}


def sources() -> list[tuple[str, str]]:
    """[(名称, url)]。KB_OPENAPI_URLS 每项可写成「名称=url」;不写名称就用域名,IP 地址则用路径里第一段有意义的词(没有就 IP:端口)。"""
    raw = getattr(K.current().cfg, "openapi_urls", "") or ""
    out = []
    for item in (u.strip() for u in raw.split(",")):
        if not item:
            continue
        name, _, url = item.partition("=") if re.match(r"[^/:=]+=", item) and not re.match(r"https?://", item) else ("", "", item)
        name, url = name.strip(), url.strip()
        if not name and not re.match(r"https?://", url):
            name = Path(url).stem                                    # 本地规格文件:用文件名
        if not name:
            p = urllib.parse.urlsplit(url)
            seg = next((x for x in p.path.split("/") if x and x.lower() not in _DOCWORDS), "")
            name = (seg or p.netloc) if re.fullmatch(r"[\d.]+", p.hostname or "") else (p.hostname or url)
        out.append((name, url))
    return out


def urls() -> list[str]:
    return [u for _, u in sources()]


def configured() -> bool:
    return bool(urls())


# --- 登录型凭证:先用平台账号 POST 登录接口拿 cookie,再看文档/调接口(如 import office 的 /api/auth/login)---
# .env 里按名称配:KB_API_<名称>_USER / KB_API_<名称>_PASSWORD,可选 KB_API_<名称>_LOGIN_URL(默认 <站点>/api/auth/login)
# 名称就是 KB_OPENAPI_URLS 里「名称=地址」的名称,转大写、非字母数字换成 _,如 ImportOffice → KB_API_IMPORTOFFICE_USER

def _env_key(name: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")


def login_conf(name: str) -> tuple[str, str, str] | None:
    k = _env_key(name)
    user, pw = os.environ.get(f"KB_API_{k}_USER", ""), os.environ.get(f"KB_API_{k}_PASSWORD", "")
    return (os.environ.get(f"KB_API_{k}_LOGIN_URL", ""), user, pw) if user and pw else None


_openers: dict[str, urllib.request.OpenerDirector] = {}     # 名称 → 带 cookie 的会话(只在内存里;过期/401 时重新登录)
_login_failed: dict[str, tuple[float, tuple]] = {}          # 名称 → (失败时间, 当时的账号配置)
LOGIN_BACKOFF_S = 1800
# 平台「15 分钟内失败 10 次锁号 15 分钟」:密码错了就停手 30 分钟,不拿这个账号反复撞(改了 .env 里的账号/密码立即重试)


def _opener(name: str, site: str):
    conf = login_conf(name)
    if not conf:
        return None
    if name not in _openers:
        failed = _login_failed.get(name)
        if failed and failed[1] == conf and time.time() - failed[0] < LOGIN_BACKOFF_S:
            left = int((LOGIN_BACKOFF_S - (time.time() - failed[0])) / 60) + 1
            raise ValueError(f"{name} 上次登录失败,为免账号被锁暂停重试({left} 分钟后再试;改了账号密码会立即重试)")
        p = urllib.parse.urlsplit(site)
        login = conf[0] or f"{p.scheme}://{p.netloc}/api/auth/login"
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        req = urllib.request.Request(login, data=json.dumps({"username": conf[1], "password": conf[2]}).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            op.open(req, timeout=TIMEOUT_S).close()
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 422, 423):          # 账号/密码/格式不对才停手;网络抖动、5xx 下次照常重试
                _login_failed[name] = (time.time(), conf)
            raise ValueError(f"{name} 登录失败(HTTP {e.code}),检查 KB_API_{_env_key(name)}_USER / _PASSWORD") from None
        _login_failed.pop(name, None)
        _openers[name] = op
    return _openers[name]


def _open(name: str, url: str, headers: dict):
    """GET:有登录配置就带 cookie 发;cookie 失效(401/403)时重登一次再发(新请求,旧 Cookie 头不能带过去)。"""
    req = lambda: urllib.request.Request(url, headers=headers, method="GET")  # noqa: E731
    op = _opener(name, url) if name else None
    try:
        return (op.open if op else urllib.request.urlopen)(req(), timeout=TIMEOUT_S)
    except urllib.error.HTTPError as e:
        if op is None or e.code not in (401, 403):
            raise
        _openers.pop(name, None)
        return _opener(name, url).open(req(), timeout=TIMEOUT_S)


def _callable(e: dict) -> bool:
    return e["method"] == "GET" and bool(getattr(K.current().cfg, "api_token", "") or login_conf(e["api"]))


def can_call() -> bool:
    """有调用凭证(KB_API_TOKEN,或某个系统配了登录账号)才给 AI 实际调 GET;没凭证调了也是 401。"""
    return configured() and bool(getattr(K.current().cfg, "api_token", "") or any(login_conf(n) for n, _ in sources()))


def _fetch(url: str, name: str = "") -> bytes:
    if not re.match(r"https?://", url):
        return Path(url).read_bytes()
    with _open(name, url, {"Accept": "application/json"}) as r:
        return r.read()


# 填的是文档网页(FastAPI /docs、springfox swagger-ui.html、knife4j doc.html)时,按惯例去找真正的规格
_SPEC_GUESSES = ("openapi.json", "v2/api-docs", "v3/api-docs")


def _load(url: str, name: str = ""):
    try:
        s = yaml.safe_load(_fetch(url, name))          # YAML 是 JSON 的超集,两种规格都能读
    except (yaml.YAMLError, UnicodeDecodeError):
        return None
    return s if isinstance(s, dict) and isinstance(s.get("paths"), dict) else None


def spec(url: str, name: str = "") -> dict:
    hit = _cache.get(url)
    if hit and time.time() - hit[0] < SPEC_TTL:
        return hit[1]
    s, last = _load(url, name), None
    if s is None and re.match(r"https?://", url):
        p = urllib.parse.urlsplit(url)
        page = f"{p.scheme}://{p.netloc}{p.path.rsplit('/', 1)[0]}/"
        for g in _SPEC_GUESSES:
            try:
                s = _load(page + g, name)
            except urllib.error.HTTPError as e:
                if last is None or e.code in (401, 403):     # 优先报「要登录」,比 404 有用
                    last = e
                continue
            if s is not None:
                s["x-kb-url"] = page + g
                break
    if s is None:
        raise ValueError(f"{url} 不是 OpenAPI/Swagger 规格,也没在惯例位置找到规格"
                         + (f"(最后一次 HTTP {last.code},可能需要登录)" if last else ""))
    _cache[url] = (time.time(), s)
    return s


def _base(s: dict, url: str) -> str:
    url = s.get("x-kb-url", url)
    if s.get("servers"):                        # OpenAPI 3
        return urllib.parse.urljoin(url, s["servers"][0].get("url", "/"))
    if s.get("host"):                           # Swagger 2
        return f"{(s.get('schemes') or [urllib.parse.urlsplit(url).scheme or 'https'])[0]}://{s['host']}{s.get('basePath', '')}"
    return urllib.parse.urljoin(url, s.get("basePath", "/"))


def endpoints() -> list[dict]:
    def load(src):
        try:
            return src, spec(src[1], src[0]), None
        except Exception as e:  # noqa: BLE001 — 某个规格拉不到,不影响其它项目
            return src, None, e
    srcs = sources()                        # 各项目并行拉:一个超时(15 秒)不再拖慢其它项目
    with ThreadPoolExecutor(max(1, min(8, len(srcs)))) as pool:
        loaded = list(pool.map(load, srcs))
    out = []
    for (title, url), s, err in loaded:
        if err is not None:
            out.append({"error": f"{url}: {type(err).__name__}: {err}", "api": title})
            continue
        base = _base(s, url)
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
    return (f"{e['method']} {e['path']}  [{e['api']} · {e['tag']}] {e['summary']}" + (f"  参数: {ps}" if ps else "")
            + ("" if _callable(e) else "  (只能查看说明,不能调用)"))


def find(keyword: str) -> str:
    eps = endpoints()
    errs = [e["error"] for e in eps if "error" in e]
    kws = [k.lower() for k in (keyword or "").split() if k]
    hits = [e for e in eps if "error" not in e      # 找接口不限方法(问功能要看到全部);能调用的仍只有 GET,见 get()
            and all(k in f"{e['path']} {e['summary']} {e['tag']} {e['api']}".lower() for k in kws)]
    hits.sort(key=lambda e: e["method"] != "GET")
    text = "\n".join(_line(e) for e in hits[:40]) or "(没有匹配的接口)"
    if not can_call():
        text = "(当前没有配置接口调用凭证:下面的接口只能看说明,不能实际调用查数据。)\n" + text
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
    if not _callable(e):
        raise ValueError(f"{e['api']} 没有配置调用凭证,只能看接口说明,不能实际调用")
    url = e["base"].rstrip("/") + path
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
    headers = {"Accept": "application/json"}
    token = getattr(K.current().cfg, "api_token", "")
    if token and not login_conf(e["api"]):
        headers["Authorization"] = f"Bearer {token}"
    try:
        with _open(e["api"], url, headers) as r:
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
