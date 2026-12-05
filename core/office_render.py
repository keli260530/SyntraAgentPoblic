# -*- coding: utf-8 -*-
"""
把模型寫的 Markdown（標題、表格、清單、粗體）變成 Office 裡真正的格式。

模型（不論雲端或本機）寫文件時很自然會輸出 Markdown；如果原樣打進 Word，
使用者會看到一堆 #、|、--- 符號。這裡只是「解析一種標準格式」，不判斷內容意思：
- Word：用 Word 自己的自動化介面在游標位置插入真的標題樣式、表格（含框線）、項目清單、粗體。
- Excel：表格轉成「同列 Tab 分隔、換列換行」，貼上後每格各自一個儲存格。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_HR = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_BOLD = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_FENCE = re.compile(r"^\s*(```|~~~)")

# Word 內建樣式代碼（WdBuiltinStyle，跟介面語言無關）
_WD_NORMAL, _WD_LIST_BULLET, _WD_LIST_NUMBER = -1, -49, -50


def looks_like_markdown(text: str) -> bool:
    """有 Markdown 的結構（表格分隔列、# 標題、兩行以上的清單、**粗體**）才算。"""
    lines = (text or "").splitlines()
    if any(_TABLE_SEP.match(l) for l in lines) and any(l.strip().startswith("|") for l in lines):
        return True
    if any(_HEADING.match(l) for l in lines):
        return True
    if sum(1 for l in lines if _BULLET.match(l)) >= 2 and _BOLD.search(text or ""):
        return True
    return bool(_BOLD.search(text or "")) and len(lines) > 1


def _cells(line: str) -> List[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def strip_inline(s: str) -> str:
    s = _BOLD.sub(lambda m: m.group(1) or m.group(2), s or "")
    return re.sub(r"`([^`]*)`", r"\1", s)


def parse(text: str) -> List[Dict[str, Any]]:
    """切成區塊：heading / para / bullet / number / table / hr。"""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    blocks: List[Dict[str, Any]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        # 程式碼／預排文字區塊（``` … ```）：原樣保留，用等寬字型
        if _FENCE.match(line):
            fence = _FENCE.match(line).group(1)
            body = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(fence):
                body.append(lines[i])
                i += 1
            i += 1
            blocks.append({"type": "code", "text": "\n".join(body)})
            continue
        # 表格：這一行有 |，下一行是分隔列
        if "|" in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]):
            header = _cells(line)
            rows = [header]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(_cells(lines[i]))
                i += 1
            width = max(len(r) for r in rows)
            rows = [r + [""] * (width - len(r)) for r in rows]
            blocks.append({"type": "table", "rows": rows})
            continue
        if not line.strip():
            i += 1
            continue
        m = _HEADING.match(line)
        if m:
            blocks.append({"type": "heading", "level": len(m.group(1)), "text": m.group(2)})
        elif _HR.match(line):
            blocks.append({"type": "hr"})
        elif _BULLET.match(line):
            blocks.append({"type": "bullet", "text": _BULLET.match(line).group(1)})
        elif _NUMBERED.match(line):
            blocks.append({"type": "number", "text": _NUMBERED.match(line).group(1)})
        else:
            blocks.append({"type": "para", "text": line.strip()})
        i += 1
    return blocks


def stats(blocks: List[Dict[str, Any]]) -> Dict[str, int]:
    """給模型自己判斷用：有幾個表格、資料格有幾格是空的（不含標題列）、有幾個空白清單項目。"""
    tables = [b for b in blocks if b["type"] == "table"]
    # 整列空白是分隔列；三欄以上的表格裡「只有第一欄有字」是分類標題列（例如「營業收入 |  |  |」）——都不算缺資料。
    # 兩欄的表（項目 | 金額）只有第一欄有字就是真的少填。
    def _is_data(r: List[str], width: int) -> bool:
        filled = [bool(strip_inline(c).strip()) for c in r]
        if not any(filled):
            return False
        return width < 3 or any(filled[1:])
    data_rows = [r for t in tables for r in t["rows"][1:] if _is_data(r, len(t["rows"][0]))]
    data_cells = [strip_inline(c) for r in data_rows for c in r]
    return {"tables": len(tables),
            "data_cells": len(data_cells),
            "empty_data_cells": sum(1 for c in data_cells if not c.strip()),
            "headings": sum(1 for b in blocks if b["type"] == "heading"),
            "empty_list_items": sum(1 for b in blocks if b["type"] in ("bullet", "number")
                                    and not strip_inline(b["text"]).strip(" ：:"))}


