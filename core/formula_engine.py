# -*- coding: utf-8 -*-
"""
小型 Excel 公式計算引擎（純 Python、無外部套件）。

用途：產生 .xlsx 時先把公式算好存進檔案（快取值），讓
- 手機／預覽／Google 試算表／LibreOffice 打開就看到正確數字（不只 Excel）；
- AI 之後讀回檔案驗證時讀得到真正的結果；
- 公式算出 #N/A、#DIV/0!、#VALUE! 時立刻告訴 AI 去修（不用等使用者打開才發現）。

支援：+ - * / ^ & % 比較運算、字串、TRUE/FALSE、儲存格／範圍／整欄（A:A）／跨工作表（'表'!A1:B5）、
約 110 個常用函數（數學、統計、條件加總、邏輯、查詢 VLOOKUP/XLOOKUP/INDEX/MATCH、文字、日期、財務）。
算不出來（不支援的函數、會溢出成陣列的 FILTER/UNIQUE…）回傳 UNKNOWN，Excel 打開時仍會自己算。
"""
from __future__ import annotations

import datetime as _dt
import math
import re
import statistics
from typing import Any, Callable, Dict, List, Optional, Tuple


class Err(str):
    """Excel 錯誤值（#N/A、#DIV/0! …）。"""


class _Unknown:
    def __repr__(self):
        return "UNKNOWN"


UNKNOWN = _Unknown()
NA, DIV0, VALUE, REF, NAME, NUM = Err("#N/A"), Err("#DIV/0!"), Err("#VALUE!"), Err("#REF!"), Err("#NAME?"), Err("#NUM!")


class _Stop(Exception):
    """算不出來：整個公式回傳 UNKNOWN。"""


class Rng:
    """範圍：二維清單。"""
    __slots__ = ("rows",)

    def __init__(self, rows: List[List[Any]]):
        self.rows = rows

    def flat(self) -> List[Any]:
        return [v for r in self.rows for v in r]

    @property
    def h(self) -> int:
        return len(self.rows)

    @property
    def w(self) -> int:
        return len(self.rows[0]) if self.rows else 0


EPOCH = _dt.datetime(1899, 12, 30)


def to_serial(d) -> float:
    if isinstance(d, _dt.datetime):
        return (d - EPOCH).total_seconds() / 86400
    if isinstance(d, _dt.date):
        return float((d - EPOCH.date()).days)
    return float(d)


def from_serial(x: float) -> _dt.datetime:
    return EPOCH + _dt.timedelta(days=float(x))


# ---------------------------------------------------------------- 詞法
_TOKEN = re.compile(r"""
 (?P<ws>\s+)
|(?P<str>"(?:[^"]|"")*")
|(?P<err>\#(?:N/A|DIV/0!|VALUE!|REF!|NAME\?|NUM!|NULL!))
|(?P<xref>(?:'(?:[^']|'')+'|[A-Za-z_一-鿿][\w一-鿿.]*)!\$?[A-Za-z]{1,3}\$?\d+(?::\$?[A-Za-z]{1,3}\$?\d+)?)
|(?P<xcol>(?:'(?:[^']|'')+'|[A-Za-z_一-鿿][\w一-鿿.]*)!\$?[A-Za-z]{1,3}:\$?[A-Za-z]{1,3})
|(?P<func>[A-Za-z_][A-Za-z0-9_.]*(?=\())
|(?P<ref>\$?[A-Za-z]{1,3}\$?\d+(?::\$?[A-Za-z]{1,3}\$?\d+)?(?![\w(]))
|(?P<col>\$?[A-Za-z]{1,3}:\$?[A-Za-z]{1,3}(?![\w(]))
|(?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|\.\d+)
|(?P<bool>TRUE|FALSE|true|false)(?![\w(])
|(?P<op><>|<=|>=|[-+*/^&=<>%(),;{}:])
""", re.X)


def tokenize(s: str) -> List[Tuple[str, str]]:
    out, pos = [], 0
    while pos < len(s):
        m = _TOKEN.match(s, pos)
        if not m:
            raise _Stop(f"看不懂：{s[pos:pos + 10]}")
        pos = m.end()
        kind = m.lastgroup
        if kind == "ws":
            continue
        out.append((kind, m.group()))
    return out


def _col_idx(letters: str) -> int:
    n = 0
    for ch in letters.upper().replace("$", ""):
        n = n * 26 + ord(ch) - 64
    return n - 1


def _split_ref(ref: str) -> Tuple[int, int]:
    m = re.match(r"\$?([A-Za-z]{1,3})\$?(\d+)$", ref)
    return int(m.group(2)) - 1, _col_idx(m.group(1))


