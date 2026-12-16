"""測試現場保護：開測前記下桌面原本開著哪些視窗／分頁，測完只關「測試期間新開的」；
測試中持續看使用者是不是在用電腦（只算真人的鍵盤滑鼠，不算 Syntra 自己送出的模擬輸入）。

用法：
    with DesktopSession("軟體實測") as s:
        s.wait_for_user_idle(30)          # 使用者在用就先等
        ... 測試 ...
        if s.user_active(): 暫停／讓出
    # 離開時自動 restore()：關掉新開的視窗與分頁，原本開著的一律不碰

規則（寧可少關，不可錯關）：
- 原本就開著的視窗、分頁絕不關；Syntra 自己的視窗與啟動測試的主控台不關。
- 新視窗／分頁「出現前幾秒內有真人操作」→ 可能是使用者自己開的，不關，只列在報告裡。
- 關視窗用 WM_CLOSE（等同按右上角 X）；跳出「要儲存嗎」時，discard_unsaved=True（題庫的複本資料）
  按「不要儲存」，否則按「取消」並把那個視窗留著、寫進報告，不替使用者丟掉任何內容。
- 瀏覽器（Chrome/Edge/Firefox…）、記事本、檔案總管的分頁：用 UI Automation 讀分頁列，
  只按新分頁自己的關閉鈕，不送鍵盤、不搶焦點。
"""
from __future__ import annotations

import ctypes
import os
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

# ───────────────────────── 真人輸入偵測（低階鍵盤／滑鼠掛勾） ─────────────────────────
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_MOUSEMOVE = 0x0200
WM_QUIT = 0x0012
LLKHF_INJECTED = 0x10
LLMHF_INJECTED = 0x01
LLMHF_LOWER_IL_INJECTED = 0x02
LLKHF_LOWER_IL_INJECTED = 0x02

LRESULT = ctypes.c_ssize_t
_HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


# 獨立的 user32 物件設定 64 位元參數型別，不影響其他模組共用的 ctypes.windll.user32
_U32 = ctypes.WinDLL("user32", use_last_error=True)
_U32.SetWindowsHookExW.restype = wintypes.HHOOK
_U32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
_U32.CallNextHookEx.restype = LRESULT
_U32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
_U32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
_U32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
_U32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


def _last_input_idle() -> float:
    """GetLastInputInfo 的閒置秒數（含程式送出的模擬輸入，只在掛勾裝不上時備用）。"""
    try:
        class LII(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
        lii = LII()
        lii.cbSize = ctypes.sizeof(LII)
        if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)) and lii.dwTime:
            tick = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
            return ((tick - (lii.dwTime & 0xFFFFFFFF)) & 0xFFFFFFFF) / 1000.0
    except Exception:
        pass
    return 1e9


_K32 = ctypes.WinDLL("kernel32", use_last_error=True)
_K32.GetTickCount64.restype = ctypes.c_ulonglong


