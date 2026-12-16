# -*- coding: utf-8 -*-
"""
core/ghost_desktop_worker.py
============================
幽靈虛擬桌面執行器 (Ghost Desktop Worker) 與零焦點背景 GUI 自動化引擎

核心設計原則：
1. 物件導向與執行緒隔離 (`_DedicatedGhostThread`)：
   Win32 `SetThreadDesktop` 嚴格禁止在已建立任何視窗或訊息佇列鉤子的執行緒（如 PyQt5 主執行緒）呼叫，
   否則會拋出 `ERROR_BUSY (170)`。本模組封裝專屬無視窗常駐工作執行緒，所有跨桌面枚舉、PrintWindow 擷取、
   控制項結構解析與背景訊息派發皆於該純淨執行緒內安全切換並自動還原桌面控制代碼。
2. 零寫死與跨環境優雅降級：
   動態透過 `app_discovery_and_launcher` 解析本機任意軟體路徑，不寫死任何特定軟體清單或步驟；
   若執行於受限容器或無權限建立次級桌面之環境，`is_available()` 自動回傳 `False` 並提供清楚降級原因。
3. 零物理干擾、零剪貼簿污染、嚴格遵守權限與資安紅線：
   點擊與輸入全數透過幽靈桌面內部視窗訊息 (`WM_MOUSEMOVE` / `WM_LBUTTONDOWN` / `WM_CHAR`) 與 UIA 完成，
   絕不移動使用者主螢幕滑鼠、絕不覆寫全域剪貼簿，且所有工具皆強制通過應用程式允許清單與 `SecurityGuard`。
"""
from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import json
import os
import queue
import shlex
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import psutil
import win32api
import win32con
import win32event
import win32gui
import win32process
import win32service
import win32ui
from PIL import Image

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# Win32 桌面權限常數
DESKTOP_READOBJECTS = 0x0001
DESKTOP_CREATEWINDOW = 0x0002
DESKTOP_CREATEMENU = 0x0004
DESKTOP_HOOKCONTROL = 0x0020
DESKTOP_JOURNALRECORD = 0x0008
DESKTOP_JOURNALPLAYBACK = 0x0010
DESKTOP_ENUMERATE = 0x0040
DESKTOP_WRITEOBJECTS = 0x0080
DESKTOP_SWITCHDESKTOP = 0x0100
GENERIC_ALL = 0x10000000

DESKTOP_ALL_ACCESS = (
    DESKTOP_READOBJECTS
    | DESKTOP_CREATEWINDOW
    | DESKTOP_CREATEMENU
    | DESKTOP_HOOKCONTROL
    | DESKTOP_JOURNALRECORD
    | DESKTOP_JOURNALPLAYBACK
    | DESKTOP_ENUMERATE
    | DESKTOP_WRITEOBJECTS
    | DESKTOP_SWITCHDESKTOP
    | win32con.STANDARD_RIGHTS_REQUIRED
)

PW_RENDERFULLCONTENT = 0x00000002
WM_PRINT = 0x0317
PRF_NONCLIENT = 0x00000002
PRF_CLIENT = 0x00000004
PRF_ERASEBKGND = 0x00000008
PRF_CHILDREN = 0x00000010
CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002
SMTO_ABORTIFHUNG = 0x0002

_NOISE_TITLES = frozenset({
    "",
    "Default IME",
    "MSCTFIME UI",
    "Program Manager",
    "Microsoft Text Input Application",
})

_CONSOLE_SHELL_PREFIXES = ("cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe")


def _makelparam(low: int, high: int) -> int:
    return ((int(high) & 0xFFFF) << 16) | (int(low) & 0xFFFF)


def _is_pure_black_image(img: Image.Image) -> bool:
    try:
        thumb = img.convert("L").resize((48, 32), Image.Resampling.NEAREST)
        return thumb.getextrema() == (0, 0)
    except Exception:
        return False


