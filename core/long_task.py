# -*- coding: utf-8 -*-
"""
長時間任務（產生／處理圖片、影片、音訊、渲染等，期間可能很久沒有任何輸出）：

- AI 自己判斷：拆任務時填 long_running，或執行中呼叫 declare_long_running_task 先告訴系統。
  之後這一輪改成「不會因為沒動靜而自動中止」，使用者仍可隨時按停止（緊急停止開關）。
- 系統自己學：某個工具曾經因為太久沒動靜被中止，就記下來；之後再用到它時自動放寬，不再砍掉。
  紀錄存在使用者資料夾，跟用哪個模型（雲端或本機）、哪台電腦無關。
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

TOOL_NAME = "declare_long_running_task"
TOOL_SPEC: Dict[str, Any] = {
    "name": TOOL_NAME,
    "description": "要做一件可能比較久（超過一兩分鐘）或很久都沒有任何輸出的工作之前先呼叫（例如產生或處理圖片、影片、"
                   "音訊、3D、大型渲染、長時間下載、轉檔、跑很久的程式）。同時在回覆裡先用一句話告訴使用者這件事需要比較久。"
                   "呼叫後這一輪不會因為一段時間沒動靜就被系統自動中止，系統會定期向使用者回報還在處理；使用者仍可隨時按停止。",
    "parameters": {"type": "object", "properties": {
        "reason": {"type": "string", "description": "要做什麼、為什麼會很久（給使用者看）"},
        "kind": {"type": "string", "enum": ["image", "video", "audio", "other"],
                 "description": "工作種類：image＝產生／處理圖片、video＝影片，其他填 audio／other"},
        "expected_minutes": {"type": "number", "description": "大約需要幾分鐘（不確定可不填）"}},
        "required": ["reason"]},
}

_LOCK = threading.Lock()


def _path(data_dir: Optional[Path] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / "slow_tools.json"
    from core import runtime_paths as _rp
    return _rp.writable_data_dir("model_learning") / "slow_tools.json"


def load(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    p = _path(data_dir)
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def mark_slow(tools: Iterable[str], idle_seconds: float = 0.0, data_dir: Optional[Path] = None) -> None:
    """這些工具這次因為太久沒動靜被中止 → 記下來，下次不再自動中止。"""
    names = [t for t in tools if t and t != TOOL_NAME]
    if not names:
        return
    with _LOCK:
        d = load(data_dir)
        for t in names:
            r = d.setdefault(t, {"timeouts": 0})
            r["timeouts"] = int(r.get("timeouts") or 0) + 1
            r["last_idle_sec"] = round(float(idle_seconds or 0.0), 1)
            r["last"] = time.strftime("%Y-%m-%d %H:%M:%S")
        p = _path(data_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def is_slow(tool: str, data_dir: Optional[Path] = None) -> bool:
    return tool in load(data_dir)


def any_slow(tools: Iterable[str], data_dir: Optional[Path] = None) -> Optional[str]:
    known = load(data_dir)
    return next((t for t in tools if t in known), None)


def declare(turn_state: Dict[str, Any], reason: str, expected_minutes: Any = None) -> str:
    """AI 宣告長時間任務：這一輪改成不主動中止。"""
    turn_state["long"] = True
    turn_state["reason"] = (reason or "長時間工作").strip()[:120]
    try:
        mins = float(expected_minutes) if expected_minutes not in (None, "") else None
    except Exception:
        mins = None
    turn_state["expected_minutes"] = mins
    return json.dumps({"ok": True, "long_running": True,
                       "message": "已切換成長時間任務模式：這一輪不會因為沒動靜而自動中止，使用者仍可隨時按停止。"
                                  "請直接開始工作，完成後確認成果（例如圖片／影片檔真的產生了）。"},
                      ensure_ascii=False)


def notice(reason: str, expected_minutes: Any = None) -> str:
    eta = f"（預估約 {expected_minutes:g} 分鐘）" if isinstance(expected_minutes, (int, float)) and expected_minutes else ""
    return f"⏳ 長時間任務：{reason}{eta}。這段期間沒有畫面更新是正常的，不會自動中止；要停請按停止。"