class PhysicalInputMonitor:
    """只記錄「真人」的鍵盤滑鼠：Windows 會把 SendInput 等模擬輸入標成 INJECTED，這裡忽略它們，
    所以 Syntra 自己點擊、打字不會被誤判成使用者回來了。全程序共用一份，用參考計數開關。

    預設把掛勾放在獨立的小程序（core/physical_input_helper.py），透過共用記憶體讀結果——
    Syntra 主程式再忙，使用者的滑鼠鍵盤也不會被拖慢；小程序開不起來才退回本程序內的掛勾執行緒。"""

    _inst: Optional["PhysicalInputMonitor"] = None
    _inst_lock = threading.Lock()

    def __init__(self) -> None:
        self._refs = 0
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._tid = 0
        self._ready = threading.Event()
        self.hook_ok = False
        self._last_inproc = 0.0           # time.monotonic()；0 代表監看期間沒有真人操作
        self._events_inproc = 0
        self._mode = ""                   # "helper"（獨立程序）或 "inproc"
        self._helper = None
        self._shm = None
        self._since_tick = 0              # 這個時間（GetTickCount64）之前的真人輸入不算
        self._base_events = 0
        self._last_pt: Optional[Tuple[int, int]] = None
        self._procs: List[Any] = []
        self._base_idle = 0.0
        self._base_t = time.monotonic()
        self._arm_tick = 0

    # ---- 獨立程序模式的共用記憶體
    def _read_shm(self) -> Tuple[int, int, int]:
        try:
            import struct
            return struct.unpack_from("<QQQ", self._shm, 0)
        except Exception:
            return (0, 0, 0)

    # ---- 輸入防火牆（見 core/physical_input_helper.py）：上膛後使用者一碰，AI 的模擬輸入在 Windows 層就被擋掉
    @property
    def firewall_ok(self) -> bool:
        return self._mode == "helper" and self.running

    def arm(self, lease_seconds: float = 300.0) -> bool:
        """AI 要開始動滑鼠鍵盤了：從現在起使用者一碰，之後的模擬輸入全部攔下，直到 disarm 或逾期。"""
        if self._mode != "helper" or self._shm is None:
            return False
        try:
            import struct
            now = int(_K32.GetTickCount64())
            struct.pack_into("<QQ", self._shm, 24, now, now + int(lease_seconds * 1000))
            self._arm_tick = now
            return True
        except Exception:
            return False

    def disarm(self) -> None:
        if self._shm is not None:
            try:
                import struct
                struct.pack_into("<QQ", self._shm, 24, 0, 0)
            except Exception:
                pass
        self._arm_tick = 0

    def firewall_status(self) -> Dict[str, Any]:
        """armed：上膛中；tripped：上膛後使用者接手了（AI 輸入已被擋）；blocked：累計攔下幾個模擬輸入。"""
        out = {"ok": self.firewall_ok, "armed": False, "tripped": False, "blocked": 0, "trip_kind": ""}
        if self._mode != "helper" or self._shm is None:
            return out
        try:
            import struct
            arm, lease, blocked, trip, kind = struct.unpack_from("<QQQQQ", self._shm, 24)
            now = int(_K32.GetTickCount64())
            out.update(armed=bool(arm and now <= lease), blocked=int(blocked),
                       tripped=bool(arm and trip > arm), trip_kind={1: "mouse", 2: "keyboard"}.get(int(kind), ""))
        except Exception:
            pass
        return out

    @property
    def last_physical(self) -> float:
        """最後一次真人操作的 time.monotonic()；監看開始後還沒有就回 0。"""
        if self._mode != "helper":
            return self._last_inproc
        last, _ev, _hb = self._read_shm()
        if not last or last <= self._since_tick:
            return 0.0
        return time.monotonic() - max(0, _K32.GetTickCount64() - last) / 1000.0

    @last_physical.setter
    def last_physical(self, value: float) -> None:
        if self._mode == "helper" and not value:   # 歸零＝從現在起重新計算
            self._since_tick = _K32.GetTickCount64()
            self._base_events = self._read_shm()[1]
        self._last_inproc = value

    @property
    def events(self) -> int:
        if self._mode == "helper":
            return max(0, self._read_shm()[1] - self._base_events)
        return self._events_inproc

    @events.setter
    def events(self, value: int) -> None:
        self._events_inproc = value

    def _start_helper(self) -> bool:
        if os.environ.get("SYNTRA_INPUT_HELPER", "1") == "0":
            return False
        try:
            import mmap
            import subprocess
            import sys
            name = f"Local\\SyntraPhysicalInput_{os.getpid()}_{int(time.time() * 1000) % 100000}"
            self._shm = mmap.mmap(-1, 64, tagname=name)   # 版面見 physical_input_helper.py
            exe = sys.executable
            pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
            if os.path.isfile(pyw):
                exe = pyw
            script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "physical_input_helper.py")
            argv = [exe, "-I", script, str(os.getpid()), name]
            if os.environ.get("SYNTRA_INPUT_TEST_USER_TAG"):   # 只給實機測試：模擬「真人」輸入的標記
                argv.append(str(int(os.environ["SYNTRA_INPUT_TEST_USER_TAG"])))
            self._helper = subprocess.Popen(argv,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL, close_fds=True)
            t0 = time.monotonic()
            while time.monotonic() - t0 < 5.0:
                if self._helper.poll() is not None:
                    break
                if self._read_shm()[2]:
                    self._mode = "helper"
                    self.hook_ok = True
                    self._since_tick = _K32.GetTickCount64()
                    self._base_events = self._read_shm()[1]
                    return True
                time.sleep(0.05)
        except Exception:
            pass
        self._kill_helper()
        return False

    def _kill_helper(self) -> None:
        try:
            if self._helper is not None and self._helper.poll() is None:
                self._helper.terminate()
        except Exception:
            pass
        self._helper = None
        if self._shm is not None:
            try:
                self._shm.close()
            except Exception:
                pass
        self._shm = None
        if self._mode == "helper":
            self._mode = ""
            self.hook_ok = False

    @classmethod
    def shared(cls) -> "PhysicalInputMonitor":
        with cls._inst_lock:
            if cls._inst is None:
                cls._inst = cls()
            return cls._inst

    # 掛勾回呼要非常快（太慢 Windows 會跳過掛勾），只更新時間戳
    def _on_mouse(self, n_code, w_param, l_param):
        if n_code >= 0:
            try:
                ms = ctypes.cast(l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                if not ms.flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED):
                    pt = (ms.pt.x, ms.pt.y)
                    jitter = (w_param == WM_MOUSEMOVE and self._last_pt is not None
                              and abs(pt[0] - self._last_pt[0]) + abs(pt[1] - self._last_pt[1]) < 3)
                    self._last_pt = pt
                    if not jitter:
                        self._last_inproc = time.monotonic()
                        self._events_inproc += 1
            except Exception:
                pass
        return _U32.CallNextHookEx(None, n_code, w_param, l_param)

    def _on_key(self, n_code, w_param, l_param):
        if n_code >= 0:
            try:
                kb = ctypes.cast(l_param, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                if not kb.flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED):
                    self._last_inproc = time.monotonic()
                    self._events_inproc += 1
            except Exception:
                pass
        return _U32.CallNextHookEx(None, n_code, w_param, l_param)

    def _run(self) -> None:
        u32 = _U32
        self._tid = ctypes.windll.kernel32.GetCurrentThreadId()
        self._procs = [_HOOKPROC(self._on_mouse), _HOOKPROC(self._on_key)]
        hooks = []
        try:
            for kind, proc in ((WH_MOUSE_LL, self._procs[0]), (WH_KEYBOARD_LL, self._procs[1])):
                h = u32.SetWindowsHookExW(kind, proc, None, 0)
                if h:
                    hooks.append(h)
            self.hook_ok = len(hooks) == 2
        finally:
            self._ready.set()
        msg = wintypes.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
        for h in hooks:
            u32.UnhookWindowsHookEx(h)
        self.hook_ok = False

    def start(self) -> "PhysicalInputMonitor":
        with self._lock:
            self._refs += 1
            if not self.running:
                self._kill_helper()
                self._base_idle, self._base_t = _last_input_idle(), time.monotonic()
                self._last_inproc, self._events_inproc = 0.0, 0
                if not self._start_helper():
                    self._mode = "inproc"
                    self._ready.clear()
                    self._thread = threading.Thread(target=self._run, name="physical-input-hook", daemon=True)
                    self._thread.start()
                    self._ready.wait(3.0)
        return self

    def stop(self) -> None:
        with self._lock:
            self._refs = max(0, self._refs - 1)
            if self._refs:
                return
            self._kill_helper()
            if self._thread is not None:
                if self._tid:
                    _U32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
                self._thread.join(2.0)
                self._thread = None
                self._tid = 0
            self._mode = ""

    @property
    def running(self) -> bool:
        if self._mode == "helper":
            if self._helper is None or self._helper.poll() is not None:
                return False
            hb = self._read_shm()[2]
            return bool(hb) and _K32.GetTickCount64() - hb < 3000
        return bool(self._thread and self._thread.is_alive() and self.hook_ok)

    def idle_seconds(self) -> float:
        """距離使用者上次「親手」操作幾秒；掛勾沒裝上就退回 GetLastInputInfo。"""
        if not self.running:
            return _last_input_idle()
        if not self.last_physical:   # 開始監看後還沒有真人操作：以開始時的閒置秒數往上加
            return self._base_idle + (time.monotonic() - self._base_t)
        return max(0.0, time.monotonic() - self.last_physical)


