# -*- coding: utf-8 -*-
"""
個人行事曆（人人都能用：不需要 Google／Microsoft 帳號，也不需要任何金鑰）

- 行程存在使用者資料夾（文件\\Syntra\\data\\agenda\\events.json），不放程式資料夾
- 支援重複行程（每天／平日／每週／每月／每年，可設間隔、結束日、次數、每週哪幾天）
- 新增時自動檢查撞期；可找空檔（指定長度、每天可用時段、要不要排除週末）
- 匯出標準 .ics（Google 日曆、Outlook、Apple 行事曆、Windows 行事曆都能匯入），也可直接用預設行事曆程式打開
- 匯入 .ics（從其他行事曆匯出的檔案）
- 提醒：桌面程式定時呼叫 due_reminders()，到時間跳通知（不用每次都叫 AI，省額度）

時間一律用電腦的本地時區；AI 負責把「下週三下午兩點」換成 2026-12-23 14:00 這種格式。
"""
from __future__ import annotations

import calendar as _cal
import datetime as _dt
import json
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

_LOCK = threading.RLock()
_WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"]
_DAY_CODES = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]

_TIME_HELP = "格式 2026-12-23 14:00（全天活動只寫日期 2026-12-23）"
_REPEAT_PROPS = {
    "repeat": {"type": "string", "enum": ["none", "daily", "weekdays", "weekly", "monthly", "yearly"],
               "description": "重複：none 不重複（預設）、daily 每天、weekdays 週一到週五、weekly 每週、monthly 每月、yearly 每年"},
    "interval": {"type": "integer", "description": "每隔幾個週期（例如每兩週填 2），預設 1"},
    "by_weekday": {"type": "array", "items": {"type": "string"},
                   "description": "weekly 時指定星期幾，例如 [\"一\",\"三\"] 或 [\"MO\",\"WE\"]；不填就用開始那天"},
    "until": {"type": "string", "description": "重複到哪一天為止（含），例如 2027-06-30"},
    "count": {"type": "integer", "description": "總共重複幾次（和 until 擇一）"},
}

TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "agenda_add",
     "description": ("在使用者的個人行事曆新增行程（上課、會議、約會、看診、繳費日、旅遊行程、讀書計畫…），"
                     "可設重複、地點、備註、提前幾分鐘提醒。會自動檢查撞期並回報；排多個行程（例如旅遊每天的行程、"
                     "讀書計畫）就用 events 一次加入。和 create_schedule 不同：這是使用者自己的行程，不會叫 AI 去執行。"
                     "排之前若不確定使用者哪天有空，先用 agenda_list 或 agenda_find_free 查。"),
     "parameters": {"type": "object", "properties": {
         "title": {"type": "string", "description": "行程名稱"},
         "start": {"type": "string", "description": "開始時間，" + _TIME_HELP},
         "end": {"type": "string", "description": "結束時間（可省略，改填 duration_minutes；都沒填時一般行程 60 分鐘、全天行程一天）"},
         "duration_minutes": {"type": "integer", "description": "持續幾分鐘"},
         "all_day": {"type": "boolean", "description": "全天行程（只寫日期時自動判斷）"},
         "location": {"type": "string"},
         "notes": {"type": "string", "description": "備註（要帶的東西、連結、準備事項…）"},
         "remind_minutes": {"type": "integer", "description": "提前幾分鐘提醒；0＝準時；不填＝一般行程 10 分鐘、全天行程前一天 9 點（-1＝不提醒）"},
         "category": {"type": "string", "description": "分類，例如 工作／學校／家庭／健康／旅遊"},
         **_REPEAT_PROPS,
         "events": {"type": "array", "items": {"type": "object"},
                    "description": "一次新增多筆：每筆用上面同樣的欄位（title、start、end…），填了這個就不用填外層的 title／start"},
         "allow_conflict": {"type": "boolean", "description": "撞期也照樣加入（預設 true，只回報撞到哪些）"}},
         "required": []}},
    {"name": "agenda_list",
     "description": ("列出某段時間的行程（重複行程會展開成每一次），依時間排序，附星期幾與撞期標記。"
                     "使用者問「今天／明天／這週有什麼行程」「下次看牙醫是哪天」時用；query 可用關鍵字篩選。"),
     "parameters": {"type": "object", "properties": {
         "start": {"type": "string", "description": "從哪天開始（預設今天）"},
         "end": {"type": "string", "description": "到哪天為止（含；預設 start 往後 7 天）"},
         "days": {"type": "integer", "description": "或直接填看幾天"},
         "query": {"type": "string", "description": "只列名稱／地點／備註／分類含這些字的行程"}},
         "required": []}},
    {"name": "agenda_find_free",
     "description": ("在使用者行事曆裡找空檔：指定需要多長、哪段日期、每天可以排的時段（預設 09:00–18:00）、要不要跳過週末。"
                     "安排會議、讀書時間、運動時間、看診前先用這個找時間，再用 agenda_add 排進去。"),
     "parameters": {"type": "object", "properties": {
         "duration_minutes": {"type": "integer", "description": "需要多長（分鐘），預設 60"},
         "start": {"type": "string", "description": "從哪天開始找（預設今天）"},
         "end": {"type": "string", "description": "找到哪天為止（預設往後 7 天）"},
         "day_start": {"type": "string", "description": "每天最早幾點，例如 09:00"},
         "day_end": {"type": "string", "description": "每天最晚幾點，例如 18:00"},
         "skip_weekends": {"type": "boolean", "description": "跳過週六日，預設 false"},
         "buffer_minutes": {"type": "integer", "description": "前後至少隔幾分鐘，預設 0"},
         "max_results": {"type": "integer", "description": "最多列幾個空檔，預設 10"}},
         "required": []}},
    {"name": "agenda_update",
     "description": "修改行程（用 agenda_list 給的 id）：只填要改的欄位；重複行程改的是整個系列。",
     "parameters": {"type": "object", "properties": {
         "id": {"type": "string"}, "title": {"type": "string"}, "start": {"type": "string"},
         "end": {"type": "string"}, "duration_minutes": {"type": "integer"}, "all_day": {"type": "boolean"},
         "location": {"type": "string"}, "notes": {"type": "string"}, "remind_minutes": {"type": "integer"},
         "category": {"type": "string"}, **_REPEAT_PROPS,
         "skip_date": {"type": "string", "description": "重複行程只取消某一天（例如那天放假），填日期"}},
         "required": ["id"]}},
    {"name": "agenda_delete",
     "description": ("刪除行程（用 agenda_list 給的 id；重複行程會整個系列刪掉，只取消某一天請用 agenda_update 的 skip_date）。"
                     "刪錯了用 undo=true 把最近一次刪掉的救回來。"),
     "parameters": {"type": "object", "properties": {
         "ids": {"type": "array", "items": {"type": "string"}, "description": "要刪除的行程 id"},
         "undo": {"type": "boolean", "description": "true＝復原最近一次刪除"}},
         "required": []}},
    {"name": "agenda_export",
     "description": ("把行程匯出成標準 .ics 檔（Google 日曆、Outlook、Apple、Windows 行事曆都能匯入），"
                     "open=true 時直接用電腦預設的行事曆程式打開讓使用者按匯入。使用者想把行程放進手機／Google／Outlook 時用。"),
     "parameters": {"type": "object", "properties": {
         "ids": {"type": "array", "items": {"type": "string"}, "description": "只匯出這些行程（不填＝start～end 之間全部）"},
         "start": {"type": "string"}, "end": {"type": "string"},
         "path": {"type": "string", "description": "存檔路徑（預設存到 文件\\Syntra\\data\\agenda\\exports）"},
         "open": {"type": "boolean", "description": "存好後用預設行事曆程式打開，預設 false"}},
         "required": []}},
    {"name": "agenda_import",
     "description": "匯入 .ics 行事曆檔（從 Google 日曆、Outlook、學校課表系統匯出的檔案）到使用者的行事曆，重複匯入會自動略過已有的。",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": ".ics 檔的完整路徑"},
         "category": {"type": "string", "description": "幫匯入的行程加上分類"}},
         "required": ["path"]}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"agenda_list", "agenda_find_free"}


