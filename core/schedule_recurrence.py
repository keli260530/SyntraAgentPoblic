# -*- coding: utf-8 -*-
"""
排程週期計算（通用、不寫死任何任務）：
- interval：每 N 分鐘
- cron：標準 5 欄位 cron 運算式「分 時 日 月 週」，支援 * , - / 與 0/7＝週日
  例：每天 09:00 → "0 9 * * *"；平日 18:30 → "30 18 * * 1-5"；每月 1 號 → "0 8 1 * *"
  自然語言 → cron 的轉換交給 AI，這裡只做精確計算。
"""
from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

_FIELD_RANGES: List[Tuple[int, int]] = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
_FIELD_NAMES = ["分", "時", "日", "月", "週"]
_MONTH_ALIASES = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_DOW_ALIASES = {d: i for i, d in enumerate(["sun", "mon", "tue", "wed", "thu", "fri", "sat"])}
_MACROS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}


class CronError(ValueError):
    pass


def _parse_value(tok: str, idx: int) -> int:
    t = tok.strip().lower()
    if idx == 3 and t in _MONTH_ALIASES:
        return _MONTH_ALIASES[t]
    if idx == 4 and t in _DOW_ALIASES:
        return _DOW_ALIASES[t]
    try:
        return int(t)
    except ValueError:
        raise CronError(f"{_FIELD_NAMES[idx]}欄位無法解析：{tok}")


def _parse_field(expr: str, idx: int) -> Tuple[Set[int], bool]:
    """回傳 (允許值集合, 是否為 * 不限制)。"""
    lo, hi = _FIELD_RANGES[idx]
    values: Set[int] = set()
    unrestricted = expr.strip() == "*"
    for part in expr.split(","):
        part = part.strip()
        if not part:
            raise CronError(f"{_FIELD_NAMES[idx]}欄位有空白項目")
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            try:
                step = int(step_s)
            except ValueError:
                raise CronError(f"{_FIELD_NAMES[idx]}欄位間隔無法解析：{step_s}")
            if step <= 0:
                raise CronError(f"{_FIELD_NAMES[idx]}欄位間隔必須大於 0")
        if part in ("*", ""):
            start, end = lo, hi
        elif "-" in part:
            a, b = part.split("-", 1)
            start, end = _parse_value(a, idx), _parse_value(b, idx)
        else:
            start = _parse_value(part, idx)
            end = hi if step > 1 else start
        if start < lo or end > hi or start > end:
            raise CronError(f"{_FIELD_NAMES[idx]}欄位超出範圍 {lo}-{hi}：{part}")
        values.update(range(start, end + 1, step))
    if idx == 4 and 7 in values:  # 7 也代表週日
        values.discard(7)
        values.add(0)
    return values, unrestricted


class CronSpec:
    def __init__(self, expr: str):
        raw = (expr or "").strip()
        raw = _MACROS.get(raw.lower(), raw)
        fields = raw.split()
        if len(fields) != 5:
            raise CronError("cron 需要 5 個欄位：分 時 日 月 週（例如 \"0 9 * * 1-5\"）")
        self.expr = raw
        parsed = [_parse_field(f, i) for i, f in enumerate(fields)]
        self.minutes, _ = parsed[0]
        self.hours, _ = parsed[1]
        self.days, self.dom_any = parsed[2]
        self.months, _ = parsed[3]
        self.dows, self.dow_any = parsed[4]

    def _day_matches(self, d: datetime.date) -> bool:
        if d.month not in self.months:
            return False
        dom_ok = d.day in self.days
        dow_ok = ((d.weekday() + 1) % 7) in self.dows  # Python 週一=0 → cron 週一=1
        if self.dom_any and self.dow_any:
            return True
        if self.dom_any:
            return dow_ok
        if self.dow_any:
            return dom_ok
        return dom_ok or dow_ok  # 標準 cron：日與週都有限制時取聯集

    def next_after(self, after: datetime.datetime) -> datetime.datetime:
        """嚴格晚於 after 的下一個符合時間（精確到分鐘）。"""
        start = (after + datetime.timedelta(minutes=1)).replace(second=0, microsecond=0)
        hours = sorted(self.hours)
        minutes = sorted(self.minutes)
        day = start.date()
        for _ in range(366 * 5):  # 最多找 5 年（2/29 之類的罕見組合）
            if self._day_matches(day):
                for h in hours:
                    for m in minutes:
                        cand = datetime.datetime(day.year, day.month, day.day, h, m)
                        if cand >= start:
                            return cand
            day += datetime.timedelta(days=1)
        raise CronError(f"cron「{self.expr}」在 5 年內找不到符合的時間")


def validate_cron(expr: str) -> Optional[str]:
    """合法回傳 None，否則回傳中文錯誤說明。"""
    try:
        CronSpec(expr)
        return None
    except CronError as e:
        return str(e)


# 事件觸發型排程平時不依時間執行：下次時間設成很遠的未來，事件發生時才改成「現在」
EVENT_IDLE_TS = 32503680000.0   # 西元 3000 年


def next_run_ts(task: Dict[str, Any], after_ts: float) -> Optional[float]:
    """依排程設定計算 after_ts 之後的下一次執行時間；沒有下一次（已過結束時間）回傳 None。"""
    if isinstance(task.get("event"), dict):
        end_at = task.get("end_at")
        if end_at and after_ts > float(end_at):
            return None
        return EVENT_IDLE_TS
    cron = str(task.get("cron") or "").strip()
    if cron:
        nxt = CronSpec(cron).next_after(datetime.datetime.fromtimestamp(after_ts)).timestamp()
    else:
        interval = max(1, int(task.get("interval_minutes") or 60))
        nxt = after_ts + interval * 60
    end_at = task.get("end_at")
    if end_at and nxt > float(end_at):
        return None
    return nxt


def describe(task: Dict[str, Any]) -> str:
    """給介面顯示的週期說明（不靠寫死的句型，cron 直接附原式）。"""
    if isinstance(task.get("event"), dict):
        from .schedule_events import describe_event
        return describe_event(task["event"])
    if task.get("one_shot"):
        return "單次"
    cron = str(task.get("cron") or "").strip()
    if cron:
        return f"cron {cron}"
    iv = int(task.get("interval_minutes") or 60)
    if iv % 1440 == 0:
        return f"每 {iv // 1440} 天"
    if iv % 60 == 0:
        return f"每 {iv // 60} 小時"
    return f"每 {iv} 分鐘"
