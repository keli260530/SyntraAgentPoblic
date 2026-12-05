"""
core/episodic_timeline_memory.py
================================
本機活動時間軸（Local Recall，純文字、不存截圖）

前景視窗停留超過 dwell_seconds（預設 5 秒）就記一筆：時間、視窗標題、程式、瀏覽器網址、
以及畫面上前 500 字可見文字（UI Automation 讀取，零截圖）。存進本機 SQLite＋FTS5（trigram，中英文都能部分比對），
之後可以問「我昨天下午看的那篇講 Rust async 的文章在哪？」「剛剛那個報價單填多少？」。

隱私設計：
- 預設關閉，使用者在設定開啟（settings: activity_timeline = true）才會開始記錄。
- 不記：密碼管理器、Syntra 自己、無痕／InPrivate 視窗、標題含密碼／登入／銀行等字樣的視窗、使用者自訂排除清單。
- 存檔前遮罩金鑰／密碼；預設只保留 30 天，可一鍵清除。
- 檔案只在本機使用者資料夾，不會上傳。
"""

import os
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import psutil
import win32gui
import win32process

_BROWSERS = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe"}
_DEFAULT_EXCLUDED_PROCS = {
    "1password.exe", "bitwarden.exe", "keepass.exe", "keepassxc.exe", "lastpass.exe", "dashlane.exe",
    "enpass.exe", "nordpass.exe", "proton pass.exe", "credentialuibroker.exe", "consent.exe", "logonui.exe",
    "lockapp.exe",
}
_EXCLUDED_TITLE = re.compile(
    r"inprivate|incognito|無痕|隱私瀏覽|private browsing|密碼|password|passwd|登入|sign in|log ?in|"
    r"網路銀行|網銀|bank|信用卡|credit card|驗證碼|otp|2fa|authenticator", re.I)
MAX_TEXT = 500


def _uia_snapshot(hwnd: int, want_url: bool) -> Dict[str, str]:
    """用 UI Automation 讀網址列與可見文字（不截圖）。任何失敗都回傳空值。"""
    out: Dict[str, str] = {}
    try:
        import uiautomation as auto
        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            if root is None:
                return out
            if want_url:
                try:
                    edit = root.EditControl(searchDepth=12, foundIndex=1)
                    if edit.Exists(0.2, 0):
                        val = (edit.GetValuePattern().Value or "").strip()
                        if val and " " not in val and "." in val:
                            out["url"] = val[:500]
                except Exception:
                    pass
            text = ""
            try:
                doc = root.DocumentControl(searchDepth=14, foundIndex=1)
                if doc.Exists(0.2, 0):
                    tp = doc.GetTextPattern()
                    if tp is not None:
                        text = tp.DocumentRange.GetText(MAX_TEXT * 2) or ""
            except Exception:
                text = ""
            if not text:   # 沒有文件區塊：收集前幾十個有名字的文字元件
                parts: List[str] = []
                try:
                    for ctrl, _depth in auto.WalkControl(root, maxDepth=8):
                        if ctrl.ControlTypeName in ("TextControl", "EditControl", "DocumentControl", "ListItemControl"):
                            nm = (ctrl.Name or "").strip()
                            if nm and len(nm) > 1:
                                parts.append(nm)
                        if sum(len(p) for p in parts) > MAX_TEXT * 2 or len(parts) > 80:
                            break
                except Exception:
                    pass
                text = " ".join(parts)
            if text:
                out["text"] = re.sub(r"\s+", " ", text).strip()[:MAX_TEXT]
    except Exception:
        pass
    return out


