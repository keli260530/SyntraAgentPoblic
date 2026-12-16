"""網路搜尋第二層：在使用者的預設瀏覽器實際打開搜尋頁，讀出結果（標題、網址、摘要），讀完關掉那個分頁。

為什麼：程式直接抓搜尋引擎網頁幾乎都被當成機器人擋掉；使用者自己的瀏覽器是一般人在用的，
搜尋結果正常。讀結果用的是 Windows 無障礙介面（螢幕閱讀器用的同一套），不繞過任何驗證；
萬一搜尋引擎還是跳出機器人驗證，就停下來交給使用者，不嘗試通過它。

會動到使用者的畫面（開新分頁、切到前景），所以照「不搶畫面」規則：先經過
desktop.wait_for_safe_foreground_slot（使用者正在用電腦時會問他：等他離開／現在做）。
"""
from __future__ import annotations

import asyncio
import ctypes
import os
import re
import subprocess
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

OPEN_TIMEOUT = 15.0      # 等搜尋頁出現
READ_TIMEOUT = 10.0      # 讀無障礙樹的時間上限
MAX_RESULTS = 8

_lock: Optional[asyncio.Lock] = None   # 搜尋常被並行呼叫：一次只開一個分頁，免得互相搶前景

_BLOCK_RE = re.compile(r"unusual traffic|異常流量|我不是機器人|not a robot|captcha|/sorry/", re.IGNORECASE)
_SKIP_HOST_RE = re.compile(r"(^|\.)(google\.[a-z.]+|gstatic\.com|googleusercontent\.com|googleadservices\.com|"
                           r"doubleclick\.net)$", re.IGNORECASE)
_KEEP_GOOGLE_PATH = ("/maps/place",)   # Google 地圖的店家連結保留（評論者頁之類不要）


def _ui_lang() -> str:
    """搜尋頁語言跟著使用者的 Windows 語系（不寫死中文）。"""
    try:
        from core.info_tools import user_locale
        lang, region = user_locale()
        if lang in ("zh", "pt") and region:          # 中文要分繁簡（zh-TW／zh-CN）
            return f"{lang}-{region}"
        return lang or "en"
    except Exception:
        return "en"


