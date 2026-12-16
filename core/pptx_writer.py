# -*- coding: utf-8 -*-
"""
Markdown → PowerPoint 簡報（.pptx）。AI 只要寫內容，版面、配色、字級由程式統一處理，打開就能報告、也能再自己修改。

每一頁用「---」或「# 標題」分開：
- 第一頁只有「# 標題」＋一兩行 → 封面（大標題＋副標）
- 只有「# 章節名」（＋最多一行說明）→ 章節分隔頁（自動編號 01、02…）；標題是「謝謝／Q&A」→ 結尾頁
- 一般頁：「# 或 ## 標題」＋條列（- / 1.）、段落、表格（| a | b |）、圖片（![說明](本機圖片路徑)）、圖表：
    ```chart
    type: bar            （bar 長條／column 直條／line 折線／pie 圓餅／doughnut 環圈／area 面積）
    title: 各季營收（萬元）
    categories: Q1, Q2, Q3, Q4
    2025: 120, 135, 150, 170
    2026: 140, 160, 175, 210
    ```
  條列和表格／圖表／圖片同一頁時，自動排成左文右圖。
- 講者備忘稿：在該頁寫「Note: …」或「備註：…」，會放進 PowerPoint 的備忘稿，不會出現在投影片上。

版型會依內容自動選（也可以在該頁寫一行「layout: 名稱」指定）：
- stats   重點數字卡：2～4 點，每點「**87%** 說明」或「87%：說明」
- cards   重點卡片：2～6 點，每點「**小標**：一句說明」（小標前可放一個 emoji 當圖示）
- process 流程／時間軸：標題有「步驟、流程、階段、時程、里程碑」或寫 layout: process，3～6 點
- agenda  議程／目錄：標題是「議程、目錄、大綱、Agenda」
- compare 對照：頁內兩～三個「## 小標」各帶條列（例如 優點／缺點、方案 A／方案 B）
- quote   引言：整頁只有「> 引言」（可加一行「— 出處」）
- statement 一句話大字頁：整頁只有一段短文字
- 任何內容頁加一行「重點：…」（或 結論：、💡 …）會變成頁面下方的重點提示框。

文字太多時自動縮小字級（最小 14pt，卡片 12pt）；縮到最小還放不下就在結果 warnings 回報「第 N 頁太擠」，要 AI 拆頁重寫。
表格、圖表都是 PowerPoint 原生物件（可以直接在 PowerPoint 裡改數字）。
"""
from __future__ import annotations

import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple

# 每個配色：主色、強調色、內文、次要文字、頁面底色、卡片底色、卡片框線、淺色提示底、封面底、封面字、封面副標
_T = ("primary", "accent", "text", "muted", "bg", "card", "line", "soft", "cover_bg", "cover_text", "cover_sub")
THEMES: Dict[str, Dict[str, Any]] = {
    "blue": dict(zip(_T, ("1F4E79", "2E86C1", "1B2631", "6B7A8C", "F4F7FB", "FFFFFF", "D6E2EF", "E3EEF9",
                          "16365C", "FFFFFF", "BFD7EE"))),
    "green": dict(zip(_T, ("1E6B52", "27AE60", "1B2631", "687A72", "F3FAF6", "FFFFFF", "D3E9DD", "DFF3E7",
                           "154D3B", "FFFFFF", "BFE3D0"))),
    "orange": dict(zip(_T, ("A04000", "E67E22", "1B2631", "7C6F64", "FDF8F2", "FFFFFF", "F1DECB", "FCEBD9",
                            "7A3100", "FFFFFF", "F5CBA7"))),
    "purple": dict(zip(_T, ("4A235A", "8E44AD", "1B2631", "746A7B", "F8F4FB", "FFFFFF", "E3D7EC", "EEE3F5",
                            "3B1C48", "FFFFFF", "D7BDE2"))),
    "gray": dict(zip(_T, ("2C3E50", "5D6D7E", "1B2631", "6E7781", "F5F6F7", "FFFFFF", "DDE1E5", "E8EBEE",
                          "1F2D3A", "FFFFFF", "C8D0D8"))),
    "teal": dict(zip(_T, ("0E5E6F", "14A3A3", "17252A", "5F7479", "F2F8F8", "FFFFFF", "CFE6E6", "DDF1F1",
                          "0B4855", "FFFFFF", "B5DEDE"))),
    "rose": dict(zip(_T, ("8E2A4A", "E0607E", "2A1B21", "7D6870", "FCF5F7", "FFFFFF", "F0D7DF", "FAE3EA",
                          "6E1F39", "FFFFFF", "F3C3D1"))),
    "dark": dict(zip(_T, ("38BDF8", "F59E0B", "F1F5F9", "94A3B8", "0F172A", "1E293B", "334155", "1E3A5F",
                          "020617", "F8FAFC", "93C5FD"))),
}
THEME_NAMES = tuple(THEMES)
CHART_COLORS = ("2E86C1", "E67E22", "27AE60", "8E44AD", "C0392B", "16A085", "F1C40F", "7F8C8D")
FONT = "Microsoft JhengHei"          # 微軟正黑體：Windows 內建、繁中顯示正常
EMOJI_FONT = "Segoe UI Emoji"
MIN_PT, MAX_PT = 14, 28
LAYOUTS = ("auto", "bullets", "stats", "cards", "process", "agenda", "compare", "quote", "statement", "photo", "split")

_IMG = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)\s*$")
_NOTE = re.compile(r"^(?:>\s*)?(?:[-*•]\s*)?(?:\*\*)?(?:note|notes|speaker notes|備註|備忘|講稿|講者備註|講者備忘|講師備忘)(?:\*\*)?\s*[:：]\s*(?:\*\*)?\s*(.*)$", re.I)
_BULLET = re.compile(r"^(\s*)([-*•]|\d+[.)、])\s+(.*)$")
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_LAYOUT = re.compile(r"^(?:layout|版面|版型)\s*[:：]\s*([A-Za-z]+)\s*$", re.I)
_TAKEAWAY = re.compile(r"^(?:💡\s*)?(?:\*\*)?(重點|結論|關鍵|小結|總結|一句話|key\s*takeaways?|takeaway|bottom\s*line)"
                       r"(?:\*\*)?\s*[:：]\s*(?:\*\*)?\s*(.+)$", re.I)
_LABEL = re.compile(r"^(?:\*\*(.+?)\*\*\s*[:：—–\-|]?\s*|([^:：*]{1,16}?)\s*[:：]\s*)(.+)$")
_STAT = re.compile(r"^(?:\*\*([^*]{1,16})\*\*\s*[:：—–\-|]?\s*|([+\-−~約近逾超]?[NT$＄€¥£]*\s?[\d][\d,.]*\s?"
                   r"(?:%|％|倍|x|×|億|萬|千|百|K|M|B|元|人|次|件|個|天|小時|分鐘|秒|年|月|週|家|台|名|項|座|萬人|億元|萬元)?\+?)"
                   r"\s*[:：—–|]\s*)(.+)$")
_EMOJI_HEAD = re.compile(r"^([\U0001F000-\U0001FAFF\u2600-\u27BF\u2B50\u2B06\u2194-\u21FF\u2300-\u23FF]"
                         r"[\uFE0F\u200D\U0001F3FB-\U0001F3FF\U0001F000-\U0001FAFF]*)\s*(.*)$")
_SECTION_ENDING = re.compile(r"^(謝謝|感謝|謝謝聆聽|謝謝大家|感謝聆聽|Q\s*&\s*A|問與答|提問|thank\s*you|thanks|questions\??)[!！。.\s]*$", re.I)
_AGENDA_T = re.compile(r"議程|目錄|大綱|今天的內容|本次內容|課程內容|agenda|outline|contents|table of contents", re.I)
_PROCESS_T = re.compile(r"步驟|流程|階段|時程|里程碑|路線圖|時間軸|進度|演進|歷程|發展史|做法|怎麼做|如何|"
                        r"timeline|roadmap|process|steps|phases|milestones|how to", re.I)


# ---------------------------------------------------------------- 解析
def split_slides(md: str) -> List[str]:
    """用 --- 或 # 標題分頁（程式碼區塊裡的不算）。"""
    slides, cur, in_code = [], [], False
    for line in (md or "").replace("\r\n", "\n").split("\n"):
        s = line.strip()
        if s.startswith("```"):
            in_code = not in_code
        if not in_code and re.fullmatch(r"-{3,}|\*{3,}", s):
            slides.append("\n".join(cur))
            cur = []
            continue
        if not in_code and re.match(r"^#\s+\S", s) and any(x.strip() for x in cur):
            slides.append("\n".join(cur))
            cur = []
        cur.append(line)
    slides.append("\n".join(cur))
    return [x for x in slides if x.strip()]