class _DedicatedGhostThread:
    """
    純淨無 GUI 視窗之專屬常駐幽靈桌面工作執行緒。
    在執行緒啟動的第一時間（尚未初始化 COM、GDI 或建立任何隱藏 OLE 視窗之前）一次性綁定 `SetThreadDesktop(h_desk)`，
    並採用 `COINIT_MULTITHREADED (0x0)` 避免 UIAutomation STA 建立隱藏 `OleMainThreadWndClass` 視窗，
    從根源徹底杜絕後續任何操作觸發 `ERROR_BUSY (170)`。
    """

    def __init__(self, name: str = "Syntra-GhostDesktopThread") -> None:
        self._name = name
        self._tasks: "queue.Queue[Optional[Tuple[Callable[..., Any], tuple, dict, queue.Queue]]]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._bound_desk_handle: Optional[int] = None
        self._ready_evt = threading.Event()
        self._bind_error: Optional[Exception] = None
        self._lock = threading.Lock()

    def _ensure_started(self, h_desk: Any) -> None:
        desk_id = int(h_desk) if h_desk is not None else 0
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._bound_desk_handle == desk_id:
                return
            if self._thread is not None and self._thread.is_alive():
                self._tasks.put(None)
                self._thread.join(timeout=1.5)
            self._ready_evt.clear()
            self._bind_error = None
            self._bound_desk_handle = desk_id
            self._thread = threading.Thread(
                target=self._worker_loop,
                args=(h_desk,),
                name=self._name,
                daemon=True,
            )
            self._thread.start()
        self._ready_evt.wait(timeout=3.0)
        if self._bind_error is not None:
            raise self._bind_error

    def _worker_loop(self, h_desk: Any) -> None:
        try:
            if h_desk is not None:
                h_desk.SetThreadDesktop()
        except Exception as exc:
            self._bind_error = exc
            self._ready_evt.set()
            return

        co_inited = False
        try:
            ctypes.windll.ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED：不建立隱藏 STA OLE 視窗
            co_inited = True
        except Exception:
            pass

        self._ready_evt.set()
        try:
            while True:
                item = self._tasks.get()
                if item is None:
                    break
                fn, args, kwargs, reply_q = item
                try:
                    val = fn(*args, **kwargs)
                    reply_q.put((True, val))
                except Exception as exc:
                    reply_q.put((False, exc))
        finally:
            if co_inited:
                try:
                    ctypes.windll.ole32.CoUninitialize()
                except Exception:
                    pass

    def call(self, h_desk: Any, fn: Callable[..., Any], *args: Any, timeout: float = 10.0, **kwargs: Any) -> Any:
        self._ensure_started(h_desk)
        reply_q: "queue.Queue[Tuple[bool, Any]]" = queue.Queue(maxsize=1)
        self._tasks.put((fn, args, kwargs, reply_q))
        ok, payload = reply_q.get(timeout=timeout)
        if not ok:
            raise payload
        return payload

    def shutdown(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self._tasks.put(None)
                self._thread.join(timeout=1.5)
            self._thread = None
            self._bound_desk_handle = None


class GhostDesktopWorker:
    """
    隔離式 Win32 幽靈桌面管理器：
    提供背景程式啟動、視窗枚舉、WGC / PrintWindow 雙層無焦點畫面擷取、控制項樹解析與訊息級鍵鼠操控。
    """

    def __init__(self, desktop_name: str = "SyntraGhostDesktop"):
        self.desktop_name = desktop_name
        self.h_desk = None
        self.init_error: str = ""
        self._lock = threading.RLock()
        self._spawned_pids: Set[int] = set()
        self._known_hwnds: Set[int] = set()
        self._known_hwnds_ts: float = 0.0
        self._wgc_unsupported_hwnds: Set[int] = set()
        self._executor = _DedicatedGhostThread(name=f"GhostDesk-{desktop_name}")
        self._init_desktop()

    def _init_desktop(self) -> None:
        """建立或開啟獨立的 Win32 桌面控制代碼（受限環境下優雅降級不崩潰）。"""
        with self._lock:
            try:
                self.h_desk = win32service.OpenDesktop(
                    self.desktop_name,
                    0,
                    False,
                    DESKTOP_ALL_ACCESS,
                )
                self.init_error = ""
                return
            except Exception:
                pass
            try:
                self.h_desk = win32service.CreateDesktop(
                    self.desktop_name,
                    0,
                    DESKTOP_ALL_ACCESS,
                    None,
                )
                self.init_error = ""
            except Exception as exc:
                self.h_desk = None
                self.init_error = str(exc)

    def is_available(self) -> bool:
        if self.h_desk is None:
            self._init_desktop()
        return self.h_desk is not None

    @staticmethod
    def _looks_like_console_command(command_line: str) -> bool:
        cmd = (command_line or "").strip()
        if not cmd:
            return False
        try:
            parts = shlex.split(cmd, posix=False)
            first = (parts[0] if parts else cmd.split()[0]).strip("\"'").lower()
        except Exception:
            first = cmd.split()[0].strip("\"'").lower()
        base = os.path.basename(first)
        return base in _CONSOLE_SHELL_PREFIXES

    def run_process(
        self,
        command_line: str,
        working_dir: Optional[str] = None,
        wait_ms: Optional[int] = None,
        show_window: int = win32con.SW_SHOWNOACTIVATE,
        create_console: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        在幽靈桌面上啟動任何 GUI / CLI 程式，主桌面的物理滑鼠、鍵盤與前景焦點完全不受干擾。
        自動釋放核心進程與執行緒控制代碼（杜絕 Handle Leak）。
        """
        if not self.is_available():
            return {"success": False, "error": f"幽靈桌面無法在此環境建立：{self.init_error or '權限受限'}"}

        si = win32process.STARTUPINFO()
        si.dwFlags = win32process.STARTF_USESHOWWINDOW
        si.wShowWindow = int(show_window)
        si.lpDesktop = self.desktop_name

        use_console = self._looks_like_console_command(command_line) if create_console is None else bool(create_console)
        creation_flags = win32process.NORMAL_PRIORITY_CLASS
        if use_console:
            creation_flags |= win32process.CREATE_NEW_CONSOLE

        h_process = None
        h_thread = None
        try:
            h_process, h_thread, pid, tid = win32process.CreateProcess(
                None,
                command_line,
                None,
                None,
                False,
                creation_flags,
                None,
                working_dir or os.getcwd(),
                si,
            )
            if h_thread:
                try:
                    win32api.CloseHandle(h_thread)
                except Exception:
                    pass
                h_thread = None

            with self._lock:
                self._spawned_pids.add(int(pid))
                self._known_hwnds_ts = 0.0

            result: Dict[str, Any] = {
                "success": True,
                "pid": int(pid),
                "tid": int(tid),
                "desktop": self.desktop_name,
                "command": command_line,
            }

            if wait_ms is not None:
                wait_res = win32event.WaitForSingleObject(h_process, int(wait_ms))
                result["finished"] = wait_res == win32event.WAIT_OBJECT_0
                if result["finished"]:
                    result["exit_code"] = int(win32process.GetExitCodeProcess(h_process))

            return result
        except Exception as e:
            return {"success": False, "error": str(e)}
        finally:
            if h_thread:
                try:
                    win32api.CloseHandle(h_thread)
                except Exception:
                    pass
            if h_process:
                try:
                    win32api.CloseHandle(h_process)
                except Exception:
                    pass

    def enum_windows(self) -> List[int]:
        """透過專屬純淨執行緒枚舉該幽靈桌面中的所有頂層視窗 HWND（不觸發 ERROR_BUSY）。"""
        if not self.is_available():
            return []

        def _enum_impl() -> List[int]:
            hwnds: List[int] = []

            def _enum_proc(hwnd: int, _lparam: int) -> bool:
                if win32gui.IsWindow(hwnd):
                    hwnds.append(int(hwnd))
                return True

            win32gui.EnumWindows(_enum_proc, 0)
            return hwnds

        try:
            hwnds = self._executor.call(self.h_desk, _enum_impl, timeout=4.0)
            with self._lock:
                self._known_hwnds = set(hwnds)
                self._known_hwnds_ts = time.monotonic()
            return hwnds
        except Exception:
            return []

    def is_ghost_window(self, hwnd: int) -> bool:
        """高速判斷指定 HWND 是否屬於本幽靈桌面（含快取機制，支援 12 FPS 串流零阻塞查詢）。"""
        h = int(hwnd or 0)
        if h <= 0 or not self.h_desk:
            return False
        try:
            if not win32gui.IsWindow(h):
                with self._lock:
                    self._known_hwnds.discard(h)
                return False
        except Exception:
            return False

        now = time.monotonic()
        with self._lock:
            if h in self._known_hwnds:
                return True
            try:
                _, pid = win32process.GetWindowThreadProcessId(h)
                if int(pid) in self._spawned_pids:
                    self._known_hwnds.add(h)
                    return True
            except Exception:
                pass
            cache_fresh = (now - self._known_hwnds_ts) < 0.8

        if cache_fresh:
            return False
        hwnds = self.enum_windows()
        return h in set(hwnds)

    def get_windows_info(self, visible_only: bool = False) -> List[Dict[str, Any]]:
        """獲取幽靈桌面中所有可視或活動視窗的標題、類名、PID、尺寸與程序資訊。"""
        if not self.is_available():
            return []

        def _info_impl() -> List[Dict[str, Any]]:
            info_list: List[Dict[str, Any]] = []

            def _enum_proc(hwnd: int, _lparam: int) -> bool:
                if not win32gui.IsWindow(hwnd):
                    return True
                try:
                    title = (win32gui.GetWindowText(hwnd) or "").strip()
                    cls_name = win32gui.GetClassName(hwnd) or ""
                    is_visible = bool(win32gui.IsWindowVisible(hwnd))
                    if visible_only and not is_visible:
                        return True
                    if not (title or is_visible):
                        return True
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    rect = win32gui.GetWindowRect(hwnd)
                    w = max(0, int(rect[2] - rect[0]))
                    h = max(0, int(rect[3] - rect[1]))
                    proc_name = ""
                    if pid > 0:
                        try:
                            proc_name = psutil.Process(pid).name()
                        except Exception:
                            pass
                    info_list.append({
                        "hwnd": int(hwnd),
                        "title": title,
                        "class": cls_name,
                        "pid": int(pid),
                        "process_name": proc_name,
                        "visible": is_visible,
                        "is_minimized": bool(win32gui.IsIconic(hwnd)),
                        "desktop": self.desktop_name,
                        "rect": {
                            "left": int(rect[0]),
                            "top": int(rect[1]),
                            "right": int(rect[2]),
                            "bottom": int(rect[3]),
                            "width": w,
                            "height": h,
                        },
                    })
                except Exception:
                    pass
                return True

            win32gui.EnumWindows(_enum_proc, 0)
            return info_list

        try:
            items = self._executor.call(self.h_desk, _info_impl, timeout=5.0)
            with self._lock:
                self._known_hwnds = {int(it["hwnd"]) for it in items}
                self._known_hwnds_ts = time.monotonic()
            return items
        except Exception:
            return []

    def resolve_executable(self, target: str) -> Tuple[Optional[str], str, Optional[str]]:
        """
        動態解析使用者或 Agent 指定的任意軟體名稱／捷徑／執行檔路徑（零寫死軟體清單）。
        回傳 (executable_path, display_name, error_message)。
        """
        raw = (target or "").strip()
        if not raw:
            return None, "", "未提供要啟動的軟體名稱或路徑"

        # 1. 直接檔案路徑或系統 PATH 指令
        expanded = os.path.expandvars(os.path.expanduser(raw.strip("\"'")))
        if os.path.isfile(expanded):
            if expanded.lower().endswith(".lnk"):
                try:
                    from core.app_discovery_and_launcher import resolve_lnk_target
                    lnk_exe = resolve_lnk_target(expanded)
                    if lnk_exe and os.path.isfile(lnk_exe):
                        return lnk_exe, os.path.splitext(os.path.basename(expanded))[0], None
                except Exception:
                    pass
            return expanded, os.path.splitext(os.path.basename(expanded))[0], None

        which_hit = shutil.which(expanded) or (
            shutil.which(f"{expanded}.exe") if not expanded.lower().endswith(".exe") else None
        )
        if which_hit and os.path.isfile(which_hit):
            return which_hit, os.path.splitext(os.path.basename(which_hit))[0], None

        # 2. 透過動態本機軟體掃描器解析（不依賴任何固定寫死表）
        try:
            from core.app_discovery_and_launcher import resolve_app_launch_target, resolve_lnk_target
            info = resolve_app_launch_target(raw)
            if info:
                lt = str(info.get("launch_target") or "").strip()
                disp = str(info.get("name") or raw)
                if lt.lower().startswith("shell:appsfolder\\"):
                    return (
                        None,
                        disp,
                        f"「{disp}」屬於 Microsoft Store 封裝 UWP 應用（COM 啟動器），Windows 核心不支援將其強制掛載至次級幽靈桌面；請改用一般背景無障礙模式或桌面版執行檔。",
                    )
                if lt.lower().endswith(".lnk") and os.path.isfile(lt):
                    resolved = resolve_lnk_target(lt)
                    if resolved and os.path.isfile(resolved):
                        lt = resolved
                if lt and os.path.isfile(lt):
                    return lt, disp, None
                w_lt = shutil.which(lt) if lt else None
                if w_lt and os.path.isfile(w_lt):
                    return w_lt, disp, None
        except Exception:
            pass

        return None, raw, f"在本機找不到可於幽靈桌面直接啟動的執行檔：「{raw}」（請先透過 list_installed_software 確認名稱）"

    def unsuitable_reason(self, exe_path: str) -> str:
        """這個程式適不適合放進背景桌面？不適合就回傳原因（空字串＝可以）。
        - Microsoft Store 封裝版：Windows 不支援掛到次級桌面，或會共用使用者的資料。
        - 瀏覽器：會載入使用者的設定檔與上次的分頁，關閉時又會寫回去 → 請改用 Syntra 自己的 browser_* 工具。
        - 同一個程式已經在使用者的桌面上開著（含背景常駐）：多數程式只允許一份，新開的會跑回使用者桌面，
          或和使用者共用同一份資料，關閉時會影響使用者。"""
        low = (exe_path or "").lower()
        name = os.path.basename(low)
        if _is_packaged_path(low):
            return ("這是 Microsoft Store 封裝版程式，背景桌面開不起來（或會共用您的資料）。"
                    "請改用不佔畫面的 ui_* 工具，或等使用者離開電腦再用一般方式操作。")
        windir = os.environ.get("SystemRoot", r"C:\Windows").lower()
        if low.startswith(windir) and _has_store_alias(name):   # Windows 內建的轉接程式（記事本、小畫家）
            return ("這個程式在這台電腦上是 Microsoft Store 版（例如 Win11 記事本），會載入使用者的分頁與工作階段，"
                    "放進背景桌面可能影響使用者的內容。請改用不佔畫面的 ui_* 工具、直接讀寫檔案，或等使用者離開電腦。")
        if name in _BROWSER_EXES:
            return ("瀏覽器放進背景桌面會載入使用者自己的設定檔和分頁、關閉時還會寫回去；"
                    "網頁操作請改用 browser_* 工具（Syntra 專用瀏覽器，本來就在背景、不搶畫面）。")
        with self._lock:
            mine = set(self._spawned_pids)
        mine.add(os.getpid())
        try:   # 只看「在使用者桌面上有可見視窗」的同名程式（背景常駐、測試用的 python 不算）
            on_desk: Set[int] = set()

            def _cb(h, _):
                try:
                    if win32gui.IsWindowVisible(h) and win32gui.GetWindowText(h):
                        on_desk.add(win32process.GetWindowThreadProcessId(h)[1])
                except Exception:
                    pass
                return True
            win32gui.EnumWindows(_cb, None)   # 這個執行緒在使用者的預設桌面上
            for pid in on_desk - mine:
                try:
                    if (psutil.Process(pid).name() or "").lower() == name:
                        return (f"「{os.path.basename(exe_path)}」已經在使用者的桌面上開著（這類程式通常只允許一份），"
                                "放進背景桌面會跑回使用者畫面或共用同一份資料。請直接對已開著的視窗用 ui_* 工具在背景操作，"
                                "或等使用者離開電腦。")
                except Exception:
                    continue
        except Exception:
            pass
        return ""

    def launch_app(
        self,
        target: str,
        args: str = "",
        working_dir: Optional[str] = None,
        wait_window_sec: float = 6.0,
    ) -> Dict[str, Any]:
        """
        在隔離幽靈桌面啟動任意已授權 GUI 應用程式，並自動等待其主視窗就緒回傳 HWND。
        全程零焦點搶奪、零畫面閃爍，完全不影響使用者全螢幕遊戲或觀影。
        """
        if not self.is_available():
            return {"ok": False, "error": f"幽靈桌面不可用：{self.init_error or '權限受限'}"}

        exe_path, display_name, err = self.resolve_executable(target)
        if not exe_path:
            return {"ok": False, "error": err or f"無法解析軟體：{target}"}
        why_not = self.unsuitable_reason(exe_path)
        if why_not:
            return {"ok": False, "unsuitable_for_ghost": True, "error": why_not, "executable": exe_path}

        before_hwnds = {w["hwnd"] for w in self.get_windows_info()}
        cmd_line = subprocess.list2cmdline([exe_path])
        extra_args = (args or "").strip()
        if extra_args:
            cmd_line = f"{cmd_line} {extra_args}"

        eff_cwd = working_dir or (os.path.dirname(exe_path) if os.path.isdir(os.path.dirname(exe_path)) else None)
        proc_res = self.run_process(
            cmd_line,
            working_dir=eff_cwd,
            show_window=win32con.SW_SHOWNORMAL,
            create_console=False,
        )
        if not proc_res.get("success"):
            return {"ok": False, "error": proc_res.get("error", "啟動失敗"), "executable": exe_path}

        root_pid = int(proc_res["pid"])
        exe_stem = os.path.splitext(os.path.basename(exe_path))[0].lower()
        deadline = time.monotonic() + max(0.4, min(float(wait_window_sec or 6.0), 15.0))
        matched_win: Optional[Dict[str, Any]] = None

        while time.monotonic() < deadline:
            related_pids: Set[int] = {root_pid}
            try:
                parent_p = psutil.Process(root_pid)
                for ch in parent_p.children(recursive=True):
                    related_pids.add(int(ch.pid))
            except Exception:
                pass
            with self._lock:
                self._spawned_pids.update(related_pids)

            wins = self.get_windows_info()
            candidates: List[Tuple[int, Dict[str, Any]]] = []
            for w in wins:
                title = (w.get("title") or "").strip()
                if title in _NOISE_TITLES:
                    continue
                rect = w.get("rect") or {}
                area = int(rect.get("width", 0)) * int(rect.get("height", 0))
                if not w.get("visible") or area < 2500:
                    continue
                wpid = int(w.get("pid") or 0)
                pname = str(w.get("process_name") or "").lower()
                is_new = w["hwnd"] not in before_hwnds
                if wpid in related_pids:
                    candidates.append((3 if is_new else 2, w))
                elif is_new and (exe_stem in pname or area >= 10000):
                    candidates.append((1, w))

            if candidates:
                candidates.sort(
                    key=lambda item: (
                        item[0],
                        1 if item[1].get("title") else 0,
                        int(item[1]["rect"]["width"]) * int(item[1]["rect"]["height"]),
                    ),
                    reverse=True,
                )
                matched_win = candidates[0][1]
                with self._lock:
                    self._spawned_pids.add(int(matched_win["pid"]))
                break
            time.sleep(0.2)

        if matched_win is not None:
            hwnd = int(matched_win["hwnd"])
            real_exe = _process_exe(int(matched_win.get("pid") or root_pid))
            if _is_packaged_path(real_exe):
                # 例如 Win11 記事本：System32 的 notepad.exe 只是轉接，真正跑的是市集封裝版，
                # 會載入使用者的分頁與工作階段 → 正常關閉（讓它自己存回），不放在背景桌面做
                self.close_window_or_process(hwnd, force=False)
                return {"ok": False, "unsuitable_for_ghost": True, "executable": real_exe,
                        "error": (f"「{display_name}」實際上是 Microsoft Store 封裝版程式，會和您桌面上的同一套資料"
                                  "（分頁、工作階段）共用，放在背景桌面做可能影響您的內容，已正常關閉。"
                                  "請改用不佔畫面的 ui_* 工具、直接讀寫檔案，或等使用者離開電腦再用一般方式操作。")}
            try:
                from core.app_discovery_and_launcher import wake_up_chromium_accessibility
                self._executor.call(self.h_desk, wake_up_chromium_accessibility, hwnd, timeout=2.0)
            except Exception:
                pass
            return {
                "ok": True,
                "pid": int(matched_win.get("pid") or root_pid),
                "root_pid": root_pid,
                "hwnd": hwnd,
                "title": matched_win.get("title") or display_name,
                "process_name": matched_win.get("process_name") or os.path.basename(exe_path),
                "executable": exe_path,
                "desktop": self.desktop_name,
                "rect": matched_win.get("rect"),
                "note": "已於隔離幽靈桌面啟動並就緒；此視窗同步顯示於上方即時畫面卡片流，且不會干擾使用者主螢幕。",
            }

        return {
            "ok": True,
            "pid": root_pid,
            "hwnd": 0,
            "title": display_name,
            "process_name": os.path.basename(exe_path),
            "executable": exe_path,
            "desktop": self.desktop_name,
            "note": "程序已於幽靈桌面啟動，但尚未偵測到頂層可視視窗（可能仍在載入或為背景常駐程序），可稍後呼叫 ghost_list_windows 查看。",
        }

    def capture_window(self, hwnd: int) -> Tuple[Optional[Image.Image], Dict[str, Any]]:
        """
        在幽靈桌面擷取指定視窗畫面：
        1. 若該視窗支援 WGC 合成，優先走零拷貝 WGC；
        2. 若次級桌面未經 DWM 合成（WGC 無畫面），自動於專屬幽靈執行緒透過 `PrintWindow(PW_RENDERFULLCONTENT)`
           與 `WM_PRINT` 進行離屏渲染擷取，完整釋放所有 GDI 資源且絕不造成主桌面游標轉圈。
        """
        h = int(hwnd or 0)
        if h <= 0 or not self.is_available():
            return None, {"error": f"無效的幽靈桌面視窗 HWND={h}"}

        # 1. 嘗試 WGC（若先前已確認此幽靈視窗無 DWM 合成則直接跳過，省去等待延遲）
        with self._lock:
            try_wgc = h not in self._wgc_unsupported_hwnds
        if try_wgc:
            try:
                from core.wgc_capture import capture_window_wgc
                wgc_img = capture_window_wgc(h, include_cursor=False, timeout=0.35, persistent=True)
                if wgc_img is not None and not _is_pure_black_image(wgc_img):
                    rect = win32gui.GetWindowRect(h)
                    return wgc_img, {
                        "hwnd": h,
                        "title": win32gui.GetWindowText(h) or "",
                        "rect": (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])),
                        "mode": "ghost_wgc",
                        "is_ghost": True,
                    }
                with self._lock:
                    self._wgc_unsupported_hwnds.add(h)
            except Exception:
                with self._lock:
                    self._wgc_unsupported_hwnds.add(h)

        # 2. 在專屬幽靈桌面執行緒執行 PrintWindow / WM_PRINT
        def _print_impl() -> Tuple[Optional[Image.Image], Dict[str, Any]]:
            if not win32gui.IsWindow(h):
                return None, {"error": f"視窗已關閉 (HWND={h})"}
            if win32gui.IsIconic(h):
                try:
                    win32gui.ShowWindow(h, win32con.SW_SHOWNOACTIVATE)
                    time.sleep(0.05)
                except Exception:
                    pass

            rect = win32gui.GetWindowRect(h)
            w = max(1, int(rect[2] - rect[0]))
            hh = max(1, int(rect[3] - rect[1]))
            title = win32gui.GetWindowText(h) or ""

            hwnd_dc = None
            mfc_dc = None
            save_dc = None
            save_bitmap = None
            try:
                hwnd_dc = win32gui.GetWindowDC(h)
                mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
                save_dc = mfc_dc.CreateCompatibleDC()
                save_bitmap = win32ui.CreateBitmap()
                save_bitmap.CreateCompatibleBitmap(mfc_dc, w, hh)
                save_dc.SelectObject(save_bitmap)
                hdc = save_dc.GetSafeHdc()

                res = int(user32.PrintWindow(h, hdc, PW_RENDERFULLCONTENT))
                bmpinfo = save_bitmap.GetInfo()
                bmpstr = save_bitmap.GetBitmapBits(True)
                img = Image.frombuffer(
                    "RGB",
                    (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
                    bmpstr,
                    "raw",
                    "BGRX",
                    0,
                    1,
                )

                if res == 0 or _is_pure_black_image(img):
                    res_basic = int(user32.PrintWindow(h, hdc, 0))
                    if res_basic != 0:
                        bmpstr = save_bitmap.GetBitmapBits(True)
                        img = Image.frombuffer(
                            "RGB",
                            (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
                            bmpstr,
                            "raw",
                            "BGRX",
                            0,
                            1,
                        )

                if _is_pure_black_image(img):
                    flags = PRF_NONCLIENT | PRF_CLIENT | PRF_ERASEBKGND | PRF_CHILDREN
                    user32.SendMessageTimeoutW(
                        h, WM_PRINT, hdc, flags, SMTO_ABORTIFHUNG, 400, ctypes.byref(ctypes.c_ulong(0))
                    )
                    bmpstr = save_bitmap.GetBitmapBits(True)
                    img = Image.frombuffer(
                        "RGB",
                        (bmpinfo["bmWidth"], bmpinfo["bmHeight"]),
                        bmpstr,
                        "raw",
                        "BGRX",
                        0,
                        1,
                    )

                return img, {
                    "hwnd": h,
                    "title": title,
                    "rect": (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])),
                    "mode": "ghost_printwindow",
                    "is_ghost": True,
                }
            except Exception as exc:
                return None, {"error": f"幽靈桌面擷取視窗失敗：{exc}"}
            finally:
                if save_bitmap:
                    try:
                        win32gui.DeleteObject(save_bitmap.GetHandle())
                    except Exception:
                        pass
                if save_dc:
                    try:
                        save_dc.DeleteDC()
                    except Exception:
                        pass
                if mfc_dc:
                    try:
                        mfc_dc.DeleteDC()
                    except Exception:
                        pass
                if hwnd_dc:
                    try:
                        win32gui.ReleaseDC(h, hwnd_dc)
                    except Exception:
                        pass

        try:
            return self._executor.call(self.h_desk, _print_impl, timeout=5.0)
        except Exception as exc:
            return None, {"error": f"幽靈桌面擷取執行緒例外：{exc}"}

    def inspect_window_tree(self, hwnd: int, max_depth: int = 5, max_nodes: int = 80) -> Tuple[str, Dict[str, Any]]:
        """
        在幽靈桌面執行緒內解析視窗之 UIA 無障礙樹與 Win32 子控制項結構，
        同時提供對應截圖格線的絕對座標 `(x, y)` 與視窗內部相對座標，方便 `ghost_click` / `ghost_type` 精確定位。
        """
        h = int(hwnd or 0)
        if not self.is_ghost_window(h):
            return "", {"ok": False, "error": f"HWND={h} 不在幽靈桌面中或視窗已關閉"}

        def _inspect_impl() -> Tuple[str, Dict[str, Any]]:
            title = win32gui.GetWindowText(h) or ""
            cls_name = win32gui.GetClassName(h) or ""
            wrect = win32gui.GetWindowRect(h)
            lines: List[str] = [
                f"[👻 幽靈桌面視窗 HWND={h}] 標題=\"{title}\" 類別={cls_name} 範圍=({wrect[0]}, {wrect[1]})~({wrect[2]}, {wrect[3]})"
            ]
            nodes: List[Dict[str, Any]] = []

            # 1. 嘗試在幽靈執行緒讀取 UIA 結構樹（抑制 @AutomationLog.txt）
            try:
                import uiautomation as auto
                try:
                    auto.Logger.SetLogFile("")
                except Exception:
                    pass
                root = auto.ControlFromHandle(h)
                if root:
                    def _walk(ctrl: Any, depth: int) -> None:
                        if depth > max_depth or len(nodes) >= max_nodes:
                            return
                        try:
                            children = ctrl.GetChildren() or []
                        except Exception:
                            children = []
                        for ch in children:
                            if len(nodes) >= max_nodes:
                                break
                            try:
                                cname = (ch.Name or "").strip()
                                ctype = (ch.ControlTypeName or "").replace("Control", "")
                                br = ch.BoundingRectangle
                                bw = int(br.right - br.left)
                                bh = int(br.bottom - br.top)
                                if bw <= 2 or bh <= 2:
                                    continue
                                cx = int(br.left + bw // 2)
                                cy = int(br.top + bh // 2)
                                val_preview = ""
                                try:
                                    vp = ch.GetValuePattern()
                                    if vp and vp.Value:
                                        val_preview = str(vp.Value).strip()[:80]
                                except Exception:
                                    pass
                                idx = len(nodes) + 1
                                node_info = {
                                    "id": f"#{idx}",
                                    "type": ctype,
                                    "name": cname,
                                    "value": val_preview,
                                    "x": cx,
                                    "y": cy,
                                    "bounds": (int(br.left), int(br.top), int(br.right), int(br.bottom)),
                                }
                                nodes.append(node_info)
                                indent = "  " * depth
                                v_str = f" val=\"{val_preview}\"" if val_preview else ""
                                lines.append(f"{indent}[#{idx}] {ctype} \"{cname}\"{v_str} @ ({cx}, {cy})")
                                _walk(ch, depth + 1)
                            except Exception:
                                continue

                    _walk(root, 1)
            except Exception:
                pass

            # 2. 補充 Win32 子視窗控制項（當自繪或無 UIA 節點時確保仍有完整結構）
            if len(nodes) < max_nodes:
                seen_centers = {(n["x"], n["y"]) for n in nodes}

                def _child_proc(ch_hwnd: int, _lp: int) -> bool:
                    if len(nodes) >= max_nodes:
                        return False
                    try:
                        if not win32gui.IsWindowVisible(ch_hwnd):
                            return True
                        crect = win32gui.GetWindowRect(ch_hwnd)
                        cw = int(crect[2] - crect[0])
                        ch_h = int(crect[3] - crect[1])
                        if cw <= 2 or ch_h <= 2:
                            return True
                        cx = int(crect[0] + cw // 2)
                        cy = int(crect[1] + ch_h // 2)
                        if (cx, cy) in seen_centers:
                            return True
                        seen_centers.add((cx, cy))
                        ccls = win32gui.GetClassName(ch_hwnd) or ""
                        ctext = (win32gui.GetWindowText(ch_hwnd) or "").strip()[:80]
                        idx = len(nodes) + 1
                        nodes.append({
                            "id": f"#{idx}",
                            "type": f"Win32:{ccls}",
                            "name": ctext,
                            "hwnd": int(ch_hwnd),
                            "x": cx,
                            "y": cy,
                            "bounds": (int(crect[0]), int(crect[1]), int(crect[2]), int(crect[3])),
                        })
                        lines.append(f"  [#{idx}] Win32:{ccls} \"{ctext}\" (child_hwnd={ch_hwnd}) @ ({cx}, {cy})")
                    except Exception:
                        pass
                    return True

                try:
                    win32gui.EnumChildWindows(h, _child_proc, 0)
                except Exception:
                    pass

            if len(lines) == 1:
                lines.append("  （此視窗為純畫布或無子控制項，請搭配截圖格線座標使用 ghost_click / ghost_type）")
            return "\n".join(lines), {"ok": True, "hwnd": h, "title": title, "node_count": len(nodes), "nodes": nodes}

        try:
            return self._executor.call(self.h_desk, _inspect_impl, timeout=6.0)
        except Exception as exc:
            return "", {"ok": False, "error": f"解析幽靈視窗結構失敗：{exc}"}

    @staticmethod
    def _resolve_point_and_child(top_hwnd: int, x: int, y: int) -> Tuple[int, int, int, int, int]:
        """
        將傳入座標轉為幽靈桌面螢幕座標 `(sx, sy)`，並遞迴找出最深層可視子控制項 `target_hwnd`
        及其客戶區座標 `(cx, cy)`。
        """
        wrect = win32gui.GetWindowRect(top_hwnd)
        ww = max(1, int(wrect[2] - wrect[0]))
        wh = max(1, int(wrect[3] - wrect[1]))
        if wrect[0] <= x <= wrect[2] and wrect[1] <= y <= wrect[3]:
            sx, sy = int(x), int(y)
        elif 0 <= x <= ww and 0 <= y <= wh:
            sx, sy = int(wrect[0] + x), int(wrect[1] + y)
        else:
            sx = max(int(wrect[0]), min(int(x), int(wrect[2]) - 1))
            sy = max(int(wrect[1]), min(int(y), int(wrect[3]) - 1))

        cur = int(top_hwnd)
        flags = CWP_SKIPINVISIBLE | CWP_SKIPDISABLED
        for _ in range(16):
            try:
                client_pt = win32gui.ScreenToClient(cur, (sx, sy))
                child = user32.ChildWindowFromPointEx(cur, client_pt[0], client_pt[1], flags)
                if not child or int(child) == cur or not win32gui.IsWindow(int(child)):
                    break
                cur = int(child)
            except Exception:
                break

        cx, cy = win32gui.ScreenToClient(cur, (sx, sy))
        return cur, int(sx), int(sy), int(cx), int(cy)

    def click_window(
        self,
        hwnd: int,
        x: int,
        y: int,
        button: str = "left",
        double: bool = False,
    ) -> Dict[str, Any]:
        """
        在幽靈桌面視窗指定座標執行無焦點訊息點擊（零主桌面滑鼠移動、零焦點干擾）。
        """
        h = int(hwnd or 0)
        if not self.is_ghost_window(h):
            return {"ok": False, "error": f"HWND={h} 不屬於幽靈桌面或視窗已關閉"}

        def _click_impl() -> Dict[str, Any]:
            target_hwnd, sx, sy, cx, cy = self._resolve_point_and_child(h, int(x), int(y))
            lparam = _makelparam(cx, cy)
            btn = (button or "left").strip().lower()
            target_cls = win32gui.GetClassName(target_hwnd) or ""
            dispatch_method = "win32_mouse_msg"

            try:
                user32.SendMessageTimeoutW(
                    h, win32con.WM_ACTIVATE, win32con.WA_ACTIVE, 0, SMTO_ABORTIFHUNG, 150, ctypes.byref(ctypes.c_ulong(0))
                )
            except Exception:
                pass

            # 第 1 層：原生 Win32 Button 控制項在非輸入桌面無法透過 SetCapture 結算 WM_LBUTTONUP，直接派送 BM_CLICK (0x00F5)
            if btn == "left" and not double and "button" in target_cls.lower():
                BM_CLICK = 0x00F5
                user32.PostMessageW(target_hwnd, BM_CLICK, 0, 0)
                dispatch_method = "bm_click"
            else:
                # 第 2 層：針對無子 HWND 之現代框架（WPF / WinUI / Chromium），嘗試於該座標點觸發 UIA Invoke/TogglePattern
                uia_invoked = False
                if btn == "left" and not double and target_hwnd == h:
                    try:
                        import uiautomation as auto
                        try:
                            auto.Logger.SetLogFile("")
                        except Exception:
                            pass
                        ctrl = auto.ControlFromPoint(sx, sy)
                        if ctrl is not None:
                            ctype = str(ctrl.ControlTypeName or "")
                            if any(k in ctype for k in ("Button", "MenuItem", "Hyperlink", "CheckBox", "RadioButton", "TabItem")):
                                try:
                                    inv = ctrl.GetInvokePattern()
                                    if inv:
                                        inv.Invoke()
                                        uia_invoked = True
                                        dispatch_method = "uia_invoke"
                                except Exception:
                                    pass
                                if not uia_invoked:
                                    try:
                                        tog = ctrl.GetTogglePattern()
                                        if tog:
                                            tog.Toggle()
                                            uia_invoked = True
                                            dispatch_method = "uia_toggle"
                                    except Exception:
                                        pass
                    except Exception:
                        pass

                # 第 3 層：通用客戶區滑鼠訊息（涵蓋自繪畫布、右鍵、雙擊、Electron/Qt 事件處理器）
                if not uia_invoked:
                    win32gui.PostMessage(target_hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
                    if btn == "right":
                        win32gui.PostMessage(target_hwnd, win32con.WM_RBUTTONDOWN, win32con.MK_RBUTTON, lparam)
                        time.sleep(0.02)
                        win32gui.PostMessage(target_hwnd, win32con.WM_RBUTTONUP, 0, lparam)
                    else:
                        win32gui.PostMessage(target_hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
                        time.sleep(0.02)
                        win32gui.PostMessage(target_hwnd, win32con.WM_LBUTTONUP, 0, lparam)
                        if double:
                            time.sleep(0.03)
                            win32gui.PostMessage(target_hwnd, win32con.WM_LBUTTONDBLCLK, win32con.MK_LBUTTON, lparam)
                            time.sleep(0.02)
                            win32gui.PostMessage(target_hwnd, win32con.WM_LBUTTONUP, 0, lparam)

            return {
                "ok": True,
                "hwnd": h,
                "target_child_hwnd": target_hwnd,
                "target_class": target_cls,
                "method": dispatch_method,
                "screen_xy": [sx, sy],
                "client_xy": [cx, cy],
                "button": btn,
                "double": bool(double),
            }

        try:
            return self._executor.call(self.h_desk, _click_impl, timeout=4.0)
        except Exception as exc:
            return {"ok": False, "error": f"幽靈桌面點擊失敗：{exc}"}

    @staticmethod
    def _find_editable_child(top_hwnd: int) -> int:
        """動態尋找視窗內的文字輸入子控制項（若無特定編輯元件則退回頂層視窗）。"""
        preferred: List[Tuple[int, int]] = []

        def _cb(ch: int, _lp: int) -> bool:
            try:
                if not win32gui.IsWindowVisible(ch):
                    return True
                cls_low = (win32gui.GetClassName(ch) or "").lower()
                rect = win32gui.GetWindowRect(ch)
                area = max(0, int(rect[2] - rect[0])) * max(0, int(rect[3] - rect[1]))
                if area < 50:
                    return True
                if any(k in cls_low for k in ("richedit", "edit", "scintilla", "textbox", "document")):
                    preferred.append((3, int(ch)))
                elif "chrome_renderwidgethosthwnd" in cls_low:
                    preferred.append((2, int(ch)))
                elif area >= 4000:
                    preferred.append((1, int(ch)))
            except Exception:
                pass
            return True

        try:
            win32gui.EnumChildWindows(top_hwnd, _cb, 0)
        except Exception:
            pass
        if preferred:
            preferred.sort(key=lambda item: item[0], reverse=True)
            return preferred[0][1]
        return int(top_hwnd)

    def type_in_window(
        self,
        hwnd: int,
        text: str,
        press_enter: bool = False,
        x: Optional[int] = None,
        y: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        在幽靈桌面視窗內無剪貼簿污染輸入 Unicode 文字（支援中英日與換行），可選先點擊座標聚焦。
        """
        h = int(hwnd or 0)
        if not self.is_ghost_window(h):
            return {"ok": False, "error": f"HWND={h} 不屬於幽靈桌面或視窗已關閉"}

        def _type_impl() -> Dict[str, Any]:
            if x is not None and y is not None:
                target_hwnd, _, _, cx, cy = self._resolve_point_and_child(h, int(x), int(y))
                lp = _makelparam(cx, cy)
                win32gui.PostMessage(target_hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lp)
                time.sleep(0.02)
                win32gui.PostMessage(target_hwnd, win32con.WM_LBUTTONUP, 0, lp)
                time.sleep(0.03)
            else:
                target_hwnd = self._find_editable_child(h)

            try:
                user32.SendMessageTimeoutW(
                    h, win32con.WM_ACTIVATE, win32con.WA_ACTIVE, 0, SMTO_ABORTIFHUNG, 150, ctypes.byref(ctypes.c_ulong(0))
                )
                user32.PostMessageW(target_hwnd, win32con.WM_SETFOCUS, 0, 0)
            except Exception:
                pass

            normalized = (text or "").replace("\r\n", "\n")
            sent_chars = 0
            for ch in normalized:
                if ch == "\n":
                    user32.PostMessageW(target_hwnd, win32con.WM_KEYDOWN, win32con.VK_RETURN, 0x001C0001)
                    user32.PostMessageW(target_hwnd, win32con.WM_CHAR, 0x0D, 0x001C0001)
                    user32.PostMessageW(target_hwnd, win32con.WM_KEYUP, win32con.VK_RETURN, 0xC01C0001)
                else:
                    user32.PostMessageW(target_hwnd, win32con.WM_CHAR, ord(ch), 1)
                sent_chars += 1

            if press_enter:
                time.sleep(0.02)
                user32.PostMessageW(target_hwnd, win32con.WM_KEYDOWN, win32con.VK_RETURN, 0x001C0001)
                user32.PostMessageW(target_hwnd, win32con.WM_CHAR, 0x0D, 0x001C0001)
                user32.PostMessageW(target_hwnd, win32con.WM_KEYUP, win32con.VK_RETURN, 0xC01C0001)

            return {
                "ok": True,
                "hwnd": h,
                "target_child_hwnd": target_hwnd,
                "target_class": win32gui.GetClassName(target_hwnd) or "",
                "typed_length": sent_chars,
                "press_enter": bool(press_enter),
            }

        try:
            return self._executor.call(self.h_desk, _type_impl, timeout=6.0)
        except Exception as exc:
            return {"ok": False, "error": f"幽靈桌面文字輸入失敗：{exc}"}

    def read_window_text(self, hwnd: int) -> str:
        """讀取幽靈視窗及其編輯子控制項之文字內容（供測試與結果驗證使用）。"""
        h = int(hwnd or 0)
        if not self.is_ghost_window(h):
            return ""

        def _read_impl() -> str:
            chunks: List[str] = []

            def _get_txt(w_hwnd: int) -> str:
                length = int(user32.SendMessageW(w_hwnd, win32con.WM_GETTEXTLENGTH, 0, 0))
                if length <= 0:
                    return ""
                buf = ctypes.create_unicode_buffer(length + 2)
                user32.SendMessageW(w_hwnd, win32con.WM_GETTEXT, length + 1, buf)
                return buf.value or ""

            top_t = _get_txt(h)
            if top_t:
                chunks.append(top_t)

            def _cb(ch: int, _lp: int) -> bool:
                try:
                    t = _get_txt(ch)
                    if t and t not in chunks:
                        chunks.append(t)
                except Exception:
                    pass
                return True

            try:
                win32gui.EnumChildWindows(h, _cb, 0)
            except Exception:
                pass
            return "\n".join(chunks)

        try:
            return self._executor.call(self.h_desk, _read_impl, timeout=3.0)
        except Exception:
            return ""

    _VK_MAP: Dict[str, int] = {
        "backspace": 0x08, "bs": 0x08,
        "tab": 0x09,
        "enter": 0x0D, "return": 0x0D,
        "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12,
        "esc": 0x1B, "escape": 0x1B,
        "space": 0x20,
        "pageup": 0x21, "pgup": 0x21,
        "pagedown": 0x22, "pgdn": 0x22,
        "end": 0x23, "home": 0x24,
        "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
        "insert": 0x2D, "delete": 0x2E, "del": 0x2E,
        **{f"f{i}": 0x6F + i for i in range(1, 13)},
    }

    def send_key_in_window(self, hwnd: int, key: str, repeat: int = 1) -> Dict[str, Any]:
        """在幽靈桌面視窗內發送按鍵訊息（WM_KEYDOWN/WM_KEYUP），完全不干擾主桌面焦點。"""
        h = int(hwnd or 0)
        if not h or not self.is_available():
            return {"ok": False, "error": "無效的幽靈視窗 HWND 或幽靈桌面未就緒"}
        if not self.is_ghost_window(h):
            return {"ok": False, "error": f"視窗 {h} 不屬於幽靈桌面"}

        raw_k = (key or "").strip().lower()
        vk = self._VK_MAP.get(raw_k)
        if vk is None and len(raw_k) == 1:
            vk = ord(raw_k.upper())
        if not vk:
            return {"ok": False, "error": f"不支援的按鍵名稱：{key}"}

        cnt = max(1, min(int(repeat or 1), 20))

        def _key_impl() -> Dict[str, Any]:
            if not win32gui.IsWindow(h):
                return {"ok": False, "error": "視窗已不存在"}
            scan = win32api.MapVirtualKey(vk, 0)
            lp_down = 1 | (scan << 16)
            lp_up = 1 | (scan << 16) | (1 << 30) | (1 << 31)
            for _ in range(cnt):
                win32gui.PostMessage(h, win32con.WM_KEYDOWN, vk, lp_down)
                time.sleep(0.015)
                win32gui.PostMessage(h, win32con.WM_KEYUP, vk, lp_up)
                time.sleep(0.015)
            return {"ok": True, "hwnd": h, "key": raw_k, "vk": vk, "repeat": cnt}

        try:
            return self._executor.call(self.h_desk, _key_impl, timeout=4.0)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def scroll_window(
        self,
        hwnd: int,
        direction: str = "down",
        amount: int = 3,
        x: Optional[int] = None,
        y: Optional[int] = None,
    ) -> Dict[str, Any]:
        """在幽靈桌面視窗內發送滾輪捲動訊息（WM_MOUSEWHEEL），絕不移動主桌面滑鼠。"""
        h = int(hwnd or 0)
        if not h or not self.is_available():
            return {"ok": False, "error": "無效的幽靈視窗 HWND 或幽靈桌面未就緒"}
        if not self.is_ghost_window(h):
            return {"ok": False, "error": f"視窗 {h} 不屬於幽靈桌面"}

        d = (direction or "down").strip().lower()
        steps = max(1, min(int(amount or 3), 30))
        sign = 1 if d in ("up", "left") else -1
        wheel_msg = 0x020E if d in ("left", "right") else 0x020A  # WM_MOUSEHWHEEL / WM_MOUSEWHEEL

        def _scroll_impl() -> Dict[str, Any]:
            if not win32gui.IsWindow(h):
                return {"ok": False, "error": "視窗已不存在"}
            l, t, r, b = win32gui.GetWindowRect(h)
            sx = int(l + x) if x is not None else int((l + r) // 2)
            sy = int(t + y) if y is not None else int((t + b) // 2)
            lparam = ((sy & 0xFFFF) << 16) | (sx & 0xFFFF)
            delta = sign * 120
            wparam = ((delta & 0xFFFF) << 16)
            for _ in range(steps):
                win32gui.PostMessage(h, wheel_msg, wparam, lparam)
                time.sleep(0.015)
            return {"ok": True, "hwnd": h, "direction": d, "amount": steps}

        try:
            return self._executor.call(self.h_desk, _scroll_impl, timeout=4.0)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    def mute_process_audio(self, pid: int, mute: bool = True) -> Dict[str, Any]:
        """背景音訊靜音閘門：嘗試將幽靈桌面背景程序靜音，避免無頭操作時突然發出聲音干擾使用者。"""
        target_pid = int(pid or 0)
        if target_pid <= 4:
            return {"ok": False, "error": "無效的程序 PID"}
        muted_sessions = 0
        backend = "noop_no_session"
        try:
            from pycaw.pycaw import AudioUtilities, ISimpleAudioVolume  # type: ignore
            sessions = AudioUtilities.GetAllSessions()
            backend = "pycaw"
            for sess in sessions:
                proc = getattr(sess, "Process", None)
                if proc is not None and int(getattr(proc, "pid", 0) or 0) == target_pid:
                    vol = sess._ctl.QueryInterface(ISimpleAudioVolume)
                    vol.SetMute(1 if mute else 0, None)
                    muted_sessions += 1
        except Exception:
            backend = "fallback_noop"
        return {
            "ok": True,
            "pid": target_pid,
            "muted": bool(mute),
            "sessions_affected": muted_sessions,
            "backend": backend,
        }

    def terminate_process(self, pid: int) -> bool:
        """強制結束幽靈桌面中的特定進程。"""
        p = int(pid or 0)
        if p <= 4:
            return False
        try:
            handle = win32api.OpenProcess(win32con.PROCESS_TERMINATE, False, p)
            try:
                win32api.TerminateProcess(handle, 0)
            finally:
                win32api.CloseHandle(handle)
            with self._lock:
                self._spawned_pids.discard(p)
                self._known_hwnds_ts = 0.0
            return True
        except Exception:
            return False

    def close_window_or_process(self, pid_or_hwnd: int, force: bool = False) -> Dict[str, Any]:
        """安全關閉屬於幽靈桌面的視窗或程序（禁止跨界關閉使用者主桌面的任何程式）。"""
        val = int(pid_or_hwnd or 0)
        if val <= 0:
            return {"ok": False, "error": "請提供有效的幽靈視窗 HWND 或 PID"}

        if self.is_ghost_window(val):
            _, pid = win32process.GetWindowThreadProcessId(val)
            try:
                win32gui.PostMessage(val, win32con.WM_CLOSE, 0, 0)
            except Exception:
                pass
            if force and pid > 4:
                time.sleep(0.25)
                self.terminate_process(pid)
            with self._lock:
                self._known_hwnds.discard(val)
                self._wgc_unsupported_hwnds.discard(val)
                self._known_hwnds_ts = 0.0
            return {"ok": True, "closed_hwnd": val, "pid": int(pid)}

        ghost_pids = {int(w["pid"]) for w in self.get_windows_info() if w.get("pid")}
        with self._lock:
            ghost_pids.update(self._spawned_pids)

        if val in ghost_pids:
            for w in self.get_windows_info():
                if int(w.get("pid") or 0) == val:
                    try:
                        win32gui.PostMessage(int(w["hwnd"]), win32con.WM_CLOSE, 0, 0)
                    except Exception:
                        pass
            if force:   # 只有明確要求才強制結束（會丟掉沒存的內容）
                time.sleep(0.2)
                return {"ok": self.terminate_process(val), "pid": val, "forced": True}
            for _ in range(25):   # 正常關閉：給程式時間自己收尾、存回工作階段
                if not psutil.pid_exists(val):
                    return {"ok": True, "pid": val}
                time.sleep(0.2)
            return {"ok": False, "pid": val, "still_running": True,
                    "error": "已送出關閉，但程式還沒結束（可能在問要不要儲存）。請用 ghost_inspect_window 看一下；"
                             "確定內容不要了才用 force=true 強制結束。"}

        return {"ok": False, "error": f"目標 {val} 不屬於幽靈桌面，為保護主桌面程式已拒絕關閉。"}

    def close(self) -> None:
        """關閉幽靈桌面控制代碼與專屬工作執行緒。"""
        self._executor.shutdown()
        with self._lock:
            if self.h_desk:
                try:
                    self.h_desk.CloseDesktop()
                except Exception:
                    pass
                self.h_desk = None


_BROWSER_EXES = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe"}


def _is_packaged_path(path: str) -> bool:
    low = (path or "").lower().replace("/", "\\")
    return "\\windowsapps\\" in low or low.startswith("shell:appsfolder")


def _has_store_alias(exe_name: str) -> bool:
    """Windows 的「應用程式執行別名」：System32 的 notepad.exe 在裝了市集版記事本後只是轉接。
    %LOCALAPPDATA%/Microsoft/WindowsApps 底下（或其套件子資料夾）有同名別名＝實際跑的是市集版。"""
    if not exe_name:
        return False
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WindowsApps")
    try:
        if os.path.exists(os.path.join(base, exe_name)):
            return True
        for sub in os.listdir(base):
            if os.path.exists(os.path.join(base, sub, exe_name)):
                return True
    except Exception:
        pass
    return False


def _process_exe(pid: int) -> str:
    try:
        return psutil.Process(pid).exe() or ""
    except Exception:
        return ""


# 全域單例（主程式與 DesktopController / ScreenStreamer 共用）
ghost_worker = GhostDesktopWorker()


# ==============================================================================
# Agent 原生工具定義與執行閘門（嚴格遵守應用程式權限與 SecurityGuard 交易保護）
# ==============================================================================
TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "ghost_launch_app",
        "description": (
            "在完全隔離的『幽靈桌面 (Ghost Desktop)』背景啟動已授權的本機 GUI 軟體。"
            "主螢幕不會跳出視窗、不會搶焦點、不影響使用者全螢幕打遊戲／看影片／免打擾模式，"
            "且啟動後的畫面會自動同步至 Syntra 即時串流卡片供預覽。必須遵守應用程式允許清單。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "要啟動的本機軟體名稱或執行檔路徑（先用 list_installed_software 查詢）"},
                "args": {"type": "string", "description": "啟動命令列參數（選填）"},
                "purpose": {"type": "string", "description": "為什麼要在幽靈桌面開啟這個程式（對應使用者的哪個要求）"},
                "plan": {"type": "string", "description": "開啟後打算在幽靈桌面執行的具體步驟"},
            },
            "required": ["target", "purpose", "plan"],
        },
    },
    {
        "name": "ghost_list_windows",
        "description": "列出目前在隔離幽靈桌面中執行的所有視窗清單（HWND、標題、PID、視窗尺寸）。",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "ghost_inspect_window",
        "description": (
            "檢視幽靈桌面中指定視窗 (HWND) 的控制項結構樹（含元件座標）與附格線的即時背景截圖，"
            "完全不干擾主螢幕前景或滑鼠。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "hwnd": {"type": "integer", "description": "幽靈桌面視窗的 HWND"},
                "include_screenshot": {"type": "boolean", "description": "是否一併回傳附座標格線的視窗截圖（預設 true）"},
            },
            "required": ["hwnd"],
        },
    },
    {
        "name": "ghost_click",
        "description": "在幽靈桌面視窗內的指定座標 (x, y) 執行背景訊息點擊，絕不移動使用者實體滑鼠或搶奪焦點。",
        "parameters": {
            "type": "object",
            "properties": {
                "hwnd": {"type": "integer", "description": "幽靈桌面視窗的 HWND"},
                "x": {"type": "integer", "description": "目標座標 X（取自 ghost_inspect_window 控制項座標或截圖格線）"},
                "y": {"type": "integer", "description": "目標座標 Y（取自 ghost_inspect_window 控制項座標或截圖格線）"},
                "button": {"type": "string", "enum": ["left", "right"], "description": "滑鼠鍵，預設 left"},
                "double": {"type": "boolean", "description": "是否雙擊，預設 false"},
                "target_label": {"type": "string", "description": "點擊目標按鈕或元件名稱（供資安審查）"},
            },
            "required": ["hwnd", "x", "y"],
        },
    },
    {
        "name": "ghost_type",
        "description": "在幽靈桌面視窗內直接送入文字（支援中文與換行），不觸碰使用者剪貼簿、不搶焦點。",
        "parameters": {
            "type": "object",
            "properties": {
                "hwnd": {"type": "integer", "description": "幽靈桌面視窗的 HWND"},
                "text": {"type": "string", "description": "要輸入的文字內容"},
                "press_enter": {"type": "boolean", "description": "輸入後是否按下 Enter，預設 false"},
                "x": {"type": "integer", "description": "選填：輸入前先點擊聚焦的座標 X"},
                "y": {"type": "integer", "description": "選填：輸入前先點擊聚焦的座標 Y"},
                "target_label": {"type": "string", "description": "目標輸入框名稱或用途（供資安審查）"},
            },
            "required": ["hwnd", "text"],
        },
    },
    {
        "name": "ghost_key",
        "description": "在幽靈桌面視窗內發送按鍵（如 enter、tab、esc、up、down 等），絕不影響使用者前景視窗。",
        "parameters": {
            "type": "object",
            "properties": {
                "hwnd": {"type": "integer", "description": "幽靈桌面視窗的 HWND"},
                "key": {"type": "string", "description": "按鍵名稱（如 enter, tab, esc, backspace, up, down, left, right, f5）"},
                "repeat": {"type": "integer", "description": "重複次數（1~20，預設 1）"},
            },
            "required": ["hwnd", "key"],
        },
    },
    {
        "name": "ghost_scroll",
        "description": "在幽靈桌面視窗內發送滾輪捲動訊息，絕不移動使用者滑鼠。",
        "parameters": {
            "type": "object",
            "properties": {
                "hwnd": {"type": "integer", "description": "幽靈桌面視窗的 HWND"},
                "direction": {"type": "string", "enum": ["up", "down", "left", "right"], "description": "捲動方向，預設 down"},
                "amount": {"type": "integer", "description": "捲動格數（1~30，預設 3）"},
                "x": {"type": "integer", "description": "選填：相對視窗的 X 座標"},
                "y": {"type": "integer", "description": "選填：相對視窗的 Y 座標"},
            },
            "required": ["hwnd"],
        },
    },
    {
        "name": "ghost_close_app",
        "description": "關閉幽靈桌面中的指定視窗 (HWND) 或背景程序 (PID)。",
        "parameters": {
            "type": "object",
            "properties": {
                "pid_or_hwnd": {"type": "integer", "description": "幽靈桌面視窗的 HWND 或程序 PID"},
                "force": {"type": "boolean", "description": "若視窗未回應是否強制結束程序，預設 false"},
            },
            "required": ["pid_or_hwnd"],
        },
    },
]

