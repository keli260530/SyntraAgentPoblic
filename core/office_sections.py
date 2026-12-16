# -*- coding: utf-8 -*-
"""多代理同時寫同一份 Office 文件：每個代理只寫自己負責的那一節／那張工作表，不動游標。

原本寫 Word 用的是「游標」（Selection）：一個 Word 視窗只有一個游標，兩個代理同時打字就會插進對方的位置，
只能輪流。這裡改用 Word / Excel 自己的自動化介面直接指定範圍寫入：
- Word：依「標題」找出那一節（從標題到下一個同級或更上層的標題前），只換掉／接在那一節裡。
  找不到這個標題就在文件最後新增一節。
- Excel：依「工作表名稱」（沒有就新增），從指定儲存格開始填一整塊。
不移動使用者的游標、不用把視窗切到前面，也不用跟其他代理排隊搶滑鼠鍵盤。

同一份文件的「找位置＋寫入」用一把鎖包住（每次通常不到一秒）：
不然 A 剛算好位置、B 先在前面插了字，A 就會寫錯地方。用游標寫入的 render_into_word_active 也用同一把鎖。
只解析標準格式（Markdown 標題／表格），不判斷內容意思。
"""
from __future__ import annotations

import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple

from . import office_render as _orender

LOCK = threading.RLock()          # 同一個程式裡所有「寫進 Office 文件」的動作共用
_HEADING_STYLE = lambda lvl: -1 - max(1, min(9, int(lvl)))   # 標題 1～9 = -2～-10（WdBuiltinStyle，跟介面語言無關）
_TRIM = "\r\n\x07\x0b\x0c "


# ---------------------------------------------------------------- Word
def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s or "").strip(_TRIM)).strip().lower()


def _headings(doc) -> List[Tuple[int, str, int, int]]:
    """[(層級, 文字, 開始, 結束)]：大綱層級 1～9 的段落（標題樣式）。"""
    out = []
    for p in doc.Paragraphs:
        try:
            lvl = int(p.OutlineLevel)
        except Exception:
            continue
        if 1 <= lvl <= 9:
            r = p.Range
            out.append((lvl, str(r.Text or ""), int(r.Start), int(r.End)))
    return out


def find_section(doc, section: str) -> Optional[Dict[str, Any]]:
    """找標題 = section 的那一節；先找完全一樣的，再找包含的。回傳 {level, title, head_start, body_start, body_end, at_doc_end}。"""
    want = _norm(section)
    if not want:
        return None
    heads = _headings(doc)
    pick = next((i for i, h in enumerate(heads) if _norm(h[1]) == want), None)
    if pick is None:
        pick = next((i for i, h in enumerate(heads) if want in _norm(h[1])), None)
    if pick is None:
        return None
    lvl, title, start, end = heads[pick]
    nxt = next((h for h in heads[pick + 1:] if h[0] <= lvl), None)
    doc_end = int(doc.Content.End)
    return {"level": lvl, "title": title.strip(_TRIM), "head_start": start, "body_start": end,
            "body_end": nxt[2] if nxt else doc_end, "at_doc_end": nxt is None}


def section_text(doc, section: str) -> Optional[str]:
    sec = find_section(doc, section)
    if sec is None:
        return None
    return str(doc.Range(sec["body_start"], sec["body_end"]).Text or "")


def _empty_tail(doc) -> int:
    """確保文件最後一段是空的，回傳那一段的開頭（新內容插在它前面，就不會黏到上一段）。"""
    last = doc.Paragraphs.Last.Range
    if str(last.Text or "").strip(_TRIM):
        doc.Content.InsertParagraphAfter()
    return int(doc.Content.End) - 1


