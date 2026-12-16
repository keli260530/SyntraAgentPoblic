"""審查員專用的沙箱檢查工具 team_verify_code：在隔離沙箱裡跑一小段 Python 驗證成品，不需要使用者批准。

為什麼需要：auto 模式下 `python -c`、建立暫時的檢查檔都要使用者批准，審查員沒辦法自己設計輸入實測，
只能重跑既有測試，於是「測試過了但不符合規格」的錯（例如 caesar 把 é 當英文字母位移）會漏掉。

安全邊界（放寬的只有「審查員跑檢查程式不用問」這一件事）：
- 只有正在審查的成員能用。
- 程式在 Windows AppContainer 沙箱裡執行：不能連網、讀不到使用者的文件／AppData／金鑰，
  只能讀寫這次的沙箱暫存資料夾；Job Object 限制記憶體、行程數與時間。
- 任務檔案是「複製」進沙箱，原檔改不到；只複製文字類的程式／資料檔，略過 .env、金鑰、憑證等。
- 沙箱要能「讀」Python 本身：第一次使用時授權沙箱身分唯讀 Python 安裝資料夾，
  記在 read_grants.txt，卸載時移除。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_TIMEOUT = 30
MAX_TIMEOUT = 60
MAX_CODE_CHARS = 20000
MAX_FILES = 200
MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 8_000_000
MAX_OUTPUT_CHARS = 6000

COPY_EXT = (".py", ".pyi", ".json", ".txt", ".csv", ".tsv", ".md", ".toml", ".cfg", ".ini", ".yaml", ".yml",
            ".xml", ".html", ".css", ".js", ".mjs", ".ts", ".sql")
_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "env", ".mypy_cache", ".pytest_cache",
              ".idea", ".vscode", "dist", "build"}
_SECRET_NAME = re.compile(r"^\.env|secret|credential|passw|\.svault$|\.pem$|\.key$|\.pfx$|\.p12$",
                          re.I)
CHECK_SCRIPT = "_syntra_check.py"

TOOL_SPEC: Dict[str, Any] = {
    "name": "team_verify_code",
    "description": (
        "（審查員用，不需要批准）在隔離沙箱裡執行一小段 Python 來驗證成品。系統會把這次任務改過的檔案"
        "（和同資料夾的程式／資料檔）『複製』進沙箱，改不到原檔；沙箱不能連網、讀不到電腦上的其他資料。"
        "用它針對每一條規格自己設計輸入實際執行，例如 `from strings_mod import caesar; print(repr(caesar('café 中文 Zz', 1)))`，"
        "把「輸入 → 實際輸出 → 規格要求」寫進審查結果。只能在審查期間使用。"),
    "parameters": {"type": "object", "properties": {
        "code": {"type": "string", "description": "要執行的 Python 程式碼（工作目錄就是複製進來的任務資料夾，可以直接 import 任務的模組）"},
        "files": {"type": "array", "items": {"type": "string"},
                  "description": "（選填）要額外複製進沙箱的檔案路徑；只限這次任務的資料夾裡的程式／資料檔"},
        "timeout": {"type": "integer", "description": f"秒數上限，預設 {DEFAULT_TIMEOUT}，最多 {MAX_TIMEOUT}"}},
        "required": ["code"]},
}


def _grants_file() -> Path:
    from . import runtime_paths as _rp
    return _rp.local_appdata_dir() / "Syntra_Runtime" / "sandbox" / "read_grants.txt"


def _record_grant(sid_str: str, path: str) -> None:
    """記下授權過的資料夾（第一行 SID，之後每行一個路徑），卸載程式照這份清單移除授權。"""
    f = _grants_file()
    try:
        lines = f.read_text(encoding="utf-8").splitlines() if f.exists() else []
    except Exception:
        lines = []
    if not lines or lines[0].strip() != sid_str:
        lines = [sid_str] + [ln for ln in lines[1:] if ln.strip()]
    if any(os.path.normcase(ln.strip()) == os.path.normcase(path) for ln in lines[1:]):
        return
    lines.append(path)
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        pass


def find_python() -> Tuple[Optional[Path], Optional[Path]]:
    """回傳 (python.exe, Python 安裝資料夾)。打包版沒有自己的 Python 時，用這台電腦 PATH 上的 Python。"""
    if not getattr(sys, "frozen", False):
        base = Path(sys.base_prefix)
        exe = base / "python.exe"
        if exe.is_file():
            return exe, base
    for cand in ("python", "py"):
        w = shutil.which(cand)
        if not w or "windowsapps" in w.lower():      # Microsoft Store 的 Python 是套件程式，沙箱裡跑不起來
            continue
        try:
            r = subprocess.run([w, "-c", "import sys;print(sys.base_prefix)"], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=20,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            base = Path((r.stdout or "").strip())
        except Exception:
            continue
        exe = base / "python.exe"
        if exe.is_file():
            return exe, base
    return None, None


def _task_roots(team: Any, aid: str) -> List[Path]:
    """這次審查的任務資料夾：組長那邊從審查開始前後改過的檔案所在的資料夾。"""
    from . import team_review as _tr
    lead = _tr._reviewing.get(aid)
    st = _tr._state.get(lead or "") or {}
    since = float(st.get("since") or 0) - 1800
    roots: List[Path] = []
    for e in list(getattr(team, "_edit_journal", []) or []):
        if float(e.get("epoch") or 0) < since:
            continue
        p = str(e.get("path") or "")
        if not p:
            continue
        try:
            d = Path(p).resolve().parent
        except Exception:
            continue
        if d not in roots:
            roots.append(d)
    return roots


def _too_broad(d: Path) -> bool:
    """磁碟根目錄、使用者家目錄、桌面／文件／下載這種大資料夾不整個複製。"""
    try:
        d = d.resolve()
    except Exception:
        return True
    if len(d.parts) <= 2:
        return True
    home = Path.home().resolve()
    broad = {home} | {home / n for n in ("Desktop", "Documents", "Downloads", "OneDrive")}
    return d in broad


def _copyable(p: Path) -> bool:
    return (p.suffix.lower() in COPY_EXT and not _SECRET_NAME.search(p.name)
            and p.is_file() and p.stat().st_size <= MAX_FILE_BYTES)


def collect_files(roots: List[Path], extra: List[str]) -> Tuple[Dict[str, bytes], List[str]]:
    """把任務資料夾裡的程式／資料檔讀出來（相對路徑 → 內容）。回傳 (檔案, 略過的說明)。"""
    files: Dict[str, bytes] = {}
    notes: List[str] = []
    total = 0
    root = None
    if roots:
        try:
            root = Path(os.path.commonpath([str(r) for r in roots]))
        except ValueError:                      # 不同磁碟
            root = roots[0]
        if _too_broad(root):
            root = None

    def add(p: Path, rel: str) -> None:
        nonlocal total
        if len(files) >= MAX_FILES or rel in files:
            return
        try:
            if not _copyable(p):
                return
            data = p.read_bytes()
        except Exception:
            return
        if total + len(data) > MAX_TOTAL_BYTES:
            return
        files[rel] = data
        total += len(data)

    if root is not None:
        for dirpath, dirnames, filenames in os.walk(root):
            depth = len(Path(dirpath).relative_to(root).parts)
            dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".") and depth < 2]
            for fn in filenames:
                p = Path(dirpath) / fn
                add(p, p.relative_to(root).as_posix())
    else:
        for r in roots:                         # 太大的資料夾：只複製改過的那幾個資料夾最上層的檔案
            if _too_broad(r):
                continue
            for p in sorted(r.iterdir()) if r.is_dir() else []:
                add(p, p.name)
    allowed = [root] if root is not None else [r for r in roots if not _too_broad(r)]
    for raw in extra or []:
        try:
            p = Path(str(raw)).resolve()
        except Exception:
            continue
        base = next((a for a in allowed if a in p.parents), None)
        if base is None:
            notes.append(f"略過 {raw}：不在這次任務的資料夾裡")
            continue
        if not _copyable(p):
            notes.append(f"略過 {raw}：不是可複製的程式／資料檔")
            continue
        add(p, p.relative_to(base).as_posix())
    return files, notes


def is_reviewer(aid: str) -> bool:
    from . import team_review as _tr
    return bool(aid) and aid in _tr._reviewing


async def run(team: Any, aid: str, args: Dict[str, Any]) -> Dict[str, Any]:
    if not is_reviewer(aid):
        return {"ok": False, "error": "team_verify_code 只給正在審查成品的審查員使用；"
                                      "你現在不是審查員，要執行程式請用一般的指令工具。"}
    code = str(args.get("code") or "")
    if not code.strip():
        return {"ok": False, "error": "請提供要執行的 Python 程式碼（code）"}
    if len(code) > MAX_CODE_CHARS:
        return {"ok": False, "error": f"程式碼太長（上限 {MAX_CODE_CHARS} 字），請只寫驗證需要的部分"}
    try:
        timeout = int(args.get("timeout") or DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    timeout = max(5, min(MAX_TIMEOUT, timeout))
    if sys.platform != "win32":
        return {"ok": False, "error": "沙箱檢查只支援 Windows"}
    exe, base = find_python()
    if exe is None:
        return {"ok": False, "error": "這台電腦找不到可用的 Python，沒辦法在沙箱裡執行檢查"}

    import asyncio
    from . import appcontainer_launch as _ac
    try:
        _, sid_str = _ac._container_sid()
    except Exception as e:
        return {"ok": False, "error": f"無法建立沙箱隔離身分（{e}），為了安全沒有執行"}
    granted = await asyncio.to_thread(_ac.grant_read, str(base), sid_str)
    if granted:
        _record_grant(sid_str, str(base))

    extra = args.get("files") or []
    if isinstance(extra, str):
        extra = [extra]
    files, notes = await asyncio.to_thread(collect_files, _task_roots(team, aid), list(extra))
    files[CHECK_SCRIPT] = code.encode("utf-8")
    exe_q = str(exe).replace("'", "''")
    command = f"& '{exe_q}' -E -s -B -X utf8 {CHECK_SCRIPT}; exit $LASTEXITCODE"

    from .sandbox_executor import SandboxExecutor
    res = await SandboxExecutor().execute_in_sandbox(command, timeout=float(timeout), allow_network=False,
                                                     extra_files=files)
    output = str(res.get("output") or "")
    if len(output) > MAX_OUTPUT_CHARS:
        output = output[:MAX_OUTPUT_CHARS] + "\n…（輸出太長，已截斷）"
    isolated = res.get("isolation") == "appcontainer"
    out: Dict[str, Any] = {
        "ok": bool(res.get("ok")),
        "exit_code": res.get("exit_code"),
        "output": output,
        "ran": isolated and res.get("exit_code") not in (-2, -3),
        "copied_files": sorted(k for k in files if k != CHECK_SCRIPT)[:50],
        "sandbox": "AppContainer（不能連網、改不到原檔）" if isolated else "沒有建立隔離，未執行",
    }
    if not granted:
        out["note"] = "沙箱可能讀不到 Python 安裝資料夾；如果看到「Access is denied」，就無法在沙箱裡執行檢查。"
    if notes:
        out["skipped"] = notes
    return out
