# -*- coding: utf-8 -*-
"""
ui/agent_cursor_overlay.py
==========================
Agent 專屬游標透明穿透疊加視窗 (Dedicated Agent Virtual Cursor Overlay)

特性：
1. 滑鼠 100% 穿透且零搶奪焦點：Win32 `WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`。
2. 對截圖引擎自動隱形：`SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`，確保 Agent 執行 WGC / GDI 截圖時
   不會拍到自己的專屬游標與標籤而遮擋按鈕文字。
3. 自適應多螢幕與高 DPI 縮放：動態計算實體／Qt 邏輯座標轉換，支援副螢幕負座標。
4. 閒置零耗能：動作結束 2.4 秒後自動隱藏並停止動畫計時器，待命時 0% CPU 佔用。
"""
from __future__ import annotations

import ctypes
import math
import os
import time
from typing import List, Optional, Tuple

from PyQt5.QtCore import QPointF, QRect, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
)
from PyQt5.QtWidgets import QApplication, QWidget

from core.agent_cursor_controller import AgentCursorController, AgentCursorEvent, agent_cursor

# Win32 Extended Styles
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_WDA_EXCLUDEFROMCAPTURE = 0x00000011


class _Ripple:
    """點擊或無障礙觸發時的擴散光圈特效。"""

    def __init__(self, x: float, y: float, color: QColor, duration: float = 0.52):
        self.x = x
        self.y = y
        self.color = color
        self.born = time.monotonic()
        self.duration = duration

    def progress(self, now: float) -> float:
        return min(1.0, max(0.0, (now - self.born) / self.duration))


