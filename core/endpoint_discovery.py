# -*- coding: utf-8 -*-
"""
API 端點自學（不寫死服務商清單）
================================
1. 記住：某組 Key 測試成功後，把「Key 前綴」（例如 `abc_`，不含 Key 本體）→ 端點 記到使用者資料夾。
   之後貼上同前綴的 Key 直接套用；同一前綴若學到兩個以上不同端點，視為前綴不具辨識力，不自動套用。
2. 查找：沒看過的前綴，用「前綴＋使用者取的名稱」上網搜尋官方文件，從頁面抓出候選 API 網址，
   先『不帶 Key』確認端點真的存在（回 401/403，或 200 的 JSON），再把建議交給介面。
   Key 只會在使用者按「測試連線」／「儲存」時送往使用者看過的端點，查找過程絕不送出 Key。
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import threading
import time
import urllib.parse
from collections import Counter
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx

_LOCK = threading.Lock()
_STORE_NAME = "api_endpoints_learned.json"


# ---------------------------------------------------------------- 前綴
def key_prefix(key: str) -> Optional[str]:
    """取出 Key 的固定前綴（英文開頭、以 - 或 _ 結尾，最多兩段短字），例如 `abc_`、`sk-proj-`。

    純英數、沒有分隔符號的 Key 沒有可學的前綴，回傳 None。前綴本身不是機密。
    """
    k = (key or "").strip()
    m = re.match(r"^([A-Za-z][A-Za-z0-9]{0,11}[-_])", k)
    if not m:
        return None
    pre = m.group(1)
    rest = k[len(pre):]
    m2 = re.match(r"^([A-Za-z]{2,7}[-_])", rest)  # 第二段短英文字（如 proj-、ant-），不含隨機亂碼
    if m2 and len(rest) - len(m2.group(1)) >= 16:
        pre += m2.group(1)
    if len(k) - len(pre) < 16:  # 剩下太短代表根本不是前綴＋亂碼的格式
        return None
    return pre


# ---------------------------------------------------------------- 記憶
def _store_path(data_dir: Optional[Path] = None) -> Path:
    if data_dir is None:
        from core.runtime_paths import user_data_root
        data_dir = Path(user_data_root())
    return Path(data_dir) / _STORE_NAME


def _load(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    p = _store_path(data_dir)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _norm_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def learn(key: str, base_url: str, protocol: str = "openai", company: str = "",
          data_dir: Optional[Path] = None) -> bool:
    """測試成功後呼叫：記住這個前綴對應的端點。只存前綴，不存 Key。"""
    pre = key_prefix(key)
    url = _norm_url(base_url)
    if not pre or not url.lower().startswith("https://"):
        return False
    with _LOCK:
        data = _load(data_dir)
        entry = data.setdefault(pre, {"endpoints": {}})
        eps = entry.setdefault("endpoints", {})
        ep = eps.setdefault(url, {"hits": 0})
        ep["hits"] = int(ep.get("hits", 0)) + 1
        ep["protocol"] = protocol or "openai"
        if company:
            ep["company"] = company
        ep["last_ok"] = time.strftime("%Y-%m-%d %H:%M:%S")
        p = _store_path(data_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    return True


def lookup(key: str, data_dir: Optional[Path] = None) -> Optional[Dict[str, str]]:
    """查已學過的前綴；同一前綴學到多個不同端點時不自動套用（回傳 None）。"""
    pre = key_prefix(key)
    if not pre:
        return None
    eps = (_load(data_dir).get(pre) or {}).get("endpoints") or {}
    if len(eps) != 1:
        return None
    url, info = next(iter(eps.items()))
    return {
        "base_url": url,
        "protocol": str(info.get("protocol") or "openai"),
        "company": str(info.get("company") or company_from_url(url)),
        "prefix": pre,
    }


# ---------------------------------------------------------------- 上網查
_URL_RE = re.compile(r"https://[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?::\d+)?(?:/[A-Za-z0-9._~/-]*)?")
_TAIL_RE = re.compile(r"/(chat/completions|completions|models|embeddings|responses|messages)/?$", re.I)
_BASE_HINT_RE = re.compile(r"base[_ ]?url|api[_ ]?base|endpoint|baseURL|api_host", re.I)


def brand_from_name(name: str) -> str:
    """把使用者取的名稱整理成搜尋用字：去掉 #1、（金鑰 #2）、key、api 等。"""
    n = re.sub(r"[（(][^）)]*[）)]", " ", name or "")
    n = re.sub(r"#\s*\d+", " ", n)
    n = re.sub(r"(?i)\b(api|key|keys|token|金鑰|帳號|測試|test)\b", " ", n)
    n = re.sub(r"[^\w一-鿿 .-]", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def company_from_url(url: str) -> str:
    host = urllib.parse.urlparse(url).hostname or ""
    parts = [p for p in host.split(".") if p and p not in ("api", "www", "inference", "integrate", "router")]
    core = parts[-2] if len(parts) >= 2 else (parts[0] if parts else host)
    return core.capitalize() if core else "自訂 API"


def _is_public_https(url: str) -> bool:
    try:
        u = urllib.parse.urlparse(url)
    except Exception:
        return False
    if u.scheme != "https" or not u.hostname:
        return False
    h = u.hostname.lower()
    if h in ("localhost",) or h.endswith((".local", ".localhost", ".internal")):
        return False
    try:
        ipaddress.ip_address(h)
        return False  # 不接受裸 IP
    except ValueError:
        return True


def extract_candidates(text: str, brand: str = "") -> List[Dict[str, Any]]:
    """從網頁文字抓出看起來像 API Base URL 的網址並評分（越像越前面）。"""
    tokens = [t for t in re.split(r"[\s._-]+", brand.lower()) if len(t) >= 3]
    counts: Counter = Counter()
    near_hint: Counter = Counter()
    for m in _URL_RE.finditer(text or ""):
        raw = m.group(0).rstrip(".,;:)'\"`")
        base = _TAIL_RE.sub("", raw).rstrip("/")
        u = urllib.parse.urlparse(base)
        host = (u.hostname or "").lower()
        path = u.path or ""
        looks_api = host.startswith("api.") or re.search(r"/v\d+(beta)?(/openai)?$|/openai(/v\d+)?$|/compatibility(/v\d+)?$", path, re.I)
        if not looks_api or not _is_public_https(base):
            continue
        if host.startswith(("docs.", "www.", "blog.", "help.", "support.", "github.", "platform.", "console.")) \
                or host.endswith((".dev", "github.com", "githubusercontent.com")) and not host.startswith("api.") \
                or re.search(r"(^|\.)example\.(com|org|net)$", host):
            continue
        if re.search(r"\.(png|jpe?g|svg|gif|css|js|html?)$|/docs?/|/blog/|/pricing|/guides?/", path, re.I):
            continue
        counts[base] += 1
        ctx = text[max(0, m.start() - 80): m.start()]
        if _BASE_HINT_RE.search(ctx):
            near_hint[base] += 1
    out = []
    for base, n in counts.items():
        u = urllib.parse.urlparse(base)
        host = (u.hostname or "").lower()
        score = n + 3 * near_hint[base]
        if host.startswith("api."):
            score += 3
        if re.search(r"/v\d+(beta)?$", u.path or ""):
            score += 2
        if tokens and any(t in host for t in tokens):
            score += 4
        out.append({"base_url": base, "score": score, "brand_match": bool(tokens and any(t in host for t in tokens))})
    # 有符合品牌名的網址時，只留這些（文件裡常順帶提到 OpenAI 等別家端點）
    if any(c["brand_match"] for c in out):
        out = [c for c in out if c["brand_match"]]
    out.sort(key=lambda c: -c["score"])
    return out


def _unwrap_bing(url: str) -> str:
    """Bing 結果是 bing.com/ck/a?...&u=a1<base64> 跳轉網址，還原成真正的目標網址。"""
    try:
        u = urllib.parse.urlparse(url)
        if not (u.hostname or "").endswith("bing.com") or not u.path.startswith("/ck/"):
            return url
        enc = (urllib.parse.parse_qs(u.query).get("u") or [""])[0]
        if enc.startswith("a1"):
            import base64
            raw = enc[2:]
            raw += "=" * (-len(raw) % 4)
            target = base64.urlsafe_b64decode(raw).decode("utf-8", "replace")
            if target.startswith(("http://", "https://")):
                return target
    except Exception:
        pass
    return url


async def _search(client: httpx.AsyncClient, query: str) -> List[Dict[str, str]]:
    from core.web_auditor import WebAuditor
    wa = WebAuditor.__new__(WebAuditor)  # 只借用搜尋解析，不需要設定／稽核物件
    for fn in (wa._search_duckduckgo, wa._search_bing):
        try:
            res = await fn(client, query, 6)
        except Exception:
            continue
        res = [dict(r, url=_unwrap_bing(r.get("url", ""))) for r in (res or [])]
        res = [r for r in res if "bing.com/ck/" not in r["url"]]
        if res:
            return res
    return []


async def _egress_hook(request: httpx.Request) -> None:
    """每一個請求（含轉址的每一跳）都過對外連線閘道：搜尋結果或轉址可能指向內網、雲端中繼資料位址。"""
    from . import egress_gateway
    d = await asyncio.to_thread(egress_gateway.check_url, str(request.url),
                                method=request.method, tool="endpoint_discovery")
    if not d.allowed or d.verdict != egress_gateway.ALLOW:
        raise httpx.RequestError(f"對外連線閘道擋下：{d.reason or d.category}", request=request)


def _new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10.0, follow_redirects=True,
                             headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                             event_hooks={"request": [_egress_hook]})


