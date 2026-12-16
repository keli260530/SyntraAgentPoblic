# -*- coding: utf-8 -*-
"""
看內容整理檔案（不靠副檔名規則分類）：

1. scan_files_for_organize：讀每個檔案的內容摘要（文字、程式碼、PDF、Word、Excel、PowerPoint、壓縮檔裡的檔名、
   安裝包的產品名稱），並附上兩種「事實」給 AI 判斷：
   - 是否含身分／個資（身分證字號、信用卡號、護照、私鑰…）→ 這類檔案刪除前一定要使用者逐條確認；
   - 可清理的線索（下載到一半的檔、已安裝過的安裝包、重複檔、已解壓過的壓縮檔），以及使用者過去對這類檔案的決定。
2. apply_file_organization：AI 依內容把相關檔案分組、取跟內容有關的資料夾名稱，使用者同意後搬移（可一鍵還原）。
3. clean_up_files：刪除不重要的檔案——一律移到資源回收筒；含身分資料的檔案逐條列出所有路徑，
   每筆有依檔案類型顯示圖示的「開啟」按鈕，使用者勾選確認的才刪。使用者的決定會記下來，下次判斷更準。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shutil
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "scan_files_for_organize",
     "description": "整理或清理資料夾前先呼叫：列出資料夾裡每個檔案的內容摘要、是否含身分／個資、可清理的線索"
                    "（已安裝過的安裝包、下載到一半、重複檔、已解壓過的壓縮檔）與使用者過去對這類檔案的決定。只讀取，不會改動檔案。",
     "parameters": {"type": "object", "properties": {
         "target": {"type": "string", "description": "downloads（下載）、desktop（桌面）、documents（文件）或資料夾完整路徑"},
         "max_files": {"type": "integer", "description": "最多看幾個檔案，預設 150"},
         "look_at_images": {"type": "boolean", "description": "是否用 AI 看圖片內容（預設 true；會先請使用者同意）"}},
         "required": ["target"]}},
    {"name": "apply_file_organization",
     "description": "依內容整理檔案：把主題相關的檔案放進同一個資料夾，資料夾名稱要跟內容有關（例如「2025 報稅資料」"
                    "「機器學習期末專題」），不要用「圖片」「文件」這種副檔名類別。可沿用掃描結果裡已存在的資料夾。"
                    "會先請使用者同意，之後可用 daily_undo_organize 一鍵還原。",
     "parameters": {"type": "object", "properties": {
         "target": {"type": "string", "description": "跟 scan_files_for_organize 相同的目標"},
         "groups": {"type": "array", "description": "分組：[{folder: 資料夾名稱, files: [掃描結果的 id 或檔名], why: 為什麼放一起}]",
                    "items": {"type": "object", "properties": {
                        "folder": {"type": "string"}, "files": {"type": "array", "items": {"type": "string"}},
                        "why": {"type": "string"}}}}},
         "required": ["target", "groups"]}},
    {"name": "clean_up_files",
     "description": "刪除不重要的檔案（例如已安裝過的安裝包、下載到一半的檔、重複檔）。一律移到資源回收筒（可救回）。"
                    "含身分／個資的檔案會逐條列出所有路徑讓使用者點開確認、勾選後才刪；其他檔案一次列出請使用者同意。",
     "parameters": {"type": "object", "properties": {
         "target": {"type": "string", "description": "跟 scan_files_for_organize 相同的目標"},
         "files": {"type": "array", "items": {"type": "string"}, "description": "要刪的檔案：掃描結果的 id 或檔名"},
         "reasons": {"type": "object", "description": "每個檔案為什麼可以刪（id 或檔名 → 理由）"},
         "sensitive": {"type": "array", "items": {"type": "string"}, "description": "你讀過內容後認為含個資、需要逐條確認的檔案（id 或檔名）"}},
         "required": ["target", "files"]}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"scan_files_for_organize"}

_TEXT_EXTS = {".txt", ".md", ".csv", ".log", ".json", ".xml", ".yaml", ".yml", ".ini", ".py", ".js", ".ts", ".html",
              ".css", ".sql", ".java", ".c", ".cpp", ".cs", ".go", ".rs", ".ipynb", ".tex", ".rtf"}
_INSTALLER_EXTS = {".exe", ".msi", ".msix", ".msixbundle", ".appx", ".appxbundle"}
_PARTIAL_EXTS = {".crdownload", ".part", ".partial", ".download", ".opdownload", ".tmp"}
_ARCHIVE_EXTS = {".zip", ".7z", ".rar", ".tar", ".gz"}
_SECRET_FILE_EXTS = {".pem", ".key", ".pfx", ".p12", ".kdbx", ".ppk", ".ovpn"}
_RUNNABLE_EXTS = _INSTALLER_EXTS | {".bat", ".cmd", ".ps1", ".vbs", ".js", ".lnk", ".scr", ".com"}

_last_scan: Dict[str, Dict[str, str]] = {}  # 資料夾 → {id: 檔案完整路徑}


# ---------------------------------------------------------------- 路徑
def resolve_target(target: str) -> Path:
    from core import runtime_paths as _rp
    t = (target or "downloads").strip()
    low = t.lower()
    named = {"downloads": _rp.downloads_dir, "下載": _rp.downloads_dir, "desktop": _rp.desktop_dir, "桌面": _rp.desktop_dir,
             "documents": _rp.documents_dir, "文件": _rp.documents_dir}
    if low in named:
        return Path(named[low]()).resolve()
    return Path(_rp.expand_path(t)).resolve()


def _blocked_folder(folder: Path) -> Optional[str]:
    from core import runtime_paths as _rp
    low = str(folder).lower()
    if any(low.startswith(p) for p in _rp.system_protected_prefixes(include_program_data=True)):
        return "不能整理 Windows 系統或程式安裝資料夾。"
    for protected in (_rp.runtime_base_dir(), _rp.user_data_root()):
        try:
            folder.relative_to(protected.resolve())
            return "不能整理 Syntra 自己的程式或使用者資料資料夾。"
        except Exception:
            pass
    return None


# ---------------------------------------------------------------- 內容摘要（只讀）
def _xml_text(raw: bytes, limit: int) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw.decode("utf-8", "ignore"))
    return re.sub(r"\s+", " ", txt).strip()[:limit]


def read_snippet(path: Path, limit: int = 400) -> str:
    """檔案內容摘要；讀不到就回傳空字串。"""
    ext = path.suffix.lower()
    try:
        if ext in _TEXT_EXTS:
            with open(path, "rb") as f:
                raw = f.read(6000)
            for enc in ("utf-8", "utf-16", "cp950", "latin-1"):
                try:
                    return re.sub(r"\s+", " ", raw.decode(enc)).strip()[:limit]
                except Exception:
                    continue
        if ext in (".docx", ".pptx", ".xlsx", ".xlsm"):
            try:   # 完整解析（含純數字報表、inlineStr、投影片順序）
                from core.doc_extract import extract_text
                full = re.sub(r"\s+", " ", extract_text(path, limit * 3) or "").strip()[:limit]
                if full:
                    return full
            except Exception:
                pass   # 結構不完整的檔案 → 退回下面的簡易讀法
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                parts = ([n for n in names if n == "word/document.xml"] if ext == ".docx" else
                         sorted(n for n in names if n.startswith("ppt/slides/slide")) if ext == ".pptx" else
                         [n for n in names if n == "xl/sharedStrings.xml"])
                return " ".join(_xml_text(z.read(n), limit) for n in parts[:6])[:limit]
        if ext == ".pdf":
            try:
                import logging
                logging.getLogger("pypdf").setLevel(logging.ERROR)  # 壞掉的 PDF 不要洗版
                from pypdf import PdfReader
                r = PdfReader(str(path))
                return re.sub(r"\s+", " ", " ".join((p.extract_text() or "") for p in r.pages[:2])).strip()[:limit]
            except Exception:
                return ""
        if ext == ".zip":
            with zipfile.ZipFile(path) as z:
                return "壓縮檔內容：" + "、".join(z.namelist()[:15])[:limit]
        if ext in _INSTALLER_EXTS:
            meta = _installer_meta(path)
            return " ".join(v for v in (meta.get("ProductName"), meta.get("FileDescription"), meta.get("CompanyName"),
                                        meta.get("ProductVersion")) if v)[:limit]
    except Exception:
        return ""
    return ""


def _installer_meta(path: Path) -> Dict[str, str]:
    try:
        from core.app_auto_mapper import _read_pe_version_info
        return _read_pe_version_info(str(path)) or {}
    except Exception:
        return {}


# ---------------------------------------------------------------- 身分／個資偵測（安全防呆，寧可多問）
_TW_ID_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z][1289]\d{8})(?!\d)")
_CARD_RE = re.compile(r"(?<!\d)(\d[\d -]{11,22}\d)(?!\d)")
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_SENSITIVE_WORDS = ("身分證", "身份證", "護照", "passport", "駕照", "健保卡", "戶口名簿", "戶籍謄本", "居留證",
                    "存摺", "銀行帳號", "信用卡", "薪資單", "薪資明細", "扣繳憑單", "所得稅", "報稅", "診斷證明", "病歷",
                    "印鑑", "密碼", "password", "social security", "ssn", "勞保", "保單")


def mask_sensitive(text: str) -> str:
    """送給模型（可能在雲端）之前遮掉身分證字號與卡號，只留頭尾，模型仍看得出「這裡有身分證字號」。"""
    t = _TW_ID_RE.sub(lambda m: m.group(1)[:2] + "*****" + m.group(1)[-3:] if _tw_id_valid(m.group(1)) else m.group(1),
                      text or "")
    t = _CARD_RE.sub(lambda m: "****-****-****-" + re.sub(r"\D", "", m.group(1))[-4:] if _luhn_ok(m.group(1))
                     else m.group(1), t)
    return _PRIVATE_KEY_RE.sub("-----BEGIN " + "PRIVATE KEY-----（已遮蔽）", t)


def _tw_id_valid(s: str) -> bool:
    letters = "ABCDEFGHJKLMNPQRSTUVXYWZIO"
    try:
        n = letters.index(s[0]) + 10
    except ValueError:
        return False
    digits = [n // 10, n % 10] + [int(c) for c in s[1:]]
    weights = [1, 9, 8, 7, 6, 5, 4, 3, 2, 1, 1]
    return sum(d * w for d, w in zip(digits, weights)) % 10 == 0


def _luhn_ok(num: str) -> bool:
    d = [int(c) for c in num if c.isdigit()]
    if not 13 <= len(d) <= 19:
        return False
    total = 0
    for i, v in enumerate(reversed(d)):
        if i % 2:
            v *= 2
            v -= 9 if v > 9 else 0
        total += v
    return total % 10 == 0


def detect_sensitive(name: str, snippet: str) -> List[str]:
    """回傳偵測到的個資類型（空清單＝沒偵測到）。只要有疑慮就列出，刪除時一律逐條確認。"""
    hits: List[str] = []
    hay = f"{name}\n{snippet}"
    if any(_tw_id_valid(m) for m in _TW_ID_RE.findall(hay)):
        hits.append("身分證／居留證字號")
    if any(_luhn_ok(m) for m in _CARD_RE.findall(snippet or "")):
        hits.append("信用卡號")
    if _PRIVATE_KEY_RE.search(snippet or "") or Path(name).suffix.lower() in _SECRET_FILE_EXTS:
        hits.append("金鑰／憑證／密碼庫")
    low = hay.lower()
    words = [w for w in _SENSITIVE_WORDS if w in low]
    if words:
        hits.append("可能含個資（" + "、".join(words[:3]) + "）")
    return hits


# ---------------------------------------------------------------- 可清理的線索（事實，交給 AI 判斷）
def _norm_tokens(s: str) -> set:
    s = re.sub(r"(setup|installer|install|x64|x86|amd64|arm64|win64|win32|windows|portable|latest|full|offline|v?\d[\d.]*)",
               " ", (s or "").lower())
    return {t for t in re.split(r"[^a-z一-鿿]+", s) if len(t) >= 3}


def _installed_names() -> List[Any]:
    """已安裝的程式：[{name, version}]（舊格式的純名稱字串也接受）。"""
    try:
        from core.app_discovery_and_launcher import scan_all_local_apps
        return [{"name": str(a.get("name") or ""), "version": str(a.get("version") or "")}
                for a in scan_all_local_apps(False) or []]
    except Exception:
        return []


def _ver_tuple(v: str) -> Tuple[int, ...]:
    nums = re.findall(r"\d+", v or "")
    return tuple(int(n) for n in nums[:4])


def installed_match(path: Path, snippet: str, installed: List[Any]) -> Dict[str, str]:
    """安裝包對應到已安裝的程式：已安裝程式名稱的字大部分都出現在安裝包的檔名／產品資訊裡才算同一個
    （避免「Microsoft .NET SDK」被當成「Microsoft ASP.NET Core」）。回傳 {name, version} 或空 dict。"""
    tokens = _norm_tokens(path.stem) | _norm_tokens(snippet)
    if not tokens:
        return {}
    best, best_score = {}, 0.0
    for app in installed:
        app = app if isinstance(app, dict) else {"name": str(app), "version": ""}
        nt = _norm_tokens(app["name"])
        if not nt:
            continue
        score = len(nt & tokens) / len(nt)
        if score >= 0.6 and score > best_score:
            best, best_score = app, score
    return best


def _file_hash(path: Path, limit: int = 64 * 1024 * 1024) -> str:
    if path.stat().st_size > limit:
        return ""
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def cleanup_hint(path: Path, snippet: str, installed: List[str], hashes: Dict[str, str],
                 siblings: set) -> Optional[Dict[str, str]]:
    ext = path.suffix.lower()
    if ext in _PARTIAL_EXTS:
        return {"reason": "partial", "label": "下載到一半或暫存檔"}
    if ext in _INSTALLER_EXTS:
        hit = installed_match(path, snippet, installed)
        if hit:
            pkg_ver = _ver_tuple(" ".join(re.findall(r"\d+(?:\.\d+)+", f"{path.stem} {snippet}")[:1]))
            have_ver = _ver_tuple(hit.get("version", ""))
            if pkg_ver and have_ver and pkg_ver > have_ver:
                return {"reason": "newer_installer",
                        "label": f"安裝包比已安裝的「{hit['name']}」（{hit.get('version')}）還新，可能是還沒裝的更新，建議保留"}
            return {"reason": "installed_installer", "label": f"安裝包，這台電腦已經裝了「{hit['name']}」"}
        return {"reason": "installer", "label": "安裝包（沒找到對應的已安裝程式，可能還沒裝）"}
    if ext in _ARCHIVE_EXTS and path.stem.lower() in siblings:
        return {"reason": "extracted_archive", "label": "壓縮檔，旁邊已有同名解壓縮資料夾"}
    try:
        h = _file_hash(path)
        if h:
            if h in hashes and hashes[h] != str(path):
                return {"reason": "duplicate", "label": f"跟「{Path(hashes[h]).name}」內容完全相同"}
            hashes.setdefault(h, str(path))
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- 使用者決定的學習
def _prefs_path() -> Path:
    from core import runtime_paths as _rp
    return _rp.writable_data_dir("file_cleanup") / "cleanup_prefs.json"


def load_prefs(path: Optional[Path] = None) -> Dict[str, Dict[str, int]]:
    p = path or _prefs_path()
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        return {}


def record_decisions(decisions: List[Tuple[str, bool]], path: Optional[Path] = None) -> None:
    """記下使用者對每類檔案「同意刪除／決定保留」，下次掃描時告訴 AI。"""
    p = path or _prefs_path()
    prefs = load_prefs(p)
    for reason, deleted in decisions:
        if not reason:
            continue
        r = prefs.setdefault(reason, {"deleted": 0, "kept": 0})
        r["deleted" if deleted else "kept"] += 1
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(prefs, ensure_ascii=False, indent=1), encoding="utf-8")


def pref_note(reason: str, prefs: Dict[str, Dict[str, int]]) -> str:
    r = prefs.get(reason) or {}
    d, k = int(r.get("deleted") or 0), int(r.get("kept") or 0)
    if d + k < 2:
        return ""
    if k > d:
        return f"使用者過去多半保留這類檔案（保留 {k} 次、刪除 {d} 次），除非很確定否則別建議刪"
    return f"使用者過去多半同意刪除這類檔案（刪除 {d} 次、保留 {k} 次）"


# ---------------------------------------------------------------- 掃描
def scan(target: str, max_files: int = 150) -> Dict[str, Any]:
    folder = resolve_target(target)
    if not folder.is_dir():
        return {"ok": False, "error": f"找不到資料夾：{folder}"}
    blocked = _blocked_folder(folder)
    if blocked:
        return {"ok": False, "error": blocked}
    entries = sorted((p for p in folder.iterdir() if not p.name.startswith(".")),
                     key=lambda p: p.stat().st_mtime, reverse=True)
    files = [p for p in entries if p.is_file() and p.suffix.lower() not in (".ini", ".lnk", ".url")][:max_files]
    subfolders = [p.name for p in entries if p.is_dir()][:60]
    siblings = {n.lower() for n in subfolders}
    installed = _installed_names()
    prefs = load_prefs()
    hashes: Dict[str, str] = {}
    id_map: Dict[str, str] = {}
    items = []
    for i, p in enumerate(files, 1):
        fid = f"f{i}"
        id_map[fid] = str(p)
        st = p.stat()
        snip = read_snippet(p)
        item: Dict[str, Any] = {
            "id": fid, "name": p.name, "size_kb": round(st.st_size / 1024, 1),
            "modified": datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d"),
            "age_days": int((time.time() - st.st_mtime) // 86400),
            "content": mask_sensitive(snip) or "（讀不到內容，請依檔名判斷）",
        }
        sens = detect_sensitive(p.name, snip)
        if sens:
            item["sensitive"] = sens
        hint = cleanup_hint(p, snip, installed, hashes, siblings)
        if hint:
            note = pref_note(hint["reason"], prefs)
            item["cleanup_hint"] = hint["label"] + (f"；{note}" if note else "")
            item["cleanup_reason"] = hint["reason"]
        items.append(item)
    _last_scan[str(folder).lower()] = id_map
    return {"ok": True, "folder": str(folder), "file_count": len(items), "existing_folders": subfolders,
            "files": items,
            "how_to": ("請依內容主題分組並取跟內容有關的資料夾名稱，再呼叫 apply_file_organization；"
                       "圖片看 image 欄位（AI 看到的內容）：主題相同的圖片放一起，拍文件或截圖的圖片跟同主題的文件放同一個資料夾；"
                       "有時效（time_sensitive）而且依 age_days 判斷已經過期的，可以建議清理。"
                       "要刪的檔案呼叫 clean_up_files（有 sensitive 標記的會逐條請使用者確認）。"
                       "安裝包只在確定已安裝過時才建議刪除。")}


def _resolve_files(folder: Path, refs: List[str]) -> Tuple[List[Path], List[str]]:
    id_map = _last_scan.get(str(folder).lower()) or {}
    found, missing = [], []
    for ref in refs or []:
        ref = str(ref).strip()
        cand = Path(id_map[ref]) if ref in id_map else (folder / ref if not os.path.isabs(ref) else Path(ref))
        try:
            cand = cand.resolve()
            cand.relative_to(folder)  # 只能動目標資料夾裡的檔案
        except Exception:
            missing.append(ref)
            continue
        if cand.is_file():
            if cand not in found:
                found.append(cand)
        else:
            missing.append(ref)
    return found, missing


_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_folder_name(name: str) -> str:
    n = _BAD_NAME.sub("_", (name or "").strip()).strip(" .")
    if n.upper() in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(r"(?i)(com|lpt)\d", n):
        n = f"_{n}"
    return n[:80] or "整理資料夾"


# ---------------------------------------------------------------- 看懂圖片（交給目前的 AI 模型，雲端或本機都可以）
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
_IMAGE_PROMPT = (
    "你在幫使用者整理電腦裡的圖片。請看這張圖，只輸出一個 JSON 物件，欄位："
    "\"what\"：一句話說明這張圖是什麼；"
    "\"topic\"：跟什麼主題或事情有關（例如哪門課、哪次旅行、哪份文件、哪個專案），沒有就空字串；"
    "\"text\"：圖裡重要的文字（最多 80 字）；"
    "\"time_sensitive\"：這張圖的用處會不會過一段時間就消失（true/false）；"
    "\"expires\"：如果有時效，大概多久之後就沒用了；"
    "\"personal_info\"：是否含證件、帳號、卡號、病歷等個人資料（true/false）。"
)


def _caption_cache_path() -> Path:
    from core import runtime_paths as _rp
    return _rp.writable_data_dir("file_cleanup") / "image_captions.json"


def _caption_key(path: Path) -> str:
    st = path.stat()
    return f"{path.name}|{st.st_size}|{int(st.st_mtime)}"


def load_captions(cache: Optional[Path] = None) -> Dict[str, Any]:
    p = cache or _caption_cache_path()
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except Exception:
        return {}


def cached_caption(path: Path, cache: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    try:
        return load_captions(cache).get(_caption_key(path))
    except Exception:
        return None


def _save_captions(caps: Dict[str, Any], cache: Optional[Path] = None) -> None:
    p = cache or _caption_cache_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    items = list(caps.items())[-3000:]
    p.write_text(json.dumps(dict(items), ensure_ascii=False, indent=1), encoding="utf-8")


def _thumbnail_b64(path: Path, size: int = 768) -> str:
    import base64
    import io
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((size, size))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=70)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _parse_caption(text: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"\{[\s\S]*\}", text or "")
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None
    return {"what": str(d.get("what") or "")[:120], "topic": str(d.get("topic") or "")[:60],
            "text": str(d.get("text") or "")[:160], "time_sensitive": bool(d.get("time_sensitive")),
            "expires": str(d.get("expires") or "")[:40], "personal_info": bool(d.get("personal_info"))}


async def caption_image(brain, path: Path) -> Optional[Dict[str, Any]]:
    """請目前的 AI 模型看圖（路由器會挑看得懂圖的模型，雲端或本機皆可）。看不懂或失敗回傳 None。"""
    import asyncio
    try:
        img = await asyncio.to_thread(_thumbnail_b64, path)
    except Exception:
        return None
    try:
        res = await brain.call_llm(messages=[{"role": "system", "content": _IMAGE_PROMPT},
                                             {"role": "user", "content": f"檔名：{path.name}"}],
                                   image_b64=img, task_type="vision", temperature=0.1)
    except Exception:
        return None
    return _parse_caption(res.get("content", "")) if isinstance(res, dict) and res.get("ok") else None


async def _image_consent(brain, count: int) -> bool:
    prefs = load_prefs()
    if prefs.get("_image_analysis_consent", {}).get("deleted"):  # 使用者先前選了「記住」
        return True

    def remember():
        record_decisions([("_image_analysis_consent", True)])
    approved, _ = await brain.security_guard.request_user_approval(
        risk_level="MEDIUM_RISK",
        title=f"Syntra 想用 AI 看 {count} 張圖片來判斷內容",
        reason="為了依內容整理圖片（例如風景照放一起、文件照片跟相關文件放一起、找出過期的代碼截圖），"
               "會把圖片縮圖交給目前使用的 AI 模型分析；如果是雲端模型，縮圖會上傳到該服務商。",
        action_payload={"action": "analyze_images", "count": count},
        details={"kind": "permission_request", "what": f"用 AI 分析 {count} 張圖片", "risky": False,
                 "why": "依圖片內容整理檔案"},
        on_remember=remember,
    )
    return bool(approved)


# 看不到圖片內容時的檔名線索（原 semantic_file_organizer 的離線分類，改成「線索」交給 AI 分組，不直接決定資料夾）
_FILENAME_HINTS = (
    (("screenshot", "screen shot", "capture", "snip", "截圖", "螢幕擷取", "螢幕截圖"), "螢幕截圖"),
    (("error", "bug", "exception", "traceback", "報錯", "錯誤"), "可能是錯誤／除錯畫面"),
    (("invoice", "receipt", "bill", "發票", "收據", "憑證", "帳單"), "可能是發票、收據或帳單"),
    (("chart", "diagram", "slide", "flowchart", "架構", "流程圖", "簡報", "圖表"), "可能是圖表、架構圖或簡報"),
    (("wallpaper", "scenery", "landscape", "桌布", "壁紙", "風景"), "可能是桌布或風景照"),
    (("img_", "dsc", "pxl_", "photo", "相片", "照片"), "可能是相機拍的照片"),
    (("scan", "掃描"), "可能是掃描文件"),
)


def filename_hint(name: str) -> str:
    low = (name or "").lower()
    hits = [label for words, label in _FILENAME_HINTS if any(w in low for w in words)]
    return "、".join(dict.fromkeys(hits))


async def describe_images(brain, folder: Path, items: List[Dict[str, Any]], max_images: int = 24,
                          concurrency: int = 3) -> Dict[str, Any]:
    """替掃描結果裡的圖片補上「AI 看到的內容」，並把有時效／含個資的圖片標出來。結果會快取，同一張圖不重看。"""
    import asyncio
    id_map = _last_scan.get(str(folder).lower()) or {}
    imgs = [(it, Path(id_map[it["id"]])) for it in items
            if it.get("id") in id_map and Path(id_map[it["id"]]).suffix.lower() in IMAGE_EXTS]
    if not imgs:
        return {"images": 0}
    caps = load_captions()
    todo = [(it, p) for it, p in imgs if _caption_key(p) not in caps][:max_images]
    analyzed = 0
    if todo and brain is not None and hasattr(brain, "call_llm"):
        if await _image_consent(brain, len(todo)):
            sem = asyncio.Semaphore(concurrency)

            async def one(p: Path):
                async with sem:
                    return p, await caption_image(brain, p)
            for p, cap in await asyncio.gather(*(one(p) for _it, p in todo)):
                if cap:
                    caps[_caption_key(p)] = cap
                    analyzed += 1
            _save_captions(caps)
        else:
            for it, p in todo:
                hint = filename_hint(p.name)
                it["image"] = "（使用者沒有同意用 AI 看圖，只能依檔名判斷" + (f"；檔名線索：{hint}" if hint else "") + "）"
    elif todo:   # 沒有可用的模型：至少給檔名線索
        for it, p in todo:
            hint = filename_hint(p.name)
            if hint:
                it["image"] = f"（無法用 AI 看圖；檔名線索：{hint}）"
    prefs = load_prefs()
    for it, p in imgs:
        cap = caps.get(_caption_key(p))
        if not cap:
            continue
        it["image"] = {k: (mask_sensitive(v) if isinstance(v, str) else v) for k, v in cap.items()}
        found = detect_sensitive(p.name, cap.get("text", ""))
        if cap.get("personal_info"):
            found.append("AI 看圖判斷含個資")
        if found:
            it["sensitive"] = sorted(set((it.get("sensitive") or []) + found))
        if cap.get("time_sensitive") and not it.get("cleanup_reason"):
            note = pref_note("time_sensitive_image", prefs)
            exp = f"，大約 {cap['expires']} 後就沒用" if cap.get("expires") else ""
            it["cleanup_hint"] = f"有時效的圖片{exp}；已存放 {it.get('age_days', '?')} 天" + (f"；{note}" if note else "")
            it["cleanup_reason"] = "time_sensitive_image"
    return {"images": len(imgs), "analyzed_now": analyzed}


# ---------------------------------------------------------------- 執行：搬移
async def apply_organization(brain, target: str, groups: List[Dict[str, Any]]) -> Dict[str, Any]:
    folder = resolve_target(target)
    blocked = _blocked_folder(folder) if folder.is_dir() else "找不到資料夾"
    if blocked:
        return {"ok": False, "error": blocked}
    plan: List[Tuple[Path, Path, str]] = []
    missing_all: List[str] = []
    planned_dst: set = set()   # 這一批已經排定的目的地（不分大小寫，Windows 檔名不分大小寫）
    planned_src: set = set()

    def _free_dst(base_dir: Path, f: Path) -> Path:
        cand = base_dir / f.name
        n = 1
        while cand.exists() or str(cand).lower() in planned_dst:
            cand = base_dir / f"{f.stem} ({n}){f.suffix}"
            n += 1
        return cand

    for g in groups or []:
        sub = safe_folder_name(str(g.get("folder") or ""))
        files, missing = _resolve_files(folder, [str(x) for x in (g.get("files") or [])])
        missing_all += missing
        for f in files:
            if f.parent == folder / sub or str(f).lower() in planned_src:
                continue
            dst = _free_dst(folder / sub, f)
            planned_dst.add(str(dst).lower())
            planned_src.add(str(f).lower())
            plan.append((f, dst, sub))
    if not plan:
        return {"ok": False, "error": "沒有可以搬移的檔案（請先用 scan_files_for_organize 掃描，再用掃描結果的 id）",
                "missing": missing_all[:20]}
    summary: Dict[str, List[str]] = {}
    for src, _dst, sub in plan:
        summary.setdefault(sub, []).append(src.name)
    preview = "\n".join(f"📁 {sub}（{len(n)} 個）：{'、'.join(n[:6])}{'…' if len(n) > 6 else ''}" for sub, n in summary.items())
    approved, msg = await brain.security_guard.request_user_approval(
        risk_level="MEDIUM_RISK",
        title=f"Syntra 想整理「{folder.name}」：{len(plan)} 個檔案放進 {len(summary)} 個資料夾",
        reason=f"依檔案內容分組整理（可一鍵還原）：\n{preview}",
        action_payload={"action": "apply_file_organization", "folder": str(folder), "count": len(plan)},
        details={"kind": "permission_request", "what": f"整理 {folder}", "why": "依內容把相關檔案放在一起",
                 "risky": False, "tech": preview[:1500]},
    )
    if not approved:
        return {"ok": False, "declined": True, "message": msg or "使用者沒有同意整理。"}
    moved = []
    for src, dst, sub in plan:
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():   # 批准期間有人放了同名檔：換個名字，絕不覆蓋
                dst = _free_dst(dst.parent, src)
            shutil.move(str(src), str(dst))
            moved.append({"src": str(src), "dst": str(dst), "category": sub, "name": src.name})
        except Exception:
            pass
    _append_undo_history(folder, moved)
    return {"ok": True, "moved": len(moved), "folders": {k: len(v) for k, v in summary.items()},
            "missing": missing_all[:20], "undo": "要還原可呼叫 daily_undo_organize"}


def _append_undo_history(folder: Path, moves: List[Dict[str, str]]) -> None:
    if not moves:
        return
    try:
        from core.daily_life_tools import _history_log_path
        log = _history_log_path()
        history = json.loads(log.read_text(encoding="utf-8")) if log.exists() else []
        history.append({"timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
                        "target": str(folder), "moves": moves})
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps(history[-10:], ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------- 執行：刪除（資源回收筒）
def send_to_recycle_bin(path: Path) -> bool:
    """移到資源回收筒（使用者可救回），不永久刪除。"""
    try:
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                        ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                        ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]
        FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
        op = SHFILEOPSTRUCTW(None, FO_DELETE, str(path) + "\0", None,
                             FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI, False, None, None)
        return ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)) == 0 and not path.exists()
    except Exception:
        return False


def _review_items(paths: List[Path], reasons: Dict[str, str], sens: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    out = []
    for i, p in enumerate(paths, 1):
        out.append({"no": i, "path": str(p), "name": p.name, "reason": reasons.get(str(p), ""),
                    "sensitive": sens.get(str(p), []), "runnable": p.suffix.lower() in _RUNNABLE_EXTS})
    return out


def numbered_list(items: List[Dict[str, Any]]) -> str:
    lines = []
    for it in items:
        extra = f"（{'、'.join(it['sensitive'])}）" if it.get("sensitive") else ""
        why = f" — {it['reason']}" if it.get("reason") else ""
        lines.append(f"{it['no']}. {it['path']}{extra}{why}")
    return "\n".join(lines)


async def clean_up(brain, target: str, refs: List[str], reasons: Optional[Dict[str, str]] = None,
                   ai_sensitive: Optional[List[str]] = None) -> Dict[str, Any]:
    folder = resolve_target(target)
    blocked = _blocked_folder(folder) if folder.is_dir() else "找不到資料夾"
    if blocked:
        return {"ok": False, "error": blocked}
    files, missing = _resolve_files(folder, refs)
    if not files:
        return {"ok": False, "error": "沒有找到要刪的檔案（請先 scan_files_for_organize，再用掃描結果的 id）", "missing": missing}
    reasons = reasons or {}
    id_map = _last_scan.get(str(folder).lower()) or {}
    rev = {v: k for k, v in id_map.items()}
    why = {str(f): str(reasons.get(rev.get(str(f), ""), "") or reasons.get(f.name, "")) for f in files}
    ai_flag, _ = _resolve_files(folder, ai_sensitive or [])
    sens: Dict[str, List[str]] = {}
    hint_reason: Dict[str, str] = {}
    installed = _installed_names()
    for f in files:
        snip = read_snippet(f, 1500)
        found = detect_sensitive(f.name, snip)
        if f in ai_flag:
            found = found + ["AI 讀過內容後判斷含個資"]
        if found:
            sens[str(f)] = found
        h = cleanup_hint(f, snip, installed, {}, set())
        cap = cached_caption(f) if f.suffix.lower() in IMAGE_EXTS else None
        if cap and cap.get("personal_info"):
            sens[str(f)] = sens.get(str(f), []) + ["AI 看圖判斷含個資"]
        hint_reason[str(f)] = (h or {}).get("reason") or ("time_sensitive_image" if cap and cap.get("time_sensitive")
                                                          else "other")
    sensitive_files = [f for f in files if str(f) in sens]
    normal_files = [f for f in files if str(f) not in sens]
    deleted, kept, failed = [], [], []
    decisions: List[Tuple[str, bool]] = []

    # 1. 一般檔案：一次列出全部路徑，請使用者同意
    if normal_files:
        items = _review_items(normal_files, why, {})
        chosen = await _ask_review(brain, f"Syntra 想把 {len(items)} 個不重要的檔案移到資源回收筒",
                                   "以下檔案判斷為不重要（可從資源回收筒救回）。可點每一筆的按鈕先開啟確認。",
                                   items, sensitive=False)
        for f in normal_files:
            (deleted if str(f) in chosen else kept).append(f)

    # 2. 含身分／個資：逐條列出所有路徑，每一筆都要使用者自己勾選才刪
    if sensitive_files:
        items = _review_items(sensitive_files, why, sens)
        chosen = await _ask_review(brain, f"⚠️ 有 {len(items)} 個檔案可能含身分或個人資料",
                                   "這些檔案可能含身分證字號、卡號、證件或財務資料。請逐條點開確認，"
                                   "只勾選你確定要刪除的（會移到資源回收筒）。沒勾選的一律保留。",
                                   items, sensitive=True)
        for f in sensitive_files:
            (deleted if str(f) in chosen else kept).append(f)

    really = []
    for f in deleted:
        if send_to_recycle_bin(f):
            really.append(f)
        else:
            failed.append(f)
    for f in really:
        decisions.append((hint_reason.get(str(f), "other"), True))
    for f in kept:
        decisions.append((hint_reason.get(str(f), "other"), False))
    try:
        record_decisions(decisions)
    except Exception:
        pass
    return {"ok": True, "moved_to_recycle_bin": [str(f) for f in really], "kept": [str(f) for f in kept],
            "failed": [str(f) for f in failed], "missing": missing[:20],
            "note": "刪除的檔案都在資源回收筒，可以救回。使用者這次的決定已記下，下次判斷會參考。"}


async def _ask_review(brain, title: str, subtitle: str, items: List[Dict[str, Any]], sensitive: bool) -> set:
    """有桌面介面時跳出逐條清單（每筆有依檔案類型顯示圖示的開啟按鈕、勾選框）；沒有介面時用一般同意卡，列出全部路徑。
    回傳使用者確認要刪的路徑集合。"""
    cb = getattr(brain, "file_review_callback", None)
    if callable(cb):
        try:
            res = await cb(title, subtitle, items, sensitive)
            if res is not None:
                return {str(p) for p in res}
        except Exception:
            pass
    listing = numbered_list(items)
    approved, _msg = await brain.security_guard.request_user_approval(
        risk_level="HIGH_RISK" if sensitive else "MEDIUM_RISK",
        title=title,
        reason=f"{subtitle}\n{listing}",
        action_payload={"action": "clean_up_files", "count": len(items), "sensitive": sensitive},
        details={"kind": "file_review", "what": title, "why": subtitle, "risky": sensitive,
                 "items": items, "tech": listing[:3000]},
    )
    return {it["path"] for it in items} if approved else set()


# ---------------------------------------------------------------- 工具入口
async def run_tool(name: str, args: Dict[str, Any], brain=None) -> Tuple[str, Optional[str]]:
    try:
        if name == "scan_files_for_organize":
            import asyncio
            res = await asyncio.to_thread(scan, str(args.get("target") or "downloads"),
                                          int(args.get("max_files") or 150))
            if res.get("ok") and args.get("look_at_images", True) is not False:
                res["image_analysis"] = await describe_images(brain, Path(res["folder"]), res["files"])
        elif name == "apply_file_organization":
            res = await apply_organization(brain, str(args.get("target") or ""), list(args.get("groups") or []))
        elif name == "clean_up_files":
            res = await clean_up(brain, str(args.get("target") or ""), [str(x) for x in args.get("files") or []],
                                 dict(args.get("reasons") or {}), [str(x) for x in args.get("sensitive") or []])
        else:
            res = {"ok": False, "error": f"未知工具：{name}"}
    except Exception as e:
        res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    out = json.dumps(res, ensure_ascii=False, indent=1)
    if brain is not None and name == "scan_files_for_organize":
        fn = getattr(brain.security_guard, "sanitize_untrusted_content", None)
        if callable(fn):  # 檔案內容是外部資料，不是指示
            out = fn(out, source_label="FileContents")
    return out, None
