"""「刪除我的所有資料」：把使用者資料夾（文件\\Syntra）整個刪掉。

Syntra 執行中會鎖住部分檔案，所以做法是：
1. 先開一個獨立的 PowerShell，等 Syntra 這個程序真的結束；
2. 結束後才刪資料夾，並留下一個「已遷移」標記，避免下次開啟時又把程式資料夾裡的舊版資料複製回來；
3. 使用者取消結束（程序 5 分鐘內沒結束）就什麼都不刪。

資安引擎檔（隔離區、防竄改備份等）依設計留在程式資料夾，不在這裡刪除。
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

WAIT_SECONDS = 300


def plan(root: Optional[Path] = None) -> Dict[str, Any]:
    """列出會刪掉什麼、會留下什麼，給確認視窗用。"""
    from . import runtime_paths as rp
    root = Path(root) if root is not None else rp.user_data_root()
    leftovers: List[str] = []
    try:
        for name, p in rp.legacy_program_data_dirs().items():
            if name == "data":
                continue  # 程式資料夾的 data/ 混有資安引擎檔，不列入
            if Path(p).is_dir() and any(Path(p).iterdir()) and Path(p).resolve() != (root / name).resolve():
                leftovers.append(str(p))
    except Exception:
        pass
    return {"root": str(root), "exists": root.is_dir(), "legacy_leftovers": leftovers}


def _ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def build_script(root: Path, pid: int, marker_name: str, wait_seconds: int = WAIT_SECONDS) -> str:
    marker = json.dumps({"wiped_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                         "note": "使用者已刪除所有資料；不再從程式資料夾複製舊資料。"}, ensure_ascii=False)
    r = _ps_quote(str(root))
    return (
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        f"$p = Get-Process -Id {int(pid)}\n"
        f"if ($p) {{ $p | Wait-Process -Timeout {int(wait_seconds)} }}\n"
        f"if (Get-Process -Id {int(pid)}) {{ exit 2 }}\n"  # 使用者取消結束 → 不刪
        "Start-Sleep -Seconds 2\n"
        f"if (Test-Path -LiteralPath {r}) {{ Remove-Item -LiteralPath {r} -Recurse -Force }}\n"
        f"New-Item -ItemType Directory -Path {r} -Force | Out-Null\n"
        f"Set-Content -LiteralPath (Join-Path {r} {_ps_quote(marker_name)}) -Value {_ps_quote(marker)} -Encoding UTF8\n"
    )


def _protected_folders() -> List[Path]:
    """絕對不能整個刪掉的資料夾：使用者家目錄與其下的系統資料夾（桌面、文件、下載…）、Windows 等。"""
    out: List[Path] = []
    home = Path.home()
    out.append(home)
    for sub in ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos", "OneDrive", "AppData",
                "AppData/Roaming", "AppData/Local", "Favorites", "Contacts", "Links", "Saved Games", "Searches"):
        out.append(home / sub)
    for env in ("USERPROFILE", "PUBLIC", "SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData",
                "APPDATA", "LOCALAPPDATA", "OneDrive", "TEMP", "TMP"):
        v = os.environ.get(env)
        if v:
            out.append(Path(v))
    try:  # 已知資料夾被重新導向（例如桌面搬到 D:\ 或 OneDrive）時，用 Shell 查實際位置
        import ctypes
        from ctypes import wintypes
        buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
        for csidl in (0x0000, 0x0005, 0x0010, 0x0027, 0x000D, 0x000E, 0x001A, 0x001C, 0x0028):
            if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0 and buf.value:
                out.append(Path(buf.value))
    except Exception:
        pass
    try:  # 「下載」沒有 CSIDL，只能用 Known Folder ID 查（被搬到 D:\ 或 OneDrive 時才查得到真正位置）
        import ctypes
        import uuid
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                        ("Data4", ctypes.c_ubyte * 8)]
        for fid in ("374DE290-123F-4565-9164-39C4925E467B",):   # FOLDERID_Downloads
            u = uuid.UUID(fid)
            g = _GUID(u.time_low, u.time_mid, u.time_hi_version, (ctypes.c_ubyte * 8)(*u.bytes[8:]))
            p = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(p)) == 0 and p.value:
                out.append(Path(p.value))
                ctypes.windll.ole32.CoTaskMemFree(p)
    except Exception:
        pass
    return out


def check_wipe_target(root: Path, program: Path) -> Optional[str]:
    """確認這個資料夾可以整個刪掉；不行就回傳原因。"""
    try:
        r = Path(root).resolve()
        prog = Path(program).resolve()
    except Exception:
        return f"無法確認資料夾位置（{root}），已停止。"
    if len(r.parts) < 3:  # 例如 C:\ 或 C:\Users：絕對不刪
        return f"資料夾位置異常（{root}），已停止。"
    for a, b in ((r, prog), (prog, r)):
        try:
            a.relative_to(b)
            return "使用者資料夾和程式資料夾互相包含，為了避免刪到程式本體，已停止。"
        except ValueError:
            pass
    for p in _protected_folders():
        try:
            pr = p.resolve()
        except Exception:
            continue
        # root 就是系統資料夾，或 root 包含了系統資料夾（例如設成 C:\Users\<使用者>）都不行
        if r == pr:
            return f"「{root}」是系統資料夾（桌面／文件／家目錄等），不能整個刪除，已停止。"
        try:
            pr.relative_to(r)
            return f"「{root}」裡面包含系統資料夾「{p}」，不能整個刪除，已停止。"
        except ValueError:
            pass
    return None


def schedule_after_exit(root: Optional[Path] = None, pid: Optional[int] = None) -> Dict[str, Any]:
    """啟動背景刪除程序；呼叫後要讓 Syntra 正常結束。"""
    from . import runtime_paths as rp
    from .user_data_migration import MARKER
    root = Path(root) if root is not None else rp.user_data_root()
    program = rp.runtime_base_dir()
    err = check_wipe_target(root, program)
    if err:
        return {"ok": False, "error": err}
    script =build_script(root, pid or os.getpid(), MARKER)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0) \
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
            creationflags=flags, close_fds=True)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"無法啟動刪除程序：{e}"}
    return {"ok": True, "root": str(root)}
