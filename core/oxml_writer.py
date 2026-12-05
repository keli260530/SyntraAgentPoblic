# -*- coding: utf-8 -*-
"""
無頭 Office 檔案產生器（不需要安裝 Microsoft Office，也不需要 python-docx / openpyxl）。

- write_docx(path, markdown)：把 Markdown（標題、段落、粗體、項目／編號清單、表格、程式碼區塊、分隔線）
  直接寫成真正的 Word 格式（標題樣式、含框線的表格），打開就是排好版的文件，不會看到 #、|。
- write_xlsx(path, rows 或 Markdown/CSV/TSV 文字)：產生 Excel 活頁簿；數字存成數字、第一列粗體凍結。

只用標準函式庫的 zipfile + XML 字串，產出的檔案 Word / Excel / LibreOffice 都能開。
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Sequence, Union
from xml.sax.saxutils import escape

from .office_render import parse, _BOLD

_CT_DOCX = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
<Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>
</Types>"""

_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="{target}"/>
</Relationships>"""

_DOC_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>
</Relationships>"""

_FONT = '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="Microsoft JhengHei"/>'


def _heading_style(level: int, size: int) -> str:
    return (f'<w:style w:type="paragraph" w:styleId="Heading{level}"><w:name w:val="heading {level}"/>'
            f'<w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/>'
            f'<w:pPr><w:keepNext/><w:spacing w:before="240" w:after="80"/><w:outlineLvl w:val="{level - 1}"/></w:pPr>'
            f'<w:rPr><w:b/><w:color w:val="1F3864"/><w:sz w:val="{size}"/></w:rPr></w:style>')


_STYLES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
           f'<w:docDefaults><w:rPrDefault><w:rPr>{_FONT}<w:sz w:val="22"/><w:lang w:eastAsia="zh-TW"/></w:rPr></w:rPrDefault>'
           '<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="276" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
           '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
           + "".join(_heading_style(l, s) for l, s in ((1, 36), (2, 30), (3, 26), (4, 24), (5, 22), (6, 22))) +
           '<w:style w:type="paragraph" w:styleId="Code"><w:name w:val="Code"/><w:basedOn w:val="Normal"/>'
           '<w:pPr><w:shd w:val="clear" w:color="auto" w:fill="F2F2F2"/><w:spacing w:after="0"/></w:pPr>'
           '<w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/><w:sz w:val="19"/></w:rPr></w:style>'
           '<w:style w:type="paragraph" w:styleId="ListParagraph"><w:name w:val="List Paragraph"/><w:basedOn w:val="Normal"/>'
           '<w:pPr><w:ind w:left="720"/></w:pPr></w:style>'
           '<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:tblPr><w:tblBorders>'
           + "".join(f'<w:{b} w:val="single" w:sz="4" w:space="0" w:color="808080"/>'
                     for b in ("top", "left", "bottom", "right", "insideH", "insideV")) +
           '</w:tblBorders><w:tblCellMar><w:left w:w="100" w:type="dxa"/><w:right w:w="100" w:type="dxa"/></w:tblCellMar>'
           '</w:tblPr></w:style></w:styles>')

_NUMBERING = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
              '<w:numbering xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
              '<w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="bullet"/>'
              '<w:lvlText w:val="•"/><w:lvlJc w:val="left"/><w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr></w:lvl></w:abstractNum>'
              '<w:abstractNum w:abstractNumId="1"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/>'
              '<w:lvlText w:val="%1."/><w:lvlJc w:val="left"/><w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr></w:lvl></w:abstractNum>'
              '{nums}</w:numbering>')


def _runs(text: str, bold_all: bool = False) -> str:
    """把 **粗體** 與 `程式碼` 轉成 Word run。"""
    out: List[str] = []
    pos = 0
    pattern = re.compile(r"\*\*(.+?)\*\*|__(.+?)__|`([^`]+)`")
    for m in pattern.finditer(text or ""):
        if m.start() > pos:
            out.append(_run(text[pos:m.start()], bold_all))
        if m.group(3) is not None:
            out.append(_run(m.group(3), bold_all, mono=True))
        else:
            out.append(_run(m.group(1) or m.group(2), True))
        pos = m.end()
    if pos < len(text or ""):
        out.append(_run(text[pos:], bold_all))
    return "".join(out) or _run("", bold_all)


