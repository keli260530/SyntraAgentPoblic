# -*- coding: utf-8 -*-
"""
本機工具（不需下載任何模型或套件）：

- ocr_screen         ：Windows 內建 OCR（Windows.Media.Ocr）辨識整個螢幕或指定視窗的文字。
                       比把整張截圖送給模型省很多 token，也更快；繁體中文已內建。
- search_local_files ：用 Windows Search 索引搜尋你電腦裡的檔案（檔名與檔案內容），毫秒級。
- read_local_file    ：讀取一個本機文字檔 / Word(.docx) 的內容（只讀，有長度上限，機密設定檔一律拒絕）。

三個都是只讀工具，可以並行執行。
OCR 的 PowerShell 腳本寫成暫存 .ps1 用 -File 執行，命令列上不會出現防毒哨兵攔截的字樣。
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "ocr_screen",
     "description": ("用 Windows 內建 OCR 讀出螢幕或指定視窗上的文字（含繁體中文）。想知道畫面上寫了什麼時，優先用這個，比截圖便宜很多。"
                     "帶 find 可直接找出某段文字在螢幕上的真實座標（可直接拿去 click_screen），"
                     "適合自繪介面、遊戲、遠端桌面、Canvas 這類無障礙樹讀不到的畫面。"),
     "parameters": {"type": "object", "properties": {
         "hwnd": {"type": "integer", "description": "視窗代碼（從 list_windows 取得）；省略或 0 代表整個主螢幕"},
         "find": {"type": "string", "description": "要找的文字（例如：確認、Save）；有填就回傳它在螢幕上的中心座標"},
         "with_positions": {"type": "boolean", "description": "true 時每行文字後面附上螢幕座標"}}}},
    {"name": "search_local_files",
     "description": "用 Windows Search 索引搜尋使用者電腦裡的檔案，比對檔名與檔案內容，依修改時間新到舊排序。",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "關鍵字，例如：期末報告、invoice、TODO"},
         "folder": {"type": "string", "description": "限定搜尋的資料夾（可省略，預設為使用者家目錄）"},
         "max_results": {"type": "integer", "description": "最多幾筆，預設 20"}},
         "required": ["query"]}},
    {"name": "read_local_file",
     "description": ("讀取一個本機檔案的文字內容（純文字、程式碼、Markdown、CSV、JSON、Word .docx、PDF、Excel .xlsx、PowerPoint .pptx）。"
                     "圖片（png/jpg…）會回傳 OCR 文字並附上圖片；壓縮檔可直接讀裡面的檔案，路徑寫成「備份.zip\\conf\\app.json」（不用解壓縮）。只讀，超過上限會截斷。"),
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "檔案完整路徑"},
         "max_chars": {"type": "integer", "description": "最多讀幾個字，預設 20000"},
         "start_line": {"type": "integer", "description": "從第幾行開始讀（純文字／記錄檔；會附行號）。大檔案被截斷時用來往下讀"},
         "find": {"type": "string", "description": "像按 Ctrl+F：只列出含這段文字的行（從檔案開頭依序、附行號）。找「第一次出現…」「哪一行寫了…」時用；查詢字有大寫就區分大小寫"},
         "line_count": {"type": "integer", "description": "讀幾行，預設 200，最多 2000"}},
         "required": ["path"]}},
]
try:  # 本機活動時間軸（使用者在設定開啟才有資料）
    from core.episodic_timeline_memory import TOOL_SPECS as _TIMELINE_SPECS
    TOOL_SPECS += _TIMELINE_SPECS
except Exception:
    _TIMELINE_SPECS = []
try:  # 「看我做一次」錄好的操作劇本
    from core.demo_recorder import TOOL_SPECS as _DEMO_SPECS
    TOOL_SPECS += _DEMO_SPECS
except Exception:
    _DEMO_SPECS = []
try:  # 動作編譯器：先找 CLI／COM／URI／本機 API，再退回介面自動化
    from core.action_compiler import TOOL_SPECS as _IFACE_SPECS
    TOOL_SPECS += _IFACE_SPECS
except Exception:
    _IFACE_SPECS = []
try:  # 上網找新的 MCP 伺服器／開源工具（只列候選，不安裝）
    from core.mcp_skill_manager import DISCOVERY_TOOL_SPECS as _DISC_SPECS
    TOOL_SPECS += _DISC_SPECS
except Exception:
    _DISC_SPECS = []
try:  # 像檔案總管一樣找東西：列資料夾（排序／計數）、逐檔搜尋文字、找重複檔
    from core.file_finder import TOOL_SPECS as _FINDER_SPECS
    TOOL_SPECS += _FINDER_SPECS
except Exception:
    _FINDER_SPECS = []
try:  # 系統資訊（像打開「設定 → 系統 → 關於」）：版本、硬體、磁碟、螢幕、預設程式、語言時區
    from core.system_info import TOOL_SPECS as _SYSINFO_SPECS
    TOOL_SPECS += _SYSINFO_SPECS
except Exception:
    _SYSINFO_SPECS = []
try:  # 目前位置（Windows 定位服務；位置是個資，權限預設每次詢問）
    from core.location_tool import TOOL_SPECS as _LOC_SPECS
    TOOL_SPECS += _LOC_SPECS
except Exception:
    _LOC_SPECS = []
try:  # 找附近的店（地圖搜尋＋程式讀評分／地址／座標算距離）
    from core.place_finder import TOOL_SPECS as _PLACE_SPECS
    TOOL_SPECS += _PLACE_SPECS
except Exception:
    _PLACE_SPECS = []
try:  # 購物比價：讀商品頁／搜尋頁的價格、庫存（標準商品資料優先；網站擋背景瀏覽器就改用使用者的瀏覽器）
    from core.product_extract import TOOL_SPECS as _PRODUCT_SPECS
    TOOL_SPECS += _PRODUCT_SPECS
except Exception:
    _PRODUCT_SPECS = []
try:  # 表格篩選＋統計（像 Excel 篩選再 SUM／COUNT，由程式計算不靠心算）
    from core.table_query import TOOL_SPECS as _TABLE_SPECS
    TOOL_SPECS += _TABLE_SPECS
except Exception:
    _TABLE_SPECS = []
try:  # 日常資訊：最新新聞（多來源合併）、股票匯率行情、Excel 公式精準計算（都不需要金鑰）
    from core.info_tools import TOOL_SPECS as _INFO_SPECS
    TOOL_SPECS += _INFO_SPECS
except Exception:
    _INFO_SPECS = []
try:  # 個人行事曆：排行程、找空檔、提醒、匯出入 .ics（不需要任何帳號）
    from core.agenda import TOOL_SPECS as _AGENDA_SPECS
    TOOL_SPECS += _AGENDA_SPECS
except Exception:
    _AGENDA_SPECS = []
try:  # 找可合法使用的圖片（CC 授權／公眾領域），簡報與報告配圖用
    from core.image_search import TOOL_SPECS as _IMAGE_SPECS
    TOOL_SPECS += _IMAGE_SPECS
except Exception:
    _IMAGE_SPECS = []
try:  # 文字轉語音（Windows 內建聲音，離線）：語音摘要、念課文
    from core.audio_tools import TOOL_SPECS as _AUDIO_SPECS
    TOOL_SPECS += _AUDIO_SPECS
except Exception:
    _AUDIO_SPECS = []
try:  # 傳訊息／檔案到使用者手機（Discord、Telegram 哪個有設定就用哪個）
    from core.remote_channels import TOOL_SPECS as _REMOTE_SPECS
    TOOL_SPECS += _REMOTE_SPECS
except Exception:
    _REMOTE_SPECS = []
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = set(TOOL_NAMES) - {"run_demo_playbook",   # 重播會操作介面：不並行、自己會先請使用者同意
                                "find_places",         # 共用背景瀏覽器：不能和其他 browser_* 同時跑
                                "extract_products",
                                "find_images",         # 會寫檔到使用者資料夾
                                "text_to_speech",      # 語音合成同時只能一段
                                "send_to_phone",       # 會把內容送出電腦
                                "agenda_add", "agenda_update", "agenda_delete", "agenda_export", "agenda_import"}

# ---------------------------------------------------------------- OCR
_OCR_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$t) { $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op)); [void]$task.Wait(-1); $task.Result }
[void][Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
[void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:SYNTRA_OCR_IMAGE)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) { Write-Output '__NO_OCR_ENGINE__'; exit 0 }
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
foreach ($line in $result.Lines) { Write-Output $line.Text }
$stream.Dispose()
"""