def _num(c: str) -> Optional[float]:
    c = c.strip().strip("*").replace("%", "").replace(",", "").replace("％", "")
    c = re.sub(r"^(NT\$|\$|US\$|€|¥|￥)", "", c)
    c = re.sub(r"(元|萬|億|人|次|分鐘|小時|個|件|筆|台|%)$", "", c)
    try:
        return float(c)
    except ValueError:
        return None


def parse_chart(text: str) -> Dict[str, Any]:
    """圖表規格。除了標準寫法（categories: A, B／數列名: 1, 2），也接受模型常寫的其他格式：
    - 清單「- 標籤: 數字」（每項一個類別、一個數列）
    - 「categories:」底下用清單列類別、「數列名:」底下用清單列數字
    - 表格「| 標籤 | 數字 |」"""
    spec: Dict[str, Any] = {"type": "column", "title": "", "categories": [], "series": []}
    pairs: List[Tuple[str, float]] = []
    open_key = ""                       # 「key:」後面沒有值：底下的清單屬於它
    list_vals: Dict[str, List[float]] = {}
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        item = re.match(r"^(?:[-*•]|\d+[.)、])\s+(.*)$", line)
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if len(cells) >= 2 and not re.fullmatch(r"[:\- ]+", cells[0] + cells[1]):
                v = _num(cells[1])
                if v is not None and cells[0]:
                    pairs.append((cells[0].strip("* "), v))
            continue
        if item:
            body = item.group(1).strip()
            m = re.match(r"^(.+?)\s*[:：]\s*(.+)$", body)
            if m and _num(m.group(2)) is not None:      # 「- 標籤: 數字」（就算寫在 categories: 底下）
                pairs.append((m.group(1).strip("* "), _num(m.group(2))))
                continue
            if open_key.lower() in ("categories", "labels", "類別", "項目"):
                spec["categories"].append(body.strip("* "))
                continue
            if open_key and _num(body) is not None:
                list_vals.setdefault(open_key, []).append(_num(body))
            continue
        if ":" not in line and "：" not in line:
            continue
        k, v = re.split(r"[:：]", line, maxsplit=1)
        k, v = k.strip().strip("*"), v.strip()
        kl = k.lower()
        if not v:
            open_key = k
            continue
        open_key = ""
        if kl == "type":
            spec["type"] = v.lower()
        elif kl == "title":
            spec["title"] = v
        elif kl in ("categories", "labels", "類別", "項目"):
            spec["categories"] = [c.strip() for c in re.split(r"[,，、]", v) if c.strip()]
        elif k:
            nums = [x for x in (_num(c) for c in re.split(r"[,，、]", v)) if x is not None]
            if nums:
                spec["series"].append((k, nums))
    for k, vals in list_vals.items():
        if k.lower() not in ("categories", "labels", "類別", "項目"):
            spec["series"].append((k, vals))
    if pairs and not spec["series"]:
        if not spec["categories"]:
            spec["categories"] = [p[0] for p in pairs]
        spec["series"].append((spec["title"] or "數值", [p[1] for p in pairs]))
    return spec


