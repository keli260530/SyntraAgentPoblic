# -*- coding: utf-8 -*-
"""
「選取即問」：按下快速輸入熱鍵的那一刻，在 Syntra 搶走焦點之前，先記下使用者剛剛在看什麼。

- 前景視窗的標題、程式名稱、hwnd（之後「貼回原視窗」用）
- 檔案總管：目前選取的檔案路徑（Shell.Application COM），沒選就記住目前資料夾
- 一般視窗：用 UI Automation 的 TextPattern 讀「反白選取的文字」——不碰剪貼簿、不送按鍵
- 瀏覽器：順便讀網址列（UIA），讓 agent 知道是哪一頁

全部只讀；每一步都有時間上限，任何一步失敗都只是少一點上下文，不會擋住輸入列。
"""
from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, List, Optional

MAX_SELECTED_CHARS = 8_000
MAX_FILES = 30
_BROWSER_EXES = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe"}


def _fg_window_info() -> Dict[str, Any]:
    try:
        import win32gui
        import win32process
        import psutil
        hwnd = int(win32gui.GetForegroundWindow() or 0)
        if not hwnd:
            return {}
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        try:
            exe = psutil.Process(pid).name()
        except Exception:
            exe = ""
        return {"hwnd": hwnd, "pid": int(pid), "process": exe, "title": win32gui.GetWindowText(hwnd) or "",
                "class": win32gui.GetClassName(hwnd) or ""}
    except Exception:
        return {}


def _explorer_selection(hwnd: int) -> Dict[str, Any]:
    """檔案總管視窗裡選取的檔案（沒選取時回傳目前資料夾）。"""
    out: Dict[str, Any] = {}
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        try:
            shell = win32com.client.Dispatch("Shell.Application")
            for win in shell.Windows():
                try:
                    if int(win.HWND) != int(hwnd):
                        continue
                    doc = win.Document
                    files = [str(it.Path) for it in doc.SelectedItems()][:MAX_FILES]
                    if files:
                        out["selected_files"] = files
                    try:
                        out["folder"] = str(doc.Folder.Self.Path)
                    except Exception:
                        pass
                    break
                except Exception:
                    continue
        finally:
            pythoncom.CoUninitialize()
    except Exception:
        pass
    return out


def _uia_selection(want_url: bool) -> Dict[str, Any]:
    """用 UIA 讀焦點元件的反白文字（TextPattern.GetSelection），瀏覽器另外讀網址列。"""
    out: Dict[str, Any] = {}
    try:
        import uiautomation as auto
        with auto.UIAutomationInitializerInThread():
            focused = auto.GetFocusedControl()
            if focused is not None:
                text = ""
                try:
                    tp = focused.GetTextPattern()
                except Exception:
                    tp = None
                if tp is not None:
                    try:
                        ranges = tp.GetSelection() or []
                        text = "\n".join((r.GetText(MAX_SELECTED_CHARS) or "") for r in ranges).strip()
                    except Exception:
                        text = ""
                if not text:
                    # 單行輸入框沒有 TextPattern 時，有些會把選取放在 ValuePattern 以外的地方；只做到這裡就好
                    pass
                if text:
                    out["selected_text"] = text[:MAX_SELECTED_CHARS]
                    out["selection_truncated"] = len(text) >= MAX_SELECTED_CHARS
            if want_url:
                try:
                    root = auto.ControlFromHandle(auto.GetForegroundWindow())
                    edit = root.EditControl(searchDepth=12, foundIndex=1)
                    if edit.Exists(0.2, 0):
                        val = edit.GetValuePattern().Value or ""
                        if "." in val and " " not in val.strip():
                            out["url"] = val.strip()[:500]
                except Exception:
                    pass
    except Exception:
        pass
    return out


def capture_active_context(timeout: float = 0.9) -> Dict[str, Any]:
    """在 Syntra 搶焦點之前呼叫。回傳的 dict 只含抓得到的欄位；總時間不超過 timeout。"""
    t0 = time.time()
    info = _fg_window_info()
    if not info:
        return {}
    if info.get("pid") == os.getpid():
        return {}   # 在 Syntra 自己的視窗按熱鍵，不需要上下文
    ctx: Dict[str, Any] = {k: info[k] for k in ("hwnd", "process", "title") if info.get(k)}
    result: Dict[str, Any] = {}

    def _work():
        if info.get("class") in ("CabinetWClass", "ExploreWClass"):
            result.update(_explorer_selection(info["hwnd"]))
        else:
            result.update(_uia_selection(want_url=(info.get("process", "").lower() in _BROWSER_EXES)))

    th = threading.Thread(target=_work, daemon=True, name="syntra-active-context")
    th.start()
    th.join(max(0.05, timeout - (time.time() - t0)))
    ctx.update(dict(result))   # 逾時就只帶視窗資訊
    return ctx


def describe(ctx: Dict[str, Any]) -> str:
    """給輸入列上的小標籤用的一行說明。"""
    if not ctx:
        return ""
    parts: List[str] = []
    if ctx.get("snip_size"):
        w, h = ctx["snip_size"]
        parts.append(f"📷 框選區域 {w}×{h}")
    if ctx.get("selected_files"):
        n = len(ctx["selected_files"])
        parts.append(f"📁 {n} 個選取的檔案" if n > 1 else f"📄 {os.path.basename(ctx['selected_files'][0])}")
    if ctx.get("selected_text"):
        parts.append(f"✂️ 選取文字 {len(ctx['selected_text'])} 字")
    if not parts and ctx.get("folder"):
        parts.append(f"📂 {os.path.basename(ctx['folder'].rstrip(chr(92))) or ctx['folder']}")
    src = ctx.get("title") or ctx.get("process") or ""
    if src:
        parts.append(f"來自「{src[:40]}」")
    return "　".join(parts)


def build_prompt(user_text: str, ctx: Optional[Dict[str, Any]]) -> str:
    """把使用者問題和吸取到的上下文組成一則訊息交給 agent。"""
    if not ctx:
        return user_text
    lines: List[str] = [user_text.strip(), "", "【使用者按下快速輸入時的畫面上下文（由 Syntra 自動帶入）】"]
    if ctx.get("title") or ctx.get("process"):
        lines.append(f"- 前景視窗：{ctx.get('title', '')}（{ctx.get('process', '')}，hwnd={ctx.get('hwnd', 0)}）")
    if ctx.get("url"):
        lines.append(f"- 網址：{ctx['url']}")
    if ctx.get("selected_files"):
        lines.append("- 檔案總管中選取的檔案：")
        lines += [f"  - {p}" for p in ctx["selected_files"]]
    elif ctx.get("folder"):
        lines.append(f"- 檔案總管目前資料夾：{ctx['folder']}")
    if ctx.get("selected_text"):
        fence = "`" * 3
        lines += ["- 使用者反白選取的文字：", fence, ctx["selected_text"], fence]
    if ctx.get("snip_size"):
        w, h = ctx["snip_size"]
        lines.append(f"- 使用者框選了螢幕區域（{w}×{h}，左上角螢幕座標 {ctx.get('snip_origin')}），截圖已附上。")
        if ctx.get("snip_ocr"):
            fence = "`" * 3
            lines += ["- 該區域 OCR 讀到的文字：", fence, ctx["snip_ocr"][:6000], fence]
    lines.append("「這個／這些／選取的」指的就是上面的內容；回答直接針對它；資訊已足夠時不必再截圖或另外搜尋。")
    return "\n".join(lines)
