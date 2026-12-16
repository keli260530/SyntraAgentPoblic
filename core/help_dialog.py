# -*- coding: utf-8 -*-
"""
API Key 智慧接入與管理完整說明指南（支援 5 語系：zh_TW / zh_CN / en / ja / ko）
對應 API 管理介面右上角「❓ 接入說明」與 Windows 標題列「?」按鈕。
"""
import webbrowser
from typing import Dict, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
)

from core.i18n import i18n

GUIDE_API_URL = "https://syntraagent.keli260530.workers.dev/guide#api-providers"
GUIDE_OLLAMA_URL = "https://syntraagent.keli260530.workers.dev/guide"
HARDWARE_ADVISOR_URL = "https://syntraagent.keli260530.workers.dev/hardware"


def _build_provider_table_html(lang: str) -> str:
    headers = {
        "zh_TW": ("廠商 / 服務", "Key 特徵 / 端點", "特色與常見模型"),
        "zh_CN": ("厂商 / 服务", "Key 特征 / 端点", "特色与常见模型"),
        "en": ("Provider", "Key Prefix / Endpoint", "Highlights & Models"),
        "ja": ("プロバイダー", "キー形式 / エンドポイント", "特徴・主なモデル"),
        "ko": ("제공업체", "키 접두사 / 엔드포인트", "특징 및 주요 모델"),
    }.get(lang, ("廠商 / 服務", "Key 特徵 / 端點", "特色與常見模型"))

    rows = [
        ("Google Gemini (AI Studio)", "AIzaSy...", "Gemini 2.5 Pro / Flash（有免費額度、多模態強）"),
        ("OpenRouter", "sk-or-v1-...", "單一金鑰聚合數百款模型（含免費端點與自動備援）"),
        ("OpenAI", "sk-proj-... / sk-...", "GPT-4.1 / GPT-5 / o3 / o4-mini 系列"),
        ("Anthropic Claude", "sk-ant-...", "Claude Sonnet / Opus（長文推理與程式設計強）"),
        ("Groq", "gsk_...", "極速推論 Llama / Qwen / DeepSeek（具免費方案）"),
        ("Cerebras", "csk-...", "超高吞吐推論引擎（適合快速路由與即時回應）"),
        ("NVIDIA AI (NIM)", "nvapi-...", "免費開發者試用額度，提供多款開源旗艦模型"),
        ("Cohere", "（官方 Trial / Prod Key）", "Command A / R+（多語系檢索與 RAG 表現佳）"),
        ("Mistral AI", "（官方 API Key）", "Mistral Large / Codestral（歐洲合規、程式強）"),
        ("DeepSeek", "sk-... (32位十六進位)", "DeepSeek Chat / Reasoner（高性價比）"),
        ("本機 Ollama / LocalAI", "http://127.0.0.1:11434", "完全離線免 API Key，選擇模型時自動喚醒 ollama serve"),
    ]
    tr_html = "".join(
        f"<tr style='border-bottom:1px solid rgba(255,255,255,0.06);'>"
        f"<td style='padding:5px 6px;'><b>{p}</b></td>"
        f"<td style='padding:5px 6px;'><code>{k}</code></td>"
        f"<td style='padding:5px 6px;'>{d}</td></tr>"
        for p, k, d in rows
    )
    return (
        "<table style='width:100%; border-collapse:collapse; margin-top:8px; font-size:12px; color:#cbd5e1;'>"
        f"<tr style='border-bottom:1px solid rgba(255,255,255,0.12); color:#94a3b8; text-align:left;'>"
        f"<th style='padding:4px 6px;'>{headers[0]}</th>"
        f"<th style='padding:4px 6px;'>{headers[1]}</th>"
        f"<th style='padding:4px 6px;'>{headers[2]}</th></tr>"
        f"{tr_html}</table>"
    )


