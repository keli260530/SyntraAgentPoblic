# Syntra · Windows 多代理研發協作與本機安全工作台 / Multi-Agent Windows Workspace

<p align="center">
  <strong><a href="#繁體中文">🇹🇼 繁體中文介紹</a></strong> ·
  <strong><a href="#english">🇺🇸 English Documentation</a></strong>
</p>

<p align="center">
  <a href="https://syntraagent.keli260530.workers.dev/">官方網站 Website</a> ·
  <a href="https://syntraagent.keli260530.workers.dev/download.html">下載與 SHA-256 Downloads</a> ·
  <a href="https://syntraagent.keli260530.workers.dev/#hardware-advisor">硬體模型評估 Hardware Advisor</a> ·
  <a href="https://syntraagent.keli260530.workers.dev/#mcp-hub">推薦開源 MCP Hub</a> ·
  <a href="https://syntraagent.keli260530.workers.dev/#skill-hub">推薦開源 Skill Hub</a>
</p>

---

<a id="繁體中文"></a>

## 🇹🇼 繁體中文介紹

**Syntra** 是一套以 **MIT License** 開源的 Windows 10 / 11 (x64) 桌面多代理協作與研發輔助工作台，結合多代理畫布、不搶焦點背景監督、Windows UI Automation、本機隔離沙箱，以及開放的 **MCP Server** 與 **`SKILL.md`** 技能生態。

