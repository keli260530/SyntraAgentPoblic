import json
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, List, Optional
import uuid

from . import schedule_recurrence as _rec

# 多執行緒（UI 定時器＋AI 工具在背景執行緒）同時讀寫同一份 JSON 時用同一把鎖
_FILE_LOCK = threading.RLock()
# 本次程式啟動時間：比這更早開始、卻還標記「執行中」的排程＝上次程式中途關閉，要收尾
_PROCESS_START = time.time()

HISTORY_KEEP = 20
RESULT_STATUSES = ("success", "failed", "goal_reached", "skipped", "partial", "cancelled", "interrupted")
_FAIL_STATUSES = ("failed", "interrupted")

_DEFAULT_FIELDS: Dict[str, Any] = {
    "interval_minutes": 60,
    "cron": "",
    "one_shot": False,
    "enabled": True,
    "last_run": 0,
    "next_run": 0,
    "end_at": None,
    "max_runs": None,
    "run_count": 0,
    "done_when": "",
    "max_retries": 1,
    "retry_delay_minutes": 5,
    "retry_count": 0,
    "catch_up": "once",          # 程式關著時錯過：once＝開機後補跑一次；skip＝跳過直接排下一次
    "run_timeout_minutes": 90,
    "status": "idle",            # idle / running / waiting
    "wait_reason": "",
    "last_status": "",
    "last_summary": "",
    "current_run": None,
    "history": [],
    "event": None,               # 系統事件觸發（見 core/schedule_events.py）；有值時不依時間執行
    "pending_event": None,       # 已觸發、等待執行的事件內容
}


