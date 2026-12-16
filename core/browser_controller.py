import asyncio
import base64
import json
import logging
import os
import re
from pathlib import Path
import subprocess
import time
from typing import Any, Dict, List, Optional
import httpx
import websockets

logger = logging.getLogger("BrowserController")


BROWSER_SEPARATE_HINT = ("browser_* 工具操作的是 Syntra 自己另開的瀏覽器，看不到使用者已開的分頁、也沒有使用者的登入狀態。"
                         "若要處理使用者畫面上已開好的網頁，請改用 list_windows 找到該瀏覽器視窗，"
                         "用 ocr_screen（帶 hwnd）或 capture_desktop_screen 看內容、click_screen / computer_scroll 模擬點擊與捲動。")


# 行情等網頁常只用 class（trend-down、price-up、negative…）和箭頭圖示表示漲跌，轉成文字就看不出方向：
# 在「沒有正負號的數字」前補上 ▲／▼，讀完文字後用 _TREND_UNMARK_JS 拿掉（不能留在真的網頁上：
# 會讓之後「文字完全相同」的點擊比對失敗，也會打亂 React 等框架自己管理的 DOM）
_TREND_MARK_JS = r"""
var __syntraMarks = [];
(() => { try {
  const down = /(^|[^a-z])(trend-?down|down|fall|falling|negative|decrease|loss|bear)([^a-z]|$)/i;
  const up = /(^|[^a-z])(trend-?up|up|rise|rising|positive|increase|gain|bull)([^a-z]|$)/i;
  const num = /^\s*\(?\d[\d,]*(\.\d+)?%?\)?\s*$/;
  document.body.querySelectorAll('[class]').forEach(el => {
    if (el.closest('[data-syntra-trend]') || el.querySelector('[data-syntra-trend]')) return;
    const c = typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '');
    const d = down.test(c), u = up.test(c);
    if (d === u) return;
    const t = (el.textContent || '').trim();
    if (!t || t.length > 24 || !num.test(t)) return;
    el.dataset.syntraTrend = '1';
    const tn = document.createTextNode(d ? '▼' : '▲');
    el.insertBefore(tn, el.firstChild);
    __syntraMarks.push([el, tn]);
  });
} catch (e) {} })();
"""

_TREND_UNMARK_JS = r"""
try { __syntraMarks.forEach(([el, tn]) => { try { tn.remove(); delete el.dataset.syntraTrend; } catch (e) {} }); } catch (e) {}
"""


def _metadata_resolver_rules() -> str:
    """讓背景瀏覽器解析不到雲端中繼資料主機（網頁裡偷偷發的子請求也一樣）。"""
    hosts = ["169.254.169.254", "169.254.170.2", "100.100.100.200", "metadata.google.internal",
             "metadata.goog", "metadata.azure.com", "instance-data", "instance-data.ec2.internal",
             "metadata.tencentyun.com"]
    return ", ".join(f"MAP {h} ~NOTFOUND" for h in hosts)


# 網站擋自動程式（機器人驗證、拒絕存取）：不能繞過，要交給使用者
_SITE_BLOCK_RE = re.compile(
    r"access (to this page )?(has been )?denied|拒絕存取|are you a robot|verify (that )?you are (a )?human|captcha|"
    r"unusual traffic|異常流量|請確認您不是機器人|機器人驗證|attention required|just a moment|press (&|and) hold",
    re.IGNORECASE)
SITE_BLOCKED_NOTE = ("⛔ 這個網站擋下了自動程式（拒絕存取或要做機器人驗證）。不要嘗試繞過、不要一直換方法重試，"
                     "也不要改去找別家來交差：直接告訴使用者這個網站不讓 Syntra 操作，把網址（以及店家電話等替代方式）給他，"
                     "請他自己在瀏覽器完成；需要的話用 open_url_for_user 幫他打開。")


def site_blocked(res) -> bool:
    if not isinstance(res, dict):
        return False
    status = res.get("http_status") or res.get("status_code")
    try:
        if int(status) in (401, 403, 429):
            return True
    except (TypeError, ValueError):
        pass
    return bool(_SITE_BLOCK_RE.search(str(res.get("title") or "")))