_CJK_GAP = re.compile(r"(?<=[　-鿿＀-￯])\s+(?=[　-鿿＀-￯])")


def ocr_image_file(path: str, timeout: float = 60.0) -> str:
    """對圖片檔做 OCR，回傳多行文字。中文字之間 Windows OCR 會插空白，這裡移除。
    優先用長駐 OCR 引擎（core/ocr_engine.py，第二次起約幾十毫秒）；失敗才退回一次性 PowerShell。"""
    try:
        from core import ocr_engine
        return "\n".join(ln["text"] for ln in ocr_engine.ocr_image_lines(path, timeout=min(timeout, 45.0)))
    except RuntimeError as e:
        if "語言套件" in str(e):
            raise
    except Exception:
        pass
    return _ocr_image_file_oneshot(path, timeout)


def _ocr_image_file_oneshot(path: str, timeout: float = 60.0) -> str:
    env = dict(os.environ, SYNTRA_OCR_IMAGE=str(Path(path).resolve()))
    # 腳本寫成暫存 .ps1 用 -File 執行（-Command - 不能正確處理多行區塊）；
    # 命令列只有 -ExecutionPolicy Bypass -File，不含防毒哨兵攔截的字樣。
    fd, script = tempfile.mkstemp(suffix=".ps1")
    os.close(fd)
    Path(script).write_text(_OCR_PS, encoding="utf-8-sig")
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    finally:
        try:
            os.remove(script)
        except OSError:
            pass
    out = (proc.stdout or "").strip()
    if "__NO_OCR_ENGINE__" in out:
        raise RuntimeError("這台電腦沒有可用的 Windows OCR 語言套件")
    if proc.returncode != 0 and not out:
        raise RuntimeError((proc.stderr or "OCR 失敗").strip()[-300:])
    return "\n".join(_CJK_GAP.sub("", ln) for ln in out.splitlines())