def friendly_query(query: str, limit: int = 80) -> str:
    """這個搜尋會顯示在使用者自己的瀏覽器搜尋框：拿掉 site:／inurl: 這類語法（網域留著當關鍵字），
    太長的整段文字只留前面一段，看起來就像人打的關鍵字。"""
    q = re.sub(r"(?i)\b(?:site|inurl|intitle|filetype):\s*", "", query or "")
    q = re.sub(r"\s+", " ", q).strip()
    if len(q) > limit:
        cut = q[:limit]
        q = cut[:cut.rfind(" ")] if " " in cut[limit // 2:] else cut
    return q


def search_url(query: str) -> str:
    return f"https://www.google.com/search?hl={urllib.parse.quote(_ui_lang())}&q=" + urllib.parse.quote_plus(friendly_query(query))


_SEARCH_HOST_RE = re.compile(r"(^|\.)(google\.[a-z.]+|bing\.com|duckduckgo\.com|search\.yahoo\.com|tw\.search\.yahoo\.com|baidu\.com)$",
                             re.IGNORECASE)


def search_query_from_url(url: str) -> str:
    """搜尋引擎的結果頁網址 → 查詢字串；不是搜尋頁回空字串（地圖、新聞首頁等不算）。"""
    try:
        u = urllib.parse.urlparse(url if "://" in url else "https://" + url)
    except Exception:
        return ""
    host = u.netloc.split(":")[0].lower()
    if not _SEARCH_HOST_RE.search(host):
        return ""
    if not (u.path.rstrip("/") in ("/search", "/html", "/s", "/lite", "") or u.path.startswith(("/search", "/html", "/lite"))):
        return ""
    qs = urllib.parse.parse_qs(u.query)
    for k in ("q", "p", "wd", "query"):
        if qs.get(k) and qs[k][0].strip():
            return qs[k][0].strip()
    return ""


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def is_result_url(url: str) -> bool:
    """搜尋結果裡指向外部網站的連結（排除 Google 自己的選單、篩選、翻頁、登入等）。"""
    try:
        u = urllib.parse.urlparse(url)
    except Exception:
        return False
    if u.scheme not in ("http", "https") or not u.netloc:
        return False
    if _SKIP_HOST_RE.search(u.netloc.split(":")[0]):
        return u.path.startswith(_KEEP_GOOGLE_PATH)
    return True


def clean_title(name: str) -> str:
    """連結名稱常是「標題 網站名 https://網域 › 路徑」：去掉後面的網址麵包屑。"""
    t = re.sub(r"\s+", " ", name or "").strip()
    t = re.split(r"\s+https?://", t)[0]
    return t[:160]


def parse_items(items: List[Tuple[str, str, str]], limit: int = MAX_RESULTS) -> List[Dict[str, str]]:
    """items：依畫面順序的 (類型, 名稱, 網址)，類型是 link 或 text。
    結果連結之後、下一個結果之前的文字當作這筆的摘要。同一網址只留一筆（文中錨點視為同一頁）。"""
    out: List[Dict[str, str]] = []
    seen = set()
    cur: Optional[Dict[str, str]] = None
    for kind, name, url in items:
        if kind == "link":
            if not is_result_url(url) or len((name or "").strip()) < 6:
                continue
            key = url.split("#")[0].rstrip("/")
            if key in seen:
                cur = None
                continue
            seen.add(key)
            cur = {"title": clean_title(name), "url": url.split("#")[0], "snippet": "", "sources": ["user_browser_google"]}
            out.append(cur)
            if len(out) >= limit:
                break
        elif kind == "text" and cur is not None:
            t = re.sub(r"\s+", " ", name or "").strip()
            t = re.sub(r"^https?://\S+(\s*›\s*\S+)*\s*", "", t)   # 去掉開頭的「https://網域 › 路徑」麵包屑
            if len(t) >= 12 and t not in cur["title"] and len(cur["snippet"]) < 280:
                cur["snippet"] = (cur["snippet"] + " " + t).strip()[:300]
    return out


def _browser_exe(brain) -> Tuple[Optional[str], Optional[str]]:
    """使用者在「預設程式」挑的瀏覽器，沒挑就用 Windows 預設。回傳 (exe, 錯誤)。"""
    from core.browser_controller import BrowserController as _BC
    exe = None
    try:
        from core import default_apps as _da
        pref = _da.get(_da.BROWSER)
        if pref.get("type") == "app" and os.path.isfile(str(pref.get("exe") or "")):
            exe = pref.get("exe")
    except Exception:
        pass
    exe = exe or _BC.default_browser_exe()
    if not exe:
        return None, "找不到使用者的預設瀏覽器"
    try:
        if hasattr(brain, "is_app_name_allowed") and not brain.is_app_name_allowed(exe):
            from core.permissions import app_block_message
            return None, app_block_message(os.path.splitext(os.path.basename(exe))[0])
    except Exception:
        pass
    return exe, None


def _enable_web_accessibility(hwnd: int) -> None:
    """Chromium 類瀏覽器平常不提供網頁內容給無障礙介面；有程式用 MSAA 向它要時才會打開（螢幕閱讀器也是這樣）。"""
    user32 = ctypes.windll.user32
    oleacc = ctypes.oledll.oleacc
    from ctypes import wintypes
    from comtypes import GUID
    iid = GUID("{618736E0-3C3D-11CF-810C-00AA00389B71}")   # IAccessible
    targets = [hwnd]
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def _cb(h, _l):
        buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(h, buf, 128)
        if buf.value in ("Chrome_RenderWidgetHostHWND", "MozillaWindowClass"):
            targets.append(h)
        return True
    user32.EnumChildWindows(hwnd, proc(_cb), 0)
    for h in targets:
        p = ctypes.c_void_p()
        try:
            oleacc.AccessibleObjectFromWindow(h, 0xFFFFFFFC, ctypes.byref(iid), ctypes.byref(p))  # OBJID_CLIENT
        except Exception:
            pass


def _find_window(query: str, before: set):
    import uiautomation as auto
    key = query.strip()[:20]
    for w in auto.GetRootControl().GetChildren():
        n = w.Name or ""
        if key and key in n and w.NativeWindowHandle not in before:
            return w
    for w in auto.GetRootControl().GetChildren():   # 分頁開在已經開著的瀏覽器視窗裡：視窗本身不是新的
        n = w.Name or ""
        if key and key in n:
            return w
    return None


def _read_window(win) -> Tuple[List[Tuple[str, str, str]], str]:
    import uiautomation as auto
    items: List[Tuple[str, str, str]] = []
    page_text = []
    t0 = time.time()
    for c, _d in auto.WalkControl(win, maxDepth=40):
        if time.time() - t0 > READ_TIMEOUT:
            break
        ct = c.ControlTypeName
        if ct == "HyperlinkControl":
            url = ""
            try:
                url = c.GetValuePattern().Value or ""
            except Exception:
                pass
            items.append(("link", c.Name or "", url))
        elif ct == "TextControl":
            n = c.Name or ""
            items.append(("text", n, ""))
            if len(page_text) < 60:
                page_text.append(n)
    return items, " ".join(page_text)


def _read_results(query: str, before: set) -> Dict[str, Any]:
    """同步：等搜尋頁出現 → 打開無障礙 → 讀結果 → 關掉自己開的分頁。在執行緒裡跑。"""
    import uiautomation as auto
    with auto.UIAutomationInitializerInThread():
        deadline = time.time() + OPEN_TIMEOUT
        win = None
        while time.time() < deadline and win is None:
            time.sleep(0.5)
            win = _find_window(query, before)
        if win is None:
            return {"ok": False, "error": "瀏覽器沒有開出搜尋頁（逾時）"}
        hwnd = win.NativeWindowHandle
        _enable_web_accessibility(hwnd)
        results: List[Dict[str, str]] = []
        title = win.Name or ""
        text = ""
        for _ in range(6):            # 頁面可能還在載入、無障礙樹剛打開：多讀幾次
            time.sleep(1.0)
            title = win.Name or title
            items, text = _read_window(win)
            results = parse_items(items)
            if results or _BLOCK_RE.search(title + " " + text):
                break
        blocked = bool(_BLOCK_RE.search(title + " " + text)) and not results
        # 關掉自己開的分頁：只在它還在最前面、還是這個搜尋頁時才關（使用者若已切走或點進去就不動）
        try:
            fg = ctypes.windll.user32.GetForegroundWindow()
            from core import input_firewall
            if fg == hwnd and query.strip()[:20] in (win.Name or "") and not input_firewall.tripped():
                win.SendKeys("{Ctrl}w", waitTime=0.2)
        except Exception:
            pass
        if blocked:
            return {"ok": False, "blocked_by_site": True,
                    "error": "搜尋引擎在使用者的瀏覽器跳出機器人驗證。不能繞過：請使用者自己在瀏覽器完成驗證，或稍後再搜尋。"}
        return {"ok": bool(results), "results": results, "page_title": title,
                **({} if results else {"error": "搜尋頁上讀不到結果"})}


async def search(brain, query: str) -> Dict[str, Any]:
    """在使用者的預設瀏覽器搜尋。回傳 {ok, results, engine} 或 {ok: False, error}。"""
    query = friendly_query(query)
    desktop = getattr(brain, "desktop", None)
    if desktop is None or not hasattr(desktop, "wait_for_safe_foreground_slot"):
        return {"ok": False, "error": "沒有桌面控制，不能在使用者的瀏覽器搜尋"}
    exe, err = _browser_exe(brain)
    if err:
        return {"ok": False, "error": err}
    async with _get_lock():
        ok, why = await desktop.wait_for_safe_foreground_slot(
            max_wait_seconds=3.0, action=f"在您的預設瀏覽器開新分頁搜尋「{query[:30]}」，讀完結果會關掉那個分頁")
        if not ok:
            return {"ok": False, "error": f"現在不能用畫面：{why}"}
        try:
            import uiautomation as auto
            before = {w.NativeWindowHandle for w in auto.GetRootControl().GetChildren()}
        except Exception:
            before = set()
        try:
            subprocess.Popen([exe, search_url(query)], close_fds=True)
        except Exception as e:
            return {"ok": False, "error": f"開啟瀏覽器失敗：{e}"}
        res = await asyncio.to_thread(_read_results, query, before)
    res["engine"] = f"Google（在您的 {os.path.splitext(os.path.basename(exe))[0]} 搜尋）"
    return res
