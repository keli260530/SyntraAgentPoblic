# -*- coding: utf-8 -*-
"""
軟體功能地圖（App Atlas）：深度探索任何軟體的每個按鈕用途、選單層級、快捷鍵與隱藏／折疊功能。

做法：透過 Windows 無障礙 API（UIA）走訪視窗控制項，完整提取：
- 選單、按鈕、分頁、開關、輸入框、下拉／折疊控制項的名稱與完整路徑（where）
- 每個按鈕的官方說明（HelpText / FullDescription / ItemStatus / AutomationId）
- 快捷鍵（AcceleratorKey / AccessKey）與支援的互動模式（Invoke / Toggle / ExpandCollapse / Value / RangeValue）
- 隱藏／離屏／深層折疊功能標記（hidden / discovered_via）
存成 data/app_atlas/<程式名>.json，讓代理程式在操作任何軟體前，先了解每個按鈕能做什麼事與隱藏功能在哪裡。
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from core import runtime_paths as _rp

_DATA_DIR = _rp.writable_data_dir("app_atlas")

# 有操作意義的控制項類型
_ACTION_TYPES = {
    "MenuItemControl": "menu", "ButtonControl": "button", "SplitButtonControl": "split_button",
    "TabItemControl": "tab", "HyperlinkControl": "link", "CheckBoxControl": "toggle",
    "RadioButtonControl": "toggle", "ComboBoxControl": "combo", "EditControl": "input",
    "SliderControl": "slider", "SpinnerControl": "spinner",
    "ListItemControl": "item", "TreeItemControl": "item", "MenuBarControl": "menubar",
    "ToolBarControl": "toolbar", "MenuControl": "submenu",
}
_MAX_NODES = 900
_MAX_DEPTH = 14
_MAX_SECONDS = 7.5


def _safe_name(process_name: str) -> str:
    base = os.path.splitext((process_name or "unknown").lower())[0]
    return re.sub(r"[^a-z0-9_\-]+", "_", base) or "unknown"


def atlas_path(process_name: str, data_dir: Optional[Path] = None) -> Path:
    return (data_dir or _rp.writable_data_dir("app_atlas")) / f"{_safe_name(process_name)}.json"


def _detect_uia_patterns(ctrl: Any) -> List[str]:
    """輕量探測控制項支援的原生互動能力（不觸發點擊）。"""
    patterns: List[str] = []
    checks = (
        ("GetInvokePattern", "invoke"),
        ("GetTogglePattern", "toggle"),
        ("GetExpandCollapsePattern", "expand"),
        ("GetSelectionItemPattern", "select"),
        ("GetValuePattern", "value"),
        ("GetRangeValuePattern", "range"),
    )
    for meth, tag in checks:
        fn = getattr(ctrl, meth, None)
        if not callable(fn):
            continue
        try:
            if fn() is not None:
                patterns.append(tag)
        except Exception:
            continue
    return patterns


def _wake_chromium_uia(hwnd: int) -> None:
    """喚醒 Electron / Chromium / WebView2 預設休眠的 DOM 無障礙樹（發送 WM_GETOBJECT OBJID_CLIENT）。"""
    if os.name != "nt" or not hwnd:
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        WM_GETOBJECT = 0x003D
        OBJID_CLIENT = -4
        SMTO_ABORTIFHUNG = 0x0002
        targets = [int(hwnd)]

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _child_cb(ch_hwnd, _):
            try:
                buf = ctypes.create_unicode_buffer(128)
                if user32.GetClassNameW(ch_hwnd, buf, 128) > 0:
                    cls_n = buf.value
                    if "Chrome_RenderWidgetHostHWND" in cls_n or "Intermediate D3D Window" in cls_n or "WebView" in cls_n:
                        targets.append(int(ch_hwnd))
            except Exception:
                pass
            return True

        try:
            user32.EnumChildWindows(int(hwnd), _child_cb, 0)
        except Exception:
            pass

        res = ctypes.c_size_t(0)
        for th in targets[:6]:
            try:
                user32.SendMessageTimeoutW(
                    int(th), WM_GETOBJECT, 0, OBJID_CLIENT, SMTO_ABORTIFHUNG, 180, ctypes.byref(res)
                )
            except Exception:
                continue
    except Exception:
        pass


def _walk_uia(hwnd: int) -> List[Dict[str, Any]]:
    """唯讀走訪 UIA 樹，提取每個可操作控制項的語意說明、快捷鍵、互動能力與隱藏標記。"""
    import uiautomation as auto

    _wake_chromium_uia(int(hwnd or 0))
    init_ctx = getattr(auto, "UIAutomationInitializerInThread", None)
    if init_ctx is not None:
        with init_ctx():
            return _walk_uia_impl(auto, hwnd)
    return _walk_uia_impl(auto, hwnd)


def _walk_uia_impl(auto: Any, hwnd: int) -> List[Dict[str, Any]]:
    root = auto.ControlFromHandle(int(hwnd))
    if root is None:
        return []
    found: List[Dict[str, Any]] = []
    seen = set()
    start = time.monotonic()
    stack = [(root, 0, "")]
    visited = 0
    while stack and visited < _MAX_NODES and time.monotonic() - start < _MAX_SECONDS:
        ctrl, depth, parent_path = stack.pop()
        visited += 1
        try:
            ctype = ctrl.ControlTypeName
            name = (ctrl.Name or "").strip()
        except Exception:
            continue
        kind = _ACTION_TYPES.get(ctype)
        path = parent_path
        if kind and len(name) <= 90:
            accel = ""
            access = ""
            help_text = ""
            description = ""
            automation_id = ""
            is_offscreen = False
            try:
                accel = (ctrl.AcceleratorKey or "").strip()
            except Exception:
                pass
            try:
                access = (ctrl.AccessKey or "").strip()
            except Exception:
                pass
            try:
                help_text = (getattr(ctrl, "HelpText", "") or "").strip()[:160]
            except Exception:
                pass
            try:
                full_desc = (getattr(ctrl, "FullDescription", "") or "").strip()
                item_st = (getattr(ctrl, "ItemStatus", "") or "").strip()
                description = (full_desc or item_st)[:160]
            except Exception:
                pass
            try:
                automation_id = (getattr(ctrl, "AutomationId", "") or "").strip()[:80]
            except Exception:
                pass
            try:
                is_offscreen = bool(getattr(ctrl, "IsOffscreen", False))
            except Exception:
                pass

            icon_only = False
            effective_name = name
            if not effective_name:
                # 保留無文字但具有 Tooltip / Description / 有意義 AutomationId 的圖示按鈕
                fallback_lbl = help_text or description
                if not fallback_lbl and automation_id and not automation_id.isdigit() and len(automation_id) >= 2:
                    fallback_lbl = automation_id
                if fallback_lbl and kind in ("button", "split_button", "toggle", "tab", "menu", "combo", "input"):
                    effective_name = f"[圖示: {fallback_lbl[:60]}]"
                    icon_only = True

            if effective_name:
                patterns = _detect_uia_patterns(ctrl) if kind not in ("menubar", "toolbar", "submenu") else []
                key = (kind, effective_name, parent_path)
                if key not in seen and kind not in ("menubar", "toolbar", "submenu"):
                    seen.add(key)
                    entry: Dict[str, Any] = {
                        "kind": kind,
                        "name": effective_name,
                        "where": parent_path,
                        "shortcut": accel,
                        "access_key": access,
                    }
                    if icon_only:
                        entry["icon_only"] = True
                    if help_text and help_text.lower() != effective_name.lower():
                        entry["help_text"] = help_text
                    if description and description.lower() not in (effective_name.lower(), help_text.lower()):
                        entry["description"] = description
                    if automation_id and automation_id.lower() != effective_name.lower():
                        entry["automation_id"] = automation_id
                    if patterns:
                        entry["patterns"] = patterns
                    if is_offscreen or depth >= 6:
                        entry["hidden"] = True
                    found.append(entry)
                if kind in ("menubar", "toolbar", "menu", "tab", "submenu", "split_button") and name:
                    path = f"{parent_path} > {name}" if parent_path else name
        if depth >= _MAX_DEPTH:
            continue
        try:
            children = ctrl.GetChildren()
        except Exception:
            children = []
        for ch in reversed(children):
            stack.append((ch, depth + 1, path))
    return found


def learn_window(
    hwnd: int,
    process_name: str,
    title: str = "",
    data_dir: Optional[Path] = None,
    walker=None,
    origin_tag: str = "",
) -> Dict[str, Any]:
    """探索一個視窗並把結果（含按鈕說明與隱藏功能標記）合併進該程式的功能地圖。walker 可注入假資料供測試。"""
    controls = (walker or _walk_uia)(hwnd)
    path = atlas_path(process_name, data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    atlas = load(process_name, data_dir) or {"process": process_name.lower(), "controls": [], "windows": []}

    existing_map: Dict[tuple, Dict[str, Any]] = {
        (c["kind"], c["name"], c.get("where", "")): c for c in atlas["controls"]
    }
    added = 0
    enriched = 0
    for raw_c in controls:
        c = dict(raw_c)
        if origin_tag:
            c.setdefault("discovered_via", origin_tag)
            if origin_tag in ("menu_expand", "overflow_expand", "tab_switch"):
                c["hidden"] = True
        k = (c["kind"], c["name"], c.get("where", ""))
        prev = existing_map.get(k)
        if prev is None:
            atlas["controls"].append(c)
            existing_map[k] = c
            added += 1
        else:
            # 若本次探索抓到更豐富的說明／快捷鍵／互動能力，原地補全既有按鈕
            changed = False
            for fld in ("shortcut", "access_key", "help_text", "description", "automation_id", "patterns", "discovered_via"):
                if c.get(fld) and not prev.get(fld):
                    prev[fld] = c[fld]
                    changed = True
            if c.get("hidden") and not prev.get("hidden") and origin_tag in ("menu_expand", "overflow_expand"):
                prev["hidden"] = True
                changed = True
            if changed:
                enriched += 1

    update_diff = _apply_update_diff(atlas, controls)
    if title and title not in atlas["windows"]:
        atlas["windows"] = (atlas["windows"] + [title])[-10:]
    atlas["controls"] = atlas["controls"][-2000:]
    atlas["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp_path = path.with_suffix(f".{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(atlas, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp_path, path)
    with_shortcut = sum(1 for c in atlas["controls"] if c.get("shortcut"))
    with_purpose = sum(1 for c in atlas["controls"] if c.get("help_text") or c.get("description"))
    hidden_count = sum(1 for c in atlas["controls"] if c.get("hidden"))
    return {
        "ok": True,
        "process": process_name,
        "found_now": len(controls),
        "added": added,
        "enriched": enriched,
        "total": len(atlas["controls"]),
        "with_shortcut": with_shortcut,
        "with_purpose": with_purpose,
        "hidden_count": hidden_count,
        "saved_to": str(path),
        **({"update_diff": update_diff} if update_diff else {}),
    }


def _sig(c: Dict[str, Any]) -> str:
    return f"{str(c.get('kind') or 'button').strip().lower()}|{str(c.get('name') or '').strip()}|{str(c.get('where') or '').strip()}"


def _apply_update_diff(atlas: Dict[str, Any], seen: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """軟體更新後第一次重新探索：比對更新前看過的按鈕，記下這次新出現的按鈕（標成新版新增）。
    單一畫面看不到全部按鈕，所以「這次沒看到」只當參考，不直接判定為已移除。"""
    pending = atlas.get("update_pending")
    if not pending or not seen:
        return None
    before = set(pending.get("before_keys") or [])
    seen_sigs = {_sig(c) for c in seen if c.get("name")}
    new_sigs = seen_sigs - before
    if new_sigs:
        for c in atlas["controls"]:
            if _sig(c) in new_sigs:
                c["new_in_version"] = pending.get("to") or "新版"
                c.pop("stale", None)  # 新按鈕沒有舊知識可言
    history = atlas.setdefault("update_history", [])
    entry = next((h for h in history if h.get("to") == pending.get("to") and h.get("from") == pending.get("from")), None)
    if entry is None:
        entry = {"from": pending.get("from"), "to": pending.get("to"), "detected_at": pending.get("since"),
                 "new_controls": [], "seen_screens": 0}
        history.append(entry)
    names = [s.split("|", 2) for s in sorted(new_sigs)]
    for kind, name, where in names:
        label = f"{kind}「{name}」" + (f"［{where}］" if where else "")
        if label not in entry["new_controls"]:
            entry["new_controls"].append(label)
    entry["new_controls"] = entry["new_controls"][-80:]
    entry["seen_screens"] = int(entry.get("seen_screens") or 0) + 1
    entry["not_seen_yet"] = len(before - seen_sigs)
    atlas["update_history"] = history[-10:]
    return {"from": entry["from"], "to": entry["to"], "new_controls": [f"{n[0]}「{n[1]}」" for n in names][:30]}


def whats_new(process_name: str, data_dir: Optional[Path] = None) -> str:
    """這個軟體最近一次更新後，重新探索發現的介面變化（給代理與使用者看）。"""
    atlas = load(process_name, data_dir)
    if not atlas:
        return ""
    lines: List[str] = []
    pending = atlas.get("update_pending")
    if pending:
        stale = sum(1 for c in atlas.get("controls") or [] if c.get("stale"))
        lines.append(f"⚠️ 偵測到更新 {pending.get('from') or '?'} → {pending.get('to') or '?'}；"
                     f"還有 {stale} 個舊按鈕知識待重新驗證（功能可能已改變）。")
    hist = atlas.get("update_history") or []
    if hist:
        h = hist[-1]
        if h.get("new_controls"):
            lines.append(f"新版（{h.get('to')}）重新探索時新出現的按鈕：" + "、".join(h["new_controls"][:20]))
        elif not pending:
            lines.append(f"新版（{h.get('to')}）重新探索後沒發現新按鈕。")
    return "\n".join(lines)


def load(process_name: str, data_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    path = atlas_path(process_name, data_dir)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def known_processes(data_dir: Optional[Path] = None) -> List[str]:
    d = data_dir or _rp.writable_data_dir("app_atlas")
    if not d.exists():
        return []
    return sorted(p.stem for p in d.glob("*.json"))


def extract_button_and_hidden_summary(
    process_name: str,
    data_dir: Optional[Path] = None,
    max_buttons: int = 35,
    max_hidden: int = 20,
) -> Dict[str, Any]:
    """整理該軟體的『各按鈕用途清冊』、『快捷鍵表』與『深層／隱藏功能清單』。"""
    atlas = load(process_name, data_dir)
    if not atlas or not atlas.get("controls"):
        return {
            "total_controls": 0,
            "button_catalog": [],
            "shortcuts": {},
            "hidden_features": [],
        }
    controls = atlas["controls"]
    shortcuts: Dict[str, str] = {}
    button_catalog: List[str] = []
    hidden_features: List[str] = []

    for c in controls:
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        where = str(c.get("where") or "").strip()
        sc = str(c.get("shortcut") or "").strip()
        purpose = str(c.get("help_text") or c.get("description") or "").strip()
        aid = str(c.get("automation_id") or "").strip()
        pats = c.get("patterns") or []

        if sc:
            shortcuts[name] = sc

        detail_bits: List[str] = []
        if where:
            detail_bits.append(f"位置:{where}")
        if purpose:
            detail_bits.append(f"用途:{purpose}")
        elif aid and not aid.isdigit():
            detail_bits.append(f"ID:{aid}")
        if sc:
            detail_bits.append(f"快捷鍵:{sc}")
        if pats:
            detail_bits.append(f"操作:{'/'.join(pats[:3])}")
        line = f"{c.get('kind', 'ctrl')}「{name}」" + (f"（{'；'.join(detail_bits)}）" if detail_bits else "")

        if len(button_catalog) < max_buttons and (purpose or sc or c.get("kind") in ("button", "split_button", "menu", "toggle", "tab")):
            button_catalog.append(line)
        if c.get("hidden") or c.get("discovered_via") in ("menu_expand", "overflow_expand", "tab_switch") or (where.count(">") >= 1):
            if len(hidden_features) < max_hidden:
                hidden_features.append(line)

    return {
        "total_controls": len(controls),
        "button_catalog": button_catalog,
        "shortcuts": shortcuts,
        "hidden_features": hidden_features,
    }


def summarize(process_name: str, query: str = "", limit: int = 25, data_dir: Optional[Path] = None) -> str:
    """把功能地圖（含按鈕用途、快捷鍵與隱藏／深層標記）整理成精簡文字；有 query 時優先列出相關項目。"""
    atlas = load(process_name, data_dir)
    if not atlas or not atlas.get("controls"):
        return ""
    controls = atlas["controls"]
    q = (query or "").lower()
    terms = [w for w in re.split(r"[\s，,。]+", q) if w]

    def score(c):
        hay = " ".join([
            str(c.get("name") or ""),
            str(c.get("where") or ""),
            str(c.get("help_text") or ""),
            str(c.get("description") or ""),
            str(c.get("automation_id") or ""),
            str(c.get("tooltip") or ""),
            str(c.get("learned_purpose") or ""),
            " ".join(str(u) for u in (c.get("used_for") or [])),
        ]).lower()
        s = sum(2 for w in terms if w and w in hay)
        s += 1 if c.get("shortcut") else 0
        s += 1 if (c.get("help_text") or c.get("description") or c.get("learned_purpose") or c.get("tooltip")) else 0
        s += 1 if c.get("new_in_version") else 0
        s += 1 if c.get("kind") in ("menu", "button", "split_button") else 0
        return -s

    picked = sorted(controls, key=score)[:limit]
    hidden_total = sum(1 for c in controls if c.get("hidden"))
    learned_total = sum(1 for c in controls if (c.get("tooltip") or isinstance(c.get("observed_effect"), dict)) and not c.get("stale"))
    lines = [
        f"#### 🗺️ {atlas.get('process', process_name)} 功能地圖"
        f"（自動探索，共 {len(controls)} 項／含深層隱藏 {hidden_total} 項／真的學過功能 {learned_total} 項，"
        f"更新於 {atlas.get('updated_at', '?')}）"
    ]
    for c in picked:
        where = f"［{c['where']}］" if c.get("where") else ""
        sc = f" 快捷鍵 `{c['shortcut']}`" if c.get("shortcut") else ""
        purpose = str(c.get("learned_purpose") or c.get("help_text") or c.get("description") or c.get("tooltip") or "").strip()
        purpose_txt = f" — {purpose}" if purpose else ""
        hid = " [深層/隱藏]" if c.get("hidden") else ""
        hid += f" [新版 {c['new_in_version']} 新增]" if c.get("new_in_version") else ""
        hid += " [更新後待重新驗證]" if c.get("stale") else ""
        vstat = (c.get("verification") or {}).get("status")
        hid += {"confirmed": " [已驗證]", "corrected": " [已修正]", "guess": " [推測未證實]"}.get(vstat, "")
        obs = c.get("observed_effect") if isinstance(c.get("observed_effect"), dict) else {}
        effect = str(obs.get("summary") or "")
        purpose_txt += f"（實測：{effect[:80]}）" if effect and effect not in purpose_txt else ""
        purpose_txt += f"（用過：{c['used_for'][-1]}）" if c.get("used_for") else ""
        lines.append(f"- {c['kind']}：{c['name']}{where}{sc}{hid}{purpose_txt}")
    news = whats_new(process_name, data_dir)
    if news:
        lines.append(news)
    if learned_total < len(controls):
        lines.append(f"（還有 {len(controls) - learned_total} 項只知道名稱、沒學過實際功能；需要時用 learn_app_ui 接著學。）")
    return "\n".join(lines)
