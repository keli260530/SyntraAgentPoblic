# -*- coding: utf-8 -*-
"""
Markdown → Excel 活頁簿（.xlsx），含原生圖表、公式、數字格式。AI 只寫內容，格式與圖表由程式處理。

寫法：
    ## 營收                         ← 「## 名稱」開一個新的工作表（沒寫就叫「工作表1」）
    # 2026 各季營收報表               ← 可選：工作表最上方的大標題
    | 季度 | 2025 | 2026 | 成長率 |
    |---|---|---|---|
    | Q1 | 120 | 140 | =C2/B2-1 |   ← 「=」開頭是公式（Excel 打開會自動計算）
    | 合計 | =SUM(B2:B5) | ... |     ← 合計／總計／小計／平均列不會畫進圖表
    ```chart
    type: column                   （column 直條／bar 橫條／line 折線／pie 圓餅／doughnut／area 面積／scatter 散佈）
    title: 各季營收（萬元）
    series: 2025, 2026             （可選：要畫哪幾欄；預設所有數字欄）
    categories: 季度               （可選：分類用哪一欄；預設第一欄）
    x_title: 季度   y_title: 萬元   （可選）
    ```
  圖表畫的是它上面最近的那個表格，引用的是儲存格範圍：在 Excel 裡改數字，圖表會跟著變。
  數字自動轉格式：1,234 → 千分位、12% → 百分比、NT$1,200／$1,200 → 金額、2026-01-05 → 日期；0 開頭的編號保留文字。
"""
from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Dict, List, Optional, Tuple

# 合計類的列：加粗、不畫進圖表（「月總銷量」「銷售總額」這種寫法也算）
_TOTAL_RE = re.compile(r"合計|總計|小計|總和|平均|總銷|總額|總數|總量|^\s*(total|sum|subtotal|average|grand total)\b", re.I)
# 比率類的列（成長率、占比…）：單位跟其他列不同，也不畫進同一張圖（除非 series 明確指定）
_RATIO_ROW_RE = re.compile(r"率|占比|佔比|比例|比重|%|percent|ratio|rate|growth", re.I)
_SEP_RE = re.compile(r"^\|?[\s:\-|]+\|?$")
_NUM_RE = re.compile(r"^[+-]?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?$")
_PCT_RE = re.compile(r"^[+-]?\d+(\.\d+)?\s*%$")
_CUR_RE = re.compile(r"^(NT\$|US\$|\$|＄|NTD\s?|TWD\s?|¥|€|£)\s*([+-]?[\d,]+(\.\d+)?)$", re.I)
_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_CHART_TYPES = {"column": "column", "bar": "bar", "line": "line", "pie": "pie", "doughnut": "doughnut",
                "area": "area", "scatter": "scatter", "直條": "column", "長條": "column", "橫條": "bar",
                "折線": "line", "圓餅": "pie", "環圈": "doughnut", "面積": "area", "散佈": "scatter"}
COLORS = ("#2E86C1", "#E67E22", "#27AE60", "#8E44AD", "#C0392B", "#16A085", "#F1C40F", "#7F8C8D")
HEADER = "#1F4E79"


# ---------------------------------------------------------------- 解析
def parse_workbook(md: str) -> List[Dict[str, Any]]:
    """→ [{name, title, items:[{kind:table, rows} | {kind:chart, spec} | {kind:note, text}]}]"""
    sheets: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    lead_title = ""   # 第一個「## 工作表」之前的「# 標題」：給下一個工作表當標題，不另開空白工作表

    def sheet():
        nonlocal cur, lead_title
        if cur is None:
            cur = {"name": "", "title": lead_title, "items": []}
            lead_title = ""
            sheets.append(cur)
        return cur
    lines = (md or "").replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        i += 1
        if not s:
            continue
        m = re.match(r"^##\s+(.+)$", s)
        if m:
            cur = {"name": m.group(1).strip(), "title": lead_title, "items": []}
            lead_title = ""
            sheets.append(cur)
            continue
        m = re.match(r"^#\s+(.+)$", s)
        if m:
            if cur is None and not lead_title:
                lead_title = m.group(1).strip()
                continue
            sh = sheet()
            if not sh["title"] and not sh["items"]:
                sh["title"] = m.group(1).strip()
            else:
                sh["items"].append({"kind": "note", "text": m.group(1).strip()})
            continue
        if s.startswith("```"):
            lang = s[3:].strip().lower()
            body = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                body.append(lines[i])
                i += 1
            i += 1
            if lang == "chart":
                sheet()["items"].append({"kind": "chart", "spec": parse_chart("\n".join(body))})
            continue
        if s.startswith("|"):
            rows = [s]
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i].strip())
                i += 1
            cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows if not _SEP_RE.match(r)]
            if cells:
                sheet()["items"].append({"kind": "table", "rows": cells})
            continue
        if "\t" in s or (s.count(",") >= 1 and _looks_csv(lines, i - 1)
                          and not any(it["kind"] == "table" for it in sheet()["items"])):
            # CSV／TSV：連續的資料行當一個表格
            block = [lines[i - 1]]
            while i < len(lines) and lines[i].strip() and not lines[i].strip().startswith(("#", "|", "```")):
                block.append(lines[i])
                i += 1
            from .oxml_writer import rows_from_text
            rows = rows_from_text("\n".join(block))
            if len(block) >= 2 and rows and max(len(r) for r in rows) > 1:
                sheet()["items"].append({"kind": "table", "rows": [[str(c) for c in r] for r in rows]})
            else:
                sheet()["items"].append({"kind": "note", "text": s})
            continue
        sheet()["items"].append({"kind": "note", "text": s.lstrip("-*> ").strip()})
    if lead_title and not sheets:
        sheets.append({"name": "", "title": lead_title, "items": []})
    return [sh for sh in sheets if sh["items"] or sh["title"]]


