"""Syntra 徵用畫面時的彩虹光暈邊框（像電競鍵盤燈條那樣流動變色）。

- 範圍：每個螢幕的「可用區域」四邊——上、左、右到工作列上緣為止，不蓋到工作列。
- 什麼時候亮：輸入防火牆上膛（AI 通過「可以用畫面」關卡）就亮；工具做完解除上膛、
  或使用者一碰滑鼠鍵盤（AI 輸入已被攔下）就立刻熄滅。
- 完全不干擾：滑鼠可以穿透、不搶焦點、不出現在工作列，而且排除在截圖之外
  （AI 自己截圖、畫面比對都看不到它，不會被當成畫面變化）。
- 效能：每個螢幕只畫四條細長視窗，不是整個螢幕的透明大視窗。

主程式只要在介面執行緒呼叫一次 install_takeover_glow(main_window)。
"""
from __future__ import annotations

import ctypes
import os
import time

from PyQt5.QtCore import QPointF, QRect, QRectF, Qt, QTimer
from PyQt5.QtGui import QBrush, QColor, QConicalGradient, QGuiApplication, QPainter, QPen
from PyQt5.QtWidgets import QWidget

THICK = 14            # 光暈總寬度（含外暈），邏輯像素
CORE = 4              # 中間最亮那條線的寬度
FPS_MS = 33
SPIN_SECONDS = 4.0    # 彩虹轉一圈幾秒
POLL_MS = 80

_GWL_EXSTYLE = -20
_WS_EX_LAYERED, _WS_EX_TRANSPARENT, _WS_EX_TOOLWINDOW, _WS_EX_NOACTIVATE = 0x80000, 0x20, 0x80, 0x08000000
_WDA_EXCLUDEFROMCAPTURE = 0x11


def rainbow_stops(n: int = 12):
    """(位置, QColor) 頭尾同色，轉起來接縫看不出來。"""
    return [(i / n, QColor.fromHsvF((i / n) % 1.0, 0.85, 1.0)) for i in range(n + 1)]


class _Strip(QWidget):
    def __init__(self, glow: "TakeoverGlow", side: str):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
                         | Qt.WindowTransparentForInput | Qt.WindowDoesNotAcceptFocus)
        self.glow, self.side = glow, side
        self.area = QRect()
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._win32_done = False

    def place(self, area: QRect) -> None:
        self.area = QRect(area)
        a, t = area, THICK
        geo = {"top": QRect(a.left(), a.top(), a.width(), t),
               "bottom": QRect(a.left(), a.bottom() - t + 1, a.width(), t),
               "left": QRect(a.left(), a.top() + t, t, max(1, a.height() - 2 * t)),
               "right": QRect(a.right() - t + 1, a.top() + t, t, max(1, a.height() - 2 * t))}[self.side]
        self.setGeometry(geo)

    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        if os.name == "nt" and not self._win32_done:
            try:
                hwnd = int(self.winId())
                u32 = ctypes.windll.user32
                ex = u32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
                u32.SetWindowLongW(hwnd, _GWL_EXSTYLE,
                                   ex | _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE)
                u32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE)
                self._win32_done = True
            except Exception:
                pass

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        a = QRectF(self.area)
        off = QPointF(self.x(), self.y())
        center = a.center() - off
        grad = QConicalGradient(center, self.glow.angle)
        for pos, col in rainbow_stops():
            grad.setColorAt(pos, col)
        frame = a.translated(-off)
        # 由外到內畫幾圈，越靠螢幕邊越亮，往內淡出＝光暈
        layers = [(THICK, 0.18), (THICK * 0.7, 0.32), (THICK * 0.45, 0.6), (CORE, 1.0)]
        for width, alpha in layers:
            pen = QPen(QBrush(grad), width)
            pen.setJoinStyle(Qt.MiterJoin)
            p.setOpacity(alpha * self.glow.fade)
            half = width / 2.0
            p.setPen(pen)
            p.drawRect(frame.adjusted(half, half, -half, -half))
        p.end()


class TakeoverGlow:
    """依輸入防火牆狀態自動亮／滅。"""

    def __init__(self, settings_manager=None):
        self.settings_manager = settings_manager
        self.angle = 0.0
        self.fade = 0.0
        self._on = False
        self._strips = []
        self._t0 = time.monotonic()
        self._anim = QTimer()
        self._anim.setInterval(FPS_MS)
        self._anim.timeout.connect(self._tick)
        self._poll = QTimer()
        self._poll.setInterval(POLL_MS)
        self._poll.timeout.connect(self._check)
        self._poll.start()
        app = QGuiApplication.instance()
        if app is not None:
            app.screenAdded.connect(lambda _s: self._rebuild())
            app.screenRemoved.connect(lambda _s: self._rebuild())
        self._rebuild()

    def enabled(self) -> bool:
        try:
            if self.settings_manager is not None:
                return bool(self.settings_manager.get("screen_takeover_glow", True))
        except Exception:
            pass
        return True

    def _rebuild(self) -> None:
        for s in self._strips:
            s.hide()
            s.deleteLater()
        self._strips = []
        for scr in QGuiApplication.screens():
            area = scr.availableGeometry()      # 不含工作列
            for side in ("top", "bottom", "left", "right"):
                st = _Strip(self, side)
                st.place(area)
                self._strips.append(st)
        if self._on:
            for s in self._strips:
                s.show()

    def should_show(self) -> bool:
        from core import input_firewall
        st = input_firewall.status()
        return bool(st.get("armed") and not st.get("tripped") and self.enabled())

    def _check(self) -> None:
        try:
            want = self.should_show()
        except Exception:
            want = False
        if want and not self._on:
            self.show()
        elif not want and self._on:
            self.hide()

    def show(self) -> None:
        self._on = True
        self.fade = 0.0
        for s in self._strips:
            s.show()
            s.raise_()
        self._anim.start()

    def hide(self) -> None:
        self._on = False
        self._anim.stop()
        for s in self._strips:
            s.hide()

    def _tick(self) -> None:
        el = time.monotonic() - self._t0
        self.angle = (-(el / SPIN_SECONDS) * 360.0) % 360.0
        self.fade = min(1.0, self.fade + 0.2)       # 約 0.15 秒淡入
        for s in self._strips:
            s.update()


def install_takeover_glow(main_window) -> None:
    sm = getattr(main_window, "settings_manager", None)
    if sm is None:
        sm = getattr(getattr(main_window, "context_guard", None), "settings_manager", None)
    glow = TakeoverGlow(sm)
    main_window._takeover_glow = glow       # 保持參考
    try:
        from core import input_firewall
        input_firewall.register_indicator()
    except Exception:
        pass