async def _page_text(client: httpx.AsyncClient, url: str, limit: int = 600_000) -> str:
    if urllib.parse.urlparse(url or "").scheme not in ("http", "https"):
        return ""
    try:
        r = await client.get(url)
        if r.status_code >= 400:
            return ""
        return r.text[:limit]
    except Exception:
        return ""


async def verify_endpoint_without_key(client: httpx.AsyncClient, base_url: str) -> bool:
    """不帶任何 Key 呼叫 {base}/models：要求驗證（401/403）或回 JSON 模型清單，才算是真的 API 端點。"""
    if not _is_public_https(base_url):
        return False
    base = _norm_url(base_url)
    try:
        r = await client.get(f"{base}/models", headers={"Accept": "application/json"})
        if r.status_code in (401, 403):
            return True
        if r.status_code == 200:
            try:
                return isinstance(r.json(), (dict, list))
            except Exception:
                return False
        # 有些服務沒有 /models：改用不帶 Key 的空白對話請求，回「需要驗證」就代表端點存在
        r2 = await client.post(f"{base}/chat/completions", json={}, headers={"Accept": "application/json"})
        if r2.status_code in (401, 403):
            return True
        if r2.status_code in (400, 422):
            try:
                return isinstance(r2.json(), dict)
            except Exception:
                return False
    except Exception:
        return False
    return False