def _inline(text: str) -> Tuple[str, List[Tuple[int, int]]]:
    """去掉 **粗體**、`程式碼` 符號，回傳純文字與粗體的 (位置, 長度)。"""
    plain, bold, pos = [], [], 0
    src = text or ""
    for m in _orender._BOLD.finditer(src):
        plain.append(re.sub(r"`([^`]*)`", r"\1", src[pos:m.start()]))
        inner = re.sub(r"`([^`]*)`", r"\1", m.group(1) or m.group(2))
        bold.append((sum(len(x) for x in plain), len(inner)))
        plain.append(inner)
        pos = m.end()
    plain.append(re.sub(r"`([^`]*)`", r"\1", src[pos:]))
    return "".join(plain), bold


def _put_para(doc, pos: int, text: str, style: int, font: str = "") -> int:
    plain, bold = _inline(text)
    r = doc.Range(pos, pos)
    r.InsertAfter(plain + "\r")
    try:
        r.Style = doc.Styles(style)
    except Exception:
        r.Style = doc.Styles(_orender._WD_NORMAL)
    r.Font.Reset()
    if font:
        r.Font.Name = font
    start = int(r.Start)
    for off, ln in bold:
        doc.Range(start + off, start + off + ln).Font.Bold = True
    return int(r.End)


def _put_table(doc, pos: int, rows: List[List[str]]) -> int:
    holder = doc.Range(pos, pos)
    holder.InsertAfter("\r")                     # 先放一個空段落給表格用，不會吃掉後面那一段（例如下一個標題）
    holder.Style = doc.Styles(_orender._WD_NORMAL)
    tbl = doc.Tables.Add(doc.Range(pos, pos), len(rows), len(rows[0]))
    try:
        tbl.Borders.Enable = True
    except Exception:
        pass
    for r, row in enumerate(rows, start=1):
        for c, val in enumerate(row, start=1):
            tbl.Cell(r, c).Range.Text = _orender.strip_inline(val)
    try:
        tbl.Rows(1).Range.Font.Bold = True
        tbl.Rows(1).HeadingFormat = True
        tbl.AutoFitBehavior(1)
        tbl.AutoFitBehavior(2)
    except Exception:
        pass
    return int(tbl.Range.End)


def render_at(doc, pos: int, text: str, base_level: int = 0) -> Tuple[int, Dict[str, int]]:
    """在 pos 插入 Markdown 轉成的真格式；回傳 (結束位置, 統計)。
    內容裡的標題至少比這一節低一層，才不會把後面的內容切成別的節。"""
    blocks = _orender.parse(text)
    for b in blocks:
        t = b["type"]
        if t == "heading":
            pos = _put_para(doc, pos, b["text"], _HEADING_STYLE(max(b["level"], base_level + 1)))
        elif t in ("bullet", "number"):
            pos = _put_para(doc, pos, b["text"],
                            _orender._WD_LIST_BULLET if t == "bullet" else _orender._WD_LIST_NUMBER)
        elif t == "para":
            pos = _put_para(doc, pos, b["text"], _orender._WD_NORMAL)
        elif t == "code":
            for ln in b["text"].splitlines() or [""]:
                pos = _put_para(doc, pos, ln.replace("**", ""), _orender._WD_NORMAL, font="Consolas")
        elif t == "table":
            pos = _put_table(doc, pos, b["rows"])
    return pos, _orender.stats(blocks)


