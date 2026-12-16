# -*- coding: utf-8 -*-
"""
把模型回覆裡的 LaTeX 數學式換成一般人看得懂的 Unicode 文字。

對話框（QTextBrowser）、記事本、Discord／Telegram 都不會排版 LaTeX，作業輔導時模型常寫
「$\\frac{1}{2}x^2 + \\sqrt{3}$」，使用者看到的是一堆反斜線。這裡換成「½x² + √3」。

只處理數學區塊（$…$、$$…$$、\\(…\\)、\\[…\\]）；區塊外只換明確的 LaTeX 指令（\\frac{、\\sqrt{、\\times…），
不碰 Windows 路徑（C:\\Users\\…）、金額（$100）與程式碼區塊。
"""
from __future__ import annotations

import re
from typing import Tuple

_SYMBOLS = {
    "times": "×", "cdot": "·", "div": "÷", "pm": "±", "mp": "∓", "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥",
    "leqslant": "≤", "geqslant": "≥", "neq": "≠", "ne": "≠", "approx": "≈", "equiv": "≡", "sim": "∼", "simeq": "≃",
    "cong": "≅", "propto": "∝", "infty": "∞", "partial": "∂", "nabla": "∇", "sum": "Σ", "prod": "Π", "int": "∫",
    "iint": "∬", "oint": "∮", "to": "→", "rightarrow": "→", "leftarrow": "←", "Rightarrow": "⇒", "Leftarrow": "⇐",
    "Leftrightarrow": "⇔", "leftrightarrow": "↔", "iff": "⇔", "implies": "⇒", "mapsto": "↦", "uparrow": "↑",
    "downarrow": "↓", "angle": "∠", "triangle": "△", "square": "□", "circ": "∘", "degree": "°", "perp": "⊥",
    "parallel": "∥", "in": "∈", "notin": "∉", "ni": "∋", "subset": "⊂", "subseteq": "⊆", "supset": "⊃",
    "supseteq": "⊇", "cup": "∪", "cap": "∩", "emptyset": "∅", "varnothing": "∅", "forall": "∀", "exists": "∃",
    "neg": "¬", "lnot": "¬", "land": "∧", "wedge": "∧", "lor": "∨", "vee": "∨", "therefore": "∴", "because": "∵",
    "ldots": "…", "cdots": "⋯", "dots": "…", "vdots": "⋮", "ddots": "⋱", "prime": "′", "star": "⋆", "ast": "∗",
    "bullet": "•", "oplus": "⊕", "otimes": "⊗", "hbar": "ℏ", "ell": "ℓ", "Re": "ℜ", "Im": "ℑ", "aleph": "ℵ",
    "mid": "∣", "nmid": "∤", "langle": "⟨", "rangle": "⟩", "lfloor": "⌊", "rfloor": "⌋", "lceil": "⌈", "rceil": "⌉",
    "%": "%", "$": "$", "&": "&", "#": "#", "_": "_", "{": "{", "}": "}", "|": "‖", "lvert": "|", "rvert": "|",
    "lVert": "‖", "rVert": "‖", "quad": "  ", "qquad": "    ", ",": " ", ";": " ", ":": " ", "!": "", " ": " ",
    "N": "ℕ", "Z": "ℤ", "Q": "ℚ", "R": "ℝ", "C": "ℂ", "checkmark": "✓",
    "alpha": "α", "beta": "β", "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ε", "zeta": "ζ",
    "eta": "η", "theta": "θ", "vartheta": "ϑ", "iota": "ι", "kappa": "κ", "lambda": "λ", "mu": "μ", "nu": "ν",
    "xi": "ξ", "pi": "π", "varpi": "ϖ", "rho": "ρ", "sigma": "σ", "varsigma": "ς", "tau": "τ", "upsilon": "υ",
    "phi": "φ", "varphi": "φ", "chi": "χ", "psi": "ψ", "omega": "ω", "Gamma": "Γ", "Delta": "Δ", "Theta": "Θ",
    "Lambda": "Λ", "Xi": "Ξ", "Pi": "Π", "Sigma": "Σ", "Upsilon": "Υ", "Phi": "Φ", "Psi": "Ψ", "Omega": "Ω",
}
_FUNCS = {"sin", "cos", "tan", "cot", "sec", "csc", "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh", "log",
          "ln", "lg", "exp", "lim", "max", "min", "sup", "inf", "det", "gcd", "lcm", "deg", "mod", "bmod", "arg",
          "dim", "ker", "Pr"}
_DROP = {"left", "right", "big", "Big", "bigg", "Bigg", "bigl", "bigr", "Bigl", "Bigr", "displaystyle",
         "textstyle", "limits", "nolimits", "middle"}
_TEXTLIKE = {"text", "mathrm", "mathbf", "mathit", "mathsf", "mathtt", "textbf", "textit", "operatorname",
             "mbox", "boldsymbol", "bm", "mathbb", "mathcal", "mathscr", "mathfrak", "textrm", "rm", "bf"}
