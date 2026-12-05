# -*- coding: utf-8 -*-
"""
內建的檔案管理：建立資料夾、搬移、改名、複製、刪除（丟到資源回收筒）。

為什麼要有：以前 Syntra 沒有這些工具，模型只好去用 Linux 指令（mv、rm、mkdir -p）、PowerShell，
或只允許特定資料夾的 MCP 檔案工具，常常碰壁後叫使用者自己動手。這裡用 Windows 原生方式完成，
一次批准一整批，刪除一律進資源回收筒（可以還原），不做永久刪除。

本模組只做「檢查」與「執行」；批准由呼叫端（app_skills）負責。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ACTIONS = ("mkdir", "move", "rename", "copy", "delete")
MAX_ITEMS = 500
_EXEC_EXTS = {".exe", ".dll", ".sys", ".bat", ".cmd", ".ps1", ".vbs", ".vbe", ".scr", ".lnk", ".msi", ".reg", ".com"}


def _protected(path: str) -> bool:
    try:
        from . import runtime_paths as _rp
        low = os.path.normcase(os.path.abspath(path))
        return any(low.startswith(os.path.normcase(p)) for p in _rp.system_protected_prefixes(include_program_data=True))
    except Exception:
        return False


def _is_drive_or_home_root(path: str) -> bool:
    p = os.path.normcase(os.path.abspath(path)).rstrip("\\/")
    home = os.path.normcase(os.path.expanduser("~")).rstrip("\\/")
    return len(p) <= 3 or p == home or p == os.path.dirname(home)


def plan(action: str, sources: List[str], to: str = "", overwrite: bool = False) -> Tuple[List[Tuple[str, str]], List[str]]:
    """把要求展開成 (來源, 目的地) 清單並檢查；回傳 (步驟, 錯誤)。mkdir／delete 的目的地是空字串。"""
    action = (action or "").strip().lower()
    errors: List[str] = []
    steps: List[Tuple[str, str]] = []
    if action not in ACTIONS:
        return [], [f"action 只能是 {', '.join(ACTIONS)}"]
    srcs = [os.path.normpath(s) for s in sources if str(s or "").strip()]
    if not srcs:
        return [], ["請給 path（或 paths）"]
    if len(srcs) > MAX_ITEMS:
        return [], [f"一次最多 {MAX_ITEMS} 個項目"]
    for s in srcs:
        if not os.path.isabs(s):
            errors.append(f"要給完整路徑：{s}")
        elif _protected(s):
            errors.append(f"不能動 Windows 系統或程式安裝資料夾：{s}")
        elif action in ("move", "rename", "delete") and _is_drive_or_home_root(s):
            errors.append(f"不能搬移／刪除磁碟根目錄或使用者資料夾本身：{s}")
        elif action != "mkdir" and not os.path.exists(s):
            errors.append(f"找不到：{s}")
    if errors:
        return [], errors
    if action in ("mkdir", "delete"):
        return [(s, "") for s in srcs], []
    to = os.path.normpath(to) if str(to or "").strip() else ""
    if not to:
        return [], ["請給 to（目的資料夾，或改名後的新名稱）"]
    if action == "rename":
        if len(srcs) != 1:
            return [], ["rename 一次只能改一個；多個檔案請逐一改名，或用 move 搬到資料夾"]
        dest = to if os.path.isabs(to) else os.path.join(os.path.dirname(srcs[0]), to)
        if os.path.dirname(os.path.normcase(dest)) != os.path.dirname(os.path.normcase(srcs[0])):
            return [], ["rename 只改名稱、不換資料夾；要換位置請用 move"]
        steps = [(srcs[0], dest)]
    else:
        if not os.path.isabs(to):
            return [], [f"to 要給完整路徑：{to}"]
        # 目的地是現有資料夾、結尾有斜線、或一次多個來源 → 放進那個資料夾；否則當成新的完整路徑
        into_dir = os.path.isdir(to) or str(to).endswith(("\\", "/")) or len(srcs) > 1
        steps = [(s, os.path.join(to, os.path.basename(s)) if into_dir else to) for s in srcs]
    for s, d in steps:
        if _protected(d):
            errors.append(f"不能寫入 Windows 系統或程式安裝資料夾：{d}")
        elif os.path.splitext(d)[1].lower() in _EXEC_EXTS and os.path.splitext(d)[1].lower() != os.path.splitext(s)[1].lower():
            errors.append(f"為了安全，不把檔案改成可直接執行的 {os.path.splitext(d)[1]} 檔：{d}")
        elif os.path.normcase(s) == os.path.normcase(d):
            errors.append(f"來源和目的地相同：{s}")
        elif os.path.normcase(d).startswith(os.path.normcase(s.rstrip("\\/") + os.sep)):
            errors.append(f"不能把資料夾搬進它自己裡面：{s}")
        elif os.path.exists(d) and not overwrite:
            errors.append(f"目的地已經有同名項目：{d}（要取代請設 overwrite=true，或換名稱）")
    return ([] if errors else steps), errors


def _recycle(path: str) -> Optional[str]:
    """丟進資源回收筒；失敗回傳原因（不會改成永久刪除）。"""
    try:
        from win32com.shell import shell, shellcon   # pywin32
    except Exception:
        return "這台電腦無法使用資源回收筒介面，為了安全不做永久刪除。"
    flags = (shellcon.FOF_ALLOWUNDO | shellcon.FOF_NOCONFIRMATION | shellcon.FOF_SILENT | shellcon.FOF_NOERRORUI)
    try:
        rc, aborted = shell.SHFileOperation((0, shellcon.FO_DELETE, os.path.abspath(path), None, flags, None, None))
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}"[:200]
    if rc != 0 or aborted or os.path.exists(path):
        return f"丟進資源回收筒失敗（代碼 {rc}）"
    return None


def execute(action: str, steps: List[Tuple[str, str]], overwrite: bool = False) -> Dict[str, Any]:
    done: List[Dict[str, str]] = []
    failed: List[Dict[str, str]] = []
    for s, d in steps:
        try:
            if action == "mkdir":
                os.makedirs(s, exist_ok=True)
                done.append({"path": s})
                continue
            if action == "delete":
                why = _recycle(s)
                (failed if why else done).append({"path": s, **({"error": why} if why else {})})
                continue
            Path(d).parent.mkdir(parents=True, exist_ok=True)
            if os.path.exists(d) and overwrite and os.path.normcase(d) != os.path.normcase(s):
                why = _recycle(d)                       # 被取代的舊檔也進回收筒，不直接蓋掉
                if why:
                    failed.append({"path": s, "to": d, "error": f"無法先移走舊的同名項目：{why}"})
                    continue
            if action == "copy":
                (shutil.copytree if os.path.isdir(s) else shutil.copy2)(s, d)
            else:
                shutil.move(s, d)
            done.append({"path": s, "to": d})
        except Exception as e:  # noqa: BLE001
            failed.append({"path": s, **({"to": d} if d else {}), "error": f"{type(e).__name__}: {e}"[:200]})
    # 讀回確認：真的在目的地、來源真的不見了
    for item in done:
        s, d = item["path"], item.get("to", "")
        if action == "mkdir":
            item["verified"] = os.path.isdir(s)
        elif action == "delete":
            item["verified"] = not os.path.exists(s)
        elif action == "copy":
            item["verified"] = os.path.exists(d)
        else:
            item["verified"] = os.path.exists(d) and not os.path.exists(s)
    return {"ok": not failed, "action": action, "done": done, "failed": failed,
            **({"note": "刪除的項目在資源回收筒，可以還原。"} if action == "delete" and done else {})}


import re as _re

_LINUX_FILE_VERBS = {"mv", "cp", "rm", "mkdir", "rmdir", "touch", "rename", "ln"}
_PS_FILE_VERBS = {"move-item", "copy-item", "remove-item", "rename-item", "new-item", "mi", "cpi", "ri", "rni", "ni",
                  "move", "copy", "del", "erase", "ren", "rd", "rmdir", "mkdir", "md", "mv", "cp", "rm"}


def shell_file_op_hint(tool: str, command: str) -> Optional[str]:
    """指令只是在搬檔／改名／建資料夾／刪檔時，回傳改用 manage_files 的提示（不是就回 None）。
    Linux 指令碰到 Windows 路徑（C:\\、C:/、/mnt/c/）時也提示。只看指令形式，不看任務內容。"""
    cmd = (command or "").strip()
    if not cmd:
        return None
    parts = [p.strip() for p in _re.split(r"&&|\|\||;|\n", cmd) if p.strip()]
    verbs = []
    for p in parts:
        if "|" in p:            # 有管線就不是單純的檔案操作
            return None
        w = p.split()[0].lower().lstrip("&").strip("'\"")
        if w in ("sudo", "cmd", "/c"):
            w = (p.split()[1].lower() if len(p.split()) > 1 else "")
        verbs.append(w)
    file_only = all(v in (_LINUX_FILE_VERBS if tool == "run_linux_shell" else _PS_FILE_VERBS) for v in verbs)
    if tool == "run_background_shell" and any(v in ("new-item", "ni") for v in verbs) and not _re.search(r"-itemtype\s+(directory|dir)", cmd, _re.I):
        file_only = False      # New-Item 建檔案（不是資料夾）交給 write_text_file 那條規則，不在這裡攔
    win_path = bool(_re.search(r"(?<![\w])[A-Za-z]:[\\/]|/mnt/[a-z]/", cmd))
    if file_only and win_path:
        return ("這個指令只是在建立資料夾／搬移／改名／複製／刪除檔案：請改用內建的 manage_files 工具"
                "（action=mkdir/move/rename/copy/delete，給完整 Windows 路徑；可一次處理多個；刪除會進資源回收筒）。"
                "它會整批問使用者一次並讀回確認，不要用指令做。")
    if tool == "run_linux_shell" and win_path:
        return ("這是 Windows 上的檔案（C:\\ 路徑），Linux 指令環境不一定看得到、路徑寫法也不同。"
                "檔案操作請用 manage_files，讀寫內容用 read_local_file／write_text_file，"
                "其他需要指令的工作用 run_background_shell（PowerShell）。")
    return None


def describe(action: str, steps: List[Tuple[str, str]]) -> str:
    verb = {"mkdir": "建立資料夾", "move": "搬移", "rename": "改名", "copy": "複製", "delete": "刪除（丟進資源回收筒）"}[action]
    lines = [f"{s} → {d}" if d else s for s, d in steps[:30]]
    more = f"\n…等共 {len(steps)} 項" if len(steps) > 30 else ""
    return f"{verb} {len(steps)} 項：\n" + "\n".join(lines) + more
