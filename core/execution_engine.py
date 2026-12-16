# -*- coding: utf-8 -*-
"""
core/execution_engine.py
========================
一線水準閉環執行與環境自適應引擎 (Closed-Loop Execution, Grounding & Post-Verification Engine)

核心職責（純 OOP 模組化、零寫死軟體清單、適應不同電腦環境與大小模型）：
1. `DisplayEnvironmentAdapter`：自適應單／多螢幕虛擬桌面（含負座標副螢幕）與高 DPI 縮放，消除重複截圖計算縮放比之效能瓶頸。
2. `HybridGuiGrounder`：在座標動作前透過 Win32 / UIA `ControlFromPoint` 感知命中元件，提供微幅偏移磁吸校準與命中元件診斷。
3. `ActionPostVerifier`：毫秒級擷取動作前後之 `UIStateSnapshot`，自動計算 `StateDelta`（新彈窗、標題變化、焦點與欄位值變化），
   將閉環驗證結果直接回饋給模型，使本地小模型與雲端旗艦模型皆具備「觀察—行動—驗證—自癒」能力。
4. `NonVisionFallbackSynthesizer`：當模型不支援視覺輸入時，自動將畫面轉譯為結構化空間控制項佈局描述，確保換裝純文字模型能力不下降。
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass, field
import math
import os
import time
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import win32gui
    import win32process
    HAVE_WIN32 = True
except Exception:  # pragma: no cover
    win32gui = None  # type: ignore
    win32process = None  # type: ignore
    HAVE_WIN32 = False


@dataclass(frozen=True)
class VirtualDesktopBounds:
    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    def clamp(self, x: int, y: int) -> Tuple[int, int]:
        cx = max(self.left, min(self.right - 1, int(x)))
        cy = max(self.top, min(self.bottom - 1, int(y)))
        return cx, cy


class DisplayEnvironmentAdapter:
    """跨電腦螢幕拓撲與高 DPI 座標自適應器。"""

    def __init__(self, cache_ttl: float = 10.0):
        self._cache_ttl = float(cache_ttl)
        self._bounds_cache: Optional[Tuple[float, VirtualDesktopBounds]] = None
        self._scale_cache: Optional[Tuple[float, Tuple[float, float]]] = None

    def get_virtual_bounds(self) -> VirtualDesktopBounds:
        now = time.monotonic()
        if self._bounds_cache and (now - self._bounds_cache[0]) < self._cache_ttl:
            return self._bounds_cache[1]

        left, top, width, height = 0, 0, 1920, 1080
        if os.name == "nt":
            try:
                u = ctypes.windll.user32
                vx = int(u.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
                vy = int(u.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
                vw = int(u.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
                vh = int(u.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
                if vw > 0 and vh > 0:
                    left, top, width, height = vx, vy, vw, vh
                else:
                    sw = int(u.GetSystemMetrics(0))
                    sh = int(u.GetSystemMetrics(1))
                    if sw > 0 and sh > 0:
                        width, height = sw, sh
            except Exception:
                pass
        bounds = VirtualDesktopBounds(left=left, top=top, width=width, height=height)
        self._bounds_cache = (now, bounds)
        return bounds

    def get_input_scale(self) -> Tuple[float, float]:
        """
        計算截圖實體像素至輸入座標的比例：
        若本行程已啟用 Per-Monitor DPI Aware（Syntra 預設啟用），比例恆為 (1.0, 1.0)，
        完全不需像舊版每次滾輪／拖曳都抓一張全螢幕截圖！
        """
        now = time.monotonic()
        if self._scale_cache and (now - self._scale_cache[0]) < self._cache_ttl:
            return self._scale_cache[1]

        scale = (1.0, 1.0)
        if os.name == "nt":
            try:
                # 檢查當前執行緒／行程是否已 DPI Aware
                awareness = 0
                try:
                    awareness = int(ctypes.windll.user32.GetAwarenessFromDpiAwarenessContext(
                        ctypes.windll.user32.GetThreadDpiAwarenessContext()
                    ))
                except Exception:
                    try:
                        awareness = int(ctypes.windll.user32.IsProcessDPIAware())
                    except Exception:
                        awareness = 1
                if awareness == 0:
                    # 僅在非 DPI Aware 罕見環境下透過 GDI DeviceCaps 零截圖讀取實體解析度比值
                    u = ctypes.windll.user32
                    gdi = ctypes.windll.gdi32
                    hdc = u.GetDC(0)
                    if hdc:
                        try:
                            lw = int(u.GetSystemMetrics(0))
                            lh = int(u.GetSystemMetrics(1))
                            pw = int(gdi.GetDeviceCaps(hdc, 118))  # DESKTOPHORZRES
                            ph = int(gdi.GetDeviceCaps(hdc, 117))  # DESKTOPVERTRES
                            if lw > 0 and lh > 0 and pw > 0 and ph > 0:
                                scale = (lw / float(pw), lh / float(ph))
                        finally:
                            u.ReleaseDC(0, hdc)
            except Exception:
                scale = (1.0, 1.0)

        self._scale_cache = (now, scale)
        return scale

    def calibrate_point(self, x: int, y: int) -> Tuple[int, int]:
        sx, sy = self.get_input_scale()
        bounds = self.get_virtual_bounds()
        if sx == 1.0 and sy == 1.0:
            return bounds.clamp(x, y)
        return bounds.clamp(int(round(x * sx)), int(round(y * sy)))


@dataclass
class GroundedTarget:
    """座標接地感知與遮擋偵測結果。"""
    raw_x: int
    raw_y: int
    calibrated_x: int
    calibrated_y: int
    snapped: bool = False
    window_hwnd: int = 0
    window_title: str = ""
    control_name: str = ""
    control_type: str = ""
    control_rect: Optional[Tuple[int, int, int, int]] = None
    occluded: bool = False
    occluding_hwnd: int = 0
    occluding_title: str = ""
    occluding_is_owned_dialog: bool = False

    def to_summary_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "coords": [self.calibrated_x, self.calibrated_y],
        }
        if self.snapped:
            d["snapped_from"] = [self.raw_x, self.raw_y]
        if self.window_title:
            d["window"] = self.window_title[:80]
        if self.control_type or self.control_name:
            d["hit_element"] = f"{self.control_type}: {self.control_name}".strip(": ")[:80]
        if self.occluded:
            d["occluded"] = True
            d["occluding_hwnd"] = self.occluding_hwnd
            d["occluding_window"] = self.occluding_title[:80]
            d["occluding_is_owned_dialog"] = self.occluding_is_owned_dialog
        return d


class HybridGuiGrounder:
    """
    UIA + Win32 雙模態座標接地與遮擋防護器：
    - 在點擊或互動前查詢 `(x, y)` 處的真實 UI 元素與所屬頂層視窗。
    - 若指定 `expected_hwnd` 但命中其他頂層視窗或突發模態彈窗，立即標記 `occluded=True` 防止盲目誤點。
    - 若點在小型互動按鈕邊緣微幅偏差處（<= 24px），自動微調對齊至按鈕安全內部熱區。
    """

    SNAP_ELIGIBLE_TYPES = frozenset({
        "Button", "CheckBox", "RadioButton", "MenuItem", "TabItem", "Hyperlink", "SplitButton",
    })

    def __init__(self, display_adapter: DisplayEnvironmentAdapter):
        self.display = display_adapter

    def ground_point(
        self,
        x: int,
        y: int,
        target_label: str = "",
        allow_snap: bool = True,
        expected_hwnd: int = 0,
    ) -> GroundedTarget:
        cx, cy = self.display.calibrate_point(x, y)
        win_hwnd = 0
        win_title = ""
        ctrl_name = ""
        ctrl_type = ""
        ctrl_rect: Optional[Tuple[int, int, int, int]] = None
        final_x, final_y = cx, cy
        snapped = False
        occluded = False
        occluding_hwnd = 0
        occluding_title = ""
        occluding_is_owned_dialog = False

        if HAVE_WIN32 and os.name == "nt":
            try:
                pt_hwnd = win32gui.WindowFromPoint((cx, cy))
                if pt_hwnd:
                    root_hwnd = ctypes.windll.user32.GetAncestor(int(pt_hwnd), 2) or pt_hwnd  # GA_ROOT = 2
                    win_hwnd = int(root_hwnd)
                    win_title = (win32gui.GetWindowText(win_hwnd) or win32gui.GetWindowText(pt_hwnd) or "").strip()
                    exp_h = int(expected_hwnd or 0)
                    if exp_h > 0 and win_hwnd > 0 and win_hwnd != exp_h:
                        owner_h = 0
                        try:
                            owner_h = int(win32gui.GetWindow(win_hwnd, 4) or 0)
                        except Exception:
                            owner_h = 0
                        occluded = True
                        occluding_hwnd = win_hwnd
                        occluding_title = win_title or f"HWND:{win_hwnd}"
                        occluding_is_owned_dialog = (owner_h == exp_h)
            except Exception:
                pass

            try:
                import pythoncom
                import uiautomation as auto

                pythoncom.CoInitialize()
                try:
                    ctrl = auto.ControlFromPoint(cx, cy)
                    if ctrl is not None:
                        ctype = str(ctrl.ControlTypeName or "")
                        if ctype.endswith("Control"):
                            ctype = ctype[:-7]
                        ctrl_type = ctype
                        ctrl_name = str(ctrl.Name or "").strip()
                        r = ctrl.BoundingRectangle
                        l, t, ri, b = int(r.left), int(r.top), int(r.right), int(r.bottom)
                        w, h = ri - l, b - t
                        if w > 0 and h > 0:
                            ctrl_rect = (l, t, ri, b)
                            # 若為小型按鈕類元件且點擊落在極邊緣 3px 內，微調至元件中心以防邊框漏點
                            if allow_snap and ctype in self.SNAP_ELIGIBLE_TYPES and w <= 260 and h <= 90:
                                mid_x, mid_y = (l + ri) // 2, (t + b) // 2
                                edge_margin = min(cx - l, ri - cx, cy - t, b - cy)
                                if edge_margin <= 4 and math.hypot(mid_x - cx, mid_y - cy) <= 24:
                                    final_x, final_y = mid_x, mid_y
                                    snapped = True
                finally:
                    pythoncom.CoUninitialize()
            except Exception:
                pass

        return GroundedTarget(
            raw_x=int(x),
            raw_y=int(y),
            calibrated_x=final_x,
            calibrated_y=final_y,
            snapped=snapped,
            window_hwnd=win_hwnd,
            window_title=win_title,
            control_name=ctrl_name,
            control_type=ctrl_type,
            control_rect=ctrl_rect,
            occluded=occluded,
            occluding_hwnd=occluding_hwnd,
            occluding_title=occluding_title,
            occluding_is_owned_dialog=occluding_is_owned_dialog,
        )


@dataclass
class UIStateSnapshot:
    """毫秒級桌面、焦點與點擊局部 ROI 像素狀態快照，供動作前後差異驗證使用。"""
    fg_hwnd: int = 0
    fg_title: str = ""
    top_hwnds: Set[int] = field(default_factory=set)
    window_titles: Dict[int, str] = field(default_factory=dict)
    focused_name: str = ""
    focused_type: str = ""
    focused_value_hash: str = ""
    roi_luma: Optional[bytes] = None
    captured_at: float = 0.0


class ActionPostVerifier:
    """
    閉環動作後驗驗證器：
    比較動作執行前後的 `UIStateSnapshot`（含頂層視窗變化、焦點控制項與點擊點局部 200x200 ROI 像素均方差），
    告訴模型「這個動作有沒有真的引起視窗／焦點／畫面局部回饋」，並提供事件驅動穩定等待。
    """

    @staticmethod
    def capture_roi_luma(center_xy: Tuple[int, int], radius: int = 100) -> Optional[bytes]:
        """擷取目標點周圍 `(2*radius)x(2*radius)` 區域並壓成 32x32 灰階向量（< 1ms 比對，零雜訊）。"""
        try:
            from PIL import ImageGrab
            cx, cy = int(center_xy[0]), int(center_xy[1])
            bounds = display_adapter.get_virtual_bounds()
            x1 = max(bounds.left, cx - radius)
            y1 = max(bounds.top, cy - radius)
            x2 = min(bounds.right, cx + radius)
            y2 = min(bounds.bottom, cy + radius)
            if x2 - x1 < 8 or y2 - y1 < 8:
                return None
            patch = ImageGrab.grab(bbox=(x1, y1, x2, y2), all_screens=True)
            return patch.convert("L").resize((32, 32)).tobytes()
        except Exception:
            return None

    @staticmethod
    def compute_roi_mad(before_luma: Optional[bytes], after_luma: Optional[bytes]) -> float:
        """計算兩張 32x32 灰階縮圖的像素平均絕對差 (MAD, 0.0~255.0)。"""
        if not before_luma or not after_luma or len(before_luma) != len(after_luma):
            return 0.0
        total = sum(abs(a - b) for a, b in zip(before_luma, after_luma))
        return total / float(len(before_luma))

    @staticmethod
    def wait_until_ui_settled(
        sample_fn: Any,
        timeout: float = 3.0,
        stable_window: float = 0.24,
        poll_interval: float = 0.06,
    ) -> Dict[str, Any]:
        """
        事件驅動 UI 穩定等待：連續 `stable_window` 秒內畫面/狀態簽章無變動即立刻回傳，
        避免慢電腦還沒載入完就搶跑、快電腦卻浪費固定 sleep 秒數。
        """
        t0 = time.monotonic()
        deadline = t0 + max(0.1, float(timeout))
        last_sig = None
        stable_since: Optional[float] = None
        samples = 0

        while True:
            now = time.monotonic()
            try:
                sig = sample_fn()
            except Exception:
                sig = None
            samples += 1

            if sig is not None and sig == last_sig:
                if stable_since is None:
                    stable_since = now
                elif (now - stable_since) >= stable_window:
                    return {"settled": True, "elapsed_sec": round(now - t0, 3), "samples": samples}
            else:
                last_sig = sig
                stable_since = None

            if now >= deadline:
                return {"settled": False, "elapsed_sec": round(now - t0, 3), "samples": samples}
            time.sleep(min(poll_interval, max(0.01, deadline - now)))

    @staticmethod
    def capture_snapshot(
        include_uia_focus: bool = False,
        roi_center: Optional[Tuple[int, int]] = None,
    ) -> UIStateSnapshot:
        snap = UIStateSnapshot(captured_at=time.monotonic())
        if roi_center is not None:
            snap.roi_luma = ActionPostVerifier.capture_roi_luma(roi_center)
        if not HAVE_WIN32 or os.name != "nt":
            return snap
        try:
            fg = int(win32gui.GetForegroundWindow() or 0)
            snap.fg_hwnd = fg
            snap.fg_title = (win32gui.GetWindowText(fg) or "").strip() if fg else ""

            def _cb(hwnd, _):
                if win32gui.IsWindowVisible(hwnd):
                    t = (win32gui.GetWindowText(hwnd) or "").strip()
                    if t and t not in ("Program Manager", "Microsoft Text Input Application"):
                        snap.top_hwnds.add(int(hwnd))
                        snap.window_titles[int(hwnd)] = t[:80]
                return True

            win32gui.EnumWindows(_cb, None)
        except Exception:
            pass

        if include_uia_focus:
            try:
                # 採用純 Win32 GetGUIThreadInfo 取得真實鍵盤焦點控制項（零 COM 跨執行緒 RPC_E_DISCONNECTED 風險，< 0.2ms）
                class _GUITHREADINFO(ctypes.Structure):
                    _fields_ = [
                        ("cbSize", ctypes.c_ulong),
                        ("flags", ctypes.c_ulong),
                        ("hwndActive", ctypes.c_void_p),
                        ("hwndFocus", ctypes.c_void_p),
                        ("hwndCapture", ctypes.c_void_p),
                        ("hwndMenuOwner", ctypes.c_void_p),
                        ("hwndMoveSize", ctypes.c_void_p),
                        ("hwndCaret", ctypes.c_void_p),
                        ("rcCaret", ctypes.c_long * 4),
                    ]

                gti = _GUITHREADINFO()
                gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
                tid = 0
                if snap.fg_hwnd:
                    tid = int(ctypes.windll.user32.GetWindowThreadProcessId(snap.fg_hwnd, None) or 0)
                if ctypes.windll.user32.GetGUIThreadInfo(tid, ctypes.byref(gti)) and gti.hwndFocus:
                    fh = int(gti.hwndFocus)
                    snap.focused_type = (win32gui.GetClassName(fh) or "")[:40]
                    snap.focused_name = (win32gui.GetWindowText(fh) or "")[:60]
                    WM_GETTEXTLENGTH = 0x000E
                    # 只用有逾時的 SendMessageTimeoutW，結果從輸出參數拿；不再補一次沒有逾時的 SendMessageW
                    # （目標視窗卡住時那一次會讓整個程式跟著卡死）
                    _res = ctypes.c_size_t(0)
                    _ok = ctypes.windll.user32.SendMessageTimeoutW(
                        fh, WM_GETTEXTLENGTH, 0, 0, 0x0002, 35, ctypes.byref(_res))
                    tlen = int(_res.value) if _ok else 0
                    snap.focused_value_hash = f"hwnd:{fh}:len:{tlen}"
            except Exception:
                pass
        return snap

    @staticmethod
    def verify(before: UIStateSnapshot, after: UIStateSnapshot, action_name: str = "") -> Dict[str, Any]:
        changes: List[str] = []
        opened = [after.window_titles.get(h, f"HWND:{h}") for h in (after.top_hwnds - before.top_hwnds)]
        closed = [before.window_titles.get(h, f"HWND:{h}") for h in (before.top_hwnds - after.top_hwnds)]

        if opened:
            changes.append(f"新視窗出現：{', '.join(opened[:3])}")
        if closed:
            changes.append(f"視窗已關閉：{', '.join(closed[:3])}")
        if before.fg_hwnd != after.fg_hwnd and after.fg_title:
            changes.append(f"前景切換至「{after.fg_title[:50]}」(HWND={after.fg_hwnd})")
        elif before.fg_title != after.fg_title and after.fg_title:
            changes.append(f"視窗標題變為「{after.fg_title[:50]}」")
        if (before.focused_name, before.focused_type) != (after.focused_name, after.focused_type) and (after.focused_name or after.focused_type):
            changes.append(f"焦點移至 {after.focused_type}「{after.focused_name}」")
        if before.focused_value_hash != after.focused_value_hash and after.focused_value_hash:
            changes.append("輸入欄位內容已更新")

        roi_mad = ActionPostVerifier.compute_roi_mad(before.roi_luma, after.roi_luma)
        if roi_mad >= 2.0:
            changes.append(f"目標局部畫面已出現視覺回饋 (MAD={roi_mad:.1f})")

        changed = bool(changes)
        result: Dict[str, Any] = {
            "ui_changed": changed,
            "foreground_window": after.fg_title[:60] if after.fg_title else "",
            "foreground_hwnd": after.fg_hwnd,
        }
        if before.roi_luma is not None and after.roi_luma is not None:
            result["roi_visual_delta"] = round(roi_mad, 2)
        if changes:
            result["observed_effects"] = changes
        elif action_name in ("click_screen", "ui_click"):
            result["hint"] = "視窗標題、焦點與目標局部畫面均無變化（可能座標偏移、元件未啟用或被彈窗遮擋，建議改用 inspect_accessibility_tree + ui_invoke 或檢查畫面）"
        return result


class NonVisionFallbackSynthesizer:
    """
    無視覺模型多模態補償器：
    當純文字模型（不支援圖片）收到截圖時，自動提取該視窗／桌面的無障礙結構樹摘要，
    讓任何環境下的純文字小模型也能「看懂」畫面結構與座標並完成操作！
    """

    @staticmethod
    def synthesize_screen_text(desktop_controller: Any, hwnd: int = 0) -> str:
        if desktop_controller is None:
            return ""
        parts: List[str] = ["[無視覺模型空間結構補償視圖]"]
        try:
            wins = desktop_controller.list_open_windows()[:12]
            if wins:
                w_lines = [
                    f"- HWND={w['hwnd']} | {w['title'][:55]} ({w.get('process_name', '')})"
                    for w in wins if w.get("hwnd", 0) != 0
                ]
                if w_lines:
                    parts.append("目前開啟視窗：\n" + "\n".join(w_lines[:8]))
        except Exception:
            pass
        try:
            acc = getattr(desktop_controller, "accessibility", None)
            if acc is not None and acc.is_available():
                tree_txt, _ = acc.dump_window_tree(hwnd=hwnd, max_depth=4, max_nodes=45)
                if tree_txt:
                    parts.append(tree_txt[:2200])
        except Exception:
            pass
        return "\n\n".join(parts)


class SetOfMarkAnnotator:
    """
    Set-of-Mark (SoM) 視覺編號標註器：
    將無障礙引擎掃描到的可互動 UI 元件直接繪製高對比外框與 `#id` 編號徽章疊加於截圖上，
    使視覺模型（包含本地小模型）能直接透過 `#id` 精準指定目標，消除 2K/4K 縮圖座標估算誤差。
    """

    MARKABLE_TYPES = frozenset({
        "Button", "Edit", "Document", "CheckBox", "RadioButton",
        "ComboBox", "MenuItem", "TabItem", "Hyperlink", "SplitButton",
        "Slider", "ListItem", "TreeItem",
    })

    PALETTE = (
        (0, 229, 255),    # 青色
        (255, 145, 0),    # 橘色
        (76, 255, 136),   # 亮綠
        (192, 132, 252),  # 亮紫
        (255, 99, 164),   # 桃粉
        (255, 224, 71),   # 亮黃
    )

    def annotate(
        self,
        img: Any,
        nodes: Dict[str, Any],
        offset: Tuple[int, int] = (0, 0),
        max_marks: int = 45,
    ) -> Tuple[Any, str, int]:
        """
        在截圖副本上繪製 Set-of-Mark 標註框，回傳 `(annotated_img, legend_text, mark_count)`。
        `nodes` 可接受 `AccessibilityNode` 物件字典或 `to_dict()` 字典。
        """
        if img is None or not nodes:
            return img, "", 0

        from PIL import ImageDraw

        work = img.copy().convert("RGB")
        draw = ImageDraw.Draw(work)
        img_w, img_h = work.size
        img_area = max(1, img_w * img_h)
        ox, oy = int(offset[0]), int(offset[1])

        legend_lines: List[str] = []
        drawn = 0

        for raw_key, node in nodes.items():
            if drawn >= max_marks:
                break
            if isinstance(node, dict):
                nid = str(node.get("id") or raw_key)
                ctype = str(node.get("type") or "")
                name = str(node.get("name") or "").strip()
                offscreen = bool(node.get("offscreen", False))
                r = node.get("rect") or {}
                l = int(r.get("left", 0))
                t = int(r.get("top", 0))
                w = int(r.get("width", 0))
                h = int(r.get("height", 0))
                ri, b = l + w, t + h
            else:
                nid = str(getattr(node, "node_id", raw_key))
                ctype = str(getattr(node, "control_type", ""))
                name = str(getattr(node, "name", "") or "").strip()
                offscreen = bool(getattr(node, "is_offscreen", False))
                l, t, ri, b = int(node.left), int(node.top), int(node.right), int(node.bottom)
                w, h = max(0, ri - l), max(0, b - t)

            if offscreen or ctype not in self.MARKABLE_TYPES:
                continue
            if w < 10 or h < 10:
                continue
            # 排除覆蓋整個畫面的大型容器（除非是文字編輯區）
            if (w * h) > img_area * 0.85 and ctype not in ("Edit", "Document"):
                continue

            rx1, ry1 = l - ox, t - oy
            rx2, ry2 = ri - ox, b - oy
            if rx2 <= 4 or ry2 <= 4 or rx1 >= img_w - 4 or ry1 >= img_h - 4:
                continue

            cx1 = max(1, min(img_w - 2, rx1))
            cy1 = max(1, min(img_h - 2, ry1))
            cx2 = max(cx1 + 2, min(img_w - 1, rx2))
            cy2 = max(cy1 + 2, min(img_h - 1, ry2))

            color = self.PALETTE[drawn % len(self.PALETTE)]
            draw.rectangle([(cx1, cy1), (cx2, cy2)], outline=color, width=2)

            badge_text = nid
            bw = max(24, len(badge_text) * 7 + 8)
            bh = 15
            bx1 = cx1
            by1 = max(0, cy1 - bh) if cy1 >= bh else cy1
            bx2 = min(img_w - 1, bx1 + bw)
            by2 = min(img_h - 1, by1 + bh)
            draw.rectangle([(bx1, by1), (bx2, by2)], fill=(12, 16, 24), outline=color, width=1)
            draw.text((bx1 + 3, by1 + 2), badge_text, fill=color)

            center_x = (l + ri) // 2
            center_y = (t + b) // 2
            short_name = name[:32] if name else "(無文字標籤)"
            legend_lines.append(f"  {nid} [{ctype}] '{short_name}' @ ({center_x}, {center_y})")
            drawn += 1

        if not drawn:
            return img, "", 0
        legend = "【Set-of-Mark 視覺編號對照表（可直接呼叫 ui_invoke / ui_type 傳入 #ID）】\n" + "\n".join(legend_lines)
        return work, legend, drawn


# 全域共用執行引擎單例
display_adapter = DisplayEnvironmentAdapter()
gui_grounder = HybridGuiGrounder(display_adapter)
post_verifier = ActionPostVerifier()
som_annotator = SetOfMarkAnnotator()