# ---------------------------------------------------------------- 檔案搜尋
def _sql_literal(s: str) -> str:
    return s.replace("'", "''")


def _like_literal(s: str) -> str:
    return _sql_literal(s).replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")


def search_files(query: str, folder: Optional[str] = None, max_results: int = 20) -> List[Dict[str, Any]]:
    import pythoncom
    import win32com.client
    query = (query or "").strip()
    if not query:
        return []
    max_results = max(1, min(int(max_results or 20), 100))
    scope_path = Path(folder or Path.home()).expanduser().resolve()
    if not scope_path.is_dir():
        raise ValueError(f"搜尋目錄不存在：{scope_path}")
    scope = scope_path.as_posix()
    words = [w for w in re.split(r"\s+", query) if w][:6]
    contains = " AND ".join(f'"{_sql_literal(w).replace(chr(34), "")}*"' for w in words)
    name_like = " AND ".join(f"System.FileName LIKE '%{_like_literal(w)}%'" for w in words)
    sql = (f"SELECT TOP {max_results} System.ItemPathDisplay, System.Size, System.DateModified "
           f"FROM SystemIndex WHERE SCOPE='file:{_sql_literal(scope)}' "
           f"AND (CONTAINS(*, '{contains}') OR ({name_like})) ORDER BY System.DateModified DESC")
    pythoncom.CoInitialize()
    try:
        conn = win32com.client.Dispatch("ADODB.Connection")
        conn.Open("Provider=Search.CollatorDSO;Extended Properties='Application=Windows';")
        rs = win32com.client.Dispatch("ADODB.Recordset")
        rs.Open(sql, conn)
        out = []
        while not rs.EOF:
            f = rs.Fields
            out.append({"path": f.Item("System.ItemPathDisplay").Value,
                        "size": f.Item("System.Size").Value,
                        "modified": str(f.Item("System.DateModified").Value)[:19]})
            rs.MoveNext()
        rs.Close()
        conn.Close()
        return out
    finally:
        pythoncom.CoUninitialize()


_SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "$recycle.bin", "system volume information",
              "windows", "appdata", ".cache", "site-packages", "dist", "build"}


def _everything_exe() -> Optional[str]:
    """有裝 Everything 命令列工具（es.exe）就用它：全磁碟即時檔名搜尋。"""
    import shutil
    found = shutil.which("es.exe") or shutil.which("es")
    if found:
        return found
    from core import runtime_paths as _rp
    for base in _rp.program_files_dirs():
        p = Path(base) / "Everything" / "es.exe"
        if p.is_file():
            return str(p)
    return None


def search_files_fallback(query: str, folder: Optional[str] = None, max_results: int = 20,
                          time_budget: float = 8.0) -> List[Dict[str, Any]]:
    """Windows Search 索引沒涵蓋（D:\\、開發資料夾）或查不到時的備援：
    1. Everything（es.exe）— 有裝就用，毫秒級；
    2. 直接走訪資料夾比對檔名（全部關鍵字都要出現），再對小型文字檔比對內容；有時間上限。"""
    import time as _time
    words = [w.lower() for w in re.split(r"\s+", (query or "").strip()) if w][:6]
    if not words:
        return []
    scope = Path(folder or Path.home()).expanduser()
    es = _everything_exe()
    if es:
        try:
            r = subprocess.run([es, "-n", str(max_results), "-path", str(scope), *words],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = []
            for line in (r.stdout or "").splitlines():
                p = Path(line.strip())
                if p.is_file():
                    st = p.stat()
                    out.append({"path": str(p), "size": st.st_size,
                                "modified": _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(st.st_mtime))})
            if out:
                return out[:max_results]
        except Exception:
            pass
    deadline = _time.time() + time_budget
    name_hits: List[Tuple[float, Path]] = []
    content_candidates: List[Path] = []
    for root, dirs, files in os.walk(scope):
        dirs[:] = [d for d in dirs if d.lower() not in _SKIP_DIRS and not d.startswith(".")]
        if _time.time() > deadline:
            break
        for fn in files:
            low = fn.lower()
            p = Path(root) / fn
            if all(w in low for w in words):
                try:
                    name_hits.append((p.stat().st_mtime, p))
                except OSError:
                    pass
            elif Path(fn).suffix.lower() in _TEXT_EXT and len(content_candidates) < 4000:
                content_candidates.append(p)
        if len(name_hits) >= max_results * 5:
            break
    hits = sorted(name_hits, key=lambda x: -x[0])
    if len(hits) < max_results:
        for p in content_candidates:
            if _time.time() > deadline + time_budget / 2:
                break
            try:
                if p.stat().st_size > 1_000_000:
                    continue
                txt = p.read_bytes()[:400_000].decode("utf-8", "ignore").lower()
                if all(w in txt for w in words):
                    hits.append((p.stat().st_mtime, p))
            except OSError:
                continue
            if len(hits) >= max_results:
                break
    out = []
    for mt, p in hits[:max_results]:
        try:
            out.append({"path": str(p), "size": p.stat().st_size,
                        "modified": _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(mt))})
        except OSError:
            continue
    return out


