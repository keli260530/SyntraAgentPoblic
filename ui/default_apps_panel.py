# -*- coding: utf-8 -*-
"""設定 → 🗂 預設程式：每種檔案／網址交給誰處理（Windows 預設、這台電腦上的程式、或使用者自己的技能）。
候選程式與技能都即時從這台電腦讀取（core/default_apps），不寫死。"""
from __future__ import annotations

from typing import Any, Dict, List

from PyQt5.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QLineEdit, QPushButton, QTableWidget,
                             QHeaderView, QVBoxLayout, QWidget)

from core import default_apps

# 一開始列出的常見類型（任何人電腦都有的檔案種類；其他類型可在下方自行加入）
COMMON_KINDS = ["browser", ".pdf", ".docx", ".xlsx", ".pptx", ".txt", ".csv", ".md",
                ".jpg", ".png", ".mp4", ".mp3", ".html", ".zip"]


class DefaultAppsPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._loading = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(10)
        hint = QLabel(
            "AI 幫你開檔案或網址時，沒特別指定軟體就照這裡的設定：<br>"
            "• <b>Windows 預設</b>：跟電腦「設定 → 應用程式 → 預設應用程式」一樣（沒改過就是這個）<br>"
            "• <b>程式</b>：從這台電腦上能開這種檔案的程式挑一個<br>"
            "• <b>技能</b>：交給你自己做的技能（SKILL.md）處理<br>"
            "也可以直接在對話說，例如「PDF 以後用 Edge 開」。應用程式頁關掉的程式仍然不能用。")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #94a3b8; font-size: 12px;")
        lay.addWidget(hint)

        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(["檔案類型", "交給誰處理"])
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setMinimumHeight(360)
        lay.addWidget(self.table, stretch=1)

        row = QHBoxLayout()
        self.input_kind = QLineEdit()
        self.input_kind.setPlaceholderText("加入其他檔案類型，例如 .dwg 或 psd")
        self.input_kind.returnPressed.connect(self._add_kind)
        btn_add = QPushButton("＋ 加入")
        btn_add.setObjectName("secondaryBtn")
        btn_add.clicked.connect(self._add_kind)
        btn_reload = QPushButton("🔄 重新讀取程式與技能")
        btn_reload.setObjectName("secondaryBtn")
        btn_reload.clicked.connect(self.reload)
        row.addWidget(self.input_kind, stretch=1)
        row.addWidget(btn_add)
        row.addWidget(btn_reload)
        lay.addLayout(row)

        self.lbl_status = QLabel("")
        self.lbl_status.setStyleSheet("color: #38bdf8; font-size: 12px;")
        lay.addWidget(self.lbl_status)
        self._extra: List[str] = []
        self.reload()

    # ------------------------------------------------------------ 資料
    def _kinds(self) -> List[str]:
        kinds: List[str] = []
        for k in COMMON_KINDS + list(default_apps.load().keys()) + self._extra:
            if k and k not in kinds:
                kinds.append(k)
        return kinds

    def reload(self) -> None:
        self._loading = True
        try:
            skills = default_apps.list_skills()
            kinds = self._kinds()
            self.table.setRowCount(len(kinds))
            for r, kind in enumerate(kinds):
                label = "網址（瀏覽器）" if kind == default_apps.BROWSER else kind
                self.table.setCellWidget(r, 0, QLabel(f"  {label}  "))
                self.table.setCellWidget(r, 1, self._combo(kind, skills))
        finally:
            self._loading = False

    def _combo(self, kind: str, skills: List[Dict[str, Any]]) -> QComboBox:
        cb = QComboBox()
        cur = default_apps.get(kind)
        win_exe = default_apps.windows_default(kind)
        win_name = default_apps._display_name(win_exe) if win_exe else "未設定"
        cb.addItem(f"Windows 預設（{win_name}）", {"type": "windows"})
        sel = 0
        for c in default_apps.candidates(kind):
            cb.addItem(f"程式：{c['name']}", {"type": "app", "name": c["name"], "exe": c["exe"]})
            if cur.get("type") == "app" and str(cur.get("exe", "")).lower() == c["exe"].lower():
                sel = cb.count() - 1
        if cur.get("type") == "app" and sel == 0:   # 設定過但目前不在候選清單（例如手動指定）：照樣顯示
            cb.addItem(f"程式：{cur.get('name')}", dict(cur))
            sel = cb.count() - 1
        for s in skills:
            cb.addItem(f"技能：{s['name']}", {"type": "skill", "name": s["name"]})
            if cur.get("type") == "skill" and cur.get("name") == s["name"]:
                sel = cb.count() - 1
        cb.setCurrentIndex(sel)
        cb.currentIndexChanged.connect(lambda _i, k=kind, box=cb: self._on_changed(k, box))
        return cb

    def _on_changed(self, kind: str, box: QComboBox) -> None:
        if self._loading:
            return
        data = box.currentData() or {"type": "windows"}
        res = default_apps.set_choice(kind, data.get("type", "windows"), data.get("name", ""), data.get("exe", ""))
        shown = "網址" if kind == default_apps.BROWSER else kind
        self.lbl_status.setText(f"✅ {shown} → {res.get('label')}" if res.get("ok")
                                else f"⚠️ {res.get('error')}")

    def _add_kind(self) -> None:
        k = default_apps.normalize_kind(self.input_kind.text())
        if not k:
            self.lbl_status.setText("⚠️ 請輸入副檔名，例如 .dwg")
            return
        if k not in self._extra:
            self._extra.append(k)
        self.input_kind.clear()
        self.reload()
        self.lbl_status.setText(f"已加入 {k}，在右邊選要交給誰處理。")
