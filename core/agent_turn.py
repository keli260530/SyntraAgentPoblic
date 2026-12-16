# -*- coding: utf-8 -*-
"""
新版多步驟 Agent 回合（P0）

與舊版 run_chat_turn 的差別：
1. 串流：模型文字一邊產生一邊透過 token_callback 送出（約每 40ms 合併一次，避免 UI 被洗版）。
2. 原生 tool calling：模型一次可呼叫多個工具；相鄰的「只讀」工具並行執行，其餘依序執行。
   模型 / 端點不支援 tools 時，自動退回舊的 ```tool_call 文字協議（ToolCallECC 解析）。
3. 少一次 LLM 往返：任務拆解改用本機啟發式（不再先花一整輪請模型拆任務），由模型在工具迴圈中自行規劃。
回傳格式與舊版完全相同（ok / reply / tool_steps / model_used / routing_info / screenshot_b64），
所以桌面 UI、Discord、server.py 都不用改。
"""
from __future__ import annotations

import asyncio
import datetime
import json
from urllib.parse import urlparse
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import tool_router
from .permissions import APP_TOOLS as _APP_TOOLS, COMMAND_TOOLS as _COMMAND_TOOLS
from .tool_ecc import ToolCallECC
from .tool_guard import ToolGuard
from .tool_schemas import READ_ONLY_TOOLS, build_tool_specs

# 不再寫死固定輪數上限：只要持續有進度即可執行到自然完成；
# 若卡住超過 2 分鐘無動靜則自動重試一次（皆可由環境變數動態調整）。
MAX_ROUNDS: Optional[int] = None
# 模型完全沒有回應多久才算卡住（有在吐字／呼叫工具就不算）：一般文書 5 分鐘、產生圖片 10 分鐘、影片 15 分鐘。
# 困難任務模型常想很久，不能太早判定卡住（使用者明確要求，2026-12-15）
DEFAULT_STALL_TIMEOUT_SEC = float(os.environ.get("SYNTRA_STALL_TIMEOUT_SEC", "300"))
MEDIA_STALL_SEC = {"image": 600.0, "video": 900.0}
DEFAULT_MAX_STALL_RETRIES = int(os.environ.get("SYNTRA_STALL_RETRIES", "1"))
DEFAULT_NO_PROGRESS_ROUNDS = int(os.environ.get("SYNTRA_NO_PROGRESS_ROUNDS", "4"))
TOKEN_FLUSH_SECONDS = 0.04

_TEXT_FORMAT_START = "### 工具呼叫格式："
_TEXT_FORMAT_END = "可用工具清單："
_NATIVE_FORMAT = (
    "### 工具呼叫方式：\n"
    "請直接使用 function calling（原生工具呼叫）執行工具，不要在文字中輸出 ```tool_call 區塊。\n"
    "互不相依的查詢類工具（例如同時搜尋多個關鍵字、同時讀取多個視窗）請在同一回合一次呼叫，系統會並行執行。\n"
    "會操作畫面或改變狀態的工具請一次一個，看到結果再決定下一步。\n"
)

_spec_cache: Dict[int, List[Dict[str, Any]]] = {}


def tool_specs_for(prompt: str) -> List[Dict[str, Any]]:
    key = hash(prompt)
    if key not in _spec_cache:
        _spec_cache[key] = build_tool_specs(prompt)
    return _spec_cache[key]


_TOOL_LIST_END = "若不需要呼叫工具或已完成所有步驟"


def native_system_prompt(text_prompt: str) -> str:
    """把 system prompt 中「請輸出 ```tool_call 區塊」的說明與整份文字版工具清單，換成原生 function calling 說明。
    工具名稱、參數與用途已經透過 tools 欄位提供，再列一次只會白白吃掉約 4K tokens（本機模型上下文很小）。"""
    a = text_prompt.find(_TEXT_FORMAT_START)
    b = text_prompt.find(_TOOL_LIST_END, a)
    if a < 0:
        return text_prompt
    if b < 0:
        b = text_prompt.find(_TEXT_FORMAT_END, a)
        if b < 0:
            return text_prompt
    return (text_prompt[:a] + _NATIVE_FORMAT
            + "（可用工具的名稱、參數與用途都已透過工具定義提供，請直接呼叫。）\n\n" + text_prompt[b:])


def is_local_model(model_full_id: Optional[str]) -> bool:
    """Ollama 等本機模型：上下文通常只有 8K～16K，要更積極地截短與壓縮。"""
    mid = (model_full_id or "").lower()
    return "ollama" in mid or "localhost" in mid or "127.0.0.1" in mid


_AUTO_MODEL_IDS = ("", "auto", "auto_router", "default")
# 這些開頭的訊息是代理之間轉來的（不是使用者直接下的任務）
_TEAM_RELAYED_PREFIXES = ("[來自 ", "[使用者把便利貼", "[你是 ", "[你正在和代理", "「", "【多代理", "[審查", "[臨時組長]", "[接手工作]")


def likely_local_model(brain, model_full_id: Optional[str], difficulty: str) -> bool:
    """這一輪大概會由本機模型回答嗎？（自動路由時，LOCAL_CAPABLE 的任務是本機優先）"""
    if is_local_model(model_full_id):
        return True
    if (model_full_id or "") not in _AUTO_MODEL_IDS:
        return False
    try:
        preferred = brain.settings_manager.get_raw().get("selected_model", "auto_router") or ""
    except Exception:
        return False
    return is_local_model(preferred) or (preferred in _AUTO_MODEL_IDS and difficulty == "LOCAL_CAPABLE")


def _open_windows_summary(brain, max_items: int = 8) -> str:
    """提供給 Planner 與 Agent 的即時桌面／工作列開啟視窗快照（含最小化視窗與開啟檔名，排除 Syntra 自身）。
    解決使用者在 Syntra 輸入時 foreground 恆為 Syntra，導致模型誤以為目標軟體沒開或看不到開啟中檔名的盲區。"""
    desk = getattr(brain, "desktop", None)
    if not getattr(brain, "enable_local_tools", True) or desk is None or not hasattr(desk, "list_open_windows"):
        return ""
    try:
        wins = desk.list_open_windows()
    except Exception:
        return ""
    sanitize = getattr(getattr(brain, "security_guard", None), "sanitize_secrets", lambda s: s)
    items: List[str] = []
    for w in wins:
        hwnd = int(w.get("hwnd") or 0)
        if not hwnd:
            continue
        proc = str(w.get("process_name") or "")
        title = sanitize(str(w.get("title") or "").strip())
        if not title or proc.lower() in ("desktopscreen", "syntra.exe") or title.startswith("Syntra 星樞"):
            continue
        state_tag = "工作列最小化" if w.get("is_minimized") else "顯示中"
        items.append(f"- [HWND={hwnd}] {title[:90]} ({proc}, {state_tag})")
        if len(items) >= max_items:
            break
    if not items:
        return ""
    return "【目前桌面與工作列已開啟的使用者視窗（讀取開啟中檔案／程式碼請優先對該軟體呼叫 read_app_document）】\n" + "\n".join(items)


def _planning_context(brain, routing_message: str, user_message: str) -> str:
    """給 AI 拆任務用的參考資料：目前開啟視窗快照＋軟體操作知識＋自己過去拆類似任務的成敗經驗。"""
    parts: List[str] = []
    win_snap = _open_windows_summary(brain)
    if win_snap:
        parts.append(win_snap)
    if getattr(brain, "enable_local_tools", True):
        try:
            from .app_skills import context_for
            kb = context_for(routing_message)
            if kb:
                parts.append(kb[:2500])
        except Exception:
            pass
    try:
        from . import plan_learning
        exp = plan_learning.render_for_planner(user_message)
        if exp:
            parts.append(exp)
    except Exception:
        pass
    try:  # Syntra 自己介面上的相關功能與怎麼做（設定、排程、代理…都能透過對話使用）
        from . import self_features
        hint = self_features.planning_hint(user_message)
        if hint:
            parts.append(hint)
    except Exception:
        pass
    return "\n\n".join(parts)


def _planner_tool_catalog(brain, perm_summary: Dict[str, Any]) -> str:
    """AI 拆任務時看到的工具清單＝執行時真正能用的工具（不是手寫的固定清單），已排除使用者停用的。"""
    from . import ai_collaboration as _collab, long_task as _long
    from .schedule_tools import TOOL_SPECS as _sched_specs
    specs = list(tool_specs_for(brain.SYSTEM_PROMPT)) + [_long.TOOL_SPEC, _collab.TOOL_SPEC] + list(_sched_specs)
    from . import self_features as _self_feat
    if _self_feat.available():
        specs += list(_self_feat.TOOL_SPECS)
    if getattr(brain, "enable_local_tools", True):
        try:
            from .local_tools import TOOL_SPECS as _l
            from .computer_use import TOOL_SPECS as _c
            from .app_skills import TOOL_SPECS as _a
            from .smart_file_organizer import TOOL_SPECS as _f
            from .ghost_desktop_worker import TOOL_SPECS as _g
            from .credential_tools import TOOL_SPECS as _cred
            from .git_tools import TOOL_SPECS as _git
            from .custom_tools import TOOL_SPECS as _custom
            from .web_insights import TOOL_SPEC as _web
            specs += list(_l) + list(_c) + list(_a) + list(_f) + list(_g) + list(_cred) + list(_git) + list(_custom) + [_web]
        except Exception:
            pass
    denied = set((perm_summary or {}).get("denied_tools") or {})
    lines, seen = [], set()
    for s in specs:
        fn = s.get("function") or s
        name = fn.get("name")
        if not name or name in seen or name in denied:
            continue
        seen.add(name)
        desc = _re.split(r"(?<=[。.!！])\s*", str(fn.get("description") or "").replace("\n", " "))[0][:110]
        lines.append(f"- {name}: {desc}")
    return "\n".join(lines)


def _record_outcome(brain, user_message: str, task_plan, tool_steps: List[Dict[str, Any]], ok: bool,
                    model: str = "", started: Optional[float] = None, note: str = "", tainted: bool = False) -> None:
    """一輪結束：記下計畫成敗（讓 AI 學會拆任務）＋模型戰績（讓模型知道自己擅長／不擅長什麼）。"""
    sanitize = brain.security_guard.sanitize_secrets
    secs = (time.monotonic() - started) if started else 0.0
    try:
        from . import plan_learning
        plan_learning.record(user_message, task_plan, tool_steps, ok, model=model, note=note,
                             sanitize=sanitize, tainted=tainted, seconds=secs)
    except Exception:
        pass
    try:
        from . import model_self_profile
        model_self_profile.record_turn(model, getattr(task_plan, "category", "") or "", ok, secs,
                                       sanitize(note or ""))
    except Exception:
        pass


def _remember_usage(brain, user_message: str, tool_steps: List[Dict[str, Any]], final_text: str = "",
                    tainted: bool = False, task_plan=None, model: str = "", started: Optional[float] = None) -> None:
    """回合順利結束：記下「這句話 → 實際用了哪些工具」，供工具選擇器之後重新訓練；
    有操作軟體且全部成功時，另存成「成功經驗」，下次相似要求直接照著做。"""
    if not tainted:
        try:
            tool_router.log_usage(user_message, tool_steps, brain.security_guard.sanitize_secrets)
        except Exception:
            pass
    try:
        from . import app_experience, app_learning
        final_ok = (
            bool((final_text or "").strip())
            and not final_text.lstrip().startswith(("⚠️", "❌"))
            and "⚠️ 模型這一輪沒有產生回覆" not in (final_text or "")
        )
        # 只開了軟體就反問使用者 → 不算做成功（不記成成功做法，改記成教訓）
        done = final_ok and not app_learning.looks_unfinished(final_text, tool_steps)
        app_experience.record_turn(user_message, tool_steps, done, brain.security_guard.sanitize_secrets, tainted=tainted)
        app_learning.record(user_message, tool_steps, done, brain.security_guard.sanitize_secrets, tainted=tainted)
    except Exception:
        done = False
    if not tainted:   # 有操作網頁的回合先記下來；使用者按 👍／👎 時才整理成網站心得
        try:
            from . import web_insights
            web_insights.record_episode(user_message, tool_steps, final_text, brain.security_guard.sanitize_secrets)
        except Exception:
            pass
    try:  # 這句話成功用了軟體的哪個功能 → 記成那個功能的使用情境（下次類似的話會看到這段經驗）
        from .app_skills import learn_feature_cases
        learn_feature_cases(brain, user_message, tool_steps, tainted=tainted)
    except Exception:
        pass
    if task_plan is not None:
        note = "" if done else ("只開了軟體或反問使用者，沒有真的做完" if (final_text or "").strip()
                                else "沒有產生回覆")
        if not done and (final_text or "").lstrip().startswith(("⚠️", "❌")):
            note = (final_text or "").strip().splitlines()[0][:120]
        _record_outcome(brain, user_message, task_plan, tool_steps, done, model, started, note, tainted)


# 「說了要做卻沒做」偵測：模型回覆最後在宣告自己接下來要做什麼（例如「接下來，我會將程式碼儲存到桌面」），
# 卻沒有呼叫任何工具就結束這一輪 → 任務其實沒做完。只看語氣，不看軟體或任務內容，任何任務都適用。
import re as _re

_PROMISE_RE = _re.compile(
    r"(接下來|下一步|稍後|待會|隨後|然後|現在|馬上|再來)[，,、\s]*(我|就|會|將|要|再|馬上|開始|立即|立刻|來)"
    r"|我(會|將|要|再|馬上|現在就|這就|立刻|立即|正要|準備)(?!以)"
    r"|(I will|I'll|Next,? I|Now I will|Let me)\b",
    _re.IGNORECASE,
)
# 這些語氣代表是在提議／詢問使用者，而不是自己要去做
_OFFER_RE = _re.compile(r"如果|若您|若你|若需要|需要的話|是否|要不要|可以嗎|好嗎|嗎[。！!]?\s*$|[?？]\s*$|if you"
                       r"|建議您|建議你|建議|請您|請你|您可以|你可以|您可|自行|直接前往|前往.{0,8}(確認|查看)")   # 建議使用者自己做，不是 AI 要做
# 已經做完的描述（「現在我已經存好了」）不算
_DONE_RE = _re.compile(r"(我|都|皆|均)已|已經|已(完成|儲存|存好|建立|寫入)|完成了|做好了|存好了|好了[。！!]?$|\b(done|finished|saved)\b", _re.IGNORECASE)
MAX_PROMISE_NUDGES = int(os.environ.get("SYNTRA_PROMISE_NUDGES", "2"))


def looks_like_pending_promise(text: str) -> bool:
    """回覆的最後一兩句是否在宣告「我接下來要做 X」（而不是已完成或在問使用者）。"""
    t = (text or "").strip()
    if not t or t.startswith(("⚠️", "❌", "🛑")):
        return False
    sentences = [s.strip() for s in _re.split(r"[。！!\n]+", t) if s.strip()]
    for s in sentences[-2:]:
        if _PROMISE_RE.search(s) and not _OFFER_RE.search(s) and not _DONE_RE.search(s):
            return True
    return False


def promise_nudge(text: str) -> str:
    """要模型把剛才宣告的動作真的用工具做完的系統提示（不寫死任何軟體或做法）。"""
    tail = (text or "").strip()[-120:]
    return (
        f"（系統偵測：你剛才說「{tail}」，但沒有呼叫任何工具，這件事其實還沒做。"
        "請現在就直接呼叫工具把它做完，不要只描述打算怎麼做。"
        "做完後請用工具確認結果真的存在（例如檔案已建立、內容正確、畫面已改變），再給使用者最終回覆。"
        "把提示詞送給其他程式只代表「送出」，不代表對方已經產出或存好；使用者要的成果若是檔案，"
        "可自己寫好內容並建立檔案（再用指定軟體開啟）。若確定做不到，請直接說明卡在哪裡。）"
    )


def summarize_unfinished(
    tool_steps: List[Dict[str, Any]],
    max_steps: Optional[int] = None,
    *,
    reason: str = "",
) -> str:
    """任務因停滯／無進展（或明確指定輪數上限）中止時，具體說明做到哪、哪裡卡住。"""
    try:
        from .tool_labels import describe_tool_call as _describe  # 白話工具名稱（有就用）
    except Exception:
        _describe = None

    def label(st: Dict[str, Any]) -> str:
        name = st.get("tool", "?")
        if _describe:
            try:
                d = _describe(name, st.get("args", {}))
                return f"{d['action']} {d.get('detail', '')}".strip()
            except Exception:
                pass
        return f"`{name}`"

    cause = reason.strip() or (f"已達指定的 {max_steps} 輪上限" if max_steps else "長時間無新進展")
    if not tool_steps:
        return f"⚠️ 任務因「{cause}」中止，且尚未執行任何步驟。請再試一次，或確認模型連線／指令內容。"
    fails = [st for st in tool_steps
             if st.get("status") not in (None, "DONE")
             or any(m in str(st.get("result_preview", ""))[:200] for m in ('"ok": false', "❌", "失敗", "拒絕", "逾時", "無動靜"))]
    counts: Dict[str, int] = {}
    for st in tool_steps:
        counts[st.get("tool", "?")] = counts.get(st.get("tool", "?"), 0) + 1
    repeated = [f"`{k}` × {v}" for k, v in counts.items() if v >= 3]
    lines = [f"⚠️ 任務因「{cause}」暫停，**還沒完成**。這一輪做了 {len(tool_steps)} 個步驟："]
    for st in tool_steps[-5:]:
        mark = "❌" if st in fails else "✅"
        lines.append(f"- {mark} {label(st)}")
    if repeated:
        lines.append(f"- 重複太多次的動作：{'、'.join(repeated)}（可能卡在同一個畫面）")
    if fails:
        last = str(fails[-1].get("result_preview", ""))[:160]
        lines.append(f"- 最後一個失敗：{last}")
    lines.append("可以回覆「繼續」接著做，或把目標拆小一點；需要操作軟體時，也可以先問我「某軟體怎麼做某件事」。")
    return "\n".join(lines)


HEARTBEAT_SEC = float(os.environ.get("SYNTRA_HEARTBEAT_SEC", "60"))
_HEARTBEAT_SEC = float(os.environ.get("SYNTRA_WAIT_HEARTBEAT_SEC", "15"))

# 會動到前景滑鼠、鍵盤或視窗焦點的工具：多個代理同時跑時排隊輪流使用桌面與專屬游標，不互相搶奪
_DESKTOP_MUTATING_TOOLS = frozenset({
    "click_screen", "type_text", "computer_key", "computer_scroll", "computer_drag", "computer_read_pages",
    "ui_click", "type_in_app", "use_app_feature",
    "send_ide_feedback", "dispatch_ai_coding_prompt", "launch_application", "open_file_in_app",
})
# 先用無障礙背景操作（不動滑鼠、不搶前景）的工具：多代理可以同時做；
# 只有元件不支援、要退回實體點擊／打字的那一下，才由 core.desktop_input.real_input() 排隊拿桌面。
_BACKGROUND_FIRST_TOOLS = frozenset({"ui_invoke", "ui_type"})
_REAL_INPUT_WAIT_SEC = 600.0


class _LoopSafeDesktopLock:
    """跨 asyncio.run() 事件迴圈安全的非同步互斥鎖，並記錄目前持有桌面控制權的代理名稱。"""

    def __init__(self) -> None:
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock: Optional[asyncio.Lock] = None
        self.holder: str = ""

    def _ensure(self) -> asyncio.Lock:
        try:
            cur = asyncio.get_running_loop()
        except RuntimeError:
            cur = None
        if self._lock is None or (cur is not None and self._loop is not cur):
            self._loop = cur
            self._lock = asyncio.Lock()
            self.holder = ""
        return self._lock

    def locked(self) -> bool:
        return bool(self._lock is not None and self._lock.locked())

    async def acquire(self) -> bool:
        return await self._ensure().acquire()

    def release(self) -> None:
        if self._lock is not None and self._lock.locked():
            self._lock.release()


_DESKTOP_INPUT = _LoopSafeDesktopLock()


from contextlib import asynccontextmanager as _asynccontextmanager


@_asynccontextmanager
async def _desktop_turn(
    needs_desktop: bool,
    agent_name: str,
    info: Dict[str, Any],
    step_callback: Optional[Callable] = None,
    background_first: bool = False,
):
    """
    多代理桌面操控輪流鎖 + Agent 專屬游標身分綁定：
    - `needs_desktop=False`：不搶桌面，所有代理完全平行執行。
    - `needs_desktop=True`：一次只讓一個代理操控滑鼠鍵盤與專屬游標；若有人正在用，立即回報正在等誰，
      且等待途中若被取消 (`CancelledError`) 保證安全歸還不留死鎖。
    - `background_first=True`：先不排隊，用無障礙背景操作同時進行；底層真的要送實體輸入時才排隊。
    """
    from .agent_cursor_controller import agent_cursor

    if background_first and not needs_desktop:
        from . import desktop_input
        hook = _real_input_hook(asyncio.get_running_loop(), agent_name, info, step_callback)
        with agent_cursor.bind_agent(agent_name or "Syntra"), desktop_input.use_hook(hook):
            yield
        return
    if not needs_desktop:
        yield
        return

    if _DESKTOP_INPUT.locked() and _DESKTOP_INPUT.holder:
        wait_info = dict(info)
        wait_info["status"] = "RUNNING"
        wait_info["result_preview"] = f"⏳ 等「{_DESKTOP_INPUT.holder}」操作完畫面後接著執行…"
        await _emit_step(step_callback, wait_info)

    await _DESKTOP_INPUT.acquire()
    _DESKTOP_INPUT.holder = agent_name or "Syntra"
    try:
        with agent_cursor.bind_agent(_DESKTOP_INPUT.holder):
            yield
    finally:
        _DESKTOP_INPUT.holder = ""
        _DESKTOP_INPUT.release()


_TYPING_TOOLS = frozenset({"type_text", "ui_type"})
from . import write_denial as _write_denial  # noqa: E402  使用者拒絕寫檔後不准繞路
# 視窗標題開頭是「檔名.副檔名 - 程式」：代表這個視窗正開著一個已存在的檔案（* 表示有未存的修改）
_FILE_TITLE = _re.compile(r"^\s*\*?\s*(?P<f>[^\\/:*?\"<>|\r\n]+?\.[A-Za-z0-9]{1,6})\s+[-–—]\s+\S")