def first_plain_line(text: str) -> str:
    """讀回驗證用：轉成格式後第一段實際會出現在文件裡的文字。"""
    for b in parse(text):
        if b["type"] == "table":
            for c in b["rows"][0]:
                if strip_inline(c).strip():
                    return strip_inline(c).strip()
        elif b["type"] == "code":
            for ln in b["text"].splitlines():
                if ln.strip():
                    return ln.strip()
        elif b["type"] != "hr" and strip_inline(b.get("text", "")).strip():
            return strip_inline(b["text"]).strip()
    return ""


def to_tsv(text: str) -> str:
    """Excel：表格 → Tab 分隔；其他行去掉 Markdown 符號。"""
    out: List[str] = []
    for b in parse(text):
        if b["type"] == "table":
            out.extend("\t".join(strip_inline(c) for c in r) for r in b["rows"])
            out.append("")
        elif b["type"] == "hr":
            continue
        elif b["type"] == "code":
            out.extend(b["text"].splitlines())
        else:
            out.append(strip_inline(b["text"]))
    return "\n".join(out).strip("\n")


# ---------------------------------------------------------------- Word
def _type_inline(sel, text: str) -> None:
    pos = 0
    for m in _BOLD.finditer(text or ""):
        if m.start() > pos:
            sel.Font.Bold = False
            sel.TypeText(re.sub(r"`([^`]*)`", r"\1", text[pos:m.start()]))
        sel.Font.Bold = True
        sel.TypeText(m.group(1) or m.group(2))
        pos = m.end()
    sel.Font.Bold = False
    if pos < len(text or ""):
        sel.TypeText(re.sub(r"`([^`]*)`", r"\1", text[pos:]))


def render_into_word(app, text: str) -> Dict[str, Any]:
    """在 Word 目前游標位置插入格式化內容。app = Word.Application（已連上的自動化物件）。"""
    blocks = parse(text)
    doc = app.ActiveDocument
    sel = app.Selection
    normal = doc.Styles(_WD_NORMAL)

    def style(code: int):
        try:
            sel.Style = doc.Styles(code)
        except Exception:
            sel.Style = normal

    for b in blocks:
        t = b["type"]
        if t == "heading":
            style(-1 - min(6, b["level"]))          # 標題 1～6 = -2～-7
            _type_inline(sel, b["text"])
            sel.TypeParagraph()
            sel.Style = normal
        elif t in ("bullet", "number"):
            style(_WD_LIST_BULLET if t == "bullet" else _WD_LIST_NUMBER)
            _type_inline(sel, b["text"])
            sel.TypeParagraph()
            sel.Style = normal
        elif t == "para":
            sel.Style = normal
            _type_inline(sel, b["text"])
            sel.TypeParagraph()
        elif t == "hr":
            continue
        elif t == "code":
            sel.Style = normal
            for ln in b["text"].splitlines() or [""]:
                sel.Font.Name = "Consolas"
                sel.TypeText(ln)
                sel.TypeParagraph()
            sel.Font.Reset()
        elif t == "table":
            rows = b["rows"]
            sel.Style = normal
            tbl = doc.Tables.Add(sel.Range, len(rows), len(rows[0]))
            try:
                tbl.Borders.Enable = True
            except Exception:
                pass
            for r, row in enumerate(rows, start=1):
                for c, val in enumerate(row, start=1):
                    tbl.Cell(r, c).Range.Text = strip_inline(val)
            try:
                tbl.Rows(1).Range.Font.Bold = True
                tbl.Rows(1).HeadingFormat = True
                tbl.AutoFitBehavior(1)   # 依內容
                tbl.AutoFitBehavior(2)   # 再撐滿版面寬度
            except Exception:
                pass
            after = tbl.Range
            after.Collapse(0)            # 表格後面
            after.Select()
            sel = app.Selection
            sel.TypeParagraph()
    return {"blocks": len(blocks), **stats(blocks)}


