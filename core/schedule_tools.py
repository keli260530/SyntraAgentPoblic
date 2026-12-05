# -*- coding: utf-8 -*-
"""
自主排程工具（Schedule Tools）：讓代理依使用者指令自主建立、調整、查看與回報排程任務。
- 時間：幾分鐘後、指定時間、每 N 分鐘、或 cron（每天／平日／每週幾／每月幾號都由 AI 自行換成 cron）
- 做事能力：完成標準（done_when）、失敗自動重試、達成目標自動停止、執行紀錄可回顧
"""
from __future__ import annotations

import datetime
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from .schedule_manager import ScheduleManager, RESULT_STATUSES
from . import schedule_recurrence as _rec

_TIMING_PROPS: Dict[str, Any] = {
    "delay_minutes": {"type": "number", "description": "幾分鐘後第一次執行（例如 10 或 0.5）；與 run_at 擇一"},
    "run_at": {"type": "string", "description": "第一次執行時間，如 '2026-11-17 14:30'、'14:30'、'明天 09:00'"},
    "interval_minutes": {"type": "integer", "description": "固定間隔重複：每幾分鐘一次"},
    "cron": {"type": "string", "description": "依日曆重複時用標準 5 欄位 cron「分 時 日 月 週」（週 0/7=日、1=一）。例：每天9點 '0 9 * * *'、平日18:30 '30 18 * * 1-5'、每週一三五 '0 8 * * 1,3,5'、每月1號 '0 10 1 * *'、每2小時 '0 */2 * * *'"},
    "end_at": {"type": "string", "description": "到這個時間後不再執行（格式同 run_at），可省略"},
    "max_runs": {"type": "integer", "description": "最多執行幾次後自動停止，可省略"},
}

_EVENT_PROP: Dict[str, Any] = {
    "event": {
        "type": "object",
        "description": (
            "改成「某件事發生時」才執行（不用填時間）。type 擇一："
            "file（folder 資料夾、pattern 如 *.pdf、actions 如 [\"created\"]、recursive）＝資料夾出現／修改檔案；"
            "process_exit / process_start（process 如 python.exe，可加 cmdline_contains 如 train.py）＝程式結束／啟動；"
            "window（title_contains）＝出現某標題的視窗；network（name）＝連上某 Wi-Fi／網路；"
            "display（monitors_at_least）＝接上外接螢幕；notification（app、keyword）＝Windows 跳出符合的通知；"
            "idle（minutes）＝使用者離開電腦滿幾分鐘（適合背景維護、跑測試、整理）；"
            "user_return（away_minutes）＝使用者離開至少幾分鐘後回來（適合回歸簡報：摘要離開期間的變化）。"
            "可加 cooldown_seconds（預設 60）避免連續觸發。觸發的檔案／程式／通知內容會自動附在執行指示裡。"
        ),
        "properties": {
            "type": {"type": "string", "enum": ["file", "process_exit", "process_start", "window", "network", "display", "notification", "idle", "user_return"]},
            "folder": {"type": "string"}, "pattern": {"type": "string"},
            "actions": {"type": "array", "items": {"type": "string", "enum": ["created", "modified", "deleted"]}},
            "recursive": {"type": "boolean"}, "process": {"type": "string"}, "cmdline_contains": {"type": "string"},
            "title_contains": {"type": "string"}, "name": {"type": "string"},
            "monitors_at_least": {"type": "integer"}, "app": {"type": "string"}, "keyword": {"type": "string"},
            "minutes": {"type": "number"}, "away_minutes": {"type": "number"},
            "cooldown_seconds": {"type": "number"},
        },
        "required": ["type"],
    },
}

_EXEC_PROPS: Dict[str, Any] = {
    "done_when": {"type": "string", "description": "完成標準／停止條件：怎樣算這次做完，或達到什麼就整個排程停止（例如『價格低於 500 就通知並停止』）"},
    "max_retries": {"type": "integer", "description": "失敗時自動重試幾次（預設 1）"},
    "retry_delay_minutes": {"type": "number", "description": "失敗後幾分鐘重試（預設 5）"},
    "catch_up": {"type": "string", "enum": ["once", "skip"], "description": "程式關著時錯過的處理：once=開機後補跑一次（預設）；skip=跳過等下一次（適合只在當下有意義的任務）"},
}

TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "create_schedule",
        "description": (
            "使用者要求「之後／幾分鐘後／指定時間／每天／每週／定期／直到某條件成立前一直」做某事時，自主建立排程。"
            "prompt 要寫成時間到時可獨立執行的完整指令（含要用的軟體、檔案、網址、要回報什麼）；"
            "有判斷條件時填 done_when。日曆型週期用 cron，固定間隔用 interval_minutes，只做一次設 one_shot=true。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "排程簡短標題"},
                "prompt": {"type": "string", "description": "時間到時要自動執行的完整指令"},
                "one_shot": {"type": "boolean", "description": "只執行一次（未提供 cron／interval_minutes 時預設 true）"},
                **_TIMING_PROPS,
                **_EVENT_PROP,
                **_EXEC_PROPS,
            },
            "required": ["name", "prompt"],
        },
    },
    {
        "name": "list_schedules",
        "description": "查看目前所有排程（週期、下次執行時間、啟用狀態、上次結果）。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "get_schedule_history",
        "description": "查看某個排程最近的執行紀錄（每次的時間、結果、摘要），用來比較變化或找出失敗原因。",
        "parameters": {
            "type": "object",
            "properties": {
                "sched_id": {"type": "string", "description": "排程 ID"},
                "limit": {"type": "integer", "description": "最多幾筆（預設 10）"},
            },
            "required": ["sched_id"],
        },
    },
    {
        "name": "update_schedule",
        "description": "修改既有排程：內容、時間／週期、完成標準、重試，或暫停（enabled=false）／恢復（enabled=true）。只填要改的欄位。",
        "parameters": {
            "type": "object",
            "properties": {
                "sched_id": {"type": "string", "description": "排程 ID"},
                "name": {"type": "string"},
                "prompt": {"type": "string"},
                "enabled": {"type": "boolean", "description": "false=暫停、true=恢復"},
                "one_shot": {"type": "boolean"},
                **_TIMING_PROPS,
                **_EVENT_PROP,
                **_EXEC_PROPS,
            },
            "required": ["sched_id"],
        },
    },
    {
        "name": "run_schedule_now",
        "description": "讓某個排程盡快執行一次（目前這一輪結束、系統有空檔就會開始），不影響之後的週期。",
        "parameters": {
            "type": "object",
            "properties": {"sched_id": {"type": "string", "description": "排程 ID"}},
            "required": ["sched_id"],
        },
    },
    {
        "name": "report_schedule_result",
        "description": "排程自動執行時，做完後回報這次結果。status：success／failed（會自動重試）／partial／skipped／goal_reached（完成標準已達成，排程停止）。",
        "parameters": {
            "type": "object",
            "properties": {
                "sched_id": {"type": "string", "description": "排程 ID（排程指示裡有寫）"},
                "status": {"type": "string", "enum": ["success", "failed", "partial", "skipped", "goal_reached"]},
                "summary": {"type": "string", "description": "一兩句這次的結果（下次執行時會看到，用來接續進度）"},
            },
            "required": ["sched_id", "status", "summary"],
        },
    },
    {
        "name": "delete_schedule",
        "description": "依排程 ID 刪除不需要的排程任務（只想暫停請用 update_schedule enabled=false）。",
        "parameters": {
            "type": "object",
            "properties": {"sched_id": {"type": "string", "description": "要刪除的排程 ID"}},
            "required": ["sched_id"],
        },
    },
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"list_schedules", "get_schedule_history"}
_VAGUE_REJECTED: set = set()  # 已經因為摘要太籠統退回過的「排程:執行」組合


def parse_run_at(run_at: str, now_dt: Optional[datetime.datetime] = None) -> Optional[float]:
    """將常見時間字串（'YYYY-MM-DD HH:MM', ISO, 'HH:MM', '明天 09:00', '下午3點'）轉為 Unix timestamp。"""
    raw = (run_at or "").strip()
    if not raw:
        return None
    now_dt = now_dt or datetime.datetime.now()

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.datetime.strptime(raw, fmt).timestamp()
        except ValueError:
            pass
    try:
        return datetime.datetime.fromisoformat(raw).timestamp()
    except ValueError:
        pass

    m_hm = re.search(r"(\d{1,2})\s*[:：點]\s*(\d{1,2})?", raw)
    if m_hm:
        hh = int(m_hm.group(1))
        mm = int(m_hm.group(2) or 0)
        if "半" in raw[m_hm.end():m_hm.end() + 2] and not m_hm.group(2):
            mm = 30
        low = raw.lower()
        if ("下午" in raw or "晚上" in raw or "傍晚" in raw or "pm" in low) and hh < 12:
            hh += 12
        if ("中午" in raw) and hh < 6:
            hh += 12
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            target = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if "明天" in raw or "明日" in raw:
                target += datetime.timedelta(days=1)
            elif "後天" in raw:
                target += datetime.timedelta(days=2)
            elif target <= now_dt:
                target += datetime.timedelta(days=1)
            return target.timestamp()
    return None


