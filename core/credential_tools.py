# -*- coding: utf-8 -*-
"""
core/credential_tools.py
========================
AI 使用個人資訊的工具。AI 永遠看不到實際的帳號密碼或卡號：

- list_credentials：只列出使用者允許 AI 使用的項目（名稱、類型、可填欄位、適用網站／程式）。
- fill_credential：由程式直接把值打進目標視窗「目前游標所在的輸入框」，工具結果只說填了哪個欄位。
  不經過剪貼簿（Windows 剪貼簿歷程／雲端同步會留下紀錄）。

權限順序：
1. 應用程式授權（設定 → 📱 應用程式）沒開的程式不能填（最高原則）。
2. 每筆帳密自己的 AI 權限：禁止＝當作不存在；每次詢問＝跳批准；
   自行使用＝只在目標的網址網域／執行檔符合「適用網站或程式」才不問，否則一樣跳批准。
   信用卡永遠要批准＋PIN。這一層不受輸入框執行模式（含 Turbo）影響。
3. 緊急停止／遊戲／影片／免打擾時不動手。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

from core import credential_vault as cv

TOOL_SPECS = [
    {"name": "list_credentials",
     "description": "需要登入網站／軟體或填寫付款、身分資料時先呼叫：列出使用者在個人資訊裡允許 AI 使用的項目"
                    "（名稱、類型、可填的欄位、適用網站或程式）。只看得到名稱，看不到實際帳號密碼或卡號。",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "可選，用名稱、網站或類型篩選，例如 gmail、信用卡"}}}},
    {"name": "fill_credential",
     "description": "把個人資訊某一筆的某個欄位，直接填進目標視窗目前游標所在的輸入框（你不會看到內容）。"
                    "使用前先點選（ui_click 等）把游標放在正確的輸入框；一次填一個欄位，填完帳號要再點密碼欄位後再填密碼。"
                    "依使用者設定，可能會先跳出確認視窗，被拒絕時請直接告訴使用者，不要改用其他方式取得帳密。",
     "parameters": {"type": "object", "properties": {
         "entry_id": {"type": "string", "description": "list_credentials 回傳的 id"},
         "field": {"type": "string", "description": "要填的欄位代號，例如 username、password、number、expiry、cvc"},
         "hwnd": {"type": "integer", "description": "目標視窗的 hwnd（從 list_windows 取得）"}},
         "required": ["entry_id", "field", "hwnd"]}},
]
TOOL_SPECS.append(
    {"name": "get_profile_info",
     "description": "讀取使用者在個人資訊「👤 個人基本資料」裡存的基本個資（姓名、手機、市話、電子郵件、郵遞區號、地址、英文地址、"
                    "公司、職稱、統一編號、電子發票手機條碼、生日、性別），用來填表單、訂位、填收件人、寫信署名。"
                    "只取這次真的需要的欄位；依使用者設定可能會先跳確認視窗。被拒絕或沒有資料時，直接問使用者，不要猜。"
                    "拿到的個資只用在這次任務，不要存進記憶或筆記，除非使用者要求。"
                    "密碼、信用卡、身分證字號不在這裡，那些只能用 fill_credential 代填。",
     "parameters": {"type": "object", "properties": {
         "fields": {"type": "array", "items": {"type": "string"},
                    "description": "要的欄位代號，例如 [\"full_name\", \"mobile\", \"email\"]；"
                                   "可用：full_name, english_name, nickname, mobile, phone, email, postal_code, address, "
                                   "english_address, company, job_title, tax_id, einvoice_carrier, birthday, gender"},
         "entry_id": {"type": "string", "description": "可選；有多筆個人資料（例如自己、家人）時指定哪一筆，id 從 list_credentials 取得"},
         "purpose": {"type": "string", "description": "要拿來做什麼，會顯示在確認視窗，例如「填餐廳訂位表單」"}},
         "required": ["fields", "purpose"]}})
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"list_credentials"}

_URL_RE = re.compile(r"^(https?://)?([a-z0-9-]+\.)+[a-z]{2,}(:\d+)?(/.*)?$", re.I)


def _dump(obj: Dict[str, Any]) -> Tuple[str, None]:
    return json.dumps(obj, ensure_ascii=False), None


# ---------------------------------------------------------------------------- 目標視窗身分
def _window_exists(hwnd: int) -> bool:
    try:
        import win32gui
        return bool(win32gui.IsWindow(int(hwnd)))
    except Exception:
        return False



def _read_browser_url_sync(hwnd: int) -> str:
    """從瀏覽器網址列讀網址。只看網頁內容區（Document）以外的元件，網頁裡的輸入框無法偽造網址。"""
    try:
        import uiautomation as auto
    except Exception:
        return ""

    def _walk() -> str:
        root = auto.ControlFromHandle(int(hwnd))
        if root is None:
            return ""
        stack = [(root, 0)]
        seen = 0
        while stack and seen < 600:
            ctrl, depth = stack.pop()
            seen += 1
            try:
                ctype = ctrl.ControlTypeName
                if ctype == "DocumentControl":
                    continue  # 網頁本身的內容一律不看
                if ctype == "EditControl":
                    try:
                        val = (ctrl.GetValuePattern().Value or "").strip()
                    except Exception:
                        val = ""
                    if val and " " not in val and _URL_RE.match(val):
                        return val
                if depth < 16:
                    for ch in reversed(ctrl.GetChildren()):
                        stack.append((ch, depth + 1))
            except Exception:
                continue
        return ""

    init_ctx = getattr(auto, "UIAutomationInitializerInThread", None)
    try:
        if init_ctx is not None:
            with init_ctx():
                return _walk()
        return _walk()
    except Exception:
        return ""


def window_identity(hwnd: int) -> Dict[str, str]:
    info = {"hwnd": str(hwnd), "title": "", "exe": "", "url": "", "host": ""}
    try:
        import psutil
        import win32gui
        import win32process
        info["title"] = win32gui.GetWindowText(int(hwnd)) or ""
        _, pid = win32process.GetWindowThreadProcessId(int(hwnd))
        info["pid"] = str(pid)
        try:
            info["exe"] = psutil.Process(pid).exe()
        except Exception:
            info["exe"] = psutil.Process(pid).name()
    except Exception:
        pass
    url = _read_browser_url_sync(hwnd)
    if url:
        info["url"] = url
        try:
            info["host"] = (urlparse(url if "://" in url else "https://" + url).hostname or "").lower()
        except Exception:
            info["host"] = ""
    return info


def _describe_target(ident: Dict[str, str]) -> str:
    where = ident.get("host") or os.path.basename(ident.get("exe") or "") or "未知程式"
    title = (ident.get("title") or "").strip()
    return f"{title}（{where}）" if title else where


# ---------------------------------------------------------------------------- 安全輸入（不經剪貼簿）
def _focused_edit_in(pid: int) -> Optional[str]:
    """游標所在的元件是否為該程式的輸入框；是的話回傳 None，否則回傳原因。"""
    try:
        import uiautomation as auto
        init_ctx = getattr(auto, "UIAutomationInitializerInThread", None)

        def _check() -> Optional[str]:
            el = auto.GetFocusedControl()
            if el is None:
                return "找不到游標所在的位置"
            if pid and int(el.ProcessId or 0) != int(pid):
                return "游標不在目標視窗裡"
            if el.ControlTypeName not in ("EditControl", "ComboBoxControl"):
                return "游標不在輸入框上，請先點選要填的欄位"
            return None
        if init_ctx is not None:
            with init_ctx():
                return _check()
        return _check()
    except Exception as e:
        return f"無法確認游標位置：{e}"


def _send_unicode_text(text: str) -> bool:
    """用一次 SendInput 送出全部字元：系統保證中間不會插入使用者的鍵盤輸入，也不經過剪貼簿。"""
    import ctypes
    from ctypes import wintypes

    ULONG_PTR = ctypes.c_size_t

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wintypes.DWORD), ("u", _U)]

    units = text.encode("utf-16-le")
    codes = [int.from_bytes(units[i:i + 2], "little") for i in range(0, len(units), 2)]
    events = []
    for code in codes:
        for flags in (0x0004, 0x0004 | 0x0002):  # KEYEVENTF_UNICODE, + KEYEVENTF_KEYUP
            ev = INPUT(type=1)
            ev.ki = KEYBDINPUT(0, code, flags, 0, 0)
            events.append(ev)
    if not events:
        return True
    arr = (INPUT * len(events))(*events)
    sent = ctypes.windll.user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))
    # 用完立刻清掉記憶體裡的字元陣列
    ctypes.memset(arr, 0, ctypes.sizeof(arr))
    return sent == len(events)


def _type_secret_sync(hwnd: int, pid: int, value: str) -> Tuple[bool, str]:
    import win32gui
    from core.app_skills import _focus_window
    if not _focus_window(int(hwnd)):
        return False, "無法把目標視窗切到前景"
    try:
        fg_root = win32gui.GetAncestor(win32gui.GetForegroundWindow(), 2)  # GA_ROOT
        if fg_root != win32gui.GetAncestor(int(hwnd), 2):
            return False, "前景視窗已經不是目標視窗，為了安全沒有輸入"
    except Exception:
        return False, "無法確認前景視窗"
    reason = _focused_edit_in(pid)
    if reason:
        return False, reason
    if not _send_unicode_text(value):
        return False, "輸入沒有完整送出"
    return True, ""


# ---------------------------------------------------------------------------- 工具
async def _ask_approval(brain, entry: Dict[str, Any], field: str, ident: Dict[str, str], why_ask: str) -> Tuple[bool, str]:
    sec = getattr(brain, "security_guard", None) if brain else None
    if sec is None or not hasattr(sec, "request_user_approval"):
        return False, "沒有可用的確認視窗，無法取得您的同意。"
    kind = entry.get("kind", "")
    needs_pin = kind in cv.PIN_REQUIRED_KINDS
    flabel = cv.field_label(kind, field)
    target = _describe_target(ident)
    reason = (f"AI 想把個人資訊「{entry.get('label', '')}」的「{flabel}」填進：{target}\n"
              f"原因：{why_ask}\n"
              "AI 看不到內容，會由程式直接填入目前游標所在的輸入框。"
              + ("\n⚠️ 這是信用卡資料，需要輸入 PIN 才會放行。" if needs_pin else ""))
    return await sec.request_user_approval(
        risk_level="TRANSACTION" if needs_pin else "HIGH_RISK",
        title=f"使用帳密：{entry.get('label', '')}／{flabel}",
        reason=reason,
        action_payload={"action": "fill_credential", "entry_id": entry.get("id"), "field": field,
                        "target": target},
        details={"kind": "credential_use", "what": f"填入「{entry.get('label', '')}」的{flabel}",
                 "why": why_ask, "risky": True},
    )


async def _fill(brain, args: Dict[str, Any], vault: cv.CredentialVault) -> Dict[str, Any]:
    entry_id = str(args.get("entry_id") or "").strip()
    field = str(args.get("field") or "").strip()
    try:
        hwnd = int(args.get("hwnd") or 0)
    except (TypeError, ValueError):
        hwnd = 0
    entry = vault.get_entry(entry_id) if entry_id else None
    policy = cv.clamp_policy(entry.get("kind", ""), entry.get("ai_policy", "deny")) if entry else "deny"
    if entry is None or policy == "deny":
        return {"ok": False, "error": "個人資訊裡沒有這筆可用的資料（可能不存在，或使用者不允許 AI 使用）。"
                                      "請直接告訴使用者，不要嘗試用其他方式取得帳密。"}
    kind = entry.get("kind", "")
    if field not in (entry.get("fields") or {}):
        avail = [k for k, _l, _s in cv.field_defs(kind) if k in (entry.get("fields") or {})]
        return {"ok": False, "error": f"這筆資料沒有「{field}」欄位，可填的欄位：{', '.join(avail) or '無'}"}
    if not hwnd:
        return {"ok": False, "error": "請提供目標視窗的 hwnd（先用 list_windows 找到要填的視窗）。"}
    if not _window_exists(hwnd):
        return {"ok": False, "error": "目標視窗不存在"}

    # 1. 應用程式授權（最高原則）
    app_check = getattr(brain, "check_app_access", None) if brain else None
    blocked = app_check("fill_credential", {"hwnd": hwnd}) if callable(app_check) else None
    if blocked:
        try:
            return json.loads(blocked)
        except Exception:
            return {"ok": False, "blocked_by_app_permission": True, "message": str(blocked)}

    # 2. 緊急停止／遊戲／影片／免打擾
    desk = getattr(brain, "desktop", None) if brain else None
    hard = ""
    try:
        hard = desk.hard_block_reason() if desk is not None else ""
    except Exception:
        hard = ""
    if hard:
        return {"ok": False, "error": f"目前不能操作畫面：{hard}"}

    # 3. 這筆帳密自己的 AI 權限（不受執行模式影響）
    ident = await asyncio.to_thread(window_identity, hwnd)
    if kind in cv.PIN_REQUIRED_KINDS:
        why_ask = "信用卡資料每次使用都需要您確認並輸入 PIN"
    elif policy == "ask":
        why_ask = "這筆設定為「每次使用前問我」"
    elif not cv.target_matches(entry.get("allowed_targets") or [], ident):
        why_ask = ("這筆雖然允許 AI 自行使用，但目標不在您設定的適用網站或程式內"
                   if entry.get("allowed_targets") else "這筆允許 AI 自行使用，但沒有設定適用網站或程式")
    else:
        why_ask = ""
    if why_ask:
        ok, msg = await _ask_approval(brain, entry, field, ident, why_ask)
        if not ok:
            return {"ok": False, "blocked_by_user": True,
                    "message": (msg or "使用者沒有同意") + "。請直接告訴使用者，不要嘗試用其他方式取得帳密。"}

    # 3.5 等待批准期間視窗可能換了分頁、被導到別的網站：填入前重新讀一次，網站／程式不同就不填
    ident_now = await asyncio.to_thread(window_identity, hwnd)
    changed = (
        str(ident_now.get("pid") or "") != str(ident.get("pid") or "")
        or (ident_now.get("host") or "") != (ident.get("host") or "")
        or (bool(ident.get("url")) and not ident_now.get("url"))
    )
    if changed:
        return {"ok": False, "error": (f"目標視窗在確認期間變了（原本：{_describe_target(ident)}，現在："
                                       f"{_describe_target(ident_now)}），為了安全沒有填入。請重新確認要填的網站後再試。")}

    # 4. 填入（值只在這個函式裡出現，不寫進任何結果或紀錄）
    value = str((entry.get("fields") or {}).get(field) or "")
    ok, err = await asyncio.to_thread(_type_secret_sync, hwnd, int(ident.get("pid") or 0), value)
    value = ""
    entry["fields"] = {}
    if not ok:
        return {"ok": False, "error": err}
    target = _describe_target(ident)
    try:
        vault.record_use(entry_id, target)
    except Exception:
        pass
    return {"ok": True, "filled": cv.field_label(kind, field), "entry": entry.get("label", ""), "target": target,
            "note": "已由程式直接填入，內容不會顯示。"}


async def _get_profile(brain, args: Dict[str, Any], vault: cv.CredentialVault) -> Dict[str, Any]:
    want = args.get("fields") or []
    if isinstance(want, str):
        want = [w.strip() for w in want.replace("，", ",").split(",")]
    valid = [k for k, _l, _s in cv.field_defs("profile")]
    want = [w for w in (str(x).strip() for x in want) if w in valid]
    if not want:
        return {"ok": False, "error": f"請指定要的欄位，可用：{', '.join(valid)}"}
    purpose = str(args.get("purpose") or "").strip()[:200] or "（AI 沒有說明用途）"
    entry_id = str(args.get("entry_id") or "").strip()
    candidates = [e for e in vault.ai_visible_entries() if e["kind"] in cv.READABLE_KINDS]
    if entry_id:
        candidates = [e for e in candidates if e["id"] == entry_id]
    if not candidates:
        return {"ok": False, "no_profile": True,
                "message": "個人資訊裡沒有允許 AI 使用的「👤 個人基本資料」。請直接問使用者需要的資料，"
                           "或請他到「設定 → 🔐 個人資訊」新增一筆個人基本資料並開啟 AI 使用權限。"}
    if len(candidates) > 1 and not entry_id:
        return {"ok": False, "need_choice": True,
                "profiles": [{"id": e["id"], "label": e["label"]} for e in candidates],
                "message": "有多筆個人資料，請問使用者要用哪一筆，再帶 entry_id 呼叫。"}
    entry = vault.get_entry(candidates[0]["id"]) or {}
    fields = entry.get("fields") or {}
    have = [w for w in want if w in fields]
    missing = [cv.field_label("profile", w) for w in want if w not in fields]
    if not have:
        return {"ok": False, "missing": missing, "message": "這筆個人資料沒有填這些欄位，請直接問使用者。"}
    policy = cv.clamp_policy("profile", entry.get("ai_policy", "deny"))
    if policy == "ask":
        sec = getattr(brain, "security_guard", None) if brain else None
        if sec is None or not hasattr(sec, "request_user_approval"):
            return {"ok": False, "error": "沒有可用的確認視窗，無法取得您的同意。"}
        labels = "、".join(cv.field_label("profile", w) for w in have)
        ok, msg = await sec.request_user_approval(
            risk_level="HIGH_RISK",
            title=f"讀取個人資料：{entry.get('label', '')}",
            reason=(f"AI 想讀取「{entry.get('label', '')}」的：{labels}\n用途：{purpose}\n"
                    "同意後 AI 會看到這些內容，並傳給你目前使用的模型服務商（本機模型則不會離開電腦）。"),
            action_payload={"action": "get_profile_info", "entry_id": entry.get("id"), "fields": have},
            details={"kind": "credential_use", "what": f"讀取個人資料（{labels}）", "why": purpose, "risky": True},
        )
        if not ok:
            return {"ok": False, "blocked_by_user": True,
                    "message": (msg or "使用者沒有同意") + "。請直接問使用者，不要用其他方式取得。"}
    try:
        vault.record_use(entry["id"], f"AI 讀取：{purpose}"[:120])
    except Exception:
        pass
    out = {"ok": True, "profile": entry.get("label", ""),
           "info": {w: fields[w] for w in have},
           "labels": {w: cv.field_label("profile", w) for w in have},
           "note": "只用在這次任務；不要存進記憶或筆記，除非使用者要求。"}
    if missing:
        out["missing"] = missing
    return out


async def run_tool(name: str, args: Dict[str, Any], brain=None,
                   vault: Optional[cv.CredentialVault] = None) -> Tuple[str, Optional[str]]:
    vault = vault or cv.default_vault()
    try:
        if name == "list_credentials":
            items = vault.ai_visible_entries()
            q = str((args or {}).get("query") or "").strip().lower()
            if q:
                def _hay(e: Dict[str, Any]) -> str:
                    vals = [e["label"], e["kind"], e["kind_label"], " ".join(e["allowed_targets"])]
                    vals += [f.get("value", "") for f in e["fields"]]
                    return " ".join(vals).lower()
                items = [e for e in items if q in _hay(e)]
            for e in items:
                e["ai_policy_label"] = cv.POLICY_LABELS.get(e["ai_policy"], e["ai_policy"])
            if not items:
                return _dump({"ok": True, "credentials": [],
                              "message": "個人資訊裡沒有允許 AI 使用的項目。若需要，請使用者到「設定 → 🔐 個人資訊」新增並開啟 AI 使用權限；"
                                         "不要請使用者在對話裡直接提供密碼或卡號。"})
            return _dump({"ok": True, "credentials": items})
        if name == "fill_credential":
            return _dump(await _fill(brain, args or {}, vault))
        if name == "get_profile_info":
            return _dump(await _get_profile(brain, args or {}, vault))
        return _dump({"ok": False, "error": f"未知工具：{name}"})
    except cv.VaultError as e:
        return _dump({"ok": False, "error": f"個人資訊無法使用：{e}"})