LlmFn = Callable[[List[Dict[str, str]]], Awaitable[Dict[str, Any]]]


async def discover(key: str, name_hint: str = "", call_llm: Optional[LlmFn] = None,
                   client: Optional[httpx.AsyncClient] = None, max_pages: int = 6) -> Dict[str, Any]:
    """上網查出這種 Key 的 API 端點。回傳 {ok, base_url, company, protocol, source, candidates}，不會送出 Key。"""
    pre = key_prefix(key) or ""
    brand = brand_from_name(name_hint)
    if not pre and not brand:
        return {"ok": False, "error": "這組 Key 沒有可辨識的前綴，請在「名稱」填上服務商名稱後再試。"}

    queries = []
    if pre and brand:
        queries.append(f'"{pre}" {brand} API key base URL')
    if brand:
        queries.append(f"{brand} API OpenAI compatible base URL chat completions")
    if pre:
        queries.append(f'"{pre}" API key')
        queries.append(f'{pre} api_key base_url OpenAI compatible')

    own_client = client is None
    if own_client:
        client = _new_client()
    try:
        per_query = [await _search(client, q) for q in queries]
        results: List[Dict[str, str]] = []
        seen = set()
        for i in range(max(len(x) for x in per_query) if per_query else 0):  # 各組搜尋結果輪流取，避免只看第一組
            for lst in per_query:
                if i < len(lst) and lst[i]["url"] not in seen:
                    seen.add(lst[i]["url"])
                    results.append(lst[i])
        if not results:
            return {"ok": False, "error": "上網搜尋沒有找到相關資料。"}

        corpus = "\n".join(f"{r.get('title', '')} {r.get('url', '')} {r.get('snippet', '')}" for r in results)
        for r in results[:max_pages]:
            corpus += "\n" + await _page_text(client, r["url"])
        cands = extract_candidates(corpus, brand or pre)[:8]

        picked: Optional[str] = None
        source = "網頁比對"
        llm_company, llm_proto = "", "openai"
        if call_llm and cands:
            listing = "\n".join(f"- {c['base_url']}" for c in cands)
            refs = "\n".join(f"- {r.get('title', '')} {r.get('url', '')}: {r.get('snippet', '')}" for r in results[:6])
            prompt = (
                f"使用者有一組 API Key，前綴是「{pre or '（無）'}」，他把它命名為「{brand or '（未命名）'}」。"
                "下面是從網路搜尋到的資料與候選 API 網址。請判斷哪一個是這家服務商官方、OpenAI 相容（或 Anthropic 相容）的 Base URL。"
                "只能從候選清單挑，不確定就回 null。只回 JSON："
                '{"base_url": "...或 null", "company": "服務商名稱", "protocol": "openai 或 anthropic"}\n\n'
                f"候選：\n{listing}\n\n搜尋結果：\n{refs}"
            )
            try:
                resp = await call_llm([{"role": "user", "content": prompt}])
                txt = str((resp or {}).get("content") or "")
                m = re.search(r"\{.*\}", txt, re.S)
                ans = json.loads(m.group(0)) if m else {}
                url = _norm_url(str(ans.get("base_url") or ""))
                if url and any(_norm_url(c["base_url"]) == url for c in cands):
                    picked = url
                    source = "AI 判讀網頁"
                    llm_company = str(ans.get("company") or "").strip()
                    llm_proto = "anthropic" if str(ans.get("protocol") or "").lower() == "anthropic" else "openai"
            except Exception:
                picked = None

        brand_hit = any(c.get("brand_match") for c in cands)
        if not picked and not brand_hit:
            # 只有前綴、沒有名稱可對照，AI 也沒判讀出來：文件常順帶提到別家端點，硬猜容易猜錯，交給使用者補名稱
            return {"ok": False, "need_name": True, "candidates": [c["base_url"] for c in cands],
                    "error": "光看前綴無法確定是哪家服務，請在「名稱」填上服務商名稱（例如官網上的品牌名）。"}
        order = ([picked] if picked else []) + [c["base_url"] for c in cands if c["base_url"] != picked]
        for url in order[:5]:
            if await verify_endpoint_without_key(client, url):
                is_llm = url == picked
                return {
                    "ok": True,
                    "base_url": url,
                    "company": (llm_company if is_llm and llm_company else (brand.title() if brand else company_from_url(url))),
                    "protocol": (llm_proto if is_llm else "openai"),
                    "source": source if is_llm else "網頁比對",
                    "candidates": [c["base_url"] for c in cands],
                    "evidence": [r["url"] for r in results[:max_pages]],
                }
        return {"ok": False, "error": "找到的網址都無法確認是 API 端點。", "candidates": [c["base_url"] for c in cands]}
    finally:
        if own_client:
            await client.aclose()
