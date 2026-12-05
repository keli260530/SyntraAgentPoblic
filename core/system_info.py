# -*- coding: utf-8 -*-
"""
system_info.py — 像人打開「設定 → 系統 → 關於」一樣查這台電腦的基本資訊（只讀）

直接讀系統 API／登錄檔，不解析 systeminfo、winver 這類會隨語系變動的輸出。
工具 get_system_info(topics)：os、hardware、disks、display、defaults（預設瀏覽器／PDF／郵件）、locale、network、uptime、user。
"""
from __future__ import annotations

import ctypes
import os
import platform
import socket
import time
from typing import Any, Callable, Dict, List

TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "get_system_info",
     "description": ("查這台電腦的系統資訊（只讀，像打開「設定 → 系統 → 關於」）：Windows 版本與組建編號、CPU、記憶體、顯示卡、"
                     "磁碟空間、螢幕解析度與縮放、預設瀏覽器／PDF 程式、時區與語言、網路、開機時間、目前使用者。"
                     "問電腦規格或系統設定時先用這個，不要用 systeminfo／ver 去解析文字。"),
     "parameters": {"type": "object", "properties": {
         "topics": {"type": "array", "items": {"type": "string", "enum": [
             "os", "hardware", "disks", "display", "defaults", "locale", "network", "uptime", "user"]},
             "description": "要查哪些項目；省略代表 os、hardware、disks、display、defaults、locale、uptime（network、user 要明確指定）"}}}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}


def _reg(root, path: str, name: str):
    try:
        import winreg
        with winreg.OpenKey(root, path) as k:
            return winreg.QueryValueEx(k, name)[0]
    except Exception:
        return None


def _os() -> Dict[str, Any]:
    import winreg
    cv = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion"
    build = _reg(winreg.HKEY_LOCAL_MACHINE, cv, "CurrentBuildNumber") or platform.version().split(".")[-1]
    ubr = _reg(winreg.HKEY_LOCAL_MACHINE, cv, "UBR")
    product = _reg(winreg.HKEY_LOCAL_MACHINE, cv, "ProductName") or "Windows"
    try:
        if int(build) >= 22000 and "Windows 10" in product:   # 登錄檔的 ProductName 在 Win11 仍寫 Windows 10
            product = product.replace("Windows 10", "Windows 11")
    except ValueError:
        pass
    return {"作業系統": product, "版本": _reg(winreg.HKEY_LOCAL_MACHINE, cv, "DisplayVersion"),
            "組建編號": f"{build}" + (f".{ubr}" if ubr is not None else ""),
            "版本號": platform.version(), "架構": platform.machine(),
            "電腦名稱": platform.node()}


def _hardware() -> Dict[str, Any]:
    import winreg
    cpu = _reg(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString")
    out: Dict[str, Any] = {"CPU": (cpu or platform.processor() or "").strip(), "邏輯處理器": os.cpu_count()}
    try:
        import psutil
        vm = psutil.virtual_memory()
        out["記憶體"] = f"{vm.total / 1024 ** 3:.1f} GB（可用 {vm.available / 1024 ** 3:.1f} GB）"
    except Exception:
        pass
    gpus = []
    try:   # 顯示卡：登錄檔的顯示介面卡類別
        base = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base) as k:
            for i in range(64):
                try:
                    sub = winreg.EnumKey(k, i)
                except OSError:
                    break
                name = _reg(winreg.HKEY_LOCAL_MACHINE, base + "\\" + sub, "DriverDesc")
                if name and name not in gpus and "Basic" not in name:
                    gpus.append(name)
    except Exception:
        pass
    if gpus:
        out["顯示卡"] = gpus
    return out


def _disks() -> List[Dict[str, Any]]:
    rows = []
    try:
        import psutil
        for p in psutil.disk_partitions(all=False):
            if "cdrom" in (p.opts or "") or not p.fstype:
                continue
            try:
                u = psutil.disk_usage(p.mountpoint)
            except Exception:
                continue
            rows.append({"磁碟": p.device, "檔案系統": p.fstype, "總容量": f"{u.total / 1024 ** 3:.0f} GB",
                         "可用": f"{u.free / 1024 ** 3:.0f} GB", "已用": f"{u.percent:.0f}%"})
    except Exception:
        pass
    return rows


