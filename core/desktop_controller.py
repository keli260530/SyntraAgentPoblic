import asyncio
import base64
import ctypes
import io
import math
import os
import random
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple
from PIL import Image, ImageDraw, ImageFont, ImageGrab
import psutil
from pynput.keyboard import Controller as KeyboardController, Key
from pynput.mouse import Button, Controller as MouseController
import win32con
import win32gui
import win32process
import win32ui

from core.accessibility_engine import accessibility_engine, AccessibilityEngine


_CMD_BUILTINS = {"ver", "vol", "assoc", "ftype", "mklink", "dir", "type", "set", "path", "copy", "del", "ren", "md", "rd"}


def _shell_hint(command: str, stdout: str, stderr: str, is_linux: bool) -> str:
    """指令沒拿到結果時，給 AI 一句像有經驗的人會給的提示（不解析語系相關的文字，只看錯誤類型與輸出是否為空）"""
    if is_linux:
        return ""
    cmd = (command or "").strip()
    first = cmd.split()[0].lower() if cmd.split() else ""
    if "CommandNotFoundException" in stderr:
        if first in _CMD_BUILTINS:
            return f"「{first}」是 cmd 的內建指令，PowerShell 沒有；可改用 cmd /c {cmd}，或用對應的 PowerShell 指令。"
        return "PowerShell 找不到這個指令。系統資訊請用 get_system_info，檔案請用 list_folder／grep_files，不要卡在同一個指令。"
    low = cmd.lower()
    if not (stdout or "").strip() and not (stderr or "").strip() and any(k in low for k in ("findstr", "select-string", "| where", "|where")):
        return ("篩選後沒有任何輸出：系統指令的輸出會隨語系與編碼不同，篩選字可能對不上。"
                "先不加篩選看原始輸出，或改用 get_system_info／grep_files 這類結構化工具。")
    return ""


UI_INVOKE_RETURN_SEC = 6.0


async def invoke_without_hanging(fn, *args, label: str = "") -> Dict[str, Any]:
    """UIA Invoke 按下「會開對話框（modal）」的按鈕／選單時，呼叫會一直卡到對話框關掉才返回。
    人按下去會立刻看到對話框跳出來：這裡最多等 UI_INVOKE_RETURN_SEC 秒，沒返回就先回報「已按下、應該開了對話框」，
    卡住的那個呼叫留在背景執行緒，對話框關掉後自己結束。"""
    task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=UI_INVOKE_RETURN_SEC)
    except asyncio.TimeoutError:
        return {
            "ok": True, "action": "native_invoke", "likely_modal_dialog": True,
            "message": (f"已按下「{label}」，但它沒有立刻返回：通常是開了一個對話框（例如「關於」、確認視窗）在等使用者。"
                        "請用 list_windows 找新出現的視窗，再用 inspect_accessibility_tree 或 ocr_screen 讀它的內容；"
                        "讀完可按對話框上的「確定」關掉。"),
        }


def _kill_tree(pid: int) -> None:
    """終止行程與它開出來的所有子行程（powershell 底下跑的 python / node 等）。"""
    import psutil
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    procs = parent.children(recursive=True) + [parent]
    for p in procs:
        try:
            p.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(procs, timeout=3)


