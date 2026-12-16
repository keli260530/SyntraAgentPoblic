# -*- coding: utf-8 -*-
"""
文件文字擷取（只讀、不需安裝 Office、不需 openpyxl）：

- .pdf   ：pypdf 逐頁擷取，標上頁碼
- .docx  ：段落與表格（表格欄位用 | 分隔）
- .pptx  ：依投影片編號順序（slide2 不會排在 slide10 後面），含備忘稿
- .xlsx/.xlsm：每個工作表逐列輸出；同時處理 sharedStrings、inlineStr、純數字、布林、公式結果
                （舊做法只讀 sharedStrings.xml，純數值報表會讀出空白）

全部回傳純文字；遇到加密或壞掉的檔案丟出例外，讓呼叫端回報原因。
"""
from __future__ import annotations

import re
import zipfile
from pathlib import Path
from typing import Dict, List, Optional
from xml.etree import ElementTree as ET

SUPPORTED_EXTS = {".pdf", ".docx", ".pptx", ".xlsx", ".xlsm"}

_NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}


def _num_key(name: str) -> int:
    m = re.search(r"(\d+)\.xml$", name)
    return int(m.group(1)) if m else 0


# ---------------------------------------------------------------- PDF
def pdf_text(path: Path, max_chars: int, max_pages: int = 200) -> str:
    import logging
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    from pypdf import PdfReader
    r = PdfReader(str(path))
    if r.is_encrypted:
        try:
            r.decrypt("")
        except Exception:
            raise ValueError("PDF 有密碼保護，無法讀取")
    out: List[str] = []
    total = 0
    n = len(r.pages)
    for i, page in enumerate(r.pages[:max_pages]):
        txt = (page.extract_text() or "").strip()
        if txt:
            out.append(f"--- 第 {i + 1}/{n} 頁 ---\n{txt}")
            total += len(txt)
        if total >= max_chars:
            break
    if not out:
        return f"（這份 PDF 共 {n} 頁，但沒有可擷取的文字，可能是掃描圖片；可改用 ocr_screen 開啟後辨識）"
    return "\n".join(out)


# ---------------------------------------------------------------- Word
def docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    body = root.find("w:body", _NS)
    lines: List[str] = []
    if body is None:
        return ""
    for el in body:
        tag = el.tag.split("}")[-1]
        if tag == "p":
            t = "".join(x.text or "" for x in el.iter(f"{{{_NS['w']}}}t"))
            lines.append(t)
        elif tag == "tbl":
            for tr in el.iter(f"{{{_NS['w']}}}tr"):
                cells = []
                for tc in tr.findall("w:tc", _NS):
                    cells.append(" ".join("".join(x.text or "" for x in p.iter(f"{{{_NS['w']}}}t"))
                                          for p in tc.findall("w:p", _NS)).strip())
                lines.append(" | ".join(cells))
    return "\n".join(lines).strip()


# ---------------------------------------------------------------- PowerPoint
def pptx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        slides = sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)), key=_num_key)
        out: List[str] = []
        for n in slides:
            root = ET.fromstring(z.read(n))
            paras = []
            for p in root.iter(f"{{{_NS['a']}}}p"):
                t = "".join(x.text or "" for x in p.iter(f"{{{_NS['a']}}}t")).strip()
                if t:
                    paras.append(t)
            # 備忘稿檔案編號不一定等於投影片編號，要從這張投影片的關聯檔找
            note_name = ""
            rel_name = n.replace("ppt/slides/", "ppt/slides/_rels/") + ".rels"
            if rel_name in names:
                for rel in ET.fromstring(z.read(rel_name)).findall("rel:Relationship", _NS):
                    if (rel.get("Type") or "").endswith("/notesSlide"):
                        tgt = rel.get("Target") or ""
                        note_name = "ppt/" + tgt.split("../", 1)[-1] if tgt.startswith("../") else tgt.lstrip("/")
                        break
            notes = ""
            if note_name in names:
                nr = ET.fromstring(z.read(note_name))
                notes = " ".join((x.text or "") for x in nr.iter(f"{{{_NS['a']}}}t")).strip()
            block = f"--- 投影片 {_num_key(n)} ---\n" + "\n".join(paras)
            if notes:
                block += f"\n（備忘稿）{notes}"
            out.append(block)
    return "\n".join(out).strip()


