# -*- coding: utf-8 -*-
"""
本機產生 PDF（不需要安裝任何套件、不需要 Office）。

做法：把 Markdown 或 HTML 排成一頁頁的 HTML，交給電腦上已經有的 Chromium 系瀏覽器
（Edge 在每台 Windows 10/11 都有；也接受 Chrome／Brave）用無頭模式「列印成 PDF」。

- page：A4（直式文件）、A4-landscape、16:9（簡報／企劃書）。
- 16:9 模式下，每個「# 一級標題」或「---」分隔線開新的一頁；文件模式只有「---」或 <!-- pagebreak --> 換頁。
- page_numbers=True：每頁右下角加「PAGE 01」這種頁碼（第一頁封面不加）。
- 圖：可直接寫 <svg>…</svg>、```svg 區塊、<img src="本機圖片路徑">；
  也可以用 ```flow（A -> B -> C 一行一條路徑）畫架構／流程圖，
  ```sequence（甲 -> 乙: 訊息）畫時序圖，不必自己寫 SVG。
"""
from __future__ import annotations

import html
import os
import re
import shutil
import subprocess
import time
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from .office_render import parse

PAGE_SIZES = {
    "a4": ("210mm", "297mm"),
    "a4-landscape": ("297mm", "210mm"),
    "16:9": ("338.67mm", "190.5mm"),
}
_PAGE_ALIASES = {"16x9": "16:9", "slides": "16:9", "slide": "16:9", "presentation": "16:9", "簡報": "16:9",
                 "landscape": "a4-landscape", "a4landscape": "a4-landscape", "橫式": "a4-landscape",
                 "portrait": "a4", "document": "a4", "直式": "a4"}

_SVG_BLOCK = re.compile(r"<svg\b.*?</svg>", re.S | re.I)
_PAGEBREAK = re.compile(r"^\s*<!--\s*page\s*-?break\s*-->\s*$", re.I | re.M)


def normalize_page(page: str) -> str:
    p = (page or "a4").strip().lower().replace(" ", "")
    p = _PAGE_ALIASES.get(p, p)
    return p if p in PAGE_SIZES else "a4"


# ---------------------------------------------------------------- 圖
def _wrap(text: str, width: int) -> List[str]:
    """依「中文算 2、英數算 1」的寬度斷行。"""
    lines, cur, w = [], "", 0
    for ch in text:
        cw = 2 if ord(ch) > 0x2E80 else 1
        if w + cw > width and cur:
            lines.append(cur)
            cur, w = "", 0
        cur += ch
        w += cw
    if cur:
        lines.append(cur)
    return lines or [""]


def _box(x: float, y: float, w: float, h: float, label: str, fill: str = "#EAF1FB") -> str:
    lines = _wrap(label, max(6, int(w / 8)))[:3]
    ty = y + h / 2 - (len(lines) - 1) * 9
    texts = "".join(f'<text x="{x + w / 2:.0f}" y="{ty + i * 18:.0f}" text-anchor="middle" '
                    f'dominant-baseline="middle">{html.escape(t)}</text>' for i, t in enumerate(lines))
    return (f'<rect x="{x:.0f}" y="{y:.0f}" width="{w:.0f}" height="{h:.0f}" rx="8" fill="{fill}" '
            f'stroke="#2F5597" stroke-width="1.5"/>{texts}')


_ARROW_DEF = ('<defs><marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
              'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#2F5597"/></marker></defs>')


