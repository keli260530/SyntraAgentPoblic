"""不搶使用者畫面：AI 需要動到滑鼠鍵盤、畫面，而使用者正在用電腦時，要怎麼做。

三種做法（使用者選，可記住；也可以在設定裡固定）：
- ghost：改在看不見的背景桌面做（ghost_* 工具），不動使用者的滑鼠和畫面
- wait ：等使用者離開電腦（一段時間沒親手操作）再做
- now  ：使用者暫時讓出電腦，現在直接做（途中使用者一動手還是會立刻停）

policy 預設 "ask"：第一次遇到就問；沒勾記住的話，這次的選擇在 SESSION_TTL 內沿用，不會一直跳出來。
沒有介面可以問（無頭、沒人回答、逾時）就當成 wait——寧可慢，也不搶使用者的畫面。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

SETTING_KEY = "screen_yield_mode"
MODES = ("ask", "ghost", "wait", "now")
CHOICES = ("ghost", "wait", "now")
LABELS = {
    "ask": "每次詢問",
    "ghost": "改在背景桌面做（不搶畫面）",
    "wait": "等我離開電腦再做",
    "now": "現在直接做（我暫時讓出電腦）",
}
SESSION_TTL = 600.0     # 沒勾「記住」時，這次的選擇沿用 10 分鐘
ASK_TIMEOUT = 90.0
WAIT_MAX = 120.0        # 選「等我離開」時最多等幾秒，等不到就把工作交回 AI 改用背景方式


def wait_max() -> float:
    import os
    try:
        return float(os.environ.get("SYNTRA_SCREEN_YIELD_WAIT_MAX", WAIT_MAX))
    except ValueError:
        return WAIT_MAX

GHOST_GUIDE = ("使用者正在用電腦，並選擇讓你在「背景桌面」做：請改用 ghost_launch_app 開程式、"
               "ghost_inspect_window 看畫面、ghost_click／ghost_type／ghost_key 操作，完成後用 ghost_close_app 正常關閉。"
               "不能放進背景桌面的程式（市集版、瀏覽器、使用者已開著的）改用 ui_invoke／ui_type、直接讀寫檔案，"
               "網頁用 browser_* 工具；都不行就告訴使用者等他離開再做。")
WAIT_GUIDE = ("使用者正在用電腦，選擇等他離開再做，但等了一段時間他還在用。請先用不佔畫面的方式繼續"
              "（ui_invoke／ui_type、讀寫檔案、背景指令、browser_*），需要畫面的步驟留到最後，告訴使用者稍後再做。")

Asker = Callable[[Dict[str, Any]], Awaitable[Optional[Tuple[str, bool]]]]


class ScreenYield:
    def __init__(self) -> None:
        self.settings_manager = None
        self._asker: Optional[Asker] = None
        self._session: Optional[Tuple[str, float]] = None
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop = None

    # ---- 設定
    def bind(self, settings_manager) -> None:
        self.settings_manager = settings_manager

    def register_asker(self, fn: Optional[Asker]) -> None:
        """介面註冊「怎麼問使用者」：async fn(info) → (choice, remember) 或 None（沒回答）。"""
        self._asker = fn

    def policy(self) -> str:
        try:
            v = str((self.settings_manager.get(SETTING_KEY) if self.settings_manager else "") or "ask")
        except Exception:
            v = "ask"
        return v if v in MODES else "ask"

    def set_policy(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"不認得的模式：{mode}")
        self._session = None
        if self.settings_manager is not None:
            self.settings_manager.set(SETTING_KEY, mode)

    def session_choice(self) -> Optional[str]:
        if self._session and time.monotonic() - self._session[1] < SESSION_TTL:
            return self._session[0]
        return None

    def reset_session(self) -> None:
        self._session = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock, self._lock_loop = asyncio.Lock(), loop
        return self._lock

    # ---- 決定
    async def decide(self, action: str = "", app: str = "") -> str:
        """回傳 ghost / wait / now。同時有好幾個動作在等時只問一次。"""
        p = self.policy()
        if p != "ask":
            return p
        hit = self.session_choice()
        if hit:
            return hit
        async with self._get_lock():
            hit = self.session_choice()   # 排隊期間別的動作已經問過了
            if hit:
                return hit
            if self._asker is None:
                return "wait"
            info = {"action": action, "app": app, "choices": [(c, LABELS[c]) for c in CHOICES],
                    "title": "Syntra 需要用到畫面",
                    "message": (f"Syntra 接下來要{action or '操作畫面'}，但偵測到您正在使用電腦。要怎麼做？"
                                "（選「現在直接做」後，您一碰滑鼠鍵盤它還是會立刻停下。）")}
            try:
                res = await asyncio.wait_for(self._asker(info), timeout=ASK_TIMEOUT)
            except Exception:
                res = None
            if not res or res[0] not in CHOICES:
                return "wait"
            choice, remember = res[0], bool(res[1])
            if remember:
                try:
                    self.set_policy(choice)
                except Exception:
                    pass
            self._session = (choice, time.monotonic())
            return choice


screen_yield = ScreenYield()