def physical_idle_seconds() -> Optional[float]:
    """有在監看真人輸入時回傳閒置秒數，否則回 None——給 context_guard 等模組優先採用，
    避免把 Syntra 自己的模擬點擊當成使用者在操作。"""
    m = PhysicalInputMonitor._inst
    if m is None or not m.running:
        return None
    return m.idle_seconds()


# ───────────────────────── 視窗與分頁快照 ─────────────────────────
_SHELL_CLASSES = {
    "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Progman", "WorkerW", "Windows.UI.Core.CoreWindow",
    "NotifyIconOverflowWindow", "TopLevelWindowForOverflowXamlIsland", "XamlExplorerHostIslandWindow",
    "ForegroundStaging", "MultitaskingViewFrame", "TaskListThumbnailWnd", "Windows.UI.Input.InputSite.WindowClass",
}
_TAB_PROCS = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe",
              "notepad.exe", "explorer.exe"}
_TAB_CLASSES_EXPLORER = {"CabinetWClass"}
DISCARD_WORDS = ("不要儲存", "不儲存", "不要存檔", "Don't Save", "Don’t Save", "Don't save", "Do&n't Save", "No")
CANCEL_WORDS = ("取消", "Cancel")
# 瀏覽器關閉時「還有下載沒完成／要關閉所有分頁嗎」的確認（Edge 下載其實已完成也常會問）：只用在測試新開的視窗
LEAVE_WORDS = ("取消下載並結束", "取消下載", "仍要結束", "仍要關閉", "結束", "全部關閉", "關閉全部", "離開",
               "Cancel download", "Cancel downloads", "Exit anyway", "Close anyway", "Exit", "Close all", "Leave")


