# -*- coding: utf-8 -*-
"""
Markdown → 專業排版的 Word 文件（.docx）。不需要安裝 Office；AI 只寫內容，版面由程式處理。

支援（寫法都是一般 Markdown，AI 不用學新語法）：
- 「# 標題」：整份只有一個 # 時當文件大標題（置中＋副標），否則是第 1 層章節；## ### … 章節層級
- 一行「[TOC]」或「[目錄]」→ 自動目錄（Word 有安裝時會順手更新頁碼）
- 段落內 **粗體**、*斜體*、~~刪除線~~、`程式碼`、[連結文字](https://網址)
- 項目清單 - ／編號清單 1.（縮排兩格＝下一層）、核取清單 - [ ] / - [x]
- 表格：表頭底色、斑馬紋、數字欄靠右、「合計／總計」列加粗、欄寬依內容；分隔列 :---: 指定對齊
- ![說明](本機圖片路徑) → 嵌入圖片（自動縮到版面寬）＋「圖 N」圖說
- ```chart 區塊（type/title/categories/系列: 數字，跟簡報同一種寫法）→ Word 原生圖表（可在 Word 裡改數字）
- > 引言；「> **注意**：…」「> 💡 …」→ 提示框；``` 程式碼區塊；--- 分隔線
- 一行「[分頁]」「\\pagebreak」「<!-- pagebreak -->」→ 換頁
- 每頁頁尾自動有「第 X 頁／共 Y 頁」；有大標題時頁首放文件名稱
"""
from __future__ import annotations

import math
import os
import re
import struct
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from xml.sax.saxutils import escape

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_BASE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PRIMARY, ACCENT, SOFT, ZEBRA, LINE = "1F3864", "2E74B5", "EAF1FB", "F5F8FC", "BFCBDA"
EMU_PER_IN = 914400
CONTENT_W_IN = 6.27         # A4 寬 8.27 吋 − 左右邊界各 1 吋

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_LIST = re.compile(r"^(\s*)([-*+•]|\d+[.)、])\s+(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_IMG = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)\s*$")
_TOC = re.compile(r"^\s*\[(TOC|目錄|toc)\]\s*$")
_PAGEBREAK = re.compile(r"^\s*(\[分頁\]|\\pagebreak|\\newpage|<!--\s*pagebreak\s*-->|<div[^>]*page-break[^>]*>\s*</div>)\s*$", re.I)
_HR = re.compile(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)\s*([\w+-]*)")
_CALLOUT = re.compile(r"^(?:\*\*)?(注意|警告|重要|提醒|提示|小提醒|說明|備註|Note|Tip|Warning|Important)(?:\*\*)?\s*[:：]|^(💡|⚠️|⚠|❗|✅|📌)", re.I)
_TOTAL = re.compile(r"^\**\s*(合計|總計|小計|總和|總額|total|sum)\b", re.I)
_NUMCELL = re.compile(r"^[\s+\-−(（]*(NT\$|US\$|\$|＄|€|¥|£)?\s*[\d,]+(\.\d+)?\s*(%|％|元|萬|億|倍|人|次|件|天)?[)）]?\s*$")
_INLINE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__|~~(.+?)~~|`([^`]+)`|\[([^\]]+)\]\(((?:https?://|mailto:)[^)\s]+)\)"
                     r"|(?<![*\w])\*(?!\s)([^*]+?)(?<!\s)\*(?!\*)")


# ---------------------------------------------------------------- 解析
def parse_blocks(md: str) -> List[Dict[str, Any]]:
    lines = (md or "").replace("\r\n", "\n").split("\n")
    out: List[Dict[str, Any]] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        m = _FENCE.match(line)
        if m:
            fence, lang = m.group(1), m.group(2).lower()
            body = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(fence):
                body.append(lines[i])
                i += 1
            i += 1
            out.append({"type": "chart" if lang == "chart" else "code", "text": "\n".join(body)})
            continue
        if "|" in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]):
            rows = [_cells(line)]
            aligns = [("center" if c.strip().startswith(":") and c.strip().endswith(":") else
                       "right" if c.strip().endswith(":") else
                       "left" if c.strip().startswith(":") else "")
                      for c in lines[i + 1].strip().strip("|").split("|")]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(_cells(lines[i]))
                i += 1
            width = max(len(r) for r in rows)
            out.append({"type": "table", "rows": [r + [""] * (width - len(r)) for r in rows],
                        "aligns": aligns + [""] * (width - len(aligns))})
            continue
        i += 1
        if not s:
            continue
        if _TOC.match(s):
            out.append({"type": "toc"})
        elif _PAGEBREAK.match(s):
            out.append({"type": "pagebreak"})
        elif _HEADING.match(s):
            m = _HEADING.match(s)
            out.append({"type": "heading", "level": len(m.group(1)), "text": m.group(2)})
        elif _HR.match(s):
            out.append({"type": "hr"})
        elif _IMG.match(s):
            m = _IMG.match(s)
            out.append({"type": "image", "alt": m.group(1), "path": m.group(2).strip().strip('"')})
        elif s.startswith(">"):
            q = [s.lstrip(">").strip()]
            while i < len(lines) and lines[i].strip().startswith(">"):
                q.append(lines[i].strip().lstrip(">").strip())
                i += 1
            out.append({"type": "quote", "lines": [x for x in q if x]})
        elif _LIST.match(line):
            m = _LIST.match(line)
            indent = len(m.group(1).replace("\t", "    "))
            text = m.group(3).strip()
            check = None
            cm = re.match(r"^\[( |x|X)\]\s+(.*)$", text)
            if cm:
                check, text = cm.group(1).lower() == "x", cm.group(2)
            im = _IMG.match(text)
            if im:
                out.append({"type": "image", "alt": im.group(1), "path": im.group(2).strip().strip('"')})
                continue
            out.append({"type": "item", "ordered": m.group(2)[0].isdigit(), "indent": indent, "text": text,
                        "check": check})
        else:
            out.append({"type": "para", "text": s})
    # 清單層級：縮排比上一層多就往下一層，回到原本的縮排就回到那一層（0/1/2）
    stack: List[int] = []
    prev_item = False
    for b in out:
        if b["type"] != "item":
            prev_item = False
            continue
        if not prev_item:
            stack = [b["indent"]]
        else:
            while len(stack) > 1 and b["indent"] < stack[-1]:
                stack.pop()
            if b["indent"] > stack[-1]:
                stack.append(b["indent"])
            elif b["indent"] < stack[-1]:
                stack[-1] = b["indent"]
        b["level"] = min(2, len(stack) - 1)
        prev_item = True
    return out


def _list_run(blocks, k):
    a = k
    while a > 0 and blocks[a - 1]["type"] == "item":
        a -= 1
    b = k
    while b + 1 < len(blocks) and blocks[b + 1]["type"] == "item":
        b += 1
    return blocks[a:b + 1]


def _cells(line: str) -> List[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in re.split(r"(?<!\\)\|", s)]


def text_units(s: str) -> float:
    s = re.sub(r"\*\*|__|`|~~", "", s or "")
    return sum(1.0 if ord(ch) > 0x2E80 else 0.55 for ch in s)


