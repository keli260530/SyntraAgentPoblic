# -*- coding: utf-8 -*-
"""
動作編譯器（GUI → CLI／URI／COM／本機 API 降維）：
點介面最慢也最容易因改版壞掉。學一個軟體時，先探測它有沒有「不用開視窗」的控制方式：

- 命令列：只有「主控台程式」（PE 子系統＝CONSOLE）才會執行 --help／-h／/?，
  圖形介面程式一律不執行（避免探測時跳出視窗）。
- URI Scheme：登錄檔裡指向這個程式的通訊協定（obsidian://、vscode://、zoommtg://…）。
- COM 自動化：登錄檔裡由這個程式提供的 ProgID（Word.Application、Excel.Application…）。
- 本機連接埠：這個程式正在監聽的 localhost 埠（很多工具有內建 HTTP API）。

結果快取在使用者資料夾，agent 用 probe_app_interfaces 查；有可用介面就優先用（run_linux_shell／
run_background_command 跑 CLI、open_file_in_app 開 URI），真的沒有才退回 UI 自動化。
全部只讀；不會修改登錄檔、不會啟動圖形介面程式。
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import subprocess
import time
import winreg
from pathlib import Path
from typing import Any, Dict, List, Optional

CACHE_TTL = 7 * 86400


def _cache_dir() -> Path:
    from core import runtime_paths as _rp
    return Path(_rp.writable_data_dir("app_interfaces"))


# ---------------------------------------------------------------- 找執行檔
def resolve_exe(app: str) -> Optional[str]:
    """名稱／路徑 → 執行檔完整路徑：完整路徑 → PATH → App Paths 登錄檔 → 執行中的程序。"""
    a = (app or "").strip().strip('"')
    if not a:
        return None
    if os.path.isfile(a):
        return str(Path(a).resolve())
    name = a if a.lower().endswith(".exe") else a + ".exe"
    found = shutil.which(name) or shutil.which(a)
    if found:
        return found
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, rf"Software\Microsoft\Windows\CurrentVersion\App Paths\{name}") as k:
                val, _ = winreg.QueryValueEx(k, "")
                if val and os.path.isfile(val.strip('"')):
                    return val.strip('"')
        except OSError:
            continue
    try:
        import psutil
        for p in psutil.process_iter(["name", "exe"]):
            if (p.info.get("name") or "").lower() == name.lower() and p.info.get("exe"):
                return p.info["exe"]
    except Exception:
        pass
    return None


def pe_subsystem(path: str) -> str:
    """讀 PE 標頭：'console'、'gui' 或 'unknown'。"""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
        if head[:2] != b"MZ":
            return "unknown"
        pe = struct.unpack_from("<I", head, 0x3C)[0]
        if head[pe:pe + 4] != b"PE\0\0":
            return "unknown"
        opt = pe + 24
        sub = struct.unpack_from("<H", head, opt + 68)[0]
        return {2: "gui", 3: "console"}.get(sub, "unknown")
    except Exception:
        return "unknown"


# ---------------------------------------------------------------- 各種探測
def sibling_exe(script: str) -> Optional[str]:
    """code.cmd 這類命令列包裝器 → 找上一兩層的主程式 exe（例如 VS Code 的 Code.exe）。"""
    p = Path(script)
    stem = p.stem.lower()
    for d in (p.parent, p.parent.parent):
        try:
            for f in d.iterdir():
                if f.suffix.lower() == ".exe" and f.stem.lower() == stem:
                    return str(f)
        except OSError:
            continue
    return None


def probe_cli(path: str, timeout: float = 6.0) -> Dict[str, Any]:
    is_script = Path(path).suffix.lower() in (".cmd", ".bat")
    if not is_script and pe_subsystem(path) != "console":
        return {"available": False, "reason": "圖形介面程式（不執行 --help，避免跳出視窗）"}
    for flag in ("--help", "-h", "/?"):
        try:
            r = subprocess.run([path, flag], capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=timeout, stdin=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
            if len(out) > 40:
                return {"available": True, "flag": flag, "help": out[:3000]}
        except subprocess.TimeoutExpired:
            continue
        except Exception as e:
            return {"available": False, "reason": str(e)[:200]}
    return {"available": False, "reason": "主控台程式但沒有說明輸出"}


def _reg_default(root, sub: str) -> str:
    try:
        with winreg.OpenKey(root, sub) as k:
            return str(winreg.QueryValueEx(k, "")[0] or "")
    except OSError:
        return ""


def probe_uri_schemes(path: str, max_keys: int = 20000) -> List[Dict[str, str]]:
    exe = os.path.basename(path).lower()
    out: List[Dict[str, str]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "") as root:
            i = 0
            while i < max_keys:
                try:
                    name = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                if name.startswith(".") or "." in name or len(name) > 40:
                    continue
                try:
                    with winreg.OpenKey(root, name) as k:
                        winreg.QueryValueEx(k, "URL Protocol")
                except OSError:
                    continue
                cmd = _reg_default(winreg.HKEY_CLASSES_ROOT, rf"{name}\shell\open\command")
                if exe in cmd.lower():
                    out.append({"scheme": f"{name}://", "command": cmd[:200]})
    except OSError:
        pass
    return out


def probe_com(path: str, max_keys: int = 60000) -> List[Dict[str, str]]:
    exe = os.path.basename(path).lower()
    out: List[Dict[str, str]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "CLSID") as root:
            i = 0
            while i < max_keys:
                try:
                    clsid = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                srv = _reg_default(winreg.HKEY_CLASSES_ROOT, rf"CLSID\{clsid}\LocalServer32")
                if not srv or exe not in srv.lower():
                    continue
                progid = (_reg_default(winreg.HKEY_CLASSES_ROOT, rf"CLSID\{clsid}\VersionIndependentProgID")
                          or _reg_default(winreg.HKEY_CLASSES_ROOT, rf"CLSID\{clsid}\ProgID"))
                if progid and not any(o["progid"] == progid for o in out):
                    out.append({"progid": progid, "clsid": clsid})
                if len(out) >= 20:
                    break
    except OSError:
        pass
    return out


def probe_ports(path: str) -> List[Dict[str, Any]]:
    try:
        import psutil
    except Exception:
        return []
    exe = os.path.basename(path).lower()
    pids = set()
    for p in psutil.process_iter(["name"]):
        if (p.info.get("name") or "").lower() == exe:
            pids.add(p.pid)
    if not pids:
        return []
    out = []
    try:
        for c in psutil.net_connections(kind="inet"):
            if c.pid in pids and c.status == psutil.CONN_LISTEN and c.laddr:
                if c.laddr.ip in ("127.0.0.1", "::1", "0.0.0.0", "::"):
                    out.append({"port": c.laddr.port, "address": c.laddr.ip})
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- 彙整
def probe(app: str, refresh: bool = False) -> Dict[str, Any]:
    path = resolve_exe(app)
    if not path:
        return {"ok": False, "error": f"找不到「{app}」的執行檔（請給完整路徑，或先開啟該軟體）"}
    cache = _cache_dir() / (os.path.basename(path).lower() + ".json")
    if cache.exists() and not refresh:
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if time.time() - float(data.get("probed_at") or 0) < CACHE_TTL and data.get("path") == path:
                data["ports"] = probe_ports(data.get("main_exe") or path)   # 埠會變，每次重查
                data["cached"] = True
                return data
        except Exception:
            pass
    main_exe = path
    if Path(path).suffix.lower() in (".cmd", ".bat"):
        main_exe = sibling_exe(path) or path
    data: Dict[str, Any] = {"ok": True, "app": app, "path": path, "main_exe": main_exe,
                            "subsystem": pe_subsystem(main_exe),
                            "cli": probe_cli(path), "uri_schemes": probe_uri_schemes(main_exe),
                            "com": probe_com(main_exe), "ports": probe_ports(main_exe), "probed_at": time.time()}
    data["recommendation"] = recommend(data)
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass
    return data


def recommend(d: Dict[str, Any]) -> str:
    tips = []
    if d.get("cli", {}).get("available"):
        tips.append("有命令列介面：能用參數完成的事優先用命令列（背景執行、毫秒級、不受介面改版影響），參考 help 內容。")
    if d.get("com"):
        tips.append(f"有 COM 自動化（{', '.join(c['progid'] for c in d['com'][:3])}）：可用 PowerShell New-Object -ComObject 直接操作。")
    if d.get("uri_schemes"):
        tips.append(f"有網址協定（{', '.join(u['scheme'] for u in d['uri_schemes'][:3])}）：可用網址直接跳到指定畫面或動作。")
    if d.get("ports"):
        tips.append(f"正在監聽本機埠 {', '.join(str(p['port']) for p in d['ports'][:3])}：可能有本機 HTTP API，可先查文件。")
    return " ".join(tips) or "沒有找到命令列／COM／網址協定／本機 API，只能用介面自動化（UIA／截圖）。"


TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "probe_app_interfaces",
     "description": ("在用滑鼠點介面之前，先探測某個軟體有沒有更快更穩的控制方式：命令列參數、COM 自動化、"
                     "網址協定（如 obsidian://、vscode://）、本機 API 埠。有的話優先用那些方式完成工作，"
                     "沒有才用介面自動化。只讀、結果會快取。"),
     "parameters": {"type": "object", "properties": {
         "app": {"type": "string", "description": "軟體名稱或執行檔（例如 code、obsidian、ffmpeg.exe）或完整路徑"},
         "refresh": {"type": "boolean", "description": "忽略快取重新探測"}}, "required": ["app"]}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}


def run_tool(name: str, args: Dict[str, Any]) -> str:
    if name != "probe_app_interfaces":
        return f"❌ 未知的工具：{name}"
    d = probe(str(args.get("app") or ""), bool(args.get("refresh")))
    if not d.get("ok"):
        return "❌ " + d.get("error", "探測失敗")
    view = dict(d)
    cli = dict(view.get("cli") or {})
    if cli.get("help"):
        cli["help"] = cli["help"][:1800]
    view["cli"] = cli
    view.pop("probed_at", None)
    return json.dumps(view, ensure_ascii=False, indent=1)
