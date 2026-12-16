"""全域視窗自動適應螢幕：每個視窗（設定、對話框、訊息框、主視窗…）都自動套用，之後新增的視窗也一樣。

裝一個 QApplication 事件過濾器，視窗顯示時：
1. 太大就縮到目前螢幕的可用範圍內（扣掉工作列），最小尺寸太大也一起放寬；
2. 內容比螢幕還高（小筆電、150% 以上縮放）時，把整個內容包進捲動區，不會被切掉、按鈕跑到螢幕外；
3. 視窗跑出螢幕外就移回來；
4. 拖到另一個螢幕（解析度或縮放不同）時重新調整；之後程式自己把視窗撐大超過螢幕也會拉回來。

浮動提示、選單、彩虹邊框、截圖框選這類無邊框／置頂小工具不處理（它們本來就照自己的位置與大小畫）。
"""
from __future__ import annotations

from typing import Tuple

from PyQt5.QtCore import QEvent, QObject, QRect, Qt, QTimer
from PyQt5.QtWidgets import QApplication, QDialog, QFrame, QScrollArea, QVBoxLayout, QWidget

FIRST_SHOW_MARGIN = 0.96   # 第一次顯示時留一點邊，不要剛好貼滿整個螢幕
_SKIP_TYPES = (Qt.Popup, Qt.ToolTip, Qt.SplashScreen, Qt.Tool, Qt.Desktop, Qt.Drawer)


def fit_size(w: int, h: int, min_w: int, min_h: int, max_w: int, max_h: int) -> Tuple[int, int, int, int]:
    """回傳 (新寬, 新高, 新最小寬, 新最小高)：都不超過 max。純函式，方便測試。"""
    nmin_w, nmin_h = min(min_w, max_w), min(min_h, max_h)
    return max(nmin_w, min(w, max_w)), max(nmin_h, min(h, max_h)), nmin_w, nmin_h


def keep_inside(frame: QRect, avail: QRect) -> Tuple[int, int]:
    """視窗外框跑出可用範圍時，回傳移回來的位置（左上角）。"""
    x = min(max(frame.x(), avail.x()), max(avail.x(), avail.right() - frame.width() + 1))
    y = min(max(frame.y(), avail.y()), max(avail.y(), avail.bottom() - frame.height() + 1))
    return x, y


def eligible(w: QWidget) -> bool:
    if not isinstance(w, QWidget) or not w.isWindow() or w.property("_no_auto_fit"):
        return False
    flags = w.windowFlags()
    if flags & Qt.FramelessWindowHint:
        return False
    wtype = flags & Qt.WindowType_Mask
    return wtype not in _SKIP_TYPES


def _screen_of(w: QWidget):
    try:
        s = w.screen() if hasattr(w, "screen") else None
    except Exception:
        s = None
    if s is None:
        s = QApplication.screenAt(w.frameGeometry().center()) or QApplication.primaryScreen()
    return s


def _wrap_in_scroll(w: QWidget) -> bool:
    """把對話框原本的版面整個搬進捲動區（版面裡的元件會跟著搬，原本的參照都還能用）。"""
    lay = w.layout()
    if lay is None or w.property("_auto_fit_wrapped"):
        return False
    inner = QWidget()
    inner.setObjectName("autoFitInner")
    inner.setLayout(lay)            # Qt 會把版面從原視窗取走、元件一起換到 inner 底下
    scroll = QScrollArea()
    scroll.setObjectName("autoFitScroll")
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
    scroll.setStyleSheet("QScrollArea#autoFitScroll, QWidget#autoFitInner { background: transparent; }")
    scroll.setWidget(inner)
    outer = QVBoxLayout(w)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.addWidget(scroll)
    w.setProperty("_auto_fit_wrapped", True)
    return True


def fit_window(w: QWidget, margin: float = FIRST_SHOW_MARGIN) -> None:
    """把視窗調整成適合目前螢幕；最大化／全螢幕不動。"""
    try:
        if not eligible(w) or w.isMaximized() or w.isFullScreen():
            return
        screen = _screen_of(w)
        if screen is None:
            return
        avail = screen.availableGeometry()
        fw = max(0, w.frameGeometry().width() - w.width())
        fh = max(0, w.frameGeometry().height() - w.height())
        max_w = max(200, int(avail.width() * margin) - fw)
        max_h = max(150, int(avail.height() * margin) - fh)

        # 內容的最小高度／寬度比螢幕還大：只有對話框會自動加捲動區（主視窗自己有版面配置）
        hint = w.minimumSizeHint()
        if isinstance(w, QDialog) and (hint.height() > max_h or hint.width() > max_w):
            _wrap_in_scroll(w)

        nw, nh, nmin_w, nmin_h = fit_size(w.width(), w.height(), w.minimumWidth(), w.minimumHeight(), max_w, max_h)
        if (nmin_w, nmin_h) != (w.minimumWidth(), w.minimumHeight()):
            w.setMinimumSize(nmin_w, nmin_h)
        if (nw, nh) != (w.width(), w.height()):
            w.resize(nw, nh)
        x, y = keep_inside(w.frameGeometry(), avail)
        if (x, y) != (w.frameGeometry().x(), w.frameGeometry().y()):
            w.move(x, y)
        _watch_screen(w)
    except RuntimeError:
        pass  # 視窗已被關掉刪除


def _watch_screen(w: QWidget) -> None:
    """拖到另一個螢幕時重新調整（每個視窗只接一次）。"""
    if w.property("_auto_fit_watch"):
        return
    handle = w.windowHandle()
    if handle is None:
        return
    handle.screenChanged.connect(lambda _s, ww=w: QTimer.singleShot(0, lambda: fit_window(ww)))
    w.setProperty("_auto_fit_watch", True)


class _FitFilter(QObject):
    def eventFilter(self, obj, ev):  # noqa: N802
        try:
            t = ev.type()
            if t == QEvent.Show and isinstance(obj, QWidget) and eligible(obj):
                # 等版面算完再調整（同一輪事件結束後）
                QTimer.singleShot(0, lambda w=obj: fit_window(w))
            elif t == QEvent.Resize and isinstance(obj, QWidget) and obj.isVisible() and eligible(obj) \
                    and not obj.property("_auto_fit_busy"):
                # 程式自己把視窗撐大（例如展開更多欄位）超過螢幕時拉回來；不留邊，避免和使用者拖拉打架
                screen = _screen_of(obj)
                if screen is not None:
                    a = screen.availableGeometry()
                    if obj.frameGeometry().height() > a.height() or obj.frameGeometry().width() > a.width():
                        obj.setProperty("_auto_fit_busy", True)

                        def _again(w=obj):
                            try:
                                fit_window(w, margin=1.0)
                                w.setProperty("_auto_fit_busy", False)
                            except RuntimeError:
                                pass
                        QTimer.singleShot(0, _again)
        except Exception:
            pass
        return False


_FILTER = None


def install(app: QApplication) -> None:
    global _FILTER
    if _FILTER is None:
        _FILTER = _FitFilter(app)
        app.installEventFilter(_FILTER)
