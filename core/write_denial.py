# -*- coding: utf-8 -*-
"""
使用者拒絕「建立／改寫檔案」之後，這一輪不能換個方式把同一個檔案寫出來
（例如改開記事本打字再另存新檔、用指令重新導向、在存檔對話框打那個路徑）。

做法（不寫死任何軟體）：
- 記下被拒絕的檔案路徑（從那個工具的參數找出路徑）
- 之後同一輪的任何工具，參數裡出現那個路徑或檔名 → 擋下
- 同一輪也不能按存檔快捷鍵（Ctrl+S、Ctrl+Shift+S、F12）或觸發名稱是存檔的按鈕
只限這一輪：使用者下一句話若改口同意，AI 可以重新請求批准。
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional

# 會新增或改寫檔案、而且會先請使用者批准的工具
WRITE_TOOLS = frozenset({"write_text_file", "office_write_section", "edit_word_document", "apply_file_organization", "manage_files"})

_SAVE_KEYS = re.compile(r"^(ctrl|control)\s*\+\s*(shift\s*\+\s*)?s$|^f12$", re.I)
_SAVE_NAMES = re.compile(r"^(儲存|存檔|另存|另存新檔|保存|save|save as|save as…|save as\.\.\.)$", re.I)
_KEY_TOOLS = frozenset({"computer_key", "ghost_key"})
_BUTTON_TOOLS = frozenset({"ui_invoke", "ui_click", "ghost_click", "use_app_feature"})


def _was_denied(out: str) -> bool:
    try:
        data = json.loads(out)
    except Exception:
        return "使用者拒絕" in (out or "") or "已自動拒絕" in (out or "")
    return isinstance(data, dict) and bool(data.get("blocked_by_security") or data.get("rejected")) \
        and not data.get("ok")


def note_result(turn_state: Optional[Dict[str, Any]], tool: str, args: Dict[str, Any], out: str,
                paths: List[str]) -> None:
    """寫檔工具被使用者拒絕時，把它要寫的路徑記到這一輪。"""
    if turn_state is None or tool not in WRITE_TOOLS or not _was_denied(out):
        return
    denied = turn_state.setdefault("denied_writes", [])
    # 被拒絕的檔案通常還不存在：直接拿參數裡的路徑欄位
    own = [str(v) for k, v in (args or {}).items()
           if isinstance(v, str) and k.lower() in ("path", "file", "file_path", "target", "dest", "destination", "output")]
    paths = own + list(paths or [])
    for p in paths:
        p = str(p or "").strip()
        if p and p not in denied:
            denied.append(p)
    if not paths:
        denied.append("*")   # 找不到路徑也要記：這一輪不准再用存檔動作


def _norm(s: str) -> str:
    return str(s or "").replace("/", "\\").lower()


def block_reason(turn_state: Optional[Dict[str, Any]], tool: str, args: Dict[str, Any]) -> Optional[str]:
    """這一輪有被拒絕的寫檔時，判斷這一步是不是在繞路寫出它；是就回傳擋下的 JSON。"""
    denied = (turn_state or {}).get("denied_writes") or []
    if not denied or tool in WRITE_TOOLS:   # 寫檔工具本身會重新請求批准，不在這裡擋
        return None
    blob = _norm(json.dumps(args or {}, ensure_ascii=False).replace("\\\\", "\\"))
    hit = None
    for p in denied:
        if p == "*":
            continue
        full, base = _norm(p), _norm(os.path.basename(p))
        if full and full in blob:
            hit = p
            break
        if base and len(base) >= 3 and re.search(r"(?<![\w.])" + re.escape(base) + r"(?![\w])", blob):
            hit = p
            break
    if hit is None and tool in _KEY_TOOLS:
        keys = str((args or {}).get("keys") or (args or {}).get("key") or "").strip()
        if _SAVE_KEYS.match(keys.replace(" ", "")):
            hit = "（存檔快捷鍵）"
    if hit is None and tool in _BUTTON_TOOLS:
        name = str((args or {}).get("element_id") or (args or {}).get("name") or (args or {}).get("feature") or "")
        if _SAVE_NAMES.match(name.strip().split("›")[-1].strip()):
            hit = "（存檔按鈕）"
    if hit is None:
        return None
    return json.dumps({
        "ok": False, "blocked_by_security": True, "blocked_by_user_denial": True,
        "message": (f"使用者剛才拒絕了建立／改寫檔案 {hit}。這一輪不能改用其他軟體、鍵盤、存檔按鈕或指令把它寫出來。"
                    "請直接告訴使用者檔案沒有建立，需要的話請使用者同意後再做。"),
    }, ensure_ascii=False)