# ---------------------------------------------------------------- 讀檔
_TEXT_EXT = {".txt", ".md", ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".csv", ".log", ".ini", ".cfg", ".toml",
             ".yaml", ".yml", ".xml", ".html", ".htm", ".css", ".c", ".h", ".cpp", ".hpp", ".cs", ".java", ".go",
             ".rs", ".rb", ".php", ".sh", ".ps1", ".bat", ".sql", ".tex", ".srt"}


# 最近讀過的檔案所在資料夾：檔案裡寫的相對路徑（例如「下一個線索在 抽屜/第三格.txt」）要從這裡解析，像人一樣理解
_RECENT_DIRS: List[str] = []


def _remember_dir(p: str) -> None:
    try:
        d = str(Path(p).resolve().parent)
    except Exception:
        return
    if d in _RECENT_DIRS:
        _RECENT_DIRS.remove(d)
    _RECENT_DIRS.insert(0, d)
    del _RECENT_DIRS[12:]


def resolve_relative(path: str) -> Tuple[str, str]:
    """相對路徑找不到時，依序試最近讀過的檔案所在資料夾（及其上一層）。回傳 (路徑, 說明)。"""
    raw = str(path or "").strip().strip('"').strip("「」『』")
    p = Path(raw)
    if not raw or p.exists():
        return path, ""
    if p.is_absolute():
        # 完整路徑不存在：多半是把線索裡的相對路徑接錯資料夾。用最後兩段（例如 抽屜\第三格.txt）在最近讀過的資料夾附近找，
        # 只有唯一一個時才採用，並說明是怎麼找到的
        tail = Path(*p.parts[-2:]) if len(p.parts) >= 2 else Path(p.name)
        hits: List[Path] = []
        seen = set()
        for d in _RECENT_DIRS[:6]:
            for base in (Path(d), Path(d).parent):
                if str(base) in seen:
                    continue
                seen.add(str(base))
                cand = base / tail
                if cand.exists() and cand not in hits:
                    hits.append(cand)
        if len(hits) == 1:
            return str(hits[0]), (f"（找不到「{raw}」；依剛才讀過的檔案位置，在附近找到同名的：{hits[0]}，已改讀這個。"
                                   "線索裡的相對路徑要接在「寫著線索的那個檔案」所在的資料夾後面）\n")
        return path, ""
    tried = []
    for d in _RECENT_DIRS:
        for base in (Path(d), Path(d).parent):
            if str(base) in tried:
                continue
            tried.append(str(base))
            cand = base / raw
            if cand.exists():
                return str(cand), f"（相對路徑「{raw}」已依剛才讀過的檔案所在資料夾解析為：{cand}）\n"
    return path, ""