class ScheduleManager:
    """
    排程專區管理器
    - 週期（每 N 分鐘或 cron）、單次、結束時間／次數上限
    - 每次執行都有紀錄：開始、結果（AI 依完成標準自行判斷回報）、摘要
    - 失敗自動重試、達成目標自動停用、程式關閉期間錯過的排程依策略補跑或跳過
    - 任務內容完全由使用者／AI 決定，這裡不寫死任何任務邏輯
    """

    def __init__(self, config_path: Optional[Path] = None):
        if config_path is None and os.environ.get("SYNTRA_SCHEDULES_FILE"):
            # 測驗／練習用：排程寫到獨立檔案，不會被使用者開著的桌面版拿去執行
            config_path = Path(os.environ["SYNTRA_SCHEDULES_FILE"])
        if config_path is None:
            from core.user_data_vault import user_vault
            self.config_path = user_vault.schedules_file
        else:
            self.config_path = Path(config_path)
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_defaults()

    # ---------------- 檔案存取 ----------------
    def _ensure_defaults(self):
        with _FILE_LOCK:
            if self.config_path.exists():
                return
            now = time.time()
            default_tasks = [
                self._normalize({
                    "id": "sched_check_code",
                    "name": "🔭 定時檢查寫程式視窗狀態",
                    "prompt": "請在背景檢查寫程式視窗（VS Code / Cursor / Antigravity），確認目前 AI 生成結果或編譯輸出是否有錯誤。",
                    "interval_minutes": 30,
                    "enabled": False,
                    "next_run": now + 1800,
                }),
                self._normalize({
                    "id": "sched_check_git",
                    "name": "🧪 定期工作目錄 Git 狀態巡檢",
                    "prompt": "請在背景檢查目前工作目錄的 Git 狀態與未提交變更，提醒需留意的程式檔案。",
                    "interval_minutes": 60,
                    "enabled": False,
                    "next_run": now + 3600,
                }),
            ]
            self._save_all(default_tasks)

    @staticmethod
    def _normalize(t: Dict[str, Any]) -> Dict[str, Any]:
        """舊版檔案缺欄位時補上預設值（不覆蓋既有值）。"""
        for k, v in _DEFAULT_FIELDS.items():
            if k not in t:
                t[k] = list(v) if isinstance(v, list) else v
        t.setdefault("created_at", t.get("last_run") or time.time())
        return t

    def _load_all(self) -> List[Dict[str, Any]]:
        with _FILE_LOCK:
            if not self.config_path.exists():
                return []
            try:
                with self.config_path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                return []
            if not isinstance(data, list):
                return []
            return [self._normalize(t) for t in data if isinstance(t, dict) and t.get("id")]

    def _save_all(self, tasks: List[Dict[str, Any]]) -> None:
        with _FILE_LOCK:
            temp_path = self.config_path.with_suffix(".tmp")
            with temp_path.open("w", encoding="utf-8") as f:
                json.dump(tasks, f, ensure_ascii=False, indent=2)
            temp_path.replace(self.config_path)

    def _mutate(self, sched_id: str, fn: Callable[[Dict[str, Any]], Any]) -> Any:
        """讀檔→找到排程→fn 修改→存檔，整段在鎖內。找不到回傳 None。"""
        with _FILE_LOCK:
            tasks = self._load_all()
            for t in tasks:
                if t["id"] == sched_id:
                    result = fn(t)
                    self._save_all(tasks)
                    return True if result is None else result
            return None

    # ---------------- 查詢 ----------------
    def list_schedules(self) -> List[Dict[str, Any]]:
        return self._load_all()

    def get_schedule(self, sched_id: str) -> Optional[Dict[str, Any]]:
        return next((t for t in self._load_all() if t["id"] == sched_id), None)

    # ---------------- 建立／修改／刪除 ----------------
    def add_schedule(
        self,
        name: str,
        prompt: str,
        interval_minutes: int = 60,
        start_at: Optional[float] = None,
        one_shot: bool = False,
        cron: Optional[str] = None,
        end_at: Optional[float] = None,
        max_runs: Optional[int] = None,
        done_when: str = "",
        max_retries: int = 1,
        retry_delay_minutes: float = 5,
        catch_up: str = "once",
        request: str = "",
        event: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        cron = (cron or "").strip()
        if event:
            from .schedule_events import validate_event
            err = validate_event(event)
            if err:
                raise ValueError(err)
            one_shot = bool(one_shot) and bool(max_runs == 1)
        if cron:
            err = _rec.validate_cron(cron)
            if err:
                raise ValueError(err)
        now = time.time()
        task = self._normalize({
            "id": f"sched_{uuid.uuid4().hex[:8]}",
            "name": name.strip(),
            "prompt": prompt.strip(),
            "interval_minutes": max(1, int(interval_minutes or 60)),
            "cron": cron,
            "one_shot": bool(one_shot),
            "enabled": True,
            "end_at": float(end_at) if end_at else None,
            "max_runs": int(max_runs) if max_runs else None,
            "done_when": (done_when or "").strip(),
            "max_retries": max(0, int(max_retries)),
            "retry_delay_minutes": max(0.5, float(retry_delay_minutes)),
            "catch_up": catch_up if catch_up in ("once", "skip") else "once",
            "created_at": now,
            # 使用者當初的原話：執行時一併附上，避免 AI 改寫 prompt 時漏掉「怎麼回報」之類的要求
            "request": (request or "").strip()[:600],
            "event": dict(event) if event else None,
        })
        if event:
            task["next_run"] = _rec.EVENT_IDLE_TS
        elif start_at is not None:
            task["next_run"] = float(start_at)
        else:
            task["next_run"] = _rec.next_run_ts(task, now) or now
        with _FILE_LOCK:
            tasks = self._load_all()
            tasks.append(task)
            self._save_all(tasks)
        return task

    _EDITABLE = ("name", "prompt", "interval_minutes", "cron", "one_shot", "end_at", "max_runs",
                 "done_when", "max_retries", "retry_delay_minutes", "catch_up", "run_timeout_minutes", "event")

    def update_schedule(
        self,
        sched_id: str,
        name: Optional[str] = None,
        prompt: Optional[str] = None,
        interval_minutes: Optional[int] = None,
        enabled: Optional[bool] = None,
        next_run: Optional[float] = None,
        **extra: Any,
    ) -> bool:
        changes: Dict[str, Any] = {k: v for k, v in extra.items() if k in self._EDITABLE and v is not None}
        if name is not None:
            changes["name"] = name.strip()
        if prompt is not None:
            changes["prompt"] = prompt.strip()
        if interval_minutes is not None:
            changes["interval_minutes"] = max(1, int(interval_minutes))
        if "cron" in changes:
            changes["cron"] = str(changes["cron"] or "").strip()
            if changes["cron"]:
                err = _rec.validate_cron(changes["cron"])
                if err:
                    raise ValueError(err)
        if changes.get("event"):
            from .schedule_events import validate_event
            err = validate_event(changes["event"])
            if err:
                raise ValueError(err)
        timing_changed = any(k in changes for k in ("interval_minutes", "cron", "event"))

        def _apply(t: Dict[str, Any]):
            now = time.time()
            t.update(changes)
            if next_run is not None:
                t["next_run"] = float(next_run)
            elif timing_changed:
                t["next_run"] = _rec.next_run_ts(t, now) or now
            if enabled is not None:
                was = bool(t.get("enabled"))
                t["enabled"] = bool(enabled)
                if enabled and not was and next_run is None:
                    t["retry_count"] = 0
                    if t.get("next_run", 0) <= now:
                        t["next_run"] = _rec.next_run_ts(t, now) or now
        return self._mutate(sched_id, _apply) is not None

    def delete_schedule(self, sched_id: str) -> bool:
        with _FILE_LOCK:
            tasks = self._load_all()
            new_tasks = [t for t in tasks if t["id"] != sched_id]
            if len(new_tasks) != len(tasks):
                self._save_all(new_tasks)
                return True
            return False

    def fire_event(self, sched_id: str, payload: Dict[str, Any]) -> bool:
        """事件觸發：排程立刻到期，觸發內容留給這一輪的指示。正在執行中就合併到下一輪。"""
        def _apply(t):
            if not t.get("enabled") or not isinstance(t.get("event"), dict):
                return False
            merged = dict(payload)
            prev = t.get("pending_event") or {}
            if prev:
                items = list(prev.get("items") or []) + list(payload.get("items") or [])
                merged["items"] = items[-40:]
            t["pending_event"] = merged
            if t.get("status") != "running":
                t["next_run"] = time.time()
            return True
        return bool(self._mutate(sched_id, _apply))

    def request_run_now(self, sched_id: str) -> bool:
        """讓排程在下一次輪詢就執行（不必等原本時間；忙碌時會等空檔）。"""
        def _apply(t):
            t["next_run"] = time.time()
            t["enabled"] = True
            t["force_once"] = True  # 停用中的單次排程也能手動再跑一次
        return self._mutate(sched_id, _apply) is not None

    # ---------------- 到期判斷 ----------------
    def _recover_stale(self, t: Dict[str, Any], now: float) -> bool:
        """執行中卻已逾時，或是上次程式關閉前沒收尾 → 記為中斷。回傳是否有修改。"""
        cur = t.get("current_run") or {}
        if t.get("status") != "running" or not cur:
            return False
        started = float(cur.get("started") or 0)
        timeout = float(t.get("run_timeout_minutes") or 90) * 60
        if started < _PROCESS_START or now - started > timeout:
            reason = "程式在執行途中被關閉" if started < _PROCESS_START else "執行逾時沒有回報結果"
            # 記下被回收的這一輪：之後 AI 才晚到的回報／收尾不能再記一次（會重複計次、蓋掉已排好的重試）
            t["recovered_run"] = {"run_id": cur.get("run_id"), "at": now}
            self._finalize(t, "interrupted", reason, now)
            return True
        return False

    def get_due_schedules(self) -> List[Dict[str, Any]]:
        """回傳已到執行時間、啟用中、且目前沒在跑的排程（順便收尾中斷的執行與處理錯過的排程）。"""
        with _FILE_LOCK:
            tasks = self._load_all()
            now = time.time()
            changed = False
            due = []
            for t in tasks:
                if self._recover_stale(t, now):
                    changed = True
                if not t.get("enabled", False) or t.get("status") == "running":
                    continue
                nr = float(t.get("next_run") or 0)
                if nr > now:
                    continue
                if self._should_skip_missed(t, nr, now):
                    self._append_history(t, {
                        "run_id": uuid.uuid4().hex[:8], "scheduled": nr, "started": None, "finished": now,
                        "status": "skipped", "summary": "程式關閉期間錯過，依設定跳過",
                    })
                    nxt = _rec.next_run_ts(t, now)
                    if nxt is None:
                        t["enabled"] = False
                    else:
                        t["next_run"] = nxt
                    changed = True
                    continue
                due.append(t)
            if changed:
                self._save_all(tasks)
            due.sort(key=lambda x: float(x.get("next_run") or 0))
            return due

    @staticmethod
    def _should_skip_missed(t: Dict[str, Any], scheduled: float, now: float) -> bool:
        if t.get("catch_up") != "skip" or t.get("one_shot") or t.get("force_once") or t.get("retry_count"):
            return False
        # 程式開著只是忙碌在等（waiting）不算錯過，忙完要照跑。
        # （電腦睡眠／休眠期間錯過的仍依設定跳過：筆電早上 7 點的排程不該在下午開蓋時才跑）
        if t.get("status") == "waiting":
            return False
        if t.get("cron"):
            grace = 10 * 60
        else:
            grace = max(10 * 60, float(t.get("interval_minutes") or 60) * 60 * 0.5)
        return now - scheduled > grace

    def any_running(self) -> Optional[Dict[str, Any]]:
        return next((t for t in self._load_all() if t.get("status") == "running"), None)

    # ---------------- 執行生命週期 ----------------
    def begin_run(self, sched_id: str, agent_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """標記開始執行，回傳這次執行的資料（含 run_id、第幾次、是否重試）。"""
        def _apply(t):
            now = time.time()
            run = {
                "run_id": uuid.uuid4().hex[:8],
                "scheduled": float(t.get("next_run") or now),
                "started": now,
                "attempt": int(t.get("retry_count") or 0) + 1,
                "number": int(t.get("run_count") or 0) + 1,
                "agent_id": agent_id,
                "reported": None,
            }
            if t.get("pending_event"):
                run["event"] = t["pending_event"]
                t["pending_event"] = None
            t["status"] = "running"
            t["wait_reason"] = ""
            t["current_run"] = run
            t.pop("force_once", None)
            t.pop("recovered_run", None)
            return dict(run)
        return self._mutate(sched_id, _apply)

    def mark_waiting(self, sched_id: str, reason: str) -> None:
        def _apply(t):
            if t.get("status") != "running":
                t["status"] = "waiting"
                t["wait_reason"] = reason
        self._mutate(sched_id, _apply)

    def report_result(self, sched_id: str, status: str, summary: str = "") -> Dict[str, Any]:
        """AI 在執行途中依完成標準自行回報結果；真正收尾在這一輪結束時（finish_run）。
        若目前沒有執行中的紀錄（例如使用者在聊天裡直接要求），就直接收尾。"""
        status = status if status in RESULT_STATUSES else "success"
        out: Dict[str, Any] = {}

        def _apply(t):
            cur = t.get("current_run")
            if t.get("status") == "running" and cur:
                cur["reported"] = {"status": status, "summary": (summary or "").strip()[:500]}
                out["pending"] = True
            elif t.get("recovered_run"):
                # 這一輪已經因逾時被記為中斷並排好下一步，AI 才晚到的回報不能再收尾一次
                out["pending"] = False
                out["ignored"] = True
                out["note"] = "這一輪已因逾時被記為中斷，晚到的結果沒有重複記錄"
            else:
                self._finalize(t, status, summary, time.time())
                out["pending"] = False
            out["enabled_after"] = t.get("enabled")
        if self._mutate(sched_id, _apply) is None:
            return {"ok": False, "error": f"找不到排程 {sched_id}"}
        return {"ok": True, **out}

    def finish_run(self, sched_id: str, run_id: Optional[str], ok: bool, reply: str = "",
                   cancelled: bool = False) -> Optional[Dict[str, Any]]:
        """這一輪 AI 回覆結束時呼叫：優先採用 AI 回報的結果，沒有回報才依回覆是否成功推定。"""
        def _apply(t):
            cur = t.get("current_run") or {}
            # 指定了 run_id：只有「正在執行的正是這一輪」才收尾。已被回收（current_run 清空）或換了一輪都忽略
            if run_id and (t.get("status") != "running" or cur.get("run_id") != run_id):
                return {"ignored": True}
            reported = cur.get("reported") or {}
            if cancelled:
                status, summary = "cancelled", "使用者停止了這一輪"
            elif reported:
                status, summary = reported["status"], reported.get("summary", "")
            else:
                status = "success" if ok else "failed"
                summary = _short(reply)
            rec = self._finalize(t, status, summary, time.time(), verified=bool(reported))
            return rec
        return self._mutate(sched_id, _apply)

    def mark_run(self, sched_id: str) -> None:
        """舊介面相容：直接記一次成功並排下一次。"""
        def _apply(t):
            self._finalize(t, "success", "", time.time(), verified=False)
        self._mutate(sched_id, _apply)

    # ---------------- 內部：收尾與排下一次 ----------------
    def _append_history(self, t: Dict[str, Any], rec: Dict[str, Any]) -> None:
        hist = list(t.get("history") or [])
        hist.append(rec)
        t["history"] = hist[-HISTORY_KEEP:]

    def _finalize(self, t: Dict[str, Any], status: str, summary: str, now: float,
                  verified: bool = True) -> Dict[str, Any]:
        cur = t.get("current_run") or {}
        rec = {
            "run_id": cur.get("run_id") or uuid.uuid4().hex[:8],
            "scheduled": cur.get("scheduled") or t.get("next_run"),
            "started": cur.get("started"),
            "finished": now,
            "attempt": cur.get("attempt", 1),
            "status": status,
            "summary": (summary or "").strip()[:500],
            "verified": verified,
        }
        self._append_history(t, rec)
        t["current_run"] = None
        t["status"] = "idle"
        t["wait_reason"] = ""
        t["last_run"] = now
        t["last_status"] = status
        t["last_summary"] = rec["summary"]

        if status in _FAIL_STATUSES and int(t.get("retry_count") or 0) < int(t.get("max_retries") or 0):
            t["retry_count"] = int(t.get("retry_count") or 0) + 1
            t["next_run"] = now + float(t.get("retry_delay_minutes") or 5) * 60
            rec["next"] = "retry"
            return rec

        t["retry_count"] = 0
        if status != "cancelled":
            t["run_count"] = int(t.get("run_count") or 0) + 1
        max_runs = t.get("max_runs")
        if (t.get("one_shot") or status == "goal_reached"
                or (max_runs and int(t["run_count"]) >= int(max_runs))):
            t["enabled"] = False
            rec["next"] = "done"
            return rec
        if t.get("pending_event") and isinstance(t.get("event"), dict):
            # 執行中又來了事件（已合併到 pending_event）：馬上再跑一輪處理，不能排到「等下一個事件」
            t["next_run"] = now
            rec["next"] = "scheduled"
            return rec
        nxt = _rec.next_run_ts(t, now)
        if nxt is None:
            t["enabled"] = False
            rec["next"] = "ended"
        else:
            t["next_run"] = nxt
            rec["next"] = "scheduled"
        return rec


def _short(text: str, limit: int = 300) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[:limit] + "…"