HELP_HTML_BY_LANG: Dict[str, str] = {
    "zh_TW": f"""
<div style="font-family:'Segoe UI','Microsoft JhengHei',sans-serif; color:#f1f5f9; line-height:1.65; font-size:13px;">
    <h2 style="color:#60a5fa; margin-bottom:6px; font-size:18px;">🔑 API Key 智慧接入與模型管理完整指南</h2>
    <p style="color:#94a3b8; margin-bottom:12px;">
        Syntra 支援 <b>9 大雲端 API 供應商 + DeepSeek + 本機 Ollama</b>，具備金鑰特徵自動辨識、多組金鑰冷卻備援、短額度保護與嚴格指定模型鎖定。<br>
        📖 完整圖文申請與防爆帳教學請見官網：<a href="{GUIDE_API_URL}" style="color:#38bdf8;">9 大 API 申請教學</a> ｜
        <a href="{GUIDE_OLLAMA_URL}" style="color:#38bdf8;">地端 Ollama 安裝指南</a> ｜
        <a href="{HARDWARE_ADVISOR_URL}" style="color:#38bdf8;">硬體與模型推薦</a>
    </p>

    <div style="background:#161922; border-left:3px solid #38bdf8; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#38bdf8; font-size:14px;">一、3 秒快速接入（貼上即辨識）</strong>
        <ol style="margin-top:6px; padding-left:18px; color:#cbd5e1;">
            <li>在「<b>🔑 貼上 API Key</b>」欄位貼上金鑰（例如 <code>AIzaSy...</code>、<code>sk-or-v1-...</code>、<code>gsk_...</code>）。</li>
            <li>系統會自動判斷廠商並帶入建議名稱與預設模型，你也可以自由改名（例如 <code>主力 Gemini</code>、<code>備援 Groq</code>）。</li>
            <li>點擊「<b>⚡ 測試連線</b>」確認亮綠燈，再按「<b>💾 儲存這組 API Key</b>」即完成。</li>
        </ol>
    </div>

    <div style="background:#161922; border-left:3px solid #22c55e; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#22c55e; font-size:14px;">二、支援廠商與金鑰特徵總覽</strong>
        {_build_provider_table_html("zh_TW")}
    </div>

    <div style="background:#161922; border-left:3px solid #818cf8; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#818cf8; font-size:14px;">三、智慧自動路由 vs. 鎖定指定模型 &amp; 多金鑰冷卻</strong>
        <ul style="margin-top:6px; padding-left:18px; color:#cbd5e1;">
            <li><b>🤖 智慧自動路由</b>：依任務難度自動匹配最合適的模型；若某組金鑰觸發限流 (HTTP 429)，系統會自動將該端點降權冷卻並無縫切到其他可用金鑰。</li>
            <li><b>🔒 鎖定指定模型</b>：在主畫面模型選單手動指定某一模型時，Syntra 會嚴格鎖定該模型，絕不偷偷換成其他模型。</li>
            <li><b>💰 短額度預算保護</b>：可在「設定 → 常規」開啟最少回覆長度保護，避免餘額不足時輸出被攔腰截斷。</li>
        </ul>
    </div>

    <div style="background:#161922; border-left:3px solid #f59e0b; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#f59e0b; font-size:14px;">四、「進階網路選項 (Base URL)」何時才需要填？</strong>
        <p style="margin-top:6px; color:#cbd5e1;">
            <b>使用各家官方金鑰時請直接留空！</b>僅在使用自架 OneAPI / NewAPI 中轉站、企業代理伺服器，或自訂本機 Ollama / LM Studio 位址時才需展開填寫。
        </p>
    </div>

    <div style="background:#161922; border-left:3px solid #ec4899; padding:10px 14px; margin-bottom:6px; border-radius:4px;">
        <strong style="color:#ec4899; font-size:14px;">五、安全性與常見錯誤排查</strong>
        <ul style="margin-top:6px; padding-left:18px; color:#cbd5e1;">
            <li><b>本機加密保存</b>：所有 API Key 僅存於你電腦的受保護設定區，絕不會上傳至 Syntra 伺服器。</li>
            <li><b>HTTP 401 / 403</b>：金鑰複製不完整或專案未啟用該 API；<b>HTTP 429</b>：免費/付費配額達到上限（建議多加一組免費備援金鑰，如 Groq / OpenRouter）。</li>
        </ul>
    </div>
</div>
""",
    "zh_CN": f"""
<div style="font-family:'Segoe UI','Microsoft YaHei',sans-serif; color:#f1f5f9; line-height:1.65; font-size:13px;">
    <h2 style="color:#60a5fa; margin-bottom:6px; font-size:18px;">🔑 API Key 智能接入与模型管理完整指南</h2>
    <p style="color:#94a3b8; margin-bottom:12px;">
        Syntra 支持 <b>9 大云端 API 提供商 + DeepSeek + 本地 Ollama</b>，具备密钥特征自动识别、多密钥冷却容灾、短额度保护与指定模型严格锁定。<br>
        📖 完整图文申请教程请见官网：<a href="{GUIDE_API_URL}" style="color:#38bdf8;">9 大 API 申请教程</a> ｜
        <a href="{GUIDE_OLLAMA_URL}" style="color:#38bdf8;">本地 Ollama 安装指南</a> ｜
        <a href="{HARDWARE_ADVISOR_URL}" style="color:#38bdf8;">硬件与模型推荐</a>
    </p>
    <div style="background:#161922; border-left:3px solid #38bdf8; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#38bdf8; font-size:14px;">一、3 秒快速接入</strong>
        <ol style="margin-top:6px; padding-left:18px; color:#cbd5e1;">
            <li>在「<b>🔑 粘贴 API Key</b>」栏粘贴密钥（如 <code>AIzaSy...</code>、<code>sk-or-v1-...</code>、<code>gsk_...</code>）。</li>
            <li>系统自动识别厂商并填充默认模型，支持自定义名称。</li>
            <li>点击「<b>⚡ 测试连接</b>」确认通过，再点击「<b>💾 保存</b>」即可生效。</li>
        </ol>
    </div>
    <div style="background:#161922; border-left:3px solid #22c55e; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#22c55e; font-size:14px;">二、支持厂商与密钥特征总览</strong>
        {_build_provider_table_html("zh_CN")}
    </div>
    <div style="background:#161922; border-left:3px solid #818cf8; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#818cf8; font-size:14px;">三、智能路由、容灾冷却与进阶级网络选项</strong>
        <ul style="margin-top:6px; padding-left:18px; color:#cbd5e1;">
            <li><b>自动容灾冷却</b>：触发 HTTP 429 限流时自动冷却该节点并切换至其他可用密钥。</li>
            <li><b>官方密钥无需填写 Base URL</b>：仅自建 OneAPI / NewAPI 中转或自定义 Ollama 端口时展开填写。</li>
            <li><b>本地安全存储</b>：密钥仅保存在你的电脑本地，绝不上传云端。</li>
        </ul>
    </div>
</div>
""",
    "en": f"""
<div style="font-family:'Segoe UI',sans-serif; color:#f1f5f9; line-height:1.65; font-size:13px;">
    <h2 style="color:#60a5fa; margin-bottom:6px; font-size:18px;">🔑 API Key &amp; Model Management Complete Guide</h2>
    <p style="color:#94a3b8; margin-bottom:12px;">
        Syntra supports <b>9 major cloud API providers + DeepSeek + local Ollama</b> with automatic prefix detection, multi-key cooldown failover, and strict model locking.<br>
        📖 Step-by-step setup guides: <a href="{GUIDE_API_URL}" style="color:#38bdf8;">9-Provider API Guide</a> |
        <a href="{GUIDE_OLLAMA_URL}" style="color:#38bdf8;">Local Ollama Guide</a> |
        <a href="{HARDWARE_ADVISOR_URL}" style="color:#38bdf8;">Hardware Advisor</a>
    </p>
    <div style="background:#161922; border-left:3px solid #38bdf8; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#38bdf8; font-size:14px;">1. 3-Second Quick Setup</strong>
        <ol style="margin-top:6px; padding-left:18px; color:#cbd5e1;">
            <li>Paste your key into <b>Paste API Key</b> (e.g. <code>AIzaSy...</code>, <code>sk-or-v1-...</code>, <code>gsk_...</code>).</li>
            <li>Syntra auto-detects the provider and recommends models. Rename it freely if you have multiple keys.</li>
            <li>Click <b>Test Connection</b>, confirm green status, and click <b>Save</b>.</li>
        </ol>
    </div>
    <div style="background:#161922; border-left:3px solid #22c55e; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#22c55e; font-size:14px;">2. Supported Providers &amp; Key Formats</strong>
        {_build_provider_table_html("en")}
    </div>
    <div style="background:#161922; border-left:3px solid #818cf8; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#818cf8; font-size:14px;">3. Auto Routing, Failover &amp; Advanced Base URL</strong>
        <ul style="margin-top:6px; padding-left:18px; color:#cbd5e1;">
            <li><b>Cooldown Failover</b>: When a key hits HTTP 429 rate limits, Auto Router cools it down and switches to healthy backup keys automatically.</li>
            <li><b>Leave Base URL empty for official keys</b>: Only expand Advanced Network Options for self-hosted proxies (OneAPI/NewAPI) or custom Ollama endpoints.</li>
            <li><b>Local-only storage</b>: All keys stay encrypted on your machine and are never uploaded to Syntra servers.</li>
        </ul>
    </div>
</div>
""",
    "ja": f"""
<div style="font-family:'Segoe UI','Yu Gothic UI',sans-serif; color:#f1f5f9; line-height:1.65; font-size:13px;">
    <h2 style="color:#60a5fa; margin-bottom:6px; font-size:18px;">🔑 API キー接続・モデル管理 完全ガイド</h2>
    <p style="color:#94a3b8; margin-bottom:12px;">
        Syntra は <b>9 大クラウド API + DeepSeek + ローカル Ollama</b> に対応し、キー自動判別・レート制限時の自動切替・指定モデル固定を備えています。<br>
        📖 公式詳細ガイド：<a href="{GUIDE_API_URL}" style="color:#38bdf8;">9 大 API 取得ガイド</a> ｜
        <a href="{GUIDE_OLLAMA_URL}" style="color:#38bdf8;">ローカル Ollama 導入ガイド</a> ｜
        <a href="{HARDWARE_ADVISOR_URL}" style="color:#38bdf8;">PC スペック診断</a>
    </p>
    <div style="background:#161922; border-left:3px solid #38bdf8; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#38bdf8; font-size:14px;">1. 3 秒クイック設定</strong>
        <ol style="margin-top:6px; padding-left:18px; color:#cbd5e1;">
            <li>API キー欄にキーを貼り付けます（例：<code>AIzaSy...</code>、<code>sk-or-v1-...</code>、<code>gsk_...</code>）。</li>
            <li>プロバイダーと推奨モデルが自動判定されます。識別しやすい名前に自由に変更できます。</li>
            <li>「接続テスト」で成功を確認し、保存をクリックすれば完了です。</li>
        </ol>
    </div>
    <div style="background:#161922; border-left:3px solid #22c55e; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#22c55e; font-size:14px;">2. 対応プロバイダー一覧</strong>
        {_build_provider_table_html("ja")}
    </div>
    <div style="background:#161922; border-left:3px solid #818cf8; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#818cf8; font-size:14px;">3. 自動フェイルオーバーと詳細ネットワーク設定</strong>
        <ul style="margin-top:6px; padding-left:18px; color:#cbd5e1;">
            <li><b>クールダウン自動切替</b>：HTTP 429 制限時は自動で予備キーへ切り替わります。</li>
            <li><b>公式キーは Base URL 空欄で OK</b>：自作プロキシやカスタム Ollama ポート使用時のみ入力してください。</li>
            <li><b>ローカル保存</b>：すべてのキーはお使いの PC 内にのみ保存されます。</li>
        </ul>
    </div>
</div>
""",
    "ko": f"""
<div style="font-family:'Segoe UI','Malgun Gothic',sans-serif; color:#f1f5f9; line-height:1.65; font-size:13px;">
    <h2 style="color:#60a5fa; margin-bottom:6px; font-size:18px;">🔑 API 키 스마트 연동 및 모델 관리 가이드</h2>
    <p style="color:#94a3b8; margin-bottom:12px;">
        Syntra는 <b>9대 클라우드 API + DeepSeek + 로컬 Ollama</b>를 지원하며, 키 형식 자동 인식·다중 키 쿨다운 자동 전환·모델 고정 기능을 제공합니다.<br>
        📖 공식 상세 가이드: <a href="{GUIDE_API_URL}" style="color:#38bdf8;">9대 API 발급 가이드</a> |
        <a href="{GUIDE_OLLAMA_URL}" style="color:#38bdf8;">로컬 Ollama 설치 가이드</a> |
        <a href="{HARDWARE_ADVISOR_URL}" style="color:#38bdf8;">PC 사양 추천</a>
    </p>
    <div style="background:#161922; border-left:3px solid #38bdf8; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#38bdf8; font-size:14px;">1. 3초 빠른 연동</strong>
        <ol style="margin-top:6px; padding-left:18px; color:#cbd5e1;">
            <li>API 키 입력란에 키를 붙여넣습니다(예: <code>AIzaSy...</code>, <code>sk-or-v1-...</code>, <code>gsk_...</code>).</li>
            <li>제공업체와 추천 모델이 자동으로 채워지며, 원하는 이름으로 변경할 수 있습니다.</li>
            <li>「연결 테스트」로 정상 여부를 확인한 뒤 저장을 누르면 완료됩니다.</li>
        </ol>
    </div>
    <div style="background:#161922; border-left:3px solid #22c55e; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#22c55e; font-size:14px;">2. 지원 제공업체 및 키 형식</strong>
        {_build_provider_table_html("ko")}
    </div>
    <div style="background:#161922; border-left:3px solid #818cf8; padding:10px 14px; margin-bottom:12px; border-radius:4px;">
        <strong style="color:#818cf8; font-size:14px;">3. 자동 전환 및 고급 네트워크 옵션</strong>
        <ul style="margin-top:6px; padding-left:18px; color:#cbd5e1;">
            <li><b>자동 쿨다운 전환</b>: HTTP 429 한도 초과 시 자동으로 예비 키로 전환됩니다.</li>
            <li><b>공식 키는 Base URL 비워두기</b>: 자체 프록시(OneAPI/NewAPI)나 사용자 지정 Ollama 포트일 때만 입력하세요.</li>
            <li><b>로컬 보안 저장</b>: 모든 키는 사용자 PC에만 저장되며 외부 서버로 전송되지 않습니다.</li>
        </ul>
    </div>
</div>
""",
}

