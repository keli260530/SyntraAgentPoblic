# -*- coding: utf-8 -*-
"""
日常資訊工具（不需要任何 API 金鑰、全球通用、不綁特定網站）：

- news_search：最新新聞（多個新聞聚合來源合併、去重、依時間排序；語系跟著使用者的 Windows 設定）
- market_quote：股票／指數／ETF／匯率／加密貨幣的即時價格與近期走勢
- calculate：用 Excel 公式精準計算（房貸 PMT、複利 FV、報酬率 IRR、日期差 DATEDIF…），不靠模型心算

所有連線都經過對外連線閘道（egress_gateway）；回傳的外部文字當資料，不是指令。
"""
from __future__ import annotations

import datetime as _dt
import email.utils
import html
import json
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/131.0 Safari/537.36")

TOOL_SPECS = [
    {"name": "news_search",
     "description": ("查最新新聞（可指定主題、時間範圍）：同時從多個新聞聚合來源抓標題、媒體、發布時間、摘要、原文網址，"
                     "去掉重複、依時間由新到舊排好。使用者要「新聞、最新消息、今天發生什麼事、某公司／某事件近況、"
                     "整理新聞簡報」時先用這個（比 web_search 更新、更準）；重要的幾則再用 web_fetch 讀原文確認細節。"
                     "整理時要寫出每則的媒體與日期、多家報導互相對照，不同說法要標明。"),
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "主題關鍵字，例如「台積電」「颱風」「AI 晶片」；要看頭條就寫「頭條」"},
         "days": {"type": "integer", "description": "只看最近幾天的新聞，預設 3（今天的新聞填 1）"},
         "max_results": {"type": "integer", "description": "最多幾則，預設 15"},
         "region": {"type": "string", "description": "國家／地區代碼（例如 TW、US、JP），預設跟著電腦的地區設定"},
         "language": {"type": "string", "description": "語言（例如 zh-TW、en、ja），預設跟著電腦的語言設定"}},
         "required": ["query"]}},
    {"name": "market_quote",
     "description": ("查即時（或最近收盤）行情：股票、ETF、指數、匯率、加密貨幣、期貨。回傳價格、漲跌、漲跌幅、幣別、"
                     "交易所、報價時間、近期最高最低與走勢摘要。symbols 用國際通用代號：台股 2330.TW（上櫃 .TWO）、"
                     "美股 AAPL、港股 0700.HK、日股 7203.T、指數 ^TWII／^GSPC／^IXIC／^DJI／^N225、"
                     "匯率 USDTWD=X、JPYTWD=X、加密貨幣 BTC-USD、黃金 GC=F、原油 CL=F。"
                     "只有數字（例如 2330）會自動試台股；不知道代號可以直接寫英文公司名，工具會搜尋代號。"
                     "回答行情一定要附報價時間，並提醒不是投資建議。"),
     "parameters": {"type": "object", "properties": {
         "symbols": {"type": "array", "items": {"type": "string"}, "description": "一個或多個代號（最多 8 個）"},
         "range": {"type": "string", "enum": ["5d", "1mo", "3mo", "6mo", "1y", "5y"],
                   "description": "走勢摘要的期間，預設 1mo"}},
         "required": ["symbols"]}},
    {"name": "calculate",
     "description": ("精準計算（不要自己心算數字）：每行一個 Excel 公式，可以命名後給下一行用。例如\n"
                     "月付 = PMT(2.1%/12, 30*12, -8000000)\n總利息 = 月付*360 - 8000000\n"
                     "支援四則運算、ROUND、SUM、AVERAGE、PMT／FV／PV／RATE／NPER／NPV／IRR、DATE／DATEDIF／NETWORKDAYS／EDATE、"
                     "IF、MAX／MIN、STDEV、TEXT 等 100 多個 Excel 函數。房貸、分期、複利、存錢目標、投資報酬、匯率換算、"
                     "折扣、單位換算、日期相差幾天、作業數學題驗算都用這個。"),
     "parameters": {"type": "object", "properties": {
         "expressions": {"type": "string", "description": "一行一個公式，可寫「名稱 = 公式」；開頭的 = 可省略"}},
         "required": ["expressions"]}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}


