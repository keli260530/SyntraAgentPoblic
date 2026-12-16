"""網路搜尋第一層：用模型服務商自己的搜尋功能（Gemini 的 Google 搜尋、OpenAI 的 web_search、Claude 的 web_search）。

為什麼：直接去抓搜尋引擎網頁的方式，現在幾乎都被當成機器人擋掉（沒有結果或結果不相關），
Syntra 也不能繞過機器人驗證。服務商內建的搜尋是正規管道，用使用者已經填好的 API Key 就能用。

不假設使用者用哪一家：依已設定、已啟用、有 Key 的服務商逐一嘗試，全部不能用就回 None，
交給下一層（core/user_browser_search：在使用者的預設瀏覽器實際搜尋）。
搜尋字串會送到該服務商（跟一般對話一樣），送出前 web_auditor 已經做過金鑰外流檢查。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Dict, List, Optional

import httpx

log = logging.getLogger(__name__)

TIMEOUT = 40.0
FAIL_COOLDOWN = 600.0          # 某家搜尋失敗（不支援、暫時錯誤）後 10 分鐘內先不試它
QUOTA_COOLDOWN = 6 * 3600.0    # 回 429（沒有搜尋額度）後 6 小時內不試
_failed: Dict[str, float] = {}

_PROMPT = ("請用網路搜尋回答下面的查詢，只根據搜尋到的資料回答，不要憑記憶補充。"
           "用繁體中文條列重點（店名、價格、日期等具體資訊要保留原文），每點盡量附上出處網站名稱。"
           "查不到就說查不到。\n查詢：{q}")


def _kind(prov: Dict[str, Any]) -> str:
    base = str(prov.get("base_url") or "").lower()
    proto = str(prov.get("protocol") or "openai").lower()
    if "generativelanguage.googleapis.com" in base:
        return "gemini"
    if proto == "anthropic" or "api.anthropic.com" in base:
        return "anthropic"
    if "api.openai.com" in base:
        return "openai"
    return ""


def _pick_model(kind: str, models: List[str]) -> Optional[str]:
    names = [str(m).strip() for m in (models or []) if str(m).strip()]
    low = [(n, n.lower()) for n in names]
    if kind == "gemini":
        good = [n for n, l in low if l.startswith("gemini") and "flash" in l and "lite" not in l
                and "preview" not in l and "image" not in l and "tts" not in l and "live" not in l]
        good = good or [n for n, l in low if l.startswith("gemini") and "flash" in l and "image" not in l and "tts" not in l]
        return good[0] if good else "gemini-2.5-flash"
    if kind == "openai":
        for pref in ("gpt-5-mini", "gpt-4.1-mini", "gpt-4o-mini", "gpt-5", "gpt-4.1", "gpt-4o"):
            for n, l in low:
                if l == pref or l.startswith(pref + "-20"):
                    return n
        return "gpt-4.1-mini"
    if kind == "anthropic":
        for pref in ("haiku", "sonnet"):
            for n, l in low:
                if pref in l:
                    return n
        return names[0] if names else None
    return None


def candidates(api_manager) -> List[Dict[str, Any]]:
    """可以用服務商搜尋的連線（有 Key、已啟用、認得的服務商）。不回傳給模型，只在程式內用。"""
    out: List[Dict[str, Any]] = []
    seen = set()
    for p in getattr(api_manager, "providers", None) or []:
        if not p.get("enabled", True) or not str(p.get("api_key") or "").strip():
            continue
        kind = _kind(p)
        if not kind:
            continue
        key = str(p.get("api_key")).strip()
        if (kind, key) in seen:
            continue
        seen.add((kind, key))
        model = _pick_model(kind, p.get("models") or [])
        if not model:
            continue
        out.append({"kind": kind, "provider_id": p.get("id", ""), "provider_name": p.get("name", ""),
                    "model": model, "api_key": key, "base_url": str(p.get("base_url") or "")})
    # Gemini（Google 搜尋）優先，其次 OpenAI、Claude
    order = {"gemini": 0, "openai": 1, "anthropic": 2}
    out.sort(key=lambda c: order.get(c["kind"], 9))
    return out


async def _resolve_redirect(client: httpx.AsyncClient, url: str) -> str:
    """Gemini 的出處是 Google 的轉址網址：讀轉址目標，讓模型看得出是哪個網站、也能直接打開。"""
    if "vertexaisearch.cloud.google.com" not in url:
        return url
    try:
        r = await client.get(url, follow_redirects=False, timeout=8.0)
        loc = r.headers.get("location") or ""
        if loc.startswith(("http://", "https://")):
            return loc
    except Exception:
        pass
    return url


async def _gemini(c: Dict[str, Any], query: str) -> Dict[str, Any]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{c['model']}:generateContent"
    body = {"contents": [{"role": "user", "parts": [{"text": _PROMPT.format(q=query)}]}],
            "tools": [{"google_search": {}}]}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.post(url, json=body, headers={"x-goog-api-key": c["api_key"]})
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        cand = (data.get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []) if isinstance(p, dict))
        gm = cand.get("groundingMetadata") or {}
        chunks = gm.get("groundingChunks") or []
        # 每個出處對應到回答裡的哪些句子，當作摘要
        snips: Dict[int, List[str]] = {}
        for s in gm.get("groundingSupports") or []:
            seg = ((s.get("segment") or {}).get("text") or "").strip()
            for i in s.get("groundingChunkIndices") or []:
                if seg:
                    snips.setdefault(i, []).append(seg)
        raw = []
        for i, ch in enumerate(chunks):
            w = ch.get("web") or {}
            if w.get("uri"):
                raw.append((i, w.get("title") or "", w["uri"]))
        urls = await asyncio.gather(*[_resolve_redirect(client, u) for _, _, u in raw])
    results = [{"title": t or u, "url": u, "snippet": " ".join(snips.get(i, []))[:300], "sources": ["gemini_google_search"]}
               for (i, t, _), u in zip(raw, urls)]
    return {"answer": text.strip(), "results": results, "queries": gm.get("webSearchQueries") or []}


async def _openai(c: Dict[str, Any], query: str) -> Dict[str, Any]:
    base = c["base_url"].rstrip("/") or "https://api.openai.com/v1"
    body = {"model": c["model"], "tools": [{"type": "web_search"}], "input": _PROMPT.format(q=query)}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.post(f"{base}/responses", json=body, headers={"Authorization": f"Bearer {c['api_key']}"})
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    text, results, seen = "", [], set()
    for item in data.get("output") or []:
        if item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            t = part.get("text") or ""
            text += t
            for a in part.get("annotations") or []:
                u = a.get("url")
                if a.get("type") == "url_citation" and u and u not in seen:
                    seen.add(u)
                    s, e = a.get("start_index"), a.get("end_index")
                    snip = t[s:e] if isinstance(s, int) and isinstance(e, int) else ""
                    results.append({"title": a.get("title") or u, "url": u, "snippet": snip[:300], "sources": ["openai_web_search"]})
    return {"answer": text.strip(), "results": results, "queries": []}


async def _anthropic(c: Dict[str, Any], query: str) -> Dict[str, Any]:
    base = c["base_url"].rstrip("/") or "https://api.anthropic.com/v1"
    body = {"model": c["model"], "max_tokens": 1500,
            "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}],
            "messages": [{"role": "user", "content": _PROMPT.format(q=query)}]}
    headers = {"x-api-key": c["api_key"], "anthropic-version": "2023-06-01"}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        r = await client.post(f"{base}/messages", json=body, headers=headers)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    text, results, seen = "", [], set()
    for blk in data.get("content") or []:
        if blk.get("type") == "text":
            text += blk.get("text") or ""
            for cit in blk.get("citations") or []:
                u = cit.get("url")
                if u and u not in seen:
                    seen.add(u)
                    results.append({"title": cit.get("title") or u, "url": u,
                                    "snippet": (cit.get("cited_text") or "")[:300], "sources": ["claude_web_search"]})
        elif blk.get("type") == "web_search_tool_result":
            for it in blk.get("content") or []:
                u = it.get("url") if isinstance(it, dict) else None
                if u and u not in seen:
                    seen.add(u)
                    results.append({"title": it.get("title") or u, "url": u, "snippet": "", "sources": ["claude_web_search"]})
    return {"answer": text.strip(), "results": results, "queries": []}


_RUNNERS = {"gemini": _gemini, "openai": _openai, "anthropic": _anthropic}
_LABEL = {"gemini": "Gemini（Google 搜尋）", "openai": "OpenAI 網路搜尋", "anthropic": "Claude 網路搜尋"}


async def search(api_manager, query: str) -> Optional[Dict[str, Any]]:
    """依序試每個可用的服務商搜尋；成功回傳 {ok, answer, results, engine}，全部不能用回 None。"""
    errors: List[str] = []
    for c in candidates(api_manager):
        tag = f"{c['kind']}:{c['provider_id']}"
        if time.monotonic() - _failed.get(tag, -1e9) < FAIL_COOLDOWN:
            continue
        try:
            res = await _RUNNERS[c["kind"]](c, query)
        except Exception as e:
            # 429：多半是免費方案沒有搜尋額度（一般對話可以、搜尋不行），一段時間內不再試，免得每次都白等
            _failed[tag] = time.monotonic() + (QUOTA_COOLDOWN - FAIL_COOLDOWN if "HTTP 429" in str(e) else 0)
            msg = re.sub(r"(key=|Bearer )\S+", r"\1***", str(e))
            errors.append(f"{_LABEL[c['kind']]}：{msg[:160]}")
            log.info("native search %s failed: %s", tag, msg[:200])
            continue
        if not res.get("answer") and not res.get("results"):
            errors.append(f"{_LABEL[c['kind']]}：沒有回傳結果")
            continue
        _failed.pop(tag, None)
        return {"ok": True, "engine": _LABEL[c["kind"]], "model": c["model"], **res}
    if errors:
        log.info("native search unavailable: %s", " | ".join(errors))
    return None
