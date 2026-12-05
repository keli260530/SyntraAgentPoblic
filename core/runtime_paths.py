# -*- coding: utf-8 -*-
"""
Syntra 全域動態路徑解析中樞（嚴禁在任何模組寫死磁碟機代號、使用者名稱或固定目錄）。

統一提供：
1. 執行期根目錄（自動適應原始碼與 PyInstaller 打包執行檔）。
2. 作業系統核心目錄（透過 SystemRoot / ProgramFiles / ProgramFiles(x86) / ProgramW6432 / ProgramData 動態取得，不假設為 C:）。
3. Windows Shell 已知資料夾（透過 SHGetKnownFolderPath 動態取得真實 Desktop / Downloads / Videos / Documents / Public Desktop，
   即使使用者改磁碟機或啟用 OneDrive 資料夾備份重導向亦能精準定位）。
4. 邏輯磁碟機枚舉（GetLogicalDrives + GetDriveTypeW，不寫死 C/D/E/F 清單）。
5. 動態執行檔定位（PATH + Registry App Paths + 動態 ProgramFiles / LocalAppData）。
6. 動態字型與環境變數／URI 展開（$env:VAR、%VAR%、$VAR、~、file:///）。
"""
from __future__ import annotations

import ctypes
import os
import re
import shutil
import sys
import uuid
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