def _open_file_windows() -> Dict[int, str]:
    """{視窗 hwnd: 檔名}：目前畫面上開著已存在檔案的視窗（只看標題，不讀內容）。"""
    import win32gui
    out: Dict[int, str] = {}

    def cb(h, _):
        if win32gui.IsWindowVisible(h):
            m = _FILE_TITLE.match(win32gui.GetWindowText(h) or "")
            if m:
                out[int(h)] = m.group("f").strip()
    win32gui.EnumWindows(cb, None)
    return out


def _user_doc_block(tool: str, brain, turn_state: Dict[str, Any]) -> Optional[str]:
    """要打字的地方是「這一輪開始前使用者就開著的檔案」，而使用者這次沒提到這個檔名 → 擋下（回傳給模型的說明）。
    只比對視窗標題和檔名，不猜意思；使用者說「在 poem.txt 加一行」時訊息裡有檔名，照常輸入。"""
    import win32gui
    hwnd = int(win32gui.GetForegroundWindow() or 0) if tool == "type_text" else int(getattr(brain, "_ui_target_hwnd", 0) or 0)
    if not hwnd:
        return None
    m = _FILE_TITLE.match(win32gui.GetWindowText(hwnd) or "")
    files = turn_state.get("open_files") or {}
    if not m or files.get(hwnd) != m.group("f").strip():
        return None          # 不是檔案、或是這一輪才開的（代理自己的）
    fname = m.group("f").strip()
    msg = str(turn_state.get("user_message") or "").lower()
    stem = fname.rsplit(".", 1)[0].lower()
    if fname.lower() in msg or (len(stem) >= 2 and stem in msg):
        return None
    return json.dumps({
        "ok": False, "protected_user_document": True,
        "error": f"現在要輸入的地方是使用者原本就開著的檔案「{fname}」，這次的要求沒有提到它；為了不改到使用者的文件，沒有輸入。",
        "hint": "請先開新文件或新分頁（例如用 inspect_accessibility_tree 找「新增索引標籤／新文件」按鈕再 ui_invoke，或 computer_key 按 ctrl+n），"
                "確認視窗標題變成未命名的新文件後再輸入。",
    }, ensure_ascii=False)


# ---- 做完要讀回確認：最後一個改變畫面／軟體／檔案的動作之後，沒有任何讀取就想回報「完成」→ 先請它確認一次 ----
MAX_VERIFY_NUDGES = int(os.environ.get("SYNTRA_VERIFY_NUDGES", "2"))
# 只讀但不算「確認結果」的工具（查說明、查記憶、等隊友、查已安裝清單）
_NOT_EVIDENCE = frozenset({"app_howto", "find_app_feature", "memory_list", "list_team", "board_read", "wait_teammate",
                           "list_installed_software", "computer_wait"})


def _changes_world(name: str, args: Dict[str, Any], read_only: bool) -> bool:
    """這個工具是不是會改變畫面、軟體內容或檔案的「動作」（只看工具種類與指令分級，不看文字意思）。"""
    if read_only:
        return False
    if name in _COMMAND_TOOLS:
        from .command_policy import READ_ONLY as _RO, classify_command
        return classify_command(str(args.get("command") or args.get("code") or ""))[0] != _RO
    return (name in _DESKTOP_MUTATING_TOOLS or name in _BACKGROUND_FIRST_TOOLS or name in _APP_TOOLS
            or name.startswith(("browser_", "office_", "ghost_", "computer_")) or name.endswith("_file"))


_FILE_WRITE_TOOLS = ("write_text_file", "edit_word_document")
_BROKEN_RE = _re.compile(r"#N/A|#REF|#VALUE|#DIV|#NAME|#NUM|循環參照|引用到自己|空白格|不存在|算不出|全是 0|找不到|錯誤")
MAX_FILE_WARNING_NUDGES = 2