def parse_slide(text: str) -> Dict[str, Any]:
    """一頁 → {title, blocks:[{kind:bullets|para|table|image|chart, ...}], notes, layout, takeaway}"""
    title, notes, blocks = "", [], []
    layout, takeaway = "", ""
    lines = text.split("\n")
    i = 0
    bullets: List[Tuple[int, str]] = []
    ordered = [False]

    def flush_bullets():
        nonlocal bullets
        if bullets:
            blocks.append({"kind": "bullets", "items": bullets, "ordered": ordered[0]})
            bullets = []
            ordered[0] = False
    while i < len(lines):
        raw = lines[i]
        s = raw.strip()
        i += 1
        if not s:
            flush_bullets()
            continue
        if s.startswith("```"):
            flush_bullets()
            lang = s[3:].strip().lower()
            body = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                body.append(lines[i])
                i += 1
            i += 1
            if lang == "chart":
                blocks.append({"kind": "chart", "spec": parse_chart("\n".join(body))})
            else:
                blocks.append({"kind": "para", "text": "\n".join(body), "mono": True})
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", s)
        if m:
            if not title:
                title = m.group(2).strip()
            else:
                flush_bullets()
                blocks.append({"kind": "para", "text": m.group(2).strip(), "bold": True, "heading": True})
            continue
        m = _NOTE.match(s)
        if m:
            notes.append(m.group(1))
            continue
        m = _LAYOUT.match(s)
        if m and m.group(1).lower() in LAYOUTS:
            layout = m.group(1).lower()
            continue
        m = _IMG.match(s)
        if m:
            flush_bullets()
            blocks.append({"kind": "image", "alt": m.group(1), "path": m.group(2).strip().strip('"')})
            continue
        if s.startswith("|"):
            flush_bullets()
            rows = [s]
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i].strip())
                i += 1
            cells = [[c.strip() for c in r.strip("|").split("|")] for r in rows
                     if not re.fullmatch(r"\|?[\s:\-|]+\|?", r)]
            if cells:
                blocks.append({"kind": "table", "rows": cells})
            continue
        m = _BULLET.match(raw)
        if m and _IMG.match(m.group(3).strip()):      # 「- ![說明](圖片)」也當圖片
            flush_bullets()
            im = _IMG.match(m.group(3).strip())
            blocks.append({"kind": "image", "alt": im.group(1), "path": im.group(2).strip().strip('"')})
            continue
        if m:
            level = min(2, len(m.group(1).replace("\t", "  ")) // 2)
            if not bullets:
                ordered[0] = m.group(2)[0].isdigit()
            bullets.append((level, m.group(3).strip()))
            continue
        quote = s.startswith(">")
        if quote:
            s = s.lstrip("> ").strip()
            if not s:
                continue
        mt = _TAKEAWAY.match(s)
        if mt and not takeaway:
            takeaway = mt.group(2).strip().strip("*").strip()
            continue
        flush_bullets()
        blocks.append({"kind": "para", "text": s, "quote": quote})
    flush_bullets()
    return {"title": title, "blocks": blocks, "notes": "\n".join(notes), "layout": layout, "takeaway": takeaway}


def split_label(text: str) -> Tuple[str, str]:
    """「**小標**：說明」「小標：說明」→ (小標, 說明)；沒有小標回 ("", 原文)。"""
    m = _LABEL.match(text.strip())
    if not m:
        return "", text.strip()
    label = (m.group(1) or m.group(2) or "").strip()
    desc = m.group(3).strip()
    if not label or text_units(label) > 16 or not desc:
        return "", text.strip()
    return label, desc


def split_stat(text: str) -> Tuple[str, str]:
    """「**87%** 說明」「87%：說明」→ (87%, 說明)；開頭不是數字類就回 ("", 原文)。"""
    m = _STAT.match(text.strip())
    if not m:
        return "", text
    val = (m.group(1) or m.group(2) or "").strip()
    if not re.search(r"\d", val) or text_units(val) > 9:
        return "", text
    return val, m.group(3).strip()


def split_icon(text: str) -> Tuple[str, str]:
    m = _EMOJI_HEAD.match(text.strip())
    if m and m.group(2).strip():
        return m.group(1), m.group(2).strip()
    return "", text.strip()


def _compare_groups(blocks: List[Dict[str, Any]]) -> List[Tuple[str, List[Tuple[int, str]]]]:
    """「## 小標」＋條列，兩～三組 → [(小標, 條列)]；不符合回 []。"""
    groups: List[Tuple[str, List[Tuple[int, str]]]] = []
    for b in blocks:
        if b["kind"] == "para" and b.get("heading"):
            groups.append((b["text"], []))
        elif b["kind"] == "bullets" and groups:
            groups[-1][1].extend(b["items"])
        elif b["kind"] == "para" and groups:
            groups[-1][1].append((0, b["text"]))
        else:
            return []
    if 2 <= len(groups) <= 3 and all(items for _h, items in groups):
        return groups
    return []


def choose_layout(pg: Dict[str, Any], n: int) -> str:
    """依內容挑版型（AI 寫了 layout: 就照它，但內容不合用時退回一般條列）。"""
    blocks = pg["blocks"]
    visuals = [b for b in blocks if b["kind"] in ("table", "chart", "image")]
    text_blocks = [b for b in blocks if b["kind"] in ("bullets", "para")]
    n_lines = sum(len(b["items"]) if b["kind"] == "bullets" else len(b["text"].split("\n")) for b in text_blocks)
    title = pg.get("title") or ""
    want = pg.get("layout") or "auto"
    if not visuals and title and not pg.get("takeaway"):
        if n == 1 and n_lines <= 3 and want == "auto":
            return "cover"
        if _SECTION_ENDING.match(title) and n_lines <= 2:
            return "closing"
        if n > 1 and n_lines <= 1 and want == "auto" and not any(b.get("quote") for b in text_blocks):
            line = (text_blocks[0]["text"] if text_blocks[0]["kind"] == "para" else text_blocks[0]["items"][0][1]) \
                if text_blocks else ""
            # 一句完整的話（有粗體、或以句號／驚嘆號結尾的長句）是「一句話大字頁」，不是章節頁
            sentence = bool(line) and text_blocks[0]["kind"] == "para" and (
                "**" in line or (re.search(r"[。！!？?]$", line) and text_units(line) > 12))
            if not sentence and text_units(line) <= 30:
                return "section"
    images = [b for b in visuals if b["kind"] == "image"]
    if images and len(visuals) == 1:
        if n == 1 and n_lines <= 3:
            return "cover"                           # 封面放一張照片：右半邊滿版
        if want in ("auto", "photo") and n_lines <= 1 and not pg.get("takeaway"):
            return "photo"                           # 只有照片（加一句說明）：滿版大圖
        if want in ("auto", "split") and text_blocks:
            return "split"                           # 條列＋一張照片：照片滿版佔右半
    if visuals or want == "bullets":
        return "bullets"
    bl = [b for b in blocks if b["kind"] == "bullets"]
    paras = [b for b in blocks if b["kind"] == "para"]
    items = [t for b in bl for lv, t in b["items"] if lv == 0]
    flat = len(bl) == 1 and not paras and all(lv == 0 for lv, _t in bl[0]["items"]) if bl else False

    if want in ("compare", "auto"):
        if _compare_groups(blocks):
            return "compare"
    if want in ("quote", "auto") and paras and not bl and paras[0].get("quote") and len(paras) <= 2 \
            and text_units(paras[0]["text"]) <= 90:
        return "quote"
    if want in ("statement", "auto") and len(paras) == 1 and not bl and not paras[0].get("mono") \
            and text_units(paras[0]["text"]) <= 70:
        return "statement" if want == "statement" or text_units(paras[0]["text"]) <= 50 else "bullets"
    if not flat:
        return "bullets"
    if want in ("stats", "auto") and 2 <= len(items) <= 4 and all(split_stat(t)[0] for t in items):
        return "stats"
    # 議程頁：標題是議程／目錄，而且每點是短短的章節名（「議程：為什麼需要議程？」＋一串說明不算）
    if want == "agenda" and 3 <= len(items) <= 10:
        return "agenda"
    if want == "auto" and 3 <= len(items) <= 10 and _AGENDA_T.search(title) and text_units(title) <= 12 \
            and all(text_units(t) <= 20 for t in items) and sum(text_units(t) for t in items) / len(items) <= 14:
        return "agenda"
    labeled = [split_label(split_icon(t)[1]) for t in items]
    if want in ("process", "auto") and 3 <= len(items) <= 6 and (want == "process" or _PROCESS_T.search(title)) \
            and all(text_units(d) <= 60 for _l, d in labeled):
        return "process"
    if want == "cards" and 2 <= len(items) <= 6:
        return "cards"
    if want == "auto" and 2 <= len(items) <= 6 and all(lab for lab, _d in labeled) \
            and all(text_units(d) >= 6 for _l, d in labeled) and all(text_units(d) <= 70 for _l, d in labeled):
        return "cards"
    return "bullets"


# ---------------------------------------------------------------- 量測
def _line_width_in(width_in: float, level: int, pt: float, bullet: bool = True) -> float:
    """一行實際可用的寬度：扣掉文字框內距（左右各 0.1 吋）、項目符號凸排（約 1.1 個字）、層級縮排。"""
    return max(1.0, width_in - 0.2 - (pt * 1.1 / 72 if bullet else 0) - level * 26 / 72)


def text_units(s: str) -> float:
    """以「一個中文字寬」為單位估算文字寬度（英數字約半個字寬）。"""
    s = _BOLD.sub(r"\1", s)
    return sum(1.0 if ord(ch) > 0x2E80 else 0.55 for ch in s)


def estimate_height_in(paras: List[Tuple[int, str]], width_in: float, pt: float, bullet: bool = True) -> float:
    """估計條列／段落在指定寬度、字級下需要的高度（英吋）。"""
    total = 0.0
    for level, txt in paras:
        avail = _line_width_in(width_in, level, pt, bullet)
        chars_per_line = max(1.0, avail * 72 / pt)
        lines = max(1, math.ceil(text_units(txt) / chars_per_line))
        total += lines * pt * 1.25 / 72 + pt * 0.45 / 72
    return total


def _one_line(paras: List[Tuple[int, str]], width_in: float, pt: float, bullet: bool = True) -> bool:
    return all(text_units(t) * 1.04 <= _line_width_in(width_in, lv, pt, bullet) * 72 / pt for lv, t in paras)


def fit_font(paras: List[Tuple[int, str]], width_in: float, height_in: float,
             max_pt: int = MAX_PT, min_pt: int = MIN_PT, bullet: bool = True) -> Tuple[int, bool]:
    # 先找「每點都一行放得下」的最大字級（不低於 24pt），短句不會為了變大字而被拆成兩行；
    # 24pt 還有句子放不下一行，就照高度選大字、讓長句自然換行（不為了一句把整頁縮小）
    for pt in range(max_pt, min(23, max_pt - 1), -1):
        if _one_line(paras, width_in, pt, bullet) and estimate_height_in(paras, width_in, pt, bullet) <= height_in:
            return pt, True
    for pt in range(max_pt, min_pt - 1, -1):
        if estimate_height_in(paras, width_in, pt, bullet) <= height_in:
            return pt, True
    return min_pt, False


def _single_line_pt(text: str, width_in: float, max_pt: int, min_pt: int) -> int:
    u = max(1.0, text_units(text))
    return int(max(min_pt, min(max_pt, (width_in - 0.25) * 72 / (u * 1.05))))


# ---------------------------------------------------------------- 產生
def _rgb(hexs: str):
    from pptx.dml.color import RGBColor
    return RGBColor.from_string(hexs)


def _add_runs(paragraph, text: str, pt: float, color: str, bold: bool = False, bold_color: Optional[str] = None,
              font: Optional[str] = None, italic: bool = False):
    from pptx.util import Pt
    parts = _BOLD.split(text)
    for k, part in enumerate(parts):
        if not part:
            continue
        r = paragraph.add_run()
        r.text = part
        r.font.size = Pt(pt)
        r.font.name = font or FONT
        r.font.bold = bold or (k % 2 == 1)
        r.font.italic = italic
        r.font.color.rgb = _rgb(bold_color if (k % 2 == 1 and bold_color) else color)


def _set_east_asian_font(run_or_para, font: str = FONT):
    """讓中文也用指定字型（PowerPoint 的中文字型設定在 a:ea）。"""
    try:
        from pptx.oxml.ns import qn
        for rpr in run_or_para._element.iter(qn("a:rPr")):
            ea = rpr.find(qn("a:ea"))
            if ea is None:
                ea = rpr.makeelement(qn("a:ea"), {})
                rpr.append(ea)
            ea.set("typeface", font)
    except Exception:
        pass


def _real_bullet(paragraph, level: int, color: str, pt: float):
    """PowerPoint 原生項目符號＋凸排：第二行會跟第一行文字對齊。"""
    from pptx.oxml.ns import qn
    from pptx.util import Pt
    ppr = paragraph._p.get_or_add_pPr()
    indent = int(Pt(pt * 1.1))
    ppr.set("marL", str(int(Pt(pt * 1.1 + level * 26))))
    ppr.set("indent", str(-indent))
    for tag in ("a:buClr", "a:buSzPct", "a:buFont", "a:buChar", "a:buNone"):
        for el in ppr.findall(qn(tag)):
            ppr.remove(el)
    clr = ppr.makeelement(qn("a:buClr"), {})
    srgb = clr.makeelement(qn("a:srgbClr"), {"val": color})
    clr.append(srgb)
    ppr.append(clr)
    ppr.append(ppr.makeelement(qn("a:buSzPct"), {"val": "80000"}))
    ppr.append(ppr.makeelement(qn("a:buFont"), {"typeface": "Arial"}))
    ppr.append(ppr.makeelement(qn("a:buChar"), {"char": ("●", "○", "–")[min(level, 2)]}))


def _set_alpha(shape, alpha_pct: int):
    """形狀填色透明度（0～100，100＝不透明）。"""
    try:
        from pptx.oxml.ns import qn
        srgb = shape.fill._xPr.find(qn("a:solidFill")).find(qn("a:srgbClr"))
        for el in srgb.findall(qn("a:alpha")):
            srgb.remove(el)
        srgb.append(srgb.makeelement(qn("a:alpha"), {"val": str(int(alpha_pct * 1000))}))
    except Exception:
        pass


def image_credit(path: str) -> str:
    """find_images 存圖時旁邊留的來源（同名 .credit.txt）。"""
    try:
        side = os.path.splitext(path)[0] + ".credit.txt"
        if os.path.isfile(side):
            with open(side, encoding="utf-8") as f:
                return f.read().strip()[:200]
    except OSError:
        pass
    return ""


def _set_gradient(shape, color: str, stops, angle: int = 90):
    """形狀改成直向漸層：stops＝[(位置 0～100, 不透明度 0～100), …]（照片上壓字用的暗色漸層）。"""
    try:
        from pptx.oxml.ns import qn
        spPr = shape.fill._xPr
        for tag in ("a:solidFill", "a:gradFill", "a:noFill"):
            for el in spPr.findall(qn(tag)):
                spPr.remove(el)
        grad = spPr.makeelement(qn("a:gradFill"), {"rotWithShape": "1"})
        gs_lst = grad.makeelement(qn("a:gsLst"), {})
        for pos, alpha in stops:
            gs = gs_lst.makeelement(qn("a:gs"), {"pos": str(int(pos * 1000))})
            clr = gs.makeelement(qn("a:srgbClr"), {"val": color})
            clr.append(clr.makeelement(qn("a:alpha"), {"val": str(int(alpha * 1000))}))
            gs.append(clr)
            gs_lst.append(gs)
        grad.append(gs_lst)
        grad.append(grad.makeelement(qn("a:lin"), {"ang": str(int(angle * 60000)), "scaled": "0"}))
        # gradFill 要放在 prstGeom 後面、ln 前面
        ln = spPr.find(qn("a:ln"))
        if ln is not None:
            ln.addprevious(grad)
        else:
            spPr.append(grad)
    except Exception:
        pass


def _strip_md(s: str) -> str:
    return _BOLD.sub(r"\1", s or "").strip()


def write_pptx(path: str, markdown: str, theme: str = "blue", base_dir: Optional[str] = None,
               footer: str = "") -> Dict[str, Any]:
    try:
        from pptx import Presentation
        from pptx.chart.data import CategoryChartData
        from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
        from pptx.enum.shapes import MSO_CONNECTOR, MSO_SHAPE
        from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
        from pptx.util import Inches, Pt
    except ImportError:
        return {"ok": False, "error": "缺少 python-pptx 套件，無法產生 PowerPoint。可以改存成 .pdf（page=16:9）的簡報。"}

    theme = (theme or "blue").lower()
    if theme not in THEMES:
        theme = "blue"
    P = THEMES[theme]
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
    W, H = 13.333, 7.5
    blank = prs.slide_layouts[6]
    pages = [parse_slide(t) for t in split_slides(markdown)]
    warnings: List[str] = []
    layouts_used: List[str] = []
    if not pages:
        return {"ok": False, "error": "沒有內容：請用 Markdown 寫簡報，每頁用 --- 或 # 標題分開。"}

    def shape(slide, x, y, w, h, color, kind=None, alpha=None, line=None, radius=None):
        shp = slide.shapes.add_shape(kind or MSO_SHAPE.RECTANGLE, Inches(x), Inches(y), Inches(w), Inches(h))
        shp.fill.solid()
        shp.fill.fore_color.rgb = _rgb(color)
        if alpha is not None:
            _set_alpha(shp, alpha)
        if line:
            shp.line.color.rgb = _rgb(line)
            shp.line.width = Pt(1)
        else:
            shp.line.fill.background()
        shp.shadow.inherit = False
        if radius is not None:
            try:
                shp.adjustments[0] = radius
            except Exception:
                pass
        if shp.has_text_frame:
            shp.text_frame.text = ""
        return shp

    def card(slide, x, y, w, h):
        return shape(slide, x, y, w, h, P["card"], MSO_SHAPE.ROUNDED_RECTANGLE, line=P["line"],
                     radius=min(0.12, 0.18 / max(0.5, min(w, h))))

    def textbox(slide, x, y, w, h, text, pt, color, bold=False, align=None, anchor=None, bold_color=None,
                font=None, italic=False, spacing=None):
        tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
        tf = tb.text_frame
        tf.word_wrap = True
        if anchor is not None:
            tf.vertical_anchor = anchor
        for k, line in enumerate(text.split("\n")):
            p = tf.paragraphs[0] if k == 0 else tf.add_paragraph()
            if align is not None:
                p.alignment = align
            if spacing:
                p.space_after = Pt(spacing)
            _add_runs(p, line, pt, color, bold, bold_color, font, italic)
        _set_east_asian_font(tb.text_frame, font or FONT)
        return tb

    def background(slide, color):
        bg = slide.background.fill
        bg.solid()
        bg.fore_color.rgb = _rgb(color)

    def page_number(slide, n, dark_bg=False):
        col = P["cover_sub"] if dark_bg else P["muted"]
        textbox(slide, W - 1.3, H - 0.5, 1.0, 0.35, str(n), 11, col, align=PP_ALIGN.RIGHT)
        if footer:
            textbox(slide, 0.6, H - 0.5, 8, 0.35, footer, 11, col)

    def slide_title(slide, title, n):
        title = title or f"第 {n} 頁"
        t_pt = 32
        while t_pt > 22 and text_units(title) * t_pt / 72 > W - 1.4:
            t_pt -= 2
        if text_units(title) * t_pt / 72 > (W - 1.4) * 2:
            warnings.append(f"第 {n} 頁標題太長，請縮短成一行")
        textbox(slide, 0.6, 0.3, W - 1.2, 0.95, title, t_pt, P["text"], True, anchor=MSO_ANCHOR.BOTTOM)
        shape(slide, 0.68, 1.33, 0.9, 0.07, P["accent"])

    def add_bullets(slide, blocks, x, y, w, h, n, max_pt=MAX_PT):
        paras: List[Tuple[int, str]] = []
        styles: List[Dict[str, Any]] = []
        for b in blocks:
            if b["kind"] == "bullets":
                for lv, t in b["items"]:
                    paras.append((lv, t))
                    styles.append({"bullet": True, "level": lv})
            else:
                for line in b["text"].split("\n"):
                    paras.append((0, line))
                    styles.append({"bullet": False, "bold": b.get("bold"), "mono": b.get("mono"),
                                   "heading": b.get("heading")})
        if not paras:
            return
        pt, ok = fit_font(paras, w, h, max_pt=max_pt)
        if not ok:
            warnings.append(f"第 {n} 頁文字太多，縮到 {MIN_PT}pt 仍可能放不下，請拆成兩頁")
        tb = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h))
        tf = tb.text_frame
        tf.word_wrap = True
        for k, ((lv, t), st) in enumerate(zip(paras, styles)):
            p = tf.paragraphs[0] if k == 0 else tf.add_paragraph()
            p.space_after = Pt(pt * 0.45)
            if st.get("heading") and k > 0:
                p.space_before = Pt(pt * 0.4)
            size = pt - 2 * lv if st.get("bullet") else pt
            if st.get("bullet"):
                _real_bullet(p, lv, P["accent"], size)
            _add_runs(p, t, size, P["primary"] if st.get("heading") else P["text"], bool(st.get("bold")),
                      bold_color=P["primary"])
            if st.get("mono"):
                for r in p.runs:
                    r.font.name = "Consolas"
        _set_east_asian_font(tb.text_frame)

    def add_table(slide, rows, x, y, w, h, n):
        ncols = max(len(r) for r in rows)
        rows = [r + [""] * (ncols - len(r)) for r in rows]
        nrows = len(rows)
        # 欄寬依內容長短分配；字級取「每欄最長的字放得進該欄」與「列數放得下」的較小值
        lens = [max(text_units(r[c]) for r in rows) for c in range(ncols)]
        widths = [x + 2 for x in lens]
        tot = sum(widths)
        fit_w = min(((w * widths[c] / tot) - 0.2) * 72 / max(3.0, min(lens[c], 16)) for c in range(ncols))
        pt = max(11, min(22, int(h * 72 / (nrows * 2.2)), int(fit_w)))
        if nrows > 14:
            warnings.append(f"第 {n} 頁表格有 {nrows} 列，建議拆頁")
        row_h = min(h / nrows, pt * 2.9 / 72)
        gt = slide.shapes.add_table(nrows, ncols, Inches(x), Inches(y), Inches(w), Inches(row_h * nrows)).table
        for r_ in gt.rows:
            r_.height = Inches(row_h)
        for c in range(ncols):
            gt.columns[c].width = Inches(max(1.0, w * widths[c] / tot))
        last = nrows - 1
        for ri, r in enumerate(rows):
            total_row = ri == last and ri > 1 and re.match(r"^\**\s*(合計|總計|小計|總和|total)", r[0], re.I)
            for ci, c in enumerate(r):
                cell = gt.cell(ri, ci)
                cell.text = ""
                p = cell.text_frame.paragraphs[0]
                if ci > 0 and re.fullmatch(r"[\s+\-−$NT＄€¥%％,.\d]+[%％萬億元]?", _strip_md(c) or "x"):
                    p.alignment = PP_ALIGN.RIGHT
                _add_runs(p, c, pt, "FFFFFF" if ri == 0 else P["text"], ri == 0 or bool(total_row))
                cell.fill.solid()
                cell.fill.fore_color.rgb = _rgb(P["primary"] if ri == 0 else
                                                (P["soft"] if total_row else (P["card"] if ri % 2 else P["bg"])))
                cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                _set_east_asian_font(cell.text_frame)
        if theme == "dark":
            for ci in range(ncols):
                c0 = gt.cell(0, ci)
                for p in c0.text_frame.paragraphs:
                    for r_ in p.runs:
                        r_.font.color.rgb = _rgb("0F172A")

    def add_chart(slide, spec, x, y, w, h, n):
        cats, series = spec.get("categories") or [], spec.get("series") or []
        if not cats or not series:
            warnings.append(f"第 {n} 頁圖表缺少 categories 或數列，已略過")
            return
        for name, vals in series:
            if len(vals) != len(cats):
                warnings.append(f"第 {n} 頁圖表「{name}」有 {len(vals)} 個數字、但 categories 有 {len(cats)} 個，請對齊")
        kind = {"bar": XL_CHART_TYPE.BAR_CLUSTERED, "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
                "line": XL_CHART_TYPE.LINE_MARKERS, "pie": XL_CHART_TYPE.PIE,
                "doughnut": XL_CHART_TYPE.DOUGHNUT, "area": XL_CHART_TYPE.AREA,
                "stacked": XL_CHART_TYPE.COLUMN_STACKED}.get(spec.get("type", "column"),
                                                             XL_CHART_TYPE.COLUMN_CLUSTERED)
        data = CategoryChartData()
        data.categories = cats
        for name, vals in (series[:1] if kind in (XL_CHART_TYPE.PIE, XL_CHART_TYPE.DOUGHNUT) else series):
            data.add_series(name, (vals + [0] * len(cats))[:len(cats)])
        # 圖表放在白色卡片上，任何配色都清楚
        card(slide, x, y, w, h)
        gf = slide.shapes.add_chart(kind, Inches(x + 0.15), Inches(y + 0.1), Inches(w - 0.3), Inches(h - 0.2), data)
        ch = gf.chart
        ch.font.size = Pt(12)
        ch.font.name = FONT
        ch.font.color.rgb = _rgb(P["text"])
        if spec.get("title"):
            ch.has_title = True
            ch.chart_title.text_frame.text = spec["title"]
            ch.chart_title.text_frame.paragraphs[0].runs[0].font.size = Pt(15)
            ch.chart_title.text_frame.paragraphs[0].runs[0].font.bold = True
            ch.chart_title.text_frame.paragraphs[0].runs[0].font.color.rgb = _rgb(P["text"])
        if kind in (XL_CHART_TYPE.PIE, XL_CHART_TYPE.DOUGHNUT):
            ch.has_legend = True
            ch.legend.position = XL_LEGEND_POSITION.RIGHT
            ch.legend.include_in_layout = False
            plot = ch.plots[0]
            plot.has_data_labels = True
            plot.data_labels.number_format = "0%"
            plot.data_labels.show_percentage = True
            plot.data_labels.show_value = False
            plot.data_labels.font.size = Pt(12)
            plot.data_labels.font.bold = True
            for k, pnt in enumerate(plot.series[0].points):
                pnt.format.fill.solid()
                pnt.format.fill.fore_color.rgb = _rgb(CHART_COLORS[k % len(CHART_COLORS)])
        else:
            ch.has_legend = len(series) > 1
            if ch.has_legend:
                ch.legend.position = XL_LEGEND_POSITION.BOTTOM
                ch.legend.include_in_layout = False
            palette = (P["accent"],) + series_colors[1:] if len(series) == 1 else series_colors
            for k, s in enumerate(ch.plots[0].series):
                col = _rgb(palette[k % len(palette)])
                if kind == XL_CHART_TYPE.LINE_MARKERS:
                    s.format.line.color.rgb = col
                    s.format.line.width = Pt(2.5)
                    s.smooth = False
                else:
                    s.format.fill.solid()
                    s.format.fill.fore_color.rgb = col
            try:
                ch.value_axis.major_gridlines.format.line.color.rgb = _rgb(P["line"])
                ch.value_axis.format.line.fill.background()
                ch.category_axis.format.line.color.rgb = _rgb(P["line"])
            except Exception:
                pass
            try:
                if kind in (XL_CHART_TYPE.BAR_CLUSTERED, XL_CHART_TYPE.COLUMN_CLUSTERED):
                    ch.plots[0].gap_width = 70
            except Exception:
                pass
            ch.plots[0].has_data_labels = len(cats) * len(series) <= 16 and kind != XL_CHART_TYPE.AREA
            if ch.plots[0].has_data_labels:
                ch.plots[0].data_labels.font.size = Pt(11)
                ch.plots[0].data_labels.font.color.rgb = _rgb(P["text"])

    def add_image(slide, b, x, y, w, h, n):
        p = os.path.expandvars(os.path.expanduser(b["path"]))
        if base_dir and not os.path.isabs(p):
            p = os.path.join(base_dir, p)
        if not os.path.isfile(p):
            warnings.append(f"第 {n} 頁找不到圖片：{b['path']}")
            textbox(slide, x, y, w, 0.5, f"（圖片：{b.get('alt') or b['path']}）", 14, P["muted"])
            return
        try:
            from PIL import Image
            with Image.open(p) as im:
                iw, ih = im.size
        except Exception:
            iw, ih = 4, 3
        scale = min(w / iw, h / ih)
        dw, dh = iw * scale, ih * scale
        slide.shapes.add_picture(p, Inches(x + (w - dw) / 2), Inches(y + (h - dh) / 2), Inches(dw), Inches(dh))
        placed.append((p, x + (w - dw) / 2, y + (h - dh) / 2, dw, dh))

    def image_path(b, n):
        p = os.path.expandvars(os.path.expanduser(b["path"]))
        if base_dir and not os.path.isabs(p):
            p = os.path.join(base_dir, p)
        if not os.path.isfile(p):
            warnings.append(f"第 {n} 頁找不到圖片：{b['path']}")
            return None
        return p

    def fill_picture(slide, p, x, y, w, h):
        """照片填滿整個框（等比放大、裁掉多出來的部分，不變形）。"""
        try:
            from PIL import Image
            with Image.open(p) as im:
                iw, ih = im.size
        except Exception:
            iw, ih = 4, 3
        pic = slide.shapes.add_picture(p, Inches(x), Inches(y), Inches(w), Inches(h))
        placed.append((p, x, y, w, h))
        box, img = w / h, iw / ih
        if img > box:          # 照片比框寬：左右裁
            c = (1 - box / img) / 2
            pic.crop_left, pic.crop_right = c, c
        elif img < box:        # 照片比框高：上下裁（偏上一點，人臉、天空通常在上面）
            c = 1 - img / box
            pic.crop_top, pic.crop_bottom = c * 0.35, c * 0.65
        return pic

    def text_lines(pg):
        return [ln for b in pg["blocks"] if b["kind"] in ("bullets", "para")
                for ln in ([t for _l, t in b["items"]] if b["kind"] == "bullets" else b["text"].split("\n"))]

    def lay_photo(slide, pg, n):
        img = next(b for b in pg["blocks"] if b["kind"] == "image")
        p = image_path(img, n)
        background(slide, P["cover_bg"])
        if p:
            fill_picture(slide, p, 0, 0, W, H)
        band = shape(slide, 0, H * 0.45, W, H * 0.55, "000000")
        _set_gradient(band, "000000", [(0, 0), (55, 55), (100, 78)])
        title = pg["title"] or img.get("alt") or ""
        cap = (text_lines(pg) or [img.get("alt") if img.get("alt") and img.get("alt") != title else ""])[0]
        t_pt = 40
        while t_pt > 26 and text_units(title) * t_pt / 72 > W - 1.6:
            t_pt -= 2
        textbox(slide, 0.8, H - 2.45, W - 1.6, 1.2, title, t_pt, "FFFFFF", True, anchor=MSO_ANCHOR.BOTTOM)
        shape(slide, 0.86, H - 1.2, 1.1, 0.07, P["accent"])
        if cap:
            textbox(slide, 0.8, H - 1.05, W - 1.6, 0.6, cap, 18, "E5E7EB")
        textbox(slide, W - 1.3, H - 0.5, 1.0, 0.35, str(n), 11, "D1D5DB", align=PP_ALIGN.RIGHT)

    def lay_split(slide, pg, n):
        img = next(b for b in pg["blocks"] if b["kind"] == "image")
        p = image_path(img, n)
        background(slide, P["bg"])
        pw_ = W * 0.45
        if p:
            fill_picture(slide, p, W - pw_, 0, pw_, H)
        else:
            shape(slide, W - pw_, 0, pw_, H, P["soft"])
        tw = W - pw_ - 1.1
        title = pg["title"] or ""
        t_pt = 30
        while t_pt > 22 and text_units(title) * t_pt / 72 > tw * 2:
            t_pt -= 2
        textbox(slide, 0.6, 0.35, tw, 1.3, title, t_pt, P["text"], True, anchor=MSO_ANCHOR.BOTTOM)
        shape(slide, 0.68, 1.75, 0.9, 0.07, P["accent"])
        text_blocks = [b for b in pg["blocks"] if b["kind"] in ("bullets", "para")]
        bottom = H - 0.7
        if pg.get("takeaway"):
            tb_h = 0.8
            box = shape(slide, 0.6, bottom - tb_h, tw, tb_h, P["soft"], MSO_SHAPE.ROUNDED_RECTANGLE, radius=0.12)
            textbox(slide, 0.8, bottom - tb_h, tw - 0.4, tb_h, "💡 " + pg["takeaway"], 16, P["primary"], True,
                    anchor=MSO_ANCHOR.MIDDLE)
            bottom -= tb_h + 0.2
        add_bullets(slide, text_blocks, 0.6, 2.0, tw, bottom - 2.0, n)
        textbox(slide, 0.6, H - 0.5, 1.0, 0.35, str(n), 11, P["muted"])

    def icon_circle(slide, cx, cy, d, icon, fill, fg="FFFFFF"):
        shape(slide, cx - d / 2, cy - d / 2, d, d, fill, MSO_SHAPE.OVAL)
        is_emoji = bool(_EMOJI_HEAD.match(icon))
        pt = int(d * 72 * (0.5 if is_emoji else (0.42 if len(icon) <= 2 else 0.3)))
        textbox(slide, cx - d / 2 - 0.1, cy - d / 2, d + 0.2, d, icon, pt, fg, True, align=PP_ALIGN.CENTER,
                anchor=MSO_ANCHOR.MIDDLE, font=EMOJI_FONT if is_emoji else None)

    def card_need(w, label, desc, label_pt=20, max_pt=18):
        """卡片內文字實際需要的高度（英吋），用來讓卡片高度貼合內容、不留一大片空白。"""
        need = 0.0
        if label:
            lp = min(label_pt, _single_line_pt(label, w, label_pt, 14))
            need += max(1, math.ceil(text_units(label) * lp / 72 / max(0.5, w - 0.25))) * lp * 1.3 / 72 + 0.1
        if desc:
            pt, _ok = fit_font([(0, desc)], w, 9.0, max_pt=max_pt, min_pt=12, bullet=False)
            need += estimate_height_in([(0, desc)], w, pt, bullet=False) + 0.1
        return need

    def card_text(slide, x, y, w, h, label, desc, n, label_pt=20, align=None, label_color=None, max_pt=18):
        """卡片內：粗體小標＋說明，字級自動縮到放得下。"""
        if label:
            lp = min(label_pt, _single_line_pt(label, w, label_pt, 14))
            lines = max(1, math.ceil(text_units(label) * lp / 72 / max(0.5, w - 0.25)))
            lh = lines * lp * 1.3 / 72 + 0.05
            textbox(slide, x, y, w, lh, label, lp, label_color or P["primary"], True, align=align)
            y += lh + 0.05
            h -= lh + 0.05
        if desc and h > 0.2:
            pt, ok = fit_font([(0, desc)], w, h, max_pt=max_pt, min_pt=12, bullet=False)
            if not ok:
                warnings.append(f"第 {n} 頁卡片文字太多，請精簡成一句話")
            textbox(slide, x, y, w, h, desc, pt, P["text"], align=align, bold_color=P["primary"])

    # ------------------------------------------------ 各版型
    def lay_cover(slide, pg, n):
        background(slide, P["cover_bg"])
        img = next((b for b in pg["blocks"] if b["kind"] == "image"), None)
        p = image_path(img, n) if img else None
        if p:                      # 封面照片：右半滿版，交界用漸層柔和過渡
            fill_picture(slide, p, W * 0.48, 0, W * 0.52, H)
            fade = shape(slide, W * 0.48 - 0.01, 0, 2.2, H, P["cover_bg"])
            _set_gradient(fade, P["cover_bg"], [(0, 100), (100, 0)], angle=0)
        else:
            shape(slide, W - 5.2, -1.6, 7.2, 7.2, P["accent"], MSO_SHAPE.OVAL, alpha=28)
            shape(slide, W - 2.6, H - 2.7, 3.6, 3.6, "FFFFFF", MSO_SHAPE.OVAL, alpha=8)
        shape(slide, -1.2, H - 1.4, 2.6, 2.6, P["accent"], MSO_SHAPE.OVAL, alpha=18)
        subs = [ln for b in pg["blocks"] if b["kind"] in ("bullets", "para")
                for ln in ([t for _l, t in b["items"]] if b["kind"] == "bullets" else b["text"].split("\n"))]
        title = pg["title"]
        tw = W * 0.48 - 1.2 if p else W - 4.2
        title_pt = 48
        while title_pt > 34 and text_units(title) * title_pt * 1.05 / 72 > tw - 0.2:   # 盡量一行
            title_pt -= 2
        while title_pt > 28 and text_units(title) * title_pt * 1.05 / 72 > (tw - 0.2) * 2:
            title_pt -= 2
        textbox(slide, 0.9, 1.3, tw, 2.6, title, title_pt, P["cover_text"], True, anchor=MSO_ANCHOR.BOTTOM)
        shape(slide, 0.95, 4.1, 1.4, 0.09, P["accent"])
        if subs:
            textbox(slide, 0.9, 4.35, tw, 0.8, subs[0], 22, P["cover_sub"])
        if len(subs) > 1:
            textbox(slide, 0.9, 5.3, tw, 1.2, "\n".join(subs[1:]), 16, P["cover_sub"])
        if footer:
            textbox(slide, 0.9, H - 0.75, 8, 0.4, footer, 12, P["cover_sub"])

    section_no = [0]

    def lay_section(slide, pg, n, closing=False):
        background(slide, P["cover_bg"])
        shape(slide, W - 4.4, H - 4.6, 6.0, 6.0, P["accent"], MSO_SHAPE.OVAL, alpha=22)
        subs = [ln for b in pg["blocks"] if b["kind"] in ("bullets", "para")
                for ln in ([t for _l, t in b["items"]] if b["kind"] == "bullets" else b["text"].split("\n"))]
        if closing:
            textbox(slide, 0.9, 2.2, W - 1.8, 1.6, pg["title"], 54, P["cover_text"], True, align=PP_ALIGN.CENTER,
                    anchor=MSO_ANCHOR.MIDDLE)
            shape(slide, W / 2 - 0.7, 3.95, 1.4, 0.08, P["accent"])
            if subs:
                textbox(slide, 0.9, 4.2, W - 1.8, 1.2, "\n".join(subs), 20, P["cover_sub"], align=PP_ALIGN.CENTER)
            return
        section_no[0] += 1
        textbox(slide, 0.85, 1.2, 4, 1.4, f"{section_no[0]:02d}", 72, P["accent"], True)
        tpt = 40 if text_units(pg["title"]) * 40 / 72 <= W - 2 else 32
        textbox(slide, 0.9, 2.7, W - 2.4, 1.5, pg["title"], tpt, P["cover_text"], True, anchor=MSO_ANCHOR.TOP)
        if subs:
            textbox(slide, 0.9, 4.3, W - 3, 1.4, "\n".join(subs), 20, P["cover_sub"])
        page_number(slide, n, dark_bg=True)

    def lay_stats(slide, items, top, bottom, n):
        k = len(items)
        gap = 0.35
        cw = (W - 1.2 - gap * (k - 1)) / k
        ch_ = min(3.2, bottom - top - 0.2)
        y = top + max(0.1, (bottom - top - ch_) / 2 - 0.1)
        vals = [split_stat(t) for t in items]
        vpt = min(_single_line_pt(v, cw - 0.3, 60, 28) for v, _d in vals)
        for j, (val, desc) in enumerate(vals):
            x = 0.6 + j * (cw + gap)
            card(slide, x, y, cw, ch_)
            shape(slide, x + cw / 2 - 0.5, y + 0.35, 1.0, 0.06, P["accent"])
            textbox(slide, x + 0.15, y + 0.5, cw - 0.3, vpt * 1.35 / 72 + 0.1, val, vpt, P["primary"], True,
                    align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE)
            dy = y + 0.6 + vpt * 1.35 / 72 + 0.1
            card_text(slide, x + 0.25, dy, cw - 0.5, y + ch_ - dy - 0.2, "", desc, n, align=PP_ALIGN.CENTER)

    def lay_cards(slide, items, top, bottom, n):
        k = len(items)
        cols = k if k <= 3 else (2 if k == 4 else 3)
        rows = math.ceil(k / cols)
        gap = 0.3
        cw = (W - 1.2 - gap * (cols - 1)) / cols
        dmax = 22 if rows == 1 else 18
        parsed = [(split_icon(t)[0],) + split_label(split_icon(t)[1]) for t in items]
        head = 0.8 if (any(ic for ic, _l, _d in parsed) or rows == 1) else 0.0
        need = max(card_need(cw - 0.6, lab, desc, max_pt=dmax) for _ic, lab, desc in parsed) + head + 0.75
        ch_ = min(max(need, 1.9 if rows == 1 else 1.4), (bottom - top - gap * (rows - 1)) / rows)
        y0 = top + max(0.0, (bottom - top - (ch_ * rows + gap * (rows - 1))) / 2 - 0.15)
        for j, t in enumerate(items):
            r, c = divmod(j, cols)
            in_row = min(cols, k - r * cols)
            offset = (cols - in_row) * (cw + gap) / 2       # 最後一列置中
            x = 0.6 + offset + c * (cw + gap)
            y = y0 + r * (ch_ + gap)
            card(slide, x, y, cw, ch_)
            shape(slide, x, y + 0.25, 0.07, ch_ - 0.5, card_colors[j % len(card_colors)])
            icon, rest = split_icon(t)
            label, desc = split_label(rest)
            inner_x, inner_w = x + 0.35, cw - 0.6
            iy = y + 0.25
            if icon:
                icon_circle(slide, inner_x + 0.34, iy + 0.34, 0.68, icon, P["soft"])
                iy += 0.8
            elif head:
                icon_circle(slide, inner_x + 0.3, iy + 0.3, 0.6, f"{j + 1}", P["accent"])
                iy += 0.78
            card_text(slide, inner_x, iy, inner_w, y + ch_ - iy - 0.2, label, desc, n, max_pt=dmax)

    def lay_process(slide, items, top, bottom, n):
        k = len(items)
        seg = (W - 1.2) / k
        cy = top + 0.75
        d = 0.9
        dmax = 20 if k <= 4 else 17
        need = max(card_need(seg - 0.5, *split_label(split_icon(t)[1]), label_pt=19, max_pt=dmax) for t in items)
        if need + 0.45 < bottom - (cy + d / 2 + 0.3) - 1.0:          # 內容少：整組往下移一點，畫面比較平衡
            cy += min(0.6, (bottom - (cy + d / 2 + 0.3) - need - 0.45) / 3)
        line = slide.shapes.add_connector(MSO_CONNECTOR.STRAIGHT, Inches(0.6 + seg / 2), Inches(cy),
                                          Inches(0.6 + seg * (k - 0.5)), Inches(cy))
        line.line.color.rgb = _rgb(P["line"] if theme != "dark" else P["muted"])
        line.line.width = Pt(3)
        for j, t in enumerate(items):
            cx = 0.6 + seg * (j + 0.5)
            icon, rest = split_icon(t)
            label, desc = split_label(rest)
            icon_circle(slide, cx, cy, d, icon or f"{j + 1}", P["primary"] if j < k - 1 else P["accent"],
                        "0F172A" if theme == "dark" else "FFFFFF")
            x = cx - seg / 2 + 0.1
            y = cy + d / 2 + 0.3
            ch_ = min(bottom - y, max(1.6, need + 0.45))
            card(slide, x, y, seg - 0.2, ch_)
            card_text(slide, x + 0.15, y + 0.2, seg - 0.5, ch_ - 0.35, label, desc, n, label_pt=19,
                      align=PP_ALIGN.CENTER, max_pt=dmax)

    def lay_agenda(slide, items, top, bottom, n):
        k = len(items)
        cols = 1 if k <= 5 else 2
        per = math.ceil(k / cols)
        cw = (W - 1.2 - 0.4 * (cols - 1)) / cols
        rh = min(1.05, (bottom - top) / per)
        for j, t in enumerate(items):
            c, r = divmod(j, per)
            x = 0.6 + c * (cw + 0.4)
            y = top + 0.1 + r * rh
            textbox(slide, x, y, 1.1, rh - 0.1, f"{j + 1:02d}", 30, P["accent"], True, anchor=MSO_ANCHOR.MIDDLE)
            lbl, desc = split_label(t)
            body = f"**{lbl}**　{desc}" if lbl else t
            pt = min(24, _single_line_pt(_strip_md(body), cw - 1.3, 24, 15))
            textbox(slide, x + 1.15, y, cw - 1.2, rh - 0.1, body, pt, P["text"], anchor=MSO_ANCHOR.MIDDLE,
                    bold_color=P["primary"])
            if r < per - 1 and j < k - 1:
                shape(slide, x + 1.15, y + rh - 0.06, cw - 1.2, 0.015, P["line"])

    def lay_compare(slide, groups, top, bottom, n):
        k = len(groups)
        gap = 0.4
        cw = (W - 1.2 - gap * (k - 1)) / k
        heads = (P["primary"], contrast if theme in ("dark",) else P["accent"], contrast)
        need = max(estimate_height_in(items, cw - 0.45, fit_font(items, cw - 0.45, bottom - top - 1.15, max_pt=24)[0])
                   for _h, items in groups)
        h_need = max(need + 1.4, (bottom - top) * 0.6)
        if h_need < bottom - top:
            top += (bottom - top - h_need) / 3
            bottom = top + h_need
        for j, (head, items) in enumerate(groups):
            x = 0.6 + j * (cw + gap)
            card(slide, x, top, cw, bottom - top)
            hb = shape(slide, x, top, cw, 0.8, heads[j % 3], MSO_SHAPE.ROUNDED_RECTANGLE, radius=0.15)
            shape(slide, x, top + 0.45, cw, 0.35, heads[j % 3])           # 下緣拉直
            hp = min(24, _single_line_pt(head, cw - 0.4, 24, 16))
            textbox(slide, x + 0.2, top + 0.02, cw - 0.4, 0.76, head, hp,
                    "0F172A" if theme == "dark" else "FFFFFF", True, anchor=MSO_ANCHOR.MIDDLE)
            del hb
            add_bullets(slide, [{"kind": "bullets", "items": items}], x + 0.25, top + 1.0, cw - 0.45,
                        bottom - top - 1.15, n, max_pt=24)

    def lay_quote(slide, pg, top, bottom, n):
        paras = [b for b in pg["blocks"] if b["kind"] == "para"]
        q = paras[0]["text"]
        author = ""
        if len(paras) > 1:
            author = re.sub(r"^[—–\-－]+\s*", "", paras[1]["text"]).strip()
        textbox(slide, 0.9, top - 0.3, 2, 1.8, "“", 140, P["accent"], True, font="Georgia")
        pt = min(36, max(22, int((W - 3) * 72 * 2 / max(1.0, text_units(q)) / 1.1)))
        textbox(slide, 1.8, top + 0.6, W - 3.6, 3.2, q, pt, P["text"], True, anchor=MSO_ANCHOR.MIDDLE,
                bold_color=P["primary"])
        if author:
            textbox(slide, 1.8, top + 3.9, W - 3.6, 0.6, f"— {author}", 18, P["muted"], align=PP_ALIGN.RIGHT)

    def lay_statement(slide, pg, top, bottom, n):
        txt = [b for b in pg["blocks"] if b["kind"] == "para"][0]["text"]
        shape(slide, 0.6, top + 0.2, W - 1.2, bottom - top - 0.4, P["soft"], MSO_SHAPE.ROUNDED_RECTANGLE, radius=0.06)
        shape(slide, 0.6, top + 0.2, 0.12, bottom - top - 0.4, P["accent"])
        pt = min(40, max(24, int((W - 2.6) * 72 * 2 / max(1.0, text_units(txt)) / 1.1)))
        textbox(slide, 1.3, top + 0.4, W - 2.6, bottom - top - 0.8, txt, pt, P["text"], True,
                align=PP_ALIGN.CENTER, anchor=MSO_ANCHOR.MIDDLE, bold_color=P["accent"])

    def lay_takeaway(slide, text, y, n):
        shape(slide, 0.6, y, W - 1.2, 0.82, P["soft"], MSO_SHAPE.ROUNDED_RECTANGLE, radius=0.2)
        shape(slide, 0.6, y + 0.12, 0.08, 0.58, P["accent"])
        icon_circle(slide, 1.15, y + 0.41, 0.5, "💡", P["card"])
        pt = min(20, _single_line_pt(_strip_md(text), W - 2.6, 20, 13))
        if text_units(text) * pt / 72 > (W - 2.6) * 2:
            warnings.append(f"第 {n} 頁重點提示太長，請縮成一句話")
        textbox(slide, 1.55, y + 0.06, W - 2.3, 0.7, text, pt, P["text"], True, anchor=MSO_ANCHOR.MIDDLE,
                bold_color=P["primary"])

    def lay_bullets(slide, pg, top, bottom, n):
        blocks = pg["blocks"]
        text_blocks = [b for b in blocks if b["kind"] in ("bullets", "para")]
        visuals = [b for b in blocks if b["kind"] in ("table", "chart", "image")]
        area_h = bottom - top
        if visuals and text_blocks:
            # 左欄寬度依最長一行調整（4.8～6.6 吋），短句不要被擠成兩行
            longest = max((text_units(t) for b in text_blocks
                           for t in ([x for _l, x in b["items"]] if b["kind"] == "bullets" else b["text"].split("\n"))),
                          default=10)
            tw = min(6.4, max(4.6, longest * 26 / 72 + 0.8))
            add_bullets(slide, text_blocks, 0.6, top, tw, area_h, n)
            vx = 0.6 + tw + 0.35
            vw = W - vx - 0.6
        else:
            if text_blocks:
                th = area_h if not visuals else min(1.4, area_h * 0.3)
                add_bullets(slide, text_blocks, 0.6, top, W - 1.2, th, n)
                if visuals:
                    top += th + 0.1
                    area_h = bottom - top
            vx, vw = 0.6, W - 1.2
        if visuals:
            each = (area_h - 0.2 * (len(visuals) - 1)) / len(visuals)
            if len(visuals) > 2:
                warnings.append(f"第 {n} 頁放了 {len(visuals)} 個表格／圖表／圖片，建議一頁最多 2 個")
            y = top
            for b in visuals:
                if b["kind"] == "table":
                    add_table(slide, b["rows"], vx, y, vw, each, n)
                elif b["kind"] == "chart":
                    add_chart(slide, b["spec"], vx, y, vw, each, n)
                else:
                    add_image(slide, b, vx, y, vw, each, n)
                y += each + 0.2
        elif text_blocks and not any(b["kind"] == "bullets" for b in text_blocks) and len(text_blocks) <= 2:
            pass

    contrast = "2E86C1" if theme == "orange" else ("F59E0B" if theme == "dark" else "E67E22")
    series_colors = (P["primary"], contrast) + tuple(
        c for c in CHART_COLORS if c not in (P["primary"], contrast))
    card_colors = (P["accent"], contrast, P["primary"]) + tuple(CHART_COLORS[2:])

    def credit_photos(slide, pg):
        """用 find_images 找來的圖（旁邊有 .credit.txt）：授權要求標示作者——頁面和備忘稿都沒寫的，自動在照片右下角加小字來源。"""
        notes_add = []
        shown = " ".join(sh.text_frame.text for sh in slide.shapes if sh.has_text_frame) + " " + (pg.get("notes") or "")
        for p, x, y, w, h in placed:
            cr = image_credit(p)
            if not cr:
                continue
            who = cr.split("：", 1)[-1].split("／", 1)[0].strip()
            if who and who in shown:
                continue
            label = cr.replace("圖片來源：", "📷 ")
            tw = min(w - 0.1, max(1.6, len(label) * 0.075))
            tb = textbox(slide, x + w - tw - 0.05, y + h - 0.3, tw, 0.26, label, 8, "FFFFFF",
                         align=PP_ALIGN.RIGHT)
            tb.fill.solid()
            tb.fill.fore_color.rgb = _rgb("333333")
            tb.text_frame.margin_top = tb.text_frame.margin_bottom = Inches(0.02)
            notes_add.append(cr)
            shown += " " + who
        if notes_add:
            pg["notes"] = ((pg.get("notes") or "") + "\n" + "\n".join(notes_add)).strip()

    placed: List[Any] = []
    for n, pg in enumerate(pages, start=1):
        slide = prs.slides.add_slide(blank)
        placed.clear()
        layout = choose_layout(pg, n)
        layouts_used.append(layout)
        if layout == "cover":
            lay_cover(slide, pg, n)
        elif layout == "photo":
            lay_photo(slide, pg, n)
        elif layout == "split":
            lay_split(slide, pg, n)
        elif layout in ("section", "closing"):
            lay_section(slide, pg, n, closing=layout == "closing")
        else:
            background(slide, P["bg"])
            shape(slide, W - 1.7, -1.7, 3.2, 3.2, P["accent"], MSO_SHAPE.OVAL, alpha=10)
            slide_title(slide, pg["title"], n)
            top, bottom = 1.65, H - 0.7
            if pg.get("takeaway"):
                lay_takeaway(slide, pg["takeaway"], bottom - 0.82, n)
                bottom -= 1.0
            items = [t for b in pg["blocks"] if b["kind"] == "bullets" for lv, t in b["items"] if lv == 0]
            if layout == "stats":
                lay_stats(slide, items, top, bottom, n)
            elif layout == "cards":
                lay_cards(slide, items, top, bottom, n)
            elif layout == "process":
                lay_process(slide, items, top, bottom, n)
            elif layout == "agenda":
                lay_agenda(slide, items, top, bottom, n)
            elif layout == "compare":
                lay_compare(slide, _compare_groups(pg["blocks"]), top, bottom, n)
            elif layout == "quote":
                lay_quote(slide, pg, top, bottom, n)
            elif layout == "statement":
                lay_statement(slide, pg, top, bottom, n)
            else:
                lay_bullets(slide, pg, top, bottom, n)
            if not pg["blocks"] and not pg.get("takeaway"):
                warnings.append(f"第 {n} 頁只有標題沒有內容")
            page_number(slide, n)
        try:
            credit_photos(slide, pg)
        except Exception as e:     # noqa: BLE001  標來源失敗不影響簡報
            warnings.append(f"第 {n} 頁圖片來源沒標上：{type(e).__name__}")
        if pg["notes"]:
            slide.notes_slide.notes_text_frame.text = pg["notes"]
    plain = sum(1 for x in layouts_used if x == "bullets")
    if len(pages) >= 6 and plain >= len(pages) - 2:
        warnings.append("全部都是條列頁、看起來單調：可以把重點改成「**小標**：說明」卡片、數字改成「**87%** 說明」、"
                        "步驟頁標題寫「流程／步驟」、加「重點：…」提示框或 ```chart 圖表")

    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    prs.save(path)
    return {"ok": True, "path": path, "slides": len(pages), "theme": theme, "layouts": layouts_used,
            "warnings": warnings,
            "note": ("簡報已產生，表格與圖表是 PowerPoint 原生物件，可以直接修改。"
                     + ("有提醒時請依提醒精簡或拆頁後用 overwrite=true 重寫。" if warnings else ""))}
