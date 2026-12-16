"""輸入防火牆（Syntra 這一側）：AI 要動滑鼠鍵盤時「上膛」，使用者一碰就即時攔下 AI 的模擬輸入。

真正擋輸入的是 core/physical_input_helper.py 的低階掛勾（獨立程序，在 Windows 把輸入送出去之前就決定），
所以就算 Syntra 主程式正忙、還沒發現使用者回來，AI 的點擊／按鍵／移動也不會落到使用者的畫面上。

- arm()：通過「可以用畫面」關卡時呼叫（DesktopController.wait_for_safe_foreground_slot）。
- tool_scope()：包住每一次工具執行；最外層工具結束就 disarm，平常不攔任何人的模擬輸入
  （例如使用者自己的螢幕小鍵盤、巨集軟體）。
- tripped()：上膛後使用者接手了沒——Python 端的迴圈用它即時停手，搶焦點前也先問 may_take_focus()。
- install_blockable_cursor_moves()：pynput 移動游標原本用 SetCursorPos（掛勾看不到、擋不了），
  改成 SendInput 絕對座標，讓游標移動也一樣可以被即時攔下。
"""
from __future__ import annotations

import contextlib
import ctypes
import threading
from ctypes import wintypes
from typing import Any, Dict

_lock = threading.Lock()
_depth = 0


def _monitor():
    try:
        from core.test_session_guard import PhysicalInputMonitor
        return PhysicalInputMonitor._inst
    except Exception:
        return None


_indicator = False
INDICATOR_LEAD = 0.6     # 畫面上亮起徵用邊框後，先等這麼久再動手，讓使用者看得到


def register_indicator() -> None:
    """介面有「徵用畫面」邊框可以亮（ui/takeover_glow.py）。"""
    global _indicator
    _indicator = True


def arm(lease_seconds: float = 300.0) -> bool:
    """上膛；回傳 True 代表這次是「新徵用」（原本沒在上膛中）。"""
    m = _monitor()
    if m is None:
        return False
    fresh = not m.firewall_status().get("armed")
    return bool(m.arm(lease_seconds)) and fresh


def lead_seconds(fresh: bool) -> float:
    """新徵用畫面、而且有邊框可以亮時，先等邊框亮起來再動手。"""
    return INDICATOR_LEAD if (fresh and _indicator) else 0.0


def disarm() -> None:
    m = _monitor()
    if m is not None:
        m.disarm()


def status() -> Dict[str, Any]:
    m = _monitor()
    if m is None:
        return {"ok": False, "armed": False, "tripped": False, "blocked": 0, "trip_kind": ""}
    return m.firewall_status()


def tripped() -> bool:
    """上膛後使用者是否親手碰了滑鼠鍵盤（是的話 AI 的輸入已在 Windows 層被擋下）。"""
    try:
        return bool(status().get("tripped"))
    except Exception:
        return False


def may_take_focus() -> bool:
    """搶前景（SetForegroundWindow）之前問一下：使用者已經接手就不要把視窗拉到他面前。"""
    return not tripped()


@contextlib.contextmanager
def tool_scope():
    """包住一次工具執行；巢狀／同時執行的工具全部結束時才解除上膛。"""
    global _depth
    with _lock:
        _depth += 1
    try:
        yield
    finally:
        with _lock:
            _depth -= 1
            last = _depth <= 0
            if last:
                _depth = 0
        if last:
            disarm()


# ---------------- 讓游標移動也能被攔下
_u32 = ctypes.WinDLL("user32", use_last_error=True)


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("pad", ctypes.c_byte * 32)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


_u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
_u32.SendInput.restype = wintypes.UINT
_u32.GetSystemMetrics.argtypes = [ctypes.c_int]
_u32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]

MOUSEEVENTF_MOVE, MOUSEEVENTF_ABSOLUTE, MOUSEEVENTF_VIRTUALDESK = 0x0001, 0x8000, 0x4000


def normalize(x: int, y: int, vx: int, vy: int, vw: int, vh: int):
    """像素 → SendInput 絕對座標（0..65535），用無條件進位讓 Windows 換算回來剛好落在同一個像素。"""
    nx = ((x - vx) * 65536 + vw - 1) // max(1, vw)
    ny = ((y - vy) * 65536 + vh - 1) // max(1, vh)
    return max(0, min(65535, nx)), max(0, min(65535, ny))


def move_cursor(x: int, y: int) -> bool:
    """移動游標（可被輸入防火牆攔下）。使用者已接手就不動，回傳 False。"""
    m = _monitor()
    if m is None or not m.firewall_ok:
        _u32.SetCursorPos(int(x), int(y))
        return True
    if tripped():
        return False
    vx, vy = _u32.GetSystemMetrics(76), _u32.GetSystemMetrics(77)
    vw, vh = _u32.GetSystemMetrics(78), _u32.GetSystemMetrics(79)
    nx, ny = normalize(int(x), int(y), vx, vy, vw, vh)
    i = _INPUT(type=0)
    i.u.mi = _MOUSEINPUT(nx, ny, 0, MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, 0, 0)
    _u32.SendInput(1, ctypes.byref(i), ctypes.sizeof(_INPUT))
    return True


_patched = False


def install_blockable_cursor_moves() -> None:
    global _patched
    if _patched:
        return
    try:
        from pynput.mouse import _win32
    except Exception:
        return

    def _position_set(self, pos):
        x, y = int(pos[0]), int(pos[1])
        if move_cursor(x, y):
            self._emit("on_move", x, y, True)
    _win32.Controller._position_set = _position_set
    _patched = True
