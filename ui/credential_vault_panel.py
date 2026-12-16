# -*- coding: utf-8 -*-
"""
設定 → 🔐 個人資訊：管理加密的個人資料、信用卡、帳號密碼與證件號碼，每一筆獨立設定 AI 能不能使用。

- 內容存在使用者資料夾的加密檔（Windows DPAPI），按「儲存」當下就寫入，不經過 settings.json。
- AI 權限：禁止／每次使用前問我／AI 可自行使用；信用卡最高只能「每次使用前問我」並且每次都要 PIN。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QGridLayout, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

from core import credential_vault as cv

_HINT_STYLE = "color: #94a3b8; font-size: 12px; font-weight: 400;"
# 預設就顯示的常用欄位；其餘收在「更多欄位」裡，表單不會太長（有填值的會自動展開）
PRIMARY_FIELDS = {"profile": ("full_name", "mobile", "email", "address")}


class CredentialEditDialog(QDialog):
    """新增／編輯一筆帳密。"""

    def __init__(self, parent=None, entry: Optional[Dict[str, Any]] = None):
        super().__init__(parent)
        self.entry = entry
        self.setWindowTitle("編輯個人資訊" if entry else "新增個人資訊")
        self.setMinimumWidth(640)
        self._field_inputs: Dict[str, QLineEdit] = {}
        self._fields_inner: Optional[QWidget] = None

        lay = QVBoxLayout(self)
        form = QFormLayout()
        self.combo_kind = QComboBox()
        kinds = cv.creatable_kinds()
        if entry and entry.get("kind") in cv.LEGACY_KINDS:
            kinds.append(entry["kind"])  # 舊資料照樣能開
        for k in kinds:
            self.combo_kind.addItem(cv.KINDS[k]["label"], k)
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
        self.fields_host_lay = QVBoxLayout(self.fields_host)
        self.fields_host_lay.setContentsMargins(0, 0, 0, 0)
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

    def _make_edit(self, value: str, secret: bool):
        edit = QLineEdit(value)
        if not secret:
            return edit, edit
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
        return edit, row

    def _rebuild_fields(self):
        if self._fields_inner is not None:
            self.fields_host_lay.removeWidget(self._fields_inner)
            self._fields_inner.deleteLater()
        self._field_inputs.clear()
        values = (self.entry or {}).get("fields") or {}
        primary_keys = PRIMARY_FIELDS.get(self.kind())
        main_items, more_items, more_has_value = [], [], False
        for key, label, secret in cv.field_defs(self.kind()):
            if cv.is_legacy_field(self.kind(), key) and not values.get(key):
                continue  # 舊欄位只在舊資料有值時顯示
            edit, widget = self._make_edit(str(values.get(key, "")), secret)
            self._field_inputs[key] = edit
            if primary_keys is None or key in primary_keys:
                main_items.append((label, widget))
            else:
                more_items.append((label, widget))
                more_has_value = more_has_value or bool(values.get(key))
        # 同一個表格兩欄並排（標籤＋輸入框 × 2），常用欄位在上、「更多欄位」可收合，欄寬上下對齊
        inner = QWidget()
        g = QGridLayout(inner)
        g.setContentsMargins(0, 0, 0, 0)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(6)
        g.setColumnStretch(1, 1)
        g.setColumnStretch(3, 1)

        def _place(items, start_row):
            placed = []
            for i, (label, widget) in enumerate(items):
                r, c = divmod(i, 2)
                lbl = QLabel(label)
                g.addWidget(lbl, start_row + r, c * 2)
                g.addWidget(widget, start_row + r, c * 2 + 1)
                placed += [lbl, widget]
            return start_row + (len(items) + 1) // 2

        row = _place(main_items, 0)
        if more_items:
            toggle = QToolButton()
            toggle.setCheckable(True)
            g.addWidget(toggle, row, 0, 1, 4, alignment=Qt.AlignLeft)
            first_more = g.count()
            _place(more_items, row + 1)
            more_widgets = [g.itemAt(i).widget() for i in range(first_more, g.count())]
            names = "、".join(lbl.split("（")[0] for lbl, _w in more_items[:4])

            def _set(on, t=toggle, ws=more_widgets, n=names, cnt=len(more_items)):
                for w in ws:
                    w.setVisible(on)
                t.setText("▾ 收合更多欄位" if on else f"▸ 更多欄位（{n}…共 {cnt} 項，選填）")
                self.adjustSize()
            toggle.toggled.connect(_set)
            toggle.setChecked(more_has_value)
            _set(more_has_value)
        self.fields_host_lay.addWidget(inner)
        self._fields_inner = inner
        current = (self.entry or {}).get("ai_policy") or cv.DEFAULT_POLICY.get(self.kind(), "ask")
        self.combo_policy.clear()
        for p in cv.allowed_policies(self.kind()):
            self.combo_policy.addItem(cv.POLICY_LABELS[p], p)
        self.combo_policy.setCurrentIndex(max(0, self.combo_policy.findData(cv.clamp_policy(self.kind(), current))))
        self.lbl_policy_hint.setToolTip("")
        if self.kind() in cv.PIN_REQUIRED_KINDS:
            self.lbl_policy_hint.setText("💳 信用卡最高只能設為「每次使用前問我」，而且每次都要輸入 PIN 才會放行（AI 不能自行付款）。")
        elif self.kind() in cv.READABLE_KINDS:
            self.lbl_policy_hint.setText(
                "👤 AI 經您同意後可讀取這些資料來填表、訂位，內容會傳給模型服務商（本機模型除外）。"
                "所有欄位都是選填。（滑鼠移到這裡看完整說明）")
            self.lbl_policy_hint.setToolTip(
                "個人基本資料是給 AI 填表、訂位、填收件人、寫信署名用的：AI 經您同意後可以讀到內容，"
                "內容會傳給您使用的模型服務商（本機模型則不會離開電腦）。\n「每次使用前問我」會在每次讀取前列出要讀哪些欄位和用途；"
                "「AI 可自行使用」則不再詢問。\n身分證字號、密碼、信用卡請放在其他類型，AI 只能代填、看不到。")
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
            QMessageBox.warning(self, "個人資訊", "請輸入名稱。")
            return
        self.accept()


class CredentialVaultPanel(QWidget):
    """設定頁裡的「🔐 個人資訊」頁簽。"""

    COLS = ["名稱", "類型", "AI 使用權限", "適用網站或程式", "上次使用"]

    def __init__(self, parent=None, vault: Optional[cv.CredentialVault] = None):
        super().__init__(parent)
        self.vault = vault or cv.default_vault()
        self._entries: List[Dict[str, Any]] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 14, 14, 14)
        lay.setSpacing(10)
        hint = QLabel(
            "個人基本資料、信用卡、帳號密碼與證件號碼存在<b>主程式以外的使用者資料夾</b>，並用 Windows 加密"
            "（只有這台電腦的這個 Windows 帳號打得開）。<br>"
            "• 每一筆都可以<b>單獨設定 AI 能不能使用</b>：🚫 禁止（AI 不會知道它存在）／❓ 每次使用前問我／✅ AI 可自行使用。<br>"
            "• AI <b>看不到實際內容</b>，需要時由程式直接填進輸入框。信用卡最高只能「每次使用前問我」，並且每次都要輸入 PIN。<br>"
            "• 例外：<b>👤 個人基本資料</b>（姓名、電話、Email、地址…）是給 AI 填表用的，經您同意後 AI 可以讀到內容。<br>"
            "• 這裡的權限不受輸入框執行模式（含 Turbo）影響；「📱 應用程式」裡關閉的程式也不能填。<br>"
            "• 模型用的 API 金鑰請到「設定 → API」設定，這裡不重複存放。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(_HINT_STYLE)
        lay.addWidget(hint)

        self.lbl_path = QLabel(f"📁 檔案位置：{self.vault.path}")
        self.lbl_path.setStyleSheet(_HINT_STYLE)
        self.lbl_path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(self.lbl_path)

        row = QHBoxLayout()
        self.btn_add = QPushButton("➕ 新增（基本資料／信用卡／帳號密碼／證件…）")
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
            self.lbl_status.setText(f"⚠️ 個人資訊無法開啟：{e}")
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
        kinds = "、".join(cv.KINDS[k]["label"] for k in cv.creatable_kinds())
        self.lbl_status.setText(
            f"共 {len(self._entries)} 筆。" if self._entries
            else f"還沒有任何資料。按「➕ 新增」後，在「類型」下拉選單選擇要存的種類：{kinds}。")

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
            QMessageBox.warning(self, "個人資訊", str(e))
            self.refresh()

    def _on_add(self):
        dlg = CredentialEditDialog(self)
        if dlg.exec_() != QDialog.Accepted:
            return
        v = dlg.values()
        try:
            self.vault.add_entry(v["kind"], v["label"], v["fields"], v["ai_policy"], v["allowed_targets"])
        except cv.VaultError as e:
            QMessageBox.warning(self, "個人資訊", str(e))
            return
        self.refresh()

    def _on_edit(self):
        eid = self._selected_id()
        if not eid:
            QMessageBox.information(self, "個人資訊", "請先選一筆資料。")
            return
        try:
            entry = self.vault.get_entry(eid)
        except cv.VaultError as e:
            QMessageBox.warning(self, "個人資訊", str(e))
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
            QMessageBox.warning(self, "個人資訊", str(e))
            return
        self.refresh()

    def _on_delete(self):
        eid = self._selected_id()
        if not eid:
            QMessageBox.information(self, "個人資訊", "請先選一筆資料。")
            return
        label = next((e["label"] for e in self._entries if e["id"] == eid), "")
        ans = QMessageBox.question(self, "刪除帳密", f"確定要永久刪除「{label}」嗎？刪除後無法復原。",
                                   QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        try:
            self.vault.delete_entry(eid)
        except cv.VaultError as e:
            QMessageBox.warning(self, "個人資訊", str(e))
        self.refresh()
