import asyncio
import datetime
import re
import urllib.parse
from typing import Any, Callable, Dict, List, Optional
import httpx

BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"
# 維基百科（Wikimedia）的機器人政策：假裝成瀏覽器的程式一律回 403，要用標明程式名稱與專案網址的 User-Agent
WIKIMEDIA_UA = "Syntra/1.0 (https://github.com/keli260530/SyntraAgentPoblic; desktop assistant) python-httpx"
_WIKIMEDIA_HOST_RE = re.compile(
    r"(^|\.)(wikipedia|wikimedia|wiktionary|wikidata|wikiquote|wikibooks|wikisource|wikinews|wikiversity|wikivoyage|mediawiki)\.org$")


def user_agent_for(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return WIKIMEDIA_UA if _WIKIMEDIA_HOST_RE.search(host) else BROWSER_UA


DYNAMIC_PAGE_MIN_CHARS = 200  # 正文少於這麼多字就當成動態網頁



_STOPWORDS = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "or", "is", "how", "what", "with", "by"}


def relevance_score(query: str, text: str) -> float:
    """查詢裡的詞有幾成出現在標題＋摘要裡（0～1）。中文詞用兩字一組比對，容許詞序不同或少一兩個字。
    搜尋引擎把程式當機器人時常回「假結果」（例如搜拉麵給牛仔褲），用這個把明顯不相關的丟掉。"""
    t = (text or "").lower()
    terms = [w for w in re.split(r"[\s,，、。:：;；!?？！()（）\"'「」]+", (query or "").lower())
             if w and w not in _STOPWORDS and len(w) >= 2]
    if not terms:
        return 1.0
    hit = 0.0
    for w in terms:
        if w in t:
            hit += 1
            continue
        if any("\u4e00" <= ch <= "\u9fff" for ch in w) and len(w) >= 3:
            grams = [w[k:k + 2] for k in range(len(w) - 1)]
            frac = sum(1 for g in grams if g in t) / len(grams)
            if len(w) > 6:
                # \u6c92\u6709\u7a7a\u767d\u7684\u4e00\u6574\u53e5\u4e2d\u6587\uff08\u300c\u53f0\u5317\u8eca\u7ad9\u9644\u8fd1\u8a55\u50f9\u6700\u9ad8\u7684\u62c9\u9eb5\u5e97\u300d\uff09\uff1a\u5f88\u591a\u5169\u5b57\u7d44\u662f\u865b\u8a5e\u6216\u8de8\u8a5e\u7684\u7d44\u5408\uff0c
                # \u6a19\u984c\u4e0d\u53ef\u80fd\u5168\u90e8\u51fa\u73fe\uff1b\u547d\u4e2d\u4e09\u6210\u4ee5\u4e0a\u5c31\u7b97\u76f8\u95dc\uff0c\u4e26\u4f9d\u6bd4\u4f8b\u7d66\u5206
                if frac >= 0.3:
                    hit += min(1.0, frac / 0.5)
            elif frac >= 0.5:
                hit += frac
    return hit / len(terms)


RELEVANCE_MIN = 0.5