# ---------------------------------------------------------------- 語法（遞迴下降，產生巢狀 tuple）
class _Parser:
    def __init__(self, toks):
        self.t, self.i = toks, 0

    def peek(self, k=0):
        j = self.i + k
        return self.t[j] if j < len(self.t) else ("end", "")

    def take(self, val=None):
        tok = self.peek()
        if val is not None and tok[1] != val:
            raise _Stop(f"缺少 {val}")
        self.i += 1
        return tok

    def parse(self):
        node = self.compare()
        if self.peek()[0] != "end":
            raise _Stop("多餘的內容")
        return node

    def compare(self):
        node = self.concat()
        while self.peek()[1] in ("=", "<>", "<", ">", "<=", ">="):
            op = self.take()[1]
            node = ("bin", op, node, self.concat())
        return node

    def concat(self):
        node = self.add()
        while self.peek()[1] == "&":
            self.take()
            node = ("bin", "&", node, self.add())
        return node

    def add(self):
        node = self.mul()
        while self.peek()[1] in ("+", "-"):
            op = self.take()[1]
            node = ("bin", op, node, self.mul())
        return node

    def mul(self):
        node = self.power()
        while self.peek()[1] in ("*", "/"):
            op = self.take()[1]
            node = ("bin", op, node, self.power())
        return node

    def power(self):
        node = self.unary()
        while self.peek()[1] == "^":
            self.take()
            node = ("bin", "^", node, self.unary())
        return node

    def unary(self):
        if self.peek()[1] in ("-", "+"):
            op = self.take()[1]
            node = self.unary()
            return ("neg", node) if op == "-" else node
        return self.postfix()

    def postfix(self):
        node = self.atom()
        while self.peek()[1] == "%":
            self.take()
            node = ("bin", "/", node, ("lit", 100.0))
        return node

    def atom(self):
        kind, val = self.take()
        if kind == "num":
            return ("lit", float(val))
        if kind == "str":
            return ("lit", val[1:-1].replace('""', '"'))
        if kind == "bool":
            return ("lit", val.upper() == "TRUE")
        if kind == "err":
            return ("lit", Err(val))
        if kind in ("ref", "col"):
            return (kind, None, val)
        if kind in ("xref", "xcol"):
            sheet, cell = val.rsplit("!", 1)
            if sheet.startswith("'"):
                sheet = sheet[1:-1].replace("''", "'")
            return ("ref" if kind == "xref" else "col", sheet, cell)
        if kind == "func":
            name = val.upper()
            if name.startswith("_XLFN."):
                name = name[6:]
            if name.startswith("_XLWS."):
                name = name[6:]
            self.take("(")
            args = []
            if self.peek()[1] != ")":
                while True:
                    if self.peek()[1] in (",", ";"):
                        args.append(("lit", None))          # 空參數：IF(A1,,1)
                    else:
                        args.append(self.compare())
                    if self.peek()[1] in (",", ";"):
                        self.take()
                        continue
                    break
            self.take(")")
            return ("fn", name, args)
        if val == "(":
            node = self.compare()
            self.take(")")
            return node
        if val == "{":
            rows, row = [], []
            while True:
                sign = -1.0 if self.peek()[1] == "-" and self.take() else 1.0
                k2, v2 = self.take()
                lit = float(v2) * sign if k2 == "num" else (v2[1:-1] if k2 == "str" else v2.upper() == "TRUE")
                row.append(lit)
                sep = self.take()[1]
                if sep == ",":
                    continue
                if sep == ";":
                    rows.append(row)
                    row = []
                    continue
                if sep == "}":
                    rows.append(row)
                    break
                raise _Stop("陣列常數格式錯誤")
            return ("arr", rows)
        raise _Stop(f"不支援的語法：{val}")


# ---------------------------------------------------------------- 求值
class Evaluator:
    def __init__(self, grid: Dict[Tuple[int, int], Any], books: Optional[Dict[str, Dict[Tuple[int, int], Any]]] = None,
                 today: Optional[_dt.date] = None):
        self.grid = grid
        self.books = {k.upper(): v for k, v in (books or {}).items()}
        self.today = today or _dt.date.today()

    # ---- 取值
    def _sheet(self, name: Optional[str]):
        if name is None:
            return self.grid
        g = self.books.get(name.upper())
        if g is None:
            raise _Stop(f"沒有工作表 {name}")
        return g

    def cell(self, g, r, c):
        v = g.get((r, c))
        if isinstance(v, (_dt.datetime, _dt.date)):
            return to_serial(v)
        if v is UNKNOWN:
            raise _Stop("引用到算不出來的格")
        return v

    def ref(self, sheet, text) -> Any:
        g = self._sheet(sheet)
        if ":" in text:
            a, b = text.split(":")
            r0, c0 = _split_ref(a)
            r1, c1 = _split_ref(b)
            r0, r1 = sorted((r0, r1))
            c0, c1 = sorted((c0, c1))
            if (r1 - r0 + 1) * (c1 - c0 + 1) > 200000:
                raise _Stop("範圍太大")
            return Rng([[self.cell(g, r, c) for c in range(c0, c1 + 1)] for r in range(r0, r1 + 1)])
        r, c = _split_ref(text)
        return self.cell(g, r, c)

    def colref(self, sheet, text) -> Rng:
        g = self._sheet(sheet)
        a, b = text.split(":")
        c0, c1 = sorted((_col_idx(a), _col_idx(b)))
        last = max([r for (r, c) in g if c0 <= c <= c1] or [0])
        return Rng([[self.cell(g, r, c) for c in range(c0, c1 + 1)] for r in range(0, last + 1)])

    def run(self, formula: str) -> Any:
        expr = formula.strip()
        if expr.startswith("="):
            expr = expr[1:]
        try:
            node = _Parser(tokenize(expr)).parse()
            v = self.ev(node)
            if isinstance(v, Rng):
                if v.h == 1 and v.w == 1:
                    v = v.rows[0][0]
                else:
                    return UNKNOWN          # 溢出陣列：交給 Excel
            if v is None:
                return 0.0
            return v
        except _Stop:
            return UNKNOWN
        except RecursionError:
            return UNKNOWN

    def ev(self, node) -> Any:
        k = node[0]
        if k == "lit":
            return node[1]
        if k == "ref":
            return self.ref(node[1], node[2])
        if k == "col":
            return self.colref(node[1], node[2])
        if k == "arr":
            return Rng([list(r) for r in node[1]])
        if k == "neg":
            v = self.num(self.scalar(self.ev(node[1])))
            return v if isinstance(v, Err) else -v
        if k == "bin":
            return self.binop(node[1], self.ev(node[2]), self.ev(node[3]))
        if k == "fn":
            name, args = node[1], node[2]
            if name in LAZY:
                return LAZY[name](self, args)
            fn = FUNCS.get(name)
            if fn is None:
                raise _Stop(f"不支援 {name}")
            vals = [self.ev(a) for a in args]
            return fn(self, *vals)
        raise _Stop("未知節點")

    # ---- 型別轉換
    @staticmethod
    def scalar(v):
        if isinstance(v, Rng):
            if v.h == 1 and v.w == 1:
                return v.rows[0][0]
            raise _Stop("範圍不能當單一值（需要隱含交集）")
        return v

    @staticmethod
    def num(v):
        if isinstance(v, Err):
            return v
        if v is None or v == "":
            return 0.0
        if isinstance(v, bool):
            return 1.0 if v else 0.0
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, str):
            s = v.strip().replace(",", "")
            try:
                return float(s[:-1]) / 100 if s.endswith("%") else float(s)
            except ValueError:
                return VALUE
        return VALUE

    @staticmethod
    def text(v):
        if v is None:
            return ""
        if isinstance(v, bool):
            return "TRUE" if v else "FALSE"
        if isinstance(v, float):
            return str(int(v)) if v.is_integer() else repr(round(v, 10)).rstrip("0").rstrip(".")
        return str(v)

    def truth(self, v):
        v = self.scalar(v)
        if isinstance(v, Err):
            return v
        if isinstance(v, str):
            if v.upper() in ("TRUE", "FALSE"):
                return v.upper() == "TRUE"
            return VALUE
        return bool(self.num(v))

    def binop(self, op, a, b):
        if isinstance(a, Rng) or isinstance(b, Rng):
            return self.array_op(op, a, b)
        if isinstance(a, Err):
            return a
        if isinstance(b, Err):
            return b
        if op == "&":
            return self.text(a) + self.text(b)
        if op in ("=", "<>", "<", ">", "<=", ">="):
            return _compare(op, a, b)
        x, y = self.num(a), self.num(b)
        if isinstance(x, Err):
            return x
        if isinstance(y, Err):
            return y
        if op == "+":
            return x + y
        if op == "-":
            return x - y
        if op == "*":
            return x * y
        if op == "/":
            return DIV0 if y == 0 else x / y
        if op == "^":
            try:
                return float(x ** y)
            except (OverflowError, ZeroDivisionError, ValueError):
                return NUM
        raise _Stop(op)

    def array_op(self, op, a, b):
        """SUMPRODUCT((A1:A5="x")*(B1:B5)) 這類陣列運算。"""
        ra = a if isinstance(a, Rng) else None
        rb = b if isinstance(b, Rng) else None
        h = max(ra.h if ra else 1, rb.h if rb else 1)
        w = max(ra.w if ra else 1, rb.w if rb else 1)
        if h * w > 100000:
            raise _Stop("陣列太大")

        def at(x, r, c):
            if isinstance(x, Rng):
                rr = r if x.h > 1 else 0
                cc = c if x.w > 1 else 0
                if rr >= x.h or cc >= x.w:
                    return NA
                return x.rows[rr][cc]
            return x
        return Rng([[self.binop(op, at(a, r, c), at(b, r, c)) for c in range(w)] for r in range(h)])