# ---------------------------------------------------------------- XML 片段
def _rpr(bold=False, italic=False, strike=False, mono=False, color=None, size=None, style=None) -> str:
    x = ""
    if style:
        x += f'<w:rStyle w:val="{style}"/>'
    if mono:
        x += '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:cs="Consolas"/>'
    if bold:
        x += "<w:b/><w:bCs/>"
    if italic:
        x += "<w:i/>"
    if strike:
        x += "<w:strike/>"
    if color:
        x += f'<w:color w:val="{color}"/>'
    if size:
        x += f'<w:sz w:val="{int(size * 2)}"/><w:szCs w:val="{int(size * 2)}"/>'
    if mono:
        x += '<w:shd w:val="clear" w:color="auto" w:fill="F2F2F2"/>'
    return f"<w:rPr>{x}</w:rPr>" if x else ""


def _r(text: str, **kw) -> str:
    return f'<w:r>{_rpr(**kw)}<w:t xml:space="preserve">{escape(text)}</w:t></w:r>'


def _p(inner: str, ppr: str = "") -> str:
    return f"<w:p>{('<w:pPr>' + ppr + '</w:pPr>') if ppr else ''}{inner}</w:p>"


class _Doc:
    """收集文件內容與附屬檔案（圖片、圖表、超連結）。"""

    def __init__(self, base_dir: Optional[str]):
        self.base_dir = base_dir
        self.rels: List[Tuple[str, str, str, bool]] = []      # (rId, type, target, external)
        self.media: Dict[str, bytes] = {}
        self.charts: List[Tuple[str, str, bytes]] = []          # (chart path, xml, xlsx blob)
        self.warnings: List[str] = []
        self.docpr = 0
        self.figures = 0
        self.tables = 0
        self.headings: List[Tuple[int, str, str]] = []           # (level, text, bookmark)
        self.content_w = CONTENT_W_IN

    def rel(self, typ: str, target: str, external: bool = False) -> str:
        rid = f"rId{100 + len(self.rels)}"
        self.rels.append((rid, typ, target, external))
        return rid

    def runs(self, text: str, base: Optional[Dict[str, Any]] = None) -> str:
        base = dict(base or {})
        out, pos = [], 0
        for m in _INLINE.finditer(text or ""):
            if m.start() > pos:
                out.append(_r(text[pos:m.start()], **base))
            if m.group(1) or m.group(2):
                out.append(self.runs(m.group(1) or m.group(2), {**base, "bold": True}))
            elif m.group(3):
                out.append(_r(m.group(3), **{**base, "strike": True}))
            elif m.group(4):
                out.append(_r(m.group(4), **{**base, "mono": True}))
            elif m.group(5):
                rid = self.rel(f"{REL_BASE}/hyperlink", m.group(6), external=True)
                out.append(f'<w:hyperlink r:id="{rid}" w:history="1">'
                           + _r(m.group(5), **{**base, "style": "Hyperlink"}) + "</w:hyperlink>")
            elif m.group(7):
                out.append(_r(m.group(7), **{**base, "italic": True}))
            pos = m.end()
        if pos < len(text or ""):
            out.append(_r(text[pos:], **base))
        return "".join(out) or _r("", **base)


def _image_size(path: str) -> Tuple[int, int]:
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.size
    except Exception:
        pass
    try:
        with open(path, "rb") as f:
            head = f.read(26)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", head[16:24])
    except Exception:
        pass
    return 800, 600