# ───────────────────────── 儲存 ─────────────────────────

def agenda_dir() -> Path:
    env = (os.environ.get("SYNTRA_AGENDA_DIR") or "").strip()
    if env:
        d = Path(env)
    else:
        from core.runtime_paths import writable_data_dir
        d = writable_data_dir("agenda")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _store_path() -> Path:
    return agenda_dir() / "events.json"


def load_events() -> List[Dict[str, Any]]:
    p = _store_path()
    with _LOCK:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data.get("events", []) if isinstance(data, dict) else []
        except FileNotFoundError:
            return []
        except Exception:
            # 壞掉的檔案留一份備份再從空的開始，別讓整個功能掛掉
            try:
                p.replace(p.with_suffix(".broken.json"))
            except Exception:
                pass
            return []


def save_events(events: List[Dict[str, Any]]) -> None:
    p = _store_path()
    with _LOCK:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "events": events}, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)


# ───────────────────────── 時間解析 ─────────────────────────

def _now() -> _dt.datetime:
    return _dt.datetime.now().replace(second=0, microsecond=0)


def parse_when(text: Any, default_time: Optional[_dt.time] = None) -> Tuple[Optional[_dt.datetime], bool]:
    """回傳 (時間, 是否只有日期)。接受 2026-12-23 14:00、2026/12/23 2:30 PM、2026-12-23T14:00:00+08:00、12/23 14:00、14:00（今天）。"""
    if text is None:
        return None, False
    if isinstance(text, _dt.datetime):
        return text, False
    s = str(text).strip()
    if not s:
        return None, False
    s = s.replace("／", "/").replace("：", ":").replace("　", " ")
    s = re.sub(r"(\d)\s*(上午|早上|AM|am)\s*$", r"\1 AM", s)
    pm = bool(re.search(r"(下午|晚上|PM|pm)", s))
    am = bool(re.search(r"(上午|早上|凌晨|AM|am)", s))
    s = re.sub(r"\s*(上午|早上|凌晨|下午|晚上|中午|AM|am|PM|pm)\s*", " ", s).strip()
    s = re.sub(r"(\d+)年(\d+)月(\d+)[日號]?", r"\1-\2-\3", s)
    s = re.sub(r"(\d+)月(\d+)[日號]", r"\2-\1--md", s) if False else re.sub(r"^(\d+)月(\d+)[日號]?", r"\1/\2", s)
    s = re.sub(r"(\d+)[點时時](\d+)分?", r"\1:\2", s)
    s = re.sub(r"(\d+)[點时時]半", r"\1:30", s)
    s = re.sub(r"(\d+)[點时時]", r"\1:00", s)
    # ISO（可能帶時區）
    try:
        iso = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if iso.tzinfo is not None:
            iso = iso.astimezone().replace(tzinfo=None)
        only_date = bool(re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", s))
        return _fix_ampm(iso, am, pm), only_date
    except ValueError:
        pass
    m = re.fullmatch(r"(?:(\d{4})[-/.])?(\d{1,2})[-/.](\d{1,2})(?:[ T]+(\d{1,2}):(\d{2})(?::\d{2})?)?", s)
    if m:
        y = int(m.group(1)) if m.group(1) else _now().year
        mo, d = int(m.group(2)), int(m.group(3))
        if m.group(4) is not None:
            dt = _dt.datetime(y, mo, d, int(m.group(4)), int(m.group(5)))
            return _fix_ampm(dt, am, pm), False
        t = default_time or _dt.time(0, 0)
        return _dt.datetime.combine(_dt.date(y, mo, d), t), True
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m:
        dt = _dt.datetime.combine(_now().date(), _dt.time(int(m.group(1)), int(m.group(2))))
        return _fix_ampm(dt, am, pm), False
    raise ValueError(f"看不懂的時間「{text}」，請用 {_TIME_HELP}")


def _fix_ampm(dt: _dt.datetime, am: bool, pm: bool) -> _dt.datetime:
    if pm and dt.hour < 12:
        return dt + _dt.timedelta(hours=12)
    if am and dt.hour == 12:
        return dt - _dt.timedelta(hours=12)
    return dt


def _parse_hm(text: Any, default: _dt.time) -> _dt.time:
    if not text:
        return default
    m = re.search(r"(\d{1,2})(?::(\d{2}))?", str(text))
    if not m:
        return default
    h = min(int(m.group(1)), 24)
    return _dt.time(23, 59) if h == 24 else _dt.time(h, int(m.group(2) or 0))


def _fmt(dt: _dt.datetime, all_day: bool = False) -> str:
    wd = _WEEKDAYS[dt.weekday()]
    return f"{dt:%Y-%m-%d}（{wd}）" if all_day else f"{dt:%Y-%m-%d}（{wd}）{dt:%H:%M}"


def _day_codes(raw: Any) -> List[str]:
    out: List[str] = []
    for x in raw or []:
        s = str(x).strip().upper().replace("星期", "").replace("週", "").replace("周", "").replace("禮拜", "")
        if s in _DAY_CODES:
            out.append(s)
        elif s in _WEEKDAYS:
            out.append(_DAY_CODES[_WEEKDAYS.index(s)])
        elif s == "天":
            out.append("SU")
        elif s[:3] in ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"):
            out.append(_DAY_CODES[["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"].index(s[:3])])
        elif s.isdigit() and 0 <= int(s) <= 7:
            out.append(_DAY_CODES[(int(s) - 1) % 7] if int(s) else "SU")
    return sorted(set(out), key=_DAY_CODES.index)


# ───────────────────────── 建立／展開 ─────────────────────────

def _build_event(a: Dict[str, Any], base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    ev = dict(base or {})
    if "title" in a or not base:
        title = str(a.get("title") or a.get("summary") or "").strip()
        if not title:
            raise ValueError("行程要有名稱（title）")
        ev["title"] = title[:200]
    if "start" in a or not base:
        start, only_date = parse_when(a.get("start"))
        if start is None:
            raise ValueError("行程要有開始時間（start），" + _TIME_HELP)
        all_day = bool(a.get("all_day")) if a.get("all_day") is not None else only_date
        ev["start"] = start.strftime("%Y-%m-%d") if all_day else start.strftime("%Y-%m-%dT%H:%M")
        ev["all_day"] = all_day
    elif a.get("all_day") is not None:
        ev["all_day"] = bool(a["all_day"])
    start, _ = parse_when(ev["start"])
    all_day = ev.get("all_day", False)
    if a.get("end") or a.get("duration_minutes") or "end" not in ev or "start" in a:
        end = None
        if a.get("end"):
            end, end_only_date = parse_when(a["end"])
            if all_day and end_only_date:
                end = end + _dt.timedelta(days=1)   # 使用者說「到 12/25」是含 12/25
            elif end and end.date() == _dt.date(1900, 1, 1):
                end = None
        elif a.get("duration_minutes"):
            end = start + _dt.timedelta(minutes=max(1, int(a["duration_minutes"])))
        elif base and "end" in base and "start" in a:
            old_s, _ = parse_when(base["start"])
            old_e, _ = parse_when(base["end"])
            end = start + (old_e - old_s)
        if end is None:
            end = start + (_dt.timedelta(days=1) if all_day else _dt.timedelta(minutes=60))
        if end <= start:
            # 「22:00–01:00」這種跨夜
            if not all_day and end.date() == start.date():
                end += _dt.timedelta(days=1)
            else:
                raise ValueError(f"結束時間 {end:%Y-%m-%d %H:%M} 早於開始時間")
        ev["end"] = end.strftime("%Y-%m-%d") if all_day else end.strftime("%Y-%m-%dT%H:%M")
    for k in ("location", "notes", "category"):
        if k in a and a[k] is not None:
            ev[k] = str(a[k]).strip()[:2000]
    if "remind_minutes" in a and a["remind_minutes"] is not None:
        ev["remind_minutes"] = int(a["remind_minutes"])
    elif "remind_minutes" not in ev:
        ev["remind_minutes"] = None   # 用預設
    if "repeat" in a or not base:
        rep = str(a.get("repeat") or "none").lower()
        if rep not in ("none", "daily", "weekdays", "weekly", "monthly", "yearly"):
            rep = "none"
        if rep == "none":
            ev.pop("rrule", None)
        else:
            rr: Dict[str, Any] = {"freq": rep, "interval": max(1, int(a.get("interval") or 1))}
            days = _day_codes(a.get("by_weekday"))
            if rep == "weekly":
                rr["by_weekday"] = days or [_DAY_CODES[start.weekday()]]
            if a.get("until"):
                u, _ = parse_when(a["until"])
                rr["until"] = u.strftime("%Y-%m-%d")
            if a.get("count"):
                rr["count"] = max(1, int(a["count"]))
            ev["rrule"] = rr
    elif ev.get("rrule") and any(k in a for k in ("interval", "by_weekday", "until", "count")):
        rr = dict(ev["rrule"])
        if a.get("interval"):
            rr["interval"] = max(1, int(a["interval"]))
        if a.get("by_weekday"):
            rr["by_weekday"] = _day_codes(a["by_weekday"])
        if a.get("until"):
            rr["until"] = parse_when(a["until"])[0].strftime("%Y-%m-%d")
        if a.get("count"):
            rr["count"] = max(1, int(a["count"]))
        ev["rrule"] = rr
    ev.setdefault("id", uuid.uuid4().hex[:8])
    ev.setdefault("created", _now().strftime("%Y-%m-%dT%H:%M"))
    ev["updated"] = _now().strftime("%Y-%m-%dT%H:%M")
    return ev


def _add_months(d: _dt.datetime, n: int) -> Optional[_dt.datetime]:
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    m += 1
    if d.day > _cal.monthrange(y, m)[1]:
        return None   # 31 號遇到小月：那個月沒有這一天（跟 Google／Outlook 一樣跳過）
    return d.replace(year=y, month=m)


def occurrences(ev: Dict[str, Any], win_start: _dt.datetime, win_end: _dt.datetime,
                limit: int = 2000) -> Iterable[Tuple[_dt.datetime, _dt.datetime]]:
    """展開某行程在 [win_start, win_end) 內的每一次 (開始, 結束)。"""
    start, _ = parse_when(ev["start"])
    end, _ = parse_when(ev.get("end")) if ev.get("end") else (None, False)
    if end is None:
        end = start + (_dt.timedelta(days=1) if ev.get("all_day") else _dt.timedelta(hours=1))
    dur = end - start
    rr = ev.get("rrule")
    skips = set(ev.get("skip_dates") or [])
    if not rr:
        if start < win_end and end > win_start:
            yield start, end
        return
    freq = rr.get("freq")
    step = max(1, int(rr.get("interval") or 1))
    until = None
    if rr.get("until"):
        until = parse_when(rr["until"])[0] + _dt.timedelta(days=1)
    count = rr.get("count")
    n = 0
    produced = 0

    def emit(s: _dt.datetime):
        return s.strftime("%Y-%m-%d") not in skips and s < win_end and s + dur > win_start

    if freq == "weekly":
        days = [_DAY_CODES.index(c) for c in (rr.get("by_weekday") or [_DAY_CODES[start.weekday()]])]
        week0 = start - _dt.timedelta(days=start.weekday())
        w = 0
        while produced < limit:
            wk = week0 + _dt.timedelta(weeks=w * step)
            if wk > win_end or (until and wk >= until):
                return
            for d in sorted(days):
                s = wk + _dt.timedelta(days=d)
                if s < start:
                    continue
                if until and s >= until:
                    return
                n += 1
                if count and n > count:
                    return
                if emit(s):
                    produced += 1
                    yield s, s + dur
            w += 1
        return
    i = 0
    while produced < limit and i < 100000:
        if freq == "daily":
            s = start + _dt.timedelta(days=i * step)
        elif freq == "weekdays":
            s = start + _dt.timedelta(days=i)
            if s.weekday() >= 5:
                i += 1
                if s > win_end:
                    return
                continue
        elif freq == "monthly":
            s = _add_months(start, i * step)
        elif freq == "yearly":
            s = _add_months(start, 12 * i * step)
        else:
            return
        i += 1
        if s is None:
            continue
        if s > win_end or (until and s >= until):
            return
        n += 1
        if count and n > count:
            return
        if emit(s):
            produced += 1
            yield s, s + dur


def _window(a: Dict[str, Any], default_days: int = 7) -> Tuple[_dt.datetime, _dt.datetime]:
    s, _ = parse_when(a.get("start")) if a.get("start") else (None, False)
    s = (s or _now()).replace(hour=0, minute=0)
    if a.get("end"):
        e, only_date = parse_when(a["end"])
        e = e.replace(hour=0, minute=0) + _dt.timedelta(days=1) if only_date or (e.hour, e.minute) == (0, 0) else e
    else:
        days = int(a.get("days") or default_days)
        e = s + _dt.timedelta(days=max(1, days))
    if e <= s:
        e = s + _dt.timedelta(days=1)
    return s, e


def expand(events: List[Dict[str, Any]], ws: _dt.datetime, we: _dt.datetime) -> List[Dict[str, Any]]:
    out = []
    for ev in events:
        try:
            for s, e in occurrences(ev, ws, we):
                out.append({"ev": ev, "start": s, "end": e})
        except Exception:
            continue
    out.sort(key=lambda o: (o["start"], not o["ev"].get("all_day"), o["ev"].get("title", "")))
    return out


def _conflicts(new_ev: Dict[str, Any], events: List[Dict[str, Any]]) -> List[str]:
    """新行程（展開前 60 天內的每一次）跟既有非全天行程重疊的。"""
    if new_ev.get("all_day"):
        return []
    s0, _ = parse_when(new_ev["start"])
    ws, we = s0 - _dt.timedelta(days=1), s0 + _dt.timedelta(days=60)
    mine = list(occurrences(new_ev, ws, we))
    others = [o for o in expand([e for e in events if e.get("id") != new_ev.get("id") and not e.get("all_day")], ws, we)]
    hits: List[str] = []
    for s, e in mine:
        for o in others:
            if o["start"] < e and o["end"] > s:
                t = f"{_fmt(o['start'])}–{o['end']:%H:%M}「{o['ev']['title']}」"
                if t not in hits:
                    hits.append(t)
            if len(hits) >= 5:
                return hits
    return hits


def _describe(ev: Dict[str, Any]) -> str:
    rr = ev.get("rrule")
    if not rr:
        return ""
    step = int(rr.get("interval") or 1)
    names = {"daily": "每天" if step == 1 else f"每 {step} 天", "weekdays": "每個平日",
             "monthly": "每月" if step == 1 else f"每 {step} 個月", "yearly": "每年"}
    if rr["freq"] == "weekly":
        days = "、".join(_WEEKDAYS[_DAY_CODES.index(c)] for c in rr.get("by_weekday") or [])
        txt = ("每週" if step == 1 else f"每 {step} 週") + days
    else:
        txt = names.get(rr["freq"], rr["freq"])
    if rr.get("until"):
        txt += f"，到 {rr['until']}"
    if rr.get("count"):
        txt += f"，共 {rr['count']} 次"
    return txt


def _line(o: Dict[str, Any]) -> str:
    ev = o["ev"]
    s, e = o["start"], o["end"]
    if ev.get("all_day"):
        days = (e - s).days
        when = _fmt(s, True) + (f"～{(e - _dt.timedelta(days=1)):%m-%d}" if days > 1 else "") + " 全天"
    else:
        when = f"{_fmt(s)}–{e:%H:%M}" if e.date() == s.date() else f"{_fmt(s)} – {_fmt(e)}"
    parts = [f"- {when}　{ev['title']}"]
    if ev.get("location"):
        parts.append(f"📍{ev['location']}")
    rep = _describe(ev)
    if rep:
        parts.append(f"🔁{rep}")
    if ev.get("category"):
        parts.append(f"#{ev['category']}")
    parts.append(f"(id: {ev['id']})")
    txt = "　".join(parts)
    if ev.get("notes"):
        txt += f"\n  備註：{ev['notes'][:200]}"
    return txt


# ───────────────────────── 空檔 ─────────────────────────

def find_free(events: List[Dict[str, Any]], ws: _dt.datetime, we: _dt.datetime, minutes: int,
              day_start: _dt.time, day_end: _dt.time, skip_weekends: bool = False,
              buffer: int = 0, limit: int = 10) -> List[Tuple[_dt.datetime, _dt.datetime]]:
    busy = [(o["start"] - _dt.timedelta(minutes=buffer), o["end"] + _dt.timedelta(minutes=buffer))
            for o in expand([e for e in events if not e.get("all_day")], ws, we)]
    out: List[Tuple[_dt.datetime, _dt.datetime]] = []
    need = _dt.timedelta(minutes=max(5, minutes))
    now = _now()
    d = ws.date()
    while d < we.date() and len(out) < limit:
        if skip_weekends and d.weekday() >= 5:
            d += _dt.timedelta(days=1)
            continue
        cur = _dt.datetime.combine(d, day_start)
        stop = _dt.datetime.combine(d, day_end)
        if cur < now:
            # 今天從現在開始找，對齊到下一個 15 分鐘
            cur = now + _dt.timedelta(minutes=(15 - now.minute % 15) % 15)
        for bs, be in sorted(b for b in busy if b[0] < stop and b[1] > cur):
            if bs - cur >= need:
                out.append((cur, bs))
                if len(out) >= limit:
                    break
            cur = max(cur, be)
        if len(out) < limit and stop - cur >= need:
            out.append((cur, stop))
        d += _dt.timedelta(days=1)
    return out


# ───────────────────────── ICS 匯出入 ─────────────────────────

def _ics_escape(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _ics_fold(line: str) -> List[str]:
    out, cur = [], ""
    for ch in line:
        if len((cur + ch).encode("utf-8")) > 73:
            out.append(cur)
            cur = " " + ch
        else:
            cur += ch
    out.append(cur)
    return out


def to_ics(events: List[Dict[str, Any]]) -> str:
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Syntra//Agenda//ZH", "CALSCALE:GREGORIAN"]
    for ev in events:
        s, _ = parse_when(ev["start"])
        e, _ = parse_when(ev["end"]) if ev.get("end") else (None, False)
        lines += ["BEGIN:VEVENT", f"UID:{ev['id']}@syntra.local", f"DTSTAMP:{stamp}",
                  f"SUMMARY:{_ics_escape(ev['title'])}"]
        if ev.get("all_day"):
            lines.append(f"DTSTART;VALUE=DATE:{s:%Y%m%d}")
            if e:
                lines.append(f"DTEND;VALUE=DATE:{e:%Y%m%d}")
        else:
            # 浮動時間（不帶時區）：匯入哪個行事曆都照使用者當地時間顯示
            lines.append(f"DTSTART:{s:%Y%m%dT%H%M%S}")
            if e:
                lines.append(f"DTEND:{e:%Y%m%dT%H%M%S}")
        if ev.get("location"):
            lines.append(f"LOCATION:{_ics_escape(ev['location'])}")
        if ev.get("notes"):
            lines.append(f"DESCRIPTION:{_ics_escape(ev['notes'])}")
        if ev.get("category"):
            lines.append(f"CATEGORIES:{_ics_escape(ev['category'])}")
        rr = ev.get("rrule")
        if rr:
            freq = {"weekdays": "WEEKLY"}.get(rr["freq"], rr["freq"].upper())
            parts = [f"FREQ={freq}"]
            if int(rr.get("interval") or 1) > 1:
                parts.append(f"INTERVAL={int(rr['interval'])}")
            if rr["freq"] == "weekdays":
                parts.append("BYDAY=MO,TU,WE,TH,FR")
            elif rr.get("by_weekday"):
                parts.append("BYDAY=" + ",".join(rr["by_weekday"]))
            if rr.get("until"):
                u = parse_when(rr["until"])[0]
                parts.append(f"UNTIL={u:%Y%m%d}T235959")
            if rr.get("count"):
                parts.append(f"COUNT={int(rr['count'])}")
            lines.append("RRULE:" + ";".join(parts))
            for sd in ev.get("skip_dates") or []:
                d = parse_when(sd)[0]
                lines.append(f"EXDATE;VALUE=DATE:{d:%Y%m%d}" if ev.get("all_day")
                             else f"EXDATE:{d:%Y%m%d}T{s:%H%M%S}")
        rm = ev.get("remind_minutes")
        if rm is not None and rm >= 0:
            lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_ics_escape(ev['title'])}",
                      f"TRIGGER:-PT{int(rm)}M", "END:VALARM"]
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    folded: List[str] = []
    for ln in lines:
        folded += _ics_fold(ln)
    return "\r\n".join(folded) + "\r\n"


def _ics_unescape(s: str) -> str:
    return re.sub(r"\\([\\;,nN])", lambda m: "\n" if m.group(1) in "nN" else m.group(1), s)


def _ics_time(val: str, params: str) -> Tuple[_dt.datetime, bool]:
    v = val.strip()
    if "VALUE=DATE" in params.upper() and len(v) == 8:
        return _dt.datetime.strptime(v, "%Y%m%d"), True
    if len(v) == 8:
        return _dt.datetime.strptime(v, "%Y%m%d"), True
    utc = v.endswith("Z")
    dt = _dt.datetime.strptime(v.rstrip("Z")[:15], "%Y%m%dT%H%M%S")
    if utc:
        dt = dt.replace(tzinfo=_dt.timezone.utc).astimezone().replace(tzinfo=None)
    # 帶 TZID 的時間：不解析時區資料庫，直接當使用者本地時間（同時區的行事曆最常見）
    return dt, False


def parse_ics(text: str) -> List[Dict[str, Any]]:
    text = re.sub(r"\r?\n[ \t]", "", text)   # 摺行還原
    out: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    in_alarm = False
    for raw in text.splitlines():
        if ":" not in raw:
            continue
        head, val = raw.split(":", 1)
        name, _, params = head.partition(";")
        name = name.upper()
        if name == "BEGIN" and val.upper() == "VEVENT":
            cur = {}
        elif name == "BEGIN" and val.upper() == "VALARM":
            in_alarm = True
        elif name == "END" and val.upper() == "VALARM":
            in_alarm = False
        elif name == "END" and val.upper() == "VEVENT":
            if cur and cur.get("start"):
                out.append(cur)
            cur = None
        elif cur is not None:
            if in_alarm:
                m = re.fullmatch(r"-P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?", val.strip())
                if name == "TRIGGER" and m:
                    cur["remind_minutes"] = int(m.group(1) or 0) * 1440 + int(m.group(2) or 0) * 60 + int(m.group(3) or 0)
                continue
            if name == "SUMMARY":
                cur["title"] = _ics_unescape(val)
            elif name == "DTSTART":
                dt, only = _ics_time(val, params)
                cur["start"] = dt.strftime("%Y-%m-%d") if only else dt.strftime("%Y-%m-%d %H:%M")
                cur["all_day"] = only
            elif name == "DTEND":
                dt, only = _ics_time(val, params)
                cur["_end"] = dt
            elif name == "LOCATION":
                cur["location"] = _ics_unescape(val)
            elif name == "DESCRIPTION":
                cur["notes"] = _ics_unescape(val)
            elif name == "UID":
                cur["uid"] = val.strip()
            elif name == "RRULE":
                kv = dict(p.split("=", 1) for p in val.split(";") if "=" in p)
                f = kv.get("FREQ", "").lower()
                if f in ("daily", "weekly", "monthly", "yearly"):
                    cur["repeat"] = f
                    if kv.get("INTERVAL"):
                        cur["interval"] = int(kv["INTERVAL"])
                    if kv.get("BYDAY"):
                        days = [re.sub(r"[^A-Z]", "", d) for d in kv["BYDAY"].split(",")]
                        if f == "weekly" and set(days) == {"MO", "TU", "WE", "TH", "FR"} and int(kv.get("INTERVAL") or 1) == 1:
                            cur["repeat"] = "weekdays"
                        else:
                            cur["by_weekday"] = days
                    if kv.get("UNTIL"):
                        cur["until"] = _ics_time(kv["UNTIL"], "")[0].strftime("%Y-%m-%d")
                    if kv.get("COUNT"):
                        cur["count"] = int(kv["COUNT"])
    for ev in out:
        end = ev.pop("_end", None)
        if end is not None:
            s, _ = parse_when(ev["start"])
            if ev.get("all_day"):
                # ICS 的全天結束日是「不含」：轉成天數
                ev["duration_minutes"] = max(1, int((end - s).total_seconds() // 60))
            else:
                ev["end"] = end.strftime("%Y-%m-%d %H:%M")
        ev.setdefault("title", "（無標題）")
    return out


# ───────────────────────── 提醒 ─────────────────────────

def _remind_at(ev: Dict[str, Any], occ_start: _dt.datetime) -> Optional[_dt.datetime]:
    rm = ev.get("remind_minutes")
    if rm is None:
        if ev.get("all_day"):
            return (occ_start - _dt.timedelta(days=1)).replace(hour=9, minute=0)   # 前一天早上
        rm = 10
    if rm < 0:
        return None
    return occ_start - _dt.timedelta(minutes=rm)


def due_reminders(now: Optional[_dt.datetime] = None, grace_minutes: int = 60) -> List[Dict[str, Any]]:
    """到時間該提醒、還沒提醒過的行程（每次各提醒一次）；回傳後就記成已提醒。
    電腦剛開機時，錯過不到 grace_minutes 的提醒還會補跳，更早的就不補了。"""
    now = now or _dt.datetime.now()
    with _LOCK:
        events = load_events()
        if not events:
            return []
        state_p = agenda_dir() / "reminded.json"
        try:
            sent = set(json.loads(state_p.read_text(encoding="utf-8")))
        except Exception:
            sent = set()
        out = []
        ws, we = now - _dt.timedelta(days=2), now + _dt.timedelta(days=8)
        for o in expand(events, ws, we):
            at = _remind_at(o["ev"], o["start"])
            if at is None or at > now or now - at > _dt.timedelta(minutes=grace_minutes) or o["start"] + _dt.timedelta(minutes=1) < at:
                continue
            key = f"{o['ev']['id']}@{o['start']:%Y%m%d%H%M}"
            if key in sent:
                continue
            sent.add(key)
            mins = int((o["start"] - now).total_seconds() // 60)
            when = ("全天" if o["ev"].get("all_day") else f"{o['start']:%H:%M}")
            lead = ("明天" if o["start"].date() > now.date() else "今天") if o["ev"].get("all_day") or mins > 60 else (
                f"{mins} 分鐘後" if mins > 0 else "現在")
            out.append({"id": o["ev"]["id"], "title": o["ev"]["title"], "start": o["start"],
                        "message": f"{lead}（{when}）{o['ev']['title']}" + (f" @ {o['ev']['location']}" if o['ev'].get('location') else "")})
        if out:
            # 只留最近 500 筆，免得檔案越長越大
            tmp = state_p.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(sent)[-500:]), encoding="utf-8")
            os.replace(tmp, state_p)
        return out


# ───────────────────────── 工具 ─────────────────────────

def _do_add(args: Dict[str, Any]) -> str:
    items = args.get("events") if isinstance(args.get("events"), list) and args.get("events") else [args]
    with _LOCK:
        events = load_events()
        added, lines, problems = [], [], []
        for i, item in enumerate(items[:200]):
            merged = dict(item) if item is not args else dict(args)
            merged.pop("events", None)
            try:
                ev = _build_event(merged)
            except Exception as e:
                problems.append(f"第 {i + 1} 筆「{merged.get('title', '')}」沒加入：{e}")
                continue
            hits = _conflicts(ev, events)
            if hits and args.get("allow_conflict") is False:
                problems.append(f"「{ev['title']}」跟既有行程撞期，沒加入：" + "；".join(hits))
                continue
            events.append(ev)
            added.append(ev)
            s, _ = parse_when(ev["start"])
            e, _ = parse_when(ev["end"])
            o = {"ev": ev, "start": s, "end": e}
            lines.append(_line(o) + (("\n  ⚠️ 撞期：" + "；".join(hits)) if hits else ""))
        if added:
            save_events(events)
    out = []
    if added:
        out.append(f"已加入 {len(added)} 個行程到行事曆：")
        out += lines
        out.append("（時間到會在桌面跳提醒；要放進手機／Google／Outlook 可用 agenda_export）")
    out += problems
    return "\n".join(out) or "沒有加入任何行程。"


def _do_list(args: Dict[str, Any]) -> str:
    ws, we = _window(args)
    q = str(args.get("query") or "").strip().lower()
    events = load_events()
    if q:
        terms = q.split()
        events = [e for e in events if all(t in " ".join(str(e.get(k, "")) for k in ("title", "location", "notes", "category")).lower() for t in terms)]
        if not args.get("start") and not args.get("end") and not args.get("days"):
            we = ws + _dt.timedelta(days=366)   # 用關鍵字找「下次看牙醫」：往後看一年
    occ = expand(events, ws, we)
    head = f"{_fmt(ws, True)} ～ {_fmt(we - _dt.timedelta(minutes=1), True)}"
    if not occ:
        total = len(load_events())
        return f"{head} 沒有行程" + ("（符合「" + q + "」的）" if q else "") + f"。行事曆共有 {total} 個行程。"
    lines = [f"{head} 共 {len(occ)} 個行程：", ""]
    day = None
    shown = 0
    for i, o in enumerate(occ):
        if shown >= 200:
            lines.append(f"…（還有 {len(occ) - shown} 個，請縮小範圍）")
            break
        if o["start"].date() != day:
            day = o["start"].date()
            lines.append(f"**{day:%m/%d}（{_WEEKDAYS[day.weekday()]}）**")
        txt = _line(o)
        if not o["ev"].get("all_day"):
            clash = [p for p in occ if p is not o and not p["ev"].get("all_day") and p["start"] < o["end"] and p["end"] > o["start"]]
            if clash:
                txt += "　⚠️ 和「" + "、".join(p["ev"]["title"] for p in clash[:3]) + "」重疊"
        lines.append(txt)
        shown += 1
    return "\n".join(lines)


def _do_free(args: Dict[str, Any]) -> str:
    ws, we = _window(args)
    minutes = int(args.get("duration_minutes") or 60)
    ds = _parse_hm(args.get("day_start"), _dt.time(9, 0))
    de = _parse_hm(args.get("day_end"), _dt.time(18, 0))
    if de <= ds:
        return "day_end 要晚於 day_start"
    slots = find_free(load_events(), ws, we, minutes, ds, de, bool(args.get("skip_weekends")),
                      int(args.get("buffer_minutes") or 0), max(1, min(int(args.get("max_results") or 10), 50)))
    if not slots:
        return f"{ws:%m/%d}～{(we - _dt.timedelta(days=1)):%m/%d} 每天 {ds:%H:%M}–{de:%H:%M} 之間找不到連續 {minutes} 分鐘的空檔。"
    lines = [f"可排 {minutes} 分鐘的空檔（每天 {ds:%H:%M}–{de:%H:%M}）："]
    for s, e in slots:
        lines.append(f"- {_fmt(s)}–{e:%H:%M}（空 {int((e - s).total_seconds() // 60)} 分鐘）")
    return "\n".join(lines)


def _do_update(args: Dict[str, Any]) -> str:
    with _LOCK:
        events = load_events()
        for i, ev in enumerate(events):
            if ev.get("id") == str(args.get("id")):
                if args.get("skip_date"):
                    d, _ = parse_when(args["skip_date"])
                    ev.setdefault("skip_dates", [])
                    if d.strftime("%Y-%m-%d") not in ev["skip_dates"]:
                        ev["skip_dates"].append(d.strftime("%Y-%m-%d"))
                patch = {k: v for k, v in args.items() if k not in ("id", "skip_date") and v is not None}
                new = _build_event(patch, base=ev) if patch else ev
                events[i] = new
                hits = _conflicts(new, events)
                save_events(events)
                s, _ = parse_when(new["start"])
                e, _ = parse_when(new["end"])
                msg = "已更新：\n" + _line({"ev": new, "start": s, "end": e})
                if args.get("skip_date"):
                    msg += f"\n（{args['skip_date']} 那一次已取消）"
                if hits:
                    msg += "\n⚠️ 撞期：" + "；".join(hits)
                return msg
    return f"找不到 id 為 {args.get('id')} 的行程，請先用 agenda_list 查 id。"


def _trash_path() -> Path:
    return agenda_dir() / "deleted.json"


def _do_delete(args: Dict[str, Any]) -> str:
    if args.get("undo"):
        with _LOCK:
            try:
                batches = json.loads(_trash_path().read_text(encoding="utf-8"))
            except Exception:
                batches = []
            if not batches:
                return "沒有可以復原的刪除紀錄。"
            last = batches.pop()
            events = load_events()
            have = {e.get("id") for e in events}
            back = [e for e in last.get("events", []) if e.get("id") not in have]
            save_events(events + back)
            _trash_path().write_text(json.dumps(batches[-20:], ensure_ascii=False), encoding="utf-8")
        return f"已復原 {len(back)} 個行程：" + "、".join(f"「{e['title']}」" for e in back)
    ids = {str(x) for x in (args.get("ids") or ([args["id"]] if args.get("id") else []))}
    if not ids:
        return "請提供要刪除的行程 id"
    with _LOCK:
        events = load_events()
        gone = [e for e in events if e.get("id") in ids]
        if not gone:
            return "找不到這些 id 的行程，請先用 agenda_list 查 id。"
        try:
            batches = json.loads(_trash_path().read_text(encoding="utf-8"))
        except Exception:
            batches = []
        batches.append({"at": _now().strftime("%Y-%m-%dT%H:%M"), "events": gone})
        _trash_path().write_text(json.dumps(batches[-20:], ensure_ascii=False), encoding="utf-8")
        save_events([e for e in events if e.get("id") not in ids])
    return f"已刪除 {len(gone)} 個行程：" + "、".join(f"「{e['title']}」" for e in gone) + "（刪錯可用 undo=true 復原）"


def _do_export(args: Dict[str, Any]) -> str:
    events = load_events()
    if args.get("ids"):
        ids = {str(x) for x in args["ids"]}
        chosen = [e for e in events if e.get("id") in ids]
    elif args.get("start") or args.get("end") or args.get("days"):
        ws, we = _window(args, 30)
        keep = {o["ev"]["id"] for o in expand(events, ws, we)}
        chosen = [e for e in events if e["id"] in keep]
    else:
        chosen = events
    if not chosen:
        return "沒有可匯出的行程。"
    if args.get("path"):
        from core.runtime_paths import expand_path
        path = Path(expand_path(str(args["path"])))
        if path.suffix.lower() != ".ics":
            path = path.with_suffix(".ics")
    else:
        path = agenda_dir() / "exports" / f"行程_{_now():%Y%m%d_%H%M}.ics"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(to_ics(chosen), encoding="utf-8")
    msg = f"已匯出 {len(chosen)} 個行程到 {path}"
    if args.get("open"):
        try:
            os.startfile(str(path))   # 交給電腦預設的行事曆程式（Outlook／Windows 行事曆…）
            msg += "\n已用預設的行事曆程式打開，請在畫面上確認匯入。"
        except Exception as e:
            msg += f"\n打不開（{e}）：可以把這個檔案上傳到 Google 日曆「設定 → 匯入」，或拖進 Outlook。"
    else:
        msg += "\n可以上傳到 Google 日曆（設定 → 匯入與匯出）、拖進 Outlook，或傳到手機點開加入。"
    return msg


def _do_import(args: Dict[str, Any]) -> str:
    from core.runtime_paths import expand_path
    p = Path(expand_path(str(args.get("path") or "")))
    if not p.is_file():
        return f"找不到檔案：{p}"
    if p.stat().st_size > 20 * 1024 * 1024:
        return "檔案太大（超過 20MB），不像行事曆檔。"
    raw = p.read_bytes()
    text = None
    for enc in ("utf-8-sig", "utf-16", "cp950", "latin-1"):
        try:
            text = raw.decode(enc)
            if "BEGIN:VCALENDAR" in text.upper():
                break
        except Exception:
            continue
    if not text or "BEGIN:VEVENT" not in text.upper():
        return "這個檔案裡沒有行程（不是 .ics 行事曆格式）。"
    items = parse_ics(text)
    with _LOCK:
        events = load_events()
        seen = {e.get("uid") for e in events if e.get("uid")} | {
            (e.get("title"), e.get("start")[:16].replace("T", " ")) for e in events}
        added, skipped, bad = 0, 0, 0
        for it in items:
            key = (it.get("title"), (it.get("start") or "")[:16])
            if (it.get("uid") and it["uid"] in seen) or key in seen:
                skipped += 1
                continue
            if args.get("category"):
                it["category"] = args["category"]
            try:
                ev = _build_event(it)
            except Exception:
                bad += 1
                continue
            if it.get("uid"):
                ev["uid"] = it["uid"]
            events.append(ev)
            seen.add(key)
            added += 1
        if added:
            save_events(events)
    return f"從 {p.name} 匯入 {added} 個行程" + (f"，略過 {skipped} 個已經有的" if skipped else "") + (
        f"，{bad} 個格式看不懂" if bad else "") + "。可用 agenda_list 查看。"


def run_tool(name: str, args: Dict[str, Any]) -> str:
    args = dict(args or {})
    try:
        if name == "agenda_add":
            return _do_add(args)
        if name == "agenda_list":
            return _do_list(args)
        if name == "agenda_find_free":
            return _do_free(args)
        if name == "agenda_update":
            return _do_update(args)
        if name == "agenda_delete":
            return _do_delete(args)
        if name == "agenda_export":
            return _do_export(args)
        if name == "agenda_import":
            return _do_import(args)
    except ValueError as e:
        return f"❌ {e}"
    except Exception as e:
        return f"❌ 行事曆操作失敗：{type(e).__name__}: {e}"
    return f"❌ 未知的行事曆工具 {name}"