def _fmt_ts(ts: Optional[float]) -> Optional[str]:
    if not ts:
        return None
    return datetime.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")


def _err(msg: str) -> Tuple[str, None]:
    return json.dumps({"ok": False, "error": msg}, ensure_ascii=False), None


def _compact(t: Dict[str, Any]) -> Dict[str, Any]:
    """給 AI 看的精簡版（不倒出整份歷史，省 token）。"""
    return {
        "id": t["id"],
        "name": t.get("name"),
        "prompt": t.get("prompt"),
        "repeat": _rec.describe(t),
        "enabled": t.get("enabled"),
        "status": t.get("status"),
        "next_run": _fmt_ts(t.get("next_run")) if t.get("enabled") else None,
        "done_when": t.get("done_when") or None,
        "run_count": t.get("run_count"),
        "max_runs": t.get("max_runs"),
        "end_at": _fmt_ts(t.get("end_at")),
        "last_run": _fmt_ts(t.get("last_run")),
        "last_status": t.get("last_status") or None,
        "last_summary": t.get("last_summary") or None,
    }


def _timing_args(args: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
    """把時間相關參數轉成 ScheduleManager 欄位；格式錯誤時回傳錯誤訊息（不默默用預設值）。"""
    out: Dict[str, Any] = {}
    if args.get("run_at"):
        ts = parse_run_at(str(args["run_at"]))
        if ts is None:
            return {}, f"看不懂開始時間「{args['run_at']}」，請改用 'YYYY-MM-DD HH:MM' 格式"
        out["start_at"] = ts
    elif args.get("delay_minutes") is not None:
        try:
            out["start_at"] = time.time() + max(5.0, float(args["delay_minutes"]) * 60.0)
        except (TypeError, ValueError):
            return {}, f"delay_minutes 不是數字：{args['delay_minutes']}"
    if args.get("cron"):
        err = _rec.validate_cron(str(args["cron"]))
        if err:
            return {}, f"cron 格式錯誤：{err}"
        out["cron"] = str(args["cron"]).strip()
    if args.get("interval_minutes") is not None:
        try:
            out["interval_minutes"] = max(1, int(float(args["interval_minutes"])))
        except (TypeError, ValueError):
            return {}, f"interval_minutes 不是數字：{args['interval_minutes']}"
    if args.get("end_at"):
        ts = parse_run_at(str(args["end_at"]))
        if ts is None:
            return {}, f"看不懂結束時間「{args['end_at']}」"
        out["end_at"] = ts
    if args.get("max_runs") is not None:
        try:
            out["max_runs"] = max(1, int(args["max_runs"]))
        except (TypeError, ValueError):
            return {}, "max_runs 必須是正整數"
    return out, None


def _exec_args(args: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if args.get("done_when") is not None:
        out["done_when"] = str(args["done_when"]).strip()
    for k, cast in (("max_retries", int), ("retry_delay_minutes", float)):
        if args.get(k) is not None:
            try:
                out[k] = cast(args[k])
            except (TypeError, ValueError):
                pass
    if args.get("catch_up") in ("once", "skip"):
        out["catch_up"] = args["catch_up"]
    return out


async def run_tool(name: str, args: Dict[str, Any], manager: Optional[ScheduleManager] = None,
                   user_message: str = "") -> Tuple[str, Optional[str]]:
    mgr = manager or ScheduleManager()
    args = args or {}
    sid = str(args.get("sched_id") or "").strip()

    if name == "list_schedules":
        items = [_compact(t) for t in mgr.list_schedules()]
        return json.dumps({"ok": True, "schedules": items}, ensure_ascii=False), None

    if name == "get_schedule_history":
        t = mgr.get_schedule(sid)
        if not t:
            return _err(f"找不到排程 {sid}")
        limit = max(1, min(20, int(args.get("limit") or 10)))
        hist = [{
            "finished": _fmt_ts(h.get("finished")),
            "status": h.get("status"),
            "summary": h.get("summary"),
            "attempt": h.get("attempt"),
            "verified": h.get("verified"),
        } for h in (t.get("history") or [])[-limit:]]
        return json.dumps({"ok": True, "schedule": _compact(t), "history": hist}, ensure_ascii=False), None

    if name == "delete_schedule":
        ok = mgr.delete_schedule(sid)
        return json.dumps({"ok": ok, "deleted_id": sid}, ensure_ascii=False), None

    if name == "run_schedule_now":
        if not mgr.request_run_now(sid):
            return _err(f"找不到排程 {sid}")
        return json.dumps({"ok": True, "message": "已排入，系統有空檔就會執行（目前這一輪結束後）"}, ensure_ascii=False), None

    if name == "report_schedule_result":
        status = str(args.get("status") or "").strip()
        if status not in RESULT_STATUSES:
            return _err(f"status 必須是 {', '.join(RESULT_STATUSES)} 其中之一")
        summary = str(args.get("summary") or "").strip()
        # 結果摘要是使用者唯一看得到的東西：「已成功查詢」這種空話退回一次，要求寫出實際內容
        # （只看長度與有沒有數字，不比對特定字眼；同一次執行只退回一次，避免卡住）
        if status in ("success", "partial", "goal_reached") and len(summary) < 20 \
                and not any(ch.isdigit() for ch in summary):
            cur = ((mgr.get_schedule(sid) or {}).get("current_run") or {}).get("run_id") or ""
            key = f"{sid}:{cur}"
            if cur and key not in _VAGUE_REJECTED:  # 只在排程自動執行中檢查
                _VAGUE_REJECTED.add(key)
                return _err("summary 太籠統：請寫出這次的具體結果（查到的內容、數值、檔案內容等），"
                            "使用者只看得到這段；寫好後再呼叫一次 report_schedule_result")
        res = mgr.report_result(sid, status, summary)
        return json.dumps(res, ensure_ascii=False), None

    if name == "update_schedule":
        if not mgr.get_schedule(sid):
            return _err(f"找不到排程 {sid}")
        timing, err = _timing_args(args)
        if err:
            return _err(err)
        fields: Dict[str, Any] = {**_exec_args(args)}
        for k in ("cron", "interval_minutes", "end_at", "max_runs"):
            if k in timing:
                fields[k] = timing[k]
        if args.get("cron") == "":
            fields["cron"] = ""
        if args.get("one_shot") is not None:
            fields["one_shot"] = bool(args["one_shot"])
        if isinstance(args.get("event"), dict):
            fields["event"] = args["event"]
        try:
            ok = mgr.update_schedule(
                sid,
                name=args.get("name"),
                prompt=args.get("prompt"),
                enabled=args.get("enabled") if isinstance(args.get("enabled"), bool) else None,
                next_run=timing.get("start_at"),
                **fields,
            )
        except ValueError as e:
            return _err(str(e))
        t = mgr.get_schedule(sid)
        return json.dumps({"ok": ok, "schedule": _compact(t) if t else None}, ensure_ascii=False), None

    if name == "create_schedule":
        title = str(args.get("name") or "排程任務").strip()
        prompt = str(args.get("prompt") or "").strip()
        if not prompt:
            return _err("缺少要執行的任務內容 (prompt)")
        timing, err = _timing_args(args)
        if err:
            return _err(err)
        event = args.get("event") if isinstance(args.get("event"), dict) else None
        repeating = bool(timing.get("cron")) or "interval_minutes" in timing or bool(event)
        one_shot = bool(args["one_shot"]) if args.get("one_shot") is not None else not repeating
        if event:
            one_shot = False
        if one_shot and "start_at" not in timing and not timing.get("cron"):
            # 單次又沒給時間：用 interval 當延遲（舊行為），都沒有就 60 分鐘後
            timing["start_at"] = time.time() + timing.get("interval_minutes", 60) * 60
        try:
            task = mgr.add_schedule(
                name=title,
                prompt=prompt,
                interval_minutes=timing.get("interval_minutes", 60),
                start_at=timing.get("start_at"),
                one_shot=one_shot,
                cron=timing.get("cron"),
                end_at=timing.get("end_at"),
                max_runs=timing.get("max_runs"),
                request="" if str(user_message).startswith("⏰ [定時排程") else user_message,
                event=event,
                **_exec_args(args),
            )
        except ValueError as e:
            return _err(str(e))
        return json.dumps({
            "ok": True,
            "schedule": _compact(task),
            "next_run_local": _fmt_ts(task.get("next_run")),
            "one_shot": one_shot,
        }, ensure_ascii=False), None

    return _err(f"未知排程工具：{name}")
