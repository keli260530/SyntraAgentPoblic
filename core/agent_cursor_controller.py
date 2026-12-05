# -*- coding: utf-8 -*-
"""
core/agent_cursor_controller.py
===============================
Agent 專屬游標狀態機與跨執行緒事件控制器 (OOP Agent Dedicated Cursor Controller)

設計特點：
1. 核心與 UI 完全解耦 (Observer / Pub-Sub)：Core 層不依賴 PyQt5，在無頭伺服器、背景排程或單元測試環境
   皆可零開銷運行；當桌面 UI 啟動時，由 `ui.agent_cursor_overlay.AgentCursorOverlay` 訂閱事件即時渲染。
2. 多代理身分感知 (`contextvars`)：與多代理桌面互斥鎖協作，自動在游標徽章標示目前操控畫面的代理名稱與目標。
3. 雙模態視覺回饋：同時支援實體滑鼠軌跡（Move / Click / Drag / Scroll）與無障礙 UIA 原生操作目標框標示。
"""
from __future__ import annotations

import contextvars
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

_ACTIVE_AGENT_NAME: contextvars.ContextVar[str] = contextvars.ContextVar(
    "syntra_active_cursor_agent", default="Syntra"
)


@dataclass(frozen=True)
class AgentCursorEvent:
    """單一專屬游標視覺事件（座標皆為虛擬桌面實體螢幕像素）。"""
    kind: str  # move | click | double_click | right_click | scroll | drag | type | uia | hide
    x: int = 0
    y: int = 0
    agent_name: str = "Syntra"
    label: str = ""
    rect: Optional[Tuple[int, int, int, int]] = None  # (left, top, right, bottom) 供 UIA 目標框高亮
    timestamp: float = 0.0


CursorListener = Callable[[AgentCursorEvent], None]


class AgentCursorController:
    """管理 Agent 專屬游標的狀態、訂閱者與動作事件派發。"""

    def __init__(self, enabled: bool = True):
        self._enabled = bool(enabled)
        self._lock = threading.RLock()
        self._listeners: List[CursorListener] = []
        self._last_pos: Tuple[int, int] = (0, 0)
        self._last_event: Optional[AgentCursorEvent] = None
        self._default_agent_name: str = "Syntra"

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = bool(value)
        if not self._enabled:
            self.hide()

    @property
    def last_position(self) -> Tuple[int, int]:
        return self._last_pos

    @property
    def last_event(self) -> Optional[AgentCursorEvent]:
        return self._last_event

    def current_agent_name(self) -> str:
        return _ACTIVE_AGENT_NAME.get() or self._default_agent_name

    @contextmanager
    def bind_agent(self, agent_name: str):
        """在當前非同步任務／執行緒範圍內綁定正在操作桌面的代理名稱。"""
        clean = (agent_name or "").strip() or self._default_agent_name
        token = _ACTIVE_AGENT_NAME.set(clean)
        with self._lock:
            prev_default = self._default_agent_name
            self._default_agent_name = clean
        try:
            yield self
        finally:
            with self._lock:
                self._default_agent_name = prev_default
            try:
                _ACTIVE_AGENT_NAME.reset(token)
            except Exception:
                pass

    def subscribe(self, listener: CursorListener) -> None:
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def unsubscribe(self, listener: CursorListener) -> None:
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def _dispatch(self, event: AgentCursorEvent) -> None:
        with self._lock:
            if event.kind != "hide":
                self._last_pos = (event.x, event.y)
            self._last_event = event
            if not self._enabled and event.kind != "hide":
                return
            listeners = list(self._listeners)
        for fn in listeners:
            try:
                fn(event)
            except Exception:
                pass

    def emit_move(self, x: int, y: int, label: str = "") -> None:
        self._dispatch(AgentCursorEvent(
            kind="move",
            x=int(x),
            y=int(y),
            agent_name=self.current_agent_name(),
            label=(label or "").strip()[:48],
            timestamp=time.monotonic(),
        ))

    def emit_click(
        self,
        x: int,
        y: int,
        *,
        button: str = "left",
        double: bool = False,
        label: str = "",
    ) -> None:
        if double:
            kind = "double_click"
            action_tag = "雙擊"
        elif str(button).lower() == "right":
            kind = "right_click"
            action_tag = "右鍵"
        else:
            kind = "click"
            action_tag = "點擊"
        text = f"{action_tag}：{label.strip()}" if (label or "").strip() else action_tag
        self._dispatch(AgentCursorEvent(
            kind=kind,
            x=int(x),
            y=int(y),
            agent_name=self.current_agent_name(),
            label=text[:48],
            timestamp=time.monotonic(),
        ))

    def emit_scroll(self, x: int, y: int, direction: str = "down", amount: int = 3) -> None:
        arrows = {"up": "↑", "down": "↓", "left": "←", "right": "→"}
        arr = arrows.get((direction or "down").lower(), "↕")
        self._dispatch(AgentCursorEvent(
            kind="scroll",
            x=int(x),
            y=int(y),
            agent_name=self.current_agent_name(),
            label=f"滾輪 {arr}×{amount}",
            timestamp=time.monotonic(),
        ))

    def emit_drag(self, x: int, y: int, phase: str = "drag", label: str = "") -> None:
        self._dispatch(AgentCursorEvent(
            kind="drag",
            x=int(x),
            y=int(y),
            agent_name=self.current_agent_name(),
            label=(label or ("拖曳起點" if phase == "start" else "拖曳中"))[:48],
            timestamp=time.monotonic(),
        ))

    def emit_type(self, x: Optional[int] = None, y: Optional[int] = None, label: str = "") -> None:
        px, py = (int(x), int(y)) if (x is not None and y is not None) else self._last_pos
        desc = f"輸入：{label.strip()}" if (label or "").strip() else "鍵盤輸入中"
        self._dispatch(AgentCursorEvent(
            kind="type",
            x=px,
            y=py,
            agent_name=self.current_agent_name(),
            label=desc[:48],
            timestamp=time.monotonic(),
        ))

    def emit_uia_target(
        self,
        rect: Tuple[int, int, int, int],
        action: str = "無障礙觸發",
        name: str = "",
    ) -> None:
        l, t, r, b = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        cx, cy = (l + r) // 2, (t + b) // 2
        caption = f"{action}：{name.strip()}" if (name or "").strip() else action
        self._dispatch(AgentCursorEvent(
            kind="uia",
            x=cx,
            y=cy,
            agent_name=self.current_agent_name(),
            label=caption[:48],
            rect=(l, t, r, b),
            timestamp=time.monotonic(),
        ))

    def hide(self) -> None:
        self._dispatch(AgentCursorEvent(
            kind="hide",
            x=self._last_pos[0],
            y=self._last_pos[1],
            agent_name=self.current_agent_name(),
            timestamp=time.monotonic(),
        ))


# 全域單例控制器
agent_cursor = AgentCursorController()
