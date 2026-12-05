# -*- coding: utf-8 -*-
"""
複製錯誤訊息 → 右下角跳出「要解釋嗎？」小卡片

接上既有但從未啟用的 core/semantic_clipboard_hud.py（剪貼簿監聽 + 本機分類器）：
- 只對「錯誤堆疊 / 例外訊息」這一類跳提示，其他類型不打擾。
- 卡片不搶焦點、8 秒後自動消失；打遊戲時、或是複製來源就是 agent 自己時不跳。
- 同一段內容 2 分鐘內不重複提示。
- 按「解釋並修正」才會把內容交給 agent，不會自動外傳任何剪貼簿內容。
"""
from __future__ import annotations

import hashlib
import time
from typing import Callable, Optional

from PyQt5.QtCore import QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

MAX_CHARS = 6_000
REPEAT_WINDOW = 120.0

# 每種剪貼簿內容的提示文字、按鈕與交給 agent 的指示（分類器在 core/semantic_clipboard_hud.py）
INSIGHT_ACTIONS = {
    "error_traceback": {"title": "偵測到你複製了錯誤訊息", "button": "🛠 解釋並修正", "color": "#f59e0b",
                        "prompt": "我剛複製了下面這段錯誤訊息，請用繁體中文說明可能的原因，並給出具體的修正方法"
                                  "（若需要看相關檔案或執行指令再進一步確認，可以使用工具）："},
    "json_data": {"title": "偵測到你複製了 JSON 資料", "button": "🧩 整理結構", "color": "#38bdf8",
                  "prompt": "我剛複製了下面這段 JSON，請用繁體中文摘要它的結構（欄位、型別、巢狀關係），"
                            "並產生對應的 Python dataclass / Pydantic 模型與 TypeScript 型別："},
    "sql_query": {"title": "偵測到你複製了 SQL 語句", "button": "🔎 解釋並最佳化", "color": "#a78bfa",
                  "prompt": "我剛複製了下面這段 SQL，請用繁體中文逐段解釋它在做什麼，指出效能或正確性的風險，"
                            "並提出最佳化後的版本與建議的索引："},
    "http_request": {"title": "偵測到你複製了 cURL 指令", "button": "🐍 轉成程式碼", "color": "#34d399",
                     "prompt": "我剛複製了下面這段 cURL 指令，請轉換成 Python requests 與 JavaScript fetch 的程式碼，"
                               "並用繁體中文說明每個參數的用途（標頭裡的 Token 請用變數代替，不要原樣寫出）："},
    "git_diff": {"title": "偵測到你複製了 Git Diff", "button": "📝 寫 commit 訊息", "color": "#f472b6",
                 "prompt": "我剛複製了下面這段 Git diff，請用繁體中文摘要改了什麼，並產生一則 Conventional Commits 格式的 commit 訊息："},
}


class ClipboardToast(QWidget):
    accepted = pyqtSignal()

    def __init__(self):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setObjectName("clipToast")
        self.setStyleSheet("""
            #clipToast { background:#111827; border:1px solid #f59e0b; border-radius:12px; }
            QLabel { color:#f8fafc; font-size:12.5px; }
            QPushButton { border-radius:6px; padding:5px 12px; font-weight:bold; }
            QPushButton#go { background:#f59e0b; color:#111827; }
            QPushButton#no { background:#334155; color:#e2e8f0; }
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        self.title = QLabel()
        self.title.setWordWrap(True)
        lay.addWidget(self.title)
        row = QHBoxLayout()
        go, no = QPushButton("🛠 解釋並修正"), QPushButton("忽略")
        self.go_btn = go
        self._border = "#f59e0b"
        go.setObjectName("go")
        no.setObjectName("no")
        go.clicked.connect(self._accept)
        no.clicked.connect(self.hide)
        row.addStretch(1)
        row.addWidget(no)
        row.addWidget(go)
        lay.addLayout(row)
        self.setFixedWidth(360)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

    def popup(self, headline: str, kind: str = "error_traceback"):
        import html as _html
        act = INSIGHT_ACTIONS.get(kind) or INSIGHT_ACTIONS["error_traceback"]
        self.go_btn.setText(act["button"])
        self.setStyleSheet(self.styleSheet().replace(self._border, act["color"]))
        self._border = act["color"]
        self.title.setText(f"📋 {act['title']}：<br><b>{_html.escape(headline[:90])}</b>")
        self.adjustSize()
        # 顯示在滑鼠所在的螢幕（多螢幕時不用轉頭找主螢幕）
        from PyQt5.QtGui import QCursor
        scr = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        geo = scr.availableGeometry()
        self.move(geo.right() - self.width() - 20, geo.bottom() - self.height() - 20)
        self.show()
        self._timer.start(8000)

    def _accept(self):
        self.hide()
        self.accepted.emit()


class ClipboardAssist(QObject):
    """監聽剪貼簿（背景執行緒）→ 以 signal 回到 UI 執行緒顯示卡片。"""
    _sig_insight = pyqtSignal(dict, str)

    def __init__(self, on_explain: Callable[[str], None], is_busy: Optional[Callable[[], bool]] = None,
                 enabled_types: Optional[set] = None):
        super().__init__()
        self.on_explain = on_explain
        self.is_busy = is_busy or (lambda: False)
        self.enabled_types = set(enabled_types) if enabled_types else set(INSIGHT_ACTIONS)
        self._pending_kind = "error_traceback"
        self.toast = ClipboardToast()
        self.toast.accepted.connect(self._explain)
        self._pending_text = ""
        self._recent: dict = {}
        self._listener = None
        self._sig_insight.connect(self._show)

    def start(self) -> bool:
        try:
            from core.semantic_clipboard_hud import SemanticClipboardListener
        except Exception:
            return False
        listener = SemanticClipboardListener(callback=self._on_insight)
        self._listener = listener
        listener.start()
        return True

    def stop(self):
        if self._listener is not None:
            self._listener.stop()

    # 背景執行緒
    def _on_insight(self, insight: dict):
        kind = insight.get("type")
        if kind not in self.enabled_types or kind not in INSIGHT_ACTIONS or self._listener is None:
            return
        text = insight.get("text") or ""
        # 短小的 JSON／SQL 不值得打擾
        if kind in ("json_data", "sql_query") and len(text.strip()) < 40:
            return
        if text.strip():
            clean = {k: v for k, v in insight.items() if k != "text"}
            self._sig_insight.emit(clean, text)

    # UI 執行緒
    def _show(self, insight: dict, text: str):
        if self.is_busy():
            return
        key = hashlib.sha1(text.strip().encode("utf-8", "replace")).hexdigest()
        now = time.time()
        if now - self._recent.get(key, 0) < REPEAT_WINDOW:
            return
        self._recent = {k: t for k, t in self._recent.items() if now - t < REPEAT_WINDOW}
        self._recent[key] = now
        self._pending_text = text[:MAX_CHARS]
        self._pending_kind = insight.get("type") or "error_traceback"
        headline = (insight.get("headline") or insight.get("preview") or insight.get("url_preview")
                    or text.strip().splitlines()[0])
        self.toast.popup(headline, self._pending_kind)

    def _explain(self):
        if self._pending_text:
            act = INSIGHT_ACTIONS.get(self._pending_kind) or INSIGHT_ACTIONS["error_traceback"]
            self.on_explain(act["prompt"] + "\n```\n" + self._pending_text + "\n```")
            self._pending_text = ""
