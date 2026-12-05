# -*- coding: utf-8 -*-
"""
模型自我認識：讓正在回答的模型知道「我是誰、擅長什麼、做不到什麼」。

兩種來源，都不寫死任何模型名稱：
1. 實際能力（查來的）：本機模型直接問 Ollama（能不能呼叫工具、能不能看圖、上下文長度、放不放得進顯示卡）；
   執行中實測到的事實（例如呼叫工具時被拒，系統記成「不支援原生工具呼叫」）。
2. 實際戰績（學來的）：每一輪做完記下「這個模型、這類任務、成功或失敗、花多久、為什麼失敗」，
   累積出擅長與不擅長的類型。

每次呼叫模型時，把「它自己的」能力與戰績附在系統提示最後，讓它在規劃與執行時量力而為：
不擅長的改用更穩的做法、做不到就直接說明，不假裝完成。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

_LOCK = threading.Lock()
_MIN_SAMPLES = 3


def _stats_path(data_dir: Optional[Path] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / "model_stats.json"
    from core import runtime_paths as _rp
    return _rp.writable_data_dir("model_learning") / "model_stats.json"


def load_stats(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    p = _stats_path(data_dir)
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def _save(stats: Dict[str, Any], data_dir: Optional[Path] = None) -> None:
    p = _stats_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def _clean_category(category: str) -> str:
    c = (category or "").strip()
    # 去掉開頭的表情符號，留文字當類別
    while c and not (c[0].isalnum() or "一" <= c[0] <= "鿿"):
        c = c[1:]
    return (c.strip() or "一般任務")[:30]


def record_turn(full_id: str, category: str, ok: bool, seconds: float = 0.0, failure: str = "",
                data_dir: Optional[Path] = None) -> None:
    """一輪做完記下戰績（成功與否、花多久、失敗原因）。"""
    if not full_id or full_id == "none":
        return
    cat = _clean_category(category)
    with _LOCK:
        stats = load_stats(data_dir)
        m = stats.setdefault(full_id, {"categories": {}, "failures": [], "turns": 0})
        c = m["categories"].setdefault(cat, {"ok": 0, "fail": 0, "secs": 0.0})
        c["ok" if ok else "fail"] += 1
        c["secs"] = round(float(c.get("secs") or 0.0) + max(0.0, float(seconds or 0.0)), 1)
        m["turns"] = int(m.get("turns") or 0) + 1
        if not ok and failure:
            m["failures"] = (list(m.get("failures") or []) + [f"{cat}：{failure.strip()[:80]}"])[-10:]
        m["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save(stats, data_dir)


def note_fact(full_id: str, fact: str, data_dir: Optional[Path] = None) -> None:
    """執行中實測到的能力事實（例如「不支援原生工具呼叫」），之後每次都會告訴模型。"""
    if not full_id or not fact:
        return
    with _LOCK:
        stats = load_stats(data_dir)
        m = stats.setdefault(full_id, {"categories": {}, "failures": [], "turns": 0})
        facts = list(m.get("facts") or [])
        if fact not in facts:
            m["facts"] = (facts + [fact])[-8:]
            _save(stats, data_dir)


def strengths_and_weaknesses(full_id: str, data_dir: Optional[Path] = None) -> Dict[str, List[str]]:
    m = load_stats(data_dir).get(full_id) or {}
    good, bad = [], []
    for cat, c in (m.get("categories") or {}).items():
        n = int(c.get("ok") or 0) + int(c.get("fail") or 0)
        if n < _MIN_SAMPLES:
            continue
        rate = int(c.get("ok") or 0) / n
        avg = float(c.get("secs") or 0.0) / n
        label = f"{cat}（{int(c.get('ok') or 0)}/{n} 成功，平均 {avg:.0f} 秒）"
        if rate >= 0.7:
            good.append(label)
        elif rate <= 0.4:
            bad.append(label)
    return {"good": good, "bad": bad, "failures": list(m.get("failures") or [])[-3:],
            "facts": list(m.get("facts") or [])}


def capability_lines(full_id: str, conn: Optional[Dict[str, Any]] = None, is_local: bool = False,
                     classify: Optional[Dict[str, bool]] = None) -> List[str]:
    """查得到的實際能力（本機模型問 Ollama；雲端模型用服務商提供的資訊）。"""
    lines: List[str] = []
    conn = conn or {}
    if is_local:
        try:
            from . import local_model_profile as lmp
            prof = lmp.model_profile(conn.get("base_url", ""), conn.get("model_id", ""))
            if prof.get("tools") is False:
                lines.append("不支援工具呼叫（不能直接操作電腦，只能用文字回答或照格式輸出工具指令）")
            elif prof.get("tools"):
                lines.append("可以呼叫工具")
            if prof.get("vision") is False:
                lines.append("看不懂圖片（截圖對你沒用，請改用 inspect_accessibility_tree 讀文字）")
            elif prof.get("vision"):
                lines.append("看得懂圖片")
            if prof.get("context"):
                lines.append(f"一次能記住的上下文約 {int(prof['context']) // 1000}K tokens（長任務要精簡、分段）")
            fits = lmp.fits_gpu(prof.get("size"), lmp.gpu_vram_bytes())
            if fits is False:
                lines.append("在這台電腦上放不進顯示卡、跑得慢（長回覆容易逾時，回覆要精簡）")
            lines.append("在這台電腦本機執行（資料不外傳）")
        except Exception:
            pass
    else:
        if classify and classify.get("vision"):
            lines.append("看得懂圖片")
        lines.append("雲端模型（回覆較快，但資料會送到服務商）")
    return lines


def render(full_id: str, display_name: str = "", conn: Optional[Dict[str, Any]] = None, is_local: bool = False,
           classify: Optional[Dict[str, bool]] = None, data_dir: Optional[Path] = None) -> str:
    """給模型自己看的一段話：我是誰、能做什麼、做不到什麼、過去哪類任務做得好或不好。"""
    caps = capability_lines(full_id, conn, is_local, classify)
    sw = strengths_and_weaknesses(full_id, data_dir)
    caps = caps + [f for f in sw["facts"] if f not in caps]
    lines = [f"【你自己的能力與限制】你目前是「{display_name or full_id}」。"]
    if caps:
        lines.append("能力：" + "；".join(caps) + "。")
    if sw["good"]:
        lines.append("過去做得好的：" + "、".join(sw["good"][:4]) + "。")
    if sw["bad"]:
        lines.append("過去常做不好的：" + "、".join(sw["bad"][:4]) + "。")
    if sw["failures"]:
        lines.append("最近失敗的原因：" + "；".join(sw["failures"]) + "。")
    lines.append("請依自己的能力規劃：做不到的（例如不能看圖、不能呼叫工具）不要硬做，可以用 ask_other_ai "
                 "請更合適的 AI 幫忙（使用者用智慧路由時直接找，指定模型時系統會先問使用者）；"
                 "會很久沒有輸出的工作（例如產生圖片、影片）先呼叫 declare_long_running_task；"
                 "常做不好的類型先查操作知識、拆小步驟並驗證每一步；真的做不到就直接告訴使用者原因，絕不假裝完成。")
    return "\n".join(lines)
