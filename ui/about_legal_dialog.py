"""「關於 Syntra 與法律資訊」：版本、開發者、授權、隱私權政策／服務條款／退款政策、
資料會送去哪裡、年齡限制、第三方授權、刪除我的所有資料。"""
from __future__ import annotations

import os
import webbrowser
from typing import Callable, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (QDialog, QHBoxLayout, QLabel, QMessageBox, QPushButton,
                             QVBoxLayout, QWidget)

SITE = "https://syntraagent.keli260530.workers.dev"
LINKS = {
    "privacy": f"{SITE}/privacy.html",
    "terms": f"{SITE}/terms.html",
    "refund": f"{SITE}/refund.html",
    "support": f"{SITE}/support.html",
}
MIN_AGE = 13  # 與官網服務條款一致


def _version() -> str:
    try:
        from core.runtime_paths import runtime_base_dir
        return (runtime_base_dir() / "VERSION").read_text(encoding="utf-8").strip() or "未知"
    except Exception:
        return "未知"


def _btn(text: str, tip: str, cb: Callable[[], None]) -> QPushButton:
    b = QPushButton(text)
    b.setToolTip(tip)
    b.setAccessibleName(text)
    b.setAccessibleDescription(tip)
    b.setFocusPolicy(Qt.StrongFocus)
    b.clicked.connect(cb)
    return b


class AboutLegalDialog(QDialog):
    def __init__(self, parent: Optional[QWidget] = None, on_wipe_confirmed: Optional[Callable[[], None]] = None,
                 embedded: bool = False):
        super().__init__(parent)
        self._on_wipe_confirmed = on_wipe_confirmed
        self._embedded = embedded
        if embedded:  # 嵌在「設定」分頁裡當一般元件用
            self.setWindowFlags(Qt.Widget)
        self.setWindowTitle("關於 Syntra 與法律資訊")
        self.setMinimumWidth(560)
        # 深色底配淺色字，對比都在 4.5:1 以上
        self.setStyleSheet("QDialog{background:#161922;} QLabel{color:#e2e8f0;font-size:13px;}"
                           "QPushButton{background:#283044;color:#f8fafc;border:1px solid #475569;"
                           "border-radius:6px;padding:6px 10px;}"
                           "QPushButton:focus{border:2px solid #fbbf24;}"
                           "QPushButton#danger{background:#7f1d1d;border-color:#fca5a5;}")
        lay = QVBoxLayout(self)

        head = QLabel(f"<h2 style='margin:0'>Syntra 星樞</h2>版本 {_version()}")
        lay.addWidget(head)

        info = QLabel(
            "<b>開發者</b>：Syntra Contributors（開源專案）<br>"
            "<b>授權</b>：主程式採 MIT 授權開源；付費 DLC 為另外販售的閉源模組，依其授權條款使用。<br><br>"
            "<b>你的資料會去哪裡</b>：設定、記憶與紀錄存放在你電腦的「文件\\Syntra」。"
            "執行任務時，AI 需要看的畫面截圖、檔案內容與對話會傳給<b>你自己選用的模型服務商</b>"
            "（依該服務商的隱私政策處理；使用本機模型則不會離開電腦）。Syntra 不內建任何遙測或廣告追蹤。"
            "兌換 DLC 時只會送出兌換碼與一組隨機的匿名安裝代號。<br><br>"
            f"<b>年齡限制</b>：使用者須年滿 {MIN_AGE} 歲；未成年人須取得法定代理人（家長或監護人）同意後使用。"
        )
        info.setWordWrap(True)
        info.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        lay.addWidget(info)

        row = QHBoxLayout()
        row.addWidget(_btn("隱私權政策", "在瀏覽器開啟官網的隱私權政策", lambda: webbrowser.open(LINKS["privacy"])))
        row.addWidget(_btn("服務條款", "在瀏覽器開啟官網的服務條款", lambda: webbrowser.open(LINKS["terms"])))
        row.addWidget(_btn("退款政策", "在瀏覽器開啟官網的退款政策", lambda: webbrowser.open(LINKS["refund"])))
        row.addWidget(_btn("聯絡客服", "在瀏覽器開啟官網的客服頁面", lambda: webbrowser.open(LINKS["support"])))
        lay.addLayout(row)

        row2 = QHBoxLayout()
        row2.addWidget(_btn("第三方授權聲明", "開啟 THIRD_PARTY_NOTICES.md", self._open_notices))
        row2.addWidget(_btn("開啟我的資料夾", "在檔案總管開啟 文件\\Syntra", self._open_data_folder))
        wipe = _btn("刪除我的所有資料…", "刪除 文件\\Syntra 裡的設定、金鑰、記憶與紀錄（無法復原）", self._ask_wipe)
        wipe.setObjectName("danger")
        row2.addWidget(wipe)
        lay.addLayout(row2)

        if not embedded:
            close = _btn("關閉", "關閉這個視窗", self.accept)
            close.setDefault(True)
            lay.addWidget(close, alignment=Qt.AlignRight)
        lay.addStretch(1)

    def _open_notices(self):
        try:
            from core.runtime_paths import runtime_base_dir
            p = runtime_base_dir() / "THIRD_PARTY_NOTICES.md"
            if p.exists():
                os.startfile(str(p))  # type: ignore[attr-defined]
                return
        except Exception:
            pass
        QMessageBox.information(self, "第三方授權聲明", "找不到 THIRD_PARTY_NOTICES.md，請到官網下載頁查看。")

    def _open_data_folder(self):
        try:
            from core.runtime_paths import user_data_root
            os.startfile(str(user_data_root()))  # type: ignore[attr-defined]
        except Exception as e:
            QMessageBox.warning(self, "開啟失敗", str(e))

    def _ask_wipe(self):
        from core import user_data_wipe
        p = user_data_wipe.plan()
        extra = ""
        if p["legacy_leftovers"]:
            extra = ("\n\n另外，程式資料夾裡還有舊版留下的個人資料，請在結束後自行刪除：\n"
                     + "\n".join(p["legacy_leftovers"]))
        msg = (f"將刪除這個資料夾裡的所有內容：\n{p['root']}\n\n"
               "包含：設定、API 金鑰、記憶、對話與活動紀錄、學到的軟體操作、技能。\n"
               "刪除後無法復原。Syntra 會先結束，結束後才開始刪除。"
               "\n（存在你自己 Google Drive 的備份、以及模型服務商那邊的紀錄不會被刪，需要到各服務自行刪除。）"
               + extra + "\n\n確定要刪除嗎？")
        box = QMessageBox(QMessageBox.Warning, "刪除我的所有資料", msg, QMessageBox.Yes | QMessageBox.Cancel, self)
        box.setDefaultButton(QMessageBox.Cancel)
        box.button(QMessageBox.Yes).setText("刪除並結束 Syntra")
        box.button(QMessageBox.Cancel).setText("取消")
        if box.exec_() != QMessageBox.Yes:
            return
        res = user_data_wipe.schedule_after_exit()
        if not res.get("ok"):
            QMessageBox.warning(self, "沒有刪除", res.get("error") or "無法刪除")
            return
        if not self._embedded:
            self.accept()
        if self._on_wipe_confirmed:
            self._on_wipe_confirmed()