class EpisodicTimelineMemory:
    def __init__(self, db_path: str = "", sample_interval: float = 3.0, dwell_seconds: float = 5.0,
                 retention_days: float = 30.0, capture_content: bool = True,
                 sanitize: Optional[Callable[[str], str]] = None, excluded: Optional[List[str]] = None):
        if not db_path:
            try:
                from core.user_data_vault import user_vault
                db_path = str(user_vault.data_file("activity_timeline.db"))
            except Exception:
                from core import runtime_paths as _rp_user
                db_path = str(_rp_user.writable_data_dir() / "activity_timeline.db")
        self.db_path = db_path
        self.sample_interval = sample_interval
        self.dwell_seconds = dwell_seconds
        self.retention_days = retention_days
        self.capture_content = capture_content
        self.sanitize = sanitize or (lambda s: s)
        self.excluded = {e.lower() for e in (excluded or [])}
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._last_entry = {"title": "", "process_name": "", "pid": 0, "hwnd": 0}
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        self._init_db()

    # ------------------------------------------------------------ 資料庫
    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=5)

    def _init_db(self):
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS timeline (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp REAL,
                    datetime_str TEXT,
                    window_title TEXT,
                    process_name TEXT,
                    process_id INTEGER,
                    duration_seconds REAL
                )""")
            cols = {r[1] for r in conn.execute("PRAGMA table_info(timeline)")}
            for col in ("url", "visible_text"):
                if col not in cols:
                    conn.execute(f"ALTER TABLE timeline ADD COLUMN {col} TEXT DEFAULT ''")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_timestamp ON timeline(timestamp)")
            try:
                conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS timeline_fts USING fts5("
                             "window_title, process_name, url, visible_text, content='timeline', content_rowid='id', "
                             "tokenize='trigram')")
                self._fts = True
            except sqlite3.OperationalError:
                self._fts = False
            conn.commit()

    # ------------------------------------------------------------ 監看
    def start(self):
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._monitor_loop, daemon=True, name="syntra-activity-timeline")
        self._thread.start()

    def stop(self):
        self._running = False

    def is_running(self) -> bool:
        return self._running

    def _is_excluded(self, title: str, pname: str) -> bool:
        p = (pname or "").lower()
        if p in _DEFAULT_EXCLUDED_PROCS or p in self.excluded:
            return True
        if any(e and e in (title or "").lower() for e in self.excluded):
            return True
        return bool(_EXCLUDED_TITLE.search(title or ""))

    def _monitor_loop(self):
        last_switch_time = time.time()
        last_prune = 0.0
        my_pid = os.getpid()
        while self._running:
            try:
                hwnd = win32gui.GetForegroundWindow()
                if hwnd and win32gui.IsWindow(hwnd):
                    title = win32gui.GetWindowText(hwnd).strip()
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    pname = ""
                    try:
                        pname = psutil.Process(pid).name()
                    except Exception:
                        pass
                    now = time.time()
                    if title and (title != self._last_entry["title"] or pname != self._last_entry["process_name"]):
                        prev = dict(self._last_entry)
                        duration = now - last_switch_time
                        if prev["title"] and prev["pid"] != my_pid and duration >= self.dwell_seconds \
                                and not self._is_excluded(prev["title"], prev["process_name"]):
                            extra = prev.get("snapshot") or {}
                            self._record_entry(last_switch_time, prev["title"], prev["process_name"], prev["pid"],
                                               round(duration, 2), url=extra.get("url", ""), visible_text=extra.get("text", ""))
                        self._last_entry = {"title": title, "process_name": pname, "pid": pid, "hwnd": hwnd,
                                            "snapshot": None}
                        last_switch_time = now
                    elif (self.capture_content and self._last_entry.get("snapshot") is None
                          and now - last_switch_time >= self.dwell_seconds and pid != my_pid
                          and not self._is_excluded(title, pname)):
                        # 停留夠久才讀一次內容（每個視窗只讀一次）
                        self._last_entry["snapshot"] = _uia_snapshot(hwnd, pname.lower() in _BROWSERS)
                if time.time() - last_prune > 3600:
                    last_prune = time.time()
                    self.prune()
            except Exception:
                pass
            time.sleep(self.sample_interval)

    def _record_entry(self, timestamp: float, window_title: str, process_name: str, pid: int,
                      duration_seconds: float, url: str = "", visible_text: str = ""):
        if duration_seconds < 1.0:
            return
        dt_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))
        title = self.sanitize(window_title or "")
        url = self.sanitize(url or "")
        text = self.sanitize(visible_text or "")
        with self._lock:
            try:
                with self._connect() as conn:
                    cur = conn.execute("""
                        INSERT INTO timeline (timestamp, datetime_str, window_title, process_name, process_id,
                                              duration_seconds, url, visible_text)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                       (timestamp, dt_str, title, process_name, pid, duration_seconds, url, text))
                    if getattr(self, "_fts", False):
                        conn.execute("INSERT INTO timeline_fts(rowid, window_title, process_name, url, visible_text) "
                                     "VALUES (?, ?, ?, ?, ?)", (cur.lastrowid, title, process_name, url, text))
                    conn.commit()
            except Exception:
                pass

    # ------------------------------------------------------------ 查詢
    @staticmethod
    def _row(r) -> Dict[str, Any]:
        return {"time": r[0], "title": r[1], "process": r[2], "duration_sec": r[3],
                "url": r[4] if len(r) > 4 else "", "text": r[5] if len(r) > 5 else ""}

    def search_history(self, query: str, limit: int = 15, since: Optional[float] = None,
                       until: Optional[float] = None) -> List[Dict[str, Any]]:
        """關鍵字找過去看過的視窗／網頁／文件（標題、網址、可見文字都比對）。"""
        q = (query or "").strip()
        since = since or 0
        until = until or time.time() + 1
        cols = "t.datetime_str, t.window_title, t.process_name, t.duration_seconds, t.url, t.visible_text"
        with self._lock:
            try:
                with self._connect() as conn:
                    rows = []
                    words = [w for w in re.split(r"\s+", q) if w]
                    if getattr(self, "_fts", False) and words and all(len(w) >= 3 for w in words):
                        expr = " AND ".join('"' + w.replace('"', '""') + '"' for w in words)
                        rows = conn.execute(
                            f"SELECT {cols} FROM timeline_fts f JOIN timeline t ON t.id = f.rowid "
                            "WHERE timeline_fts MATCH ? AND t.timestamp BETWEEN ? AND ? "
                            "ORDER BY bm25(timeline_fts), t.timestamp DESC LIMIT ?",
                            (expr, since, until, limit)).fetchall()
                    if not rows:
                        conds = " AND ".join(["(t.window_title LIKE ? OR t.process_name LIKE ? OR t.url LIKE ? "
                                              "OR t.visible_text LIKE ?)"] * max(1, len(words)))
                        params: List[Any] = []
                        for w in (words or [q]):
                            params += [f"%{w}%"] * 4
                        rows = conn.execute(
                            f"SELECT {cols} FROM timeline t WHERE {conds} AND t.timestamp BETWEEN ? AND ? "
                            "ORDER BY t.timestamp DESC LIMIT ?", (*params, since, until, limit)).fetchall()
                    return [self._row(r) for r in rows]
            except Exception:
                return []

    def get_recent_summary(self, hours: float = 2.0) -> List[Dict[str, Any]]:
        """最近幾小時的時間軸（新到舊）。"""
        threshold = time.time() - (hours * 3600)
        with self._lock:
            try:
                with self._connect() as conn:
                    rows = conn.execute(
                        "SELECT datetime_str, window_title, process_name, duration_seconds, url, visible_text "
                        "FROM timeline WHERE timestamp >= ? ORDER BY id DESC", (threshold,)).fetchall()
                    return [self._row(r) for r in rows]
            except Exception:
                return []

    def prune(self) -> int:
        """刪除超過保留天數的紀錄。"""
        cutoff = time.time() - self.retention_days * 86400
        return self._delete("timestamp < ?", (cutoff,))

    def clear(self, hours: Optional[float] = None) -> int:
        """清除全部，或只清除最近 N 小時。"""
        if hours:
            return self._delete("timestamp >= ?", (time.time() - hours * 3600,))
        return self._delete("1 = 1", ())

    def _delete(self, where: str, params) -> int:
        with self._lock:
            try:
                with self._connect() as conn:
                    ids = [r[0] for r in conn.execute(f"SELECT id FROM timeline WHERE {where}", params)]
                    if not ids:
                        return 0
                    if getattr(self, "_fts", False):
                        for i in ids:
                            conn.execute("INSERT INTO timeline_fts(timeline_fts, rowid, window_title, process_name, url, "
                                         "visible_text) SELECT 'delete', id, window_title, process_name, url, visible_text "
                                         "FROM timeline WHERE id = ?", (i,))
                    conn.execute(f"DELETE FROM timeline WHERE {where}", params)
                    conn.commit()
                    return len(ids)
            except Exception:
                return 0