# ---------------------------------------------------------------- Excel
def _col_index(ref: str) -> int:
    m = re.match(r"([A-Z]+)", ref or "")
    if not m:
        return 0
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def xlsx_sheets(path: Path, max_rows: int = 2000, max_cols: int = 60) -> Dict[str, List[List[str]]]:
    """回傳 {工作表名稱: [[儲存格文字...], ...]}。"""
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        shared: List[str] = []
        if "xl/sharedStrings.xml" in names:
            sroot = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in sroot.findall("s:si", _NS):
                shared.append("".join(t.text or "" for t in si.iter(f"{{{_NS['s']}}}t")))
        # 工作表名稱 → 檔案（依 workbook.xml 的順序）
        order: List[tuple] = []
        try:
            wb = ET.fromstring(z.read("xl/workbook.xml"))
            rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
            target = {r.get("Id"): r.get("Target") for r in rels.findall("rel:Relationship", _NS)}
            for sh in wb.iter(f"{{{_NS['s']}}}sheet"):
                rid = sh.get(f"{{{_NS['r']}}}id")
                tgt = (target.get(rid) or "").lstrip("/")
                tgt = tgt if tgt.startswith("xl/") else "xl/" + tgt
                order.append((sh.get("name") or tgt, tgt))
        except Exception:
            order = [(n, n) for n in sorted((n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)),
                                            key=_num_key)]
        out: Dict[str, List[List[str]]] = {}
        for sheet_name, fname in order:
            if fname not in names:
                continue
            root = ET.fromstring(z.read(fname))
            rows: List[List[str]] = []
            for row in root.iter(f"{{{_NS['s']}}}row"):
                if len(rows) >= max_rows:
                    break
                cells: Dict[int, str] = {}
                for c in row.findall("s:c", _NS):
                    idx = _col_index(c.get("r") or "")
                    if idx >= max_cols:
                        continue
                    typ = c.get("t") or "n"
                    v = c.find("s:v", _NS)
                    if typ == "s" and v is not None and (v.text or "").isdigit():
                        i = int(v.text)
                        val = shared[i] if i < len(shared) else ""
                    elif typ == "inlineStr":
                        val = "".join(t.text or "" for t in c.iter(f"{{{_NS['s']}}}t"))
                    elif typ == "b" and v is not None:
                        val = "TRUE" if v.text == "1" else "FALSE"
                    else:
                        val = (v.text or "") if v is not None else ""
                        if val and re.fullmatch(r"-?\d+\.\d{6,}", val):
                            # 只去掉浮點誤差（0.30000000000000004），不能用 .6g：大數會變成 1.23457e+06、精度也會掉
                            val = f"{round(float(val), 10):.10f}".rstrip("0").rstrip(".")
                    if val != "":
                        cells[idx] = val
                if cells:
                    width = max(cells) + 1
                    rows.append([cells.get(i, "") for i in range(width)])
            out[sheet_name] = rows
        return out


def xlsx_text(path: Path, max_chars: int) -> str:
    sheets = xlsx_sheets(path)
    out: List[str] = []
    total = 0
    for name, rows in sheets.items():
        out.append(f"--- 工作表「{name}」（{len(rows)} 列）---")
        for r in rows:
            line = " | ".join(r)
            out.append(line)
            total += len(line)
            if total >= max_chars:
                break
        if total >= max_chars:
            break
    return "\n".join(out).strip()


# ---------------------------------------------------------------- 統一入口
def extract_text(path, max_chars: int = 20_000) -> Optional[str]:
    """支援的格式回傳文字；不支援的格式回傳 None。"""
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".pdf":
        return pdf_text(p, max_chars)
    if ext == ".docx":
        return docx_text(p)
    if ext == ".pptx":
        return pptx_text(p)
    if ext in (".xlsx", ".xlsm"):
        return xlsx_text(p, max_chars)
    return None
