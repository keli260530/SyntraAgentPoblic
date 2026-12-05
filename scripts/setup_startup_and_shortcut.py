# -*- coding: utf-8 -*-
"""
Syntra 桌面單一捷徑、開始功能表捷徑與 Windows 開機自啟設定工具。

商用級設計規範：
1. 桌面僅建立單一捷徑「Syntra.lnk」，並同步建立開始功能表捷徑「Syntra\\Syntra.lnk」。
2. 獨立安裝版（存在 <base_dir>\\Syntra.exe）直接指向 Syntra.exe；
   源碼版優先使用專案隔離環境 .venv\\Scripts\\pythonw.exe 並透過 %APPDATA%\\SyntraHub\\launcher.py 啟動。
3. 絕不覆寫專案內的 .bat 為寫死絕對路徑，確保專案搬移或分享皆 100% 可攜。
4. 支援 Windows Shell KnownFolder（即使桌面/文件被 OneDrive 重導向或改磁碟機仍準確定位）。
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sys
from typing import Optional
import winreg

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

REG_RUN_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_REG_NAME = "SyntraHub"
APPDATA_SYNTRA_DIR = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "SyntraHub"
APPDATA_SYNTRA_DIR.mkdir(parents=True, exist_ok=True)
LOCATION_FILE = APPDATA_SYNTRA_DIR / "current_project_dir.txt"
BRANDED_EXE = APPDATA_SYNTRA_DIR / "runtime" / "Syntra.exe"


def get_pythonw_and_python(project_dir: Optional[Path] = None) -> tuple[str, str]:
    """回傳 (無視窗執行檔, python.exe)。優先使用專案內建 runtime 或隔離 .venv。"""
    p_dir = (project_dir or BASE_DIR).resolve()

    # 1. 優先：獨立安裝版內建 runtime
    local_branded = p_dir / "runtime" / "Syntra.exe"
    local_rt_py = p_dir / "runtime" / "python.exe"
    if local_branded.exists():
        return str(local_branded), str(local_rt_py if local_rt_py.exists() else local_branded)

    # 2. 優先：源碼一鍵安裝建立的隔離虛擬環境 .venv
    venv_pyw = p_dir / ".venv" / "Scripts" / "pythonw.exe"
    venv_py = p_dir / ".venv" / "Scripts" / "python.exe"
    if venv_pyw.exists():
        return str(venv_pyw), str(venv_py if venv_py.exists() else venv_pyw)

    # 3. 退回：目前執行的 Python
    py_exe = Path(sys.executable).resolve()
    pyw_exe = py_exe.parent / "pythonw.exe"
    if not pyw_exe.exists():
        pyw_exe = py_exe
    if BRANDED_EXE.exists() and (BRANDED_EXE.parent / "pyvenv.cfg").exists():
        pyw_exe = BRANDED_EXE
    return str(pyw_exe), str(py_exe)


def update_registered_location(project_dir: Optional[Path] = None):
    """將專案目前的真實目錄記錄到 %APPDATA%/SyntraHub/current_project_dir.txt"""
    p_dir = project_dir or BASE_DIR
    try:
        LOCATION_FILE.write_text(str(p_dir.resolve()), encoding="utf-8")
    except Exception:
        pass


def get_registered_location() -> Optional[Path]:
    if LOCATION_FILE.exists():
        try:
            path_str = LOCATION_FILE.read_text(encoding="utf-8").strip()
            if path_str:
                p = Path(path_str)
                if (p / "desktop_app.py").exists():
                    return p
        except Exception:
            pass
    return None


def search_for_relocated_project_fast() -> Optional[Path]:
    """當目錄被移動時，極速在常用路徑搜尋（支援 OneDrive 重導向與多磁碟機，限制深度 3）"""
    from core import runtime_paths as _rp

    user_home = Path.home()
    quick_roots = [
        _rp.local_appdata_dir() / "Syntra",
        _rp.desktop_dir(),
        _rp.documents_dir(),
        _rp.downloads_dir(),
        user_home / "Projects",
        user_home / "source",
        user_home,
    ]
    for letter in _rp.list_fixed_drives(prefer_non_system_first=True):
        if os.path.exists(letter):
            quick_roots.append(Path(letter))

    skip_names = {
        "AppData", "node_modules", ".git", "Windows", "Program Files",
        "Program Files (x86)", "$Recycle.Bin", "venv", ".venv", "__pycache__",
    }

    for root in quick_roots:
        if not root.exists():
            continue
        stack = [(root, 0)]
        while stack:
            cur, depth = stack.pop()
            if (cur / "desktop_app.py").exists() and (cur / "core" / "agent_brain.py").exists():
                return cur.resolve()
            if depth >= 3:
                continue
            try:
                for entry in os.scandir(cur):
                    if entry.is_dir(follow_symlinks=False) and entry.name not in skip_names and not entry.name.startswith("."):
                        stack.append((Path(entry.path), depth + 1))
            except (PermissionError, OSError):
                continue
    return None


def deploy_appdata_launcher():
    """生成並同步動態啟動跳板至 %APPDATA%/SyntraHub/launcher.py（支援 OneDrive 重導向與搬移自定位）"""
    launcher_file = APPDATA_SYNTRA_DIR / "launcher.py"

    launcher_content = '''# -*- coding: utf-8 -*-
"""
Syntra · 動態自定位啟動跳板
位於固定的 %APPDATA%/SyntraHub/launcher.py
即使使用者搬移、重新命名專案資料夾，桌面與開始功能表捷徑也能自動定位修復。
"""
import ctypes
import os
from pathlib import Path
import runpy
import sys
import traceback
import uuid

if sys.stdout is None:
    try:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    except Exception:
        pass
if sys.stderr is None:
    try:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    except Exception:
        pass


def _known_folder(guid_str, fallback):
    try:
        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8),
            ]
        u = uuid.UUID(guid_str)
        g = _GUID(u.fields[0], u.fields[1], u.fields[2], (ctypes.c_ubyte * 8)(*u.bytes[8:]))
        p_path = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, 0, ctypes.byref(p_path)) == 0 and p_path.value:
            val = p_path.value
            ctypes.windll.ole32.CoTaskMemFree(p_path)
            return Path(val)
    except Exception:
        pass
    return fallback


def search_for_relocated_project_fast():
    user_home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", str(user_home / "AppData" / "Local")))
    quick_roots = [
        local_app / "Syntra",
        _known_folder("{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}", user_home / "Desktop"),
        _known_folder("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}", user_home / "Documents"),
        _known_folder("{374DE290-123F-4565-9164-39C4925E467B}", user_home / "Downloads"),
        user_home / "Projects",
        user_home / "source",
        user_home,
    ]
    try:
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        drives = [f"{chr(65 + i)}:\\\\" for i in range(26) if (mask & (1 << i)) and ctypes.windll.kernel32.GetDriveTypeW(f"{chr(65 + i)}:\\\\") == 3]
        sys_drv = (os.environ.get("SystemDrive") or "").rstrip("\\\\/").lower() + "\\\\"
        drives.sort(key=lambda d: (d.lower() == sys_drv, d.lower()))
    except Exception:
        _sys_drv = (os.environ.get("SystemDrive") or "C:").rstrip("\\\\/")
        drives = [_sys_drv + "\\\\"]
    for letter in drives:
        if os.path.exists(letter):
            quick_roots.append(Path(letter))

    skip_names = {
        "AppData", "node_modules", ".git", "Windows", "Program Files",
        "Program Files (x86)", "$Recycle.Bin", "venv", ".venv", "__pycache__",
    }
    for root in quick_roots:
        if not root.exists():
            continue
        stack = [(root, 0)]
        while stack:
            cur, depth = stack.pop()
            if (cur / "desktop_app.py").exists() and (cur / "core" / "agent_brain.py").exists():
                return cur.resolve()
            if depth >= 3:
                continue
            try:
                for entry in os.scandir(cur):
                    if entry.is_dir(follow_symlinks=False) and entry.name not in skip_names and not entry.name.startswith("."):
                        stack.append((Path(entry.path), depth + 1))
            except (PermissionError, OSError):
                continue
    return None


def main():
    try:
        hdesk = ctypes.windll.user32.OpenDesktopW("Default", 0, False, 0x01FF)
        if hdesk:
            ctypes.windll.user32.SetThreadDesktop(hdesk)
    except Exception:
        pass

    appdata = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming"))) / "SyntraHub"
    loc_file = appdata / "current_project_dir.txt"
    err_log = appdata / "launcher_err.log"

    try:
        proj_dir = loc_file.read_text(encoding="utf-8").strip() if loc_file.exists() else ""
        script_path = Path(proj_dir) / "desktop_app.py" if proj_dir else None

        if not script_path or not script_path.exists():
            found = search_for_relocated_project_fast()
            if found and (found / "desktop_app.py").exists():
                proj_dir = str(found.resolve())
                loc_file.write_text(proj_dir, encoding="utf-8")
                script_path = found / "desktop_app.py"

        if script_path and script_path.exists():
            os.chdir(proj_dir)
            sys.argv = [str(script_path)] + sys.argv[1:]
            if proj_dir not in sys.path:
                sys.path.insert(0, proj_dir)
            runpy.run_path(str(script_path), run_name="__main__")
        else:
            ctypes.windll.user32.MessageBoxW(
                0,
                "找不到 Syntra 專案目錄！\\n\\n請在搬動後的資料夾內雙擊【開啟_Syntra_星樞.bat】，即可自動修復桌面捷徑！",
                "Syntra 搬移提醒",
                48,
            )
    except Exception as e:
        with err_log.open("a", encoding="utf-8") as f:
            f.write(f"CRASH: {e}\\n{traceback.format_exc()}\\n")


if __name__ == "__main__":
    main()
'''
    launcher_file.write_text(launcher_content, encoding="utf-8")


def _resolve_launch_target(project_dir: Optional[Path] = None) -> tuple[str, str, str]:
    """回傳 (TargetPath, Arguments, WorkingDirectory)。獨立安裝版直指 Syntra.exe，源碼版用跳板。"""
    p_dir = (project_dir or BASE_DIR).resolve()
    standalone_exe = p_dir / "Syntra.exe"
    if standalone_exe.exists() and (p_dir / "runtime" / "Syntra.exe").exists():
        return str(standalone_exe), "", str(p_dir)
    pyw_exe, _ = get_pythonw_and_python(p_dir)
    launcher_py = APPDATA_SYNTRA_DIR / "launcher.py"
    return pyw_exe, f'"{launcher_py}"', str(APPDATA_SYNTRA_DIR)


def configure_windows_autostart(enable: bool = True, project_dir: Optional[Path] = None) -> dict:
    """設定 Windows 開機啟動（自動適應獨立安裝版與源碼版）。"""
    p_dir = (project_dir or BASE_DIR).resolve()
    update_registered_location(p_dir)
    deploy_appdata_launcher()
    target, args, _ = _resolve_launch_target(p_dir)
    cmd = f'"{target}" {args}'.strip()

    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE)
        for legacy in ("GeminiDesktopAgent", "SyntraAgent"):  # 舊名稱的重複項目會讓開機時啟動兩份
            try:
                winreg.DeleteValue(key, legacy)
            except FileNotFoundError:
                pass

        if enable:
            winreg.SetValueEx(key, APP_REG_NAME, 0, winreg.REG_SZ, cmd)
            winreg.CloseKey(key)
            return {"ok": True, "enabled": True, "command": cmd}
        else:
            try:
                winreg.DeleteValue(key, APP_REG_NAME)
            except FileNotFoundError:
                pass
            winreg.CloseKey(key)
            return {"ok": True, "enabled": False}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _create_lnk(shortcut_path: Path, target: str, arguments: str, work_dir: str, icon_path: Path, description: str) -> None:
    import win32com.client

    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    shell = win32com.client.Dispatch("WScript.Shell")
    shortcut = shell.CreateShortCut(str(shortcut_path))
    shortcut.TargetPath = target
    shortcut.Arguments = arguments
    shortcut.WorkingDirectory = work_dir
    shortcut.WindowStyle = 7
    shortcut.Description = description
    if icon_path.exists():
        shortcut.IconLocation = f"{icon_path},0"
    else:
        shortcut.IconLocation = target
    shortcut.save()


def _our_shortcuts() -> list:
    """桌面與開始功能表裡屬於 Syntra 的捷徑（不論名稱新舊）。"""
    from core import runtime_paths as _rp
    found = []
    for folder in (_rp.desktop_dir(), _rp.known_folder("start_menu")):
        try:
            found.extend(p for p in Path(folder).rglob("*.lnk") if "syntra" in p.name.lower())
        except Exception:
            pass
    return found


def repair_stale_launchers(project_dir: Optional[Path] = None) -> dict:
    """把舊版留下、用一般 pythonw.exe 啟動 Syntra 的捷徑與開機啟動項目改成用 Syntra.exe。

    用一般 Python 啟動時，工作管理員只會顯示「Python／pythonw」；用改過名稱的 Syntra.exe
    才會顯示「Syntra 星樞」。只改目標程式，不改捷徑名稱與位置；不是 Syntra 的捷徑一律不碰。
    """
    p_dir = (project_dir or BASE_DIR).resolve()
    target, args, work_dir = _resolve_launch_target(p_dir)
    if Path(target).stem.lower() in ("python", "pythonw"):
        return {"ok": True, "fixed": [], "note": "這台電腦沒有 Syntra.exe，維持原狀"}
    fixed = []
    try:
        import win32com.client
        shell = win32com.client.Dispatch("WScript.Shell")
        for lnk in _our_shortcuts():
            try:
                sc = shell.CreateShortCut(str(lnk))
                cur = (sc.TargetPath or "")
                ours = "launcher.py" in (sc.Arguments or "") or "desktop_app.py" in (sc.Arguments or "")
                if ours and Path(cur).stem.lower() in ("python", "pythonw"):
                    sc.TargetPath = target
                    sc.Arguments = args
                    sc.WorkingDirectory = work_dir
                    sc.save()
                    fixed.append(str(lnk))
            except Exception:
                continue
    except Exception:
        pass
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_RUN_PATH, 0,
                            winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as key:
            try:
                cur, _ = winreg.QueryValueEx(key, "SyntraHub")
            except FileNotFoundError:
                cur = ""
            exe = cur.split('"')[1] if cur.startswith('"') else (cur.split(" ")[0] if cur else "")
            if exe and Path(exe).stem.lower() in ("python", "pythonw"):
                extra = " --tray" if "--tray" in cur else ""
                winreg.SetValueEx(key, "SyntraHub", 0, winreg.REG_SZ, f'"{target}" {args}'.strip() + extra)
                fixed.append("開機啟動項目 SyntraHub")
    except Exception:
        pass
    return {"ok": True, "fixed": fixed}


def create_desktop_shortcut(project_dir: Optional[Path] = None) -> dict:
    """
    在桌面建立單一捷徑「Syntra.lnk」並同步建立開始功能表捷徑「Syntra\\Syntra.lnk」。
    絕不在桌面散落 .bat/.cmd，也不覆寫專案內的可攜 .bat 腳本。
    """
    p_dir = (project_dir or BASE_DIR).resolve()
    update_registered_location(p_dir)
    deploy_appdata_launcher()

    from core import runtime_paths as _rp

    desktop_dir = _rp.desktop_dir()
    start_menu_dir = _rp.known_folder("start_menu") / "Syntra"
    shortcut_path = desktop_dir / "Syntra.lnk"
    start_shortcut = start_menu_dir / "Syntra.lnk"

    # 清理舊版重複名稱捷徑，維持桌面單一捷徑規範
    for legacy_name in ("開啟 Gemini 桌面 Agent.lnk", "Syntra 星樞.lnk", "Syntra 星樞.cmd"):
        old = desktop_dir / legacy_name
        if old.exists():
            try:
                old.unlink()
            except Exception:
                pass

    appdata_ico = APPDATA_SYNTRA_DIR / "syntra_icon.ico"
    local_ico = p_dir / "assets" / "syntra_icon.ico"
    if local_ico.exists():
        try:
            shutil.copy2(local_ico, appdata_ico)
        except Exception:
            pass
    ico_to_use = appdata_ico if appdata_ico.exists() else local_ico

    target, args, work_dir = _resolve_launch_target(p_dir)
    desc = "Syntra · Windows 多代理桌面協作平台"

    try:
        _create_lnk(shortcut_path, target, args, work_dir, ico_to_use, desc)
        try:
            _create_lnk(start_shortcut, target, args, work_dir, ico_to_use, desc)
        except Exception:
            pass
        return {
            "ok": True,
            "shortcut_path": str(shortcut_path),
            "start_menu_shortcut": str(start_shortcut),
        }
    except Exception as e:
        return {
            "ok": False,
            "error": str(e),
        }


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="設定 Syntra 桌面單一捷徑、開始功能表與開機啟動")
    ap.add_argument("--silent", action="store_true", help="靜默模式，不輸出訊息")
    ap.add_argument("--no-autostart", action="store_true", help="僅建立捷徑，不註冊開機自啟")
    args = ap.parse_args()

    r1 = {"ok": True, "skipped": True} if args.no_autostart else configure_windows_autostart(True)
    r2 = create_desktop_shortcut()
    if not args.silent:
        print("AutoStart:", r1)
        print("Shortcut:", r2)
