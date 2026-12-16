# -*- coding: utf-8 -*-
"""
排程的「系統事件觸發器」：不只「每 N 分鐘」，也能「某件事發生時」才執行。

排程多一個 event 欄位（dict），type 可以是：
- file          某資料夾出現／修改了符合樣式的檔案（例：下載資料夾出現 *.pdf 發票）
                {"type":"file","folder":"%USERPROFILE%\\Downloads","pattern":"*.pdf","actions":["created"],"recursive":false}
- process_exit  某個程式結束（例：訓練腳本跑完）     {"type":"process_exit","process":"python.exe","cmdline_contains":"train.py"}
- process_start 某個程式啟動                           {"type":"process_start","process":"zoom.exe"}
- window        出現標題含某字的視窗                   {"type":"window","title_contains":"會議"}
- network       連上指定網路（Wi-Fi／網路設定檔名稱）  {"type":"network","name":"Company-WiFi"}
- display       螢幕數量變成至少 N 個（接上外接螢幕）  {"type":"display","monitors_at_least":2}
- notification  Windows 右下角跳出符合的通知           {"type":"notification","app":"Teams","keyword":"緊急"}
- idle          使用者離開電腦（沒碰鍵盤滑鼠）滿 N 分鐘 {"type":"idle","minutes":5}
                （原 idle_autonomy_engine 的「離席時自動做維護」併到這裡：要做什麼由排程內容決定）
- user_return   使用者離開至少 N 分鐘後回到電腦         {"type":"user_return","away_minutes":10}
                （原「回歸簡報」：例如回來時摘要離開期間排程做了什麼、Git 有哪些變更）

共通：cooldown_seconds（同一排程兩次觸發的最短間隔，預設 60）。
觸發時呼叫 ScheduleManager.fire_event()：排程立刻變成「到期」，由原本的排程執行引擎接手
（一樣會等空檔、記錄結果、失敗重試），觸發內容會附在這一輪給 AI 的指示裡。

全部用輪詢（每 2 秒一次，通知每 10 秒），只讀系統狀態、不掛任何系統掛鉤，關掉程式就停止。
"""
from __future__ import annotations

import fnmatch
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

EVENT_TYPES = ("file", "process_exit", "process_start", "window", "network", "display", "notification",
               "idle", "user_return")


def idle_seconds() -> float:
    """距離使用者上次碰鍵盤／滑鼠幾秒（GetLastInputInfo）。"""
    try:
        import win32api
        return max(0.0, (win32api.GetTickCount() - win32api.GetLastInputInfo()) / 1000.0)
    except Exception:
        return 0.0
_PARTIAL_SUFFIXES = (".crdownload", ".part", ".partial", ".tmp", ".download", ".opdownload")
_MAX_SCAN = 5000


def describe_event(ev: Dict[str, Any]) -> str:
    """排程卡片上顯示的白話說明。"""
    t = (ev or {}).get("type")
    if t == "file":
        acts = "／".join({"created": "新增", "modified": "修改", "deleted": "刪除"}.get(a, a)
                        for a in (ev.get("actions") or ["created"]))
        return f"當「{ev.get('folder', '')}」{acts} {ev.get('pattern') or '*'}"
    if t == "process_exit":
        return f"當 {ev.get('process') or ev.get('cmdline_contains')} 結束"
    if t == "process_start":
        return f"當 {ev.get('process') or ev.get('cmdline_contains')} 啟動"
    if t == "window":
        return f"當出現「{ev.get('title_contains', '')}」視窗"
    if t == "network":
        return f"當連上網路「{ev.get('name', '')}」"
    if t == "display":
        return f"當螢幕數量 ≥ {ev.get('monitors_at_least', 2)}"
    if t == "notification":
        bits = [b for b in (ev.get("app"), ev.get("keyword")) if b]
        return "當收到通知" + (f"（{'、'.join(bits)}）" if bits else "")
    if t == "idle":
        return f"當你離開電腦滿 {ev.get('minutes', 5)} 分鐘"
    if t == "user_return":
        return f"當你離開 {ev.get('away_minutes', 10)} 分鐘以上後回來"
    return "事件觸發"