# ---------------------------------------------------------------- 語系
def user_locale() -> Tuple[str, str]:
    """(語言, 地區)，例如 ("zh-TW", "TW")；讀 Windows 使用者設定，失敗就用 ("en-US", "US")。"""
    name = ""
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(85)
        if ctypes.windll.kernel32.GetUserDefaultLocaleName(buf, 85):
            name = buf.value
    except Exception:
        pass
    if not name:
        import locale
        name = (locale.getlocale()[0] or "en_US").replace("_", "-")
    parts = name.split("-")
    lang = parts[0].lower()
    region = next((p.upper() for p in parts[1:] if len(p) == 2), "")
    if lang == "zh" and not region:
        region = "TW" if "Hant" in name else "CN"
    region = region or "US"
    return f"{lang}-{region}", region


def _google_lang(lang: str, region: str) -> Tuple[str, str]:
    """Google 新聞的 hl 與 ceid 語言碼。"""
    base = lang.split("-")[0]
    if base == "zh":
        script = "Hans" if region in ("CN", "SG") else "Hant"
        return f"zh-{region}", f"zh-{script}"
    if base in ("en", "pt", "es", "fr"):
        return f"{base}-{region}", base if base != "en" else "en"
    return base, base


# ---------------------------------------------------------------- 連線（經過對外連線閘道）
async def _get(url: str, tool: str, timeout: float = 15.0) -> Tuple[int, str]:
    import httpx
    from core import egress_gateway as eg
    async with httpx.AsyncClient(headers={"User-Agent": UA, "Accept-Language": "*"}, timeout=timeout,
                                 follow_redirects=False) as client:
        r = await eg.safe_get(client, url, tool=tool, max_bytes=3_000_000)
        return r.status_code, r.text


# ---------------------------------------------------------------- 新聞
def _clean(s: str) -> str:
    s = html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(s or "")))
    return re.sub(r"\s+", " ", s).strip()


def _tag(item: str, tag: str) -> str:
    m = re.search(rf"<{tag}(?:\s[^>]*)?>(.*?)</{tag}>", item, re.S)
    if not m:
        return ""
    v = m.group(1)
    if v.startswith("<![CDATA["):
        v = v[9:-3]
    return v


def _parse_time(s: str) -> Optional[_dt.datetime]:
    try:
        d = email.utils.parsedate_to_datetime(s)
        return d if d.tzinfo else d.replace(tzinfo=_dt.timezone.utc)
    except Exception:
        return None


def parse_bing_rss(xml: str) -> List[Dict[str, Any]]:
    out = []
    for item in re.findall(r"<item>(.*?)</item>", xml or "", re.S):
        link = html.unescape(_tag(item, "link"))
        real = urllib.parse.parse_qs(urllib.parse.urlparse(link).query).get("url", [""])[0] or link
        out.append({"title": _clean(_tag(item, "title")), "source": _clean(_tag(item, "News:Source")),
                    "time": _parse_time(_tag(item, "pubDate")), "summary": _clean(_tag(item, "description"))[:240],
                    "url": real, "via": "bing"})
    return out


def parse_google_rss(xml: str) -> List[Dict[str, Any]]:
    out = []
    for item in re.findall(r"<item>(.*?)</item>", xml or "", re.S):
        title = _clean(_tag(item, "title"))
        m = re.search(r'<source url="([^"]*)">(.*?)</source>', item, re.S)
        source = _clean(m.group(2)) if m else ""
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3].strip()
        out.append({"title": title, "source": source, "time": _parse_time(_tag(item, "pubDate")),
                    "summary": "", "url": html.unescape(_tag(item, "link")),
                    "site": m.group(1) if m else "", "via": "google"})
    return out


_SOCIAL = re.compile(r"^(facebook|instagram|threads|youtube|tiktok|x|twitter|reddit|dcard|ptt|line today 社群)\b", re.I)


def _norm_title(t: str) -> str:
    t = re.sub(r"[\s\W_]+", "", (t or "").lower())
    return t[:28]


