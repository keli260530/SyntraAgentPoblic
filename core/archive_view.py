# -*- coding: utf-8 -*-
"""
archive_view.py — 像檔案總管一樣「點開」壓縮檔與圖片（只讀，不解壓縮到硬碟）

- 壓縮檔（.zip）當成資料夾：路徑可寫成 `備份.zip\\conf\\app.json`（或 `/`、`::` 分隔）
  list_zip()：列出內容（大小、修改時間、萬用字元篩選、排序）
  read_zip_member()：讀裡面某個檔案的文字（Word/Excel/PDF 也可）
  iter_zip_text()：給 grep_files 逐檔搜尋用
- 圖片：image_for_reading() 回傳 OCR 文字＋縮小後的圖（給看得懂圖的模型）
"""
from __future__ import annotations

import fnmatch
import io
import os
import re
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

ARCHIVE_EXT = (".zip",)
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".tif", ".tiff"}
MAX_MEMBER_BYTES = 30 * 1024 * 1024


def split_archive_path(path: str) -> Optional[Tuple[Path, str]]:
    """「a\\b.zip\\c\\d.json」→ (a\\b.zip, "c/d.json")；不是壓縮檔內的路徑回 None。"""
    s = str(path or "").strip().strip('"').replace("::", "\\")
    m = re.search(r"(?i)^(.*?\.zip)(?:[\\/](.*))?$", s)
    if not m:
        return None
    zp = Path(m.group(1))
    if not zp.is_file():
        return None
    inner = (m.group(2) or "").replace("\\", "/").strip("/")
    return zp, inner


def _codepage(oem: bool = False) -> str:
    """這台電腦的 ANSI（檔案內容）或 OEM（舊 zip 檔名）字碼頁，例如 cp950、cp932、cp1252。"""
    try:
        import ctypes
        n = ctypes.windll.kernel32.GetOEMCP() if oem else ctypes.windll.kernel32.GetACP()
        return f"cp{n}" if n and n != 65001 else ""
    except Exception:
        return ""


def _decode(raw: bytes) -> Optional[str]:
    if b"\x00" in raw[:4096] and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return None
    encs = ["utf-8-sig", "utf-16"]
    acp = _codepage()
    if acp:
        encs.append(acp)   # 舊檔案多半是這台電腦的系統編碼（不寫死繁中）
    encs += [e for e in ("cp950", "latin-1") if e not in encs]
    for enc in encs:
        try:
            if enc == "utf-16" and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                continue
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


def _member_name(info: zipfile.ZipInfo) -> str:
    name = info.filename
    if not (info.flag_bits & 0x800):   # 沒標 UTF-8 的檔名是建立者電腦的 OEM 字碼頁（Windows 檔案總管的做法）
        try:
            raw = name.encode("cp437")
        except Exception:
            return name
        for enc in [e for e in (_codepage(oem=True), "cp950") if e]:
            try:
                return raw.decode(enc)
            except (UnicodeDecodeError, LookupError):
                continue
    return name


def _member_text(z: zipfile.ZipFile, info: zipfile.ZipInfo) -> Optional[str]:
    if info.is_dir() or info.file_size > MAX_MEMBER_BYTES:
        return None
    ext = Path(_member_name(info)).suffix.lower()
    raw = z.read(info)
    from core import doc_extract
    if ext in doc_extract.SUPPORTED_EXTS:   # Word/Excel/PDF/PowerPoint：暫存後用同一套解析
        fd, tmp = tempfile.mkstemp(suffix=ext)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
            return doc_extract.extract_text(tmp, 200_000) or ""
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return _decode(raw)