def validate_event(ev: Any) -> Optional[str]:
    """回傳錯誤訊息；沒問題回傳 None。"""
    if not isinstance(ev, dict):
        return "event 必須是物件"
    t = ev.get("type")
    if t not in EVENT_TYPES:
        return f"不支援的事件類型：{t}（可用：{', '.join(EVENT_TYPES)}）"
    if t == "file":
        folder = expand(ev.get("folder") or "")
        if not folder or not Path(folder).is_dir():
            return f"要監看的資料夾不存在：{ev.get('folder')}"
    if t in ("process_exit", "process_start") and not (ev.get("process") or ev.get("cmdline_contains")):
        return "請填 process（程式名稱，如 python.exe）或 cmdline_contains"
    if t == "window" and not ev.get("title_contains"):
        return "請填 title_contains"
    if t == "network" and not ev.get("name"):
        return "請填 name（Wi-Fi 或網路設定檔名稱）"
    return None


def expand(p: str) -> str:
    try:
        from core import runtime_paths as _rp
        return str(_rp.expand_path(p))
    except Exception:
        return os.path.expandvars(os.path.expanduser(p))


# ================================================================ 各類偵測器
class _FileWatch:
    """輪詢資料夾快照；下載中的暫存檔與大小還在變動的檔案會等穩定後才算「新增」。"""

    def __init__(self, ev: Dict[str, Any]):
        self.folder = Path(expand(ev.get("folder") or ""))
        self.pattern = str(ev.get("pattern") or "*")
        self.actions = set(ev.get("actions") or ["created"])
        self.recursive = bool(ev.get("recursive"))
        self.snap: Optional[Dict[str, Tuple[float, int]]] = None
        self.pending: Dict[str, Dict[str, Any]] = {}

    def _scan(self) -> Dict[str, Tuple[float, int]]:
        out: Dict[str, Tuple[float, int]] = {}
        try:
            it = self.folder.rglob("*") if self.recursive else self.folder.iterdir()
            for i, p in enumerate(it):
                if i > _MAX_SCAN:
                    break
                try:
                    if not p.is_file():
                        continue
                    name = p.name
                    if name.lower().endswith(_PARTIAL_SUFFIXES) or name.startswith("~$"):
                        continue
                    if not fnmatch.fnmatch(name.lower(), self.pattern.lower()):
                        continue
                    st = p.stat()
                    out[str(p)] = (st.st_mtime, st.st_size)
                except OSError:
                    continue
        except OSError:
            pass
        return out

    def poll(self) -> List[Dict[str, Any]]:
        cur = self._scan()
        if self.snap is None:
            self.snap = cur
            return []
        events: List[Dict[str, Any]] = []
        now = time.time()
        for path, (mt, size) in cur.items():
            old = self.snap.get(path)
            kind = "created" if old is None else ("modified" if old != (mt, size) else None)
            if kind and kind in self.actions and path not in self.pending:
                self.pending[path] = {"kind": kind, "size": size, "since": now}
        for path in list(self.pending):
            pend = self.pending[path]
            info = cur.get(path)
            if info is None:
                self.pending.pop(path, None)
                continue
            if info[1] != pend["size"]:
                pend["size"], pend["since"] = info[1], now   # 還在寫入，重新計時
                continue
            if now - pend["since"] >= 2.0:                  # 大小 2 秒沒變才算完成
                events.append({"action": pend["kind"], "path": path, "size": info[1]})
                self.pending.pop(path, None)
        if "deleted" in self.actions:
            for path in set(self.snap) - set(cur):
                events.append({"action": "deleted", "path": path})
        self.snap = cur
        return events


def _process_table() -> Dict[int, Tuple[str, str]]:
    import psutil
    out: Dict[int, Tuple[str, str]] = {}
    for p in psutil.process_iter(["pid", "name"]):
        try:
            out[p.info["pid"]] = ((p.info.get("name") or "").lower(), "")
        except Exception:
            continue
    return out


def _cmdline(pid: int) -> str:
    try:
        import psutil
        return " ".join(psutil.Process(pid).cmdline())
    except Exception:
        return ""


class _ProcessWatch:
    def __init__(self, ev: Dict[str, Any], start: bool):
        self.name = str(ev.get("process") or "").lower()
        self.cmd = str(ev.get("cmdline_contains") or "").lower()
        self.start = start
        self.tracked: Optional[Dict[int, str]] = None   # pid → 名稱

    def _matching(self, table: Dict[int, Tuple[str, str]]) -> Dict[int, str]:
        out: Dict[int, str] = {}
        for pid, (name, _) in table.items():
            if self.name and name != self.name:
                continue
            if self.cmd:
                prev = (self.tracked or {}).get(pid)
                if prev is None and self.cmd not in _cmdline(pid).lower():
                    continue
            out[pid] = name
        return out

    def poll(self, table: Dict[int, Tuple[str, str]]) -> List[Dict[str, Any]]:
        cur = self._matching(table)
        if self.tracked is None:
            self.tracked = cur
            return []
        if self.start:
            evs = [{"action": "started", "pid": pid, "process": n} for pid, n in cur.items() if pid not in self.tracked]
        else:
            evs = [{"action": "exited", "pid": pid, "process": n} for pid, n in self.tracked.items() if pid not in cur]
        self.tracked = cur
        return evs


