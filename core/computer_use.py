# -*- coding: utf-8 -*-
"""
電腦操控補齊工具（像 Claude computer use 一樣模仿使用者操作滑鼠鍵盤）。

原本已有：capture_desktop_screen（截圖 + 視覺定位）、click_screen（點擊）、type_text（打字）。
這裡補上真人操作電腦還缺的動作：
- computer_key    ：按鍵 / 快捷鍵（enter、esc、tab、ctrl+l、alt+tab、win+r …）
- computer_scroll ：在某個位置滾動滑鼠滾輪
- computer_drag   ：按住拖曳（拖檔案、拉捲軸、選取文字）
- computer_wait   ：等畫面載入

座標一律使用截圖上的格線座標（實體像素）。所有動作都受緊急停止開關與免打擾（遊戲 / 影片）保護。
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import time
from typing import Any, Dict, List, Optional, Tuple

# 逐頁閱讀只允許捲動類按鍵，不會改到任何內容
PAGE_KEYS = {"pagedown", "down", "right", "space"}

TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "computer_key",
     "description": "像使用者一樣按鍵盤按鍵或快捷鍵。例如 enter、esc、tab、backspace、ctrl+l、ctrl+c、alt+tab、win+r、win+d。"
                    "多個按鍵依序按可用空白分隔，例如 \"ctrl+a delete\"。",
     "parameters": {"type": "object", "properties": {
         "keys": {"type": "string", "description": "要按的鍵或組合鍵"},
         "repeat": {"type": "integer", "description": "重複次數，預設 1，最多 20"}},
         "required": ["keys"]}},
    {"name": "computer_scroll",
     "description": "把滑鼠移到 (x, y) 後滾動滾輪。座標用截圖格線上的數字。",
     "parameters": {"type": "object", "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
         "amount": {"type": "integer", "description": "滾動格數，預設 3，最多 15"}},
         "required": ["x", "y", "direction"]}},
    {"name": "computer_drag",
     "description": "從 (from_x, from_y) 按住滑鼠左鍵拖曳到 (to_x, to_y) 再放開。"
                    "畫圖形／線條、框選範圍、移動物件、調整大小、拖檔案、拉捲軸都要用這個；"
                    "click_screen 只會在一個點按一下，不會拖曳。"
                    "要在某個區域裡拖（例如在畫布上畫圖）時，建議帶 element_id（inspect_accessibility_tree 給的那塊區域的 #ID）："
                    "這時 from/to 改成該區域「畫面上看得到的範圍」裡的百分比（0～100，左上角是 0,0），"
                    "省略座標就從 30% 拖到 70%（正中央），不必自己猜螢幕座標。",
     "parameters": {"type": "object", "properties": {
         "from_x": {"type": "number"}, "from_y": {"type": "number"},
         "to_x": {"type": "number"}, "to_y": {"type": "number"},
         "element_id": {"type": "string", "description": "要在哪個區域裡拖，例如 #12；有填時 from/to 是該區域內的百分比"}},
         "required": []}},
    {"name": "computer_read_pages",
     "description": "像使用者一樣從頭往下看完一份文件或長網頁：每次往下移一個畫面（預設按 pagedown）就讀一次畫面上的文字"
                    "（優先讀無障礙文字，讀不到就用 OCR），前後畫面重疊的文字會自動去掉重複，直到畫面不再變化（到底了）或達到上限，"
                    "再把全部讀到的文字整理回來。不管內容是一頁一頁分開，還是連續捲動、頁與頁之間只有間隔，都一樣能讀。"
                    "適合 PDF／簡報預覽、文件檢視器、長網頁；可以順便給關鍵字，會標出每個關鍵字在第幾個畫面出現、附近寫什麼。"
                    "只會按捲動類按鍵，不會點擊或輸入。開始前請先確定該視窗正顯示要讀的文件（例如已點開 PDF 預覽）。"
                    "如果回報畫面沒有變化，可能是鍵盤焦點不在文件上：先 click_screen 點一下文件內容的空白處再試。",
     "parameters": {"type": "object", "properties": {
         "hwnd": {"type": "integer", "description": "要讀的視窗代碼（list_windows 取得）"},
         "keywords": {"type": "array", "items": {"type": "string"},
                      "description": "要找的關鍵字（可省略）；建議同時放中英文說法"},
         "next_key": {"type": "string", "enum": sorted(PAGE_KEYS),
                      "description": "往下移一個畫面用的鍵，預設 pagedown"},
         "from_start": {"type": "boolean", "description": "先回到最前面再開始讀，預設 true"},
         "max_pages": {"type": "integer", "description": "最多往下移幾次，預設 150，上限 400"}},
         "required": ["hwnd"]}},
    {"name": "computer_wait",
     "description": "等待幾秒讓程式或網頁載入完成（最多 10 秒），之後通常要再截圖確認。",
     "parameters": {"type": "object", "properties": {
         "seconds": {"type": "number", "description": "秒數，預設 1"}}}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"computer_wait"}
READ_PAGES_TOOL = "computer_read_pages"

PROMPT_GUIDE = """### 模仿使用者操作電腦（computer use）
當使用者要你「操作電腦 / 操控 / 像人一樣用滑鼠鍵盤」時，先看下方「🧰 軟體操作知識庫」或呼叫 `app_howto`：
能用專用工具一步完成的（例如在 VS Code／記事本新增檔案並寫內容 → `write_text_file` 加 open_in）就直接做，不要截圖摸索。
真的需要操作畫面時，照這個循環做，一次只做一個動作：
1. 先看：有結構的視窗優先用 `list_windows` + `inspect_accessibility_tree`；看不懂或是自繪畫面時用 `capture_desktop_screen`（附座標格線）。
2. 再動：`ui_invoke` / `ui_type`（無障礙）或 `click_screen`、`type_text`、`computer_key`、`computer_scroll`、`computer_drag`。座標用截圖格線上的數字。
3. 確認：每個動作後重新截圖或讀結構樹，確認畫面真的變了再做下一步；沒反應就換方法，不要重複同一個動作超過 2 次。
4. 要開啟軟體時一律用 `launch_application`（只能開設定裡已授權的程式），不要用 win+r、開始選單或 shell 繞過。
5. 如果使用者只說要「測試操控」、沒有指定目標：做一個無害示範——用 `launch_application` 開啟記事本（notepad），點進編輯區，輸入一行「Syntra 操控測試成功」，截圖確認，最後回報每一步做了什麼（不要存檔、不要關閉別的視窗）。
6. 絕不自己付款、下單、刪除檔案或送出表單；遇到這類按鈕先停下來問使用者。
"""

# ---------------------------------------------------------------- 按鍵解析
_ALIASES = {
    "control": "ctrl", "ctl": "ctrl", "return": "enter", "escape": "esc", "del": "delete",
    "windows": "win", "super": "win", "cmd": "win", "meta": "win", "option": "alt",
    "pgup": "page_up", "pageup": "page_up", "pgdn": "page_down", "pagedown": "page_down",
    "ins": "insert", "spacebar": "space", "arrowup": "up", "arrowdown": "down",
    "arrowleft": "left", "arrowright": "right", "bksp": "backspace",
}
_SPECIAL = {
    "ctrl": "ctrl", "shift": "shift", "alt": "alt", "win": "cmd",
    "enter": "enter", "esc": "esc", "tab": "tab", "space": "space", "backspace": "backspace",
    "delete": "delete", "insert": "insert", "home": "home", "end": "end",
    "page_up": "page_up", "page_down": "page_down", "up": "up", "down": "down", "left": "left", "right": "right",
    "caps_lock": "caps_lock", "print_screen": "print_screen", "menu": "menu",
    **{f"f{i}": f"f{i}" for i in range(1, 25)},
}
_MODIFIERS = {"ctrl", "shift", "alt", "win"}
# 會讓 agent 失去控制或鎖住電腦的組合：不允許
_BLOCKED = {frozenset({"ctrl", "alt", "delete"}), frozenset({"win", "l"})}
# 會繞過「開啟軟體需使用者核准」的組合：請改用 launch_application
_LAUNCHERS = {frozenset({"win", "r"}), frozenset({"win"}), frozenset({"ctrl", "esc"}), frozenset({"win", "x"})}


def parse_keys(spec: str) -> List[List[str]]:
    """'ctrl+a delete' → [['ctrl','a'], ['delete']]；不認得的鍵丟 ValueError。"""
    chords = []
    for chord in (spec or "").strip().lower().split():
        parts = [p.strip() for p in chord.replace("-", "+").split("+") if p.strip()] if chord != "+" else ["+"]
        if not parts:
            continue
        keys = []
        for p in parts:
            p = _ALIASES.get(p, p)
            if p not in _SPECIAL and len(p) != 1:
                raise ValueError(f"不認得的按鍵：{p}")
            keys.append(p)
        if frozenset(keys) in _BLOCKED:
            raise ValueError(f"為了安全，不允許按 {chord}（會鎖定電腦或叫出安全畫面）")
        if frozenset(keys) in _LAUNCHERS:
            raise ValueError(f"不允許用 {chord} 開啟程式；要開軟體請呼叫 launch_application（只能開設定裡已授權的程式）")
        chords.append(keys)
    if not chords:
        raise ValueError("沒有指定要按的鍵")
    return chords


def _to_pynput(name: str):
    from pynput.keyboard import Key, KeyCode
    if name in _SPECIAL:
        return getattr(Key, _SPECIAL[name])
    return KeyCode.from_char(name)


# ---------------------------------------------------------------- 中文輸入法
# 注音等中文輸入法在「中文模式」會把字母鍵吃掉變成注音，而且單按 Shift 會切換中英模式。
# 按鍵前先把前景視窗的輸入法切成英數模式，按完再還原，快捷鍵才會照字面送出。
_WM_IME_CONTROL = 0x283
_IMC_GETCONVERSIONMODE, _IMC_SETCONVERSIONMODE = 0x1, 0x2
_IME_CMODE_NATIVE = 0x1


def _ime_window() -> int:
    try:
        imm = ctypes.windll.imm32
        imm.ImmGetDefaultIMEWnd.restype = ctypes.c_void_p
        imm.ImmGetDefaultIMEWnd.argtypes = [ctypes.c_void_p]
        return imm.ImmGetDefaultIMEWnd(ctypes.windll.user32.GetForegroundWindow()) or 0
    except Exception:
        return 0


def _ime_send(hwnd: int, cmd: int, value: int = 0) -> int:
    u = ctypes.windll.user32
    u.SendMessageW.restype = ctypes.c_ssize_t
    u.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    return int(u.SendMessageW(hwnd, _WM_IME_CONTROL, cmd, value))


def force_alphanumeric_ime() -> Optional[Tuple[int, int]]:
    """把前景視窗輸入法切到英數模式；回傳 (ime 視窗, 原本模式) 供還原，沒有輸入法時回傳 None。"""
    hwnd = _ime_window()
    if not hwnd:
        return None
    try:
        mode = _ime_send(hwnd, _IMC_GETCONVERSIONMODE)
        _ime_send(hwnd, _IMC_SETCONVERSIONMODE, mode & ~_IME_CMODE_NATIVE)
        return hwnd, mode
    except Exception:
        return None


def restore_ime(saved: Optional[Tuple[int, int]]):
    if saved:
        try:
            _ime_send(saved[0], _IMC_SETCONVERSIONMODE, saved[1])
        except Exception:
            pass


def press_chords(chords: List[List[str]], repeat: int = 1, stop=lambda: False) -> int:
    saved = force_alphanumeric_ime()
    try:
        return _press_chords(chords, repeat, stop)
    finally:
        time.sleep(0.05)
        restore_ime(saved)


def _press_chords(chords: List[List[str]], repeat: int = 1, stop=lambda: False) -> int:
    from pynput.keyboard import Controller
    kb = Controller()
    done = 0
    for _ in range(max(1, min(int(repeat or 1), 20))):
        for keys in chords:
            if stop():
                return done
            if "shift" in keys:  # Shift 可能把注音切回中文模式，每個組合鍵前都重設一次
                force_alphanumeric_ime()
            mods = [_to_pynput(k) for k in keys if k in _MODIFIERS]
            main = [_to_pynput(k) for k in keys if k not in _MODIFIERS] or []
            for m in mods:
                kb.press(m)
            try:
                if main:
                    for k in main:
                        kb.press(k)
                        kb.release(k)
                else:  # 只按修飾鍵本身，例如單按 win
                    pass
            finally:
                for m in reversed(mods):
                    kb.release(m)
            if "shift" in keys:  # 放開 Shift 會讓注音切回中文模式，按完再切回英數
                time.sleep(0.03)
                force_alphanumeric_ime()
            done += 1
            time.sleep(0.06)
    return done


# ---------------------------------------------------------------- 座標
def input_scale() -> Tuple[float, float]:
    """截圖是實體像素；透過零截圖快取式 DisplayEnvironmentAdapter 取得輸入座標換算比例。"""
    try:
        from core.execution_engine import display_adapter
        return display_adapter.get_input_scale()
    except Exception:
        return 1.0, 1.0


def _scaled(x: int, y: int, scale: Tuple[float, float]) -> Tuple[int, int]:
    try:
        from core.execution_engine import display_adapter
        bounds = display_adapter.get_virtual_bounds()
        return bounds.clamp(int(round(x * scale[0])), int(round(y * scale[1])))
    except Exception:
        return int(round(x * scale[0])), int(round(y * scale[1]))


def _grab_gray(box):
    """擷取螢幕上一塊區域（灰階）；失敗回傳 None。"""
    try:
        from PIL import ImageGrab
        l, t, r, b = (int(v) for v in box)
        if r - l < 4 or b - t < 4:
            return None
        return ImageGrab.grab(bbox=(l, t, r, b), all_screens=True).convert("L")
    except Exception:
        return None


def _intersect(a, b):
    if not a or not b:
        return a or b
    r = (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))
    return r if r[2] - r[0] > 4 and r[3] - r[1] > 4 else None


def _element_visible_rect(desk, element_id: str):
    """元件在螢幕上「看得到」的範圍：元件本身 ∩ 它所在的視窗 ∩ 螢幕（畫布可能比視窗還大）。"""
    try:
        from core.accessibility_engine import accessibility_engine
        eng = getattr(desk, "accessibility", None) or accessibility_engine
        node = eng._find_node_by_id_or_name(element_id)
        if node is None:
            return None
        rect = tuple(node.rect) if node.rect else None
        try:   # 視窗可能移動過：盡量讀最新的位置
            with eng.com_initialized():
                r = node.raw_control.BoundingRectangle
                live = (int(r.left), int(r.top), int(r.right), int(r.bottom))
                if live[2] > live[0] and live[3] > live[1]:
                    rect = live
        except Exception:
            pass
        if node.hwnd:
            try:
                import win32gui
                rect = _intersect(rect, tuple(win32gui.GetWindowRect(node.hwnd)))
            except Exception:
                pass
        try:
            from core.execution_engine import display_adapter
            b = display_adapter.get_virtual_bounds()
            rect = _intersect(rect, (b.left, b.top, b.right, b.bottom))
        except Exception:
            pass
        return rect
    except Exception:
        return None


_DRAG_ALIASES = {
    "from_x": ("start_x", "x1", "from_X", "startX", "fromX"),
    "from_y": ("start_y", "y1", "from_Y", "startY", "fromY"),
    "to_x": ("end_x", "x2", "to_X", "endX", "toX"),
    "to_y": ("end_y", "y2", "to_Y", "endY", "toY"),
}


def normalize_drag_args(args: Dict[str, Any]) -> Dict[str, Any]:
    """模型常把起點／終點寫成 start_x、end_x、x1、x2 等別名：換回正式名稱（正式名稱有給就不覆蓋）。"""
    out = dict(args or {})
    for key, aliases in _DRAG_ALIASES.items():
        if out.get(key) is None:
            for a in aliases:
                if out.get(a) is not None:
                    out[key] = out[a]
                    break
    for k in ("from", "start", "to", "end"):   # {"from": [x, y]} 這種寫法
        v = out.get(k)
        if isinstance(v, (list, tuple)) and len(v) == 2:
            base = "from" if k in ("from", "start") else "to"
            out.setdefault(f"{base}_x", v[0])
            out.setdefault(f"{base}_y", v[1])
    return out


def drag_points_in_area(area, args: Dict[str, Any]):
    """把 0～100 的百分比換成 area 裡的螢幕座標；省略就從 30% 拖到 70%。超出範圍的百分比會夾回 2～98。"""
    l, t, r, b = area

    def pct(key, default):
        v = args.get(key)
        try:
            v = float(default if v is None else v)
        except (TypeError, ValueError):
            v = float(default)
        return max(2.0, min(98.0, v)) / 100.0

    def at(px, py):
        return int(round(l + (r - l) * px)), int(round(t + (b - t) * py))

    return at(pct("from_x", 30), pct("from_y", 30)), at(pct("to_x", 70), pct("to_y", 70))


def _inside(pt, rect) -> bool:
    return bool(rect) and rect[0] <= pt[0] <= rect[2] and rect[1] <= pt[1] <= rect[3]


def drag_span_warning(start_pt, end_pt, start_hit: Dict[str, Any], end_hit: Dict[str, Any]) -> str:
    """起點和終點落在不同元件、而且其中一點在另一個元件範圍外 → 回傳提醒（畫圖、框選時圖形會被裁切或沒效果）。"""
    s_rect, e_rect = start_hit.get("rect"), end_hit.get("rect")
    if (start_hit.get("label"), s_rect) == (end_hit.get("label"), e_rect):
        return ""
    if s_rect and e_rect and _inside(start_pt, e_rect) and _inside(end_pt, s_rect):
        return ""
    for pt, rect, hit, who in ((start_pt, e_rect, end_hit, "起點"), (end_pt, s_rect, start_hit, "終點")):
        if rect and not _inside(pt, rect):
            return (f"{who} ({pt[0]}, {pt[1]}) 不在另一端所在的「{hit.get('label') or '元件'}」範圍 "
                    f"{tuple(rect)}（左, 上, 右, 下）裡：起點命中「{start_hit.get('label') or '未知'}」，"
                    f"終點命中「{end_hit.get('label') or '未知'}」。如果是要在同一個區域裡畫圖、框選或調整，"
                    "超出的部分會被裁切或沒有作用；已經產生不完整的結果就先復原，再重做。"
                    "最簡單的做法：computer_drag 帶 element_id（那塊區域的 #ID），座標用區域內的百分比，系統會自動算好")
    return ""


def _changed_ratio(before, after, threshold: int = 28) -> float:
    """兩張同區域截圖有多少比例的像素明顯改變；無法比較回傳 -1。"""
    try:
        import numpy as np
        if before is None or after is None or before.size != after.size:
            return -1.0
        a = np.asarray(before, dtype=np.int16)
        b = np.asarray(after, dtype=np.int16)
        return float((np.abs(a - b) > threshold).mean())
    except Exception:
        return -1.0


# ---------------------------------------------------------------- 給 agent 迴圈用

# ---------------------------------------------------------------- 逐頁閱讀
def _doc_controls(hwnd: int, max_nodes: int = 4000) -> list:
    """找出視窗裡看得到的文件區（Document 且有 TextPattern）。"""
    import uiautomation as auto
    root = auto.ControlFromHandle(hwnd)
    out, stack, n = [], [root], 0
    while stack and n < max_nodes:
        c = stack.pop()
        n += 1
        try:
            if c.ControlTypeName == "DocumentControl":
                r = c.BoundingRectangle
                if r.width() > 0 and r.height() > 0 and c.GetPattern(auto.PatternId.TextPattern):
                    out.append(c)
            stack.extend(c.GetChildren())
        except Exception:
            continue
    return out


def _read_docs(docs: list) -> str:
    import uiautomation as auto
    parts = []
    for d in docs:
        try:
            p = d.GetPattern(auto.PatternId.TextPattern)
            t = p.DocumentRange.GetText(-1) if p else ""
            if t:
                parts.append(t)
        except Exception:
            continue
    return "\n".join(parts)


def merge_new_lines(seen: set, text: str) -> List[str]:
    """回傳這次才第一次出現的行（前後畫面重疊的部分不重複記）。"""
    new = []
    for line in (text or "").splitlines():
        line = line.replace("\ufffc", "").strip()
        if len(line) < 2 or line in seen:
            continue
        seen.add(line)
        new.append(line)
    return new


def keyword_hits(pages: List[Tuple[int, List[str]]], keywords: List[str], per_kw: int = 8) -> Dict[str, Any]:
    hits: Dict[str, Any] = {}
    for kw in keywords:
        k = (kw or "").strip().lower()
        if not k:
            continue
        found = []
        for step, lines in pages:
            for i, line in enumerate(lines):
                if k in line.lower():
                    ctx = " / ".join(lines[max(0, i - 1): i + 2])
                    found.append({"screen": step, "snippet": ctx[:200]})
        hits[kw] = {"count": len(found), "where": found[:per_kw]}
    return hits


def _image_sig(desk, hwnd: int):
    try:
        img, _ = desk.capture_window_background(hwnd, draw_grid=False)
        if img is None:
            return None, None
        small = img.convert("L").resize((64, 48))
        return bytes(small.getdata()), img
    except Exception:
        return None, None


async def read_pages(desk, hwnd: int, args: Dict[str, Any], stopped, sanitize=lambda s: s) -> Dict[str, Any]:
    import win32con
    import win32gui
    if not hwnd or not win32gui.IsWindow(hwnd):
        return {"ok": False, "error": "找不到這個視窗，請先用 list_windows 取得正確的 hwnd"}
    next_key = str(args.get("next_key") or "pagedown").lower()
    if next_key not in PAGE_KEYS:
        return {"ok": False, "error": f"next_key 只能是：{', '.join(sorted(PAGE_KEYS))}"}
    max_pages = max(1, min(int(args.get("max_pages") or 150), 400))
    keywords = [str(k) for k in (args.get("keywords") or []) if str(k).strip()]
    from core import input_firewall
    if not input_firewall.may_take_focus():
        return {"ok": False, "interrupted_by_user": True,
                "message": "使用者已經接手滑鼠鍵盤，沒有把視窗拉到前景（不跟使用者搶）。請改用不佔畫面的方式。"}
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass
    await asyncio.sleep(0.4)
    if win32gui.GetForegroundWindow() != hwnd:
        return {"ok": False, "error": "沒辦法把這個視窗叫到前景，所以沒有捲動（避免把按鍵送到別的程式）。"}
    if args.get("from_start", True):
        await asyncio.to_thread(press_chords, parse_keys("home"), 1, stopped)
        await asyncio.sleep(0.8)

    docs = await asyncio.to_thread(_doc_controls, hwnd)
    seen: set = set()
    pages: List[Tuple[int, List[str]]] = []
    used_ocr = False
    same, stop_reason, step = 0, "", 0
    prev_sig = None
    for step in range(1, max_pages + 1):
        if stopped():
            stop_reason = "緊急停止"
            break
        text = await asyncio.to_thread(_read_docs, docs) if docs else ""
        sig, img = await asyncio.to_thread(_image_sig, desk, hwnd)
        if not text.strip() and img is not None:   # 沒有無障礙文字（例如圖片型投影片）→ 用 OCR
            text = await asyncio.to_thread(_ocr_pil, img)
            used_ocr = used_ocr or bool(text.strip())
        new = merge_new_lines(seen, sanitize(text))
        if new:
            pages.append((step, new))
        same = same + 1 if (not new and sig is not None and sig == prev_sig) else 0
        if same >= 2:
            stop_reason = "已到最後（連續往下捲畫面都沒有變化）"
            break
        prev_sig = sig
        if win32gui.GetForegroundWindow() != hwnd:
            stop_reason = "使用者切到別的視窗，為避免按鍵送錯地方已停止"
            break
        await asyncio.to_thread(press_chords, parse_keys(next_key), 1, stopped)
        await asyncio.sleep(0.7)
        if step % 10 == 0 or not docs:   # 文件檢視器可能重建文件區，定期重找
            docs = await asyncio.to_thread(_doc_controls, hwnd)
    else:
        stop_reason = f"已達上限 {max_pages} 次"

    full = "\n".join(f"--- 第 {st} 個畫面 ---\n" + "\n".join(lines) for st, lines in pages)
    saved = ""
    try:
        from core import runtime_paths as _rp
        d = _rp.writable_data_dir("page_reads")
        f = d / f"read_{int(time.time())}_{hwnd}.txt"
        f.write_text(full, encoding="utf-8")
        saved = str(f)
    except Exception:
        pass
    out: Dict[str, Any] = {"ok": True, "screens_read": step, "stopped_because": stop_reason,
                           "used_ocr": used_ocr, "total_chars": len(full)}
    if keywords:
        out["keyword_hits"] = keyword_hits(pages, keywords)
    limit = 15000
    out["text"] = full[:limit]
    if len(full) > limit:
        out["text_truncated"] = True
        out["hint"] = f"全文太長只回傳前 {limit} 字；完整內容已存到 saved_to，可用 read_local_file 讀取其餘部分。"
    if saved:
        out["saved_to"] = saved
    if len(pages) <= 1 and step > 2:
        out["warning"] = ("往下捲之後畫面沒有變化，可能鍵盤焦點不在文件上：先用 click_screen 點一下文件內容的空白處，"
                          "或換 next_key（例如 down、space）再試。")
    return out


def _ocr_pil(img) -> str:
    import os as _os
    import tempfile as _tf
    from core.local_tools import ocr_image_file
    fd, tmp = _tf.mkstemp(suffix=".png")
    _os.close(fd)
    try:
        img.convert("RGB").save(tmp, "PNG")
        return ocr_image_file(tmp)
    finally:
        try:
            _os.remove(tmp)
        except OSError:
            pass


async def run_tool(name: str, args: Dict[str, Any], brain=None) -> Tuple[str, Optional[str]]:
    sec = getattr(brain, "security_guard", None)
    desk = getattr(brain, "desktop", None)

    act = {"t0": None}   # 開始動手的時間：之後使用者一碰鍵盤滑鼠就停

    def user_back() -> bool:
        t0 = act["t0"]
        fn = getattr(desk, "user_touched_since", None)
        return bool(t0 is not None and fn is not None and fn(t0))

    def stopped() -> bool:
        return bool(sec is not None and sec.emergency_stop_triggered) or user_back()

    def result(**kw) -> Tuple[str, Optional[str]]:
        return json.dumps(kw, ensure_ascii=False), None

    try:
        if name == "computer_wait":
            await asyncio.sleep(max(0.1, min(float(args.get("seconds") or 1), 10.0)))
            return result(ok=True, waited=args.get("seconds") or 1)

        if stopped():
            return result(ok=False, message="緊急停止開關已啟動，已中止所有桌面操作。")
        if desk is not None:
            what = {"computer_key": f"按快捷鍵 {str(args.get('keys', ''))[:20]}", "computer_scroll": "捲動畫面",
                    "computer_drag": "拖曳滑鼠", READ_PAGES_TOOL: "逐頁翻閱視窗"}.get(name, "操作畫面")
            try:
                ok_slot, reason = await desk.wait_for_safe_foreground_slot(action=what)
            except TypeError:   # 舊介面（測試替身）沒有 action 參數
                ok_slot, reason = await desk.wait_for_safe_foreground_slot()
            if not ok_slot:
                return result(ok=False, deferred_by_dnd=True, message=reason)
        act["t0"] = time.monotonic()

        def interrupted(what_done: str, **extra) -> Tuple[str, Optional[str]]:
            fn = getattr(desk, "interrupted_result", None)
            base = fn(what_done) if fn else {"ok": False, "interrupted_by_user": True,
                                             "message": f"{what_done}途中使用者動了鍵盤或滑鼠，已停下。"}
            base.update(extra)
            return result(**base)

        if name == READ_PAGES_TOOL:
            sanitize = getattr(sec, "sanitize_secrets", None) or (lambda t: t)
            res = await read_pages(desk, int(args.get("hwnd") or 0), args, stopped, sanitize)
            if user_back():   # 讀到的部分照樣交回，並說明是被打斷的
                res["interrupted_by_user"] = True
                res["note"] = "翻頁途中使用者動了鍵盤或滑鼠，已停下；以上是停下前讀到的內容。"
            return result(**res)

        if name == "computer_key":
            from core.agent_cursor_controller import agent_cursor
            from core.execution_engine import post_verifier

            keys = str(args.get("keys", ""))
            chords = parse_keys(keys)
            before_snap = await asyncio.to_thread(post_verifier.capture_snapshot, False)
            agent_cursor.emit_type(label=f"快捷鍵 {keys[:24]}")
            n = await asyncio.to_thread(press_chords, chords, int(args.get("repeat") or 1), stopped)
            if user_back():
                return interrupted("按快捷鍵", pressed=n)
            await asyncio.sleep(0.10)
            after_snap = await asyncio.to_thread(post_verifier.capture_snapshot, False)
            return result(
                ok=True,
                keys=keys,
                pressed=n,
                verification=post_verifier.verify(before_snap, after_snap, action_name="computer_key"),
                hint="按完後請依 verification 或重新截圖／讀結構樹確認畫面變化",
            )

        from core.agent_cursor_controller import agent_cursor
        from pynput.mouse import Button, Controller
        mouse = getattr(desk, "mouse", None) or Controller()
        scale = input_scale()

        if name == "computer_scroll":
            x, y = _scaled(int(args.get("x", 0)), int(args.get("y", 0)), scale)
            amount = max(1, min(int(args.get("amount") or 3), 15))
            direction = str(args.get("direction", "down")).lower()
            dx, dy = {"up": (0, 1), "down": (0, -1), "left": (-1, 0), "right": (1, 0)}.get(direction, (0, -1))
            if desk is not None:
                await asyncio.to_thread(desk.move_mouse_humanlike, x, y, 0.25, f"滾動 {direction}")
            else:
                mouse.position = (x, y)
            if user_back():
                return interrupted("捲動")
            agent_cursor.emit_scroll(x, y, direction=direction, amount=amount)
            for _ in range(amount):
                if stopped():
                    break
                mouse.scroll(dx, dy)
                await asyncio.sleep(0.04)
            if user_back():
                return interrupted("捲動")
            return result(ok=True, x=x, y=y, direction=direction, amount=amount)

        if name == "computer_drag":
            args = normalize_drag_args(args)
            area = None
            eid = str(args.get("element_id") or "").strip()
            if eid:   # 在某個元件（例如畫布）看得到的範圍裡，用百分比換算座標
                area = await asyncio.to_thread(_element_visible_rect, desk, eid)
                if not area:
                    return result(ok=False, error=f"找不到元件 {eid} 或它目前不在畫面上；"
                                                  "請先用 inspect_accessibility_tree 重新讀一次再用新的 #ID")
                (fx0, fy0), (tx0, ty0) = drag_points_in_area(area, args)
            else:
                missing = [k for k in ("from_x", "from_y", "to_x", "to_y") if args.get(k) is None]
                if missing:
                    return result(ok=False, error="沒有 element_id 時要給 from_x、from_y、to_x、to_y 四個螢幕座標")
                fx0, fy0, tx0, ty0 = (int(round(float(args[k]))) for k in ("from_x", "from_y", "to_x", "to_y"))
            fx, fy = _scaled(fx0, fy0, scale)
            tx, ty = _scaled(tx0, ty0, scale)

            def _drag():
                if desk is not None:
                    desk.move_mouse_humanlike(fx, fy, 0.25, "拖曳起點")
                else:
                    mouse.position = (fx, fy)
                if user_back():   # 還沒按下就發現使用者回來了：不拖
                    return False
                agent_cursor.emit_drag(fx, fy, phase="start", label="按住拖曳")
                mouse.press(Button.left)
                try:
                    time.sleep(0.08)
                    if desk is not None:
                        desk.move_mouse_humanlike(tx, ty, duration=0.48, label="拖曳移動中")
                    else:
                        mouse.position = (tx, ty)
                    agent_cursor.emit_drag(tx, ty, phase="end", label="放開拖曳")
                    time.sleep(0.08)
                finally:
                    mouse.release(Button.left)
                return True

            # 拖曳前後：起點／終點落在哪個元件、路徑中段的畫面有沒有變（讓模型知道這次拖曳到底有沒有效果）
            from core.execution_engine import gui_grounder, post_verifier

            def _hit(x, y):
                try:
                    g = gui_grounder.ground_point(x, y, allow_snap=False)
                    return {"label": g.to_summary_dict().get("hit_element", ""),
                            "rect": tuple(g.control_rect) if g.control_rect else None}
                except Exception:
                    return {"label": "", "rect": None}
            box = (min(fx, tx) - 24, min(fy, ty) - 24, max(fx, tx) + 24, max(fy, ty) + 24)
            start_hit, end_hit = await asyncio.to_thread(_hit, fx, fy), await asyncio.to_thread(_hit, tx, ty)
            start_on, end_on = start_hit["label"], end_hit["label"]
            span_warning = drag_span_warning((fx, fy), (tx, ty), start_hit, end_hit)
            before_snap = await asyncio.to_thread(post_verifier.capture_snapshot, False)
            before_img = await asyncio.to_thread(_grab_gray, box)
            dragged = await asyncio.to_thread(_drag)
            if not dragged or user_back():
                return interrupted("拖曳", dragged=bool(dragged))
            await asyncio.sleep(0.15)
            after_snap = await asyncio.to_thread(post_verifier.capture_snapshot, False)
            after_img = await asyncio.to_thread(_grab_gray, box)
            verification = post_verifier.verify(before_snap, after_snap, action_name="computer_drag")
            area_change = _changed_ratio(before_img, after_img)
            if area_change >= 0:
                verification["drag_area_change"] = round(area_change, 4)
                if area_change >= 0.001:
                    verification["ui_changed"] = True
            out = dict(ok=True)
            if span_warning:   # 放最前面，免得被後面一長串驗證資料淹沒
                out["span_warning"] = "⚠️ " + span_warning
            if area:
                out["within_element"] = {"element_id": eid, "visible_rect": list(area)}
            out.update(dragged_from=[fx, fy], dragged_to=[tx, ty],
                       start_on=start_on, end_on=end_on, verification=verification)
            if not verification.get("ui_changed"):
                out["hint"] = ("拖曳之後路徑附近的畫面、視窗與焦點都沒有變化，這次拖曳很可能沒有效果："
                               "請確認起點真的在要操作的區域裡（看 start_on 命中的元件）、需要的工具有選對，再試一次；"
                               "可以帶 element_id（要操作那塊區域的 #ID）讓系統用區域範圍算座標")
            return result(**out)
    except (ValueError, KeyError) as e:
        return result(ok=False, error=str(e))
    except Exception as e:
        return result(ok=False, error=f"{type(e).__name__}: {e}")
    return result(ok=False, error=f"未知的操控工具：{name}")