def flow_svg(src: str) -> str:
    """```flow：每行一條路徑「A -> B -> C」（可加「A -> B: 標註」）。同一個名稱只畫一個方塊，依先後分層由左到右。"""
    edges: List[Tuple[str, str, str]] = []
    order: List[str] = []
    for raw in src.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        label = ""
        if ":" in line.split("->")[-1]:
            line, label = line.rsplit(":", 1)
            label = label.strip()
        parts = [p.strip() for p in re.split(r"-+>|→", line) if p.strip()]
        for p in parts:
            if p not in order:
                order.append(p)
        for a, b in zip(parts, parts[1:]):
            edges.append((a, b, label if b == parts[-1] else ""))
    if not order:
        return ""
    level = {n: 0 for n in order}
    for _ in range(len(order)):
        changed = False
        for a, b, _l in edges:
            if a != b and level[b] <= level[a] and level[a] + 1 < len(order):
                level[b] = level[a] + 1
                changed = True
        if not changed:
            break
    cols: Dict[int, List[str]] = {}
    for n in order:
        cols.setdefault(level[n], []).append(n)
    bw, bh, gx, gy = 150, 56, 70, 26
    ncol = max(cols) + 1
    nrow = max(len(v) for v in cols.values())
    W, H = ncol * bw + (ncol - 1) * gx + 40, nrow * bh + (nrow - 1) * gy + 40
    pos: Dict[str, Tuple[float, float]] = {}
    for c, names in cols.items():
        off = (H - (len(names) * bh + (len(names) - 1) * gy)) / 2
        for r, n in enumerate(names):
            pos[n] = (20 + c * (bw + gx), off + r * (bh + gy))
    parts_svg = [_ARROW_DEF]
    for a, b, lab in edges:
        (ax, ay), (bx, by) = pos[a], pos[b]
        if bx > ax:
            x1, y1, x2, y2 = ax + bw, ay + bh / 2, bx, by + bh / 2
        else:   # 往回或同一欄：從底部連
            x1, y1, x2, y2 = ax + bw / 2, ay + bh, bx + bw / 2, by + (0 if by > ay else bh)
        parts_svg.append(f'<line x1="{x1:.0f}" y1="{y1:.0f}" x2="{x2:.0f}" y2="{y2:.0f}" stroke="#2F5597" '
                         f'stroke-width="1.6" marker-end="url(#arr)"/>')
        if lab:
            parts_svg.append(f'<text x="{(x1 + x2) / 2:.0f}" y="{(y1 + y2) / 2 - 6:.0f}" text-anchor="middle" '
                             f'font-size="12" fill="#404040">{html.escape(lab)}</text>')
    parts_svg += [_box(x, y, bw, bh, n) for n, (x, y) in pos.items()]
    return (f'<svg class="diagram" viewBox="0 0 {W:.0f} {H:.0f}" xmlns="http://www.w3.org/2000/svg" '
            f'font-size="14">{"".join(parts_svg)}</svg>')