_BB = {"R": "ℝ", "N": "ℕ", "Z": "ℤ", "Q": "ℚ", "C": "ℂ", "P": "ℙ"}

_SUP = dict(zip("0123456789+-=()nixyabcdefghjklmoprstuvwzABDEGHIJKLMNOPRTUVW",
                "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿⁱˣʸᵃᵇᶜᵈᵉᶠᵍʰʲᵏˡᵐᵒᵖʳˢᵗᵘᵛʷᶻᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁⱽᵂ"))
_SUP.update({"−": "⁻", "°": "°", "′": "′", "*": "*", " ": ""})
_SUB = dict(zip("0123456789+-=()aehijklmnoprstuvx", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ"))
_SUB.update({"−": "₋", " ": ""})
_VULGAR = {("1", "2"): "½", ("1", "3"): "⅓", ("2", "3"): "⅔", ("1", "4"): "¼", ("3", "4"): "¾", ("1", "5"): "⅕",
           ("2", "5"): "⅖", ("3", "5"): "⅗", ("4", "5"): "⅘", ("1", "6"): "⅙", ("5", "6"): "⅚", ("1", "8"): "⅛",
           ("3", "8"): "⅜", ("5", "8"): "⅝", ("7", "8"): "⅞", ("1", "7"): "⅐", ("1", "9"): "⅑", ("1", "10"): "⅒"}


def _group(s: str, i: int) -> Tuple[str, int]:
    """從 s[i] 讀一個參數：{…}（可巢狀）或單一字元／單一指令。回傳 (內容, 下一個位置)。"""
    while i < len(s) and s[i] == " ":
        i += 1
    if i >= len(s):
        return "", i
    if s[i] == "{":
        depth, j = 0, i
        while j < len(s):
            if s[j] == "\\":
                j += 2
                continue
            if s[j] == "{":
                depth += 1
            elif s[j] == "}":
                depth -= 1
                if depth == 0:
                    return s[i + 1:j], j + 1
            j += 1
        return s[i + 1:], len(s)
    if s[i] == "\\":
        m = re.match(r"\\([A-Za-z]+|.)", s[i:])
        return m.group(0), i + len(m.group(0))
    return s[i], i + 1


def _simple(x: str) -> bool:
    """不需要加括號的簡單式子：單一數字、單一變數或已經包好的東西。"""
    x = x.strip()
    if re.fullmatch(r"\d+(?:\.\d+)?|[A-Za-zαβγδθλμπσφωΔΣΩ][′²³]?|[\u4e00-\u9fff]+|√\d+", x):
        return True
    return bool(re.fullmatch(r"\(.*\)|\[.*\]", x)) and x.count("(") == 1 or bool(re.fullmatch(r"[A-Za-z]+\(\w+\)", x))


def _script(x: str, table: dict, mark: str) -> str:
    if x and all(ch in table for ch in x):
        return "".join(table[ch] for ch in x)
    return mark + (x if len(x) == 1 else f"({x})")


def convert_math(s: str) -> str:
    """一段 LaTeX 數學（不含 $）→ Unicode。"""
    out = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\":
            if s.startswith("\\\\", i):          # 換行
                out.append("；")
                i += 2
                continue
            m = re.match(r"\\([A-Za-z]+|.)", s[i:])
            cmd = m.group(1)
            i += len(m.group(0))
            if cmd.isalpha() and (_SYMBOLS.get(cmd, "").isalpha() or cmd in ("angle", "triangle")) and i < len(s) and s[i] == " " and i + 1 < len(s) and s[i + 1].isalnum():
                i += 1      # LaTeX 指令後的空白只是分隔（\pi r＝πr）
            if cmd in ("frac", "dfrac", "tfrac", "cfrac"):
                a, i = _group(s, i)
                b, i = _group(s, i)
                a, b = convert_math(a).strip(), convert_math(b).strip()
                if (a, b) in _VULGAR:
                    out.append(_VULGAR[(a, b)])
                else:
                    out.append(f"{a if _simple(a) else '(' + a + ')'}/{b if _simple(b) else '(' + b + ')'}")
            elif cmd == "sqrt":
                n = ""
                if i < len(s) and s[i] == "[":
                    j = s.find("]", i)
                    n, i = s[i + 1:j], j + 1
                a, i = _group(s, i)
                a = convert_math(a).strip()
                root = {"": "√", "2": "√", "3": "∛", "4": "∜"}.get(n.strip(), _script(n.strip(), _SUP, "^") + "√")
                out.append(root + (a if _simple(a) else f"({a})"))
            elif cmd in _TEXTLIKE:
                a, i = _group(s, i)
                if cmd == "mathbb":
                    out.append("".join(_BB.get(c, c) for c in a))
                elif cmd.startswith("text") or cmd in ("mbox", "operatorname"):
                    out.append(a)
                else:
                    out.append(convert_math(a))
            elif cmd in ("overline", "bar"):
                a, i = _group(s, i)
                out.append("".join(c + "\u0305" for c in convert_math(a)))
            elif cmd in ("vec", "overrightarrow"):
                a, i = _group(s, i)
                a = convert_math(a)
                out.append(a + "\u20d7" if len(a) == 1 else f"→{a}")
            elif cmd in ("hat", "widehat"):
                a, i = _group(s, i)
                out.append(convert_math(a) + "\u0302")
            elif cmd in ("dot",):
                a, i = _group(s, i)
                out.append(convert_math(a) + "\u0307")
            elif cmd in ("underline",):
                a, i = _group(s, i)
                out.append(convert_math(a))
            elif cmd == "boxed":
                a, i = _group(s, i)
                out.append(f"【{convert_math(a).strip()}】")
            elif cmd in ("binom", "dbinom"):
                a, i = _group(s, i)
                b, i = _group(s, i)
                out.append(f"C({convert_math(a)},{convert_math(b)})")
            elif cmd in ("begin", "end"):
                env, i = _group(s, i)
                if cmd == "begin" and env.endswith("matrix"):
                    out.append("[")
                elif cmd == "end" and env.endswith("matrix"):
                    out.append("]")
                elif cmd == "begin" and env == "cases":
                    out.append("{ ")
                elif cmd == "begin" and env in ("array", "tabular"):
                    _spec, i = _group(s, i)
            elif cmd in _FUNCS:
                out.append(cmd.replace("bmod", "mod") + ("" if i < len(s) and s[i] in "({[^_" else " "))
            elif cmd in _DROP:
                pass
            elif cmd in _SYMBOLS:
                out.append(_SYMBOLS[cmd])
            else:
                out.append(cmd)        # 不認得的指令：留名字不留反斜線
        elif ch in "^_":
            a, i = _group(s, i + 1)
            a = convert_math(a).strip()
            if ch == "^" and a in ("\u2218", "∘", "circ", "o"):
                out.append("°")
            else:
                out.append(_script(a, _SUP if ch == "^" else _SUB, ch))
        elif ch in "{}":
            i += 1
        elif ch == "&":
            out.append(" ")
            i += 1
        elif ch == "~":
            out.append(" ")
            i += 1
        else:
            out.append(ch)
            i += 1
    txt = "".join(out)
    txt = re.sub(r"(?<=\d)\s*\*\s*(?=\d)", "×", txt)
    return re.sub(r"[ \t]{2,}", " ", txt)


_BLOCK_RE = re.compile(
    r"\$\$(?P<a>[\s\S]+?)\$\$"
    r"|\\\[(?P<b>[\s\S]+?)\\\]"
    r"|\\\((?P<c>[\s\S]+?)\\\)"
    r"|(?<![\\$\w])\$(?P<d>[^\s$](?:[^$\n]*?[^\s$])?)\$(?![\d$])"
)
# 數學區塊外：只換明確的 LaTeX 指令（前面不是英數字或冒號、反斜線，避開 C:\Users、\\server 這類路徑）
_BARE_RE = re.compile(r"(?<![A-Za-z0-9:\\/])\\(frac|dfrac|sqrt|times|div|cdot|pm|leq?|geq?|neq|approx|infty|pi|theta|alpha|beta|"
                      r"Delta|sum|int|rightarrow|Rightarrow|therefore|because|angle|triangle|degree|circ|boxed|text)\b")


def _looks_math(x: str) -> bool:
    return bool(re.search(r"[\\^_{}=]", x)) or bool(re.fullmatch(r"[A-Za-z]", x.strip()))


def render(text: str) -> str:
    """回覆文字 → LaTeX 換成 Unicode（程式碼區塊與行內程式碼不動）。"""
    if not text or ("\\" not in text and "$" not in text):
        return text
    parts = re.split(r"(```[\s\S]*?```|`[^`\n]+`)", text)
    for k in range(0, len(parts), 2):
        p = parts[k]

        def blk(m):
            body = m.group("a") or m.group("b") or m.group("c") or m.group("d")
            if m.group("d") is not None and not _looks_math(body):
                return m.group(0)                 # $100 到 $200 這類金額
            conv = convert_math(body).strip()
            return f"\n{conv}\n" if (m.group("a") or m.group("b")) and "\n" in m.group(0) else conv
        p = _BLOCK_RE.sub(blk, p)

        def bare(m):
            start = m.start()
            seg = p2[start:]
            # 從這個指令開始，吃到這個指令的參數結束
            cmd = m.group(1)
            j = len("\\" + cmd)
            if cmd in ("frac", "dfrac"):
                _a, j = _group(seg, j)
                _b, j = _group(seg, j)
            elif cmd in ("sqrt", "boxed", "text"):
                _a, j = _group(seg, j)
            return seg[:j]
        p2 = p
        if _BARE_RE.search(p2):
            pieces, last = [], 0
            for m in _BARE_RE.finditer(p2):
                if m.start() < last:
                    continue
                raw = bare(m)
                pieces.append(p2[last:m.start()])
                pieces.append(convert_math(raw))
                last = m.start() + len(raw)
            pieces.append(p2[last:])
            p = "".join(pieces)
        parts[k] = p
    return "".join(parts)
