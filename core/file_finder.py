# -*- coding: utf-8 -*-
"""
file_finder.py — 像人類用檔案總管一樣找東西（只讀）

- list_folder          ：列出資料夾內容，可遞迴、用萬用字元篩選、依名稱／修改時間／大小排序，並回報總數與總大小
                         （「最新的檔案」「最大的檔案」「有幾個 .md」這類問題一次就答得出來）
- grep_files           ：在資料夾裡逐檔搜尋文字或正規表示式，回傳「檔案:行號: 內容」；
                         Word / Excel / PowerPoint / PDF 也會搜。一定回報搜了幾個檔案，查無結果時可以放心說「沒有」。
- find_duplicate_files ：找出內容完全相同的檔案（先比大小再比雜湊）

不依賴 Windows Search 索引（新檔案、沒被索引的資料夾也找得到）。機密設定檔一律略過。
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "list_folder",
     "description": ("像檔案總管一樣列出資料夾內容（只讀）：可含子資料夾、用萬用字元篩選（例如 *.md、IMG_*），"
                     "path 給 .zip 壓縮檔會直接列出裡面的檔案（不解壓縮）；"
                     "依名稱／修改時間／大小排序，並回報符合的檔案總數與總大小。"
                     "問「最新／最舊／最大的檔案」「有幾個某類檔案」「資料夾裡有什麼」時用這個，一次就能回答。"),
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "資料夾完整路徑"},
         "pattern": {"type": "string", "description": "檔名萬用字元，例如 *.md、*.xlsx、報告*；可用逗號分隔多個；省略代表全部"},
         "recursive": {"type": "boolean", "description": "是否包含所有子資料夾，預設 false"},
         "sort_by": {"type": "string", "enum": ["name", "modified", "size"], "description": "排序依據，預設 name"},
         "descending": {"type": "boolean", "description": "由大到小／新到舊，預設：modified 與 size 為 true，name 為 false"},
         "limit": {"type": "integer", "description": "最多列幾筆，預設 50（總數一定會完整回報）"},
         "include_dirs": {"type": "boolean", "description": "是否也列出資料夾，預設 false"},
         "min_size_kb": {"type": "number", "description": "只列大於這個大小（KB，1 KB=1024 bytes）的檔案"},
         "max_size_kb": {"type": "number", "description": "只列小於等於這個大小（KB）的檔案"},
         "modified_after": {"type": "string", "description": "只列這天（含）之後修改的，格式 YYYY-MM-DD 或 YYYY-MM-DD HH:MM"},
         "modified_before": {"type": "string", "description": "只列這天之前（不含）修改的，格式同上；例如 11 月：after=2026-11-01、before=2026-12-01"}},
         "required": ["path"]}},
    {"name": "grep_files",
     "description": ("在資料夾（含子資料夾）裡逐一打開檔案搜尋文字，回傳「檔案:行號: 那一行」。"
                     "純文字、程式碼、記錄檔、JSON、CSV，以及 Word/Excel/PowerPoint/PDF 都會搜。"
                     "要找「哪個檔案提到某件事」「記錄檔裡第一次出現 ERROR」「設定檔裡的某個值」時用這個；"
                     "比 search_local_files 可靠（不需要索引）。結果會註明總共搜了幾個檔案，查無結果就代表真的沒有。"),
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "要搜尋的資料夾或單一檔案完整路徑"},
         "query": {"type": "string", "description": "要找的文字；多個候選詞可用 | 分隔（任一出現即算）"},
         "regex": {"type": "boolean", "description": "query 是否為正規表示式，預設 false"},
         "case_sensitive": {"type": "boolean", "description": "是否區分大小寫；省略時自動判斷：query 含大寫字母就區分（例如 ERROR 不會配到 errors=0）"},
         "whole_word": {"type": "boolean", "description": "只配完整單字（例如 ERROR 不配 ERRORS），預設 false"},
         "file_pattern": {"type": "string", "description": "只搜這些檔名，例如 *.log、*.json；逗號分隔；省略代表全部"},
         "max_results": {"type": "integer", "description": "最多回傳幾筆符合的行，預設 50"},
         "first_only": {"type": "boolean", "description": "每個檔案只回第一筆符合的行（例如找第一次出現的錯誤），預設 false"},
         "context": {"type": "integer", "description": "每筆結果前後各附幾行，預設 0，最多 5"}},
         "required": ["path", "query"]}},
    {"name": "find_duplicate_files",
     "description": "找出資料夾（含子資料夾）裡內容完全相同的檔案，依組列出（先比大小再比雜湊，檔名不同也找得到）。只讀。",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "資料夾完整路徑"},
         "pattern": {"type": "string", "description": "只比對這些檔名，例如 *.jpg；省略代表全部"},
         "min_size": {"type": "integer", "description": "忽略小於幾 bytes 的檔案，預設 1"}},
         "required": ["path"]}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}

_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "$recycle.bin", "system volume information"}
_DOC_EXT = {".docx", ".xlsx", ".xlsm", ".pptx", ".pdf"}
_BINARY_EXT = {".exe", ".dll", ".bin", ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".ico", ".zip", ".7z", ".rar",
               ".mp3", ".mp4", ".mkv", ".avi", ".mov", ".wav", ".iso", ".msi", ".pyc", ".db", ".sqlite", ".webp",
               ".ttf", ".otf", ".woff", ".woff2", ".class", ".jar", ".o", ".obj", ".lib", ".pdb", ".gz", ".tar"}
MAX_TEXT_BYTES = 30 * 1024 * 1024
MAX_DOC_BYTES = 40 * 1024 * 1024
TIME_BUDGET = 25.0


def _human_size(n: int) -> str:
    f = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if f < 1024 or unit == "GB":
            return f"{int(f)} B" if unit == "B" else f"{f:.1f} {unit}"
        f /= 1024
    return f"{n} B"


def _patterns(p: Optional[str]) -> List[str]:
    return [x.strip().lower() for x in re.split(r"[,;，；]", p or "") if x.strip()]


def _match(name: str, pats: List[str]) -> bool:
    if not pats:
        return True
    low = name.lower()
    return any(fnmatch.fnmatch(low, p) or ("*" not in p and "?" not in p and p in low) for p in pats)


def _resolve(path: str) -> Path:
    from core.runtime_paths import expand_path
    p = Path(expand_path(str(path or "").strip().strip('"').strip("「」")))
    return p


def _walk(root: Path, recursive: bool, deadline: float) -> Iterator[Tuple[Path, os.stat_result, bool]]:
    """(路徑, stat, 是否資料夾)；不跟隨捷徑／連結，略過系統與套件資料夾。"""
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                entries = list(it)
        except (PermissionError, FileNotFoundError, NotADirectoryError, OSError):
            continue
        for e in entries:
            if time.time() > deadline:
                return
            try:
                is_dir = e.is_dir(follow_symlinks=False)
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            yield Path(e.path), st, is_dir
            if is_dir and recursive and e.name.lower() not in _SKIP_DIRS:
                stack.append(Path(e.path))


def _is_sensitive(path: Path, sec) -> bool:
    fn = getattr(sec, "is_sensitive_path", None) if sec is not None else None
    if callable(fn):
        try:
            return bool(fn(str(path))[0])
        except Exception:
            return False
    return False


# ---------------------------------------------------------------- list_folder
def _parse_when(s: Optional[str]) -> Optional[float]:
    s = str(s or "").strip().replace("/", "-")
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y-%m"):
        try:
            return time.mktime(time.strptime(s, fmt))
        except ValueError:
            continue
    raise ValueError(f"看不懂的日期「{s}」，請用 YYYY-MM-DD")


def list_folder(path: str, pattern: Optional[str] = None, recursive: bool = False, sort_by: str = "name",
                descending: Optional[bool] = None, limit: int = 50, include_dirs: bool = False,
                min_size_kb: Optional[float] = None, max_size_kb: Optional[float] = None,
                modified_after: Optional[str] = None, modified_before: Optional[str] = None) -> str:
    from core import archive_view as _av
    zsplit = _av.split_archive_path(str(path))
    if zsplit:   # 壓縮檔當資料夾看（不解壓縮）
        return _av.list_zip(zsplit[0], zsplit[1], pattern, sort_by, descending, limit)
    root = _resolve(path)
    try:
        t_after, t_before = _parse_when(modified_after), _parse_when(modified_before)
    except ValueError as e:
        return f"❌ {e}"
    lo = float(min_size_kb) * 1024 if min_size_kb not in (None, "") else None
    hi = float(max_size_kb) * 1024 if max_size_kb not in (None, "") else None

    def keep(st) -> bool:
        if lo is not None and not st.st_size > lo:
            return False
        if hi is not None and not st.st_size <= hi:
            return False
        if t_after is not None and st.st_mtime < t_after:
            return False
        if t_before is not None and st.st_mtime >= t_before:
            return False
        return True
    if not root.exists():
        return f"❌ 找不到資料夾：{root}"
    if root.is_file():
        st = root.stat()
        return f"這是一個檔案：{root}（{_human_size(st.st_size)}，修改於 {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime))}）"
    pats = _patterns(pattern)
    sort_by = sort_by if sort_by in ("name", "modified", "size") else "name"
    if descending is None:
        descending = sort_by != "name"
    deadline = time.time() + TIME_BUDGET
    files, dirs = [], []
    for p, st, is_dir in _walk(root, bool(recursive), deadline):
        if is_dir:
            if include_dirs and _match(p.name, pats):
                dirs.append((p, st))
            continue
        if _match(p.name, pats) and keep(st):
            files.append((p, st))
    truncated = time.time() > deadline
    conds = []
    if lo is not None:
        conds.append(f"大於 {_human_size(int(lo))}")
    if hi is not None:
        conds.append(f"不超過 {_human_size(int(hi))}")
    if t_after is not None:
        conds.append(f"{modified_after} 之後修改")
    if t_before is not None:
        conds.append(f"{modified_before} 之前修改")
    key = {"name": lambda x: str(x[0]).lower(), "modified": lambda x: x[1].st_mtime,
           "size": lambda x: x[1].st_size}[sort_by]
    files.sort(key=key, reverse=bool(descending))
    dirs.sort(key=lambda x: str(x[0]).lower())
    limit = max(1, min(int(limit or 50), 500))
    total = sum(st.st_size for _, st in files)
    scope = "（含子資料夾）" if recursive else "（不含子資料夾）"
    head = [f"資料夾：{root}{scope}",
            f"符合{('「' + pattern + '」') if pattern else ''}{('（' + '、'.join(conds) + '）') if conds else ''}"
            f"的檔案共 {len(files)} 個，總大小 {_human_size(total)}"
            + (f"；資料夾 {len(dirs)} 個" if include_dirs else "")
            + f"。排序：{ {'name': '名稱', 'modified': '修改時間', 'size': '大小'}[sort_by] }"
            + {("size", True): "（大→小）", ("size", False): "（小→大）", ("modified", True): "（新→舊）",
               ("modified", False): "（舊→新）", ("name", True): "（Z→A）"}.get((sort_by, bool(descending)), "")]
    if truncated:
        head.append("⚠️ 資料夾太大，超過時間上限，只統計了一部分。")
    rows = []
    for p, st in files[:limit]:
        rel = p.relative_to(root) if recursive else p.name
        rows.append(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(st.st_mtime))}  {_human_size(st.st_size):>9}  {rel}")
    if len(files) > limit:
        rows.append(f"…還有 {len(files) - limit} 個沒列出（總數已算在上面）")
    if include_dirs and dirs:
        rows.append("資料夾：" + "、".join(str(p.relative_to(root)) for p, _ in dirs[:limit]))
    if not files and not dirs:
        rows.append("（沒有符合的檔案）")
    return "\n".join(head + rows)


# ---------------------------------------------------------------- grep_files
def _file_lines(p: Path, ext: str) -> Optional[List[str]]:
    try:
        size = p.stat().st_size
    except OSError:
        return None
    if ext in _DOC_EXT:
        if size > MAX_DOC_BYTES:
            return None
        try:
            from core.doc_extract import extract_text
            return (extract_text(str(p)) or "").splitlines()
        except Exception:
            return None
    if ext in _BINARY_EXT or size > MAX_TEXT_BYTES:
        return None
    try:
        raw = p.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw[:4096] and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return None   # 看起來是二進位檔
    for enc in ("utf-8-sig", "utf-16", "cp950", "latin-1"):
        try:
            if enc == "utf-16" and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                continue
            return raw.decode(enc).splitlines()
        except Exception:
            continue
    return None


def grep_files(path: str, query: str, regex: bool = False, case_sensitive: Optional[bool] = None,
               file_pattern: Optional[str] = None, max_results: int = 50, first_only: bool = False,
               context: int = 0, sec=None, whole_word: bool = False) -> str:
    root = _resolve(path)
    if not root.exists():
        return f"❌ 找不到路徑：{root}"
    q = str(query or "")
    if not q.strip():
        return "❌ 請提供要搜尋的文字"
    if case_sensitive is None:   # 智慧大小寫：查詢字裡有大寫字母才區分
        case_sensitive = any(ch.isupper() for ch in q)
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        if regex:
            body = q
        else:
            alts = [a for a in (x.strip() for x in q.split("|")) if a] or [q]
            body = "|".join(re.escape(a) for a in alts)
        if whole_word:
            body = rf"(?<![\w])(?:{body})(?![\w])"
        rx = re.compile(body, flags)
    except re.error as e:
        return f"❌ 正規表示式錯誤：{e}"
    pats = _patterns(file_pattern)
    max_results = max(1, min(int(max_results or 50), 300))
    context = max(0, min(int(context or 0), 5))
    deadline = time.time() + TIME_BUDGET
    if root.is_file():
        candidates = [root]
    else:
        candidates = [p for p, st, d in _walk(root, True, deadline) if not d and _match(p.name, pats)]
        candidates.sort(key=lambda p: str(p).lower())
    searched = skipped = 0
    hits: List[str] = []
    files_hit: List[str] = []
    more = False
    for p in candidates:
        if time.time() > deadline:
            more = True
            break
        if _is_sensitive(p, sec):
            skipped += 1
            continue
        if p.suffix.lower() == ".zip":   # 壓縮檔裡的文字檔也搜（像人點開壓縮檔看）
            from core import archive_view as _av
            base = p.name if root.is_file() else str(p.relative_to(root))
            for inner, zlines in _av.iter_zip_text(p):
                searched += 1
                zrel = f"{base}\\{inner.replace('/', chr(92))}"
                got = False
                for i, line in enumerate(zlines):
                    if not rx.search(line):
                        continue
                    if not got:
                        files_hit.append(zrel)
                        got = True
                    if len(hits) >= max_results:
                        more = True
                        break
                    hits.append(f"{zrel}:{i + 1}: {line.strip()[:300]}")
                    if first_only:
                        break
            continue
        lines = _file_lines(p, p.suffix.lower())
        if lines is None:
            skipped += 1
            continue
        searched += 1
        rel = p.name if root.is_file() else str(p.relative_to(root))
        got = False
        for i, line in enumerate(lines):
            if not rx.search(line):
                continue
            if not got:
                files_hit.append(rel)
                got = True
            if len(hits) >= max_results:
                more = True
                break
            if context:
                lo, hi = max(0, i - context), min(len(lines), i + context + 1)
                block = "\n".join(f"    {j + 1}{':' if j == i else '-'} {lines[j][:300]}" for j in range(lo, hi))
                hits.append(f"{rel}:{i + 1}:\n{block}")
            else:
                hits.append(f"{rel}:{i + 1}: {line.strip()[:300]}")
            if first_only:
                break
    where = f"{root}" + (f"（只搜 {file_pattern}）" if file_pattern else "") + ("（區分大小寫）" if case_sensitive else "")
    summary = (f"在 {where} 搜了 {searched} 個檔案"
               + (f"（另有 {skipped} 個二進位／過大／機密檔沒搜）" if skipped else "")
               + f"，「{q}」出現在 {len(files_hit)} 個檔案、共列出 {len(hits)} 筆。")
    if not hits:
        return summary + "\n結論：沒有任何檔案包含這段文字。" + ("（⚠️ 超過時間上限，未搜完）" if more else "")
    tail = "\n…結果太多已截斷，可加 file_pattern 或更精確的 query" if more else ""
    text = summary + "\n" + "\n".join(hits) + tail
    if sec is not None and hasattr(sec, "sanitize_secrets"):
        try:
            text = sec.sanitize_secrets(text)
        except Exception:
            pass
    return text


# ---------------------------------------------------------------- find_duplicate_files
def _digest(p: Path) -> Optional[str]:
    h = hashlib.sha256()
    try:
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def find_duplicate_files(path: str, pattern: Optional[str] = None, min_size: int = 1) -> str:
    root = _resolve(path)
    if not root.is_dir():
        return f"❌ 找不到資料夾：{root}"
    pats = _patterns(pattern)
    deadline = time.time() + TIME_BUDGET * 2
    by_size: Dict[int, List[Path]] = {}
    n = 0
    for p, st, d in _walk(root, True, deadline):
        if d or not _match(p.name, pats) or st.st_size < max(0, int(min_size or 1)):
            continue
        n += 1
        by_size.setdefault(st.st_size, []).append(p)
    groups: List[Tuple[int, List[Path]]] = []
    for size, ps in by_size.items():
        if len(ps) < 2:
            continue
        by_hash: Dict[str, List[Path]] = {}
        for p in ps:
            if time.time() > deadline:
                break
            dg = _digest(p)
            if dg:
                by_hash.setdefault(dg, []).append(p)
        groups += [(size, g) for g in by_hash.values() if len(g) > 1]
    if not groups:
        return f"在 {root} 比對了 {n} 個檔案，沒有內容完全相同的檔案。"
    groups.sort(key=lambda x: -x[0] * (len(x[1]) - 1))
    out = [f"在 {root} 比對了 {n} 個檔案，找到 {len(groups)} 組內容完全相同的檔案："]
    for i, (size, g) in enumerate(groups[:30], 1):
        out.append(f"第 {i} 組（每個 {_human_size(size)}）：" + "、".join(str(p.relative_to(root)) for p in g))
    return "\n".join(out)


# ---------------------------------------------------------------- 派發
def run_tool(name: str, args: Dict[str, Any], sec=None) -> str:
    a = args or {}
    if name == "list_folder":
        return list_folder(a.get("path", ""), a.get("pattern"), bool(a.get("recursive", False)),
                           str(a.get("sort_by") or "name"), a.get("descending"), int(a.get("limit") or 50),
                           bool(a.get("include_dirs", False)), a.get("min_size_kb"), a.get("max_size_kb"),
                           a.get("modified_after"), a.get("modified_before"))
    if name == "grep_files":
        return grep_files(a.get("path", ""), a.get("query", ""), bool(a.get("regex", False)),
                          a.get("case_sensitive"), a.get("file_pattern"),
                          int(a.get("max_results") or 50), bool(a.get("first_only", False)),
                          int(a.get("context") or 0), sec=sec, whole_word=bool(a.get("whole_word", False)))
    if name == "find_duplicate_files":
        return find_duplicate_files(a.get("path", ""), a.get("pattern"), int(a.get("min_size") or 1))
    return f"❌ 未知的工具：{name}"
