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
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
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
        """連到這個代理的工具節點內容，加進它每一輪的提示。"""
        items = [t.context_text() for t in self.tools_of(agent_id)]
        if not items:
            return ""
        return "[使用者在畫布上連給你的工具與資料：]\n" + "\n\n".join(items) + "\n"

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

            # 保留原本換行風格（CRLF / LF）與 UTF-8 編碼
            uses_crlf = b"\r\n" in raw_bytes
            try:
                content = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                content = raw_bytes.decode("utf-8", errors="replace")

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
                tmp_path.write_bytes(final_text.encode("utf-8"))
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
        prompt = (
            f"[你是 {parent_name} 開的子代理「{name}」。完成下面的工作後，直接給出精簡、可交付的結果；"
            f"需要回報進度或與同隊兄弟子代理協調同一份檔案時，可用 `board_read` / `board_post` 或 `send_to_agent`。]"
            f"{scope_block}\n\n{task}"
        )
        sent = self._ask(child, prompt)
        self._emit("spawned", parent_id=parent_id, agent_id=child)
        return {"ok": bool(sent), "agent_id": child, "name": name, "target_files": clean_files, "ownership": clean_owner,
                "note": "子代理已在背景開始工作（已登記共享看板分工）；用 wait_subagents 等結果"}

    async def wait(self, agent_ids: List[str], timeout: float) -> Dict[str, Any]:
        if self._status is None:
            return {"ok": False, "error": "目前環境不支援子代理"}
        deadline = time.time() + max(5.0, min(float(timeout or 300), WAIT_LIMIT_SECONDS))
        await asyncio.sleep(1.0)
        while True:
            states = {aid: self._status(aid) for aid in agent_ids}
            running = [a for a, (st, _) in states.items() if st == "RUNNING"]
            if not running or time.time() >= deadline:
                break
            await asyncio.sleep(1.5)
        results = []
        for aid, (st, last) in states.items():
            name = self.members[aid].name if aid in self.members else aid
            results.append({"agent_id": aid, "name": name, "status": st, "result": (last or "")[:6000]})
        return {"ok": not running, "timed_out": bool(running), "results": results}

    def send(self, from_id: str, to_id: str, text: str) -> Dict[str, Any]:
        if self._ask is None:
            return {"ok": False, "error": "目前環境不支援代理間傳訊"}
        if not self.can_talk(from_id, to_id):
            return {"ok": False, "error": "你們之間沒有串線（主代理與自己的子代理、或被使用者拖線串起來的代理才能互傳）"}
        sender = self.members[from_id].name if from_id in self.members else from_id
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
         "ownership": {"type": "string", "description": "此子代理負責的函式、類別或區塊範圍（例：'parse_args 與驗證區塊'）"}},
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
    {"name": "wait_subagents",
     "description": "等待子代理完成並取回它們的最終結果。",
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
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"list_team", "board_read", "wait_teammate"}


async def run_tool(name: str, args: Dict[str, Any], brain, session_id: str) -> Tuple[str, Optional[str]]:
    aid = team.agent_for_session(session_id)

    def out(obj) -> Tuple[str, Optional[str]]:
        return json.dumps(obj, ensure_ascii=False), None

    if aid is None:
        return out({"ok": False, "error": "這個對話不屬於任何代理（例如背景工作），無法使用團隊工具"})
    try:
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
                target_files=list(args.get("target_files") or []),
                ownership=str(args.get("ownership") or ""),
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
                files=list(args.get("files") or []),
                region=str(args.get("region") or ""),
                release=bool(args.get("release", False)),
            ))
        if name == "board_read":
            return out(team.board_read(limit=int(args.get("limit") or 20)))
        if name == "wait_subagents":
            ids = [team.resolve(str(x), aid) or str(x) for x in (args.get("agent_ids") or [])] or team.children(aid)
            if not ids:
                return out({"ok": False, "error": "你目前沒有子代理"})
            return out(await team.wait(ids, float(args.get("timeout") or 300)))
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
