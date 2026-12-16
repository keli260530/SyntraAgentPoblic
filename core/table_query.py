# -*- coding: utf-8 -*-
"""
table_query.py — 像人用 Excel 的「篩選＋SUM／COUNT」一樣查表格（只讀）

query_table：對 .xlsx/.xlsm/.csv/.tsv 做篩選、排序、計數、加總、平均、最大最小、分組統計。
計算由程式做（不靠模型心算、不會漏看最後幾列），回傳符合的列數、統計結果與前幾列資料。
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "query_table",
     "description": ("對 Excel（.xlsx/.xlsm）或 CSV/TSV 表格做篩選、排序與統計（只讀），像在 Excel 用篩選再 SUM／COUNT："
                     "例如「客戶是光華的訂單有幾筆、金額合計」「3 月金額最高的一筆」「各客戶的總金額」。"
                     "計算由程式完成並回報符合的列數，比自己讀完整張表再心算可靠。先不帶條件呼叫一次可看欄位名稱與前幾列。"),
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "表格檔完整路徑"},
         "sheet": {"type": "string", "description": "工作表名稱（Excel；省略用第一張）"},
         "filters": {"type": "array", "description": "篩選條件，全部都要符合",
                     "items": {"type": "object", "properties": {
                         "column": {"type": "string", "description": "欄位名稱（第一列標題）或欄位字母如 C"},
                         "op": {"type": "string", "enum": ["=", "!=", ">", ">=", "<", "<=", "contains", "not_contains",
                                                           "startswith", "between", "in", "empty", "not_empty"]},
                         "value": {"description": "比較值；between 給 [下限, 上限]（含），in 給清單；日期用 YYYY-MM-DD"}},
                         "required": ["column", "op"]}},
         "group_by": {"type": "string", "description": "分組欄位（例如 客戶），每組各算一次統計"},
         "aggregates": {"type": "array", "description": "要算的統計，例如 [{\"column\":\"金額\",\"func\":\"sum\"}]；count 可不給 column",
                        "items": {"type": "object", "properties": {
                            "column": {"type": "string"},
                            "func": {"type": "string", "enum": ["count", "sum", "avg", "min", "max", "distinct"]}},
                            "required": ["func"]}},
         "sort_by": {"type": "string", "description": "排序欄位"},
         "descending": {"type": "boolean", "description": "由大到小，預設 true"},
         "limit": {"type": "integer", "description": "列出幾列資料，預設 20"},
         "columns": {"type": "array", "items": {"type": "string"}, "description": "只顯示這些欄位"}},
         "required": ["path"]}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}


# ---------------------------------------------------------------- 讀表
def _read(path: Path, sheet: Optional[str]) -> Tuple[str, List[List[str]], List[str]]:
    ext = path.suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        from core.doc_extract import xlsx_sheets
        sheets = xlsx_sheets(path, max_rows=200_000, max_cols=200)
        if not sheets:
            raise ValueError("讀不到任何工作表")
        names = list(sheets)
        if sheet:
            match = next((n for n in names if n == sheet), None) or \
                next((n for n in names if sheet.lower() in n.lower()), None)
            if match is None:
                raise ValueError(f"找不到工作表「{sheet}」，可用的有：{'、'.join(names)}")
            return match, sheets[match], names
        first = next((n for n in names if sheets[n]), names[0])
        return first, sheets[first], names
    if ext in (".csv", ".tsv", ".txt"):
        raw = path.read_bytes()
        text = None
        for enc in ("utf-8-sig", "cp950", "utf-16", "latin-1"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        text = text or ""
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",\t;|")
        except csv.Error:
            dialect = csv.excel_tab if ext == ".tsv" else csv.excel
        rows = [r for r in csv.reader(io.StringIO(text), dialect)]
        return path.name, rows, [path.name]
    raise ValueError("只支援 .xlsx、.xlsm、.csv、.tsv")


def _col_letter_index(s: str) -> Optional[int]:
    if not re.fullmatch(r"[A-Za-z]{1,3}", s or ""):
        return None
    n = 0
    for ch in s.upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _resolve_col(header: List[str], name: str) -> int:
    name = str(name or "").strip()
    for i, h in enumerate(header):
        if h.strip() == name:
            return i
    # 欄位字母（A、C、AB）優先於「名稱包含」：不然 "C" 會先對到 "Price"
    idx = _col_letter_index(name)
    if idx is not None and idx < len(header):
        return idx
    for i, h in enumerate(header):
        if name and name.lower() in h.strip().lower():
            return i
    raise ValueError(f"找不到欄位「{name}」，欄位有：{'、'.join(h or f'(第{i + 1}欄)' for i, h in enumerate(header))}")


_NUM_RE = re.compile(r"^[\s$€£¥NT＄]*[-+]?[\d,，]*\.?\d+\s*%?\s*(元|円)?$")


def _num(v: Any) -> Optional[float]:
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v or "").strip()
    if not s or not _NUM_RE.match(s):
        return None
    s2 = re.sub(r"[^\d.\-+]", "", s)
    try:
        f = float(s2)
    except ValueError:
        return None
    return f / 100 if s.endswith("%") else f


def _date(v: Any) -> Optional[_dt.date]:
    s = str(v or "").strip()
    m = re.match(r"^(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", s)
    if m:
        try:
            return _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    if re.fullmatch(r"\d{5}(\.\d+)?", s):   # Excel 序號日期
        try:
            n = float(s)
            if 20000 < n < 80000:
                return _dt.date(1899, 12, 30) + _dt.timedelta(days=int(n))
        except ValueError:
            return None
    return None


def _cmp_key(v: Any):
    # 純數字先當數字排：45000 這種值也可能是 Excel 日期序號，但當日期換算後會跟其他數字比錯大小
    n = _num(v)
    if n is not None:
        return (1, n)
    d = _date(v)
    if d is not None:
        return (1, d.toordinal())
    return (2, str(v or "").lower())


def _match(cell: str, op: str, value: Any) -> bool:
    op = (op or "=").strip()
    c = str(cell or "").strip()
    if op == "empty":
        return c == ""
    if op == "not_empty":
        return c != ""
    if op in ("contains", "not_contains"):
        hit = str(value).lower() in c.lower()
        return hit if op == "contains" else not hit
    if op == "startswith":
        return c.lower().startswith(str(value).lower())
    if op == "in":
        vals = value if isinstance(value, (list, tuple)) else re.split(r"[,，、]", str(value))
        return c.lower() in {str(x).strip().lower() for x in vals}
    if op == "between":
        lo, hi = (list(value) + [None, None])[:2] if isinstance(value, (list, tuple)) else (None, None)
        if lo is None or hi is None:
            return False
        return _match(c, ">=", lo) and _match(c, "<=", hi)
    # 比較：日期 > 數字 > 文字（同類才比）
    cd, vd = _date(c), _date(value)
    if cd is not None and vd is not None:
        a, b = cd, vd
    else:
        # 只給年月（例如 2026-03）時，= 代表那個月
        if cd is not None and op in ("=", "!=") and re.fullmatch(r"\d{4}[-/.]\d{1,2}", str(value).strip()):
            y, m = re.split(r"[-/.]", str(value).strip())
            same = (cd.year, cd.month) == (int(y), int(m))
            return same if op == "=" else not same
        cn, vn = _num(c), _num(value)
        if cn is not None and vn is not None:
            a, b = cn, vn
        else:
            a, b = c.lower(), str(value).strip().lower()
    return {"=": a == b, "!=": a != b, ">": a > b, ">=": a >= b, "<": a < b, "<=": a <= b}.get(op, False)


def _fmt(n: Optional[float]) -> str:
    if n is None:
        return "—"
    return f"{int(n):,}" if float(n).is_integer() else f"{n:,.4f}".rstrip("0").rstrip(".")


def _agg(rows: Sequence[List[str]], header: List[str], aggs: Sequence[Dict[str, Any]]) -> List[str]:
    out = []
    for a in aggs:
        func = str(a.get("func") or "count").lower()
        col = a.get("column")
        if func == "count" and not col:
            out.append(f"筆數={len(rows)}")
            continue
        i = _resolve_col(header, col)
        vals = [r[i] if i < len(r) else "" for r in rows]
        if func == "count":
            out.append(f"{header[i]} 非空筆數={sum(1 for v in vals if str(v).strip())}")
        elif func == "distinct":
            uniq = sorted({str(v).strip() for v in vals if str(v).strip()})
            out.append(f"{header[i]} 不重複值 {len(uniq)} 個：" + "、".join(uniq[:30]) + ("…" if len(uniq) > 30 else ""))
        else:
            nums = [n for n in (_num(v) for v in vals) if n is not None]
            skipped = len([v for v in vals if str(v).strip()]) - len(nums)
            if not nums:
                out.append(f"{header[i]} {func}=（沒有數字）")
                continue
            val = {"sum": sum(nums), "avg": sum(nums) / len(nums), "min": min(nums), "max": max(nums)}[func]
            name = {"sum": "合計", "avg": "平均", "min": "最小", "max": "最大"}[func]
            out.append(f"{header[i]} {name}={_fmt(val)}" + (f"（{skipped} 格不是數字未計入）" if skipped else ""))
    return out


def query_table(path: str, sheet: Optional[str] = None, filters: Optional[List[Dict[str, Any]]] = None,
                group_by: Optional[str] = None, aggregates: Optional[List[Dict[str, Any]]] = None,
                sort_by: Optional[str] = None, descending: bool = True, limit: Optional[int] = 20,
                columns: Optional[List[str]] = None) -> str:
    from core.runtime_paths import expand_path
    p = Path(expand_path(str(path or "").strip().strip('"')))
    if not p.is_file():
        return f"❌ 找不到檔案：{p}"
    try:
        sheet_name, rows, all_sheets = _read(p, sheet)
    except Exception as e:  # noqa: BLE001
        return f"❌ 讀取表格失敗：{e}"
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    if not rows:
        return f"工作表「{sheet_name}」是空的。"
    width = max(len(r) for r in rows)
    header = [str(h).strip() or f"第{i + 1}欄" for i, h in enumerate(rows[0] + [""] * (width - len(rows[0])))]
    data = [r + [""] * (width - len(r)) for r in rows[1:]]
    try:
        cond = []
        for f in filters or []:
            cond.append((_resolve_col(header, f.get("column")), str(f.get("op") or "="), f.get("value")))
        hit = [r for r in data if all(_match(r[i], op, v) for i, op, v in cond)]
        if sort_by:
            si = _resolve_col(header, sort_by)
            hit.sort(key=lambda r: _cmp_key(r[si]), reverse=bool(descending))
        show_idx = [_resolve_col(header, c) for c in columns] if columns else list(range(width))
    except ValueError as e:
        return f"❌ {e}"
    lines = [f"檔案：{p.name}　工作表：{sheet_name}" + (f"（共 {len(all_sheets)} 張：{'、'.join(all_sheets)}）" if len(all_sheets) > 1 else ""),
             f"欄位：{'、'.join(header)}",
             f"資料共 {len(data)} 列；符合條件 {len(hit)} 列。"]
    aggs = list(aggregates or [])
    if group_by:
        try:
            gi = _resolve_col(header, group_by)
        except ValueError as e:
            return f"❌ {e}"
        groups: Dict[str, List[List[str]]] = {}
        for r in hit:
            groups.setdefault(str(r[gi]).strip() or "（空白）", []).append(r)
        lines.append(f"依「{header[gi]}」分成 {len(groups)} 組：")
        for g, rs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            lines.append(f"- {g}：" + "，".join(_agg(rs, header, aggs or [{"func": "count"}])))
    elif aggs:
        lines.append("統計：" + "，".join(_agg(hit, header, aggs)))
    limit = 20 if limit is None else max(0, min(int(limit), 200))
    if limit and hit:
        lines.append(f"前 {min(limit, len(hit))} 列：")
        lines.append(" | ".join(header[i] for i in show_idx))
        for r in hit[:limit]:
            lines.append(" | ".join(str(r[i]) for i in show_idx))
        if len(hit) > limit:
            lines.append(f"…還有 {len(hit) - limit} 列沒列出（統計已包含全部）")
    return "\n".join(lines)


def run_tool(name: str, args: Dict[str, Any]) -> str:
    a = args or {}
    if name == "query_table":
        return query_table(a.get("path", ""), a.get("sheet"), a.get("filters"), a.get("group_by"),
                           a.get("aggregates"), a.get("sort_by"), bool(a.get("descending", True)),
                           a.get("limit"), a.get("columns"))
    return f"❌ 未知的工具：{name}"