def _inline_drawing(doc: _Doc, cx: int, cy: int, graphic: str, name: str, descr: str = "") -> str:
    doc.docpr += 1
    return ('<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0">'
            f'<wp:extent cx="{cx}" cy="{cy}"/><wp:effectExtent l="0" t="0" r="0" b="0"/>'
            f'<wp:docPr id="{doc.docpr}" name="{escape(name)}" descr="{escape(descr, {chr(34): "&quot;"})}"/>'
            '<wp:cNvGraphicFramePr><a:graphicFrameLocks xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            'noChangeAspect="1"/></wp:cNvGraphicFramePr>'
            f'<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">{graphic}</a:graphic>'
            '</wp:inline></w:drawing></w:r>')


def _caption(doc: _Doc, label: str, text: str) -> str:
    doc.figures += 1 if label == "圖" else 0
    n = doc.figures if label == "圖" else doc.tables
    body = f"{label} {n}" + (f"　{text}" if text else "")
    return _p(doc.runs(body), '<w:pStyle w:val="Caption"/>')


def _image(doc: _Doc, b: Dict[str, Any]) -> str:
    p = os.path.expandvars(os.path.expanduser(b["path"]))
    if doc.base_dir and not os.path.isabs(p):
        p = os.path.join(doc.base_dir, p)
    if not os.path.isfile(p):
        doc.warnings.append(f"找不到圖片：{b['path']}")
        return _p(_r(f"（圖片：{b.get('alt') or b['path']}）", color="808080"))
    ext = Path(p).suffix.lower().lstrip(".")
    if ext == "jpg":
        ext = "jpeg"
    if ext not in ("png", "jpeg", "gif", "bmp"):
        doc.warnings.append(f"不支援的圖片格式：{b['path']}（請用 png／jpg）")
        return ""
    name = f"image{len(doc.media) + 1}.{ext}"
    doc.media[name] = Path(p).read_bytes()
    rid = doc.rel(f"{REL_BASE}/image", f"media/{name}")
    iw, ih = _image_size(p)
    w_in = min(doc.content_w, iw / 96)
    h_in = w_in * ih / max(1, iw)
    if h_in > 7.5:
        w_in, h_in = w_in * 7.5 / h_in, 7.5
    cx, cy = int(w_in * EMU_PER_IN), int(h_in * EMU_PER_IN)
    graphic = ('<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
               '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
               f'<pic:nvPicPr><pic:cNvPr id="0" name="{name}"/><pic:cNvPicPr/></pic:nvPicPr>'
               f'<pic:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
               f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
               '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData>')
    out = _p(_inline_drawing(doc, cx, cy, graphic, name, b.get("alt", "")),
             '<w:jc w:val="center"/><w:keepNext/><w:spacing w:before="120" w:after="60"/>')
    return out + _caption(doc, "圖", b.get("alt", ""))


def _chart(doc: _Doc, text: str) -> str:
    """```chart → Word 原生圖表（借用 python-pptx 產生圖表 XML 與內嵌活頁簿）。"""
    try:
        from .pptx_writer import CHART_COLORS, parse_chart
        from pptx.chart.data import CategoryChartData
        from pptx.chart.xmlwriter import ChartXmlWriter
        from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
        from pptx.oxml import parse_xml
        from pptx.chart.chart import Chart
        from pptx.util import Pt
        from pptx.dml.color import RGBColor
    except Exception:
        doc.warnings.append("缺少 python-pptx，圖表改用表格呈現")
        return ""
    spec = parse_chart(text)
    cats, series = spec.get("categories") or [], spec.get("series") or []
    if not cats or not series:
        doc.warnings.append("圖表缺少 categories 或數列，已略過")
        return ""
    for name, vals in series:
        if len(vals) != len(cats):
            doc.warnings.append(f"圖表「{name}」有 {len(vals)} 個數字、categories 有 {len(cats)} 個，請對齊")
    kind = {"bar": XL_CHART_TYPE.BAR_CLUSTERED, "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
            "line": XL_CHART_TYPE.LINE_MARKERS, "pie": XL_CHART_TYPE.PIE, "doughnut": XL_CHART_TYPE.DOUGHNUT,
            "area": XL_CHART_TYPE.AREA, "stacked": XL_CHART_TYPE.COLUMN_STACKED}.get(
        spec.get("type", "column"), XL_CHART_TYPE.COLUMN_CLUSTERED)
    data = CategoryChartData()
    data.categories = cats
    pie = kind in (XL_CHART_TYPE.PIE, XL_CHART_TYPE.DOUGHNUT)
    for name, vals in (series[:1] if pie else series):
        data.add_series(name, (vals + [0] * len(cats))[:len(cats)])
    cs = parse_xml(ChartXmlWriter(kind, data).xml.encode("utf-8"))
    ch = Chart(cs, None)
    ch.font.size = Pt(10)
    ch.font.name = "Microsoft JhengHei"
    if spec.get("title"):
        ch.has_title = True
        ch.chart_title.text_frame.text = spec["title"]
        f = ch.chart_title.text_frame.paragraphs[0].runs[0].font
        f.size, f.bold = Pt(13), True
    else:
        ch.has_title = False
    if pie:
        ch.has_legend = True
        ch.legend.position = XL_LEGEND_POSITION.RIGHT
        ch.legend.include_in_layout = False
        plot = ch.plots[0]
        plot.has_data_labels = True
        plot.data_labels.number_format = "0%"
        plot.data_labels.show_percentage = True
        plot.data_labels.show_value = False
        for k, pnt in enumerate(plot.series[0].points):
            pnt.format.fill.solid()
            pnt.format.fill.fore_color.rgb = RGBColor.from_string(CHART_COLORS[k % len(CHART_COLORS)])
    else:
        ch.has_legend = len(series) > 1
        if ch.has_legend:
            ch.legend.position = XL_LEGEND_POSITION.BOTTOM
            ch.legend.include_in_layout = False
        for k, s in enumerate(ch.plots[0].series):
            col = RGBColor.from_string(CHART_COLORS[k % len(CHART_COLORS)])
            if kind == XL_CHART_TYPE.LINE_MARKERS:
                s.format.line.color.rgb = col
                s.smooth = False
            else:
                s.format.fill.solid()
                s.format.fill.fore_color.rgb = col
        ch.plots[0].has_data_labels = len(cats) * len(series) <= 16 and kind != XL_CHART_TYPE.AREA
    n = len(doc.charts) + 1
    # 內嵌活頁簿：在 Word 裡右鍵「編輯資料」就能改數字
    ext = cs.makeelement("{http://schemas.openxmlformats.org/drawingml/2006/chart}externalData",
                         {f"{{{R_NS}}}id": "rId1"})
    au = ext.makeelement("{http://schemas.openxmlformats.org/drawingml/2006/chart}autoUpdate", {"val": "0"})
    ext.append(au)
    cs.append(ext)
    from lxml import etree
    xml = etree.tostring(cs, xml_declaration=True, encoding="UTF-8", standalone=True).decode("utf-8")
    try:
        blob = data.xlsx_blob
    except Exception:
        blob = b""
    doc.charts.append((f"charts/chart{n}.xml", xml, blob))
    rid = doc.rel(f"{REL_BASE}/chart", f"charts/chart{n}.xml")
    cx, cy = int(doc.content_w * EMU_PER_IN), int(3.4 * EMU_PER_IN)
    graphic = ('<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/chart">'
               f'<c:chart xmlns:c="http://schemas.openxmlformats.org/drawingml/2006/chart" r:id="{rid}"/>'
               '</a:graphicData>')
    out = _p(_inline_drawing(doc, cx, cy, graphic, f"Chart {n}", spec.get("title", "")),
             '<w:jc w:val="center"/><w:keepNext/><w:spacing w:before="120" w:after="60"/>')
    return out + _caption(doc, "圖", spec.get("title", ""))