def _run(text: str, bold: bool = False, mono: bool = False) -> str:
    rpr = ""
    if bold or mono:
        rpr = "<w:rPr>" + ("<w:b/>" if bold else "") + (
            '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/><w:shd w:val="clear" w:color="auto" w:fill="F2F2F2"/>'
            if mono else "") + "</w:rPr>"
    return f'<w:r>{rpr}<w:t xml:space="preserve">{escape(text)}</w:t></w:r>'


def _para(inner: str, ppr: str = "") -> str:
    return f"<w:p>{('<w:pPr>' + ppr + '</w:pPr>') if ppr else ''}{inner}</w:p>"


def markdown_to_document_xml(markdown: str) -> (str, str):
    """回傳 (document.xml, numbering 的 <w:num> 區段)。每一段連續編號清單各自從 1 開始。"""
    body: List[str] = []
    nums: List[str] = ['<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>']
    next_num = 2
    prev_type = ""
    cur_num = 0
    for b in parse(markdown):
        t = b["type"]
        if t == "heading":
            lvl = min(6, max(1, int(b.get("level") or 1)))
            body.append(_para(_runs(re.sub(_BOLD, lambda m: m.group(1) or m.group(2), b["text"])),
                              f'<w:pStyle w:val="Heading{lvl}"/>'))
        elif t == "para":
            body.append(_para(_runs(b["text"])))
        elif t == "bullet":
            body.append(_para(_runs(b["text"]), '<w:pStyle w:val="ListParagraph"/><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'))
        elif t == "number":
            if prev_type != "number":
                cur_num = next_num
                next_num += 1
                nums.append(f'<w:num w:numId="{cur_num}"><w:abstractNumId w:val="1"/>'
                            f'<w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride></w:num>')
            body.append(_para(_runs(b["text"]), f'<w:pStyle w:val="ListParagraph"/><w:numPr><w:ilvl w:val="0"/><w:numId w:val="{cur_num}"/></w:numPr>'))
        elif t == "code":
            for ln in (b.get("text") or "").split("\n"):
                body.append(_para(_run(ln), '<w:pStyle w:val="Code"/>'))
        elif t == "hr":
            body.append(_para("", '<w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="A6A6A6"/></w:pBdr>'))
        elif t == "table":
            rows = b["rows"]
            width = max(len(r) for r in rows) if rows else 0
            grid = "".join('<w:gridCol w:w="%d"/>' % max(600, 9000 // max(1, width)) for _ in range(width))
            trs = []
            for ri, r in enumerate(rows):
                tcs = []
                for c in r:
                    shade = '<w:shd w:val="clear" w:color="auto" w:fill="D9E2F3"/>' if ri == 0 else ""
                    cell_p = _para(_runs(c, bold_all=(ri == 0)), '<w:spacing w:after="0"/>')
                    tcs.append(f'<w:tc><w:tcPr><w:tcW w:w="0" w:type="auto"/>{shade}</w:tcPr>{cell_p}</w:tc>')
                hdr = '<w:trPr><w:tblHeader/></w:trPr>' if ri == 0 else ""
                trs.append(f"<w:tr>{hdr}{''.join(tcs)}</w:tr>")
            body.append('<w:tbl><w:tblPr><w:tblStyle w:val="TableGrid"/><w:tblW w:w="0" w:type="auto"/></w:tblPr>'
                        f'<w:tblGrid>{grid}</w:tblGrid>{"".join(trs)}</w:tbl>')
            body.append(_para(""))
        prev_type = t
    doc = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
           '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
           'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><w:body>'
           + "".join(body) +
           '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1440" w:right="1304" w:bottom="1440" '
           'w:left="1304" w:header="720" w:footer="720" w:gutter="0"/></w:sectPr></w:body></w:document>')
    return doc, "".join(nums)


def write_docx(path: Union[str, Path], markdown: str) -> Dict[str, Any]:
    doc, nums = markdown_to_document_xml(markdown)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CT_DOCX)
        z.writestr("_rels/.rels", _RELS.format(target="word/document.xml"))
        z.writestr("word/_rels/document.xml.rels", _DOC_RELS)
        z.writestr("word/document.xml", doc)
        z.writestr("word/styles.xml", _STYLES)
        z.writestr("word/numbering.xml", _NUMBERING.format(nums=nums))
    return {"ok": True, "path": str(p), "format": "docx", "blocks": len(parse(markdown))}