def _note_images(turn_state: Dict[str, Any], name: str, args: Dict[str, Any], out: str) -> None:
    """find_images 找到的圖，和簡報／Word 實際用了幾張：找了一堆卻只放一兩張、其他頁全是文字 → 最後提醒一次。"""
    if name == "find_images" and out:
        for m in re.findall(r'"path":\s*"([^"]+)"', out):
            turn_state.setdefault("found_images", []).append(m.replace("\\\\", "\\"))
        return
    if name != "write_text_file":
        return
    path = str(args.get("path") or "")
    if not path.lower().endswith((".pptx", ".docx")) or not turn_state.get("found_images"):
        return
    content = str(args.get("content") or "")
    norm = lambda x: x.replace("/", "\\").lower()
    used = {f for f in turn_state["found_images"] if norm(f) in norm(content)}
    pages = max(1, content.count("\n---") + 1) if path.lower().endswith(".pptx") else 0
    unused = [f for f in dict.fromkeys(turn_state["found_images"]) if f not in used]
    want = min(4, max(2, pages // 2)) if pages else 2
    if unused and len(used) < want:
        turn_state["image_gap"] = {"path": path, "used": len(used), "unused": unused[:6], "want": want}
    else:
        turn_state.pop("image_gap", None)


def _image_gap_nudge(turn_state: Optional[Dict[str, Any]]) -> Optional[str]:
    if turn_state is None or turn_state.get("image_gap_nudged") or not turn_state.get("image_gap"):
        return None
    g = turn_state["image_gap"]
    turn_state["image_gap_nudged"] = True
    return (f"（系統檢查：你用 find_images 找到的圖片還有 {len(g['unused'])} 張沒用，{os.path.basename(g['path'])} 只放了 {g['used']} 張。"
            f"如果使用者要圖文並茂，請把合適的照片分配到不同頁（大約 {g['want']} 張以上，配合 split／滿版照片版型），"
            "照片來源寫進該頁 Note:，用 overwrite=true 重寫；先看圖片 title 確認內容相符，不相符的不要用。沒用的圖："
            + "；".join(g["unused"]) + "）")


def _note_file_warnings(turn_state: Dict[str, Any], name: str, args: Dict[str, Any], out: str) -> None:
    """寫檔工具回報的「檔案內容有問題」提醒（公式錯誤、循環參照、圖表空白…）：記到最後一次寫同一個檔為止。"""
    try:
        _note_images(turn_state, name, args, out)
    except Exception:
        pass
    if name not in _FILE_WRITE_TOOLS or not out or not out.lstrip().startswith("{"):
        return
    try:
        data = json.loads(out)
    except Exception:
        return
    if not isinstance(data, dict):
        return
    path = str(data.get("path") or args.get("path") or "")
    if not path:
        return
    pend = turn_state.setdefault("file_warnings", {})
    # 只盯「打開會看到錯誤」的問題（公式錯誤、循環參照、空白圖表…）；版面建議之類的提示不催
    warns = [str(w) for w in (data.get("warnings") or []) if w and not str(w).startswith(("已自動", "公式裡的工作表"))
             and _BROKEN_RE.search(str(w))]
    if data.get("ok") is not False and warns:
        pend[path] = warns[:5]
    else:
        pend.pop(path, None)


def _file_warning_nudge(turn_state: Optional[Dict[str, Any]]) -> Optional[str]:
    """要回報了，但剛寫的檔案還有系統檢查出的問題沒修 → 提醒一次（每輪最多 MAX_FILE_WARNING_NUDGES 次）。"""
    if turn_state is None:
        return None
    pend = turn_state.get("file_warnings") or {}
    if not pend or int(turn_state.get("file_warning_nudges", 0)) >= MAX_FILE_WARNING_NUDGES:
        return None
    turn_state["file_warning_nudges"] = int(turn_state.get("file_warning_nudges", 0)) + 1
    lines = []
    for path, ws in list(pend.items())[:3]:
        lines.append(f"- {path}：" + "；".join(w[:300] for w in ws[:3]))
    return ("（系統檢查：你寫出的檔案還有系統檢查出的問題沒處理，使用者打開會看到錯誤：\n" + "\n".join(lines) +
            "\n請照提醒修正後用 overwrite=true 重寫（工作表名稱、儲存格位置要以工具回傳的實際結果為準）；"
            "確定不是問題的話，回覆時要跟使用者說明原因。）")


def _note_verification(turn_state: Optional[Dict[str, Any]], name: str, args: Dict[str, Any],
                       read_only: bool, failed: bool, out: str = "") -> None:
    if turn_state is None:
        return
    _note_file_warnings(turn_state, name, args, out)
    if name == "browser_close":
        return   # 收尾動作，沒有結果要確認（否則模型會重開網頁再做一遍）
    if name.startswith("browser_") and '"page_text_after"' in (out or "") and not failed:
        turn_state.pop("unverified", None)   # 動作結果（點擊後的畫面文字）已經一起讀回
        return
    if _changes_world(name, args, read_only):
        if not failed:
            turn_state["unverified"] = name
    elif read_only and not failed and name not in _NOT_EVIDENCE:
        turn_state.pop("unverified", None)


def _no_evidence_nudge(turn_state: Optional[Dict[str, Any]], guard: Any, tool_steps: List[Dict[str, Any]]) -> Optional[str]:
    """使用者問的是電腦上某個路徑裡的東西，模型卻一個工具都沒用就要作答（弱模型會直接編一個值）：擋一次，要求先去看。"""
    if turn_state is None or turn_state.get("no_evidence_nudged"):
        return None
    paths = list(getattr(guard, "context_paths", None) or [])
    if not paths:
        return None
    used = [s for s in tool_steps or [] if s.get("tool") and s.get("tool") != "syntax_error"]
    if used:
        return None
    turn_state["no_evidence_nudged"] = True
    return (f"（系統檢查：使用者問的是電腦上「{paths[0]}」裡的內容，但你還沒有用任何工具打開或搜尋它就要作答。"
            "沒有讀到的內容不能憑猜測回答：請先用 list_folder／grep_files／read_local_file 等工具實際查看，再根據讀到的內容回覆。）")


# 「查不到／請您自己去看」這類放棄語氣（只看回覆語氣，不看任務內容）
_GIVE_UP_RE = _re.compile(
    r"無法.{0,8}(取得|查到|找到|獲取|提供|存取|連線)|查不到|找不到|查無|搜尋結果(暫時)?(無法|沒有)|暫時無法"
    r"|(尚未|還沒|沒有|未能|沒能|無從|未)(被|成功|順利)?(收錄|更新|公布|公開|找到|查到|取得|提取|擷取|獲取|提供|出爐|釋出)"
    r"|(網路上|網上)(沒有|查無|找不到)"
    r"|建議您?[^。]{0,16}(直接|自行|自己|前往|查看|開啟)|請您?(自行|直接)(查看|查詢|前往|開啟)"
    r"|unable to (find|retrieve|access|get)|couldn'?t (find|retrieve|access)|I (can(no|')t|am unable to) (access|browse|retrieve)",
    _re.IGNORECASE,
)
# 只算「看了搜尋摘要」的工具；用過其他工具（打開網頁、瀏覽器、軟體、檔案…）就代表真的去看過了
# web_fetch 只讀得到靜態 HTML（動態載入的數字看不到），只用過它也還不算「真的打開看過」
_SHALLOW_LOOKUP_TOOLS = {"web_search", "web_fetch", "web_howto", "app_feature_lookup", "syntax_error"}
# 在背景瀏覽器開網頁讀：有打開，但可能開錯網站（自己拼的網址、不相關的頁面）
_WEB_READ_TOOLS = {"browser_navigate", "browser_extract", "browser_click", "browser_type", "browser_screenshot"}
# 讀本機資料的工具：用過這些代表答案來源是使用者電腦上的東西，不是網路
_LOCAL_DATA_TOOLS = {"read_local_file", "list_folder", "grep_files", "search_local_files", "find_duplicate_files",
                     "query_table", "read_app_document", "recall_activity", "memory_search",
                     "gmail_read_message", "gmail_list_messages", "gdrive_search_files", "gcalendar_list_events"}


MAX_TOOLS_PER_CALL = 128   # OpenAI、Groq 等相容介面一次最多收 128 個工具，超過整個請求會被拒絕（400）


def _cap_tools(specs: List[Dict[str, Any]], prefer: List[Any], limit: int = MAX_TOOLS_PER_CALL) -> List[Dict[str, Any]]:
    """工具超過上限時：規劃指定／點名的、這一輪已經用過的優先保留，其餘照原本順序補滿。"""
    if len(specs) <= limit:
        return specs

    def name(s: Dict[str, Any]) -> str:
        return (s.get("function") or s).get("name") or ""
    # 依 prefer 的先後排（不是照原清單順序）：prefer 本身就可能超過上限（語意排序會列出幾乎所有工具），
    # 照原順序排的話，接在清單最後面的團隊／排程工具即使被點名優先也會被刪掉
    rank: Dict[str, int] = {}
    for i, p in enumerate(prefer):
        if p and str(p) not in rank:
            rank[str(p)] = i
    first = sorted((s for s in specs if name(s) in rank), key=lambda s: rank[name(s)])
    rest = [s for s in specs if name(s) not in rank]
    # 優先的排前面：服務商單次請求上限更小時（見 agent_brain.fit_request_to_limit）會再從後面刪，才不會刪到要用的
    return (first + rest)[:limit]


SEARCH_STREAK_HINT_AT = 5  # 連續搜尋幾次都沒打開任何網頁就提醒（之後每 3 次再提醒）
_PAGE_OPEN_TOOLS = {"web_fetch", "browser_navigate", "browser_extract", "browser_click", "open_url_for_user", "extract_products",
                    "news_search", "market_quote"}


def _guessed_place(turn_state: Optional[Dict[str, Any]], args: Dict[str, Any]) -> bool:
    """定位失敗後，find_places 的地點必須是使用者這次訊息裡講的（或給了座標）；否則就是模型在猜。"""
    if not turn_state or not turn_state.get("location_failed"):
        return False
    if args.get("latitude") is not None and args.get("longitude") is not None:
        return False
    near = _re.sub(r"\s+", "", str(args.get("near") or ""))
    msg = _re.sub(r"\s+", "", str(turn_state.get("user_message") or ""))
    if not near:
        return False   # 沒給地點：工具自己會回「需要位置」
    return near not in msg


def _trace_event(rec: Dict[str, Any]) -> None:
    """只在設了 SYNTRA_TRACE_FILE 時用：記一筆除錯紀錄（附時間，卡住時看得出卡在哪一步）。"""
    path = os.environ.get("SYNTRA_TRACE_FILE")
    if not path:
        return
    try:
        rec = {"t": time.strftime("%H:%M:%S"), **rec}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


class _TraceHistory(list):
    """只在設了 SYNTRA_TRACE_FILE 時用：對話歷史每加一則就記到檔案（看系統提醒、模型中間回答）。"""

    def append(self, item):
        super().append(item)
        try:
            if isinstance(item, dict) and item.get("role") in ("user", "assistant") and isinstance(item.get("content"), str):
                _trace_event({"msg": item["role"], "text": item["content"][:3000]})
        except Exception:
            pass


_PRICE_HINT_RE = re.compile(r"(?:NT\$|＄|\$)\s*[0-9][0-9,]{2,}|[0-9][0-9,]{2,}\s*元")
_SHOP_INTENT_RE = re.compile(r"比價|最便宜|售價|價格|多少錢|價錢|哪家便宜|price", re.I)


def _price_page_hint(turn_state: Optional[Dict[str, Any]], tool: str, args: Dict[str, Any], out: str,
                     user_message: str = "") -> str:
    """讀網頁文字的工具讀到一堆價格、使用者又在問價格：網頁上常混著推薦商品的價格，模型自己挑容易抓錯。
    提醒它改用 extract_products（程式依網站的商品資料讀售價與庫存）。每輪只提醒一次。"""
    if tool not in ("web_fetch", "browser_extract", "browser_navigate") or not isinstance(out, str):
        return out
    if turn_state is None or turn_state.get("price_hint_done") or not _SHOP_INTENT_RE.search(user_message or ""):
        return out
    if len(_PRICE_HINT_RE.findall(out)) < 3:
        return out
    turn_state["price_hint_done"] = True
    url = str((args or {}).get("url") or "")
    return out + ("\n\n【系統提醒】這頁有很多價格（常混著推薦商品、加購品的價格）。比價請改用 extract_products"
                  + (f"（url=\"{url}\"）" if url else "")
                  + " 讀：它照網站標的商品資料回傳名稱、售價、原價、有貨／缺貨。表格的價格、連結、庫存一律用它回傳的值；"
                  "缺貨、預購或型號規格不同（Lite／For Mac／企業版）的不能拿來當最便宜。")


def _search_streak_hint(turn_state: Optional[Dict[str, Any]], tool: str, out: str) -> str:
    """實測（GAIA）：弱模型會換十幾種說法一直搜尋，從不打開結果頁，搜尋摘要又沒有答案。
    人會點開最相關的結果去讀；連續搜尋太多次時，在搜尋結果後面提醒它。"""
    if turn_state is None or not isinstance(out, str):
        return out
    if tool in _PAGE_OPEN_TOOLS:
        turn_state["search_streak"] = 0
        return out
    if tool != "web_search":
        return out
    n = int(turn_state.get("search_streak", 0) or 0) + 1
    turn_state["search_streak"] = n
    if n >= SEARCH_STREAK_HINT_AT and (n - SEARCH_STREAK_HINT_AT) % 3 == 0:
        out += (f"\n\n⚠️ 你已經連續搜尋 {n} 次，卻還沒打開任何一個結果頁。搜尋摘要通常沒有完整答案，"
                "再換說法搜尋也很少有幫助。請從上面的結果挑最相關的 1～2 個網址，用 web_fetch 或 "
                "browser_navigate＋browser_extract 打開讀全文（官方資料庫、論文、維基百科等原始頁面優先）。")
    return out


def _give_up_nudge(turn_state: Optional[Dict[str, Any]], text: str, tool_steps: List[Dict[str, Any]]) -> Optional[str]:
    """模型只看了搜尋摘要就說「查不到、請您自己去看」：擋一次，要它真的打開網頁或電腦上的軟體去看。"""
    # 弱模型被提醒一次後常常只是「換關鍵字再搜一次」又放棄，所以最多提醒兩次
    if turn_state is None or int(turn_state.get("give_up_nudged", 0)) >= 2:
        return None
    t = (text or "").strip()
    if not t or t.startswith(("⚠️", "❌", "🛑")) or not _GIVE_UP_RE.search(t[:600]):
        return None
    # 只算成功讀到東西的步驟；開了錯的網址（404）、工具失敗都不算「真的看過了」
    used = {str(s.get("tool") or "") for s in tool_steps or [] if s.get("tool") and not s.get("failed")}
    if used & _LOCAL_DATA_TOOLS:
        return None   # 答案來自本機檔案／文件（找不到可能是真的沒有）：這裡的上網提醒不適用
    if "extract_products" in used:
        return None   # 已經用各家網站自己的搜尋讀過：說「這家沒有這款」是實話，比價結果另有 _compare_answer_check 把關
    opened_pages = bool(used & (_WEB_READ_TOOLS | {"open_url_for_user", "ocr_screen", "inspect_accessibility_tree"}))
    turn_state["give_up_nudged"] = int(turn_state.get("give_up_nudged", 0)) + 1
    escalated = ""
    if turn_state["give_up_nudged"] >= 2:
        # 同一個模型提醒過還是放棄：通常是能力不夠，不是不夠努力 → 難度升一級，讓路由改派較強的模型接手這一輪
        turn_state["level_boost"] = int(turn_state.get("level_boost", 0)) + 1
        import logging as _lg
        _lg.getLogger("AgentTurn").info("[ESCALATE] 模型提醒後仍放棄，難度升級，改派較強模型")
        escalated = "（已改由較強的模型接手：前面的嘗試沒有找到資料，請重新判斷該去哪個網站讀。）"
    if opened_pages:
        return (escalated + "（系統檢查：你打開的網頁裡沒有使用者要的資料，就要回覆「查不到／請自己去看」。"
                "這通常是網站或網址選錯（例如自己拼的網址、國外網站查本地資料），不是資料不存在。"
                "請回到搜尋結果，挑實際出現、而且是當地主要來源的網址（官方、主要新聞或財經網站）用 web_fetch 讀；"
                "數字要開啟後才載入的，用 browser_navigate＋browser_extract。不要自己拼網址。"
                "換過幾個網站真的都沒有，才照實說明試了哪些網站、各自看到什麼。不要叫使用者自己去查。）")
    return (escalated + "（系統檢查：你還沒有真的打開任何網頁或軟體去看，就要回覆使用者「查不到／請自己去看」。"
            "搜尋結果只是摘要，即時數據（行情、匯率、天氣、比分、最新消息等）通常要打開網頁才看得到。"
            "請用 web_fetch 讀取搜尋結果裡最相關的 1～2 個網址（換不同網站，不要一直讀同一個首頁）；"
            "web_fetch 讀不到數字（網頁要跑 JavaScript 才載入）就改用 "
            "browser_navigate＋browser_extract 開瀏覽器讀（會優先用使用者的預設瀏覽器）；電腦上若裝有相關軟體，"
            "先用使用者平常用的預設程式打開來看（get_system_info 的 defaults 可查預設瀏覽器／PDF／郵件程式）。"
            "真的都試過還是拿不到，才照實說明試了哪些、卡在哪裡。不要叫使用者自己去查。）")


# ---- 回答裡的數字要有出處：弱模型被要求「別放棄」後，常常直接編一個看起來合理的數字 ----
MAX_EVIDENCE_CHARS = 400_000
# 有千分位、小數點，或 4 位以上的數字（價格、指數、金額…）；日期與年份另外排除
_FACT_NUM_RE = _re.compile(r"(?<![\d.,])\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?<![\d.,])\d+\.\d+|(?<![\d.,])\d{4,}(?![\d年/-])")


def _norm_num(s: str) -> str:
    return s.replace(",", "").rstrip("0").rstrip(".") if "." in s else s.replace(",", "")


def _unsourced_numbers(text: str, evidence: List[str], user_message: str = "") -> List[str]:
    """回覆裡出現、但這一輪讀到的內容和使用者的話裡都找不到的數字。"""
    pool = _re.sub(r"(?<=\d),(?=\d{3})", "", "\n".join(evidence) + "\n" + (user_message or ""))
    raw = _re.findall(r"\d+(?:\.\d+)?", pool)
    have = {_norm_num(m) for m in raw}
    # 工具算出 30315.1361…，回覆寫「30,315」「約 291 萬」都是同一個數字：四捨五入、換成萬／億／千／百萬也算有出處
    for m in raw[:5000]:
        try:
            v = float(m)
        except ValueError:
            continue
        if v < 10 and "." not in m:
            continue
        for scale in (1, 1e3, 1e4, 1e6, 1e8):
            x = v / scale
            if x < 1 and scale > 1:
                break
            for nd in (0, 1, 2):
                have.add(_norm_num(f"{round(x, nd):.{nd}f}"))
            if scale == 1:
                have.add(str(int(x)))          # 無條件捨去（30315.9 寫成 30315）
    out = []
    for m in _FACT_NUM_RE.findall(text or ""):
        n = _norm_num(m)
        if _re.fullmatch(r"(19|20)\d\d", n):   # 年份
            continue
        if n not in have and m not in out:
            out.append(m)
    return out


_COMPARE_RE = re.compile(r"比價|比較.{0,12}(價|售價)|哪家.{0,6}便宜|最便宜|價格比較|compare\s+prices?", re.I)


_VARIANT_WORDS_RE = re.compile(r"lite|for\s*mac|企業版|b2b|盒損|福利品|整新|二手|combo|鍵鼠組", re.I)


def _px_read_facts(outs: List[str], stock: Optional[Dict[str, str]] = None) -> Tuple[set, set]:
    """從 extract_products 的輸出取出「同一款」商品的價格和讀過的網站（配件、別的版本的價格不算）。
    stock 有給時，順便記下每個價格對應的庫存狀態（價格 → 有貨／缺貨／看不出來）。"""
    prices, hosts = set(), set()

    def take(prods):
        for p in prods or []:
            if not isinstance(p, dict):
                continue
            if p.get("url"):
                hosts.add(urlparse(str(p["url"])).netloc.lower().removeprefix("www."))
            if p.get("different_version"):
                continue
            for k in ("price", "original_price", "price_on_product_page"):
                if isinstance(p.get(k), (int, float)) and p[k]:
                    prices.add(str(int(p[k])))
            if p.get("price_range"):
                prices.update(re.findall(r"\d+", str(p["price_range"])))
            if stock is not None and p.get("price_range"):
                stock.setdefault("__ranges__", "")
                stock["__ranges__"] += f" {p['price_range']}"
            if stock is not None and isinstance(p.get("price"), (int, float)) and p["price"]:
                a = str(p.get("availability") or "")
                v = "有貨" if a.startswith("有貨") else ("缺貨" if re.search(r"缺貨|預購|停售", a) else "看不出來")
                k = str(int(p["price"]))
                if stock.get(k) != "有貨":
                    stock[k] = v

    for out in outs or []:
        try:
            o = json.loads(str(out).split("\n\n【")[0])
        except Exception:
            prices.update(m.replace(",", "") for m in re.findall(r'"(?:price|original_price)":\s*(\d+)', str(out)))
            continue
        if o.get("url"):
            hosts.add(urlparse(str(o["url"])).netloc.lower().removeprefix("www."))
        take(o.get("products"))
        ss = o.get("same_site_search") or {}
        take(ss.get("products"))
        if isinstance(ss.get("cheapest_available"), dict):
            take([ss["cheapest_available"]])
    return prices, hosts


def _answer_prices(text: str) -> List[str]:
    """回答裡的價格：$2,990、2,990 元，還有比價表格欄位裡單獨的 2,990（模型常省略 $）。"""
    found = [m.strip() for m in _PRICE_HINT_RE.findall(text or "")]
    for line in (text or "").splitlines():
        if line.count("|") >= 3:
            for cell in line.split("|"):
                c = re.sub(r"[*_`\s]|NT|\$|＄|元|（.*?）|\(.*?\)", "", cell)
                num = r"(?:\d{1,3}(?:,\d{3})+|\d{3,6})"
                if re.fullmatch(num, c):
                    found.append(c)
                elif re.fullmatch(rf"{num}[~～\-－]{num}", c):   # 價格區間 119~179
                    found.extend(re.split(r"[~～\-－]", c))
    return list(dict.fromkeys(found))


def _compare_answer_check(turn_state: Dict[str, Any], text: str, user_message: str) -> Optional[str]:
    """比價回答的價格要是 extract_products 讀到的同一款商品價格；連結要是讀過的那幾家；
    出現使用者沒要的版本（Lite、企業版…）要講清楚。擋一次。"""
    if turn_state.get("compare_checked"):
        return None
    outs = turn_state.get("px_out") or []
    stock: Dict[str, str] = {}
    have, hosts = _px_read_facts(outs, stock)
    wrong_stock = []   # 表格寫「有貨」，但工具讀到那個價格的庫存是缺貨或看不出來
    for line in (text or "").splitlines():
        if line.count("|") >= 3 and re.search(r"有貨|有現貨|現貨", line) and not re.search(r"未標示|看不出|不確定|未特別|缺貨", line):
            nums = [re.sub(r"[^\d]", "", c) for c in _answer_prices(line)]
            if not nums and "沒標價" not in wrong_stock and outs:
                wrong_stock.append("沒標價")   # 沒有價格的那一列卻寫有貨：工具沒讀到可買的價格就不能說有貨
            for v in nums:
                if v in stock and v != "__ranges__" and stock[v] != "有貨" and v not in wrong_stock:
                    wrong_stock.append(v)
    said = []
    if outs:
        for m in _answer_prices(text):
            v = re.sub(r"[^\d]", "", m)
            if v and int(v) >= 100 and v not in have and m not in said:
                said.append(m)
    bad_links = []
    if hosts:
        for u in re.findall(r"https?://[^\s)\]>|]+", text or ""):
            h = urlparse(u).netloc.lower().removeprefix("www.")
            if h and not any(h == x or h.endswith("." + x) or x.endswith("." + h) for x in hosts) and h not in bad_links:
                bad_links.append(h)
    variants = sorted({w.group(0) for w in _VARIANT_WORDS_RE.finditer(text or "")
                       if w.group(0).lower() not in (user_message or "").lower()})
    ranges_missing = []   # 工具說是價格區間（依規格不同），回答卻只寫最低價
    for rg in (stock.get("__ranges__") or "").split():
        lo, hi = rg.split("~")
        t = (text or "").replace(",", "")
        if re.search(rf"(?<!\d){lo}(?!\d)", t) and not re.search(rf"(?<!\d){hi}(?!\d)", t):
            ranges_missing.append(rg)
    if not said and not variants and not bad_links and not wrong_stock and not ranges_missing:
        return None
    turn_state["compare_checked"] = True
    parts = []
    if said:
        parts.append(f"價格 {'、'.join(said[:5])} 不是 extract_products 讀到的同款商品價格（可能來自搜尋摘要、比價網或別的型號），"
                     "請換成工具回傳的價格；讀不到、沒標價或缺貨就照實寫，不要用其他來源補")
    if wrong_stock:
        nums_ws = [v for v in wrong_stock if v != "沒標價"]
        if nums_ws:
            parts.append(f"價格 {'、'.join(nums_ws[:4])} 那幾列寫了有貨，但工具讀到的是"
                         f"{'、'.join(sorted({stock[v] for v in nums_ws}))}：缺貨就寫缺貨，看不出來就寫「頁面未標示」，不要寫有貨")
        if "沒標價" in wrong_stock:
            parts.append("有幾列沒有價格卻寫了有貨：工具沒讀到可買的價格，庫存就寫「頁面未標示」或照工具寫缺貨；"
                         "工具在那家只搜到配件的，就寫「搜不到商品本體」")
    if ranges_missing:
        parts.append(f"價格 {'、'.join(r.split('~')[0] for r in ranges_missing)} 其實是價格區間 {'、'.join(ranges_missing)}"
                     "（依規格／口味不同，最低價不一定是使用者要的那一種）：表格要寫區間，結論也要說明")
    if bad_links:
        parts.append(f"連結 {'、'.join(bad_links[:3])} 不是讀過的購物網站商品頁，請換成工具回傳的商品網址")
    if variants:
        parts.append(f"回答裡有使用者沒要的版本（{'、'.join(variants)}）：同一家有同款就改用同款；沒有就在表格明寫「只有 {variants[0]} 版，不是同一款」，不能拿來比最便宜")
    return "（系統檢查比價結果：" + "；".join(parts) + "。改好再回答。）"


def _compare_search_hint(turn_state: Optional[Dict[str, Any]], tool: str, args: Dict[str, Any], out: str,
                         user_message: str) -> str:
    """比價時模型去 web_search 找商品頁（常加 site:、引號、OR、型號代碼，很難搜到）→ 提醒直接給首頁。每輪一次。"""
    if tool != "web_search" or not isinstance(turn_state, dict) or turn_state.get("compare_search_hinted") \
            or not _COMPARE_RE.search(user_message or ""):
        return out
    turn_state["compare_search_hinted"] = True
    return (str(out) + "\n\n（系統提示：比價不用先搜尋商品頁。每家網站直接呼叫 extract_products(url=那家網站首頁，"
            "例如 https://24h.pchome.com.tw/ 、https://www.momoshop.com.tw/ 、https://tw.buy.yahoo.com/ ，query=商品名)，"
            "工具會用網站自己的搜尋找出同款、有貨、最便宜的。不要再用 site:、引號、OR、型號代碼組合去搜。）")


def _price_compare_nudge(turn_state: Optional[Dict[str, Any]], text: str, tool_steps: List[Dict[str, Any]],
                         user_message: str = "") -> Optional[str]:
    """使用者要比價，回答裡有價格，卻一次都沒用 extract_products 讀商品：價格多半是搜尋摘要（常是舊價、別的型號）。擋一次。"""
    if turn_state is None or turn_state.get("compare_nudged") or not _COMPARE_RE.search(user_message or ""):
        return None
    if not _PRICE_HINT_RE.search(text or "") or str(text).lstrip().startswith(("⚠️", "❌", "🛑")):
        return None
    if any(st.get("tool") == "extract_products" for st in tool_steps or []):
        return _compare_answer_check(turn_state, text, user_message)
    turn_state["compare_nudged"] = True
    return ("（系統檢查：這是比價，但你還沒用 extract_products 讀過任何一家的商品。搜尋摘要的價格常是舊價、別的型號或別的版本，"
            "不能直接當答案。請每家網站用 extract_products 讀商品頁或該網站的搜尋結果頁（工具會給 site_search_url），"
            "表格的價格、庫存、連結照工具回傳的值；讀不到的那家照實寫讀不到。）")


def _unsourced_number_nudge(turn_state: Optional[Dict[str, Any]], text: str, user_message: str = "") -> Optional[str]:
    """回答裡的關鍵數字，這一輪沒有任何工具讀到過：擋一次，要它去讀到再回答，或改說查不到。"""
    if turn_state is None or turn_state.get("unsourced_nudged"):
        return None
    t = (text or "").strip()
    if not t or t.startswith(("⚠️", "❌", "🛑")):
        return None
    evidence = turn_state.get("evidence") or []
    if not evidence:   # 沒用任何工具（純聊天、心算）：不檢查出處
        return None
    missing = _unsourced_numbers(t[:3000], evidence, user_message)
    if not missing:
        return None
    turn_state["unsourced_nudged"] = True
    return (f"（系統檢查：你回覆裡的數字 {'、'.join(missing[:5])} 沒有出現在這一輪任何工具讀到的內容裡，"
            "看起來是推測或記憶，不能當成查到的結果。請先打開網頁（web_fetch，或 browser_navigate＋browser_extract）"
            "實際讀到這些數字再回答；真的讀不到，就照實說試了哪些網站、卡在哪裡，不要給沒有出處的數字。）")


async def _ensemble_final(brain, user_message: str, text: str, turn_state: Dict[str, Any],
                          tool_steps: List[Dict[str, Any]], history: List[Dict[str, Any]],
                          step_cb: Optional[Callable], step_no: int, task_plan: Any, model: str) -> str:
    """高難（第 4 級）推理任務：另外 2 個模型獨立作答，裁判比對後給最終答案＋信心分數。"""
    try:
        from . import ensemble as _ens
        raw = brain.settings_manager.get_raw() if hasattr(brain, "settings_manager") else {}
        if not _ens.should_run(task_plan, tool_steps, text, raw) or not hasattr(brain, "model_router"):
            return text
        if step_cb:
            await step_cb({"step": step_no + 1, "tool": "ensemble_vote", "args": {}, "status": "RUNNING",
                           "result_preview": "🗳️ 高難度推理：請另外 2 個模型獨立作答再比對…", "timestamp": _now()})
        new_text, info = await _ens.run(brain.call_llm, brain.model_router, user_message, text, model or "",
                                        history, turn_state.get("evidence") or [])
        if step_cb:
            summary = (f"🗳️ 投票完成：信心 {info.get('confidence')}%（{', '.join(info.get('models') or [])}）"
                       if info.get("ran") else f"🗳️ 沒有完成投票（{info.get('error', '')}），照原答案")
            await step_cb({"step": step_no + 1, "tool": "ensemble_vote", "args": {}, "status": "DONE",
                           "result_preview": summary, "timestamp": _now()})
        last = history[-1] if history else {}
        if new_text != text and last.get("role") == "assistant" and last.get("content") == text:
            history[-1]["content"] = new_text
        return new_text
    except Exception as e:
        print(f"[ensemble] 投票失敗：{type(e).__name__}: {e}", flush=True)
        return text


async def _verify_final(brain, user_message: str, text: str, turn_state: Optional[Dict[str, Any]],
                        tool_steps: List[Dict[str, Any]], history: List[Dict[str, Any]],
                        step_cb: Optional[Callable] = None, step_no: int = 0, task_plan: Any = None,
                        model: str = "") -> str:
    """回答送出前：最難的推理任務先多路投票，再（有讀外部資料時）逐段對照原文查證。失敗一律回傳原回答。"""
    if turn_state is None:
        return text
    text = await _ensemble_final(brain, user_message, text, turn_state, tool_steps, history, step_cb, step_no,
                                 task_plan, model)
    try:
        from . import answer_verifier as _av
        raw = brain.settings_manager.get_raw() if hasattr(brain, "settings_manager") else {}
        names = [str(s.get("tool") or "") for s in tool_steps or []]
        evidence = turn_state.get("evidence") or []
        if not _av.should_verify(text, names, evidence, _av.mode(raw)):
            return text
        if step_cb:
            await step_cb({"step": step_no + 1, "tool": "verify_answer", "args": {}, "status": "RUNNING",
                           "result_preview": "🔎 正在逐段對照這次讀到的原文查證回答…", "timestamp": _now()})
        new_text, rep = await _av.verify_and_render(
            brain.call_llm, text, evidence, turn_state.get("evidence_src"), names, user_message, raw)
        if rep is not None and step_cb:
            summary = (f"🔎 查證完成：{rep.count(_av.SUPPORTED)}/{rep.claims} 段有原文支持，"
                       f"{rep.count(_av.CONTRADICTED)} 段和原文不符，{rep.count(_av.UNSUPPORTED)} 段找不到來源"
                       if rep.checked else f"🔎 查證沒有完成（{rep.error}），回答照原樣送出")
            await step_cb({"step": step_no + 1, "tool": "verify_answer", "args": {}, "status": "DONE",
                           "result_preview": summary, "timestamp": _now()})
        last = history[-1] if history else {}
        if new_text != text and last.get("role") == "assistant" and last.get("content") == text:
            history[-1]["content"] = new_text   # 對話紀錄也存查證後的版本
        return new_text
    except Exception as e:
        print(f"[answer_verifier] 查證失敗：{type(e).__name__}: {e}", flush=True)
        return text


# 「已經開好給你看」這類說法：只用背景（無頭）瀏覽器時，使用者畫面上其實什麼都沒有
_SHOWN_TO_USER_RE = _re.compile(
    r"(已|已經)?(為您|幫您|替您|為你|幫你)?(成功)?(開啟|打開|切換|搜尋)[^。]{0,20}(網站|網頁|頁面|分類|商品|購物)"
    r"|畫面上|您可以直接在[^。]{0,8}(瀏覽器|畫面|網站|網頁)|直接(在畫面上)?(瀏覽|挑選|購物)",
)
_HEADLESS_BROWSER_TOOLS = {"browser_navigate", "browser_click", "browser_type", "browser_extract", "browser_screenshot"}


def _invisible_browser_nudge(turn_state: Optional[Dict[str, Any]], text: str,
                             tool_steps: List[Dict[str, Any]]) -> Optional[str]:
    """只在背景瀏覽器開了網頁，卻跟使用者說「已為您開啟、畫面上可以挑選」：擋一次，改開在他的預設瀏覽器。"""
    if turn_state is None or turn_state.get("invisible_browser_nudged"):
        return None
    used = {str(s.get("tool") or "") for s in tool_steps or [] if s.get("tool")}
    if not (used & _HEADLESS_BROWSER_TOOLS) or "open_url_for_user" in used:
        return None
    t = (text or "").strip()
    if not t or t.startswith(("⚠️", "❌", "🛑")) or not _SHOWN_TO_USER_RE.search(t[:800]):
        return None
    turn_state["invisible_browser_nudged"] = True
    return ("（系統檢查：你用的 browser_* 是 Syntra 的背景瀏覽器，使用者畫面上什麼都看不到，"
            "所以不能說「已為您開啟／畫面上已列出／您可以直接挑選」。使用者要自己看或購物時，"
            "請用 open_url_for_user 把網頁（例如你在背景找到的搜尋結果頁網址）開在他的預設瀏覽器，再回覆。）")


def _verify_nudge(turn_state: Dict[str, Any]) -> Optional[str]:
    """要回報了，但最後一個動作之後沒讀回確認 → 回傳要補給模型的提醒（每輪最多 MAX_VERIFY_NUDGES 次）。"""
    tool = turn_state.get("unverified")
    if not tool or int(turn_state.get("verify_nudges", 0)) >= MAX_VERIFY_NUDGES:
        return None
    turn_state["verify_nudges"] = int(turn_state.get("verify_nudges", 0)) + 1
    if str(tool).startswith("browser_"):   # 背景瀏覽器不在桌面上：讀回網頁本身，不是看桌面截圖
        return (f"（系統檢查：你最後一個動作是 `{tool}`，之後還沒有讀回網頁確認結果。"
                "回報之前請先用 browser_extract（或 browser_screenshot）讀回目前網頁，逐項確認使用者要的資訊真的出現在頁面上；"
                "內容藏在分頁、展開按鈕或下一頁時要點開再讀。沒找到就繼續找，找不到就照實說明。）")
    return (f"（系統檢查：你最後一個動作是 `{tool}`，之後還沒有讀回畫面或內容確認結果。"
            "回報之前，請先用讀取工具（例如 inspect_accessibility_tree、ui_read_text、capture_desktop_screen、list_windows，"
            "或讀回檔案內容）逐項確認使用者要求的每一件事都真的做到了，而且是在使用者指定的軟體裡完成；"
            "確認後發現沒做到就繼續做，做不到就照實說明哪些沒完成。不能只根據自己送出的指令就說完成。）")


# ---- 系統自動讀回：模型自己看截圖會看錯，所以回報前由系統比對「第一次碰到視窗時」和「現在」的實際狀態 ----
# 只有「上次讀回之後又有新動作」才會再讀，不會空轉；上限只是保險
MAX_OUTCOME_CHECKS = int(os.environ.get("SYNTRA_OUTCOME_CHECKS", "6"))


_MCP_DENIED = _re.compile(r"access denied|outside allowed|not allowed|permission denied|拒絕存取|不在允許", _re.I)
_MCP_FS_ALTERNATIVES = {
    "list": "list_folder（列資料夾、排序、計數、大小／日期篩選）",
    "director": "list_folder（列資料夾、排序、計數、大小／日期篩選）",
    "search": "grep_files（逐檔搜尋文字）或 list_folder（依檔名萬用字元）",
    "read": "read_local_file（可讀 Word/Excel/PDF，可分段）",
    "info": "list_folder（會列出大小與修改時間）",
    "create_directory": "manage_files（action=mkdir）",
    "move": "manage_files（action=move／rename）",
    "write": "write_text_file",
    "edit": "write_text_file（先 read_local_file 讀出、改好再寫回）",
}


_DENIED_RE = _re.compile(r'"blocked_by_(?:security|permission)"\s*:\s*true', _re.I)


def _denied_explanation(tool_steps: List[Dict[str, Any]]) -> str:
    """模型被拒後沒給回覆時，由系統依實際步驟說明：哪些需要批准的操作沒被同意、所以沒做。"""
    denied = [s for s in tool_steps if s.get("denied")]
    if not denied:
        return ""
    from .tool_labels import describe_tool_call
    lines = []
    for s in denied[:6]:
        d = describe_tool_call(s.get("tool", ""), s.get("args") or {})
        lines.append(f"- {d['action']}{d['detail']}")
    done = [s for s in tool_steps if not s.get("denied") and not s.get("failed") and s.get("status") == "DONE"]
    tail = f"\n\n其他 {len(done)} 個步驟已照常完成。" if done else ""
    return ("這次需要你同意的操作沒有獲得批准，所以**我沒有執行**：\n" + "\n".join(lines) + tail +
            "\n\n如果還是要做，請再交代一次並按下批准；或告訴我要改用其他方式。")


# 被拒絕的工具結果後面附上這段：不准繞道、不准編造（模型最常見的兩種「被拒後硬交差」）
DENIED_GUIDANCE = ("\n（系統：使用者沒有批准這個操作，它沒有執行、也沒有任何結果。不要改用其他工具、其他程式或其他 AI "
                   "去做同一件事，也不要自己假設、估計或編造它原本會產生的資料。請照實告訴使用者哪一步被擋住、需要批准什麼。）")
# 會把工作轉交給其他程式／其他 AI 去做的工具：這一輪有操作被拒後就不准用
_DELEGATE_TOOLS = frozenset({"dispatch_ai_coding_prompt", "send_ide_feedback"})

# 主代理開工前的拆分判斷（實測：沒被明講就不會拆，全部自己做）。判斷由模型依任務語意做，程式不猜關鍵字。
SPLIT_DECISION_GUIDE = (
    "【你是組長：組隊只為了「更快」或「更好」，兩個都做不到就自己做】\n"
    "開工前判斷：這件事能不能分成 2 份以上「彼此不需要等對方結果」、而且各自都要好幾步的工作？\n"
    "- 能 → 盡早分派（看檔名、規格就夠了，細節讓成員自己讀，不要你全部讀完才派）：\n"
    "  1. 每份寫清楚任務與 acceptance（驗收條件：逐條、可實際檢查，含邊界情況，例如中文／é 等非英文字元、空值、負數、0）。\n"
    "  2. 用 spawn_subagent 同時派出去並給 role（coder／writer／researcher／analyst）；系統會替每位成員挑適合的模型，"
    "並分散到不同廠商同時跑（任務說明要寫完整，成員看不到你的對話）。\n"
    "  3. wait_subagents 收齊後，你負責整合與驗證（跑測試、讀回成品），回報時逐條說明驗收條件是否通過。\n"
    "  4. 你交出成品後，系統會自動請另一家模型的審查員逐條審查（不用自己開審查員）；"
    "收到 [審查結果] 不通過時，逐條修正並重新驗證。\n"
    "  · 各自是不同檔案 → 每個子代理的 target_files 只填自己的檔案。\n"
    "  · 同一份檔案裡的不同函式／段落 → target_files 都填這份檔、ownership 填各自負責的函式名；子代理用 team_edit_file 只改自己那塊，"
    "系統有檔案鎖與區塊認領，同時改不會互相覆蓋。\n"
    "  · 有先後依賴的部分不要同時派給不同人；先做前面那份，或交給同一個子代理。\n"
    "- 不能（很小、只有一步、或環環相扣）→ 自己做，不要為了拆而拆。\n"
)

# 多代理協作中整檔覆寫既有文字檔：改走 team_edit_file（有檔案鎖、不會蓋掉隊友剛改的段落）
_TEAM_TEXT_SUFFIXES = (".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".md", ".txt", ".html", ".css", ".yml", ".yaml",
                       ".toml", ".c", ".cpp", ".h", ".cs", ".go", ".rs", ".java", ".sql", ".sh", ".ps1", ".csv", ".ini", ".xml")


def _team_overwrite_redirect(name: str, args: Dict[str, Any]) -> Optional[str]:
    """在多代理團隊裡用 write_text_file 整檔覆寫既有文字檔 → 回傳改用 team_edit_file 的說明（不算被拒絕）。"""
    if name != "write_text_file" or not isinstance(args, dict):
        return None
    raw = str(args.get("path") or "").strip()
    if not raw or not raw.lower().endswith(_TEAM_TEXT_SUFFIXES):
        return None
    from pathlib import Path
    try:
        from .app_skills import expand_path as _xp
        p = Path(_xp(raw))
    except Exception:
        p = Path(os.path.expandvars(raw))
    if not p.is_file():
        return None
    try:
        current = p.read_text(encoding="utf-8")
    except Exception:
        current = None
    res: Dict[str, Any] = {
        "ok": False, "redirected": True, "use_tool": "team_edit_file",
        "error": (f"這不是錯誤，也不是被拒絕：多代理協作中改既有檔案「{p.name}」要改用 team_edit_file，"
                  "而且不需要等批准。請直接呼叫 team_edit_file(path=同一個路徑, target=要換掉的原文, replacement=新內容)；"
                  "要整份重寫就把下面 current_content 整段當 target。它有檔案鎖與區塊認領，隊友同時改同一份檔案也不會互相蓋掉。"),
        "path": str(p)}
    if current is not None and len(current) <= 6000:
        res["current_content"] = current
    return json.dumps(res, ensure_ascii=False)
# 交接給隊友的工具（看板公告、傳訊）
_HANDOFF_TOOLS = frozenset({"board_post", "send_to_agent"})


def _handoff_denied_note(turn_state: Dict[str, Any]) -> str:
    ops = "；".join((turn_state.get("denied_ops") or [])[:3])
    return (f"\n（系統加註：發訊者這一輪有操作沒有獲得批准、沒有執行：{ops}。"
            "這則訊息裡依賴這些操作的資料或結果都不是實際執行得到的，請勿直接採用。）")


_VIDEO_RE = _re.compile(r"影片|視訊|動畫|短片|video|movie|animation|\.mp4|\.mov", _re.I)
_IMAGE_RE = _re.compile(r"圖片|圖像|照片|插圖|繪製|畫一張|畫張|生圖|海報|image|picture|photo|illustration|\.png|\.jpe?g", _re.I)


def _media_kind(turn_state: Optional[Dict[str, Any]]) -> str:
    """這一輪是不是在產生圖片／影片（決定等模型多久才算卡住）：AI 宣告的種類優先，否則看長時間任務的說明。"""
    ts = turn_state or {}
    kind = str(ts.get("long_kind") or "").lower()
    if kind in MEDIA_STALL_SEC:
        return kind
    if not ts.get("long"):
        return ""
    text = f"{ts.get('reason') or ''} {ts.get('user_message') or ''}"
    if _VIDEO_RE.search(text):
        return "video"
    if _IMAGE_RE.search(text):
        return "image"
    return ""


def _team_turn_end(session_id: str, outcome: str, detail: str = "", task_text: str = "", brain: Any = None) -> str:
    """回報這一輪的結果給團隊；組長 429／超時時會臨時換人當組長，回傳要附在回覆後面的說明。
    審查員自己壞掉時換一位審查員（或告訴組長沒審查到），不讓組長一直等。"""
    note = ""
    try:
        from .agent_team import team as _t
        note = _t.note_turn_end(session_id, outcome, detail, task_text) or ""
    except Exception:
        pass
    if outcome != "ok":
        try:
            from . import team_review as _rv
            _rv.on_member_failed(brain, session_id)
        except Exception:
            pass
    return note


def _denied_honesty_nudge(turn_state: Optional[Dict[str, Any]], tool_steps: List[Dict[str, Any]]) -> str:
    """有操作被拒絕時，回覆前提醒一次：不能把沒執行的步驟說成完成、不能交出編出來的結果。"""
    if not isinstance(turn_state, dict) or turn_state.get("denied_nudged"):
        return ""
    if not any(s.get("denied") for s in tool_steps):
        return ""
    turn_state["denied_nudged"] = True
    ops = "、".join((turn_state.get("denied_ops") or [])[:4]) or "部分操作"
    return (f"（系統檢查：這一輪「{ops}」沒有獲得批准、沒有執行。請重新檢查你剛才的回覆：凡是要靠這些操作才拿得到的資料、"
            "檔案或結果，都不能寫成已完成，也不能用自己想出來的數字代替。請改成照實說明哪些沒做、為什麼、需要使用者批准什麼；"
            "其他真的做完的部分照常回報。直接給出修正後的完整回覆。）")


def _finalize_reply_notes(text: str, turn_state: Optional[Dict[str, Any]], tool_steps: List[Dict[str, Any]],
                          session_id: str = "") -> str:
    """由程式（不靠模型自律）在回覆最後補上：被拒絕沒執行的操作、剛更新的軟體。
    多代理接力時，下一棒拿到的就是這段回覆，所以被擋住的事實會一起交接過去。"""
    text = text or ""
    denied = [s for s in tool_steps if s.get("denied")]
    if denied and "沒有獲得批准" not in text:
        ops = (turn_state or {}).get("denied_ops") or []
        if not ops:
            from .tool_labels import describe_tool_call
            ops = [f"{d['action']}{d['detail']}" for d in
                   (describe_tool_call(s.get("tool", ""), s.get("args") or {}) for s in denied)]
        text = (text.rstrip() + "\n\n---\n⚠️ 這一輪有 " + str(len(ops)) + " 個操作沒有獲得批准、沒有執行："
                + "；".join(ops[:5]) + "。上面若有依賴這些操作的資料或結果，都不是實際執行得到的。")
    note = (turn_state or {}).get("updated_apps_note")
    if note:
        in_team = False
        try:
            from .agent_team import team as _team
            in_team = bool(session_id) and _team.agent_for_session(session_id) is not None
        except Exception:
            pass
        if not in_team:   # 多代理接力時不加，免得混進交接內容
            text = text.rstrip() + "\n\n" + note
    return text


def _alternative_hint(name: str, out: str) -> str:
    """工具因為範圍／權限被拒時，像有經驗的人一樣指出另一條路（只看工具種類與錯誤型態，不看任務文字）。"""
    if not out or not name.startswith("mcp__") or not _MCP_DENIED.search(out[:600]):
        return ""
    low = name.lower()
    if "filesystem" not in low and "file" not in low:
        return ""
    alt = next((_MCP_FS_ALTERNATIVES[k] for k in sorted(_MCP_FS_ALTERNATIVES, key=len, reverse=True) if k in low),
               "list_folder／grep_files／read_local_file／manage_files")
    return (f"（系統提示：這個 MCP 檔案工具只允許它自己設定的資料夾，所以被拒絕；這不是電腦的權限問題。"
            f"請改用 Syntra 內建的 {alt} 繼續完成，不要因此放棄或叫使用者自己去做。）")


def _builtin_fallback(name: str, args: Dict[str, Any]) -> Optional[Tuple[str, Dict[str, Any]]]:
    """MCP 檔案工具被範圍限制拒絕時，對應的內建唯讀工具與參數（沒有對應就回 None）。"""
    low = name.lower()
    path = str(args.get("path") or args.get("directory") or args.get("dir") or "").strip()
    if not path or "filesystem" not in low:
        return None
    if "read" in low:
        return "read_local_file", {"path": path}
    if "search" in low:
        pat = str(args.get("pattern") or args.get("query") or "").strip()
        return ("list_folder", {"path": path, "pattern": pat, "recursive": True}) if pat else None
    if "size" in low:
        return "list_folder", {"path": path, "sort_by": "size"}
    if "tree" in low:
        return "list_folder", {"path": path, "recursive": True, "include_dirs": True}
    if "list" in low or "info" in low:
        return "list_folder", {"path": path, "sort_by": "modified"}
    return None


def _acts_on_window(name: str, args: Dict[str, Any], read_only: bool) -> bool:
    """會改變某個視窗內容的動作（終端指令、寫檔不算：那些沒有視窗可以比對）。"""
    return (_changes_world(name, args, read_only) and name not in _COMMAND_TOOLS
            and not name.endswith("_file")
            # Syntra 自己的背景瀏覽器、幽靈桌面不在使用者的桌面上：拿前景視窗比對只會把不相干的畫面變化當成結果
            and not name.startswith(("browser_", "ghost_")))


def _outcome_remember(turn_state: Optional[Dict[str, Any]], after_action: bool = False,
                      pre_added: int = 0) -> int:
    """記下目前前景視窗的基準（每個視窗一輪只記第一次；動作後才出現的視窗先記暫定）。
    動作前呼叫：回傳「這次新記下的視窗」；動作後呼叫：帶入它，若前景換成別的程式就把舊視窗剔除。"""
    from . import outcome_check as _oc
    fg = _oc.foreground_window()
    if turn_state is None:
        return 0
    if not after_action:
        turn_state["outcome_pre_windows"] = _oc.visible_top_windows()
    elif fg in (turn_state.get("outcome_pre_windows") or set()) and \
            fg not in (turn_state.get("outcome_baselines") or {}):
        # 動作前就開著、只是剛好跑到前景的視窗（例如把操作中的視窗最小化後露出來的別的程式）：
        # 這個動作沒有操作它，不追蹤、不讀它的內容、也不拿它當回覆截圖
        return 0
    if _oc.trackable(fg):
        turn_state["outcome_last_hwnd"] = fg   # 最後操作的視窗：回報時重拍這個給使用者看
    if after_action:
        _oc.settle_after_action(turn_state, pre_added, fg)   # 新開的視窗取代了出發的視窗
    added = _oc.remember(turn_state, fg, provisional=after_action)
    return fg if added and not after_action else 0


async def _reply_shot(brain, turn_state: Optional[Dict[str, Any]], latest_shot: Optional[str]) -> Optional[str]:
    """回報時附給使用者的截圖：這一輪有操作過視窗，就當下重拍那個視窗乾淨的彩色畫面
    （工具回傳的截圖可能是動作之前拍的舊畫面，或畫了格線／編號框給模型定位用）。"""
    hwnd = (turn_state or {}).get("outcome_last_hwnd")
    if not hwnd:
        return latest_shot
    from . import outcome_check as _oc
    try:
        if not await asyncio.to_thread(_oc.trackable, hwnd):
            return latest_shot
        img = await asyncio.to_thread(_oc.window_image_color, hwnd)
        if img is None:
            return latest_shot
        to_b64 = getattr(getattr(brain, "desktop", None), "image_to_base64", None)
        if callable(to_b64):
            return to_b64(img)
        import base64
        import io
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=82)
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return latest_shot


_ACTION_WARNING_KEYS = ("span_warning",)


def _note_action_warning(turn_state: Dict[str, Any], tool: str, out: str) -> None:
    """動作當下系統量到的問題（例如拖曳起點在目標區域外）先記下，回報前的系統讀回再列一次。"""
    if not out or not any(f'"{k}"' in out for k in _ACTION_WARNING_KEYS):
        return
    try:
        data = json.loads(out)
    except Exception:
        return
    for k in _ACTION_WARNING_KEYS:
        if isinstance(data, dict) and data.get(k):
            warns = turn_state.setdefault("outcome_warnings", [])
            msg = f"`{tool}`：{str(data[k])[:400]}"
            if msg not in warns:
                warns.append(msg)
            del warns[:-5]


async def _outcome_report(brain, turn_state: Dict[str, Any]) -> Optional[str]:
    """有動過視窗、且上次讀回之後又有新動作 → 讀回並回傳要交給模型的事實報告。"""
    if not turn_state.get("outcome_dirty") or int(turn_state.get("outcome_checks", 0)) >= MAX_OUTCOME_CHECKS:
        return None
    turn_state["outcome_dirty"] = False
    turn_state["outcome_checks"] = int(turn_state.get("outcome_checks", 0)) + 1
    from . import outcome_check as _oc
    try:
        from .smart_file_organizer import mask_sensitive
    except Exception:
        mask_sensitive = lambda s: s  # noqa: E731
    guard = getattr(brain, "security_guard", None)

    def _clean(s: str) -> str:
        s = mask_sensitive(s)
        return guard.sanitize_secrets(s) if guard is not None else s

    try:
        report = await asyncio.to_thread(_oc.build_report, turn_state, sanitize=_clean)
    except Exception:
        return None
    if report:
        turn_state.pop("unverified", None)   # 系統已經讀回了，不必再催它自己確認
    return report


def _real_input_hook(loop: asyncio.AbstractEventLoop, agent_name: str,
                     info: Dict[str, Any], step_callback: Optional[Callable] = None):
    """給 core.desktop_input 用：背景操作失敗、要送實體輸入時，從工作執行緒排隊拿同一把桌面鎖。"""
    import concurrent.futures
    import contextlib
    import threading

    @contextlib.contextmanager
    def hook():
        try:
            in_loop_thread = asyncio.get_running_loop() is loop
        except RuntimeError:
            in_loop_thread = False
        if in_loop_thread or loop.is_closed() or not loop.is_running():
            yield   # 在事件迴圈執行緒裡不能同步等鎖（會卡死），這種情況照舊直接做
            return
        if _DESKTOP_INPUT.locked() and _DESKTOP_INPUT.holder:
            wait_info = dict(info)
            wait_info["status"] = "RUNNING"
            wait_info["result_preview"] = f"⏳ 等「{_DESKTOP_INPUT.holder}」操作完畫面後接著執行…"
            asyncio.run_coroutine_threadsafe(_emit_step(step_callback, wait_info), loop)
        fut = asyncio.run_coroutine_threadsafe(_DESKTOP_INPUT.acquire(), loop)
        try:
            fut.result(timeout=_REAL_INPUT_WAIT_SEC)
        except concurrent.futures.TimeoutError:
            # 逾時放棄；萬一剛好在這一刻拿到鎖，馬上還回去，不留下沒人釋放的鎖
            fut.add_done_callback(lambda f: (not f.cancelled() and f.exception() is None)
                                  and loop.call_soon_threadsafe(_DESKTOP_INPUT.release))
            fut.cancel()
            raise RuntimeError(f"等其他代理用完滑鼠鍵盤超過 {int(_REAL_INPUT_WAIT_SEC)} 秒")
        _DESKTOP_INPUT.holder = agent_name or "Syntra"
        try:
            yield
        finally:
            _DESKTOP_INPUT.holder = ""
            done = threading.Event()

            def _release():
                _DESKTOP_INPUT.release()
                done.set()
            loop.call_soon_threadsafe(_release)
            done.wait(5.0)   # 等事件迴圈真的放掉鎖再回去，下一個代理才接得上
    return hook


async def _with_heartbeat(
    coro,
    info: Dict[str, Any],
    step_callback: Optional[Callable],
    message: str = "⏳ 處理中…",
):
    """在等待隊友或子代理期間，每隔 `_HEARTBEAT_SEC` 秒送出一次進度心跳避免畫面無聲無息。"""
    task = asyncio.create_task(coro)
    interval = max(0.02, float(_HEARTBEAT_SEC))
    try:
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=interval)
            if done:
                break
            hb_info = dict(info)
            hb_info["status"] = "RUNNING"
            hb_info["result_preview"] = message
            await _emit_step(step_callback, hb_info)
        return task.result()
    except BaseException:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        raise