def _table(doc: _Doc, b: Dict[str, Any]) -> str:
    rows, aligns = b["rows"], b.get("aligns") or []
    ncols = max(len(r) for r in rows)
    # 欄寬依內容（中文字寬），總寬＝版面寬
    lens = [max(min(text_units(r[c]), 30) for r in rows) + 2 for c in range(ncols)]
    tot = sum(lens)
    tw = int(doc.content_w * 1440)
    widths = [max(700, int(tw * x / tot)) for x in lens]
    numeric = []
    for c in range(ncols):
        vals = [r[c] for r in rows[1:] if r[c].strip()]
        numeric.append(bool(vals) and sum(1 for v in vals if _NUMCELL.match(re.sub(r"\*\*", "", v))) >= len(vals) * 0.7)
    grid = "".join(f'<w:gridCol w:w="{w}"/>' for w in widths)
    trs = []
    last = len(rows) - 1
    for ri, r in enumerate(rows):
        total = ri == last and ri > 1 and bool(_TOTAL.match(r[0]))
        tcs = []
        for ci, c in enumerate(r):
            if ri == 0:
                fill, rbase = PRIMARY, {"bold": True, "color": "FFFFFF"}
            elif total:
                fill, rbase = SOFT, {"bold": True}
            else:
                fill, rbase = (ZEBRA if ri % 2 == 0 else "FFFFFF"), {}
            al = aligns[ci] if ci < len(aligns) and aligns[ci] else ("right" if numeric[ci] and ri > 0 else
                                                                     ("center" if ri == 0 else "left"))
            jc = {"right": "right", "center": "center"}.get(al, "left")
            cell_p = _p(doc.runs(c.replace("<br>", " "), rbase), f'<w:spacing w:before="40" w:after="40"/><w:jc w:val="{jc}"/>')
            tcs.append(f'<w:tc><w:tcPr><w:tcW w:w="{widths[ci]}" w:type="dxa"/>'
                       f'<w:shd w:val="clear" w:color="auto" w:fill="{fill}"/><w:vAlign w:val="center"/></w:tcPr>{cell_p}</w:tc>')
        hdr = '<w:trPr><w:tblHeader/><w:cantSplit/></w:trPr>' if ri == 0 else '<w:trPr><w:cantSplit/></w:trPr>'
        trs.append(f"<w:tr>{hdr}{''.join(tcs)}</w:tr>")
    return ('<w:tbl><w:tblPr><w:tblStyle w:val="ReportTable"/><w:tblW w:w="5000" w:type="pct"/>'
            '<w:tblLayout w:type="fixed"/></w:tblPr>'
            f'<w:tblGrid>{grid}</w:tblGrid>{"".join(trs)}</w:tbl>'
            + _p("", '<w:spacing w:after="60"/>'))


