# -*- coding: utf-8 -*-
import datetime
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple
from PIL import Image

from PyQt5.QtCore import QObject, QTimer, pyqtSignal, pyqtSlot
from PyQt5.QtGui import QImage, QPixmap


def _runtime_base_dir() -> Path:
    from core import runtime_paths as _rp
    return _rp.runtime_base_dir()


class ScreenRecorder:
    """
    職責：錄製指定視窗或全螢幕畫面為高畫質 MP4 影片檔（路徑動態適應原始碼與打包執行檔環境）。
    """
    def __init__(self, output_dir: Optional[Path] = None):
        env_dir = os.environ.get("SYNTRA_RECORDINGS_DIR", "").strip()
        if output_dir is not None:
            resolved = Path(os.path.expandvars(str(output_dir))).expanduser()
        elif env_dir:
            resolved = Path(os.path.expandvars(env_dir)).expanduser()
        else:
            from core import runtime_paths as _rp_user
            resolved = _rp_user.writable_data_dir("recordings")
        self.output_dir = resolved
        self.output_dir.mkdir(parents=True, exist_ok=True)

        self.is_recording = False
        self.writer: Optional[Any] = None  # cv2.VideoWriter（錄影時才載入 OpenCV）
        self.current_filepath: Optional[Path] = None
        self.start_time: float = 0.0
        self.frame_count: int = 0
        self.fps: float = 12.0
        self.frame_size: Tuple[int, int] = (1280, 720)
        self._lock = threading.Lock()

    def start(self, width: int = 1280, height: int = 720, fps: float = 12.0) -> Path:
        if self.is_recording:
            self.stop()

        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.current_filepath = self.output_dir / f"recording_{timestamp}.mp4"
        self.fps = fps
        self.frame_size = (width, height)

        import cv2  # 延遲載入：只有錄影才需要 OpenCV（約 20MB）

        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        with self._lock:
            self.writer = cv2.VideoWriter(
                str(self.current_filepath),
                fourcc,
                self.fps,
                self.frame_size,
            )
            self.is_recording = True
            self.start_time = time.time()
            self.frame_count = 0
        return self.current_filepath

    def write_frame(self, pil_img: Image.Image):
        with self._lock:
            if not self.is_recording or not self.writer:
                return
            writer = self.writer
            frame_size = self.frame_size

        try:
            import cv2
            import numpy as np

            resized = pil_img.resize(frame_size, Image.Resampling.BILINEAR)
            frame_bgr = cv2.cvtColor(np.array(resized), cv2.COLOR_RGB2BGR)
            with self._lock:
                if self.is_recording and self.writer is writer:
                    self.writer.write(frame_bgr)
                    self.frame_count += 1
        except Exception:
            pass

    def stop(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if not self.is_recording:
                return None
            self.is_recording = False
            duration = round(time.time() - self.start_time, 1)
            writer = self.writer
            self.writer = None
            frame_count = self.frame_count
            cur_path = self.current_filepath

        if writer:
            try:
                writer.release()
            except Exception:
                pass

        return {
            "path": str(cur_path) if cur_path else "",
            "filename": cur_path.name if cur_path else "",
            "duration_seconds": duration,
            "frame_count": frame_count,
        }

    def get_status(self) -> Dict[str, Any]:
        return {
            "is_recording": self.is_recording,
            "elapsed_seconds": round(time.time() - self.start_time, 1) if self.is_recording else 0.0,
            "frame_count": self.frame_count,
            "filepath": str(self.current_filepath) if self.current_filepath else None,
        }


class ScreenStreamer(QObject):
    """
    職責：仿 Discord / OBS 架構，以獨立背景執行緒 + 長駐 WGC Session 串流目前螢幕或指定視窗畫面：
    1. 絕不在 Qt GUI 主執行緒呼叫截圖、遮罩或錄影編碼，徹底根治滑鼠游標一直轉圈與 UI 凍結。
    2. 預覽模式使用長駐 WGC Session 並在畫面無異動時跳過重複渲染；閒置時自動釋放 WGC Session。
    3. 保持 `sig_frame_ready(QPixmap, Image.Image)` 與 `sig_recording_tick(float, int)` 完全相容。
    """
    sig_frame_ready = pyqtSignal(QPixmap, Image.Image)
    sig_recording_tick = pyqtSignal(float, int)  # (elapsed_seconds, frame_count)
    _sig_qimage_ready = pyqtSignal(QImage, object)

    def __init__(self, desktop_controller, fps: int = 10, parent=None):
        super().__init__(parent)
        self.desktop_controller = desktop_controller
        self.fps = max(1, int(fps or 10))
        self.target_hwnd: int = 0
        self.recorder = ScreenRecorder()

        # 主執行緒輕量心跳（僅讀 should_capture() 布林旗標，絕不做任何截圖工作）
        self._gate_timer = QTimer(self)
        self._gate_timer.timeout.connect(self._poll_capture_gate)
        self._capture_allowed = threading.Event()
        self._stop_evt = threading.Event()
        self._state_lock = threading.Lock()
        self._worker_thread: Optional[threading.Thread] = None
        self._pinned_session: Optional[Any] = None
        self._pinned_hwnd: Optional[int] = None
        self._last_frame_seq: int = -1
        self._ghost_direct_hwnds: set[int] = set()

        self.is_streaming = False
        # 回傳 False 時（視窗縮在托盤 / 最小化 / 預覽未顯示）跳過截圖；錄影中則一律照抓。
        self.should_capture: Callable[[], bool] = lambda: True
        self._sig_qimage_ready.connect(self._emit_pixmap_on_gui)

    def set_target_window(self, hwnd: int):
        new_hwnd = int(hwnd or 0)
        with self._state_lock:
            if self.target_hwnd != new_hwnd:
                self.target_hwnd = new_hwnd
                self._last_frame_seq = -1

    def start_stream(self):
        if self.is_streaming:
            return
        self._stop_evt.clear()
        self.is_streaming = True
        # 120ms 主執行緒只做極輕量布林旗標檢查（< 0.05ms），所有重活都在背景執行緒
        self._gate_timer.start(120)
        self._worker_thread = threading.Thread(
            target=self._capture_worker_loop,
            name="Syntra-ScreenStreamer",
            daemon=True,
        )
        self._worker_thread.start()

    def stop_stream(self):
        if not self.is_streaming:
            return
        self.is_streaming = False
        self._gate_timer.stop()
        self._stop_evt.set()
        self._capture_allowed.set()
        t = self._worker_thread
        self._worker_thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.5)
        self._release_pinned_session(stop_if_unused=True)

    def start_recording(self) -> Path:
        if not self.is_streaming:
            self.start_stream()
        path = self.recorder.start(fps=float(self.fps))
        self._capture_allowed.set()
        return path

    def stop_recording(self) -> Optional[Dict[str, Any]]:
        return self.recorder.stop()

    def _poll_capture_gate(self):
        """主執行緒極輕量檢查：決定背景執行緒這一拍要不要抓畫面（絕不觸碰任何截圖 API）。"""
        if self.recorder.is_recording:
            self._capture_allowed.set()
            return
        try:
            allow = bool(self.should_capture())
        except Exception:
            allow = False
        if allow:
            self._capture_allowed.set()
        else:
            self._capture_allowed.clear()

    def _release_pinned_session(self, stop_if_unused: bool = False) -> None:
        sess = self._pinned_session
        self._pinned_session = None
        self._pinned_hwnd = None
        self._last_frame_seq = -1
        if sess is not None:
            try:
                from core import wgc_capture
                wgc_capture.release_persistent_session(sess, stop_if_unused=stop_if_unused)
            except Exception:
                pass

    def _ensure_pinned_session(self, hwnd: int) -> Optional[Any]:
        if hwnd > 0 and hwnd in self._ghost_direct_hwnds:
            return None
        if self._pinned_session is not None and self._pinned_hwnd == hwnd and self._pinned_session.is_alive():
            return self._pinned_session
        self._release_pinned_session(stop_if_unused=False)
        try:
            from core import wgc_capture
            if not wgc_capture.is_available():
                return None
            interval_ms = max(40, int(1000 / self.fps))
            if hwnd > 0:
                sess = wgc_capture.acquire_persistent_session(
                    hwnd=hwnd, include_cursor=False, min_interval_ms=interval_ms
                )
            else:
                sess = wgc_capture.acquire_persistent_session(
                    monitor_index=1, include_cursor=False, min_interval_ms=interval_ms
                )
            if sess is not None:
                self._pinned_session = sess
                self._pinned_hwnd = hwnd
                self._last_frame_seq = -1
            return sess
        except Exception:
            return None

    def _capture_one_frame(self, hwnd: int, is_recording: bool) -> Optional[Image.Image]:
        """在背景執行緒取一幀：優先直接讀取長駐 WGC 緩衝（< 1ms），絕不阻塞 GUI。"""
        sess = self._ensure_pinned_session(hwnd)
        if sess is not None:
            img, seq, _ = sess.get_latest_frame_info(wait_timeout=0.35)
            if img is not None:
                # 非錄影時，畫面未更新則跳過重複渲染，省 CPU 且零 UI 抖動
                if not is_recording and seq == self._last_frame_seq:
                    return None
                self._last_frame_seq = seq
                # 套用敏感視窗遮罩（與 DesktopController 一致）
                try:
                    sec = getattr(self.desktop_controller, "security_guard", None)
                    if sec is not None:
                        if hwnd > 0:
                            rect = self.desktop_controller._get_visual_window_rect(hwnd)
                            offset = (rect[0], rect[1])
                        else:
                            offset = (0, 0)
                        img, _ = sec.redact_screenshot(img, monitor_offset=offset)
                except Exception:
                    pass
                return img
            # 次級幽靈桌面視窗若未經 DWM 合成（WGC 取無影格），後續直接改走幽靈桌面離屏擷取以維持滿幀 12 FPS
            if hwnd > 0:
                try:
                    from core.ghost_desktop_worker import ghost_worker
                    if ghost_worker.is_ghost_window(hwnd):
                        self._ghost_direct_hwnds.add(int(hwnd))
                        self._release_pinned_session(stop_if_unused=True)
                except Exception:
                    pass

        # 若目標不支援 WGC（例如最小化視窗且正在錄影），才退回控制器（預覽模式不走 GDI 避免游標轉圈）
        try:
            img, _ = self.desktop_controller.capture_window_background(
                hwnd, draw_grid=False, allow_gdi_fallback=is_recording
            )
            return img
        except TypeError:
            img, _ = self.desktop_controller.capture_window_background(hwnd, draw_grid=False)
            return img
        except Exception:
            return None

    def _capture_worker_loop(self):
        interval_sec = 1.0 / float(self.fps)
        idle_since: Optional[float] = None

        while not self._stop_evt.is_set():
            is_rec = self.recorder.is_recording
            if not is_rec and not self._capture_allowed.is_set():
                # 閒置超過 3 秒自動釋放釘選的 WGC Session（零 GPU 佔用）
                if self._pinned_session is not None:
                    now = time.monotonic()
                    if idle_since is None:
                        idle_since = now
                    elif now - idle_since >= 3.0:
                        self._release_pinned_session(stop_if_unused=True)
                        idle_since = None
                self._capture_allowed.wait(timeout=0.2)
                continue

            idle_since = None
            t0 = time.monotonic()
            with self._state_lock:
                hwnd = self.target_hwnd

            try:
                img = self._capture_one_frame(hwnd, is_recording=is_rec)
                if img is not None:
                    if self.recorder.is_recording:
                        self.recorder.write_frame(img)
                        stat = self.recorder.get_status()
                        self.sig_recording_tick.emit(stat["elapsed_seconds"], stat["frame_count"])

                    img_rgb = img.convert("RGB")
                    data = img_rgb.tobytes("raw", "RGB")
                    qimg = QImage(
                        data, img_rgb.width, img_rgb.height, img_rgb.width * 3, QImage.Format_RGB888
                    ).copy()
                    self._sig_qimage_ready.emit(qimg, img_rgb)
            except Exception:
                pass

            # 單拍非錄影模式（should_capture 採節流模式）若下一次還沒輪到，先清旗標等主執行緒心跳
            if not self.recorder.is_recording:
                self._capture_allowed.clear()

            elapsed = time.monotonic() - t0
            sleep_s = max(0.015, interval_sec - elapsed)
            self._stop_evt.wait(timeout=sleep_s)

        self._release_pinned_session(stop_if_unused=True)

    @pyqtSlot(QImage, object)
    def _emit_pixmap_on_gui(self, qimg: QImage, pil_img: Any):
        try:
            pix = QPixmap.fromImage(qimg)
            self.sig_frame_ready.emit(pix, pil_img)
        except Exception:
            pass
