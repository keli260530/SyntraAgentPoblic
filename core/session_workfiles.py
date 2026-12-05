# -*- coding: utf-8 -*-
"""
對話中「正在處理的檔案」：讓同一個對話能連貫地編輯同一份檔案。

- 不針對任何工具寫死：每一步工具執行後，從它的參數與輸出裡找出「真實存在的檔案路徑」，
  並比對執行前後的修改時間，判斷是建立／修改還是只是讀取／開啟。
- 每個對話一份清單，存在使用者資料夾（文件\\Syntra\\data\\session_files），跟聊天紀錄檔分開——聊天紀錄完全不動；
  重開舊對話、重啟程式、換模型（雲端或本機）都接得上。
- 每一輪把清單與最近檔案的目前內容交給模型，並提醒它：使用者接下來的修改要求、意見或評價，
  很可能就是針對這些檔案（特別是最近那一個），要在原檔上接著改，而不是重新產生一份新的。
- 回覆裡的檔案按鈕也從這裡取得「這一輪建立／修改了哪些檔案」。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

_LOCK = threading.Lock()
_MAX_FILES = 30
# 絕對路徑（C:\...\檔名.副檔名 或 \\server\share\...）；也接受 JSON 跳脫過的反斜線
_WIN_PATH_RE = re.compile(r"(?:[A-Za-z]:|\\\\[^\\/\s]+)(?:[\\/]{1,2}[^\\/:*?\"<>|\r\n]+)+\.[A-Za-z0-9]{1,8}")
_TYPE_NAMES = {".docx": "Word 文件", ".doc": "Word 文件", ".xlsx": "Excel 試算表", ".xls": "Excel 試算表",
               ".csv": "CSV 表格", ".pptx": "PowerPoint 簡報", ".ppt": "PowerPoint 簡報", ".pdf": "PDF",
               ".txt": "文字檔", ".md": "Markdown", ".py": "Python 程式", ".js": "JavaScript 程式",
               ".html": "網頁", ".json": "JSON", ".png": "圖片", ".jpg": "圖片", ".jpeg": "圖片"}


def type_name(path: str) -> str:
    ext = Path(path).suffix.lower()
    return _TYPE_NAMES.get(ext, (ext[1:].upper() + " 檔") if ext else "檔案")


def _store(session_id: str, data_dir: Optional[Path] = None) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_\-]+", "_", session_id or "default")[:80]
    if data_dir is not None:
        return Path(data_dir) / f"{safe}.json"
    from core import runtime_paths as _rp
    return _rp.writable_data_dir("session_files") / f"{safe}.json"


def load(session_id: str, data_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    p = _store(session_id, data_dir)
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
        return d if isinstance(d, list) else []
    except Exception:
        return []


def _excluded(path: Path) -> bool:
    """Syntra 自己的程式／資料、系統資料夾、暫存資料夾裡的檔案不算「使用者在處理的檔案」。"""
    try:
        from core import runtime_paths as _rp
        low = str(path).lower()
        if any(low.startswith(p) for p in _rp.system_protected_prefixes(include_program_data=True)):
            return True
        for base in (_rp.runtime_base_dir(), _rp.user_data_root(), Path(os.environ.get("TEMP") or "_none_")):
            try:
                path.relative_to(Path(base).resolve())
                return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _strings(obj: Any) -> Iterable[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _strings(v)


def find_paths(args: Any, output: str = "") -> List[str]:
    """從工具參數與輸出裡找出真實存在的檔案（參數裡的 %USERPROFILE%、~ 會先展開）。"""
    cands: List[str] = []
    try:
        from core import runtime_paths as _rp
        expand = _rp.expand_path
    except Exception:
        expand = os.path.expandvars
    for s in _strings(args):
        s = s.strip().strip('"')
        if 3 < len(s) < 400 and ("\\" in s or "/" in s or s.startswith("~") or "%" in s):
            cands.append(expand(s))
        cands += _WIN_PATH_RE.findall(s)
    text = (output or "").replace("\\\\", "\\")
    cands += _WIN_PATH_RE.findall(text)
    out: List[str] = []
    for c in cands:
        try:
            p = Path(c.strip().rstrip(".,;)」』")).resolve()
            if p.is_file() and not _excluded(p) and str(p) not in out:
                out.append(str(p))
        except Exception:
            continue
    return out[:10]


def mtimes(paths: Iterable[str]) -> Dict[str, float]:
    out = {}
    for p in paths:
        try:
            out[p] = os.path.getmtime(p)
        except Exception:
            pass
    return out


def classify(paths: List[str], before: Dict[str, float], started: float) -> List[Dict[str, str]]:
    """執行前後修改時間有變（或是在這一步之間新出現的）→ 建立／修改；否則是讀取／開啟。"""
    res = []
    for p in paths:
        try:
            m = os.path.getmtime(p)
        except Exception:
            continue
        changed = (p in before and m > before[p]) or (p not in before and m >= started - 1)
        res.append({"path": p, "action": "建立／修改" if changed else "讀取／開啟"})
    return res


def record(session_id: str, touched: List[Dict[str, str]], tool: str, data_dir: Optional[Path] = None) -> None:
    if not session_id or not touched:
        return
    with _LOCK:
        rows = [r for r in load(session_id, data_dir) if r.get("path") not in {t["path"] for t in touched}]
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        prev = {r["path"]: r for r in load(session_id, data_dir)}
        for t in touched:
            old = prev.get(t["path"]) or {}
            # 曾經被建立／修改過的檔案，後來只是被讀取也保留「修改過」的紀錄
            action = t["action"] if t["action"] == "建立／修改" else (old.get("action") or t["action"])
            rows.append({"path": t["path"], "action": action, "tool": tool, "at": now,
                         "edits": int(old.get("edits") or 0) + (1 if t["action"] == "建立／修改" else 0)})
        p = _store(session_id, data_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(rows[-_MAX_FILES:], ensure_ascii=False, indent=1), encoding="utf-8")


def render_context(session_id: str, data_dir: Optional[Path] = None, preview_files: int = 2) -> str:
    rows = [r for r in reversed(load(session_id, data_dir)) if os.path.isfile(r.get("path", ""))][:6]
    if not rows:
        return ""
    try:
        from core.smart_file_organizer import mask_sensitive, read_snippet
    except Exception:
        read_snippet, mask_sensitive = (lambda p, n=0: ""), (lambda s: s)
    lines = ["【這段對話正在處理的檔案】（最近的在最上面）"]
    for i, r in enumerate(rows, 1):
        p = r["path"]
        try:
            mt = time.strftime("%m-%d %H:%M", time.localtime(os.path.getmtime(p)))
        except Exception:
            mt = "?"
        edits = f"，這段對話改過 {r['edits']} 次" if r.get("edits") else ""
        lines.append(f"{i}. {p}（{type_name(p)}，{r.get('action', '')}，最後修改 {mt}{edits}）")
        if i <= preview_files:
            snip = mask_sensitive(read_snippet(Path(p), 600))
            if snip:
                lines.append(f"   目前內容開頭：{snip}")
    lines.append("使用者接下來的修改要求、意見或評價（例如「字太小」「不錯」「再加一段」），很可能就是針對上面的檔案，"
                 "特別是最近那一個。要修改時先讀目前內容，在原檔上接著改並保留使用者沒要求改的部分；"
                 "不確定指的是哪個檔案時再問。除非使用者要求，不要另外產生一份新檔。")
    return "\n".join(lines)


def files_for_reply(tool_steps: List[Dict[str, Any]]) -> List[str]:
    """這一輪建立／修改（或替使用者開啟）的檔案，給回覆畫面做成可點的按鈕。"""
    out: List[str] = []
    for st in tool_steps or []:
        for t in st.get("files") or []:
            if t.get("action") == "建立／修改" or st.get("tool") in ("open_file_in_app", "launch_application"):
                if t["path"] not in out and os.path.isfile(t["path"]):
                    out.append(t["path"])
    return out[:8]