def _toc(doc: _Doc, headings: List[Tuple[int, str]], pages: Optional[List[str]] = None) -> str:
    """目錄欄位：放好每個章節名稱；pages 有給（Word 排版算出來的頁碼）就一起寫上。"""
    out = [_p(_r("目錄", bold=True, size=16, color=PRIMARY), '<w:pStyle w:val="TOCHeading"/>')]
    items = [(lv, t) for lv, t in headings if lv <= 3] or [(1, "（目錄：在 Word 按右鍵 → 更新功能變數）")]
    for k, (lv, t) in enumerate(items):
        begin = ('<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
                 '<w:r><w:instrText xml:space="preserve"> TOC \\o "1-3" \\h \\z \\u </w:instrText></w:r>'
                 '<w:r><w:fldChar w:fldCharType="separate"/></w:r>') if k == 0 else ""
        end = '<w:r><w:fldChar w:fldCharType="end"/></w:r>' if k == len(items) - 1 else ""
        clean = re.sub(r"\*\*|__|`", "", t)
        page = ""
        if pages and k < len(pages) and pages[k]:
            page = '<w:r><w:tab/></w:r>' + _r(pages[k])
        out.append(_p(begin + _r(clean) + page + end, f'<w:pStyle w:val="TOC{lv}"/>'))
    out.append(_p("", '<w:pageBreakBefore w:val="0"/>'))
    return "".join(out)


# ---------------------------------------------------------------- 樣式
def _styles() -> str:
    font = '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="Microsoft JhengHei" w:cs="Calibri"/>'

    def para_style(sid, name, ppr="", rpr="", based="Normal", nxt="Normal", extra=""):
        return (f'<w:style w:type="paragraph" w:styleId="{sid}"><w:name w:val="{name}"/>'
                f'<w:basedOn w:val="{based}"/><w:next w:val="{nxt}"/><w:qFormat/>{extra}'
                f'<w:pPr>{ppr}</w:pPr><w:rPr>{rpr}</w:rPr></w:style>')
    heads = ""
    for lvl, size, color, before, border in ((1, 32, PRIMARY, 360, True), (2, 26, ACCENT, 280, False),
                                             (3, 23, PRIMARY, 220, False), (4, 22, ACCENT, 180, False),
                                             (5, 22, PRIMARY, 160, False), (6, 22, "595959", 160, False)):
        bdr = (f'<w:pBdr><w:bottom w:val="single" w:sz="8" w:space="2" w:color="{ACCENT}"/></w:pBdr>'
               if border else "")
        heads += para_style(f"Heading{lvl}", f"heading {lvl}",
                            f'<w:keepNext/><w:keepLines/>{bdr}<w:spacing w:before="{before}" w:after="120"/>'
                            f'<w:outlineLvl w:val="{lvl - 1}"/>',
                            f'<w:b/><w:bCs/><w:color w:val="{color}"/><w:sz w:val="{size}"/><w:szCs w:val="{size}"/>')
    toc = "".join(para_style(f"TOC{k}", f"toc {k}", f'<w:spacing w:after="60"/><w:ind w:left="{(k - 1) * 440}"/>'
                             '<w:tabs><w:tab w:val="right" w:leader="dot" w:pos="9020"/></w:tabs>',
                             "<w:b/>" if k == 1 else "", extra='<w:uiPriority w:val="39"/>') for k in (1, 2, 3))
    table_borders = "".join(f'<w:{b} w:val="single" w:sz="4" w:space="0" w:color="{LINE}"/>'
                            for b in ("top", "left", "bottom", "right", "insideH", "insideV"))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:styles xmlns:w="{W_NS}">'
            f'<w:docDefaults><w:rPrDefault><w:rPr>{font}<w:sz w:val="22"/><w:szCs w:val="22"/>'
            '<w:lang w:val="en-US" w:eastAsia="zh-TW"/></w:rPr></w:rPrDefault>'
            '<w:pPrDefault><w:pPr><w:spacing w:after="120" w:line="300" w:lineRule="auto"/></w:pPr></w:pPrDefault></w:docDefaults>'
            '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/>'
            '<w:pPr><w:jc w:val="both"/></w:pPr><w:rPr><w:color w:val="262626"/></w:rPr></w:style>'
            + heads
            + para_style("Title", "Title", '<w:jc w:val="center"/><w:spacing w:before="600" w:after="160"/>',
                         f'<w:b/><w:color w:val="{PRIMARY}"/><w:sz w:val="52"/><w:szCs w:val="52"/>', nxt="Subtitle")
            + para_style("Subtitle", "Subtitle", '<w:jc w:val="center"/><w:spacing w:after="80"/>',
                         '<w:color w:val="595959"/><w:sz w:val="26"/>')
            + para_style("TOCHeading", "TOC Heading", '<w:spacing w:before="240" w:after="160"/>', "")
            + toc
            + para_style("Caption", "caption", '<w:jc w:val="center"/><w:spacing w:before="40" w:after="200"/>',
                         '<w:color w:val="595959"/><w:sz w:val="19"/>')
            + para_style("Quote", "Quote",
                         f'<w:pBdr><w:left w:val="single" w:sz="24" w:space="10" w:color="{ACCENT}"/></w:pBdr>'
                         f'<w:shd w:val="clear" w:color="auto" w:fill="{SOFT}"/><w:ind w:left="240" w:right="240"/>'
                         '<w:spacing w:before="60" w:after="60"/><w:jc w:val="left"/>', '<w:color w:val="404040"/>')
            + para_style("Callout", "Callout",
                         '<w:pBdr><w:left w:val="single" w:sz="24" w:space="10" w:color="E6A23C"/></w:pBdr>'
                         '<w:shd w:val="clear" w:color="auto" w:fill="FFF7E6"/><w:ind w:left="240" w:right="240"/>'
                         '<w:spacing w:before="60" w:after="60"/><w:jc w:val="left"/>', "")
            + para_style("Code", "Code", '<w:shd w:val="clear" w:color="auto" w:fill="F4F4F4"/>'
                         '<w:spacing w:after="0" w:line="240" w:lineRule="auto"/><w:ind w:left="120"/><w:jc w:val="left"/>',
                         '<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas" w:eastAsia="Microsoft JhengHei"/><w:sz w:val="19"/>')
            + para_style("ListParagraph", "List Paragraph", '<w:spacing w:after="60"/><w:jc w:val="left"/>', "")
            + para_style("Header", "header", '<w:jc w:val="right"/><w:spacing w:after="0"/>',
                         '<w:color w:val="7F7F7F"/><w:sz w:val="18"/>')
            + para_style("Footer", "footer", '<w:jc w:val="center"/><w:spacing w:after="0"/>',
                         '<w:color w:val="7F7F7F"/><w:sz w:val="18"/>')
            + '<w:style w:type="character" w:styleId="Hyperlink"><w:name w:val="Hyperlink"/>'
              f'<w:rPr><w:color w:val="{ACCENT}"/><w:u w:val="single"/></w:rPr></w:style>'
            + f'<w:style w:type="table" w:styleId="ReportTable"><w:name w:val="Report Table"/><w:tblPr><w:tblBorders>'
            + table_borders +
            '</w:tblBorders><w:tblCellMar><w:top w:w="40" w:type="dxa"/><w:left w:w="110" w:type="dxa"/>'
            '<w:bottom w:w="40" w:type="dxa"/><w:right w:w="110" w:type="dxa"/></w:tblCellMar></w:tblPr></w:style>'
            '<w:style w:type="table" w:styleId="TableGrid"><w:name w:val="Table Grid"/><w:tblPr><w:tblBorders>'
            + table_borders + '</w:tblBorders></w:tblPr></w:style>'
            '</w:styles>')