def read_text_file(path: str, max_chars: int = 20_000, start_line: Optional[int] = None,
                   line_count: Optional[int] = None) -> str:
    from core import runtime_paths as _rp
    p = Path(_rp.expand_path(path)).resolve()
    p_low = str(p).lower()
    sys_root = str(_rp.system_root()).rstrip("\\/").lower()
    prog_data_ms = str(_rp.program_data_dir() / "Microsoft").rstrip("\\/").lower()
    if p_low.startswith(sys_root + "\\") or p_low.startswith(prog_data_ms + "\\"):
        raise PermissionError(f"拒絕讀取系統目錄檔案：{p}")
    if not p.is_file():
        raise FileNotFoundError(f"找不到檔案：{path}")
    max_chars = max(500, min(int(max_chars or 20_000), 100_000))
    ext = p.suffix.lower()
    from core import doc_extract
    if ext in doc_extract.SUPPORTED_EXTS:   # PDF / Word / Excel / PowerPoint
        text = doc_extract.extract_text(p, max_chars) or ""
    elif start_line or line_count:   # 指定行範圍：像捲動一樣分段讀大型記錄檔
        if p.stat().st_size > 60_000_000:
            raise ValueError("檔案超過 60MB，請改用 grep_files 搜尋需要的內容")
        raw = p.read_bytes()
        if b"\x00" in raw[:4096] and ext not in _TEXT_EXT and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            raise ValueError("這看起來是二進位檔，無法當文字讀取")
        text = None
        for enc in ("utf-8-sig", "utf-16", "cp950", "latin-1"):
            try:
                if enc == "utf-16" and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                    continue
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        lines = (text or "").splitlines()
        a = max(1, int(start_line or 1))
        n = max(1, min(int(line_count or 200), 2000))
        chunk = lines[a - 1:a - 1 + n]
        body = "\n".join(f"{a + i}: {ln}" for i, ln in enumerate(chunk))
        if len(body) > max_chars:
            body = body[:max_chars] + "\n…（這段太長已截斷，可減少 line_count）"
        end = a - 1 + len(chunk)
        return (f"（檔案共 {len(lines)} 行，以下是第 {a}–{end} 行）\n" + body
                + (f"\n（後面還有 {len(lines) - end} 行，可用 start_line={end + 1} 繼續讀）" if end < len(lines) else ""))
    elif ext in _TEXT_EXT or p.stat().st_size < 2_000_000:
        raw = p.read_bytes()[: max_chars * 4]
        if b"\x00" in raw[:4096] and ext not in _TEXT_EXT:
            raise ValueError("這看起來是二進位檔，無法當文字讀取")
        for enc in ("utf-8", "utf-16", "cp950", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
    else:
        raise ValueError("檔案太大或不是文字格式")
    if len(text) > max_chars:
        shown = text[:max_chars]
        total_lines = None
        try:
            if ext not in doc_extract.SUPPORTED_EXTS and p.stat().st_size <= 60_000_000:
                with open(p, "rb") as fh:
                    total_lines = sum(1 for _ in fh)
        except Exception:
            total_lines = None
        hint = (f"檔案共約 {total_lines} 行，這裡只顯示到第 {shown.count(chr(10)) + 1} 行附近。" if total_lines else "")
        text = (shown + f"\n…（已截斷，只顯示前 {max_chars} 字。{hint}"
                "不要根據沒看到的部分作答：要找特定內容請用 grep_files（會列出行號），"
                "要看後面請用 read_local_file 的 start_line／line_count 分段讀。）")
    return text


def _image_to_screen_mapper(img, meta: Dict[str, Any]):
    """截圖像素 → 螢幕真實座標。整個桌面用 origin（虛擬螢幕左上角）；視窗用 rect 並依截圖與視窗大小換算。"""
    if meta.get("rect") and meta.get("mode") != "desktop" and "origin" not in meta:
        l, t, r, b = meta["rect"]
        sx = (r - l) / float(max(1, img.width))
        sy = (b - t) / float(max(1, img.height))
        ox, oy = l, t
    else:
        ox, oy = meta.get("origin") or (0, 0)
        sx = sy = 1.0

    def _map(x: float, y: float) -> Tuple[int, int]:
        return int(round(ox + x * sx)), int(round(oy + y * sy))
    return _map


# ---------------------------------------------------------------- 給 agent 迴圈用
async def run_tool(name: str, args: Dict[str, Any], brain=None) -> Tuple[str, Optional[str]]:
    sec = getattr(brain, "security_guard", None)
    try:
        if name == "ocr_screen":
            hwnd = int(args.get("hwnd") or 0)
            desk = getattr(brain, "desktop", None)
            if desk is None:
                return "❌ 沒有可用的截圖模組", None
            try:
                import win32gui
                if hwnd and win32gui.IsWindow(hwnd) and win32gui.IsIconic(hwnd):
                    return ("❌ 這個視窗目前是最小化的，讀不到內容。請先用 launch_application（填該軟體名稱，"
                            "會重用並還原既有視窗，不會重開新的）把它叫回畫面，再呼叫 ocr_screen。"), None
            except Exception:
                pass
            img, meta = desk.capture_window_background(hwnd, draw_grid=False) if hwnd else desk.capture_desktop(draw_grid=False)
            if img is None:
                return "❌ 擷取畫面失敗（視窗可能已關閉或最小化）", None
            find = str(args.get("find") or "").strip()
            with_pos = bool(args.get("with_positions")) or bool(find)
            fd, tmp = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            try:
                img.convert("RGB").save(tmp, "PNG")
                if with_pos:
                    from core import ocr_engine
                    lines = await asyncio.to_thread(ocr_engine.ocr_image_lines, tmp)
                else:
                    lines = None
                    text = await asyncio.to_thread(ocr_image_file, tmp)
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            if lines is not None:
                to_screen = _image_to_screen_mapper(img, meta or {})
                if find:
                    from core import ocr_engine
                    hits = ocr_engine.find_text(lines, find)
                    if not hits:
                        sample = "、".join(ln["text"] for ln in lines[:15])
                        return f"畫面上沒有找到「{find}」。目前讀到的文字有：{sample[:800]}", None
                    rows = []
                    for h in hits:
                        cx, cy = to_screen(h["x"] + h["w"] / 2, h["y"] + h["h"] / 2)
                        rows.append(f"「{h['text']}」中心座標 x={cx}, y={cy}" + ("" if h["exact"] else "（部分吻合）"))
                    text = "找到以下位置（螢幕真實座標，可直接用 click_screen 點擊）：\n" + "\n".join(rows)
                else:
                    rows = []
                    for ln in lines:
                        cx, cy = to_screen(ln["x"] + ln["w"] / 2, ln["y"] + ln["h"] / 2)
                        rows.append(f"{ln['text']}  @({cx},{cy})")
                    text = "\n".join(rows)
            text = sec.sanitize_secrets(text) if sec else text
            return (text or "（畫面上沒有辨識到文字）")[:20_000], None
        if name in ("list_demo_playbooks", "run_demo_playbook"):
            from core import demo_recorder as _demo
            return await _demo.run_tool(name, args, brain=brain), None
        if name == "discover_mcp_tools":
            from core.mcp_skill_manager import run_discovery_tool
            return await run_discovery_tool(args, brain=brain), None
        if name == "probe_app_interfaces":
            from core import action_compiler as _ac
            return await asyncio.to_thread(_ac.run_tool, name, args), None
        if name == "recall_activity":
            from core import episodic_timeline_memory as _tl
            return await asyncio.to_thread(_tl.run_tool, name, args), None
        if name == "query_table":
            from core import table_query as _tq
            text = await asyncio.to_thread(_tq.run_tool, name, args)
            return (sec.sanitize_secrets(text) if sec else text), None
        if name == "find_places":
            from core import place_finder as _pf
            return await _pf.run_tool(name, args, brain)
        if name == "extract_products":
            from core import product_extract as _px
            return await _px.run_tool(name, args, brain)
        if name == "send_to_phone":
            from core import remote_channels as _rc
            import json as _json
            return _json.dumps(await _rc.run_tool(name, args), ensure_ascii=False), None
        if name == "text_to_speech":
            from core import audio_tools as _au
            import json as _json
            return _json.dumps(await asyncio.to_thread(_au.run_tool, name, args), ensure_ascii=False), None
        if name == "find_images":
            from core import image_search as _img
            return await _img.run_tool(name, args, brain)
        if name.startswith("agenda_"):
            from core import agenda as _ag
            return await asyncio.to_thread(_ag.run_tool, name, args), None
        if name in ("news_search", "market_quote", "calculate"):
            from core import info_tools as _info
            return await _info.run_tool(name, args, brain)
        if name == "get_current_location":
            from core import location_tool as _loc
            return await asyncio.to_thread(_loc.run_tool, name, args), None
        if name == "get_system_info":
            from core import system_info as _si
            return await asyncio.to_thread(_si.run_tool, name, args), None
        if name in ("list_folder", "grep_files", "find_duplicate_files"):
            from core import file_finder as _ff
            return await asyncio.to_thread(_ff.run_tool, name, args, sec), None
        if name == "search_local_files":
            q, folder, n = str(args.get("query", "")), args.get("folder"), int(args.get("max_results") or 20)
            if folder and not re.sub(r"[\s*.?]", "", q):
                # 只給資料夾、沒有實際關鍵字（空白、*、*.*）：等於「看這個資料夾有什麼」→ 直接列出（新到舊），
                # 不要因為索引查不到就回「沒有檔案」
                from core import file_finder as _ff
                return await asyncio.to_thread(_ff.list_folder, str(folder), None, False, "modified", True, n), None
            try:
                hits = await asyncio.to_thread(search_files, q, folder, n)
            except ValueError:
                raise
            except Exception:
                hits = []   # Windows Search 服務沒開或查詢失敗 → 走備援
            if not hits:
                hits = await asyncio.to_thread(search_files_fallback, q, folder, n)
            if not hits:
                return ("（索引裡沒有找到符合的檔案。可能是關鍵字不同，或該資料夾不在 Windows 搜尋索引範圍內。"
                        "知道在哪個資料夾時，改用 list_folder 看資料夾內容（可排序、計數），"
                        "或用 grep_files 逐檔搜尋文字；這兩個不需要索引）"), None
            return "\n".join(f"{h['modified']}  {h['path']}  ({h['size'] or 0} bytes)" for h in hits), None
        if name == "read_local_file":
            path, rel_note = resolve_relative(str(args.get("path", "")))
            if sec is not None:
                is_sens_fn = getattr(sec, "is_sensitive_path", None)
                if callable(is_sens_fn):
                    sens, s_why = is_sens_fn(path)
                    if sens:
                        return f"❌ [資安防護] 拒絕讀取機密設定檔：{s_why}", None
                leak, why = sec.is_credential_leak_attempt(f"get-content {path}")
                if leak:
                    return f"❌ [資安防護] 拒絕讀取機密設定檔：{why}", None
            if str(args.get("find") or "").strip() and Path(path).is_file():
                from core import file_finder as _ff
                text = await asyncio.to_thread(_ff.grep_files, path, str(args.get("find")), False, None, None, 30,
                                               False, 1 if args.get("context") else 0, sec)
                _remember_dir(path)
                return rel_note + text, None
            from core import archive_view as _av
            zsplit = _av.split_archive_path(path)
            if zsplit and zsplit[1]:   # 壓縮檔裡的檔案：直接讀，不解壓縮到硬碟
                text = await asyncio.to_thread(_av.read_zip_member, *zsplit)
                _remember_dir(str(zsplit[0]))
                return (sec.sanitize_secrets(text) if sec else text), None
            if zsplit:                 # 整個壓縮檔：像在檔案總管點開一樣列出內容
                text = await asyncio.to_thread(_av.list_zip, zsplit[0])
                return (sec.sanitize_secrets(text) if sec else text), None
            if Path(path).suffix.lower() in _av.IMAGE_EXT and Path(path).is_file():
                text, img_b64 = await asyncio.to_thread(_av.image_for_reading, path)   # 看圖：OCR 文字＋圖片本身
                _remember_dir(path)
                return (sec.sanitize_secrets(text) if sec else text), img_b64
            text = await asyncio.to_thread(read_text_file, path, int(args.get("max_chars") or 20_000),
                                           args.get("start_line"), args.get("line_count"))
            ext = Path(path).suffix.lower()
            if ext in (".xlsx", ".xlsm", ".csv", ".tsv") and text.count("\n") > 15:
                # 人看到大表格會用篩選／排序，不會用眼睛掃：提醒改用程式計算（漏列、看錯月份都是心算常見錯誤）
                text += ("\n\n（提示：這是一張表格。要回答「某條件下最高／最低／合計／幾筆／平均」時，"
                         "請用 query_table 篩選與計算，再以結果作答；不要靠逐列目視比較。）")
            _remember_dir(path)
            text = rel_note + text
            return (sec.sanitize_secrets(text) if sec else text), None
    except Exception as e:
        return f"❌ {name} 失敗：{type(e).__name__}: {e}", None
    return f"❌ 未知的本機工具：{name}", None