class AgentCursorOverlay(QWidget):
    """桌面級透明穿透 Agent 專屬游標渲染器。"""

    sig_cursor_event = pyqtSignal(object)

    IDLE_HIDE_SECONDS = 2.4
    FPS_INTERVAL_MS = 16  # ~60 FPS 僅在游標活動期間啟用

    def __init__(
        self,
        controller: AgentCursorController = agent_cursor,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self.controller = controller
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
            | Qt.WindowTransparentForInput
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        self._cur_pos = QPointF(0.0, 0.0)
        self._target_pos = QPointF(0.0, 0.0)
        self._has_pos = False
        self._agent_name = "Syntra"
        self._action_label = ""
        self._last_active = 0.0
        self._ripples: List[_Ripple] = []
        self._uia_rect: Optional[QRectF] = None
        self._uia_expire = 0.0
        self._win32_configured = False

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(self.FPS_INTERVAL_MS)
        self._anim_timer.timeout.connect(self._on_tick)

        self.sig_cursor_event.connect(self._handle_event_on_ui)
        self.controller.subscribe(self._on_controller_event)

        app = QApplication.instance()
        if app is not None:
            app.screenAdded.connect(lambda _s: self._sync_virtual_geometry())
            app.screenRemoved.connect(lambda _s: self._sync_virtual_geometry())

        self._sync_virtual_geometry()
        self.hide()

    def close_overlay(self) -> None:
        self.controller.unsubscribe(self._on_controller_event)
        self._anim_timer.stop()
        self.hide()

    def _on_controller_event(self, ev: AgentCursorEvent) -> None:
        self.sig_cursor_event.emit(ev)

    def _apply_win32_passthrough_and_capture_shield(self) -> None:
        if os.name != "nt" or self._win32_configured:
            return
        try:
            hwnd = int(self.winId())
            if not hwnd:
                return
            user32 = ctypes.windll.user32
            ex_style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            new_style = (
                ex_style
                | _WS_EX_LAYERED
                | _WS_EX_TRANSPARENT
                | _WS_EX_TOPMOST
                | _WS_EX_TOOLWINDOW
                | _WS_EX_NOACTIVATE
            )
            user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, new_style)
            # 排除於 WGC / PrintWindow 截圖之外，防止游標擋住 Agent 自己要看的畫面
            user32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE)
            self._win32_configured = True
        except Exception:
            pass

    def _sync_virtual_geometry(self) -> None:
        screens = QGuiApplication.screens()
        if not screens:
            return
        united = QRect()
        for s in screens:
            united = united.united(s.geometry())
        if united.width() > 0 and united.height() > 0 and self.geometry() != united:
            self.setGeometry(united)

    def _physical_to_local(self, px: int, py: int) -> QPointF:
        """
        將實體螢幕像素座標轉換為本 Overlay Widget 內部邏輯座標，
        自動處理 Windows 多螢幕不同 DPI 縮放比例（100% / 125% / 150% / 200%）。
        """
        screens = QGuiApplication.screens()
        for scr in screens:
            dpr = float(scr.devicePixelRatio() or 1.0)
            geo = scr.geometry()
            # 對應實體螢幕區域估算
            phys_left = geo.x() * dpr
            phys_top = geo.y() * dpr
            phys_right = phys_left + geo.width() * dpr
            phys_bottom = phys_top + geo.height() * dpr
            if phys_left - 2 <= px <= phys_right + 2 and phys_top - 2 <= py <= phys_bottom + 2:
                gx = geo.x() + (px - phys_left) / dpr
                gy = geo.y() + (py - phys_top) / dpr
                return QPointF(gx - self.x(), gy - self.y())

        primary = QGuiApplication.primaryScreen()
        dpr = float(primary.devicePixelRatio() if primary else 1.0) or 1.0
        return QPointF(px / dpr - self.x(), py / dpr - self.y())

    def _handle_event_on_ui(self, ev: AgentCursorEvent) -> None:
        if ev.kind == "hide":
            self._anim_timer.stop()
            self._ripples.clear()
            self._uia_rect = None
            self.hide()
            return

        self._sync_virtual_geometry()
        now = time.monotonic()
        self._last_active = now
        self._agent_name = ev.agent_name or "Syntra"
        if ev.label:
            self._action_label = ev.label

        local_pt = self._physical_to_local(ev.x, ev.y)
        self._target_pos = local_pt
        if not self._has_pos or not self.isVisible():
            self._cur_pos = QPointF(local_pt)
            self._has_pos = True

        if ev.kind in ("click", "double_click", "right_click"):
            col = QColor("#f59e0b") if ev.kind == "right_click" else QColor("#22d3ee")
            self._ripples.append(_Ripple(local_pt.x(), local_pt.y(), col, duration=0.50))
            if ev.kind == "double_click":
                self._ripples.append(_Ripple(local_pt.x(), local_pt.y(), QColor("#a78bfa"), duration=0.68))
        elif ev.kind == "scroll":
            self._ripples.append(_Ripple(local_pt.x(), local_pt.y(), QColor("#38bdf8"), duration=0.40))
        elif ev.kind == "type":
            self._ripples.append(_Ripple(local_pt.x(), local_pt.y(), QColor("#34d399"), duration=0.45))
        elif ev.kind == "uia" and ev.rect:
            tl = self._physical_to_local(ev.rect[0], ev.rect[1])
            br = self._physical_to_local(ev.rect[2], ev.rect[3])
            self._uia_rect = QRectF(tl, br).normalized()
            self._uia_expire = now + 1.15
            self._ripples.append(_Ripple(local_pt.x(), local_pt.y(), QColor("#818cf8"), duration=0.55))

        if not self.isVisible():
            self.show()
            self._apply_win32_passthrough_and_capture_shield()
        if not self._anim_timer.isActive():
            self._anim_timer.start()
        self.update()

    def _on_tick(self) -> None:
        now = time.monotonic()
        idle = now - self._last_active
        if idle >= self.IDLE_HIDE_SECONDS:
            self._anim_timer.stop()
            self._ripples.clear()
            self._uia_rect = None
            self.hide()
            return

        # 游標位置平滑追隨插值
        dx = self._target_pos.x() - self._cur_pos.x()
        dy = self._target_pos.y() - self._cur_pos.y()
        if math.hypot(dx, dy) < 0.8:
            self._cur_pos = QPointF(self._target_pos)
        else:
            self._cur_pos = QPointF(self._cur_pos.x() + dx * 0.42, self._cur_pos.y() + dy * 0.42)

        self._ripples = [r for r in self._ripples if (now - r.born) < r.duration]
        if self._uia_rect is not None and now >= self._uia_expire:
            self._uia_rect = None

        self.update()

    def paintEvent(self, _event) -> None:
        now = time.monotonic()
        idle = now - self._last_active
        fade = 1.0
        if idle > self.IDLE_HIDE_SECONDS - 0.45:
            fade = max(0.0, (self.IDLE_HIDE_SECONDS - idle) / 0.45)
        if fade <= 0.01:
            return

        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        # 1. 繪製 UIA 無障礙目標高亮呼吸框
        if self._uia_rect is not None and self._uia_rect.width() > 2 and self._uia_rect.height() > 2:
            remain = max(0.0, min(1.0, (self._uia_expire - now) / 1.15))
            glow = QColor("#818cf8")
            glow.setAlpha(int(190 * remain * fade))
            fill = QColor("#38bdf8")
            fill.setAlpha(int(26 * remain * fade))
            p.setPen(QPen(glow, 2.2, Qt.DashLine))
            p.setBrush(QBrush(fill))
            p.drawRoundedRect(self._uia_rect.adjusted(-3, -3, 3, 3), 6.0, 6.0)

        # 2. 繪製點擊／動作擴散漣漪
        for r in self._ripples:
            prog = r.progress(now)
            radius = 8.0 + 28.0 * prog
            alpha = int(210 * (1.0 - prog) * fade)
            c = QColor(r.color)
            c.setAlpha(alpha)
            p.setPen(QPen(c, max(1.2, 3.0 * (1.0 - prog))))
            p.setBrush(Qt.NoBrush)
            p.drawEllipse(QPointF(r.x, r.y), radius, radius)

        # 3. 繪製 Agent 專屬科技游標箭頭（青藍核心 + 深色立體外框，與系統白游標明顯區隔）
        cx, cy = self._cur_pos.x(), self._cur_pos.y()
        arrow = QPolygonF([
            QPointF(cx, cy),
            QPointF(cx + 2.0, cy + 21.0),
            QPointF(cx + 7.5, cy + 16.0),
            QPointF(cx + 12.2, cy + 24.0),
            QPointF(cx + 15.6, cy + 22.2),
            QPointF(cx + 10.8, cy + 14.2),
            QPointF(cx + 18.0, cy + 13.5),
        ])

        halo_col = QColor("#38bdf8")
        halo_col.setAlpha(int(75 * fade))
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(halo_col))
        p.drawEllipse(QPointF(cx + 4.0, cy + 4.0), 11.0, 11.0)

        path = QPainterPath()
        path.addPolygon(arrow)
        path.closeSubpath()

        border_col = QColor("#090d16")
        border_col.setAlpha(int(235 * fade))
        fill_col = QColor("#22d3ee")
        fill_col.setAlpha(int(242 * fade))
        p.setPen(QPen(border_col, 2.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(QBrush(fill_col))
        p.drawPath(path)

        # 4. 繪製懸浮代理身分與動作膠囊標籤
        badge_text = f"✦ {self._agent_name}"
        if self._action_label:
            badge_text += f" · {self._action_label}"

        font = QFont("Microsoft JhengHei UI", 9, QFont.DemiBold)
        p.setFont(font)
        fm = QFontMetrics(font)
        tw = fm.horizontalAdvance(badge_text)
        th = fm.height()

        pad_x, pad_y = 10.0, 5.0
        bw = tw + pad_x * 2
        bh = th + pad_y * 2
        bx = cx + 20.0
        by = cy + 16.0
        # 靠近螢幕右／下邊緣時自動翻轉方向避免被裁切
        if bx + bw > self.width() - 8:
            bx = max(6.0, cx - bw - 10.0)
        if by + bh > self.height() - 8:
            by = max(6.0, cy - bh - 8.0)

        pill_rect = QRectF(bx, by, bw, bh)
        bg = QColor("#0f172a")
        bg.setAlpha(int(220 * fade))
        stroke = QColor("#38bdf8")
        stroke.setAlpha(int(185 * fade))
        p.setPen(QPen(stroke, 1.3))
        p.setBrush(QBrush(bg))
        p.drawRoundedRect(pill_rect, bh / 2.0, bh / 2.0)

        txt_col = QColor("#f8fafc")
        txt_col.setAlpha(int(245 * fade))
        p.setPen(txt_col)
        p.drawText(pill_rect, Qt.AlignCenter, badge_text)
        p.end()