def _compare(op, a, b) -> bool:
    # Excel：數字 < 文字 < 邏輯值；文字比較不分大小寫；空白格視為 0 或 ""
    def rank(v):
        if isinstance(v, bool):
            return 2
        if isinstance(v, str):
            return 1
        return 0
    if a is None:
        a = "" if isinstance(b, str) else (False if isinstance(b, bool) else 0.0)
    if b is None:
        b = "" if isinstance(a, str) else (False if isinstance(a, bool) else 0.0)
    ra, rb = rank(a), rank(b)
    if ra != rb:
        x, y = ra, rb
    elif ra == 1:
        x, y = a.lower(), b.lower()
    else:
        x, y = float(a), float(b)
    return {"=": x == y, "<>": x != y, "<": x < y, ">": x > y, "<=": x <= y, ">=": x >= y}[op]


# ---------------------------------------------------------------- 函數
def _nums(ev: Evaluator, args, from_ref_only=True) -> List[float]:
    """SUM/AVERAGE 的取數規則：範圍裡只算數字；直接寫的參數會轉數字。"""
    out: List[float] = []
    for a in args:
        if isinstance(a, Rng):
            for v in a.flat():
                if isinstance(v, Err):
                    raise _ErrOut(v)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    out.append(float(v))
        elif isinstance(a, Err):
            raise _ErrOut(a)
        elif a is None:
            continue
        else:
            n = ev.num(a)
            if isinstance(n, Err):
                raise _ErrOut(n)
            out.append(n)
    return out


class _ErrOut(Exception):
    def __init__(self, err):
        self.err = err


def _wrap(fn):
    def inner(ev, *a):
        try:
            return fn(ev, *a)
        except _ErrOut as e:
            return e.err
        except (ZeroDivisionError,):
            return DIV0
        except (ValueError, OverflowError):
            return NUM
        except (IndexError, KeyError):
            return REF
        except TypeError:
            raise _Stop("參數個數不對")
    return inner


def _criteria(ev: Evaluator, crit) -> Callable[[Any], bool]:
    """COUNTIF 條件：">=80"、"<>是"、"王*"、數字、TRUE。"""
    crit = ev.scalar(crit)
    if isinstance(crit, (int, float)) and not isinstance(crit, bool):
        return lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) == float(crit)
    if isinstance(crit, bool):
        return lambda v: v is crit
    s = "" if crit is None else str(crit)
    m = re.match(r"^(<=|>=|<>|<|>|=)?(.*)$", s, re.S)
    op, rhs = m.group(1) or "=", m.group(2)
    try:
        num = float(rhs.replace(",", ""))
        is_num = rhs.strip() != ""
    except ValueError:
        num, is_num = None, False
    if is_num:
        def f(v):
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                if isinstance(v, str):
                    try:
                        vv = float(v)
                    except ValueError:
                        return op == "<>"
                else:
                    return op == "<>"
            else:
                vv = float(v)
            return _compare(op, vv, num)
        return f
    if op in ("=", "<>") and any(ch in rhs for ch in "*?"):
        pat = re.compile("^" + re.escape(rhs).replace(r"\*", ".*").replace(r"\?", ".").replace("~.*", r"\*") + "$",
                         re.I | re.S)
        return (lambda v: bool(pat.match(ev.text(v)))) if op == "=" else (lambda v: not pat.match(ev.text(v)))
    if op == "=" and rhs == "":
        return lambda v: v is None or v == ""
    if op == "<>" and rhs == "":
        return lambda v: not (v is None or v == "")
    if op == "=":
        return lambda v: ev.text(v).lower() == rhs.lower()
    if op == "<>":
        return lambda v: ev.text(v).lower() != rhs.lower()
    return lambda v: isinstance(v, str) and _compare(op, v, rhs)


def _pairs(ev, args):
    """SUMIFS 的 (範圍, 條件) 配對 → 每一格是否符合。"""
    if len(args) % 2:
        raise _Stop("條件參數要成對")
    masks = None
    for rng, crit in zip(args[0::2], args[1::2]):
        if not isinstance(rng, Rng):
            raise _Stop("條件範圍要是範圍")
        f = _criteria(ev, crit)
        m = [f(v) for v in rng.flat()]
        masks = m if masks is None else [x and y for x, y in zip(masks, m)]
    return masks or []


def _numeric_list(vals) -> List[float]:
    return [float(v) for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]