def _numbering(nums: str) -> str:
    def lvls(kind):
        out = ""
        for lv in range(3):
            if kind == "bullet":
                fmt, txt = "bullet", ("•", "◦", "▪")[lv]
            else:
                fmt, txt = ("decimal", "lowerLetter", "lowerRoman")[lv], f"%{lv + 1}" + (".", ")", ".")[lv]
            out += (f'<w:lvl w:ilvl="{lv}"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/><w:lvlText w:val="{txt}"/>'
                    f'<w:lvlJc w:val="left"/><w:pPr><w:ind w:left="{420 + lv * 420}" w:hanging="300"/></w:pPr>'
                    + ('<w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri"/><w:color w:val="2E74B5"/></w:rPr>'
                       if kind == "bullet" else "") + '</w:lvl>')
        return out
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:numbering xmlns:w="{W_NS}">'
            f'<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="hybridMultilevel"/>{lvls("bullet")}</w:abstractNum>'
            f'<w:abstractNum w:abstractNumId="1"><w:multiLevelType w:val="hybridMultilevel"/>{lvls("number")}</w:abstractNum>'
            f'{nums}</w:numbering>')


def _hf(kind: str, inner: str) -> str:
    tag = "hdr" if kind == "header" else "ftr"
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:{tag} xmlns:w="{W_NS}" xmlns:r="{R_NS}">{inner}</w:{tag}>')


def _field(instr: str, placeholder: str = "1") -> str:
    return ('<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
            f'<w:r><w:instrText xml:space="preserve"> {instr} </w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
            f'<w:r><w:t>{placeholder}</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r>')


