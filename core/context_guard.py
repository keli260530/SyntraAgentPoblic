import ctypes
from ctypes import wintypes
import os
from typing import Any, Dict, Optional, Tuple
import psutil
import win32gui
import win32process


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


class ContextGuard:
    """
    情境感知免打擾與防搶焦點引擎：
    自動偵測使用者是否正在「打遊戲」、「看影片」或「做功課/主動操作滑鼠鍵盤」。
    在這些情境下嚴格禁止搶奪畫面焦點或移動實體游標，並自動調降背景資源佔用。
    """

    GAME_KEYWORDS = {
        "valorant", "league of legends", "leagueclient", "genshin", "yuanshen",
        "starrail", "zenless", "cs2", "csgo", "dota2", "apex", "overwatch",
        "minecraft", "javaw", "eldenring", "monsterhunter", "cyberpunk",
        "palworld", "blackmyth", "wukong", "helldivers", "baldursgate",
        "fortnite", "pubg", "roblox", "steam_app", "unreal", "unity",
    }

    VIDEO_PLAYERS = {
        "potplayer", "potplayermini64", "vlc", "mpv", "mpc-hc", "mpc-be",
        "kmplayer", "wmplayer", "netflix", "disney+",
    }

    VIDEO_TITLE_KEYWORDS = {
        "youtube", "netflix", "bilibili", "巴哈姆特動畫瘋", "動畫瘋",
        "twitch", "disney+", "prime video", "iqiyi", "愛奇藝", "播放",
    }

    HOMEWORK_OR_WORK_KEYWORDS = {
        "word", "winword", "powerpnt", "excel", "onenote", "notion",
        "obsidian", "overleaf", "acrobat", "pdf", "visual studio",
        "devcpp", "codeblocks", "intellij", "pycharm", "eclipse",
    }

    def __init__(self, settings_manager):
        self.settings_manager = settings_manager
        self._current_proc = psutil.Process(os.getpid())
        self._is_throttled = False

    def get_idle_seconds(self) -> float:
        """取得使用者最後一次操作實體滑鼠或鍵盤至今的秒數（處理 32-bit unsigned TickCount 溢位）"""
        try:   # 測試進行中有真人輸入監看：只算使用者親手的操作，Syntra 自己的模擬點擊不算
            from core.test_session_guard import physical_idle_seconds
            phys = physical_idle_seconds()
            if phys is not None:
                return phys
        except Exception:
            pass
        try:
            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
            if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
                tick = ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF
                last_time = lii.dwTime & 0xFFFFFFFF
                millis = (tick - last_time) & 0xFFFFFFFF
                # 若在沙盒環境 dwTime 為 0，代表無權限讀取實體輸入，視為閒置
                if last_time == 0:
                    return 999.0
                return max(0.0, millis / 1000.0)
        except Exception:
            pass
        return 999.0

    @staticmethod
    def _get_monitor_rect_for_window(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
        """取得目標視窗所屬螢幕（支援主螢幕與任意正負座標副螢幕）的實體矩形。"""
        if not hwnd:
            return None
        try:
            class _MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT),
                    ("dwFlags", wintypes.DWORD),
                ]

            MONITOR_DEFAULTTONEAREST = 2
            hmon = ctypes.windll.user32.MonitorFromWindow(int(hwnd), MONITOR_DEFAULTTONEAREST)
            if not hmon:
                return None
            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            if ctypes.windll.user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                r = mi.rcMonitor
                return (int(r.left), int(r.top), int(r.right), int(r.bottom))
        except Exception:
            pass
        return None

    @staticmethod
    def _query_os_notification_state() -> int:
        """查詢 Windows 原生 SHQueryUserNotificationState：
        3 = QUNS_RUNNING_D3D_FULL_SCREEN (Direct3D 全螢幕遊戲)
        4 = QUNS_PRESENTATION_MODE (全螢幕簡報投影)
        """
        try:
            quns = ctypes.c_int(0)
            if ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(quns)) == 0:
                return int(quns.value)
        except Exception:
            pass
        return 0

    @staticmethod
    def _is_system_audio_active(threshold: float = 0.005) -> bool:
        """透過 Windows Core Audio COM (IAudioMeterInformation) 零依賴讀取預設音訊輸出峰值，
        解決使用者視窗化看長影片手放開超過 120 秒被誤判為閒置的盲點。"""
        try:
            import comtypes  # 若無 comtypes 則走下方 ctypes COM vtable
        except Exception:
            pass
        try:
            class _GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", ctypes.c_uint32),
                    ("Data2", ctypes.c_uint16),
                    ("Data3", ctypes.c_uint16),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

                @classmethod
                def from_str(cls, s: str) -> "_GUID":
                    import uuid
                    u = uuid.UUID(s)
                    b = u.bytes_le
                    return cls.from_buffer_copy(b)

            ole32 = ctypes.windll.ole32
            ole32.CoInitializeEx(None, 0)
            CLSID_MMDeviceEnumerator = _GUID.from_str("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
            IID_IMMDeviceEnumerator = _GUID.from_str("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
            IID_IAudioMeterInformation = _GUID.from_str("{C02216F6-8C67-4B5B-9D00-D008E73E0064}")

            enum_ptr = ctypes.c_void_p()
            hr = ole32.CoCreateInstance(
                ctypes.byref(CLSID_MMDeviceEnumerator), None, 23,
                ctypes.byref(IID_IMMDeviceEnumerator), ctypes.byref(enum_ptr)
            )
            if hr != 0 or not enum_ptr.value:
                return False
            try:
                vtbl = ctypes.cast(ctypes.cast(enum_ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
                # IMMDeviceEnumerator::GetDefaultAudioEndpoint (index 4): (this, eRender=0, eMultimedia=1, &ppEndpoint)
                get_ep = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p))(vtbl[4])
                dev_ptr = ctypes.c_void_p()
                if get_ep(enum_ptr, 0, 1, ctypes.byref(dev_ptr)) != 0 or not dev_ptr.value:
                    return False
                try:
                    d_vtbl = ctypes.cast(ctypes.cast(dev_ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
                    # IMMDevice::Activate (index 3): (this, iid, dwClsCtx, pActivationParams, &ppInterface)
                    activate = ctypes.WINFUNCTYPE(
                        ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
                    )(d_vtbl[3])
                    meter_ptr = ctypes.c_void_p()
                    if activate(dev_ptr, ctypes.byref(IID_IAudioMeterInformation), 23, None, ctypes.byref(meter_ptr)) != 0 or not meter_ptr.value:
                        return False
                    try:
                        m_vtbl = ctypes.cast(ctypes.cast(meter_ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
                        # IAudioMeterInformation::GetPeakValue (index 3): (this, &pfPeak)
                        get_peak = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(ctypes.c_float))(m_vtbl[3])
                        peak = ctypes.c_float(0.0)
                        if get_peak(meter_ptr, ctypes.byref(peak)) == 0:
                            return float(peak.value) > threshold
                    finally:
                        ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(
                            ctypes.cast(ctypes.cast(meter_ptr, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))[2]
                        )(meter_ptr)
                finally:
                    ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(d_vtbl[2])(dev_ptr)
            finally:
                ctypes.WINFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(vtbl[2])(enum_ptr)
        except Exception:
            pass
        return False

    def get_foreground_window_info(self) -> Dict[str, Any]:
        """取得目前前景視窗的 HWND、標題、執行檔名稱與是否全螢幕"""
        try:
            hwnd = win32gui.GetForegroundWindow()
            if not hwnd:
                return {"hwnd": 0, "title": "", "process_name": "", "is_fullscreen": False}

            title = win32gui.GetWindowText(hwnd) or ""
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc_name = ""
            if pid > 0:
                try:
                    proc_name = psutil.Process(pid).name().lower()
                except Exception:
                    pass

            # 檢查是否全螢幕（支援主螢幕與正負座標多螢幕，透過 MonitorFromWindow 比對所屬螢幕矩形）
            is_fullscreen = False
            try:
                cls_name = win32gui.GetClassName(hwnd)
                if cls_name not in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                    rect = win32gui.GetWindowRect(hwnd)
                    win_w = rect[2] - rect[0]
                    win_h = rect[3] - rect[1]
                    mon_rect = self._get_monitor_rect_for_window(hwnd)
                    if mon_rect is not None:
                        ml, mt, mr, mb = mon_rect
                        mw, mh = mr - ml, mb - mt
                        if win_w >= mw - 2 and win_h >= mh - 2 and rect[0] <= ml + 2 and rect[1] <= mt + 2:
                            is_fullscreen = True
                    else:
                        screen_w = ctypes.windll.user32.GetSystemMetrics(0)
                        screen_h = ctypes.windll.user32.GetSystemMetrics(1)
                        if win_w >= screen_w and win_h >= screen_h and rect[0] <= 0 and rect[1] <= 0:
                            is_fullscreen = True
            except Exception:
                pass

            return {
                "hwnd": hwnd,
                "pid": pid,
                "title": title,
                "process_name": proc_name,
                "is_fullscreen": is_fullscreen,
            }
        except Exception:
            return {"hwnd": 0, "title": "", "process_name": "", "is_fullscreen": False}

    def evaluate_state(self) -> Dict[str, Any]:
        """
        評估目前使用者的電腦狀態：
        回傳 mode: 'NORMAL' | 'GAMING' | 'VIDEO' | 'HOMEWORK_ACTIVE' | 'MANUAL_DND'
        """
        cfg = self.settings_manager.get_raw().get("dnd", {})
        idle_sec = self.get_idle_seconds()
        fg = self.get_foreground_window_info()
        title_lower = fg["title"].lower()
        proc_lower = fg["process_name"].replace(".exe", "").lower()

        if cfg.get("manual_dnd", False):
            self._apply_resource_throttle(True)
            return {
                "mode": "MANUAL_DND",
                "label": "🔕 手動免打擾模式",
                "can_use_foreground": False,
                "reason": "你已手動開啟免打擾模式：任務照常在背景實作與執行，不搶奪或佔用前端畫面",
                "idle_seconds": round(idle_sec, 1),
                "foreground": fg,
            }

        # 1. 偵測遊戲模式 / D3D 全螢幕 / 簡報投影模式
        quns_state = self._query_os_notification_state() if fg.get("hwnd") else 0
        if cfg.get("auto_detect_game", True):
            is_game_proc = any(k in proc_lower or k in title_lower for k in self.GAME_KEYWORDS)
            is_d3d_or_presentation = quns_state in (3, 4) and proc_lower not in (
                "chrome", "msedge", "firefox", "brave", "opera", "explorer", "python"
            )
            is_fullscreen_non_browser = (
                fg["is_fullscreen"]
                and proc_lower not in ("chrome", "msedge", "firefox", "brave", "opera", "explorer", "python")
                and not any(v in proc_lower for v in self.VIDEO_PLAYERS)
            )
            if is_game_proc or is_fullscreen_non_browser or is_d3d_or_presentation:
                self._apply_resource_throttle(True)
                return {
                    "mode": "GAMING",
                    "label": f"🎮 遊戲/簡報免打擾 ({fg['process_name'] or fg['title'][:20]})",
                    "can_use_foreground": False,
                    "reason": f"偵測到正在執行遊戲、全螢幕或簡報程式 ({fg['title'][:30]})，已鎖定背景低耗能模式並改由 Discord 通知",
                    "idle_seconds": round(idle_sec, 1),
                    "foreground": fg,
                }

        # 2. 偵測看影片模式（結合真實音訊輸出峰值，視窗化看超過 2 分鐘長片也不誤判閒置）
        if cfg.get("auto_detect_video", True):
            is_video_player = any(v in proc_lower for v in self.VIDEO_PLAYERS)
            is_video_title = any(v in title_lower for v in self.VIDEO_TITLE_KEYWORDS)
            audio_playing = self._is_system_audio_active() if (is_video_title or fg["is_fullscreen"]) and idle_sec >= 120 else False
            if is_video_player or (is_video_title and (fg["is_fullscreen"] or idle_sec < 120 or audio_playing)):
                self._apply_resource_throttle(True)
                return {
                    "mode": "VIDEO",
                    "label": f"🎬 觀影免打擾 ({fg['title'][:22]})",
                    "can_use_foreground": False,
                    "reason": f"偵測到正在觀看影片 ({fg['title'][:30]})，禁止彈窗或搶奪畫面焦點",
                    "idle_seconds": round(idle_sec, 1),
                    "foreground": fg,
                }

        # 3. 偵測正在操作軟體 / 主動操作滑鼠鍵盤：自動退讓 CPU 優先權確保前景軟體順暢，禁止搶畫面但背景任務照常執行
        wait_threshold = float(cfg.get("user_idle_Wait_seconds", 4.0))
        if cfg.get("protect_homework_focus", True) and idle_sec < wait_threshold:
            self._apply_resource_throttle(True)
            return {
                "mode": "HOMEWORK_ACTIVE",
                "label": f"✍️ 使用者操作中・背景無感執行 (閒置 {idle_sec:.1f}s)",
                "can_use_foreground": False,
                "reason": (
                    f"使用者正在操作前景軟體 ({fg['title'][:25]})：嚴禁搶奪焦點、彈出視窗或移動實體滑鼠，"
                    "請直接改用背景工具（檔案讀寫、背景指令、無障礙 ui_invoke/ui_type、Office COM 或幽靈桌面 ghost_*）繼續完成任務，不可停擺"
                ),
                "idle_seconds": round(idle_sec, 1),
                "foreground": fg,
            }

        self._apply_resource_throttle(False)

        return {
            "mode": "NORMAL",
            "label": "🟢 待命 / 可執行前景與背景操作",
            "can_use_foreground": True,
            "reason": "桌面處於閒置且非遊戲/觀影狀態，可安全操作",
            "idle_seconds": round(idle_sec, 1),
            "foreground": fg,
        }

    def can_take_foreground_control(self) -> Tuple[bool, str, Dict[str, Any]]:
        state = self.evaluate_state()
        return state["can_use_foreground"], state["reason"], state

    def is_dnd_active(self) -> bool:
        """是否處於免打擾狀態（手動 DND / 遊戲 / 觀影）：任務照常於背景實作，但不可搶奪或佔用前端畫面。"""
        try:
            state = self.evaluate_state()
            return state.get("mode") in ("MANUAL_DND", "GAMING", "VIDEO")
        except Exception:
            return False

    def _apply_resource_throttle(self, enable: bool):
        """在打遊戲或看影片時自動降低本程序 CPU 優先權，避免搶佔遊戲幀率"""
        if enable == self._is_throttled:
            return
        try:
            if enable:
                self._current_proc.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
            else:
                self._current_proc.nice(psutil.NORMAL_PRIORITY_CLASS)
            self._is_throttled = enable
        except Exception:
            pass