def sequence_svg(src: str) -> str:
    """```sequence：每行「甲 -> 乙: 訊息」（-->  代表回覆，畫虛線）。參與者依出現順序由左到右。"""
    msgs: List[Tuple[str, str, str, bool]] = []
    actors: List[str] = []
    for raw in src.splitlines():
        m = re.match(r"\s*(.+?)\s*(-->|->|→)\s*(.+?)\s*(?::\s*(.*))?$", raw)
        if not m:
            continue
        a, arrow, b, text = m.group(1), m.group(2), m.group(3), (m.group(4) or "").strip()
        for n in (a, b):
            if n not in actors:
                actors.append(n)
        msgs.append((a, b, text, arrow == "-->"))
    if not actors:
        return ""
    bw, bh, gx, step = 140, 44, 50, 40
    W = len(actors) * bw + (len(actors) - 1) * gx + 40
    H = bh + 30 + len(msgs) * step + 30
    cx = {n: 20 + i * (bw + gx) + bw / 2 for i, n in enumerate(actors)}
    out = [_ARROW_DEF]
    for n, x in cx.items():
        out.append(_box(x - bw / 2, 10, bw, bh, n))
        out.append(f'<line x1="{x:.0f}" y1="{10 + bh}" x2="{x:.0f}" y2="{H - 10}" stroke="#A6A6A6" '
                   f'stroke-dasharray="4 4"/>')
    for i, (a, b, text, reply) in enumerate(msgs):
        text = re.sub(r"^\s*\d+\s*[.)、．]\s*", "", text)     # 自己寫了編號就不重複編
        y = 10 + bh + 30 + i * step
        dash = ' stroke-dasharray="6 4"' if reply else ""
        if a == b:
            x = cx[a]
            out.append(f'<path d="M{x:.0f},{y:.0f} h40 v16 h-38" fill="none" stroke="#2F5597" '
                       f'stroke-width="1.5"{dash} marker-end="url(#arr)"/>')
            out.append(f'<text x="{x + 46:.0f}" y="{y + 4:.0f}" font-size="12">{i + 1}. {html.escape(text)}</text>')
            continue
        out.append(f'<line x1="{cx[a]:.0f}" y1="{y:.0f}" x2="{cx[b]:.0f}" y2="{y:.0f}" stroke="#2F5597" '
                   f'stroke-width="1.5"{dash} marker-end="url(#arr)"/>')
        out.append(f'<text x="{(cx[a] + cx[b]) / 2:.0f}" y="{y - 6:.0f}" text-anchor="middle" font-size="12">'
                   f'{i + 1}. {html.escape(text)}</text>')
    return (f'<svg class="diagram" viewBox="0 0 {W:.0f} {H:.0f}" xmlns="http://www.w3.org/2000/svg" '
            f'font-size="14">{"".join(out)}</svg>')


# ---------------------------------------------------------------- Markdown → HTML
def _inline(text: str) -> str:
    """跳脫後再套 **粗體**、`程式碼`、[連結](網址)、裸網址、<img>（只放行本機圖片標籤）。"""
    keep: List[str] = []

    def _stash(s: str) -> str:
        keep.append(s)
        return f"\x00{len(keep) - 1}\x00"
    t = re.sub(r"<img\s[^>]*src=[\"'][^\"']+[\"'][^>]*>", lambda m: _stash(m.group(0)), text or "", flags=re.I)
    t = re.sub(r"<br\s*/?>", lambda m: _stash("<br>"), t, flags=re.I)
    # 常見的行內標籤（<span class="highlight">、<mark>、<u>…）保留；屬性只放行 class／style，事件屬性一律去掉
    t = re.sub(r"</?(?:span|b|i|em|strong|u|mark|small|sup|sub|s|del|ins)(?:\s+(?:class|style)=\"[^\"<>]*\")*\s*>",
               lambda m: _stash(m.group(0)), t, flags=re.I)
    t = html.escape(t, quote=False)
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
    t = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: f"<b>{m.group(1) or m.group(2)}</b>", t)
    t = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', t)
    t = re.sub(r"(?<![\"'>=])(https?://[^\s<>\"'）)，。]+)", r'<a href="\1">\1</a>', t)
    return re.sub(r"\x00(\d+)\x00", lambda m: keep[int(m.group(1))], t)