# ================================================================ Excel
_CT_XLSX = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>
{sheets}
</Types>"""

_XL_STYLES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
              '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
              '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
              '<fill><patternFill patternType="solid"><fgColor rgb="FFD9E2F3"/></patternFill></fill></fills>'
              '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
              '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
              '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
              '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/></cellXfs>'
              '</styleSheet>')

_NUM_RE = re.compile(r"^-?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?$")


def _col_name(i: int) -> str:
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def rows_from_text(text: str) -> List[List[str]]:
    """Markdown 表格 > TSV > CSV 依序嘗試；都不是就一行一格。"""
    tables = [b for b in parse(text) if b["type"] == "table"]
    if tables:
        return tables[0]["rows"]
    lines = [l for l in (text or "").replace("\r\n", "\n").split("\n") if l.strip()]
    if lines and all("\t" in l for l in lines[:3]):
        return [l.split("\t") for l in lines]
    if lines and sum("," in l for l in lines[:5]) >= min(2, len(lines)):
        return [r for r in csv.reader(io.StringIO("\n".join(lines)))]
    return [[l] for l in lines]


def _sheet_xml(rows: Sequence[Sequence[Any]]) -> str:
    out = []
    widths: Dict[int, int] = {}
    for ri, r in enumerate(rows):
        cells = []
        for ci, v in enumerate(r):
            ref = f"{_col_name(ci)}{ri + 1}"
            style = ' s="1"' if ri == 0 else ""
            sv = "" if v is None else str(v).strip()
            widths[ci] = max(widths.get(ci, 8), min(60, len(sv) * (2 if re.search(r"[^\x00-\x7f]", sv) else 1) + 2))
            if sv == "":
                continue
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                cells.append(f'<c r="{ref}"{style}><v>{v}</v></c>')
            elif ri > 0 and _NUM_RE.match(sv) and not (len(sv) > 1 and sv.startswith("0") and "." not in sv):
                cells.append(f'<c r="{ref}"{style}><v>{sv.replace(",", "")}</v></c>')
            else:
                cells.append(f'<c r="{ref}"{style} t="inlineStr"><is><t xml:space="preserve">{escape(sv)}</t></is></c>')
        out.append(f'<row r="{ri + 1}">{"".join(cells)}</row>')
    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>' for i, w in sorted(widths.items()))
    pane = ('<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" '
            'state="frozen"/></sheetView></sheetViews>') if len(rows) > 1 else ""
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'{pane}{("<cols>" + cols + "</cols>") if cols else ""}<sheetData>{"".join(out)}</sheetData></worksheet>')


def write_xlsx(path: Union[str, Path], data: Union[str, Sequence[Sequence[Any]], Dict[str, Any]],
               sheet_name: str = "Sheet1") -> Dict[str, Any]:
    """data 可以是：文字（Markdown 表格／TSV／CSV）、二維陣列、或 {工作表名稱: 二維陣列或文字}。"""
    if isinstance(data, dict):
        sheets = {str(k)[:31] or f"Sheet{i + 1}": (rows_from_text(v) if isinstance(v, str) else v)
                  for i, (k, v) in enumerate(data.items())}
    else:
        sheets = {sheet_name[:31]: rows_from_text(data) if isinstance(data, str) else data}
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    names = list(sheets)
    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CT_XLSX.format(sheets="".join(
            f'<Override PartName="/xl/worksheets/sheet{i + 1}.xml" '
            f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(len(names)))))
        z.writestr("_rels/.rels", _RELS.format(target="xl/workbook.xml"))
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   + "".join(f'<sheet name="{escape(n)}" sheetId="{i + 1}" r:id="rId{i + 1}"/>' for i, n in enumerate(names))
                   + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
                             f'Target="worksheets/sheet{i + 1}.xml"/>' for i in range(len(names)))
                   + f'<Relationship Id="rId{len(names) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                   + "</Relationships>")
        z.writestr("xl/styles.xml", _XL_STYLES)
        for i, n in enumerate(names):
            z.writestr(f"xl/worksheets/sheet{i + 1}.xml", _sheet_xml(sheets[n] or []))
    return {"ok": True, "path": str(p), "format": "xlsx", "sheets": {n: len(sheets[n] or []) for n in names}}
