# -*- coding: utf-8 -*-
"""
Windows Graphics Capture (WGC) 零閃爍／零游標轉圈擷取模組（Discord / OBS 同級長駐串流架構）。

核心設計（為何不再導致游標一直轉圈）：
1. **長駐背景 WGC Session（PersistentWGCSession）**：
   與 Discord / OBS 相同，對同一視窗或螢幕只建立一次 DWM GPU 合成器擷取工作階段，
   在獨立 WinRT 執行緒以 `minimum_update_interval` 節流推播最新畫面至記憶體雙緩衝；
   後續每次取幀皆為 O(1) 記憶體讀取（< 1ms），絕不每幀重建/銷毀 D3D11 與 WinRT Session。
2. **純 GPU 讀取、不碰游標、不觸發重繪**：
   強制 `cursor_capture=False`、`draw_border=False`，絕不發送 `WM_PRINT`、絕不鎖定 GDI DC。
3. **閒置自動回收與多螢幕支援**：
   未釘選（unpinned）的 Session 閒置超過 `idle_ttl` 自動安全釋放；支援多螢幕透過 WGC 拼接，
   徹底避免多螢幕回退 GDI `BitBlt` 導致游標閃爍轉圈。
"""
from __future__ import annotations

import atexit
import ctypes
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image

try:
    import cv2 as _cv2
except Exception:  # pragma: no cover
    _cv2 = None

try:
    import numpy as _np
except Exception:  # pragma: no cover
    _np = None


def is_available() -> bool:
    try:
        import windows_capture  # noqa: F401
        return True
    except Exception:
        return False


def _bgra_to_rgb_copy(buf: Any) -> Optional[Any]:
    """將 WGC 的 zero-copy BGRA 緩衝區快速複製為獨立的連續 RGB numpy array。"""
    if buf is None or getattr(buf, "ndim", 0) != 3 or buf.shape[2] < 3:
        return None
    if _cv2 is not None:
        if buf.shape[2] == 4:
            return _cv2.cvtColor(buf, _cv2.COLOR_BGRA2RGB)
        return _cv2.cvtColor(buf, _cv2.COLOR_BGR2RGB)
    if _np is not None:
        return _np.ascontiguousarray(buf[:, :, [2, 1, 0]])
    return buf[:, :, [2, 1, 0]].copy()


