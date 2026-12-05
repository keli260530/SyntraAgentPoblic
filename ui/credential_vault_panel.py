# -*- coding: utf-8 -*-
"""
設定 → 🔑 帳密庫：管理加密帳密，每一筆獨立設定 AI 能不能使用。

- 內容存在使用者資料夾的加密檔（Windows DPAPI），按「儲存」當下就寫入，不經過 settings.json。
- AI 權限：禁止／每次使用前問我／AI 可自行使用；信用卡最高只能「每次使用前問我」並且每次都要 PIN。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from core import credential_vault as cv

_HINT_STYLE = "color: #94a3b8; font-size: 12px; font-weight: 400;"


class CredentialEditDialog(QDialog):
    """新增／編輯一筆帳密。"""

    def __init__(self, parent=None, entry: Optional[Dict[str, Any]] = None):
        super().__init__(parent)
        self.entry = entry
        self.setWindowTitle("編輯帳密" if entry else "新增帳密")
        self.setMinimumWidth(460)
        self._field_inputs: Dict[str, QLineEdit] = {}

        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.combo_kind = QComboBox()
        for k, meta in cv.KINDS.items():
            self.combo_kind.addItem(meta["label"], k)
        if entry:
            self.combo_kind.setCurrentIndex(max(0, self.combo_kind.findData(entry.get("kind"))))
            self.combo_kind.setEnabled(False)  # 類型建立後不改，避免欄位對不上
        self.combo_kind.currentIndexChanged.connect(self._rebuild_fields)
        form.addRow("類型", self.combo_kind)

        self.input_label = QLineEdit(entry.get("label", "") if entry else "")
        self.input_label.setPlaceholderText("例如：公司信箱、玉山信用卡")
        form.addRow("名稱", self.input_label)
        lay.addLayout(form)

        self.fields_host = QWidget()
        self.fields_form = QFormLayout(self.fields_host)
        self.fields_form.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.fields_host)

        form2 = QFormLayout()
        self.combo_policy = QComboBox()
        form2.addRow("AI 使用權限", self.combo_policy)
        self.input_targets = QLineEdit(", ".join(entry.get("allowed_targets") or []) if entry else "")
        self.input_targets.setPlaceholderText("例如：mail.google.com, steam.exe（逗號分隔）")
        form2.addRow("適用網站或程式", self.input_targets)
        lay.addLayout(form2)

        self.lbl_policy_hint = QLabel("")
        self.lbl_policy_hint.setWordWrap(True)
        self.lbl_policy_hint.setStyleSheet(_HINT_STYLE)
        lay.addWidget(self.lbl_policy_hint)

        btns = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        btns.button(QDialogButtonBox.Save).setText("儲存")
        btns.button(QDialogButtonBox.Cancel).setText("取消")
        btns.accepted.connect(self._on_save)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)
        self._rebuild_fields()

    def kind(self) -> str:
        return str(self.combo_kind.currentData() or "login")

    def _rebuild_fields(self):
        while self.fields_form.rowCount():
            self.fields_form.removeRow(0)
        self._field_inputs.clear()
        values = (self.entry or {}).get("fields") or {}
        for key, label, secret in cv.field_defs(self.kind()):
            edit = QLineEdit(str(values.get(key, "")))
            if secret:
                edit.setEchoMode(QLineEdit.Password)
                row = QWidget()
                h = QHBoxLayout(row)
                h.setContentsMargins(0, 0, 0, 0)
                h.addWidget(edit, stretch=1)
                eye = QToolButton()
                eye.setText("👁")
                eye.setCheckable(True)
                eye.setToolTip("顯示／隱藏")
                eye.toggled.connect(lambda on, e=edit: e.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
                h.addWidget(eye)
                self.fields_form.addRow(label, row)
            else:
                self.fields_form.addRow(label, edit)
            self._field_inputs[key] = edit
        current = (self.entry or {}).get("ai_policy") or cv.DEFAULT_POLICY.get(self.kind(), "ask")
        self.combo_policy.clear()
        for p in cv.allowed_policies(self.kind()):
            self.combo_policy.addItem(cv.POLICY_LABELS[p], p)
        self.combo_policy.setCurrentIndex(max(0, self.combo_policy.findData(cv.clamp_policy(self.kind(), current))))
        if self.kind() in cv.PIN_REQUIRED_KINDS:
            self.lbl_policy_hint.setText("💳 信用卡最高只能設為「每次使用前問我」，而且每次都要輸入 PIN 才會放行（AI 不能自行付款）。")
        else:
            self.lbl_policy_hint.setText(
                "「AI 可自行使用」只在目標的網址網域或執行檔符合上面的「適用網站或程式」時才不問；"
                "沒設定或不符合時仍會先問您。AI 永遠看不到實際內容，只會由程式直接填入輸入框。")

    def values(self) -> Dict[str, Any]:
        return {
            "kind": self.kind(),
            "label": self.input_label.text().strip(),
            "fields": {k: e.text() for k, e in self._field_inputs.items()},
            "ai_policy": str(self.combo_policy.currentData() or "deny"),
            "allowed_targets": self.input_targets.text(),
        }

    def _on_save(self):
        if not self.input_label.text().strip():
            QMessageBox.warning(self, "帳密庫", "請輸入名稱。")
            return
        self.accept()


class CredentialVaultPanel(QWidget):
    """設定頁裡的「🔑 帳密庫」頁簽。"""

    COLS = ["名稱", "類型", "AI 使用權限", "適用網站或程式", "上次使用"]

    def __init__(self, parent=None, vault: Optional[cv.CredentialVault] = None):
        super().__init__(parent)
        self.vault = vault or cv.default_vault()
        self._entries: List[Dict[str, Any]] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(10)
        hint = QLabel(
            "敏感的帳號密碼、信用卡、API 金鑰與身分資料存在<b>主程式以外的使用者資料夾</b>，並用 Windows 加密"
            "（只有這台電腦的這個 Windows 帳號打得開）。<br>"
            "• 每一筆都可以<b>單獨設定 AI 能不能使用</b>：🚫 禁止（AI 不會知道它存在）／❓ 每次使用前問我／✅ AI 可自行使用。<br>"
            "• AI <b>永遠看不到實際內容</b>，需要時由程式直接填進輸入框。信用卡最高只能「每次使用前問我」，並且每次都要輸入 PIN。<br>"
            "• 這裡的權限不受輸入框執行模式（含 Turbo）影響；「📱 應用程式」裡關閉的程式也不能填。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(_HINT_STYLE)
        lay.addWidget(hint)

        self.lbl_path = QLabel(f"📁 檔案位置：{self.vault.path}")
        self.lbl_path.setStyleSheet(_HINT_STYLE)
        self.lbl_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.lbl_path)

        row = QHBoxLayout()
        self.btn_add = QPushButton("➕ 新增")
        self.btn_add.setObjectName("primaryBtn")
        self.btn_add.clicked.connect(self._on_add)
        self.btn_edit = QPushButton("✏️ 編輯")
        self.btn_edit.setObjectName("secondaryBtn")
        self.btn_edit.clicked.connect(self._on_edit)
        self.btn_delete = QPushButton("🗑️ 刪除")
        self.btn_delete.setObjectName("secondaryBtn")
        self.btn_delete.clicked.connect(self._on_delete)
        for b in (self.btn_add, self.btn_edit, self.btn_delete):
            row.addWidget(b)
        row.addStretch()
        lay.addLayout(row)

        self.table = QTableWidget(0, len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.setColumnWidth(1, 150)
        self.table.setColumnWidth(2, 210)
        self.table.setMinimumHeight(320)
        self.table.doubleClicked.connect(lambda _i: self._on_edit())
        self.table.setStyleSheet(
            "QTableWidget { background: #1c202c; border: 1px solid rgba(255,255,255,0.12); border-radius: 6px; color: #f1f5f9; }"
            "QHeaderView::section { background: #232838; color: #cbd5e1; padding: 4px; border: none; }")
        lay.addWidget(self.table, stretch=1)

        self.lbl_status = QLabel("")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setStyleSheet("color: #38bdf8; font-size: 12px;")
        lay.addWidget(self.lbl_status)
        self.refresh()

    # ------------------------------------------------------------------
    def refresh(self):
        try:
            self._entries = self.vault.list_entries()
        except cv.VaultError as e:
            self._entries = []
            self.lbl_status.setText(f"⚠️ 帳密庫無法開啟：{e}")
            for b in (self.btn_add, self.btn_edit, self.btn_delete):
                b.setEnabled(False)
            self.table.setRowCount(0)
            return
        self.table.setRowCount(len(self._entries))
        for r, e in enumerate(self._entries):
            self.table.setItem(r, 0, QTableWidgetItem(e["label"]))
            self.table.setItem(r, 1, QTableWidgetItem(e["kind_label"]))
            combo = QComboBox()
            for p in cv.allowed_policies(e["kind"]):
                combo.addItem(cv.POLICY_LABELS[p], p)
            combo.setCurrentIndex(max(0, combo.findData(e["ai_policy"])))
            combo.currentIndexChanged.connect(lambda _i, eid=e["id"], c=combo: self._on_policy_changed(eid, c))
            self.table.setCellWidget(r, 2, combo)
            self.table.setItem(r, 3, QTableWidgetItem(", ".join(e["allowed_targets"]) or "（未設定）"))
            used = e.get("last_used") or "從未"
            if e.get("use_count"):
                used += f"（共 {e['use_count']} 次）"
            self.table.setItem(r, 4, QTableWidgetItem(used))
        self.lbl_status.setText(f"共 {len(self._entries)} 筆。" if self._entries else "還沒有任何資料，按「➕ 新增」開始。")

    def _selected_id(self) -> Optional[str]:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            return None
        r = rows[0].row()
        return self._entries[r]["id"] if 0 <= r < len(self._entries) else None

    def _on_policy_changed(self, entry_id: str, combo: QComboBox):
        try:
            applied = self.vault.set_policy(entry_id, str(combo.currentData()))
            self.lbl_status.setText(f"✅ 已更新 AI 使用權限：{cv.POLICY_LABELS[applied]}")
        except cv.VaultError as e:
            QMessageBox.warning(self, "帳密庫", str(e))
            self.refresh()

    def _on_add(self):
        dlg = CredentialEditDialog(self)
        if dlg.exec_() != QDialog.Accepted:
            return
        v = dlg.values()
        try:
            self.vault.add_entry(v["kind"], v["label"], v["fields"], v["ai_policy"], v["allowed_targets"])
        except cv.VaultError as e:
            QMessageBox.warning(self, "帳密庫", str(e))
            return
        self.refresh()

    def _on_edit(self):
        eid = self._selected_id()
        if not eid:
            QMessageBox.information(self, "帳密庫", "請先選一筆資料。")
            return
        try:
            entry = self.vault.get_entry(eid)
        except cv.VaultError as e:
            QMessageBox.warning(self, "帳密庫", str(e))
            return
        if entry is None:
            self.refresh()
            return
        dlg = CredentialEditDialog(self, entry)
        if dlg.exec_() != QDialog.Accepted:
            return
        v = dlg.values()
        try:
            self.vault.update_entry(eid, label=v["label"], fields=v["fields"], ai_policy=v["ai_policy"],
                                    allowed_targets=v["allowed_targets"])
        except cv.VaultError as e:
            QMessageBox.warning(self, "帳密庫", str(e))
            return
        self.refresh()

    def _on_delete(self):
        eid = self._selected_id()
        if not eid:
            QMessageBox.information(self, "帳密庫", "請先選一筆資料。")
            return
        label = next((e["label"] for e in self._entries if e["id"] == eid), "")
        ans = QMessageBox.question(self, "刪除帳密", f"確定要永久刪除「{label}」嗎？刪除後無法復原。",
                                   QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        try:
            self.vault.delete_entry(eid)
        except cv.VaultError as e:
            QMessageBox.warning(self, "帳密庫", str(e))
        self.refresh()