def _looks_csv(lines: List[str], start: int) -> bool:
    """逗號分隔的資料，不是一般句子：至少兩行、每行逗號數一樣、欄位短、不像句子結尾。"""
    block = []
    j = start
    while j < len(lines) and lines[j].strip() and not lines[j].strip().startswith(("#", "|", "```")):
        block.append(lines[j].strip())
        j += 1
    if len(block) < 2:
        return False
    counts = {b.count(",") for b in block}
    if len(counts) != 1 or 0 in counts:
        return False
    if all(re.search(r"[.。!?！？]$", b) for b in block):
        return False
    cells = [c.strip() for b in block for c in b.split(",")]
    wordy = sum(1 for c in cells if len(c.split()) >= 3)
    return wordy <= len(cells) // 3


def parse_chart(text: str) -> Dict[str, Any]:
    spec: Dict[str, Any] = {"type": "column"}
    for line in text.split("\n"):
        for part in re.split(r"\s{3,}", line.strip()):   # 允許一行寫兩個設定（x_title: …   y_title: …）
            if ":" not in part and "：" not in part:
                continue
            k, v = re.split(r"[:：]", part, maxsplit=1)
            k, v = k.strip().lower(), v.strip()
            if k == "type":
                spec["type"] = _CHART_TYPES.get(v.lower(), _CHART_TYPES.get(v, "column"))
            elif k in ("series", "columns", "數列"):
                spec["series"] = [x.strip() for x in re.split(r"[,，、]", v) if x.strip()]
            elif k in ("categories", "category", "類別", "分類"):
                spec["categories"] = v
            elif k in ("title", "x_title", "y_title", "position", "標題"):
                spec["title" if k == "標題" else k] = v
    return spec


def convert(v: str) -> Tuple[Any, Optional[str]]:
    """文字 → (值, 格式種類)。格式種類：int、num、pct、cur、date、formula、None(文字)。"""
    s = (v or "").strip()
    if not s:
        return None, None
    if s.startswith("="):
        return s, "formula"
    if _PCT_RE.match(s):
        return float(s.rstrip("% ").strip()) / 100, "pct"
    m = _CUR_RE.match(s)
    if m:
        return float(m.group(2).replace(",", "")), "cur"
    if _NUM_RE.match(s) and not (len(s) > 1 and s.lstrip("+-").startswith("0") and "." not in s and "," not in s):
        n = float(s.replace(",", ""))
        # 有小數就用兩位小數格式；只有整數才用千分位整數格式（1,234.56 不能顯示成 1,235）
        return (int(n) if n.is_integer() and "." not in s else n), ("int" if n.is_integer() and "." not in s else "num")
    m = _DATE_RE.match(s)
    if m:
        try:
            return _dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3))), "date"
        except ValueError:
            pass
    return s, None


_PCT_HEAD = re.compile(r"率|比例|占比|佔比|比重|%|百分比|percent|ratio|rate", re.I)


def column_kinds(rows: List[List[str]]) -> List[Optional[str]]:
    """每欄的主要數字格式（給公式格用）：看該欄非公式的值多數是什麼；欄名有「率／占比／%」就用百分比。"""
    ncols = max(len(r) for r in rows)
    out: List[Optional[str]] = []
    for ci in range(ncols):
        counts: Dict[str, int] = {}
        for r in rows[1:]:
            k = convert(r[ci] if ci < len(r) else "")[1]
            if k and k != "formula":
                counts[k] = counts.get(k, 0) + 1
        head = rows[0][ci] if ci < len(rows[0]) else ""
        if _PCT_HEAD.search(head or "") and counts.get("pct", 0) >= sum(counts.values()) / 2:
            out.append("pct")
        elif counts:
            out.append(max(counts, key=counts.get))
        else:
            out.append("int")
    return out


_REF = re.compile(r"\$?([A-Z]{1,3})\$?(\d+)")
_RANGE = re.compile(r"\$?([A-Z]{1,3})\$?(\d+):\$?([A-Z]{1,3})\$?(\d+)")
_FUNCS = {"SUM": lambda xs: sum(xs), "AVERAGE": lambda xs: sum(xs) / len(xs) if xs else 0,
          "MIN": lambda xs: min(xs) if xs else 0, "MAX": lambda xs: max(xs) if xs else 0,
          "COUNT": lambda xs: len(xs), "ROUND": None, "ABS": None}


_DECIMAL_FX = re.compile(r"/|\b(AVERAGE[\w.]*|STDEV[\w.]*|VAR[\w.]*|ROUND\w*|MEDIAN|PMT|IPMT|PPMT|RATE|FV|PV|NPV|IRR|XIRR|"
                         r"CORREL|SLOPE|FORECAST\w*|SQRT|POWER|EXP|LN|LOG\w*|GEOMEAN|PERCENTILE[\w.]*|QUARTILE[\w.]*|TRUNC|MOD)\(", re.I)


def _refs_cell(formula: str, row: int, col: int) -> bool:
    """公式（不含跨工作表的部分）有沒有引用到 (row, col) 這一格自己。"""
    for p in re.split(r'("[^"]*")', formula):
        if p.startswith('"'):
            continue
        p = re.sub(r"(?:'[^']+'|[\w\u4e00-\u9fff.]+)!\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?", "", p)
        for m in _RANGE.finditer(p):
            r0, r1 = sorted((int(m.group(2)) - 1, int(m.group(4)) - 1))
            c0, c1 = sorted((_col_idx(m.group(1)), _col_idx(m.group(3))))
            if r0 <= row <= r1 and c0 <= col <= c1:
                return True
        for m in _REF.finditer(_RANGE.sub("", p)):
            if int(m.group(2)) - 1 == row and _col_idx(m.group(1)) == col:
                return True
    return False