class PersistentWGCSession:
    """
    單一目標（視窗 HWND 或螢幕 monitor_index）的長駐 WGC 擷取工作階段。
    在獨立 WinRT 執行緒持續接收 DWM 合成影格，呼叫端讀幀完全非阻塞。
    """

    def __init__(
        self,
        *,
        hwnd: Optional[int] = None,
        monitor_index: Optional[int] = None,
        include_cursor: bool = False,
        min_interval_ms: int = 80,
    ) -> None:
        self.hwnd: Optional[int] = int(hwnd) if hwnd else None
        self.monitor_index: Optional[int] = int(monitor_index) if (monitor_index and not self.hwnd) else None
        self.include_cursor: bool = bool(include_cursor)
        self.min_interval_ms: int = max(16, int(min_interval_ms or 80))

        self._lock = threading.Lock()
        self._first_frame_evt = threading.Event()
        self._latest_rgb: Optional[Any] = None
        self._frame_seq: int = 0
        self._frame_ts: float = 0.0
        self._last_read_ts: float = time.monotonic()
        self._created_ts: float = self._last_read_ts
        self._closed: bool = False
        self._started: bool = False
        self._pinned: int = 0
        self._ctrl: Optional[Any] = None
        self._cap: Optional[Any] = None

    @property
    def key(self) -> Tuple[str, int, bool]:
        if self.hwnd:
            return ("hwnd", self.hwnd, self.include_cursor)
        return ("monitor", self.monitor_index or 1, self.include_cursor)

    def start(self) -> bool:
        with self._lock:
            if self._started and not self._closed:
                return True
            if self._closed:
                return False
        try:
            from windows_capture import Frame, InternalCaptureControl, WindowsCapture
        except Exception:
            with self._lock:
                self._closed = True
            return False

        kwargs: Dict[str, Any] = {
            "cursor_capture": self.include_cursor,
            "draw_border": False,
            "window_hwnd": self.hwnd,
            "monitor_index": self.monitor_index,
        }
        try:
            cap = WindowsCapture(minimum_update_interval=self.min_interval_ms, **kwargs)
        except TypeError:
            try:
                cap = WindowsCapture(**kwargs)
            except Exception:
                with self._lock:
                    self._closed = True
                return False
        except Exception:
            with self._lock:
                self._closed = True
            return False

        session_ref = self

        @cap.event
        def on_frame_arrived(frame: Frame, control: InternalCaptureControl):
            if session_ref._closed:
                try:
                    control.stop()
                except Exception:
                    pass
                return
            try:
                rgb = _bgra_to_rgb_copy(frame.frame_buffer)
                if rgb is not None:
                    now = time.monotonic()
                    with session_ref._lock:
                        session_ref._latest_rgb = rgb
                        session_ref._frame_seq += 1
                        session_ref._frame_ts = now
                    session_ref._first_frame_evt.set()
            except Exception:
                pass

        @cap.event
        def on_closed():
            with session_ref._lock:
                session_ref._closed = True
            session_ref._first_frame_evt.set()

        try:
            ctrl = cap.start_free_threaded()
        except Exception:
            with self._lock:
                self._closed = True
            self._first_frame_evt.set()
            return False

        with self._lock:
            self._cap = cap
            self._ctrl = ctrl
            self._started = True
        return True

    def is_alive(self) -> bool:
        with self._lock:
            if self._closed or not self._started:
                return False
            ctrl = self._ctrl
        if ctrl is not None:
            try:
                if ctrl.is_finished():
                    with self._lock:
                        self._closed = True
                    return False
            except Exception:
                pass
        return True

    def touch(self) -> None:
        with self._lock:
            self._last_read_ts = time.monotonic()

    def idle_seconds(self) -> float:
        with self._lock:
            return max(0.0, time.monotonic() - self._last_read_ts)

    def get_latest_frame_info(
        self,
        wait_timeout: float = 1.2,
    ) -> Tuple[Optional[Image.Image], int, float]:
        """
        取得最新緩衝影格 `(PIL.Image, frame_seq, timestamp)`。
        若 Session 已暖機，直接 O(1) 回傳記憶體中的最新影格（< 1ms），不阻塞也不重建 Session。
        """
        with self._lock:
            arr = self._latest_rgb
            seq = self._frame_seq
            ts = self._frame_ts
            closed = self._closed
            self._last_read_ts = time.monotonic()

        if arr is None and not closed and wait_timeout > 0:
            self._first_frame_evt.wait(wait_timeout)
            with self._lock:
                arr = self._latest_rgb
                seq = self._frame_seq
                ts = self._frame_ts
                self._last_read_ts = time.monotonic()

        if arr is None:
            return None, seq, ts
        try:
            return Image.fromarray(arr, "RGB"), seq, ts
        except Exception:
            return None, seq, ts

    def get_latest_pil(self, wait_timeout: float = 1.2) -> Optional[Image.Image]:
        img, _, _ = self.get_latest_frame_info(wait_timeout=wait_timeout)
        return img

    def stop(self) -> None:
        with self._lock:
            self._closed = True
            ctrl = self._ctrl
            self._ctrl = None
            self._cap = None
        self._first_frame_evt.set()
        if ctrl is not None:
            try:
                ctrl.stop()
            except Exception:
                pass


