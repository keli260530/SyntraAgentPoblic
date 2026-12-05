# -*- coding: utf-8 -*-
"""真的要用實體滑鼠鍵盤的那一刻才排隊。

多代理同時工作時，無障礙（UIA）的背景操作——Invoke／Toggle／Select 按鈕、ValuePattern 直接填字——
不會移動滑鼠、也不用搶前景視窗，可以好幾個代理同時做。只有元件不支援背景操作、
必須退回「實體點一下／實體打字」時，才需要跟其他代理輪流用那唯一一組滑鼠鍵盤。

執行工具的那一層（agent_turn）用 `use_hook()` 放一個「排隊拿桌面」的函式；
底層真正要送出實體輸入的地方包一層 `with real_input():`。沒放 hook（單一代理、測試）時什麼都不做。
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Callable, ContextManager, Iterator, Optional

Hook = Callable[[], ContextManager[None]]
_HOOK: contextvars.ContextVar[Optional[Hook]] = contextvars.ContextVar("syntra_real_input_hook", default=None)


@contextmanager
def use_hook(hook: Optional[Hook]) -> Iterator[None]:
    """在目前的非同步任務範圍內設定 hook（asyncio.to_thread 會把它帶進工作執行緒）。"""
    token = _HOOK.set(hook)
    try:
        yield
    finally:
        _HOOK.reset(token)


@contextmanager
def real_input() -> Iterator[None]:
    """包住「送出實體滑鼠／鍵盤輸入」的那幾行：有 hook 就先排隊拿到桌面，做完馬上還。"""
    hook = _HOOK.get()
    if hook is None:
        yield
        return
    with hook():
        yield