def with_browser_hint(res):
    """瀏覽器工具失敗或頁面是空白時，附上「這不是使用者的瀏覽器」提示；網站擋自動程式時說清楚要交給使用者。"""
    if isinstance(res, dict) and site_blocked(res):
        res = dict(res)
        res["blocked_by_site"] = True
        res["next_step"] = SITE_BLOCKED_NOTE
        return res
    if isinstance(res, dict) and (not res.get("ok") or str(res.get("url") or "").startswith("about:blank")):
        res = dict(res)
        res["hint"] = BROWSER_SEPARATE_HINT
    return res


class BrowserController:
    """
    原生全功能無頭 / 擬人瀏覽器控制器（對標 Antigravity /browser）：
    1. 優先使用本機現有 Microsoft Edge 或 Google Chrome 透過 Chrome DevTools Protocol (CDP) 進行精確控制。
    2. 支援網頁即時導航、DOM 文字與結構提取、元素模擬點擊、文字填寫、全頁截圖 (供 VLM 分析)。
    3. 獨立沙箱 User-Data-Dir，絕不污染使用者平常用於日常工作或登入的瀏覽器 Profiles。
    """

    @classmethod
    def _candidate_browser_paths(cls) -> List[Path]:
        from core import runtime_paths as _rp
        out: List[Path] = []
        # 使用者的預設瀏覽器優先（只限能用 DevTools 控制的 Chromium 系；Firefox 等就退回 Edge／Chrome）
        default_exe = cls._default_chromium_exe()
        if default_exe:
            reg = _rp.find_app_path_registry(default_exe)
            if reg is not None:
                out.append(reg)
        for exe_name in ("msedge.exe", "chrome.exe"):
            reg = _rp.find_app_path_registry(exe_name)
            if reg is not None:
                out.append(reg)
        rel_subpaths = (
            "Microsoft/Edge/Application/msedge.exe",
            "Google/Chrome/Application/chrome.exe",
        )
        for base in (*_rp.program_files_dirs(), _rp.local_appdata_dir()):
            for rel in rel_subpaths:
                out.append(base / rel)
        return out

    _CHROMIUM_PROGIDS = (("chrome", "chrome.exe"), ("msedge", "msedge.exe"), ("brave", "brave.exe"),
                         ("vivaldi", "vivaldi.exe"), ("opera", "opera.exe"))

    @classmethod
    def _default_chromium_exe(cls) -> Optional[str]:
        """Windows 預設瀏覽器（https 的 UserChoice）若是 Chromium 系，回傳它的執行檔名稱。"""
        try:
            import winreg
            key = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                prog = str(winreg.QueryValueEx(k, "ProgId")[0] or "").lower()
        except Exception:
            return None
        for key_word, exe in cls._CHROMIUM_PROGIDS:
            if key_word in prog:
                return exe
        return None

    @staticmethod
    def default_browser_exe() -> Optional[str]:
        """使用者 Windows 預設瀏覽器（任何品牌）的執行檔完整路徑；查不到回 None。"""
        try:
            import shlex
            import winreg
            key = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                prog = str(winreg.QueryValueEx(k, "ProgId")[0] or "")
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, prog + r"\shell\open\command") as k:
                cmd = str(winreg.QueryValueEx(k, "")[0] or "")
            exe = shlex.split(cmd, posix=False)[0].strip('"') if cmd else ""
            return exe if exe.lower().endswith(".exe") and os.path.isfile(exe) else None
        except Exception:
            return None

    def __init__(self, port: int = 9222, headless: bool = True):
        from core import runtime_paths as _rp
        self.port = port
        self.headless = headless
        self.browser_proc: Optional[subprocess.Popen] = None
        self.ws_url: Optional[str] = None
        self.ws: Optional[websockets.WebSocketClientProtocol] = None
        self.req_id: int = 0
        self.base_data_dir = _rp.writable_data_dir("browser_profile")  # 瀏覽器登入狀態屬於使用者資料
        if os.environ.get("SYNTRA_BROWSER_PROFILE"):   # 測試／第二個 Syntra 實例用獨立設定檔，不和桌面版搶同一個瀏覽器
            self.base_data_dir = Path(os.environ["SYNTRA_BROWSER_PROFILE"])
        self.base_data_dir.mkdir(parents=True, exist_ok=True)
        self.current_url: str = "about:blank"

    def _find_browser_binary(self) -> Optional[str]:
        for p in self._candidate_browser_paths():
            if p.exists() and p.is_file():
                return str(p)
        return None

    def _ws_alive(self) -> bool:
        """連線還開著嗎（websockets 15 起新版連線沒有 .closed，改看 state）。"""
        ws = self.ws
        if ws is None:
            return False
        closed = getattr(ws, "closed", None)
        if isinstance(closed, bool):
            return not closed
        return getattr(getattr(ws, "state", None), "name", "") == "OPEN"

    @staticmethod
    def _free_port() -> int:
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    async def _page_ws_url(self, client: "httpx.AsyncClient") -> Optional[str]:
        """要連到「分頁」的除錯端點；/json/version 給的是整個瀏覽器，Page.navigate 在那裡沒有作用。"""
        base = f"http://127.0.0.1:{self.port}"
        try:
            pages = [t for t in (await client.get(f"{base}/json/list", timeout=2.0)).json() if t.get("type") == "page"]
            if pages and pages[0].get("webSocketDebuggerUrl"):
                return pages[0]["webSocketDebuggerUrl"]
            res = await client.put(f"{base}/json/new?about:blank", timeout=3.0)
            return res.json().get("webSocketDebuggerUrl")
        except Exception:
            return None

    async def _existing_profile_port(self) -> Optional[int]:
        """同一個設定檔已經有瀏覽器在跑（例如 Syntra 上次留下來的）→ 回傳它的除錯埠。
        同一個設定檔只能有一個瀏覽器程序：再啟動一次會把工作交給舊的就結束，新的埠永遠連不上。"""
        marker = self.base_data_dir / "DevToolsActivePort"
        try:
            port = int(marker.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip())
        except Exception:
            return None
        try:
            async with httpx.AsyncClient(trust_env=False) as client:
                res = await client.get(f"http://127.0.0.1:{port}/json/version", timeout=1.5)
                return port if res.status_code == 200 else None
        except Exception:
            return None

    def _profile_browser_procs(self) -> List[Any]:
        """找出正在使用 Syntra 專用設定檔的瀏覽器主程序（不含 --type= 子程序）。
        只認這個設定檔，絕不碰使用者自己的瀏覽器。"""
        try:
            import psutil
        except Exception:
            return []
        prof = str(self.base_data_dir).lower().rstrip("\\/")
        found = []
        for p in psutil.process_iter(["name", "cmdline"]):
            try:
                if (p.info.get("name") or "").lower() not in {exe for _, exe in self._CHROMIUM_PROGIDS}:
                    continue
                cmd = " ".join(p.info.get("cmdline") or []).lower().replace('"', "")
                if "--type=" in cmd or f"--user-data-dir={prof}" not in cmd:
                    continue
                found.append(p)
            except Exception:
                continue
        return found

    async def _orphan_profile_port(self) -> Optional[int]:
        """Syntra 上次被強制結束時留下的瀏覽器可能沒寫 DevToolsActivePort：從它的命令列讀除錯埠接回去；
        接不上就把這個殘留的專用瀏覽器關掉，否則同一個設定檔再也開不起來（Edge／Chrome 會直接結束，代碼 21）。"""
        import re as _re
        procs = self._profile_browser_procs()
        for p in procs:
            try:
                m = _re.search(r"--remote-debugging-port=(\d+)", " ".join(p.cmdline()))
            except Exception:
                m = None
            if not m:
                continue
            port = int(m.group(1))
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    if (await client.get(f"http://127.0.0.1:{port}/json/version", timeout=1.5)).status_code == 200:
                        self._attached_pid = p.pid
                        return port
            except Exception:
                pass
        for p in procs:  # 有殘留但接不上 → 結束它（只限 Syntra 專用設定檔的瀏覽器）
            try:
                for c in p.children(recursive=True):
                    c.kill()
                p.kill()
            except Exception:
                pass
        if procs:
            await asyncio.sleep(1.0)
        return None

    async def start(self) -> bool:
        """啟動瀏覽器並連接 CDP 介面"""
        if self._ws_alive():
            return True
        # 剛失敗過就直接回報，不要讓後續每個瀏覽器動作各自重試十幾秒（看起來像卡死）
        if time.time() - getattr(self, "_last_start_fail", 0.0) < 20:
            return False

        binary = self._find_browser_binary()
        if not binary:
            logger.error("找不到本機 Microsoft Edge 或 Google Chrome 執行檔")
            self._last_start_fail = time.time()
            return False
        attached = False
        if self.browser_proc is None or self.browser_proc.poll() is not None:
            self.browser_proc = None
            reuse = await self._existing_profile_port() or await self._orphan_profile_port()
            if reuse:   # 接回同一個設定檔已經在跑的瀏覽器，不要再開一個
                self.port, attached = reuse, True
            else:
                self.port = self._free_port()  # 不用固定的 9222：避免連到使用者自己開著除錯埠的瀏覽器

        args = [
            binary,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.base_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-popup-blocking",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-default-apps",
            "--hide-scrollbars",
            "--window-size=1280,800",
            # 對外連線閘道：網頁裡的任何子請求（圖片、腳本、fetch）都連不到雲端中繼資料服務
            "--host-resolver-rules=" + _metadata_resolver_rules(),
        ]
        if self.headless:
            # --in-process-gpu：部分電腦（混合顯卡／特定驅動）無頭模式的 GPU 子程序會一直崩潰（0x80000003），
            # 崩潰幾次後整個瀏覽器在約 3 秒內自己結束 → 每個瀏覽器動作都斷線。GPU 放進主程序就不會。
            args.extend(["--headless=new", "--disable-gpu", "--in-process-gpu"])

        if self.browser_proc is None and not attached:
            try:
                self.browser_proc = subprocess.Popen(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
            except Exception as e:
                logger.error(f"啟動瀏覽器失敗: {e}")
                self._last_start_fail = time.time()
                return False

        # 等待 CDP 端點就緒，再取得「分頁」的連線位址
        endpoint = f"http://127.0.0.1:{self.port}/json/version"
        self.ws_url = None
        async with httpx.AsyncClient(trust_env=False) as client:
            for _ in range(40):
                await asyncio.sleep(0.3)
                try:
                    res = await client.get(endpoint, timeout=1.0)
                    if res.status_code == 200:
                        self.ws_url = await self._page_ws_url(client)
                        if self.ws_url:
                            break
                except Exception:
                    continue

        if not self.ws_url:
            logger.error("無法取得 CDP WebSocket Debugger URL")
            self.close()
            self._last_start_fail = time.time()
            return False

        try:
            self.ws = await websockets.connect(self.ws_url, max_size=20 * 1024 * 1024)
            # 啟用必要 Domains
            await self._send_cdp("Page.enable")
            await self._send_cdp("DOM.enable")
            await self._send_cdp("Runtime.enable")
            return True
        except Exception as e:
            logger.error(f"CDP WebSocket 連接失敗: {e}")
            self.close()
            self._last_start_fail = time.time()
            return False

    async def _send_cdp(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if not self._ws_alive():
            ok = await self.start()
            if not ok or not self.ws:
                return {"error": "Browser not connected"}

        self.req_id += 1
        payload = {"id": self.req_id, "method": method, "params": params or {}}
        try:
            await self.ws.send(json.dumps(payload))
            while True:
                msg = await asyncio.wait_for(self.ws.recv(), timeout=15.0)
                data = json.loads(msg)
                if data.get("id") == payload["id"]:
                    return data
        except Exception as e:
            return {"error": str(e)}

    async def navigate(self, url: str) -> Dict[str, Any]:
        """導航至指定網址"""
        if not url.startswith("http://") and not url.startswith("https://") and not url.startswith("file://"):
            url = f"https://{url}"

        if not await self.start():
            return {"ok": False, "url": url, "error": "無法啟動或連上瀏覽器（找不到 Edge／Chrome，或除錯連線失敗）"}
        res = await self._send_cdp("Page.navigate", {"url": url})
        err = res.get("error") or (res.get("result") or {}).get("errorText")
        self.current_url = url
        # 等頁面載入完成（最多約 10 秒），不是固定睡兩秒
        for _ in range(20):
            await asyncio.sleep(0.5)
            if (await self.evaluate_js("document.readyState")).get("value") == "complete":
                break
        title = (await self.evaluate_js("document.title")).get("value") or ""
        final = (await self.evaluate_js("location.href")).get("value") or url
        if err:
            return {"ok": False, "url": url, "error": str(err)}
        # 打開的是錯誤頁（404 網址打錯、403、500）：照實回報失敗，模型才會換網址而不是說「網站沒資料」
        status = (await self.evaluate_js(
            "(performance.getEntriesByType('navigation')[0] || {}).responseStatus || 0")).get("value") or 0
        try:
            status = int(status)
        except Exception:
            status = 0
        # 有些網站找不到頁面時不回 404，而是轉到首頁並在網址帶上錯誤碼（例如 ?err=404）
        m = re.search(r"[?&](?:err|error|status|code)=(4\d\d)\b|/(404|not-?found)(?:\.html?)?(?:[/?#]|$)", str(final), re.I)
        if status < 400 and m and str(final) != url:
            status = int(m.group(1) or 404)
        if status >= 400:
            return {"ok": False, "url": final, "title": title, "http_status": status,
                    "error": f"網頁回應 HTTP {status}（網址可能打錯或頁面不存在）：請改用搜尋結果裡實際出現的網址，不要自己拼網址"}
        return {"ok": True, "url": final, "title": title}

    async def capture_screenshot(self, full_page: bool = False) -> Dict[str, Any]:
        """擷取當前頁面截圖 (回傳 Base64 與尺寸)"""
        await self.start()
        params = {"format": "png", "quality": 90}
        if full_page:
            params["captureBeyondViewport"] = True
        res = await self._send_cdp("Page.captureScreenshot", params)
        if "result" in res and "data" in res["result"]:
            b64_data = res["result"]["data"]
            return {"ok": True, "image_b64": b64_data, "url": self.current_url}
        return {"ok": False, "error": res.get("error", "擷取截圖失敗")}

    IDLE_CLOSE_SEC = 600   # 背景瀏覽器閒置多久自動關閉（AI 查完資料不必特地呼叫 browser_close）

    def _touch_idle_timer(self) -> None:
        """每次使用都重設閒置計時；閒置超過 IDLE_CLOSE_SEC 就自動關閉，不佔記憶體。"""
        self._last_used = time.time()
        task = getattr(self, "_idle_task", None)
        if task is not None and not task.done():
            return

        async def _watch():
            while True:
                await asyncio.sleep(60)
                if not self._ws_alive() and self.browser_proc is None:
                    return
                if time.time() - getattr(self, "_last_used", 0) > self.IDLE_CLOSE_SEC:
                    logger.info("背景瀏覽器閒置過久，自動關閉")
                    self.close()
                    return
        try:
            self._idle_task = asyncio.get_running_loop().create_task(_watch())
        except RuntimeError:
            self._idle_task = None

    async def evaluate_js(self, expression: str) -> Dict[str, Any]:
        """在頁面執行 JavaScript；回傳 CDP 的 RemoteObject（值在 "value"）。"""
        await self.start()
        self._touch_idle_timer()
        res = await self._send_cdp("Runtime.evaluate", {"expression": expression, "returnByValue": True})
        return (res.get("result") or {}).get("result") or {}

    async def extract_readable_page(self) -> Dict[str, Any]:
        """智慧提取頁面結構：文字主體、標題層級、表單輸入框與可互動按鈕"""
        js_extractor = """
        (() => {
            const title = document.title;
            const url = window.location.href;
            
            """ + _TREND_MARK_JS + """
            // 提取主要文字
            const clone = document.body.cloneNode(true);
            """ + _TREND_UNMARK_JS + """
            const badTags = clone.querySelectorAll('script, style, noscript, svg, iframe');
            badTags.forEach(el => el.remove());
            const textContent = clone.innerText.replace(/\\n{3,}/g, '\\n\\n').trim().slice(0, 5000);
            
            // 提取互動元件
            const interactables = [];
            // 人眼會當成「能點」的東西都列出來：連結、按鈕、輸入框，以及用 onclick／role 做的分頁、選單、摺疊
            const SEL = 'a, button, input, textarea, select, summary, label, [role="button"], [role="tab"], [role="menuitem"], [role="link"], [role="checkbox"], [role="switch"], [onclick], [tabindex]:not([tabindex="-1"])';
            const labelOf = (el) => {
                if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) return l.innerText.trim(); }
                const pl = el.closest('label'); return pl ? pl.innerText.trim() : '';
            };
            document.querySelectorAll(SEL).forEach((el, idx) => {
                const rect = el.getBoundingClientRect();
                const cs = getComputedStyle(el);
                if (rect.width > 0 && rect.height > 0 && cs.visibility !== 'hidden') {
                    const tag = el.tagName.toLowerCase();
                    const isField = ['input', 'textarea', 'select'].includes(tag);
                    const text = (isField ? (labelOf(el) || el.placeholder || el.name || el.id || '') :
                                  (el.innerText || el.value || el.getAttribute('aria-label') || el.title || '')).trim();
                    const href = el.getAttribute('href') || '';
                    if (text || href || isField) {
                        const item = {
                            index: idx,
                            tag: tag,
                            text: text.replace(/\\s+/g, ' ').slice(0, 50),
                            href: href,
                            in_view: rect.bottom >= 0 && rect.top <= window.innerHeight,
                            rect: {x: Math.round(rect.x), y: Math.round(rect.y), w: Math.round(rect.width), h: Math.round(rect.height)}
                        };
                        if (isField) { item.type = el.type || tag; item.value = (el.value || '').slice(0, 40); if (el.placeholder) item.placeholder = el.placeholder; }
                        if (el.id) item.id = el.id;
                        interactables.push(item);
                    }
                }
            });
            
            return {
                title: title,
                url: url,
                text_preview: textContent,
                interactive_elements: interactables.slice(0, 60)
            };
        })()
        """
        res = await self.evaluate_js(js_extractor)
        val = res.get("value")
        if val:
            return {"ok": True, **val}
        return {"ok": False, "error": "無法提取頁面內容"}

    async def click_element(self, selector_or_text: str) -> Dict[str, Any]:
        """模擬點擊元素 (支援 CSS 選擇器或文字比對)"""
        js_click = f"""
        (() => {{
            const sel = {json.dumps(selector_or_text)};
            let el = null;
            try {{ el = document.querySelector(sel); }} catch (e) {{ el = null; }}
            let how = el ? 'css' : '';
            if (!el) {{
                const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
                const want = norm(sel);
                const ACT = 'a, button, input[type="submit"], input[type="button"], summary, label, option, [role="button"], [role="tab"], [role="menuitem"], [role="link"], [role="checkbox"], [role="switch"], [onclick], [tabindex]';
                const visible = e => {{ const r = e.getBoundingClientRect(); const cs = getComputedStyle(e);
                                       return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; }};
                const txt = e => norm(e.innerText || e.value || e.getAttribute('aria-label') || e.title || '');
                let best = null, bs = -1;
                for (const e of document.querySelectorAll(ACT + ', span, div, li, td, p, h1, h2, h3, h4')) {{
                    if (!visible(e)) continue;
                    const t = txt(e);
                    if (!t) continue;
                    let s;
                    if (t === want) s = 100;
                    else if (t.toLowerCase() === want.toLowerCase()) s = 95;
                    else if (t.includes(want)) s = 60 - Math.min(50, (t.length - want.length) / 3);
                    else continue;
                    if (e.matches(ACT)) s += 30;
                    if (s > bs) {{ bs = s; best = e; }}
                }}
                el = best; how = 'text';
            }}
            if (el) {{
                el.scrollIntoView({{behavior: 'instant', block: 'center'}});
                el.click();
                return {{ok: true, matched_by: how, tag: el.tagName, text: (el.innerText || el.value || '').trim().slice(0, 80)}};
            }}
            return {{ok: false, error: '找不到可點擊的元素: ' + sel + '（可先用 browser_extract 看可點的元素清單）'}};
        }})()
        """
        res = await self.evaluate_js(js_click)
        val = res.get("value", {}) or {}
        await asyncio.sleep(1.0)
        if val.get("ok"):
            val["page_text_after"] = await self._visible_text(2500)
        return val

    async def _visible_text(self, limit: int = 2500) -> str:
        """動作後畫面上看得到的文字（像人一樣點完就看結果，省一次 browser_extract）"""
        try:
            r = await self.evaluate_js(
                "(() => { const c = document.body.cloneNode(true);"
                " c.querySelectorAll('script,style,noscript,svg').forEach(e => e.remove());"
                + _TREND_MARK_JS +
                " const __t = document.body.innerText.replace(/\\n{3,}/g, '\\n\\n').trim();"
                + _TREND_UNMARK_JS +
                " return __t; })()")
            return str(r.get("value") or "")[:limit]
        except Exception:
            return ""

    async def type_into_element(self, selector: str, text: str, submit: bool = False) -> Dict[str, Any]:
        """在輸入框填寫文字（選擇器、placeholder、name、id、旁邊的標籤文字都能找）；submit=True 時像人一樣按 Enter，
        沒反應再按同一個表單／區塊裡的送出按鈕。"""
        js_type = f"""
        (() => {{
            const sel = {json.dumps(selector)};
            const val = {json.dumps(text)};
            const doSubmit = {json.dumps(bool(submit))};
            const fields = Array.from(document.querySelectorAll('input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=submit]):not([type=button]), textarea'))
                .filter(e => {{ const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0 && !e.disabled; }});
            let el = null;
            if (sel) {{ try {{ el = document.querySelector(sel); }} catch (e) {{ el = null; }} }}
            if (!el && sel) {{
                const low = sel.toLowerCase();
                for (const l of document.querySelectorAll('label')) {{
                    if ((l.innerText || '').includes(sel)) {{ el = l.control || (l.htmlFor && document.getElementById(l.htmlFor)); if (el) break; }}
                }}
                const attrs = e => [(e.placeholder || ''), (e.name || ''), (e.id || ''), (e.getAttribute('aria-label') || ''), (e.title || '')]
                                     .map(v => v.toLowerCase()).filter(Boolean);
                // 依可信度排序：完全相同 → 欄位屬性包含選擇器 → 選擇器包含欄位屬性（只認 4 字以上，
                // 否則 name="s"／"q" 這種搜尋框會對上 "password"、"username"，把密碼打進搜尋框）
                if (!el) el = fields.find(e => attrs(e).some(v => v === low));
                if (!el) el = fields.find(e => attrs(e).some(v => v.includes(low)));
                if (!el) el = fields.find(e => attrs(e).some(v => v.length >= 4 && low.includes(v)));
            }}
            if (!el && fields.length === 1) el = fields[0];
            if (!el) return {{ok: false, error: '找不到輸入框: ' + sel + '（畫面上有 ' + fields.length + ' 個輸入框，可用 browser_extract 看欄位名稱）'}};
            el.scrollIntoView({{behavior: 'instant', block: 'center'}});
            el.focus();
            const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value');
            if (setter && setter.set) setter.set.call(el, val); else el.value = val;   // React 等框架也收得到
            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            let submitted = '';
            if (doSubmit) {{
                const before = document.body.innerText;
                for (const t of ['keydown', 'keypress', 'keyup'])
                    el.dispatchEvent(new KeyboardEvent(t, {{key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true}}));
                submitted = 'enter';
                if (document.body.innerText === before) {{
                    const scope = el.form || el.closest('form, section, div') || document;
                    const btn = scope.querySelector('button[type=submit], input[type=submit], button, input[type=button]');
                    if (btn) {{ btn.click(); submitted = 'button:' + (btn.innerText || btn.value || '').trim().slice(0, 20); }}
                    else if (el.form) {{ el.form.requestSubmit ? el.form.requestSubmit() : el.form.submit(); submitted = 'form'; }}
                }}
            }}
            return {{ok: true, field: el.id || el.name || el.placeholder || el.tagName, value: val, submitted: submitted}};
        }})()
        """
        res = await self.evaluate_js(js_type)
        val = res.get("value", {}) or {}
        if submit and val.get("ok"):
            await asyncio.sleep(1.0)
            val["page_text_after"] = await self._visible_text(2500)
        return val

    def close(self):
        """關閉連線與瀏覽器子行程"""
        if self._ws_alive():
            try:
                asyncio.create_task(self.ws.close())
            except Exception:
                pass
        self.ws = None

        if self.browser_proc:
            try:
                self.browser_proc.terminate()
                self.browser_proc.wait(timeout=2)
            except Exception:
                try:
                    self.browser_proc.kill()
                except Exception:
                    pass
            self.browser_proc = None
        pid = getattr(self, "_attached_pid", None)
        if pid:  # 接回來的殘留專用瀏覽器：關閉時一併結束
            self._attached_pid = None
            try:
                import psutil
                proc = psutil.Process(pid)
                for c in proc.children(recursive=True):
                    c.kill()
                proc.kill()
            except Exception:
                pass
        self._last_start_fail = 0.0
