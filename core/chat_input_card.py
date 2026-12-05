# -*- coding: utf-8 -*-
"""
Syntra 星樞 · 現代卡片式整合輸入框與指令補全組件 (ChatInputCard)
完全落實 OOP 與模組化架構，對齊 Antigravity / Cursor 頂級視覺與互動規範。
指令面板採用內嵌可收合式架構，杜絕懸浮視窗殘留桌面無法退出的問題。
"""
from pathlib import Path
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from PyQt5.QtCore import QEvent, QPoint, QRect, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QCursor, QFont, QIcon, QImage, QKeyEvent, QPainter, QPixmap, QTextCursor
from PyQt5.QtWidgets import (
    QAction,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.slash_commands import SlashCommandManager
from ui.model_selector_popup import DefaultModelMetadataResolver, ModelOptionEntry, ModelSelectorPopup


class PromptTextEdit(QTextEdit):
    """
    無框無縫多行輸入框：
    1. 支援 Enter 送出、Shift+Enter 換行。
    2. 嚴格限縮偵測開頭 '/' 字元，防止在一般文字或檔案路徑中誤觸發。
    3. 攔截 ↑ / ↓ / Enter / Tab / Esc 鍵盤事件以導航或退出指令面板。
    """
    sig_send_requested = pyqtSignal()
    sig_slash_query = pyqtSignal(str)
    sig_slash_dismiss = pyqtSignal()
    sig_arrow_up = pyqtSignal()
    sig_arrow_down = pyqtSignal()
    sig_autocomplete_commit = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptRichText(False)
        self.setPlaceholderText("Ask anything, @ to mention, / for actions... (輸入 / 查看快捷指令，@ 提及上下文)")
        self.setStyleSheet("""
            QTextEdit {
                border: none;
                background: transparent;
                color: #f1f5f9;
                font-size: 13.5px;
                font-family: 'Segoe UI', -apple-system, BlinkMacSystemFont, 'Microsoft JhengHei', sans-serif;
                line-height: 1.45;
                selection-background-color: #2563eb;
                selection-color: #ffffff;
                padding: 4px 2px;
            }
        """)
        self.setMinimumHeight(38)
        self.setMaximumHeight(140)
        self.textChanged.connect(self._on_text_changed)
        self._popup_active = False
        # 使用者拖曳分隔線後改用固定高度；None 代表依內容自動長高
        self._manual_height: Optional[int] = None

    def set_manual_height(self, height: Optional[int]):
        """手動模式（拖曳分隔線用）：不限高度，填滿外層分到的空間；傳 None 恢復依內容自動長高"""
        if height is None:
            self._manual_height = None
            self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            self.setMinimumHeight(38)
            self.setMaximumHeight(140)
            self._on_text_changed()
            return
        self._manual_height = max(0, int(height))
        # 不設最小/最大值、忽略內容建議高度 → 分隔線往上往下都能自由拉
        self.setMinimumHeight(0)
        self.setMaximumHeight(16777215)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)

    def set_popup_active(self, active: bool):
        self._popup_active = active

    def keyPressEvent(self, event: QKeyEvent):
        key = event.key()
        modifiers = event.modifiers()

        if self._popup_active:
            if key == Qt.Key_Down:
                self.sig_arrow_down.emit()
                return
            elif key == Qt.Key_Up:
                self.sig_arrow_up.emit()
                return
            elif key in (Qt.Key_Enter, Qt.Key_Return, Qt.Key_Tab):
                self.sig_autocomplete_commit.emit()
                return
            elif key == Qt.Key_Escape:
                self.sig_slash_dismiss.emit()
                return

        # 正常輸入狀態下 Enter 送出，Shift+Enter 換行
        if key in (Qt.Key_Enter, Qt.Key_Return):
            if modifiers & Qt.ShiftModifier:
                super().keyPressEvent(event)
            else:
                self.sig_send_requested.emit()
            return

        super().keyPressEvent(event)

    def _on_text_changed(self):
        # 動態調整高度（使用者手動拖曳過高度時不自動調整）
        if self._manual_height is None:
            doc_height = int(self.document().size().height()) + 14
            new_height = max(38, min(140, doc_height))
            self.setFixedHeight(new_height)

        raw = self.toPlainText()
        if not raw:
            self.sig_slash_dismiss.emit()
            return

        # 嚴格規則：僅當整個輸入框以 '/' 開頭，且正在輸入指令本身（尚未輸入空格）時才觸發指令提示
        # 絕不在路徑 (C:/...)、網址 (https://...) 或內文斜線中誤觸發
        s = raw.lstrip()
        m = re.match(r"^/([a-zA-Z0-9_-]*)$", s)
        if m:
            query = m.group(1)
            self.sig_slash_query.emit(query)
        else:
            self.sig_slash_dismiss.emit()

    def replace_slash_command(self, cmd_text: str):
        """將輸入框開頭的指令替換為選定的指令並附帶空格"""
        self.setText(f"{cmd_text} ")
        new_cursor = self.textCursor()
        new_cursor.movePosition(QTextCursor.End)
        self.setTextCursor(new_cursor)