@dataclass(frozen=True)
class WinInfo:
    hwnd: int
    pid: int
    proc: str
    title: str
    cls: str
    owner: int = 0


@dataclass(frozen=True)
class TabInfo:
    key: Tuple[int, ...]    # UIA RuntimeId（同一個分頁在存活期間不變）；拿不到時用 (0,) + 名稱雜湊
    name: str


def _proc_name(pid: int) -> str:
    try:
        import psutil
        return (psutil.Process(pid).name() or "").lower()
    except Exception:
        return ""


def _own_pids() -> Set[int]:
    """Syntra／測試腳本自己和它的祖先（主控台、終端機）：這些視窗永遠不關。"""
    pids = {os.getpid()}
    try:
        import psutil
        p = psutil.Process(os.getpid())
        for a in p.parents():
            pids.add(a.pid)
    except Exception:
        pass
    return pids


def _cloaked(hwnd: int) -> bool:
    try:
        val = ctypes.c_int(0)
        ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), 14, ctypes.byref(val), ctypes.sizeof(val))
        return bool(val.value)
    except Exception:
        return False


def list_windows() -> Dict[int, WinInfo]:
    """目前畫面上使用者看得到的頂層視窗（排除工作列、桌面、隱形 UWP 外框、工具小窗）。"""
    import win32con
    import win32gui
    import win32process
    out: Dict[int, WinInfo] = {}
    names: Dict[int, str] = {}

    def cb(h, _):
        try:
            if not win32gui.IsWindowVisible(h) or _cloaked(h):
                return True
            cls = win32gui.GetClassName(h) or ""
            if cls in _SHELL_CLASSES:
                return True
            ex = win32gui.GetWindowLong(h, win32con.GWL_EXSTYLE)
            if ex & win32con.WS_EX_TOOLWINDOW:
                return True
            l, t, r, b = win32gui.GetWindowRect(h)
            if not win32gui.IsIconic(h) and (r - l < 40 or b - t < 30):   # 縮到工作列的視窗也要算
                return True
            title = win32gui.GetWindowText(h) or ""
            pid = win32process.GetWindowThreadProcessId(h)[1]
            if pid not in names:
                names[pid] = _proc_name(pid)
            owner = win32gui.GetWindow(h, win32con.GW_OWNER) or 0
            out[h] = WinInfo(h, pid, names[pid], title, cls, owner)
        except Exception:
            pass
        return True
    win32gui.EnumWindows(cb, None)
    return out


def _has_tabs(w: WinInfo) -> bool:
    if w.proc not in _TAB_PROCS:
        return False
    return w.proc != "explorer.exe" or w.cls in _TAB_CLASSES_EXPLORER


def _uia_ctx():
    import uiautomation as auto
    init = getattr(auto, "UIAutomationInitializerInThread", None)
    return auto, (init() if init else None)


def _iter_tab_items(auto, root, max_nodes: int = 2500):
    """廣度走訪視窗的 UI 樹找分頁（TabItem），跳過網頁內容（Document），避免走進整個網頁。"""
    queue = [root]
    seen = 0
    while queue and seen < max_nodes:
        node = queue.pop(0)
        seen += 1
        try:
            kids = node.GetChildren()
        except Exception:
            continue
        for c in kids:
            try:
                ct = c.ControlTypeName
            except Exception:
                continue
            if ct == "TabItemControl":
                yield c
            elif ct != "DocumentControl":
                queue.append(c)


def _tab_key(c, name: str) -> Tuple[int, ...]:
    try:
        rid = tuple(int(x) for x in (c.GetRuntimeId() or ()))
        if rid:
            return rid
    except Exception:
        pass
    return (0, hash(name) & 0xFFFFFFFF)