class WGCCapturePool:
    """
    長駐 WGC Session 資源池：
    - 相同視窗 / 螢幕複用同一個 WGC Session，消除反覆建毀導致的游標轉圈與 DWM 抖動。
    - 背景回收執行緒定期清理超過 idle_ttl 的未釘選 Session。
    """

    def __init__(self, idle_ttl: float = 10.0, max_sessions: int = 4) -> None:
        self.idle_ttl = float(idle_ttl)
        self.max_sessions = max(1, int(max_sessions))
        self._lock = threading.Lock()
        self._sessions: Dict[Tuple[str, int, bool], PersistentWGCSession] = {}
        self._reaper_started = False
        self._shutdown = False

    def _ensure_reaper(self) -> None:
        if self._reaper_started:
            return
        self._reaper_started = True
        t = threading.Thread(target=self._reaper_loop, name="Syntra-WGC-Reaper", daemon=True)
        t.start()

    def _reaper_loop(self) -> None:
        while not self._shutdown:
            time.sleep(2.5)
            to_stop: List[PersistentWGCSession] = []
            with self._lock:
                for key, sess in list(self._sessions.items()):
                    if not sess.is_alive() or (sess._pinned <= 0 and sess.idle_seconds() >= self.idle_ttl):
                        self._sessions.pop(key, None)
                        to_stop.append(sess)
            for sess in to_stop:
                try:
                    sess.stop()
                except Exception:
                    pass

    def _get_or_create(
        self,
        *,
        hwnd: Optional[int] = None,
        monitor_index: Optional[int] = None,
        include_cursor: bool = False,
        min_interval_ms: int = 80,
        pin: bool = False,
    ) -> Optional[PersistentWGCSession]:
        if not is_available():
            return None
        key = ("hwnd", int(hwnd), bool(include_cursor)) if hwnd else ("monitor", int(monitor_index or 1), bool(include_cursor))
        evicted: List[PersistentWGCSession] = []
        existing: Optional[PersistentWGCSession] = None

        with self._lock:
            self._ensure_reaper()
            sess = self._sessions.get(key)
            if sess is not None and sess.is_alive():
                sess.touch()
                if pin:
                    sess._pinned += 1
                existing = sess
            elif sess is not None:
                self._sessions.pop(key, None)
                evicted.append(sess)

        for old in evicted:
            old.stop()
        if existing is not None:
            return existing

        new_sess = PersistentWGCSession(
            hwnd=hwnd,
            monitor_index=monitor_index,
            include_cursor=include_cursor,
            min_interval_ms=min_interval_ms,
        )
        if not new_sess.start():
            return None

        evicted_lru: List[PersistentWGCSession] = []
        with self._lock:
            race = self._sessions.get(key)
            if race is not None and race.is_alive():
                race.touch()
                if pin:
                    race._pinned += 1
                evicted_lru.append(new_sess)
                result = race
            else:
                if pin:
                    new_sess._pinned += 1
                self._sessions[key] = new_sess
                result = new_sess
                while len(self._sessions) > self.max_sessions:
                    unpinned = [(s._last_read_ts, k, s) for k, s in self._sessions.items() if k != key and s._pinned <= 0]
                    if not unpinned:
                        break
                    unpinned.sort(key=lambda x: x[0])
                    _, old_k, old_s = unpinned[0]
                    self._sessions.pop(old_k, None)
                    evicted_lru.append(old_s)

        for old in evicted_lru:
            old.stop()
        return result

    def acquire_stream(
        self,
        *,
        hwnd: Optional[int] = None,
        monitor_index: Optional[int] = None,
        include_cursor: bool = False,
        min_interval_ms: int = 80,
    ) -> Optional[PersistentWGCSession]:
        return self._get_or_create(
            hwnd=hwnd,
            monitor_index=monitor_index,
            include_cursor=include_cursor,
            min_interval_ms=min_interval_ms,
            pin=True,
        )

    def release_stream(self, session: Optional[PersistentWGCSession], stop_if_unused: bool = False) -> None:
        if session is None:
            return
        should_stop = False
        with self._lock:
            session._pinned = max(0, session._pinned - 1)
            session.touch()
            if stop_if_unused and session._pinned == 0:
                if self._sessions.get(session.key) is session:
                    self._sessions.pop(session.key, None)
                should_stop = True
        if should_stop:
            session.stop()

    def grab(
        self,
        *,
        hwnd: Optional[int] = None,
        monitor_index: Optional[int] = None,
        include_cursor: bool = False,
        timeout: float = 1.5,
        min_interval_ms: int = 80,
    ) -> Optional[Image.Image]:
        sess = self._get_or_create(
            hwnd=hwnd,
            monitor_index=monitor_index,
            include_cursor=include_cursor,
            min_interval_ms=min_interval_ms,
            pin=False,
        )
        if sess is None:
            return None
        img = sess.get_latest_pil(wait_timeout=timeout)
        if img is None and not sess.is_alive():
            with self._lock:
                if self._sessions.get(sess.key) is sess:
                    self._sessions.pop(sess.key, None)
            sess.stop()
        return img

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for sess in sessions:
            try:
                sess.stop()
            except Exception:
                pass

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            items = []
            for k, s in self._sessions.items():
                items.append({
                    "key": k,
                    "alive": s.is_alive(),
                    "pinned": s._pinned,
                    "frame_seq": s._frame_seq,
                    "idle_sec": round(s.idle_seconds(), 2),
                })
            return {"active_sessions": len(items), "sessions": items}