def _col_idx(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n - 1


_XREF = re.compile(r"(?:'((?:[^']|'')+)'|([^\s'!()+\-*/,=:<>&^]+))!"
                   r"\$?([A-Z]{1,3})\$?(\d+)(?::\$?([A-Z]{1,3})\$?(\d+))?")


_ANYREF = re.compile(
    r"(?P<sheet>(?:'(?:[^']|'')+'|[^\s'!()+\-*/,=:<>&^\"]+)!)?"
    r"(?<![A-Za-z0-9_.])(?P<a1>\$?)(?P<c1>[A-Za-z]{1,3})(?P<a2>\$?)(?P<r1>\d+)(?![\d(A-Za-z])"
    r"(?::(?P<b1>\$?)(?P<c2>[A-Za-z]{1,3})(?P<b2>\$?)(?P<r2>\d+)(?![\d(A-Za-z]))?")


def _decide_offset(rows: List[int], top: int, nrows: int, own_rel: Optional[int] = None) -> int:
    """一組引用的列號是「表格內位置」（表頭＝1）還是「工作表實際位置」？回傳要加的列數。
    指到標題／空白區（≤ top）→ 表格內位置；超出表格內範圍（> nrows）→ 實際位置；
    兩種都說得通時看有沒有引用到自己這一列；再分不出來就當表格內位置（工具說明的寫法）。"""
    if not top or not rows:
        return 0
    if any(r <= top for r in rows):
        return top
    if any(r > nrows for r in rows):
        return 0
    if own_rel is not None:
        if own_rel in rows and (own_rel + top) not in rows:
            return top
        if (own_rel + top) in rows and own_rel not in rows:
            return 0
    return top


def local_ref_rows(formula: str) -> List[int]:
    """公式裡「同工作表」引用的列號（不含跨工作表、雙引號字串）。"""
    rows: List[int] = []
    for p in re.split(r'("[^"]*")', formula or ""):
        if p.startswith('"'):
            continue
        for m in _ANYREF.finditer(p):
            if not m.group("sheet"):
                rows.append(int(m.group("r1")))
                if m.group("r2"):
                    rows.append(int(m.group("r2")))
    return rows


def table_offset(formulas: List[Tuple[str, int]], top: int) -> Optional[int]:
    """從同一個表格的公式推 AI 心裡的列號差多少：常見的「這一列合計／成長率」公式會引用自己這一列，
    實際列＝top＋表格內列號，AI 寫的列＝實際列－k → 找出最多公式同意的 k（0～top）。
    沒有公式引用自己這一列時回傳 None。formulas＝[(公式, 表格內列號 own_rel)]。"""
    votes: Dict[int, int] = {}
    for fx, own in formulas:
        # 橫向範圍（B3:D3，這一列合計）最可靠＝3 票；單一儲存格＝1 票；直向範圍（B3:B8）的端點不算
        weighted: Dict[int, int] = {}
        for p in re.split(r'("[^"]*")', fx or ""):
            if p.startswith('"'):
                continue
            for m in _ANYREF.finditer(p):
                if m.group("sheet"):
                    continue
                r1 = int(m.group("r1"))
                if not m.group("r2"):
                    weighted[r1] = max(weighted.get(r1, 0), 1)
                elif int(m.group("r2")) == r1:
                    weighted[r1] = 3
        for k in range(0, top + 1):
            w = weighted.get(top + own - k, 0)
            if w:
                votes[k] = votes.get(k, 0) + w
    if not votes:
        return None
    best = max(votes.values())
    cands = [k for k, v in votes.items() if v == best]
    return top if top in cands else (0 if 0 in cands else min(cands))


def shift_refs(formula: str, local_top: int, sheet_tops: Dict[str, Any],
               local_nrows: Optional[int] = None, own_rel: Optional[int] = None,
               fixed: Optional[Dict[Any, int]] = None) -> str:
    """把公式裡的儲存格位置換成工作表上的實際位置。工具說明請 AI 用「表格本身」的位置（表頭＝第 1 列），
    但 AI 有時會自己算好實際位置，所以逐個目標判斷（見 _decide_offset）再換算。
    sheet_tops＝{工作表名稱(大寫): 第一個表格起始列 或 (起始列, 列數)}。雙引號字串裡的內容不動。"""
    if not formula.startswith("="):
        return formula
    parts = re.split(r'("[^"]*")', formula)

    def target(m):
        sh = m.group("sheet")
        if not sh:
            return None
        name = sh[:-1]
        if name.startswith("'") and name.endswith("'"):
            name = name[1:-1].replace("''", "'")
        return name.upper()

    def info(key):
        if key is None:
            return local_top, (local_nrows if local_nrows is not None else 10 ** 6), own_rel
        v = sheet_tops.get(key)
        if v is None:
            return None
        if isinstance(v, tuple):
            return v[0], v[1], None
        return v, 10 ** 6, None
    seen: Dict[Any, List[int]] = {}
    for p in parts:
        if p.startswith('"'):
            continue
        for m in _ANYREF.finditer(p):
            rs = seen.setdefault(target(m), [])
            rs.append(int(m.group("r1")))
            if m.group("r2"):
                rs.append(int(m.group("r2")))
    offs: Dict[Any, int] = {}
    for key, rs in seen.items():
        if fixed and key in fixed:          # 已從同表格其他公式推出 AI 的列號差
            offs[key] = fixed[key]
            continue
        inf = info(key)
        offs[key] = 0 if inf is None else _decide_offset(rs, inf[0], inf[1], inf[2])

    def _one(m):
        off = offs.get(target(m), 0)
        if not off:
            return m.group(0)
        sh = m.group("sheet") or ""
        out = f"{sh}{m.group('a1')}{m.group('c1')}{m.group('a2')}{int(m.group('r1')) + off}"
        if m.group("c2"):
            out += f":{m.group('b1')}{m.group('c2')}{m.group('b2')}{int(m.group('r2')) + off}"
        return out
    return "".join(p if p.startswith('"') else _ANYREF.sub(_one, p) for p in parts)


def eval_formula(formula: str, grid: Dict[Tuple[int, int], Any],
                 books: Optional[Dict[str, Dict[Tuple[int, int], Any]]] = None) -> Optional[float]:
    """算常見公式（+ - * /、SUM／AVERAGE／MIN／MAX／COUNT／ROUND／ABS、儲存格與範圍）當快取值；
    算不出來回傳 None（Excel 打開時仍會自己算）。grid 的 key 是 (列, 欄)，從 0 起算。
    books＝{工作表名稱(大寫): grid}，有給就能算「'工作表'!B2」「工作表!B2:B7」這種跨工作表引用。"""
    expr = formula.lstrip("=").strip().upper()
    if not expr:
        return None
    xranges: List[Any] = []
    if "!" in expr:
        if not books:
            return None

        def _x(m):
            name = (m.group(1) or m.group(2) or "").replace("''", "'")
            g = books.get(name.upper())
            if g is None:
                raise KeyError(name)
            a, b, c, d = m.group(3), m.group(4), m.group(5) or m.group(3), m.group(6) or m.group(4)
            r0, r1 = sorted((int(b) - 1, int(d) - 1))
            c0, c1 = sorted((_col_idx(a), _col_idx(c)))
            vals = [g.get((r, cc)) for r in range(r0, r1 + 1) for cc in range(c0, c1 + 1)]
            if m.group(5):
                xranges.append([float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)])
            else:
                v = vals[0]
                if v in (None, ""):
                    v = 0.0
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise KeyError(name)
                xranges.append(float(v))
            return f"_X[{len(xranges) - 1}]"
        try:
            expr = _XREF.sub(_x, expr)
        except KeyError:
            return None
        if "!" in expr:
            return None

    def nums(a: str, b: str, c: str, d: str) -> List[float]:
        r0, r1 = sorted((int(b) - 1, int(d) - 1))
        c0, c1 = sorted((_col_idx(a), _col_idx(c)))
        return [float(grid[(r, cc)]) for r in range(r0, r1 + 1) for cc in range(c0, c1 + 1)
                if isinstance(grid.get((r, cc)), (int, float)) and not isinstance(grid.get((r, cc)), bool)]
    ranges: List[List[float]] = []

    def _r(m):
        ranges.append(nums(*m.groups()))
        return f"_R[{len(ranges) - 1}]"
    expr = _RANGE.sub(_r, expr)

    def _c(m):
        v = grid.get((int(m.group(2)) - 1, _col_idx(m.group(1))))
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            if v in (None, ""):
                return "0"
            raise ValueError("非數字")
        return repr(float(v))
    try:
        expr = _REF.sub(_c, expr)
    except ValueError:
        return None
    if re.search(r"[^0-9_RX\[\]().,+\-*/ A-Z]", expr):
        return None
    for name in re.findall(r"[A-Z]+", expr.replace("_R", "").replace("_X", "")):
        if name not in _FUNCS:
            return None
    env = {"_R": ranges, "_X": xranges, "SUM": lambda *a: sum(_flat(a)), "AVERAGE": lambda *a: (sum(_flat(a)) / len(_flat(a))) if _flat(a) else 0,
           "MIN": lambda *a: min(_flat(a)) if _flat(a) else 0, "MAX": lambda *a: max(_flat(a)) if _flat(a) else 0,
           "COUNT": lambda *a: len(_flat(a)), "ROUND": lambda x, n=0: round(x, int(n)), "ABS": abs}
    try:
        v = eval(expr, {"__builtins__": {}}, env)   # noqa: S307 — 只剩數字、運算子與上面白名單函式
        return float(v) if isinstance(v, (int, float)) else None
    except Exception:
        return None