def _window_titles() -> List[Tuple[int, str]]:
    import win32gui
    out: List[Tuple[int, str]] = []

    def _cb(h, _):
        try:
            if win32gui.IsWindowVisible(h):
                t = win32gui.GetWindowText(h)
                if t:
                    out.append((h, t))
        except Exception:
            pass
        return True
    win32gui.EnumWindows(_cb, None)
    return out


class _WindowWatch:
    def __init__(self, ev: Dict[str, Any]):
        self.needle = str(ev.get("title_contains") or "").lower()
        self.seen: Optional[Set[int]] = None

    def poll(self, titles: List[Tuple[int, str]]) -> List[Dict[str, Any]]:
        cur = {h: t for h, t in titles if self.needle in t.lower()}
        if self.seen is None:
            self.seen = set(cur)
            return []
        evs = [{"action": "window_appeared", "hwnd": h, "title": t} for h, t in cur.items() if h not in self.seen]
        self.seen = set(cur)
        return evs


def current_network_names() -> List[str]:
    """目前連線中的網路設定檔名稱（Wi-Fi 通常就是 SSID）。用物件屬性，不解析語系文字。"""
    import json
    import subprocess
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "Get-NetConnectionProfile | Select-Object -ExpandProperty Name | ConvertTo-Json -Compress"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(r.stdout.strip() or "[]")
        return [data] if isinstance(data, str) else [str(x) for x in (data or [])]
    except Exception:
        return []


class _NetworkWatch:
    def __init__(self, ev: Dict[str, Any]):
        self.name = str(ev.get("name") or "").lower()
        self.was: Optional[bool] = None

    def poll(self, names: Optional[List[str]]) -> List[Dict[str, Any]]:
        if names is None:
            return []
        now = any(self.name == n.lower() or self.name in n.lower() for n in names)
        fired = self.was is False and now
        self.was = now
        return [{"action": "network_connected", "networks": names}] if fired else []


class _DisplayWatch:
    def __init__(self, ev: Dict[str, Any]):
        self.n = int(ev.get("monitors_at_least") or 2)
        self.was: Optional[bool] = None

    def poll(self, count: int) -> List[Dict[str, Any]]:
        now = count >= self.n
        fired = self.was is False and now
        self.was = now
        return [{"action": "display_connected", "monitors": count}] if fired else []


_NOTIF_DB = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Windows" / "Notifications" / "wpndatabase.db"


def read_new_notifications(after_id: int) -> Tuple[int, List[Dict[str, Any]]]:
    """讀 Windows 通知資料庫（複製一份到暫存再讀，不動原檔）。回傳 (最大 Id, 新通知清單)。"""
    if not _NOTIF_DB.exists():
        return after_id, []
    tmp = tempfile.mkdtemp(prefix="syntra_wpn_")
    try:
        for suf in ("", "-wal", "-shm"):
            src = Path(str(_NOTIF_DB) + suf)
            if src.exists():
                shutil.copy2(src, Path(tmp) / ("w.db" + suf))
        con = sqlite3.connect(str(Path(tmp) / "w.db"))
        try:
            rows = con.execute(
                "SELECT n.Id, h.PrimaryId, n.Payload, n.ArrivalTime FROM Notification n "
                "LEFT JOIN NotificationHandler h ON h.RecordId = n.HandlerId "
                "WHERE n.Type = 'toast' AND n.Id > ? ORDER BY n.Id", (int(after_id),)).fetchall()
            max_id = con.execute("SELECT COALESCE(MAX(Id), 0) FROM Notification").fetchone()[0]
        finally:
            con.close()
    except Exception:
        return after_id, []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    out = []
    for nid, app, payload, _arr in rows:
        if isinstance(payload, bytes):
            payload = payload.decode("utf-8", "replace")
        texts = re.findall(r"<text[^>]*>(.*?)</text>", payload or "", flags=re.S)
        import html as _html
        texts = [_html.unescape(re.sub(r"<[^>]+>", "", t)).strip() for t in texts]
        out.append({"id": int(nid), "app": str(app or ""), "text": "\n".join(t for t in texts if t)[:1500]})
    return int(max_id or after_id), out