def write_word_section(doc, section: str, text: str, mode: str = "replace", level: int = 2) -> Dict[str, Any]:
    """把 text 寫進 doc 裡標題為 section 的那一節（replace＝換掉原本內容；append＝接在那一節最後）。"""
    with LOCK:
        sec = find_section(doc, section)
        created = sec is None
        if created:                               # 沒有這一節 → 在文件最後新增標題
            pos = _put_para(doc, _empty_tail(doc), str(section).strip(), _HEADING_STYLE(level))
            sec = find_section(doc, section)
            if sec is None:
                return {"ok": False, "error": f"新增標題「{section}」後讀不回來，沒有寫入內容。"}
        lvl = sec["level"]
        if mode == "append" or created:
            pos = _empty_tail(doc) if sec["at_doc_end"] else sec["body_end"]
        else:
            if sec["body_end"] > sec["body_start"]:
                end = sec["body_end"] - (1 if sec["at_doc_end"] else 0)   # 文件最後的段落記號不能刪
                if end > sec["body_start"]:
                    doc.Range(sec["body_start"], end).Delete()
            pos = sec["body_start"]
            if pos >= int(doc.Content.End):
                doc.Content.InsertParagraphAfter()
                pos = int(doc.Content.End) - 1
        _, layout = render_at(doc, pos, text, base_level=lvl)
        # 讀回來確認真的寫進這一節（每做一步就檢查）
        body = section_text(doc, section) or ""
        first = _orender.first_plain_line(text)
        ok = (not first) or _norm(first)[:40] in _norm(body)
        return {"ok": ok, "section": sec["title"], "level": lvl, "created": created, "mode": mode,
                "layout": layout, "document": str(getattr(doc, "Name", "") or ""),
                **({} if ok else {"error": "寫入後讀回這一節找不到內容，請看一下文件。"})}


# ---------------------------------------------------------------- Excel
def _rows_of(text: str) -> List[List[str]]:
    if _orender.looks_like_markdown(text):
        tables = [b["rows"] for b in _orender.parse(text) if b["type"] == "table"]
        if tables:
            return [[_orender.strip_inline(c) for c in r] for r in tables[0]]
        text = _orender.to_tsv(text)
    lines = [ln for ln in (text or "").replace("\r\n", "\n").split("\n")]
    body = [ln for ln in lines if ln.strip()]
    if body and "\t" not in text:
        # 沒有分隔列的管線格式：「| 合計 | 13220 |」或省略外框的「SO-1003 | 光華 | 5200」。
        # 每個 | 之間是一格，分隔列（---）略過；省略外框時每列格數要一致才當表格，避免誤拆一般文字。
        def _pipe_cells(ln: str) -> List[str]:
            s = ln.strip()
            if s.startswith("|"):
                s = s[1:]
            if s.endswith("|"):
                s = s[:-1]
            return [_orender.strip_inline(c.strip()) for c in s.split("|")]

        data = [ln for ln in body if not re.fullmatch(r"[\s|:\-]+", ln)]
        framed = all(ln.strip().startswith("|") and ln.strip().endswith("|") and
                     ln.strip().count("|") >= 3 for ln in body)
        widths = {len(_pipe_cells(ln)) for ln in data}
        bare = bool(data) and all("|" in ln for ln in data) and len(widths) == 1 and min(widths) >= 2
        if framed or bare:
            return [_pipe_cells(ln) for ln in data]
    rows = [ln.split("\t") for ln in lines]
    while rows and not any(c.strip() for c in rows[-1]):
        rows.pop()
    return rows


def _col_index(cell: str) -> Tuple[int, int]:
    m = re.fullmatch(r"\s*([A-Za-z]{1,3})(\d{1,7})\s*", cell or "A1")
    if not m:
        return 1, 1
    col = 0
    for ch in m.group(1).upper():
        col = col * 26 + (ord(ch) - 64)
    return int(m.group(2)), col


