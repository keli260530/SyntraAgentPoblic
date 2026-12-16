# -*- coding: utf-8 -*-
"""
使用者自己選的「預設程式」：每種檔案（副檔名）或網址可以指定交給誰處理。

選項三種（存在 文件\\Syntra\\data\\default_apps.json）：
- windows：照 Windows 設定裡的預設程式（沒設定時就是這個）
- app    ：從這台電腦上「能開這種檔案」的程式挑一個（清單讀自系統登錄的開啟方式，不寫死）
- skill  ：使用者自己做的技能（SKILL.md），AI 會照技能說明處理

不假設使用者用哪個瀏覽器／Office：候選清單都從這台電腦即時讀取。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

BROWSER = "browser"          # 網址（http／https）
_LOCK = threading.Lock()
_TYPES = ("windows", "app", "skill")


def _store() -> Path:
    from . import runtime_paths as _rp
    return _rp.writable_data_dir() / "default_apps.json"


def normalize_kind(kind: str) -> str:
    """「docx」「.DOCX」「C:\\x\\a.docx」→「.docx」；網址／瀏覽器 →「browser」。"""
    k = (kind or "").strip().lower()
    if k in ("browser", "url", "http", "https", "網址", "網頁", "瀏覽器"):
        return BROWSER
    if k.startswith(("http://", "https://")):
        return BROWSER
    if not k:
        return ""
    if "\\" in k or "/" in k or ("." in k and not k.startswith(".")):
        k = os.path.splitext(k)[1]       # 給的是檔名或路徑：取副檔名
    elif not k.startswith("."):
        k = "." + k                      # 「docx」→「.docx」
    return k if len(k) > 1 else ""


def load() -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(_store().read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if isinstance(v, dict) and v.get("type") in _TYPES}
    except (OSError, ValueError):
        return {}


def _save(data: Dict[str, Dict[str, Any]]) -> None:
    p = _store()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def get(kind: str) -> Dict[str, Any]:
    """這種檔案／網址目前的選擇；沒設定＝{"type": "windows"}。"""
    k = normalize_kind(kind)
    return dict(load().get(k) or {"type": "windows"})


def set_choice(kind: str, choice_type: str, name: str = "", exe: str = "") -> Dict[str, Any]:
    """設定預設處理方式。app 要給 exe（或能在候選清單找到的名稱）；skill 要給已安裝的技能名稱。"""
    k = normalize_kind(kind)
    t = (choice_type or "").strip().lower()
    if not k:
        return {"ok": False, "error": "請指定副檔名（例如 .docx）或 browser。"}
    if t not in _TYPES:
        return {"ok": False, "error": f"type 只能是 {'、'.join(_TYPES)}"}
    if t == "windows":
        with _LOCK:
            data = load()
            data.pop(k, None)
            _save(data)
        return {"ok": True, "kind": k, "choice": {"type": "windows"}, "label": describe({"type": "windows"}, k)}
    if t == "app":
        if not exe or not os.path.isfile(exe):
            hit = _match(candidates(k), name)
            if not hit:
                return {"ok": False, "error": f"這台電腦上找不到能開 {k} 的「{name or exe}」。",
                        "candidates": [c["name"] for c in candidates(k)][:20]}
            exe, name = hit["exe"], hit["name"]
        choice = {"type": "app", "name": name or _display_name(exe), "exe": exe}
    else:
        sk = _match(list_skills(), name)
        if not sk:
            return {"ok": False, "error": f"找不到技能「{name}」。",
                    "skills": [s["name"] for s in list_skills()][:30]}
        choice = {"type": "skill", "name": sk["name"], "id": sk["id"]}
    with _LOCK:
        data = load()
        data[k] = choice
        _save(data)
    return {"ok": True, "kind": k, "choice": choice, "label": describe(choice, k)}


def _match(items: List[Dict[str, Any]], name: str) -> Optional[Dict[str, Any]]:
    n = (name or "").strip().lower()
    if not n:
        return None
    for key in ("exact", "contains"):
        for it in items:
            vals = [str(it.get(f) or "").lower() for f in ("name", "id", "exe")]
            vals.append(os.path.splitext(os.path.basename(str(it.get("exe") or "")))[0].lower())
            if key == "exact" and n in vals:
                return it
            if key == "contains" and any(n in v for v in vals if v):
                return it
    return None


def describe(choice: Dict[str, Any], kind: str = "") -> str:
    t = choice.get("type")
    if t == "app":
        return f"程式：{choice.get('name')}"
    if t == "skill":
        return f"技能：{choice.get('name')}"
    cur = windows_default(kind) if kind else None
    return f"Windows 預設（{_display_name(cur)}）" if cur else "Windows 預設"


# ---------------------------------------------------------------- 候選：這台電腦上能開這種檔案的程式
def _display_name(exe: Optional[str]) -> str:
    if not exe:
        return ""
    try:
        import win32api
        tr = win32api.GetFileVersionInfo(exe, r"\VarFileInfo\Translation")
        if tr:
            lang, cp = tr[0]
            v = win32api.GetFileVersionInfo(exe, f"\\StringFileInfo\\{lang:04x}{cp:04x}\\FileDescription")
            if v and str(v).strip():
                return str(v).strip()
    except Exception:
        pass
    return os.path.splitext(os.path.basename(exe))[0]


def windows_default(kind: str) -> Optional[str]:
    """Windows 設定裡這種檔案（或網址）的預設程式 exe。"""
    k = normalize_kind(kind)
    if not k or os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        fn = ctypes.windll.shlwapi.AssocQueryStringW
        fn.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                       wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        assoc = "https" if k == BROWSER else k
        if fn(0x20, 2, assoc, "open" if k == BROWSER else None, buf, ctypes.byref(size)) == 0 and buf.value:
            return buf.value if os.path.isfile(buf.value) else None
    except Exception:
        return None
    return None


def _exe_from_command(cmd: str) -> Optional[str]:
    cmd = os.path.expandvars((cmd or "").strip())
    if cmd.startswith('"'):
        exe = cmd[1:].split('"', 1)[0]
    else:
        low = cmd.lower()
        i = low.find(".exe")
        exe = cmd[:i + 4] if i >= 0 else cmd.split(" ", 1)[0]
    return exe if exe.lower().endswith(".exe") and os.path.isfile(exe) else None


def _reg_subkeys(root, path: str) -> List[str]:
    import winreg
    out: List[str] = []
    try:
        with winreg.OpenKey(root, path) as k:
            i = 0
            while True:
                try:
                    out.append(winreg.EnumKey(k, i))
                except OSError:
                    break
                i += 1
    except OSError:
        pass
    return out


def _reg_value_names(root, path: str) -> List[str]:
    import winreg
    out: List[str] = []
    try:
        with winreg.OpenKey(root, path) as k:
            i = 0
            while True:
                try:
                    out.append(winreg.EnumValue(k, i)[0])
                except OSError:
                    break
                i += 1
    except OSError:
        pass
    return out


def _reg_default(root, path: str) -> str:
    import winreg
    try:
        with winreg.OpenKey(root, path) as k:
            return str(winreg.QueryValueEx(k, "")[0] or "")
    except OSError:
        return ""


def candidates(kind: str) -> List[Dict[str, Any]]:
    """這台電腦上能開這種檔案（或網址）的程式：Windows 預設＋「開啟方式」登錄＋已註冊瀏覽器。"""
    k = normalize_kind(kind)
    if not k or os.name != "nt":
        return []
    import winreg
    exes: List[str] = []

    def add(exe: Optional[str]) -> None:
        if exe and exe.lower() not in {e.lower() for e in exes}:
            exes.append(exe)

    add(windows_default(k))
    if k == BROWSER:
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            base = r"SOFTWARE\Clients\StartMenuInternet"
            for sub in _reg_subkeys(root, base):
                add(_exe_from_command(_reg_default(root, rf"{base}\{sub}\shell\open\command")))
    else:
        hkcr = winreg.HKEY_CLASSES_ROOT
        progids = [_reg_default(hkcr, k)] + _reg_value_names(hkcr, rf"{k}\OpenWithProgids")
        progids += _reg_value_names(winreg.HKEY_CURRENT_USER,
                                    rf"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\{k}\OpenWithProgids")
        for pid in [p for p in progids if p]:
            add(_exe_from_command(_reg_default(hkcr, rf"{pid}\shell\open\command")))
        apps = _reg_subkeys(hkcr, rf"{k}\OpenWithList")
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                rf"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\{k}\OpenWithList") as key:
                i = 0
                while True:
                    try:
                        name, val, _ = winreg.EnumValue(key, i)
                    except OSError:
                        break
                    i += 1
                    if name != "MRUList" and isinstance(val, str):
                        apps.append(val)
        except OSError:
            pass
        for app in apps:
            add(_exe_from_command(_reg_default(hkcr, rf"Applications\{app}\shell\open\command")))
    default = (windows_default(k) or "").lower()
    return [{"name": _display_name(e), "exe": e, "is_windows_default": e.lower() == default} for e in exes]


def list_skills() -> List[Dict[str, Any]]:
    try:
        from .mcp_skill_manager import McpSkillManager
        return [{"id": s["id"], "name": s["name"], "description": str(s.get("description") or "")[:120],
                 "path": s.get("path", "")} for s in McpSkillManager().get_all_skills()]
    except Exception:
        return []


def skill_instructions(choice: Dict[str, Any], max_chars: int = 6000) -> str:
    for s in list_skills():
        if s["id"] == choice.get("id") or s["name"] == choice.get("name"):
            try:
                return Path(s["path"]).read_text(encoding="utf-8", errors="replace")[:max_chars]
            except OSError:
                return ""
    return ""


def overview(kinds: Optional[List[str]] = None) -> Dict[str, Any]:
    """目前所有自訂設定＋（有指定時）這些檔案類型的候選程式與技能，給對話與設定頁用。"""
    data = load()
    out: Dict[str, Any] = {"ok": True,
                           "custom": {k: {**v, "label": describe(v, k)} for k, v in data.items()},
                           "skills": [{"name": s["name"], "description": s["description"][:60]} for s in list_skills()],
                           "how_to_change": "使用者要改時用 set_default_app；也可以在 設定 → 🗂 預設程式 自己選。"}
    # 沒指定類型：仍附上網址＋已自訂的類型目前交給誰，讓 AI 回答得出「現在用什麼開」
    kinds = list(kinds or []) or [BROWSER] + [k for k in data if k != BROWSER]
    if kinds:
        out["kinds"] = {}
        for kind in kinds:
            k = normalize_kind(kind)
            cur = data.get(k) or {"type": "windows"}
            out["kinds"][k] = {"current": describe(cur, k),
                               "programs": [c["name"] + ("（Windows 預設）" if c["is_windows_default"] else "")
                                            for c in candidates(k)]}
    return out