def list_tabs(hwnd: int) -> List[TabInfo]:
    auto, ctx = _uia_ctx()
    try:
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return []
        out = []
        for c in _iter_tab_items(auto, root):
            name = (c.Name or "").strip()
            out.append(TabInfo(_tab_key(c, name), name))
        return out
    except Exception:
        return []
    finally:
        if ctx is not None:
            ctx.__exit__(None, None, None)


def _close_tab(hwnd: int, tab: TabInfo) -> bool:
    """只按那個分頁自己的「關閉」鈕（UIA Invoke，不送鍵盤、不搶焦點）。"""
    auto, ctx = _uia_ctx()
    try:
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return False
        for c in _iter_tab_items(auto, root):
            name = (c.Name or "").strip()
            if _tab_key(c, name) != tab.key:
                continue
            for b in c.GetChildren():
                if b.ControlTypeName == "ButtonControl":
                    try:
                        b.GetInvokePattern().Invoke()
                        return True
                    except Exception:
                        continue
            return False
        return True   # 已經不在了
    except Exception:
        return False
    finally:
        if ctx is not None:
            ctx.__exit__(None, None, None)


# ───────────────────────── 純邏輯：決定要關哪些（可單元測試） ─────────────────────────
def plan_cleanup(before: Dict[int, WinInfo], now: Dict[int, WinInfo], first_seen: Dict[Any, float],
                 user_inputs: List[float], own_pids: Set[int], keep: Optional[Callable[[WinInfo], bool]] = None,
                 user_window: float = 8.0) -> Tuple[List[WinInfo], List[Tuple[WinInfo, str]]]:
    """回傳 (要關的新視窗, [(留著的新視窗, 原因)])。
    first_seen：視窗第一次被看到的時間（monotonic）；user_inputs：真人輸入的時間點（monotonic）。"""
    close, left = [], []
    new = [w for h, w in now.items() if h not in before]
    new_hwnds = {w.hwnd for w in new}
    for w in new:
        if w.pid in own_pids:
            continue
        if keep is not None and keep(w):
            continue
        t = first_seen.get(w.hwnd)
        if t is not None and any(t - user_window <= u <= t + 1.0 for u in user_inputs):
            left.append((w, "出現前後您剛好在操作電腦，可能是您自己開的"))
            continue
        if w.owner and w.owner in new_hwnds:
            continue   # 新視窗底下的對話框：關主視窗時一起處理
        close.append(w)
    return close, left


def plan_tab_cleanup(before_tabs: Dict[int, List[TabInfo]], now_tabs: Dict[int, List[TabInfo]],
                     first_seen: Dict[Any, float], user_inputs: List[float],
                     user_window: float = 10.0) -> Tuple[List[Tuple[int, TabInfo]], List[Tuple[int, TabInfo, str]]]:
    """只處理「原本就開著的視窗」裡多出來的分頁（新視窗整個關掉即可）。永遠留下至少一個原本的分頁。"""
    close, left = [], []
    for hwnd, tabs in now_tabs.items():
        if hwnd not in before_tabs:
            continue
        old_keys = {t.key for t in before_tabs[hwnd]}
        old_names = [t.name for t in before_tabs[hwnd]]
        fresh = []
        for t in tabs:
            if t.key in old_keys:
                continue
            if t.key[:1] == (0,) and t.name in old_names:   # 沒有 RuntimeId 時用名稱比對
                old_names.remove(t.name)
                continue
            fresh.append(t)
        if len(fresh) >= len(tabs):   # 原本的分頁全不見了（例如被重新整理）→ 認不出來就不動
            for t in fresh:
                left.append((hwnd, t, "認不出哪些是原本的分頁"))
            continue
        for t in fresh:
            ts = first_seen.get((hwnd, t.key))
            if ts is not None and any(ts - user_window <= u <= ts + 1.0 for u in user_inputs):
                left.append((hwnd, t, "出現前後您剛好在操作電腦，可能是您自己開的"))
            else:
                close.append((hwnd, t))
    return close, left