# ---------------------------------------------------------------- 主程式
def build(markdown: str, base_dir: Optional[str] = None, landscape: bool = False,
          toc_pages: Optional[List[str]] = None) -> Tuple[Dict[str, bytes], Dict[str, Any]]:
    blocks = parse_blocks(markdown)
    doc = _Doc(base_dir)
    doc.content_w = 9.69 if landscape else CONTENT_W_IN
    h1 = [b for b in blocks if b["type"] == "heading" and b["level"] == 1]
    title = ""
    if blocks and blocks[0]["type"] == "heading" and blocks[0]["level"] == 1 and len(h1) == 1:
        title = re.sub(r"\*\*|__", "", blocks[0]["text"])
    headings = [(b["level"] - (1 if title and b["level"] > 1 else 0), b["text"])
                for k, b in enumerate(blocks) if b["type"] == "heading" and not (title and k == 0)]
    body: List[str] = []
    nums: List[str] = []
    next_num = [1]
    list_num: Dict[Tuple[int, bool], int] = {}
    prev = ""
    has_toc = False
    for k, b in enumerate(blocks):
        t = b["type"]
        if t != "item":
            list_num.clear()
        if t == "heading":
            if title and k == 0:
                body.append(_p(doc.runs(b["text"]), '<w:pStyle w:val="Title"/>'))
                # 緊接在大標題下的短句當副標（日期、作者、單位）
                j = 1
                while j < len(blocks) and blocks[j]["type"] == "para" and text_units(blocks[j]["text"]) <= 40 and j <= 3:
                    blocks[j]["type"] = "subtitle"
                    j += 1
                continue
            lvl = b["level"] - (1 if title else 0)
            lvl = min(6, max(1, lvl))
            body.append(_p(doc.runs(re.sub(r"\*\*|__", "", b["text"])), f'<w:pStyle w:val="Heading{lvl}"/>'))
        elif t == "subtitle":
            body.append(_p(doc.runs(b["text"]), '<w:pStyle w:val="Subtitle"/>'))
            nxt = blocks[k + 1]["type"] if k + 1 < len(blocks) else ""
            if nxt != "subtitle":
                body.append(_p("", f'<w:pBdr><w:bottom w:val="single" w:sz="8" w:space="1" w:color="{ACCENT}"/></w:pBdr>'
                                   '<w:spacing w:after="240"/>'))
        elif t == "para":
            body.append(_p(doc.runs(b["text"])))
        elif t == "item":
            lv = b.get("level", 0)
            if prev != "item" or (lv, b["ordered"]) not in list_num:
                if b["ordered"]:
                    nid = next_num[0] + 1
                    next_num[0] += 1
                    nums.append(f'<w:num w:numId="{nid}"><w:abstractNumId w:val="1"/>'
                                f'<w:lvlOverride w:ilvl="{lv}"><w:startOverride w:val="1"/></w:lvlOverride></w:num>')
                else:
                    nid = 1
                list_num[(lv, b["ordered"])] = nid
                for key in [x for x in list_num if x[0] > lv]:
                    list_num.pop(key)
            nid = list_num[(lv, b["ordered"])]
            if b.get("check") is not None:
                box = "☑ " if b["check"] else "☐ "
                body.append(_p(_r(box, color=ACCENT) + doc.runs(b["text"]),
                               f'<w:pStyle w:val="ListParagraph"/><w:ind w:left="{420 + lv * 420}"/>'))
            else:
                body.append(_p(doc.runs(b["text"]), '<w:pStyle w:val="ListParagraph"/>'
                               f'<w:numPr><w:ilvl w:val="{lv}"/><w:numId w:val="{nid}"/></w:numPr>'))
        elif t == "quote":
            style = "Callout" if _CALLOUT.match(b["lines"][0]) else "Quote"
            for ln in b["lines"]:
                body.append(_p(doc.runs(ln), f'<w:pStyle w:val="{style}"/>'))
            body.append(_p("", '<w:spacing w:after="0"/>'))
        elif t == "code":
            for ln in (b["text"] or "").split("\n"):
                body.append(_p(_r(ln), '<w:pStyle w:val="Code"/>'))
            body.append(_p(""))
        elif t == "hr":
            body.append(_p("", f'<w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="{LINE}"/></w:pBdr>'))
        elif t == "pagebreak":
            body.append(_p('<w:r><w:br w:type="page"/></w:r>'))
        elif t == "toc":
            has_toc = True
            body.append(_toc(doc, headings, toc_pages))
            body.append(_p('<w:r><w:br w:type="page"/></w:r>'))
        elif t == "table":
            doc.tables += 1
            if len(b["rows"]) > 1:
                body.append(_table(doc, b))
        elif t == "image":
            body.append(_image(doc, b))
        elif t == "chart":
            body.append(_chart(doc, b["text"]))
        prev = t
    if not nums:
        nums = []
    nums.insert(0, '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>')

    # 頁首（文件名稱）／頁尾（第 X 頁／共 Y 頁）
    footer = _hf("footer", _p(_r("第 ") + _field("PAGE") + _r(" 頁／共 ") + _field("NUMPAGES") + _r(" 頁"),
                               '<w:pStyle w:val="Footer"/>'))
    rid_footer = doc.rel(f"{REL_BASE}/footer", "footer1.xml")
    header = None
    rid_header = ""
    if title:
        header = _hf("header", _p(_r(title), '<w:pStyle w:val="Header"/>'))
        rid_header = doc.rel(f"{REL_BASE}/header", "header1.xml")
    pg = ('<w:pgSz w:w="16838" w:h="11906" w:orient="landscape"/>' if landscape else '<w:pgSz w:w="11906" w:h="16838"/>')
    sect = ('<w:sectPr>' + (f'<w:headerReference w:type="default" r:id="{rid_header}"/>' if rid_header else "")
            + f'<w:footerReference w:type="default" r:id="{rid_footer}"/>'
            + (f'<w:footerReference w:type="first" r:id="{rid_footer}"/>' if False else "")
            + pg + '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" '
            'w:footer="600" w:gutter="0"/><w:docGrid w:linePitch="360"/></w:sectPr>')
    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}" '
                'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
                f'<w:body>{"".join(body)}{sect}</w:body></w:document>')

    rels = ['<Relationship Id="rId1" Type="%s/styles" Target="styles.xml"/>' % REL_BASE,
            '<Relationship Id="rId2" Type="%s/numbering" Target="numbering.xml"/>' % REL_BASE,
            '<Relationship Id="rId3" Type="%s/settings" Target="settings.xml"/>' % REL_BASE]
    for rid, typ, target, ext in doc.rels:
        rels.append(f'<Relationship Id="{rid}" Type="{typ}" Target="{escape(target, {chr(34): "&quot;"})}"'
                    + (' TargetMode="External"' if ext else "") + "/>")
    ct = ['<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
          '<Default Extension="xml" ContentType="application/xml"/>',
          '<Default Extension="png" ContentType="image/png"/>', '<Default Extension="jpeg" ContentType="image/jpeg"/>',
          '<Default Extension="gif" ContentType="image/gif"/>', '<Default Extension="bmp" ContentType="image/bmp"/>',
          '<Default Extension="xlsx" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"/>',
          '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>',
          '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>',
          '<Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>',
          '<Override PartName="/word/settings.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>',
          '<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>',
          '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>']
    if header:
        ct.append('<Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>')
    files: Dict[str, bytes] = {}
    for n, (cpath, xml, blob) in enumerate(doc.charts, start=1):
        ct.append(f'<Override PartName="/word/{cpath}" ContentType="application/vnd.openxmlformats-officedocument.drawingml.chart+xml"/>')
        files[f"word/{cpath}"] = xml.encode("utf-8")
        if blob:
            files[f"word/embeddings/Microsoft_Excel_Worksheet{n}.xlsx"] = blob
            files[f"word/charts/_rels/chart{n}.xml.rels"] = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="{REL_BASE}/package" '
                f'Target="../embeddings/Microsoft_Excel_Worksheet{n}.xlsx"/></Relationships>').encode("utf-8")
    for name, data in doc.media.items():
        files[f"word/media/{name}"] = data
    settings = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                f'<w:settings xmlns:w="{W_NS}"><w:defaultTabStop w:val="480"/>'
                '<w:characterSpacingControl w:val="compressPunctuation"/><w:compat>'
                '<w:compatSetting w:name="compatibilityMode" w:uri="http://schemas.microsoft.com/office/word" w:val="15"/>'
                '</w:compat></w:settings>')
    core = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>' + escape(title) + '</dc:title>'
            '<dc:creator>Syntra</dc:creator></cp:coreProperties>')
    files.update({
        "[Content_Types].xml": ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                                + "".join(ct) + "</Types>").encode("utf-8"),
        "_rels/.rels": ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                        f'<Relationship Id="rId1" Type="{REL_BASE}/officeDocument" Target="word/document.xml"/>'
                        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" '
                        'Target="docProps/core.xml"/></Relationships>').encode("utf-8"),
        "docProps/core.xml": core.encode("utf-8"),
        "word/_rels/document.xml.rels": ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                                         '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                         + "".join(rels) + "</Relationships>").encode("utf-8"),
        "word/document.xml": document.encode("utf-8"),
        "word/styles.xml": _styles().encode("utf-8"),
        "word/numbering.xml": _numbering("".join(nums)).encode("utf-8"),
        "word/settings.xml": settings.encode("utf-8"),
        "word/footer1.xml": footer.encode("utf-8"),
    })
    if header:
        files["word/header1.xml"] = header.encode("utf-8")
    info = {"title": title, "headings": len(headings), "tables": doc.tables, "figures": doc.figures,
            "charts": len(doc.charts), "images": len(doc.media), "toc": has_toc, "warnings": doc.warnings}
    return files, info


