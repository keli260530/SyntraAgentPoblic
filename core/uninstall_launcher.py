# -*- coding: utf-8 -*-
"""
從 Syntra 設定頁開啟「解除安裝 Syntra」。

不自己刪任何東西：只找出這台電腦的安裝方式，開啟對應的圖形化解除安裝程式
（installer/launcher/SyntraUninstaller.cs 編出來的那一支），由它確認、關閉 Syntra、清除，並問要不要保留個人資料。

- 安裝版：程式資料夾裡有 Uninstall.exe＋runtime\\Syntra.exe → 直接開 Uninstall.exe。
- 一鍵安裝版：有 解除安裝_Syntra.bat → 開它（它用 Windows 內建的 .NET 編譯器編出解除安裝程式再開）。
- 都沒有：回報找不到，並說明可改用 Windows「設定 → 應用程式」。
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parent.parent
BAT_NAME = "解除安裝_Syntra.bat"


def find_uninstaller(root: Optional[Path] = None) -> Dict[str, Any]:
    """回傳 {"kind": "installed"|"oneclick"|"none", "path": str, "dev_checkout": bool}。"""
    root = Path(root or ROOT)
    exe = root / "Uninstall.exe"
    dev = (root / ".git").exists()
    if exe.is_file() and (root / "runtime" / "Syntra.exe").is_file():
        return {"kind": "installed", "path": str(exe), "dev_checkout": dev}
    bat = root / BAT_NAME
    if bat.is_file() and (root / "installer" / "launcher" / "SyntraUninstaller.cs").is_file():
        return {"kind": "oneclick", "path": str(bat), "dev_checkout": dev}
    return {"kind": "none", "path": "", "dev_checkout": dev}


def protection_lock_on(settings_manager: Any = None) -> bool:
    """資安 DLC 的防刪鎖（多節點共生守護）是否開著：開著要先在資安分頁用 TOTP 解鎖，否則刪不乾淨。"""
    try:
        from core.addon_module_manager import addon_module_manager as am
        return bool(am.is_guardian_enabled(settings_manager)
                    and am.is_subfeature_enabled("guardian", "self_protection.symbiotic_mesh", settings_manager))
    except Exception:
        return False


def confirm_text(info: Dict[str, Any], locked: bool) -> str:
    lines = ["確定要解除安裝 Syntra 嗎？", "",
             "接下來會開啟解除安裝程式，裡面還會再請你確認一次：",
             "• 會關閉 Syntra，移除程式、桌面與開始功能表捷徑、開機自動啟動",
             "• 「文件\\Syntra」裡的個人資料預設保留，解除安裝程式會問你要不要一起刪"]
    if info.get("kind") == "oneclick":
        lines.append("• 一鍵安裝版的程式資料夾預設不會整個刪掉，要刪需在解除安裝程式裡勾選")
    if info.get("dev_checkout"):
        lines += ["", "⚠️ 這個程式資料夾是 Git 開發資料夾，請不要勾選「連程式資料夾一起刪」，否則原始碼會一起被刪。"]
    if locked:
        lines += ["", "⚠️ 資安 DLC 的防刪鎖目前開著：請先到「資安」分頁用 TOTP 解除防刪鎖，否則部分檔案刪不掉。"]
    return "\n".join(lines)


def launch(info: Dict[str, Any]) -> Dict[str, Any]:
    """開啟解除安裝程式（不等它結束）。回傳 {"ok": bool, "message": str}。"""
    kind, path = info.get("kind"), info.get("path") or ""
    if kind == "none" or not path:
        return {"ok": False, "message": ("找不到解除安裝程式。請改到 Windows「設定 → 應用程式」找 Syntra 解除安裝，"
                                         "或重新下載安裝檔後再解除安裝。")}
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        if kind == "installed":
            subprocess.Popen([path], cwd=str(Path(path).parent), creationflags=flags, close_fds=True)
        else:
            comspec = os.environ.get("ComSpec") or "cmd.exe"
            subprocess.Popen([comspec, "/c", path], cwd=str(Path(path).parent),
                             creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0), close_fds=True)
    except OSError as e:
        return {"ok": False, "message": f"開啟解除安裝程式失敗：{e}"}
    return {"ok": True, "message": "已開啟解除安裝程式，請在它的視窗裡繼續。"}