# ───────────────────────── 測試現場 ─────────────────────────
@dataclass
class RestoreReport:
    closed_windows: List[str] = field(default_factory=list)
    closed_tabs: List[str] = field(default_factory=list)
    left_open: List[str] = field(default_factory=list)
    user_active_during: bool = False

    def summary(self) -> str:
        parts = []
        if self.closed_windows:
            parts.append(f"關掉 {len(self.closed_windows)} 個測試新開的視窗")
        if self.closed_tabs:
            parts.append(f"{len(self.closed_tabs)} 個分頁")
        if self.left_open:
            parts.append(f"留著 {len(self.left_open)} 個（{'；'.join(self.left_open[:3])}）")
        return "、".join(parts) if parts else "沒有需要關的視窗或分頁"

    def as_dict(self) -> Dict[str, Any]:
        return {"closed_windows": self.closed_windows, "closed_tabs": self.closed_tabs,
                "left_open": self.left_open, "user_active_during": self.user_active_during}


class DesktopSession:
    """一次測試的現場：start() 記錄、restore() 收拾。可重複 restore（每題收一次，最後再收一次）。"""

    def __init__(self, name: str = "測試", keep: Optional[Callable[[WinInfo], bool]] = None,
                 poll: float = 1.5, track_tabs: bool = True, log: Optional[Callable[[str], None]] = None):
        self.name = name
        self.keep = keep
        self.poll = poll
        self.track_tabs = track_tabs
        self.log = log or (lambda _m: None)
        self.monitor = PhysicalInputMonitor.shared()
        self.before: Dict[int, WinInfo] = {}
        self.before_tabs: Dict[int, List[TabInfo]] = {}
        self.first_seen: Dict[Any, float] = {}
        self.user_inputs: List[float] = []
        self.own_pids: Set[int] = set()
        self.started_at = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started = False

    # ---- 開始／結束
    def start(self) -> "DesktopSession":
        if self._started:
            return self
        self.own_pids = _own_pids()
        self.monitor.start()
        self.before = list_windows()
        self.before_tabs = {h: list_tabs(h) for h, w in self.before.items() if self.track_tabs and _has_tabs(w)}
        self.started_at = time.monotonic()
        self._stop.clear()
        self._thread = threading.Thread(target=self._watch, name="desktop-session-watch", daemon=True)
        self._thread.start()
        self._started = True
        n_tabs = sum(len(v) for v in self.before_tabs.values())
        self.log(f"🗂 {self.name}：開始前已有 {len(self.before)} 個視窗、{n_tabs} 個分頁，測完只關新開的")
        return self

    def stop(self) -> None:
        if not self._started:
            return
        self._stop.set()
        if self._thread:
            self._thread.join(5.0)
        self.monitor.stop()
        self._started = False

    def __enter__(self) -> "DesktopSession":
        return self.start()

    def __exit__(self, *exc) -> None:
        try:
            self.restore()
        finally:
            self.stop()

    # ---- 背景觀察：記下每個新視窗／分頁第一次出現的時間，以及真人輸入的時間
    def _note_input(self) -> None:
        lp = self.monitor.last_physical
        if lp and lp >= self.started_at and (not self.user_inputs or self.user_inputs[-1] != lp):
            self.user_inputs.append(lp)
            if len(self.user_inputs) > 2000:
                self.user_inputs = self.user_inputs[-1000:]

    def _watch(self) -> None:
        n = 0
        while not self._stop.wait(self.poll):
            n += 1
            try:
                self._note_input()
                now = time.monotonic()
                wins = list_windows()
                for h in wins:
                    if h not in self.before:
                        self.first_seen.setdefault(h, now)
                if self.track_tabs and n % 3 == 0:
                    for h in self.before_tabs:
                        if h in wins:
                            for t in list_tabs(h):
                                self.first_seen.setdefault((h, t.key), now)
            except Exception:
                pass

    # ---- 使用者是否在用電腦
    def user_idle_seconds(self) -> float:
        return self.monitor.idle_seconds()

    def user_active(self, within: float = 5.0) -> bool:
        """最近 within 秒內有沒有真人操作（Syntra 自己的模擬點擊不算）。"""
        self._note_input()
        return self.user_idle_seconds() < within

    def user_touched_since(self, t_monotonic: float) -> bool:
        self._note_input()
        return bool(self.monitor.last_physical and self.monitor.last_physical >= t_monotonic)

    def wait_for_user_idle(self, min_idle: float = 30.0, timeout: Optional[float] = None,
                           on_wait: Optional[Callable[[float], None]] = None, poll: float = 2.0) -> bool:
        """使用者在用電腦就先等，直到連續 min_idle 秒沒人操作；逾時回 False。"""
        t0 = time.monotonic()
        told = False
        while True:
            idle = self.user_idle_seconds()
            if idle >= min_idle:
                return True
            if not told:
                self.log(f"⏸ 偵測到您正在使用電腦，等您離開 {min_idle:.0f} 秒後再繼續測試")
                told = True
            if on_wait:
                on_wait(idle)
            if timeout is not None and time.monotonic() - t0 > timeout:
                return False
            time.sleep(poll)

    # ---- 收拾
    def restore(self, discard_unsaved: bool = False, wait: float = 10.0,
                kill_windowless: Iterable[str] = ()) -> RestoreReport:
        """關掉這次測試新開的視窗與分頁。discard_unsaved=True 只給題庫複本用；
        kill_windowless：這些程式名稱若是測試期間啟動、而且沒有任何視窗（自動化留下的背景執行個體）就結束。"""
        rep = RestoreReport()
        if not self._started:
            return rep
        self._note_input()
        rep.user_active_during = bool(self.user_inputs)
        try:
            now = list_windows()
        except Exception as e:
            rep.left_open.append(f"讀不到視窗清單：{e}")
            return rep
        t = time.monotonic()
        for h in now:
            if h not in self.before:
                self.first_seen.setdefault(h, t)
        close, left = plan_cleanup(self.before, now, self.first_seen, self.user_inputs, self.own_pids, self.keep)
        rep.left_open += [f"{w.title or w.proc}：{why}" for w, why in left]

        # 先關分頁（原本就開著的瀏覽器／記事本／檔案總管裡多出來的）
        if self.track_tabs:
            now_tabs = {h: list_tabs(h) for h in self.before_tabs if h in now}
            for h, tabs in now_tabs.items():
                for tb in tabs:
                    self.first_seen.setdefault((h, tb.key), t)
            tclose, tleft = plan_tab_cleanup(self.before_tabs, now_tabs, self.first_seen, self.user_inputs)
            rep.left_open += [f"分頁「{tb.name}」：{why}" for _h, tb, why in tleft]
            tried = []
            for h, tb in tclose:
                if _close_tab(h, tb):
                    tried.append((h, tb))
                else:
                    rep.left_open.append(f"分頁「{tb.name}」：找不到它的關閉鈕")
            if tried:
                time.sleep(1.2)
                self._handle_prompts(set(now), rep, discard_unsaved, time.monotonic() + 4)
                self._confirm_tabs(tried, rep, discard_unsaved)

        # 再關新視窗（WM_CLOSE＝按右上角 X）
        if close:
            import win32con
            import win32gui
            for w in close:
                try:
                    win32gui.PostMessage(w.hwnd, win32con.WM_CLOSE, 0, 0)
                except Exception:
                    pass
            self._handle_prompts(set(now), rep, discard_unsaved,
                                 time.monotonic() + wait, targets={w.hwnd: w for w in close})

        if kill_windowless:
            self._kill_windowless({n.lower() for n in kill_windowless}, rep)
        if rep.closed_windows or rep.closed_tabs or rep.left_open:
            self.log(f"🧹 {self.name}：{rep.summary()}")
        # 收完以目前畫面當新的基準（留下的不再重複回報）
        self.before = list_windows()
        if self.track_tabs:
            self.before_tabs = {h: list_tabs(h) for h, w in self.before.items() if _has_tabs(w)}
        self.first_seen.clear()
        return rep

    def _confirm_tabs(self, tried: List[Tuple[int, TabInfo]], rep: RestoreReport, discard: bool) -> None:
        """確認分頁真的關了；記事本這類把「要儲存嗎」畫在視窗裡的，依 discard 按「不要儲存」或「取消」。"""
        for h, tb in tried:
            if not any(t.key == tb.key for t in list_tabs(h)):
                rep.closed_tabs.append(tb.name or "(未命名分頁)")
                continue
            btn = _find_button(h, DISCARD_WORDS if discard else CANCEL_WORDS)
            if btn is not None:
                try:
                    btn.GetInvokePattern().Invoke()
                except Exception:
                    pass
                time.sleep(1.0)
            if discard and not any(t.key == tb.key for t in list_tabs(h)):
                rep.closed_tabs.append(tb.name or "(未命名分頁)")
            else:
                rep.left_open.append(f"分頁「{tb.name}」：有未儲存的內容，沒有替您丟掉" if not discard
                                     else f"分頁「{tb.name}」：關不掉")

    def _handle_prompts(self, known: Set[int], rep: RestoreReport, discard: bool, deadline: float,
                        targets: Optional[Dict[int, WinInfo]] = None) -> None:
        """等視窗關掉；中途冒出「要儲存嗎」就依 discard 按「不要儲存」或「取消」。"""
        import win32gui
        targets = dict(targets or {})
        answered: Set[int] = set()
        nudged: Set[int] = set()
        t_start = time.monotonic()
        while time.monotonic() < deadline:
            time.sleep(0.8)
            for h in [h for h in targets if not win32gui.IsWindow(h)]:
                w = targets.pop(h)
                rep.closed_windows.append(w.title or w.proc)
            if discard and time.monotonic() - t_start > 2.0:
                # 瀏覽器把「下載還沒完成」畫在視窗裡、不是另開對話框：找它的確認鈕按下去（只限測試新開的視窗）
                for h, w in list(targets.items()):
                    if h in nudged or w.proc not in _TAB_PROCS:
                        continue
                    nudged.add(h)
                    btn = _find_button(h, LEAVE_WORDS)
                    if btn is not None:
                        try:
                            btn.GetInvokePattern().Invoke()
                        except Exception:
                            pass
            cur = list_windows()
            # 只處理「我們正在關的視窗」跳出的確認框（屬於它、或同一個程式的對話框）；
            # 使用者原本開著的程式跳出的「要儲存嗎」不能替他按「不要儲存」
            target_pids = {t.pid for t in targets.values()}
            prompts = [w for h, w in cur.items() if h not in known and h not in answered
                       and w.pid not in self.own_pids
                       and (w.owner in targets
                            or (w.cls in ("#32770", "NUIDialog") and w.pid in target_pids))]
            for p in prompts:
                answered.add(p.hwnd)
                btn = _find_button(p.hwnd, DISCARD_WORDS if discard else CANCEL_WORDS)
                if btn is not None:
                    try:
                        btn.GetInvokePattern().Invoke()
                    except Exception:
                        pass
                if not discard:
                    owner = targets.pop(p.owner, None)
                    rep.left_open.append(f"{(owner.title if owner else p.title) or p.proc}：有未儲存的內容，沒有替您丟掉")
            if not targets and not prompts:
                break
        for w in targets.values():
            why = ("關閉時要求確認（例如還有下載沒完成），沒找到可按的確認鈕" if w.proc in _TAB_PROCS
                   else "沒有回應關閉（可能有確認視窗或需要系統管理員權限）")
            rep.left_open.append(f"{w.title or w.proc}：{why}")

    def _kill_windowless(self, names: Set[str], rep: RestoreReport) -> None:
        try:
            import psutil
            import win32gui
            import win32process
            with_win: Set[int] = set()

            def cb(h, _):
                if win32gui.IsWindowVisible(h):
                    with_win.add(win32process.GetWindowThreadProcessId(h)[1])
                return True
            win32gui.EnumWindows(cb, None)
            start_wall = time.time() - (time.monotonic() - self.started_at)
            for p in psutil.process_iter(["name", "create_time"]):
                if (p.info["name"] or "").lower() in names and p.pid not in with_win \
                        and (p.info["create_time"] or 0) >= start_wall:
                    p.terminate()
                    rep.closed_windows.append(f"{p.info['name']}（背景執行個體）")
        except Exception:
            pass


