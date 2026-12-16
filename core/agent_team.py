# -*- coding: utf-8 -*-
"""
代理團隊：多個主代理，每個主代理可以開任意多個子代理；代理之間可以串線協作。

- 結構：主代理（parent=None）→ 子代理（parent=主代理）。
- 串線（TerminalManager 的 link）：共用同一個 PowerShell 終端，而且可以互傳訊息。
  主代理與自己的子代理之間本來就可以互傳訊息；終端則要拖線串起來才共用。
- 用量：每個代理記錄「這一輪送出多少 token（＝上下文占用）」與累計輸入／輸出 token。
- 給模型用的協作工具（TOOL_SPECS / run_tool）：terminal_run、spawn_subagent、wait_subagents、
  send_to_agent、list_team。
- 介面無關：桌面版用 set_host() 提供「建立代理 / 送訊息給代理 / 讀狀態」的實作。
"""
from __future__ import annotations

import asyncio
import json
import ctypes
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from .agent_terminal import TerminalManager, terminal_manager
from . import runtime_paths as _rp

MAX_SPAWN_PER_TURN = 8       # 單一輪最多開幾個子代理（防止模型失控狂開）
CLAIM_TTL_SEC = 2 * 3600     # 區塊認領多久沒更新就失效（代理忘了放掉也不會永遠卡住）

_CLOSERS = set(")]};,")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _region_ranges(lines: List[str], region: str) -> List[Tuple[int, int]]:
    """把認領的區塊名稱（檔案裡實際出現的函式／類別／標題名稱，可用逗號、頓號隔開好幾個）
    換成目前內容裡的行範圍（0 起算、含頭尾）。不分程式語言：
    - Markdown 標題：到下一個同級或更上層的標題前；
    - 其他：從那一行到下一個縮排相同或更淺的行前（結尾只有 } ) ] 的那一行算進來）。
    名稱在檔案裡找不到（只是文字描述）就不算範圍，不會擋任何修改。"""
    out: List[Tuple[int, int]] = []
    for piece in (p.strip() for p in str(region or "").replace("，", ",").replace("、", ",").replace(";", ",").split(",")):
        if len(piece) < 2:
            continue
        hits = [i for i, ln in enumerate(lines) if piece in ln]
        if not hits:
            continue
        i = min(hits, key=lambda k: (_indent(lines[k]), k))   # 定義／標題通常縮排最淺
        head = lines[i].lstrip(" \t")
        end = len(lines) - 1
        level = len(head) - len(head.lstrip("#"))
        if 1 <= level <= 6 and head[level:level + 1] in (" ", "\t"):
            for j in range(i + 1, len(lines)):
                h = lines[j].lstrip(" \t")
                lv = len(h) - len(h.lstrip("#"))
                if 1 <= lv <= level and h[lv:lv + 1] in (" ", "\t"):
                    end = j - 1
                    break
        else:
            base = _indent(lines[i])
            for j in range(i + 1, len(lines)):
                s = lines[j].strip()
                if not s or _indent(lines[j]) > base:
                    continue
                if _indent(lines[j]) == base and set(s) <= _CLOSERS:
                    end = j
                else:
                    end = j - 1
                break
        while end > i and not lines[end].strip():
            end -= 1
        out.append((i, end))
    return out
WAIT_LIMIT_SECONDS = 900


# ---------------------------------------------------------------- 上下文長度
_CTX_BY_NAME = [
    ("gemini", 1_048_576), ("claude", 200_000), ("gpt-4.1", 1_000_000), ("gpt-4o", 128_000), ("gpt-5", 400_000),
    ("o3", 200_000), ("o4", 200_000), ("deepseek", 128_000), ("qwen", 32_768), ("llama", 128_000),
    ("mistral", 32_768), ("gemma3", 8_192), ("gpt-oss", 16_384),
]
_ollama_ctx_cache: Dict[str, Tuple[float, int]] = {}


def _ollama_runtime_ctx(model: str) -> Optional[int]:
    hit = _ollama_ctx_cache.get(model)
    if hit and time.time() - hit[0] < 120:
        return hit[1]
    try:
        import httpx
        from core import runtime_paths as _rp
        data = httpx.get(f"{_rp.ollama_base_url()}/api/ps", timeout=1.5).json()
        for m in data.get("models", []):
            if m.get("name") == model or m.get("model") == model:
                n = int(m.get("context_length") or 0)
                if n:
                    _ollama_ctx_cache[model] = (time.time(), n)
                    return n
    except Exception:
        pass
    return None


def context_limit(model_full_id: str) -> int:
    full = model_full_id or ""
    provider, _, name = full.partition(":")
    if not name:
        provider, name = "", full
    if "ollama" in provider.lower():
        n = _ollama_runtime_ctx(name)
        if n:
            return n
    model = name.lower()  # 只比對模型名稱（「ollama」本身含有 llama，不能拿來比）
    for key, n in _CTX_BY_NAME:
        if key in model:
            return n
    return 32_768


def estimate_tokens(messages: List[Dict[str, Any]]) -> int:
    """沒有官方用量時的估算：中文約 1 字 1 token、英數約 4 字 1 token。"""
    total = 0
    for m in messages or []:
        c = m.get("content")
        text = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False) if c else ""
        if m.get("tool_calls"):
            text += json.dumps(m["tool_calls"], ensure_ascii=False)
        cjk = sum(1 for ch in text if ord(ch) > 0x2E80)
        total += cjk + (len(text) - cjk) // 4 + 4
    return total


# ---------------------------------------------------------------- 資料
@dataclass
class Usage:
    context_tokens: int = 0        # 最近一次呼叫送出的 token（上下文占用）
    context_limit: int = 0
    input_total: int = 0
    output_total: int = 0
    calls: int = 0
    estimated: bool = False
    model: str = ""

    @property
    def ratio(self) -> float:
        return min(1.0, self.context_tokens / self.context_limit) if self.context_limit else 0.0

    def as_dict(self) -> Dict[str, Any]:
        return {"context_tokens": self.context_tokens, "context_limit": self.context_limit, "ratio": self.ratio,
                "input_total": self.input_total, "output_total": self.output_total, "calls": self.calls,
                "estimated": self.estimated, "model": self.model}


@dataclass
class Member:
    agent_id: str
    name: str
    parent_id: Optional[str] = None
    session_id: str = ""
    created: float = field(default_factory=time.time)
    usage: Usage = field(default_factory=Usage)
    inbox: List[Dict[str, Any]] = field(default_factory=list)
    role: str = ""                 # 團隊角色（coder／writer／researcher／analyst／reviewer），見 team_roster
    model: str = ""                # 團隊分派的模型（軟性偏好：排第一，失敗照常換下一個）
    acceptance: str = ""           # 主代理給的驗收條件（審查員會拿到同一份）
    progress: List[Tuple[float, str]] = field(default_factory=list)   # 最近做的步驟（時間, 說明），讓組長看得到做到哪
    health: str = ""               # ""／working／ok／stuck（卡住暫停）／rate_limited（模型額度或 429）／model_failed
    health_detail: str = ""
    health_ts: float = 0.0
    token_warned: float = 0.0      # 已經提醒過的 token 用量級距（0.8／0.95），避免一直重複
    token_note: str = ""           # 最近一次「token 快用完」的說明（隊友每一輪都看得到）
    token_ts: float = 0.0


def fmt_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


TOOL_KINDS = {
    "note": ("📝", "便利貼"),
    "image": ("🖼", "圖片"),
    "link": ("🔗", "連結"),
    "computer": ("🖥", "讀取電腦"),
}


@dataclass
class ToolNode:
    """畫布上的工具節點：連到哪些代理，那些代理每一輪都會看到它的內容。"""
    node_id: str
    kind: str                      # note | image | link | computer
    title: str = ""
    content: str = ""              # 便利貼文字 / 連結網址 / 圖片或資料夾路徑
    extracted: str = ""            # 圖片 OCR 出來的文字（背景計算）

    def as_dict(self) -> Dict[str, Any]:
        return {"node_id": self.node_id, "kind": self.kind, "title": self.title, "content": self.content,
                "extracted": self.extracted}

    def context_text(self) -> str:
        icon, label = TOOL_KINDS.get(self.kind, ("•", self.kind))
        title = f"「{self.title}」" if self.title else ""
        if self.kind == "note":
            return f"{icon} 便利貼{title}：\n{self.content[:4000]}"
        if self.kind == "link":
            return f"{icon} 連結{title}：{self.content}（需要內容時用 web_fetch 讀取）"
        if self.kind == "image":
            txt = f"\n圖片中的文字：{self.extracted[:3000]}" if self.extracted else ""
            return f"{icon} 圖片{title}：{self.content}{txt}"
        if self.kind == "computer":
            if self.content:
                return (f"{icon} 讀取電腦{title}：使用者允許你查閱資料夾 {self.content}"
                        f"（用 search_local_files 指定 folder、read_local_file 讀檔）")
            return f"{icon} 讀取電腦{title}：需要知道使用者畫面上有什麼時，可用 ocr_screen 讀取目前螢幕文字"
        return f"{icon} {label}{title}：{self.content}"


