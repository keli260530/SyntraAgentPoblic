"""「Syntra 需要用到畫面」詢問視窗：使用者正在用電腦、AI 又要動滑鼠鍵盤或開軟體時跳出。

刻意設計成不搶焦點：顯示時不啟動視窗、沒有預設按鈕——使用者正在打字也不會打進來或誤按 Enter，
要用滑鼠點選才算數。逾時沒選就自動關閉（core/screen_yield 會當成「等我離開」）。

主程式只要在介面執行緒呼叫一次 install_screen_yield_asker(main_window)。
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional, Tuple

from PyQt5.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import QCheckBox, QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

ICONS = {"ghost": "🫥", "wait": "⏳", "now": "🖱️"}


class ScreenYieldDialog(QDialog):
    chosen = pyqtSignal(object)   # (choice, remember) 或 None

    def __init__(self, info: Dict[str, Any], parent=None, timeout_ms: int = 85_000):
        super().__init__(parent)
        self._sent = False
        self.setWindowTitle(info.get("title") or "Syntra 需要用到畫面")
        self.setWindowFlags(Qt.Dialog | Qt.WindowStaysOnTopHint | Qt.WindowTitleHint | Qt.WindowCloseButtonHint)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)   # 不搶走使用者正在打字的視窗焦點
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        lay = QVBoxLayout(self)
        msg = QLabel(info.get("message") or "")
        msg.setWordWrap(True)
        msg.setMinimumWidth(420)
        lay.addWidget(msg)
        row = QHBoxLayout()
        for choice, label in info.get("choices") or []:
            b = QPushButton(f"{ICONS.get(choice, '')} {label}")
            b.setAutoDefault(False)
            b.setDefault(False)
            b.setFocusPolicy(Qt.NoFocus)
            b.clicked.connect(lambda _=False, c=choice: self._send((c, self.chk.isChecked())))
            row.addWidget(b)
        lay.addLayout(row)
        self.chk = QCheckBox("記住我的選擇，之後不再詢問（可在「設定 → 免打擾」修改）")
        self.chk.setFocusPolicy(Qt.NoFocus)
        lay.addWidget(self.chk)
        note = QLabel("沒有選的話，約 90 秒後會當成「等我離開電腦再做」。")
        note.setStyleSheet("color: gray;")
        lay.addWidget(note)
        QTimer.singleShot(timeout_ms, self.close)

    def _send(self, res: Optional[Tuple[str, bool]]) -> None:
        if not self._sent:
            self._sent = True
            self.chosen.emit(res)
        self.close()

    def closeEvent(self, ev) -> None:   # 按 X 或逾時＝沒選
        if not self._sent:
            self._sent = True
            self.chosen.emit(None)
        super().closeEvent(ev)

    def keyPressEvent(self, ev) -> None:   # 鍵盤（含 Enter／Esc）一律不作數，避免使用者打字時誤觸
        ev.ignore()


class _Bridge(QObject):
    sig = pyqtSignal(object)

    def __init__(self, parent):
        super().__init__(parent)
        self._parent = parent
        self.sig.connect(self._show)

    def _show(self, req: Dict[str, Any]) -> None:
        loop, fut = req["loop"], req["fut"]

        def done(res):
            def _set():
                if not fut.done():
                    fut.set_result(res)
            loop.call_soon_threadsafe(_set)
        dlg = ScreenYieldDialog(req["info"], self._parent)
        dlg.chosen.connect(done)
        dlg.show()
        try:   # 系統匣提示一下（視窗不搶焦點，使用者可能沒注意到）
            tray = getattr(self._parent, "tray", None)
            if tray is not None:
                tray.showMessage("Syntra 星樞", "Syntra 需要用到畫面，想問您要怎麼做（請點選跳出的視窗）。",
                                 tray.icon(), 5000)
        except Exception:
            pass


def install_screen_yield_asker(main_window) -> None:
    """在介面執行緒呼叫：之後 AI 需要畫面而使用者在用電腦時，就用這個視窗問。"""
    from core.screen_yield import screen_yield
    bridge = _Bridge(main_window)
    main_window._screen_yield_bridge = bridge   # 保持參考，避免被回收

    async def ask(info: Dict[str, Any]):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        bridge.sig.emit({"info": info, "loop": loop, "fut": fut})
        return await fut
    screen_yield.register_asker(ask)
