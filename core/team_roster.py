"""多代理「團隊」名冊：依角色替子代理挑模型，盡量分散到不同廠商。

目的：使用者多開代理，要嘛更快、要嘛做得更好。
- 更快：同時工作的成員分到不同廠商，各家的速率限制／免費額度各算各的，不會全部擠在同一家排隊。
- 更好：審查員一定挑「和作者不同家」的模型，避免同一類模型犯同樣的錯卻互相看不出來。

不寫死任何廠商或模型名稱：只從使用者已設定、可用的模型裡，依模型路由器的評分（難度分工＋專長）挑選。
使用者自己指定了模型（不是智慧自動路由）時，這裡不介入，子代理照使用者的設定。

分派結果是「軟性偏好」：那個模型排第一，失敗時照常換下一個候選（不會因為綁定某一家就卡死）。
"""
from __future__ import annotations

import contextvars
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional

# 角色 → (路由器的任務類型, 難度等級 1~4, 顯示名稱, 給成員的角色說明)
ROLES: Dict[str, tuple] = {
    "coder": ("coding", 2, "💻 工程師", "你負責寫程式：照規格實作，寫完自己實際執行驗證（跑測試或範例）。"),
    "writer": ("writing", 2, "✍️ 撰稿", "你負責寫文件內容：照大綱與字數要求寫，用詞一致、用繁體中文（台灣用語）。"),
    "researcher": ("agent", 2, "🔎 研究員", "你負責查資料：用工具實際查證，每個重點附出處，查不到就直說。"),
    "analyst": ("reasoning", 3, "📊 分析師", "你負責分析與計算：數字一律用工具（例如 Python）實算，不要心算。"),
    "reviewer": ("reasoning", 3, "🧐 審查員", "你負責審查別人的成果，不是重做一遍。"),
    "general": ("general", 2, "🧩 成員", ""),
}
ROLE_ALIASES = {
    "engineer": "coder", "developer": "coder", "programmer": "coder", "工程師": "coder", "程式": "coder",
    "author": "writer", "撰稿": "writer", "文案": "writer", "寫作": "writer",
    "research": "researcher", "研究": "researcher", "查資料": "researcher",
    "analysis": "analyst", "分析": "analyst",
    "review": "reviewer", "qa": "reviewer", "tester": "reviewer", "審查": "reviewer", "檢查": "reviewer",
}
_AUTO_IDS = ("", "auto", "auto_router", "default")

# 這一輪（這個 asyncio task）團隊分派給這位成員的模型；call_llm 在智慧路由時把它排第一
SOFT_PREFERRED: contextvars.ContextVar[str] = contextvars.ContextVar("syntra_team_soft_model", default="")


def normalize_role(role: Any) -> str:
    r = str(role or "").strip().lower()
    r = ROLE_ALIASES.get(r, r)
    return r if r in ROLES else "general"


def role_label(role: str) -> str:
    return ROLES.get(normalize_role(role), ROLES["general"])[2]


def role_brief(role: str) -> str:
    return ROLES.get(normalize_role(role), ROLES["general"])[3]


def provider_of(full_id: str) -> str:
    return str(full_id or "").partition(":")[0]


def global_is_auto(brain: Any) -> bool:
    """使用者的全域模型是不是智慧自動路由（是才由團隊分派模型；指定了模型就尊重使用者）。"""
    try:
        sel = brain.settings_manager.get_raw().get("selected_model", "auto_router")
    except Exception:
        return True
    return str(sel or "") in _AUTO_IDS


def pick_model(brain: Any, role: str, *, busy: Optional[Counter] = None,
               avoid_providers: Iterable[str] = (), top_k: int = 6) -> Optional[Dict[str, Any]]:
    """替一位成員挑模型。

    busy：其他正在同時工作的成員已經用了哪些廠商（次數）→ 工作成員優先挑還沒人用的廠商（更快）。
    avoid_providers：審查員要避開的廠商（作者用的）→ 有別家可選就一定換一家（更好）。
    只在實力排名前 top_k 的候選裡分散，不會為了換廠商挑到太弱的模型。"""
    router = getattr(brain, "model_router", None)
    if router is None:
        return None
    role = normalize_role(role)
    task_type, level, _label, _brief = ROLES[role]
    try:
        from .model_router import difficulty_from_level
        cands = router.resolve_candidates(task_type=task_type, difficulty=difficulty_from_level(level),
                                          level=level, max_candidates=0)
    except Exception:
        return None
    cands = [c for c in cands if (c.get("item") or {}).get("has_key")] or cands
    # 本機模型（Ollama 等）沒開就別分派：實測分給沒開的本機模型，每次呼叫都白試一次才換別家，組長推選也被它誤導
    cands = [c for c in cands
             if not _is_local(router, c.get("item") or {}) or _local_up((c.get("item") or {}).get("base_url", ""))] or cands
    if not cands:
        return None
    busy = busy or Counter()
    avoid = {p for p in avoid_providers if p}

    def prov(c) -> str:
        return str((c.get("item") or {}).get("provider_id") or provider_of((c.get("item") or {}).get("full_id", "")))

    if role == "reviewer":
        others = [c for c in cands if prov(c) not in avoid]
        chosen = (others or cands)[0]          # 審查員要實力最好的那一個（作者那家以外）
        why =("和作者不同家，交叉審查" if others and avoid else "只有這一家可用，無法換廠商審查")
    else:
        pool = cands[:max(1, top_k)]

        def key(t):
            idx, c = t
            vec = c.get("capability_vector")
            slow = 0 if (vec is None or float(getattr(vec, "fast", 0.5)) >= 0.5) else 1
            return (busy[prov(c)], slow, idx)

        chosen = min(enumerate(pool), key=key)[1]
        why = "分散到還沒人用的廠商，同時進行不互相排隊" if busy[prov(chosen)] == 0 and busy else "這個角色實力最適合"
    item = chosen.get("item") or {}
    return {"full_id": item.get("full_id", ""), "provider": prov(chosen),
            "display": item.get("display_name") or item.get("full_id", ""), "reason": why}


_LOCAL_UP: Dict[str, tuple] = {}


def _is_local(router: Any, item: Dict[str, Any]) -> bool:
    try:
        return bool(router.is_local_item(item))
    except Exception:
        return False


def _local_up(base_url: str) -> bool:
    """本機模型服務有沒有開著（任何 HTTP 回應都算開著；連不上才算沒開）。結果快取 60 秒。"""
    import time
    url = (base_url or "").rstrip("/")
    if not url:
        return False
    hit = _LOCAL_UP.get(url)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    up = False
    try:
        import httpx
        httpx.get(url + "/models", timeout=1.5)
        up = True
    except Exception:
        up = False
    _LOCAL_UP[url] = (time.time(), up)
    return up


def assigned_busy(members: Iterable[Any], exclude: str = "") -> Counter:
    """同時工作中的成員各用了哪些廠商。"""
    c: Counter = Counter()
    for m in members:
        if getattr(m, "agent_id", "") == exclude:
            continue
        mid = getattr(m, "model", "") or ""
        if mid and getattr(m, "active", True):
            c[provider_of(mid)] += 1
    return c


def summarize(members: List[Any]) -> str:
    """給主代理看的團隊名冊（誰、什麼角色、用哪家）。"""
    rows = []
    for m in members:
        if getattr(m, "role", ""):
            rows.append(f"- {m.name}（{role_label(m.role)}）：{getattr(m, 'model', '') or '跟隨全域'}")
    return "\n".join(rows)
