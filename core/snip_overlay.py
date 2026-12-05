# -*- coding: utf-8 -*-
"""
框選即問（Snip & Ask）：按全域熱鍵（預設 Ctrl+Alt+S）→ 整個桌面凍結變暗 → 拖曳框出任何區域
→ 自動 OCR 該區域，帶著截圖與文字跳出快速輸入列，直接問「這個錯誤怎麼修／翻譯／整理成表格」。

- 先抓整個虛擬桌面（多螢幕）當背景，框選時畫面不會變，和 Windows 剪取工具的體驗一樣。
- Esc 或右鍵取消；框太小（< 8px）當作取消。
- 截圖只在本機，使用者按送出後才交給 agent。
"""
from __future__ import annotations

from typing import Optional, Tuple

from PyQt5.QtCore import QPoint, QRect, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import QWidget


def _virtual_screen() -> Tuple[int, int, int, int]:
    import ctypes
    m = ctypes.windll.user32.GetSystemMetrics
    return m(76), m(77), m(78), m(79)   # SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN


def _pil_to_qpixmap(img) -> QPixmap:
    rgb = img.convert("RGB")
    data = rgb.tobytes("raw", "RGB")
    qimg = QImage(data, rgb.width, rgb.height, rgb.width * 3, QImage.Format_RGB888).copy()
    return QPixmap.fromImage(qimg)


class SnipOverlay(QWidget):
    """snipped(PIL.Image, (螢幕左上 x, y), (寬, 高))"""
    snipped = pyqtSignal(object, tuple, tuple)
    cancelled = pyqtSignal()

    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setCursor(Qt.CrossCursor)
        self.setMouseTracking(True)
        self._full = None          # PIL 影像（實體像素）
        self._pix: Optional[QPixmap] = None
        self._origin = (0, 0)
        self._start: Optional[QPoint] = None
        self._end: Optional[QPoint] = None

    def start(self) -> bool:
        """抓整個桌面並顯示遮罩；回傳是否成功。"""
        try:
            from PIL import ImageGrab
            vx, vy, vw, vh = _virtual_screen()
            img = ImageGrab.grab(all_screens=True)
        except Exception:
            return False
        self._full = img
        self._origin = (vx, vy)
        self._pix = _pil_to_qpixmap(img)
        self._start = self._end = None
        # 截圖是實體像素；本程序是 Per-Monitor DPI 感知且 Qt 未開高 DPI 縮放，所以視窗座標同為實體像素
        self.setGeometry(vx, vy, img.width, img.height)
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus()
        return True

    # ------------------------------------------------------------ 繪圖
    def _sel_rect(self) -> QRect:
        if self._start is None or self._end is None:
            return QRect()
        return QRect(self._start, self._end).normalized()

    def paintEvent(self, _e):
        p = QPainter(self)
        if self._pix is not None:
            p.drawPixmap(0, 0, self._pix)
        p.fillRect(self.rect(), QColor(2, 6, 23, 120))
        r = self._sel_rect()
        if not r.isNull() and self._pix is not None:
            p.drawPixmap(r, self._pix, r)
            p.setPen(QPen(QColor(56, 189, 248), 2))
            p.drawRect(r.adjusted(0, 0, -1, -1))
            p.setPen(QColor(226, 232, 240))
            p.drawText(r.left() + 4, max(14, r.top() - 6), f"{r.width()} × {r.height()}")
        else:
            p.setPen(QColor(226, 232, 240))
            p.drawText(self.rect().adjusted(0, 40, 0, 0), Qt.AlignHCenter | Qt.AlignTop,
                       "拖曳框選要問的區域　（Esc／右鍵取消）")
        p.end()

    # ------------------------------------------------------------ 滑鼠／鍵盤
    def mousePressEvent(self, e):
        if e.button() == Qt.RightButton:
            self._cancel()
            return
        self._start = self._end = e.pos()
        self.update()

    def mouseMoveEvent(self, e):
        if self._start is not None:
            self._end = e.pos()
            self.update()

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.LeftButton or self._start is None:
            return
        self._end = e.pos()
        r = self._sel_rect()
        if r.width() < 8 or r.height() < 8 or self._full is None:
            self._cancel()
            return
        x0, x1 = sorted((self._start.x(), self._end.x()))
        y0, y1 = sorted((self._start.y(), self._end.y()))
        crop = self._full.crop((x0, y0, x1, y1))
        origin = (self._origin[0] + x0, self._origin[1] + y0)
        self._finish()
        self.snipped.emit(crop, origin, (x1 - x0, y1 - y0))

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self._cancel()
            return
        super().keyPressEvent(e)

    def _finish(self):
        self.hide()
        self._full = None
        self._pix = None

    def _cancel(self):
        self._finish()
        self.cancelled.emit()


def ocr_pil(img, timeout: float = 20.0) -> str:
    """框選區域 OCR（小區域先放大，Windows OCR 對小字較準）。"""
    import os
    import tempfile
    from core import ocr_engine
    if img.width < 600 or img.height < 60:
        img = img.resize((img.width * 2, img.height * 2))
    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        img.convert("RGB").save(tmp, "PNG")
        return "\n".join(ln["text"] for ln in ocr_engine.ocr_image_lines(tmp, timeout=timeout))
    except Exception:
        return ""
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