# ---------------------------------------------------------------- 全域（延遲建立，開啟設定才啟動）
_instance: Optional[EpisodicTimelineMemory] = None


def get_timeline(**kwargs) -> EpisodicTimelineMemory:
    global _instance
    if _instance is None:
        _instance = EpisodicTimelineMemory(**kwargs)
    return _instance


def __getattr__(name):   # 舊程式用 `timeline_memory` 單例名稱
    if name == "timeline_memory":
        return get_timeline()
    raise AttributeError(name)


# ---------------------------------------------------------------- 給 agent 的工具
TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "recall_activity",
     "description": ("查使用者過去在電腦上看過什麼（本機活動時間軸：視窗標題、網址、可見文字）。"
                     "使用者問「我昨天下午看的那篇…在哪」「剛剛那個報價單填多少」「上週在弄哪個專案」時用。"
                     "需要使用者在設定開啟活動時間軸才有資料。"),
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "關鍵字（可多個，用空白分隔）；留空＝列出這段時間的活動"},
         "hours_ago_from": {"type": "number", "description": "從幾小時前開始找（例如昨天下午約 18~30），預設 168（7 天）"},
         "hours_ago_to": {"type": "number", "description": "找到幾小時前為止，預設 0（現在）"},
         "limit": {"type": "integer", "description": "最多幾筆，預設 15"}}}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}


def run_tool(name: str, args: Dict[str, Any]) -> str:
    import json
    if name != "recall_activity":
        return f"❌ 未知的工具：{name}"
    tl = get_timeline()
    now = time.time()
    since = now - float(args.get("hours_ago_from") or 168) * 3600
    until = now - float(args.get("hours_ago_to") or 0) * 3600
    limit = max(1, min(int(args.get("limit") or 15), 50))
    q = str(args.get("query") or "").strip()
    if q:
        rows = tl.search_history(q, limit=limit, since=since, until=until)
    else:
        rows = [r for r in tl.get_recent_summary(hours=(now - since) / 3600)][:limit]
    if not rows:
        hint = "" if tl.is_running() else "（活動時間軸目前沒有開啟：請到設定開啟「活動時間軸」後才會開始記錄）"
        return "沒有找到符合的活動紀錄。" + hint
    return json.dumps(rows, ensure_ascii=False, indent=1)