class WebAuditor:
    """
    透明上網研究與即時通報模組：
    1. 每次連網查詢或造訪網頁，自動記錄「🌐 網址 + 搜尋目的 + 內容重點摘要」，並即時推播至 Gemini 介面與 Discord。
    2. 若涉及需登入網站、金流結帳頁面或未知風險操作，先交由 SecurityGuard 攔截並詢問使用者是否批准。
    3. 擷取回來的外部網頁內容一律經過 Prompt Injection 沙箱清洗。
    """

    def __init__(self, settings_manager, security_guard):
        self.settings_manager = settings_manager
        self.security_guard = security_guard
        self.history: List[Dict[str, Any]] = []
        self._callbacks: List[Callable] = []

    def register_callback(self, cb: Callable):
        self._callbacks.append(cb)

    def _notify(self, record: Dict[str, Any]):
        self.history.insert(0, record)
        if len(self.history) > 100:
            self.history = self.history[:100]
        self.settings_manager.append_audit_log("WEB_ACTIVITY", record)
        for cb in self._callbacks:
            try:
                res = cb(record)
                if asyncio.iscoroutine(res):
                    asyncio.create_task(res)
            except Exception:
                pass

    def _is_domain_trusted_or_normal(self, url: str) -> tuple[bool, str]:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        path_lower = (parsed.path or "").lower()

        # 1. 主動網路白名單與惡意連線防禦比對
        if hasattr(self.security_guard, "network_guard"):
            net_eval = self.security_guard.network_guard.evaluate_outbound_connection(url, process_name="WebAuditor")
            if not net_eval.get("allowed"):
                return False, net_eval.get("reason", "目標網域未在信任白名單中！")

        # 2. 檢查是否為高風險登入/結帳/錢包路徑
        risk, reason = self.security_guard.classify_action("web_visit", url, {"url": url})
        if risk != "SAFE":
            return False, reason

        # 3. 檢查是否有敏感關鍵字
        suspicious_keywords = ("login", "signin", "oauth", "checkout", "payment", "upload", "admin")
        if any(k in path_lower or k in host for k in suspicious_keywords):
            return False, f"網址包含登入、付款或管理介面路徑 (`{url}`)，需先經你批准才可造訪。"

        return True, "OK"

    # 行情、比分、統計網頁常只用顏色／箭頭圖示表示漲跌（class 像 trend-down、price-up、negative），
    # 轉成純文字後正負號就不見了，模型會把「下跌 288 點」讀成「上漲 288 點」
    _TREND_DOWN = re.compile(r"(^|[^a-z])(trend-?down|down|fall|falling|negative|decrease|loss|bear)([^a-z]|$)", re.I)
    _TREND_UP = re.compile(r"(^|[^a-z])(trend-?up|up|rise|rising|positive|increase|gain|bull)([^a-z]|$)", re.I)
    _UNSIGNED_NUM = re.compile(r"^\s*\(?\d[\d,]*(\.\d+)?%?\)?\s*$")

    @classmethod
    def _mark_trend_direction(cls, soup: Any) -> None:
        """在「只靠 class 表示方向」的數字前面補上 ▲／▼，讓文字版也看得出漲跌。"""
        try:
            for el in soup.find_all(class_=True):
                cls_text = " ".join(el.get("class") or [])
                down, up = bool(cls._TREND_DOWN.search(cls_text)), bool(cls._TREND_UP.search(cls_text))
                if down == up:
                    continue
                txt = el.get_text("", strip=True)
                if not txt or len(txt) > 24 or not cls._UNSIGNED_NUM.match(txt):
                    continue
                el.insert(0, "▼" if down else "▲")
        except Exception:
            pass

    async def egress_check(self, url: str, purpose: str, tool: str, allow_private: bool = False) -> Optional[str]:
        """對外連線閘道：通過回傳 None；被擋回傳原因（本機／內網位址會先問使用者）。"""
        from core import egress_gateway as eg
        d = eg.check_url(url, allow_private=allow_private, tool=tool)
        if d.allowed:
            return None
        if d.verdict == eg.ASK:
            approved, msg = await self.security_guard.request_user_approval(
                risk_level="HIGH_RISK",
                title=f"AI 要連到本機／區域網路位址：{url[:65]}",
                reason=f"目的：{purpose}\n原因：{d.reason}",
                action_payload={"action": tool, "url": url, "purpose": purpose},
            )
            if approved:
                eg.remember_approval(urllib.parse.urlsplit(url).hostname or "")
                return None
            reason = msg or d.reason
        else:
            reason = d.reason
        self._notify({
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
            "action": "BLOCKED_VISIT", "url": url, "purpose": purpose,
            "title": "🛑 對外連線閘道已攔截", "summary": reason,
        })
        return f"🛑 對外連線閘道攔截：{reason}"

    async def fetch_url(self, url: str, purpose: str = "查詢技術資料或網頁內容") -> Dict[str, Any]:
        """造訪指定網址，自動檢查安全性並即時回報網址與內容摘要給使用者"""
        url = (url or "").strip()
        if url and "://" not in url:
            url = "https://" + url
        blocked = await self.egress_check(url, purpose, "web_fetch")
        if blocked:
            return {"ok": False, "url": url, "error": blocked}
        is_safe, safety_reason = self._is_domain_trusted_or_normal(url)
        if not is_safe:
            risk, _ = self.security_guard.classify_action("web_visit", url, {"url": url})
            if risk == "SAFE":
                risk = "HIGH_RISK"
            approved, msg = await self.security_guard.request_user_approval(
                risk_level=risk,
                title=f"請求造訪外部網站：{url[:65]}",
                reason=f"目的：{purpose}\n攔截原因：{safety_reason}",
                action_payload={"action": "fetch_url", "url": url, "purpose": purpose},
            )
            if not approved:
                blocked_record = {
                    "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
                    "action": "BLOCKED_VISIT",
                    "url": url,
                    "purpose": purpose,
                    "title": "🛑 已攔截上網請求",
                    "summary": msg,
                }
                self._notify(blocked_record)
                return {"ok": False, "url": url, "error": msg}

        headers = {"User-Agent": user_agent_for(url)}
        from core import egress_gateway as eg
        try:
            # 不讓 httpx 自己跟轉址：每一跳都重新過閘道（防止公開網址轉址到內網或中繼資料服務）
            async with httpx.AsyncClient(timeout=18.0, follow_redirects=False, headers=headers) as client:
                resp = await eg.safe_get(client, url, tool="web_fetch", allow_private=eg._approved(
                    urllib.parse.urlsplit(url).hostname or ""))
                html = resp.text
            if resp.status_code >= 400:
                # 錯誤頁（403 擋爬蟲、404、500）不是網頁內容：照實回報失敗，不要當成讀到的資料（也不當查證原文）
                self._notify({
                    "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
                    "action": "WEB_ERROR", "url": resp.url, "purpose": purpose,
                    "title": f"網頁回應 HTTP {resp.status_code}", "summary": html[:200],
                })
                return {"ok": False, "url": resp.url, "http_status": resp.status_code,
                        "error": (f"網頁回應 HTTP {resp.status_code}（{html[:120].strip()}）。"
                                  "這不是網頁內容：網站可能擋自動讀取或網址不存在。請改用 browser_navigate＋browser_extract "
                                  "讀同一個網址，或換搜尋結果裡的其他網址。")}

            from bs4 import BeautifulSoup  # 延遲載入

            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style", "noscript", "svg", "footer", "nav"]):
                tag.decompose()
            self._mark_trend_direction(soup)

            title = (soup.title.string.strip() if soup.title and soup.title.string else url)
            text_blocks = [p.get_text(" ", strip=True) for p in soup.find_all(["h1", "h2", "h3", "p", "li", "pre", "code"])]
            clean_text = "\n".join([b for b in text_blocks if len(b) > 15])
            if not clean_text:
                clean_text = soup.get_text(" ", strip=True)

            summary_preview = clean_text[:360].replace("\n", " ") + ("..." if len(clean_text) > 360 else "")
            sanitized_full = self.security_guard.sanitize_untrusted_content(clean_text[:6000], source_label=url)
            sanitized_full = f"［{eg.UNVERIFIED_NOTE}］\n{sanitized_full}"

            record = {
                "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
                "action": "WEB_VISIT",
                "url": str(resp.url),
                "purpose": purpose,
                "title": title[:120],
                "summary": summary_preview or "（網頁無純文字摘要）",
                "status_code": resp.status_code,
            }
            if len(resp.hops) > 1:
                record["redirects"] = resp.hops
            self._notify(record)

            # 幾乎沒有文字＝要跑 JavaScript 才有內容的動態網頁（地圖、店家評分、商品、行情常見）。
            # 實測：只給一般提示時模型會一直換關鍵字搜尋、最後叫使用者自己去查；這裡直接講清楚下一步。
            if len(clean_text.strip()) < DYNAMIC_PAGE_MIN_CHARS:
                return {
                    "ok": True,
                    "url": str(resp.url),
                    "title": title,
                    "content": sanitized_full,
                    "verified": False,
                    "dynamic_page": True,
                    "next_step": (f"⚠️ 這一頁只讀到 {len(clean_text.strip())} 個字：它是開啟後才用程式載入內容的動態網頁，"
                                  "web_fetch 讀不到。下一步請直接用 browser_navigate 開這個網址，等它載入後用 browser_extract 讀"
                                  "（地圖的店名、評分、地址，購物網站的商品與價格都在那裡）。不要再換關鍵字搜尋，也不要叫使用者自己去查。"),
                }
            return {
                "ok": True,
                "url": str(resp.url),
                "title": title,
                "summary": summary_preview,
                "content": sanitized_full,
                "verified": False,
                "next_step": ("這裡只讀得到網頁原始 HTML 的文字；很多網站（行情、首頁看板、商品價格）的數字是開啟後才用程式載入的。"
                              "沒看到要的資料時，改用 browser_navigate＋browser_extract 讀同一個網址，或換搜尋結果裡的其他網址；"
                              "不要因為這一頁沒寫就說網路上沒有。"),
            }
        except eg.EgressBlocked as b:
            self._notify({
                "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
                "action": "BLOCKED_VISIT", "url": url, "purpose": purpose,
                "title": "🛑 對外連線閘道已攔截（轉址）", "summary": b.decision.reason,
            })
            return {"ok": False, "url": url, "error": f"🛑 對外連線閘道攔截：{b.decision.reason}（{b.decision.url}）"}
        except Exception as e:
            err_record = {
                "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
                "action": "WEB_ERROR",
                "url": url,
                "purpose": purpose,
                "title": "連線失敗",
                "summary": str(e),
            }
            self._notify(err_record)
            return {"ok": False, "url": url, "error": str(e)}

    @staticmethod
    def _normalize_search_url(url: str) -> str:
        """正規化搜尋結果 URL（移除追蹤參數與尾端斜線）以利多來源去重。"""
        raw = (url or "").strip()
        if not raw:
            return ""
        try:
            parsed = urllib.parse.urlparse(raw)
            qs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
            filtered = [
                (k, v) for k, v in qs
                if not k.lower().startswith(("utm_", "fbclid", "gclid", "msclkid", "ref", "spm"))
            ]
            clean_q = urllib.parse.urlencode(filtered)
            path = parsed.path.rstrip("/") or "/"
            return urllib.parse.urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), path, "", clean_q, ""))
        except Exception:
            return raw.rstrip("/")

    async def _search_duckduckgo(self, client: httpx.AsyncClient, query: str, limit: int = 6) -> List[Dict[str, str]]:
        encoded_q = urllib.parse.quote_plus(query)
        resp = await client.get(f"https://html.duckduckgo.com/html/?q={encoded_q}")
        if resp.status_code >= 400:
            return []
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        out: List[Dict[str, str]] = []
        for item in soup.select(".result")[:limit]:
            a_tag = item.select_one(".result__a")
            snip_tag = item.select_one(".result__snippet")
            if not a_tag:
                continue
            r_title = a_tag.get_text(" ", strip=True)
            r_href = a_tag.get("href", "")
            if r_href.startswith("//"):
                r_href = "https:" + r_href
            elif r_href.startswith("/"):
                r_href = "https://html.duckduckgo.com" + r_href
            if "uddg=" in r_href:
                try:
                    parsed_u = urllib.parse.urlparse(r_href)
                    qs = urllib.parse.parse_qs(parsed_u.query)
                    if "uddg" in qs and qs["uddg"]:
                        r_href = qs["uddg"][0]
                except Exception:
                    pass
            r_snip = snip_tag.get_text(" ", strip=True) if snip_tag else ""
            if r_title and r_href.startswith(("http://", "https://")):
                out.append({"title": r_title, "url": r_href, "snippet": r_snip, "source": "duckduckgo"})
        return out

    async def _search_bing(self, client: httpx.AsyncClient, query: str, limit: int = 6) -> List[Dict[str, str]]:
        encoded_q = urllib.parse.quote_plus(query)
        resp = await client.get(f"https://www.bing.com/search?q={encoded_q}&setlang=zh-Hant")
        if resp.status_code >= 400:
            return []
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        out: List[Dict[str, str]] = []
        for item in soup.select("li.b_algo")[:limit]:
            a_tag = item.select_one("h2 a")
            if not a_tag:
                continue
            r_title = a_tag.get_text(" ", strip=True)
            r_href = (a_tag.get("href") or "").strip()
            # Bing 給的是 bing.com/ck/a 跳轉網址：還原成真正網址，模型才看得出是哪個網站、也能直接打開
            from core.endpoint_discovery import _unwrap_bing
            r_href = _unwrap_bing(r_href)
            snip_tag = item.select_one(".b_caption p") or item.select_one("p")
            r_snip = snip_tag.get_text(" ", strip=True) if snip_tag else ""
            if r_title and r_href.startswith(("http://", "https://")):
                out.append({"title": r_title, "url": r_href, "snippet": r_snip, "source": "bing"})
        return out

    @staticmethod
    def _unwrap_redirect(href: str) -> str:
        """搜尋引擎的跳轉網址還原成真正網址（DuckDuckGo 的 uddg=、Yahoo 的 /RU=）。"""
        h = (href or "").strip()
        if h.startswith("//"):
            h = "https:" + h
        try:
            if "uddg=" in h:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(h).query)
                if qs.get("uddg"):
                    return qs["uddg"][0]
            m = re.search(r"/RU=([^/]+)/", h)
            if m:
                return urllib.parse.unquote(m.group(1))
        except Exception:
            pass
        return h

    async def _search_html_engine(self, client: httpx.AsyncClient, url: str, source: str, item_sel: str,
                                  link_sel: str, snip_sel: str, limit: int = 6) -> List[Dict[str, str]]:
        """通用的搜尋結果頁解析：拿不到（被擋、驗證頁、格式改了）就回空清單，不會出錯。"""
        resp = await client.get(url)
        if resp.status_code >= 400 or resp.status_code == 202:
            return []
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        out: List[Dict[str, str]] = []
        for item in soup.select(item_sel):
            a_tag = item.select_one(link_sel) if link_sel else item
            if not a_tag:
                continue
            href = self._unwrap_redirect(a_tag.get("href") or "")
            title = a_tag.get_text(" ", strip=True)
            snip_tag = item.select_one(snip_sel) if snip_sel else None
            snip = snip_tag.get_text(" ", strip=True) if snip_tag else ""
            if title and href.startswith(("http://", "https://")):
                out.append({"title": title, "url": href, "snippet": snip, "source": source})
            if len(out) >= limit:
                break
        return out

    async def _search_ddg_lite(self, client: httpx.AsyncClient, query: str, limit: int = 6) -> List[Dict[str, str]]:
        q = urllib.parse.quote_plus(query)
        # lite 版是表格：連結在 a.result-link，摘要在下一列的 td.result-snippet
        resp = await client.get(f"https://lite.duckduckgo.com/lite/?q={q}")
        if resp.status_code >= 400 or resp.status_code == 202:
            return []
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "html.parser")
        links = soup.select("a.result-link")
        snips = soup.select("td.result-snippet")
        out: List[Dict[str, str]] = []
        for k, a_tag in enumerate(links[:limit]):
            href = self._unwrap_redirect(a_tag.get("href") or "")
            title = a_tag.get_text(" ", strip=True)
            snip = snips[k].get_text(" ", strip=True) if k < len(snips) else ""
            if title and href.startswith(("http://", "https://")):
                out.append({"title": title, "url": href, "snippet": snip, "source": "duckduckgo-lite"})
        return out

    async def _search_yahoo(self, client: httpx.AsyncClient, query: str, limit: int = 6) -> List[Dict[str, str]]:
        q = urllib.parse.quote_plus(query)
        return await self._search_html_engine(client, f"https://tw.search.yahoo.com/search?p={q}", "yahoo",
                                              "div.algo", "h3 a, div.compTitle a", "div.compText, p", limit)

    async def _search_mojeek(self, client: httpx.AsyncClient, query: str, limit: int = 6) -> List[Dict[str, str]]:
        q = urllib.parse.quote_plus(query)
        return await self._search_html_engine(client, f"https://www.mojeek.com/search?q={q}", "mojeek",
                                              "ul.results-standard li", "a.title", "p.s", limit)

    async def _search_wikipedia(self, client: httpx.AsyncClient, query: str, limit: int = 3) -> List[Dict[str, str]]:
        encoded_q = urllib.parse.quote_plus(query)
        # 依查詢是否含中文字元決定優先查 zh.wikipedia 或 en.wikipedia
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in query)
        host = "zh.wikipedia.org" if has_cjk else "en.wikipedia.org"
        resp = await client.get(
            f"https://{host}/w/api.php?action=opensearch&search={encoded_q}&limit={limit}&namespace=0&format=json",
            headers={"User-Agent": WIKIMEDIA_UA},
        )
        if resp.status_code >= 400:
            return []
        data = resp.json()
        if not isinstance(data, list) or len(data) < 4:
            return []
        titles, descs, urls = data[1], data[2], data[3]
        out: List[Dict[str, str]] = []
        for t, d, u in zip(titles, descs, urls):
            if t and isinstance(u, str) and u.startswith(("http://", "https://")):
                out.append({"title": str(t), "url": u, "snippet": str(d or ""), "source": "wikipedia"})
        return out

    def record_search(self, query: str, purpose: str, results: List[Dict[str, Any]], engine: str) -> None:
        """其他搜尋管道（服務商搜尋、使用者瀏覽器）的結果也記進網路活動紀錄，使用者看得到 AI 搜了什麼。"""
        lines = [f"• {r.get('title', '')}: {str(r.get('snippet', ''))[:90]}" for r in (results or [])[:4]]
        self._notify({
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
            "action": "WEB_SEARCH", "url": "", "query": query, "purpose": purpose,
            "title": f"🔍 搜尋：{query}（{engine}）",
            "summary": "\n".join(lines) if lines else "沒有結果",
            "results_count": len(results or []), "sources_used": [engine],
        })

    async def search_web(self, query: str, purpose: str = "搜尋問題解答與參考資訊") -> Dict[str, Any]:
        """爬蟲備援：多個搜尋引擎並行（DuckDuckGo、DuckDuckGo Lite、Bing、Yahoo、Mojeek、Wikipedia），
        去重、跨來源加權，並丟掉跟查詢無關的假結果。被擋的引擎直接略過，不嘗試繞過驗證。"""
        import asyncio
        from core import egress_gateway as eg
        d = eg.check_text(query, tool="web_search")
        if not d.allowed:
            self._notify({
                "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
                "action": "BLOCKED_VISIT", "url": "", "purpose": purpose,
                "title": "🛑 對外連線閘道已攔截搜尋", "summary": d.reason,
            })
            return {"ok": False, "query": query, "error": f"🛑 對外連線閘道攔截：{d.reason}。搜尋字串不能含金鑰或密碼。"}
        encoded_q = urllib.parse.quote_plus(query)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36",
            "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        }
        try:
            async with httpx.AsyncClient(timeout=14.0, follow_redirects=True, headers=headers) as client:
                raw_batches = await asyncio.gather(
                    self._search_duckduckgo(client, query, limit=6),
                    self._search_bing(client, query, limit=6),
                    self._search_ddg_lite(client, query, limit=6),
                    self._search_yahoo(client, query, limit=6),
                    self._search_mojeek(client, query, limit=6),
                    self._search_wikipedia(client, query, limit=3),
                    return_exceptions=True,
                )

            merged: Dict[str, Dict[str, Any]] = {}
            sources_used: List[str] = []
            for batch in raw_batches:
                if isinstance(batch, Exception) or not isinstance(batch, list):
                    continue
                for rank, item in enumerate(batch):
                    src = item.get("source", "web")
                    if src not in sources_used:
                        sources_used.append(src)
                    norm_u = self._normalize_search_url(item.get("url", ""))
                    if not norm_u:
                        continue
                    base_score = (10 - min(rank, 9)) + (0.5 if src == "wikipedia" else 1.5)
                    if norm_u not in merged:
                        merged[norm_u] = {
                            "title": item["title"],
                            "url": item["url"],
                            "snippet": item.get("snippet", ""),
                            "sources": [src],
                            "_score": base_score,
                        }
                    else:
                        entry = merged[norm_u]
                        if src not in entry["sources"]:
                            entry["sources"].append(src)
                            entry["_score"] += 6.0  # 跨引擎共同命中顯著加權
                        if len(item.get("snippet", "")) > len(entry.get("snippet", "")):
                            entry["snippet"] = item["snippet"]

            dropped_irrelevant = 0
            for key in list(merged):
                m = merged[key]
                if relevance_score(query, f"{m['title']} {m.get('snippet', '')}") < RELEVANCE_MIN:
                    del merged[key]
                    dropped_irrelevant += 1
            ranked = sorted(merged.values(), key=lambda x: x["_score"], reverse=True)[:8]
            results = [
                {"title": r["title"], "url": r["url"], "snippet": r["snippet"], "sources": r["sources"]}
                for r in ranked
            ]

            summary_lines = [f"• {r['title']}: {r['snippet'][:90]}" for r in results[:4]]
            summary_text = "\n".join(summary_lines) if summary_lines else "未找到直接匹配的搜尋結果摘要。"

            record = {
                "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
                "action": "WEB_SEARCH",
                "url": f"https://duckduckgo.com/?q={encoded_q}",
                "query": query,
                "purpose": purpose,
                "title": f"🔍 搜尋：{query}",
                "summary": summary_text,
                "results_count": len(results),
                "sources_used": sources_used,
            }
            self._notify(record)

            formatted = "\n\n".join(
                [
                    f"[{i+1}] {r['title']} ({'/'.join(r['sources'])})\nURL: {r['url']}\n摘要: {r['snippet']}"
                    for i, r in enumerate(results)
                ]
            )
            sanitized = self.security_guard.sanitize_untrusted_content(
                formatted or "無搜尋結果", source_label=f"WebSearch:{query}"
            )
            if not results:
                why = (f"搜尋引擎回了 {dropped_irrelevant} 筆跟查詢無關的結果（多半是把程式當成機器人給的假結果），已全部丟掉"
                       if dropped_irrelevant else "所有搜尋引擎都拒絕或沒有回結果")
                return {"ok": False, "query": query, "purpose": purpose, "results": [],
                        "dropped_irrelevant": dropped_irrelevant, "sources_used": sources_used,
                        "error": f"爬蟲備援也找不到：{why}。",
                        "next_step": "不要再重複搜尋。改用 find_places（找店家地點）、browser_navigate 直接打開相關網站，"
                                     "或告訴使用者目前搜尋不能用、請稍後再試。"}
            return {
                "ok": True,
                "query": query,
                "purpose": purpose,
                "results": results,
                "dropped_irrelevant": dropped_irrelevant,
                "sources_used": sources_used,
                "summary": summary_text,
                "content": sanitized,
                "next_step": (
                    "以上只是搜尋引擎的摘要，不一定有最新數字。摘要裡沒有答案、或使用者要的是今天／即時的資料時，"
                    "請用 web_fetch 打開最相關的 1～2 個網址讀內容；讀不到再用 browser_navigate＋browser_extract。"
                    "不要只憑摘要就回覆查不到。"
                ) if results else "沒有搜尋結果：請換關鍵字再搜，或直接用 browser_navigate 打開相關網站。",
            }
        except Exception as e:
            return {"ok": False, "query": query, "error": str(e)}