_POOL = WGCCapturePool(idle_ttl=10.0, max_sessions=4)
atexit.register(_POOL.close_all)


def _grab_once(
    *,
    hwnd: Optional[int] = None,
    monitor_index: Optional[int] = None,
    include_cursor: bool = False,
    timeout: float = 1.5,
) -> Optional[Image.Image]:
    """單次即用即棄 WGC 擷取（僅於 persistent=False 時使用）。"""
    try:
        from windows_capture import Frame, InternalCaptureControl, WindowsCapture
    except Exception:
        return None

    box: dict = {}
    done = threading.Event()
    try:
        cap = WindowsCapture(
            cursor_capture=include_cursor,
            draw_border=False,
            window_hwnd=int(hwnd) if hwnd else None,
            monitor_index=int(monitor_index) if (monitor_index and not hwnd) else None,
        )
    except Exception:
        return None

    @cap.event
    def on_frame_arrived(frame: Frame, control: InternalCaptureControl):
        try:
            rgb = _bgra_to_rgb_copy(frame.frame_buffer)
            if rgb is not None:
                box["img"] = Image.fromarray(rgb, "RGB")
        except Exception:
            pass
        finally:
            try:
                control.stop()
            except Exception:
                pass
            done.set()

    @cap.event
    def on_closed():
        done.set()

    ctrl = None
    try:
        ctrl = cap.start_free_threaded()
        done.wait(timeout)
    except Exception:
        return None
    finally:
        if ctrl is not None:
            try:
                ctrl.stop()
            except Exception:
                pass

    return box.get("img")


def acquire_persistent_session(
    *,
    hwnd: Optional[int] = None,
    monitor_index: Optional[int] = None,
    include_cursor: bool = False,
    min_interval_ms: int = 80,
) -> Optional[PersistentWGCSession]:
    """取得並釘選一個長駐 WGC 串流 Session（供 ScreenStreamer / VideoWatcher 使用）。"""
    return _POOL.acquire_stream(
        hwnd=hwnd,
        monitor_index=monitor_index,
        include_cursor=include_cursor,
        min_interval_ms=min_interval_ms,
    )


def release_persistent_session(
    session: Optional[PersistentWGCSession],
    stop_if_unused: bool = False,
) -> None:
    """解除釘選長駐 Session；若 stop_if_unused=True 且無人使用則立刻關閉。"""
    _POOL.release_stream(session, stop_if_unused=stop_if_unused)


def close_all_sessions() -> None:
    """關閉資源池內所有長駐 WGC Session（應用程式結束或測試清理用）。"""
    _POOL.close_all()


def get_pool_stats() -> Dict[str, Any]:
    """回傳目前 WGC 資源池狀態（除錯與監控用）。"""
    return _POOL.stats()


