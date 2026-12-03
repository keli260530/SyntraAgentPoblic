# Syntra · Windows 多代理研發協作與本機安全工作台（MIT 開源）

> **English summary below** · [官方網站 Official Website](https://syntraagent.keli260530.workers.dev/) · [下載與 SHA-256 校驗](https://syntraagent.keli260530.workers.dev/download.html) · [硬體模型評估](https://syntraagent.keli260530.workers.dev/#hardware-advisor) · [推薦開源 MCP 專區](https://syntraagent.keli260530.workers.dev/#mcp-hub) · [推薦開源 Skill 專區](https://syntraagent.keli260530.workers.dev/#skill-hub)

Syntra 是一套以 **MIT License** 開源的 Windows 10 / 11 (x64) 桌面多代理協作工具，結合多代理畫布、不搶焦點背景研發監督、Windows UI Automation、本機隔離沙箱，以及開放的 **MCP Server** 與 **`SKILL.md`** 生態支援。

> **BYOM / BYOK（自帶模型與金鑰）**：本倉庫僅包含開源桌面主程式與工具鏈，**不包含任何 AI 模型權重、推論引擎或 API Key**。可完全離線搭配本機 [Ollama](https://ollama.com/) 執行，或自行於「API Key 接入管理」填入 Gemini / OpenAI / Anthropic / OpenRouter 等相容端點（以 Windows DPAPI 本機加密儲存，零遙測上傳）。
>
> **授權邊界**：主程式核心採 **MIT License** 開源（詳見 [`LICENSE`](./LICENSE) 與 [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md)）。官方選配之進階安全防護套件（如 Security Shield DLC）屬獨立閉源商業授權，不包含於本公開倉庫。

---

## ✨ 核心特色

1. **多模型智慧路由與本機離線推論**（`core/api_manager.py`, `core/model_router.py`, `core/llm_client.py`）
   - 支援本機 Ollama 自動掃描與 OpenAI / Anthropic 相容端點串流輸出、原生 Tool Calling 與節點健康度冷卻備援。
   - 不確定自己電腦跑得動哪款本地模型？可直接使用官網 [本機硬體規格評估](https://syntraagent.keli260530.workers.dev/#hardware-advisor)。
2. **多代理協作畫布與背景研發監督**（`core/agent_team.py`, `core/supervisor.py`）
   - 支援主／子代理平行派工與自由縮放畫布；背景透過 Win32 `PrintWindow` 檢查開發視窗並以無視窗模式執行測試，連續 3 次卡關自動熔斷並通知。
3. **零閃爍擷取、UI Automation 與免打擾保護**（`core/wgc_capture.py`, `core/accessibility_engine.py`, `core/context_guard.py`）
   - 優先使用 `Windows.Graphics.Capture` 搭配 UIA 控件樹操作；自動感測全螢幕遊戲、影音播放與鍵鼠輸入狀態，絕不搶焦點打斷工作。
4. **透明可控的本機安全防線**（`core/security_guard.py`, `core/sandbox_executor.py`, `core/command_policy.py`）
   - 高風險指令與交易付款操作強制攔截審批（支援桌面與 Discord PIN 碼核准）、截圖前自動塗黑密碼管理器與網銀視窗。
   - 內建 Windows Job Object 資源隔離沙箱（記憶體／子行程上限＋環境變數脫敏）與全域緊急中止熱鍵 `Ctrl + Alt + Q`。
5. **開放 MCP 與 `SKILL.md` 技能生態**（`core/mcp_client.py`, `core/mcp_skill_manager.py`）
   - 支援標準 MCP Server（`Documents\Syntra\data\mcp_servers.json`）與漸進式載入 `SKILL.md`（`Documents\Syntra\skills\`）。
   - 可前往官網 [推薦 MCP 專區](https://syntraagent.keli260530.workers.dev/#mcp-hub) 與 [推薦 Skill 專區](https://syntraagent.keli260530.workers.dev/#skill-hub) 依 GitHub 星數與本機硬體相容度一鍵匯出安裝腳本。

---

## 🚀 快速安裝與啟動

### 方式 1：Windows 一鍵安裝包（推薦，免安裝 Python）
前往 [GitHub Releases](https://github.com/keli260530/SyntraAgentPoblic/releases) 或 [官方下載頁](https://syntraagent.keli260530.workers.dev/download.html) 下載 `Syntra_Setup.exe`，可搭配頁面上提供的 SHA-256 校驗碼驗證完整性後雙擊安裝。

### 方式 2：原始碼一鍵自動部署（建立隔離 `.venv`）
```powershell
git clone https://github.com/keli260530/SyntraAgentPoblic.git
cd SyntraAgentPoblic
# 雙擊根目錄「一鍵安裝_Syntra.bat」，或手動安裝：
pip install -r requirements.txt
python desktop_app.py
```

- **靜默常駐系統列**：`python desktop_app.py --tray`
- **無介面背景服務（Headless CLI）**：`python syntra_headless.py serve`

---

## 🌐 English Overview

**Syntra** is a local-first, **MIT-licensed** Windows 10/11 (x64) multi-agent desktop workspace with non-intrusive background IDE supervision, Windows UI Automation, Job Object sandbox isolation, and native **MCP Server** & **`SKILL.md`** extensibility.

- **Official Website & Loadout Workstation**: https://syntraagent.keli260530.workers.dev/
  - [Local Hardware & Ollama Model Advisor](https://syntraagent.keli260530.workers.dev/#hardware-advisor)
  - [Curated Open-Source MCP Hub (GitHub Stars)](https://syntraagent.keli260530.workers.dev/#mcp-hub)
  - [Curated Open-Source Agent Skill Hub (`SKILL.md`)](https://syntraagent.keli260530.workers.dev/#skill-hub)
- **Local-First & Zero Telemetry (BYOM / BYOK)**: No bundled AI model weights or API keys. Run 100% offline with Ollama or bring your own API keys stored locally via Windows DPAPI.
- **License Scope**: Core application is released under the [MIT License](./LICENSE). Optional first-party commercial DLC packages (e.g., Security Shield DLC) are distributed separately under proprietary licenses and are excluded from this repository.
- **Quick Start**: Download `Syntra_Setup.exe` from [Releases](https://github.com/keli260530/SyntraAgentPoblic/releases), or run `pip install -r requirements.txt && python desktop_app.py`.