# 向後相容預設匯出
HELP_HTML = HELP_HTML_BY_LANG["zh_TW"]

_DIALOG_CHROME: Dict[str, Dict[str, str]] = {
    "zh_TW": {
        "title": "❓ API Key 智慧接入與管理 — 完整說明指南",
        "btn_web": "🌐 開啟官網完整圖文教學",
        "btn_close": "我知道了，關閉說明",
    },
    "zh_CN": {
        "title": "❓ API Key 智能接入与管理 — 完整说明指南",
        "btn_web": "🌐 打开官网完整图文教程",
        "btn_close": "我知道了，关闭说明",
    },
    "en": {
        "title": "❓ API Key & Model Setup — Complete Guide",
        "btn_web": "🌐 Open Official Web Guide",
        "btn_close": "Got it, Close",
    },
    "ja": {
        "title": "❓ API キー接続と管理 — 完全ガイド",
        "btn_web": "🌐 公式 Web ガイドを開く",
        "btn_close": "閉じる",
    },
    "ko": {
        "title": "❓ API 키 연동 및 관리 — 전체 가이드",
        "btn_web": "🌐 공식 웹 가이드 열기",
        "btn_close": "확인, 닫기",
    },
}


def get_api_help_html(lang: Optional[str] = None) -> str:
    code = lang or i18n.get_language()
    return HELP_HTML_BY_LANG.get(code) or HELP_HTML_BY_LANG["zh_TW"]