def _find_button(hwnd: int, words: Tuple[str, ...]):
    auto, ctx = _uia_ctx()
    try:
        root = auto.ControlFromHandle(hwnd)
        queue, seen = [root], 0
        while queue and seen < 400:
            node = queue.pop(0)
            seen += 1
            for c in node.GetChildren():
                if c.ControlTypeName == "ButtonControl":
                    name = (c.Name or "").replace("&", "").strip()
                    if any(name == w.replace("&", "") or name.startswith(w.replace("&", "") + "(") for w in words):
                        return c
                queue.append(c)
    except Exception:
        return None
    finally:
        if ctx is not None:
            ctx.__exit__(None, None, None)
    return None


def automation_browser_keep(profile_dir: Optional[str]) -> Callable[[WinInfo], bool]:
    """題庫用：Syntra 自動化瀏覽器（專用設定檔）的視窗每題之間保留，整輪結束才關。"""
    prof = (profile_dir or "").lower().replace("/", "\\")
    cache: Dict[int, bool] = {}

    def keep(w: WinInfo) -> bool:
        if not prof or w.proc not in _TAB_PROCS:
            return False
        if w.pid not in cache:
            try:
                import psutil
                cmd = " ".join(psutil.Process(w.pid).cmdline()).lower().replace("/", "\\")
                cache[w.pid] = prof in cmd
            except Exception:
                cache[w.pid] = False
        return cache[w.pid]
    return keep