def _lookup_exact(ev, key, vals) -> int:
    key = ev.scalar(key)
    f = _criteria(ev, key) if isinstance(key, str) and any(c in key for c in "*?") else None
    for i, v in enumerate(vals):
        if f is not None:
            if f(v):
                return i
        elif _compare("=", v, key) if (isinstance(v, str) == isinstance(key, str)) else False:
            return i
    return -1


def _lookup_approx(key, vals, descending=False) -> int:
    best = -1
    for i, v in enumerate(vals):
        if v is None or isinstance(v, Err) or (isinstance(v, str) != isinstance(key, str)):
            continue
        if descending:
            if _compare(">=", v, key):
                best = i
            else:
                break
        else:
            if _compare("<=", v, key):
                best = i
            else:
                break
    return best


def _text_fmt(ev, value, fmt: str):
    fmt = str(fmt)
    v = ev.num(value) if not isinstance(value, str) or re.match(r"^[\d.,%-]+$", value or "") else value
    if isinstance(v, str):
        return v
    if isinstance(v, Err):
        return v
    lf = fmt.lower()
    if re.search(r"[ymd]", lf) and not re.search(r"[0#]", lf):
        d = from_serial(v)
        out = lf
        rep = [("yyyy", f"{d.year:04d}"), ("yy", f"{d.year % 100:02d}"), ("mm", f"{d.month:02d}"),
               ("m", str(d.month)), ("dd", f"{d.day:02d}"), ("d", str(d.day))]
        res, i = "", 0
        while i < len(out):
            for k, r in rep:
                if out.startswith(k, i):
                    res += r
                    i += len(k)
                    break
            else:
                res += fmt[i]
                i += 1
        return res
    pct = fmt.endswith("%")
    core = fmt.rstrip("%")
    dec = len(core.split(".")[1]) if "." in core else 0
    x = v * 100 if pct else v
    from decimal import ROUND_HALF_UP, Decimal
    x = float(Decimal(repr(x)).quantize(Decimal(1).scaleb(-dec), rounding=ROUND_HALF_UP))   # Excel 是四捨五入，不是銀行家捨入
    s = f"{x:,.{dec}f}" if "," in core else f"{x:.{dec}f}"
    prefix = re.match(r"^[^0#,.]*", core).group()
    return prefix.replace('"', "") + s + ("%" if pct else "")


def _f_round(mode):
    def f(ev, x, n=0.0):
        x, n = ev.num(x), int(ev.num(n))
        if isinstance(x, Err):
            return x
        m = 10 ** n
        if mode == "round":
            return math.floor(abs(x) * m + 0.5) / m * (1 if x >= 0 else -1)
        if mode == "up":
            return math.ceil(abs(x) * m - 1e-12) / m * (1 if x >= 0 else -1)
        return math.floor(abs(x) * m + 1e-12) / m * (1 if x >= 0 else -1)
    return f


def _irr(cfs, guess=0.1):
    r = guess
    for _ in range(100):
        npv = sum(c / (1 + r) ** i for i, c in enumerate(cfs))
        d = sum(-i * c / (1 + r) ** (i + 1) for i, c in enumerate(cfs))
        if d == 0:
            break
        nr = r - npv / d
        if abs(nr - r) < 1e-10:
            return nr
        r = nr
    return r


def _pmt(rate, nper, pv, fv=0.0, typ=0.0):
    if rate == 0:
        return -(pv + fv) / nper
    f = (1 + rate) ** nper
    return -(rate * (pv * f + fv)) / ((1 + rate * typ) * (f - 1))


def _fv(rate, nper, pmt, pv=0.0, typ=0.0):
    if rate == 0:
        return -(pv + pmt * nper)
    f = (1 + rate) ** nper
    return -(pv * f + pmt * (1 + rate * typ) * (f - 1) / rate)


def _pv(rate, nper, pmt, fv=0.0, typ=0.0):
    if rate == 0:
        return -(fv + pmt * nper)
    f = (1 + rate) ** nper
    return -(fv + pmt * (1 + rate * typ) * (f - 1) / rate) / f


def _rate(nper, pmt, pv, fv=0.0, typ=0.0, guess=0.1):
    r = guess
    for _ in range(200):
        f = _fv(r, nper, pmt, pv, typ) - fv
        d = (_fv(r + 1e-7, nper, pmt, pv, typ) - _fv(r - 1e-7, nper, pmt, pv, typ)) / 2e-7
        if d == 0:
            break
        nr = r - (f + 0) / d if fv == 0 else r - (_fv(r, nper, pmt, pv, typ) - fv) / d
        if abs(nr - r) < 1e-12:
            return nr
        r = nr
    return r


def _nper(rate, pmt, pv, fv=0.0, typ=0.0):
    if rate == 0:
        return -(pv + fv) / pmt
    a = pmt * (1 + rate * typ) / rate
    return math.log((a - fv) / (a + pv)) / math.log(1 + rate)


def _ipmt(rate, per, nper, pv, fv=0.0, typ=0.0):
    pmt = _pmt(rate, nper, pv, fv, typ)
    bal = _fv(rate, per - 1, pmt, pv, typ)
    ip = bal * rate
    if typ == 1 and per == 1:
        return 0.0
    return ip if typ == 0 else ip / (1 + rate)