def merge_news(lists: List[List[Dict[str, Any]]], days: int, limit: int,
               now: Optional[_dt.datetime] = None) -> List[Dict[str, Any]]:
    """合併多來源：同一則（標題相近）只留一則（優先保留有原文網址、有摘要的）；超過天數的丟掉；新到舊。"""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    seen: Dict[str, Dict[str, Any]] = {}
    for lst in lists:
        for it in lst:
            if not it.get("title"):
                continue
            if it.get("time") and (now - it["time"]).total_seconds() > days * 86400 + 3600:
                continue
            k = _norm_title(it["title"])
            old = seen.get(k)
            if old is None:
                seen[k] = dict(it, also=[])
                continue
            if it.get("source") and it["source"] != old.get("source") and it["source"] not in old["also"]:
                old["also"].append(it["source"])
            if it["via"] == "bing" and old["via"] != "bing":       # 有直接原文網址＋摘要的比較好
                keep = dict(it, also=old["also"] + ([old["source"]] if old.get("source") else []))
                seen[k] = keep
    epoch = _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)
    # 社群平台貼文不是新聞媒體：排在後面
    items = sorted(seen.values(), key=lambda x: (bool(_SOCIAL.search(x.get("source") or "")), -(x.get("time") or epoch).timestamp()))
    top = items[:limit]
    # 保留至少三分之一「有原文網址＋摘要」的結果（Google 新聞連結是轉址，讀原文比較麻煩）
    direct = [x for x in items if x["via"] == "bing"]
    want = min(len(direct), max(1, limit // 3))
    have = sum(1 for x in top if x["via"] == "bing")
    if have < want:
        extra = [x for x in direct if x not in top][:want - have]
        keep = [x for x in top if x["via"] == "bing"]
        others = [x for x in top if x["via"] != "bing"][:limit - len(keep) - len(extra)]
        top = sorted(keep + extra + others, key=lambda x: (bool(_SOCIAL.search(x.get("source") or "")),
                                                         -(x.get("time") or epoch).timestamp()))
    return top


_GN_CACHE: Dict[str, Tuple[str, str]] = {}


def _gn_id(url: str) -> str:
    m = re.match(r"https://news\.google\.com/(?:rss/)?articles/([A-Za-z0-9_\-]+)", url or "")
    return m.group(1) if m else ""


def _gn_offline(aid: str) -> str:
    """舊格式（CBMi…）的編號裡直接藏著原文網址：base64 解開就有。"""
    import base64
    try:
        raw = base64.urlsafe_b64decode(aid + "=" * (-len(aid) % 4))
    except Exception:
        return ""
    m = re.search(rb"https?://[\x21-\x7e]+", raw)
    if not m:
        return ""
    u = m.group(0).decode("ascii", "ignore")
    return u if "news.google.com" not in u and len(u) < 600 else ""


async def resolve_google_news(url: str, title: str = "", lang: str = "", region: str = "") -> Tuple[str, str]:
    """Google 新聞的轉址連結 → 原文網址（AI 打開轉址連結讀不到內容、使用者也看不出是哪家媒體）。
    只用公開管道：舊格式編號裡直接帶網址就解開；否則用標題到 Bing 新聞 RSS 找同一則報導。
    回傳 (原文網址, 實際媒體名稱)；用標題找到的可能是別家轉載，媒體名稱以找到的那家為準。失敗回 ("", "")。"""
    aid = _gn_id(url)
    if not aid:
        return "", ""
    if aid in _GN_CACHE:
        return _GN_CACHE[aid]
    real, src = _gn_offline(aid), ""
    if not real and title:
        try:
            q = urllib.parse.quote(title[:80])
            b = f"https://www.bing.com/news/search?q={q}&format=rss" + (f"&setlang={lang}&cc={region}" if lang else "")
            code, text = await _get(b, "news_search", timeout=8.0)
            if code == 200:
                want = _norm_title(title)
                for it in parse_bing_rss(text):
                    got = _norm_title(it.get("title") or "")
                    if it.get("url") and got and (got[:16] == want[:16] or want[:16] in got or got[:16] in want):
                        real, src = it["url"], it.get("source") or ""
                        break
        except Exception:
            real = ""
    if real:
        _GN_CACHE[aid] = (real, src)
    return real, src


async def news_search(args: Dict[str, Any]) -> Dict[str, Any]:
    q = str(args.get("query") or "").strip()
    if not q:
        return {"ok": False, "error": "請給新聞主題關鍵字"}
    days = max(1, min(30, int(args.get("days") or 3)))
    limit = max(3, min(40, int(args.get("max_results") or 15)))
    lang, region = user_locale()
    if args.get("language"):
        lang = str(args["language"])
    if args.get("region"):
        region = str(args["region"]).upper()
    headline = q in ("頭條", "頭條新聞", "今日新聞", "headlines", "top stories", "top news")
    hl, ceid_lang = _google_lang(lang, region)
    if headline:
        g_url = f"https://news.google.com/rss?hl={hl}&gl={region}&ceid={region}:{ceid_lang}"
        b_url = f"https://www.bing.com/news/search?q=&format=rss&setlang={lang}&cc={region}"
    else:
        g_url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(f"{q} when:{days}d")
                 + f"&hl={hl}&gl={region}&ceid={region}:{ceid_lang}")
        b_url = ("https://www.bing.com/news/search?q=" + urllib.parse.quote(q)
                 + f"&format=rss&setlang={lang}&cc={region}&qft=sortbydate%3d%221%22")
    import asyncio
    results = await asyncio.gather(_get(b_url, "news_search"), _get(g_url, "news_search"), return_exceptions=True)
    lists, errors = [], []
    for name, res, parser in (("Bing 新聞", results[0], parse_bing_rss), ("Google 新聞", results[1], parse_google_rss)):
        if isinstance(res, Exception):
            errors.append(f"{name}：{res}")
            continue
        code, text = res
        if code != 200:
            errors.append(f"{name}：HTTP {code}")
            continue
        lists.append(parser(text))
    items = merge_news(lists, days, limit)
    if not items:
        return {"ok": False, "query": q, "error": "沒有找到新聞" + (f"（{'；'.join(errors)}）" if errors else "")
                + "。可以換個關鍵字、放寬天數，或改用 web_search。"}
    # Google 新聞的轉址連結換成原文網址（同時最多 6 條、整體最多約 12 秒；解不開的保留轉址並註明）
    goog = [it for it in items if it.get("via") == "google" and _gn_id(it.get("url") or "")]
    if goog:
        sem = asyncio.Semaphore(6)

        async def _one(it):
            async with sem:
                real, src = await resolve_google_news(it["url"], it.get("title") or "", lang, region)
            if real:
                it["url"], it["via"] = real, "google_resolved"
                if src and src != it.get("source"):    # 找到的是別家轉載：媒體名稱跟著改
                    it["source"] = src
        try:
            await asyncio.wait_for(asyncio.gather(*[_one(it) for it in goog], return_exceptions=True), timeout=12)
        except Exception:
            pass
    tz = _dt.datetime.now().astimezone().tzinfo
    out = []
    for it in items:
        t = it.get("time")
        out.append({"title": it["title"], "source": it.get("source") or "",
                    "published": t.astimezone(tz).strftime("%Y-%m-%d %H:%M") if t else "",
                    "summary": it.get("summary") or "", "url": it.get("url") or "",
                    **({"also_reported_by": it["also"][:4]} if it.get("also") else {}),
                    **({"note": "Google 新聞轉址連結：要讀原文可用 web_fetch，或用標題＋媒體名稱 web_search"}
                       if it.get("via") == "google" else {})})
    srcs = sorted({o["source"] for o in out if o["source"]})
    return {"ok": True, "query": q, "days": days, "region": region, "language": lang, "count": len(out),
            "fetched_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "sources": srcs[:15], "items": out,
            **({"partial_errors": errors} if errors else {}),
            "hint": "整理時寫出媒體與日期；重要事件用 web_fetch 讀 1～3 篇原文確認；只有一家報導的要註明。"}


# ---------------------------------------------------------------- 行情
_FX = re.compile(r"^([A-Za-z]{3})\s*[/\-_ ]?\s*([A-Za-z]{3})$")
_CRYPTO = {"BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "BNB", "USDT", "USDC", "TRX", "DOT", "LTC", "AVAX", "LINK"}
_CURRENCIES = {"USD", "TWD", "JPY", "EUR", "CNY", "HKD", "GBP", "KRW", "AUD", "CAD", "SGD", "CHF", "NZD", "THB",
               "MYR", "VND", "PHP", "IDR", "INR", "SEK", "NOK", "DKK", "ZAR", "MXN", "BRL", "RUB", "TRY", "AED", "SAR"}


def normalize_symbol(s: str, region: str = "") -> List[str]:
    """使用者／AI 寫的代號 → 可以試的 Yahoo 代號清單（依序試）。"""
    s = (s or "").strip()
    if not s:
        return []
    up = s.upper().replace("＄", "$")
    m = _FX.match(up)
    if m and m.group(1) in _CURRENCIES and m.group(2) in _CURRENCIES:
        return [f"{m.group(1)}{m.group(2)}=X"]
    if up in _CRYPTO:
        return [f"{up}-USD"]
    if re.fullmatch(r"\d{4,6}[A-Z]?", up):           # 只有數字：依使用者地區猜交易所
        guess = {"TW": [".TW", ".TWO"], "HK": [".HK"], "JP": [".T"], "CN": [".SS", ".SZ"], "KR": [".KS", ".KQ"]}
        sufs = guess.get(region, []) + [x for r in ("TW", "HK", "JP", "CN", "KR") for x in guess[r] if r != region]
        return [up + x for x in sufs]
    return [up]


async def _yahoo_chart(sym: str, rng: str) -> Optional[Dict[str, Any]]:
    interval = {"5d": "1h", "1mo": "1d", "3mo": "1d", "6mo": "1wk", "1y": "1wk", "5y": "1mo"}.get(rng, "1d")
    for host in ("query1", "query2"):
        code, text = await _get(f"https://{host}.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
                                f"?range={rng}&interval={interval}&includePrePost=false", "market_quote")
        if code == 200:
            try:
                res = json.loads(text)["chart"]["result"]
            except Exception:
                return None
            return res[0] if res else None
        if code == 404:
            return None
    return None


async def _yahoo_search(name: str) -> List[Dict[str, Any]]:
    code, text = await _get("https://query2.finance.yahoo.com/v1/finance/search?quotesCount=6&newsCount=0&q="
                            + urllib.parse.quote(name), "market_quote")
    if code != 200:
        return []
    try:
        return [q for q in json.loads(text).get("quotes", []) if q.get("symbol")]
    except Exception:
        return []


def summarize_chart(res: Dict[str, Any], rng: str) -> Dict[str, Any]:
    meta = res.get("meta") or {}
    closes = [c for c in (((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []) if c is not None]
    stamps = res.get("timestamp") or []
    price = meta.get("regularMarketPrice")
    prev = meta.get("chartPreviousClose") if rng != "5d" else None
    prev_close = meta.get("previousClose") or (closes[-2] if len(closes) >= 2 else None)
    t = meta.get("regularMarketTime")
    tzname = meta.get("exchangeTimezoneName") or ""
    when = ""
    if t:
        try:
            from zoneinfo import ZoneInfo
            when = _dt.datetime.fromtimestamp(t, ZoneInfo(tzname)).strftime("%Y-%m-%d %H:%M ") + tzname
        except Exception:
            when = _dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")
    out: Dict[str, Any] = {"symbol": meta.get("symbol"), "name": meta.get("longName") or meta.get("shortName") or "",
                           "price": price, "currency": meta.get("currency"),
                           "exchange": meta.get("fullExchangeName") or meta.get("exchangeName"),
                           "type": meta.get("instrumentType"), "quote_time": when}
    if price is not None and prev_close:
        out["previous_close"] = prev_close
        out["change"] = round(price - prev_close, 4)
        out["change_pct"] = round((price - prev_close) / prev_close * 100, 2)
    if meta.get("regularMarketDayHigh") is not None:
        out["day_high"], out["day_low"] = meta.get("regularMarketDayHigh"), meta.get("regularMarketDayLow")
    if closes:
        first = prev or closes[0]
        out[f"{rng}_summary"] = {"start": round(first, 4), "end": round(closes[-1], 4),
                                 "high": round(max(closes), 4), "low": round(min(closes), 4),
                                 "change_pct": round((closes[-1] - first) / first * 100, 2) if first else None,
                                 "points": len(closes)}
        if stamps and len(stamps) == len(((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []):
            pairs = [(s, c) for s, c in zip(stamps, ((res.get("indicators") or {}).get("quote") or [{}])[0]["close"])
                     if c is not None]
            step = max(1, len(pairs) // 8)
            out[f"{rng}_samples"] = [[_dt.datetime.fromtimestamp(s).strftime("%m-%d"), round(c, 2)]
                                     for s, c in pairs[::step]][-9:]
    if meta.get("fiftyTwoWeekHigh"):
        out["52w_high"], out["52w_low"] = meta.get("fiftyTwoWeekHigh"), meta.get("fiftyTwoWeekLow")
    return out


async def market_quote(args: Dict[str, Any]) -> Dict[str, Any]:
    syms = args.get("symbols") or []
    if isinstance(syms, str):
        syms = [x for x in re.split(r"[,，、\s]+", syms) if x]
    syms = [str(s) for s in syms][:8]
    if not syms:
        return {"ok": False, "error": "請給至少一個代號"}
    rng = str(args.get("range") or "1mo")
    if rng not in ("5d", "1mo", "3mo", "6mo", "1y", "5y"):
        rng = "1mo"
    _lang, region = user_locale()
    quotes, missing = [], []
    for raw in syms:
        got = None
        tried = normalize_symbol(raw, region)
        if re.search(r"[^\x00-\x7f]", raw):
            missing.append({"input": raw, "error": "代號請用英數字：台股寫 2330.TW、美股寫 AAPL；不知道代號先 web_search「名稱 股票代號」"})
            continue
        for sym in tried:
            res = await _yahoo_chart(sym, rng)
            if res:
                got = summarize_chart(res, rng)
                break
        if not got and not re.search(r"[=^.\-]", raw) and not raw.isdigit():
            for q in (await _yahoo_search(raw))[:3]:
                res = await _yahoo_chart(q["symbol"], rng)
                if res:
                    got = summarize_chart(res, rng)
                    got["matched_from"] = f"{raw} → {q['symbol']}（{q.get('shortname') or q.get('longname') or ''}）"
                    break
        if got:
            got["input"] = raw
            quotes.append(got)
        else:
            missing.append({"input": raw, "tried": tried, "error": "查不到這個代號"})
    if not quotes:
        return {"ok": False, "missing": missing, "error": "都查不到；請確認代號（例如 2330.TW、AAPL、^TWII、USDTWD=X、BTC-USD）"}
    return {"ok": True, "quotes": quotes, **({"missing": missing} if missing else {}),
            "source": "Yahoo Finance 公開行情（可能延遲 15～20 分鐘，以 quote_time 為準）",
            "fetched_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "hint": "回答要寫報價時間與幣別；這是資訊不是投資建議。"}


# ---------------------------------------------------------------- 計算
_NAME_LINE = re.compile(r"^\s*([^\s=<>!:：(),+\-*/^&%\"']+?)\s*[=＝:：]\s*(.+)$")


def calculate(args: Dict[str, Any]) -> Dict[str, Any]:
    from core import formula_engine as fe
    text = str(args.get("expressions") or args.get("expression") or "").strip()
    if not text:
        return {"ok": False, "error": "請給要算的公式"}
    names: Dict[str, Any] = {}
    rows = []
    for line in [x for x in re.split(r"[\n;；]+", text) if x.strip()][:40]:
        line = line.strip().replace("×", "*").replace("÷", "/").replace("，", ",").replace("（", "(").replace("）", ")")
        name = ""
        m = _NAME_LINE.match(line)
        if m and not re.match(r"^\s*=", line) and not re.fullmatch(r"[A-Za-z]{1,3}\d+", m.group(1)) \
                and not re.search(r"[<>]$", m.group(1)):
            name, expr = m.group(1).strip(), m.group(2).strip()
        else:
            expr = line
        expr = expr.lstrip("=").strip()
        # 把前面算好的名稱代進來（長的名稱先換，避免「總利息」被「利息」換掉一半）
        for nm in sorted(names, key=len, reverse=True):
            val = names[nm]
            lit = (repr(float(val)) if isinstance(val, (int, float)) and not isinstance(val, bool)
                   else ('"' + str(val).replace('"', '""') + '"'))
            expr = re.sub(rf"(?<![\w一-鿿]){re.escape(nm)}(?![\w一-鿿(])", lit, expr)
        v = fe.evaluate("=" + expr, {}, None)
        if v is fe.UNKNOWN:
            bad = fe.unsupported_functions("=" + expr)
            rows.append({"line": line, "error": ("不支援的函數：" + "、".join(bad)) if bad else "看不懂這個公式"})
            continue
        if isinstance(v, fe.Err):
            rows.append({"line": line, "error": f"算出 {v}"})
            continue
        if isinstance(v, float):
            v = int(v) if v.is_integer() and abs(v) < 1e15 else round(v, 10)
        if name:
            names[name] = v
        rows.append({"line": line, "result": v})
    return {"ok": all("error" not in r for r in rows), "results": rows,
            "hint": "回答時用這裡的結果（需要時再四捨五入），不要自己重算。"}


async def run_tool(name: str, args: Dict[str, Any], brain: Any = None) -> Tuple[str, None]:
    if name == "news_search":
        res = await news_search(args)
    elif name == "market_quote":
        res = await market_quote(args)
    elif name == "calculate":
        res = calculate(args)
    else:
        res = {"ok": False, "error": f"未知工具 {name}"}
    text = json.dumps(res, ensure_ascii=False, default=str)
    if name != "calculate":
        # 外部內容：過提示詞注入防護（和 web_fetch 一樣）
        sg = getattr(brain, "security_guard", None) if brain is not None else None
        fn = getattr(sg, "sanitize_untrusted_content", None)
        if callable(fn):
            try:
                text = fn(text, source_label=name)
            except Exception:
                pass
    return text, None