class _NotificationWatch:
    def __init__(self, ev: Dict[str, Any]):
        self.app = str(ev.get("app") or "").lower()
        self.keyword = str(ev.get("keyword") or "").lower()

    def match(self, notes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        evs = []
        for n in notes:
            if self.app and self.app not in n["app"].lower():
                continue
            if self.keyword and self.keyword not in n["text"].lower():
                continue
            evs.append({"action": "notification", "app": n["app"], "text": n["text"]})
        return evs


class _IdleWatch:
    """離開電腦（idle）／回到電腦（user_return）。一次離開只觸發一次。"""

    def __init__(self, ev: Dict[str, Any], returning: bool):
        self.returning = returning
        key = "away_minutes" if returning else "minutes"
        self.threshold = max(0.05, float(ev.get(key) or (10 if returning else 5))) * 60
        self.away_since: Optional[float] = None   # 這次離開從何時開始（只在超過門檻後記）
        self.fired = False

    def poll(self, idle_sec: float, now: float) -> List[Dict[str, Any]]:
        if idle_sec >= self.threshold:
            if self.away_since is None:
                self.away_since = now - idle_sec
                self.fired = False
            if not self.returning and not self.fired:
                self.fired = True
                return [{"action": "user_idle", "idle_minutes": round(idle_sec / 60, 1)}]
            return []
        if self.away_since is not None:           # 剛回來
            away = now - idle_sec - self.away_since
            self.away_since = None
            if self.returning:
                return [{"action": "user_returned", "away_minutes": round(away / 60, 1),
                         "away_from": time.strftime("%H:%M", time.localtime(now - away))}]
        return []


# ================================================================ 引擎
class EventTriggerEngine:
    """背景執行緒：定期讀排程清單、為每個事件排程建立偵測器，事件發生就 fire_event。"""

    def __init__(self, manager, poll_seconds: float = 2.0, notification_seconds: float = 10.0,
                 network_seconds: float = 20.0, on_fire: Optional[Callable[[Dict[str, Any], Dict[str, Any]], None]] = None):
        self.manager = manager
        self.poll_seconds = poll_seconds
        self.notification_seconds = notification_seconds
        self.network_seconds = network_seconds
        self.on_fire = on_fire
        self._watchers: Dict[str, Tuple[str, Any]] = {}   # sched_id → (事件設定簽章, 偵測器)
        self._last_fire: Dict[str, float] = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._notif_max_id: Optional[int] = None
        self._last_notif = 0.0
        self._last_net = 0.0
        self._net_names: Optional[List[str]] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="syntra-schedule-events")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:
                pass
            self._stop.wait(self.poll_seconds)

    # ------------------------------------------------------------
    def _sync_watchers(self) -> List[Dict[str, Any]]:
        tasks = [t for t in self.manager.list_schedules() if t.get("enabled") and isinstance(t.get("event"), dict)]
        live = set()
        for t in tasks:
            ev = t["event"]
            sig = repr(sorted(ev.items()))
            live.add(t["id"])
            if self._watchers.get(t["id"], ("",))[0] == sig:
                continue
            kind = ev.get("type")
            w: Any = None
            if kind == "file":
                w = _FileWatch(ev)
            elif kind in ("process_exit", "process_start"):
                w = _ProcessWatch(ev, start=(kind == "process_start"))
            elif kind == "window":
                w = _WindowWatch(ev)
            elif kind == "network":
                w = _NetworkWatch(ev)
            elif kind == "display":
                w = _DisplayWatch(ev)
            elif kind == "notification":
                w = _NotificationWatch(ev)
            elif kind in ("idle", "user_return"):
                w = _IdleWatch(ev, returning=(kind == "user_return"))
            if w is not None:
                self._watchers[t["id"]] = (sig, w)
        for sid in list(self._watchers):
            if sid not in live:
                self._watchers.pop(sid, None)
        return tasks

    def poll_once(self) -> List[Tuple[str, Dict[str, Any]]]:
        """跑一輪偵測；回傳這輪觸發的 [(sched_id, 事件內容)]（測試用）。"""
        tasks = self._sync_watchers()
        if not tasks:
            return []
        by_id = {t["id"]: t for t in tasks}
        kinds = {w.__class__.__name__ for _, w in self._watchers.values()}
        table = _process_table() if "_ProcessWatch" in kinds else {}
        titles = _window_titles() if "_WindowWatch" in kinds else []
        monitors = 0
        if "_DisplayWatch" in kinds:
            import ctypes
            monitors = int(ctypes.windll.user32.GetSystemMetrics(80))  # SM_CMONITORS
        now = time.time()
        net_names = None
        if "_NetworkWatch" in kinds and (now - self._last_net >= self.network_seconds or self._net_names is None):
            self._last_net = now
            net_names = self._net_names = current_network_names()
        notes: List[Dict[str, Any]] = []
        if "_NotificationWatch" in kinds and now - self._last_notif >= self.notification_seconds:
            self._last_notif = now
            if self._notif_max_id is None:
                base, _ = read_new_notifications(10 ** 12)   # 只取目前最大 Id 當起點
                # 讀不到資料庫時函式會原樣回傳 10**12：不能拿來當起點（之後的通知 Id 都比它小、全部漏掉），下次再試
                self._notif_max_id = None if base >= 10 ** 12 else base
            else:
                self._notif_max_id, notes = read_new_notifications(self._notif_max_id)

        idle_now = idle_seconds() if "_IdleWatch" in kinds else 0.0
        fired: List[Tuple[str, Dict[str, Any]]] = []
        for sid, (_sig, w) in list(self._watchers.items()):
            try:
                if isinstance(w, _FileWatch):
                    evs = w.poll()
                elif isinstance(w, _ProcessWatch):
                    evs = w.poll(table)
                elif isinstance(w, _WindowWatch):
                    evs = w.poll(titles)
                elif isinstance(w, _NetworkWatch):
                    evs = w.poll(net_names)
                elif isinstance(w, _DisplayWatch):
                    evs = w.poll(monitors)
                elif isinstance(w, _NotificationWatch):
                    evs = w.match(notes)
                elif isinstance(w, _IdleWatch):
                    evs = w.poll(idle_now, now)
                else:
                    evs = []
            except Exception:
                evs = []
            held = getattr(self, "_held", None)
            if held is None:
                held = self._held = {}
            if not evs and not held.get(sid):
                continue
            task = by_id.get(sid) or {}
            cooldown = float((task.get("event") or {}).get("cooldown_seconds") or 60)
            if now - self._last_fire.get(sid, 0) < cooldown:
                # 冷卻中：觀察器已經把這些事件「用掉」了（快照已更新），丟掉就永遠不會再出現；先存著，冷卻過了一起送
                if evs:
                    held[sid] = (held.get(sid) or []) + list(evs)
                    held[sid] = held[sid][-40:]
                continue
            evs = (held.pop(sid, None) or []) + list(evs)
            self._last_fire[sid] = now
            payload = {"type": (task.get("event") or {}).get("type"), "at": now, "items": evs[:20]}
            if self.manager.fire_event(sid, payload):
                fired.append((sid, payload))
                if self.on_fire:
                    try:
                        self.on_fire(task, payload)
                    except Exception:
                        pass
        return fired