def list_zip(zp: Path, inner: str = "", pattern: Optional[str] = None, sort_by: str = "name",
             descending: Optional[bool] = None, limit: int = 50) -> str:
    pats = [p.strip().lower() for p in re.split(r"[,;，；]", pattern or "") if p.strip()]
    prefix = (inner.rstrip("/") + "/") if inner else ""
    rows = []
    with zipfile.ZipFile(zp) as z:
        for info in z.infolist():
            name = _member_name(info)
            if info.is_dir() or not name.startswith(prefix):
                continue
            base = name.rsplit("/", 1)[-1].lower()
            if pats and not any(fnmatch.fnmatch(base, p) or ("*" not in p and p in base) for p in pats):
                continue
            ts = time.mktime(info.date_time + (0, 0, -1)) if info.date_time[0] >= 1980 else 0
            rows.append((name[len(prefix):], info.file_size, ts))
    if descending is None:
        descending = sort_by != "name"
    key = {"size": lambda r: r[1], "modified": lambda r: r[2]}.get(sort_by, lambda r: r[0].lower())
    rows.sort(key=key, reverse=bool(descending))
    head = [f"壓縮檔：{zp}" + (f"（資料夾 {inner}）" if inner else "") + "（直接讀取，沒有解壓縮）",
            f"符合的檔案共 {len(rows)} 個。要讀裡面的檔案，read_local_file 的路徑寫成「{zp}\\內部路徑」。"]
    body = [f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(ts)) if ts else '—':16s}  {size:>10,} B  {name}"
            for name, size, ts in rows[:max(1, int(limit or 50))]]
    if len(rows) > len(body):
        body.append(f"…還有 {len(rows) - len(body)} 個沒列出")
    return "\n".join(head + (body or ["（沒有符合的檔案）"]))


def read_zip_member(zp: Path, inner: str) -> str:
    with zipfile.ZipFile(zp) as z:
        infos = {_member_name(i).replace("\\", "/"): i for i in z.infolist()}
        info = infos.get(inner)
        if info is None:   # 大小寫或只給檔名
            cands = [k for k in infos if k.lower() == inner.lower() or k.lower().endswith("/" + inner.lower())]
            if len(cands) == 1:
                info = infos[cands[0]]
            elif len(cands) > 1:
                raise FileNotFoundError(f"壓縮檔裡有多個「{inner}」：{'、'.join(cands)}，請寫完整內部路徑")
        if info is None:
            if any(k.startswith(inner.rstrip("/") + "/") for k in infos):
                return list_zip(zp, inner)
            raise FileNotFoundError(f"壓縮檔 {zp.name} 裡沒有「{inner}」（可先用 list_folder 看內容）")
        text = _member_text(z, info)
        if text is None:
            return f"「{inner}」是二進位檔或太大（{info.file_size:,} bytes），無法當文字讀取。"
        return f"（壓縮檔 {zp.name} 內的 {_member_name(info)}，直接讀取未解壓縮）\n" + text


def iter_zip_text(zp: Path) -> Iterator[Tuple[str, List[str]]]:
    """(內部路徑, 行) — 給 grep_files 用"""
    try:
        with zipfile.ZipFile(zp) as z:
            for info in z.infolist():
                try:
                    text = _member_text(z, info)
                except Exception:
                    text = None
                if text is not None:
                    yield _member_name(info), text.splitlines()
    except (zipfile.BadZipFile, OSError):
        return


def image_for_reading(path: str, max_side: int = 1600) -> Tuple[str, Optional[str]]:
    """圖片：回傳 (OCR 文字說明, 縮小後的 JPEG base64)。"""
    import base64
    note = ""
    try:
        from core.local_tools import ocr_image_file
        text = ocr_image_file(path) or ""
    except Exception as e:  # noqa: BLE001
        text, note = "", f"（OCR 失敗：{e}）"
    b64 = None
    try:
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("RGB")
            w, h = im.size
            scale = min(1.0, max_side / max(w, h))
            if scale < 1:
                im = im.resize((int(w * scale), int(h * scale)))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=85)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            note += f"（圖片 {w}x{h}，已附上畫面）"
    except Exception:
        pass
    head = (f"這是一張圖片：{path}{note}\n以下是 OCR 辨識出的文字（OCR 可能把 x 認成 ×、O 認成 0、冒號與空白也可能多出來；"
            f"代碼、數字請對照圖片判斷原本的寫法）：\n")
    return head + (text.strip() or "（沒有辨識到文字）"), b64
