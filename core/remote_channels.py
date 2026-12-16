# -*- coding: utf-8 -*-
"""
傳訊息／檔案到使用者手機（Discord、Telegram，哪個有設定就用哪個，都有就都送）。

- 各 bot 建立時自己 register 進來；AI 用 `send_to_phone` 工具，不用管使用者用哪一個。
- 檔案只能傳使用者自己的檔案：路徑必須存在、25MB 以內；不傳 Syntra 的設定檔、金鑰類檔案。
- 文字一律先做金鑰脫敏（各 bot 送出前也會再做一次）。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List

MAX_FILE = 24 * 1024 * 1024
_BRIDGES: Dict[str, Any] = {}
_SECRET_FILE_RE = re.compile(r"(^|[\\/])(\.env|settings\.json|credentials?\.json|.*\.(pem|key|pfx|p12|kdbx))$|"
                             r"\.citadel_vault|credential_vault", re.I)

TOOL_SPECS = [{
    "name": "send_to_phone",
    "description": ("把訊息或做好的檔案（簡報、Word、Excel、PDF、語音檔、圖片…）傳到使用者手機上的 Discord／Telegram／LINE"
                    "（使用者有設定哪個就用哪個）。適合：使用者不在電腦前（從 Discord／Telegram／LINE 下指令）、"
                    "或說「做好傳到我手機」「提醒我」。檔案最多 5 個、每個 25MB 以內；LINE 只能收文字（檔案會告訴他在電腦哪裡）。"),
    "parameters": {"type": "object", "properties": {
        "message": {"type": "string", "description": "要傳的文字"},
        "files": {"type": "array", "items": {"type": "string"}, "description": "要傳的檔案完整路徑（選填）"}},
        "required": ["message"]},
}]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}


def register(name: str, bridge: Any) -> None:
    _BRIDGES[name] = bridge


def available() -> List[str]:
    out = []
    for name, b in _BRIDGES.items():
        try:
            if b.enabled():
                out.append(name)
        except Exception:
            continue
    return out


_PROGRAM_DATA = Path(__file__).resolve().parent.parent / "data"


def _blocked_reason(p: Path) -> str:
    """不能傳出電腦的檔案：金鑰／密碼類檔案，以及 Syntra 程式資料夾裡的 data（對話紀錄、稽核紀錄、資料庫、權杖）。"""
    if _SECRET_FILE_RE.search(str(p)):
        return "設定檔／金鑰檔不能傳出去"
    try:
        rp = p.resolve()
    except Exception:
        rp = p
    try:
        from core.security_guard import sensitive_path_reason
        if sensitive_path_reason(rp.name.lower(), [x.lower() for x in rp.parts]):
            return "密碼、金鑰或登入資料不能傳出去"
    except Exception:
        pass
    try:
        if rp.is_relative_to(_PROGRAM_DATA.resolve()):
            return "Syntra 內部資料（對話紀錄、設定、權杖）不能傳出去"
    except Exception:
        pass
    return ""


def check_files(files: List[str]) -> tuple:
    ok, bad = [], []
    for f in (files or [])[:5]:
        p = Path(str(f)).expanduser()
        if not p.is_file():
            bad.append(f"{f}（找不到檔案）")
        elif _blocked_reason(p):
            bad.append(f"{p.name}（{_blocked_reason(p)}）")
        elif p.stat().st_size > MAX_FILE:
            bad.append(f"{p.name}（超過 25MB）")
        else:
            ok.append(str(p))
    return ok, bad


async def send(message: str, files: List[str] = None) -> Dict[str, Any]:
    chans = available()
    if not chans:
        return {"ok": False, "error": ("還沒有設定 Discord、Telegram 或 LINE，沒辦法傳到手機。"
                                       "請使用者到 Syntra 設定 → 遠端（Discord／Telegram／LINE）填好並啟用。")}
    good, bad = check_files(files or [])
    sent, failed = [], []
    for name in chans:
        b = _BRIDGES[name]
        try:
            ok = await b.send_file_batch(message, good) if hasattr(b, "send_file_batch") else \
                await b.send_notification(content=message, files=good)
        except Exception as e:
            ok = False
            failed.append(f"{name}：{type(e).__name__}")
            continue
        (sent if ok else failed).append(name)
    res: Dict[str, Any] = {"ok": bool(sent), "sent_to": sent, "files": [Path(f).name for f in good]}
    if failed:
        res["failed"] = failed
    no_files = [n for n in sent if getattr(_BRIDGES[n], "files_supported", True) is False]
    if good and no_files and len(no_files) == len(sent):
        res["note"] = (f"{'、'.join(no_files)} 不能傳一般檔案：只送了文字和檔案在電腦上的位置。"
                       "請照實告訴使用者檔案沒有傳到手機，要拿檔案可以改設定 Discord 或 Telegram。")
    if bad:
        res["skipped_files"] = bad
    return res


async def run_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    files = args.get("files") or []
    if isinstance(files, str):
        files = [files]
    return await send(str(args.get("message") or ""), [str(f) for f in files])