def format_event_for_prompt(payload: Dict[str, Any]) -> str:
    """把觸發內容寫成給 AI 看的幾行字。"""
    if not payload:
        return ""
    lines = [f"【觸發事件】{payload.get('type')}（{time.strftime('%m-%d %H:%M:%S', time.localtime(payload.get('at') or time.time()))}）"]
    for it in (payload.get("items") or [])[:20]:
        act = it.get("action")
        if act in ("created", "modified", "deleted"):
            lines.append(f"- 檔案{ {'created': '新增', 'modified': '修改', 'deleted': '刪除'}[act] }：{it.get('path')}")
        elif act in ("started", "exited"):
            lines.append(f"- 程式{'啟動' if act == 'started' else '結束'}：{it.get('process')}（PID {it.get('pid')}）")
        elif act == "window_appeared":
            lines.append(f"- 出現視窗：{it.get('title')}（hwnd={it.get('hwnd')}）")
        elif act == "network_connected":
            lines.append(f"- 已連上網路：{', '.join(it.get('networks') or [])}")
        elif act == "display_connected":
            lines.append(f"- 目前螢幕數量：{it.get('monitors')}")
        elif act == "notification":
            lines.append(f"- 通知（{it.get('app')}）：{it.get('text')}")
        elif act == "user_idle":
            lines.append(f"- 使用者已離開電腦約 {it.get('idle_minutes')} 分鐘（可以做不需要使用者在場的背景維護；"
                         "使用者一回來就應該停下，不要搶畫面）")
        elif act == "user_returned":
            lines.append(f"- 使用者剛回到電腦（{it.get('away_from')} 起離開約 {it.get('away_minutes')} 分鐘）；"
                         "回報請簡短，先講離開期間發生的重點")
    lines.append("這一輪是因為上面的事件而執行，請針對這些檔案／程式／通知處理。")
    return "\n".join(lines)