def _flat(a) -> List[float]:
    out: List[float] = []
    for x in a:
        if isinstance(x, list):
            out.extend(x)
        elif isinstance(x, (int, float)):
            out.append(float(x))
    return out


def _width(s: str) -> float:
    return sum(2.0 if ord(ch) > 0x2E80 else 1.1 for ch in str(s))


def _col(ci: int) -> str:
    out = ""
    ci += 1
    while ci:
        ci, r = divmod(ci - 1, 26)
        out = chr(65 + r) + out
    return out


def _qs(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


# ---------------------------------------------------------------- 產生
def write_xlsx(path: str, md: str) -> Dict[str, Any]:
    try:
        import xlsxwriter
    except ImportError:
        return {"ok": False, "error": "缺少 XlsxWriter 套件"}
    sheets = parse_workbook(md)
    if not sheets:
        return {"ok": False, "error": "沒有內容：請用 Markdown 表格（| a | b |）或 CSV 寫資料。"}
    # use_future_functions：IFS、MAXIFS、TEXTJOIN、RANK.EQ、STDEV.S、CONCAT… 這些 2010 年後的函數要加 _xlfn. 前綴，
    # 不加 Excel 會顯示 #NAME?（實測過）
    wb = xlsxwriter.Workbook(path, {"strings_to_numbers": False, "strings_to_formulas": False,
                                    "use_future_functions": True})
    base = {"font_name": "Microsoft JhengHei", "font_size": 11, "valign": "vcenter"}
    fmts = {
        "title": wb.add_format({**base, "bold": True, "font_size": 16, "font_color": HEADER}),
        "note": wb.add_format({**base, "font_color": "#555555", "italic": True}),
        "head": wb.add_format({**base, "bold": True, "font_color": "#FFFFFF", "bg_color": HEADER,
                               "border": 1, "border_color": "#BFC9D4", "align": "center", "text_wrap": True}),
    }
    kinds = {None: {}, "int": {"num_format": "#,##0"}, "num": {"num_format": "#,##0.00"},
             "pct": {"num_format": "0.0%"}, "cur": {"num_format": "$#,##0"},
             "date": {"num_format": "yyyy-mm-dd"}}
    cell_fmt: Dict[Tuple[Optional[str], bool, bool], Any] = {}

    def fmt(kind: Optional[str], band: bool, total: bool):
        key = (kind, band, total)
        if key not in cell_fmt:
            d = {**base, **kinds.get(kind, {}), "border": 1, "border_color": "#D5DBE1"}
            if band:
                d["bg_color"] = "#F2F6FA"
            if total:
                d.update({"bold": True, "top": 2, "top_color": HEADER, "bg_color": "#E8EEF5"})
            cell_fmt[key] = wb.add_format(d)
        return cell_fmt[key]

    warnings: List[str] = []
    n_charts = n_formulas = 0
    summary: Dict[str, int] = {}
    used_names: set = set()
    books: Dict[str, Dict[Tuple[int, int], Any]] = {}
    sheet_tops: Dict[str, int] = {}
    occ_by_sheet: Dict[str, set] = {}          # 每張工作表有內容的格子（找「指到空白格」的公式用）
    chart_checks: List[Tuple[str, str, Dict[Tuple[int, int], Any], int, int, List[int]]] = []
    all_pending: List[Tuple[Any, Dict[Tuple[int, int], Any], int, int, str, Any]] = []
    sheet_title_of: Dict[str, str] = {}
    real_name_of: Dict[str, str] = {}
    for si, sh in enumerate(sheets):
        name = re.sub(r"[\[\]:*?/\\]", "_", sh["name"] or f"工作表{si + 1}")[:31]
        base_name, n_try = name, 1
        while name.lower() in used_names:   # Excel 工作表名稱不分大小寫；每次換不同字尾，不會無限迴圈
            n_try += 1
            name = (base_name[:31 - len(f"_{n_try}")] + f"_{n_try}")
        used_names.add(name.lower())
        ws = wb.add_worksheet(name)
        ws.hide_gridlines(2)
        widths: Dict[int, float] = {}
        row = 0
        if sh["title"]:
            ws.write(0, 0, sh["title"], fmts["title"])
            ws.set_row(0, 26)
            row = 2
        last_table: Optional[Dict[str, Any]] = None
        grid: Dict[Tuple[int, int], Any] = {}
        books[name.upper()] = grid
        sheet_title_of[name.upper()] = sh["title"] or ""
        real_name_of[name.upper()] = name
        occ: set = set()
        occ_by_sheet[name.upper()] = occ
        pending: List[Tuple[int, int, Any, Any]] = []
        first_top: Optional[Tuple[int, int]] = None
        tables_here = 0
        chart_slot = 0
        for it in sh["items"]:
            if it["kind"] == "note":
                ws.write(row, 0, it["text"], fmts["note"])
                row += 1
                continue
            if it["kind"] == "table":
                rows = it["rows"]
                ncols = max(len(r) for r in rows)
                ckinds = column_kinds(rows)
                top = row
                if first_top is None:
                    first_top = (top, len(rows))
                for ri, r in enumerate(rows):
                    r = r + [""] * (ncols - len(r))
                    is_total = ri > 0 and bool(_TOTAL_RE.search(r[0] or ""))
                    # 一列都是比率（例如「月成長率」那一列）時整列用百分比格式（資料是橫著排的表格）
                    row_pct = ri > 0 and bool(_RATIO_ROW_RE.search(r[0] or "")) and not _RATIO_ROW_RE.search(rows[0][0] or "")
                    for ci, v in enumerate(r):
                        widths[ci] = max(widths.get(ci, 10), min(50, _width(v) + 3))
                        if (v or "").strip():
                            occ.add((row, ci))
                        if ri == 0:
                            ws.write_string(row, ci, v, fmts["head"])
                            continue
                        val, kind = convert(v)
                        use = ckinds[ci] if kind == "formula" else kind
                        if row_pct and ci > 0 and kind in ("formula", "num"):
                            use = "pct"
                        f = fmt(use, ri % 2 == 0, is_total)
                        if kind == "formula":
                            pending.append((row, ci, (val, top, len(rows), ri + 1, (name.upper(), top)), f))
                            n_formulas += 1
                        elif kind == "date":
                            ws.write_datetime(row, ci, val, f)
                            grid[(row, ci)] = val           # 公式引擎會換成 Excel 日期序號
                        elif isinstance(val, (int, float)):
                            ws.write_number(row, ci, val, f)
                            grid[(row, ci)] = val
                        elif val is None:
                            ws.write_blank(row, ci, None, f)
                        else:
                            ws.write_string(row, ci, val, f)
                            grid[(row, ci)] = val           # 文字也要記：VLOOKUP／COUNTIF 會查
                    row += 1
                # 圖表只畫資料列：遇到合計列或比率列（成長率、占比）就停
                data_end = top + len(rows) - 1
                for k in range(1, len(rows)):
                    label = rows[k][0] or ""
                    if _TOTAL_RE.search(label) or (_RATIO_ROW_RE.search(label) and not _RATIO_ROW_RE.search(rows[0][0] or "")):
                        data_end = top + k - 1
                        break
                last_table = {"top": top, "end": data_end, "header": rows[0] + [""] * (ncols - len(rows[0])),
                              "ncols": ncols, "rows": rows}
                tables_here += 1
                if tables_here == 1 and top <= 2:
                    ws.freeze_panes(top + 1, 0)
                    if len(rows) > 2:
                        ws.autofilter(top, 0, top + len(rows) - 1, ncols - 1)
                row += 2
                continue
            if it["kind"] == "chart":
                if not last_table or last_table["end"] <= last_table["top"]:
                    warnings.append(f"工作表「{name}」的圖表上面沒有資料表格，已略過")
                    continue
                t = last_table
                spec = it["spec"]
                hdr = t["header"]
                cat_col = 0
                if spec.get("categories") in hdr:
                    cat_col = hdr.index(spec["categories"])
                wanted = spec.get("series")
                series_cols = []
                for ci in range(t["ncols"]):
                    if ci == cat_col:
                        continue
                    if wanted and hdr[ci] not in wanted:
                        continue
                    col_vals = [convert(r[ci] if ci < len(r) else "")[1] for r in t["rows"][1:]]
                    if any(k in ("int", "num", "pct", "cur", "formula") for k in col_vals):
                        series_cols.append(ci)
                ctype = spec.get("type", "column")
                if not wanted and series_cols:
                    totals = [ci for ci in series_cols if _TOTAL_RE.search(hdr[ci] or "")]
                    ratios = [ci for ci in series_cols if _RATIO_ROW_RE.search(hdr[ci] or "")]
                    if ctype in ("pie", "doughnut") and totals:
                        series_cols = totals[:1]          # 圓餅圖看占比：用合計欄
                    else:                                  # 其他圖：合計欄、比率欄單位不同，預設不畫
                        rest = [ci for ci in series_cols if ci not in totals and ci not in ratios]
                        series_cols = rest or series_cols
                if wanted:
                    missing = [w for w in wanted if w not in hdr]
                    if missing:
                        warnings.append(f"工作表「{name}」圖表找不到欄位：{'、'.join(missing)}")
                if not series_cols:
                    warnings.append(f"工作表「{name}」的圖表找不到數字欄，已略過")
                    continue
                if ctype in ("pie", "doughnut") and len(series_cols) > 1:
                    if wanted:   # 明確指定了好幾欄才提醒；沒指定就畫第一個數字欄
                        warnings.append(f"工作表「{name}」圓餅圖只能畫一個數列，已畫「{hdr[series_cols[0]]}」")
                    series_cols = series_cols[:1]
                ch = wb.add_chart({"type": ctype} if ctype != "scatter" else {"type": "scatter", "subtype": "straight_with_markers"})
                q = _qs(name)
                r0, r1 = t["top"] + 1, t["end"]
                chart_checks.append((name, spec.get("title") or hdr[series_cols[0]], grid, r0, r1, list(series_cols)))
                for k, ci in enumerate(series_cols):
                    s: Dict[str, Any] = {
                        "name": [name, t["top"], ci],
                        "categories": f"={q}!${_col(cat_col)}${r0 + 1}:${_col(cat_col)}${r1 + 1}",
                        "values": f"={q}!${_col(ci)}${r0 + 1}:${_col(ci)}${r1 + 1}",
                    }
                    if ctype in ("pie", "doughnut"):
                        s["points"] = [{"fill": {"color": COLORS[j % len(COLORS)]}} for j in range(r1 - r0 + 1)]
                        s["data_labels"] = {"percentage": True, "category": False, "font": {"size": 10}}
                    elif ctype == "line" or ctype == "scatter":
                        s["line"] = {"color": COLORS[k % len(COLORS)], "width": 2.25}
                        s["marker"] = {"type": "circle", "size": 6,
                                       "fill": {"color": COLORS[k % len(COLORS)]}, "border": {"color": COLORS[k % len(COLORS)]}}
                    else:
                        s["fill"] = {"color": COLORS[k % len(COLORS)]}
                        s["gap"] = 80
                        if (r1 - r0 + 1) * len(series_cols) <= 16:
                            s["data_labels"] = {"value": True, "font": {"size": 9}}
                    ch.add_series(s)
                ch.set_title({"name": spec.get("title") or hdr[series_cols[0]],
                              "name_font": {"name": "Microsoft JhengHei", "size": 13, "bold": True}})
                if ctype not in ("pie", "doughnut"):
                    if spec.get("x_title"):
                        ch.set_x_axis({"name": spec["x_title"], "name_font": {"size": 10}})
                    if spec.get("y_title"):
                        ch.set_y_axis({"name": spec["y_title"], "name_font": {"size": 10},
                                       "major_gridlines": {"visible": True, "line": {"color": "#E5E8EB"}}})
                    else:
                        ch.set_y_axis({"major_gridlines": {"visible": True, "line": {"color": "#E5E8EB"}}})
                ch.set_legend({"position": "right" if ctype in ("pie", "doughnut") else "bottom",
                               "none": ctype not in ("pie", "doughnut") and len(series_cols) == 1})
                ch.set_chartarea({"border": {"none": True}})
                ch.set_size({"width": 620, "height": 360})
                # 預設放在表格右邊；表格很寬或指定 below 時放下面
                if spec.get("position") == "below" or t["ncols"] > 7:
                    anchor_row, anchor_col = row, 0
                    row += 20
                else:
                    anchor_row, anchor_col = t["top"] + chart_slot * 19, t["ncols"] + 1
                    chart_slot += 1
                ws.insert_chart(anchor_row, anchor_col, ch, {"x_offset": 10, "y_offset": 4})
                n_charts += 1
        all_pending.extend((ws, grid, r_, c_, fx, f_) for (r_, c_, fx, f_) in pending)
        if first_top is not None:
            sheet_tops[name.upper()] = first_top
        for ci, w in widths.items():
            ws.set_column(ci, ci, w)
        summary[name] = row
    # 公式最後寫（所有工作表都填好後）：先算出快取值，跨工作表引用、公式互相引用時多算幾輪，
    # 其他程式（或不重算的檢視器）讀檔也看得到正確結果
    # 每個表格先推 AI 寫的列號差（見 table_offset），同表格的公式都照這個差換算；
    # 跨工作表引用用對方工作表第一個表格推出的差
    by_table: Dict[Any, List[Tuple[str, int]]] = {}
    for (_w, _g, _r, _c, (fx, top_, n_, own_, tid), _f) in all_pending:
        by_table.setdefault(tid, []).append((fx, own_))
    t_off = {tid: table_offset(fs, tid[1]) for tid, fs in by_table.items()}
    sheet_fixed: Dict[str, int] = {}
    for key, ft in sheet_tops.items():
        k = t_off.get((key, ft[0]))
        if k is not None:
            sheet_fixed[key] = k
    # 工作表名稱寫錯（例如寫 '成績單' 但實際叫「工作表1」，標題才是「期中考成績單」）：
    # 能唯一對應到某張工作表（名稱或標題包含它）就自動改正，對應不到就警告並列出實際名稱
    sheet_titles = {k: (t or "") for k, t in sheet_title_of.items()}
    bad_sheets: Dict[str, Optional[str]] = {}

    def _fix_sheet(fx: str) -> str:
        def one(m):
            sh = m.group("sheet")
            if not sh:
                return m.group(0)
            raw = sh[:-1]
            nm = raw[1:-1].replace("''", "'") if raw.startswith("'") and raw.endswith("'") else raw
            if nm.upper() in books:
                return m.group(0)
            if nm not in bad_sheets:
                key = nm.upper()
                cands = [k for k in books if key in k or k in key or key in sheet_titles.get(k, "").upper()]
                bad_sheets[nm] = cands[0] if len(cands) == 1 else None
            real = bad_sheets[nm]
            if not real:
                return m.group(0)
            return _qs(real_name_of[real]) + "!" + m.group(0)[len(sh):]
        parts = re.split(r'("[^"]*")', fx)
        return "".join(p if p.startswith('"') else _ANYREF.sub(one, p) for p in parts)
    shifted = []
    ai_view: Dict[Tuple[int, int, int], Tuple[str, int]] = {}   # 提醒裡要用 AI 自己寫的公式和位置（表頭＝第 1 列），不然它對不上

    def _at(g, r_, c_, fx_actual):
        fx0, own0 = ai_view.get((id(g), r_, c_), (fx_actual, r_ + 1))
        return f"{_col(c_)}{own0} 的 {fx0}"
    for (w, g, r_, c_, (fx, top_, n_, own_, tid), f_) in all_pending:
        # 模型把 JSON 的跳脫字元也寫進公式（COUNTIF(B2:B9, \">=60\")）：Excel 會打不開整個檔案
        if '\\"' in fx and fx.count('"') == fx.count('\\"'):
            fx = fx.replace('\\"', '"')
        fx = _fix_sheet(fx)
        ai_view[(id(g), r_, c_)] = (fx, own_)
        fixed = dict(sheet_fixed)
        fixed.pop(tid[0], None)
        if t_off.get(tid) is not None:
            fixed[None] = t_off[tid]
        shifted.append((w, g, r_, c_, shift_refs(fx, top_, sheet_tops, n_, own_, fixed), f_))
    all_pending = shifted
    for nm, real in bad_sheets.items():
        if real:
            warnings.append(f"公式裡的工作表「{nm}」不存在，已自動改成「{real_name_of[real]}」（請確認是對的）")
        else:
            warnings.append(f"公式引用了不存在的工作表「{nm}」，Excel 會顯示 #REF!。實際的工作表有："
                            + "、".join(f"「{v}」" for v in real_name_of.values())
                            + "（用「## 名稱」為工作表命名）；改好後用 overwrite=true 重寫。")
    # 循環參照：公式的範圍包含自己這一格（常見：統計頁 =AVERAGE(B2:B9) 忘了寫資料所在的工作表名稱）
    circular = [f"「{real_name_of.get(sheet_of_g, sheet_of_g)}」{_at(g, r_, c_, fx)}"
                for (_w, g, r_, c_, fx, _f) in all_pending
                for sheet_of_g in [next((k for k, v in books.items() if v is g), "")]
                if _refs_cell(fx, r_, c_)]
    if circular:
        warnings.append(f"有 {len(circular)} 個公式引用到自己（循環參照，Excel 打開會跳警告、結果是 0）："
                        + "、".join(circular[:4]) + "。資料在別張工作表時要寫 '工作表名稱'!B2:B9；改好後用 overwrite=true 重寫。")
    # 先把所有公式格標成「還沒算」，引用到它的公式會等它算好；反覆算到沒有新結果（公式互相引用的鏈）
    from . import formula_engine as fe
    for (_ws, g, r_, c_, _fx, _f) in all_pending:
        g[(r_, c_)] = fe.UNKNOWN
    for _ in range(12):
        changed = False
        for (_ws, g, r_, c_, fx, _f) in all_pending:
            if g.get((r_, c_)) is not fe.UNKNOWN:
                continue
            v = fe.evaluate(fx, g, books)
            if v is fe.UNKNOWN:
                old = eval_formula(fx, {k: x for k, x in g.items() if isinstance(x, (int, float))}, None) \
                    if "!" not in fx else None
                v = old if old is not None else fe.UNKNOWN
            if v is not fe.UNKNOWN:
                g[(r_, c_)] = v
                changed = True
        if not changed:
            break
    formula_errors: List[str] = []
    unknown_funcs: set = set()
    sheet_name_of = {id(g): k for k, g in books.items()}
    for (_ws, g, r_, c_, fx, _f) in all_pending:
        v = g.get((r_, c_))
        if isinstance(v, fe.Err) and len(formula_errors) < 6:
            formula_errors.append(f"工作表「{real_name_of.get(sheet_name_of.get(id(g), ''), '')}」{_at(g, r_, c_, fx)} 算出 {v}")
        if v is fe.UNKNOWN:
            unknown_funcs.update(fe.unsupported_functions(fx))
    for msg in formula_errors:
        warnings.append(msg + "，請檢查參照範圍／查詢值或用 IFERROR 處理後重寫")
    # 函數都支援卻還是算不出來：幾乎都是公式引用到自己（循環參照），常見於查詢區放在別張工作表卻沒寫工作表名稱
    stuck = []
    for (_ws, g, r_, c_, fx, _f) in all_pending:
        if g.get((r_, c_)) is fe.UNKNOWN and not fe.unsupported_functions(fx) and len(stuck) < 4 \
                and not _refs_cell(fx, r_, c_) and not any(f"{nm}!" in fx or f"{nm}'!" in fx for nm in bad_sheets):
            stuck.append(f"「{real_name_of.get(sheet_name_of.get(id(g), ''), '')}」{_at(g, r_, c_, fx)}")
    if stuck:
        warnings.append("有公式算不出來，Excel 打開會顯示錯誤或 0：" + "、".join(stuck)
                        + "。通常是循環參照（公式引用到自己或互相引用），或資料在別張工作表卻沒寫 '工作表名稱'!A2:H9；"
                          "改好後用 overwrite=true 重寫。")
    unknown = 0
    fmt_key = {id(v): k for k, v in cell_fmt.items()}
    for (ws_, g, r_, c_, fx, f_) in all_pending:
        v = g.get((r_, c_))
        key = fmt_key.get(id(f_))
        if key and key[0] == "int":
            # 整數格式的欄位，公式算出小數（平均 66.5）不能顯示成 67；算不出值時，會有小數的公式也改用兩位小數
            if (isinstance(v, float) and not v.is_integer()) or (v is None and _DECIMAL_FX.search(fx)):
                f_ = fmt("num", key[1], key[2])
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        if v is fe.UNKNOWN or v is None:
            unknown += 1
            v = ""                         # 空的快取值：Excel／其他軟體打開會自己重算（不留錯誤的 0）
        elif isinstance(v, fe.Err):
            v = str(v)
        elif not isinstance(v, (int, float, str, bool)):
            v = ""
        ws_.write_formula(r_, c_, fx, f_, v)
    # 常見錯誤：引用別張工作表卻漏寫工作表名稱（=B8）→ 指到自己這張的空白格、值是 0
    empty_refs: Dict[str, List[str]] = {}
    sheet_of = {id(g): k for k, g in books.items()}
    for (_w, g, r_, c_, fx, _f) in all_pending:
        key = sheet_of.get(id(g), "")
        occ = occ_by_sheet.get(key, set())
        cells: List[Tuple[int, int]] = []
        for p in re.split(r'("[^"]*")', fx):
            if p.startswith('"'):
                continue
            for m in _ANYREF.finditer(p):
                if m.group("sheet"):
                    continue
                ra, ca = int(m.group("r1")) - 1, _col_idx(m.group("c1").upper())
                rb, cb = (int(m.group("r2")) - 1, _col_idx(m.group("c2").upper())) if m.group("c2") else (ra, ca)
                for rr in range(min(ra, rb), min(max(ra, rb), min(ra, rb) + 200) + 1):
                    for cc in range(min(ca, cb), max(ca, cb) + 1):
                        cells.append((rr, cc))
        if cells and not any(c in occ for c in cells):
            empty_refs.setdefault(key, []).append(_at(g, r_, c_, fx).replace(" 的 ", "（", 1) + "）")
    real_names = {k.upper(): k for k in summary}
    for key, lst in empty_refs.items():
        occ = occ_by_sheet.get(key) or set()
        where = ""
        if occ:
            r0, r1 = min(r for r, _ in occ), max(r for r, _ in occ)
            c0, c1 = min(c for _, c in occ), max(c for _, c in occ)
            top0 = (sheet_tops.get(key) or (0, 0))[0]
            where = f"這張工作表的表格是 {_col(c0)}{r0 - top0 + 1}:{_col(c1)}{r1 - top0 + 1}（表頭＝第 1 列）；"
        warnings.append(f"工作表「{real_names.get(key, key)}」有 {len(lst)} 個公式指到這張工作表的空白格（結果會是 0 或 #N/A）："
                        f"{'、'.join(lst[:3])}。{where}要引用別張工作表請寫 '工作表名稱'!B8；改好後用 overwrite=true 重寫。")
    for (sh_name, title, g, r0, r1, cols) in chart_checks:
        vals = [g.get((rr, cc)) for rr in range(r0, r1 + 1) for cc in cols]
        nums = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if any(v is fe.UNKNOWN for v in vals):
            continue                       # 有算不出來的公式（Excel 會自己算），不能斷定是空圖
        if not nums or all(v == 0 for v in nums):
            warnings.append(f"工作表「{sh_name}」的圖表「{title}」數據全是 0 或空白，畫出來會是空的；"
                            "請檢查公式（跨工作表要寫 '工作表名稱'!儲存格）後用 overwrite=true 重寫。")
    calc_note = (f"有 {unknown} 個公式沒有預先算出結果，Excel 打開時會自己算（不用重寫）。" if unknown else "")
    wb.close()
    return {"ok": True, "path": path, "format": "xlsx", "sheets": list(summary), "charts": n_charts,
            "formulas": n_formulas, "warnings": warnings,
            "note": ("活頁簿已產生；圖表引用儲存格範圍，在 Excel 改數字圖表會跟著變。"
                     + ("公式會在 Excel 打開時自動計算。" if n_formulas else "") + calc_note
                     + ("有提醒時請依提醒修正後用 overwrite=true 重寫。" if warnings else ""))}