class AgentTeam:
    def __init__(self, terminals: TerminalManager = terminal_manager):
        self.terminals = terminals
        self.members: Dict[str, Member] = {}
        self.tools: Dict[str, ToolNode] = {}
        self.tool_links: set = set()   # {(tool_id, agent_id)}
        self._by_session: Dict[str, str] = {}
        self._lock = threading.RLock()
        self._listeners: List[Callable[[str, Dict[str, Any]], None]] = []
        self._spawned_in_turn: Dict[str, int] = {}
        # Antigravity 風格多代理共享看板 + 單檔互斥鎖 + 區塊認領 + 編輯日誌（讓多代理安全共修同一份檔案）
        self._board: List[Dict[str, Any]] = []
        self._claims: Dict[str, Dict[str, Any]] = {}          # "norm_path::region" -> {agent_id, name, path, region, note, ts}
        self._edit_journal: List[Dict[str, Any]] = []         # [{agent_id, name, path, lines, summary, ts}]
        self._file_locks: Dict[str, threading.RLock] = {}     # norm_path -> RLock
        # 由介面提供
        self._create: Optional[Callable[[Optional[str], str], Optional[str]]] = None
        self._ask: Optional[Callable[[str, str], bool]] = None
        self._status: Optional[Callable[[str], Tuple[str, str]]] = None
        self._resolver: Optional[Callable[[str], Optional[str]]] = None
        # 畫布團隊組長：使用者指定 > ⭐ 主控 > 接到使用者任務的代理 > 依模型實力推選 > 最早建立
        self._designated: set = set()               # 使用者右鍵指定的組長
        self._leader_pref: Optional[str] = None     # 介面上的 ⭐ 主控
        self._receivers: Dict[str, float] = {}      # 最近直接接到使用者任務的代理 -> 時間
        self._elected: Dict[frozenset, str] = {}    # 依實力推選出的組長（每個團隊組成一個）

    # ------------------------------------------------ 介面掛勾
    def set_host(self, create: Callable[[Optional[str], str], Optional[str]], ask: Callable[[str, str], bool],
                 status: Callable[[str], Tuple[str, str]]):
        """create(parent_id, name) -> agent_id；ask(agent_id, text) -> 有沒有送出；status(agent_id) -> (狀態, 最後回覆)。
        三個都會從背景執行緒呼叫，實作要自己轉回 UI 執行緒。"""
        self._create, self._ask, self._status = create, ask, status

    def on_event(self, fn: Callable[[str, Dict[str, Any]], None]):
        self._listeners.append(fn)

    def _emit(self, kind: str, **data):
        for fn in list(self._listeners):
            try:
                fn(kind, data)
            except Exception:
                pass

    # ------------------------------------------------ 成員
    def add(self, agent_id: str, name: str, session_id: str = "", parent_id: Optional[str] = None) -> Member:
        with self._lock:
            m = self.members.get(agent_id)
            if m is None:
                m = self.members[agent_id] = Member(agent_id, name, parent_id, session_id)
            else:
                m.name, m.parent_id = name, parent_id
                if session_id:
                    m.session_id = session_id
            if m.session_id:
                self._by_session[m.session_id] = agent_id
        self.terminals.register(agent_id)
        self._emit("changed")
        return m

    def set_session(self, agent_id: str, session_id: str):
        with self._lock:
            m = self.members.get(agent_id)
            if m:
                if m.session_id:
                    self._by_session.pop(m.session_id, None)
                m.session_id = session_id
                self._by_session[session_id] = agent_id

    def rename(self, agent_id: str, name: str):
        with self._lock:
            if agent_id in self.members:
                self.members[agent_id].name = name
        self._emit("changed")

    def set_parent(self, agent_id: str, parent_id: Optional[str]) -> bool:
        """把代理掛到某個主代理底下（parent_id=None 代表變回主代理）。只能掛在主代理底下，自己有子代理的不能被掛。"""
        with self._lock:
            m = self.members.get(agent_id)
            if m is None or agent_id == parent_id:
                return False
            if parent_id is not None:
                p = self.members.get(parent_id)
                if p is None or p.parent_id is not None or self.children(agent_id):
                    return False
            m.parent_id = parent_id
        self._emit("changed")
        return True

    def remove(self, agent_id: str) -> List[str]:
        """移除代理；它的子代理改掛到它的上層（主代理被關時子代理升為主代理）。回傳受影響的子代理。"""
        with self._lock:
            self.tool_links = {p for p in self.tool_links if p[1] != agent_id}
            m = self.members.pop(agent_id, None)
            if m is None:
                return []
            self._by_session.pop(m.session_id, None)
            orphans = [c.agent_id for c in self.members.values() if c.parent_id == agent_id]
            for cid in orphans:
                self.members[cid].parent_id = m.parent_id
        self.terminals.remove_agent(agent_id)
        self._emit("changed")
        return orphans

    def set_session_resolver(self, fn: Callable[[str], Optional[str]]):
        """代理換了新對話（session_id 改變）時，用這個找回是哪個代理。"""
        self._resolver = fn

    def agent_for_session(self, session_id: str) -> Optional[str]:
        aid = self._by_session.get(session_id)
        if aid is None and self._resolver is not None and session_id:
            try:
                aid = self._resolver(session_id)
            except Exception:
                aid = None
            if aid in self.members:
                self.set_session(aid, session_id)
            else:
                aid = None
        return aid

    def children(self, agent_id: str) -> List[str]:
        return [m.agent_id for m in self.members.values() if m.parent_id == agent_id]

    def roots(self) -> List[str]:
        return [m.agent_id for m in self.members.values() if m.parent_id is None]

    def is_main(self, agent_id: str) -> bool:
        m = self.members.get(agent_id)
        return bool(m and m.parent_id is None)

    def can_talk(self, a: str, b: str) -> bool:
        ma, mb = self.members.get(a), self.members.get(b)
        if not ma or not mb or a == b:
            return False
        same_parent_siblings = bool(ma.parent_id is not None and ma.parent_id == mb.parent_id)
        return ma.parent_id == b or mb.parent_id == a or same_parent_siblings or self.terminals.is_linked(a, b)

    def contacts(self, agent_id: str) -> List[str]:
        return [x for x in self.members if self.can_talk(agent_id, x)]

    # ------------------------------------------------ 工具節點
    def add_tool(self, node: ToolNode) -> ToolNode:
        with self._lock:
            self.tools[node.node_id] = node
        self._emit("changed")
        return node

    def remove_tool(self, node_id: str):
        with self._lock:
            self.tools.pop(node_id, None)
            self.tool_links = {p for p in self.tool_links if p[0] != node_id}
        self._emit("changed")

    def link_tool(self, node_id: str, agent_id: str) -> bool:
        with self._lock:
            if node_id not in self.tools or (node_id, agent_id) in self.tool_links:
                return False
            self.tool_links.add((node_id, agent_id))
        self._emit("changed")
        return True

    def unlink_tool(self, node_id: str, agent_id: str):
        with self._lock:
            self.tool_links.discard((node_id, agent_id))
        self._emit("changed")

    def tools_of(self, agent_id: str) -> List[ToolNode]:
        return [self.tools[t] for t, a in sorted(self.tool_links) if a == agent_id and t in self.tools]

    def context_for(self, agent_id: str) -> str:
        """連到這個代理的工具節點內容（＋畫布團隊的分工說明），加進它每一輪的提示。"""
        brief = self.team_brief(agent_id) + self.token_brief(agent_id)
        items = [t.context_text() for t in self.tools_of(agent_id)]
        if not items:
            return brief
        return brief + "[使用者在畫布上連給你的工具與資料：]\n" + "\n\n".join(items) + "\n"

    # ------------------------------------------------ 畫布團隊：使用者把主代理拖線串起來＝一個團隊
    RECEIVER_TTL = 1800.0
    DUP_SEND_WINDOW = 900.0

    def peer_team(self, agent_id: str) -> List[str]:
        """和這個主代理串在一起的主代理（含自己，依建立順序）；不到 2 位就不算團隊。"""
        if not self.is_main(agent_id):
            return []
        grp = [a for a in self.terminals.group_of(agent_id) if self.is_main(a)]
        return grp if len(grp) >= 2 else []

    def set_leader_preference(self, agent_id: Optional[str]):
        """⭐ 主控（介面設定）。"""
        self._leader_pref = agent_id or None

    def designate_leader(self, agent_id: str) -> bool:
        """使用者指定這個代理當它所在團隊的組長（同團隊原本指定的取消）。"""
        grp = self.peer_team(agent_id)
        if not grp:
            return False
        self._designated -= set(grp)
        self._designated.add(agent_id)
        self._emit("changed")
        return True

    def clear_designated_leader(self, agent_id: str):
        self._designated -= set(self.peer_team(agent_id) or [agent_id])
        self._emit("changed")

    def note_task_from_user(self, agent_id: str):
        """使用者直接對這個代理下任務（不是隊友傳的訊息）：沒有指定組長、也沒有主控在團隊裡時，它就當這件事的組長。"""
        if self.peer_team(agent_id):
            self._receivers[agent_id] = time.time()
        self.clear_acting(agent_id)

    def elect_leader(self, agent_ids: List[str], ranker: Callable[[str], float]) -> Optional[str]:
        """依模型實力推選組長（ranker 回傳該代理所用模型的實力分數）。"""
        grp = [a for a in agent_ids if a in self.members]
        if len(grp) < 2:
            return None
        scores = {}
        for a in grp:
            try:
                scores[a] = float(ranker(a))
            except Exception:
                scores[a] = 0.0
        best = max(grp, key=lambda a: (scores[a], -grp.index(a)))
        self._elected[frozenset(grp)] = best
        return best

    def _base_leader_info(self, agent_id: str) -> Tuple[Optional[str], str]:
        """(組長, 怎麼決定的)。"""
        grp = self.peer_team(agent_id)
        if not grp:
            return None, ""
        hit = [a for a in grp if a in self._designated]
        if hit:
            return hit[0], "使用者指定"
        if self._leader_pref in grp:
            return self._leader_pref, "⭐ 主控"
        now = time.time()
        recent = [(t, a) for a, t in self._receivers.items() if a in grp and now - t < self.RECEIVER_TTL]
        if recent:
            return max(recent)[1], "接到使用者任務的代理"
        el = self._elected.get(frozenset(grp))
        if el in grp:
            return el, "依模型實力推選"
        return grp[0], "最早建立的代理"

    def team_leader_info(self, agent_id: str) -> Tuple[Optional[str], str]:   # noqa: F811 — 套上臨時組長
        lead, how = self._base_leader_info(agent_id)
        sub = self._acting_for(lead)
        if sub and sub in self.peer_team(agent_id):
            return sub, f"臨時代理組長（原組長「{self.members[lead].name}」卡住）"
        return lead, how

    def team_leader(self, agent_id: str) -> Optional[str]:
        return self.team_leader_info(agent_id)[0]

    def _acting_for(self, leader: Optional[str]) -> Optional[str]:
        """原組長卡住後由誰暫代（可能連續換人，最多追 4 層）。"""
        acting = getattr(self, "_acting", {})
        cur, seen = leader, set()
        while cur in acting and cur not in seen and len(seen) < 4:
            seen.add(cur)
            e = acting[cur]
            if time.time() - e["ts"] > self.RECEIVER_TTL or e["to"] not in self.members:
                break
            cur = e["to"]
        return cur if cur != leader else None

    def team_brief(self, agent_id: str) -> str:
        """畫布團隊的角色與分工規則（每一輪都附上，讓串在一起的代理像一個團隊做事）。"""
        grp = self.peer_team(agent_id)
        if not grp:
            return ""
        try:  # 「多代理協作」對話框已經替每個人排好任務時，照那邊的規則，不重複
            from . import team_dispatch as _td
            if _td.run_for_agent(agent_id) is not None:
                return ""
        except Exception:
            pass
        from . import team_roster as _roster
        lead, how = self.team_leader_info(agent_id)

        def who(a: str) -> str:
            m = self.members[a]
            tag = f"，{_roster.role_label(m.role)}" if m.role else ""
            return f"{m.name}（agent_id={a}{tag}）"

        mates = [a for a in grp if a != agent_id]
        head = (f"[畫布團隊] 使用者把你和 {'、'.join(who(a) for a in mates)} 串成一個團隊，大家共用終端、共用看板、可互傳訊息。"
                f"組長：{who(lead)}（{how}）。團隊的目的是比一個人做「更快」或「更好」。\n")
        if agent_id == lead:
            return head + (
                "你是組長。收到任務（使用者的話或連給團隊的便利貼）時：\n"
                "1. 先讀懂真正要做什麼、要交出什麼（例如「開 VS Code 建 .py 寫 hello world」就是要在 VS Code 裡做出這個檔案，不是去網路上查）。\n"
                "2. 判斷怎麼分工才會更快或更好：能同時做的分給隊友，自己也領一份；很小的事就自己做，但完成後請一位隊友交叉檢查。\n"
                "3. 用 send_to_agent 派工：每份寫清楚要做什麼、交出什麼、驗收條件（逐條、可實際檢查）。\n"
                "4. 用 wait_subagents(agent_ids=[隊友的 agent_id]) 等隊友做完並收回他們的回報。時間到會先回來附上每人做到哪："
                "有新步驟就繼續等（模型思考久是正常的）；有人卡住（429、額度用完、卡住暫停）或很久都沒新步驟，"
                "用 take_over_work 把半成品收回，轉給有空的隊友或自己接著做。\n"
                "5. 最後你整合、親自驗證成品，逐條向使用者回報。你交出成品後，系統會自動請隊友交叉審查；"
                "收到 [審查結果] 不通過時，逐條修正並重新驗證（隊友負責的檔案請他改，或改之前先跟他說）。\n"
                "派工後不要自己重做隊友的那份；同一份派工只送一次，之後用 wait_subagents 等結果。\n")
        return head + (
            f"你是隊員。連給團隊的便利貼是全隊共同的任務，由組長「{self.members[lead].name}」分工："
            "還沒收到組長派工前不要自己把整件事做掉（避免重工或互相搶同一個視窗／檔案）；"
            "可以先讀懂任務、準備需要的資料。\n"
            "收到 [來自 組長 的訊息] 派工時：只做派給你的那份，做完自己逐條檢查驗收條件，在回覆裡逐條說明結果（組長會收到你的回覆，不必另外傳訊）。\n"
            "收到 [審查請求] 時：你是審查員，照請求裡的方式實際驗證，第一行只寫「審查通過」或「審查不通過」。\n")

    def start_team_task(self, node_id: str,
                        picker: Optional[Callable[[str, str, "Counter"], Optional[str]]] = None,
                        ranker: Optional[Callable[[str], float]] = None) -> Dict[str, Any]:
        """把便利貼交給連著它的畫布團隊：決定組長、（智慧路由時）替成員分散廠商、把任務交給組長開始分工。
        picker(agent_id, role, busy) -> 要分派的模型 full_id 或 None（介面提供；使用者指定了模型就回 None）。
        ranker(agent_id) -> 該代理模型的實力分數（沒有指定組長、主控也不在團隊時，用來推選組長）。"""
        from collections import Counter
        from .team_roster import provider_of
        node = self.tools.get(node_id)
        if node is None or node.kind != "note" or not (node.content or "").strip():
            return {"ok": False, "error": "只有寫了內容的便利貼可以交給團隊"}
        linked = [a for t, a in sorted(self.tool_links) if t == node_id and a in self.members]
        for a in linked:          # 新任務：上一件事的臨時組長不再沿用
            self.clear_acting(a)
        if not linked:
            return {"ok": False, "error": "這張便利貼還沒連到任何代理"}
        if self._ask is None:
            return {"ok": False, "error": "目前環境不支援代理協作"}
        grp: List[str] = []
        for a in linked:
            for x in (self.peer_team(a) or [a]):
                if x not in grp:
                    grp.append(x)
        assigned: Dict[str, str] = {}
        if picker is not None and len(grp) > 1:
            busy: Counter = Counter()
            for a in grp:
                try:
                    mid = picker(a, "general", busy)
                except Exception:
                    mid = None
                if mid:
                    self.members[a].model = mid
                    assigned[a] = mid
                    busy[provider_of(mid)] += 1
        lead, how = (self.team_leader_info(grp[0]) if len(grp) > 1 else (grp[0], ""))
        # 便利貼沒有「接到任務的人」：沒有使用者指定、主控也不在團隊時，依模型實力推選
        if len(grp) > 1 and how in ("最早建立的代理", "接到使用者任務的代理", "依模型實力推選") and ranker is not None:
            lead = self.elect_leader(grp, ranker) or lead
            how = "依模型實力推選"
        if lead not in grp:
            lead = grp[0]
        title = f"「{node.title}」" if node.title else ""
        if len(grp) > 1:
            mates = "、".join(f"{self.members[a].name}（agent_id={a}）" for a in grp if a != lead)
            text = (f"[使用者把便利貼{title}的任務交給你們團隊，你是組長（{how}）；隊友：{mates}]\n"
                    f"任務內容：\n{node.content.strip()[:4000]}\n\n"
                    "請照團隊分工規則：先讀懂要交出什麼、分工並派給隊友（含驗收條件）、收回成果、交叉檢查，最後整合驗證並逐條回報。")
        else:
            text = f"[使用者把便利貼{title}的任務交給你]\n{node.content.strip()[:4000]}"
        ok = self._ask(lead, text)
        self._emit("changed")
        return {"ok": bool(ok), "leader": lead, "how": how, "team": grp, "models": assigned}

    # ------------------------------------------------ 用量
    def record_usage(self, session_id: str, usage: Optional[Dict[str, int]], model_full_id: str,
                     sent_messages: Optional[List[Dict[str, Any]]] = None):
        aid = self.agent_for_session(session_id)
        if aid is None:
            return
        with self._lock:
            m = self.members.get(aid)
            if m is None:
                return
            u = m.usage
            prompt = int((usage or {}).get("prompt") or 0)
            completion = int((usage or {}).get("completion") or 0)
            u.estimated = not prompt
            if not prompt:
                prompt = estimate_tokens(sent_messages or [])
            u.context_tokens = prompt
            u.input_total += prompt
            u.output_total += completion
            u.calls += 1
            u.model = model_full_id or u.model
            u.context_limit = context_limit(u.model)
        self._emit("usage", agent_id=aid, usage=m.usage.as_dict())

    def usage_of(self, agent_id: str) -> Optional[Usage]:
        m = self.members.get(agent_id)
        return m.usage if m else None

    # ------------------------------------------------ Antigravity 風格共享協作看板與同檔鎖定共編
    def _resolve_collab_path(self, raw_path: str) -> Path:
        expanded = _rp.expand_path(raw_path)
        p = Path(expanded)
        if not p.is_absolute():
            base = Path(self.terminals.default_cwd) if getattr(self.terminals, "default_cwd", None) else _rp.runtime_base_dir()
            p = base / p
        return p.resolve()

    def _get_file_lock(self, resolved_path: Path) -> threading.RLock:
        key = str(resolved_path).lower()
        with self._lock:
            lk = self._file_locks.get(key)
            if lk is None:
                lk = self._file_locks[key] = threading.RLock()
            return lk

    def board_post(
        self,
        agent_id: str,
        message: str,
        files: Optional[List[str]] = None,
        region: str = "",
        release: bool = False,
    ) -> Dict[str, Any]:
        """在團隊共享看板發佈進度／分工／區塊認領，讓所有隊友即時同步，避免重工或另開副本檔。
        別人已經認領的區塊不會被搶走（回報衝突）；release=True 放掉自己在這些檔案上認領的區塊。"""
        with self._lock:
            name = self.members[agent_id].name if agent_id in self.members else agent_id
            ts = time.strftime("%H:%M:%S")
            norm_files = [str(f).strip() for f in (files or []) if str(f).strip()]
            entry = {
                "agent_id": agent_id,
                "name": name,
                "message": (message or "").strip()[:1500],
                "files": norm_files,
                "region": (region or "").strip()[:120],
                "ts": ts,
            }
            self._board.append(entry)
            self._board = self._board[-80:]

            conflicts: List[Dict[str, Any]] = []
            reg_key = entry["region"] or "shared"
            for f in norm_files:
                try:
                    rp = self._resolve_collab_path(f)
                    claim_k = f"{str(rp).lower()}::{reg_key.lower()}"
                    if release:
                        mine = [k for k, c in self._claims.items()
                                if c.get("agent_id") == agent_id and c.get("path", "").lower() == str(rp).lower()
                                and (not entry["region"] or k == claim_k)]
                        for k in mine:
                            self._claims.pop(k, None)
                        continue
                    prev = self._claims.get(claim_k)
                    if (prev and prev.get("agent_id") != agent_id and reg_key != "shared"
                            and time.time() - float(prev.get("t") or 0) < CLAIM_TTL_SEC):
                        # 別人已經認領：不搶，回報衝突讓兩邊協調
                        conflicts.append({"file": str(rp), "region": reg_key, "held_by": prev.get("name")})
                        continue
                    self._claims[claim_k] = {
                        "agent_id": agent_id,
                        "name": name,
                        "path": str(rp),
                        "region": reg_key,
                        "note": entry["message"][:160],
                        "ts": ts,
                        "t": time.time(),
                    }
                except Exception:
                    continue
        self._emit("board_updated", entry=entry)
        return {"ok": True, "posted": entry, "claim_conflicts": conflicts}

    def board_read(self, limit: int = 20) -> Dict[str, Any]:
        lim = max(1, min(int(limit or 20), 60))
        with self._lock:
            return {
                "ok": True,
                "posts": list(self._board[-lim:]),
                "claims": list(self._claims.values())[-30:],
                "recent_edits": list(self._edit_journal[-lim:]),
            }

    def board_context_text(self, limit: int = 12) -> str:
        snap = self.board_read(limit=limit)
        parts: List[str] = []
        if snap["claims"]:
            lines = ["[目前多代理檔案／區塊分工認領]"]
            for c in snap["claims"][-10:]:
                lines.append(f"- {c['name']} 負責 `{c['path']}`（區塊：{c['region']}）— {c['note']}")
            parts.append("\n".join(lines))
        if snap["recent_edits"]:
            lines = ["[最近同檔修改紀錄（請勿另開新檔，改檔前先重讀最新版）]"]
            for e in snap["recent_edits"][-8:]:
                lines.append(f"- [{e['ts']}] {e['name']} 修改 `{e['path']}` ({e['lines']})：{e['summary']}")
            parts.append("\n".join(lines))
        if snap["posts"]:
            lines = ["[共享看板最新訊息]"]
            for p in snap["posts"][-6:]:
                lines.append(f"- [{p['ts']}] {p['name']}：{p['message'][:200]}")
            parts.append("\n".join(lines))
        return "\n".join(parts)

    def _region_owner_conflict(self, agent_id: str, path: str, content: str, target: str,
                               old_line_cnt: int, replace_all: bool) -> Optional[Dict[str, Any]]:
        """要改的行和「別的代理認領、仍有效」的區塊重疊 → 回傳那筆認領；沒衝突回傳 None。
        自己也認領了、且自己的區塊比較小又完整包住這次修改（例如別人認領整個類別、我認領其中一個方法）時放行。"""
        low = path.lower()
        now = time.time()
        with self._lock:
            claims = [dict(c) for c in self._claims.values()
                      if c.get("path", "").lower() == low and now - float(c.get("t") or 0) < CLAIM_TTL_SEC
                      and c.get("region") not in ("shared", "assigned")]
        others = [c for c in claims if c.get("agent_id") != agent_id]
        if not others:
            return None
        lines = content.split("\n")
        edits: List[Tuple[int, int]] = []
        pos = 0
        while True:
            idx = content.find(target, pos)
            if idx < 0:
                break
            s = content.count("\n", 0, idx)
            edits.append((s, s + old_line_cnt - 1))
            if not replace_all:
                break
            pos = idx + len(target)
        mine = [r for c in claims if c.get("agent_id") == agent_id for r in _region_ranges(lines, c["region"])]
        for c in others:
            for (rs, re_) in _region_ranges(lines, c["region"]):
                for (es, ee) in edits:
                    if es > re_ or ee < rs:
                        continue
                    if any(ms <= es and ee <= me and (me - ms) < (re_ - rs) for ms, me in mine):
                        continue
                    return {"name": c.get("name", "隊友"), "region": c["region"], "lines": f"L{rs + 1}-L{re_ + 1}"}
        return None

    def edit_file_in_place(
        self,
        agent_id: str,
        path: str,
        target: str,
        replacement: str,
        *,
        replace_all: bool = False,
        summary: str = "",
        security_guard: Any = None,
    ) -> Dict[str, Any]:
        """
        多代理原子化原地共編（對標 Antigravity edit_file + 單檔互斥鎖）：
        - 直接修改既有目標檔案的指定區塊，絕不整檔覆寫、絕不另開副本檔。
        - 鎖內即時讀取磁碟最新版；若隊友剛改過同一區塊導致 target 不符，明確回傳衝突與最新紀錄供重讀合併。
        """
        if not path or not str(path).strip():
            return {"ok": False, "error": "必須提供目標檔案 path。"}
        if not target:
            return {"ok": False, "error": "target 不可為空；請提供要替換的既有原文片段（含足夠前後文確保唯一）。"}

        rp = self._resolve_collab_path(path)
        low_path = str(rp).lower()
        if any(low_path.startswith(pfx) for pfx in _rp.system_protected_prefixes(include_program_data=True)):
            return {"ok": False, "error": "安全攔截：不允許修改作業系統或程式安裝目錄檔案。"}
        if security_guard is not None and hasattr(security_guard, "is_sensitive_path"):
            sens, s_why = security_guard.is_sensitive_path(str(rp))
            if sens:
                return {"ok": False, "error": f"❌ [資安防護] 拒絕修改敏感設定檔：{s_why}"}
        if not rp.is_file():
            return {
                "ok": False,
                "error": f"找不到既有檔案：{rp}。team_edit_file 專用於原地修改既有檔案；若確定要建立全新檔案才用 write_text_file。",
            }

        file_lock = self._get_file_lock(rp)
        with file_lock:
            try:
                raw_bytes = rp.read_bytes()
            except OSError as e:
                return {"ok": False, "error": f"讀取檔案失敗：{e}"}

            # 保留原本換行風格（CRLF / LF）與原本的編碼（UTF-8／含 BOM／Big5 等）；無法無損解碼就不改
            uses_crlf = b"\r\n" in raw_bytes
            file_encoding = None
            # 舊檔案通常是「這台電腦的系統字碼頁」（繁中 cp950、簡中 cp936、日文 cp932、西歐 cp1252…），
            # 先試它；不能寫死 cp950，否則西歐語系電腦上的 é 會被當成中文、改完寫錯編碼
            acp = _system_codepage()
            cands = ["utf-8-sig" if raw_bytes.startswith(b"\xef\xbb\xbf") else "utf-8"]
            if acp and acp not in ("cp65001",):
                cands.append(acp)
            for enc in cands:
                try:
                    content = raw_bytes.decode(enc)
                    if content.encode(enc) == raw_bytes:
                        file_encoding = enc
                        break
                except (UnicodeDecodeError, UnicodeEncodeError, LookupError):
                    continue
            if file_encoding is None:
                return {"ok": False, "path": str(rp),
                        "error": "這個檔案的編碼無法安全辨識（不是 UTF-8，也不是這台電腦的系統編碼），為了避免把文字改成亂碼，沒有修改。"}

            norm_content = content.replace("\r\n", "\n")
            norm_target = target.replace("\r\n", "\n")
            norm_repl = replacement.replace("\r\n", "\n")

            count = norm_content.count(norm_target)
            with self._lock:
                recent_on_file = [
                    e for e in self._edit_journal[-20:]
                    if e.get("path", "").lower() == low_path
                ][-5:]

            if count == 0:
                return {
                    "ok": False,
                    "conflict": True,
                    "path": str(rp),
                    "error": "目標片段與磁碟最新內容不符（可能已被其他代理修改或縮排不同）。",
                    "recent_edits_on_file": recent_on_file,
                    "hint": "請先呼叫 read_local_file 重新讀取此檔案最新內容，再用最新原文呼叫 team_edit_file 合併修改，嚴禁另開新檔！",
                }
            if count > 1 and not replace_all:
                # 回報所有出現行號，讓代理補上前幾行上下文做精準唯一替換
                lines_hit: List[int] = []
                pos = 0
                while True:
                    idx = norm_content.find(norm_target, pos)
                    if idx < 0:
                        break
                    lines_hit.append(norm_content.count("\n", 0, idx) + 1)
                    pos = idx + len(norm_target)
                return {
                    "ok": False,
                    "ambiguous": True,
                    "path": str(rp),
                    "matches": count,
                    "match_lines": lines_hit[:10],
                    "error": f"目標片段在檔案中出現 {count} 次（行號：{lines_hit[:10]}），請多包含前後幾行上下文使 target 唯一，或設 replace_all=true。",
                }

            first_idx = norm_content.find(norm_target)
            start_line = norm_content.count("\n", 0, first_idx) + 1
            old_line_cnt = norm_target.count("\n") + 1

            # 區塊認領：要改的行落在隊友認領的函式／類別／標題範圍內就不寫，請它找負責的人
            owned = self._region_owner_conflict(agent_id, str(rp), norm_content, norm_target,
                                                old_line_cnt, replace_all)
            if owned is not None:
                return {
                    "ok": False,
                    "region_owned": True,
                    "path": str(rp),
                    "held_by": owned["name"],
                    "region": owned["region"],
                    "lines": owned["lines"],
                    "error": f"這段（{owned['lines']}）在「{owned['name']}」認領的區塊「{owned['region']}」裡，沒有修改。",
                    "hint": f"請用 send_to_agent 請「{owned['name']}」修改，或先協調；只改你自己負責的區塊。",
                }
            new_line_cnt = norm_repl.count("\n") + 1
            end_line = start_line + new_line_cnt - 1

            updated_norm = (
                norm_content.replace(norm_target, norm_repl)
                if replace_all
                else norm_content.replace(norm_target, norm_repl, 1)
            )
            final_text = updated_norm.replace("\n", "\r\n") if uses_crlf else updated_norm

            tmp_path = rp.with_name(f".{rp.name}.syntra_tmp_{os.getpid()}_{threading.get_ident()}")
            try:
                try:
                    new_bytes = final_text.encode(file_encoding)
                except UnicodeEncodeError:
                    return {"ok": False, "path": str(rp),
                            "error": f"新內容含有原檔編碼（{file_encoding}）存不了的字，為了避免變成亂碼，沒有修改。"}
                tmp_path.write_bytes(new_bytes)
                os.replace(tmp_path, rp)
            except OSError as e:
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:
                    pass
                return {"ok": False, "error": f"原子寫入檔案失敗：{e}"}

            with self._lock:
                name = self.members[agent_id].name if agent_id in self.members else agent_id
                journal_item = {
                    "agent_id": agent_id,
                    "name": name,
                    "path": str(rp),
                    "lines": f"L{start_line}-L{end_line}",
                    "delta": f"+{new_line_cnt}/-{old_line_cnt}",
                    "summary": (summary or f"原地更新 {rp.name} (L{start_line}-L{end_line})")[:160],
                    "ts": time.strftime("%H:%M:%S"),
                    "epoch": time.time(),
                }
                self._edit_journal.append(journal_item)
                self._edit_journal = self._edit_journal[-120:]

        self._emit("file_edited", edit=journal_item)
        return {
            "ok": True,
            "path": str(rp),
            "lines": journal_item["lines"],
            "delta": journal_item["delta"],
            "replacements": count if replace_all else 1,
            "other_recent_edits": [e for e in recent_on_file if e.get("agent_id") != agent_id],
        }

    # ------------------------------------------------ 協作動作
    def begin_turn(self, agent_id: str):
        self._spawned_in_turn[agent_id] = 0

    def spawn(
        self,
        parent_id: str,
        name: str,
        task: str,
        *,
        target_files: Optional[List[str]] = None,
        ownership: str = "",
        role: str = "",
        model: str = "",
        model_reason: str = "",
        acceptance: str = "",
        review_of: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if self._create is None or self._ask is None:
            return {"ok": False, "error": "目前環境不支援子代理"}
        if not self.is_main(parent_id):
            return {"ok": False, "error": "只有主代理可以開子代理；請把工作回報給你的主代理"}
        n = self._spawned_in_turn.get(parent_id, 0)
        if n >= MAX_SPAWN_PER_TURN:
            return {"ok": False, "error": f"這一輪已經開了 {n} 個子代理，請先等它們完成"}
        child = self._create(parent_id, name or "子代理")
        if not child:
            return {"ok": False, "error": "建立子代理失敗"}
        self._spawned_in_turn[parent_id] = n + 1
        parent_name = self.members.get(parent_id).name if parent_id in self.members else "主代理"
        from . import team_roster as _roster
        role = _roster.normalize_role(role) if role else ""
        mem = self.members.get(child)
        if mem is not None:
            mem.role, mem.model, mem.acceptance = role, model or "", (acceptance or "").strip()
        reviewed = [self.members[a] for a in (review_of or []) if a in self.members]

        clean_files = [str(f).strip() for f in (target_files or []) if str(f).strip()]
        clean_owner = (ownership or "").strip()
        if clean_files or clean_owner:
            self.board_post(
                child,
                f"由 {parent_name} 指派負責：{clean_owner or task[:120]}",
                files=clean_files,
                region=clean_owner or "assigned",
            )

        scope_block = ""
        if clean_files or clean_owner:
            scope_block = (
                f"\n【你負責的共用檔案與區塊】\n"
                f"- 目標檔案：{', '.join(clean_files) if clean_files else '依任務說明'}\n"
                f"- 負責區塊：{clean_owner or '依任務說明'}\n"
                f"- 請直接以 `team_edit_file` 原地修改上述同一份檔案，嚴禁另開 `*_v2` / `*_new` 副本檔！\n"
            )
        role_block = ""
        if role:
            role_block = f"\n【你的角色】{_roster.role_label(role)}。{_roster.role_brief(role)}\n"
        if role == "reviewer" and reviewed:
            crit = "\n".join(f"- {m.name} 的驗收條件：{m.acceptance}" for m in reviewed if m.acceptance)
            role_block += (
                "【要審查的成果】" + "、".join(f"{m.name}（{m.agent_id}）" for m in reviewed) + "\n"
                + (crit + "\n" if crit else "")
                + "審查方式：逐條對照驗收條件與任務規格，**實際執行／讀檔驗證**（跑測試、試邊界情況、核對數字與出處），"
                  "不能只看對方說「完成了」。發現問題：小問題直接用 `team_edit_file` 修好；大問題寫清楚哪裡錯、怎麼重現、該怎麼改。"
                  "最後逐條列出「通過／不通過（原因）」。\n")
        acc = (acceptance or "").strip()
        if acc and role != "reviewer":
            role_block += f"【驗收條件（完成前自己逐條檢查，回報時逐條說明）】\n{acc}\n"
        prompt = (
            f"[你是 {parent_name} 開的子代理「{name}」。完成下面的工作後，直接給出精簡、可交付的結果，一律用繁體中文（台灣用語）；"
            f"需要回報進度或與同隊兄弟子代理協調同一份檔案時，可用 `board_read` / `board_post` 或 `send_to_agent`。]"
            f"{role_block}{scope_block}\n\n{task}"
        )
        self.record_assignment(parent_id, child, task)
        sent = self._ask(child, prompt)
        self._emit("spawned", parent_id=parent_id, agent_id=child)
        res = {"ok": bool(sent), "agent_id": child, "name": name, "target_files": clean_files, "ownership": clean_owner,
               "note": "子代理已在背景開始工作（已登記共享看板分工）；用 wait_subagents 等結果"}
        if role:
            res["role"] = _roster.role_label(role)
        if model:
            res["model"] = model
            res["model_reason"] = model_reason
        return res

    def busy_providers(self, parent_id: str, exclude: str = "") -> "Counter":
        """同一位主代理開出、還在工作中的子代理各用了哪些廠商（分派新成員時避開，才能真的同時跑）。"""
        from collections import Counter
        from . import team_roster as _roster
        c: Counter = Counter()
        for m in self.members.values():
            if m.parent_id != parent_id or m.agent_id == exclude or not m.model:
                continue
            st = "RUNNING"
            if self._status is not None:
                try:
                    st = self._status(m.agent_id)[0]
                except Exception:
                    st = "RUNNING"
            # 剛開的成員可能還沒開始跑（狀態還不是 RUNNING），5 分鐘內開的一樣算在忙
            if st == "RUNNING" or time.time() - m.created < 300:
                c[_roster.provider_of(m.model)] += 1
        return c

    async def wait(self, agent_ids: List[str], timeout: float) -> Dict[str, Any]:
        """等隊友／子代理做完。時間到還沒做完、或有人卡住（模型 429、額度用完、卡住暫停）會提早回來，
        並附上每個人做到哪，讓組長決定：繼續等、還是用 take_over_work 收回半成品轉派或自己做。"""
        if self._status is None:
            return {"ok": False, "error": "目前環境不支援子代理"}
        started = time.time()
        deadline = started + max(5.0, min(float(timeout or 300), WAIT_LIMIT_SECONDS))
        await asyncio.sleep(1.0)
        trouble: List[str] = []
        while True:
            states = {aid: self._status(aid) for aid in agent_ids}
            running = [a for a, (st, _) in states.items() if st == "RUNNING"]
            trouble = [a for a in agent_ids if a in self.members and self.members[a].health in self.TROUBLE
                       and self.members[a].health_ts >= started - 5]
            low = [a for a in agent_ids if a in self.members and self.members[a].token_ts >= started - 5]
            if not running or time.time() >= deadline or trouble or low:
                break
            await asyncio.sleep(1.5)
        results = []
        for aid, (st, last) in states.items():
            row = {"agent_id": aid, "name": self.members[aid].name if aid in self.members else aid,
                   "status": st, "result": (last or "")[:6000]}
            if aid in self.members:
                row.update(self.progress_of(aid, brief=True))
            results.append(row)
        res: Dict[str, Any] = {"ok": not running and not trouble, "timed_out": bool(running) and not trouble,
                               "results": results}
        if trouble:
            res["needs_attention"] = [{"agent_id": a, "name": self.members[a].name, "problem": self.members[a].health,
                                       "detail": self.members[a].health_detail} for a in trouble]
            res["hint"] = ("有成員卡住了：用 take_over_work(agent_id=…, to=另一位隊友的 agent_id 或 \"me\") 把半成品收回，"
                           "轉給有空的隊友或你自己接著做。")
        if low:
            res["token_warnings"] = [{"agent_id": a, "name": self.members[a].name, "detail": self.members[a].token_note}
                                     for a in low]
            res["hint"] = (res.get("hint", "") + " 有成員的 token 快用完：評估要不要讓它精簡收尾，"
                           "或先用 take_over_work 把剩下的工作交給 token 還充足的隊友（它的半成品會一起轉過去）。").strip()
        elif running and not trouble:
            res["hint"] = ("還有人在做（模型思考久是正常的）：看 results 裡的 recent_steps 判斷有沒有在前進；"
                           "有進展就再呼叫 wait_subagents 繼續等，很久都沒新步驟再考慮 take_over_work。")
        return res

    # ------------------------------------------------ 派工追蹤：組長看得到隊友做到哪、卡住可以收回
    TROUBLE = ("stuck", "rate_limited", "model_failed")

    def record_assignment(self, from_id: str, to_id: str, text: str):
        if not hasattr(self, "_assignments"):
            self._assignments: Dict[str, Dict[str, Any]] = {}
        self._assignments[to_id] = {"from": from_id, "text": str(text or "")[:4000], "started": time.time(),
                                    "reassigned_to": None}
        m = self.members.get(to_id)
        if m is not None:
            m.health, m.health_detail, m.health_ts = "working", "", time.time()

    def assignment_of(self, aid: str) -> Optional[Dict[str, Any]]:
        return getattr(self, "_assignments", {}).get(aid)

    def note_progress(self, session_id: str, info: Dict[str, Any]):
        """agent_turn 每完成一個步驟就呼叫：記下做了什麼（組長用 wait_subagents／check_progress 看得到）。"""
        aid = self.agent_for_session(session_id) if session_id else None
        m = self.members.get(aid) if aid else None
        if m is None:
            return
        tool = str(info.get("tool") or "")
        if not tool or tool in ("still_working", "long_running") or info.get("status") == "RUNNING":
            return
        try:
            from .tool_labels import describe_tool_call
            label = describe_tool_call(tool, info.get("args") or {}).get("action") or tool
        except Exception:
            label = tool
        prev = str(info.get("result_preview") or "").replace("\n", " ")[:80]
        with self._lock:
            m.progress.append((time.time(), f"{label}" + (f" → {prev}" if prev else "")))
            del m.progress[:-20]
            if m.health not in ("working",):
                m.health, m.health_detail, m.health_ts = "working", "", time.time()

    def note_turn_end(self, session_id: str, outcome: str, detail: str = "", task_text: str = "") -> str:
        """一輪結束：ok／stuck（卡住暫停）／model_failed（模型全部失敗；429、額度會標成 rate_limited）。
        組長因為 429 或模型超時停下來時，臨時換一位隊友當組長繼續完成；回傳要附在原組長回覆後面的說明。"""
        aid = self.agent_for_session(session_id) if session_id else None
        m = self.members.get(aid) if aid else None
        if m is None:
            return ""
        if outcome == "model_failed" and re.search(r"429|rate.?limit|quota|額度|配額|resource.?exhausted|too many requests",
                                                  detail or "", re.I):
            outcome = "rate_limited"
        m.health, m.health_detail, m.health_ts = outcome, (detail or "")[:300], time.time()
        if outcome in self.TROUBLE:
            self._emit("changed")
        failover = outcome in ("rate_limited", "model_failed") or (outcome == "stuck" and "卡住超過" in (detail or ""))
        if failover:
            try:
                new = self.leader_failover(aid, task_text, detail)
            except Exception:
                new = None
            if new:
                return (f"\n\n🔁 我這邊{'模型額度用完（429）' if outcome == 'rate_limited' else '模型沒有回應'}，"
                        f"已由「{self.members[new].name}」臨時接任組長，帶著目前的進度繼續完成。")
        return ""

    # ------------------------------------------------ token 快用完：告訴使用者與隊友，組長評估要不要提前交接
    TOKEN_WARN_LEVELS = (0.8, 0.95)

    def token_status(self, aid: str) -> Optional[Dict[str, Any]]:
        """這位成員最吃緊的 token 資源：上下文（對話越長越滿）或服務商額度（每天／每月 token）。"""
        m = self.members.get(aid)
        if m is None:
            return None
        found: List[Dict[str, Any]] = []
        u = m.usage
        if u.context_limit:
            found.append({"kind": "context", "label": "上下文", "used": u.context_tokens, "limit": u.context_limit,
                          "left": max(0, u.context_limit - u.context_tokens), "ratio": u.ratio, "estimated": u.estimated})
        model = u.model or m.model
        if model:
            try:
                from . import api_usage as _au
                from .team_roster import provider_of
                prov = provider_of(model)
                s = _au.provider_summary(prov)
                for row in s.get("models", []):
                    if row.get("full_id") == model and row.get("day_limit_tok"):
                        lim, left = float(row["day_limit_tok"]), float(row.get("day_left_tok") or 0)
                        found.append({"kind": "quota", "label": "今天的 token 額度", "used": int(lim - left),
                                      "limit": int(lim), "left": int(left), "ratio": 1 - left / lim if lim else 0})
                with _au._LOCK:
                    hdr = (_au._load().get("headers") or {}).get(prov) or {}
                if hdr and time.time() - float(hdr.get("at") or 0) < 3600:
                    for win, v in (hdr.get("values") or {}).items():
                        if "token" not in win or "minute" in win or v.get("remaining") is None or not v.get("limit"):
                            continue      # 每分鐘的上限一下就恢復，不算「快用完」
                        lim, left = float(v["limit"]), float(v["remaining"])
                        found.append({"kind": "quota", "label": "token 額度", "used": int(lim - left),
                                      "limit": int(lim), "left": int(left), "ratio": 1 - left / lim if lim else 0})
            except Exception:
                pass
        return max(found, key=lambda x: x["ratio"]) if found else None

    @staticmethod
    def _fmt_tokens(st: Dict[str, Any]) -> str:
        approx = "約 " if st.get("estimated") else ""
        return (f"{st['label']}已用 {st['ratio'] * 100:.0f}%（{approx}{st['used']:,} / {st['limit']:,} tokens，"
                f"剩 {approx}{st['left']:,}）")

    def token_alert(self, session_id: str) -> Optional[Dict[str, str]]:
        """每次呼叫模型後檢查：跨過 80%／95% 時回傳要給使用者看的提醒與給這位代理自己的說明（每個級距只提醒一次）。"""
        aid = self.agent_for_session(session_id) if session_id else None
        m = self.members.get(aid) if aid else None
        if m is None:
            return None
        st = self.token_status(aid)
        if not st:
            return None
        level = max((lv for lv in self.TOKEN_WARN_LEVELS if st["ratio"] >= lv), default=0.0)
        if level <= m.token_warned:
            return None
        m.token_warned = level
        detail = self._fmt_tokens(st)
        m.token_note, m.token_ts = detail, time.time()
        others = [a for a in self.contacts(aid) if a in self.members]
        try:
            self.board_post(aid, f"⚠️ 我的 token 快用完：{detail}")
        except Exception:
            pass
        self._emit("changed")
        kind = self._lead_kind(aid)
        user_text = f"⚠️ 「{m.name}」的 token 快用完：{detail}" + ("，已告知隊友" if others else "")
        if kind:
            self_note = (f"[系統提醒] 你是組長，你的 {detail}。請評估：剩下的工作如果還多，"
                         "先用 hand_over_leadership 把組長交給 token 充足的隊友（會附上目前進度與派工），"
                         "或精簡收尾；不要做到一半突然停掉。")
        elif others:
            self_note = (f"[系統提醒] 你的 {detail}。請精簡回覆，先把做好的部分存好並用 board_post 回報做到哪，"
                         "組長可能會把剩下的工作轉給其他隊友。")
        else:
            self_note = f"[系統提醒] 你的 {detail}。請精簡回覆，優先完成最重要的部分。"
        return {"user_text": user_text, "self_note": self_note, "detail": detail}

    def token_brief(self, agent_id: str) -> str:
        """隊友 token 快用完的提醒（每一輪附在團隊說明後面）。"""
        rows = [f"「{self.members[a].name}」{self.members[a].token_note}" for a in self.contacts(agent_id)
                if a in self.members and self.members[a].token_note and time.time() - self.members[a].token_ts < 1800]
        if not rows:
            return ""
        lead = self._lead_kind(agent_id) is not None
        return ("[隊友 token 狀態] " + "；".join(rows) + "。"
                + ("你是組長：剩下的工作多的話，用 take_over_work 先轉給 token 充足的隊友。\n" if lead else "\n"))

    # ------------------------------------------------ 臨時換組長：組長 429／超時時由隊友接手帶隊
    MAX_FAILOVERS = 3

    def clear_acting(self, agent_id: str):
        acting = getattr(self, "_acting", None)
        if acting:
            for k in [k for k, e in acting.items() if k == agent_id or e["to"] == agent_id or e.get("root") == agent_id]:
                acting.pop(k, None)

    def _lead_kind(self, aid: str) -> Optional[str]:
        """這位代理現在是不是一場協作的組長：canvas／spawn／acting（暫代中）。"""
        try:
            from . import team_dispatch as _td
            if _td.run_for_agent(aid) is not None:
                return None
        except Exception:
            pass
        acting = getattr(self, "_acting", {})
        if any(e["to"] == aid and time.time() - e["ts"] <= self.RECEIVER_TTL for e in acting.values()):
            return "acting"
        if self.peer_team(aid) and self.team_leader(aid) == aid:
            return "canvas"
        if self.is_main(aid) and any(self.members[c].created >= time.time() - 1800 for c in self.children(aid)):
            return "spawn"
        return None

    def acting_team(self, aid: str) -> List[str]:
        """暫代組長要帶的成員（不含自己和卡住的歷任組長）。"""
        acting = getattr(self, "_acting", {})
        e = next((e for e in acting.values() if e["to"] == aid), None)
        if e is None:
            return []
        failed = set(e.get("failed") or [])
        pool = e.get("pool") or []
        return [a for a in pool if a in self.members and a != aid and a not in failed]

    def leader_failover(self, aid: str, task_text: str = "", reason: str = "", to: str = "",
                        voluntary: bool = False) -> Optional[str]:
        kind = self._lead_kind(aid)
        if kind is None:
            return None
        if not hasattr(self, "_acting"):
            self._acting: Dict[str, Dict[str, Any]] = {}
        prev = next((e for e in self._acting.values() if e["to"] == aid), None)
        root = prev["root"] if prev else aid
        failed = list(prev["failed"]) if prev else []
        failed.append(aid)
        if len(failed) > self.MAX_FAILOVERS:
            return None
        if prev:
            pool, base_kind, task_text = prev["pool"], prev["kind"], prev.get("task") or task_text
        elif kind == "canvas":
            pool, base_kind = list(self.peer_team(aid)), "canvas"
        else:
            pool, base_kind = [c for c in self.children(aid) if self.members[c].created >= time.time() - 1800], "spawn"
        from .team_roster import provider_of
        bad_prov = provider_of(self.members[aid].model)

        def rank(c: str):
            mm = self.members[c]
            running = bool(self._status and self._status(c)[0] == "RUNNING")
            return (running, bool(bad_prov) and provider_of(mm.model) == bad_prov, pool.index(c))
        cands = [c for c in pool if c in self.members and c not in failed and c != aid
                 and not (self.members[c].health in self.TROUBLE and time.time() - self.members[c].health_ts < 600)]
        if not cands:
            return None
        new = to if to in cands else min(cands, key=rank)
        self._acting[aid] = {"to": new, "ts": time.time(), "root": root, "failed": failed, "pool": pool,
                             "kind": base_kind, "task": task_text, "reason": reason}
        prog = self.progress_of(aid)
        lines = []
        for c in pool:
            if c == new or c not in self.members:
                continue
            mm, pp = self.members[c], self.progress_of(c, brief=True)
            st = self._status(c)[0] if self._status else ""
            asg = (self.assignment_of(c) or {}).get("text", "")
            lines.append(f"- {mm.name}（agent_id={c}）狀態 {st or '?'} {('／' + pp['health']) if pp['health'] else ''}"
                         f"{'（已卡住，不要再派給它）' if c in failed else ''}；派工：{asg[:200] or '（沒有）'}；"
                         f"改過：{', '.join(pp['files_edited']) or '（沒有）'}")
        pkg = (
            (f"[臨時組長] 原組長「{self.members[aid].name}」{reason or 'token 快用完'}，主動把組長交給你，"
             f"請你接手帶大家把整個任務完成。\n" if voluntary else
             f"[臨時組長] 原組長「{self.members[aid].name}」因為{reason or '模型沒有回應'}停下來了，"
             f"系統指定你暫代組長，帶大家把整個任務完成。\n")
            + f"【原始任務】\n{(task_text or '（看下面的進度與派工）')[:4000]}\n\n"
            f"【原組長已做的步驟】\n" + ("\n".join(prog["recent_steps"]) or "（沒有紀錄）") + "\n"
            f"【原組長改過的檔案（半成品）】" + (", ".join(prog["files_edited"]) or "（沒有）") + "\n\n"
            f"【隊友狀態】\n" + ("\n".join(lines) or "（沒有其他隊友）") + "\n\n"
            "【你要做的】\n"
            "1. 先讀現有檔案／成品，確認哪些已完成、哪些還沒做（不要從頭重寫已完成的部分）。\n"
            "2. 原組長自己負責但沒做完的部分：你自己做，或用 take_over_work(agent_id=原組長, to=有空的隊友) 轉派。\n"
            "3. 隊友還在做的，用 wait_subagents(agent_ids=[…]) 等；卡住的用 take_over_work 收回。\n"
            "4. 整合並親自驗證（跑測試、讀回成品），逐條回報驗收條件。你交出成品後，系統會自動請隊友交叉審查。"
        )
        self.record_assignment(aid, new, pkg)
        try:
            self.board_post(aid, f"🔁 組長卡住（{(reason or '')[:60]}），由「{self.members[new].name}」臨時接任組長")
        except Exception:
            pass
        self._emit("changed")
        self._ask(new, pkg)
        return new

    def progress_of(self, aid: str, brief: bool = False) -> Dict[str, Any]:
        m = self.members[aid]
        asg = self.assignment_of(aid) or {}
        since = float(asg.get("started") or 0)
        steps = [f"{time.strftime('%H:%M:%S', time.localtime(t))} {s}" for t, s in m.progress if t >= since - 1]
        edited = sorted({e.get("path", "") for e in list(self._edit_journal)
                         if e.get("agent_id") == aid and float(e.get("epoch") or 0) >= since - 1})
        last_t = m.progress[-1][0] if m.progress else since
        out = {"health": m.health or "", "health_detail": m.health_detail,
               "working_for_sec": int(time.time() - since) if since else None,
               "idle_for_sec": int(time.time() - last_t) if last_t else None,
               "recent_steps": steps[-(5 if brief else 15):], "files_edited": edited}
        if not brief:
            out["assignment"] = asg.get("text", "")
            out["board_posts"] = [b.get("message", "") for b in self._board[-40:] if b.get("agent_id") == aid][-5:]
        return out

    def take_over(self, by_id: str, from_id: str, to: str = "me", note: str = "") -> Dict[str, Any]:
        """把某位成員的工作（含半成品）收回：轉給另一位成員，或交回組長自己做。"""
        if from_id not in self.members:
            return {"ok": False, "error": "找不到這位成員"}
        if not (self.can_talk(by_id, from_id) or self.members[from_id].parent_id == by_id):
            return {"ok": False, "error": "只能收回和你串在一起的隊友或你自己子代理的工作"}
        asg = self.assignment_of(from_id) or {}
        prog = self.progress_of(from_id)
        last = ""
        if self._status is not None:
            try:
                last = self._status(from_id)[1] or ""
            except Exception:
                last = ""
        with self._lock:   # 放掉原成員認領的區塊，接手的人才改得動
            for k in [k for k, c in self._claims.items() if c.get("agent_id") == from_id]:
                self._claims.pop(k, None)
        old = self.members[from_id].name
        package = (
            f"[接手工作] 原本由「{old}」負責，狀態：{prog['health'] or '未知'}"
            f"{('（' + prog['health_detail'][:120] + '）') if prog['health_detail'] else ''}。\n"
            f"【原本的派工】\n{asg.get('text') or '（沒有紀錄，請看下面的進度）'}\n\n"
            f"【它已經做的步驟】\n" + ("\n".join(prog["recent_steps"]) or "（沒有紀錄）") + "\n\n"
            f"【它改過的檔案（半成品，先讀最新內容再接著做，不要從頭重寫）】\n" + ("\n".join(prog["files_edited"]) or "（沒有）") + "\n\n"
            f"【它最後的回報】\n{last.strip()[:1500] or '（沒有）'}\n"
            + (f"\n【組長補充】{note}\n" if note else "")
            + "\n請從半成品接著完成，完成後逐條說明驗收條件的結果。"
        )
        if asg:
            asg["reassigned_to"] = to
        self.board_post(by_id, f"收回「{old}」的工作，改由 {'組長自己' if to in ('me', by_id) else self.members.get(to).name if to in self.members else to} 接手")
        if to in ("me", "", None, by_id):
            return {"ok": True, "taken_by": "me", "handover": package,
                    "note": "已收回，請照 handover 從半成品接著做（原成員如果之後才回覆，以你的版本為準）"}
        if to not in self.members or not self.can_talk(by_id, to):
            return {"ok": False, "error": "要接手的成員不存在或沒有和你串在一起；可以改成 to=\"me\" 自己做"}
        self.record_assignment(by_id, to, package)
        ok = self._ask(to, package)
        return {"ok": bool(ok), "taken_by": self.members[to].name,
                "note": "已轉派，用 wait_subagents(agent_ids=[接手者]) 等結果"}

    def send(self, from_id: str, to_id: str, text: str) -> Dict[str, Any]:
        if self._ask is None:
            return {"ok": False, "error": "目前環境不支援代理間傳訊"}
        if not self.can_talk(from_id, to_id):
            return {"ok": False, "error": "你們之間沒有串線（主代理與自己的子代理、或被使用者拖線串起來的代理才能互傳）"}
        sender = self.members[from_id].name if from_id in self.members else from_id
        # 同一份訊息短時間內重送：實測組長把同一份派工送了兩次，隊友整份重做一遍 → 不重送
        key = (from_id, to_id, re.sub(r"\s+", " ", str(text or "")).strip()[:2000])
        sent_log = getattr(self, "_sent_log", None)
        if sent_log is None:
            sent_log = self._sent_log = {}
        now = time.time()
        for k in [k for k, t in sent_log.items() if now - t > self.DUP_SEND_WINDOW]:
            sent_log.pop(k, None)
        if key in sent_log:
            return {"ok": True, "duplicate": True,
                    "delivered_to": self.members[to_id].name if to_id in self.members else to_id,
                    "note": "同一份訊息剛剛已經送過了，沒有再送一次（避免對方重做）；要等結果請用 wait_subagents"}
        sent_log[key] = now
        if self.members.get(to_id) is not None and (self.members[to_id].parent_id == from_id
                                                    or self.team_leader(from_id) == from_id):
            self.record_assignment(from_id, to_id, text)      # 組長／主代理派給隊友的工作：之後追得到進度
        ok = self._ask(to_id, f"[來自 {sender} 的訊息]\n{text}")
        return {"ok": bool(ok), "delivered_to": self.members[to_id].name if to_id in self.members else to_id,
                "note": "已送達；對方若正在忙，會在它這一輪結束後接著處理" if ok else "傳送失敗"}

    def describe(self, agent_id: str) -> Dict[str, Any]:
        def row(aid):
            m = self.members[aid]
            st = self._status(aid)[0] if self._status else ""
            return {"agent_id": aid, "name": m.name, "role": "主代理" if m.parent_id is None else "子代理",
                    "status": st, "can_message": self.can_talk(agent_id, aid),
                    "shares_terminal": aid != agent_id and self.terminals.is_linked(agent_id, aid)}
        me = self.members.get(agent_id)
        return {"me": row(agent_id) if me else None,
                "team": [row(a) for a in self.members if a != agent_id]}

    def resolve(self, ref: str, from_id: str) -> Optional[str]:
        """名稱或 agent_id → agent_id（只在可以聯絡的人裡找名稱）。"""
        ref = (ref or "").strip()
        if ref in self.members:
            return ref
        for aid in self.contacts(from_id) + list(self.members):
            if self.members[aid].name.strip() == ref or ref in self.members[aid].name:
                return aid
        return None


def _system_codepage() -> str:
    """這台電腦的 ANSI 字碼頁（cp950、cp936、cp932、cp1252…）；拿不到回傳空字串。"""
    try:
        return f"cp{ctypes.windll.kernel32.GetACP()}" if os.name == "nt" else ""
    except Exception:
        return ""


def _team_assignment(brain: Any, team: "AgentTeam", parent_id: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """spawn_subagent 的角色／驗收條件／模型分派（模型只在使用者選智慧自動路由時才由團隊挑）。"""
    from . import team_roster as _roster
    role_raw = args.get("role")
    review_of = _as_list(args.get("review_of"))
    if not role_raw and review_of:
        role_raw = "reviewer"
    out: Dict[str, Any] = {"role": _roster.normalize_role(role_raw) if role_raw else "",
                           "acceptance": str(args.get("acceptance") or "")[:3000],
                           "review_of": review_of}
    if not out["role"] or not _roster.global_is_auto(brain):
        return out
    avoid = []
    if out["role"] == "reviewer":
        avoid = [_roster.provider_of(team.members[a].model) for a in review_of
                 if a in team.members and team.members[a].model]
    try:
        pick = _roster.pick_model(brain, out["role"], busy=team.busy_providers(parent_id), avoid_providers=avoid)
    except Exception:
        pick = None
    if pick and pick.get("full_id"):
        out["model"], out["model_reason"] = pick["full_id"], pick.get("reason", "")
    return out


def _as_list(v: Any) -> List[str]:
    """模型有時把單一檔案直接寫成字串（"a.py"）：list("a.py") 會拆成一個個字元，變成亂七八糟的認領。"""
    if v is None or v == "":
        return []
    if isinstance(v, str):
        return [x.strip() for x in re.split(r"[,\n;]", v) if x.strip()]
    if isinstance(v, (list, tuple, set)):
        return [str(x) for x in v]
    return [str(v)]


team = AgentTeam()


# ---------------------------------------------------------------- 給模型用的工具
TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "terminal_run",
     "description": "在你自己的 PowerShell 終端機執行指令。終端會記住目前目錄與變數（cd 之後下一個指令還在那裡）；"
                    "使用者把你和其他代理拖線串起來時，大家共用同一個終端。使用者看得到你在終端打的每一行。",
     "parameters": {"type": "object", "properties": {
         "command": {"type": "string", "description": "PowerShell 指令（可多行）"},
         "timeout": {"type": "integer", "description": "秒數上限，預設 120，最多 900"}},
         "required": ["command"]}},
    {"name": "spawn_subagent",
     "description": "（只有主代理能用）開一個子代理在背景平行處理工作，支援多名子代理安全共修同一份檔案的不同區塊。"
                    "請在 target_files 與 ownership 明確標註該子代理負責的檔案與函式／區塊，嚴禁讓子代理各自另開副本檔；開完用 wait_subagents 收結果。",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "子代理的名字，例如「前端修補」「測試員」"},
         "task": {"type": "string", "description": "交給它的完整工作說明（它看不到你的對話，要寫清楚）"},
         "target_files": {"type": "array", "items": {"type": "string"}, "description": "目標要原地修改的檔案路徑清單（可與其他子代理共用同一檔）"},
         "ownership": {"type": "string", "description": "此子代理負責的函式、類別或區塊範圍（例：'parse_args 與驗證區塊'）"},
         "role": {"type": "string", "enum": ["coder", "writer", "researcher", "analyst", "reviewer", "general"],
                  "description": "團隊角色。系統依角色替它挑最適合的模型，並把同時工作的成員分散到不同廠商；"
                                 "reviewer 一定挑和被審查者不同家的模型"},
         "acceptance": {"type": "string", "description": "驗收條件：逐條、可實際檢查（含邊界情況，例如非英文字元、空值、負數）。"
                                                         "成員完成前要自己逐條檢查，審查員也照這份審"},
         "review_of": {"type": "array", "items": {"type": "string"},
                       "description": "role=reviewer 時：要審查的成員 agent_id（spawn_subagent 回傳的）"}},
         "required": ["name", "task"]}},
    {"name": "team_edit_file",
     "description": "【多代理同檔原地精準修改首選】對既有檔案執行原子化區塊替換（內建單檔互斥鎖、保留原本換行格式、自動寫入共享看板紀錄）。"
                    "多位代理可安全合修同一份檔案的不同區塊；若隊友剛改過同一段會回傳衝突提示，請重讀最新版合併，絕不可另開 *_v2 / *_new 副本檔。",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "既有目標檔案路徑（支援相對路徑與環境變數）"},
         "target": {"type": "string", "description": "檔案中要被替換的精確原文區塊（含足夠前後文確保唯一）"},
         "replacement": {"type": "string", "description": "替換後的新內容"},
         "replace_all": {"type": "boolean", "description": "是否替換全部符合處，預設 false"},
         "summary": {"type": "string", "description": "簡述這次修改內容，會自動登記至共享看板讓隊友看到"}},
         "required": ["path", "target", "replacement"]}},
    {"name": "board_post",
     "description": "在多代理共享協作看板公告進度、分工認領或修改結果，讓主代理與同隊兄弟子代理即時同步。",
     "parameters": {"type": "object", "properties": {
         "message": {"type": "string", "description": "要同步給團隊的簡潔訊息"},
         "files": {"type": "array", "items": {"type": "string"}, "description": "相關檔案路徑（可選）"},
         "region": {"type": "string", "description": "認領的區塊：填檔案裡實際出現的函式／類別／標題名稱（可用逗號隔開好幾個）。"
                                                     "認領後隊友用 team_edit_file 改到這個範圍會被擋下；別人已認領的不會被你搶走"},
         "release": {"type": "boolean", "description": "true＝做完了，放掉自己在 files 上認領的區塊（有填 region 就只放那一個）"}},
         "required": ["message"]}},
    {"name": "board_read",
     "description": "讀取多代理共享協作看板，查看目前各代理認領的檔案／區塊、隊友最近修改的行段與最新訊息。",
     "parameters": {"type": "object", "properties": {
         "limit": {"type": "integer", "description": "回傳筆數上限，預設 20"}}}},
    {"name": "check_progress",
     "description": "（組長／主代理用）不打擾對方，查看隊友或子代理做到哪：派工內容、已做的步驟、改過的檔案、"
                    "多久沒有新步驟、是否卡住（模型 429／額度用完／卡住暫停）。",
     "parameters": {"type": "object", "properties": {
         "agent_id": {"type": "string", "description": "要查的成員 agent_id"}},
         "required": ["agent_id"]}},
    {"name": "hand_over_leadership",
     "description": "（組長用）自己的 token 快用完或模型不穩時，主動把組長交給隊友：系統會把原始任務、你做到哪、"
                    "各隊友的派工與進度一起交給新組長，由它帶隊完成。交接後你這一輪簡短告訴使用者交給誰就結束。",
     "parameters": {"type": "object", "properties": {
         "to": {"type": "string", "description": "接手的隊友 agent_id（省略＝系統挑 token 充足、手上沒事、不同家的隊友）"},
         "task": {"type": "string", "description": "原始任務的完整內容（接手的人看得到）"},
         "reason": {"type": "string", "description": "為什麼交接，例如「token 快用完」"}},
         "required": ["task"]}},
    {"name": "take_over_work",
     "description": "（組長／主代理用）把某位成員的工作連同半成品收回：轉給另一位有空的隊友，或交回你自己接著做（to=\"me\"）。"
                    "用在成員卡住（429、額度用完、卡住暫停）或很久沒有進展時；會釋放它認領的檔案區塊，接手者從半成品繼續，不從頭重寫。",
     "parameters": {"type": "object", "properties": {
         "agent_id": {"type": "string", "description": "原本負責的成員 agent_id"},
         "to": {"type": "string", "description": "接手的隊友 agent_id，或 \"me\"（你自己做）"},
         "note": {"type": "string", "description": "給接手者的補充說明"}},
         "required": ["agent_id"]}},
    {"name": "wait_subagents",
     "description": "等待子代理／隊友完成並取回結果。時間到還沒做完、或有人卡住會提早回來並附上每個人做到哪"
                    "（recent_steps、files_edited、health）；有進展就再等，卡住就用 take_over_work 收回。",
     "parameters": {"type": "object", "properties": {
         "agent_ids": {"type": "array", "items": {"type": "string"}, "description": "spawn_subagent 回傳的 agent_id；省略代表全部子代理"},
         "timeout": {"type": "integer", "description": "最多等幾秒，預設 300"}}}},
    {"name": "wait_teammate",
     "description": "在多代理同時協作時，等待第 step 步（從 1 開始）的隊友完成工作並取得它交接的視窗／檔案與成果（例如等第 1 步先把軟體打開）。",
     "parameters": {"type": "object", "properties": {
         "step": {"type": "integer", "description": "要等待的協作步驟編號（從 1 開始，例如 1 代表等第 1 步的隊友）"},
         "timeout": {"type": "integer", "description": "最多等幾秒，預設 300"}},
         "required": ["step"]}},
    {"name": "send_to_agent",
     "description": "傳訊息給另一個代理（自己的主代理／子代理、同隊兄弟子代理，或被使用者拖線串起來的代理），對方會收到並處理。",
     "parameters": {"type": "object", "properties": {
         "to": {"type": "string", "description": "對方的名字或 agent_id"},
         "message": {"type": "string"}},
         "required": ["to", "message"]}},
    {"name": "list_team",
     "description": "列出所有代理、誰是主代理／子代理、目前狀態，以及你能聯絡誰、和誰共用終端。",
     "parameters": {"type": "object", "properties": {}}},
]
from .team_check import TOOL_SPEC as _VERIFY_SPEC  # noqa: E402  審查員專用沙箱檢查（不需批准）
TOOL_SPECS.append(_VERIFY_SPEC)
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"list_team", "board_read", "wait_teammate"}


