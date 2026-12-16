"""多代理團隊的強制交叉審查：由程式保證，不靠模型自己記得。

實測：只「提醒」組長找隊友檢查時，模型有時照做、有時不做，同一個規格錯誤（caesar 把 é 當英文字母位移）
一次被抓到、一次沒有——品質不穩。所以改成：

1. 組長（畫布團隊的組長，或開了子代理的主代理）這一輪交出成品 → 系統自動把「原始任務＋組長的回報」
   交給另一位成員審查（盡量挑和組長不同家的模型）；組長的回覆最後標註「已交給誰審查」。
2. 審查員這一輪結束 → 系統自動把審查結果送回組長（不靠審查員記得回傳）。
3. 不通過 → 組長修正；修正後再審一次。最多 MAX_ROUNDS 輪，結果一律在回覆最後標清楚：
   ✅ 審查通過，或 ⚠️ 哪裡還沒通過。

只在多代理協作時啟動（單一代理不多花模型呼叫）；「多代理協作」對話框排好的接力任務不套用（那邊有自己的交接）。
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional

REVIEW_REQ = "[審查請求]"
REVIEW_RES = "[審查結果]"
REVIEW_REDO = "[審查請求補驗證]"
MAX_ROUNDS = 2

# 會產出成品（改檔、寫文件、做表格、跑程式）的工具
DELIVERABLE_TOOLS = frozenset({
    "team_edit_file", "write_text_file", "edit_word_document", "office_write_section", "create_word_document",
    "create_excel_workbook", "create_powerpoint", "write_pdf", "type_in_app", "terminal_run", "run_background_shell",
})

_state: Dict[str, Dict[str, Any]] = {}       # 組長 agent_id -> {task, round, reviewer, verdict}
_reviewing: Dict[str, str] = {}              # 審查員 agent_id -> 組長 agent_id


def reset():
    _state.clear()
    _reviewing.clear()


def is_review_message(msg: str) -> bool:
    s = (msg or "").lstrip()
    return s.startswith(REVIEW_REQ) or s.startswith(REVIEW_RES)


def verdict_of(text: str) -> str:
    """審查員回覆的第一個有字的行：「審查通過」→ pass；其他（包含看不懂的）一律當不通過，寧可多修一次。"""
    for line in (text or "").splitlines():
        s = re.sub(r"[#*>`\s]", "", line)
        if not s:
            continue
        if "不通過" in s or "未通過" in s:
            return "fail"
        if "審查通過" in s or s in ("通過", "✅通過"):
            return "pass"
        return "fail"
    return "fail"


def _produced(team: Any, aid: str, tool_steps: List[Dict[str, Any]], since: float) -> bool:
    if any(s.get("tool") in DELIVERABLE_TOOLS and not s.get("denied") for s in tool_steps):
        return True
    # 組長只負責派工、成品是隊友／子代理做的：看共享編輯日誌
    group = set(team.peer_team(aid) or []) | set(team.children(aid)) | {aid}
    if hasattr(team, "acting_team"):
        group |= set(team.acting_team(aid))
    for e in list(getattr(team, "_edit_journal", []) or []):
        if e.get("agent_id") in group and float(e.get("epoch") or 0) >= since:
            return True
    return False


def _leader_context(team: Any, aid: str, since: float) -> Optional[str]:
    """這位代理是不是這次協作的組長：canvas＝畫布團隊組長；spawn＝這一輪（或剛才）開了子代理的主代理。"""
    if hasattr(team, "acting_team") and team.acting_team(aid):
        return "acting"            # 原組長卡住、由它暫代組長
    if not team.is_main(aid):
        return None
    try:
        from . import team_dispatch as _td
        if _td.run_for_agent(aid) is not None:
            return None
    except Exception:
        pass
    if team.peer_team(aid) and team.team_leader(aid) == aid:
        return "canvas"
    kids = [c for c in team.children(aid) if c in team.members and team.members[c].created >= since - 1800]
    return "spawn" if kids else None


_CODE_EXT = (".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".cs", ".go", ".rs", ".rb", ".php", ".cpp", ".c", ".h",
             ".kt", ".swift", ".ps1", ".sh", ".sql")
_SHELL_TOOLS = ("run_background_shell", "terminal_run")
# 只是把既有測試再跑一次：不算審查員自己的驗證
_ONLY_EXISTING_TESTS = re.compile(r"^\s*(?:&\s*)?(?:\S*python\S*\s+(?:-\S+\s+)*)?(?:-m\s+)?(?:pytest|unittest)\b[^;&|]*$"
                                  r"|^\s*\S*python\S*\s+\S*test_[\w.-]*\.py\s*$", re.I)


_CD_ONLY = re.compile(r"^(?:cd|chdir|pushd|set-location|sl)\b", re.I)


def _authors(team: Any, since: float) -> set:
    """這次任務實際改過檔案的成員：不能審查自己的成品。"""
    return {e.get("agent_id") for e in list(getattr(team, "_edit_journal", []) or [])
            if float(e.get("epoch") or 0) >= since - 1800 and e.get("agent_id")}


def _is_code_task(team: Any, aid: str, tool_steps: List[Dict[str, Any]], since: float) -> bool:
    paths = [str((s.get("args") or {}).get("path") or "") for s in tool_steps if s.get("tool") in DELIVERABLE_TOOLS]
    paths += [str(e.get("path") or "") for e in list(getattr(team, "_edit_journal", []) or [])
              if float(e.get("epoch") or 0) >= since - 1800]
    return any(p.lower().endswith(_CODE_EXT) for p in paths)


_VERIFY_NOISE = re.compile(r"^\s*(#.*|import\s.*|from\s+\S+\s+import\s.*|.*\b(pytest|unittest)\.main\(.*|"
                           r"sys\.exit\(.*|raise\s+SystemExit.*)?\s*$")


def _independent_check(tool_steps: List[Dict[str, Any]]) -> bool:
    """審查員有沒有自己動手驗證（自己寫輸入實際執行），而不是只把既有測試再跑一次。"""
    for s in tool_steps:
        if s.get("tool") == "team_verify_code" and not s.get("denied"):
            code = str((s.get("args") or {}).get("code") or "")
            if any(not _VERIFY_NOISE.match(ln) for ln in code.splitlines()):
                return True                     # 沙箱裡跑了自己寫的檢查（不只是 import 後呼叫 pytest.main）
            continue
        if s.get("tool") not in _SHELL_TOOLS or s.get("denied"):
            continue
        cmd = str((s.get("args") or {}).get("command") or "").strip()
        parts = [p.strip() for p in re.split(r"&&|\|\||;|\n", cmd) if p.strip()]
        parts = [p for p in parts if not _CD_ONLY.match(p)]          # cd／Set-Location 只是切資料夾
        if any(not _ONLY_EXISTING_TESTS.search(p) for p in parts):
            return True
    return False


def _unusable(team: Any, a: str) -> bool:
    """這位成員現在不適合當審查員：模型 429／卡住，或剛因為卡住被換下組長。"""
    m = team.members.get(a)
    if m is None:
        return True
    if getattr(m, "health", "") in getattr(team, "TROUBLE", ()) and time.time() - getattr(m, "health_ts", 0) < 600:
        return True
    return any(a in (e.get("failed") or []) for e in getattr(team, "_acting", {}).values())


def _spawn_host(team: Any, aid: str) -> Optional[str]:
    """誰可以替這位組長開審查員子代理：組長自己是主代理就是自己；臨時組長（本身是子代理或隊員）
    改由團隊裡的主代理開——主代理就算模型卡住，開子代理也不需要它的模型。"""
    if team.is_main(aid):
        return aid
    m = team.members.get(aid)
    pid = getattr(m, "parent_id", "") if m is not None else ""
    if pid and pid in team.members and team.is_main(pid):
        return pid
    try:
        peers = list(team.peer_team(aid))
    except Exception:
        peers = []
    return next((a for a in peers if a in team.members and team.is_main(a)), None)


def _pick_reviewer(brain: Any, team: Any, aid: str, kind: str, model_used: str, task_text: str,
                   prev: Optional[str], exclude: "tuple | list | set" = ()) -> "tuple[Optional[str], bool]":
    """回傳 (審查員, 審查請求是不是已經送出)。spawn 開新審查員時，請求就是它的任務，已經送出。
    卡住（429、沒回應）的成員不當審查員；隊友都不能用時，主代理改開一位新的審查員子代理。"""
    from . import team_roster as _roster
    lead_prov = _roster.provider_of(model_used or team.members[aid].model)
    if prev and prev in team.members and prev not in exclude and not _unusable(team, prev):
        return prev, False                              # 第二輪找同一位，它知道上次挑了什麼
    if kind in ("canvas", "acting"):
        mates = ([a for a in team.peer_team(aid) if a != aid] if kind == "canvas" else team.acting_team(aid))
        usable = [a for a in mates if a not in exclude and not _unusable(team, a)]
        if not usable:
            # 隊友都被排除（作者、429、卡住）：改開一位新的審查員子代理，避開卡住隊友用的廠商
            exclude = set(exclude) | set(mates)
            kind = "spawn"
        mates = usable
    if kind in ("canvas", "acting"):

        def score(a: str):
            m = team.members[a]
            busy = 0
            if team._status is not None:
                try:
                    busy = 1 if team._status(a)[0] == "RUNNING" else 0
                except Exception:
                    busy = 0
            same = 1 if (m.model and _roster.provider_of(m.model) == lead_prov) else 0
            return (busy, same)
        return min(mates, key=score), False
    # spawn：另外開一位審查員子代理，模型避開組長和作者們用的廠商
    host = _spawn_host(team, aid)
    if host is None:
        return None, False
    avoid = {lead_prov} | {_roster.provider_of(team.members[c].model) for c in set(team.children(aid)) | set(team.children(host))
                           if c in team.members and team.members[c].model} | {
        _roster.provider_of(team.members[c].model) for c in exclude if c in team.members and team.members[c].model}
    model, why = "", ""
    if _roster.global_is_auto(brain):
        try:
            pick = _roster.pick_model(brain, "reviewer", busy=team.busy_providers(aid), avoid_providers=avoid)
        except Exception:
            pick = None
        if pick:
            model, why = pick.get("full_id", ""), pick.get("reason", "")
    res = team.spawn(host, "審查員", task_text, role="reviewer", model=model, model_reason=why)
    return (res.get("agent_id"), True) if res.get("ok") else (None, False)


def _request_text(lead_name: str, task: str, report: str, rnd: int) -> str:
    return (
        f"{REVIEW_REQ}（第 {rnd} 輪，組長「{lead_name}」交來的成果）\n"
        "你是審查員：檢查下面這份成果是否「完全」符合原始任務，不是重做一遍。\n\n"
        f"【原始任務】\n{task.strip()[:4000]}\n\n"
        f"【組長的回報】\n{report.strip()[:4000]}\n\n"
        "審查方式：\n"
        "1. 讀實際的檔案／成品，不要只相信回報。\n"
        "2. 把任務裡的每一條規格、驗收條件列出來，逐條實際驗證（跑程式或測試、讀回文件）。"
        "要執行自己寫的檢查程式時用 team_verify_code：不需要批准，任務檔案會複製進隔離沙箱，直接 import 模組就能測。\n"
        "3. 一定要試邊界情況：非英文字元（中文、é 等）、空值、0、負數、極大值、重複值、格式與單位。\n"
        "4. 小問題可以直接用 team_edit_file 修好，並寫明改了什麼。\n\n"
        "回覆格式：**第一行只寫「審查通過」或「審查不通過」**；接著逐條寫「✅／❌ 項目：依據（怎麼驗證的）」。"
        "系統會把你的回覆自動交給組長，不必另外傳訊。"
    )


def after_turn(brain: Any, session_id: str, user_message: str, tool_steps: List[Dict[str, Any]],
               text: str, model_used: str = "", turn_started: Optional[float] = None) -> str:
    """每位代理一輪結束、回覆送出前呼叫。回傳（可能加了審查標註的）回覆。"""
    try:
        from .agent_team import team
    except Exception:
        return text
    aid = team.agent_for_session(session_id) if session_id else None
    if not aid or team._ask is None:
        return text
    msg = (user_message or "").lstrip()
    since = float(turn_started or time.time() - 3600)

    # 1) 審查員交卷 → 自動送回組長
    if aid in _reviewing and (REVIEW_REQ in msg[:400] or msg.startswith(REVIEW_REDO)):
        lead = _reviewing.get(aid)
        st = _state.get(lead)
        verdict = verdict_of(text)
        if (verdict == "pass" and st is not None and st.get("code") and not st.get("redo_asked")
                and not _independent_check(tool_steps)):
            st["redo_asked"] = True     # 程式碼審查只重跑既有測試就說通過：退回一次，要它自己設計邊界輸入實測
            team._ask(aid, f"{REVIEW_REDO}你剛才判定「審查通過」，但只重跑了既有測試，沒有自己動手驗證。"
                           "既有測試常常漏掉規格裡的邊界情況。請針對每一條規格自己設計輸入（含非英文字元、空值、0、負數、"
                           "極大值、重複值），用 team_verify_code（不需要批准，在隔離沙箱裡執行）實際跑，貼出「輸入 → 實際輸出 → 規格要求」，"
                           "再重新判定。第一行一樣只寫「審查通過」或「審查不通過」。")
            return text
        _reviewing.pop(aid, None)
        if st is not None:
            st["verdict"] = verdict
        name = team.members[aid].name if aid in team.members else aid
        head = "審查通過" if verdict == "pass" else "審查不通過"
        follow = ("請整合最終成果，向使用者做最後回報（說明已經過交叉審查）。" if verdict == "pass" else
                  "請逐條修正 ❌ 的項目（實際改檔並重新驗證），修完簡短回報修了什麼；"
                  "如果你確定某條審查意見不成立，說明理由與你的驗證方式。")
        team._ask(lead, f"{REVIEW_RES}（審查員「{name}」：{head}）\n{text.strip()[:6000]}\n\n{follow}")
        return text

    kind = _leader_context(team, aid, since)
    if kind is None:
        return text
    if msg.startswith("[來自 "):
        return text          # 這是隊友派給它的一小份工作，不是整個任務的成品；等它當組長交整份成果時再審
    st = _state.get(aid)
    lead_name = team.members[aid].name

    if msg.startswith(REVIEW_RES):
        if st is None:
            return text
        if st.get("verdict") == "pass":
            _state.pop(aid, None)
            return text + f"\n\n✅ 這份成果已經由「{st.get('reviewer_name', '隊友')}」交叉審查通過。"
        if st["round"] >= MAX_ROUNDS:
            _state.pop(aid, None)
            return text + f"\n\n⚠️ 已交叉審查 {MAX_ROUNDS} 輪，仍有審查員認為沒通過的項目（見上方審查意見），請你確認。"
        if not _produced(team, aid, tool_steps, since):
            _state.pop(aid, None)
            return text + "\n\n⚠️ 審查員認為有項目沒通過，組長沒有修改（理由見上方），請你確認。"
    else:
        if not _produced(team, aid, tool_steps, since):
            return text
        task = user_message or ""
        if kind == "acting":     # 暫代組長：審查要對照「整個原始任務」，不是交接說明
            e = next((e for e in getattr(team, "_acting", {}).values() if e.get("to") == aid), None)
            if e and e.get("task"):
                task = e["task"]
        st = _state[aid] = {"task": task, "round": 0, "reviewer": None}

    req = _request_text(lead_name, st["task"], text, st["round"] + 1)
    st["req"], st["kind"], st["model"] = req, kind, model_used
    st.setdefault("since", since)
    st["code"] = st.get("code") or _is_code_task(team, aid, tool_steps, since)
    excl = set(st.get("bad", ())) | (_authors(team, st["since"]) - {aid})   # 寫的人不審自己的東西
    reviewer, sent = _pick_reviewer(brain, team, aid, kind, model_used, req, st.get("reviewer"), excl)
    if not reviewer:
        _state.pop(aid, None)
        return text + "\n\n⚠️ 找不到可以交叉審查的隊友，這份成果沒有經過審查。"
    st["round"] += 1
    st["reviewer"] = reviewer
    st["reviewer_name"] = team.members[reviewer].name if reviewer in team.members else reviewer
    st["verdict"] = ""
    _reviewing[reviewer] = aid
    if not sent and not team._ask(reviewer, req):
        _reviewing.pop(reviewer, None)
        _state.pop(aid, None)
        return text + "\n\n⚠️ 交叉審查送不出去，這份成果沒有經過審查。"
    return text + (f"\n\n🔎 已交給「{st['reviewer_name']}」交叉審查（第 {st['round']} 輪），"
                   "審查完會自動回報結果；在那之前請先不要把這份當成最終版。")


def on_member_failed(brain: Any, session_id: str) -> None:
    """審查員自己的模型壞了（429／沒回應）：換一位審查員；沒人可換就告訴組長這份沒審查到，不讓組長一直等。"""
    try:
        from .agent_team import team
    except Exception:
        return
    aid = team.agent_for_session(session_id) if session_id else None
    if not aid or aid not in _reviewing:
        return
    lead = _reviewing.pop(aid)
    st = _state.get(lead)
    if st is None or lead not in team.members:
        return
    st.setdefault("bad", []).append(aid)
    st["reviewer"] = None
    bad_name = team.members[aid].name if aid in team.members else aid
    reviewer, sent = None, False
    try:
        reviewer, sent = _pick_reviewer(brain, team, lead, st.get("kind") or "canvas", st.get("model") or "",
                                        st.get("req") or "", None, st["bad"])
    except Exception:
        reviewer = None
    if reviewer:
        st["reviewer"] = reviewer
        st["reviewer_name"] = team.members[reviewer].name if reviewer in team.members else reviewer
        _reviewing[reviewer] = lead
        if sent or team._ask(reviewer, st.get("req") or ""):
            return
        _reviewing.pop(reviewer, None)
    _state.pop(lead, None)
    team._ask(lead, f"{REVIEW_RES}（審查員「{bad_name}」的模型無法使用，也找不到其他審查員）\n"
                    "這份成果沒有經過交叉審查。請你自己再逐條驗證一次（實際跑測試、讀回成品），"
                    "向使用者回報時清楚說明「未經交叉審查」。")