> **BYOM / BYOK（自帶模型與金鑰）**：本倉庫僅提供開源桌面主程式與工具鏈，**不包含任何 AI 模型權重、推論引擎或 API Key**。可搭配本機 [Ollama](https://ollama.com/) 100% 離線執行，或自行於「API Key 接入管理」填入 Gemini / OpenAI / Anthropic / DeepSeek / OpenRouter 等相容端點（以 Windows DPAPI 本機加密儲存，零遙測上傳）。
>
> **授權邊界**：主程式核心採 **MIT License** 開源（詳見 [`LICENSE`](./LICENSE) 與 [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md)）。官方獨立選配之進階安全防護套件（如 Security Shield DLC）屬閉源商業授權，不包含於本公開倉庫。

### ✨ 核心功能與架構

1. **多模型智慧路由與本機離線推論**（`core/api_manager.py`, `core/model_router.py`, `core/llm_client.py`）
   - 支援本機 Ollama 自動掃描與 OpenAI / Anthropic 相容端點，具備串流輸出、原生 Tool Calling 與節點健康度冷卻備援。
   - 不確定電腦適合哪款本機模型？可直接前往官網 [本機硬體規格評估](https://syntraagent.keli260530.workers.dev/#hardware-advisor)。
2. **多代理協作畫布與背景研發監督**（`core/agent_team.py`, `core/supervisor.py`）
   - 支援主／子代理平行派工與自由縮放畫布；背景透過 Win32 `PrintWindow` 檢查開發視窗並以無視窗模式執行測試，連續卡關自動熔斷並通知。
3. **零閃爍擷取、UI Automation 與免打擾保護**（`core/wgc_capture.py`, `core/accessibility_engine.py`, `core/context_guard.py`）
   - 優先使用 `Windows.Graphics.Capture` 搭配 UIA 控件樹精準操作；自動感測全螢幕遊戲、影音播放與鍵鼠輸入狀態，絕不搶焦點打斷工作。
4. **透明可控的本機安全防線**（`core/security_guard.py`, `core/sandbox_executor.py`, `core/command_policy.py`）
   - 高風險指令與交易付款操作強制攔截審批（支援桌面與 Discord PIN 碼核准），截圖前自動塗黑密碼管理器與網銀視窗。
   - 內建 Windows Job Object 資源隔離沙箱（記憶體／子行程上限＋環境變數脫敏）與全域緊急中止熱鍵 `Ctrl + Alt + Q`。
5. **開放 MCP 與 `SKILL.md` 技能生態**（`core/mcp_client.py`, `core/mcp_skill_manager.py`）
   - 原生相容標準 MCP Server（`Documents\Syntra\data\mcp_servers.json`）與漸進式載入 `SKILL.md`（`Documents\Syntra\skills\`）。
   - 前往官網 [推薦 MCP 專區](https://syntraagent.keli260530.workers.dev/#mcp-hub) 與 [推薦 Skill 專區](https://syntraagent.keli260530.workers.dev/#skill-hub)，依 GitHub 星數與本機硬體相容度一鍵匯出 PowerShell 安裝腳本。

### 🚀 快速安裝與啟動

- **方式 1（推薦，免安裝 Python）**：前往 [GitHub Releases](https://github.com/keli260530/SyntraAgentPoblic/releases) 或 [官方下載頁](https://syntraagent.keli260530.workers.dev/download.html) 下載 `Syntra_Setup.exe`，核對 SHA-256 後雙擊安裝。
- **方式 2（原始碼一鍵部署）**：
  ```powershell
  git clone https://github.com/keli260530/SyntraAgentPoblic.git
  cd SyntraAgentPoblic
  # 雙擊「一鍵安裝_Syntra.bat」，或手動執行：
  pip install -r requirements.txt
  python desktop_app.py
  ```
- **靜默常駐系統列**：`python desktop_app.py --tray`
- **無介面背景服務（Headless CLI）**：`python syntra_headless.py serve`

---

<a id="english"></a>

## 🇺🇸 English Documentation

**Syntra** is a local-first, **MIT-licensed** Windows 10 / 11 (x64) multi-agent desktop workspace built for developers and power users. It combines a multi-agent collaboration canvas, non-intrusive background IDE supervision, Windows UI Automation, local sandbox isolation, and open **MCP Server** & **`SKILL.md`** extensibility.

> **BYOM / BYOK (Bring Your Own Model & Keys)**: This repository ships only the open-source desktop application and toolchain—**no bundled AI model weights, inference engines, or API keys**. Run 100% offline with local [Ollama](https://ollama.com/), or connect your own Gemini / OpenAI / Anthropic / DeepSeek / OpenRouter compatible endpoints (stored locally via Windows DPAPI encryption with zero telemetry).
>
> **License Boundary**: The core Syntra application is open-sourced under the [MIT License](./LICENSE) (see [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md)). Optional first-party commercial extensions (such as the Security Shield DLC) are distributed separately under proprietary licenses and are excluded from this public repository.

### ✨ Key Features & Architecture

1. **Multi-Provider Model Routing & Offline Local LLMs** (`core/api_manager.py`, `core/model_router.py`, `core/llm_client.py`)
   - Auto-discovers local Ollama instances and supports OpenAI / Anthropic compatible APIs with streaming responses, native tool calling, and automatic health-aware fallback routing.
   - Check which local Ollama models fit your PC using the [Local Hardware & Model Advisor](https://syntraagent.keli260530.workers.dev/#hardware-advisor).
2. **Multi-Agent Canvas & Background IDE Supervision** (`core/agent_team.py`, `core/supervisor.py`)
   - Dispatch parallel tasks across multiple agents on a zoomable canvas; inspect IDE windows in the background via Win32 `PrintWindow` and run silent test verification with automatic circuit-breaker alerts after repeated failures.
3. **Zero-Flicker Capture, UI Automation & Do-Not-Disturb Guard** (`core/wgc_capture.py`, `core/accessibility_engine.py`, `core/context_guard.py`)
   - Uses `Windows.Graphics.Capture` and native Windows UI Automation (`IUIAutomation`) for reliable control interaction, while automatically yielding focus whenever you are gaming, watching fullscreen video, or actively typing.
4. **Transparent Local Security & Sandboxed Execution** (`core/security_guard.py`, `core/sandbox_executor.py`, `core/command_policy.py`)
   - Blocks high-risk commands and financial/checkout actions behind explicit approval gates (desktop & Discord PIN verification) and automatically masks password managers and banking windows before capture.
   - Executes untrusted scripts inside a Windows Job Object resource sandbox (memory/process caps + environment secret scrubbing) with a global emergency kill switch (`Ctrl + Alt + Q`).
5. **Open MCP & `SKILL.md` Ecosystem** (`core/mcp_client.py`, `core/mcp_skill_manager.py`)
   - Natively supports standard MCP Servers (`Documents\Syntra\data\mcp_servers.json`) and progressive-disclosure `SKILL.md` packages (`Documents\Syntra\skills\`).
   - Browse the [Recommended Open-Source MCP Hub](https://syntraagent.keli260530.workers.dev/#mcp-hub) and [Recommended Open-Source Skill Hub](https://syntraagent.keli260530.workers.dev/#skill-hub) with GitHub star rankings, hardware compatibility checks, and one-click PowerShell setup scripts.

### 🚀 Quick Start

- **Option 1 — Windows One-Click Installer (Recommended, No Python Required)**:
  Download `Syntra_Setup.exe` from [GitHub Releases](https://github.com/keli260530/SyntraAgentPoblic/releases) or the [Official Download Page](https://syntraagent.keli260530.workers.dev/download.html), optionally verify the official SHA-256 checksum, and run the installer.
- **Option 2 — Run from Source**:
  ```powershell
  git clone https://github.com/keli260530/SyntraAgentPoblic.git
  cd SyntraAgentPoblic
  # Double-click "一鍵安裝_Syntra.bat", or install manually:
  pip install -r requirements.txt
  python desktop_app.py
  ```
- **System Tray Mode**: `python desktop_app.py --tray`
- **Headless CLI Server**: `python syntra_headless.py serve`