_PS_ENV_RE = re.compile(r"\$env:([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)

_KNOWN_FOLDER_GUIDS: Dict[str, str] = {
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "pictures": "{33E28130-4E1E-4676-835A-98395C3BC3BB}",
    "music": "{4BD8D571-6D19-48D3-BE97-422220080E43}",
    "roaming_appdata": "{3EB685DB-65F9-4CF6-A03A-E3EF65729F3D}",
    "local_appdata": "{F1B32785-6FBA-4FCF-9D55-7B8E7F157091}",
    "public_desktop": "{C4AA340D-F20F-4863-AFEF-F87EF2E6BA25}",
    "start_menu": "{625B53C3-AB48-4EC1-BA1F-A1EF4146FC19}",
    "common_start_menu": "{A4115719-D62E-491D-AA7C-E74B8BE3B067}",
}


def runtime_base_dir() -> Path:
    """動態取得 Syntra 執行期根目錄（支援原始碼與 PyInstaller 打包執行檔）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def system_drive() -> str:
    """動態取得作業系統磁碟機（例如 'C:' 或 'D:'），絕不假設必為 C:。"""
    sd = (os.environ.get("SystemDrive") or "").strip().rstrip("\\/")
    if sd:
        return sd
    sr = (os.environ.get("SystemRoot") or os.environ.get("WINDIR") or "").strip()
    if len(sr) >= 2 and sr[1] == ":":
        return sr[:2]
    anchor = Path(sys.executable).resolve().anchor.rstrip("\\/")
    return anchor or "C:"


def system_root() -> Path:
    """動態取得 Windows 系統目錄（SystemRoot / WINDIR）。"""
    sr = (os.environ.get("SystemRoot") or os.environ.get("WINDIR") or "").strip()
    if sr:
        return Path(sr)
    return Path(f"{system_drive()}\\Windows")


def system32_dir() -> Path:
    return system_root() / "System32"


def program_files_dirs() -> Tuple[Path, ...]:
    """動態取得本機所有 Program Files 目錄（去重保留順序，不寫死磁碟機）。"""
    out: List[Path] = []
    seen = set()
    for key in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        val = (os.environ.get(key) or "").strip()
        if not val:
            continue
        p = Path(val)
        low = str(p).lower()
        if low not in seen:
            seen.add(low)
            out.append(p)
    if not out:
        sd = system_drive()
        for rel in ("Program Files", "Program Files (x86)"):
            p = Path(f"{sd}\\{rel}")
            if p.exists():
                out.append(p)
    return tuple(out)


def program_data_dir() -> Path:
    """動態取得 ProgramData 目錄。"""
    val = (os.environ.get("ProgramData") or os.environ.get("ALLUSERSPROFILE") or "").strip()
    if val:
        return Path(val)
    return Path(f"{system_drive()}\\ProgramData")


def _sh_known_folder(guid_str: str) -> Optional[Path]:
    if os.name != "nt":
        return None
    try:
        class _GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        u = uuid.UUID(guid_str)
        g = _GUID()
        g.Data1 = u.fields[0]
        g.Data2 = u.fields[1]
        g.Data3 = u.fields[2]
        raw_d4 = u.bytes[8:]
        for i in range(8):
            g.Data4[i] = raw_d4[i]

        p_path = ctypes.c_wchar_p()
        hr = ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, 0, ctypes.byref(p_path))
        if hr == 0 and p_path.value:
            val = p_path.value
            ctypes.windll.ole32.CoTaskMemFree(p_path)
            return Path(val)
    except Exception:
        pass
    return None


def known_folder(name: str) -> Path:
    """動態查詢 Windows Shell 已知資料夾（支援改磁碟機與 OneDrive 重導向）。"""
    key = (name or "").strip().lower()
    guid = _KNOWN_FOLDER_GUIDS.get(key)
    if guid:
        p = _sh_known_folder(guid)
        if p is not None:
            return p

    home = Path.home()
    env_fallbacks: Dict[str, Optional[Path]] = {
        "desktop": home / "Desktop",
        "downloads": home / "Downloads",
        "videos": home / "Videos",
        "documents": home / "Documents",
        "pictures": home / "Pictures",
        "music": home / "Music",
        "roaming_appdata": Path(os.environ["APPDATA"]) if os.environ.get("APPDATA") else (home / "AppData" / "Roaming"),
        "local_appdata": Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else (home / "AppData" / "Local"),
        "public_desktop": (Path(os.environ["PUBLIC"]) / "Desktop") if os.environ.get("PUBLIC") else (home.parent / "Public" / "Desktop"),
        "start_menu": (
            Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
            if os.environ.get("APPDATA")
            else home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        ),
        "common_start_menu": program_data_dir() / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    }
    return env_fallbacks.get(key) or home


def desktop_dir() -> Path:
    return known_folder("desktop")


def downloads_dir() -> Path:
    return known_folder("downloads")


def documents_dir() -> Path:
    return known_folder("documents")


def videos_dir() -> Path:
    return known_folder("videos")


def public_desktop_dir() -> Path:
    return known_folder("public_desktop")


def appdata_dir() -> Path:
    val = (os.environ.get("APPDATA") or "").strip()
    return Path(val) if val else known_folder("roaming_appdata")


def local_appdata_dir() -> Path:
    val = (os.environ.get("LOCALAPPDATA") or "").strip()
    return Path(val) if val else known_folder("local_appdata")


def system_protected_prefixes(include_program_data: bool = True) -> Tuple[str, ...]:
    """
    動態回傳系統受保護目錄前綴（小寫，不含尾斜線），供防毒／安全護欄使用，
    取代寫死的 ("c:\\windows", "c:\\program files", "c:\\programdata")。
    """
    dirs: List[Path] = [system_root(), *program_files_dirs()]
    if include_program_data:
        dirs.append(program_data_dir())
    out: List[str] = []
    seen = set()
    for d in dirs:
        s = str(d).rstrip("\\/").lower()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(out)


def list_fixed_drives(prefer_non_system_first: bool = False) -> List[str]:
    """動態枚舉目前系統所有本機固定磁碟機（例如 ['C:\\', 'D:\\']），不寫死磁碟代號。"""
    drives: List[str] = []
    if os.name == "nt":
        try:
            mask = ctypes.windll.kernel32.GetLogicalDrives()
            DRIVE_FIXED = 3
            for i in range(26):
                if mask & (1 << i):
                    root = f"{chr(65 + i)}:\\"
                    if ctypes.windll.kernel32.GetDriveTypeW(root) == DRIVE_FIXED:
                        drives.append(root)
        except Exception:
            pass
    if not drives:
        drives = [f"{system_drive()}\\"]
    if prefer_non_system_first:
        sys_root_drv = f"{system_drive()}\\".lower()
        drives.sort(key=lambda d: (d.lower() == sys_root_drv, d.lower()))
    return drives


def find_app_path_registry(exe_name: str) -> Optional[Path]:
    """從 Windows Registry App Paths 動態查詢已安裝執行檔路徑。"""
    if os.name != "nt" or not exe_name:
        return None
    try:
        import winreg
        subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, subkey) as k:
                    val, _ = winreg.QueryValueEx(k, "")
                    if val:
                        p = Path(os.path.expandvars(str(val).strip().strip('"')))
                        if p.is_file():
                            return p
            except OSError:
                continue
    except Exception:
        pass
    return None


def find_executable(
    *,
    exe_names: Sequence[str] = (),
    program_files_subpaths: Sequence[str] = (),
    local_appdata_subpaths: Sequence[str] = (),
) -> Optional[Path]:
    """
    動態尋找可執行檔：依序檢查 PATH (`shutil.which`) → Registry App Paths →
    動態 ProgramFiles 目錄 → 動態 LocalAppData 目錄。
    """
    for name in exe_names:
        hit = shutil.which(name)
        if hit and Path(hit).is_file():
            return Path(hit)
    for name in exe_names:
        reg_p = find_app_path_registry(name)
        if reg_p is not None:
            return reg_p
    for base in program_files_dirs():
        for rel in program_files_subpaths:
            cand = base / rel
            if cand.is_file():
                return cand
    la = local_appdata_dir()
    for rel in local_appdata_subpaths:
        cand = la / rel
        if cand.is_file():
            return cand
    return None


def system_font_paths(
    preferred_names: Sequence[str] = ("msjh.ttc", "segoeui.ttf", "arial.ttf"),
) -> List[Path]:
    """動態從作業系統 Fonts 目錄回傳存在的字型檔案路徑。"""
    fonts_dir = system_root() / "Fonts"
    found: List[Path] = []
    if fonts_dir.is_dir():
        for name in preferred_names:
            p = fonts_dir / name
            if p.is_file():
                found.append(p)
    return found


def expand_path(raw: str) -> str:
    """展開引號、file:/// URI、PowerShell $env:VAR、Windows %VAR%、POSIX $VAR 與 ~。"""
    s = (raw or "").strip().strip('"').strip("'").strip()
    if not s:
        return ""
    if s.lower().startswith("file://"):
        parsed = urlparse(s)
        p_str = unquote(parsed.path or "")
        if os.name == "nt" and len(p_str) >= 3 and p_str[0] == "/" and p_str[2] == ":":
            p_str = p_str[1:]
        s = p_str

    def _ps_sub(m: re.Match) -> str:
        name = m.group(1)
        for k, v in os.environ.items():
            if k.lower() == name.lower():
                return v
        return m.group(0)

    s = _PS_ENV_RE.sub(_ps_sub, s)
    s = os.path.expandvars(s)
    s = os.path.expanduser(s)
    return s


def discover_user_media_folders() -> Dict[str, Path]:
    """動態回傳使用者各系統常用目錄與錄影／OneDrive 目錄字典。"""
    folders: Dict[str, Path] = {"home": Path.home()}
    for key in ("desktop", "downloads", "videos", "documents", "pictures", "music"):
        p = known_folder(key)
        if p.is_dir():
            folders[key] = p

    rec_env = (os.environ.get("SYNTRA_RECORDINGS_DIR") or "").strip()
    rec_dir = Path(expand_path(rec_env)) if rec_env else writable_data_dir("recordings")
    if rec_dir.is_dir():
        folders["recordings"] = rec_dir

    for env_key in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        od = (os.environ.get(env_key) or "").strip()
        if od:
            od_p = Path(od)
            if od_p.is_dir():
                folders[env_key.lower()] = od_p
    return folders


_WRITABLE_CACHE: Dict[str, bool] = {}


def _is_dir_writable(path: Path) -> bool:
    key = str(path).lower()
    if key in _WRITABLE_CACHE:
        return _WRITABLE_CACHE[key]
    ok = False
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".syntra_write_probe_{os.getpid()}"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
        ok = True
    except OSError:
        ok = False
    _WRITABLE_CACHE[key] = ok
    return ok


# ---------------------------------------------------------------------------
# 使用者資料與程式主體分開存放：
# 設定、API 金鑰、技能、MCP 設定、使用者資訊、系統學到的軟體操作手冊、聊天紀錄……
# 凡是「不是主程式也不是 DLC」的東西，一律放在使用者自己的「文件\Syntra」資料夾，
# 不放在程式安裝資料夾裡（重裝／更新／刪除程式都不會動到使用者資料，也不會被一起打包散出去）。
# 位置以 Windows 已知資料夾 API 取得（OneDrive 重新導向、改磁碟機都跟著走），不寫死任何路徑。
# ---------------------------------------------------------------------------
USER_DATA_FOLDER_NAME = "Syntra"
_MIGRATION_DONE: Dict[str, bool] = {}


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except Exception:
        return False


def user_data_root() -> Path:
    """使用者資料根目錄：
    1. 環境變數 SYNTRA_USER_DATA_DIR（使用者自訂位置）。
    2. 「文件」資料夾底下的 Syntra（例如 C:\\Users\\<你>\\Documents\\Syntra）。
    3. 「文件」不能寫入時退回 %LOCALAPPDATA%\\Syntra。
    不論哪一種，都不能落在程式安裝資料夾裡面。"""
    env_dir = (os.environ.get("SYNTRA_USER_DATA_DIR") or "").strip()
    candidates: List[Path] = []
    if env_dir:
        candidates.append(Path(expand_path(env_dir)))
    candidates.append(known_folder("documents") / USER_DATA_FOLDER_NAME)
    candidates.append(local_appdata_dir() / USER_DATA_FOLDER_NAME)
    program = runtime_base_dir()
    for c in candidates:
        if _inside(c, program):
            continue
        if _is_dir_writable(c):
            return c
    return candidates[-1]


def legacy_program_data_dirs() -> Dict[str, Path]:
    """舊版放在程式資料夾裡的使用者資料（用來一次性搬到新位置）。"""
    base = runtime_base_dir()
    return {"data": base / "data", "user_profile": base / "user_profile", "skills": base / "skills"}


def _ensure_migrated(root: Path) -> None:
    if _MIGRATION_DONE.get(str(root).lower()):
        return
    _MIGRATION_DONE[str(root).lower()] = True
    try:
        from core import user_data_migration
        user_data_migration.migrate_legacy_user_data(root)
    except Exception:
        pass


def writable_data_dir(subdir: Optional[str] = None) -> Path:
    """
    使用者資料目錄（設定、金鑰、學習資料、紀錄…）：
    1. 環境變數 SYNTRA_DATA_DIR 指定時以它為準（測試或進階使用者）。
    2. 否則為 user_data_root()/data（「文件\\Syntra\\data」），第一次使用時自動把舊版程式資料夾裡的資料複製過來。
    """
    env_dir = (os.environ.get("SYNTRA_DATA_DIR") or "").strip()
    if env_dir:
        base = Path(expand_path(env_dir))
    else:
        root = user_data_root()
        _ensure_migrated(root)
        base = root / "data"
    if subdir:
        return base / subdir
    return base


def writable_profile_dir() -> Path:
    """使用者資訊目錄（user_profile）：預設在「文件\\Syntra\\user_profile」。"""
    env_dir = (os.environ.get("SYNTRA_PROFILE_DIR") or "").strip()
    if env_dir:
        return Path(expand_path(env_dir))
    root = user_data_root()
    _ensure_migrated(root)
    return root / "user_profile"


def user_skills_dir() -> Path:
    """使用者安裝的技能放這裡（程式資料夾裡的 skills/ 只當內建唯讀技能）。"""
    env_dir = (os.environ.get("SYNTRA_DATA_DIR") or "").strip()
    if env_dir:
        return Path(expand_path(env_dir)) / "skills"
    root = user_data_root()
    _ensure_migrated(root)
    return root / "skills"


def ollama_base_url() -> str:
    """
    動態解析 Ollama 伺服器基礎 URL：
    優先讀取 SYNTRA_OLLAMA_HOST / OLLAMA_HOST（支援 'host:port'、'http://...' 與 0.0.0.0 正規化），
    未設定時回傳 'http://127.0.0.1:11434'。
    """
    raw = (os.environ.get("SYNTRA_OLLAMA_HOST") or os.environ.get("OLLAMA_HOST") or "").strip()
    if not raw:
        return "http://127.0.0.1:11434"
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    raw = raw.rstrip("/")
    parsed = urlparse(raw)
    host = parsed.hostname or "127.0.0.1"
    if host in ("0.0.0.0", "::", "*"):
        host = "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 11434)
    return f"{parsed.scheme}://{host}:{port}"