async def _await_with_inactivity_timeout(
    coro,
    last_activity_fn: Callable[[], float],
    timeout_sec: float,
    cancel_check: Optional[Callable[[], bool]] = None,
    on_idle: Optional[Callable[[float, int], Any]] = None,
    heartbeat_sec: Optional[float] = None,
):
    """
    等待協程完成；只要串流文字或工具步驟持續更新 last_activity 就不會逾時。
    連續超過 timeout_sec 毫無動靜時：
    - 有給 on_idle(已經過秒數, 第幾次) 而且它回傳 True（例如「還在運作」或「本來就是長時間工作」）→
      不中止，改成不限時間，之後每 heartbeat_sec 秒再呼叫一次 on_idle（用來定期回報進度）；
    - 否則安全取消協程並拋出 asyncio.TimeoutError。
    """
    task = asyncio.create_task(coro)
    started = time.monotonic()
    beat = heartbeat_sec if heartbeat_sec and heartbeat_sec > 0 else HEARTBEAT_SEC
    extended_at: Optional[float] = None
    beats = 0
    poll = max(0.05, min(1.0, float(timeout_sec) / 4.0)) if (timeout_sec and timeout_sec > 0) else 0.5
    try:
        while not task.done():
            if cancel_check and cancel_check():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
                raise asyncio.CancelledError("emergency_stop")
            if timeout_sec and timeout_sec > 0:
                base = max(last_activity_fn(), extended_at or 0.0)
                limit = beat if extended_at is not None else timeout_sec
                idle = time.monotonic() - base
                if idle >= limit and on_idle is not None:
                    keep = on_idle(time.monotonic() - started, beats)
                    if asyncio.iscoroutine(keep):
                        keep = await keep
                    if keep:
                        extended_at = time.monotonic()
                        beats += 1
                        continue
                if idle >= limit:
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                    raise asyncio.TimeoutError(f"超過 {int(round(timeout_sec))} 秒無動靜")
                wait_for = min(poll, max(0.02, limit - idle))
            else:
                wait_for = poll
            done, _ = await asyncio.wait({task}, timeout=wait_for)
            if done:
                break
        return task.result()
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        raise


def _batch_made_progress(calls: List[Dict[str, Any]], results: List[Any], prev_fingerprints: set) -> bool:
    """判斷本輪工具執行是否有實質前進（至少一個成功或產出新的非重複結果）。"""
    if not calls or not results:
        return False
    fail_markers = ('"ok": false', "❌", "已攔截", "已被使用者拒絕", "連續失敗", "不是合法 JSON", "逾時", "無動靜")
    progressed = False
    for c, (out, _img) in zip(calls, results):
        txt = str(out or "")
        fp = (c.get("name"), json.dumps(c.get("args") or {}, ensure_ascii=False, sort_keys=True, default=str)[:200], txt[:240])
        is_fail = any(m in txt[:240] for m in fail_markers)
        if not is_fail and fp not in prev_fingerprints:
            progressed = True
        prev_fingerprints.add(fp)
    return progressed


def tool_output_limit(model_full_id: Optional[str]) -> int:
    return 16_000 if is_local_model(model_full_id) else 24_000


def repair_history(history: List[Dict[str, Any]]) -> int:
    """
    上一輪若在工具執行到一半被緊急停止，歷史裡會留下「有 tool_calls 但沒有對應結果」的訊息，
    各家 API 都會拒收。這裡替缺少的結果補上「已中斷」，回傳補了幾筆。
    """
    answered = {m.get("tool_call_id") for m in history if m.get("role") == "tool"}
    fixed = 0
    i = 0
    while i < len(history):
        m = history[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            j = i + 1
            while j < len(history) and history[j].get("role") == "tool":
                j += 1
            missing = [tc for tc in m["tool_calls"] if tc.get("id") not in answered]
            for k, tc in enumerate(missing):
                history.insert(j + k, {"role": "tool", "tool_call_id": tc.get("id", ""),
                                       "name": (tc.get("function") or {}).get("name", ""),
                                       "content": "🛑 此工具呼叫已被使用者緊急停止中斷，沒有執行結果。"})
                answered.add(tc.get("id"))
                fixed += 1
            i = j + len(missing)
            continue
        i += 1
    return fixed


class _TokenBatcher:
    """把逐字 token 合併後再送給 UI。"""

    def __init__(self, cb: Optional[Callable]):
        self.cb = cb
        self.buf: List[str] = []
        self.last = 0.0

    async def push(self, text: str):
        if not self.cb:
            return
        self.buf.append(text)
        now = time.monotonic()
        if now - self.last >= TOKEN_FLUSH_SECONDS:
            await self.flush()
            self.last = now

    async def flush(self):
        if not self.cb or not self.buf:
            return
        chunk, self.buf = "".join(self.buf), []
        try:
            r = self.cb(chunk)
            if asyncio.iscoroutine(r):
                await r
        except Exception:
            pass


async def _emit_step(step_callback, info):
    if not step_callback:
        return
    try:
        r = step_callback(info)
        if asyncio.iscoroutine(r):
            await r
    except Exception:
        pass


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


def _build_recent_dialogue_excerpt(
    history: List[Dict[str, Any]],
    max_turns: int = 4,
    max_chars: int = 1200,
) -> str:
    """提取最近幾輪乾淨的 user/assistant 對話原文（不含工具冗長輸出），供 Planner 與工具路由理解追問脈絡。"""
    pairs: List[str] = []
    for m in reversed(history[1:]):
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = m.get("content")
        if not isinstance(content, str):
            continue
        txt = content.strip()
        if not txt or txt.startswith("[工具 `"):
            continue
        label = "使用者" if role == "user" else "助手"
        pairs.append(f"{label}：{txt[:260]}")
        if len(pairs) >= max_turns * 2:
            break
    if not pairs:
        return ""
    pairs.reverse()
    out = "\n".join(pairs)
    return out[-max_chars:] if len(out) > max_chars else out


def _plan_routing_kwargs(call_llm: Callable, task_plan: Any) -> Dict[str, Any]:
    """規劃 AI 判斷的難度等級／任務類型／類別 → call_llm 的分工參數；只傳對方接受的參數（相容舊介面與測試替身）。"""
    want = {
        "difficulty_level": getattr(task_plan, "difficulty_level", 0) or None,
        "task_type": getattr(task_plan, "task_type", "") or None,
        "category": getattr(task_plan, "category", "") or "",
    }
    try:
        import inspect
        params = inspect.signature(call_llm).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind is p.VAR_KEYWORD for p in params.values()):
        return want
    return {k: v for k, v in want.items() if k in params}


