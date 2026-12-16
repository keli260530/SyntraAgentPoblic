# -*- coding: utf-8 -*-
"""
刪除前逐條確認視窗（FileReviewDialog）。

一次列出所有要刪的檔案：每一筆「1. 完整路徑」，前面是依檔案類型顯示系統圖示的按鈕，點了直接開啟預覽
（安裝包、腳本等可執行檔不會被執行，改成在檔案總管中選取顯示）。
含身分／個資的檔案預設不勾選，使用者要逐條自己勾選才會刪；一般檔案預設勾選。
勾選的檔案移到資源回收筒（可救回）。
"""
from __future__ import annotations

import os
import subprocess
from typing import Any, Dict, List, Optional

from PyQt5.QtCore import QFileInfo, QSize, Qt
from PyQt5.QtWidgets import (QCheckBox, QDialog, QFileIconProvider, QHBoxLayout, QLabel, QPushButton, QScrollArea,
                             QToolButton, QVBoxLayout, QWidget)


# 用預設程式直接開啟也安全的「內容」檔（白名單）。不在名單上的（.exe、.hta、.lnk、.url、.reg、.py、.jar…）
# 一律只在檔案總管中選取，絕不用 os.startfile 開啟，因為那等於直接執行。
SAFE_PREVIEW_EXTS = frozenset({
    ".txt", ".md", ".log", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml", ".ini", ".cfg", ".toml",
    ".pdf", ".rtf", ".doc", ".docx", ".odt", ".xls", ".xlsx", ".ods", ".ppt", ".pptx", ".odp",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".ico", ".svg", ".heic",
    ".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".mp4", ".mkv", ".mov", ".avi", ".wmv", ".webm",
    ".zip", ".7z", ".rar",
})


def is_safe_to_open(path: str) -> bool:
    return os.path.splitext(str(path or ""))[1].lower() in SAFE_PREVIEW_EXTS


def open_for_preview(path: str, runnable: bool = False) -> None:
    """開啟檔案預覽；只有白名單內的內容檔才用預設程式開，其他（可執行檔、腳本、捷徑…）只在檔案總管中選取。"""
    try:
        if runnable or not os.path.isfile(path) or not is_safe_to_open(path):
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        else:
            os.startfile(path)  # 用使用者預設的程式開啟（圖片、PDF、Word…）
    except Exception:
        pass


class FileReviewDialog(QDialog):
    def __init__(self, title: str, subtitle: str, items: List[Dict[str, Any]], sensitive: bool, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(720, 480)
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self._checks: List[tuple] = []
        self.setStyleSheet(
            "QDialog { background: #0f172a; color: #e2e8f0; font-family: 'Segoe UI', 'Microsoft JhengHei'; }"
            "QLabel { color: #e2e8f0; }"
            "QToolButton { background: #1e293b; border: 1px solid #334155; border-radius: 6px; padding: 4px; }"
            "QToolButton:hover { background: #334155; }"
            "QPushButton { background: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 6px; padding: 6px 12px; }"
            "QPushButton:hover { background: #334155; }"
            "QPushButton#danger { background: #b91c1c; border-color: #b91c1c; font-weight: bold; }"
            "QPushButton#danger:hover { background: #991b1b; }"
        )
        root = QVBoxLayout(self)
        head = QLabel(title)
        head.setStyleSheet(f"font-size: 15px; font-weight: bold; color: {'#f87171' if sensitive else '#38bdf8'};")
        root.addWidget(head)
        sub = QLabel(subtitle)
        sub.setWordWrap(True)
        sub.setStyleSheet("color: #94a3b8; font-size: 12px;")
        root.addWidget(sub)

        body = QWidget()
        rows = QVBoxLayout(body)
        rows.setSpacing(6)
        icons = QFileIconProvider()
        for it in items:
            row = QHBoxLayout()
            chk = QCheckBox()
            chk.setChecked(not sensitive)  # 個資檔案預設不勾，要使用者逐條自己勾
            chk.setToolTip("勾選＝確定要刪除（移到資源回收筒）")
            row.addWidget(chk)
            num = QLabel(f"{it.get('no')}.")
            num.setFixedWidth(28)
            row.addWidget(num)
            btn = QToolButton()
            btn.setIcon(icons.icon(QFileInfo(it["path"])))  # 依檔案類型顯示系統圖示
            btn.setIconSize(QSize(28, 28))
            btn.setToolTip("在檔案總管中顯示（不會執行）" if it.get("runnable") else "點一下開啟預覽")
            btn.clicked.connect(lambda _=False, p=it["path"], r=bool(it.get("runnable")): open_for_preview(p, r))
            row.addWidget(btn)
            text = f"<b>{it.get('name', '')}</b><br><span style='color:#94a3b8;font-size:11px;'>{it['path']}</span>"
            if it.get("sensitive"):
                text += f"<br><span style='color:#f87171;font-size:11px;'>⚠️ {'、'.join(it['sensitive'])}</span>"
            if it.get("reason"):
                text += f"<br><span style='color:#a7f3d0;font-size:11px;'>理由：{it['reason']}</span>"
            lbl = QLabel(text)
            lbl.setWordWrap(True)
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            row.addWidget(lbl, stretch=1)
            folder_btn = QPushButton("所在資料夾")
            folder_btn.clicked.connect(lambda _=False, p=it["path"]: open_for_preview(p, True))
            row.addWidget(folder_btn)
            rows.addLayout(row)
            self._checks.append((chk, it["path"]))
        rows.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(body)
        scroll.setStyleSheet("QScrollArea { border: 1px solid #1e293b; border-radius: 6px; background: #111827; }")
        root.addWidget(scroll, stretch=1)

        btns = QHBoxLayout()
        keep = QPushButton("全部保留，不要刪")
        keep.clicked.connect(self.reject)
        go = QPushButton("刪除勾選的檔案（移到資源回收筒）")
        go.setObjectName("danger")
        go.clicked.connect(self.accept)
        btns.addWidget(keep)
        btns.addStretch()
        btns.addWidget(go)
        root.addLayout(btns)

    def selected_paths(self) -> List[str]:
        return [p for chk, p in self._checks if chk.isChecked()]


def prompt_file_review_blocking(title: str, subtitle: str, items: List[Dict[str, Any]], sensitive: bool,
                                parent=None) -> Optional[List[str]]:
    """回傳使用者確認要刪的路徑；按「全部保留」回傳空清單。"""
    dlg = FileReviewDialog(title, subtitle, items, sensitive, parent)
    return dlg.selected_paths() if dlg.exec_() == QDialog.Accepted else []
