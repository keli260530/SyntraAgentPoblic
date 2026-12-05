# -*- coding: utf-8 -*-
"""
排程執行引擎（與介面無關，桌面版與無介面模式都能用）：
- tick()：找出到期排程，忙碌時等待空檔（不插隊、不蓋掉使用者正在打的字），一次只跑一個
- build_run_prompt()：把任務、完成標準、前幾次的執行結果組成這一輪給 AI 的指示，
  讓 AI 接續上次進度、自己判斷是否達成並用 report_schedule_result 回報
任務要怎麼做完全交給 AI 與既有工具，這裡不寫死任何任務步驟。
"""
from __future__ import annotations

import datetime
from typing import Any, Callable, Dict, List, Optional

from .schedule_manager import ScheduleManager
from . import schedule_recurrence as _rec

_STATUS_LABEL = {
    "success": "✅ 完成",
    "failed": "❌ 失敗",
    "goal_reached": "🎯 已達成目標",
    "skipped": "⏭ 略過",
    "partial": "◐ 部分完成",
    "cancelled": "⏹ 被停止",
    "interrupted": "⚠️ 中斷",
}
HISTORY_IN_PROMPT = 3


def status_label(status: str) -> str:
    return _STATUS_LABEL.get(status or "", status or "")


def _fmt(ts: Optional[float]) -> str:
    if not ts:
        return "—"
    return datetime.datetime.fromtimestamp(float(ts)).strftime("%m-%d %H:%M")


def build_run_prompt(task: Dict[str, Any], run: Dict[str, Any]) -> str:
    sid = task["id"]
    lines: List[str] = []
    n = run.get("number", 1)
    attempt = run.get("attempt", 1)
    head = f"⏰ [定時排程自動執行: {task.get('name', '未命名排程')}]（排程 ID：{sid}，第 {n} 次"
    if attempt > 1:
        head += f"，失敗後第 {attempt - 1} 次重試"
    head += "）"
    lines.append(head)

    scheduled, started = run.get("scheduled"), run.get("started")
    if scheduled and started and started - scheduled > 5 * 60:
        late_min = int((started - scheduled) // 60)
        lines.append(f"原定 {_fmt(scheduled)} 執行，實際延後約 {late_min} 分鐘（程式關閉或忙碌），請以現在的狀況為準。")

    if run.get("event"):
        from .schedule_events import format_event_for_prompt
        lines.append(format_event_for_prompt(run["event"]))
    lines.append(f"【任務】{task.get('prompt', '').strip()}")
    req = str(task.get("request") or "").strip()
    if req and req != task.get("prompt", "").strip():
        lines.append(f"【使用者當初的原話】{req}（任務內容以這句為準，例如要怎麼回報、回報什麼）")
    if task.get("done_when"):
        lines.append(f"【完成標準】{task['done_when']}")

    hist = [h for h in (task.get("history") or []) if h.get("status") != "skipped"][-HISTORY_IN_PROMPT:]
    if hist:
        lines.append("【前幾次執行結果】（請接續進度，已做過且沒變化的事不要重做；有變化時重點說明差異）")
        for h in hist:
            lines.append(f"- {_fmt(h.get('finished'))} {status_label(h.get('status'))}：{h.get('summary') or '（無摘要）'}")

    lines.append(
        f"做完後請呼叫 report_schedule_result（sched_id=\"{sid}\"），依實際結果填 status："
        "success（這次完成）、failed（做不到，會自動重試）、partial（只完成一部分）、skipped（這次不需要做），"
        "或 goal_reached（完成標準已達成、以後不用再執行，排程會自動停止），summary 寫這次的具體結果（查到的內容、數字、檔案內容等，不是只寫「已完成」）。"
        "最後給使用者的回覆也要直接寫出結果本身。檔案路徑請逐字照抄上面寫的路徑，不要自行改寫。"
        "若發現時間或內容需要調整，可用 update_schedule 修改。"
    )
    return "\n".join(lines)


def tick(
    manager: ScheduleManager,
    busy_reason: Callable[[], Optional[str]],
    dispatch: Callable[[Dict[str, Any], Dict[str, Any], str], bool],
) -> Optional[Dict[str, Any]]:
    """
    檢查一次到期排程。
    - busy_reason()：目前不能跑的原因（代理執行中、輸入框有草稿、緊急停止…），可以跑時回傳 None
    - dispatch(task, run, prompt)：真正送出這一輪；回傳 False 代表沒送出（會撤銷開始狀態）
    回傳這次啟動的排程（沒有就 None）。一次只啟動一個，其餘留到下次輪詢。
    """
    due = manager.get_due_schedules()
    if not due:
        return None
    if manager.any_running():
        for t in due:
            manager.mark_waiting(t["id"], "等待前一個排程完成")
        return None
    reason = busy_reason()
    if reason:
        for t in due:
            manager.mark_waiting(t["id"], reason)
        return None
    task = due[0]
    return start(manager, task, dispatch)


def start(
    manager: ScheduleManager,
    task: Dict[str, Any],
    dispatch: Callable[[Dict[str, Any], Dict[str, Any], str], bool],
    agent_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    run = manager.begin_run(task["id"], agent_id=agent_id)
    if not run:
        return None
    fresh = manager.get_schedule(task["id"]) or task
    prompt = build_run_prompt(fresh, run)
    ok = False
    try:
        ok = bool(dispatch(fresh, run, prompt))
    except Exception as e:
        manager.finish_run(task["id"], run["run_id"], ok=False, reply=f"送出失敗：{e}")
        return None
    if not ok:
        manager.finish_run(task["id"], run["run_id"], ok=False, reply="無法送出這一輪")
        return None
    return {"task": fresh, "run": run}


def summarize_for_ui(task: Dict[str, Any]) -> Dict[str, str]:
    """排程卡片要顯示的文字。"""
    if task.get("status") == "running":
        state = "⏳ 執行中"
    elif task.get("status") == "waiting" and task.get("enabled"):
        state = f"⌛ 等待中（{task.get('wait_reason') or '忙碌'}）"
    elif not task.get("enabled"):
        state = "已停用" if not task.get("last_status") else f"已結束｜上次 {status_label(task['last_status'])}"
    elif isinstance(task.get("event"), dict) and float(task.get("next_run") or 0) >= _rec.EVENT_IDLE_TS:
        state = "等待事件發生"
    else:
        state = f"下次 {_fmt(task.get('next_run'))}"
        if task.get("retry_count"):
            state += f"（重試 {task['retry_count']}/{task.get('max_retries', 0)}）"
    sub = f"{_rec.describe(task)} | {state}"
    tip_lines = [task.get("prompt", "")]
    if task.get("done_when"):
        tip_lines.append(f"完成標準：{task['done_when']}")
    if task.get("last_status"):
        tip_lines.append(f"上次（{_fmt(task.get('last_run'))}）{status_label(task['last_status'])}：{task.get('last_summary') or ''}")
    return {"subtitle": sub, "tooltip": "\n".join(x for x in tip_lines if x)}