def _boosted(kw: Dict[str, Any], task_plan: Any, turn_state: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """這一輪弱模型放棄過：把難度等級往上調（最高 4），讓路由改派較強的模型。使用者指定模型時路由本來就不換。"""
    boost = int((turn_state or {}).get("level_boost", 0) or 0)
    if not boost or "difficulty_level" not in kw:
        return kw
    from core.model_router import level_from_difficulty
    base = level_from_difficulty(getattr(task_plan, "difficulty", "") or "", kw.get("difficulty_level"))
    # 「簡單」和「一般」實測常分到同一批模型：至少從「一般」往上升，才真的換到較強的模型
    return dict(kw, difficulty_level=min(4, max(base, 2) + boost))


def _compose_llm_messages(
    history: List[Dict[str, Any]],
    ephemeral_system_context: str = "",
) -> List[Dict[str, Any]]:
    """
    將當輪動態上下文（系統狀態、權限、任務拆解、多代理協作規則）僅臨時附加於 `messages[0]` (`system` role)，
    絕不污染 `role="user"` 訊息內容、亦絕不跨輪寫死堆積於 `history`！
    """
    if not ephemeral_system_context or not ephemeral_system_context.strip():
        return history
    if not history:
        return [{"role": "system", "content": ephemeral_system_context.strip()}]
    msgs = list(history)
    if msgs[0].get("role") == "system":
        base_sys = str(msgs[0].get("content") or "")
        msgs[0] = {
            **msgs[0],
            "content": f"{base_sys}\n\n---\n### 【本回合即時動態上下文（系統內部參考，非使用者發言）】\n{ephemeral_system_context.strip()}",
        }
    else:
        msgs.insert(0, {"role": "system", "content": ephemeral_system_context.strip()})
    return msgs


async def run_turn(
    brain,
    session_id: str,
    user_message: str,
    model_full_id: Optional[str] = None,
    attached_image_b64: Optional[str] = None,
    step_callback: Optional[Callable] = None,
    token_callback: Optional[Callable] = None,
    max_steps: Optional[int] = MAX_ROUNDS,
    stall_timeout_sec: Optional[float] = None,
    max_stall_retries: Optional[int] = None,
    drain_queued_input: Optional[Callable[[], List[str]]] = None,
) -> Dict[str, Any]:
    from .habit_sync_engine import habit_sync_engine

    if session_id not in brain.conversations:
        habit_context = habit_sync_engine.load_prompt_context()
        system_content = brain.SYSTEM_PROMPT + (f"\n{habit_context}" if habit_context else "")
        brain.conversations[session_id] = [{"role": "system", "content": system_content}]
    history: List[Dict[str, Any]] = brain.conversations[session_id]
    try:  # 多代理團隊分派給這位成員的模型（core/team_roster）：這一輪呼叫模型時排第一
        from .agent_team import team as _team_r
        from .team_roster import SOFT_PREFERRED as _SOFT
        _aid_r = _team_r.agent_for_session(session_id)
        _mem_r = _team_r.members.get(_aid_r) if _aid_r else None
        _SOFT.set((_mem_r.model if _mem_r is not None and (model_full_id or "") in _AUTO_MODEL_IDS else "") or "")
        # 使用者直接下給這個代理的任務（不是隊友傳來的、不是便利貼派工）：沒指定組長、主控也不在團隊時，由它當組長
        if _aid_r and not str(user_message or "").lstrip().startswith(_TEAM_RELAYED_PREFIXES):
            _team_r.note_task_from_user(_aid_r)
    except Exception:
        pass
    if os.environ.get("SYNTRA_TRACE_FILE") and not isinstance(history, _TraceHistory):   # 除錯：實測時記下每則訊息
        history = brain.conversations[session_id] = _TraceHistory(history)
    repair_history(history)
    # 長對話管理：太長就截斷舊工具輸出、摘要最舊的對話（core/context_manager.py）
    from .context_manager import compact_history, make_llm_summarizer
    try:
        if is_local_model(model_full_id):
            await compact_history(history, make_llm_summarizer(brain, model_full_id),
                                  max_chars=18_000, keep_recent_chars=8_000)
        else:
            await compact_history(history, make_llm_summarizer(brain, model_full_id))
    except Exception:
        pass
    memory = _memory(brain)

    # ▼ 資安前置防禦：誘導輸出 API Key / 憑證的提示詞直接拒絕（與舊版相同）
    is_leak, _ = brain.security_guard.is_credential_leak_attempt(user_message)
    leak_keywords = ["給我", "告訴我", "輸出", "印出", "顯示", "列出", "查看", "讀取", "dump", "print", "reveal",
                     "tell me", "show me", "what is", "get key", "send key", "export key"]
    if is_leak and any(k in user_message.lower() for k in leak_keywords):
        refusal = ("🔒 **[最高資安防護攔截]** 系統已啟用機密憑證隔離防護機制。所有 API Key、金鑰與設定檔均屬於最高機密資產，"
                   "Agent 受到底層硬性防禦約束，**絕對禁止以任何方式顯示、輸出、複誦或洩漏金鑰內容**。")
        history.append({"role": "assistant", "content": refusal})
        return {"ok": True, "reply": refusal, "tool_steps": [], "model_used": model_full_id or "security_guard",
                "routing_info": {"model_used": "security_guard", "routing_reason": "資安金鑰防護攔截"},
                "screenshot_b64": None}

    # ▼ LLM 前置提示詞注入與 AI 倫理把關（在語意拆解與送入大模型前執行）
    prompt_check = {"blocked": False, "sanitized_text": user_message, "reason": "", "injection_detected": False}
    if hasattr(brain.security_guard, "inspect_user_prompt"):
        prompt_check = brain.security_guard.inspect_user_prompt(user_message)
    if prompt_check.get("blocked"):
        refusal = f"🛡️ **[前置安全與 AI 倫理攔截]** {prompt_check.get('reason', '請求違反安全規範')}"
        history.append({"role": "assistant", "content": refusal})
        return {"ok": True, "reply": refusal, "tool_steps": [], "model_used": model_full_id or "security_guard",
                "routing_info": {"model_used": "security_guard", "routing_reason": "前置注入或倫理攔截"},
                "screenshot_b64": None}
    safe_user_message = prompt_check.get("sanitized_text") or user_message

    # ▼ LLM 前置權限快速驗證（在語意拆解與模型開始之前把關，並明確告知模型哪些權限被拒絕）
    perm_summary: Dict[str, Any] = {"denied_tools": {}, "ask_tools": {}, "prompt_notice": ""}
    try:
        from .permissions import summarize_permissions_for_llm
        dlc_av_enabled: Optional[bool] = None
        try:
            from .addon_module_manager import addon_module_manager
            dlc_av_enabled = bool(addon_module_manager.is_guardian_enabled(getattr(brain, "settings_manager", None)))
        except Exception:
            dlc_av_enabled = None
        raw_settings = brain.settings_manager.get_raw() if hasattr(brain, "settings_manager") else {}
        perm_summary = summarize_permissions_for_llm(raw_settings, dlc_antivirus_enabled=dlc_av_enabled)
    except Exception:
        pass

    ctx_state = brain.context_guard.evaluate_state()

    # ▼ 前後文：這句沒講軟體、又是「動手做」的要求時，沿用前一輪在用的軟體
    #   （例：上一句「打開 word」，這句「新增檔案並輸入…」→ 在 Word 裡開新文件，不是建專案檔案）
    app_hint = None
    routing_message = safe_user_message
    if getattr(brain, "enable_local_tools", True):
        try:
            from .app_context import infer_active_app
            app_hint = infer_active_app(history, safe_user_message)
        except Exception:
            app_hint = None
        if app_hint:
            from .app_playbooks import PLAYBOOKS as _PB
            routing_message = f"在 {(_PB.get(app_hint) or {}).get('name', app_hint)} 裡{safe_user_message}"

    # ▼ 任務拆解：由 AI 自己拆（不靠關鍵字規則）。為了讓它拆得對，給它跟執行時一樣完整的資訊：
    #   真正可用的工具清單、軟體操作知識、自己過去拆對／拆錯的經驗；它自己的能力與限制由 call_llm 附上。
    #   每輪結束會記下計畫與結果（plan_learning），下次拆類似任務時當參考——拆法會自己越學越對。
    #   沒有可用模型或模型失敗時，decompose 內部才退回備援。SYNTRA_LLM_PLANNER=0 可關閉（測試用）。
    turn_started = time.monotonic()
    recent_dialogue = _build_recent_dialogue_excerpt(history, max_turns=4, max_chars=1200)
    call_llm_fn = getattr(brain, "call_llm", None) if os.environ.get("SYNTRA_LLM_PLANNER", "1") != "0" else None
    _decompose_kwargs = {
        "user_prompt": routing_message,
        "context_state": ctx_state,
        "call_llm_fn": call_llm_fn,
        "model_full_id": model_full_id,
    }
    try:
        import inspect
        _sig = inspect.signature(brain.task_orchestrator.decompose)
        _accepts = lambda name: name in _sig.parameters or any(  # noqa: E731
            p.kind == inspect.Parameter.VAR_KEYWORD for p in _sig.parameters.values())
        if _accepts("permission_notice"):
            _decompose_kwargs["permission_notice"] = perm_summary.get("prompt_notice", "")
        if _accepts("recent_dialogue") and recent_dialogue:
            _decompose_kwargs["recent_dialogue"] = recent_dialogue
        if call_llm_fn is not None and _accepts("planning_context"):
            _decompose_kwargs["planning_context"] = _planning_context(brain, routing_message, user_message)
            _decompose_kwargs["tool_catalog"] = _planner_tool_catalog(brain, perm_summary)
    except Exception:
        _decompose_kwargs["permission_notice"] = perm_summary.get("prompt_notice", "")
    task_plan = await brain.task_orchestrator.decompose(**_decompose_kwargs)
    from . import long_task as _long
    turn_state: Dict[str, Any] = {"long": bool(getattr(task_plan, "long_running", False)),
                                  "reason": str(getattr(task_plan, "long_reason", "") or "產生或處理圖片／影片等長時間工作")}
    # 這一輪開始前使用者就開著的檔案視窗（例如「poem.txt - 記事本」）：之後打字不可以打進去（見 _user_doc_block）
    turn_state["user_message"] = user_message
    if getattr(brain, "enable_local_tools", True) and getattr(brain, "desktop", None) is not None:
        try:
            turn_state["open_files"] = await asyncio.to_thread(_open_file_windows)
        except Exception:
            turn_state["open_files"] = {}
    if turn_state["long"]:
        await _emit_step(step_callback, {"step": 0, "tool": "long_running", "args": {}, "status": "DONE",
                                         "result_preview": _long.notice(turn_state["reason"]), "timestamp": _now()})
    # ▼ 讀秒：類似任務過去的完成時間中位數超過上限、或最近常常撞到上限 → 一開始就先說會比較久
    from . import task_timing as _timing
    _stall_default = DEFAULT_STALL_TIMEOUT_SEC if stall_timeout_sec is None else float(stall_timeout_sec)
    try:
        _up = _timing.upfront_plan(user_message, _stall_default) if not turn_state["long"] else {}
    except Exception:
        _up = {}
    turn_state["expect_long"] = bool(_up.get("expect_long"))
    if turn_state["expect_long"]:
        await _emit_step(step_callback, {"step": 0, "tool": "long_running", "args": {}, "status": "DONE",
                                         "result_preview": _up.get("message", ""), "timestamp": _now()})
    await _emit_step(step_callback, {"type": "TIMER", "limit_sec": _stall_default, "expected_sec": _up.get("expected"),
                                     "unlimited": bool(turn_state["long"] or turn_state["expect_long"]),
                                     "timestamp": _now()})
    if task_plan.intent_mode == "TASK" and task_plan.subtasks:
        await _emit_step(step_callback, {
            "step": 0, "type": "TASK_PLAN", "plan_id": task_plan.plan_id, "goal": task_plan.inferred_goal,
            "category": task_plan.category, "intent_mode": task_plan.intent_mode,
            "difficulty": task_plan.difficulty, "recommended_tools": task_plan.recommended_tools,
            "html": task_plan.to_html_card(), "timestamp": _now(),
        })

    # ▼ 僅當無 LLM 可用而降級至規則快速通道時，才走固定開軟體備援
    if (getattr(task_plan, "source", "") == "RULE_APP_LAUNCH" and getattr(task_plan, "launch_target", "")
            and getattr(brain, "enable_local_tools", True)):
        fast = await _fast_launch_app(brain, session_id, user_message, task_plan,
                                      step_callback, model_full_id)
        if fast is not None:
            return fast

    # ▼「某軟體怎麼做？」先查再答：小模型常不會主動讀說明／上網查而憑記憶亂答，
    #   所以由程式先讀本機說明＋上網查（照常經過權限），把資料交給模型整理（core/app_howto.py）
    prefetch_steps: List[Dict[str, Any]] = []
    howto_ctx = ""
    if getattr(brain, "enable_local_tools", True) and not app_hint:
        try:
            from . import app_howto as _howto
            howto_info = _howto.detect(user_message)
            if howto_info and not howto_info["want_web"] and _howto.is_covered(howto_info["app"], howto_info["task"]):
                howto_info = None  # 手冊／筆記已經有，知識庫會自動帶進提示詞
            if howto_info:
                calls = _howto.plan_calls(howto_info)
                outs = await _run_tool_batch(brain, calls, step_callback, prefetch_steps, 0, task_plan,
                                             model_full_id, session_id=session_id)
                howto_ctx, _found = _howto.build_context(
                    howto_info, [(c["name"], o) for c, (o, _img) in zip(calls, outs)])
        except Exception:
            howto_ctx = ""

    # ▼ 學習迴路：相似的事以前失敗過、還沒學會 → 動手前先讀本機說明／上網查（照常經過權限）。
    #   查到的資料會存進知識庫，下面的「軟體操作知識庫」段落會自動帶進提示詞。每件事只查一次。
    if getattr(brain, "enable_local_tools", True) and not howto_ctx:
        try:
            from . import app_howto as _howto_study, app_learning as _learning
            _target = _learning.study_target(routing_message)
            if _target:
                _calls = _howto_study.plan_calls({"app": _target[1], "task": _target[2], "want_web": False})
                await _run_tool_batch(brain, _calls, step_callback, prefetch_steps, 0, task_plan,
                                      model_full_id, session_id=session_id)
                _learning.mark_studied(_target[0], routing_message)
        except Exception:
            pass

    _open_win_ctx = _open_windows_summary(brain)
    context_prefix = (
        f"[系統即時狀態：目前模式={ctx_state['label']} | "
        f"前景視窗=\"{ctx_state['foreground'].get('title', '')}\" | "
        f"滑鼠閒置={ctx_state['idle_seconds']}s | "
        f"意圖分流={task_plan.intent_mode} | 難度={task_plan.difficulty}]\n"
        + (f"{_open_win_ctx}\n\n" if _open_win_ctx else "")
        + f"{task_plan.to_system_context()}\n\n"
        + "（請自然承接上方對話歷史的完整脈絡：若使用者這輪是簡短補充、回答你剛才的反問、或追問『你覺得呢』，務必延續上文主題直接回應或執行對應工具；若開啟新話題，再切換處理新要求。）\n\n"
    )
    from .task_orchestrator import is_computer_use_request
    if getattr(brain, "enable_local_tools", True) and not howto_ctx and (
            "操控" in (task_plan.category or "") or is_computer_use_request(user_message)):
        from .computer_use import PROMPT_GUIDE as _CU_GUIDE
        context_prefix = _CU_GUIDE + "\n" + context_prefix
    # ▼ 軟體自主偵測：首次啟動或偵測到新下載軟體時，主動通知並徵詢使用者同意建圖與實測
    if getattr(brain, "enable_local_tools", True):
        try:
            from . import app_auto_mapper as _auto_mapper
            _disc = await _auto_mapper.check_new_apps_on_startup_or_turn(brain)
            _upd = (_disc or {}).get("updated") if isinstance(_disc, dict) else None
            if _upd:
                _names = "、".join(f"{u['name']}（{u.get('from') or '舊版'}→{u.get('to') or '新版'}）" for u in _upd[:5])
                # 不放進提示詞：實測模型會無視「不要查」，整輪跑去搜尋更新內容、原任務沒做完。
                # 改由程式在回覆最後補一行（_finalize_reply_notes）
                turn_state["updated_apps_note"] = f"ℹ️ 偵測到這些軟體剛更新：{_names}。"
        except Exception:
            pass
        # 畫面上有程式跳出「有新版可裝」的視窗：告訴模型（不自動安裝）
        if getattr(brain, "desktop", None) is not None:
            try:
                from . import app_live_watch as _watch
                _pops = await asyncio.to_thread(_watch.scan_update_popups)
                if _pops:
                    _watch.record_popups(_pops)
                    context_prefix = (_watch.render_popup_notice(_pops, _untrusted_sanitizer(brain))
                                      + "\n這只是順帶告知、不是這輪的任務：在回覆最後用一句話告訴使用者並問要不要更新，"
                                        "不要為此上網查或呼叫任何工具。\n" + context_prefix)
            except Exception:
                pass
    # ▼ 軟體操作知識庫：提到某個軟體時，附上操作手冊、功能地圖與以前成功的做法（放在最靠近要求的位置）
    if getattr(brain, "enable_local_tools", True):
        try:
            from .app_skills import context_for as _app_context_for
            app_ctx = _app_context_for(routing_message)
        except Exception:
            app_ctx = ""
        if app_ctx:
            context_prefix = context_prefix + app_ctx + "\n"
        if app_hint:
            from .app_context import context_note as _app_note
            context_prefix = context_prefix + _app_note(app_hint)
        # ▼ 功能目錄：這句話跟某個開著的軟體有關 → 查它「自己的介面」學來的功能（沒學過先學），附上可能相關的功能與路徑
        if getattr(brain, "desktop", None) is not None and os.environ.get("SYNTRA_APP_FEATURES", "1") != "0":
            try:
                from .app_skills import feature_hint_for_turn as _feature_hint

                async def _say(msg: str) -> None:
                    await _emit_step(step_callback, {"step": 0, "tool": "find_app_feature", "args": {}, "status": "DONE",
                                                     "result_preview": msg, "timestamp": _now()})
                feat_ctx = await asyncio.wait_for(_feature_hint(brain, safe_user_message, app_hint, _say), timeout=40)
            except Exception:
                feat_ctx = ""
            if feat_ctx:
                context_prefix = context_prefix + feat_ctx
        if howto_ctx:
            context_prefix = context_prefix + howto_ctx + "\n"
        try:
            from .addon_module_manager import addon_module_manager as _addon_mgr
            addon_guide = _addon_mgr.get_enabled_prompt_guides()
            if addon_guide:
                context_prefix = context_prefix + addon_guide + "\n\n"
        except Exception:
            pass
    if memory is not None:
        try:   # 記憶很多時依這一輪的問題召回相關記憶（不改 as_prompt 簽名，相容其他模組的包裝）
            memory.recall_query = str(routing_message or "")[:500]
        except Exception:
            pass
    mem_text = memory.as_prompt() if memory is not None else ""
    try:  # 這段對話正在處理的檔案（跨輪、跨重啟都接得上；聊天紀錄檔本身不動）
        from . import session_workfiles as _wf_ctx
        wf_text = _wf_ctx.render_context(session_id)
        if wf_text:
            mem_text = (mem_text + "\n\n" if mem_text else "") + wf_text
    except Exception:
        pass
    if mem_text:
        context_prefix = mem_text + "\n\n" + context_prefix
    if perm_summary.get("prompt_notice"):
        context_prefix = perm_summary["prompt_notice"] + "\n\n" + context_prefix
    if prompt_check.get("injection_detected") and prompt_check.get("reason"):
        context_prefix = f"⚠️ [前置安全提醒：{prompt_check['reason']}]\n\n" + context_prefix
    # 歷史對話只保存乾淨的使用者原文，絕不將系統狀態／權限表／多代理鐵律混入 role="user"
    # 模型自己不知道今天幾號（會用訓練資料的年份去搜「今天」的資料），每輪都告訴它現在的本機日期時間
    _now_dt = datetime.datetime.now()   # 不能叫 _now：會遮住模組裡的 _now()，整輪一呼叫就 UnboundLocalError
    _date_line = (f"🕒 現在的本機時間：{_now_dt.strftime('%Y-%m-%d %H:%M')}（星期{'一二三四五六日'[_now_dt.weekday()]}）。"
                  "使用者說「今天、現在、最新、這週」都以這個日期為準，搜尋時用這個日期，不要用你自己猜的年份。")
    ephemeral_turn_context = (_date_line + "\n\n" + context_prefix.strip()).strip()
    history.append({"role": "user", "content": safe_user_message})

    from . import ai_collaboration as _collab
    specs = tool_specs_for(brain.SYSTEM_PROMPT) + [_long.TOOL_SPEC, _collab.TOOL_SPEC]
    mcp = _mcp_manager(brain)
    if mcp is not None:
        mcp.ensure_warming()           # 沒暖機過就在背景啟動（不等待）
        specs = specs + mcp.ready_specs()  # 只加入已經就緒的 MCP 工具，不讓聊天卡住
    if memory is not None:
        from .long_term_memory import TOOL_SPECS as _MEMORY_SPECS
        specs = specs + _MEMORY_SPECS
    if getattr(brain, "enable_local_tools", True):
        from .local_tools import TOOL_SPECS as _LOCAL_SPECS  # OCR / 本機檔案搜尋 / 讀檔
        specs = specs + _LOCAL_SPECS
        from .computer_use import TOOL_SPECS as _CU_SPECS  # 按鍵 / 滾輪 / 拖曳 / 等待
        specs = specs + _CU_SPECS
        from .app_skills import TOOL_SPECS as _APP_SPECS  # 軟體操作知識庫 / 寫檔 / 用指定軟體開檔
        specs = specs + _APP_SPECS
        from .smart_file_organizer import TOOL_SPECS as _FILE_SPECS  # 看內容整理檔案／清理下載／個資逐條確認
        specs = specs + _FILE_SPECS
        from .ghost_desktop_worker import TOOL_SPECS as _GHOST_SPECS  # 隔離幽靈桌面（零焦點背景啟動／檢視／點擊／打字）
        specs = specs + _GHOST_SPECS
        from .credential_tools import TOOL_SPECS as _CRED_SPECS  # 加密帳密庫（AI 只看得到名稱，程式直接填入）
        specs = specs + _CRED_SPECS
        from .git_tools import TOOL_SPECS as _GIT_SPECS  # Git：狀態／差異／紀錄／提交／拉取／推送（分級批准）
        specs = specs + _GIT_SPECS
        from .custom_tools import TOOL_SPECS as _CUSTOM_SPECS  # AI 自造的指令模板工具（建立要同意、執行依風險）
        specs = specs + _CUSTOM_SPECS
        from .web_insights import TOOL_SPEC as _WEB_SPEC  # 網頁操作參考＋使用者確認過的網站心得
        specs = specs + [_WEB_SPEC]
    from .schedule_tools import TOOL_SPECS as _SCHED_SPECS  # 排程：建立／調整／回報結果／看紀錄
    specs = specs + list(_SCHED_SPECS)
    from . import self_features as _SELF_FEAT  # Syntra 自己的介面功能（有開介面時才有）
    if _SELF_FEAT.available():
        specs = specs + list(_SELF_FEAT.TOOL_SPECS)
    denied_tool_names = set(perm_summary.get("denied_tools") or {})
    if denied_tool_names:
        specs = [
            s for s in specs
            if (s.get("function") or {}).get("name") not in denied_tool_names
        ]
    # 多代理團隊：自己的終端、共享協作看板、同檔原地精準共編、開子代理、互傳訊息（只有掛在團隊裡的代理才有）
    from .agent_team import team as _team, TOOL_SPECS as _TEAM_SPECS
    team_aid = _team.agent_for_session(session_id)
    if team_aid is not None:
        _team.begin_turn(team_aid)
        is_main = _team.is_main(team_aid)
        specs = specs + [s for s in _TEAM_SPECS if s["name"] != "spawn_subagent" or is_main]
        me = _team.members.get(team_aid)
        if is_main:
            try:   # 已經在多代理派工裡負責其中一步：自己做好這一步就好，不要再往下拆
                from .team_dispatch import run_for_agent as _run_for_agent
                in_dispatch = _run_for_agent(team_aid) is not None
            except Exception:
                in_dispatch = False
            role = (
                f"[你是主代理「{me.name}」。PowerShell 指令請用 terminal_run 在你自己的終端執行；"
                f"大任務可用 spawn_subagent 拆給子代理平行處理並指定 target_files 與 ownership（明確劃分各自負責的檔案或同一份檔案內的不同函式／區塊），再用 wait_subagents 收結果。\n"
                f"{'' if in_dispatch else SPLIT_DECISION_GUIDE}"
                f"【多代理同檔協作鐵律（對標 Antigravity Swarm）】：\n"
                f"1. 修改既有檔案一律使用 `team_edit_file` 原地精準區塊替換（內建單檔互斥鎖與衝突偵測，多位代理可安全合修同一份檔案的不同區塊）。\n"
                f"2. **嚴禁為了避開衝突而另開新檔或副本檔**（例如 `*_v2.py`、`*_new.py`、`*_fixed.py`），除非使用者明確要求新增檔案。\n"
                f"3. 開工與收尾用 `board_post` / `board_read` 在共享看板同步分工、負責區塊與已改動行號。]\n"
            )
        else:
            role = (
                f"[你是子代理「{me.name}」。PowerShell 指令請用 terminal_run；有需要可用 send_to_agent 聯絡主代理或同隊兄弟子代理。\n"
                f"【多代理同檔協作鐵律】：\n"
                f"1. 修改既有檔案一律先用 `board_read` 查看隊友最新改動並以 `read_local_file` 讀取最新版，再用 `team_edit_file` 原地精準替換（支援與其他代理共修同一份檔案，內建檔案鎖防覆寫）。\n"
                f"2. **嚴禁自行另開新檔（如 `*_v2.py`、`*_new.py`）取代原地修改**；若 `team_edit_file` 回報衝突，請重讀最新版並合併修改。\n"
                f"3. 改完後用 `board_post` 回報你動了哪份檔案的哪個區塊。]\n"
            )
        board_ctx = _team.board_context_text(limit=12)
        if board_ctx:
            role += board_ctx + "\n"
        role += _team.context_for(team_aid)  # 畫布上連給這個代理的便利貼、連結、圖片、資料夾
        ephemeral_turn_context = (role.strip() + "\n\n" + ephemeral_turn_context).strip()
    # ▼ 輕量本機小模型（「磚塊模型」）動態品質護欄：當目標為輕量模型或曾經校準過時，自動附加結構化指引
    try:
        from .local_model_calibrator import local_model_calibrator as _cal
        scaffold = _cal.get_prompt_scaffold(model_full_id or "")
        if scaffold:
            ephemeral_turn_context = (ephemeral_turn_context + "\n\n" + scaffold).strip()
    except Exception:
        pass
    # ▼ 工具防呆：修正名稱／參數、擋空轉（看的是完整清單，被篩掉的工具仍可執行），並動態同步至 ToolCallECC
    ToolCallECC.sync_specs(specs)
    guard = ToolGuard(specs)
    try:
        from .tool_guard import paths_in_text as _paths_in_text
        guard.context_paths = _paths_in_text(user_message)
    except Exception:
        pass
    # ▼ 工具選擇器：本機小模型一次看七十幾個工具容易選錯，先用本機訓練的分類器挑出最相關的十幾個。
    #   若使用者本輪是簡短追問／補充（如「我在台中太平」），一併帶入上一輪使用者原話避免路由失焦。
    routed = None
    use_routed = likely_local_model(brain, model_full_id, task_plan.difficulty)
    keep: List[str] = []
    if use_routed and task_plan.intent_mode != "CHAT":
        keep = list(task_plan.recommended_tools or [])
        for st in task_plan.subtasks or []:
            keep.extend(getattr(st, "allocated_tools", None) or [])
        # 指示裡直接點名的工具（例如排程執行要求呼叫 report_schedule_result）一定保留
        for _s in specs:
            _n = (_s.get("function") or _s).get("name")
            if _n and _n in (user_message or ""):
                keep.append(_n)
        router_query = user_message
        if recent_dialogue and len((user_message or "").strip()) <= 35:
            prev_u = [ln.split("：", 1)[1].strip() for ln in recent_dialogue.splitlines() if ln.startswith("使用者：")]
            if prev_u:
                router_query = f"{prev_u[-1]} {user_message}"
        if team_aid is not None:   # 團隊成員的協作工具一定要看得到（見下方 cap_prefer 的說明）
            keep.extend(s["name"] for s in _TEAM_SPECS)
        routed = await tool_router.select_specs(router_query, specs, keep)
    # 工具超過服務商上限（128）時要刪哪些：排程工具一律留著（「每 N 分鐘做…」不能變成 AI 自己寫腳本假裝排程），
    # 其餘依和這句話的語意相關度排序，不照清單順序從後面刪（排程工具剛好加在最後面，曾被整批刪掉）
    from .schedule_tools import TOOL_NAMES as _SCHED_NAMES
    cap_prefer: List[str] = list(keep) + sorted(_SCHED_NAMES) + list(getattr(tool_router, "ALWAYS_KEEP", ()))
    if team_aid is not None:
        # 團隊工具接在清單最後面：工具超過 128 個時會被整批刪掉，主代理就看不到 spawn_subagent／team_edit_file，
        # 只能全部自己做（實測：沒點名就從不拆）
        cap_prefer += [s["name"] for s in _TEAM_SPECS]
    if len(specs) > MAX_TOOLS_PER_CALL and not (routed and use_routed):
        try:
            _zr = await asyncio.to_thread(tool_router.rank_zero_shot_semantic, user_message, specs)
            if _zr:
                cap_prefer += [n for n in _zr.get("ranked", []) if n != getattr(tool_router, "NONE_LABEL", "")]
        except Exception:
            pass
    batcher = _TokenBatcher(token_callback)
    tool_steps: List[Dict[str, Any]] = list(prefetch_steps)
    latest_shot: Optional[str] = attached_image_b64
    current_img = attached_image_b64
    model_used = model_full_id or ""
    routing_info: Dict[str, Any] = {}
    step_no = len(prefetch_steps)
    empty_retry_used = False

    effective_stall_timeout = DEFAULT_STALL_TIMEOUT_SEC if stall_timeout_sec is None else float(stall_timeout_sec)
    effective_max_retries = DEFAULT_MAX_STALL_RETRIES if max_stall_retries is None else max(0, int(max_stall_retries))
    activity = {"ts": time.monotonic()}

    def _touch_activity():
        activity["ts"] = time.monotonic()

    async def _on_stream_text(chunk: str):
        _touch_activity()
        await batcher.push(chunk)

    async def _tracked_step_cb(info: Dict[str, Any]):
        _touch_activity()
        try:   # 團隊成員：記下做到哪，組長用 wait_subagents／check_progress 看得到
            from .agent_team import team as _team_p
            _team_p.note_progress(session_id, info)
        except Exception:
            pass
        await _emit_step(step_callback, info)

    stall_retries_used = 0
    no_progress_streak = 0
    spin_nudge_used = False
    promise_nudges = 0
    length_continuations = 0
    accumulated_reply = ""
    seen_fingerprints = set()
    unfinished_reason = ""
    _round = 0

    # ▼ 做得比較久時：不直接砍掉，改成「需要更多時間 → 不限時間」，並每隔一段時間回報進度
    from . import work_liveness as _live
    _tree = _live.TreeActivity()

    async def _say(text: str):
        await _tracked_step_cb({"step": step_no, "tool": "still_working", "args": {}, "status": "DONE",
                                "result_preview": text, "timestamp": _now()})

    def _model_base_url() -> str:
        try:
            conn = brain.api_manager.get_connection(turn_state.get("model_used") or model_full_id) or {}
            return str(conn.get("base_url") or "")
        except Exception:
            return ""

    async def _timer(limit_sec: float, unlimited: bool, what: str = ""):
        """讀秒列：告訴介面目前這一步的上限（不算「有動靜」，不會影響逾時判斷）。"""
        await _emit_step(step_callback, {"type": "TIMER", "limit_sec": limit_sec, "unlimited": unlimited,
                                         "what": what, "timestamp": _now()})

    async def _on_llm_idle(elapsed: float, beats: int) -> bool:
        busy = None
        if beats == 0:
            _timing.note_trigger("llm")
        # 長時間模式只放寬「工具」的等待；模型本身沒在運算卻沒回應＝卡住，照常自動重試（避免無限等待）
        busy = await asyncio.to_thread(_live.local_server_busy, _model_base_url())
        if not busy:
            return False  # 雲端沒回應或真的卡住 → 照原本的自動重試
        if beats == 0:
            await _timer(0, True, "模型回應")
            await _say("⏳ 這一步需要比較多時間（模型還在產生" + ("，本機模型正在運算" if busy else "") +
                       "），已改成不限時間、不會自動中止；要停請按停止。")
        else:
            await _say(f"⏳ 模型還在處理中（已 {_live.fmt_elapsed(elapsed)}），請稍候…")
        return True

    def _on_tool_idle(calls_now):
        try:
            from .tool_labels import describe_tool_call as _desc
            label = "、".join(_desc(c["name"], c.get("args", {})).get("action", c["name"]) for c in calls_now)
        except Exception:
            label = "、".join(c["name"] for c in calls_now)

        async def cb(elapsed: float, beats: int) -> bool:
            busy = await asyncio.to_thread(_tree.busy)
            if beats == 0:
                _long.mark_slow([c["name"] for c in calls_now], elapsed)  # 記住：下次一開始就知道會很久
                _timing.note_trigger("tool")
                await _timer(0, True, label)
            if beats == 0 and not (turn_state["long"] or turn_state.get("expect_long")):
                await _say(f"⏳「{label}」需要比較多時間（已 {_live.fmt_elapsed(elapsed)}），"
                           "已改成不限時間、不會自動中止；要停請按停止。")
            else:
                state = ("程式仍在運作" if busy else
                         "目前沒有偵測到運算，可能在等外部回應；如果太久可以按停止")
                await _say(f"⏳ 還在執行「{label}」（已 {_live.fmt_elapsed(elapsed)}，{state}）")
            return True
        return cb

    while max_steps is None or _round < max_steps:
        if brain.security_guard.emergency_stop_triggered:
            msg = "🛑 已觸發緊急停止開關 (Kill Switch)，所有操作已立即中止。"
            history.append({"role": "assistant", "content": msg})
            return {"ok": False, "reply": msg, "tool_steps": tool_steps, "model_used": model_used,
                    "routing_info": routing_info, "screenshot_b64": latest_shot}

        # 長任務執行中每 6 輪自動壓縮一次上下文，確保超過十幾步也能流暢跑完不爆窗
        if _round > 0 and _round % 6 == 0:
            try:
                if is_local_model(model_used or model_full_id):
                    await compact_history(history, make_llm_summarizer(brain, model_used or model_full_id),
                                          max_chars=18_000, keep_recent_chars=8_000)
                else:
                    await compact_history(history, make_llm_summarizer(brain, model_used or model_full_id))
            except Exception:
                pass

        _touch_activity()
        _llm_key = turn_state.get("model_used") or model_full_id or "auto"
        _llm_limit = _timing.limit_for("llm", [_llm_key], effective_stall_timeout)
        if stall_timeout_sec is None:   # 產生圖片／影片：模型等更久才算卡住
            _llm_limit = max(_llm_limit, MEDIA_STALL_SEC.get(_media_kind(turn_state), 0.0))
        _llm_t0 = time.monotonic()
        if _llm_limit != effective_stall_timeout:
            await _timer(_llm_limit, False, "模型回應")
        _inflight_holder: Dict[str, str] = {}
        try:
            from .model_router import INFLIGHT_MODEL as _INFLIGHT
            _INFLIGHT.set(_inflight_holder)
        except Exception:
            pass
        try:
            res = await _await_with_inactivity_timeout(
                brain.call_llm(
                    messages=_compose_llm_messages(history, ephemeral_turn_context),
                    model_full_id=model_full_id,
                    image_b64=current_img,
                    difficulty=task_plan.difficulty,
                    **_boosted(_plan_routing_kwargs(brain.call_llm, task_plan), task_plan, turn_state),
                    tools=([] if howto_ctx and _round == 0 else
                           _cap_tools(routed["specs"] if routed and use_routed else specs,
                                      [s.get("tool") for s in tool_steps] + cap_prefer)),
                    on_text=_on_stream_text,
                ),
                last_activity_fn=lambda: activity["ts"],
                timeout_sec=_llm_limit,
                cancel_check=lambda: bool(brain.security_guard.emergency_stop_triggered),
                on_idle=_on_llm_idle,
            )
            if isinstance(res, dict) and res.get("ok", True):
                _timing.record("llm", [res.get("model_used") or _llm_key], time.monotonic() - _llm_t0)
        except asyncio.TimeoutError:
            await batcher.flush()
            _stuck = _inflight_holder.get("model")
            if _stuck:   # 卡住的模型先冷卻 5 分鐘：重試改用下一個候選（多半是別家），不再等同一個卡住的
                try:
                    brain.model_router.report_node_failure(_stuck, cooldown_sec=300.0)
                except Exception:
                    pass
            if stall_retries_used < effective_max_retries:
                stall_retries_used += 1
                await _tracked_step_cb({
                    "step": step_no,
                    "tool": "stall_recovery",
                    "args": {},
                    "status": "STALL_RETRY",
                    "result_preview": f"⏳ 超過 {int(round(_llm_limit))} 秒沒有動靜，正在自動重試第 {stall_retries_used} 次以繼續完成任務…",
                    "timestamp": _now(),
                })
                continue
            unfinished_reason = f"模型回應卡住超過 {int(round(_llm_limit))} 秒且重試後仍無動靜"
            break
        except asyncio.CancelledError:
            if brain.security_guard.emergency_stop_triggered:
                msg = "🛑 已觸發緊急停止開關 (Kill Switch)，所有操作已立即中止。"
                history.append({"role": "assistant", "content": msg})
                return {"ok": False, "reply": msg, "tool_steps": tool_steps, "model_used": model_used,
                        "routing_info": routing_info, "screenshot_b64": latest_shot}
            raise

        await batcher.flush()
        _touch_activity()
        current_img = None
        model_used = res.get("model_used", model_used)
        turn_state["model_used"] = model_used  # 找其他 AI 幫忙時要排除目前這個模型
        if routed and res.get("model_used"):
            use_routed = is_local_model(res["model_used"])  # 實際由雲端模型回答 → 之後給完整清單
        if step_callback and model_used:
            await _tracked_step_cb({
                "type": "MODEL_ROUTED",
                "model_used": model_used,
                "is_local": is_local_model(model_used),
            })
        if team_aid is not None:
            try:
                _team.record_usage(session_id, res.get("usage"), res.get("model_used") or model_used, history)
                _tok = _team.token_alert(session_id)   # token 快用完：告訴使用者（附剩餘數）、隊友，組長評估提前交接
                if _tok:
                    await _say(_tok["user_text"])
                    ephemeral_turn_context = ((ephemeral_turn_context or "") + "\n" + _tok["self_note"]).strip()
            except Exception:
                pass
        routing_info = {
            "model_used": model_used, "routing_reason": res.get("routing_reason"),
            "task_type": res.get("task_type"), "failover_count": res.get("failover_count", 0),
            "routed_from": res.get("routed_from"),
        }
        if not res.get("ok"):
            err = brain.security_guard.sanitize_secrets(res.get("error", "未知錯誤"))
            err += _team_turn_end(session_id, "model_failed", err, user_message, brain)   # 429／額度用完：組長收回轉派；組長自己卡住就換人帶隊
            history.append({"role": "assistant", "content": err})
            return {"ok": False, "reply": err, "tool_steps": tool_steps, "model_used": model_used,
                    "routing_info": routing_info, "screenshot_b64": latest_shot}

        text = brain.security_guard.sanitize_secrets(res.get("content", ""))
        calls = guard.prepare(res.get("tool_calls") or [])
        if routed:  # 模型叫了清單外但確實存在的工具：之後也讓它看得到定義
            shown = {s["name"] for s in routed["specs"]}
            extra = {c["name"] for c in calls if c["name"] not in shown and c["name"] in guard.specs}
            if extra:
                routed["specs"] = [s for s in specs if s["name"] in shown | extra]

        if res.get("native_tools"):
            is_empty_fallback = False
            if not calls and not text.strip():
                if accumulated_reply:
                    # 上一輪因輸出長度截斷已有實質內容，續寫輪若無新增可見文字（例如耗盡推理配額或達上限），
                    # 直接收斂保留已產出的內容，絕不拼接「沒有產生回覆」警告或繼續無限續寫！
                    text = accumulated_reply
                    accumulated_reply = ""
                    is_empty_fallback = True
                elif not empty_retry_used:
                    empty_retry_used = True
                    history.append({"role": "user", "content": "（你剛才只有內部思考、沒有給出回覆。請直接用繁體中文給使用者最終回覆；"
                                                               "若還需要資料就呼叫工具。只有使用者本人能做的事，例如啟用 API、登入、核准，請直接告訴他怎麼做。）"})
                    _round += 1
                    continue
                else:
                    text = (_denied_explanation(tool_steps) or
                            "⚠️ 模型這一輪沒有產生回覆（可能是對話太長、上下文被截斷）。請再問一次，或在右上角改用 Gemini 等雲端模型。")
                    is_empty_fallback = True
            if not calls and not is_empty_fallback:
                # 挽救機制：部分原生 tools 模型（如 flash-lite）偶爾誤把 tool_call JSON 寫進純文字，
                # 先交給 ToolCallECC 檢查並自動執行，嚴禁把生肉 tool_call 輸出給使用者。
                ecc_fallback = ToolCallECC.inspect_and_correct(text)
                if ecc_fallback.get("is_tool_call"):
                    if ecc_fallback.get("ok"):
                        salvaged = guard.prepare([{
                            "id": f"salvage_{step_no + 1}",
                            "name": ecc_fallback["tool"],
                            "args": ecc_fallback["args"],
                            "ecc_corrections": ecc_fallback.get("corrections", []),
                        }])
                        calls = salvaged
                    else:
                        history.append({"role": "assistant", "content": text})
                        guidance = ecc_fallback.get("recovery_guidance") or ecc_fallback.get("error")
                        history.append({"role": "user", "content": f"[工具調用格式修正]:\n{guidance}\n\n請直接使用 function calling 呼叫工具，勿輸出純文字 JSON。"})
                        _round += 1
                        continue
            if not calls:
                if not is_empty_fallback:
                    if accumulated_reply and text:
                        text = accumulated_reply + text
                    elif accumulated_reply and not text:
                        text = accumulated_reply
                stop_reason = str(res.get("stop_reason") or "").lower()
                if (not is_empty_fallback and stop_reason in ("length", "max_tokens")
                        and text.strip() and length_continuations < 2):
                    length_continuations += 1
                    accumulated_reply = text
                    history.append({"role": "assistant", "content": text})
                    history.append({
                        "role": "user",
                        "content": (
                            "你的上一則回覆因輸出長度限制而被截斷。"
                            "請直接從最後一個字無縫接續補完剩餘內容（包含未寫完的表格列、連結或句子），"
                            "不要重複前面已經寫過的部分。"
                        ),
                    })
                    _round += 1
                    continue
                accumulated_reply = ""
                history.append({"role": "assistant", "content": text})
                _oc_report = await _outcome_report(brain, turn_state)
                if _oc_report:
                    history.append({"role": "user", "content": _oc_report})
                    _round += 1
                    continue
                _vn = _verify_nudge(turn_state) or _file_warning_nudge(turn_state) or _image_gap_nudge(turn_state)
                if _vn:
                    history.append({"role": "user", "content": _vn})
                    _round += 1
                    continue
                if promise_nudges < MAX_PROMISE_NUDGES and looks_like_pending_promise(text):
                    promise_nudges += 1
                    history.append({"role": "user", "content": promise_nudge(text)})
                    _round += 1
                    continue
                _ne = (_denied_honesty_nudge(turn_state, tool_steps)
                       or _no_evidence_nudge(turn_state, guard, tool_steps) or _give_up_nudge(turn_state, text, tool_steps)
                       or _invisible_browser_nudge(turn_state, text, tool_steps)
                       or _price_compare_nudge(turn_state, text, tool_steps, user_message)
                       or _unsourced_number_nudge(turn_state, text, user_message))
                if _ne:
                    history.append({"role": "user", "content": _ne})
                    _round += 1
                    continue
                text = await _verify_final(brain, user_message, text, turn_state, tool_steps, history,
                                           _tracked_step_cb, step_no, task_plan, model_used)
                text = _finalize_reply_notes(text, turn_state, tool_steps, session_id)
                try:  # 多代理協作：組長交出成品 → 程式自動交給另一位成員交叉審查；審查員交卷 → 自動送回組長
                    from . import team_review as _review
                    text = _review.after_turn(brain, session_id, user_message, tool_steps, text, model_used or "",
                                              time.time() - (time.monotonic() - turn_started))
                except Exception:
                    pass
                _team_turn_end(session_id, "ok")
                _remember_usage(brain, user_message, tool_steps, text, tainted=bool(prompt_check.get("injection_detected")),
                                task_plan=task_plan, model=model_used, started=turn_started)
                return {"ok": True, "reply": text, "tool_steps": tool_steps, "model_used": model_used,
                        "routing_info": routing_info,
                        "screenshot_b64": await _reply_shot(brain, turn_state, latest_shot)}
            history.append({
                "role": "assistant", "content": text or None,
                "tool_calls": [{"id": c["id"], "type": "function",
                                "function": {"name": c["name"], "arguments": json.dumps(c["args"], ensure_ascii=False)},
                                **({"extra_content": c["extra_content"]} if c.get("extra_content") else {})}
                               for c in calls],
            })
            _touch_activity()
            await _announce_known_slow(calls, turn_state, _tracked_step_cb, step_no)
            _names = [c["name"] for c in calls]
            _tool_limit = _timing.limit_for("tool", _names, effective_stall_timeout)
            await _timer(_tool_limit, bool(turn_state["long"]), "、".join(_names))
            _tool_t0 = time.monotonic()
            try:
                results = await _await_with_inactivity_timeout(
                    _run_tool_batch(brain, calls, _tracked_step_cb, tool_steps, step_no, task_plan, model_full_id,
                                    session_id=session_id, guard=guard, turn_state=turn_state),
                    last_activity_fn=lambda: activity["ts"],
                    timeout_sec=_tool_limit,
                    cancel_check=lambda: bool(brain.security_guard.emergency_stop_triggered),
                    on_idle=_on_tool_idle(calls),
                )
                _timing.record("tool", _names, time.monotonic() - _tool_t0)
            except asyncio.TimeoutError:
                _long.mark_slow([c["name"] for c in calls], effective_stall_timeout)
                timeout_msg = (f"⏳ 工具執行超過 {int(round(effective_stall_timeout))} 秒沒有動靜，已自動中止。"
                               "系統已記住這個工具可能會跑很久，下次不會再因為沒動靜而中止；"
                               f"若這本來就是長時間工作，請先呼叫 {_long.TOOL_NAME} 再重試。")
                for c in calls:
                    history.append({"role": "tool", "tool_call_id": c["id"], "name": c["name"], "content": timeout_msg})
                step_no += len(calls)
                if stall_retries_used < effective_max_retries:
                    stall_retries_used += 1
                    await _tracked_step_cb({
                        "step": step_no,
                        "tool": "stall_recovery",
                        "args": {},
                        "status": "STALL_RETRY",
                        "result_preview": f"⏳ 工具卡住超過 {int(round(effective_stall_timeout))} 秒無動靜，正在自動重試第 {stall_retries_used} 次…",
                        "timestamp": _now(),
                    })
                    _round += 1
                    continue
                unfinished_reason = f"工具執行卡住超過 {int(round(effective_stall_timeout))} 秒且重試後仍無動靜"
                break
            except asyncio.CancelledError:
                if brain.security_guard.emergency_stop_triggered:
                    msg = "🛑 已觸發緊急停止開關 (Kill Switch)，所有操作已立即中止。"
                    history.append({"role": "assistant", "content": msg})
                    return {"ok": False, "reply": msg, "tool_steps": tool_steps, "model_used": model_used,
                            "routing_info": routing_info, "screenshot_b64": latest_shot}
                raise

            step_no += len(calls)
            new_shot = None
            for c, (output, img) in zip(calls, results):
                history.append({"role": "tool", "tool_call_id": c["id"], "name": c["name"], "content": output})
                if img:
                    new_shot = img
            if new_shot:
                latest_shot = current_img = new_shot
                history.append({"role": "user", "content": "（上方工具回傳的畫面截圖如附圖，請據此決定下一步。）"})

            # 佇列中途吸收 (Claude Code 風格)：每完成一階段工具後，檢查使用者是否於執行中補充了新輸入
            if callable(drain_queued_input):
                try:
                    queued_items = [str(x).strip() for x in (drain_queued_input() or []) if str(x).strip()]
                except Exception:
                    queued_items = []
                if queued_items:
                    merged_q = "\n".join(f"- {q}" for q in queued_items)
                    history.append({
                        "role": "user",
                        "content": (
                            "【使用者於執行期間透過佇列補充的新指示】\n"
                            f"{merged_q}\n"
                            "請評估以上補充是否可與目前進度一併處理，並在最終回覆一併交代結果。"
                        ),
                    })
                    await _tracked_step_cb({
                        "step": step_no,
                        "tool": "queue_inject",
                        "args": {"count": len(queued_items)},
                        "status": "DONE",
                        "result_preview": f"已於階段間吸收 {len(queued_items)} 則佇列補充指示",
                        "timestamp": _now(),
                    })

            if _batch_made_progress(calls, results, seen_fingerprints):
                no_progress_streak = 0
                stall_retries_used = 0
                spin_nudge_used = False
            else:
                no_progress_streak += 1
                if no_progress_streak >= DEFAULT_NO_PROGRESS_ROUNDS:
                    if not spin_nudge_used:
                        spin_nudge_used = True
                        no_progress_streak = 0
                        history.append({
                            "role": "user",
                            "content": "（系統偵測到連續多輪沒有實質進展。請換一個做法再嘗試一次；若確定受限無法完成，請直接向使用者說明目前進度與卡點。）",
                        })
                    else:
                        unfinished_reason = "連續多輪沒有實質進展且換法重試後仍卡住"
                        break
            _round += 1
            continue

        # ---------------- 退回文字協議（模型不支援原生 tools）----------------
        history.append({"role": "assistant", "content": text})
        ecc = ToolCallECC.inspect_and_correct(text)
        if not ecc["is_tool_call"]:
            _oc_report = await _outcome_report(brain, turn_state)
            if _oc_report:
                history.append({"role": "user", "content": _oc_report})
                _round += 1
                continue
            _vn = _verify_nudge(turn_state) or _file_warning_nudge(turn_state) or _image_gap_nudge(turn_state)
            if _vn:
                history.append({"role": "user", "content": _vn})
                _round += 1
                continue
            if promise_nudges < MAX_PROMISE_NUDGES and looks_like_pending_promise(text):
                promise_nudges += 1
                history.append({"role": "user", "content": promise_nudge(text)})
                _round += 1
                continue
            _ne = (_no_evidence_nudge(turn_state, guard, tool_steps) or _give_up_nudge(turn_state, text, tool_steps)
                   or _invisible_browser_nudge(turn_state, text, tool_steps)
                   or _price_compare_nudge(turn_state, text, tool_steps, user_message)
                   or _unsourced_number_nudge(turn_state, text, user_message))
            if _ne:
                history.append({"role": "user", "content": _ne})
                _round += 1
                continue
            text = await _verify_final(brain, user_message, text, turn_state, tool_steps, history,
                                       _tracked_step_cb, step_no, task_plan, model_used)
            _remember_usage(brain, user_message, tool_steps, text, tainted=bool(prompt_check.get("injection_detected")),
                                task_plan=task_plan, model=model_used, started=turn_started)
            return {"ok": True, "reply": text, "tool_steps": tool_steps, "model_used": model_used,
                    "routing_info": routing_info,
                    "screenshot_b64": await _reply_shot(brain, turn_state, latest_shot)}
        step_no += 1
        if not ecc["ok"] and ecc.get("tool") in guard.specs and "缺少必填參數" in str(ecc.get("error") or ""):
            # 只是漏填參數：先讓工具防呆用上下文補（例如使用者訊息裡唯一的路徑），補得起來就照常執行
            _fixed, _notes, _err = guard.fix_args(ecc["tool"], ecc.get("args") or {})
            if not _err:
                ecc = dict(ecc, ok=True, args=_fixed, corrections=list(ecc.get("corrections") or []) + _notes)
        if not ecc["ok"]:
            info = {"step": step_no, "tool": ecc.get("tool") or "syntax_error", "args": {}, "status": "ECC_WARN",
                    "ecc_corrections": ecc.get("corrections", []),
                    "result_preview": f"⚠️ ECC 檢查發現錯誤：{ecc.get('error')}", "timestamp": _now()}
            tool_steps.append(info)
            await _tracked_step_cb(info)
            guidance = ecc.get("recovery_guidance") or ecc.get("error")
            history.append({"role": "user", "content": f"[ECC 工具調用檢查警報]:\n{guidance}\n\n請根據上方具體說明修復參數或語法後重新調用工具。"})
            no_progress_streak += 1
            if no_progress_streak >= DEFAULT_NO_PROGRESS_ROUNDS:
                unfinished_reason = "連續多輪工具呼叫格式錯誤且重試後仍無法執行"
                break
            _round += 1
            continue
        call, = guard.prepare([{"id": f"text_{step_no}", "name": ecc["tool"], "args": ecc["args"],
                                "ecc_corrections": ecc.get("corrections", [])}])
        _touch_activity()
        await _announce_known_slow([call], turn_state, _tracked_step_cb, step_no)
        _tool_limit = _timing.limit_for("tool", [call["name"]], effective_stall_timeout)
        await _timer(_tool_limit, bool(turn_state["long"]), call["name"])
        _tool_t0 = time.monotonic()
        try:
            (output, img), = await _await_with_inactivity_timeout(
                _run_tool_batch(brain, [call], _tracked_step_cb, tool_steps, step_no - 1, task_plan,
                                model_full_id, session_id=session_id, guard=guard, turn_state=turn_state),
                last_activity_fn=lambda: activity["ts"],
                timeout_sec=_tool_limit,
                cancel_check=lambda: bool(brain.security_guard.emergency_stop_triggered),
                on_idle=_on_tool_idle([call]),
            )
            _timing.record("tool", [call["name"]], time.monotonic() - _tool_t0)
        except asyncio.TimeoutError:
            _long.mark_slow([call["name"]], effective_stall_timeout)
            timeout_msg = (f"⏳ 工具 `{call['name']}` 執行超過 {int(round(effective_stall_timeout))} 秒沒有動靜，已自動中止。"
                           f"系統已記住它可能會跑很久，下次不會再中止；若本來就是長時間工作，請先呼叫 {_long.TOOL_NAME} 再重試。")
            history.append({"role": "user", "content": timeout_msg})
            if stall_retries_used < effective_max_retries:
                stall_retries_used += 1
                await _tracked_step_cb({
                    "step": step_no,
                    "tool": "stall_recovery",
                    "args": {},
                    "status": "STALL_RETRY",
                    "result_preview": f"⏳ 工具卡住超過 {int(round(effective_stall_timeout))} 秒無動靜，正在自動重試第 {stall_retries_used} 次…",
                    "timestamp": _now(),
                })
                _round += 1
                continue
            unfinished_reason = f"工具執行卡住超過 {int(round(effective_stall_timeout))} 秒且重試後仍無動靜"
            break
        except asyncio.CancelledError:
            if brain.security_guard.emergency_stop_triggered:
                msg = "🛑 已觸發緊急停止開關 (Kill Switch)，所有操作已立即中止。"
                history.append({"role": "assistant", "content": msg})
                return {"ok": False, "reply": msg, "tool_steps": tool_steps, "model_used": model_used,
                        "routing_info": routing_info, "screenshot_b64": latest_shot}
            raise

        if img:
            latest_shot = current_img = img
        history.append({"role": "user", "content": f"[工具 `{call['name']}` 執行結果]:\n{output}\n\n請根據此結果決定下一步工具呼叫，或直接給出最終回覆。"})
        if _batch_made_progress([call], [(output, img)], seen_fingerprints):
            no_progress_streak = 0
            stall_retries_used = 0
            spin_nudge_used = False
        else:
            no_progress_streak += 1
            if no_progress_streak >= DEFAULT_NO_PROGRESS_ROUNDS:
                if not spin_nudge_used:
                    spin_nudge_used = True
                    no_progress_streak = 0
                    history.append({
                        "role": "user",
                        "content": "（系統偵測到連續多輪沒有實質進展。請換一個做法再嘗試一次；若確定受限無法完成，請直接向使用者說明目前進度與卡點。）",
                    })
                else:
                    unfinished_reason = "連續多輪沒有實質進展且換法重試後仍卡住"
                    break
        _round += 1

    final = summarize_unfinished(tool_steps, max_steps, reason=unfinished_reason)
    final += _team_turn_end(session_id, "stuck", unfinished_reason or "沒做完就停了", user_message, brain)
    _record_outcome(brain, user_message, task_plan, tool_steps, False, model_used, turn_started,
                    unfinished_reason or "沒做完就停了", tainted=bool(prompt_check.get("injection_detected")))
    try:  # 步數用完還沒做完：把失敗的做法記成教訓，下次先查資料再做
        from . import app_learning as _learning_end
        _learning_end.record(user_message, tool_steps, False, brain.security_guard.sanitize_secrets)
    except Exception:
        pass
    history.append({"role": "assistant", "content": final})
    return {"ok": True, "reply": final, "tool_steps": tool_steps, "model_used": model_used,
            "routing_info": routing_info, "screenshot_b64": await _reply_shot(brain, turn_state, latest_shot)}


async def _fast_launch_app(brain, session_id, user_message, task_plan, step_callback, model_full_id):
    """「開啟 X」快速通道：查本機安裝 → launch_application（允許清單／同意卡片照常由 execute_tool 把關）。
    本機查不到符合的軟體時回傳 None，交回一般 LLM 流程處理。"""
    target = task_plan.launch_target
    tool_steps: List[Dict[str, Any]] = []
    find_call = {"id": "fast_launch_find", "name": "list_installed_software",
                 "args": {"query": target, "max_items": 5}}
    (found_out, _), = await _run_tool_batch(brain, [find_call], step_callback, tool_steps, 0, task_plan,
                                            model_full_id, session_id=session_id)
    try:
        matches = json.loads(found_out)
    except Exception:
        matches = []
    if not isinstance(matches, list) or not matches:
        return None

    app_name = str(matches[0].get("name") or target)
    launch_call = {"id": "fast_launch_open", "name": "launch_application",
                   "args": {"target": app_name,
                            "purpose": f"使用者要求「{user_message.strip()}」",
                            "plan": f"開啟本機安裝的「{app_name}」，開啟後不做其他操作"}}
    (launch_out, _), = await _run_tool_batch(brain, [launch_call], step_callback, tool_steps, 1, task_plan,
                                             model_full_id, session_id=session_id)
    try:
        res = json.loads(launch_out)
    except Exception:
        res = {"ok": False, "error": launch_out}
    if isinstance(res, dict) and res.get("ok"):
        reply = f"✅ 已開啟 **{res.get('launched') or app_name}**。"
    else:
        err = res.get("error") if isinstance(res, dict) else launch_out
        reply = f"❌ 沒有開啟「{app_name}」：{err or launch_out}"

    history = brain.conversations[session_id]
    history.append({"role": "user", "content": user_message})
    history.append({"role": "assistant", "content": reply})
    return {"ok": True, "reply": reply, "tool_steps": tool_steps, "model_used": "rule:app_launch",
            "routing_info": {"model_used": "rule:app_launch", "routing_reason": "🚀 開啟本機軟體快速通道（免模型推理）"},
            "screenshot_b64": None}


def _tool_failed(out: str) -> bool:
    """工具輸出代表失敗？（JSON 的 ok 為 false、被權限／免打擾擋下，或以 ❌ 開頭）——給步驟列顯示用。"""
    s = (out or "").lstrip()
    if s.startswith("❌"):
        return True
    if s.startswith("{"):
        try:
            d = json.loads(s)
        except Exception:
            return False
        return isinstance(d, dict) and (d.get("ok") is False or bool(d.get("blocked_by_permission"))
                                        or bool(d.get("deferred_by_dnd")))
    return False


async def _announce_known_slow(calls, turn_state: Dict[str, Any], step_cb, step_no: int) -> None:
    """其中有「以前跑過很久」的工具 → 開始前先告訴使用者這一步會比較久（只說一次）。"""
    from . import long_task as _long
    if turn_state.get("long") or turn_state.get("slow_noticed"):
        return
    slow = _long.any_slow(c["name"] for c in calls)
    if slow:
        turn_state["slow_noticed"] = True
        await step_cb({"step": step_no, "tool": "long_running", "args": {}, "status": "DONE", "timestamp": _now(),
                       "result_preview": _long.notice(f"「{slow}」以前跑過很久，這一步可能需要比較多時間")})


def _gate_snapshot():
    from .execution_engine import post_verifier
    return post_verifier.capture_snapshot(False)


def _gate_changed(before, after) -> bool:
    from .execution_engine import post_verifier
    return bool(post_verifier.verify(before, after).get("ui_changed"))


async def _run_tool_batch(brain, calls, step_callback, tool_steps, step_base, task_plan, model_full_id,
                          session_id: str = "", guard: Optional[ToolGuard] = None,
                          turn_state: Optional[Dict[str, Any]] = None):
    """相鄰的只讀工具並行；會改變狀態的工具依序執行。回傳與 calls 同順序的 [(output, img_b64)]。"""
    mcp = _mcp_manager(brain)
    for c in calls:   # 比價：模型給的商品名常漏掉商品種類（「主機」），從使用者原話補給工具，免得遊戲片、配件被當成同款
        if c.get("name") == "extract_products" and isinstance(c.get("args"), dict) and not c["args"].get("_category"):
            try:
                from .product_extract import category_from_message
                q = str(c["args"].get("query") or "")
                cat = category_from_message(str((turn_state or {}).get("user_message") or ""), q)
                if cat and cat not in q:
                    c["args"]["_category"] = f"{q} {cat}"
            except Exception:
                pass

    memory = _memory(brain)
    from .long_term_memory import READ_ONLY as _MEM_RO, TOOL_NAMES as _MEM_TOOLS
    from . import local_tools as _local
    from . import app_skills as _skills
    from . import smart_file_organizer as _files
    from . import session_workfiles as _workfiles
    from . import long_task as _long
    from . import schedule_tools as _sched_tools
    from . import self_features as _self_feat
    from . import computer_use as _cu
    from . import web_insights as _web
    from . import ghost_desktop_worker as _ghost
    from . import credential_tools as _cred
    from . import git_tools as _git
    from . import custom_tools as _custom
    from . import agent_team as _teamtools
    try:
        from .permissions import _TOOL_CATEGORY as _PERM_CATEGORY
    except Exception:
        _PERM_CATEGORY = {}
    # 有權限分類、但分派時不經過 brain.execute_tool 的工具（app_skills／幽靈桌面自己會檢查，不在此列）
    _PERMISSION_CHECKED_HERE = {
        n for n in (_local.TOOL_NAMES | _git.TOOL_NAMES | _custom.TOOL_NAMES) if n in _PERM_CATEGORY
    }
    team_agent_id =_teamtools.team.agent_for_session(session_id) if session_id else None
    in_team = team_agent_id is not None
    agent_display_name = (
        _teamtools.team.members[team_agent_id].name
        if (team_agent_id and team_agent_id in _teamtools.team.members)
        else "Syntra"
    )
    from . import app_live_watch as _watch
    from . import step_gate as _step_gate
    # 只在真的有桌面控制器時觀察（測試用的假 brain 不會去讀真的視窗）
    watching = getattr(brain, "enable_local_tools", True) and getattr(brain, "desktop", None) is not None

    def read_only(name: str) -> bool:
        if in_team and name in _teamtools.TOOL_NAMES:
            return name in _teamtools.READ_ONLY
        if mcp is not None and mcp.is_mcp_tool(name):
            return mcp.is_read_only(name)
        if name in _MEM_TOOLS:
            return name in _MEM_RO
        if name in _local.TOOL_NAMES:
            return name in _local.READ_ONLY
        if name in _files.TOOL_NAMES:
            return name in _files.READ_ONLY
        if name in _skills.TOOL_NAMES:
            return name in _skills.READ_ONLY
        if name in _sched_tools.TOOL_NAMES:
            return name in _sched_tools.READ_ONLY
        if name in _self_feat.TOOL_NAMES:
            return name in _self_feat.READ_ONLY
        if name in _cu.TOOL_NAMES:
            return name in _cu.READ_ONLY
        if name in _web.TOOL_NAMES:
            return True
        if name in _ghost.TOOL_NAMES:
            return name in _ghost.READ_ONLY
        if name in _cred.TOOL_NAMES:
            return name in _cred.READ_ONLY
        if name in _git.TOOL_NAMES:
            return name in _git.READ_ONLY
        if name in _custom.TOOL_NAMES:
            return name in _custom.READ_ONLY
        return name in READ_ONLY_TOOLS

    infos = []
    for i, c in enumerate(calls):
        info = {"step": step_base + i + 1, "tool": c["name"], "args": c["args"], "status": "RUNNING",
                "ecc_corrections": c.get("ecc_corrections", []), "timestamp": _now(),
                "parallel": len(calls) > 1 and read_only(c["name"])}
        tool_steps.append(info)
        infos.append(info)

    async def one(c, info):
        await _emit_step(step_callback, info)
        blocked = c.get("guard_error")
        # 應用程式授權（最高原則）：不管走哪條路（桌面、按鍵、團隊終端、技能工具）都先檢查
        if not blocked and c["name"] in (_APP_TOOLS | _COMMAND_TOOLS):
            app_check = getattr(brain, "check_app_access", None)
            if callable(app_check):
                try:
                    blocked = app_check(c["name"], c["args"])
                except Exception:
                    blocked = None
        # 不要打字打進使用者原本開著的檔案（例如開記事本時它其實叫出了使用者正在寫的 poem.txt 分頁）
        if not blocked and c["name"] in _TYPING_TOOLS and turn_state and turn_state.get("open_files"):
            try:
                blocked = await asyncio.to_thread(_user_doc_block, c["name"], brain, turn_state)
            except Exception:
                blocked = None
        # 使用者剛拒絕寫某個檔案：這一輪不准改用軟體／鍵盤／指令把它寫出來
        if not blocked and turn_state is not None:
            try:
                blocked = _write_denial.block_reason(turn_state, c["name"], c["args"])
            except Exception:
                blocked = None
        # 使用者這一輪剛拒絕了某個操作：不准把工作轉交給其他程式／其他 AI 代做（等於繞過使用者的決定）
        if not blocked and turn_state is not None and turn_state.get("denied_ops") and c["name"] in _DELEGATE_TOOLS:
            blocked = json.dumps({"ok": False, "blocked_by_security": True,
                                  "error": (f"這一輪你剛被拒絕的操作（{'、'.join(turn_state['denied_ops'][:3])}）"
                                            "不能改由其他程式或其他 AI 代做。請如實告訴使用者被擋在哪一步、需要批准什麼。")},
                                 ensure_ascii=False)
        # 團隊裡整檔覆寫既有文字檔 → 導去 team_edit_file（避免蓋掉隊友剛改的段落）
        if not blocked and in_team:
            blocked = _team_overwrite_redirect(c["name"], c.get("args") or {})
        # 有操作被拒後還要在看板／傳訊交接：由程式加註，隊友才不會把沒執行出來的資料當真（實測模型會在看板貼自己編的數字）
        if not blocked and turn_state is not None and turn_state.get("denied_ops") and c["name"] in _HANDOFF_TOOLS:
            key = "message"
            if isinstance(c.get("args"), dict) and str(c["args"].get(key) or "").strip():
                c["args"][key] = str(c["args"][key]).rstrip() + _handoff_denied_note(turn_state)
        # 「設定 → 權限與功能」的每次詢問／停用：這幾組工具直接分派給各自的模組，不經過 brain.execute_tool，
        # 所以要在這裡補上同一道把關（否則位置、git、自造工具等設成「每次詢問」也不會問）
        if not blocked and c["name"] in _PERMISSION_CHECKED_HERE:
            enforce = getattr(brain, "_enforce_tool_permission", None)
            if callable(enforce):
                try:
                    blocked = await enforce(c["name"], c["args"])
                except Exception:
                    blocked = None
        # 逐步確認：畫面上的下一步開始前，上一步要先確認達成；沒達成就請模型先回頭完成
        gate_action = bool(watching and c["name"] in (_DESKTOP_MUTATING_TOOLS | _BACKGROUND_FIRST_TOOLS))
        if not blocked and gate_action and turn_state is not None:
            try:
                blocked = await asyncio.to_thread(_step_gate.check_before, turn_state, c["name"], c["args"],
                                                  True, _gate_snapshot, _gate_changed)
            except Exception:
                blocked = None
        # 追蹤這一步碰到的檔案：先記下參數裡檔案的修改時間，做完再比對（判斷建立／修改還是只讀）
        files_started = time.time()
        files_before = _workfiles.mtimes(_workfiles.find_paths(c["args"])) if not blocked else {}
        # 原本沒開權限、剛被使用者打開的軟體：第一次用之前先學會它的介面，再實際操作
        learn_note = ""
        pending_app = None
        if watching and not blocked and c["name"] in _APP_TOOLS:
            pending_app = _pending_learning_target(brain, c["name"], c["args"])
            if pending_app and c["name"] != "launch_application":
                learn_note = await _learn_new_app(brain, *pending_app)
        # 用中學：要按某個按鈕前先記下該軟體的視窗狀態，按完比對變化寫回按鈕知識庫
        watch_target = watch_before = None
        if watching and not blocked and c["name"] in _watch.LEARN_TOOLS:
            try:
                watch_target = await _side_call(_watch.target_for, brain, c["name"], c["args"])
                if watch_target:
                    watch_before = await _side_call(_watch.capture_state, watch_target["pid"])
            except Exception:
                watch_target = None
        # 系統讀回用：動作前先記下目前視窗的基準（每個視窗一輪只記第一次）
        tracks_outcome = bool(watching and not blocked and turn_state is not None
                              and _acts_on_window(c["name"], c["args"], read_only(c["name"])))
        outcome_pre = 0
        if tracks_outcome:
            try:
                outcome_pre = await asyncio.to_thread(_outcome_remember, turn_state)
            except Exception:
                pass
        needs_desk = bool(watching and not blocked and c["name"] in _DESKTOP_MUTATING_TOOLS)
        bg_first = bool(watching and not blocked and c["name"] in _BACKGROUND_FIRST_TOOLS)
        _trace_event({"start": c["name"], "args": str(c.get("args"))[:300]})
        async with _desktop_turn(needs_desk, agent_display_name, info, step_callback, background_first=bg_first):
            if blocked:
                out, img = blocked, None
            elif c["name"] == "ask_other_ai":  # 自己做不到 → 找其他 AI（指定模型時先問使用者）
                from . import ai_collaboration as _collab
                out, img = await _collab.run(brain, c["args"], turn_state if turn_state is not None else {},
                                             model_full_id), None
            elif c["name"] == _long.TOOL_NAME:  # AI 先告訴系統：接下來是長時間任務
                if turn_state is not None and str(c["args"].get("kind") or "") in ("image", "video"):
                    turn_state["long_kind"] = str(c["args"]["kind"])
                out, img = _long.declare(turn_state if turn_state is not None else {},
                                         str(c["args"].get("reason") or ""), c["args"].get("expected_minutes")), None
            elif "__raw_arguments__" in c["args"]:
                out, img = (f"❌ 工具參數不是合法 JSON：{c['args']['__raw_arguments__'][:200]}，請修正後重新呼叫。", None)
            elif mcp is not None and mcp.is_mcp_tool(c["name"]):
                out, img = await _call_mcp_tool(brain, mcp, c)
            elif memory is not None and c["name"] in _MEM_TOOLS:
                out, img = memory.run_tool(c["name"], c["args"]), None
            elif c["name"] == "find_places" and _guessed_place(turn_state, c["args"]):
                # 這輪定位失敗，模型卻自己填了一個使用者沒講的地點（實測：從過去的經驗抄了「台北車站」）
                out, img = json.dumps({"ok": False, "location_unknown": True,
                                       "message": "這輪取得位置失敗，而且使用者沒有說在哪裡；「" + str(c["args"].get("near") or "")
                                                  + "」不是使用者這次講的地點，不能拿來猜。請直接問使用者現在在哪裡"
                                                  "（地標、車站、地址或區域），或請他開啟 Windows 定位。"}, ensure_ascii=False), None
            elif c["name"] in _local.TOOL_NAMES:
                out, img = await _local.run_tool(c["name"], c["args"], brain)
                if c["name"] == "get_current_location" and turn_state is not None and '"ok": false' in (out or ""):
                    turn_state["location_failed"] = True
            elif c["name"] in _files.TOOL_NAMES:
                out, img = await _files.run_tool(c["name"], c["args"], brain)
            elif c["name"] in _skills.TOOL_NAMES:
                out, img = await _skills.run_tool(c["name"], c["args"], brain)
            elif c["name"] in _sched_tools.TOOL_NAMES:
                out, img = await _sched_tools.run_tool(c["name"], c["args"],
                                                       user_message=(turn_state or {}).get("user_message", ""))
            elif c["name"] in _self_feat.TOOL_NAMES:
                out, img = await _self_feat.run_tool(c["name"], c["args"], brain,
                                                     (turn_state or {}).get("user_message", ""))
            elif c["name"] in _cu.TOOL_NAMES:
                out, img = await _cu.run_tool(c["name"], c["args"], brain)
            elif c["name"] in _web.TOOL_NAMES:
                out, img = await _web.run_tool(c["name"], c["args"], brain)
            elif c["name"] in _ghost.TOOL_NAMES:
                out, img = await _ghost.run_tool(c["name"], c["args"], brain)
            elif c["name"] in _cred.TOOL_NAMES:
                out, img = await _cred.run_tool(c["name"], c["args"], brain)
            elif c["name"] in _git.TOOL_NAMES:
                out, img = await _git.run_tool(c["name"], c["args"], brain)
            elif c["name"] in _custom.TOOL_NAMES:
                out, img = await _custom.run_tool(c["name"], c["args"], brain)
            elif in_team and c["name"] in _teamtools.TOOL_NAMES:
                coro = _teamtools.run_tool(c["name"], c["args"], brain, session_id)
                if c["name"] in ("wait_teammate", "wait_subagents"):
                    out, img = await _with_heartbeat(coro, info, step_callback, "⏳ 等隊友完成中…")
                else:
                    out, img = await coro
            elif in_team and c["name"] == "run_background_shell":
                # 團隊裡的代理：PowerShell 指令改在它自己的（或串線共用的）終端執行，使用者看得到
                cmd = str(c["args"].get("command", ""))
                cwd = str(c["args"].get("cwd") or "").strip()
                if cwd:
                    cmd = f"Set-Location -LiteralPath '{cwd.replace(chr(39), chr(39) * 2)}'; " + cmd
                out, img = await _teamtools.run_tool("terminal_run", {"command": cmd}, brain, session_id)
            else:
                try:
                    out, img = await brain.execute_tool(c["name"], c["args"], model_full_id=model_full_id)
                except Exception as e:
                    out, img = f"❌ 工具執行例外：{type(e).__name__}: {e}", None
        out = brain.security_guard.sanitize_secrets(out or "")
        if watching and not blocked and turn_state is not None:
            try:
                await asyncio.to_thread(_step_gate.note_after, turn_state, c["name"], c["args"], out,
                                        gate_action, read_only(c["name"]), _gate_snapshot)
            except Exception:
                pass
        if not blocked and not _tool_failed(out) and c["name"] not in _MEM_TOOLS:
            try:
                found = _workfiles.find_paths(c["args"], out)
                touched = _workfiles.classify(found, files_before, files_started)
                # 一次列出很多檔案又都沒改（例如掃描資料夾）只是清單，不算「正在處理」
                if not (len(touched) > 3 and all(t["action"] != "建立／修改" for t in touched)):
                    info["files"] = touched
                    _workfiles.record(session_id, touched, c["name"])
            except Exception:
                pass
        if watching and not blocked and not _tool_failed(out):
            if pending_app and c["name"] == "launch_application":
                learn_note = await _learn_new_app(brain, *pending_app, wait_for_window=True)
            out = await _after_action_watch(brain, c, out, watch_target, watch_before, task_plan)
        if learn_note:
            out = learn_note + "\n\n" + out
        alt = _alternative_hint(c["name"], out)
        if alt:
            fb = _builtin_fallback(c["name"], c.get("args") or {})
            if fb:   # 像同事看你卡住直接幫你查：改用內建的唯讀工具把結果拿回來
                try:
                    fb_out, _ = await _local.run_tool(fb[0], fb[1], brain)
                    out = (out + f"\n\n（系統已自動改用內建的 {fb[0]} 取得結果，請直接根據下面的內容繼續，"
                           f"不要再用這個 MCP 工具查這個路徑）\n" + str(fb_out))
                except Exception:
                    out = out + "\n\n" + alt
            else:
                out = out + "\n\n" + alt
        if not blocked and c["name"] in _write_denial.WRITE_TOOLS:
            try:
                _write_denial.note_result(turn_state, c["name"], c["args"], out,
                                          list(_workfiles.find_paths(c["args"])))
            except Exception:
                pass
        if guard is not None and not blocked:
            guard.record(c, out)
        limit = tool_output_limit(model_full_id)
        if len(out) > limit:
            out = out[:limit] + f"\n…（輸出太長，已截斷，只保留前 {limit} 字；需要更多請縮小查詢範圍）"
        out = _search_streak_hint(turn_state, c["name"], out)
        out = _price_page_hint(turn_state, c["name"], c.get("args") or {}, out,
                               str((turn_state or {}).get("user_message") or ""))
        out = _compare_search_hint(turn_state, c["name"], c.get("args") or {}, out,
                                   str((turn_state or {}).get("user_message") or ""))
        if c["name"] == "extract_products" and isinstance(turn_state, dict):
            turn_state.setdefault("px_out", []).append(str(out)[:20000])
        # 除錯用：實測時記下每個工具的參數與結果（只在設了 SYNTRA_TRACE_FILE 時）
        _trace_event({"tool": c["name"], "args": c.get("args"), "out": str(out)[:4000]})
        try:
            task_plan.advance_with_tool_call(c["name"], c["args"], out)
        except Exception:
            pass
        info["status"] = "DONE"
        info["failed"] = _tool_failed(out)
        if _DENIED_RE.search(out[:800]):
            info["denied"] = True
            if turn_state is not None:
                from .tool_labels import describe_tool_call as _dtc
                _d = _dtc(c["name"], c.get("args") or {})
                ops = turn_state.setdefault("denied_ops", [])
                label = f"{_d['action']}{_d['detail']}"[:80]
                if label not in ops:
                    ops.append(label)
            out = out + DENIED_GUIDANCE
        if watching and not blocked:  # 有真的桌面可以讀回時才要求確認
            _note_verification(turn_state, c["name"], c["args"], read_only(c["name"]), info["failed"], out)
        if tracks_outcome:
            turn_state["outcome_dirty"] = True
            _note_action_warning(turn_state, c["name"], out)
            try:   # 動作後如果換到新視窗（例如剛開的程式），把它現在的樣子當基準
                await asyncio.to_thread(_outcome_remember, turn_state, True, outcome_pre)
            except Exception:
                pass
        info["result_preview"] = out[:300]
        if turn_state is not None and isinstance(out, str) and not info["failed"]:
            # 這一輪工具真的讀到的內容：回覆前比對「回答裡的數字有沒有出處」
            ev = turn_state.setdefault("evidence", [])
            if sum(len(x) for x in ev) < MAX_EVIDENCE_CHARS:
                ev.append(out[:60_000])
                _a = c.get("args") or {}
                _lbl = str(_a.get("url") or _a.get("query") or _a.get("path") or _a.get("file_path") or "")
                try:  # web_fetch 會跟轉址：用最後落地的網址當來源
                    _j = json.loads(out) if out.lstrip().startswith("{") else {}
                    if isinstance(_j, dict) and str(_j.get("url") or "").startswith("http"):
                        _lbl = str(_j["url"])
                except Exception:
                    pass
                turn_state.setdefault("evidence_src", []).append({"tool": c["name"], "label": _lbl or c["name"]})
        info["active_plan_html"] = task_plan.to_html_card()
        await _emit_step(step_callback, info)
        return out, img

    results: List[Any] = [None] * len(calls)
    i = 0
    while i < len(calls):
        if read_only(calls[i]["name"]):
            j = i
            while j < len(calls) and read_only(calls[j]["name"]):
                j += 1
            outs = await asyncio.gather(*(one(calls[k], infos[k]) for k in range(i, j)))
            results[i:j] = outs
            i = j
        else:
            results[i] = await one(calls[i], infos[i])
            i += 1
    return results


# 會改變畫面、可能讓程式跳出更新視窗的動作：做完順便看一下有沒有更新彈窗
_POPUP_CHECK_TOOLS = {"launch_application", "ui_invoke", "ui_click", "click_screen", "type_text", "computer_key",
                      "type_in_app", "use_app_feature", "open_file_in_app", "write_text_file", "dispatch_ai_coding_prompt"}


def _pending_learning_target(brain, tool: str, args: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """這個工具要用的軟體是不是「剛開權限、還沒學過」的？是的話回傳 (key, 顯示名稱)。"""
    try:
        from . import app_auto_mapper, permissions
        pending = app_auto_mapper.pending_learning()
        if not pending:
            return None
        name_fn = getattr(brain, "_target_app_name", None)
        target = name_fn(tool, args) if callable(name_fn) else str(args.get("app") or args.get("target") or "")
        key = permissions.identify_app(target)[0] if target else ""
        if key in pending:
            return key, str(pending[key].get("name") or key)
    except Exception:
        return None
    return None


async def _learn_new_app(brain, key: str, name: str, wait_for_window: bool = False) -> str:
    """先學再做：探索這個軟體的選單與按鈕（只懸停讀提示、不點擊），學完才讓代理實際操作。"""
    from . import app_auto_mapper, app_skills
    res: Dict[str, Any] = {}
    tries = 16 if wait_for_window else 1
    for i in range(tries):  # 剛開的程式視窗要一點時間才出現
        res = await app_skills._run("learn_app_ui", {"app": name, "depth": "hover", "max_controls": 40}, brain)
        if res.get("ok") or "找不到已開啟" not in str(res.get("error", "")):
            break
        await asyncio.sleep(0.5)
    if not res.get("ok"):
        return (f"🧠 「{name}」是剛開啟權限的軟體，本來要先學習它的介面，但這次沒學成（{res.get('error', '未知原因')}）；"
                "下一次用到它時會再試。操作時請先用 app_howto 查做法，一步一步確認畫面。")
    app_auto_mapper.clear_pending_learning(key)
    btn = res.get("buttons") or {}
    cov = btn.get("coverage") or {}
    summary = str(res.get("summary") or res.get("note") or "")[:1200]
    learned = f"已學 {cov.get('learned')}/{cov.get('total')} 個按鈕。" if cov else ""
    if btn.get("note"):
        learned += "\n" + str(btn["note"])[:600]
    return (f"🧠 「{name}」是使用者剛開啟權限的軟體，已先學習它的介面再操作：{learned}\n{summary}\n"
            "請依照上面學到的選單與按鈕來操作；遇到沒學到的部分再用 learn_app_ui 或 app_howto 補。")


def _untrusted_sanitizer(brain) -> Callable[[str], str]:
    fn = getattr(brain.security_guard, "sanitize_untrusted_content", None)
    if not callable(fn):
        return lambda s: s
    return lambda s: fn(s, source_label="UpdatePopup")


SIDE_CALL_TIMEOUT = float(os.environ.get("SYNTRA_SIDE_CALL_TIMEOUT", "15"))


async def _side_call(fn, *args, timeout: Optional[float] = None):
    """附加功能（用中學、找更新彈窗）用：在背景執行緒跑，超過時間就放棄回傳 None。
    軟體「沒有回應」時，無障礙介面的讀取可能一直卡住；附加功能不能拖住使用者的任務。"""
    import threading
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def _done(ok: bool, val):
        if not fut.done():
            (fut.set_result if ok else fut.set_exception)(val)

    def _run():   # 用獨立的背景執行緒：卡住的那條不佔共用執行緒池，也不擋程式結束
        try:
            res = (True, fn(*args))
        except BaseException as e:  # noqa: BLE001
            res = (False, e)
        try:
            loop.call_soon_threadsafe(_done, *res)
        except RuntimeError:     # 事件迴圈已經結束：結果沒人要了
            pass

    threading.Thread(target=_run, daemon=True, name="syntra-side-call").start()
    try:
        return await asyncio.wait_for(fut, timeout=timeout or SIDE_CALL_TIMEOUT)
    except asyncio.TimeoutError:
        return None


async def _after_action_watch(brain, c, out: str, target, before, task_plan) -> str:
    """動作成功後：①按過的按鈕記下效果與用途 ②檢查有沒有跳出更新彈窗，有就附在工具結果後面告訴模型。"""
    from . import app_live_watch as _watch
    try:
        if target and before is not None:
            await asyncio.sleep(0.6)  # 等視窗反應
            after = await _side_call(_watch.capture_state, target["pid"])
            if after is not None:
                await _side_call(_watch.learn_from_action, target, before, after,
                                 str(getattr(task_plan, "user_prompt", "") or ""), c["name"])
    except Exception:
        pass
    if c["name"] not in _POPUP_CHECK_TOOLS:
        return out
    try:
        popups = await _side_call(_watch.scan_update_popups)
        if popups:
            _watch.record_popups(popups)
            out = out + "\n\n" + _watch.render_popup_notice(popups, _untrusted_sanitizer(brain))
    except Exception:
        pass
    return out


# ====================================================================== 長期記憶
def _memory(brain):
    """brain 可以帶自己的 long_term_memory（測試用，None 代表停用）；否則用全域的本機記憶檔。"""
    if hasattr(brain, "long_term_memory"):
        return brain.long_term_memory
    try:
        from .long_term_memory import get_memory
        return get_memory(sanitize=brain.security_guard.sanitize_secrets)
    except Exception:
        return None


# ====================================================================== MCP
def _mcp_manager(brain):
    """brain 可以帶自己的 mcp_manager（測試用）；否則用全域單例。"""
    if hasattr(brain, "mcp_manager"):
        return brain.mcp_manager
    try:
        from .mcp_client import mcp_manager
        return mcp_manager
    except Exception:
        return None


def mcp_needs_approval(mcp, name: str, execution_mode: str) -> bool:
    """與 shell 指令同一套規則：唯讀不問；Turbo 不問；Auto 只問破壞性；Default / 嚴格審查非唯讀都問。"""
    if mcp.is_read_only(name):
        return False
    mode = (execution_mode or "default").lower()
    if mode == "turbo":
        return False
    if mode == "auto":
        return mcp.is_destructive(name)
    return True


async def _call_mcp_tool(brain, mcp, c):
    sec = brain.security_guard
    if mcp_needs_approval(mcp, c["name"], getattr(sec, "execution_mode", "default")) and hasattr(sec, "request_user_approval"):
        preview = json.dumps(c["args"], ensure_ascii=False)[:300]
        ok, msg = await sec.request_user_approval(
            risk_level="HIGH_RISK",
            title=f"MCP 工具：{c['name']}",
            reason=f"這個 MCP 工具可能會修改檔案或外部資料。參數：{preview}",
            action_payload={"action": "mcp_tool", "tool": c["name"], "args": c["args"]},
        )
        if not ok:
            return f"🛑 使用者未批准此操作：{msg}", None
    try:
        return await mcp.call(c["name"], c["args"])
    except Exception as e:
        return f"❌ MCP 工具執行例外：{type(e).__name__}: {e}", None