def write_excel_block(wb, sheet: str, text: str, cell: str = "", mode: str = "replace") -> Dict[str, Any]:
    """把表格寫進活頁簿 wb 的 sheet 工作表（沒有就新增）。cell＝左上角（預設 A1）；
    replace 且沒指定 cell → 先清空這張工作表；append → 接在已用範圍下面。"""
    rows = _rows_of(text)
    if not rows:
        return {"ok": False, "error": "沒有可以寫入的表格內容。"}
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    with LOCK:
        ws, created = None, False
        for s in wb.Worksheets:
            if str(s.Name).strip().lower() == str(sheet).strip().lower():
                ws = s
                break
        if ws is None:
            ws = wb.Worksheets.Add(After=wb.Worksheets(wb.Worksheets.Count))
            ws.Name = re.sub(r"[\\/?*\[\]:]", "_", str(sheet).strip())[:31] or "Sheet"
            created = True
        r0, c0 = _col_index(cell)
        if mode == "append":
            used = ws.UsedRange
            empty = int(ws.Application.WorksheetFunction.CountA(ws.Cells)) == 0
            r0 = 1 if empty else int(used.Row) + int(used.Rows.Count)
        elif not cell and not created:
            ws.Cells.ClearContents()
        rng = ws.Range(ws.Cells(r0, c0), ws.Cells(r0 + len(rows) - 1, c0 + width - 1))
        rng.Value = tuple(tuple(v for v in r) for r in rows)
        got = ws.Cells(r0, c0).Value
        ok = str(got if got is not None else "").strip() == str(rows[0][0]).strip() or _num_eq(got, rows[0][0])
        addr = str(rng.Address).replace("$", "")
        return {"ok": ok, "sheet": str(ws.Name), "created": created, "range": addr, "rows": len(rows),
                "cols": width, "workbook": str(getattr(wb, "Name", "") or ""),
                **({} if ok else {"error": "寫入後讀回第一格對不上，請看一下工作表。"})}


def _num_eq(a, b) -> bool:
    try:
        return float(a) == float(str(b).replace(",", ""))
    except Exception:
        return False


# ---------------------------------------------------------------- 連上目前開著的 Word / Excel
def _pick(items, name: str, active):
    name = (name or "").strip().lower()
    if not name:
        return active
    for it in items:
        if name in str(it.Name).lower() or name in str(getattr(it, "FullName", "")).lower():
            return it
    return None


def _by_path(items, path: str):
    want = os.path.normcase(os.path.abspath(path))
    for it in items:
        try:
            if os.path.normcase(os.path.abspath(str(it.FullName))) == want:
                return it
        except Exception:  # noqa: BLE001
            continue
    return None


def _running_doc(path: str):
    """用檔案路徑在「執行中物件表」找已經開著這份文件的 Word／Excel。
    Excel 剛啟動時還沒登記成作用中的程式（GetActiveObject 找不到），但開著的活頁簿會用完整路徑登記，這裡找得到。"""
    import pythoncom
    import win32com.client
    want = os.path.normcase(os.path.abspath(path))
    try:
        rot = pythoncom.GetRunningObjectTable()
        ctx = pythoncom.CreateBindCtx(0)
        for m in rot:
            try:
                if os.path.normcase(m.GetDisplayName(ctx, None)) == want:
                    return win32com.client.Dispatch(rot.GetObject(m).QueryInterface(pythoncom.IID_IDispatch))
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return None


def _locked(path: str) -> bool:
    try:
        with open(path, "r+b"):
            return False
    except PermissionError:
        return True
    except OSError:
        return False


def _finish(res: Dict[str, Any], target, save: bool) -> Dict[str, Any]:
    """回報實際寫到哪一份文件；要求存檔時存檔並確認真的存了（不要讓 AI 以為存了其實沒有）。"""
    res = dict(res)
    res["document"] = str(getattr(target, "Name", "") or res.get("document") or "")
    res["document_path"] = str(getattr(target, "FullName", "") or "")
    res["saved"] = False
    if save and res.get("ok"):
        if not os.path.isabs(res["document_path"]):
            res.update(ok=False, error="這份文件還沒有存成檔案（例如「文件1」），不能直接存檔；請指定 path 寫進原本的檔案。")
            return res
        target.Save()
        res["saved"] = bool(getattr(target, "Saved", True))
        if not res["saved"]:
            res.update(ok=False, error="已寫入但存檔沒有成功（可能有對話框或檔案唯讀）。")
    return res


