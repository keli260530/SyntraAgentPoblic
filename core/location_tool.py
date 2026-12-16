# -*- coding: utf-8 -*-
"""
core/location_tool.py
=====================
get_current_location：用 Windows 內建定位服務取得這台電腦目前的位置（緯度、經度、誤差公尺）。

- 不送任何資料給第三方：不用 IP 查位置的網路服務，只讀 Windows 自己的定位（Wi-Fi／GPS）。
- 尊重 Windows 的隱私設定：「設定 → 隱私權與安全性 → 位置」沒開，或沒允許桌面應用程式存取位置，就照實回報，
  並告訴 AI 改問使用者在哪裡，不會偷偷用其他方法猜。
- 位置是個資：權限類別「取得目前位置」預設每次詢問（core/permissions.py）。
- 回傳附上 Google 地圖連結，AI 可以直接開在使用者的預設瀏覽器找附近的店。
"""
from __future__ import annotations

import json
import subprocess
from typing import Any, Dict, List

TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "get_current_location",
     "description": ("取得這台電腦目前的位置（Windows 定位服務：緯度、經度、誤差公尺，附 Google 地圖連結）。"
                     "使用者說「附近」「我這邊」「離我近的」但沒講在哪裡時用。位置是個資，依設定可能會先問使用者；"
                     "Windows 定位沒開或被拒絕時，直接問使用者在哪裡（城市、地址或地標），不要用其他方法猜。"),
     "parameters": {"type": "object", "properties": {
         "timeout_seconds": {"type": "integer", "description": "最多等幾秒取得定位（預設 15）"}}}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = set(TOOL_NAMES)

_CONSENT_KEY = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\location"


def _consent_value(hive, sub: str) -> str:
    try:
        import winreg
        with winreg.OpenKey(hive, sub) as k:
            return str(winreg.QueryValueEx(k, "Value")[0] or "")
    except Exception:
        return ""


def windows_location_allowed() -> Dict[str, Any]:
    """讀 Windows 位置隱私設定（不解析語系文字，只看登錄值 Allow/Deny）。"""
    import winreg
    machine = _consent_value(winreg.HKEY_LOCAL_MACHINE, _CONSENT_KEY)
    user = _consent_value(winreg.HKEY_CURRENT_USER, _CONSENT_KEY)
    desktop = _consent_value(winreg.HKEY_CURRENT_USER, _CONSENT_KEY + r"\NonPackaged")
    if machine.lower() == "deny":
        return {"ok": False, "reason": "這台電腦的定位服務已關閉（設定 → 隱私權與安全性 → 位置 → 定位服務）"}
    if user.lower() == "deny":
        return {"ok": False, "reason": "這個 Windows 帳號沒有開啟位置存取（設定 → 隱私權與安全性 → 位置）"}
    if desktop.lower() == "deny":
        return {"ok": False, "reason": "Windows 沒有允許桌面應用程式存取位置（設定 → 隱私權與安全性 → 位置 → 讓桌面應用程式存取您的位置）"}
    return {"ok": True}


_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Device
$w = New-Object System.Device.Location.GeoCoordinateWatcher([System.Device.Location.GeoPositionAccuracy]::High)
$ok = $w.TryStart($false, [TimeSpan]::FromSeconds(__T__))
$deadline = (Get-Date).AddSeconds(__T__)
while (($w.Status -ne 'Ready' -or $w.Position.Location.IsUnknown) -and (Get-Date) -lt $deadline -and $w.Permission -ne 'Denied') {
  Start-Sleep -Milliseconds 300
}
$loc = $w.Position.Location
$o = [ordered]@{ started = $ok; status = [string]$w.Status; permission = [string]$w.Permission;
  unknown = $loc.IsUnknown; lat = $loc.Latitude; lon = $loc.Longitude; acc = $loc.HorizontalAccuracy;
  time = [string]$w.Position.Timestamp }
$w.Stop()
$o | ConvertTo-Json -Compress
"""


def _read_position(timeout: int) -> Dict[str, Any]:
    script = _PS.replace("__T__", str(int(timeout)))
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    cp = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                        capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=timeout + 20, creationflags=flags)
    out = (cp.stdout or "").strip().splitlines()
    if not out:
        return {"error": (cp.stderr or "定位程式沒有回應").strip()[:300]}
    return json.loads(out[-1])


def get_current_location(timeout_seconds: int = 15) -> Dict[str, Any]:
    timeout = max(3, min(int(timeout_seconds or 15), 60))
    gate = windows_location_allowed()
    if not gate["ok"]:
        return {"ok": False, "location_off": True, "reason": gate["reason"],
                "message": "請直接問使用者現在在哪裡（城市、地址或地標），或請他開啟 Windows 定位後再試；不要用其他方式猜位置。"}
    try:
        r = _read_position(timeout)
    except Exception as e:
        return {"ok": False, "error": f"無法讀取定位：{e}", "message": "請直接問使用者現在在哪裡。"}
    if r.get("error"):
        return {"ok": False, "error": r["error"], "message": "請直接問使用者現在在哪裡。"}
    if str(r.get("permission", "")).lower() == "denied":
        return {"ok": False, "location_off": True, "reason": "Windows 拒絕了位置存取",
                "message": "請直接問使用者現在在哪裡，或請他到「設定 → 隱私權與安全性 → 位置」開啟。"}
    if r.get("unknown") or r.get("lat") in (None, "NaN"):
        return {"ok": False, "reason": f"{timeout} 秒內沒有取得定位（狀態：{r.get('status')}）",
                "message": "請直接問使用者現在在哪裡（城市、地址或地標）。"}
    lat, lon = round(float(r["lat"]), 5), round(float(r["lon"]), 5)
    acc = r.get("acc")
    try:
        acc = int(float(acc))
    except (TypeError, ValueError):
        acc = None
    res = {"ok": True, "latitude": lat, "longitude": lon, "accuracy_m": acc,
           "maps_url": f"https://www.google.com/maps/@{lat},{lon},16z",
           "search_nearby_hint": f"找附近的店：https://www.google.com/maps/search/<關鍵字>/@{lat},{lon},15z",
           "source": "Windows 定位服務"}
    if acc and acc > 2000:
        res["note"] = f"誤差約 {acc} 公尺（可能只靠網路推算），只能當作大概的區域；需要精確時請跟使用者確認。"
    return res


def run_tool(name: str, args: Dict[str, Any]) -> str:
    if name == "get_current_location":
        return json.dumps(get_current_location((args or {}).get("timeout_seconds") or 15), ensure_ascii=False)
    return json.dumps({"ok": False, "error": f"未知工具：{name}"}, ensure_ascii=False)
