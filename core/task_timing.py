# -*- coding: utf-8 -*-
"""
讀秒與「依完成時間自動調整的上限」（像 Claude Code 那樣：做事時一直顯示已經過幾秒）。

- 每次工具、模型回應、整輪任務做完，都記下實際花了幾秒（只記數字，不記內容）。
- 上限時長跟「過去完成時間的中位數」有關：通常 5 秒做完的工具，40 秒沒動靜就該提醒；
  通常要 3 分鐘的工具，就不該在 2 分鐘時當成卡住。資料不夠時用預設值（120 秒）。
- 一段時間內常常撞到上限（例如 30 分鐘內 3 次），代表最近的工作普遍比較久 →
  下一輪一開始就先告訴使用者「可能要超過 2 分鐘」，直接用不限時＋定期回報的方式做。
- 類似的任務過去通常要多久（plan_learning 的紀錄），也拿來事先估計。

紀錄存在使用者資料夾，跟用哪個模型（雲端或本機）、哪台電腦無關，越用越準。
"""
from __future__ import annotations

import json
import os
import statistics
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

_LOCK = threading.Lock()
_KEEP = 30                       # 每個工具／模型保留最近幾次
_MIN_SAMPLES = 3                 # 至少幾次才相信中位數
FACTOR = float(os.environ.get("SYNTRA_TIMEOUT_MEDIAN_FACTOR", "3"))   # 上限 = 中位數 × 幾倍
TOOL_FLOOR_SEC = 30.0            # 工具上限最少 30 秒（太短會一直提醒）
CEIL_SEC = 1800.0                # 最多 30 分鐘（之後一律是不限時＋定期回報）
FREQUENT_WINDOW_SEC = float(os.environ.get("SYNTRA_FREQUENT_TIMEOUT_WINDOW_SEC", "1800"))
FREQUENT_COUNT = int(os.environ.get("SYNTRA_FREQUENT_TIMEOUT_COUNT", "3"))


def enabled() -> bool:
    return os.environ.get("SYNTRA_TASK_TIMING", "1") != "0"


def _path(data_dir: Optional[Path] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / "task_timing.json"
    from core import runtime_paths as _rp
    return _rp.writable_data_dir("model_learning") / "task_timing.json"


def load(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    p = _path(data_dir)
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save(d: Dict[str, Any], data_dir: Optional[Path] = None) -> None:
    p = _path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def _median(xs: List[float]) -> Optional[float]:
    xs = [float(x) for x in xs if isinstance(x, (int, float)) and x >= 0]
    return statistics.median(xs) if len(xs) >= _MIN_SAMPLES else None


def record(kind: str, names: Iterable[str], seconds: float, data_dir: Optional[Path] = None) -> None:
    """kind: "tool" 或 "llm"；names: 工具名稱或模型 id。"""
    names = [str(n) for n in names if n]
    if not enabled() or not names or seconds is None or seconds < 0:
        return
    with _LOCK:
        d = load(data_dir)
        bucket = d.setdefault(kind, {})
        for n in names:
            arr = bucket.setdefault(n, [])
            arr.append(round(float(seconds), 2))
            del arr[:-_KEEP]
        _save(d, data_dir)


def median_for(kind: str, names: Iterable[str], data_dir: Optional[Path] = None) -> Optional[float]:
    """幾個名稱中最慢的那個中位數（一批同時跑的工具，要等最慢的）。"""
    bucket = load(data_dir).get(kind) or {}
    meds = [m for m in (_median(bucket.get(str(n)) or []) for n in names) if m is not None]
    return max(meds) if meds else None


def limit_for(kind: str, names: Iterable[str], default: float, data_dir: Optional[Path] = None) -> float:
    """
    這一步多久沒動靜才算「需要比較多時間」：
    - 工具：中位數 × FACTOR，最少 30 秒（比平常慢很多就提早告訴使用者；平常就很久的不會被當成卡住）。
    - 模型回應：最少用預設值（雲端沒回應會自動重試，不要比原本更早重試），平常就慢的模型放寬。
    """
    if not default or default <= 0:
        return default
    med = median_for(kind, names, data_dir) if enabled() else None
    if med is None:
        return float(default)
    lim = med * FACTOR
    floor = min(TOOL_FLOOR_SEC, float(default)) if kind == "tool" else float(default)
    return float(min(CEIL_SEC, max(floor, lim)))


def note_trigger(kind: str = "", data_dir: Optional[Path] = None) -> None:
    """撞到上限一次（不論後來是延長還是重試）。"""
    if not enabled():
        return
    with _LOCK:
        d = load(data_dir)
        arr = d.setdefault("triggers", [])
        arr.append({"t": time.time(), "kind": kind})
        del arr[:-50]
        _save(d, data_dir)


def recent_triggers(window_sec: float = FREQUENT_WINDOW_SEC, data_dir: Optional[Path] = None,
                    now: Optional[float] = None) -> int:
    now = time.time() if now is None else now
    return sum(1 for e in load(data_dir).get("triggers") or []
               if isinstance(e, dict) and now - float(e.get("t") or 0) <= window_sec)


def frequently_over_limit(data_dir: Optional[Path] = None, now: Optional[float] = None) -> bool:
    return recent_triggers(FREQUENT_WINDOW_SEC, data_dir, now) >= FREQUENT_COUNT


def expected_turn_seconds(request: str, data_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """類似的任務過去通常花多久（中位數）；資料不夠回傳 None。"""
    try:
        from core import plan_learning
        sim = plan_learning.similar(request, k=8, data_dir=data_dir)
        secs = [float(r["seconds"]) for r in sim["good"] + sim["bad"] if isinstance(r.get("seconds"), (int, float))]
    except Exception:
        return None
    med = _median(secs)
    return {"median": med, "n": len(secs)} if med is not None else None


def fmt(seconds: float) -> str:
    sec = max(0, int(round(seconds or 0)))
    return f"{sec} 秒" if sec < 60 else f"{sec // 60} 分 {sec % 60} 秒"


def upfront_plan(request: str, default: float, data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """
    一輪開始前判斷：要不要先告訴使用者這次會比較久（直接用不限時＋定期回報）。
    回傳 {"expect_long": bool, "message": str, "expected": 秒數或 None}
    """
    if not enabled():
        return {"expect_long": False, "expected": None, "message": ""}
    exp =expected_turn_seconds(request, data_dir)
    expected = exp["median"] if exp else None
    if expected is not None and default and expected > default:
        return {"expect_long": True, "expected": expected,
                "message": f"⏳ 類似的工作過去通常要 {fmt(expected)}（{exp['n']} 次的中位數），會超過 {fmt(default)}；"
                           "這次直接改成不限時間，做的期間會定期回報進度，要停請按停止。"}
    if default and frequently_over_limit(data_dir):
        return {"expect_long": True, "expected": expected,
                "message": f"⏳ 最近的工作常常需要超過 {fmt(default)}，這次可能也會比較久；"
                           "已直接改成不限時間，做的期間會定期回報進度，要停請按停止。"}
    return {"expect_long": False, "expected": expected, "message": ""}