TOOL_NAMES: Set[str] = {t["name"] for t in TOOL_SPECS}
READ_ONLY: Set[str] = {"ghost_list_windows", "ghost_inspect_window"}


def _img_to_jpeg_b64(img: Image.Image, max_width: int = 1280) -> str:
    work = img.convert("RGB")
    if work.width > max_width:
        ratio = max_width / float(work.width)
        work = work.resize((max_width, max(1, int(work.height * ratio))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    work.save(buf, format="JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode("ascii")


async def run_tool(name: str, args: Dict[str, Any], brain: Any = None) -> Tuple[str, Optional[str]]:
    """
    幽靈桌面工具統一非同步分派入口：
    1. 強制經過 `brain._enforce_tool_permission`（包含功能分類權限與應用程式允許清單 `check_app_access`）。
    2. 強制經過 `SecurityGuard` 緊急停止、API Key 外洩攔截與高風險／交易 PIN 碼審批。
    3. 免除前景 DND 鎖定（因為幽靈桌面完全不佔用前景螢幕、滑鼠或鍵盤）。
    """
    args = args or {}
    sec = getattr(brain, "security_guard", None)
    desk = getattr(brain, "desktop", None)

    if sec is not None and getattr(sec, "emergency_stop_triggered", False):
        return json.dumps({"ok": False, "error": "🛑 緊急停止開關已啟動，已中止幽靈桌面操作。"}, ensure_ascii=False), None

    enforce_fn = getattr(brain, "_enforce_tool_permission", None)
    if callable(enforce_fn):
        blocked = await enforce_fn(name, args)
        if blocked is not None:
            return blocked, None

    if name == "ghost_list_windows":
        wins = await asyncio.to_thread(ghost_worker.get_windows_info)
        visible_wins = [w for w in wins if w.get("title") not in _NOISE_TITLES and (w.get("title") or w.get("visible"))]
        return json.dumps({"ok": True, "desktop": ghost_worker.desktop_name, "windows": visible_wins}, ensure_ascii=False, indent=2), None

    if name == "ghost_launch_app":
        target = str(args.get("target") or "").strip()
        cmd_args = str(args.get("args") or "").strip()
        res = await asyncio.to_thread(ghost_worker.launch_app, target, cmd_args)
        return json.dumps(res, ensure_ascii=False), None

    if name == "ghost_inspect_window":
        hwnd = int(args.get("hwnd") or 0)
        want_img = bool(args.get("include_screenshot", True))
        tree_txt, meta = await asyncio.to_thread(ghost_worker.inspect_window_tree, hwnd)
        if not meta.get("ok"):
            return json.dumps(meta, ensure_ascii=False), None
        if sec is not None and hasattr(sec, "sanitize_untrusted_content"):
            tree_txt = sec.sanitize_untrusted_content(tree_txt, source_label=f"GhostWindow_HWND_{hwnd}")

        b64_img: Optional[str] = None
        if want_img:
            if desk is not None:
                img, _ = await asyncio.to_thread(desk.capture_window_background, hwnd, True, True)
            else:
                img, _ = await asyncio.to_thread(ghost_worker.capture_window, hwnd)
                if img is not None and sec is not None and hasattr(sec, "redact_screenshot"):
                    img, _ = sec.redact_screenshot(img)
            if img is not None:
                b64_img = await asyncio.to_thread(_img_to_jpeg_b64, img)
        return tree_txt, b64_img

    if name == "ghost_click":
        hwnd = int(args.get("hwnd") or 0)
        x = int(args.get("x") or 0)
        y = int(args.get("y") or 0)
        button = str(args.get("button") or "left")
        double = bool(args.get("double", False))
        target_label = str(args.get("target_label") or "")

        if sec is not None and hasattr(sec, "classify_action"):
            risk, risk_reason = sec.classify_action("gui_click", target_label, {"hwnd": hwnd, "x": x, "y": y})
            if risk != "SAFE":
                snap, _ = await asyncio.to_thread(ghost_worker.capture_window, hwnd)
                snap_b64 = _img_to_jpeg_b64(snap) if snap is not None else None
                approved, msg = await sec.request_user_approval(
                    risk_level=risk,
                    title=f"[幽靈桌面] 點擊元件：{target_label or f'({x}, {y})'}",
                    reason=risk_reason,
                    action_payload={"action": "ghost_click", "hwnd": hwnd, "x": x, "y": y, "target_label": target_label},
                    screenshot_b64=snap_b64,
                )
                if not approved:
                    return json.dumps({"ok": False, "blocked_by_security": True, "message": msg}, ensure_ascii=False), None

        res = await asyncio.to_thread(ghost_worker.click_window, hwnd, x, y, button, double)
        return json.dumps(res, ensure_ascii=False), None

    if name == "ghost_type":
        hwnd = int(args.get("hwnd") or 0)
        text = str(args.get("text") or "")
        press_enter = bool(args.get("press_enter", False))
        x_val = int(args["x"]) if "x" in args and args["x"] is not None else None
        y_val = int(args["y"]) if "y" in args and args["y"] is not None else None
        target_label = str(args.get("target_label") or "")

        if sec is not None and hasattr(sec, "get_active_secrets"):
            for secret in sec.get_active_secrets():
                if secret and secret in text:
                    return (
                        json.dumps(
                            {"ok": False, "error": "❌ [資安最高防護阻斷] 偵測到嘗試在幽靈桌面視窗輸入真實 API Key / Token，已強制攔截！"},
                            ensure_ascii=False,
                        ),
                        None,
                    )

        if sec is not None and hasattr(sec, "classify_action"):
            risk, risk_reason = sec.classify_action("gui_type", target_label, {"hwnd": hwnd, "text": text})
            if risk != "SAFE":
                snap, _ = await asyncio.to_thread(ghost_worker.capture_window, hwnd)
                snap_b64 = _img_to_jpeg_b64(snap) if snap is not None else None
                approved, msg = await sec.request_user_approval(
                    risk_level=risk,
                    title=f"[幽靈桌面] 於 {target_label or '視窗'} 輸入敏感文字",
                    reason=risk_reason,
                    action_payload={"action": "ghost_type", "hwnd": hwnd, "text": text[:120], "target_label": target_label},
                    screenshot_b64=snap_b64,
                )
                if not approved:
                    return json.dumps({"ok": False, "blocked_by_security": True, "message": msg}, ensure_ascii=False), None

        res = await asyncio.to_thread(ghost_worker.type_in_window, hwnd, text, press_enter, x_val, y_val)
        return json.dumps(res, ensure_ascii=False), None

    if name == "ghost_key":
        hwnd = int(args.get("hwnd") or 0)
        key = str(args.get("key") or "").strip()
        repeat = int(args.get("repeat") or 1)
        res = await asyncio.to_thread(ghost_worker.send_key_in_window, hwnd, key, repeat)
        return json.dumps(res, ensure_ascii=False), None

    if name == "ghost_scroll":
        hwnd = int(args.get("hwnd") or 0)
        direction = str(args.get("direction") or "down")
        amount = int(args.get("amount") or 3)
        x_val = int(args["x"]) if "x" in args and args["x"] is not None else None
        y_val = int(args["y"]) if "y" in args and args["y"] is not None else None
        res = await asyncio.to_thread(ghost_worker.scroll_window, hwnd, direction, amount, x_val, y_val)
        return json.dumps(res, ensure_ascii=False), None

    if name == "ghost_close_app":
        pid_or_hwnd = int(args.get("pid_or_hwnd") or 0)
        force = bool(args.get("force", False))
        res = await asyncio.to_thread(ghost_worker.close_window_or_process, pid_or_hwnd, force)
        return json.dumps(res, ensure_ascii=False), None

    return json.dumps({"ok": False, "error": f"未知幽靈桌面工具：{name}"}, ensure_ascii=False), None
