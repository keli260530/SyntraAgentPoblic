# -*- coding: utf-8 -*-
"""
Process Utilities for Silent Background Execution
落實 OOP 與模組化：集中管理所有 Windows 子進程之後台靜默執行。
確保所有後台進程（網路防禦、安全排查、日誌審計、系統修復等）100% 靜默運行，
絕不在前端彈出任何命令提示字元 (cmd.exe / powershell.exe / conhost) 黑色視窗。
"""

import os
import subprocess
import sys
from typing import Any, Dict, List, Optional, Union


def get_silent_windows_flags() -> tuple[int, Optional[subprocess.STARTUPINFO]]:
    """
    返回徹底壓制 Windows 命令提示字元黑框的雙重保險旗標：
    1. CREATE_NO_WINDOW (0x08000000)
    2. STARTUPINFO (STARTF_USESHOWWINDOW + SW_HIDE)
    """
    creationflags = 0
    startupinfo = None

    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0x08000000
        startupinfo = subprocess.STARTUPINFO()
        # STARTF_USESHOWWINDOW + STARTF_FORCEOFFFEEDBACK (0x80)：壓制黑框並避免滑鼠游標出現「忙碌藍圈」
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW | 0x00000080
        startupinfo.wShowWindow = 0  # SW_HIDE

    return creationflags, startupinfo


def silent_run(
    cmd: Union[str, List[str]],
    timeout: Optional[float] = None,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    check: bool = False,
    input_text: Optional[str] = None,
) -> subprocess.CompletedProcess:
    """
    以完全靜默的背景模式執行命令，絕不彈出命令提示字元視窗。
    """
    c_flags, s_info = get_silent_windows_flags()

    # 如果傳入純字串且未顯式指定 shell，在 Windows 下使用列表避免多餘的 cmd 衍生
    kwargs: Dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "cwd": cwd,
        "env": env,
        "check": check,
        "input": input_text,
    }

    if sys.platform == "win32":
        kwargs["creationflags"] = c_flags
        kwargs["startupinfo"] = s_info

    return subprocess.run(cmd, **kwargs)


def silent_popen(
    cmd: Union[str, List[str]],
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    stdout: Any = subprocess.PIPE,
    stderr: Any = subprocess.PIPE,
    stdin: Any = None,
    text: bool = True,
    close_fds: bool = True,
) -> subprocess.Popen:
    """
    以完全靜默的背景模式啟動子進程。
    """
    c_flags, s_info = get_silent_windows_flags()

    kwargs: Dict[str, Any] = {
        "cwd": cwd,
        "env": env,
        "stdout": stdout,
        "stderr": stderr,
        "stdin": stdin,
        "close_fds": close_fds,
    }

    if text:
        kwargs["text"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"

    if sys.platform == "win32":
        kwargs["creationflags"] = c_flags
        kwargs["startupinfo"] = s_info

    return subprocess.Popen(cmd, **kwargs)


from contextlib import contextmanager


def ensure_dpi_aware() -> int:
    """宣告本程序「每個螢幕各自的 DPI 感知（Per-Monitor V2）」，讓多螢幕混合縮放截圖與點擊座標一致。
    若先前僅被設為 System-Aware (1) 且尚未建立視窗，仍會嘗試升級至 Per-Monitor V2 (2)。"""
    if sys.platform != "win32":
        return -1
    try:
        import ctypes
        shcore = ctypes.windll.shcore
        level = ctypes.c_int(0)
        shcore.GetProcessDpiAwareness(0, ctypes.byref(level))
        if level.value >= 2:
            return level.value
        try:  # Windows 10 1703+：Per-Monitor V2（最準，支援副螢幕混合縮放）
            if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return 2
        except Exception:
            pass
        if level.value:
            return level.value
        try:  # Windows 8.1+
            shcore.SetProcessDpiAwareness(2)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()  # Windows 7/8
        shcore.GetProcessDpiAwareness(0, ctypes.byref(level))
        return level.value
    except Exception:
        return 0


@contextmanager
def per_monitor_dpi_context():
    """執行緒級別臨時切換為 Per-Monitor V2 DPI 座標系：
    即使宿主（如先啟動的 QApplication）將行程鎖在 System-Aware (1)，
    仍能確保當前執行緒內的 GetCursorPos / SetCursorPos / GetWindowRect 使用真實實體像素。"""
    if sys.platform != "win32":
        yield
        return
    prev = None
    set_fn = None
    try:
        import ctypes
        user32 = ctypes.windll.user32
        set_fn = getattr(user32, "SetThreadDpiAwarenessContext", None)
        if set_fn is not None:
            set_fn.argtypes = [ctypes.c_void_p]
            set_fn.restype = ctypes.c_void_p
            prev = set_fn(ctypes.c_void_p(-4))
    except Exception:
        prev = None
    try:
        yield
    finally:
        if prev and set_fn is not None:
            try:
                set_fn(ctypes.c_void_p(prev))
            except Exception:
                pass


def is_window_uipi_blocked(hwnd: int) -> bool:
    """偵測目標視窗是否以系統管理員權限執行而本程序為一般權限（Windows UIPI 會靜默丟棄 SendInput）。"""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        advapi32 = ctypes.windll.advapi32
        user32 = ctypes.windll.user32

        def _pid_elevated(pid: int) -> Optional[bool]:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            TOKEN_QUERY = 0x0008
            TokenElevation = 20
            h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not h_proc:
                return True if kernel32.GetLastError() == 5 else None
            try:
                h_tok = wintypes.HANDLE()
                if not advapi32.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(h_tok)):
                    return None
                try:
                    elev = wintypes.DWORD(0)
                    ret_len = wintypes.DWORD(0)
                    if advapi32.GetTokenInformation(
                        h_tok, TokenElevation, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len)
                    ):
                        return bool(elev.value)
                    return None
                finally:
                    kernel32.CloseHandle(h_tok)
            finally:
                kernel32.CloseHandle(h_proc)

        self_elev = _pid_elevated(os.getpid())
        if self_elev is True:
            return False
        target_pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(target_pid))
        if not target_pid.value or target_pid.value == os.getpid():
            return False
        return _pid_elevated(target_pid.value) is True
    except Exception:
        return False
