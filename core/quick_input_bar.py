# -*- coding: utf-8 -*-
"""
快速輸入列：在任何畫面按全域熱鍵（預設 Ctrl+Shift+Space）就跳出一條輸入框，
打完按 Enter 直接交給 agent；Esc 或點到別處就收起來。類似 Spotlight / Raycast。

- 出現在「滑鼠所在的螢幕」，多螢幕時不用轉頭找主螢幕。
- 熱鍵按下時先記下使用者剛剛在看什麼（反白文字、檔案總管選取的檔案、框選的畫面），
  以小標籤顯示在輸入框上方，可按 ✕ 拿掉。
- 「原地回覆」模式：不打開主視窗，回覆直接顯示在輸入列下方的小卡片，
  可一鍵複製、貼回原本的視窗，或改到主視窗繼續。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QCursor
from PyQt5.QtWidgets import (QApplication, QHBoxLayout, QLabel, QLineEdit, QPushButton, QTextBrowser,
                             QToolButton, QVBoxLayout, QWidget)


class QuickInputBar(QWidget):
    submitted = pyqtSignal(str)                    # 舊介面：只有文字（開主視窗處理）
    submitted_with_context = pyqtSignal(str, dict, bool)   # 文字、上下文、是否原地回覆
    open_main_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.setObjectName("quickBar")
        self.setStyleSheet("""
            #quickBar { background: #0f172a; border: 2px solid #38bdf8; border-radius: 14px; }
            QLabel#spark { color: #38bdf8; font-size: 20px; padding-left: 6px; }
            QLabel#ctx { color: #7dd3fc; background: rgba(56,189,248,0.12); border-radius: 8px; padding: 3px 8px; font-size: 12px; }
            QLabel#status { color: #94a3b8; font-size: 12px; }
            QLineEdit { background: transparent; border: none; color: #f8fafc; font-size: 18px; padding: 10px; }
            QTextBrowser { background: #111827; color: #e2e8f0; border: 1px solid #1e293b; border-radius: 10px;
                           font-size: 13.5px; padding: 6px; }
            QPushButton { background: #1e293b; color: #e2e8f0; border-radius: 7px; padding: 5px 12px; font-size: 12px; }
            QPushButton:hover { background: #334155; }
            QToolButton { color: #94a3b8; background: transparent; border: none; font-size: 13px; }
            QToolButton:checked { color: #38bdf8; }
        """)
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 6, 12, 8)
        root.setSpacing(4)

        # 上下文標籤
        self.ctx_row = QWidget()
        cr = QHBoxLayout(self.ctx_row)
        cr.setContentsMargins(4, 4, 4, 0)
        self.ctx_label = QLabel()
        self.ctx_label.setObjectName("ctx")
        self.ctx_clear = QToolButton()
        self.ctx_clear.setText("✕")
        self.ctx_clear.setToolTip("不要帶入這些內容")
        self.ctx_clear.clicked.connect(self.clear_context)
        cr.addWidget(self.ctx_label)
        cr.addWidget(self.ctx_clear)
        cr.addStretch(1)
        root.addWidget(self.ctx_row)
        self.ctx_row.hide()

        # 輸入列
        row = QHBoxLayout()
        spark = QLabel("✦")
        spark.setObjectName("spark")
        row.addWidget(spark)
        self.edit = QLineEdit()
        self.edit.setPlaceholderText("問 Syntra 任何事…（Enter 送出，Esc 關閉）")
        self.edit.returnPressed.connect(self._submit)
        row.addWidget(self.edit, 1)
        self.inline_btn = QToolButton()
        self.inline_btn.setText("⤵ 原地回覆")
        self.inline_btn.setCheckable(True)
        self.inline_btn.setChecked(True)
        self.inline_btn.setToolTip("開啟：回覆顯示在這裡，不打開主視窗；關閉：送到主視窗")
        row.addWidget(self.inline_btn)
        root.addLayout(row)

        # 原地回覆卡片
        self.reply_box = QWidget()
        rb = QVBoxLayout(self.reply_box)
        rb.setContentsMargins(2, 2, 2, 2)
        self.status = QLabel()
        self.status.setObjectName("status")
        rb.addWidget(self.status)
        self.reply_view = QTextBrowser()
        self.reply_view.setOpenExternalLinks(True)
        self.reply_view.setMinimumHeight(160)
        self.reply_view.setMaximumHeight(380)
        rb.addWidget(self.reply_view)
        btns = QHBoxLayout()
        self.btn_copy = QPushButton("📋 複製")
        self.btn_paste = QPushButton("↩ 貼回原視窗")
        self.btn_main = QPushButton("🗔 在主視窗繼續")
        self.btn_close = QPushButton("關閉")
        self.btn_copy.clicked.connect(self._copy_reply)
        self.btn_paste.clicked.connect(self._paste_back)
        self.btn_main.clicked.connect(self._open_main)
        self.btn_close.clicked.connect(self.hide)
        for b in (self.btn_copy, self.btn_paste, self.btn_main):
            btns.addWidget(b)
        btns.addStretch(1)
        btns.addWidget(self.btn_close)
        rb.addLayout(btns)
        root.addWidget(self.reply_box)
        self.reply_box.hide()

        self._context: Dict[str, Any] = {}
        self._reply_text = ""
        self._waiting = False
        self._pinned = False   # 等回覆時點到別處不收起來
        self._dots = 0
        self._spin = QTimer(self)
        self._spin.timeout.connect(self._tick)
        self.setFixedWidth(720)
        self.adjustSize()

    # ------------------------------------------------------------ 顯示
    def summon(self, context: Optional[Dict[str, Any]] = None):
        if context is not None:
            self.set_context(context)
        if not self._waiting:
            self.reply_box.hide()
            self._pinned = False
        self.adjustSize()
        scr = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        geo = scr.availableGeometry()
        self.move(geo.center().x() - self.width() // 2, geo.top() + geo.height() // 4)
        self.show()
        self.raise_()
        self.activateWindow()
        try:  # 熱鍵觸發時本行程剛收到輸入，Windows 允許我們把輸入框拉到前景
            import win32gui
            win32gui.SetForegroundWindow(int(self.winId()))
        except Exception:
            pass
        self.edit.setFocus()
        self.edit.selectAll()

    def set_context(self, context: Dict[str, Any]):
        from core.active_context import describe
        self._context = dict(context or {})
        if self._context.get("hwnd"):
            self.remember_source(self._context["hwnd"])
        desc =describe(self._context) if self._has_payload(self._context) else ""
        self.ctx_label.setText(desc)
        self.ctx_row.setVisible(bool(desc))
        if self._context.get("snip_size"):
            self.edit.setPlaceholderText("想問這塊畫面什麼？（例如：這個錯誤怎麼修、翻譯、整理成表格）")
        elif self._context.get("selected_files"):
            self.edit.setPlaceholderText("要對選取的檔案做什麼？（例如：合併成摘要、比較差異）")
        elif self._context.get("selected_text"):
            self.edit.setPlaceholderText("要對選取的文字做什麼？（例如：翻譯、解釋、改寫）")
        else:
            self.edit.setPlaceholderText("問 Syntra 任何事…（Enter 送出，Esc 關閉）")
        self.adjustSize()

    @staticmethod
    def _has_payload(ctx: Dict[str, Any]) -> bool:
        return any(ctx.get(k) for k in ("selected_text", "selected_files", "snip_size", "folder"))

    def clear_context(self):
        keep = {k: self._context[k] for k in ("hwnd", "title", "process") if k in self._context}
        self._context = keep
        self.ctx_row.hide()
        self.edit.setPlaceholderText("問 Syntra 任何事…（Enter 送出，Esc 關閉）")
        self.adjustSize()

    # ------------------------------------------------------------ 送出／回覆
    def _submit(self):
        text = self.edit.text().strip()
        if not text:
            return
        self.edit.clear()
        ctx = dict(self._context) if self._has_payload(self._context) else {
            k: self._context[k] for k in ("hwnd", "title", "process") if k in self._context}
        inline = self.inline_btn.isChecked()
        if inline:
            self.begin_waiting()
        else:
            self.hide()
        self.submitted_with_context.emit(text, ctx, inline)
        if self.receivers(self.submitted) and not self.receivers(self.submitted_with_context):
            self.submitted.emit(text)   # 舊的接法
        self.clear_context()

    def begin_waiting(self):
        self._waiting = True
        self._pinned = True
        self._reply_text = ""
        self.reply_view.setPlainText("")
        self.reply_box.show()
        for b in (self.btn_copy, self.btn_paste):
            b.setEnabled(False)
        self._dots = 0
        self._tick()
        self._spin.start(400)
        self.adjustSize()

    def _tick(self):
        self._dots = (self._dots + 1) % 4
        self.status.setText("Syntra 處理中" + "．" * self._dots)

    def show_progress(self, text: str):
        if self._waiting and text:
            self.status.setText(text[:120])

    def show_reply(self, reply: str, markdown_html: Optional[str] = None):
        self._waiting = False
        self._spin.stop()
        self._reply_text = reply or ""
        self.status.setText("✅ 完成" if reply else "（沒有回覆）")
        if markdown_html:
            self.reply_view.setHtml(markdown_html)
        else:
            try:
                self.reply_view.setMarkdown(self._reply_text)
            except Exception:
                self.reply_view.setPlainText(self._reply_text)
        for b in (self.btn_copy, self.btn_paste):
            b.setEnabled(bool(self._reply_text))
        self.btn_paste.setVisible(bool(self._source_hwnd()))
        self.reply_box.show()
        self.adjustSize()
        if not self.isVisible():
            self.show()

    def is_waiting(self) -> bool:
        return self._waiting

    def _source_hwnd(self) -> int:
        return int(getattr(self, "_last_source_hwnd", 0) or 0)

    def remember_source(self, hwnd: int):
        self._last_source_hwnd = int(hwnd or 0)

    def _copy_reply(self):
        QApplication.clipboard().setText(self._reply_text)
        self.status.setText("📋 已複製")

    def _paste_back(self):
        """把回覆放進剪貼簿，切回原本的視窗並貼上（使用者自己按的按鈕才會做）。"""
        hwnd = self._source_hwnd()
        if not hwnd or not self._reply_text:
            return
        QApplication.clipboard().setText(self._reply_text)
        self.hide()

        def _do():
            try:
                import ctypes
                import win32con
                import win32gui
                if not win32gui.IsWindow(hwnd):
                    return
                if win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                win32gui.SetForegroundWindow(hwnd)
                user32 = ctypes.windll.user32
                VK_CONTROL, VK_V, KEYUP = 0x11, 0x56, 0x0002
                user32.keybd_event(VK_CONTROL, 0, 0, 0)
                user32.keybd_event(VK_V, 0, 0, 0)
                user32.keybd_event(VK_V, 0, KEYUP, 0)
                user32.keybd_event(VK_CONTROL, 0, KEYUP, 0)
            except Exception:
                pass
        QTimer.singleShot(180, _do)

    def _open_main(self):
        self.hide()
        self.open_main_requested.emit()

    # ------------------------------------------------------------ 鍵盤／焦點
    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(e)

    def changeEvent(self, e):
        super().changeEvent(e)
        if (e.type() == e.ActivationChange and not self.isActiveWindow() and self.isVisible()
                and not self._pinned):
            self.hide()  # 點到別的視窗就收起來（等回覆或已顯示回覆時保留）

    def hideEvent(self, e):
        super().hideEvent(e)
        if not self._waiting:
            self._pinned = False