def write_active(app_key: str, section: str, text: str, mode: str = "replace", document: str = "",
                 cell: str = "", level: int = 2, path: str = "", save: bool = False) -> Dict[str, Any]:
    """寫入 Word / Excel 指定那一節／工作表。
    - 指定 path：寫進那個檔案（已開著就用那一份，沒開就在背景開啟），不會寫到其他文件。
    - 沒指定 path：連上已經開著的文件（document 選名稱，預設目前那一份）。
    - save=True：寫完存檔並確認。"""
    try:
        import pythoncom
        import win32com.client
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"這台電腦沒有 Office 自動化元件：{e}"}
    pythoncom.CoInitialize()
    try:
        prog = "Word.Application" if app_key == "word" else "Excel.Application"
        name = "Word" if app_key == "word" else "Excel"
        if path and not os.path.isfile(path):
            return {"ok": False, "error": f"找不到檔案：{path}"}
        started = False
        running = _running_doc(path) if path else None
        if running is not None:
            app = running.Application                 # 已經開著這份文件：就寫在那一份（使用者看得到）
        else:
            try:
                app = win32com.client.GetActiveObject(prog)
            except Exception:
                if not path:
                    return {"ok": False, "error": f"{name} 沒有開著，請先用 type_in_app 或 open_file_in_app 開好文件，或指定 path。"}
                if _locked(path):
                    return {"ok": False, "error": f"檔案正被其他程式開著（鎖住），而且找不到開著它的 {name}；"
                                                  "請改在那個視窗裡操作，或先關掉它。沒有開唯讀副本。"}
                app = win32com.client.DispatchEx(prog)    # 自己開的獨立執行個體，做完要收掉，不能留一個看不見的軟體鎖住檔案
                started = True
        opened = False
        if app_key == "word":
            if path:
                doc = running or _by_path(app.Documents, path)
                if doc is None:
                    if _locked(path):
                        return {"ok": False, "error": "檔案正被其他程式開著（鎖住），沒有開唯讀副本；請在那個視窗裡操作。"}
                    doc, opened = app.Documents.Open(os.path.abspath(path)), True
            else:
                if app.Documents.Count == 0:
                    return {"ok": False, "error": "Word 沒有開著的文件。"}
                doc = _pick(app.Documents, document, app.ActiveDocument)
                if doc is None:
                    return {"ok": False, "error": f"Word 裡找不到名稱包含「{document}」的文件。"}
            res = _finish(write_word_section(doc, section, text, mode=mode, level=level), doc, save)
            target, count = doc, (lambda: app.Documents.Count)
        else:
            if path:
                wb = running or _by_path(app.Workbooks, path)
                if wb is None:
                    if _locked(path):
                        return {"ok": False, "error": "檔案正被其他程式開著（鎖住），沒有開唯讀副本；請在那個視窗裡操作。"}
                    wb, opened = app.Workbooks.Open(os.path.abspath(path)), True
            else:
                if app.Workbooks.Count == 0:
                    return {"ok": False, "error": "Excel 沒有開著的活頁簿。"}
                wb = _pick(app.Workbooks, document, app.ActiveWorkbook)
                if wb is None:
                    return {"ok": False, "error": f"Excel 裡找不到名稱包含「{document}」的活頁簿。"}
            res = _finish(write_excel_block(wb, section, text, cell=cell, mode=mode), wb, save)
            target, count = wb, (lambda: app.Workbooks.Count)
        if opened and res.get("saved"):
            # 檔案是這次為了寫入才開的、也存好了：關掉，不把使用者沒開的文件留在畫面上或鎖住
            target.Close(False)
            res["closed_after_save"] = True
            if started and count() == 0:
                app.Quit()
        elif started:
            app.Visible = True     # 沒存檔：讓使用者看得到這份文件，自己決定要不要存
        return res
    except Exception as e:  # noqa: BLE001
        msg = f"{type(e).__name__}: {e}"[:300]
        hint = "（使用者可能正在編輯儲存格或有對話框開著，請稍後再試）" if app_key == "excel" else ""
        return {"ok": False, "error": f"寫入失敗：{msg}{hint}"}
    finally:
        pythoncom.CoUninitialize()