def _blocks_html(md: str) -> str:
    out: List[str] = []
    in_list = ""
    for b in parse(md):
        t = b["type"]
        want = "ul" if t == "bullet" else "ol" if t == "number" else ""
        if in_list and want != in_list:
            out.append(f"</{in_list}>")
            in_list = ""
        if want and not in_list:
            out.append(f"<{want}>")
            in_list = want
        if t == "heading":
            lvl = min(6, max(1, int(b.get("level") or 1)))
            out.append(f"<h{lvl}>{_inline(b['text'])}</h{lvl}>")
        elif t in ("bullet", "number"):
            out.append(f"<li>{_inline(b['text'])}</li>")
        elif t == "para":
            out.append(f"<p>{_inline(b['text'])}</p>")
        elif t == "code":
            out.append(f"<pre>{html.escape(b['text'])}</pre>")
        elif t == "table":
            rows = b["rows"]
            head = "".join(f"<th>{_inline(c)}</th>" for c in rows[0])
            body = "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in rows[1:])
            out.append(f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>")
    if in_list:
        out.append(f"</{in_list}>")
    return "\n".join(out)


_FENCED_DIAGRAM = re.compile(r"^[ \t]*(```|~~~)[ \t]*(flow|flowchart|architecture|sequence|svg|mermaid)[ \t]*\n(.*?)\n[ \t]*\1[ \t]*$",
                             re.S | re.M | re.I)
_MM_NODE = re.compile(r"([A-Za-z0-9_一-鿿]+)\s*(?:\[\[?\(?\{?\"?([^\]\)\}\"]*)\"?\}?\)?\]?\]|\(\(?\"?([^\)\"]*)\"?\)?\)|\{\"?([^\}\"]*)\"?\})?")


def mermaid_svg(src: str) -> str:
    """常見的 mermaid 寫法轉成內建圖：flowchart／graph（A[標籤] --> B）與 sequenceDiagram（A->>B: 訊息）。"""
    lines = [l.strip() for l in src.strip().splitlines() if l.strip() and not l.strip().startswith("%%")]
    if not lines:
        return ""
    head = lines[0].lower()
    if head.startswith("sequencediagram"):
        alias: Dict[str, str] = {}
        out = []
        for l in lines[1:]:
            m = re.match(r"(?:participant|actor)\s+(\S+)(?:\s+as\s+(.+))?$", l, re.I)
            if m:
                alias[m.group(1)] = (m.group(2) or m.group(1)).strip()
                continue
            m = re.match(r"(.+?)\s*(--?>>|--?>|--?x|--?\))\s*[+-]?(.+?)\s*:\s*(.*)$", l)
            if m:
                a, b = alias.get(m.group(1).strip(), m.group(1).strip()), alias.get(m.group(3).strip(), m.group(3).strip())
                out.append(f"{a} {'-->' if m.group(2).startswith('--') else '->'} {b}: {m.group(4)}")
        return sequence_svg("\n".join(out))
    if head.startswith(("flowchart", "graph")):
        labels: Dict[str, str] = {}
        out = []
        for l in lines[1:]:
            if re.match(r"(subgraph|end|style|classDef|class|linkStyle|click)\b", l):
                continue
            parts = re.split(r"\s*(?:-{2,}>|={2,}>|-\.->|-{2,}|→)(?:\|([^|]*)\|)?\s*", l)
            names, label = [], ""
            for i, p in enumerate(parts):
                if p is None:
                    continue
                if i % 2 == 1:          # 箭頭上的 |標註|
                    label = p.strip() or label
                    continue
                m = _MM_NODE.match(p.strip())
                if not m:
                    continue
                key = m.group(1)
                text = next((g for g in m.groups()[1:] if g), "")
                if text:
                    labels[key] = text.strip()
                names.append(key)
            if len(names) >= 2:
                out.append(" -> ".join(names) + (f": {label}" if label else ""))
        body = "\n".join(out)
        for key in sorted(labels, key=len, reverse=True):
            body = re.sub(rf"(?<![\w一-鿿]){re.escape(key)}(?![\w一-鿿])",
                          lambda _m, v=labels[key]: v.replace(":", "："), body)
        return flow_svg(body)
    return ""


_DIRECTIVE = re.compile(r"^\s*_?(marp|theme|size|paginate|header|footer|class|backgroundColor|backgroundImage|"
                        r"color|style|math|headingDivider|title|description|author|lang)\s*:.*$", re.I)


def strip_slide_directives(md: str) -> Tuple[str, Dict[str, str]]:
    """去掉 Marp 這類簡報 Markdown 的設定（開頭 --- 設定區、<!-- footer: … --> 註解），回傳 (內容, 設定)。"""
    meta: Dict[str, str] = {}
    md = md.replace("\r\n", "\n").lstrip("﻿")
    m = re.match(r"\s*---\n((?:[^\n]*\n){0,40}?)---\n", md)
    if m and all(_DIRECTIVE.match(l) or not l.strip() for l in m.group(1).splitlines()):
        for l in m.group(1).splitlines():
            if ":" in l:
                k, v = l.split(":", 1)
                meta[k.strip().lstrip("_").lower()] = v.strip().strip("\"'")
        md = md[m.end():]

    def _comment(c: "re.Match[str]") -> str:
        body = c.group(1).strip()
        if re.fullmatch(r"page\s*-?break", body, re.I):
            return c.group(0)
        if _DIRECTIVE.match(body) and "paginate" in body.lower():
            meta["paginate"] = body.split(":", 1)[1].strip()
        return ""
    md = re.sub(r"<!--(.*?)-->", _comment, md, flags=re.S)
    return md, meta


def _directive_only(page: str) -> bool:
    lines = [l for l in page.splitlines() if l.strip()]
    return bool(lines) and all(_DIRECTIVE.match(l) for l in lines)


def _split_pages(md: str, slides: bool) -> List[str]:
    md = _PAGEBREAK.sub("\n\x0c\n", md.replace("\r\n", "\n"))
    lines = md.split("\n")
    pages: List[List[str]] = [[]]
    fence = ""
    for ln in lines:
        s = ln.strip()
        if s.startswith(("```", "~~~")):
            fence = "" if fence else s[:3]
        if not fence:
            if s == "\x0c" or re.fullmatch(r"([-*_])(\s*\1){2,}", s):
                pages.append([])
                continue
            if slides and re.match(r"^#\s+\S", ln) and any(x.strip() for x in pages[-1]):
                pages.append([])
        pages[-1].append(ln)
    out = ["\n".join(p).strip("\n") for p in pages if any(x.strip() for x in p)]
    out = [_LEAD_DIRECTIVES.sub("", p) for p in out]
    return [p for p in out if p.strip() and not _directive_only(p)]      # 只有「footer: …」這種設定的頁不是內容頁


_LEAD_DIRECTIVES = re.compile(r"\A(?:\s*_?(?:marp|paginate|header|footer|class|backgroundColor|backgroundImage|theme|size)"
                              r"\s*:[^\n]*\n)+", re.I)


def markdown_to_pages(md: str, slides: bool) -> List[str]:
    """回傳每一頁的 HTML 片段。"""
    pages_html = []
    for page in _split_pages(md, slides):
        keep: List[str] = []

        def _stash(svg: str) -> str:
            keep.append(svg)
            return f"\n\nSVGSLOT{len(keep) - 1}\n\n"

        def _diagram(m: "re.Match[str]") -> str:
            kind, body = m.group(2).lower(), m.group(3)
            svg = (sequence_svg(body) if kind == "sequence" else body if kind == "svg"
                   else mermaid_svg(body) if kind == "mermaid" else flow_svg(body))
            if not svg:
                return m.group(0)
            return _stash(f'<figure>{svg}</figure>')
        page = _FENCED_DIAGRAM.sub(_diagram, page)
        page = _SVG_BLOCK.sub(lambda m: _stash(f"<figure>{m.group(0)}</figure>"), page)
        body = _blocks_html(page)
        body = re.sub(r"<p>SVGSLOT(\d+)</p>", lambda m: keep[int(m.group(1))], body)
        pages_html.append(body)
    return pages_html


_CSS = """
@page {{ size: {w} {h}; margin: 0; }}
* {{ box-sizing: border-box; }}
html, body {{ margin: 0; padding: 0; }}
body {{ font-family: "Microsoft JhengHei", "PingFang TC", "Noto Sans CJK TC", "Segoe UI", sans-serif;
       color: #1f1f1f; font-size: {fs}; line-height: 1.5; -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
.page {{ width: {w}; min-height: {h}; padding: {pad}; position: relative; page-break-after: always;
         break-after: page; display: flex; flex-direction: column; }}
.page:last-child {{ page-break-after: auto; break-after: auto; }}
h1 {{ font-size: 1.9em; color: #1F3864; margin: 0 0 .4em; border-bottom: 3px solid #2F5597; padding-bottom: .15em; }}
h2 {{ font-size: 1.4em; color: #1F3864; margin: .5em 0 .3em; }}
h3 {{ font-size: 1.15em; color: #2F5597; margin: .4em 0 .2em; }}
p {{ margin: .25em 0; }} ul, ol {{ margin: .2em 0 .3em 1.3em; padding: 0; }} li {{ margin: .1em 0; }}
table {{ border-collapse: collapse; margin: .4em 0; font-size: .92em; }}
th, td {{ border: 1px solid #8EA9DB; padding: .25em .55em; vertical-align: top; }}
th {{ background: #D9E2F3; }}
pre {{ background: #F2F2F2; padding: .5em; font-family: Consolas, monospace; font-size: .85em; white-space: pre-wrap; }}
code {{ background: #F2F2F2; font-family: Consolas, monospace; padding: 0 .2em; }}
a {{ color: #2F5597; word-break: break-all; }}
figure {{ margin: .4em 0; text-align: center; flex: 0 1 auto; min-height: 0; }}
figure svg, figure img, p img {{ max-width: 100%; max-height: var(--figmax, {figmax}); height: auto; }}
svg.diagram text {{ font-family: inherit; fill: #1f1f1f; }}
.pageno {{ position: absolute; right: 1.2em; bottom: .7em; font-size: .75em; color: #7F7F7F; letter-spacing: .05em; }}
.highlight, mark {{ background: #FFF2CC; font-weight: 600; padding: 0 .15em; }}
.cover {{ justify-content: center; }}
.cover h1 {{ font-size: 2.4em; border: none; }}
"""


# 簡報頁列印前實際量高度：超出一頁就先逐步縮圖，還不夠再縮字，避免圖被整張擠到下一頁
_FIT_JS = """<script>(function(){
var p=document.createElement('div');p.style.cssText='position:absolute;height:__H__';document.body.appendChild(p);
var H=p.getBoundingClientRect().height;p.remove();
document.querySelectorAll('section.page').forEach(function(s){
  var figs=s.querySelectorAll('figure svg, figure img, p img'), fs=1;
  for(var k=0;k<30&&s.getBoundingClientRect().height>H+1;k++){
    var shrunk=false;
    figs.forEach(function(f){var c=f.getBoundingClientRect().height;if(c>90){f.style.maxHeight=(c*0.88)+'px';shrunk=true;}});
    if(!shrunk){if(fs<=0.7)break;fs-=0.05;s.style.fontSize=fs+'em';}
  }
});})();</script>"""


def build_html(content: str, page: str = "a4", page_numbers: bool = False, title: str = "") -> Tuple[str, int]:
    """Markdown 或完整 HTML → 可列印的 HTML。回傳 (html, 預計頁數；HTML 輸入時回 0)。"""
    page = normalize_page(page)
    w, h = PAGE_SIZES[page]
    slides = page == "16:9"
    text = content or ""
    if re.match(r"\s*(<!doctype|<html)", text, re.I):
        if "@page" not in text:
            text = re.sub(r"</head>", f"<style>@page {{ size: {w} {h}; margin: 0; }}</style></head>", text, 1, flags=re.I)
        return text, 0
    css = _CSS.format(w=w, h=h, pad="1.4cm 1.8cm 1.3cm" if slides else "1.8cm 2cm",
                      fs="15px" if slides else "11.5pt", figmax="105mm" if slides else "200mm")
    text, meta = strip_slide_directives(text)
    if str(meta.get("paginate", "")).lower() in ("true", "yes", "1") or "page" in meta.get("footer", "").lower():
        page_numbers = True
    pages = markdown_to_pages(text, slides) if not re.match(r"\s*<(section|div|svg|h\d|p)\b", text, re.I) else [text]
    divs = []
    for i, body in enumerate(pages):
        no = f'<div class="pageno">PAGE {i:02d}</div>' if page_numbers and i > 0 else ""
        cls = "page cover" if slides and i == 0 else "page"
        style = ""
        nfig = body.count("<figure")
        if slides and nfig:
            # 一頁 16:9 只有約 150mm 可用：扣掉文字行，剩下的高度平分給這頁的圖，圖才不會被整張擠到下一頁
            lines = len(re.findall(r"<(p|li|tr|h2|h3|pre)\b", body))
            style = f' style="--figmax: {max(35, min(105, (150 - 7 * lines) / nfig)):.0f}mm"'
        divs.append(f'<section class="{cls}"{style}>{body}{no}</section>')
    fit = _FIT_JS.replace("__H__", h) if slides else ""
    doc = (f'<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
           f'<style>{css}</style></head><body class="{"slides" if slides else "doc"}">{"".join(divs)}{fit}</body></html>')
    return doc, len(pages)


# ---------------------------------------------------------------- 列印
def find_browsers() -> List[str]:
    """可用來列印的 Chromium 系瀏覽器（預設瀏覽器優先，再來 Edge、Chrome），不重複。"""
    out: List[str] = []
    seen = set()
    try:
        from .browser_controller import BrowserController
        cands = [str(p) for p in BrowserController._candidate_browser_paths() if p]
    except Exception:
        cands = []
    for exe in ("msedge", "chrome", "chromium", "brave"):
        found = shutil.which(exe)
        if found:
            cands.append(found)
    for c in cands:
        key = os.path.normcase(os.path.abspath(c))
        if key not in seen and Path(c).is_file():
            seen.add(key)
            out.append(c)
    return out


def find_browser() -> Optional[str]:
    b = find_browsers()
    return b[0] if b else None


last_error = ""
ATTEMPT_TIMEOUT = 45   # 每個瀏覽器最多等幾秒；正常 1～5 秒就印好


def _kill_tree(proc: "subprocess.Popen") -> None:
    """結束瀏覽器和它開出來的所有子程序（只動這次自己開的那一組）。"""
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=15,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def _print_once(exe: str, src: Path, tmp_pdf: Path, profile: Path, timeout: float) -> Tuple[bool, str]:
    """用一個瀏覽器印一次。PDF 寫好、大小穩定就算完成（有時瀏覽器印完不會自己結束，不必等它）。"""
    cmd = [exe, "--headless=new", "--disable-gpu", "--in-process-gpu", "--no-first-run",
           "--no-default-browser-check", "--disable-extensions", "--allow-file-access-from-files",
           "--disable-background-networking", "--disable-component-update", "--no-service-autorun",
           f"--user-data-dir={profile}", "--no-pdf-header-footer", "--print-to-pdf-no-header",
           "--virtual-time-budget=4000", f"--print-to-pdf={tmp_pdf}", src.resolve().as_uri()]
    log_path = profile.parent / f"{profile.name}.log"
    # 輸出寫到檔案而不是管線：瀏覽器的子程序若沒結束，也不會讓我們卡在等管線關閉
    with open(log_path, "w", encoding="utf-8", errors="replace") as logf:
        proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        t0 = time.monotonic()
        last_size, stable = -1, 0
        while time.monotonic() - t0 < timeout:
            done = proc.poll() is not None
            size = tmp_pdf.stat().st_size if tmp_pdf.is_file() else -1
            if size >= 200 and size == last_size:
                stable += 1
            else:
                stable = 0
            last_size = size
            if done or stable >= 3:   # 結束了，或 PDF 已寫好且 1.5 秒沒再變大
                break
            time.sleep(0.5)
        timed_out = proc.poll() is None and not (tmp_pdf.is_file() and tmp_pdf.stat().st_size >= 200)
        if proc.poll() is None:
            _kill_tree(proc)
    if tmp_pdf.is_file() and tmp_pdf.stat().st_size >= 200:
        return True, ""
    try:
        tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[-300:]
    except OSError:
        tail = ""
    name = Path(exe).stem
    if timed_out:
        return False, f"{name} 列印超過 {int(timeout)} 秒沒有完成"
    return False, f"{name} 沒有產出 PDF：{tail}" if tail else f"{name} 沒有產出 PDF"


def html_to_pdf(html_text: str, out_path: Union[str, Path], timeout: int = ATTEMPT_TIMEOUT,
                base_dir: Optional[Union[str, Path]] = None) -> bool:
    """用無頭 Edge／Chrome 列印；第一個瀏覽器卡住或失敗就換下一個再試。base_dir：相對路徑圖片的基準資料夾。"""
    global last_error
    last_error = ""
    browsers = find_browsers()
    if not browsers:
        last_error = "找不到 Edge 或 Chrome，無法產生 PDF。"
        return False
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="syntra_pdf_"))
    src_dir = Path(base_dir) if base_dir and Path(base_dir).is_dir() else work
    src = src_dir / f".syntra_pdf_{os.getpid()}_{id(html_text)}.html"
    errors: List[str] = []
    try:
        src.write_text(html_text, encoding="utf-8")
        for k, exe in enumerate(browsers[:3]):
            tmp_pdf = work / f"out{k}.pdf"
            ok, err = _print_once(exe, src, tmp_pdf, work / f"profile{k}", min(timeout, ATTEMPT_TIMEOUT))
            if ok:
                shutil.move(str(tmp_pdf), str(out))
                return True
            errors.append(err)
        last_error = "；".join(errors) + "。請稍後再試（瀏覽器可能正在更新），或關掉卡住的瀏覽器視窗。"
        return False
    finally:
        try:
            src.unlink()
        except OSError:
            pass
        shutil.rmtree(work, ignore_errors=True)