def toc_pages_with_word(path: str, timeout_s: float = 60.0) -> Tuple[Optional[List[str]], Optional[str]]:
    """有目錄時，用電腦上的 Word（有安裝才用）唯讀開檔、讓它排版算出每一章的頁碼，再關掉、不存檔。
    （讓 Word 另存會把樣式代號改成各語系 Word 的內部代號，之後自動改檔、讀章節會找不到，所以只借它算頁碼。）
    回傳 (頁碼清單, 錯誤原因)；只關自己開的 Word 執行個體。"""
    import threading
    result: Dict[str, Any] = {}

    def work():
        try:
            import pythoncom
            import win32com.client
        except Exception:
            result["err"] = "沒有 pywin32"
            return
        pythoncom.CoInitialize()
        app = doc = None
        try:
            app = win32com.client.DispatchEx("Word.Application")      # 新的 Word 執行個體，不碰使用者開著的
            app.Visible = False
            app.DisplayAlerts = 0
            doc = app.Documents.Open(os.path.abspath(path), False, True, False)   # 唯讀
            pages: List[str] = []
            if doc.TablesOfContents.Count:
                toc = doc.TablesOfContents(1)
                toc.Update()
                for para in toc.Range.Paragraphs:
                    t = str(para.Range.Text).strip("\r\x07 ")
                    m = re.search(r"\t\s*(\d+)\s*$", t)
                    pages.append(m.group(1) if m else "")
            result["pages"] = pages
        except Exception as e:
            result["err"] = f"Word 算目錄頁碼失敗：{e}"
        finally:
            try:
                if doc is not None:
                    doc.Close(0)
            except Exception:
                pass
            try:
                if app is not None:
                    app.Quit(0)
            except Exception:
                pass
            pythoncom.CoUninitialize()
    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(timeout_s)
    if th.is_alive():
        return None, "Word 算目錄頁碼逾時"
    return result.get("pages"), result.get("err")


def _save(p: Path, files: Dict[str, bytes]) -> None:
    tmp = p.with_name(p.name + ".tmp")
    files = dict(files)
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", files.pop("[Content_Types].xml"))     # 要放第一個
        for name, data in files.items():
            z.writestr(name, data)
    os.replace(tmp, p)


def write_docx(path: Union[str, Path], markdown: str, base_dir: Optional[str] = None,
               landscape: bool = False, update_toc: bool = True) -> Dict[str, Any]:
    files, info = build(markdown, base_dir, landscape)
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    _save(p, files)
    note = "Word 文件已產生：標題樣式、表格、清單" + ("、原生圖表（右鍵可編輯資料）" if info["charts"] else "") + \
           ("、圖片" if info["images"] else "") + "，頁尾有頁碼。"
    if info["toc"]:
        pages, err = toc_pages_with_word(str(p)) if update_toc and os.name == "nt" else (None, "未更新")
        ok = bool(pages) and any(pages)
        if ok:
            files, info2 = build(markdown, base_dir, landscape, toc_pages=pages)
            _save(p, files)
        info["toc_updated"] = ok
        note += "目錄頁碼已排好。" if ok else "目錄已列出章節；頁碼在 Word 裡對目錄按右鍵 →「更新功能變數」即可補上。"
    return {"ok": True, "path": str(p), "format": "docx", **info, "note": note}