def _display() -> List[Dict[str, Any]]:
    out = []
    try:
        user32 = ctypes.windll.user32
        from ctypes import wintypes

        class DEVMODEW(ctypes.Structure):   # 只取到解析度欄位為止的前半段，dmSize 用完整大小
            _fields_ = [("dmDeviceName", wintypes.WCHAR * 32), ("dmSpecVersion", wintypes.WORD),
                        ("dmDriverVersion", wintypes.WORD), ("dmSize", wintypes.WORD),
                        ("dmDriverExtra", wintypes.WORD), ("dmFields", wintypes.DWORD),
                        ("dmPositionX", ctypes.c_long), ("dmPositionY", ctypes.c_long),
                        ("dmDisplayOrientation", wintypes.DWORD), ("dmDisplayFixedOutput", wintypes.DWORD),
                        ("dmColor", ctypes.c_short), ("dmDuplex", ctypes.c_short), ("dmYResolution", ctypes.c_short),
                        ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short),
                        ("dmFormName", wintypes.WCHAR * 32), ("dmLogPixels", wintypes.WORD),
                        ("dmBitsPerPel", wintypes.DWORD), ("dmPelsWidth", wintypes.DWORD),
                        ("dmPelsHeight", wintypes.DWORD), ("dmDisplayFlags", wintypes.DWORD),
                        ("dmDisplayFrequency", wintypes.DWORD), ("_rest", ctypes.c_byte * 64)]

        def _real_mode(dev: str):
            dm = DEVMODEW()
            dm.dmSize = ctypes.sizeof(DEVMODEW) - 64
            if user32.EnumDisplaySettingsW(dev, -1, ctypes.byref(dm)):   # ENUM_CURRENT_SETTINGS：實際解析度，不受 DPI 虛擬化影響
                return f"{dm.dmPelsWidth}x{dm.dmPelsHeight}", dm.dmDisplayFrequency
            return None, None

        class MONITORINFOEXW(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                        ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]

        mons = []
        proc = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

        def cb(h, _dc, _r, _l):
            mi = MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
            user32.GetMonitorInfoW(h, ctypes.byref(mi))
            dpi_x = ctypes.c_uint()
            dpi_y = ctypes.c_uint()
            try:
                ctypes.windll.shcore.GetDpiForMonitor(h, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
                scale = f"{round(dpi_x.value / 96 * 100)}%"
            except Exception:
                scale = None
            r = mi.rcMonitor
            res, hz = _real_mode(mi.szDevice)
            try:   # 程式沒宣告 DPI 感知時座標被虛擬化：實際寬度 ÷ 虛擬寬度 就是縮放比例
                real_w = int(res.split("x")[0]) if res else 0
                virt_w = r.right - r.left
                if real_w and virt_w and real_w != virt_w:
                    scale = f"{round(real_w / virt_w * 100)}%"
            except Exception:
                pass
            mons.append({"螢幕": mi.szDevice, "解析度": res or f"{r.right - r.left}x{r.bottom - r.top}",
                         "更新率": f"{hz} Hz" if hz else None, "縮放": scale, "主螢幕": bool(mi.dwFlags & 1)})
            return 1

        user32.EnumDisplayMonitors(None, None, proc(cb), 0)
        out = mons
    except Exception:
        pass
    return out


_BROWSERS = (("chrome", "Google Chrome"), ("msedge", "Microsoft Edge"), ("firefox", "Mozilla Firefox"),
             ("brave", "Brave"), ("opera", "Opera"), ("vivaldi", "Vivaldi"), ("arc", "Arc"))


def _friendly(prog: str) -> str:
    low = (prog or "").lower()
    for key, name in _BROWSERS:
        if key in low:
            return name
    if "acrobat" in low or "acroexch" in low:
        return "Adobe Acrobat"
    try:
        import winreg
        name = _reg(winreg.HKEY_CLASSES_ROOT, prog + r"\Application", "ApplicationName") or \
            _reg(winreg.HKEY_CLASSES_ROOT, prog, "")
        if name and not str(name).startswith("@"):
            return f"{name}（{prog}）"
    except Exception:
        pass
    return prog


def _defaults() -> Dict[str, Any]:
    import winreg
    base = r"Software\Microsoft\Windows\Shell\Associations"
    web = _reg(winreg.HKEY_CURRENT_USER, base + r"\UrlAssociations\https\UserChoice", "ProgId")
    mail = _reg(winreg.HKEY_CURRENT_USER, base + r"\UrlAssociations\mailto\UserChoice", "ProgId")
    pdf = _reg(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.pdf\UserChoice", "ProgId")
    return {"預設瀏覽器": _friendly(web) if web else "（未設定）", "預設 PDF 程式": _friendly(pdf) if pdf else "（未設定）",
            "預設郵件程式": _friendly(mail) if mail else "（未設定）"}


def _locale() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    try:
        buf = ctypes.create_unicode_buffer(85)
        ctypes.windll.kernel32.GetUserDefaultLocaleName(buf, 85)
        out["地區格式"] = buf.value
        lang = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        ctypes.windll.kernel32.LCIDToLocaleName(lang, buf, 85, 0)
        out["顯示語言"] = buf.value
    except Exception:
        pass
    try:
        import winreg
        out["時區"] = _reg(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\TimeZoneInformation", "TimeZoneKeyName")
    except Exception:
        pass
    off = -(time.altzone if time.daylight and time.localtime().tm_isdst else time.timezone)
    out["UTC 偏移"] = f"UTC{'+' if off >= 0 else '-'}{abs(off) // 3600:02d}:{abs(off) % 3600 // 60:02d}"
    return out


def _network() -> Dict[str, Any]:
    out: Dict[str, Any] = {"主機名稱": socket.gethostname()}
    try:
        import psutil
        addrs = []
        stats = psutil.net_if_stats()
        for name, lst in psutil.net_if_addrs().items():
            if not (stats.get(name) and stats[name].isup):
                continue
            for a in lst:
                if a.family == socket.AF_INET and not a.address.startswith(("127.", "169.254.")):
                    addrs.append(f"{name}: {a.address}")
        out["IPv4"] = addrs
    except Exception:
        pass
    return out


def _uptime() -> Dict[str, Any]:
    try:
        import psutil
        boot = psutil.boot_time()
        hrs = (time.time() - boot) / 3600
        return {"開機時間": time.strftime("%Y-%m-%d %H:%M", time.localtime(boot)), "已開機": f"{hrs:.1f} 小時"}
    except Exception:
        return {}


def _user() -> Dict[str, Any]:
    admin = None
    try:
        admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        pass
    return {"使用者": os.environ.get("USERNAME") or "", "Syntra 以系統管理員執行": admin}


_TOPICS: Dict[str, Callable[[], Any]] = {
    "os": _os, "hardware": _hardware, "disks": _disks, "display": _display, "defaults": _defaults,
    "locale": _locale, "network": _network, "uptime": _uptime, "user": _user,
}
_TITLES = {"os": "作業系統", "hardware": "硬體", "disks": "磁碟", "display": "螢幕", "defaults": "預設程式",
           "locale": "語言與時區", "network": "網路", "uptime": "開機", "user": "使用者"}


_DEFAULT = ["os", "hardware", "disks", "display", "defaults", "locale", "uptime"]   # 網路位址、帳號要明確指定才給


def get_system_info(topics=None) -> Dict[str, Any]:
    want = [t for t in (topics or _DEFAULT) if t in _TOPICS] or list(_DEFAULT)
    out: Dict[str, Any] = {}
    for t in want:
        try:
            out[_TITLES[t]] = _TOPICS[t]()
        except Exception as e:  # noqa: BLE001
            out[_TITLES[t]] = f"（讀取失敗：{type(e).__name__}）"
    return out


def run_tool(name: str, args: Dict[str, Any]) -> str:
    import json
    if name == "get_system_info":
        topics = (args or {}).get("topics")
        if isinstance(topics, str):
            topics = [x.strip() for x in topics.split(",") if x.strip()]
        return json.dumps(get_system_info(topics), ensure_ascii=False, indent=1)
    return f"❌ 未知的工具：{name}"