def move_to_end(app) -> None:
    """游標移到文件最後面；最後一段不是空的就先換一段，接著寫的內容才會在新的一段。"""
    sel = app.Selection
    sel.EndKey(6)                                    # wdStory
    last = app.ActiveDocument.Paragraphs.Last.Range.Text or ""
    if last.strip("\r\n\x07 "):
        sel.TypeParagraph()
    try:
        sel.Style = app.ActiveDocument.Styles(_WD_NORMAL)
    except Exception:
        pass


last_error = ""


def _with_word(fn):
    """連上目前開著的 Word 執行 fn(app)；連不上或沒有文件回傳 None（原因放在 last_error）。"""
    global last_error
    last_error = ""
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        try:
            app = win32com.client.GetActiveObject("Word.Application")
            if app.Documents.Count == 0:
                last_error = "Word 沒有開著的文件"
                return None
            return fn(app)
        finally:
            pythoncom.CoUninitialize()
    except Exception as e:  # noqa: BLE001
        last_error = f"{type(e).__name__}: {e}"[:300]
        return None


def render_into_word_active(text: str, at_end: bool = False) -> Optional[Dict[str, Any]]:
    """連上目前開著的 Word 並插入；連不上回傳 None（呼叫端退回一般貼上）。"""
    def _go(app):
        if at_end:
            move_to_end(app)
        return render_into_word(app, text)
    from .office_sections import LOCK   # 跟多代理「依標題寫入」共用一把鎖，兩種寫法不會互相擠到位置
    with LOCK:
        return _with_word(_go)


# ---------------------------------------------------------------- 讀回文件內容
def word_to_markdown(app, max_chars: int = 60000) -> Dict[str, Any]:
    """把目前 Word 文件讀成 Markdown（標題、段落、表格），讓模型拿裡面的數字繼續做。"""
    doc = app.ActiveDocument
    out: List[str] = []
    size = 0
    tables = 0
    try:
        charts = sum(1 for s in doc.InlineShapes if getattr(s, "HasChart", False))
    except Exception:
        charts = 0
    seen = set()
    for p in doc.Paragraphs:
        rng = p.Range
        try:
            in_table = bool(rng.Information(12))     # wdWithInTable
        except Exception:
            in_table = False
        if in_table:
            try:
                tbl = rng.Tables(1)
                key = (tbl.Range.Start, tbl.Range.End)
            except Exception:
                continue
            if key in seen:
                continue
            seen.add(key)
            tables += 1
            rows: List[List[str]] = []
            for r in range(1, tbl.Rows.Count + 1):
                row = []
                for c in range(1, tbl.Columns.Count + 1):
                    try:
                        row.append((tbl.Cell(r, c).Range.Text or "").rstrip("\r\x07").replace("\r", " ").strip())
                    except Exception:
                        row.append("")
                rows.append(row)
            if rows:
                lines = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * len(rows[0])]
                lines += ["| " + " | ".join(r) + " |" for r in rows[1:]]
                out.extend(lines + [""])
                size += sum(len(x) for x in lines)
        else:
            text = (rng.Text or "").rstrip("\r\x07")
            try:
                for s in rng.InlineShapes:
                    if getattr(s, "HasChart", False):
                        ch = s.Chart
                        name = ch.ChartTitle.Text if ch.HasTitle else ""
                        out.append(f"[內建圖表：{name or '未命名'}（{ch.SeriesCollection().Count} 個數列）]")
                        text = ""
            except Exception:
                pass
            if not text.strip():
                continue
            try:
                level = int(p.OutlineLevel)          # 1～9 是標題，10 是內文（跟介面語言無關）
            except Exception:
                level = 10
            out.append(("#" * level + " " + text) if level <= 6 else text)
            size += len(text)
        if size > max_chars:
            out.append("…（內容太長，後面省略）")
            break
    return {"document": str(doc.Name), "markdown": "\n".join(out), "tables": tables, "charts": charts,
            "saved_to_disk": bool(doc.Path)}


def read_word_active() -> Optional[Dict[str, Any]]:
    return _with_word(word_to_markdown)
