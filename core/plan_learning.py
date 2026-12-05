# -*- coding: utf-8 -*-
"""
讓 AI 自己學會拆任務（不靠關鍵字規則）：

每一輪結束時記下「使用者要求 → AI 拆出的計畫 → 實際成功用到的工具順序 → 結果」。
下次 AI 要拆類似的任務時，把過去「拆對、做成功」的例子與「拆錯、失敗」的教訓一起給它參考，
它就會照成功的拆法、避開失敗的拆法。規則不需要人工補，經驗會自己累積。
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_LOCK = threading.Lock()
_MAX_RECORDS = 400
_ACTION_SKIP = {"memory_list", "memory_save", "memory_forget", "list_windows", "list_installed_software",
                "inspect_accessibility_tree", "app_howto"}  # 純查詢不列進「實際做法」，避免例子太雜


def _path(data_dir: Optional[Path] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / "plans.jsonl"
    from core import runtime_paths as _rp
    return _rp.writable_data_dir("plan_learning") / "plans.jsonl"


def _bigrams(text: str) -> set:
    t = re.sub(r"\s+", "", (text or "").lower())
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) > 1 else ({t} if t else set())


def _similarity(a: str, b: str) -> float:
    x, y = _bigrams(a), _bigrams(b)
    return len(x & y) / len(x | y) if x and y else 0.0


def load(data_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    p = _path(data_dir)
    out: List[Dict[str, Any]] = []
    try:
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        continue
    except Exception:
        pass
    return out


def plan_summary(task_plan: Any) -> Dict[str, Any]:
    steps = []
    for st in getattr(task_plan, "subtasks", None) or []:
        steps.append({"title": str(getattr(st, "title", ""))[:40],
                      "tools": [str(t) for t in (getattr(st, "allocated_tools", None) or [])][:4]})
    return {"goal": str(getattr(task_plan, "inferred_goal", "") or "")[:120],
            "category": str(getattr(task_plan, "category", "") or "")[:40],
            "intent": str(getattr(task_plan, "intent_mode", "") or ""),
            "source": str(getattr(task_plan, "source", "") or ""),
            "steps": steps[:8]}


def _tools_that_worked(tool_steps: List[Dict[str, Any]]) -> List[str]:
    seq: List[str] = []
    for st in tool_steps or []:
        name = str(st.get("tool") or "")
        if not name or name in _ACTION_SKIP or st.get("failed") or st.get("status") not in (None, "DONE"):
            continue
        if not seq or seq[-1] != name:
            seq.append(name)
    return seq[:12]


def record(request: str, task_plan: Any, tool_steps: List[Dict[str, Any]], ok: bool, model: str = "",
           note: str = "", sanitize=lambda s: s, tainted: bool = False, data_dir: Optional[Path] = None,
           seconds: Optional[float] = None) -> None:
    """一輪結束時記下計畫與結果。疑似被提示詞注入的回合不記（避免學到壞的拆法）。"""
    if tainted or not (request or "").strip():
        return
    plan = plan_summary(task_plan)
    if plan["intent"] == "CHAT" and not tool_steps:
        return  # 純聊天不需要拆任務
    rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "request": sanitize(request.strip())[:300],
           "plan": plan, "worked": _tools_that_worked(tool_steps), "ok": bool(ok),
           "model": model, "note": sanitize(note or "")[:160]}
    if isinstance(seconds, (int, float)) and seconds > 0:
        rec["seconds"] = round(float(seconds), 1)   # 這類任務大約要多久（給讀秒／事先估計用）
    with _LOCK:
        p = _path(data_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        rows = load(data_dir) + [rec]
        p.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows[-_MAX_RECORDS:]) + "\n",
                     encoding="utf-8")


def similar(request: str, k: int = 3, min_sim: float = 0.18, data_dir: Optional[Path] = None) -> Dict[str, List[Dict[str, Any]]]:
    rows = load(data_dir)
    scored = sorted(((r, _similarity(request, r.get("request", ""))) for r in rows), key=lambda t: -t[1])
    good = [r for r, s in scored if s >= min_sim and r.get("ok")][:k]
    bad = [r for r, s in scored if s >= min_sim and not r.get("ok")][:k]
    return {"good": good, "bad": bad}


def _fmt_plan(r: Dict[str, Any]) -> str:
    steps = " → ".join(s.get("title", "") for s in (r.get("plan") or {}).get("steps") or []) or "（沒有拆步驟）"
    return steps


def render_for_planner(request: str, data_dir: Optional[Path] = None) -> str:
    sim = similar(request, data_dir=data_dir)
    if not sim["good"] and not sim["bad"]:
        return ""
    lines = ["【你過去拆過類似的任務（自己的經驗，請參考）】"]
    for r in sim["good"]:
        worked = "、".join(r.get("worked") or []) or "（沒有用到工具）"
        lines.append(f"✅ 成功｜要求：「{r['request'][:80]}」｜計畫：{_fmt_plan(r)}｜實際有效的工具順序：{worked}")
    for r in sim["bad"]:
        why = f"｜問題：{r['note']}" if r.get("note") else ""
        lines.append(f"❌ 失敗｜要求：「{r['request'][:80]}」｜計畫：{_fmt_plan(r)}{why}")
    lines.append("照成功的拆法，避開失敗的拆法；情況不同時以使用者這次的要求為準。")
    return "\n".join(lines)