async def run_tool(name: str, args: Dict[str, Any], brain, session_id: str) -> Tuple[str, Optional[str]]:
    aid = team.agent_for_session(session_id)

    def out(obj) -> Tuple[str, Optional[str]]:
        return json.dumps(obj, ensure_ascii=False), None

    if aid is None:
        return out({"ok": False, "error": "這個對話不屬於任何代理（例如背景工作），無法使用團隊工具"})
    try:
        if name == "team_verify_code":
            from . import team_check as _check
            sec = getattr(brain, "security_guard", None)
            if sec is not None and hasattr(sec, "is_credential_leak_attempt"):
                leak, why = sec.is_credential_leak_attempt(str(args.get("code") or ""))
                if leak:
                    return out({"ok": False, "blocked_by_security": True, "error": f"❌ [資安防護] {why}"})
            return out(await _check.run(team, aid, args))
        if name == "terminal_run":
            cmd = str(args.get("command", ""))
            sec = getattr(brain, "security_guard", None)
            if sec is not None:
                risk, why = sec.classify_action("run_command", cmd, {"command": cmd, "cwd": ""})
                if risk == "CREDENTIAL_THEFT_BLOCKED":
                    return out({"ok": False, "blocked_by_security": True, "output": f"❌ [資安防護] {why}"})
                if risk != "SAFE":
                    approved, msg = await sec.request_user_approval(
                        risk_level=risk, title=f"在終端執行：{cmd[:60]}", reason=why,
                        action_payload={"action": "terminal_run", "command": cmd})
                    if not approved:
                        return out({"ok": False, "blocked_by_security": True, "output": msg})
            timeout = max(5, min(int(args.get("timeout") or 120), 900))
            res = await asyncio.to_thread(team.terminals.run, aid, cmd, aid, timeout)
            if sec is not None:
                res["output"] = sec.sanitize_secrets(str(res.get("output", "")))
            return out(res)
        if name == "spawn_subagent":
            return out(team.spawn(
                aid,
                str(args.get("name", "子代理"))[:30],
                str(args.get("task", "")),
                target_files=_as_list(args.get("target_files")),
                ownership=str(args.get("ownership") or ""),
                **_team_assignment(brain, team, aid, args),
            ))
        if name == "team_edit_file":
            sec = getattr(brain, "security_guard", None)
            path_arg = str(args.get("path") or "")
            summary_arg = str(args.get("summary") or "")
            if sec is not None and getattr(sec, "execution_mode", "default") not in ("auto", "turbo"):
                approved, msg = await sec.request_user_approval(
                    risk_level="MEDIUM",
                    title=f"多代理原地修改檔案：{Path(path_arg).name or path_arg}",
                    reason=summary_arg or f"原地更新 {path_arg}",
                    action_payload={"action": "team_edit_file", "path": path_arg, "summary": summary_arg},
                )
                if not approved:
                    return out({"ok": False, "blocked_by_security": True, "error": msg})
            return out(team.edit_file_in_place(
                aid,
                path_arg,
                str(args.get("target") or ""),
                str(args.get("replacement") or ""),
                replace_all=bool(args.get("replace_all", False)),
                summary=summary_arg,
                security_guard=sec,
            ))
        if name == "board_post":
            return out(team.board_post(
                aid,
                str(args.get("message") or ""),
                files=_as_list(args.get("files")),
                region=str(args.get("region") or ""),
                release=bool(args.get("release", False)),
            ))
        if name == "board_read":
            return out(team.board_read(limit=int(args.get("limit") or 20)))
        if name == "wait_subagents":
            ids = ([team.resolve(str(x), aid) or str(x) for x in (args.get("agent_ids") or [])]
                   or team.children(aid) or team.acting_team(aid))
            if not ids:
                return out({"ok": False, "error": "你目前沒有子代理"})
            return out(await team.wait(ids, float(args.get("timeout") or 300)))
        if name == "check_progress":
            target = team.resolve(str(args.get("agent_id") or ""), aid) or str(args.get("agent_id") or "")
            if target not in team.members:
                return out({"ok": False, "error": "找不到這位成員"})
            if not (team.can_talk(aid, target) or team.members[target].parent_id == aid):
                return out({"ok": False, "error": "只能查看和你串在一起的隊友或你的子代理"})
            st = team._status(target)[0] if team._status else ""
            return out({"ok": True, "agent_id": target, "name": team.members[target].name, "status": st,
                        **team.progress_of(target)})
        if name == "hand_over_leadership":
            if team._lead_kind(aid) is None:
                return out({"ok": False, "error": "你現在不是協作的組長，不需要交接"})
            to = str(args.get("to") or "").strip()
            to = (team.resolve(to, aid) or to) if to else ""
            st = team.token_status(aid)
            reason = str(args.get("reason") or "") or ("token 快用完（" + team._fmt_tokens(st) + "）" if st else "")
            new = team.leader_failover(aid, str(args.get("task") or ""), reason, to=to, voluntary=True)
            if not new:
                return out({"ok": False, "error": "找不到可以接手的隊友（都卡住了或沒有隊友）；請精簡收尾"})
            return out({"ok": True, "new_leader": team.members[new].name,
                        "note": "已交接，新組長會帶著目前進度繼續；請簡短告訴使用者交給了誰，然後結束這一輪，不要再繼續做。"})
        if name == "take_over_work":
            target = team.resolve(str(args.get("agent_id") or ""), aid) or str(args.get("agent_id") or "")
            to = str(args.get("to") or "me").strip()
            if to not in ("me", ""):
                to = team.resolve(to, aid) or to
            return out(team.take_over(aid, target, to or "me", str(args.get("note") or "")))
        if name == "wait_teammate":
            from . import team_dispatch as _td
            return out(await _td.wait_teammate(
                aid,
                int(args.get("step") or 1),
                timeout=float(args.get("timeout") or 300),
            ))
        if name == "send_to_agent":
            to = team.resolve(str(args.get("to", "")), aid)
            if to is None:
                return out({"ok": False, "error": f"找不到代理：{args.get('to')}；先用 list_team 查名字"})
            return out(team.send(aid, to, str(args.get("message", ""))))
        if name == "list_team":
            return out(team.describe(aid))
    except Exception as e:
        return out({"ok": False, "error": f"{type(e).__name__}: {e}"})
    return out({"ok": False, "error": f"未知的團隊工具：{name}"})