class AttachmentThumbnailChip(QFrame):
    """
    縮圖附件卡片 (對齊圖五左上角)
    支援圖片縮圖、檔案圖示、名稱與一鍵移除按鈕 '✕'
    """
    sig_remove = pyqtSignal(str)

    def __init__(self, item_id: str, label: str, icon_str: str = "📄", pixmap: Optional[QPixmap] = None, parent=None):
        super().__init__(parent)
        self.item_id = item_id
        self.setStyleSheet("""
            QFrame {
                background: rgba(30, 41, 59, 0.85);
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 8px;
                padding: 2px 6px;
            }
        """)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(6)

        if pixmap and not pixmap.isNull():
            lbl_thumb = QLabel()
            lbl_thumb.setFixedSize(28, 28)
            lbl_thumb.setScaledContents(True)
            lbl_thumb.setPixmap(pixmap.scaled(28, 28, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            lbl_thumb.setStyleSheet("border-radius: 4px; border: 1px solid rgba(255,255,255,0.1);")
            layout.addWidget(lbl_thumb)
        else:
            lbl_icon = QLabel(icon_str)
            lbl_icon.setStyleSheet("font-size: 14px;")
            layout.addWidget(lbl_icon)

        short_label = label if len(label) <= 18 else label[:15] + "..."
        lbl_text = QLabel(short_label)
        lbl_text.setToolTip(label)
        lbl_text.setStyleSheet("color: #cbd5e1; font-size: 11.5px; font-weight: 500;")
        layout.addWidget(lbl_text)

        btn_close = QPushButton("✕")
        btn_close.setFixedSize(16, 16)
        btn_close.setCursor(Qt.PointingHandCursor)
        btn_close.setStyleSheet("""
            QPushButton {
                background: transparent;
                color: #94a3b8;
                border: none;
                font-size: 11px;
                font-weight: bold;
                border-radius: 8px;
            }
            QPushButton:hover {
                background: #ef4444;
                color: #ffffff;
            }
        """)
        btn_close.clicked.connect(lambda: self.sig_remove.emit(self.item_id))
        layout.addWidget(btn_close)


class _ElidedQueueLabel(QLabel):
    """單行自動省略號文字標籤（滑鼠懸停顯示完整排隊訊息，避免長句撐爆視窗寬度）。"""

    def __init__(self, full_text: str = "", steer_now: bool = False, parent=None):
        super().__init__(parent)
        self._full_text = full_text or ""
        self._steer_now = steer_now
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self.setMinimumWidth(80)
        self.setToolTip(self._full_text)
        self._update_elided()

    def set_payload(self, full_text: str, steer_now: bool = False):
        self._full_text = full_text or ""
        self._steer_now = steer_now
        self.setToolTip(self._full_text)
        self._update_elided()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_elided()

    def _update_elided(self):
        one_line = " ↵ ".join(ln.strip() for ln in self._full_text.splitlines() if ln.strip())
        prefix = "⚡ 優先併入 · " if self._steer_now else ""
        avail = max(60, self.width() - 8)
        elided = self.fontMetrics().elidedText(prefix + one_line, Qt.ElideRight, avail)
        super().setText(elided)
        if self._steer_now:
            self.setStyleSheet("color: #7dd3fc; font-size: 13px; font-weight: 500; background: transparent; border: none;")
        else:
            self.setStyleSheet("color: #e5e7eb; font-size: 13px; background: transparent; border: none;")


class QueuedMessageRow(QFrame):
    """單筆待辦佇列列：左側顯示排隊訊息內容，右側提供『→ 立即送出／優先併入』、『✏️ 編輯』、『🗑️ 刪除』三顆互動按鈕。"""
    sig_send_now = pyqtSignal(int)
    sig_edit = pyqtSignal(int)
    sig_delete = pyqtSignal(int)

    def __init__(self, index: int, text: str, steer_now: bool = False, parent=None):
        super().__init__(parent)
        self.index = index
        self.raw_text = text
        self.steer_now = steer_now
        self.setObjectName("queuedMessageRow")
        self.setStyleSheet("""
            QFrame#queuedMessageRow {
                background: transparent;
                border: none;
                border-radius: 6px;
            }
            QFrame#queuedMessageRow:hover {
                background: rgba(255, 255, 255, 0.045);
            }
        """)
        row = QHBoxLayout(self)
        row.setContentsMargins(6, 4, 4, 4)
        row.setSpacing(6)

        self.lbl_text = _ElidedQueueLabel(text, steer_now=steer_now, parent=self)
        row.addWidget(self.lbl_text, 1)

        btn_style = """
            QPushButton {
                background: transparent;
                border: none;
                border-radius: 5px;
                padding: 0px;
            }
            QPushButton:hover {
                background: rgba(255, 255, 255, 0.10);
            }
            QPushButton:pressed {
                background: rgba(56, 189, 248, 0.20);
            }
        """

        self.btn_send_now = QPushButton("")
        self.btn_send_now.setFixedSize(24, 24)
        self.btn_send_now.setIconSize(QSize(15, 15))
        self.btn_send_now.setCursor(Qt.PointingHandCursor)
        self.btn_send_now.setIcon(self._make_action_icon("arrow", "#38bdf8" if steer_now else "#9ca3af"))
        self.btn_send_now.setToolTip("立即插隊送出（若代理正在執行，將於下一階段優先一併處理；若已閒置則立即送出）")
        self.btn_send_now.setStyleSheet(btn_style)
        self.btn_send_now.clicked.connect(lambda: self.sig_send_now.emit(self.index))
        row.addWidget(self.btn_send_now)

        self.btn_edit = QPushButton("")
        self.btn_edit.setFixedSize(24, 24)
        self.btn_edit.setIconSize(QSize(15, 15))
        self.btn_edit.setCursor(Qt.PointingHandCursor)
        self.btn_edit.setIcon(self._make_action_icon("pencil", "#9ca3af"))
        self.btn_edit.setToolTip("編輯此排隊訊息（撤回至下方輸入框修改）")
        self.btn_edit.setStyleSheet(btn_style)
        self.btn_edit.clicked.connect(lambda: self.sig_edit.emit(self.index))
        row.addWidget(self.btn_edit)

        self.btn_delete = QPushButton("")
        self.btn_delete.setFixedSize(24, 24)
        self.btn_delete.setIconSize(QSize(15, 15))
        self.btn_delete.setCursor(Qt.PointingHandCursor)
        self.btn_delete.setIcon(self._make_action_icon("trash", "#9ca3af"))
        self.btn_delete.setToolTip("刪除此排隊訊息")
        self.btn_delete.setStyleSheet(
            btn_style
            + "QPushButton:hover { background: rgba(239, 68, 68, 0.20); }"
        )
        self.btn_delete.clicked.connect(lambda: self.sig_delete.emit(self.index))
        row.addWidget(self.btn_delete)

    @staticmethod
    def _make_action_icon(kind: str, hex_color: str = "#9ca3af") -> QIcon:
        from PyQt5.QtGui import QPen, QPolygonF
        from PyQt5.QtCore import QPointF

        pm = QPixmap(24, 24)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        pen = QPen(QColor(hex_color), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        p.setPen(pen)

        if kind == "arrow":
            p.drawLine(5, 12, 18, 12)
            p.drawLine(13, 7, 18, 12)
            p.drawLine(13, 17, 18, 12)
        elif kind == "pencil":
            poly = QPolygonF([
                QPointF(15.5, 5.0),
                QPointF(19.0, 8.5),
                QPointF(9.5, 18.0),
                QPointF(5.5, 18.5),
                QPointF(6.0, 14.5),
            ])
            p.drawPolygon(poly)
            p.drawLine(13, 7, 17, 11)
        elif kind == "trash":
            p.drawLine(5, 7, 19, 7)
            p.drawLine(9, 7, 10, 5)
            p.drawLine(10, 5, 14, 5)
            p.drawLine(14, 5, 15, 7)
            p.drawRoundedRect(7, 7, 10, 12, 1.5, 1.5)
            p.drawLine(10, 10, 10, 16)
            p.drawLine(14, 10, 14, 16)
        elif kind == "chevron_down":
            p.drawLine(6, 9, 12, 15)
            p.drawLine(12, 15, 18, 9)
        elif kind == "chevron_right":
            p.drawLine(9, 6, 15, 12)
            p.drawLine(15, 12, 9, 18)

        p.end()
        return QIcon(pm)


class QueuedMessagesCard(QFrame):
    """
    待辦輸入佇列面板（對齊 Queued Messages 視覺與互動設計）：
    - 頂部顯示 `Queued Messages [N]  代理完成後自動送出（階段間可合併處理）` 與展開／收合按鈕 `⌄`
    - 下方逐列顯示排隊中的提示詞，每列支援 `→`（立即插隊／優先併入）、`✏️`（退回編輯）、`🗑️`（刪除）
    - 佇列為空時自動隱藏，有排隊項目時自動浮現於輸入框正上方
    """
    sig_send_now = pyqtSignal(int)
    sig_edit_item = pyqtSignal(int)
    sig_delete_item = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("queuedMessagesCard")
        self._expanded = True
        self._items: List[Dict[str, Any]] = []
        self._rows: List[QueuedMessageRow] = []

        self.setStyleSheet("""
            QFrame#queuedMessagesCard {
                background: #181a20;
                border: 1px solid rgba(255, 255, 255, 0.10);
                border-radius: 12px;
            }
        """)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 7, 10, 7)
        root.setSpacing(4)

        # 標題列
        self.header_widget = QWidget(self)
        self.header_widget.setCursor(Qt.PointingHandCursor)
        self.header_widget.installEventFilter(self)
        hdr = QHBoxLayout(self.header_widget)
        hdr.setContentsMargins(2, 0, 2, 0)
        hdr.setSpacing(8)

        self.lbl_title = QLabel("Queued Messages")
        self.lbl_title.setStyleSheet("color: #9ca3af; font-size: 12px; font-weight: 600; background: transparent; border: none;")
        hdr.addWidget(self.lbl_title)

        self.lbl_count = QLabel("0")
        self.lbl_count.setAlignment(Qt.AlignCenter)
        self.lbl_count.setMinimumWidth(20)
        self.lbl_count.setFixedHeight(18)
        self.lbl_count.setStyleSheet("""
            QLabel {
                background: rgba(255, 255, 255, 0.12);
                color: #f3f4f6;
                border-radius: 9px;
                padding: 0px 6px;
                font-size: 11px;
                font-weight: 700;
            }
        """)
        hdr.addWidget(self.lbl_count)

        self.lbl_subtitle = QLabel("Sends after agent finishes working · 完成後自動送出（點 → 優先併入）")
        self.lbl_subtitle.setStyleSheet("color: #6b7280; font-size: 11.5px; background: transparent; border: none;")
        hdr.addWidget(self.lbl_subtitle, 1)

        self.btn_toggle = QPushButton("")
        self.btn_toggle.setFixedSize(22, 22)
        self.btn_toggle.setIconSize(QSize(14, 14))
        self.btn_toggle.setCursor(Qt.PointingHandCursor)
        self.btn_toggle.setToolTip("展開／收合排隊訊息清單")
        self.btn_toggle.setStyleSheet("""
            QPushButton {
                background: transparent;
                border: none;
                border-radius: 4px;
            }
            QPushButton:hover {
                background: rgba(255, 255, 255, 0.08);
            }
        """)
        self.btn_toggle.clicked.connect(self.toggle_expanded)
        hdr.addWidget(self.btn_toggle)
        root.addWidget(self.header_widget)

        # 佇列項目捲動區
        self.scroll_items = QScrollArea(self)
        self.scroll_items.setWidgetResizable(True)
        self.scroll_items.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_items.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll_items.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        self.items_host = QWidget()
        self.items_host.setStyleSheet("background: transparent;")
        self.items_layout = QVBoxLayout(self.items_host)
        self.items_layout.setContentsMargins(0, 2, 0, 0)
        self.items_layout.setSpacing(2)
        self.scroll_items.setWidget(self.items_host)
        root.addWidget(self.scroll_items)

        self._refresh_chevron()
        self.hide()

    def eventFilter(self, obj, event):
        if obj is self.header_widget and event.type() == QEvent.MouseButtonRelease:
            if event.button() == Qt.LeftButton:
                self.toggle_expanded()
                return True
        return super().eventFilter(obj, event)

    def _refresh_chevron(self):
        icon_name = "chevron_down" if self._expanded else "chevron_right"
        self.btn_toggle.setIcon(QueuedMessageRow._make_action_icon(icon_name, "#9ca3af"))

    def toggle_expanded(self):
        self._expanded = not self._expanded
        self._refresh_chevron()
        self.scroll_items.setVisible(self._expanded and bool(self._items))
        self.updateGeometry()

    def count(self) -> int:
        return len(self._items)

    def set_items(self, items: List[Any]):
        """更新佇列顯示清單；items 可為 List[str] 或 List[{'text': str, 'steer_now': bool}]。"""
        normalized: List[Dict[str, Any]] = []
        for it in items or []:
            if isinstance(it, dict):
                txt = str(it.get("text") or "").strip()
                if txt:
                    normalized.append({"text": txt, "steer_now": bool(it.get("steer_now", False))})
            else:
                txt = str(it or "").strip()
                if txt:
                    normalized.append({"text": txt, "steer_now": False})

        self._items = normalized
        for r in self._rows:
            self.items_layout.removeWidget(r)
            r.deleteLater()
        self._rows.clear()

        if not normalized:
            self.lbl_count.setText("0")
            self.hide()
            return

        self.lbl_count.setText(str(len(normalized)))
        for idx, entry in enumerate(normalized):
            row = QueuedMessageRow(idx, entry["text"], steer_now=entry["steer_now"], parent=self.items_host)
            row.sig_send_now.connect(self.sig_send_now.emit)
            row.sig_edit.connect(self.sig_edit_item.emit)
            row.sig_delete.connect(self.sig_delete_item.emit)
            self.items_layout.addWidget(row)
            self._rows.append(row)

        row_h = 34
        target_h = min(156, max(34, len(normalized) * row_h + 4))
        self.scroll_items.setFixedHeight(target_h)
        self.scroll_items.setVisible(self._expanded)
        self.show()


class ChatInputCard(QFrame):
    """
    現代整合卡片式輸入容器 (對齊圖五設計)：
    - 頂部：縮圖與檔案預覽列 (可水平捲動、個別 '✕' 移除)
    - 中間：指令建議收合卡片 (嚴格觸發、即時過濾、內建 ✕ 關閉按鈕與 Esc 退出)
    - 下方：平滑多行文字輸入區 (無邊框、自適應行高)
    - 底部工具列：
        - 左側：[+] 上下文按鈕 (圖二選單)、[⚡ 指令] 快捷按鈕、模型切換器 (圖三選單)
        - 右側：執行/審批模式切換器 (圖四選單)、📸 快捷截圖、圓形藍色發送鍵 (➔)
    """
    sig_send_prompt = pyqtSignal(str)
    sig_stop_turn = pyqtSignal()
    sig_request_files = pyqtSignal()
    sig_request_folder = pyqtSignal()
    sig_request_snap = pyqtSignal()
    sig_request_browser = pyqtSignal()
    sig_request_mentions = pyqtSignal()
    sig_model_changed = pyqtSignal(str)
    sig_mode_changed = pyqtSignal(str)
    sig_open_api_manager = pyqtSignal()
    sig_chip_removed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("chatInputCard")
        self.setStyleSheet("""
            QFrame#chatInputCard {
                background: #141722;
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 14px;
            }
        """)

        self.card_layout = QVBoxLayout(self)
        self.card_layout.setContentsMargins(12, 8, 12, 8)
        self.card_layout.setSpacing(6)

        # 1. 頂部縮圖預覽列 (水平捲動)
        self.scroll_thumbs = QScrollArea()
        self.scroll_thumbs.setWidgetResizable(True)
        self.scroll_thumbs.setFixedHeight(38)
        self.scroll_thumbs.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll_thumbs.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_thumbs.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        self.widget_thumbs = QWidget()
        self.layout_thumbs = QHBoxLayout(self.widget_thumbs)
        self.layout_thumbs.setContentsMargins(0, 0, 0, 0)
        self.layout_thumbs.setSpacing(6)
        self.layout_thumbs.addStretch()
        self.scroll_thumbs.setWidget(self.widget_thumbs)
        self.scroll_thumbs.hide()
        self.card_layout.addWidget(self.scroll_thumbs)

        # 2. 內嵌式指令建議面板 (不使用獨立懸浮 OS 視窗，永遠安全收合，附帶明確 ✕ 關閉按鈕)
        self.slash_container = QFrame()
        self.slash_container.setStyleSheet("""
            QFrame {
                background: #0f172a;
                border: 1px solid #334155;
                border-radius: 10px;
            }
        """)
        self.slash_container.setMaximumHeight(190)
        slash_vbox = QVBoxLayout(self.slash_container)
        slash_vbox.setContentsMargins(8, 6, 8, 6)
        slash_vbox.setSpacing(4)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(4, 2, 4, 2)
        lbl_h = QLabel("⚡ 快捷指令庫 (輸入字母即時比對，↑↓ 選擇，Enter 帶入)")
        lbl_h.setStyleSheet("color: #64748b; font-size: 11px; font-weight: 600;")
        header_row.addWidget(lbl_h)
        header_row.addStretch()

        btn_close_slash = QPushButton("✕ 關閉 (Esc)")
        btn_close_slash.setFixedSize(76, 20)
        btn_close_slash.setCursor(Qt.PointingHandCursor)
        btn_close_slash.setStyleSheet("""
            QPushButton {
                background: rgba(255, 255, 255, 0.05);
                color: #94a3b8;
                border: none;
                border-radius: 4px;
                font-size: 10.5px;
                font-weight: 500;
            }
            QPushButton:hover {
                background: #ef4444;
                color: #ffffff;
            }
        """)
        btn_close_slash.clicked.connect(self.hide_slash_panel)
        header_row.addWidget(btn_close_slash)
        slash_vbox.addLayout(header_row)

        self.slash_list = QListWidget()
        self.slash_list.setStyleSheet("""
            QListWidget {
                border: none;
                background: transparent;
                outline: none;
            }
            QListWidget::item {
                background: transparent;
                border-radius: 6px;
                padding: 4px 8px;
                color: #e2e8f0;
            }
            QListWidget::item:hover {
                background: rgba(56, 189, 248, 0.12);
            }
            QListWidget::item:selected {
                background: #0284c7;
                color: #ffffff;
            }
        """)
        self.slash_list.itemClicked.connect(self._on_list_item_clicked)
        slash_vbox.addWidget(self.slash_list)
        self.slash_container.hide()
        self.card_layout.addWidget(self.slash_container)

        # 3. 中間多行文字輸入框
        self.text_edit = PromptTextEdit()
        self.text_edit.sig_send_requested.connect(self._on_send_clicked)
        self.text_edit.sig_slash_query.connect(self._filter_and_show_slash)
        self.text_edit.sig_slash_dismiss.connect(self.hide_slash_panel)
        self.text_edit.sig_arrow_down.connect(self._select_next_slash)
        self.text_edit.sig_arrow_up.connect(self._select_prev_slash)
        self.text_edit.sig_autocomplete_commit.connect(self._commit_current_slash)
        self.card_layout.addWidget(self.text_edit, 1)

        # 4. 底部整合按鈕列
        bottom_row = QHBoxLayout()
        bottom_row.setContentsMargins(0, 2, 0, 0)
        bottom_row.setSpacing(8)

        # 左側工具：[+] 上下文按鈕 (圖二)
        self.btn_context = QPushButton("+")
        self.btn_context.setFixedSize(26, 26)
        self.btn_context.setCursor(Qt.PointingHandCursor)
        self.btn_context.setToolTip("新增上下文：附加檔案、資料夾、提及或瀏覽器 (圖二)")
        self.btn_context.setStyleSheet("""
            QPushButton {
                background: rgba(255, 255, 255, 0.08);
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 6px;
                color: #cbd5e1;
                font-size: 16px;
                font-weight: bold;
            }
            QPushButton:hover {
                background: rgba(56, 189, 248, 0.2);
                border-color: #38bdf8;
                color: #ffffff;
            }
        """)
        self.btn_context.clicked.connect(self._show_add_context_menu)
        bottom_row.addWidget(self.btn_context)

        # 左側快捷：[⚡ 指令] 捷徑按鈕 (方便直接瀏覽或開關指令清單)
        self.btn_slash_quick = QPushButton("⚡ 指令")
        self.btn_slash_quick.setFixedHeight(26)
        self.btn_slash_quick.setCursor(Qt.PointingHandCursor)
        self.btn_slash_quick.setToolTip("查看或切換常用快捷指令庫")
        self.btn_slash_quick.setStyleSheet("""
            QPushButton {
                background: rgba(255, 255, 255, 0.05);
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 6px;
                color: #94a3b8;
                font-size: 11.5px;
                padding: 0 8px;
            }
            QPushButton:hover {
                background: rgba(56, 189, 248, 0.15);
                color: #38bdf8;
                border-color: #38bdf8;
            }
        """)
        self.btn_slash_quick.clicked.connect(self._toggle_slash_panel_manual)
        bottom_row.addWidget(self.btn_slash_quick)

        # 左側工具：模型選取器 (圖三)
        self.btn_model = QPushButton("🤖 智慧自動路由 ▾")
        self.btn_model.setFixedHeight(26)
        self.btn_model.setCursor(Qt.PointingHandCursor)
        self.btn_model.setToolTip("切換目前使用的 AI 模型 (圖三)")
        self.btn_model.setStyleSheet("""
            QPushButton {
                background: transparent;
                border: none;
                color: #cbd5e1;
                font-size: 12.5px;
                font-weight: 500;
                padding: 0 4px;
            }
            QPushButton:hover {
                color: #38bdf8;
            }
        """)
        self.btn_model.clicked.connect(self._show_model_menu)
        bottom_row.addWidget(self.btn_model)

        bottom_row.addStretch(1)

        # 右側工具：執行/審批模式切換 (圖四)
        self.btn_mode = QPushButton("🛡️ Turbo ▾")
        self.btn_mode.setFixedHeight(26)
        self.btn_mode.setCursor(Qt.PointingHandCursor)
        self.btn_mode.setToolTip("設定指令審批與執行防護層級 (圖四)")
        self.btn_mode.setStyleSheet("""
            QPushButton {
                background: transparent;
                border: none;
                color: #94a3b8;
                font-size: 12px;
                font-weight: 500;
                padding: 0 4px;
            }
            QPushButton:hover {
                color: #38bdf8;
            }
        """)
        self.btn_mode.clicked.connect(self._show_mode_menu)
        bottom_row.addWidget(self.btn_mode)

        # 右側快捷：📸 截圖按鈕
        self.btn_snap_quick = QPushButton("📸")
        self.btn_snap_quick.setFixedSize(26, 26)
        self.btn_snap_quick.setCursor(Qt.PointingHandCursor)
        self.btn_snap_quick.setToolTip("即時擷取右側視窗畫面附加到此對話")
        self.btn_snap_quick.setStyleSheet("""
            QPushButton {
                background: transparent;
                border: none;
                font-size: 14px;
            }
            QPushButton:hover {
                background: rgba(255, 255, 255, 0.08);
                border-radius: 6px;
            }
        """)
        self.btn_snap_quick.clicked.connect(self.sig_request_snap.emit)
        bottom_row.addWidget(self.btn_snap_quick)

        # 右側核心：執行中獨立停止鈕 (■) + 圓形藍色送出／入列鍵 (↑)
        self._is_running = False
        self.btn_stop_turn = QPushButton("")
        self.btn_stop_turn.setFixedSize(30, 30)
        self.btn_stop_turn.setCursor(Qt.PointingHandCursor)
        self.btn_stop_turn.setIconSize(QSize(18, 18))
        self.btn_stop_turn.setIcon(self._make_send_or_stop_icon(True))
        self.btn_stop_turn.setToolTip("停止這一輪（保留輸入框草稿與其他代理分頁）")
        self.btn_stop_turn.setStyleSheet(
            "QPushButton { background: #334155; border: 1px solid #475569; border-radius: 15px; padding: 0px; }"
            "QPushButton:hover { background: #475569; }"
            "QPushButton:pressed { background: #1e293b; }"
        )
        self.btn_stop_turn.clicked.connect(self.sig_stop_turn.emit)
        self.btn_stop_turn.hide()
        bottom_row.addWidget(self.btn_stop_turn)

        self.btn_send = QPushButton("")
        self.btn_send.setFixedSize(30, 30)
        self.btn_send.setCursor(Qt.PointingHandCursor)
        self.btn_send.setIconSize(QSize(18, 18))
        self.btn_send.clicked.connect(self._on_send_clicked)
        bottom_row.addWidget(self.btn_send)
        self.text_edit.textChanged.connect(self._sync_running_send_visibility)
        self.set_running(False)

        self.card_layout.addLayout(bottom_row)

        # 狀態資料
        self._attached_chips: Dict[str, AttachmentThumbnailChip] = {}
        self._current_model_id = "auto_router"
        self._available_models: List[Dict[str, Any]] = []
        self._model_resolver = DefaultModelMetadataResolver()
        self._model_popup: Optional[ModelSelectorPopup] = None
        self._current_mode = "turbo"
        self._all_commands = SlashCommandManager.get_command_list()
        self._sync_model_button_display()

    # ================= 指令內嵌面板控制 =================

    def hide_slash_panel(self):
        """徹底隱藏並重置指令補全面板"""
        self.slash_container.hide()
        self.text_edit.set_popup_active(False)

    def _toggle_slash_panel_manual(self):
        if self.slash_container.isVisible():
            self.hide_slash_panel()
        else:
            self._filter_and_show_slash("")

    def _filter_and_show_slash(self, query: str):
        q = query.lower().strip()
        matched = []

        for item in self._all_commands:
            cmd = item.get("cmd", "")
            title = item.get("title", "")
            desc = item.get("desc", "")
            badge = item.get("badge", "")

            if not q or cmd.lower().startswith("/" + q) or cmd.lower().startswith(q):
                matched.append((0, item))
            elif q in title.lower() or q in desc.lower() or q in badge.lower():
                matched.append((1, item))

        matched.sort(key=lambda x: x[0])

        self.slash_list.clear()
        if not matched:
            self.hide_slash_panel()
            return

        for _, item in matched:
            cmd_str = item.get("cmd")
            title_str = item.get("title")
            desc_str = item.get("desc")

            list_item = QListWidgetItem(self.slash_list)
            list_item.setSizeHint(QSize(400, 36))
            list_item.setData(Qt.UserRole, cmd_str)

            container = QWidget()
            c_layout = QVBoxLayout(container)
            c_layout.setContentsMargins(4, 1, 4, 1)
            c_layout.setSpacing(1)

            top_row = QLabel(f"<b><span style='color: #38bdf8;'>{cmd_str}</span></b> &nbsp; <span style='color: #cbd5e1; font-size: 11px;'>{title_str}</span>")
            sub_row = QLabel(desc_str)
            sub_row.setStyleSheet("color: #94a3b8; font-size: 10px;")

            c_layout.addWidget(top_row)
            c_layout.addWidget(sub_row)
            self.slash_list.setItemWidget(list_item, container)

        self.slash_list.setCurrentRow(0)
        self.slash_container.show()
        self.text_edit.set_popup_active(True)

    def _select_next_slash(self):
        cur = self.slash_list.currentRow()
        count = self.slash_list.count()
        if count > 0:
            self.slash_list.setCurrentRow((cur + 1) % count)

    def _select_prev_slash(self):
        cur = self.slash_list.currentRow()
        count = self.slash_list.count()
        if count > 0:
            self.slash_list.setCurrentRow((cur - 1 + count) % count)

    def _commit_current_slash(self):
        item = self.slash_list.currentItem()
        if item:
            cmd = item.data(Qt.UserRole)
            if cmd:
                self.text_edit.replace_slash_command(cmd)
        self.hide_slash_panel()
        self.text_edit.setFocus()

    def _on_list_item_clicked(self, item):
        cmd = item.data(Qt.UserRole)
        if cmd:
            self.text_edit.replace_slash_command(cmd)
        self.hide_slash_panel()
        self.text_edit.setFocus()

    # ================= 縮圖預覽列管理 =================

    def add_thumbnail_chip(self, item_id: str, label: str, icon_str: str = "📄", pixmap: Optional[QPixmap] = None):
        """新增一個縮圖晶片至頂部列"""
        if item_id in self._attached_chips:
            return

        chip = AttachmentThumbnailChip(item_id, label, icon_str, pixmap, self.widget_thumbs)
        chip.sig_remove.connect(self.remove_thumbnail_chip)

        self._attached_chips[item_id] = chip
        self.layout_thumbs.insertWidget(self.layout_thumbs.count() - 1, chip)
        self.scroll_thumbs.show()

    def remove_thumbnail_chip(self, item_id: str):
        """移除單一縮圖晶片並向外通知宿主釋放資源"""
        if item_id in self._attached_chips:
            chip = self._attached_chips.pop(item_id)
            self.layout_thumbs.removeWidget(chip)
            chip.deleteLater()
            self.sig_chip_removed.emit(item_id)

        if not self._attached_chips:
            self.scroll_thumbs.hide()

    def clear_all_chips(self):
        """清空所有縮圖晶片"""
        for chip in list(self._attached_chips.values()):
            self.layout_thumbs.removeWidget(chip)
            chip.deleteLater()
        self._attached_chips.clear()
        self.scroll_thumbs.hide()

    # ================= 選單觸發邏輯 =================

    def _show_add_context_menu(self):
        """彈出「Add Context」選單 (圖二)"""
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background: #181d28;
                border: 1px solid #334155;
                border-radius: 8px;
                padding: 4px;
                color: #e2e8f0;
            }
            QMenu::item {
                padding: 6px 18px;
                border-radius: 4px;
                font-size: 13px;
            }
            QMenu::item:selected {
                background: #0284c7;
                color: #ffffff;
            }
            QMenu::separator {
                height: 1px;
                background: #334155;
                margin: 4px 8px;
            }
        """)

        act_title = QAction("Add Context", menu)
        act_title.setEnabled(False)
        menu.addAction(act_title)
        menu.addSeparator()

        act_files = QAction("📎 Files (附加多個檔案)", menu)
        act_files.triggered.connect(self.sig_request_files.emit)
        menu.addAction(act_files)

        act_folder = QAction("📁 Folder (指定工作資料夾)", menu)
        act_folder.triggered.connect(self.sig_request_folder.emit)
        menu.addAction(act_folder)

        act_mentions = QAction("@ Mentions (提及監控視窗或檔案)", menu)
        act_mentions.triggered.connect(self.sig_request_mentions.emit)
        menu.addAction(act_mentions)

        act_actions = QAction("↗️ Actions (即時螢幕截圖)", menu)
        act_actions.triggered.connect(self.sig_request_snap.emit)
        menu.addAction(act_actions)

        act_browser = QAction("🌐 Browser (深度網頁瀏覽與分析)", menu)
        act_browser.triggered.connect(self.sig_request_browser.emit)
        menu.addAction(act_browser)

        pos = self.btn_context.mapToGlobal(QPoint(0, -menu.sizeHint().height() - 4))
        menu.exec_(pos)

    def set_available_models(self, catalog: List[Dict[str, Any]], current_selected: str):
        """接收 ApiManager 解析出的可用模型清單並同步更新按鈕標籤與懸停提示"""
        self._available_models = list(catalog or [])
        self._current_model_id = current_selected or "auto_router"
        self._sync_model_button_display()

    def _resolve_active_model_entry(self) -> Optional[ModelOptionEntry]:
        entries = self._model_resolver.resolve_catalog(self._available_models, include_auto_router=True)
        for entry in entries:
            if entry.full_id == self._current_model_id or entry.model_id == self._current_model_id:
                return entry
        return entries[0] if entries else None

    def _sync_model_button_display(self) -> None:
        entry = self._resolve_active_model_entry()
        self.btn_model.setText(
            DefaultModelMetadataResolver.format_compact_button_label(entry, self._current_model_id)
        )
        if entry is not None:
            self.btn_model.setToolTip(
                f"{entry.hint_title}\n{entry.hint_body}\n（點擊開啟尺寸受限選單與模糊搜尋）"
            )
        else:
            self.btn_model.setToolTip("切換目前使用的 AI 模型（支援模糊搜尋與能力提示）")

    def _ensure_model_popup(self) -> ModelSelectorPopup:
        if self._model_popup is None:
            self._model_popup = ModelSelectorPopup(
                self,
                resolver=self._model_resolver,
                title_text="Model · 模型選擇與智慧路由",
                show_api_settings_button=True,
            )
            self._model_popup.sig_model_selected.connect(self._select_model)
            self._model_popup.sig_open_api_manager.connect(self.sig_open_api_manager.emit)
        return self._model_popup

    def _show_model_menu(self):
        """彈出尺寸受限、內建模糊搜尋與能力提示之單欄「Model」選單"""
        if self._model_popup is not None and self._model_popup.isVisible():
            self._model_popup.close()
            return
        popup = self._ensure_model_popup()
        popup.set_catalog(
            self._available_models,
            self._current_model_id,
            include_auto_router=True,
        )
        popup.popup_anchored_to(self.btn_model)

    def _select_model(self, model_id: str, display_name: str = ""):
        self._current_model_id = model_id or "auto_router"
        self._sync_model_button_display()
        self.sig_model_changed.emit(self._current_model_id)

    def _show_mode_menu(self):
        """彈出執行/審批模式選單 (圖四)"""
        menu = QMenu(self)
        menu.setStyleSheet("""
            QMenu {
                background: #181d28;
                border: 1px solid #334155;
                border-radius: 8px;
                padding: 4px;
                color: #e2e8f0;
            }
            QMenu::item {
                padding: 6px 18px;
                border-radius: 4px;
                font-size: 13px;
            }
            QMenu::item:selected {
                background: #0284c7;
                color: #ffffff;
            }
            QMenu::separator {
                height: 1px;
                background: #334155;
                margin: 4px 8px;
            }
        """)

        modes = [
            ("request_review", "🛡️ Request Review", "Every command requires approval. (每次指令皆需手動審查)"),
            ("default", "🛡️ Default", "Ask before sensitive operations. (標準防護，攔截敏感操作)"),
            ("auto", "🛡️ Auto (Preview)", "Automatically decide if commands run. (智慧評估安全判定)"),
            ("turbo", "🛡️ Turbo", "Run all commands without restrictions. (極速無阻自動推進)"),
        ]

        for m_key, m_title, m_desc in modes:
            is_sel = (self._current_mode == m_key)
            check_str = "✓ " if is_sel else "    "
            act = QAction(f"{check_str}{m_title}\n    {m_desc}", menu)
            act.triggered.connect(lambda checked, k=m_key, t=m_title: self._select_mode(k, t))
            menu.addAction(act)

        pos = self.btn_mode.mapToGlobal(QPoint(0, -menu.sizeHint().height() - 4))
        menu.exec_(pos)

    def set_execution_mode(self, mode_key: str):
        """外部設定執行模式並同步更新按鈕文字"""
        mode_titles = {
            "request_review": "Request Review",
            "default": "Default",
            "auto": "Auto",
            "turbo": "Turbo",
        }
        self._current_mode = mode_key
        t = mode_titles.get(mode_key, "Default")
        self.btn_mode.setText(f"🛡️ {t} ▾")

    def _select_mode(self, mode_key: str, mode_title: str):
        self._current_mode = mode_key
        short_title = mode_title.split()[1] if len(mode_title.split()) > 1 else mode_title
        self.btn_mode.setText(f"🛡️ {short_title} ▾")
        self.sig_mode_changed.emit(mode_key)

    @staticmethod
    def _make_send_or_stop_icon(running: bool) -> QIcon:
        pm = QPixmap(32, 32)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        if running:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#ffffff"))
            p.drawRoundedRect(9, 9, 14, 14, 2, 2)
        else:
            from PyQt5.QtGui import QPen
            pen = QPen(QColor("#ffffff"), 3.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            p.setPen(pen)
            p.drawLine(16, 24, 16, 8)
            p.drawLine(10, 14, 16, 8)
            p.drawLine(22, 14, 16, 8)
        p.end()
        return QIcon(pm)

    def _sync_running_send_visibility(self):
        """執行期間：沒打字時只顯示乾淨的 ■ 停止鈕；一旦輸入文字，右側立刻浮現藍色 ↑ 入列送出鈕！"""
        if not getattr(self, "_is_running", False):
            self.btn_send.show()
            return
        has_text = bool(self.text_edit.toPlainText().strip())
        self.btn_send.setVisible(has_text)

    def set_running(self, running: bool):
        """切換執行狀態：執行中顯示獨立 ■ 停止鈕，且打字時並排顯示 ↑ 加入待辦佇列鈕。"""
        self._is_running = bool(running)
        self.btn_stop_turn.setVisible(self._is_running)
        self.btn_send.setText("")
        self.btn_send.setIcon(self._make_send_or_stop_icon(False))
        if self._is_running:
            self.btn_send.setToolTip("加入待辦佇列 (Enter) — 顯示於上方 Queued Messages，完成後自動送出或階段合併")
            self.btn_send.setStyleSheet(
                "QPushButton { background: #0284c7; border: none; border-radius: 15px; padding: 0px; }"
                "QPushButton:hover { background: #0369a1; }"
                "QPushButton:pressed { background: #075985; }"
            )
            self._sync_running_send_visibility()
        else:
            self.btn_send.setToolTip("送出指令 (Enter)")
            self.btn_send.setStyleSheet(
                "QPushButton { background: #0284c7; border: none; border-radius: 15px; padding: 0px; }"
                "QPushButton:hover { background: #0369a1; }"
                "QPushButton:pressed { background: #075985; }"
            )
            self.btn_send.show()
        self.btn_send.repaint()

    def _on_send_clicked(self):
        self.hide_slash_panel()
        text = self.text_edit.toPlainText().strip()
        if getattr(self, "_is_running", False) and not text:
            # 執行中且輸入框空白時按 Enter 不誤停任務（停止由明確的 ■ 按鈕負責）
            return
        self.sig_send_prompt.emit(text)

    def clear_text(self):
        self.text_edit.clear()
        self.hide_slash_panel()

    def set_text(self, text: str):
        self.text_edit.setText(text)
        self.text_edit.setFocus()
