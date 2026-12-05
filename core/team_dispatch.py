# -*- coding: utf-8 -*-
"""
多代理同檔／同視窗協作派工協調器（Collaborative Multi-Agent Dispatch）。

核心原則（零寫死任何特定軟體名稱、不靠關鍵字 NLU 猜測先後）：
1. **預設全部同時開始 (`effective_mode == "concurrent"`)**：
   - 不靠死板關鍵字猜測誰先誰後；所有參與協作的代理同時啟動、共享看板與完整協作藍圖。
   - 每個代理都知道隊友正在做什麼：若某一步需要前一步隊友的成果（例如等隊友先打開視窗或建好表格），
     由代理自主呼叫 `wait_teammate(step=...)` 等待該步完成並取得交接結果！
   - 桌面滑鼠鍵盤操作由底層 `_desktop_turn` 自動互斥排隊，不搶奪游標、不打架。
2. **使用者明確指定順序接力 (`mode="pipeline"`)**：
   - 每行一個階段依序交接（Stage 0 → Stage 1 → ...）。
3. **同檔／同視窗協作鐵律**：
   - 嚴禁另開第二個視窗或 `*_v2` / `*_new` 副本檔；修改文字／程式碼檔優先用 `team_edit_file` 單檔鎖共編。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

RUN_MAX_AGE = 1800.0  # 超過 30 分鐘未收尾的協作視為陳舊，自動忽略

_TASK_PREFIX_RE = re.compile(r"^\s*(?:任務|步驟|step|task)\s*\d+\s*[:：.\-、]?\s*", re.IGNORECASE)
_CODE_FILE_RE = re.compile(
    r"(?:^|[\s`'\"(（])([A-Za-z0-9_./\\-]+\.(?:py|js|ts|tsx|jsx|json|md|txt|html|css|yml|yaml|toml|c|cpp|h|cs|go|rs|java|sql|sh|ps1))\b",
    re.IGNORECASE,
)

_RUNS_LOCK = threading.RLock()
_ACTIVE_RUNS: Dict[str, "CollaborativeDispatchRun"] = {}


def normalize_task_text(line: str) -> str:
    return (line or "").strip()


def strip_task_prefix(line: str) -> str:
    return _TASK_PREFIX_RE.sub("", (line or "").strip()).strip()


def _extract_code_files(text: str) -> List[str]:
    return [m.group(1) for m in _CODE_FILE_RE.finditer(text or "")]


def register_run(run: "CollaborativeDispatchRun") -> None:
    with _RUNS_LOCK:
        _ACTIVE_RUNS[run.run_id] = run


def unregister_run(run_id: str) -> None:
    with _RUNS_LOCK:
        _ACTIVE_RUNS.pop(run_id, None)


def run_for_agent(agent_id: str) -> Optional["CollaborativeDispatchRun"]:
    """找出目前該代理所屬且仍在有效期間內的協作執行實例。"""
    if not agent_id:
        return None
    now = time.time()
    with _RUNS_LOCK:
        stale_ids = [
            rid for rid, r in _ACTIVE_RUNS.items()
            if r.finished or (now - r.started_at) > RUN_MAX_AGE
        ]
        for rid in stale_ids:
            _ACTIVE_RUNS.pop(rid, None)
        for r in reversed(list(_ACTIVE_RUNS.values())):
            if agent_id in r.agent_ids and not r.finished:
                return r
    return None


async def wait_teammate(
    agent_id: str,
    step: int,
    timeout: float = 300.0,
    poll: float = 0.25,
) -> Dict[str, Any]:
    """
    等待同一次協作中第 `step` 步（從 1 開始）的隊友完成，並回傳其交接成果。
    """
    run = run_for_agent(agent_id)
    if run is None:
        return {"ok": False, "error": "目前不在進行中的多代理協作裡，不需要等待隊友。"}

    step_idx = int(step) - 1
    if step_idx < 0 or step_idx >= len(run.tasks):
        return {"ok": False, "error": f"這次協作總共 {len(run.tasks)} 步，沒有第 {step} 步。"}

    target_aid = run.agent_ids[step_idx]
    if target_aid == agent_id:
        return {"ok": False, "error": f"第 {step} 步是你自己負責的任務，不能等自己。"}

    deadline = time.monotonic() + max(0.2, min(float(timeout or 300.0), 900.0))
    step_interval = max(0.01, float(poll or 0.25))

    while True:
        hit = run.handoff_for_step(step_idx)
        if hit is not None:
            return {
                "ok": True,
                "step": step,
                "teammate": hit.get("agent_name", target_aid),
                "task": hit.get("task", ""),
                "result": hit.get("result", ""),
            }
        if run.finished:
            return {
                "ok": True,
                "step": step,
                "teammate": run.agent_names[step_idx],
                "task": run.tasks[step_idx],
                "result": "（隊友已結束此輪協作）",
            }
        if time.monotonic() >= deadline:
            return {
                "ok": False,
                "timeout": True,
                "step": step,
                "teammate": run.agent_names[step_idx],
                "error": f"等待第 {step} 步（{run.agent_names[step_idx]}）超過 {timeout} 秒仍未完成，可先看目前畫面／看板或再等一次。",
            }
        await asyncio.sleep(step_interval)


def plan_collaborative_dispatch(
    tasks: Sequence[str],
    mode: str = "auto",
) -> Dict[str, Any]:
    """
    將多行任務規劃為協作執行階段 `stages: List[List[int]]`。
    - "auto" / "concurrent" / "parallel_shared": 預設全部代理同時開始 `[[0, 1, ..., n-1]]`，不靠關鍵字猜先後！
      誰需要誰的成果，由代理自主透過 `wait_teammate(step=...)` 同步。
    - "pipeline": 使用者明確選擇順序接力時，每行一個階段 `[[0], [1], ...]`。
    - "independent": 完全獨立平行，不注入共同檔案／視窗約束。
    """
    clean_tasks = [normalize_task_text(t) for t in tasks if normalize_task_text(t)]
    n = len(clean_tasks)
    if n == 0:
        return {"mode": mode, "effective_mode": mode, "stages": [], "tasks": [], "reason": "無任務"}
    if n == 1:
        return {"mode": mode, "effective_mode": "single", "stages": [[0]], "tasks": clean_tasks, "reason": "單一任務"}

    m = (mode or "auto").strip().lower()
    file_mentions = [_extract_code_files(t) for t in clean_tasks]
    shared_files = list(dict.fromkeys(f for fs in file_mentions for f in fs))

    if m == "pipeline":
        return {
            "mode": m,
            "effective_mode": "pipeline",
            "stages": [[i] for i in range(n)],
            "tasks": clean_tasks,
            "shared_files": shared_files,
            "reason": "使用者選擇順序接力模式（同視窗／同檔案逐步交接）",
        }
    if m in ("parallel_shared", "independent"):
        return {
            "mode": m,
            "effective_mode": m,
            "stages": [list(range(n))],
            "tasks": clean_tasks,
            "shared_files": shared_files,
            "reason": "共享看板平行共編" if m == "parallel_shared" else "完全獨立平行",
        }

    # auto（預設）：全部代理同時開始（concurrent），由代理自己視需要使用 wait_teammate 等待前置步驟
    return {
        "mode": "auto",
        "effective_mode": "concurrent",
        "stages": [list(range(n))],
        "tasks": clean_tasks,
        "shared_files": shared_files,
        "reason": "所有代理同時啟動協作（共用看板＋桌面互斥鎖＋wait_teammate 自主同步）",
    }


def build_collaborative_prompt(
    *,
    task_index: int,
    tasks: Sequence[str],
    agent_names: Sequence[str],
    effective_mode: str,
    prior_handoffs: Optional[List[Dict[str, str]]] = None,
    board_snapshot: str = "",
) -> str:
    """為單一參與協作的代理建構包含『整體藍圖 + 自主同步工具提示 + 同檔／同視窗協作鐵律』的提示詞。"""
    my_task = tasks[task_index]
    if effective_mode == "independent":
        return my_task

    plan_lines = []
    for idx, t in enumerate(tasks):
        who = agent_names[idx] if idx < len(agent_names) else f"代理 #{idx + 1}"
        if idx == task_index:
            marker = "👉【你的任務】"
        elif effective_mode == "pipeline" and idx < task_index:
            marker = "✅【已完成】"
        else:
            marker = "⏳【隊友同時進行中】"
        plan_lines.append(f"第 {idx + 1} 步 ({who}) {marker} {t}")

    sections: List[str] = [
        "【多代理同檔／同視窗協作任務總覽】",
        "\n".join(plan_lines),
    ]

    if prior_handoffs:
        h_lines = ["【前棒隊友已完成並交接的成果（請直接延續，不要另開第二個視窗或另建新檔）】"]
        for h in prior_handoffs:
            h_lines.append(f"- {h.get('agent_name', '隊友')}（任務：{h.get('task', '')}）：\n  {(h.get('result') or '已完成').strip()[:1200]}")
        sections.append("\n".join(h_lines))

    if board_snapshot.strip():
        sections.append(board_snapshot.strip())

    sync_hint = (
        f"2. 所有隊友同時開始。如果你的工作需要先等前面的步驟完成（例如等第 1 步先把軟體打開或建好檔案），"
        f"請先呼叫 `wait_teammate(step=1)`（或對應步數）等隊友完成並取得它開啟的視窗／檔案資訊，再接著做；"
        f"若你的工作可以先獨立準備（例如先擬好內容或查資料），可以先準備好再等隊友。"
    )
    rules = [
        "【強制協作規範】",
        "1. 你與隊友正在共同實作**同一份文件／同一個應用程式視窗／同一份程式碼檔案**，絕不可各自為政。",
        sync_hint,
        "3. 接手隊友開啟的軟體或檔案時，請先用 `list_windows` 或 `board_read` 確認現有視窗，**直接在同一個視窗／同一份檔案上繼續實作，不要另開第二個視窗**，也嚴禁另建 `*_v2` / `*_new` 副本檔。",
        "4. 若修改本機文字／程式碼檔案，請優先使用 `team_edit_file` 原地精準修改；"
        "和隊友改同一份檔案時，先用 `board_post(files=[檔案], region=你負責的函式／類別／標題名稱)` 認領自己的區塊，"
        "只改自己的區塊（改到隊友認領的會被擋下，請用 `send_to_agent` 請它改），做完用 `board_post(..., release=true)` 放掉；"
        "Word／Excel 文件請用 `office_write_section` 只寫自己負責的標題段落或工作表範圍，不要動游標。若任務要求「不儲存／不要存檔」，請直接在已開啟的文件畫面完成編輯，**切勿觸發存檔或另存新檔（不要存檔）**。",
        "5. 完成你的這一步後，可用 `board_post` 簡短回報完成狀態與目前視窗／檔案位置。",
    ]
    sections.append("\n".join(rules))
    sections.append(f"【請立即執行你的專屬任務】\n{my_task}")
    return "\n\n".join(sections)


@dataclass
class CollaborativeDispatchRun:
    """管理一次多代理協作派工的生命週期與隊友交接狀態。"""
    run_id: str
    tasks: List[str]
    agent_ids: List[str]
    agent_names: List[str]
    stages: List[List[int]]
    effective_mode: str
    send_fn: Callable[[str, str], bool]
    board_post_fn: Optional[Callable[..., Any]] = None
    board_text_fn: Optional[Callable[[], str]] = None
    on_complete_fn: Optional[Callable[[str], None]] = None

    current_stage_idx: int = -1
    pending_in_stage: set = field(default_factory=set)
    completed_handoffs: List[Dict[str, str]] = field(default_factory=list)
    _handoffs_by_idx: Dict[int, Dict[str, str]] = field(default_factory=dict)
    finished: bool = False
    started_at: float = field(default_factory=time.time)

    def handoff_for_step(self, step_idx: int) -> Optional[Dict[str, str]]:
        return self._handoffs_by_idx.get(step_idx)

    def start(self) -> int:
        if not self.stages:
            self.finished = True
            return 0
        register_run(self)
        if self.board_post_fn is not None and self.effective_mode != "independent":
            try:
                plan_summary = " ｜ ".join(
                    f"第{i+1}步({self.agent_names[i]}): {self.tasks[i]}"
                    for i in range(len(self.tasks))
                )
                self.board_post_fn(
                    self.agent_ids[0],
                    f"[多代理協作計畫啟動｜模式={self.effective_mode}] {plan_summary}",
                )
            except Exception:
                pass
        return self._dispatch_stage(0)

    def _dispatch_stage(self, stage_idx: int) -> int:
        if stage_idx >= len(self.stages):
            self.finished = True
            unregister_run(self.run_id)
            if self.on_complete_fn:
                try:
                    self.on_complete_fn(f"✅ 多代理協作完成（共 {len(self.tasks)} 步，模式：{self.effective_mode}）")
                except Exception:
                    pass
            return 0

        self.current_stage_idx = stage_idx
        indices = self.stages[stage_idx]
        self.pending_in_stage = {self.agent_ids[i] for i in indices}
        board_txt = ""
        if self.board_text_fn is not None and self.effective_mode != "independent":
            try:
                board_txt = self.board_text_fn() or ""
            except Exception:
                board_txt = ""

        dispatched = 0
        for task_idx in indices:
            aid = self.agent_ids[task_idx]
            prompt = build_collaborative_prompt(
                task_index=task_idx,
                tasks=self.tasks,
                agent_names=self.agent_names,
                effective_mode=self.effective_mode,
                prior_handoffs=list(self.completed_handoffs) if stage_idx > 0 else None,
                board_snapshot=board_txt,
            )
            ok = bool(self.send_fn(aid, prompt))
            if ok:
                dispatched += 1
            else:
                self.pending_in_stage.discard(aid)

        if not self.pending_in_stage and not self.finished:
            self.finished = True
            unregister_run(self.run_id)
        return dispatched

    def on_agent_finished(self, agent_id: str, reply_text: str = "") -> bool:
        if self.finished or agent_id not in self.pending_in_stage:
            return False

        self.pending_in_stage.discard(agent_id)
        try:
            idx = self.agent_ids.index(agent_id)
        except ValueError:
            idx = -1
        if idx >= 0:
            handoff = {
                "task_index": str(idx + 1),
                "agent_id": agent_id,
                "agent_name": self.agent_names[idx],
                "task": self.tasks[idx],
                "result": (reply_text or "").strip()[:1500],
            }
            self.completed_handoffs.append(handoff)
            self._handoffs_by_idx[idx] = handoff
            if self.board_post_fn is not None and self.effective_mode != "independent":
                try:
                    self.board_post_fn(
                        agent_id,
                        f"[第 {idx + 1} 步完成交接] 任務「{self.tasks[idx][:60]}」已完成：{(reply_text or '')[:300]}",
                    )
                except Exception:
                    pass

        if not self.pending_in_stage:
            self._dispatch_stage(self.current_stage_idx + 1)
        return True