def capture_window_wgc(
    hwnd: int,
    include_cursor: bool = False,
    timeout: float = 1.5,
    persistent: bool = True,
) -> Optional[Image.Image]:
    """使用 Windows Graphics Capture 擷取指定視窗（預設長駐複用、不搶焦點、不閃爍、游標不轉圈）。"""
    if not hwnd or int(hwnd) <= 0:
        return None
    if persistent:
        return _POOL.grab(hwnd=int(hwnd), include_cursor=include_cursor, timeout=timeout)
    return _grab_once(hwnd=int(hwnd), include_cursor=include_cursor, timeout=timeout)


def capture_monitor_wgc(
    monitor_index: int = 1,
    include_cursor: bool = False,
    timeout: float = 1.5,
    persistent: bool = True,
) -> Optional[Image.Image]:
    """使用 Windows Graphics Capture 擷取指定螢幕（預設主螢幕 monitor_index=1，長駐複用零游標轉圈）。"""
    idx = max(1, int(monitor_index or 1))
    if persistent:
        return _POOL.grab(monitor_index=idx, include_cursor=include_cursor, timeout=timeout)
    return _grab_once(monitor_index=idx, include_cursor=include_cursor, timeout=timeout)


def _enumerate_monitor_rects() -> List[Tuple[int, int, int, int]]:
    """列舉所有顯示器在虛擬桌面的像素矩形 `(left, top, right, bottom)`（順序與 Windows EnumDisplayMonitors 一致）。"""
    rects: List[Tuple[int, int, int, int]] = []
    try:
        import win32api
        for _, _, rect in win32api.EnumDisplayMonitors(None, None):
            rects.append((int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])))
        return rects
    except Exception:
        pass

    try:
        class _RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        MONITORENUMPROC = ctypes.WINFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_RECT), ctypes.c_double
        )

        def _cb(_hmon, _hdc, lprect, _lparam):
            r = lprect.contents
            rects.append((int(r.left), int(r.top), int(r.right), int(r.bottom)))
            return 1

        ctypes.windll.user32.EnumDisplayMonitors(0, 0, MONITORENUMPROC(_cb), 0)
    except Exception:
        pass
    return rects


def capture_all_monitors_wgc(
    include_cursor: bool = False,
    timeout: float = 1.5,
) -> Tuple[Optional[Image.Image], Tuple[int, int]]:
    """
    多螢幕純 WGC 擷取並依實體座標拼接，完全不呼叫 GDI `BitBlt` / `ImageGrab`，
    避免多螢幕環境游標轉圈與畫面閃爍。
    """
    if not is_available():
        return None, (0, 0)
    rects = _enumerate_monitor_rects()
    if not rects:
        img = capture_monitor_wgc(monitor_index=1, include_cursor=include_cursor, timeout=timeout)
        return img, (0, 0)
    if len(rects) == 1:
        img = capture_monitor_wgc(monitor_index=1, include_cursor=include_cursor, timeout=timeout)
        return img, (rects[0][0], rects[0][1])

    min_x = min(r[0] for r in rects)
    min_y = min(r[1] for r in rects)
    max_x = max(r[2] for r in rects)
    max_y = max(r[3] for r in rects)
    canvas_w = max(1, max_x - min_x)
    canvas_h = max(1, max_y - min_y)

    shots: List[Tuple[Tuple[int, int, int, int], Image.Image]] = []
    for idx, rect in enumerate(rects, start=1):
        img = capture_monitor_wgc(monitor_index=idx, include_cursor=include_cursor, timeout=timeout)
        if img is None:
            return None, (0, 0)
        shots.append((rect, img))

    canvas = Image.new("RGB", (canvas_w, canvas_h), (0, 0, 0))
    for rect, img in shots:
        rw = max(1, rect[2] - rect[0])
        rh = max(1, rect[3] - rect[1])
        if img.size != (rw, rh):
            img = img.resize((rw, rh), Image.Resampling.BILINEAR)
        canvas.paste(img, (rect[0] - min_x, rect[1] - min_y))
    return canvas, (min_x, min_y)