def _edate(d: _dt.date, months: int) -> _dt.date:
    y, m = divmod(d.month - 1 + months, 12)
    y += d.year
    m += 1
    last = [31, 29 if (y % 4 == 0 and (y % 100 or y % 400 == 0)) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return _dt.date(y, m, min(d.day, last))


def _date_of(ev, v) -> _dt.date:
    if isinstance(v, str):
        m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", v.strip())
        if m:
            return _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        raise _ErrOut(VALUE)
    n = ev.num(v)
    if isinstance(n, Err):
        raise _ErrOut(n)
    return from_serial(n).date()


def _ser(d: _dt.date) -> float:
    return to_serial(d)


def _args_flat(args) -> List[Any]:
    out = []
    for a in args:
        out.extend(a.flat() if isinstance(a, Rng) else [a])
    return out


def _f_index(ev, rng, r=None, c=None):
    if not isinstance(rng, Rng):
        rng = Rng([[rng]])
    r = int(ev.num(r)) if r is not None else 0
    c = int(ev.num(c)) if c is not None else 0
    if rng.h == 1 and c == 0 and r > 0 and rng.w > 1:
        r, c = 1, r
    if r == 0 and c == 0:
        return rng
    if r == 0:
        return Rng([[row[c - 1]] for row in rng.rows])
    if c == 0:
        if rng.w == 1:
            return rng.rows[r - 1][0]
        return Rng([rng.rows[r - 1]])
    if r > rng.h or c > rng.w or r < 1 or c < 1:
        return REF
    return rng.rows[r - 1][c - 1]


def _f_match(ev, key, rng, mode=1.0):
    vals = rng.flat() if isinstance(rng, Rng) else [rng]
    mode = int(ev.num(mode)) if mode is not None else 1
    key = ev.scalar(key)
    if mode == 0:
        i = _lookup_exact(ev, key, vals)
    else:
        i = _lookup_approx(key, vals, descending=mode < 0)
    return NA if i < 0 else float(i + 1)


def _f_vlookup(ev, key, rng, col, approx=True, horizontal=False):
    if not isinstance(rng, Rng):
        return NA
    rows = rng.rows if not horizontal else [list(x) for x in zip(*rng.rows)]
    col = int(ev.num(col))
    if col < 1 or col > (len(rows[0]) if rows else 0):
        return REF
    keys = [r[0] for r in rows]
    approx_b = ev.truth(approx) if approx is not None else True
    i = _lookup_approx(ev.scalar(key), keys) if approx_b is True else _lookup_exact(ev, key, keys)
    return NA if i < 0 else rows[i][col - 1]


def _f_xlookup(ev, key, look, ret, if_nf=None, mode=0.0, *_):
    lv = look.flat() if isinstance(look, Rng) else [look]
    mode = int(ev.num(mode)) if mode is not None else 0
    key = ev.scalar(key)
    i = _lookup_exact(ev, key, lv)
    if i < 0 and mode in (-1, 1):
        cands = [(j, v) for j, v in enumerate(lv) if isinstance(v, (int, float)) and not isinstance(v, bool)]
        k = ev.num(key)
        if mode == -1:
            c = [x for x in cands if x[1] <= k]
            i = max(c, key=lambda x: x[1])[0] if c else -1
        else:
            c = [x for x in cands if x[1] >= k]
            i = min(c, key=lambda x: x[1])[0] if c else -1
    if i < 0:
        return NA if if_nf is None else if_nf
    if not isinstance(ret, Rng):
        return ret
    if ret.w == 1 or (isinstance(look, Rng) and look.w == 1 and ret.h == look.h):
        row = ret.rows[i]
        return row[0] if len(row) == 1 else Rng([row])
    return Rng([[r[i]] for r in ret.rows]) if ret.h > 1 else ret.rows[0][i]


def _rank(ev, x, rng, order=0.0, avg=False):
    vals = _numeric_list(rng.flat() if isinstance(rng, Rng) else [rng])
    x = ev.num(x)
    if isinstance(x, Err):
        return x
    if x not in vals:
        return NA
    asc = int(ev.num(order or 0)) != 0
    better = sum(1 for v in vals if (v < x if asc else v > x))
    if avg:
        same = sum(1 for v in vals if v == x)
        return better + (same + 1) / 2
    return float(better + 1)


def _stdev(vals, sample=True):
    if len(vals) < (2 if sample else 1):
        raise _ErrOut(DIV0)
    return statistics.stdev(vals) if sample else statistics.pstdev(vals)


def _var(vals, sample=True):
    if len(vals) < (2 if sample else 1):
        raise _ErrOut(DIV0)
    return statistics.variance(vals) if sample else statistics.pvariance(vals)


def _datedif(ev, a, b, unit):
    d1, d2 = _date_of(ev, a), _date_of(ev, b)
    if d1 > d2:
        return NUM
    u = str(unit).upper()
    months = (d2.year - d1.year) * 12 + d2.month - d1.month - (1 if d2.day < d1.day else 0)
    if u == "Y":
        return float(months // 12)
    if u == "M":
        return float(months)
    if u == "D":
        return float((d2 - d1).days)
    if u == "YM":
        return float(months % 12)
    if u == "MD":
        return float((d2 - _edate(d1, months)).days)
    if u == "YD":
        y = d2.year if (d2.month, d2.day) >= (d1.month, d1.day) else d2.year - 1
        try:
            start = d1.replace(year=y)
        except ValueError:
            start = _dt.date(y, 3, 1)
        return float((d2 - start).days)
    return NUM


def _networkdays(ev, a, b, hol=None):
    d1, d2 = _date_of(ev, a), _date_of(ev, b)
    sign = 1
    if d1 > d2:
        d1, d2, sign = d2, d1, -1
    hs = set()
    if hol is not None:
        for v in (hol.flat() if isinstance(hol, Rng) else [hol]):
            if v not in (None, ""):
                hs.add(_date_of(ev, v))
    n = 0
    d = d1
    while d <= d2:
        if d.weekday() < 5 and d not in hs:
            n += 1
        d += _dt.timedelta(days=1)
    return float(n * sign)


def _workday(ev, start, days, hol=None):
    d = _date_of(ev, start)
    n = int(ev.num(days))
    hs = set()
    if hol is not None:
        for v in (hol.flat() if isinstance(hol, Rng) else [hol]):
            if v not in (None, ""):
                hs.add(_date_of(ev, v))
    step = 1 if n >= 0 else -1
    while n:
        d += _dt.timedelta(days=step)
        if d.weekday() < 5 and d not in hs:
            n -= step
    return _ser(d)


def _ifs(ev, args):
    for cond, val in zip(args[0::2], args[1::2]):
        t = ev.truth(ev.ev(cond))
        if isinstance(t, Err):
            return t
        if t:
            return ev.ev(val)
    return NA


def _switch(ev, args):
    key = ev.scalar(ev.ev(args[0]))
    rest = args[1:]
    for k in range(0, len(rest) - 1, 2):
        if _compare("=", ev.scalar(ev.ev(rest[k])), key) if not isinstance(key, Err) else False:
            return ev.ev(rest[k + 1])
    return ev.ev(rest[-1]) if len(rest) % 2 else NA


def _if(ev, args):
    t = ev.truth(ev.ev(args[0]))
    if isinstance(t, Err):
        return t
    if t:
        return ev.ev(args[1]) if len(args) > 1 else True
    return ev.ev(args[2]) if len(args) > 2 else False


def _iferror(ev, args, only_na=False):
    v = ev.ev(args[0])
    v = ev.scalar(v) if isinstance(v, Rng) and v.h == 1 and v.w == 1 else v
    if isinstance(v, Err) and (not only_na or v == NA):
        return ev.ev(args[1])
    return v


def _logic(ev, args, mode):
    vals = []
    for a in args:
        v = ev.ev(a)
        for x in (v.flat() if isinstance(v, Rng) else [v]):
            if isinstance(x, Err):
                return x
            if x is None or (isinstance(x, str) and isinstance(v, Rng)):
                continue
            t = ev.truth(x)
            if isinstance(t, Err):
                return t
            vals.append(t)
    if not vals:
        return VALUE
    if mode == "and":
        return all(vals)
    if mode == "or":
        return any(vals)
    return sum(vals) % 2 == 1


def _sumproduct(ev, *arrs):
    rs = [a if isinstance(a, Rng) else Rng([[a]]) for a in arrs]
    n = len(rs[0].flat())
    if any(len(r.flat()) != n for r in rs):
        return VALUE
    tot = 0.0
    cols = [r.flat() for r in rs]
    for i in range(n):
        p = 1.0
        for c in cols:
            v = c[i]
            if isinstance(v, Err):
                return v
            if isinstance(v, bool):
                v = 1.0 if v else 0.0
            p *= float(v) if isinstance(v, (int, float)) else 0.0
        tot += p
    return tot


def _textjoin(ev, delim, ignore, *args):
    ign = ev.truth(ignore)
    parts = []
    for v in _args_flat(args):
        if isinstance(v, Err):
            return v
        if ign is True and (v is None or v == ""):
            continue
        parts.append(ev.text(v))
    return ev.text(delim).join(parts)


def _agg_if(ev, kind, args):
    if kind in ("sumif", "averageif"):
        rng, crit = args[0], args[1]
        tgt = args[2] if len(args) > 2 and args[2] is not None else rng
        f = _criteria(ev, crit)
        mask = [f(v) for v in rng.flat()]
        vals = tgt.flat() if isinstance(tgt, Rng) else [tgt]
    elif kind == "countif":
        f = _criteria(ev, args[1])
        return float(sum(1 for v in args[0].flat() if f(v)))
    elif kind == "countifs":
        return float(sum(_pairs(ev, args)))
    else:                                          # sumifs / averageifs / maxifs / minifs
        tgt = args[0]
        mask = _pairs(ev, args[1:])
        vals = tgt.flat()
    picked = [float(v) for v, m in zip(vals, mask) if m and isinstance(v, (int, float)) and not isinstance(v, bool)]
    if kind in ("sumif", "sumifs"):
        return sum(picked)
    if kind in ("averageif", "averageifs"):
        return sum(picked) / len(picked) if picked else DIV0
    if kind == "maxifs":
        return max(picked) if picked else 0.0
    return min(picked) if picked else 0.0


def _n(ev, v):
    x = ev.num(ev.scalar(v))
    if isinstance(x, Err):
        raise _ErrOut(x)
    return x


def _s(ev, v):
    v = ev.scalar(v)
    if isinstance(v, Err):
        raise _ErrOut(v)
    return ev.text(v)


LAZY: Dict[str, Callable] = {
    "IF": _if, "IFS": _ifs, "SWITCH": _switch, "IFERROR": _iferror,
    "IFNA": lambda ev, a: _iferror(ev, a, True),
    "AND": lambda ev, a: _logic(ev, a, "and"), "OR": lambda ev, a: _logic(ev, a, "or"),
    "XOR": lambda ev, a: _logic(ev, a, "xor"),
}

_F: Dict[str, Callable] = {
    # 數學／統計
    "SUM": lambda ev, *a: sum(_nums(ev, a)),
    "AVERAGE": lambda ev, *a: (lambda v: sum(v) / len(v) if v else DIV0)(_nums(ev, a)),
    "MIN": lambda ev, *a: (lambda v: min(v) if v else 0.0)(_nums(ev, a)),
    "MAX": lambda ev, *a: (lambda v: max(v) if v else 0.0)(_nums(ev, a)),
    "COUNT": lambda ev, *a: float(sum(1 for v in _args_flat(a) if isinstance(v, (int, float)) and not isinstance(v, bool))),
    "COUNTA": lambda ev, *a: float(sum(1 for v in _args_flat(a) if v not in (None, ""))),
    "COUNTBLANK": lambda ev, a: float(sum(1 for v in a.flat() if v in (None, ""))),
    "PRODUCT": lambda ev, *a: math.prod(_nums(ev, a)),
    "MEDIAN": lambda ev, *a: (lambda v: statistics.median(v) if v else NUM)(_nums(ev, a)),
    "MODE": lambda ev, *a: (lambda v: statistics.mode(v) if v else NA)(_nums(ev, a)),
    "MODE.SNGL": lambda ev, *a: (lambda v: statistics.mode(v) if v else NA)(_nums(ev, a)),
    "STDEV": lambda ev, *a: _stdev(_nums(ev, a)), "STDEV.S": lambda ev, *a: _stdev(_nums(ev, a)),
    "STDEV.P": lambda ev, *a: _stdev(_nums(ev, a), False), "STDEVP": lambda ev, *a: _stdev(_nums(ev, a), False),
    "VAR": lambda ev, *a: _var(_nums(ev, a)), "VAR.S": lambda ev, *a: _var(_nums(ev, a)),
    "VAR.P": lambda ev, *a: _var(_nums(ev, a), False), "VARP": lambda ev, *a: _var(_nums(ev, a), False),
    "LARGE": lambda ev, a, k: sorted(_nums(ev, [a]), reverse=True)[int(_n(ev, k)) - 1],
    "SMALL": lambda ev, a, k: sorted(_nums(ev, [a]))[int(_n(ev, k)) - 1],
    "RANK": lambda ev, x, r, o=0.0: _rank(ev, x, r, o), "RANK.EQ": lambda ev, x, r, o=0.0: _rank(ev, x, r, o),
    "RANK.AVG": lambda ev, x, r, o=0.0: _rank(ev, x, r, o, True),
    "PERCENTILE": lambda ev, a, k: _percentile(_nums(ev, [a]), _n(ev, k)),
    "PERCENTILE.INC": lambda ev, a, k: _percentile(_nums(ev, [a]), _n(ev, k)),
    "QUARTILE": lambda ev, a, q: _percentile(_nums(ev, [a]), _n(ev, q) / 4),
    "QUARTILE.INC": lambda ev, a, q: _percentile(_nums(ev, [a]), _n(ev, q) / 4),
    "GEOMEAN": lambda ev, *a: math.exp(sum(math.log(x) for x in _nums(ev, a)) / len(_nums(ev, a))),
    "CORREL": lambda ev, a, b: statistics.correlation(_nums(ev, [a]), _nums(ev, [b])),
    "ROUND": _f_round("round"), "ROUNDUP": _f_round("up"), "ROUNDDOWN": _f_round("down"),
    "INT": lambda ev, x: float(math.floor(_n(ev, x))), "TRUNC": lambda ev, x, n=0.0: _f_round("down")(ev, x, n),
    "ABS": lambda ev, x: abs(_n(ev, x)), "SIGN": lambda ev, x: float((_n(ev, x) > 0) - (_n(ev, x) < 0)),
    "MOD": lambda ev, a, b: (lambda x, y: DIV0 if y == 0 else x - y * math.floor(x / y))(_n(ev, a), _n(ev, b)),
    "POWER": lambda ev, a, b: float(_n(ev, a) ** _n(ev, b)), "SQRT": lambda ev, x: math.sqrt(_n(ev, x)),
    "EXP": lambda ev, x: math.exp(_n(ev, x)), "LN": lambda ev, x: math.log(_n(ev, x)),
    "LOG10": lambda ev, x: math.log10(_n(ev, x)),
    "LOG": lambda ev, x, b=10.0: math.log(_n(ev, x), _n(ev, b)), "PI": lambda ev: math.pi,
    "CEILING": lambda ev, x, s=1.0: math.ceil(_n(ev, x) / _n(ev, s)) * _n(ev, s),
    "CEILING.MATH": lambda ev, x, s=1.0: math.ceil(_n(ev, x) / _n(ev, s)) * _n(ev, s),
    "FLOOR": lambda ev, x, s=1.0: math.floor(_n(ev, x) / _n(ev, s)) * _n(ev, s),
    "FLOOR.MATH": lambda ev, x, s=1.0: math.floor(_n(ev, x) / _n(ev, s)) * _n(ev, s),
    "MROUND": lambda ev, x, m: round(_n(ev, x) / _n(ev, m)) * _n(ev, m),
    "SUMPRODUCT": _sumproduct,
    "SUMSQ": lambda ev, *a: sum(x * x for x in _nums(ev, a)),
    # 條件
    "SUMIF": lambda ev, *a: _agg_if(ev, "sumif", a), "SUMIFS": lambda ev, *a: _agg_if(ev, "sumifs", a),
    "COUNTIF": lambda ev, *a: _agg_if(ev, "countif", a), "COUNTIFS": lambda ev, *a: _agg_if(ev, "countifs", a),
    "AVERAGEIF": lambda ev, *a: _agg_if(ev, "averageif", a), "AVERAGEIFS": lambda ev, *a: _agg_if(ev, "averageifs", a),
    "MAXIFS": lambda ev, *a: _agg_if(ev, "maxifs", a), "MINIFS": lambda ev, *a: _agg_if(ev, "minifs", a),
    # 邏輯
    "NOT": lambda ev, x: (lambda t: t if isinstance(t, Err) else (not t))(ev.truth(x)),
    "TRUE": lambda ev: True, "FALSE": lambda ev: False,
    "ISBLANK": lambda ev, x: ev.scalar(x) in (None, ""), "ISNUMBER": lambda ev, x: isinstance(ev.scalar(x), (int, float)) and not isinstance(ev.scalar(x), bool),
    "ISTEXT": lambda ev, x: isinstance(ev.scalar(x), str) and not isinstance(ev.scalar(x), Err),
    "ISERROR": lambda ev, x: isinstance(ev.scalar(x), Err), "ISNA": lambda ev, x: ev.scalar(x) == NA,
    "NA": lambda ev: NA,
    "CHOOSE": lambda ev, i, *opts: opts[int(_n(ev, i)) - 1] if 1 <= int(_n(ev, i)) <= len(opts) else VALUE,
    # 查詢
    "VLOOKUP": lambda ev, k, r, c, ap=True: _f_vlookup(ev, k, r, c, ap),
    "HLOOKUP": lambda ev, k, r, c, ap=True: _f_vlookup(ev, k, r, c, ap, horizontal=True),
    "XLOOKUP": _f_xlookup, "INDEX": _f_index, "MATCH": _f_match, "XMATCH": lambda ev, k, r, m=0.0: _f_match(ev, k, r, m),
    "ROWS": lambda ev, r: float(r.h if isinstance(r, Rng) else 1), "COLUMNS": lambda ev, r: float(r.w if isinstance(r, Rng) else 1),
    # 文字
    "CONCAT": lambda ev, *a: "".join(ev.text(v) for v in _args_flat(a)),
    "CONCATENATE": lambda ev, *a: "".join(_s(ev, v) for v in a),
    "TEXTJOIN": _textjoin,
    "LEFT": lambda ev, s, n=1.0: _s(ev, s)[:int(_n(ev, n))], "RIGHT": lambda ev, s, n=1.0: _s(ev, s)[-int(_n(ev, n)):] if int(_n(ev, n)) else "",
    "MID": lambda ev, s, a, n: _s(ev, s)[int(_n(ev, a)) - 1:int(_n(ev, a)) - 1 + int(_n(ev, n))],
    "LEN": lambda ev, s: float(len(_s(ev, s))), "UPPER": lambda ev, s: _s(ev, s).upper(), "LOWER": lambda ev, s: _s(ev, s).lower(),
    "PROPER": lambda ev, s: _s(ev, s).title(), "TRIM": lambda ev, s: " ".join(_s(ev, s).split()),
    "SUBSTITUTE": lambda ev, s, a, b, *_: _s(ev, s).replace(_s(ev, a), _s(ev, b)),
    "REPLACE": lambda ev, s, a, n, t: (lambda x, i, k: x[:i - 1] + _s(ev, t) + x[i - 1 + k:])(_s(ev, s), int(_n(ev, a)), int(_n(ev, n))),
    "REPT": lambda ev, s, n: _s(ev, s) * int(_n(ev, n)),
    "FIND": lambda ev, a, s, st=1.0: (lambda i: VALUE if i < 0 else float(i + 1))(_s(ev, s).find(_s(ev, a), int(_n(ev, st)) - 1)),
    "SEARCH": lambda ev, a, s, st=1.0: (lambda i: VALUE if i < 0 else float(i + 1))(_s(ev, s).lower().find(_s(ev, a).lower(), int(_n(ev, st)) - 1)),
    "EXACT": lambda ev, a, b: _s(ev, a) == _s(ev, b),
    "TEXT": lambda ev, v, f: _text_fmt(ev, ev.scalar(v), _s(ev, f)),
    "VALUE": lambda ev, s: ev.num(_s(ev, s)), "N": lambda ev, v: (lambda x: x if isinstance(x, (int, float)) and not isinstance(x, bool) else 0.0)(ev.scalar(v)),
    "T": lambda ev, v: (lambda x: x if isinstance(x, str) else "")(ev.scalar(v)),
    "CHAR": lambda ev, n: chr(int(_n(ev, n))), "CODE": lambda ev, s: float(ord(_s(ev, s)[0])),
    # 日期
    "TODAY": lambda ev: _ser(ev.today), "NOW": lambda ev: to_serial(_dt.datetime.now()),
    "DATE": lambda ev, y, m, d: _ser(_edate(_dt.date(int(_n(ev, y)), 1, 1), int(_n(ev, m)) - 1)) + int(_n(ev, d)) - 1,
    "YEAR": lambda ev, d: float(_date_of(ev, ev.scalar(d)).year), "MONTH": lambda ev, d: float(_date_of(ev, ev.scalar(d)).month),
    "DAY": lambda ev, d: float(_date_of(ev, ev.scalar(d)).day),
    "WEEKDAY": lambda ev, d, t=1.0: _weekday(_date_of(ev, ev.scalar(d)), int(_n(ev, t))),
    "WEEKNUM": lambda ev, d, t=1.0: float(int(_date_of(ev, ev.scalar(d)).strftime("%U")) + 1),
    "EDATE": lambda ev, d, m: _ser(_edate(_date_of(ev, ev.scalar(d)), int(_n(ev, m)))),
    "EOMONTH": lambda ev, d, m: _ser(_edate(_date_of(ev, ev.scalar(d)).replace(day=1), int(_n(ev, m)) + 1) - _dt.timedelta(days=1)),
    "DATEDIF": lambda ev, a, b, u: _datedif(ev, ev.scalar(a), ev.scalar(b), _s(ev, u)),
    "DAYS": lambda ev, b, a: float((_date_of(ev, ev.scalar(b)) - _date_of(ev, ev.scalar(a))).days),
    "NETWORKDAYS": _networkdays, "WORKDAY": _workday,
    "DATEVALUE": lambda ev, s: _ser(_date_of(ev, _s(ev, s))),
    # 財務
    "PMT": lambda ev, r, n, pv, fv=0.0, t=0.0: _pmt(_n(ev, r), _n(ev, n), _n(ev, pv), _n(ev, fv or 0), _n(ev, t or 0)),
    "FV": lambda ev, r, n, p, pv=0.0, t=0.0: _fv(_n(ev, r), _n(ev, n), _n(ev, p), _n(ev, pv or 0), _n(ev, t or 0)),
    "PV": lambda ev, r, n, p, fv=0.0, t=0.0: _pv(_n(ev, r), _n(ev, n), _n(ev, p), _n(ev, fv or 0), _n(ev, t or 0)),
    "NPER": lambda ev, r, p, pv, fv=0.0, t=0.0: _nper(_n(ev, r), _n(ev, p), _n(ev, pv), _n(ev, fv or 0), _n(ev, t or 0)),
    "RATE": lambda ev, n, p, pv, fv=0.0, t=0.0, g=0.1: _rate(_n(ev, n), _n(ev, p), _n(ev, pv), _n(ev, fv or 0), _n(ev, t or 0), _n(ev, g or 0.1)),
    "IPMT": lambda ev, r, per, n, pv, fv=0.0, t=0.0: _ipmt(_n(ev, r), _n(ev, per), _n(ev, n), _n(ev, pv), _n(ev, fv or 0), _n(ev, t or 0)),
    "PPMT": lambda ev, r, per, n, pv, fv=0.0, t=0.0: _pmt(_n(ev, r), _n(ev, n), _n(ev, pv), _n(ev, fv or 0), _n(ev, t or 0))
    - _ipmt(_n(ev, r), _n(ev, per), _n(ev, n), _n(ev, pv), _n(ev, fv or 0), _n(ev, t or 0)),
    "NPV": lambda ev, r, *cf: sum(v / (1 + _n(ev, r)) ** (i + 1) for i, v in enumerate(_nums(ev, cf))),
    "IRR": lambda ev, cf, g=0.1: _irr(_nums(ev, [cf]), _n(ev, g or 0.1)),
}
FUNCS: Dict[str, Callable] = {k: _wrap(v) for k, v in _F.items()}
SUPPORTED = set(FUNCS) | set(LAZY)


def _percentile(vals: List[float], k: float) -> float:
    if not vals or not 0 <= k <= 1:
        raise _ErrOut(NUM)
    s = sorted(vals)
    pos = (len(s) - 1) * k
    lo = math.floor(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _weekday(d: _dt.date, t: int) -> float:
    py = d.weekday()          # 一=0
    if t == 2:
        return float(py + 1)
    if t == 3:
        return float(py)
    return float((py + 1) % 7 + 1)


def evaluate(formula: str, grid: Dict[Tuple[int, int], Any],
             books: Optional[Dict[str, Dict[Tuple[int, int], Any]]] = None, today: Optional[_dt.date] = None) -> Any:
    """算一個公式：回傳數字／文字／TRUE/FALSE／Err；算不出來回傳 UNKNOWN。grid key＝(列, 欄)，0 起算。"""
    return Evaluator(grid, books, today).run(formula)


def unsupported_functions(formula: str) -> List[str]:
    names = {n.upper().replace("_XLFN.", "").replace("_XLWS.", "")
             for n in re.findall(r"([A-Za-z_][A-Za-z0-9_.]*)\(", re.sub(r'"[^"]*"', "", formula))}
    return sorted(n for n in names if n not in SUPPORTED)
