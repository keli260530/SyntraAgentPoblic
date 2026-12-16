# -*- coding: utf-8 -*-
"""
軟體按鈕自主學習與效果驗證引擎（App Button Learner）— 零寫死、通用於任何 Windows 軟體。

核心設計（嚴禁寫死任何軟體清單、按鈕名稱或固定步驟）：
1. 通用風險分級（classify_control_risk）：
   - 依控制項型別、原生 UIA 互動能力（Expand / Toggle / Select / Invoke）與跨語系高風險語意，
     自動將每顆按鈕分成：
       * safe_expand       : 選單、分頁、下拉、SplitButton、折疊/更多（...）— 可安全展開再收合
       * safe_toggle       : 核取方塊／開關 — 可切換觀測後立刻還原
       * reversible_dialog : 非破壞性按鈕（設定、尋找、選項、工具等）— 可視授權試按，觀測彈窗/效果後 Esc 關閉
       * read_only_hover   : 輸入框、滑桿或保守模式下的按鈕 — 只做零副作用懸停抓 Tooltip
       * destructive_skip  : 刪除、關閉、離開、傳送、付款、格式化、登出等 — 永不自動點擊，僅用懸停/靜態說明/LLM 學習
2. 零副作用懸停抓官方說明（Hover Tooltip Probing）：
   - 滑鼠懸停在按鈕上等待系統原生 / Ribbon / Electron / Qt Tooltip 浮出並讀取文字，
     即使按鈕沒有靜態 UIA HelpText（或屬於高風險按鈕不能點），也能取得官方用途說明。
   - 若偵測到使用者移動滑鼠或操作鍵盤，立刻中止讓出控制權並還原游標。
3. 前後差異實測驗證效果（Before → Action → After Empirical Diff）：
   - 操作前拍下輕量快照（控制項清單、自有彈窗清單、Toggle/Expand/Selection 狀態、可選 WGC 視覺指紋）。
   - 執行安全互動後再拍快照，精準算出這顆按鈕「實際造成了什麼效果」：
     展開了哪些隱藏子選單、開了什麼對話框（裡面有哪些選項）、切換了什麼狀態、畫面是否產生視覺變化。
   - 觀測完畢立刻自動還原現場（收合選單、切回開關、Esc 關閉彈窗），絕不存檔或破壞使用者資料。
4. 自主歸納與持久化記憶（Synthesis & Persistent Control Cards）：
   - 將「靜態 UIA + 懸停 Tooltip + 實測前後差異 + 本機說明」透過 LLM（或離線規則）歸納成結構化按鈕知識卡：
     `learned_purpose`（功能用途）、`learned_effect`（按下效果）、`when_to_use`（適用情境）、`verified_by`（驗證來源）、`confidence`（信心度）。
   - 寫回 `data/app_atlas/<proc>.json`，並支援依任務意圖精準查詢（`query_learned_buttons`）與實戰回饋學習（`record_live_interaction_effect`）。
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from core import runtime_paths as _rp

logger = logging.getLogger(__name__)

# 跨語系通用破壞性／不可逆／外部副作用動作詞（針對「動作語意」而非任何特定軟體）
_DESTRUCTIVE_CUES_ZH = (
    "刪除", "移除", "清空", "全部清除", "清除全部", "格式化", "重設", "重置", "恢復原廠", "還原預設",
    "解除安裝", "卸載", "關閉", "結束", "離開", "退出", "登出", "註銷", "關機", "重新啟動", "重開機",
    "傳送", "送出", "發送", "寄出", "發佈", "發布", "發表", "付款", "支付", "結帳", "購買", "下單",
    "轉帳", "匯款", "確認付款", "覆寫", "永久刪除", "徹底刪除", "銷毀", "格式化磁碟", "停用帳號",
)
_DESTRUCTIVE_CUES_EN = (
    "delete", "remove", "erase", "wipe", "purge", "shred", "format", "factory reset", "reset all",
    "uninstall", "close", "exit", "quit", "shutdown", "shut down", "restart", "reboot",
    "logout", "log out", "sign out", "signout", "send", "submit", "publish", "broadcast",
    "pay", "payment", "checkout", "purchase", "buy now", "place order", "transfer", "wire",
    "overwrite", "empty trash", "empty recycle", "deactivate", "terminate",
)

# 折疊／展開／更多功能線索（通用跨軟體）
_EXPAND_CUES = (
    "...", "…", "更多", "more", "選項", "options", "進階", "advanced",
    "工具", "tools", "檢視", "view", "插入", "insert", "格式", "format",
    "檔案", "file", "編輯", "edit", "說明", "help", "設定", "settings",
    "偏好", "preferences", "檢視表", "版面", "layout", "設計", "design",
    "資料", "data", "審閱", "review", "開發人員", "developer", "視窗", "window",
)

# 已知屬於對話框/面板觸發的安全按鈕線索
_SAFE_DIALOG_CUES = (
    "尋找", "取代", "搜尋", "跳至", "關於", "字型", "段落", "版面設定", "頁面設定",
    "設定", "選項", "偏好設定", "屬性", "內容", "自訂", "說明", "快捷鍵", "鍵盤",
    "find", "replace", "search", "go to", "about", "font", "paragraph", "page setup",
    "settings", "options", "preferences", "properties", "customize", "shortcuts", "help",
)

_DESTRUCTIVE_EN_RES = [
    re.compile(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", re.IGNORECASE)
    for w in _DESTRUCTIVE_CUES_EN
]


def _safe_proc_name(process_name: str) -> str:
    base = os.path.splitext((process_name or "unknown").lower())[0]
    return re.sub(r"[^a-z0-9_\-]+", "_", base) or "unknown"


def _atlas_path(process_name: str, data_dir: Optional[Path] = None) -> Path:
    return (data_dir or _rp.writable_data_dir("app_atlas")) / f"{_safe_proc_name(process_name)}.json"


def _load_atlas(process_name: str, data_dir: Optional[Path] = None) -> Dict[str, Any]:
    p = _atlas_path(process_name, data_dir)
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("controls"), list):
                return data
        except Exception:
            pass
    return {"process": (process_name or "unknown").lower(), "controls": [], "windows": []}


def _save_atlas(process_name: str, atlas: Dict[str, Any], data_dir: Optional[Path] = None) -> Path:
    p = _atlas_path(process_name, data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    atlas["controls"] = list(atlas.get("controls") or [])[-2000:]
    atlas["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    p.write_text(json.dumps(atlas, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def _control_key(ctrl: Dict[str, Any]) -> Tuple[str, str, str]:
    return (
        str(ctrl.get("kind") or "button").strip().lower(),
        str(ctrl.get("name") or "").strip(),
        str(ctrl.get("where") or "").strip(),
    )


# ---------------------------------------------------------------- 1. 通用風險分級（零寫死）
def is_destructive_control(name: str, help_text: str = "", tooltip: str = "") -> bool:
    """跨語系判斷某控制項是否涉及刪除、關閉、傳送、付款、重設等不可逆／外部副作用。"""
    combined = f"{name} {help_text} {tooltip}".strip()
    if not combined:
        return False
    low = combined.lower()
    if any(w in combined for w in _DESTRUCTIVE_CUES_ZH):
        return True
    if any(rx.search(low) for rx in _DESTRUCTIVE_EN_RES):
        return True
    return False


def classify_control_risk(
    control: Dict[str, Any],
    allow_dialog_probe: bool = False,
) -> str:
    """
    將任意 UI 控制項分級：
      - destructive_skip  : 不可逆／破壞性／外部送出 → 禁止自動觸發，僅能懸停讀 Tooltip 或靜態學習
      - safe_expand       : 選單、分頁、下拉、SplitButton、折疊區 → 可展開觀測再收合
      - safe_toggle       : 開關／核取方塊 → 可切換觀測後立刻還原
      - reversible_dialog : 安全按鈕（會開設定／搜尋／選項等可 Esc 關閉的面板）
      - read_only_hover   : 輸入框、滑桿、清單項目、保守模式下的一般按鈕 → 僅懸停觀測
    """
    name = str(control.get("name") or "").strip()
    kind = str(control.get("kind") or "").strip().lower()
    help_text = str(control.get("help_text") or control.get("description") or "").strip()
    tooltip = str(control.get("tooltip") or "").strip()
    patterns = [str(p).lower() for p in (control.get("patterns") or [])]

    if is_destructive_control(name, help_text, tooltip):
        return "destructive_skip"

    low_name = name.lower()
    if kind in ("menu", "split_button", "combo", "tab") or "expand" in patterns or "select" in patterns:
        return "safe_expand"

    if kind == "toggle" or "toggle" in patterns:
        return "safe_toggle"

    # Windows 慣例：名稱結尾是「...」的按鈕會開對話框（例如「偏好設定...」「另存新檔...」），不是展開選單，
    # 一般學習時只懸停讀提示，deep 模式才試開再用 Esc 關閉。
    opens_dialog = name.endswith("...") or name.endswith("…")
    if kind == "button" and opens_dialog:
        return "reversible_dialog" if allow_dialog_probe else "read_only_hover"

    if kind == "button" and any(cue in low_name for cue in _EXPAND_CUES if cue not in ("...", "…")):
        return "safe_expand"

    if kind in ("input", "slider", "spinner", "item"):
        return "read_only_hover"

    if allow_dialog_probe and kind in ("button", "link"):
        if name.endswith("...") or name.endswith("…") or any(cue in low_name for cue in _SAFE_DIALOG_CUES):
            return "reversible_dialog"
        if "invoke" in patterns:
            return "reversible_dialog"

    return "read_only_hover"


# ---------------------------------------------------------------- 2. 輕量前後快照與差異分析
def _visual_signature_from_hwnd(hwnd: int) -> Optional[List[int]]:
    """
    透過 WGC（零游標轉圈）擷取極輕量 16x16 灰階指紋，偵測純視覺／自繪畫面變化。
    若 WGC 或 PIL 不可用則安靜回傳 None。
    """
    try:
        from core import wgc_capture
        img = wgc_capture.capture_window_wgc(int(hwnd))
        if img is None:
            return None
        small = img.convert("L").resize((16, 16))
        return list(small.getdata())
    except Exception:
        return None


def compute_visual_delta(sig_before: Optional[Sequence[int]], sig_after: Optional[Sequence[int]]) -> float:
    """比較兩個 16x16 灰階指紋的平均正規化像素差異（0.0 ~ 1.0）。"""
    if not sig_before or not sig_after or len(sig_before) != len(sig_after):
        return 0.0
    total = sum(abs(int(a) - int(b)) for a, b in zip(sig_before, sig_after))
    return round(total / (len(sig_before) * 255.0), 4)


def diff_ui_snapshots(
    before: Dict[str, Any],
    after: Dict[str, Any],
    control_name: str = "",
    control_kind: str = "button",
    action_used: str = "",
) -> Dict[str, Any]:
    """
    比對 Before → After UI 快照，產出客觀實測效果報告（零寫死）：
      - category: opens_submenu | switches_tab_or_view | opens_dialog | toggles_feature |
                  reveals_hidden_controls | changes_visual_state | no_observable_change
      - revealed_items: 本次觸發後新露出的控制項名稱清單
      - opened_dialogs: 新開啟的彈窗／對話框標題與內部按鈕摘要
      - state_change: 控制項狀態變化（如 toggle: 0 -> 1）
      - visual_delta: 視覺變化幅度（0.0 ~ 1.0）
      - summary: 白話實測效果說明
    """
    b_ctrls = before.get("controls") or []
    a_ctrls = after.get("controls") or []
    b_keys = {
        (str(c.get("kind") or ""), str(c.get("name") or "").strip(), str(c.get("where") or "").strip())
        for c in b_ctrls
    }
    revealed_full: List[Dict[str, Any]] = []
    revealed_names: List[str] = []
    seen_names = set()
    for c in a_ctrls:
        nm = str(c.get("name") or "").strip()
        if not nm:
            continue
        k = (str(c.get("kind") or ""), nm, str(c.get("where") or "").strip())
        if k not in b_keys:
            revealed_full.append(c)
            if nm not in seen_names and nm != control_name:
                seen_names.add(nm)
                revealed_names.append(nm)

    # 對話框／浮動彈窗差異
    b_dlg_hwnds = {int(d.get("hwnd") or 0) for d in (before.get("dialogs") or [])}
    opened_dialogs: List[Dict[str, Any]] = []
    for d in (after.get("dialogs") or []):
        dh = int(d.get("hwnd") or 0)
        if dh and dh not in b_dlg_hwnds:
            d_ctrls = [str(x).strip() for x in (d.get("controls") or []) if str(x).strip()][:15]
            opened_dialogs.append({
                "title": str(d.get("title") or "").strip() or "未命名彈窗",
                "controls": d_ctrls,
            })

    # 控制項自身狀態差異
    b_st = before.get("target_state") or {}
    a_st = after.get("target_state") or {}
    state_changes: List[str] = []
    for field in ("toggle", "expand", "selected", "value"):
        bv = b_st.get(field)
        av = a_st.get(field)
        if bv is not None and av is not None and bv != av:
            state_changes.append(f"{field}: {bv} -> {av}")
    state_change = "；".join(state_changes)

    # 視覺差異
    visual_delta = compute_visual_delta(before.get("visual_sig"), after.get("visual_sig"))

    # 判定效果分類
    menu_like_revealed = sum(
        1 for c in revealed_full if str(c.get("kind") or "") in ("menu", "item", "split_button")
    )
    if opened_dialogs:
        category = "opens_dialog"
    elif control_kind == "tab" and (revealed_names or visual_delta >= 0.03):
        category = "switches_tab_or_view"
    elif "toggle:" in state_change:
        category = "toggles_feature"
    elif revealed_names and (control_kind in ("menu", "split_button", "combo") or menu_like_revealed >= max(1, len(revealed_names) // 2)):
        category = "opens_submenu"
    elif revealed_names:
        category = "reveals_hidden_controls"
    elif state_change:
        category = "toggles_feature"
    elif visual_delta >= 0.025:
        category = "changes_visual_state"
    else:
        category = "no_observable_change"

    # 組裝白話實測效果摘要
    summary_parts: List[str] = []
    if opened_dialogs:
        d0 = opened_dialogs[0]
        inner = f"，內含：{ '、'.join(d0['controls'][:6]) }" if d0["controls"] else ""
        summary_parts.append(f"會開啟「{d0['title']}」視窗／對話框{inner}")
    if category == "switches_tab_or_view":
        sample = f"（露出 {'、'.join(revealed_names[:8])} 等 {len(revealed_names)} 項控制項）" if revealed_names else ""
        summary_parts.append(f"切換至對應分頁／工具區{sample}")
    elif category == "opens_submenu":
        sample = "、".join(revealed_names[:8])
        more = f" 等共 {len(revealed_names)} 項" if len(revealed_names) > 8 else ""
        summary_parts.append(f"展開下拉／子選單，露出：{sample}{more}")
    elif category == "reveals_hidden_controls":
        sample = "、".join(revealed_names[:8])
        more = f" 等共 {len(revealed_names)} 項" if len(revealed_names) > 8 else ""
        summary_parts.append(f"觸發後露出原本折疊／隱藏的控制項：{sample}{more}")
    if state_change:
        summary_parts.append(f"狀態切換（{state_change}）")
    if visual_delta >= 0.025:
        summary_parts.append(f"主畫面產生明顯視覺變化（差異度 {visual_delta:.2f}）")
    if not summary_parts:
        summary_parts.append("觸發後未觀察到新增彈窗、子選單或顯著狀態變化（可能需要先選取內容或處於特定模式才生效）")

    return {
        "category": category,
        "action_used": action_used,
        "revealed_items": revealed_names[:25],
        "revealed_controls": revealed_full[:40],
        "opened_dialogs": opened_dialogs[:5],
        "state_change": state_change,
        "visual_delta": visual_delta,
        "summary": "；".join(summary_parts),
        "tested_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------------------------------------------------------- 3. Win32 / UIA 即時探測實作（含懸停 Tooltip + 前後實測 + 自動還原）
def _get_cursor_pos() -> Optional[Tuple[int, int]]:
    if os.name != "nt":
        return None
    try:
        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
        pt = _POINT()
        if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    except Exception:
        pass
    return None


def _set_cursor_pos(x: int, y: int) -> bool:
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.user32.SetCursorPos(int(x), int(y)))
    except Exception:
        return False


def _read_control_state(ctrl: Any) -> Dict[str, Any]:
    st: Dict[str, Any] = {}
    try:
        tp = ctrl.GetTogglePattern()
        if tp is not None:
            st["toggle"] = int(tp.ToggleState)
    except Exception:
        pass
    try:
        ep = ctrl.GetExpandCollapsePattern()
        if ep is not None:
            st["expand"] = int(ep.ExpandCollapseState)
    except Exception:
        pass
    try:
        sp = ctrl.GetSelectionItemPattern()
        if sp is not None:
            st["selected"] = bool(sp.IsSelected)
    except Exception:
        pass
    try:
        vp = ctrl.GetValuePattern()
        if vp is not None:
            st["value"] = str(vp.Value or "")[:80]
    except Exception:
        pass
    return st


def _list_owned_dialogs_sync(hwnd: int, auto: Any = None) -> List[Dict[str, Any]]:
    """列出屬於同一個 PID 的可見浮動彈窗／對話框（排除主視窗本身）。"""
    if os.name != "nt":
        return []
    out: List[Dict[str, Any]] = []
    try:
        import win32gui
        import win32process

        _, target_pid = win32process.GetWindowThreadProcessId(int(hwnd))
        if not target_pid:
            return []

        def _cb(h, _):
            try:
                if h == int(hwnd) or not win32gui.IsWindowVisible(h):
                    return True
                _, pid = win32process.GetWindowThreadProcessId(h)
                if pid != target_pid:
                    return True
                cls = (win32gui.GetClassName(h) or "").strip()
                title = (win32gui.GetWindowText(h) or "").strip()
                l, t, r, b = win32gui.GetWindowRect(h)
                w, hgt = r - l, b - t
                if w < 60 or hgt < 40:
                    return True
                # 排除純 tooltip 類別
                if "tooltip" in cls.lower():
                    return True
                inner_controls: List[str] = []
                if auto is not None:
                    try:
                        droot = auto.ControlFromHandle(h)
                        if droot is not None:
                            stack = [(droot, 0)]
                            seen_c = 0
                            while stack and seen_c < 80 and len(inner_controls) < 18:
                                c, dep = stack.pop()
                                seen_c += 1
                                try:
                                    cn = (c.Name or "").strip()
                                    ct = c.ControlTypeName
                                    if cn and ct in (
                                        "ButtonControl", "CheckBoxControl", "RadioButtonControl",
                                        "ComboBoxControl", "EditControl", "TabItemControl", "MenuItemControl",
                                    ) and cn not in inner_controls:
                                        inner_controls.append(cn[:50])
                                    if dep < 4:
                                        for ch in reversed(c.GetChildren()):
                                            stack.append((ch, dep + 1))
                                except Exception:
                                    continue
                    except Exception:
                        pass
                out.append({
                    "hwnd": int(h),
                    "title": title or cls,
                    "class": cls,
                    "controls": inner_controls,
                })
            except Exception:
                pass
            return True

        win32gui.EnumWindows(_cb, None)
    except Exception:
        pass
    return out


def _read_active_tooltips_sync(hwnd: int, auto: Any) -> List[str]:
    """讀取目前螢幕上屬於目標程式或系統浮出的 Tooltip 文字（零點擊、純唯讀）。"""
    texts: List[str] = []
    seen = set()

    def _add(txt: str) -> None:
        s = " ".join((txt or "").split()).strip()
        if s and len(s) >= 2 and s.lower() not in seen:
            seen.add(s.lower())
            texts.append(s[:260])

    # 1. 掃描目標視窗樹中直接掛載的 ToolTipControl
    try:
        root = auto.ControlFromHandle(int(hwnd))
        if root is not None:
            stack = [(root, 0)]
            visited = 0
            while stack and visited < 160:
                c, d = stack.pop()
                visited += 1
                try:
                    if c.ControlTypeName == "ToolTipControl":
                        _add(c.Name or "")
                        _add(getattr(c, "HelpText", "") or "")
                        for ch in c.GetChildren():
                            _add(ch.Name or "")
                    elif d < 3:
                        for ch in reversed(c.GetChildren()):
                            stack.append((ch, d + 1))
                except Exception:
                    continue
    except Exception:
        pass

    # 2. 掃描 Win32 頂層可見 Tooltip 視窗（tooltips_class32 / NetUIHWND / QtToolTip / Chrome_WidgetWin）
    if os.name == "nt":
        try:
            import win32gui
            import win32process

            _, target_pid = win32process.GetWindowThreadProcessId(int(hwnd))

            def _cb(h, _):
                try:
                    if h == int(hwnd) or not win32gui.IsWindowVisible(h):
                        return True
                    cls = (win32gui.GetClassName(h) or "").strip()
                    _, pid = win32process.GetWindowThreadProcessId(h)
                    low_cls = cls.lower()
                    is_tt_cls = ("tooltip" in low_cls) or ("netui" in low_cls and pid == target_pid)
                    if not is_tt_cls:
                        return True
                    l, t, r, b = win32gui.GetWindowRect(h)
                    if (r - l) > 760 or (b - t) > 420 or (r - l) <= 4 or (b - t) <= 4:
                        return True
                    wt = (win32gui.GetWindowText(h) or "").strip()
                    if wt:
                        _add(wt)
                    tc = auto.ControlFromHandle(h)
                    if tc is not None:
                        _add(tc.Name or "")
                        for ch in list(tc.GetChildren())[:12]:
                            _add(ch.Name or "")
                except Exception:
                    pass
                return True

            win32gui.EnumWindows(_cb, None)
        except Exception:
            pass
    return texts


def _extract_ctrl_metadata(ctrl: Any, parent_path: str = "") -> Optional[Dict[str, Any]]:
    """從單一 UIA Control 抽出精簡中繼資料與螢幕座標。"""
    from core import app_atlas

    try:
        ctype = ctrl.ControlTypeName
        name = (ctrl.Name or "").strip()
    except Exception:
        return None
    kind = app_atlas._ACTION_TYPES.get(ctype)
    if not kind or not name or len(name) > 90 or kind in ("menubar", "toolbar", "submenu"):
        return None

    rect_tuple = None
    try:
        r = ctrl.BoundingRectangle
        if r and (r.right - r.left) >= 6 and (r.bottom - r.top) >= 6:
            rect_tuple = (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        pass

    is_offscreen = False
    try:
        is_offscreen = bool(getattr(ctrl, "IsOffscreen", False))
    except Exception:
        pass

    help_text = ""
    try:
        help_text = (getattr(ctrl, "HelpText", "") or "").strip()[:180]
    except Exception:
        pass
    description = ""
    try:
        description = ((getattr(ctrl, "FullDescription", "") or "") or (getattr(ctrl, "ItemStatus", "") or "")).strip()[:180]
    except Exception:
        pass
    shortcut = ""
    try:
        shortcut = (ctrl.AcceleratorKey or "").strip()
    except Exception:
        pass
    patterns = app_atlas._detect_uia_patterns(ctrl)

    entry: Dict[str, Any] = {
        "kind": kind,
        "name": name,
        "where": parent_path,
        "shortcut": shortcut,
        "patterns": patterns,
        "rect": rect_tuple,
        "offscreen": is_offscreen,
    }
    if help_text and help_text.lower() != name.lower():
        entry["help_text"] = help_text
    if description and description.lower() not in (name.lower(), help_text.lower()):
        entry["description"] = description
    return entry


def _collect_live_controls_sync(auto: Any, hwnd: int, max_nodes: int = 420) -> List[Tuple[Any, Dict[str, Any]]]:
    """收集視窗內可互動控制項物件及中繼資料，回傳 [(uia_ctrl, meta), ...]。"""
    from core import app_atlas

    root = auto.ControlFromHandle(int(hwnd))
    if root is None:
        return []
    out: List[Tuple[Any, Dict[str, Any]]] = []
    seen = set()
    stack = [(root, 0, "")]
    visited = 0
    while stack and visited < max_nodes:
        ctrl, depth, parent_path = stack.pop()
        visited += 1
        try:
            ctype = ctrl.ControlTypeName
            cname = (ctrl.Name or "").strip()
        except Exception:
            continue
        kind = app_atlas._ACTION_TYPES.get(ctype)
        next_path = parent_path
        if kind and cname and len(cname) <= 90:
            meta = _extract_ctrl_metadata(ctrl, parent_path)
            if meta is not None:
                k = (meta["kind"], meta["name"], meta["where"])
                if k not in seen:
                    seen.add(k)
                    out.append((ctrl, meta))
            if kind in ("menubar", "toolbar", "menu", "tab", "submenu", "split_button"):
                next_path = f"{parent_path} > {cname}" if parent_path else cname
        if depth < 7:
            try:
                for ch in reversed(ctrl.GetChildren()):
                    stack.append((ch, depth + 1, next_path))
            except Exception:
                pass
    return out


def _probe_single_control_live_sync(
    auto: Any,
    hwnd: int,
    ctrl: Any,
    meta: Dict[str, Any],
    risk_level: str,
    hover_delay_sec: float = 0.42,
    capture_visual: bool = True,
    user_busy_fn: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """
    對單一活體控制項執行：
      1) 安全懸停抓 Tooltip（所有可見控制項皆適用，包含高風險按鈕！）
      2) 若 risk_level 允許（safe_expand / safe_toggle / reversible_dialog），執行 Before→Action→After 實測並自動還原。
    """
    from core import app_atlas

    result: Dict[str, Any] = {
        "tooltip": "",
        "observed_effect": None,
        "user_interrupted": False,
        "reverted": True,
    }

    if user_busy_fn and user_busy_fn():
        result["user_interrupted"] = True
        return result

    # --- Step A: 零副作用懸停讀 Tooltip ---
    rect = meta.get("rect")
    if rect and not meta.get("offscreen"):
        l, t, r, b = rect
        cx, cy = (l + r) // 2, (t + b) // 2
        if cx > 0 and cy > 0:
            before_tts = set(_read_active_tooltips_sync(hwnd, auto))
            _set_cursor_pos(cx, cy)
            # 分段等待，期間若使用者手動移動滑鼠立刻中止讓出
            steps = max(2, int(hover_delay_sec / 0.12))
            for _ in range(steps):
                time.sleep(hover_delay_sec / steps)
                if user_busy_fn and user_busy_fn():
                    result["user_interrupted"] = True
                    return result
                cur = _get_cursor_pos()
                if cur is not None and (abs(cur[0] - cx) > 20 or abs(cur[1] - cy) > 20):
                    result["user_interrupted"] = True
                    return result
            after_tts = _read_active_tooltips_sync(hwnd, auto)
            fresh_tts = [
                tt for tt in after_tts
                if tt not in before_tts and tt.strip().lower() != meta["name"].strip().lower()
            ]
            if fresh_tts:
                result["tooltip"] = " — ".join(fresh_tts[:2])[:260]

    # 若為破壞性按鈕或純懸停模式，只收集 Tooltip，絕不觸發點擊
    if risk_level in ("destructive_skip", "read_only_hover"):
        return result

    if user_busy_fn and user_busy_fn():
        result["user_interrupted"] = True
        return result

    # --- Step B: Before 快照 ---
    before_snap = {
        "controls": app_atlas._walk_uia(hwnd),
        "dialogs": _list_owned_dialogs_sync(hwnd, auto=auto),
        "target_state": _read_control_state(ctrl),
        "visual_sig": _visual_signature_from_hwnd(hwnd) if capture_visual else None,
    }

    # --- Step C: 執行安全互動 ---
    action_used = ""
    expanded_via_pattern = False
    toggled_via_pattern = False
    reselect_after = None  # 切換分頁後要切回去的原本那一頁
    kind_now = str(meta.get("kind") or "").lower()
    try:
        if risk_level == "safe_expand":
            try:
                ep = ctrl.GetExpandCollapsePattern()
                if ep is not None:
                    ep.Expand()
                    expanded_via_pattern = True
                    action_used = "uia_expand"
            except Exception:
                pass
            if not action_used and kind_now == "tab":
                # 分頁：記下原本選的那一頁，看完切回去
                try:
                    sp = ctrl.GetSelectionItemPattern()
                    if sp is not None:
                        try:
                            container = sp.SelectionContainer
                            prev = container.GetSelectionPattern().GetSelection() if container else []
                            reselect_after = prev[0] if prev else None
                        except Exception:
                            reselect_after = None
                        if reselect_after is None:
                            return result  # 不知道怎麼切回去就不切
                        sp.Select()
                        action_used = "uia_select"
                except Exception:
                    pass
            if not action_used:
                # 沒有「展開」能力的選單項目／清單項目：Invoke 等於真的執行那個指令（儲存、貼上、列印…）
                # 或改掉選取狀態而且還原不了，一律不觸發，只保留懸停學到的提示
                result["not_probed"] = "沒有可還原的展開方式，為了安全不觸發"
                return result
        elif risk_level == "safe_toggle":
            try:
                tp = ctrl.GetTogglePattern()
                if tp is not None:
                    tp.Toggle()
                    toggled_via_pattern = True
                    action_used = "uia_toggle"
            except Exception:
                pass
            if not action_used:
                # 選項按鈕（RadioButton）等沒有 Toggle 能力的控制項：點下去會改掉設定且無法切回，不觸發
                result["not_probed"] = "沒有可還原的切換方式，為了安全不觸發"
                return result
        elif risk_level == "reversible_dialog":
            try:
                ctrl.Invoke()
                action_used = "uia_invoke"
            except Exception:
                ctrl.Click()
                action_used = "uia_click"
    except Exception:
        return result

    time.sleep(0.32)

    # --- Step D: After 快照與效果差異計算 ---
    after_snap = {
        "controls": app_atlas._walk_uia(hwnd),
        "dialogs": _list_owned_dialogs_sync(hwnd, auto=auto),
        "target_state": _read_control_state(ctrl),
        "visual_sig": _visual_signature_from_hwnd(hwnd) if capture_visual else None,
    }
    effect = diff_ui_snapshots(
        before_snap,
        after_snap,
        control_name=meta["name"],
        control_kind=meta["kind"],
        action_used=action_used,
    )

    # --- Step E: 自動安全還原現場（絕不存檔／不按 Enter）---
    reverted = True
    try:
        if expanded_via_pattern:
            ep = ctrl.GetExpandCollapsePattern()
            if ep is not None:
                ep.Collapse()
                time.sleep(0.15)
        elif toggled_via_pattern:
            tp = ctrl.GetTogglePattern()
            if tp is not None:
                tp.Toggle()
                time.sleep(0.15)
        elif reselect_after is not None:
            try:
                reselect_after.GetSelectionItemPattern().Select()
                time.sleep(0.15)
            except Exception:
                reverted = False
        elif effect.get("opened_dialogs") or effect.get("category") in ("opens_submenu", "opens_dialog"):
            auto.SendKeys("{Esc}")
            time.sleep(0.22)
            # 若對話框仍在，再補一次 Esc 確保關閉
            remaining = _list_owned_dialogs_sync(hwnd, auto=None)
            before_ids = {int(d.get("hwnd") or 0) for d in before_snap["dialogs"]}
            still_open = [d for d in remaining if int(d.get("hwnd") or 0) not in before_ids]
            if still_open:
                auto.SendKeys("{Esc}")
                time.sleep(0.20)
                remaining2 = _list_owned_dialogs_sync(hwnd, auto=None)
                reverted = not any(int(d.get("hwnd") or 0) not in before_ids for d in remaining2)
    except Exception:
        reverted = False

    effect["reverted"] = reverted
    result["observed_effect"] = effect
    result["reverted"] = reverted
    return result


# ---------------------------------------------------------------- 4. 離線 + LLM 自主理解歸納
def synthesize_deterministic_card(ctrl: Dict[str, Any]) -> Dict[str, Any]:
    """
    不呼叫 LLM 時也能將「UIA 說明 + 懸停 Tooltip + 實測前後差異」轉成清楚的功能用途與效果卡片。
    """
    name = str(ctrl.get("name") or "").strip()
    kind = str(ctrl.get("kind") or "button").strip()
    where = str(ctrl.get("where") or "").strip()
    tooltip = str(ctrl.get("tooltip") or "").strip()
    help_text = str(ctrl.get("help_text") or ctrl.get("description") or "").strip()
    shortcut = str(ctrl.get("shortcut") or "").strip()
    obs = ctrl.get("observed_effect") if isinstance(ctrl.get("observed_effect"), dict) else None
    risk = str(ctrl.get("risk_level") or classify_control_risk(ctrl))

    verified_by = list(ctrl.get("verified_by") or [])
    if "uia" not in verified_by:
        verified_by.append("uia")
    if tooltip and "hover_tooltip" not in verified_by:
        verified_by.append("hover_tooltip")
    if obs and "empirical_probe" not in verified_by:
        verified_by.append("empirical_probe")

    # 計算信心度
    confidence = 0.45
    if help_text:
        confidence = max(confidence, 0.72)
    if tooltip:
        confidence = max(confidence, 0.85)
    if obs and obs.get("category") != "no_observable_change":
        confidence = max(confidence, 0.94 if (tooltip or help_text) else 0.88)

    # 功能用途
    purpose = str(ctrl.get("learned_purpose") or "").strip()
    if not purpose:
        if tooltip:
            purpose = tooltip
        elif help_text:
            purpose = help_text
        elif obs and obs.get("revealed_items"):
            purpose = f"提供「{'、'.join(obs['revealed_items'][:5])}」等相關功能入口"
        elif obs and obs.get("opened_dialogs"):
            purpose = f"開啟「{obs['opened_dialogs'][0].get('title', name)}」設定／操作視窗"
        else:
            kind_label = {
                "menu": "選單項目", "tab": "功能分頁", "toggle": "功能開關",
                "split_button": "複合按鈕（含下拉選項）", "combo": "下拉選擇器",
                "input": "輸入欄位", "button": "操作按鈕",
            }.get(kind, "控制項")
            loc = f"位於「{where}」的" if where else ""
            purpose = f"{loc}「{name}」{kind_label}" + (f"（快捷鍵 {shortcut}）" if shortcut else "")

    # 按下效果
    effect_text = str(ctrl.get("learned_effect") or "").strip()
    if obs and obs.get("summary"):
        effect_text = f"【實測】{obs['summary']}"
    elif not effect_text:
        if risk == "destructive_skip":
            effect_text = "【安全跳過實測】涉及刪除／關閉／送出／重設等不可逆動作，操作前需謹慎或先確認。"
        elif tooltip:
            effect_text = f"【官方提示】{tooltip}"
        elif help_text:
            effect_text = f"【介面說明】{help_text}"

    when_to_use = str(ctrl.get("when_to_use") or "").strip()
    if not when_to_use:
        if obs and obs.get("revealed_items"):
            when_to_use = f"需要執行「{'、'.join(obs['revealed_items'][:4])}」相關操作時"
        elif where:
            when_to_use = f"在「{where}」區需要「{name}」功能時"
        else:
            when_to_use = f"需要執行「{name}」時"

    out = dict(ctrl)
    out["risk_level"] = risk
    out["learned_purpose"] = purpose[:260]
    if effect_text:
        out["learned_effect"] = effect_text[:300]
    out["when_to_use"] = when_to_use[:180]
    out["verified_by"] = verified_by
    out["confidence"] = round(confidence, 2)
    return out


async def synthesize_button_knowledge_async(
    app_name: str,
    controls: List[Dict[str, Any]],
    call_llm_fn: Optional[Callable[..., Any]] = None,
    app_context: str = "",
    batch_size: int = 16,
    max_controls: int = 48,
) -> List[Dict[str, Any]]:
    """
    對學到的按鈕批次呼叫 LLM 歸納「具體用途 + 按下效果 + 適用情境」，
    嚴格以實測證據（Tooltip / HelpText / observed_effect）為本；若無 LLM 或呼叫失敗則無縫使用離線規則卡片。
    """
    enriched = [synthesize_deterministic_card(c) for c in controls]
    if not callable(call_llm_fn) or not enriched:
        return enriched

    # 挑選最值得 LLM 深入語意解釋的按鈕（優先有實測效果／Tooltip／未經 LLM 歸納的主要互動控制項）
    candidates_idx: List[int] = []
    for idx, c in enumerate(enriched):
        if "llm_synthesis" in (c.get("verified_by") or []):
            continue
        if c.get("kind") in ("button", "split_button", "menu", "tab", "toggle", "combo", "link"):
            candidates_idx.append(idx)
    candidates_idx = candidates_idx[:max_controls]

    for start in range(0, len(candidates_idx), batch_size):
        chunk_indices = candidates_idx[start : start + batch_size]
        payload_items = []
        for local_i, g_idx in enumerate(chunk_indices):
            c = enriched[g_idx]
            obs = c.get("observed_effect") if isinstance(c.get("observed_effect"), dict) else {}
            payload_items.append({
                "id": local_i,
                "name": c.get("name", ""),
                "kind": c.get("kind", ""),
                "where": c.get("where", ""),
                "shortcut": c.get("shortcut", ""),
                "help_text": c.get("help_text") or c.get("description") or "",
                "tooltip": c.get("tooltip") or "",
                "risk_level": c.get("risk_level") or "",
                "observed_effect": obs.get("summary") or "",
                "revealed_items": (obs.get("revealed_items") or [])[:10],
            })

        prompt = (
            f"你正在為本機軟體「{app_name}」建立『每個按鈕的功能與效果知識庫』。\n"
            + (f"軟體背景：{app_context[:400]}\n" if app_context else "")
            + "請根據下方每個按鈕的真實探索資料（名稱、位置、官方 Tooltip、HelpText、實測按下後的效果與展開子項目），\n"
            "用精簡繁體中文回傳嚴格 JSON 陣列（不要加任何多餘解釋文字或 markdown 圍欄），每筆包含：\n"
            '  {"id": 0, "purpose": "這個按鈕具體能做什麼", "effect": "按下或切換後實際會發生什麼效果（若無實測請標明『推定：』）", "when_to_use": "什麼任務情境該使用它"}\n'
            f"按鈕清單：\n{json.dumps(payload_items, ensure_ascii=False)}"
        )
        try:
            resp = await call_llm_fn(
                [{"role": "user", "content": prompt}],
                temperature=0.15,
            )
            raw = resp.get("content", "") if isinstance(resp, dict) else str(resp or "")
            m = re.search(r"\[[\s\S]*\]", raw)
            if not m:
                continue
            parsed = json.loads(m.group(0))
            if not isinstance(parsed, list):
                continue
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                lid = item.get("id")
                if not isinstance(lid, int) or lid < 0 or lid >= len(chunk_indices):
                    continue
                target = enriched[chunk_indices[lid]]
                p_txt = str(item.get("purpose") or "").strip()
                e_txt = str(item.get("effect") or "").strip()
                w_txt = str(item.get("when_to_use") or "").strip()
                if p_txt:
                    target["learned_purpose"] = p_txt[:260]
                if e_txt:
                    target["learned_effect"] = e_txt[:300]
                if w_txt:
                    target["when_to_use"] = w_txt[:180]
                vb = list(target.get("verified_by") or [])
                if "llm_synthesis" not in vb:
                    vb.append("llm_synthesis")
                target["verified_by"] = vb
                target["confidence"] = round(max(float(target.get("confidence") or 0.5), 0.78), 2)
        except Exception as e:
            logger.debug("LLM button synthesis batch skipped: %s", e)
            continue

    return enriched


# ---------------------------------------------------------------- 5. 完整主動探索入口（支援測試注入）
def _merge_controls_into_atlas(
    atlas: Dict[str, Any],
    updates: List[Dict[str, Any]],
) -> Tuple[int, int]:
    """將探索／驗證後的控制項知識原地合併進 atlas['controls']，回傳 (added, updated)。"""
    by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {
        _control_key(c): c for c in (atlas.get("controls") or [])
    }
    added = 0
    updated = 0
    for item in updates:
        clean = {k: v for k, v in item.items() if k not in ("rect", "offscreen") and v not in (None, "")}
        k = _control_key(clean)
        prev = by_key.get(k)
        if prev is None:
            atlas.setdefault("controls", []).append(clean)
            by_key[k] = clean
            added += 1
        else:
            changed = False
            for fld in (
                "shortcut", "access_key", "help_text", "description", "automation_id",
                "patterns", "tooltip", "risk_level", "observed_effect",
                "learned_purpose", "learned_effect", "when_to_use", "verified_by", "confidence",
            ):
                new_val = clean.get(fld)
                if new_val in (None, "", []):
                    continue
                if fld == "verified_by":
                    merged_vb = list(dict.fromkeys(list(prev.get("verified_by") or []) + list(new_val)))
                    if merged_vb != prev.get("verified_by"):
                        prev["verified_by"] = merged_vb
                        changed = True
                elif fld == "confidence":
                    nv = max(float(prev.get("confidence") or 0.0), float(new_val))
                    if nv != prev.get("confidence"):
                        prev["confidence"] = round(nv, 2)
                        changed = True
                elif fld == "observed_effect":
                    # 新的有意義實測覆蓋舊的無變化紀錄
                    old_obs = prev.get("observed_effect") if isinstance(prev.get("observed_effect"), dict) else None
                    if not old_obs or new_val.get("category") != "no_observable_change":
                        prev["observed_effect"] = new_val
                        changed = True
                elif new_val != prev.get(fld):
                    prev[fld] = new_val
                    changed = True
            if changed:
                updated += 1
    return added, updated


def learn_buttons_sync(
    hwnd: int,
    process_name: str,
    mode: str = "safe_probe",
    max_controls: int = 24,
    hover_delay_sec: float = 0.40,
    capture_visual: bool = True,
    data_dir: Optional[Path] = None,
    user_busy_fn: Optional[Callable[[], bool]] = None,
    probe_backend: Optional[Callable[..., List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """
    對已開啟的任意軟體視窗進行按鈕自主學習（同步版，供 asyncio.to_thread 呼叫）：
      - mode="hover"      : 只懸停抓官方 Tooltip（完全不點擊任何按鈕，絕對零副作用）
      - mode="safe_probe" : 懸停抓 Tooltip + 安全展開選單/分頁/下拉 + 安全切換可逆開關 + 自動還原
      - mode="deep"       : 包含 safe_probe + 可逆對話框按鈕試按（觀測後 Esc 關閉還原）
    `probe_backend` 可於單元測試注入假探測器，不觸碰真實桌面。
    """
    mode_norm = (mode or "safe_probe").strip().lower()
    allow_dialog_probe = mode_norm == "deep"
    hover_only = mode_norm == "hover"

    atlas = _load_atlas(process_name, data_dir=data_dir)
    probed_entries: List[Dict[str, Any]] = []
    discovered_subcontrols: List[Dict[str, Any]] = []
    tooltips_captured = 0
    effects_verified = 0
    skipped_destructive = 0
    user_interrupted = False

    if callable(probe_backend):
        # 測試注入模式
        raw_items = probe_backend(hwnd, mode_norm, max_controls)
        for item in raw_items:
            entry = dict(item)
            entry["risk_level"] = classify_control_risk(entry, allow_dialog_probe=allow_dialog_probe)
            if entry["risk_level"] == "destructive_skip":
                skipped_destructive += 1
            if entry.get("tooltip"):
                tooltips_captured += 1
            obs = entry.get("observed_effect")
            if isinstance(obs, dict) and obs.get("summary"):
                effects_verified += 1
                for rc in (obs.get("revealed_controls") or []):
                    rc_copy = dict(rc)
                    rc_copy.setdefault("hidden", True)
                    rc_copy.setdefault("discovered_via", f"button_probe:{entry.get('name', '')}")
                    discovered_subcontrols.append(rc_copy)
            probed_entries.append(synthesize_deterministic_card(entry))
    else:
        import uiautomation as auto

        orig_cursor = _get_cursor_pos()

        def _run_in_uia() -> None:
            nonlocal tooltips_captured, effects_verified, skipped_destructive, user_interrupted
            live_items = _collect_live_controls_sync(auto, hwnd, max_nodes=420)
            known = {_control_key(c): c for c in (atlas.get("controls") or [])}
            # 優先探索：還沒學過（或軟體更新後待重新驗證）的 → 選單/分頁/下拉/開關 → 缺說明的按鈕 → 其餘
            # 已學過的排最後，所以每跑一次都會往下學新的一批，多跑幾次就能把整個軟體學完。
            def _priority(pair: Tuple[Any, Dict[str, Any]]) -> Tuple[int, int, int]:
                m = pair[1]
                learned = 1 if is_probed(known.get(_control_key(m))) else 0
                r = classify_control_risk(m, allow_dialog_probe=allow_dialog_probe)
                rank = {
                    "safe_expand": 0,
                    "safe_toggle": 1,
                    "reversible_dialog": 2,
                    "read_only_hover": 3,
                    "destructive_skip": 4,
                }.get(r, 5)
                has_desc = 1 if (m.get("help_text") or m.get("description")) else 0
                return (learned, rank, has_desc)

            live_items.sort(key=_priority)

            for ctrl_obj, meta in live_items[:max_controls]:
                if user_busy_fn and user_busy_fn():
                    user_interrupted = True
                    break
                risk = classify_control_risk(meta, allow_dialog_probe=allow_dialog_probe)
                if risk == "destructive_skip":
                    skipped_destructive += 1
                effective_risk = "read_only_hover" if hover_only else risk

                probe = _probe_single_control_live_sync(
                    auto=auto,
                    hwnd=hwnd,
                    ctrl=ctrl_obj,
                    meta=meta,
                    risk_level=effective_risk,
                    hover_delay_sec=hover_delay_sec,
                    capture_visual=capture_visual,
                    user_busy_fn=user_busy_fn,
                )
                if probe.get("user_interrupted"):
                    user_interrupted = True
                    break

                entry = dict(meta)
                entry["risk_level"] = risk
                if probe.get("tooltip"):
                    entry["tooltip"] = probe["tooltip"]
                    tooltips_captured += 1
                obs = probe.get("observed_effect")
                if isinstance(obs, dict):
                    # 儲存時移除過肥的 revealed_controls 明細，先合併進 atlas
                    sub_ctrls = list(obs.pop("revealed_controls", []) or [])
                    entry["observed_effect"] = obs
                    if obs.get("category") != "no_observable_change":
                        effects_verified += 1
                    for sc in sub_ctrls:
                        sc_copy = dict(sc)
                        sc_copy.setdefault("hidden", True)
                        sc_copy.setdefault("discovered_via", f"button_probe:{meta['name']}")
                        discovered_subcontrols.append(synthesize_deterministic_card(sc_copy))

                probed_entries.append(synthesize_deterministic_card(entry))

        try:
            init_ctx = getattr(auto, "UIAutomationInitializerInThread", None)
            if init_ctx is not None:
                with init_ctx():
                    _run_in_uia()
            else:
                _run_in_uia()
        finally:
            if orig_cursor is not None and not user_interrupted:
                _set_cursor_pos(orig_cursor[0], orig_cursor[1])

    added, updated = _merge_controls_into_atlas(atlas, probed_entries + discovered_subcontrols)
    # 這次實際探測過的按鈕：清掉「軟體更新後待重新驗證」標記
    probed_keys = {_control_key(e) for e in probed_entries}
    for c in atlas.get("controls") or []:
        if c.get("stale") and _control_key(c) in probed_keys:
            c.pop("stale", None)
            # 新版重新實測過：舊版的 LLM 歸納不算數，讓它依新證據重新歸納
            c["verified_by"] = [v for v in (c.get("verified_by") or []) if v != "llm_synthesis"]
    if atlas.get("update_pending") and not any(c.get("stale") for c in atlas.get("controls") or []):
        atlas.pop("update_pending", None)
    saved_path = _save_atlas(process_name, atlas, data_dir=data_dir)
    cov = coverage(process_name, data_dir=data_dir)
    return {
        "coverage": cov,
        "ok": True,
        "process": process_name,
        "mode": mode_norm,
        "probed_count": len(probed_entries),
        "tooltips_captured": tooltips_captured,
        "effects_verified": effects_verified,
        "discovered_subcontrols": len(discovered_subcontrols),
        "skipped_destructive": skipped_destructive,
        "user_interrupted": user_interrupted,
        "added": added,
        "updated": updated,
        "total_controls": len(atlas.get("controls") or []),
        "saved_to": str(saved_path),
    }


# ---------------------------------------------------------------- 學習進度與軟體更新
def is_probed(ctrl: Optional[Dict[str, Any]]) -> bool:
    """這個按鈕是否真的學過（抓過官方提示或實測過效果），而且不是軟體更新後待重新驗證的舊知識。"""
    if not ctrl or ctrl.get("stale"):
        return False
    vb = ctrl.get("verified_by") or []
    return bool(ctrl.get("tooltip") or isinstance(ctrl.get("observed_effect"), dict)
                or "hover_tooltip" in vb or "empirical_probe" in vb or "live_usage" in vb)


def coverage(process_name: str, data_dir: Optional[Path] = None, sample: int = 15) -> Dict[str, Any]:
    """某個軟體的按鈕學習進度：總共認得幾個、真的學過幾個、還有哪些沒學（或更新後待重新驗證）。"""
    atlas = _load_atlas(process_name, data_dir=data_dir)
    controls = [c for c in atlas.get("controls") or [] if c.get("name")]
    probed = [c for c in controls if is_probed(c)]
    stale = [c for c in controls if c.get("stale")]
    remaining = [c for c in controls if not is_probed(c)]
    total = len(controls)
    verified = [c for c in probed if (c.get("verification") or {}).get("status") == "confirmed"]
    return {
        "total": total,
        "learned": len(probed),
        "verified": len(verified),
        "stale": len(stale),
        "remaining": len(remaining),
        "percent": round(100.0 * len(probed) / total, 1) if total else 0.0,
        "remaining_sample": [f"{c.get('kind', '')}「{c.get('name', '')}」" for c in remaining[:sample]],
        "update_pending": atlas.get("update_pending"),
    }


# ---------------------------------------------------------------- 學完自我驗證：學到的東西對不對
_SHORTCUT_IN_TEXT = re.compile(r"(?:ctrl|alt|shift|win)\s*\+\s*[a-z0-9]+(?:\s*\+\s*[a-z0-9]+)*|f\d{1,2}\b", re.IGNORECASE)


def _norm_text(s: str) -> str:
    return re.sub(r"[\s\(\)（）\[\]：:，,。.\-]+", "", (s or "").lower())


def _texts_agree(a: str, b: str) -> bool:
    """兩次讀到的說明是不是同一件事（完全相同、互相包含，或字元雙字組重疊六成以上）。"""
    x, y = _norm_text(a), _norm_text(b)
    if not x or not y:
        return False
    if x == y or x in y or y in x:
        return True
    gx = {x[i:i + 2] for i in range(len(x) - 1)}
    gy = {y[i:i + 2] for i in range(len(y) - 1)}
    return bool(gx and gy) and len(gx & gy) / max(1, min(len(gx), len(gy))) >= 0.6


def _shortcut_of(text: str) -> str:
    m = _SHORTCUT_IN_TEXT.search(text or "")
    return re.sub(r"\s+", "", m.group(0)).lower() if m else ""


def verify_learned_controls(
    process_name: str,
    live: List[Dict[str, Any]],
    data_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """拿「現在重新讀一次」的結果（live：[{kind,name,where,tooltip?}]）檢查已學的按鈕知識：
    - 官方提示跟上次一樣 → 確認正確；不一樣 → 以新的為準，舊的 AI 歸納作廢並標成待重學；
    - 記下的快捷鍵跟提示裡寫的不同 → 以提示為準修正；
    - 只有 AI 推測、沒有任何實際證據（提示／介面說明／實測效果）的功能說明 → 標成「推測，未經證實」，不算學會。
    回傳統計。"""
    atlas = _load_atlas(process_name, data_dir=data_dir)
    controls = atlas.get("controls") or []
    live_by_key = {_control_key(m): m for m in live or []}
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    stats = {"confirmed": 0, "corrected": 0, "guesses": 0, "not_seen": 0, "checked": 0}
    details: List[str] = []
    for c in controls:
        k = _control_key(c)
        lv = live_by_key.get(k)
        vb = list(c.get("verified_by") or [])
        has_evidence = bool(c.get("tooltip") or c.get("help_text") or c.get("description")
                            or isinstance(c.get("observed_effect"), dict))
        if "llm_synthesis" in vb and not has_evidence:
            c["verification"] = {"status": "guess", "at": now}
            c["confidence"] = min(float(c.get("confidence") or 0.5), 0.4)
            stats["guesses"] += 1
            continue
        if lv is None:
            if is_probed(c):
                stats["not_seen"] += 1
            continue
        new_tip = str(lv.get("tooltip") or "").strip()
        old_tip = str(c.get("tooltip") or "").strip()
        if not new_tip or not old_tip:
            continue
        stats["checked"] += 1
        tip_ok = _texts_agree(old_tip, new_tip)
        sc_new = _shortcut_of(new_tip)
        sc_old = re.sub(r"\s+", "", str(c.get("shortcut") or "")).lower()
        sc_ok = not (sc_new and sc_old and sc_new != sc_old)
        if tip_ok and sc_ok:
            c["verification"] = {"status": "confirmed", "at": now}
            c["confidence"] = round(max(float(c.get("confidence") or 0.7), 0.95), 2)
            stats["confirmed"] += 1
        else:
            c["tooltip"] = new_tip[:260]
            if sc_new:
                c["shortcut"] = sc_new
            c["verified_by"] = [v for v in vb if v != "llm_synthesis"]  # 舊的 AI 歸納依據錯了，作廢
            for fld in ("learned_purpose", "learned_effect", "when_to_use"):
                c.pop(fld, None)
            c["verification"] = {"status": "corrected", "at": now, "old_tooltip": old_tip[:120]}
            stats["corrected"] += 1
            details.append(f"{c.get('kind', '')}「{c.get('name', '')}」：原本記成「{old_tip[:40]}」，實際是「{new_tip[:40]}」")
    atlas["last_verification"] = {"at": now, **stats}
    _save_atlas(process_name, atlas, data_dir=data_dir)
    return {**stats, "corrections": details[:10]}


def verify_learned_sync(hwnd: int, process_name: str, sample: int = 10, data_dir: Optional[Path] = None,
                        user_busy_fn: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
    """學完之後實際再讀一次：重新掃描視窗裡的按鈕，挑幾個已學過的再懸停一次讀官方提示，比對學到的對不對（不點擊）。"""
    import uiautomation as auto
    atlas = _load_atlas(process_name, data_dir=data_dir)
    known = {_control_key(c): c for c in atlas.get("controls") or []}
    live: List[Dict[str, Any]] = []
    interrupted = False

    def _run():
        nonlocal interrupted
        items = _collect_live_controls_sync(auto, hwnd, max_nodes=420)
        rechecked = 0
        for ctrl_obj, meta in items:
            entry = {k: meta.get(k) for k in ("kind", "name", "where")}
            prev = known.get(_control_key(meta))
            if prev and prev.get("tooltip") and rechecked < sample:
                probe = _probe_single_control_live_sync(auto=auto, hwnd=hwnd, ctrl=ctrl_obj, meta=meta,
                                                        risk_level="read_only_hover", capture_visual=False,
                                                        user_busy_fn=user_busy_fn)
                if probe.get("user_interrupted"):
                    interrupted = True
                    break
                entry["tooltip"] = probe.get("tooltip") or ""
                rechecked += 1
            live.append(entry)

    orig = _get_cursor_pos()
    try:
        init = getattr(auto, "UIAutomationInitializerInThread", None)
        if init is not None:
            with init():
                _run()
        else:
            _run()
    finally:
        if orig is not None and not interrupted:
            _set_cursor_pos(orig[0], orig[1])
    if interrupted:
        return {"ok": False, "user_interrupted": True}
    return {"ok": True, **verify_learned_controls(process_name, live, data_dir=data_dir)}


def _ctrl_sig(c: Dict[str, Any]) -> str:
    k = _control_key(c)
    return f"{k[0]}|{k[1]}|{k[2]}"


def mark_stale_after_update(process_name: str, old_version: str, new_version: str,
                            data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """軟體更新了：把舊的按鈕知識標成「待重新驗證」，並記下更新前看過哪些按鈕，之後重新探索時就能比出新增／消失的按鈕。"""
    p = _atlas_path(process_name, data_dir)
    if not p.exists():
        return {"ok": True, "marked": 0, "note": "這個軟體還沒有按鈕地圖，下次開啟時直接學習。"}
    atlas = _load_atlas(process_name, data_dir=data_dir)
    controls = atlas.get("controls") or []
    prev_pending = atlas.get("update_pending") or {}
    before = prev_pending.get("before_keys") or [_ctrl_sig(c) for c in controls if c.get("name")]
    atlas["update_pending"] = {
        "from": prev_pending.get("from") or old_version,
        "to": new_version,
        "since": time.strftime("%Y-%m-%d %H:%M:%S"),
        "before_keys": before[-2000:],
    }
    for c in controls:
        c["stale"] = True
    _save_atlas(process_name, atlas, data_dir=data_dir)
    return {"ok": True, "marked": len(controls)}


async def learn_app_buttons_async(
    hwnd: int,
    process_name: str,
    app_name: str = "",
    mode: str = "safe_probe",
    max_controls: int = 24,
    hover_delay_sec: float = 0.40,
    capture_visual: bool = True,
    call_llm_fn: Optional[Callable[..., Any]] = None,
    app_context: str = "",
    data_dir: Optional[Path] = None,
    user_busy_fn: Optional[Callable[[], bool]] = None,
    probe_backend: Optional[Callable[..., List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """
    完整非同步入口：
      1. 在背景執行緒安全探測按鈕（懸停 Tooltip + Before→After 效果驗證 + 自動還原）
      2. 呼叫 LLM 批次歸納每個按鈕的用途、按下效果與適用情境（若無 LLM 則保留離線規則卡片）
      3. 持久化回 data/app_atlas/<proc>.json 並回傳精簡摘要
    """
    res = await asyncio.to_thread(
        learn_buttons_sync,
        hwnd,
        process_name,
        mode,
        max_controls,
        hover_delay_sec,
        capture_visual,
        data_dir,
        user_busy_fn,
        probe_backend,
    )
    if not res.get("ok"):
        return res

    atlas = _load_atlas(process_name, data_dir=data_dir)
    if callable(call_llm_fn) and atlas.get("controls"):
        synthesized = await synthesize_button_knowledge_async(
            app_name=app_name or process_name,
            controls=atlas["controls"],
            call_llm_fn=call_llm_fn,
            app_context=app_context,
        )
        atlas["controls"] = synthesized
        _save_atlas(process_name, atlas, data_dir=data_dir)
        res["llm_synthesized"] = sum(
            1 for c in synthesized if "llm_synthesis" in (c.get("verified_by") or [])
        )
    else:
        res["llm_synthesized"] = 0

    res["button_cards_preview"] = format_button_knowledge(
        process_name, query="", limit=15, data_dir=data_dir
    )
    return res


# ---------------------------------------------------------------- 6. 實戰回饋學習（用中學）
def record_live_interaction_effect(
    process_name: str,
    control_name: str,
    where: str = "",
    kind: str = "button",
    action_used: str = "ui_invoke",
    before_snap: Optional[Dict[str, Any]] = None,
    after_snap: Optional[Dict[str, Any]] = None,
    observed_summary: str = "",
    tooltip: str = "",
    data_dir: Optional[Path] = None,
    task: str = "",
) -> Dict[str, Any]:
    """
    在代理平常實際幫使用者操作任何軟體時呼叫（task＝這次是為了什麼任務按的，記成「用過的情境」）：
    將剛才按下的按鈕與觀察到的真實結果寫進知識庫，實現「越用越懂每個按鈕」。
    """
    if not process_name or not control_name:
        return {"ok": False, "error": "missing process_name or control_name"}

    atlas = _load_atlas(process_name, data_dir=data_dir)
    if not where:  # 地圖裡已經有同名按鈕（而且只有一個）→ 沿用它的位置，避免重複一筆
        same = [c for c in atlas.get("controls") or []
                if c.get("name") == control_name.strip() and str(c.get("kind") or "button") == kind]
        if len(same) == 1:
            where = str(same[0].get("where") or "")
    obs: Optional[Dict[str, Any]] = None
    if before_snap is not None and after_snap is not None:
        obs = diff_ui_snapshots(
            before_snap,
            after_snap,
            control_name=control_name,
            control_kind=kind,
            action_used=action_used,
        )
        obs.pop("revealed_controls", None)
    elif observed_summary:
        obs = {
            "category": "live_usage_verified",
            "action_used": action_used,
            "revealed_items": [],
            "opened_dialogs": [],
            "state_change": "",
            "visual_delta": 0.0,
            "summary": observed_summary.strip()[:260],
            "reverted": False,
            "tested_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    entry: Dict[str, Any] = {
        "kind": kind,
        "name": control_name.strip(),
        "where": where.strip(),
        "verified_by": ["live_usage"],
    }
    if tooltip:
        entry["tooltip"] = tooltip.strip()[:260]
    if obs:
        entry["observed_effect"] = obs

    card = synthesize_deterministic_card(entry)
    card["confidence"] = round(max(float(card.get("confidence") or 0.7), 0.92), 2)
    added, updated = _merge_controls_into_atlas(atlas, [card])
    k = _control_key(card)
    for c in atlas.get("controls") or []:
        if _control_key(c) == k:
            c.pop("stale", None)  # 新版實際用過了，知識是新的
            if task.strip():
                used = [u for u in (c.get("used_for") or []) if u != task.strip()[:80]]
                c["used_for"] = (used + [task.strip()[:80]])[-5:]
            break
    _save_atlas(process_name, atlas, data_dir=data_dir)
    return {"ok": True, "added": added, "updated": updated, "card": card}


# ---------------------------------------------------------------- 7. 語意查詢與格式化輸出
def _extract_query_terms(query: str) -> List[str]:
    q = (query or "").strip().lower()
    if not q:
        return []
    terms: List[str] = re.findall(r"[a-z0-9_]{2,}", q)
    for seg in re.findall(r"[\u4e00-\u9fff]{2,}", q):
        if len(seg) <= 4:
            terms.append(seg)
        for i in range(len(seg) - 1):
            terms.append(seg[i : i + 2])
    return list(dict.fromkeys(terms))


def query_learned_buttons(
    process_name: str,
    query: str = "",
    limit: int = 12,
    data_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """
    依自然語言意圖（如「插入表格」「匯出」「切換夜間模式」）查詢該軟體最相關的按鈕知識卡，
    回傳含功能用途、實測效果、展開子項目、路徑與快捷鍵的排序結果。
    """
    atlas = _load_atlas(process_name, data_dir=data_dir)
    controls = atlas.get("controls") or []
    if not controls:
        return []

    terms = _extract_query_terms(query)

    def _score(c: Dict[str, Any]) -> Tuple[float, float]:
        obs = c.get("observed_effect") if isinstance(c.get("observed_effect"), dict) else {}
        primary_hay = " ".join([
            str(c.get("name") or ""),
            str(c.get("tooltip") or ""),
            str(c.get("learned_purpose") or ""),
        ]).lower()
        secondary_hay = " ".join([
            str(c.get("where") or ""),
            str(c.get("help_text") or ""),
            str(c.get("description") or ""),
            str(c.get("learned_effect") or ""),
            str(c.get("when_to_use") or ""),
            " ".join(str(u) for u in (c.get("used_for") or [])),
            str(obs.get("summary") or ""),
            " ".join(str(x) for x in (obs.get("revealed_items") or [])),
        ]).lower()
        rel = 0.0
        for t in terms:
            if t in primary_hay:
                rel += 3.0
            elif t in secondary_hay:
                rel += 1.5
        richness = float(c.get("confidence") or 0.4)
        if obs and obs.get("category") not in (None, "", "no_observable_change"):
            richness += 0.35
        if c.get("tooltip"):
            richness += 0.25
        if c.get("shortcut"):
            richness += 0.10
        return (-(rel + (0.0 if terms and rel == 0.0 else richness)), -richness)

    ranked = sorted(controls, key=_score)
    if terms:
        # 若有查詢詞，優先只取有命中的；全沒命中再退回最高信心度清單
        hits = [
            c for c in ranked
            if any(
                t in " ".join([
                    str(c.get("name") or ""),
                    str(c.get("where") or ""),
                    str(c.get("tooltip") or ""),
                    str(c.get("help_text") or ""),
                    str(c.get("learned_purpose") or ""),
                    str(c.get("learned_effect") or ""),
                    str((c.get("observed_effect") or {}).get("summary") or "") if isinstance(c.get("observed_effect"), dict) else "",
                    " ".join(str(x) for x in ((c.get("observed_effect") or {}).get("revealed_items") or [])) if isinstance(c.get("observed_effect"), dict) else "",
                ]).lower()
                for t in terms
            )
        ]
        if hits:
            ranked = hits
    return [synthesize_deterministic_card(c) for c in ranked[:limit]]


def format_button_knowledge(
    process_name: str,
    query: str = "",
    limit: int = 15,
    data_dir: Optional[Path] = None,
) -> str:
    """把學到的按鈕功能＋實測效果整理成給 Agent 與使用者閱讀的精簡卡片文字。"""
    cards = query_learned_buttons(process_name, query=query, limit=limit, data_dir=data_dir)
    if not cards:
        return ""
    lines = [f"#### 🎛️ {process_name} 按鈕功能與實測效果清冊（依自主探索動態學習，共顯示 {len(cards)} 項）"]
    for c in cards:
        where = f"［{c['where']}］" if c.get("where") else ""
        sc = f" 快捷鍵 `{c['shortcut']}`" if c.get("shortcut") else ""
        vb = c.get("verified_by") or []
        badge = "✅實測" if ("empirical_probe" in vb or "live_usage" in vb) else ("💡提示" if "hover_tooltip" in vb else "📖介面")
        vstat = (c.get("verification") or {}).get("status")
        badge += {"confirmed": "・已驗證", "corrected": "・已修正", "guess": "・推測未證實"}.get(vstat, "")
        purpose = str(c.get("learned_purpose") or "").strip()
        effect = str(c.get("learned_effect") or "").strip()
        line = f"- [{badge}] {c.get('kind', 'ctrl')}「{c.get('name', '')}」{where}{sc}"
        if purpose:
            line += f"\n  功能：{purpose}"
        if effect and effect != purpose:
            line += f"\n  效果：{effect}"
        if c.get("used_for"):
            line += "\n  用過的情境：" + "；".join(c["used_for"][-3:])
        lines.append(line)
    return "\n".join(lines)