class ApiHelpDialog(QDialog):
    """展示 API Key 接入與設定的 5 語系完整圖文說明指南。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        lang = i18n.get_language()
        chrome = _DIALOG_CHROME.get(lang) or _DIALOG_CHROME["zh_TW"]
        self.setWindowTitle(chrome["title"])

        target_w, target_h = 740, 620
        try:
            screen = self.screen() or QApplication.primaryScreen()
            if screen is not None:
                avail = screen.availableGeometry()
                target_w = min(target_w, max(520, int(avail.width() * 0.82)))
                target_h = min(target_h, max(440, int(avail.height() * 0.82)))
        except Exception:
            pass
        self.resize(target_w, target_h)

        self.setStyleSheet("""
            QDialog {
                background-color: #0e1015;
                color: #f1f5f9;
            }
            QPushButton {
                background-color: #1e2230;
                color: #f1f5f9;
                border: 1px solid rgba(255, 255, 255, 0.12);
                border-radius: 8px;
                padding: 7px 16px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: #283044;
                border-color: #60a5fa;
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 16)
        layout.setSpacing(12)

        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.setHtml(get_api_help_html(lang))
        browser.setStyleSheet(
            "background-color: #11141d; border: 1px solid rgba(255,255,255,0.08); "
            "border-radius: 8px; padding: 12px;"
        )
        layout.addWidget(browser)

        btn_row = QHBoxLayout()
        btn_web = QPushButton(chrome["btn_web"])
        btn_web.setCursor(Qt.PointingHandCursor)
        btn_web.clicked.connect(lambda: webbrowser.open(GUIDE_API_URL))
        btn_row.addWidget(btn_web)
        btn_row.addStretch()
        btn_close = QPushButton(chrome["btn_close"])
        btn_close.setCursor(Qt.PointingHandCursor)
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        layout.addLayout(btn_row)
