# -*- coding: utf-8 -*-
"""
重要答案逐段對照來源查證（減少幻覺）。

這一輪有上網查資料、讀文件時，最後的回答送出前：
1. 把回答切成一段一段的「說法」。
2. 從這一輪工具真的讀到的內容裡，替每段找出最相關的原文片段（E1、E2…）。
3. 請 AI 判斷每段：有原文支持（supported）／和原文矛盾（contradicted）／原文沒提到（unsupported）／
   不是事實陳述（no_claim）。矛盾的要給依原文更正的寫法。
4. 程式再檢查一次：標成「有原文支持」的段落，裡面的數字必須真的出現在引用的原文裡，否則降成「沒有來源」。
5. 呈現：矛盾的段落改成依原文更正的版本並標註；沒有來源的段落列在最後提醒你自己確認；
   附上這次對照到的來源網址。「抓到的內容 ≠ 查證過的事實」：只有逐段對得上原文才算有來源。

模式（環境變數 SYNTRA_ANSWER_VERIFY 或設定 answer_verification）：auto（預設：有讀外部資料時才查）／always／off。
查證失敗或逾時不會擋住回答，原文照常送出。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

MODES = ("off", "auto", "always")
MAX_SEGMENTS = 24
CHUNK_CHARS = 700
MAX_PACK_CHARS = 14_000
PER_SEGMENT_CHUNKS = 3
TIMEOUT_SEC = 75.0

# 會帶回外部資料、值得查證的工具
RESEARCH_TOOLS = frozenset({
    "web_search", "web_fetch", "browser_extract", "browser_navigate", "web_howto", "read_app_help",
    "research_app_howto", "find_images", "read_local_file", "read_document", "read_pdf", "gmail_read_message",
    "gdrive_search_files", "computer_read_pages", "ocr_screen", "watch_video", "find_places", "extract_products",
    "news_search", "market_quote", "calculate",
})

SUPPORTED, CONTRADICTED, UNSUPPORTED, NO_CLAIM = "supported", "contradicted", "unsupported", "no_claim"


@dataclass
class Segment:
    idx: int
    text: str
    status: str = NO_CLAIM
    evidence: List[str] = field(default_factory=list)
    fix: str = ""
    note: str = ""


@dataclass
class Report:
    segments: List[Segment]
    chunks: Dict[str, Dict[str, str]]
    checked: bool = True
    error: str = ""

    def count(self, status: str) -> int:
        return sum(1 for s in self.segments if s.status == status)

    @property
    def claims(self) -> int:
        return sum(1 for s in self.segments if s.status != NO_CLAIM)


def mode(settings: Optional[Dict[str, Any]] = None) -> str:
    m = (os.environ.get("SYNTRA_ANSWER_VERIFY") or "").strip().lower()
    if m in MODES:
        return m
    try:   # 治理等級決定預設值（單獨設定 answer_verification 可覆蓋，嚴格等級不准放寬）
        from core import governance
        return governance.policy(settings)["answer_verification"]
    except Exception:
        if isinstance(settings, dict):
            m = str(settings.get("answer_verification") or "").strip().lower()
        return m if m in MODES else "auto"


# ── 切段 ──────────────────────────────────────────────────────────────────
_SENT_SPLIT = re.compile(r"(?<=[。！？!?])\s*|(?<=\.)\s+(?=[A-Z])")
_SKIP_LINE = re.compile(r"^\s*(#{1,6}\s|[-*_]{3,}\s*$|```|\|?\s*:?-{3,})")
_HAS_FACT = re.compile(r"\d|[A-Za-z]{3,}|[一-鿿]{6,}")


def split_segments(text: str) -> List[str]:
    """把回答切成可查證的段落：表格列、清單項目、句子各自一段；標題、分隔線、程式碼區塊略過。"""
    out: List[str] = []
    in_code = False
    for raw in (text or "").splitlines():
        line = raw.strip()
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code or not line or _SKIP_LINE.match(line):
            continue
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            row = "｜".join(c for c in cells if c)
            if row and _HAS_FACT.search(row):
                out.append(row)
            continue
        line = re.sub(r"^([-*•]|\d+[.)、])\s+", "", line)
        for sent in _SENT_SPLIT.split(line):
            s = sent.strip()
            if len(s) >= 8 and _HAS_FACT.search(s):
                out.append(s)
    return out[:MAX_SEGMENTS]


# ── 原文片段與相關度 ────────────────────────────────────────────────────────
def _grams(s: str) -> set:
    s = (s or "").lower()
    words = set(re.findall(r"[a-z0-9][a-z0-9.\-]{1,}", s))
    han = re.findall(r"[一-鿿]", s)
    words.update(a + b for a, b in zip(han, han[1:]))
    return words


def _numbers(s: str) -> List[str]:
    s = re.sub(r"(?<=\d),(?=\d{3})", "", s or "")
    out = []
    for m in re.findall(r"\d+(?:\.\d+)?", s):
        n = m.rstrip("0").rstrip(".") if "." in m else m
        if len(n) >= 2 and not re.fullmatch(r"(19|20)\d\d", n):
            out.append(n)
    return out


def build_chunks(evidence: List[str], sources: Optional[List[Dict[str, str]]] = None) -> List[Dict[str, str]]:
    chunks: List[Dict[str, str]] = []
    for i, ev in enumerate(evidence or []):
        src = (sources[i] if sources and i < len(sources) else {}) or {}
        label = str(src.get("label") or src.get("tool") or f"工具結果 {i + 1}")
        text = str(ev or "")
        for start in range(0, min(len(text), 200_000), CHUNK_CHARS - 100):
            piece = text[start:start + CHUNK_CHARS].strip()
            if len(piece) >= 40:
                chunks.append({"text": piece, "source": label})
    return chunks


def pick_chunks(segments: List[str], chunks: List[Dict[str, str]]) -> Tuple[Dict[str, Dict[str, str]], Dict[int, List[str]]]:
    """每段挑最相關的幾塊原文；回傳 ({E編號: chunk}, {段號: [E編號]})。"""
    grams = [_grams(c["text"]) for c in chunks]
    chosen: Dict[int, str] = {}
    per_seg: Dict[int, List[str]] = {}
    total = 0
    for si, seg in enumerate(segments):
        g = _grams(seg)
        nums = set(_numbers(seg))
        scored = []
        for ci, cg in enumerate(grams):
            if not g:
                break
            score = len(g & cg) / (len(g) ** 0.5 + 1)
            if nums:
                score += 2.0 * len(nums & set(_numbers(chunks[ci]["text"])))
            if score > 0:
                scored.append((score, ci))
        scored.sort(reverse=True)
        ids = []
        for _sc, ci in scored[:PER_SEGMENT_CHUNKS]:
            if ci not in chosen:
                if total + len(chunks[ci]["text"]) > MAX_PACK_CHARS:
                    continue
                chosen[ci] = f"E{len(chosen) + 1}"
                total += len(chunks[ci]["text"])
            ids.append(chosen[ci])
        per_seg[si] = ids
    pack = {eid: chunks[ci] for ci, eid in chosen.items()}
    return pack, per_seg


# ── AI 判斷 ───────────────────────────────────────────────────────────────
_PROMPT = """你是嚴格的事實查核員。下面有「原文片段」（這一輪工具真的讀到的內容，編號 E1、E2…）和一份回答切成的「段落」（S1、S2…）。
請逐段判斷，只能依據原文片段，不可用你自己的知識補：
- supported：段落裡的事實（數字、名稱、日期、結論）都能在原文片段找到。
- contradicted：段落和原文片段矛盾（數字不同、說反了、張冠李戴）。要在 fix 給出依原文更正後的同一句話。
- unsupported：段落在陳述事實，但原文片段沒提到（可能是推測或記憶）。
- no_claim：不是事實陳述（客套話、建議、提問、說明自己做了什麼）。
evidence 填支持或矛盾依據的片段編號。
只輸出 JSON，不要其他文字，格式：
{"results": [{"s": 1, "status": "supported", "evidence": ["E2"], "fix": ""}, ...]}"""


def _parse(text: str, n: int) -> Dict[int, Dict[str, Any]]:
    m = re.search(r"\{[\s\S]*\}", text or "")
    if not m:
        return {}
    try:
        data = json.loads(m.group(0))
    except Exception:
        return {}
    out: Dict[int, Dict[str, Any]] = {}
    for r in (data.get("results") or []) if isinstance(data, dict) else []:
        try:
            i = int(str(r.get("s")).lstrip("Ss"))
        except Exception:
            continue
        st = str(r.get("status") or "").strip().lower()
        if 1 <= i <= n and st in (SUPPORTED, CONTRADICTED, UNSUPPORTED, NO_CLAIM):
            ev = r.get("evidence") or []
            out[i] = {"status": st, "evidence": [str(e) for e in ev] if isinstance(ev, list) else [str(ev)],
                      "fix": str(r.get("fix") or "").strip()}
    return out


def _numbers_backed(seg: str, cited: List[str]) -> bool:
    nums = set(_numbers(seg))
    if not nums:
        return True
    have = set()
    for t in cited:
        have.update(_numbers(t))
    return nums <= have


# 距離、交通時間：模型最常自己估（實測寫出沒有根據的「步行 5–10 分鐘」），而且常是個位數，上面的數字檢查會漏掉
_TRAVEL_RE = re.compile(
    r"(步行|走路|徒步|開車|車程|騎車|搭車|捷運|公車)[^。；;\n]{0,12}\d"
    r"|\d+(?:\.\d+)?\s*(?:[-–~～到至]\s*\d+(?:\.\d+)?\s*)?(分鐘|公里|公尺|km|min\b|mins\b|minutes|miles?)",
    re.IGNORECASE)


def _all_numbers(s: str) -> set:
    s = re.sub(r"(?<=\d),(?=\d{3})", "", s or "")
    return {m.rstrip("0").rstrip(".") if "." in m else m for m in re.findall(r"\d+(?:\.\d+)?", s)}


def travel_claim_unbacked(seg: str, evidence_texts: List[str]) -> bool:
    """這段在講距離或交通時間，而且裡面的數字（含個位數）在所有讀到的原文裡都找不到。"""
    if not _TRAVEL_RE.search(seg or ""):
        return False
    nums = _all_numbers(seg)
    if not nums:
        return False
    have: set = set()
    for t in evidence_texts:
        have |= _all_numbers(t)
    return not nums <= have


async def verify(call_llm: Callable[..., Awaitable[Dict[str, Any]]], answer: str, evidence: List[str],
                 sources: Optional[List[Dict[str, str]]] = None, user_message: str = "") -> Report:
    segs = split_segments(answer)
    chunks = build_chunks(evidence, sources)
    if not segs or not chunks:
        return Report([Segment(i, s) for i, s in enumerate(segs)], {}, checked=False, error="沒有可查證的內容")
    pack, per_seg = pick_chunks(segs, chunks)
    ev_text = "\n\n".join(f"[{eid}]（來源：{c['source']}）\n{c['text']}" for eid, c in pack.items())
    seg_text = "\n".join(f"S{i + 1}：{s}" for i, s in enumerate(segs))
    res = await call_llm(
        messages=[{"role": "system", "content": _PROMPT},
                  {"role": "user", "content": f"使用者的問題：{user_message[:500]}\n\n原文片段：\n{ev_text}\n\n段落：\n{seg_text}"}],
        temperature=0.0, task_type="reasoning", difficulty_level=3,
    )
    if not (isinstance(res, dict) and res.get("ok")):
        return Report([Segment(i, s) for i, s in enumerate(segs)], pack, checked=False,
                      error=str((res or {}).get("error") or "查證模型沒有回應")[:200])
    judged = _parse(str(res.get("content") or ""), len(segs))
    out: List[Segment] = []
    for i, s in enumerate(segs):
        j = judged.get(i + 1) or {"status": NO_CLAIM, "evidence": [], "fix": ""}
        seg = Segment(i, s, j["status"], [e for e in j["evidence"] if e in pack], j["fix"])
        if seg.status == SUPPORTED:
            cited = [pack[e]["text"] for e in seg.evidence] or [pack[e]["text"] for e in per_seg.get(i, [])]
            if not _numbers_backed(s, cited):   # 程式再核一次：數字必須真的出現在原文
                seg.status, seg.note = UNSUPPORTED, "數字在原文裡找不到"
        if seg.status != CONTRADICTED and travel_claim_unbacked(s, [c["text"] for c in chunks]):
            seg.status, seg.note = UNSUPPORTED, "距離／交通時間沒有根據（不是工具或原文算出來的）"
        if seg.status == CONTRADICTED and not seg.fix:
            seg.note = "和原文不符"
        out.append(seg)
    return Report(out, pack)


# ── 呈現 ──────────────────────────────────────────────────────────────────
def render(answer: str, report: Report) -> str:
    """把查證結果套回回答：矛盾的段落改成依原文更正的版本；沒有來源的段落列在最後；附來源。"""
    if not report.checked or report.claims == 0:
        return answer
    text = answer
    fixed: List[Segment] = []
    for s in report.segments:
        if s.status == CONTRADICTED and s.fix and s.text in text:
            text = text.replace(s.text, f"{s.fix}（🔎 已依來源更正）", 1)
            fixed.append(s)
    unsupported = [s for s in report.segments if s.status == UNSUPPORTED
                   or (s.status == CONTRADICTED and s not in fixed)]
    ok = report.count(SUPPORTED)
    lines = ["", "---", f"🔎 **查證**：{report.claims} 段事實陳述中，{ok} 段對得上這次讀到的原文"
             + (f"，{len(fixed)} 段已依原文更正" if fixed else "")
             + (f"，{len(unsupported)} 段找不到來源" if unsupported else "") + "。"]
    if unsupported:
        lines.append("以下內容在這次讀到的資料裡找不到依據，請自行確認：")
        for s in unsupported[:8]:
            why = f"（{s.note}）" if s.note else ""
            lines.append(f"- {s.text[:120]}{why}")
    cited = []
    for s in report.segments:
        for e in s.evidence:
            src = (report.chunks.get(e) or {}).get("source", "")
            if src and src.startswith("http") and src not in cited:
                cited.append(src)
    if cited:
        lines.append("來源：" + "、".join(cited[:6]))
    return text.rstrip() + "\n" + "\n".join(lines)


def should_verify(answer: str, tool_names: List[str], evidence: List[str], vmode: str) -> bool:
    if vmode == "off" or not evidence:
        return False
    t = (answer or "").strip()
    if not t or t.startswith(("⚠️", "❌", "🛑", "⏳")):
        return False
    if vmode == "always":
        return True
    if not (set(tool_names) & RESEARCH_TOOLS):
        return False   # 只操作電腦、沒讀外部資料：沒有東西可以對照
    return len(split_segments(t)) >= 2


async def verify_and_render(call_llm: Callable[..., Awaitable[Dict[str, Any]]], answer: str, evidence: List[str],
                            sources: Optional[List[Dict[str, str]]], tool_names: List[str], user_message: str = "",
                            settings: Optional[Dict[str, Any]] = None) -> Tuple[str, Optional[Report]]:
    """查證並套回回答；任何錯誤或逾時都回傳原回答（不擋住使用者）。"""
    vmode = mode(settings)
    if not should_verify(answer, tool_names, evidence, vmode):
        return answer, None
    try:
        rep = await asyncio.wait_for(verify(call_llm, answer, evidence, sources, user_message), TIMEOUT_SEC)
    except Exception as e:
        rep = Report([], {}, checked=False, error=f"{type(e).__name__}: {e}"[:200])
    if not rep.checked:
        if _fail_closed(settings):   # 嚴格治理：查證沒完成要明講，不默默照原樣送出
            return answer.rstrip() + FAIL_CLOSED_NOTE, rep
        return answer, rep
    return render(answer, rep), rep


FAIL_CLOSED_NOTE = "\n\n---\n⚠️ 這個回答沒能完成來源查證（嚴格治理模式），裡面的事實請自行核對後再使用。"


def _fail_closed(settings: Optional[Dict[str, Any]]) -> bool:
    try:
        from core import governance
        return governance.fail_closed(settings)
    except Exception:
        return False
