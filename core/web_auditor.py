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

    async def search_web(self, query: str, purpose: str = "搜尋問題解答與參考資訊") -> Dict[str, Any]:
        """多來源並行網路搜尋（DuckDuckGo + Bing + Wikipedia OpenSearch），自動去重與跨來源加權排序。"""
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
                    base_score = (10 - min(rank, 9)) + (1.5 if src in ("duckduckgo", "bing") else 0.5)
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
            return {
                "ok": True,
                "query": query,
                "purpose": purpose,
                "results": results,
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