def pdf_info(path: Union[str, Path]) -> Dict[str, Any]:
    try:
        from pypdf import PdfReader
        r = PdfReader(str(path))
        box = r.pages[0].mediabox if r.pages else None
        return {"pages": len(r.pages),
                "page_size_pt": [round(float(box.width)), round(float(box.height))] if box else None}
    except Exception as e:  # noqa: BLE001
        return {"pages": None, "info_error": f"{type(e).__name__}: {e}"[:160]}


def write_pdf(path: Union[str, Path], content: str, page: str = "a4", page_numbers: bool = False,
              title: str = "", base_dir: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    doc, planned = build_html(content, page, page_numbers, title or Path(path).stem)
    ok = html_to_pdf(doc, path, base_dir=base_dir or Path(path).parent)
    if not ok:
        return {"ok": False, "error": last_error}
    res = {"ok": True, "path": str(path), "page": normalize_page(page), **pdf_info(path)}
    try:   # 讀回實際印出的文字，讓模型確認內容真的在 PDF 裡（不是只印出一行說明）
        from pypdf import PdfReader
        txt = " ".join((pg.extract_text() or "") for pg in PdfReader(str(path)).pages[:2])
        res["preview"] = re.sub(r"\s+", " ", txt).strip()[:200]
    except Exception:
        pass
    plain = re.sub(r"<[^>]+>|\s+", "", content or "")
    if len(plain) < 300:
        res["warning"] = (f"PDF 只有 {len(plain)} 個字的內容。如果你要轉換的是已經寫好的 .md／.html 檔，"
                          "請用 source_path 指定那個檔案（content 留空），不要把說明文字或路徑當內容。")
    if planned and res.get("pages") and res["pages"] > planned:
        res["note"] = (f"排了 {planned} 頁的內容印出來變成 {res['pages']} 頁：有頁面內容太多被擠到下一頁，"
                       "請把那幾頁的文字精簡或拆成兩頁再重寫一次。")
    return res