class DesktopController:
    """
    背景優先 + 前景擬人雙軌桌面操控引擎：
    1. 背景不搶焦點模式：透過 Win32 PrintWindow (PW_RENDERFULLCONTENT) 擷取背景視窗畫面、執行無視窗背景指令與檢查專案檔。
    2. 前景擬人操控模式：搭配 Set-of-Mark 視覺座標格線、三次貝茲曲線平滑滑鼠軌跡、剪貼簿安全備份還原。
    3. 嚴格受 ContextGuard (防搶遊戲/影片/寫功課畫面) 與 SecurityGuard (防主動下單/敏感視窗遮罩) 管控。
    """

    PW_RENDERFULLCONTENT = 0x00000002

    def __init__(self, context_guard, security_guard):
        from core.process_utils import ensure_dpi_aware
        ensure_dpi_aware()  # 不同縮放比例的螢幕上，截圖座標與點擊座標才會一致
        self.context_guard = context_guard
        self.security_guard = security_guard
        self._running_procs = set()  # 正在執行的背景指令（緊急停止時一併終止）
        self.mouse = MouseController()
        self.keyboard = KeyboardController()
        self.accessibility: AccessibilityEngine = accessibility_engine
        self.last_yield_choice = ""
        if os.environ.get("SYNTRA_INPUT_MONITOR", "1") != "0":
            try:   # 常駐真人輸入監看：只認使用者親手的鍵盤滑鼠，Syntra 自己的模擬點擊不算「使用者在用」
                from core.test_session_guard import PhysicalInputMonitor
                PhysicalInputMonitor.shared().start()
                from core.input_firewall import install_blockable_cursor_moves
                install_blockable_cursor_moves()   # 游標移動也走得過輸入防火牆，使用者一碰就擋
            except Exception:
                pass
        try:
            from core.screen_yield import screen_yield
            screen_yield.bind(getattr(context_guard, "settings_manager", None))
        except Exception:
            pass

    @staticmethod
    def user_touched_since(t0: float) -> bool:
        """從 t0（time.monotonic()）之後，使用者有沒有親手碰過鍵盤滑鼠。沒有監看時一律回 False。"""
        try:
            from core.test_session_guard import PhysicalInputMonitor
            m = PhysicalInputMonitor._inst
            if m is None or not m.running:
                return False
            lp = m.last_physical
            return bool(lp) and lp >= t0
        except Exception:
            return False

    @staticmethod
    def interrupted_result(what: str) -> Dict[str, Any]:
        return {
            "ok": False,
            "interrupted_by_user": True,
            "message": (f"{what}途中使用者動了鍵盤或滑鼠，為了不跟使用者搶，已立刻停下（剩下的步驟沒有做）。"
                        "請改用不佔畫面的方式繼續（ui_invoke／ui_type、讀寫檔案、ghost_* 背景桌面），"
                        "或稍後使用者離開電腦再做。"),
        }

    def kill_running_commands(self) -> int:
        """緊急停止：終止所有正在執行的背景指令及其子行程，回傳終止數量。"""
        killed = 0
        for p in list(self._running_procs):
            try:
                p._syntra_killed = True
                _kill_tree(p.pid)
                killed += 1
            except Exception:
                pass
        return killed

    def list_open_windows(self) -> List[Dict[str, Any]]:
        """列出目前桌面上所有可見的應用程式視窗，第一項固定為『目前桌面全螢幕畫面』"""
        screen_w = ctypes.windll.user32.GetSystemMetrics(0)
        screen_h = ctypes.windll.user32.GetSystemMetrics(1)

        windows: List[Dict[str, Any]] = [
            {
                "hwnd": 0,
                "pid": 0,
                "title": f"🖥️ 目前桌面全螢幕 (主螢幕 {screen_w}x{screen_h} 完整畫面)",
                "process_name": "DesktopScreen",
                "is_minimized": False,
                "rect": {"left": 0, "top": 0, "right": screen_w, "bottom": screen_h, "width": screen_w, "height": screen_h},
            }
        ]

        import ctypes.wintypes as _wt
        _user32 = ctypes.WinDLL("user32", use_last_error=True)
        _user32.IsWindowVisible.argtypes = [_wt.HWND]
        _user32.IsWindowVisible.restype = _wt.BOOL
        _user32.IsIconic.argtypes = [_wt.HWND]
        _user32.IsIconic.restype = _wt.BOOL
        _user32.GetWindowTextLengthW.argtypes = [_wt.HWND]
        _user32.GetWindowTextLengthW.restype = ctypes.c_int
        _user32.GetWindowTextW.argtypes = [_wt.HWND, _wt.LPWSTR, ctypes.c_int]
        _user32.GetWindowTextW.restype = ctypes.c_int

        @ctypes.WINFUNCTYPE(_wt.BOOL, _wt.HWND, _wt.LPARAM)
        def _enum_cb(hwnd, _):
            try:
                if not _user32.IsWindowVisible(hwnd):
                    return True
                t_len = _user32.GetWindowTextLengthW(hwnd)
                if t_len <= 0:
                    return True
                t_buf = ctypes.create_unicode_buffer(t_len + 1)
                _user32.GetWindowTextW(hwnd, t_buf, t_len + 1)
                title = (t_buf.value or "").strip()
                # 排除純背景系統無用視窗（同時相容中／英／日系統語系）
                if not title or title in ("Program Manager", "Settings", "設定", "设置", "Microsoft Text Input Application"):
                    return True
                is_min = bool(_user32.IsIconic(hwnd))
                rect = win32gui.GetWindowRect(hwnd)
                w = rect[2] - rect[0]
                h = rect[3] - rect[1]
                if is_min:
                    # 最小化視窗在 Windows 中 GetWindowRect 高度僅約 28px，改取還原後的正常尺寸，不可誤濾！
                    try:
                        nr = win32gui.GetWindowPlacement(hwnd)[4]
                        rect = (int(nr[0]), int(nr[1]), int(nr[2]), int(nr[3]))
                        w = max(0, rect[2] - rect[0])
                        h = max(0, rect[3] - rect[1])
                    except Exception:
                        pass
                elif w < 50 or h < 50:
                    return True
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                proc_name = ""
                if pid > 0:
                    try:
                        proc_name = psutil.Process(pid).name()
                    except Exception:
                        pass
                windows.append({
                    "hwnd": int(hwnd),
                    "pid": int(pid),
                    "title": title,
                    "process_name": proc_name,
                    "is_minimized": is_min,
                    "rect": {"left": rect[0], "top": rect[1], "right": rect[2], "bottom": rect[3], "width": w, "height": h},
                })
            except Exception:
                pass
            return True

        try:
            _user32.EnumWindows(_enum_cb, 0)
        except Exception:
            pass

        # 併入隔離幽靈桌面 (Ghost Desktop) 中執行的可視視窗，使視窗卡片流與背景監督工具可無縫預覽
        try:
            from core.ghost_desktop_worker import ghost_worker
            seen_hwnds = {int(w["hwnd"]) for w in windows}
            for gw in ghost_worker.get_windows_info(visible_only=True):
                gh = int(gw.get("hwnd") or 0)
                gtitle = (gw.get("title") or "").strip()
                grect = gw.get("rect") or {}
                gw_w = int(grect.get("width") or 0)
                gw_h = int(grect.get("height") or 0)
                if gh <= 0 or gh in seen_hwnds or not gtitle or gw_w < 50 or gw_h < 50:
                    continue
                if gtitle in ("Program Manager", "Settings", "設定", "设置", "Microsoft Text Input Application", "Default IME", "MSCTFIME UI"):
                    continue
                seen_hwnds.add(gh)
                windows.append({
                    "hwnd": gh,
                    "pid": int(gw.get("pid") or 0),
                    "title": f"👻 [幽靈桌面] {gtitle}",
                    "raw_title": gtitle,
                    "process_name": str(gw.get("process_name") or ""),
                    "is_minimized": bool(gw.get("is_minimized", False)),
                    "is_ghost": True,
                    "desktop": str(gw.get("desktop") or ghost_worker.desktop_name),
                    "rect": grect,
                })
        except Exception:
            pass

        return windows

    def find_window(self, keyword: str) -> Optional[Dict[str, Any]]:
        kw = keyword.lower().strip()
        for w in self.list_open_windows():
            if kw in w["title"].lower() or kw in w["process_name"].lower():
                return w
        return None

    def capture_window_background(
        self,
        hwnd: int,
        draw_grid: bool = False,
        allow_gdi_fallback: bool = True,
    ) -> Tuple[Optional[Image.Image], Dict[str, Any]]:
        """
        擷取指定視窗或整個桌面螢幕：
        若 hwnd == 0，代表擷取『目前桌面全螢幕畫面』；
        若 hwnd > 0，優先使用長駐 Windows Graphics Capture (WGC) 零游標轉圈擷取，
        僅於 WGC 不可用或視窗最小化且 allow_gdi_fallback=True 時，才退回 PrintWindow。
        """
        if hwnd == 0:
            img, meta = self.capture_desktop(draw_grid=draw_grid)
            return img, {
                "hwnd": 0,
                "title": "🖥️ 目前桌面全螢幕 (完整畫面)",
                "rect": (0, 0, meta["width"], meta["height"]),
                "redacted_windows": meta.get("redacted_windows", []),
                "mode": meta.get("mode", "desktop_fullscreen"),
            }

        if not win32gui.IsWindow(hwnd):
            return None, {"error": f"無效的視窗控制代碼 (HWND={hwnd})"}

        # 若目標屬於隔離幽靈桌面 (Ghost Desktop)，交由專屬純淨執行緒無焦點擷取（絕不觸發主桌面游標轉圈）
        try:
            from core.ghost_desktop_worker import ghost_worker
            is_ghost = ghost_worker.is_ghost_window(hwnd)
        except Exception:
            is_ghost = False

        if is_ghost:
            img, g_meta = ghost_worker.capture_window(hwnd)
            if img is None:
                return None, g_meta
            rect = g_meta.get("rect") or self._get_visual_window_rect(hwnd)
            masked_img, redacted = self.security_guard.redact_screenshot(img, monitor_offset=(rect[0], rect[1]))
            if draw_grid:
                masked_img = self._overlay_coordinate_grid(masked_img, offset=(rect[0], rect[1]))
            raw_t = g_meta.get("title") or win32gui.GetWindowText(hwnd)
            return masked_img, {
                "hwnd": hwnd,
                "title": f"👻 [幽靈桌面] {raw_t}",
                "rect": rect,
                "redacted_windows": redacted,
                "mode": g_meta.get("mode", "ghost_printwindow"),
                "is_ghost": True,
            }

        hwnd_dc = None
        mfc_dc = None
        save_dc = None
        save_bitmap = None
        try:
            rect = self._get_visual_window_rect(hwnd)
            w = max(1, rect[2] - rect[0])
            h = max(1, rect[3] - rect[1])

            # 1. 優先使用與 Discord / OBS 同級的長駐 Windows Graphics Capture (WGC)，不觸發重繪與游標轉圈
            img = None
            mode_tag = "background_wgc"
            if not win32gui.IsIconic(hwnd):
                try:
                    from core.wgc_capture import capture_window_wgc
                    img = capture_window_wgc(hwnd, include_cursor=False, timeout=1.2, persistent=True)
                    # WGC 直接取自 DWM 合成器，只過濾純全黑無像素畫面，不誤殺深色終端/影片黑場
                    if img is not None and self._is_pure_black_image(img):
                        img = None
                except Exception:
                    img = None

            # 2. 若 WGC 不可用或視窗最小化，才於允許 GDI 回退時退回 PrintWindow / ImageGrab
            if img is None:
                if not allow_gdi_fallback:
                    return None, {"error": f"WGC 暫時無法擷取視窗 (HWND={hwnd})，已略過 GDI 回退以避免游標轉圈"}
                fg_now = 0
                try:
                    fg_now = int(win32gui.GetForegroundWindow() or 0)
                except Exception:
                    fg_now = 0
                # 若該視窗正好是使用者此刻正在操作的前景視窗，跳過同步阻塞 UI 訊息佇列的 PrintWindow，
                # 直接用零視窗訊息的螢幕緩衝讀取，確保使用者正在操作的軟體 100% 流暢不卡頓！
                if fg_now == int(hwnd) and not self._can_use_foreground_now() and not win32gui.IsIconic(hwnd):
                    mode_tag = "foreground_nonblocking_grab"
                    img = ImageGrab.grab(bbox=rect, all_screens=True)
                else:
                    mode_tag = "background_printwindow"
                    hwnd_dc = win32gui.GetWindowDC(hwnd)
                    mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
                    save_dc = mfc_dc.CreateCompatibleDC()
                    save_bitmap = win32ui.CreateBitmap()
                    save_bitmap.CreateCompatibleBitmap(mfc_dc, w, h)
                    save_dc.SelectObject(save_bitmap)

                    res = ctypes.windll.user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), self.PW_RENDERFULLCONTENT)
                    bmpinfo = save_bitmap.GetInfo()
                    bmpstr = save_bitmap.GetBitmapBits(True)
                    img = Image.frombuffer("RGB", (bmpinfo["bmWidth"], bmpinfo["bmHeight"]), bmpstr, "raw", "BGRX", 0, 1)

                    if (res == 0 or self._is_blank_or_black_image(img)) and not win32gui.IsIconic(hwnd) and fg_now == int(hwnd):
                        img = ImageGrab.grab(bbox=rect, all_screens=True)

            masked_img, redacted = self.security_guard.redact_screenshot(img, monitor_offset=(rect[0], rect[1]))
            if draw_grid:
                masked_img = self._overlay_coordinate_grid(masked_img, offset=(rect[0], rect[1]))

            return masked_img, {
                "hwnd": hwnd,
                "title": win32gui.GetWindowText(hwnd),
                "rect": rect,
                "redacted_windows": redacted,
                "mode": mode_tag,
            }
        except Exception as e:
            return None, {"error": f"背景擷取視窗失敗：{e}"}
        finally:
            # 確保 GDI 物件與 DC 必定釋放，避免 Windows 核心控制代碼洩漏
            if save_bitmap:
                try: win32gui.DeleteObject(save_bitmap.GetHandle())
                except Exception: pass
            if save_dc:
                try: save_dc.DeleteDC()
                except Exception: pass
            if mfc_dc:
                try: mfc_dc.DeleteDC()
                except Exception: pass
            if hwnd_dc:
                try: win32gui.ReleaseDC(hwnd, hwnd_dc)
                except Exception: pass

    @staticmethod
    def _get_visual_window_rect(hwnd: int) -> Tuple[int, int, int, int]:
        """取得排除 DWM 隱形陰影邊框後的真實視覺視窗矩形，避免最大化 (-8,-8) 偏移。"""
        try:
            dwm_rect = (ctypes.c_long * 4)()
            DWMWA_EXTENDED_FRAME_BOUNDS = 9
            hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
                int(hwnd), DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(dwm_rect), ctypes.sizeof(dwm_rect)
            )
            if hr == 0 and dwm_rect[2] > dwm_rect[0] and dwm_rect[3] > dwm_rect[1]:
                return (int(dwm_rect[0]), int(dwm_rect[1]), int(dwm_rect[2]), int(dwm_rect[3]))
        except Exception:
            pass
        return win32gui.GetWindowRect(hwnd)

    @staticmethod
    def _is_pure_black_image(img: Image.Image) -> bool:
        """快速檢查影像是否完全為純黑 (0, 0)（縮圖檢查 < 0.2ms，不誤殺深色 UI 或暗場影片）。"""
        try:
            thumb = img.convert("L").resize((64, 36), Image.Resampling.NEAREST)
            return thumb.getextrema() == (0, 0)
        except Exception:
            return False

    @staticmethod
    def _is_blank_or_black_image(img: Image.Image) -> bool:
        """判斷截圖是否全黑或僅外框有像素、中心內容區完全空白（DirectX / Electron PrintWindow 常見失效）。"""
        try:
            gray = img.convert("L")
            extrema = gray.getextrema()
            if extrema == (0, 0) or extrema[0] == extrema[1]:
                return True
            w, h = gray.size
            if w > 40 and h > 40:
                center = gray.crop((w // 6, h // 6, (w * 5) // 6, (h * 5) // 6))
                ce = center.getextrema()
                if ce == (0, 0) or ce[0] == ce[1]:
                    return True
        except Exception:
            pass
        return False

    @staticmethod
    def _virtual_screen_origin() -> Tuple[int, int]:
        try:
            vx = int(ctypes.windll.user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
            vy = int(ctypes.windll.user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
            return (vx, vy)
        except Exception:
            return (0, 0)

    def capture_desktop(self, draw_grid: bool = True) -> Tuple[Image.Image, Dict[str, Any]]:
        """擷取完整桌面畫面（單螢幕與多螢幕皆優先長駐 WGC 零游標轉圈，失敗才退回 ImageGrab），自動處理鎖定例外"""
        vx, vy = (0, 0)
        mode_tag = "desktop_wgc"
        try:
            mon_cnt = int(ctypes.windll.user32.GetSystemMetrics(80) or 1)  # SM_CMONITORS
            img = None
            try:
                from core.wgc_capture import capture_all_monitors_wgc, capture_monitor_wgc
                if mon_cnt <= 1:
                    img = capture_monitor_wgc(monitor_index=1, include_cursor=False, timeout=1.2, persistent=True)
                else:
                    img, (vx, vy) = capture_all_monitors_wgc(include_cursor=False, timeout=1.2)
            except Exception:
                img = None
            if img is None:
                mode_tag = "desktop_gdi"
                img = ImageGrab.grab(all_screens=True)
                vx, vy = self._virtual_screen_origin()
        except Exception:
            mode_tag = "desktop_placeholder"
            # 備援：若 ImageGrab.grab() 失敗 (如沙盒或鎖定螢幕)，以 Win32 GDI 或建立空白畫面
            try:
                screen_w = ctypes.windll.user32.GetSystemMetrics(0) or 1920
                screen_h = ctypes.windll.user32.GetSystemMetrics(1) or 1080
                img = Image.new("RGB", (screen_w, screen_h), (18, 20, 28))
                draw = ImageDraw.Draw(img)
                draw.text((screen_w // 2 - 120, screen_h // 2), "[螢幕畫面暫時受保護或鎖定中]", fill=(148, 163, 184))
            except Exception:
                img = Image.new("RGB", (1280, 720), (18, 20, 28))

        try:
            masked_img, redacted = self.security_guard.redact_screenshot(img, monitor_offset=(vx, vy))
            if draw_grid:
                masked_img = self._overlay_coordinate_grid(masked_img, offset=(vx, vy))
            return masked_img, {
                "width": masked_img.width,
                "height": masked_img.height,
                "origin": (vx, vy),
                "redacted_windows": redacted,
                "mode": mode_tag,
            }
        except Exception:
            return img, {
                "width": img.width,
                "height": img.height,
                "redacted_windows": [],
                "mode": mode_tag,
            }

    def _overlay_coordinate_grid(
        self, img: Image.Image, offset: Tuple[int, int] = (0, 0), target_max_width: int = 1440
    ) -> Image.Image:
        """繪製自適應縮放比例之參考座標網格與高對比標籤：
        即使 4K 或多螢幕超寬截圖後續被 image_to_base64 壓縮至 1440px，字體與線寬仍按比例補償維持清晰可讀。"""
        out = img.copy()
        draw = ImageDraw.Draw(out)
        w, h = out.size
        ox, oy = offset
        inv_scale = max(1.0, w / float(max(640, target_max_width)))
        font_size = int(round(max(15.0, min(96.0, 15.0 * inv_scale))))
        major_w = max(2, int(round(1.8 * inv_scale)))
        minor_w = max(1, int(round(1.0 * inv_scale)))
        major_step = max(200, int(round((200.0 * inv_scale) / 100.0)) * 100)

        font = ImageFont.load_default()
        try:
            from core import runtime_paths as _rp
            for fp in _rp.system_font_paths(("arial.ttf", "segoeui.ttf", "msjh.ttc")):
                try:
                    font = ImageFont.truetype(str(fp), font_size)
                    break
                except Exception:
                    continue
        except Exception:
            font = ImageFont.load_default()

        step = 100 if inv_scale < 2.4 else 200
        box_w = int(round(78 * inv_scale))
        box_h = int(round(24 * inv_scale))
        pad_x = int(round(6 * inv_scale))
        pad_y = int(round(4 * inv_scale))

        for x in range(step, w, step):
            is_major = (x % major_step == 0)
            draw.line([(x, 0), (x, h)], fill=(56, 189, 248) if is_major else (30, 64, 100), width=major_w if is_major else minor_w)
            if is_major:
                label = f"X:{x + ox}"
                draw.rectangle([x + 2, 4, x + 2 + box_w, 4 + box_h], fill=(15, 23, 42))
                draw.text((x + pad_x, 4 + pad_y // 2), label, fill=(125, 211, 252), font=font)
        for y in range(step, h, step):
            is_major = (y % major_step == 0)
            draw.line([(0, y), (w, y)], fill=(56, 189, 248) if is_major else (30, 64, 100), width=major_w if is_major else minor_w)
            if is_major:
                label = f"Y:{y + oy}"
                draw.rectangle([4, y + 2, 4 + box_w, y + 2 + box_h], fill=(15, 23, 42))
                draw.text((4 + pad_x, y + 2 + pad_y // 2), label, fill=(125, 211, 252), font=font)
        return out

    @staticmethod
    def image_to_base64(img: Image.Image, max_width: int = 1440, quality: int = 82) -> str:
        w, h = img.size
        if w > max_width:
            ratio = max_width / float(w)
            img = img.resize((max_width, int(h * ratio)), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=quality)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    async def wait_for_safe_foreground_slot(self, max_wait_seconds: float = 15.0, action: str = "") -> Tuple[bool, str]:
        """
        等待可以安全使用前景滑鼠/鍵盤的時機：
        - 若在打遊戲或看影片：立即回傳 False（絕不搶畫面，改由背景或 Discord 通知）
        - 若正在寫功課 / 移動滑鼠：先等 max_wait_seconds；使用者還在用 → 依使用者選擇
          （core/screen_yield：改在背景桌面做／等他離開／他暫時讓出電腦現在做；沒選過就問一次）
        """
        deadline = time.time() + max_wait_seconds
        while True:
            if self.security_guard.emergency_stop_triggered:
                return False, "緊急停止開關 (Kill Switch) 已啟動，已中止所有桌面操作。"
            can_use, reason, state = self.context_guard.can_take_foreground_control()
            if can_use:
                return await self._granted("OK")
            if state["mode"] in ("GAMING", "VIDEO", "MANUAL_DND"):
                return False, reason
            if time.time() >= deadline:
                break
            await asyncio.sleep(0.8)

        from core.screen_yield import GHOST_GUIDE, WAIT_GUIDE, screen_yield, wait_max
        choice = await screen_yield.decide(action or "操作畫面（移動滑鼠、點擊或打字）")
        self.last_yield_choice = choice
        if choice == "now":
            return await self._granted("使用者同意暫時讓出電腦，現在直接操作")
        if choice == "ghost":
            return False, GHOST_GUIDE
        end = time.time() + wait_max()
        while time.time() < end:
            if self.security_guard.emergency_stop_triggered:
                return False, "緊急停止開關 (Kill Switch) 已啟動，已中止所有桌面操作。"
            can_use, reason, state = self.context_guard.can_take_foreground_control()
            if can_use:
                return await self._granted("OK")
            if state["mode"] in ("GAMING", "VIDEO", "MANUAL_DND"):
                return False, reason
            await asyncio.sleep(2.0)
        return False, WAIT_GUIDE

    @staticmethod
    async def _granted(msg: str) -> Tuple[bool, str]:
        """可以用畫面了：輸入防火牆上膛——從這一刻起使用者一碰滑鼠鍵盤，AI 的模擬輸入在 Windows 層就被擋下。
        新徵用畫面時螢幕四邊會亮起彩虹邊框（ui/takeover_glow.py），先等它亮起來再動手；
        等的這段時間使用者若碰了滑鼠鍵盤，就不動手。"""
        try:
            from core import input_firewall
            lead = input_firewall.lead_seconds(input_firewall.arm())
            if lead:
                await asyncio.sleep(lead)
                if input_firewall.tripped():
                    return False, ("使用者在畫面徵用提示亮起時動了滑鼠或鍵盤，所以沒有動手。"
                                   "請改用不佔畫面的方式（ui_invoke／ui_type、讀寫檔案、ghost_* 背景桌面），或稍後再做。")
        except Exception:
            pass
        return True, msg

    def _safe_mouse_position(self) -> Tuple[int, int]:
        """跨電腦／無頭／鎖定桌面安全讀取滑鼠座標（強制執行緒 Per-Monitor V2 真實像素座標系）。"""
        try:
            from core.process_utils import per_monitor_dpi_context
            with per_monitor_dpi_context():
                pos = self.mouse.position
            if isinstance(pos, (tuple, list)) and len(pos) >= 2 and pos[0] is not None and pos[1] is not None:
                return int(pos[0]), int(pos[1])
        except Exception:
            pass
        try:
            from core.agent_cursor_controller import agent_cursor
            return agent_cursor.last_position
        except Exception:
            return (0, 0)

    def move_mouse_humanlike(self, target_x: int, target_y: int, duration: float = 0.35, label: str = ""):
        """使用三次貝茲曲線平滑移動滑鼠，模擬真實人類手部軌跡，並同步更新 Agent 專屬游標疊加層"""
        from core.agent_cursor_controller import agent_cursor
        from core.execution_engine import display_adapter
        from core.process_utils import per_monitor_dpi_context

        with per_monitor_dpi_context():
            target_x, target_y = display_adapter.get_virtual_bounds().clamp(target_x, target_y)
            start_x, start_y = self._safe_mouse_position()
            dist = math.hypot(target_x - start_x, target_y - start_y)
            steps = max(12, min(45, int(dist / 18)))

            # 控制點加入微幅自然弧度
            ctrl1_x = start_x + (target_x - start_x) * 0.3 + random.uniform(-25, 25)
            ctrl1_y = start_y + (target_y - start_y) * 0.3 + random.uniform(-25, 25)
            ctrl2_x = start_x + (target_x - start_x) * 0.7 + random.uniform(-15, 15)
            ctrl2_y = start_y + (target_y - start_y) * 0.7 + random.uniform(-15, 15)

            sleep_per_step = max(0.004, duration / steps)
            from core import input_firewall
            for i in range(1, steps + 1):
                if self.security_guard.emergency_stop_triggered or input_firewall.tripped():
                    break   # 使用者接手了：游標交還給他，不再移動
                t = i / float(steps)
                # Ease-in-out
                t_smooth = t * t * (3.0 - 2.0 * t)
                u = 1.0 - t_smooth
                bx = (
                    (u ** 3) * start_x
                    + 3 * (u ** 2) * t_smooth * ctrl1_x
                    + 3 * u * (t_smooth ** 2) * ctrl2_x
                    + (t_smooth ** 3) * target_x
                )
                by = (
                    (u ** 3) * start_y
                    + 3 * (u ** 2) * t_smooth * ctrl1_y
                    + 3 * u * (t_smooth ** 2) * ctrl2_y
                    + (t_smooth ** 3) * target_y
                )
                ix, iy = int(bx), int(by)
                self.mouse.position = (ix, iy)
                if i == steps or i % 2 == 0:
                    agent_cursor.emit_move(ix, iy, label=label)
                time.sleep(sleep_per_step)

    async def click_at(
        self,
        x: int,
        y: int,
        button: str = "left",
        double: bool = False,
        target_label: str = "",
        expected_hwnd: int = 0,
    ) -> Dict[str, Any]:
        """受資安閘門、遮擋防護與免打擾保護的閉環擬人滑鼠點擊（含 UIA 座標接地磁吸、專屬游標漣漪與 ROI 後驗驗證）"""
        from core.agent_cursor_controller import agent_cursor
        from core.execution_engine import gui_grounder, post_verifier

        risk, risk_reason = self.security_guard.classify_action(
            "gui_click", target_label, {"x": x, "y": y}
        )
        if risk != "SAFE":
            snap, _ = self.capture_desktop(draw_grid=False)
            b64 = self.image_to_base64(snap)
            approved, msg = await self.security_guard.request_user_approval(
                risk_level=risk,
                title=f"點擊畫面元件：{target_label or f'({x}, {y})'}",
                reason=risk_reason,
                action_payload={"action": "click_at", "x": x, "y": y, "target_label": target_label},
                screenshot_b64=b64,
            )
            if not approved:
                return {"ok": False, "blocked_by_security": True, "message": msg}

        ok_slot, slot_reason = await self.wait_for_safe_foreground_slot(
            max_wait_seconds=2.5, action=f"點擊「{target_label or f'({x}, {y})'}」")
        t_slot = time.monotonic()
        if not ok_slot:
            return {
                "ok": False,
                "deferred_by_dnd": True,
                "message": slot_reason,
                "background_execution_guide": (
                    "使用者目前正在操作電腦，為確保他的前景軟體順暢且不佔用畫面，禁止移動實體滑鼠點擊。"
                    "請勿停擺！請立即改用不佔畫面的背景工具繼續執行：ui_invoke / ui_type（無障礙背景操作）、"
                    "read_app_document / write_text_file / read_local_file（直接讀寫檔案）、run_background_shell（背景指令），"
                    "或 ghost_launch_app / ghost_click / ghost_type（隔離幽靈桌面背景執行）！"
                ),
            }

        grounded = await asyncio.to_thread(gui_grounder.ground_point, x, y, target_label, True, int(expected_hwnd or 0))
        check_hwnd = int(expected_hwnd or getattr(grounded, "target_hwnd", 0) or 0)
        if not check_hwnd:
            try:
                from core.process_utils import per_monitor_dpi_context
                with per_monitor_dpi_context():
                    check_hwnd = int(win32gui.WindowFromPoint((int(x), int(y))) or 0)
            except Exception:
                check_hwnd = 0
        if check_hwnd:
            from core.process_utils import is_window_uipi_blocked
            if is_window_uipi_blocked(check_hwnd):
                return {
                    "ok": False,
                    "uipi_blocked": True,
                    "hwnd": check_hwnd,
                    "message": (
                        "目標視窗以「系統管理員」權限執行，Windows UIPI 安全邊界會阻擋一般權限程式模擬點擊。"
                        "請改用背景命令或請使用者在管理員視窗手動確認。"
                    ),
                }
        if grounded.occluded:
            kind = "該程式跳出的模態確認框／對話框" if grounded.occluding_is_owned_dialog else "其他前景視窗"
            return {
                "ok": False,
                "occluded": True,
                "occluding_hwnd": grounded.occluding_hwnd,
                "occluding_title": grounded.occluding_title,
                "is_modal_dialog": grounded.occluding_is_owned_dialog,
                "message": (
                    f"點擊座標 ({grounded.calibrated_x}, {grounded.calibrated_y}) 目前被{kind}「{grounded.occluding_title}」"
                    f"(HWND={grounded.occluding_hwnd}) 遮擋，為避免誤點已中止。"
                    "請先用 inspect_accessibility_tree 檢查該遮擋視窗／彈窗，或改用背景 ui_invoke 操作。"
                ),
            }
        gx, gy = grounded.calibrated_x, grounded.calibrated_y
        before_snap = await asyncio.to_thread(post_verifier.capture_snapshot, False, (gx, gy))

        eff_label = target_label or grounded.control_name or grounded.control_type
        await asyncio.to_thread(self.move_mouse_humanlike, gx, gy, 0.32, eff_label)
        if self.user_touched_since(t_slot):   # 移動途中使用者抓了滑鼠：不點，讓給使用者
            return self.interrupted_result("點擊")
        btn = Button.right if button == "right" else Button.left
        self.mouse.click(btn, 2 if double else 1)
        agent_cursor.emit_click(gx, gy, button=button, double=double, label=eff_label)

        await asyncio.sleep(0.14)
        after_snap = await asyncio.to_thread(post_verifier.capture_snapshot, False, (gx, gy))
        verification = post_verifier.verify(before_snap, after_snap, action_name="click_screen")

        return {
            "ok": True,
            "x": gx,
            "y": gy,
            "target_label": eff_label,
            "grounding": grounded.to_summary_dict(),
            "verification": verification,
        }

    def hard_block_reason(self) -> str:
        """緊急停止、遊戲、影片、手動免打擾 → 回傳原因；只是「使用者剛動過滑鼠鍵盤」不算（回傳空字串）。"""
        if self.security_guard.emergency_stop_triggered:
            return "緊急停止開關 (Kill Switch) 已啟動，已中止所有桌面操作。"
        try:
            _, reason, state = self.context_guard.can_take_foreground_control()
        except Exception:
            return ""
        return reason if state.get("mode") in ("GAMING", "VIDEO", "MANUAL_DND") else ""

    async def type_text_safe(
        self,
        text: str,
        press_enter: bool = False,
        target_label: str = "",
        skip_idle_wait: bool = False,
        pre_paste=None,
    ) -> Dict[str, Any]:
        """受資安閘門與免打擾保護的文字輸入（支援中文剪貼簿無損貼上並自動還原使用者剪貼簿）"""
        risk, risk_reason = self.security_guard.classify_action(
            "gui_type", target_label, {"text": text}
        )
        if risk != "SAFE":
            snap, _ = self.capture_desktop(draw_grid=False)
            b64 = self.image_to_base64(snap)
            approved, msg = await self.security_guard.request_user_approval(
                risk_level=risk,
                title=f"於 {target_label or '視窗'} 輸入敏感文字",
                reason=risk_reason,
                action_payload={"action": "type_text", "text": text[:120], "target_label": target_label},
                screenshot_b64=b64,
            )
            if not approved:
                return {"ok": False, "blocked_by_security": True, "message": msg}

        if skip_idle_wait:
            # 呼叫端已經確認過使用者沒在操作，而且剛剛的按鍵是代理自己按的（會重設閒置秒數）：
            # 這裡只擋遊戲／影片／免打擾／緊急停止，不再空等，避免等待期間前景被換掉
            reason = self.hard_block_reason()
            if reason:
                return {
                    "ok": False,
                    "deferred_by_dnd": True,
                    "message": reason,
                    "background_execution_guide": "請改用 ui_type、write_text_file、office_write_section 或 ghost_type 在背景寫入，不要佔用使用者畫面。",
                }
        else:
            ok_slot, slot_reason = await self.wait_for_safe_foreground_slot(
                max_wait_seconds=2.5, action=f"在「{target_label or '視窗'}」打字")
            if not ok_slot:
                return {
                    "ok": False,
                    "deferred_by_dnd": True,
                    "message": slot_reason,
                    "background_execution_guide": "請改用 ui_type、write_text_file、office_write_section 或 ghost_type 在背景寫入，不要佔用使用者畫面。",
                }

        t_slot = time.monotonic()
        # 貼上前最後一刻的檢查（例如：前景是不是還是目標視窗）；回傳 False 就不貼
        if pre_paste is not None and not await asyncio.to_thread(pre_paste):
            return {"ok": False, "wrong_foreground": True,
                    "message": "要輸入的那一刻，前景視窗已經不是目標視窗，為避免打錯地方沒有輸入。"}

        from core.agent_cursor_controller import agent_cursor
        from core.execution_engine import post_verifier

        before_snap = await asyncio.to_thread(post_verifier.capture_snapshot, True)
        cur_x, cur_y = self._safe_mouse_position()
        agent_cursor.emit_type(cur_x, cur_y, label=target_label or text[:18])
        if self.user_touched_since(t_slot):   # 準備期間使用者回來了：不打字，免得打進使用者的視窗
            return self.interrupted_result("打字")
        await asyncio.to_thread(self._paste_text_preserving_clipboard, text)
        if press_enter and self.user_touched_since(t_slot):
            return self.interrupted_result("按 Enter")
        if press_enter:
            await asyncio.sleep(0.12)
            self.keyboard.press(Key.enter)
            self.keyboard.release(Key.enter)
        await asyncio.sleep(0.10)
        after_snap = await asyncio.to_thread(post_verifier.capture_snapshot, True)
        verification = post_verifier.verify(before_snap, after_snap, action_name="type_text")
        return {"ok": True, "length": len(text), "press_enter": press_enter, "verification": verification}

    @staticmethod
    def _send_unicode_text_via_sendinput(text: str) -> bool:
        """
        透過 Windows 原生 `SendInput(KEYEVENTF_UNICODE)` 直接注入 Unicode 碼點：
        - 完全不觸碰系統剪貼簿（保護使用者複製的圖片／檔案／文字）
        - 完全不受中文注音／倉頡／日文輸入法狀態干擾
        - 觸發真實鍵盤事件，確保 React / Electron / Chromium 狀態正確更新
        """
        if not text:
            return True
        if os.name != "nt":
            return False
        try:
            from ctypes import wintypes

            INPUT_KEYBOARD = 1
            KEYEVENTF_KEYUP = 0x0002
            KEYEVENTF_UNICODE = 0x0004
            VK_RETURN = 0x0D

            ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

            class _MOUSEINPUT(ctypes.Structure):
                _fields_ = [
                    ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR),
                ]

            class _KEYBDINPUT(ctypes.Structure):
                _fields_ = [
                    ("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR),
                ]

            class _HARDWAREINPUT(ctypes.Structure):
                _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]

            class _INPUT_UNION(ctypes.Union):
                _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

            class _INPUT(ctypes.Structure):
                _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

            normalized = text.replace("\r\n", "\n")
            events: List[_INPUT] = []
            for ch in normalized:
                if ch == "\n":
                    down = _INPUT(type=INPUT_KEYBOARD)
                    down.union.ki = _KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=0, time=0, dwExtraInfo=0)
                    up = _INPUT(type=INPUT_KEYBOARD)
                    up.union.ki = _KEYBDINPUT(wVk=VK_RETURN, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
                    events.extend((down, up))
                else:
                    utf16 = ch.encode("utf-16-le")
                    for idx in range(0, len(utf16), 2):
                        code_unit = int.from_bytes(utf16[idx:idx + 2], "little")
                        down = _INPUT(type=INPUT_KEYBOARD)
                        down.union.ki = _KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)
                        up = _INPUT(type=INPUT_KEYBOARD)
                        up.union.ki = _KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
                        events.extend((down, up))

            if not events:
                return True
            arr = (_INPUT * len(events))(*events)
            sent = int(ctypes.windll.user32.SendInput(len(events), ctypes.byref(arr), ctypes.sizeof(_INPUT)))
            return sent == len(events)
        except Exception:
            return False

    def _paste_text_preserving_clipboard(self, text: str):
        """
        智慧雙軌無損文字輸入：
        1. 短文字（<= 80 字）或當系統剪貼簿存有非文字資料（圖片/檔案）且文字 <= 300 字時，
           直接改走 `SendInput(KEYEVENTF_UNICODE)`，零剪貼簿接觸、零輸入法干擾。
        2. 長文走剪貼簿 `Ctrl+V` 時，自動切換英數 IME 避免注音吃字，並在完成後還原原剪貼簿文字。
        """
        import win32clipboard

        has_non_text_clip = False
        try:
            for fmt in (win32con.CF_DIB, win32con.CF_HDROP):
                if win32clipboard.IsClipboardFormatAvailable(fmt):
                    has_non_text_clip = True
                    break
        except Exception:
            pass

        if len(text or "") <= 80 or (has_non_text_clip and len(text or "") <= 300):
            if self._send_unicode_text_via_sendinput(text):
                time.sleep(0.05)
                return

        old_clip = None
        opened = False
        for _ in range(5):
            try:
                win32clipboard.OpenClipboard()
                opened = True
                break
            except Exception:
                time.sleep(0.02)

        if opened:
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                    old_clip = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
            except Exception:
                pass
            finally:
                try: win32clipboard.CloseClipboard()
                except Exception: pass

        saved_ime = None
        try:
            from core.computer_use import force_alphanumeric_ime, restore_ime
            saved_ime = force_alphanumeric_ime()
        except Exception:
            restore_ime = None  # type: ignore

        try:
            time.sleep(0.05)
            with self.keyboard.pressed(Key.ctrl):
                self.keyboard.press("v")
                self.keyboard.release("v")
            time.sleep(0.12)
        finally:
            if saved_ime is not None and restore_ime is not None:
                restore_ime(saved_ime)

        if old_clip is not None:
            restored_opened = False
            for _ in range(5):
                try:
                    win32clipboard.OpenClipboard()
                    restored_opened = True
                    break
                except Exception:
                    time.sleep(0.02)
            if restored_opened:
                try:
                    win32clipboard.EmptyClipboard()
                    win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, old_clip)
                except Exception:
                    pass
                finally:
                    try: win32clipboard.CloseClipboard()
                    except Exception: pass

    def _can_use_foreground_now(self) -> bool:
        """判斷此刻是否允許佔用前景畫面／移動實體滑鼠鍵盤；使用者操作中、免打擾、遊戲、觀影一律回傳 False（轉背景續行）。"""
        cg = getattr(self, "context_guard", None)
        if cg is None:
            return True
        try:
            state = cg.evaluate_state()
            if isinstance(state, dict):
                if "can_use_foreground" in state:
                    return bool(state["can_use_foreground"])
                return state.get("mode", "NORMAL") == "NORMAL"
        except Exception:
            pass
        return True

    async def send_feedback_to_ide_window(
        self,
        hwnd: int,
        feedback_text: str,
        input_coords: Optional[Tuple[int, int]] = None,
        press_enter: bool = True,
    ) -> Dict[str, Any]:
        """
        將檢查結果與修復指令送回被監督的 AI 寫程式視窗（如 Antigravity / Cursor / VS Code）：
        1. 若使用者正在操作前景軟體或處於免打擾：優先嘗試透過背景 UIA ValuePattern 不搶焦點寫入，絕不打斷使用者畫面。
        2. 僅在桌面閒置允許前景操作時，才短暫切換視窗貼上並立即還原使用者原視窗。
        """
        if not self._can_use_foreground_now():
            # 使用者正在操作其他軟體：嘗試純背景無障礙寫入（不彈視窗、不搶焦點、不動滑鼠）
            try:
                acc = getattr(self, "accessibility", None)
                if acc is not None and acc.is_available() and hwnd > 0:
                    await asyncio.to_thread(acc.dump_window_tree, hwnd, 6, 80, "input|chat|prompt|訊息|輸入|詢問|ask")
                    for eid, node in list((getattr(acc, "_cached_nodes", None) or {}).items()):
                        # dump 出來的 control_type 已去掉 "Control" 字尾（"Edit"／"Document"），兩種寫法都要認
                        if str(getattr(node, "control_type", "") or "").replace("Control", "") in ("Edit", "Document"):
                            bg_res = await asyncio.to_thread(acc.set_element_value_by_id, eid, feedback_text)
                            if bg_res.get("ok"):
                                return {"ok": True, "hwnd": hwnd, "sent_chars": len(feedback_text), "background_mode": True}
            except Exception:
                pass
            ok_slot, slot_reason = await self.wait_for_safe_foreground_slot(max_wait_seconds=2.0)
            if not ok_slot:
                return {
                    "ok": False,
                    "deferred_by_dnd": True,
                    "message": (
                        f"使用者正在操作前景軟體（{slot_reason}），已保護畫面不搶焦點。"
                        "其他分析、讀寫檔案與背景指令可照常繼續執行，請改用背景工具完成剩餘工作。"
                    ),
                }

        try:
            from core import input_firewall
            if input_firewall.tripped():
                return self.interrupted_result("輸入文字")
            prev_hwnd = win32gui.GetForegroundWindow()
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                time.sleep(0.2)

            try:
                if input_firewall.may_take_focus():
                    win32gui.SetForegroundWindow(hwnd)
            except Exception:
                pass
            time.sleep(0.2)

            if input_coords:
                self.move_mouse_humanlike(input_coords[0], input_coords[1], duration=0.25)
                self.mouse.click(Button.left, 1)
                time.sleep(0.15)

            self._paste_text_preserving_clipboard(feedback_text)
            if press_enter:
                time.sleep(0.15)
                self.keyboard.press(Key.enter)
                self.keyboard.release(Key.enter)

            # 若使用者原本在其他視窗且非目標視窗，貼完後溫和切回原視窗
            if prev_hwnd and prev_hwnd != hwnd and win32gui.IsWindow(prev_hwnd) and input_firewall.may_take_focus():
                time.sleep(0.2)
                try:
                    win32gui.SetForegroundWindow(prev_hwnd)
                except Exception:
                    pass

            return {"ok": True, "hwnd": hwnd, "sent_chars": len(feedback_text)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    async def run_background_command(
        self,
        command: str,
        cwd: Optional[str] = None,
        timeout: float = 60.0,
        shell: str = "powershell",
    ) -> Dict[str, Any]:
        """
        在背景靜默執行測試、Linter、Git 檢查或腳本（CREATE_NO_WINDOW + BELOW_NORMAL_PRIORITY_CLASS，
        不彈黑窗、不讓游標轉圈、不搶佔使用者正在操作軟體的 CPU 資源）
        shell="linux" 時改用 bash（Git Bash 或 WSL）執行 Linux 指令，風險審核與緊急停止機制相同。
        """
        is_linux = str(shell).lower() in ("linux", "bash")
        if is_linux:
            from core.linux_shell import build_argv
            try:
                argv = build_argv(command, cwd)
            except RuntimeError as e:
                return {"ok": False, "exit_code": -1, "output": f"❌ {e}"}
        else:
            argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; {command}"]
        risk, risk_reason = self.security_guard.classify_action(
            "run_command", command, {"command": command, "cwd": cwd or ""}
        )
        if risk == "CREDENTIAL_THEFT_BLOCKED":
            return {
                "ok": False,
                "blocked_by_security": True,
                "output": f"❌ [資安最高防護阻斷] {risk_reason}。系統嚴禁執行任何讀取、輸出或竊取 API Key / 機密檔案之指令！",
                "exit_code": -1,
            }

        if risk != "SAFE":
            approved, msg = await self.security_guard.request_user_approval(
                risk_level=risk,
                title=f"執行{'Linux ' if is_linux else '背景系統'}指令：{command[:60]}",
                reason=risk_reason,
                action_payload={"action": "run_background_command", "command": command, "cwd": cwd},
            )
            if not approved:
                return {"ok": False, "blocked_by_security": True, "output": msg, "exit_code": -1}

        def _exec():
            creationflags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
            if os.name == "nt":
                # 降低背景子程序排程優先權，確保使用者正在操作的前景軟體 100% 順暢不掉幀
                creationflags |= getattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
            startupinfo = None
            if os.name == "nt":
                try:
                    startupinfo = subprocess.STARTUPINFO()
                    startupinfo.dwFlags |= 0x00000080  # STARTF_FORCEOFFFEEDBACK：禁止觸發滑鼠忙碌藍圈
                except Exception:
                    startupinfo = None
            clean_env = dict(os.environ)
            for var in ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY", "NVIDIA_API_KEY", "DISCORD_BOT_TOKEN", "GITHUB_TOKEN"]:
                clean_env.pop(var, None)
            for k in list(clean_env.keys()):
                if any(term in k.upper() for term in ("API_KEY", "SECRET", "PRIVATE_KEY", "AUTH_TOKEN")):
                    clean_env.pop(k, None)
            if is_linux:
                # 留在指定的工作目錄（不要跳回家目錄），輸出用 UTF-8
                clean_env.update({"CHERE_INVOKING": "1", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})

            # 用 Popen 並登記在 _running_procs，緊急停止時才能真的把正在跑的指令（含子行程）砍掉
            popen = subprocess.Popen(
                argv,
                cwd=cwd or None,
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
                startupinfo=startupinfo,
            )
            self._running_procs.add(popen)
            try:
                stdout, stderr = popen.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(popen.pid)
                popen.communicate()
                raise
            finally:
                self._running_procs.discard(popen)
            if getattr(popen, "_syntra_killed", False):
                return {"ok": False, "exit_code": -9, "output": "🛑 指令已被緊急停止中斷。"}
            proc = subprocess.CompletedProcess(popen.args, popen.returncode, stdout, stderr)
            out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            sanitized_out = self.security_guard.sanitize_secrets(out.strip()[:8000])
            res = {
                "ok": proc.returncode == 0,
                "exit_code": proc.returncode,
                "output": sanitized_out,
            }
            hint = _shell_hint(command, proc.stdout or "", proc.stderr or "", is_linux)
            if hint:
                res["hint"] = hint
            return res

        try:
            return await asyncio.to_thread(_exec)
        except subprocess.TimeoutExpired:
            return {"ok": False, "exit_code": -2, "output": f"指令執行逾時 (>{timeout}s)：{command}"}
        except Exception as e:
            return {"ok": False, "exit_code": -1, "output": f"指令執行例外：{e}"}

    # ================= 作業系統無障礙功能 (UI Automation) 替代截圖 =================

    async def get_window_accessibility_tree(self, hwnd: int = 0, max_depth: int = 5, max_nodes: int = 80,
                                            query: str = "") -> Tuple[str, Dict[str, Any]]:
        """
        利用作業系統無障礙 (Accessibility UIA) 代替傳統畫面截圖：
        1. 0 像素縮放與模糊失真，100% 原始取得所有控制項文字與標題
        2. 自動標註元素 ID (如 #1, #2)，可直接透過 ui_invoke 或 ui_type 精準操作
        3. 使用者正在操作電腦時，絕不呼叫 ShowWindow 把最小化視窗彈出來佔用畫面！
        """
        if hwnd and hwnd > 0 and self._can_use_foreground_now():
            try:
                if win32gui.IsWindow(hwnd) and win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
                    await asyncio.sleep(0.20)
            except Exception:
                pass
        if query:
            return await asyncio.to_thread(self.accessibility.dump_window_tree, hwnd, max_depth, max_nodes, query)
        return await asyncio.to_thread(self.accessibility.dump_window_tree, hwnd, max_depth, max_nodes)

    async def ui_invoke(self, element_id: str) -> Dict[str, Any]:
        """透過原生無障礙 Invoke/Toggle/Select 觸發控制項，並同步於專屬游標標示目標元件"""
        from core.agent_cursor_controller import agent_cursor
        from core.execution_engine import post_verifier

        node = self.accessibility._find_node_by_id_or_name(element_id)
        if node and getattr(node, "rect", None) and self._can_use_foreground_now():
            agent_cursor.emit_uia_target(node.rect, action="無障礙觸發", name=node.name or node.control_type)
        before_snap = await asyncio.to_thread(post_verifier.capture_snapshot, False)
        res = await invoke_without_hanging(self.accessibility.invoke_element_by_id, element_id,
                                           label=(node.name if node else element_id))
        if res.get("ok") and not res.get("likely_modal_dialog"):
            await asyncio.sleep(0.12)
            after_snap = await asyncio.to_thread(post_verifier.capture_snapshot, False)
            res["verification"] = post_verifier.verify(before_snap, after_snap, action_name="ui_invoke")
        return res

    async def ui_type(self, element_id: str, text: str) -> Dict[str, Any]:
        """透過原生無障礙 ValuePattern 直接寫入文字（極速無損），並同步於專屬游標標示目標元件"""
        from core.agent_cursor_controller import agent_cursor

        node = self.accessibility._find_node_by_id_or_name(element_id)
        if node and getattr(node, "rect", None) and self._can_use_foreground_now():
            agent_cursor.emit_uia_target(node.rect, action="無障礙輸入", name=node.name or node.control_type)
        return await asyncio.to_thread(self.accessibility.set_element_value_by_id, element_id, text)

    async def ui_read_full_text(self, element_id: str) -> Dict[str, Any]:
        """無障礙深度提取長文件純文字"""
        return await asyncio.to_thread(self.accessibility.read_element_full_text, element_id)

    def annotate_image_with_som(
        self,
        img: Optional[Image.Image],
        hwnd: int = 0,
        offset: Tuple[int, int] = (0, 0),
        max_marks: int = 45,
    ) -> Tuple[Optional[Image.Image], str, int]:
        """以無障礙元件為截圖疊加 Set-of-Mark 編號框，回傳 (標註圖, 對照表文字, 標註數)。"""
        if img is None:
            return None, "", 0
        try:
            from core.execution_engine import som_annotator
            acc = getattr(self, "accessibility", None)
            if acc is None or not acc.is_available():
                return img, "", 0
            target_hwnd = int(hwnd or 0)
            if target_hwnd == 0:
                try:
                    target_hwnd = int(win32gui.GetForegroundWindow() or 0)
                except Exception:
                    target_hwnd = 0
            if target_hwnd > 0:
                acc.dump_window_tree(hwnd=target_hwnd, max_depth=8, max_nodes=80)
            nodes = getattr(acc, "_cached_nodes", None) or {}
            if not nodes:
                return img, "", 0
            return som_annotator.annotate(img, nodes, offset=offset, max_marks=max_marks)
        except Exception:
            return img, "", 0

    async def ui_click_element(self, element_id: str, button: str = "left", double: bool = False) -> Dict[str, Any]:
        """定位無障礙元素並點擊；當使用者正在操作電腦時，優先改走純背景 ui_invoke，絕不搶走實體滑鼠！"""
        node = self.accessibility._find_node_by_id_or_name(element_id)
        if not node:
            return {"ok": False, "error": f"找不到無障礙元素：[{element_id}]"}
        if button == "left" and not double and not self._can_use_foreground_now():
            bg_res = await self.ui_invoke(element_id)
            if bg_res.get("ok"):
                bg_res["background_mode"] = True
                return bg_res
        cx, cy = node.center_point
        # 帶上元素所屬視窗：中心點若落在別的視窗上（被擋住、或元素捲到視窗外），click_at 會拒絕點擊，避免點到別的程式
        res = await self.click_at(cx, cy, button=button, double=double, target_label=node.name or node.control_type,
                                  expected_hwnd=int(getattr(node, "hwnd", 0) or 0))
        if res.get("occluded"):
            res["message"] = (res.get("message", "") + " 這個元素目前不在畫面可見處（可能被擋住或在視窗可視範圍外）："
                              "可改用 ui_invoke 直接觸發它，或先捲動讓它出現在視窗內再點。")
        return res

    # ================= 多重 AI 編碼工具提示詞派送 (AI Coding Tool Dispatch) =================
    # 讓本機已安裝、使用者本人已登入/開啟的 AI 編碼工具（Antigravity、VS Code 內建 AI、
    # Codex CLI、Claude Code）可以直接被自動餵入提示詞，取代人工切視窗、手動貼上的重複勞動。
    # 僅操作「使用者本人電腦上已存在的視窗」，不涉及任何帳號登入、憑證輸入或對外連線。
    AI_CODING_TOOL_HINTS: Dict[str, List[str]] = {
        "antigravity": ["antigravity"],
        "vscode": ["visual studio code", "code.exe"],
        "codex": ["codex"],
        "claude_code": ["claude code", "claude.exe"],
        "cursor": ["cursor"],
    }

    def find_ai_coding_tool_window(self, tool_hint: str) -> Optional[Dict[str, Any]]:
        """依工具別名（antigravity / vscode / codex / claude_code / cursor，或自訂關鍵字）找出已開啟的視窗"""
        hint_key = (tool_hint or "").strip().lower()
        keywords = self.AI_CODING_TOOL_HINTS.get(hint_key, [hint_key] if hint_key else [])
        if not keywords:
            return None
        for w in self.list_open_windows():
            title_lower = w["title"].lower()
            proc_lower = (w.get("process_name") or "").lower()
            if any(kw in title_lower or kw in proc_lower for kw in keywords):
                return w
        return None

    async def dispatch_prompt_to_ai_tool(
        self,
        tool_hint: str,
        prompt_text: str,
        press_enter: bool = True,
        read_back_response: bool = False,
        response_wait_seconds: float = 2.5,
    ) -> Dict[str, Any]:
        """
        自動找到指定的 AI 編碼工具視窗並把提示詞貼入其對話輸入框送出；
        可選擇等待片刻後讀回其無障礙結構樹文字作為回覆快照。
        完全複用既有的 send_feedback_to_ide_window（含 ContextGuard 忙碌/免打擾偵測與焦點還原邏輯）。
        """
        target = self.find_ai_coding_tool_window(tool_hint)
        if not target:
            return {"ok": False, "error": f"找不到符合「{tool_hint}」的已開啟視窗，請確認該 AI 編碼工具已在本機開啟。"}

        send_res = await self.send_feedback_to_ide_window(
            hwnd=target["hwnd"],
            feedback_text=prompt_text,
            press_enter=press_enter,
        )
        result: Dict[str, Any] = {
            "ok": send_res.get("ok", False),
            "matched_window": {"hwnd": target["hwnd"], "title": target["title"], "process_name": target.get("process_name")},
            "send_result": send_res,
        }
        if send_res.get("ok") and read_back_response:
            await asyncio.sleep(max(0.0, response_wait_seconds))
            tree_text, meta = await self.get_window_accessibility_tree(target["hwnd"], max_depth=6, max_nodes=120)
            result["response_snapshot"] = tree_text
            result["response_meta"] = meta
        return result

    # ================= 軟體清冊地圖與「開啟軟體需使用者同意」 (Software Inventory & Consent-Gated Launch) =================
    # list_installed_software 純讀取登錄檔，不執行、不開啟任何程式，不需要使用者同意。
    # launch_application 只負責「真的去開啟」這個機制本身；是否要先跳出核准卡片給使用者按同意，
    # 一律由呼叫端 agent_brain.execute_tool 透過 SecurityGuard.request_user_approval 決定，
    # 確保「開啟軟體」這件事永遠不會在使用者同意之前就先發生。

    def list_installed_software(self, max_items: int = 300, query: str = "") -> List[Dict[str, Any]]:
        """本機已安裝軟體的唯讀地圖：登錄檔 Uninstall 清單＋開始功能表 App（含 Microsoft Store 版）。
        query 可用名稱篩選（例如 "claude"），結果依相符程度排序。"""
        from core import app_launcher
        items = app_launcher.merged_inventory(self._registry_software())
        if query:
            items = app_launcher.filter_inventory(items, query)
        return items[:max_items]

    def _registry_software(self) -> List[Dict[str, Any]]:
        """掃描 Windows 登錄檔 Uninstall 清單（Store 版 App 不在這裡）。"""
        import winreg

        roots = [
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        ]
        seen = set()
        software: List[Dict[str, Any]] = []
        for hive, path in roots:
            try:
                with winreg.OpenKey(hive, path) as key:
                    sub_count = winreg.QueryInfoKey(key)[0]
            except Exception:
                continue
            for i in range(sub_count):
                try:
                    with winreg.OpenKey(hive, path) as key:
                        sub_name = winreg.EnumKey(key, i)
                    with winreg.OpenKey(hive, f"{path}\\{sub_name}") as sub:
                        def _get(name: str) -> str:
                            try:
                                val = winreg.QueryValueEx(sub, name)[0]
                                return str(val) if val is not None else ""
                            except Exception:
                                return ""

                        display_name = _get("DisplayName")
                        is_system_component = _get("SystemComponent") == "1"
                        if not display_name or is_system_component or display_name in seen:
                            continue
                        seen.add(display_name)
                        software.append({
                            "name": display_name,
                            "version": _get("DisplayVersion"),
                            "publisher": _get("Publisher"),
                            "install_location": _get("InstallLocation"),
                            "launch_target": _get("DisplayIcon") or _get("InstallLocation"),
                        })
                except Exception:
                    continue

        software.sort(key=lambda s: s["name"].lower())
        return software

    def try_reuse_existing_window(self, target: str) -> Optional[Dict[str, Any]]:
        """若目標軟體已經在桌面上（含最小化在工作列），直接定位既有視窗並回傳結果；
        使用者正在操作電腦時絕不彈出最小化視窗佔用畫面，直接在背景續行！"""
        raw_t = (target or "").strip()
        if not raw_t:
            return None
        try:
            from core.permissions import identify_app
            tgt_key, tgt_disp = identify_app(raw_t)
            tgt_low = raw_t.lower()
            can_fg = self._can_use_foreground_now()
            for w in self.list_open_windows():
                h = int(w.get("hwnd") or 0)
                if h <= 0 or w.get("is_ghost"):
                    continue
                pname = str(w.get("process_name") or "")
                title = str(w.get("title") or "")
                w_key, _ = identify_app(pname) if pname else ("", "")
                matched = (
                    (tgt_key and w_key and tgt_key == w_key)
                    or (tgt_disp and tgt_disp.lower() in title.lower())
                    or (len(tgt_low) >= 3 and (tgt_low in title.lower() or tgt_low in pname.lower()))
                )
                if matched:
                    kept_bg = not can_fg
                    try:
                        if can_fg and win32gui.IsIconic(h):
                            win32gui.ShowWindow(h, win32con.SW_RESTORE)
                    except Exception:
                        pass
                    note = (
                        "偵測到該軟體已經開啟；因使用者正在操作電腦，已維持背景不彈出視窗佔用畫面。請直接對此視窗使用 read_app_document、inspect_accessibility_tree、ui_invoke 或 ui_type 於背景繼續執行！"
                        if kept_bg
                        else "偵測到該軟體已經開啟（已直接重用既有視窗，未重複開啟新視窗）。請直接對此 hwnd 呼叫 read_app_document 或 inspect_accessibility_tree。"
                    )
                    return {
                        "ok": True,
                        "reused_existing_window": True,
                        "kept_in_background": kept_bg,
                        "hwnd": h,
                        "pid": int(w.get("pid") or 0),
                        "title": title,
                        "process_name": pname,
                        "launched": title or raw_t,
                        "note": note,
                    }
        except Exception:
            pass
        return None

    async def screen_gate_for_launch(self, target: str) -> Tuple[Optional[Dict[str, Any]], bool]:
        """開軟體前：使用者正在用電腦 → 依使用者選擇（背景桌面／等他離開／現在做）。
        回傳 (要直接回給 AI 的結果或 None, 是否要在後面開、不搶焦點)。"""
        if self._can_use_foreground_now():
            return None, False
        if self.hard_block_reason():          # 遊戲／影片／免打擾：不問，直接在後面開
            return None, True
        if self.try_reuse_existing_window(target) is not None:   # 已經開著：重用時本來就不彈出
            return None, False
        from core.screen_yield import GHOST_GUIDE, screen_yield, wait_max
        choice = await screen_yield.decide(f"開啟「{target}」", app=target)
        self.last_yield_choice = choice
        if choice == "now":
            return None, False
        if choice == "ghost":
            return {"ok": False, "use_ghost": True, "deferred_by_dnd": True,
                    "message": GHOST_GUIDE + f"（這次要開的是「{target}」：請改呼叫 ghost_launch_app）"}, False
        end = time.time() + wait_max()
        while time.time() < end:
            if self.security_guard.emergency_stop_triggered:
                return {"ok": False, "message": "緊急停止開關已啟動，已中止所有桌面操作。"}, False
            if self._can_use_foreground_now():
                return None, False
            await asyncio.sleep(2.0)
        return None, True   # 等不到：還是開，但在後面開、不跳到使用者面前

    def launch_application(self, target: str, keep_behind: Optional[bool] = None) -> Dict[str, Any]:
        """
        真正開啟/啟動指定的應用程式（純執行機制）。接受完整 exe 路徑或系統認得的軟體名稱。
        【優先重用既有視窗】若該軟體已經在桌面上（含最小化在工作列），直接還原／定位既有視窗。
        keep_behind：使用者正在用電腦時，新視窗在後面開、不搶走使用者的焦點（None＝依現況自動判斷）。
        """
        reused = self.try_reuse_existing_window(target)
        if reused is not None:
            return reused
        # 依序找：檔案路徑 → 開始功能表／Store App（例如 Claude 桌面版）→ 已安裝程式 → 系統指令
        from core import app_launcher
        if keep_behind is None:
            keep_behind = not self._can_use_foreground_now()
        if not keep_behind:
            return app_launcher.launch(target, self._registry_software())
        prev_fg = win32gui.GetForegroundWindow()
        before = self._visible_top_windows()
        res = app_launcher.launch(target, self._registry_software(), show_cmd=win32con.SW_SHOWNOACTIVATE)
        if res.get("ok"):
            res.update(self.keep_new_windows_behind(prev_fg, before))
        return res

    @staticmethod
    def _visible_top_windows() -> set:
        out: set = set()

        def cb(h, _):
            try:
                if win32gui.IsWindowVisible(h):
                    out.add(h)
            except Exception:
                pass
            return True
        win32gui.EnumWindows(cb, None)
        return out

    @classmethod
    def keep_new_windows_behind(cls, prev_fg: int, before: set, watch_seconds: float = 8.0) -> Dict[str, Any]:
        """新開的程式若搶到前景：先縮小（Windows 會把焦點還給下一個視窗，也就是使用者原本在用的），
        再不啟動地還原、放到最底層——使用者繼續用他的視窗，新程式在後面待命。"""
        pushed = 0
        end = time.time() + watch_seconds
        while time.time() < end:
            time.sleep(0.25)
            try:
                fg = win32gui.GetForegroundWindow()
                if not fg or fg == prev_fg or fg in before or not prev_fg or not win32gui.IsWindow(prev_fg):
                    continue
                win32gui.ShowWindow(fg, win32con.SW_MINIMIZE)
                time.sleep(0.15)
                win32gui.ShowWindow(fg, win32con.SW_SHOWNOACTIVATE)
                win32gui.SetWindowPos(fg, win32con.HWND_BOTTOM, 0, 0, 0, 0,
                                      win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
                before.add(fg)
                pushed += 1
            except Exception:
                continue
        back = False
        try:
            back = win32gui.GetForegroundWindow() == prev_fg
        except Exception:
            pass
        return {"kept_in_background": True, "pushed_behind": pushed, "user_focus_kept": back,
                "note": ("使用者正在用電腦，已在後面開啟、沒有搶走使用者的焦點。請用 inspect_accessibility_tree／"
                         "ui_invoke／ui_type 在背景操作這個視窗，需要滑鼠點擊的步驟等使用者離開再做。")}
