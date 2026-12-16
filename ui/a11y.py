"""全域無障礙補強：只有符號（✕ ▶ 🗑️ 📂…）的按鈕，螢幕閱讀器原本只會唸出符號。

裝一個 QApplication 事件過濾器：任何按鈕顯示前（Polish）或提示文字改變時，
若沒有可讀的名稱，就用它的提示文字（tooltip）當名稱；沒有提示文字再用常見符號對照。
之後新增的按鈕也自動適用，不必逐一修改。
"""
from __future__ import annotations

import re

from PyQt5.QtCore import QEvent, QObject
from PyQt5.QtWidgets import QAbstractButton, QApplication

_READABLE = re.compile(r"[A-Za-z0-9一-鿿]")
_SYMBOLS = {
    "✕": "關閉", "×": "關閉", "✖": "關閉", "＋": "新增", "+": "新增", "▶": "執行", "⏸": "暫停",
    "🗑": "刪除", "🔄": "重新整理", "📂": "開啟資料夾", "📁＋": "新增資料夾", "📄＋": "新增檔案",
    "🟢": "已啟用（按一下停用）", "⚪": "已停用（按一下啟用）", "⚙": "設定", "🔍": "搜尋",
}
_TAG = re.compile(r"<[^>]+>")


def accessible_label(text: str, tooltip: str) -> str:
    """按鈕文字沒有可讀字時，回傳要給螢幕閱讀器的名稱；有可讀字就回傳空字串（不覆蓋）。"""
    t = (text or "").replace("&", "").strip()
    if _READABLE.search(t):
        return ""
    tip = _TAG.sub("", tooltip or "").strip()
    if tip:
        return tip[:80]
    key = t.replace("️", "")
    return _SYMBOLS.get(key) or _SYMBOLS.get(key[:1], "")


class _A11yFilter(QObject):
    def eventFilter(self, obj, ev):  # noqa: N802
        try:
            if ev.type() in (QEvent.Polish, QEvent.ToolTipChange) and isinstance(obj, QAbstractButton):
                if not obj.property("_a11y_manual"):
                    name = accessible_label(obj.text(), obj.toolTip())
                    if name and obj.accessibleName() != name:
                        obj.setAccessibleName(name)
        except Exception:
            pass
        return False


_FILTER = None


def install(app: QApplication) -> None:
    global _FILTER
    if _FILTER is None:
        _FILTER = _A11yFilter(app)
        app.installEventFilter(_FILTER)
