# -*- coding: utf-8 -*-
"""
core/task_orchestrator.py
=========================
語意任務拆分與自主工具分配調度器 (Semantic Task Orchestrator)
完全遵循 OOP 與 SOLID 原則：
1. 單一職責 (SRP)：專注於將使用者的自然語言提示詞拆解為結構化子任務，並自動分配最佳工具鏈。
2. API 語意優先 (LLM-driven Semantic Analysis)：直接調用大腦 LLM API 進行深度意圖解析與動態子任務生成，拒絕死板關鍵字規則。
3. 零使用者點擊 (Zero-Click Autonomy)：讓使用者僅需給出自然語言 Prompt，其餘環境感知、工具調度與驗證全自動完成。
"""
from dataclasses import dataclass, field
import datetime
import html
import json
import re
from typing import Any, Callable, Dict, List, Optional, Tuple


def loads_lenient_json(text: str) -> Any:
    """解析模型回的 JSON；模型常把 Windows 路徑的反斜線原樣寫進字串（C:\\Users\\…），
    第一次失敗時把不合法的跳脫補成 \\\\ 再解析一次（合法的 \\n、\\"、\\\\ 等保持不動）。"""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # 先把 Windows 路徑（磁碟機代號開頭的路徑、網路共用路徑）裡的反斜線全部補成 \\：
        # 不然 \U、\b、\n、\t 會被當成跳脫字元，路徑變成亂碼或直接解析失敗
        def _path(mm):
            return re.sub(r"\\{1,2}", lambda _m: "\\\\", mm.group(0))
        text = re.sub(r'(?<![A-Za-z])[A-Za-z]:(?:\\{1,2}[^\\"\s,}\]]+)+\\{0,2}', _path, text)

        def _fix(mm):
            nxt = mm.group(1)
            if nxt == "u":   # \u 後面一定要 4 位十六進位
                tail = mm.string[mm.end():mm.end() + 4]
                return mm.group(0) if re.fullmatch(r"[0-9a-fA-F]{4}", tail) else "\\\\" + nxt
            return mm.group(0) if nxt and nxt in '\\"/bfnrt' else "\\\\" + nxt
        return json.loads(re.sub(r"\\(.?)", _fix, text, flags=re.S))


@dataclass
class SubTask:
    """單一子任務資料模型"""
    step_id: int
    title: str
    description: str
    intent_phase: str  # PERCEPTION (環境感知/定位), EXECUTION (核心執行), VERIFICATION (驗證自檢), SYNTHESIS (結果整合)
    allocated_tools: List[str] = field(default_factory=list)
    status: str = "PENDING"  # PENDING, RUNNING, COMPLETED, FAILED, SKIPPED
    result_summary: str = ""
    started_at: Optional[str] = None
    completed_at: Optional[str] = None

    def start(self):
        self.status = "RUNNING"
        self.started_at = datetime.datetime.now().strftime("%H:%M:%S")

    def complete(self, summary: str = ""):
        self.status = "COMPLETED"
        self.completed_at = datetime.datetime.now().strftime("%H:%M:%S")
        if summary:
            self.result_summary = summary

    def fail(self, error_msg: str):
        self.status = "FAILED"
        self.completed_at = datetime.datetime.now().strftime("%H:%M:%S")
        self.result_summary = error_msg


@dataclass
class TaskPlan:
    """結構化任務總計畫"""
    plan_id: str
    user_prompt: str
    inferred_goal: str
    category: str
    subtasks: List[SubTask] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    is_completed: bool = False
    source: str = "LLM_API"  # LLM_API 或 HEURISTIC_FALLBACK
    intent_mode: str = "TASK"  # CHAT (一般對話免工具) 或 TASK (需派發工具任務)
    difficulty: str = "LOCAL_CAPABLE"  # LOCAL_CAPABLE (本地模型即可) 或 CLOUD_API_REQUIRED (複雜任務調用雲端強模 API)
    difficulty_level: int = 0  # 規劃 AI 判斷的難度等級 1 簡單／2 一般／3 複雜／4 高難；0＝沒判斷（路由用 difficulty 換算）
    task_type: str = ""  # 規劃 AI 判斷的任務類型 vision|reasoning|coding|agent|writing|fast|general；空＝沒判斷
    launch_target: str = ""  # RULE_APP_LAUNCH：使用者要開啟的軟體名稱
    long_running: bool = False  # AI 判斷：這個任務會很久沒有輸出（圖片／影片等），執行時不主動中止
    long_reason: str = ""
    recommended_tools: List[str] = field(default_factory=list)

    @property
    def current_subtask(self) -> Optional[SubTask]:
        for st in self.subtasks:
            if st.status in ("PENDING", "RUNNING"):
                return st
        return None

    def advance_with_tool_call(self, tool_name: str, tool_args: Dict[str, Any], tool_output: str):
        """根據工具執行結果自動推進子任務進度"""
        current = self.current_subtask
        if not current:
            return

        if current.status == "PENDING":
            current.start()

        clean_output = tool_output.strip()
        preview = clean_output[:120].replace("\n", " ") if clean_output else "執行完畢"
        
        # 若該工具屬於分配工具名單或無特別限制
        if tool_name in current.allocated_tools or len(current.allocated_tools) == 0:
            current.complete(f"[{tool_name}] {preview}")
        else:
            current.result_summary = f"[{tool_name}] 推進中"

        if all(st.status in ("COMPLETED", "SKIPPED") for st in self.subtasks):
            self.is_completed = True

    # 卡片上顯示的白話狀態（Qt QTextBrowser 不支援 flex，所以版面一律用 table）
    _STATUS_TEXT = {
        "PENDING": ("⚪", "還沒開始", "#8b949e"),
        "RUNNING": ("🟡", "進行中", "#fbbf24"),
        "COMPLETED": ("🟢", "完成", "#34d399"),
        "FAILED": ("🔴", "失敗", "#f87171"),
        "SKIPPED": ("⚫", "跳過", "#9ca3af"),
    }

    def to_html_card(self) -> str:
        """產出內嵌至聊天室的任務計畫卡片：白話標題 + 每步狀態，不顯示內部術語與工具名稱"""
        rows = []
        for idx, st in enumerate(self.subtasks, start=1):
            dot, label, color = self._STATUS_TEXT.get(st.status, ("⚪", st.status, "#8b949e"))
            result_line = ""
            if st.result_summary:
                result_line = (
                    f"<br><span style='font-size:11px;color:#8b949e;'>→ {html.escape(st.result_summary[:120])}</span>"
                )
            rows.append(
                "<tr>"
                f"<td width='26' valign='top' style='color:#c9d1d9;font-size:12.5px;'>{idx}.</td>"
                f"<td valign='top' style='color:#e6edf3;font-size:12.5px;'>{html.escape(st.title)}{result_line}</td>"
                f"<td width='86' align='right' valign='top' style='color:{color};font-size:11.5px;'>{dot} {label}</td>"
                "</tr>"
            )

        # 這張卡片在選模型之前就畫出來，只能說「優先哪一種」；實際用哪個模型會顯示在回覆上
        model_hint = "雲端大模型優先" if self.difficulty == "CLOUD_API_REQUIRED" else "本機模型優先（不適合時自動改用雲端）"
        planner_hint = "AI 規劃" if self.source == "LLM_API" else "內建規則規劃"
        return (
            "<table width='100%' cellspacing='0' cellpadding='4' "
            "style='background:#161b22;border:1px solid #30363d;margin:6px 0;'>"
            "<tr><td colspan='3' style='color:#58a6ff;font-weight:bold;font-size:13px;'>📋 我打算這樣做</td></tr>"
            f"<tr><td colspan='3' style='color:#c9d1d9;font-size:12px;'>你的要求：{html.escape(self.user_prompt.strip()[:200])}</td></tr>"
            f"{''.join(rows)}"
            f"<tr><td colspan='3' style='color:#6e7681;font-size:10.5px;'>{html.escape(self.category)} · {planner_hint} · 使用{model_hint}</td></tr>"
            "</table>"
        )

    def to_system_context(self) -> str:
        """生成供 LLM 遵守之結構化任務推進提示，確保大腦嚴格按步驟自主執行或自然對話回覆"""
        if self.intent_mode == "CHAT" or not self.subtasks:
            return (
                "### 【對話意圖參考：一般對話 / 知識問答或追問】\n"
                "💬 請優先承接上方對話歷史的自然語境直接以繁體中文回覆；"
                "若結合前文後發現使用者其實需要查即時資訊（如天氣、新聞、網頁）或操作系統工具，仍可直接呼叫對應工具完成。"
            )
        lines = [
            f"### 【自主任務拆解與調度指示 (難度評級: {self.difficulty})】",
            f"🎯 總目標：{self.inferred_goal}",
            "📋 系統已自動將使用者提示詞拆解為以下子任務，請依序自主推進工具調用，嚴禁要求使用者手動點擊或介入：",
        ]
        for st in self.subtasks:
            status_mark = "✔" if st.status == "COMPLETED" else ("▶" if st.status == "RUNNING" else "⏳")
            tools_str = f" [推薦工具: {', '.join(st.allocated_tools)}]" if st.allocated_tools else ""
            res_str = f" -> 已獲取結果: {st.result_summary[:80]}" if st.result_summary else ""
            lines.append(f"  {status_mark} 步驟 {st.step_id}: {st.title} ({st.intent_phase}){tools_str}{res_str}")
        
        cur = self.current_subtask
        if cur:
            tool_hint = f"（優先使用 `{cur.allocated_tools[0]}`）" if cur.allocated_tools else ""
            lines.append(f"\n👉 目前請立即執行「步驟 {cur.step_id}: {cur.title}」{tool_hint}，直接輸出對應的 ```tool_call 區塊！")
        else:
            lines.append("\n👉 所有子任務已完成，請進行最終成果整合回報！")
        return "\n".join(lines)


_COMPUTER_USE_KEYWORDS = (
    "操控", "操作電腦", "控制電腦", "操作我的電腦", "幫我操作", "自己操作", "模仿使用者", "模仿我",
    "像人一樣", "滑鼠", "鍵盤", "computer use", "computer-use", "電腦操作",
)


def is_computer_use_request(prompt: str) -> bool:
    """使用者要 agent 像人一樣用滑鼠鍵盤操作電腦（Claude computer use 那類）。"""
    p = (prompt or "").lower()
    return any(k in p for k in _COMPUTER_USE_KEYWORDS)


_AI_CODING_TOOL_NAME_KEYWORDS = (
    "antigravity", "vscode", "vs code", "codex", "claude code", "cursor", "claude",
)
# 註：「打開／開啟」不能放這裡——「開啟 vscode」只是要開軟體，不是要對它下提示詞，
# 放進來會被誤判成提示詞派送，小模型接著亂查軟體清單、永遠不會真的開啟（2026-11-11 實測）。
_AI_DISPATCH_ACTION_KEYWORDS = (
    "輸入", "提示", "問", "叫", "指示", "送出", "發送", "送",
    "幫我叫", "下提示詞", "派送", "說",
)

# ── 「開啟某軟體」快速通道 ─────────────────────────────────────
_LAUNCH_RE = re.compile(
    r"^(?:請|麻煩)?\s*(?:幫我|替我|給我|你)?\s*"
    r"(?:在電腦上|在本機上|在本機|電腦上|本機)?\s*"
    r"(?:打開|開啟|啟動|開一下|open|launch|start)\s*(?:一下)?\s*"
    r"(?P<target>.+?)\s*(?:一下|吧|啦|好嗎|好不好|謝謝|thanks)?\s*[。.!！?？~～]*$",
    re.IGNORECASE,
)
_LAUNCH_MODIFIER_PREFIX_RE = re.compile(
    r"^(?:在電腦上|在本機上|在本機|電腦上|電腦裡|本機的|本機|電腦|桌面)\s*(?:的)?\s*",
    re.IGNORECASE,
)
_LAUNCH_MODIFIER_SUFFIX_RE = re.compile(
    r"\s*(?:在電腦上|在本機上|在本機|電腦上|電腦裡|本機版|電腦版|桌面版|應用程式|軟體|程式|\bdesktop\b|\bapp\b|\bon my computer\b|\bon computer\b|\bon pc\b|\blocally\b)+\s*$",
    re.IGNORECASE,
)
# 出現這些字代表不只是「開軟體」，交給一般規劃流程
_LAUNCH_BLOCK_WORDS = (
    "叫", "問", "讓它", "請它", "輸入", "提示", "送出", "傳給", "說", "並", "然後", "再", "後",
    "，", ",", "、", "網頁", "網址", "http", "www.", "檔案", "資料夾", "目錄", "文件",
    ".py", ".txt", ".md", ".json", ".pdf", "\\", "/",
)


def _strip_launch_modifiers(text: str) -> str:
    """剝除軟體名稱頭尾的環境／位置修飾詞（如「在電腦上」「桌面版」）。"""
    s = (text or "").strip(" 「」『』\"'`")
    for _ in range(3):
        prev = s
        s = _LAUNCH_MODIFIER_PREFIX_RE.sub("", s).strip(" 「」『』\"'`")
        s = _LAUNCH_MODIFIER_SUFFIX_RE.sub("", s).strip(" 「」『』\"'`")
        if s == prev:
            break
    return s


def extract_app_launch_target(prompt: str) -> Optional[str]:
    """「開啟 vscode」「幫我打開 Chrome」「打開claude在電腦上」這種單純開軟體的要求 → 回傳軟體名稱；其他回傳 None。"""
    p = (prompt or "").strip()
    if not p or len(p) > 40 or "\n" in p:
        return None
    m = _LAUNCH_RE.match(p)
    if not m:
        return None
    raw_target = m.group("target").strip(" 「」『』\"'`")
    target = _strip_launch_modifiers(raw_target) or raw_target
    if not target or len(target) > 30:
        return None
    low = target.lower()
    if any(w in low for w in _LAUNCH_BLOCK_WORDS):
        return None
    return target


def is_ai_tool_dispatch_request(prompt: str) -> bool:
    """
    使用者要 agent 去叫某個 AI 編碼工具（Antigravity/VS Code/Codex/Claude Code/Cursor）做事。
    跟 is_computer_use_request 一樣，在呼叫 LLM 規劃前先攔下來，不要讓本機小模型自由發揮——
    本機 20B/12B 小模型常常不會照 AVAILABLE_TOOLS_SUMMARY 的指示選 dispatch_ai_coding_prompt，
    反而亂猜成 list_installed_software、檔案搜尋等不相干工具。
    """
    p = (prompt or "").lower()
    return (
        any(k in p for k in _AI_CODING_TOOL_NAME_KEYWORDS)
        and any(k in p for k in _AI_DISPATCH_ACTION_KEYWORDS)
    )


class SemanticTaskOrchestrator:
    """
    任務語意拆分與工具自動分配中樞
    【核心規範】優先調用 LLM API 進行深度自然語言語意解析與動態子任務拆分，無 API 時自動平滑降級至啟發式規劃。
    """

    AVAILABLE_TOOLS_SUMMARY = """
- read_app_document: 讀出目前開啟軟體視窗中的完整檔案／程式碼／文件內容（自動解析視窗對應的實體檔案完整行號內容＋即時未存檔編輯緩衝區＋語法狀態，支援工作列最小化視窗；檢查開啟中檔案或程式哪裡有問題時首選此項！）
- read_local_file: 讀取本機指定路徑的程式碼、設定檔或文件完整文字
- search_local_files: 搜尋使用者電腦或專案目錄中的相關檔案
- list_folder: 列出資料夾內容（可含子資料夾、萬用字元篩選、依時間／大小排序、回報總數），找最新／最大／某類檔案數量時首選
- grep_files: 在資料夾裡逐檔搜尋文字（含 Word/Excel/PDF），回傳檔名與行號；找「哪個檔案提到…」「記錄檔第一次出現…」時首選
- find_duplicate_files: 找內容完全相同的檔案
- query_table: 對 Excel/CSV 篩選、排序、計數、加總、平均、分組（程式計算，問「幾筆、合計、最高」時首選）
- get_system_info: 查電腦系統資訊（Windows 版本與組建、CPU、記憶體、顯示卡、磁碟、解析度、預設瀏覽器、時區語言）
- write_text_file: 建立或覆寫文字／程式碼檔案（會先請使用者核准），可指定開啟軟體
- open_file_in_app: 用指定軟體開啟檔案或專案資料夾
- app_howto: 查詢某軟體的操作方法、指令做法、步驟與快捷鍵知識庫
- learn_app_ui: 動態探索已開啟軟體視窗的選單、分頁與按鈕功能地圖
- find_app_feature: 在軟體自身功能目錄中尋找能達成特定目的的內建功能路徑
- use_app_feature: 自動切換分頁／展開選單並觸發軟體內建功能
- inspect_accessibility_tree: 透過 Windows 無障礙 API 提取視窗介面控制項結構樹與元素 ID（如 #1, #2），操作按鈕或欄位時首選此項代替截圖
- ui_invoke: 透過無障礙 Invoke/Toggle/Select 原生觸發按鈕或開關（零滑鼠干擾）
- ui_type: 透過無障礙 ValuePattern 原生直接填入文字
- ui_click: 定位無障礙元素中心點擊
- ui_read_text: 提取長篇文件或編輯器純文字
- list_windows: 列出桌面與工作列所有開啟中的視窗 (HWND, 標題, 程序名稱, 是否最小化)
- inspect_window_background: 背景截圖視覺分析
- capture_desktop_screen: 全螢幕視覺截圖
- click_screen: 螢幕座標 (X, Y) 滑鼠點擊
- type_text: 鍵盤模擬輸入文字
- run_background_shell: 背景無黑窗執行 PowerShell 指令、檢索檔案、語法檢查、測試或 Git
- send_ide_feedback: 將修正回報給 IDE
- dispatch_ai_coding_prompt: 自動找到本機已開啟的 AI 編碼工具視窗並直接送出提示詞；只有使用者明確要求「叫/請某個 AI 編碼工具去做事」時才用此工具
- list_installed_software: 列出本機已安裝軟體清冊（唯讀地圖），不需使用者同意
- launch_application: 開啟本機軟體（若已在工作列開啟或最小化會自動喚出原視窗，不重開新視窗）
- ghost_launch_app: 在隔離幽靈桌面背景啟動已授權 GUI 軟體（免打擾／遊戲／觀影時零焦點干擾，且同步顯示於串流預覽卡片）
- ghost_inspect_window: 讀取幽靈桌面視窗的控制項結構樹與附格線背景截圖
- ghost_click: 在幽靈桌面視窗內無干擾背景點擊（不移動實體滑鼠）
- ghost_type: 在幽靈桌面視窗內無干擾輸入文字（不覆寫剪貼簿）
- ghost_close_app: 關閉幽靈桌面中的視窗或背景程序
- web_search: 聯網搜尋關鍵字
- web_fetch: 抓取指定網頁正文
- browser_navigate: 在 Syntra 自己的背景瀏覽器開啟網址（看不到使用者已開的分頁）
- browser_extract: 提取 Syntra 自己瀏覽器的網頁文字（使用者已開的網頁請用 ocr_screen + click_screen）
- audit_system_security: 檢查開機啟動項與安全庫存
- scan_antivirus: 本地與 Defender 雙引擎深度掃毒
- kill_threat_process: 終止惡意進程
- lock_file_anti_tamper: 啟用檔案防篡改鎖定
- gmail_list_messages: 搜尋或查看 Gmail
- gmail_send_message: 發送 Gmail
- gdrive_search_files: 搜尋 Google 雲端硬碟檔案
- gdocs_create_or_append: 讀寫 Google Docs
- gsheets_action: 讀寫 Google Sheets
"""

    def __init__(self):
        self._counter = 1

    # 供快速預判是否為純對話或需要工具的關鍵特徵
    TASK_ACTION_MARKERS = [
        # 桌面與視窗操作
        "視窗", "螢幕", "畫面", "桌面", "點擊", "按鈕", "輸入", "操作", "點選", "無障礙", "控制項", "截圖", "開啟", "打開", "關閉",
        "操控", "滑鼠", "鍵盤", "computer use",
        # 檔案與終端指令
        "檔案", "目錄", "資料夾", "執行", "指令", "終端", "腳本", "powershell", "cmd", "git", "pytest", "測試", "讀取", "寫入", "整理", "檢查", "查看", "列出",
        # 上網與搜尋
        "搜尋", "上網", "網頁", "網址", "瀏覽器", "查一下", "查詢", "最新", "新聞", "天氣", "氣溫", "氣象", "降雨", "股價", "匯率", "http://", "https://", "爬蟲",
        # Google Workspace
        "gmail", "信箱", "郵件", "寄信", "雲端硬碟", "gdrive", "日曆", "行事曆", "calendar", "試算表", "gsheet", "gdocs", "習慣",
        # 資安與防毒
        "掃毒", "病毒", "木馬", "惡意", "防火牆", "自癒", "白名單", "黑名單", "記憶體", "行程", "殺掉", "鎖定", "防篡改",
    ]

    HIGH_DIFFICULTY_MARKERS = [
        "架構設計", "大型重構", "深度分析", "多步驟", "全面審查", "安全審計", "系統設計",
        "演算法證明", "跨檔案重構", "完整專案", "論文", "研究報告", "complex", "refactor", "architecture", "benchmark"
    ]

    def classify_triage_fast(self, user_prompt: str, has_image: bool = False) -> Dict[str, Any]:
        """
        毫秒級連續語意與複雜度預判（結合雙層語意張量空間與結構熵，拒絕脆弱單一關鍵字誤判）：
        1. 正常對話 (CHAT) vs 系統任務 (TASK)
        2. 本地模型勝任 (LOCAL_CAPABLE) vs 雲端旗艦優先 (CLOUD_API_REQUIRED)
        """
        p = (user_prompt or "").strip()
        if not p:
            return {"intent_mode": "CHAT", "difficulty": "LOCAL_CAPABLE"}

        p_lower = p.lower()
        semantic_label: Optional[str] = None
        semantic_margin: float = 0.0
        demand_probs: Dict[str, float] = {}
        try:
            from core import semantic_intent as _si
            sem_res = _si.classify_detailed_sync(p, prefer_neural=False)
            semantic_label = sem_res.top_label
            semantic_margin = sem_res.margin
            demand_probs = _si.infer_cognitive_demand(p, prefer_neural=False)
        except Exception:
            pass

        if has_image:
            intent_mode = "TASK"
        elif semantic_label and semantic_label != "CHAT" and semantic_margin >= 0.045:
            intent_mode = "TASK"
        elif semantic_label == "CHAT" and semantic_margin >= 0.06 and not extract_app_launch_target(p):
            intent_mode = "CHAT"
        else:
            needs_tools = any(k in p_lower for k in self.TASK_ACTION_MARKERS)
            intent_mode = "TASK" if needs_tools else "CHAT"

        reasoning_prob = float(demand_probs.get("reasoning", 0.0))
        is_hard = (
            len(p) > 350
            or (reasoning_prob >= 0.48 and len(p) > 80)
            or any(k in p_lower for k in self.HIGH_DIFFICULTY_MARKERS)
            or sum(1 for k in self.TASK_ACTION_MARKERS if k in p_lower) >= 6
        )
        difficulty = "CLOUD_API_REQUIRED" if is_hard else "LOCAL_CAPABLE"

        return {
            "intent_mode": intent_mode,
            "difficulty": difficulty,
        }

    async def decompose(
        self,
        user_prompt: str,
        context_state: Optional[Dict[str, Any]] = None,
        call_llm_fn: Optional[Callable] = None,
        model_full_id: Optional[str] = None,
        permission_notice: str = "",
        planning_context: str = "",
        tool_catalog: str = "",
        recent_dialogue: str = "",
    ) -> TaskPlan:
        """
        將使用者的自然語言提示詞（結合近期多輪對話脈絡）交由大語言模型 (LLM) 進行語意判定 (CHAT / TASK) 與多步驟 TaskPlan 拆解；
        僅當無可用 LLM 或 API 呼叫失敗時，才平滑降級至本地規則／向量語意備援。
        """
        plan_id = f"plan_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{self._counter}"
        self._counter += 1

        # 1. 最優先：由大語言模型 (LLM) 進行深度語意判斷與任務拆解
        if call_llm_fn is not None:
            try:
                api_plan = await self._decompose_via_api(
                    plan_id=plan_id,
                    user_prompt=user_prompt,
                    context_state=context_state,
                    call_llm_fn=call_llm_fn,
                    model_full_id=model_full_id,
                    permission_notice=permission_notice,
                    planning_context=planning_context,
                    tool_catalog=tool_catalog,
                    recent_dialogue=recent_dialogue,
                )
                if api_plan is not None:
                    return api_plan
            except Exception as e:
                # 記錄原因後降級至備援層
                self._log_decompose_error(e)

        # 2. 備援層（無 LLM 或 LLM 失敗時使用）：若為針對上一輪提問的簡短補充，結合最近使用者原話一起判定意圖
        triage_prompt = user_prompt
        if recent_dialogue and len(user_prompt.strip()) <= 35:
            prev_users = [
                ln.split("：", 1)[1].strip()
                for ln in recent_dialogue.splitlines()
                if ln.startswith("使用者：")
            ]
            if prev_users:
                triage_prompt = f"{prev_users[-1]} {user_prompt}"
        fast_triage = self.classify_triage_fast(triage_prompt)

        if fast_triage["intent_mode"] == "CHAT" and len(user_prompt.strip()) < 150:
            return TaskPlan(
                plan_id=plan_id,
                user_prompt=user_prompt,
                inferred_goal="一般對話與知識解答（免調用系統工具）",
                category="💬 一般對話與問答",
                subtasks=[],
                is_completed=True,
                source="FAST_TRIAGE",
                intent_mode="CHAT",
                difficulty=fast_triage["difficulty"],
                recommended_tools=[],
            )

        launch_target = extract_app_launch_target(user_prompt)
        if launch_target:
            plan = self._plan_app_launch_task(plan_id, user_prompt, launch_target)
            plan.difficulty = fast_triage["difficulty"]
            return plan

        if is_ai_tool_dispatch_request(user_prompt):
            plan = self._plan_ai_tool_dispatch_task(plan_id, user_prompt, context_state)
            plan.source = "RULE_AI_DISPATCH"
            plan.intent_mode = "TASK"
            plan.difficulty = fast_triage["difficulty"]
            return plan

        if is_computer_use_request(user_prompt):
            plan = self._plan_computer_use_task(plan_id, user_prompt, context_state)
            plan.source = "RULE_COMPUTER_USE"
            plan.intent_mode = "TASK"
            plan.difficulty = fast_triage["difficulty"]
            return plan

        return await self._semantic_decompose(plan_id, user_prompt, context_state)

    async def _decompose_via_api(
        self,
        plan_id: str,
        user_prompt: str,
        context_state: Optional[Dict[str, Any]],
        call_llm_fn: Callable,
        model_full_id: Optional[str],
        permission_notice: str = "",
        planning_context: str = "",
        tool_catalog: str = "",
        recent_dialogue: str = "",
    ) -> Optional[TaskPlan]:
        """調用模型執行語意意圖識別、難度判定與任務工具拆分。
        不用關鍵字規則指定工具：給模型「真正可用的工具清單」「軟體操作知識」「自己過去拆對／拆錯的經驗」與近期對話脈絡，
        再加上模型自己的能力與限制（呼叫時由 call_llm 附上），讓它自己判斷怎麼拆最可靠。"""
        fg_title = (context_state or {}).get("foreground", {}).get("title", "未知名稱")
        mode_label = (context_state or {}).get("label", "正常工作模式")
        perm_block = f"\n\n{permission_notice.strip()}" if permission_notice and permission_notice.strip() else ""

        sys_prompt = f"""你是精通 Agent 意圖分流、任務難度評估與工具分配的決策專家。{perm_block}
請結合【近期對話脈絡】與【使用者最新訊息】，做出三個核心決策：
1. `intent_mode`: 判斷這是「一般對話/純知識問答/寫獨立範例代碼」(`"CHAT"`)，還是「需要操作電腦視窗/檔案/網路/系統工具的任務」(`"TASK"`)。
   - **重要**：若使用者最新訊息是對上一輪提問的簡短補充或回答（例如上一輪問天氣、助手反問地區、使用者補充「我在台中太平」），必須結合前文還原完整意圖（屬於 `"TASK"` 並分配 `web_search`），絕不可脫離脈絡誤判為 `"CHAT"`！
2. `difficulty_level` 與 `task_type`：系統會依這兩個值「分工」——把任務交給實力剛好合適的模型
   （簡單的交給快速輕量模型，不浪費旗艦；困難的交給最強的模型，不讓小模型硬撐）。請依任務本身判斷，不要看字面關鍵字：
   - `difficulty_level`（整數）：
     - `1` 簡單：打招呼、閒聊、一句話就能答的知識、單一步驟的簡單操作。
     - `2` 一般：一般問答與說明、幾個步驟的工具操作、短腳本或小修改。
     - `3` 複雜：跨多個軟體／檔案的多步驟操作、中大型程式修改或除錯、需要整理多份資料的研究。
     - `4` 高難：大型架構設計或重構、深度研究與長篇分析、高難度推理或數學、很容易出錯且要求精準的關鍵任務。
   - `task_type`：這個任務最需要哪種能力（系統會挑「這項專長」強的模型）——`"vision"` 看圖／看畫面、
     `"reasoning"` 深度推理分析、`"coding"` 寫或改程式、`"agent"` 操作電腦／連續呼叫多個工具、
     `"writing"` 中文寫作／翻譯／摘要、`"fast"` 只需要快速簡短回應、`"general"` 其他。
3. `recommended_tools` 與 `subtasks`:
   - 若 `intent_mode` 為 `"CHAT"`，`subtasks` 與 `recommended_tools` 請填寫空陣列 `[]`。
   - 若 `intent_mode` 為 `"TASK"`，請拆解為有邏輯順序的 `subtasks` 並指定每個步驟要用的 `allocated_tools`（只能用下方清單裡真的有的工具）。

【怎麼拆才對（原則，不是關鍵字規則）】
- 先想清楚使用者真正要的「成果」是什麼（例如一個檔案、一個畫面狀態、一個答案），選最直接、最可靠能產生這個成果的工具。
- **嚴格區分「操作軟體本身的介面功能」與「檢視／除錯使用者在軟體裡開啟的檔案、程式碼或文件內容」**：
  - 當使用者詢問「現在開著的檔案／程式／文件哪裡有問題」、「幫我看某軟體裡寫的程式錯在哪」、「檢查目前開著的內容」時，使用者要看的是**他在軟體裡面寫的程式碼／文件內容本身的語法、邏輯、執行流程與錯誤**，**絕對不是**問軟體本身有沒有壞，也**絕對不可**只拆成「開啟問題面板 -> 讀問題面板」（沒有裝 Linter 或屬於邏輯錯誤時，問題面板只會顯示 0 個問題，完全抓不到真 Bug）！
  - 這類內容檢查任務，必須優先分配 `["list_windows", "read_app_document", "read_local_file", "search_local_files", "inspect_accessibility_tree"]`，步驟應拆為：① 確認目前桌面／工作列開啟的視窗與目標檔案（若指定軟體真的未開啟則用 `list_installed_software` + `launch_application` 主動打開）→ ② 用 `read_app_document`（及 `read_local_file`）讀出開啟中檔案的完整程式碼／文件內容與行號 → ③ 逐行分析內容邏輯、語法與邊界錯誤，整理具體行號與修正方式（若要求直接修改則寫回並驗證）。
  - 相反地，若使用者是要操作軟體本身的某個內建功能、選單或設定（如切換模式、插入圖表、匯出 PDF），才優先分配 `app_howto`、`find_app_feature`、`use_app_feature`、`inspect_accessibility_tree`、`ui_invoke`。
- 能自己做到的就自己做；只有使用者明確要你「交給／叫」另一個程式或 AI 去做時，才把工作派出去。
- 會產生成果的任務，最後一定要有一步「驗證成果真的存在且正確」（例如確認檔案已建立、內容正確、畫面已改變）。
- 參考下方「軟體操作知識」、「目前開啟的桌面與工作列視窗」與「你過去的經驗」：照成功過的拆法做，避開失敗過的拆法。
- 考慮你自己的能力與限制（系統提示最後會說明），做不到的不要排進計畫，改用做得到的方法、找其他 AI 幫忙（ask_other_ai），或在計畫中說明需要使用者協助。
- **有指定時間或條件的任務交給排程，不在這一輪等**：使用者給了「多久之後／幾點／每天每週／定期／一直做直到某條件成立」這類時間或完成條件時，這一輪只拆成一步：用 `create_schedule` 建立排程（把到時候要做的完整動作寫進排程的 prompt，條件寫進 done_when；單次用 delay_minutes 或 run_at，重複用 interval_minutes 或 cron），時間到系統會像鬧鐘一樣自動執行並在條件達成時停止。**不要**在計畫裡排「等待／倒數」步驟，也不要現在就先做那個動作。等待本身不是長時間工作，`long_running` 維持 false。
- 如果這個任務會產生或處理圖片、影片、音訊、大型渲染等「可能很久都沒有任何輸出」的工作，`long_running` 填 true 並在 `long_reason` 簡短說明。
- **雲端帳號服務（Google 試算表／文件／雲端硬碟／信箱／行事曆）只在使用者明確提到要用它時才排進計畫**。使用者給的是本機檔案或本機輸出路徑時，計算、草稿、表格都在本機做（讀寫本機檔案、指令、Office），不要拿使用者的雲端帳號當中間工具——那會在他的帳號裡留下他沒要求的檔案。
- **要產出 PDF／Word／Excel 時用內建的 `write_text_file`**（路徑結尾 .pdf／.docx／.xlsx，PDF 可選 16:9 簡報版面與頁碼，圖可用 ```flow／```sequence），不要排「安裝套件（pip／npm）」或另找轉檔程式的步驟。
- **建立資料夾、搬移、改名、複製、刪除檔案用內建的 `manage_files`**（可一次處理多個、整批只問一次、刪除進資源回收筒），不要排 Linux 指令（mv、rm、mkdir -p）或 PowerShell 指令。
- **使用者指定了輸出位置時，最終檔案只寫到那裡**；草稿、中間檔不要另外存到其他資料夾（需要草稿就直接在對話中整理，或只寫最終檔）。

【可用工具清單】：
{tool_catalog.strip() or self.AVAILABLE_TOOLS_SUMMARY}

【嚴格輸出純 JSON 範例】：
{{
  "intent_mode": "TASK",
  "difficulty_level": 2,
  "task_type": "general",
  "recommended_tools": ["list_windows", "inspect_accessibility_tree"],
  "long_running": false,
  "long_reason": "",
  "goal": "精準提煉之總目標說明",
  "category": "🖥️ 桌面視窗與無障礙操作",
  "subtasks": [
    {{
      "step_id": 1,
      "title": "用一般人看得懂的白話寫，15 字內，不要用術語或工具名稱",
      "description": "具體動作說明",
      "intent_phase": "PERCEPTION",
      "allocated_tools": ["list_windows", "inspect_accessibility_tree"]
    }}
  ]
}}
"""

        dialogue_block = f"【近期對話脈絡】\n{recent_dialogue.strip()}\n\n" if recent_dialogue and recent_dialogue.strip() else ""
        user_content = f"{dialogue_block}【使用者最新訊息】\n{user_prompt}\n\n【目前系統環境】\n前景視窗：{fg_title}\n當前模式：{mode_label}"
        if planning_context and planning_context.strip():
            user_content += "\n\n" + planning_context.strip()[:6000]

        llm_kwargs = dict(
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_content},
            ],
            model_full_id=model_full_id,
            temperature=0.0,
            task_type="fast",
        )
        try:  # 讓模型同時看到「自己的能力與限制」
            res = await call_llm_fn(**llm_kwargs, self_profile=True)
        except TypeError:
            res = await call_llm_fn(**llm_kwargs)

        if not res.get("ok"):
            return None

        content = res.get("content", "").strip()
        # 清除 markdown codeblock
        if content.startswith("```"):
            lines = content.splitlines()
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            content = "\n".join(lines).strip()

        # 提取 JSON 物件
        m = re.search(r"\{[\s\S]*\}", content)
        if not m:
            return None
        data = loads_lenient_json(m.group(0))

        intent_mode =str(data.get("intent_mode") or "TASK").upper()
        if intent_mode not in ("CHAT", "TASK"):
            intent_mode = "TASK"
        try:
            difficulty_level = int(data.get("difficulty_level") or 0)
        except (TypeError, ValueError):
            difficulty_level = 0
        if difficulty_level not in (1, 2, 3, 4):
            difficulty_level = 0
        task_type = str(data.get("task_type") or "").strip().lower()
        from core.model_router import TASK_TYPES
        if task_type not in TASK_TYPES:
            task_type = ""
        if difficulty_level:
            difficulty = "CLOUD_API_REQUIRED" if difficulty_level >= 3 else "LOCAL_CAPABLE"
        else:
            difficulty = str(data.get("difficulty") or "LOCAL_CAPABLE").upper()
            if difficulty not in ("LOCAL_CAPABLE", "CLOUD_API_REQUIRED"):
                difficulty = "LOCAL_CAPABLE"
        recommended_tools = [str(t) for t in (data.get("recommended_tools") or [])]
        long_running = bool(data.get("long_running"))
        long_reason = str(data.get("long_reason") or "")[:120]

        goal = str(data.get("goal") or user_prompt)
        category = str(data.get("category") or ("💬 一般對話與問答" if intent_mode == "CHAT" else "⚡ 通用自主任務"))
        raw_subtasks = data.get("subtasks") or []

        if intent_mode == "CHAT":
            return TaskPlan(
                plan_id=plan_id,
                user_prompt=user_prompt,
                inferred_goal=goal,
                category=category,
                subtasks=[],
                is_completed=True,
                source="LLM_API",
                intent_mode="CHAT",
                difficulty=difficulty,
                difficulty_level=difficulty_level,
                task_type=task_type,
                recommended_tools=[],
            )

        subtasks: List[SubTask] = []
        for idx, item in enumerate(raw_subtasks, start=1):
            s_id = int(item.get("step_id", idx))
            s_title = str(item.get("title") or f"步驟 {s_id}")
            s_desc = str(item.get("description") or "")
            s_phase = str(item.get("intent_phase", "EXECUTION")).upper()
            if s_phase not in ("PERCEPTION", "EXECUTION", "VERIFICATION", "SYNTHESIS"):
                s_phase = "EXECUTION"
            s_tools = [str(t) for t in (item.get("allocated_tools") or [])]
            for rt in s_tools:
                if rt not in recommended_tools:
                    recommended_tools.append(rt)
            subtasks.append(SubTask(
                step_id=s_id,
                title=s_title,
                description=s_desc,
                intent_phase=s_phase,
                allocated_tools=s_tools,
            ))

        if not subtasks:
            return None

        return TaskPlan(
            plan_id=plan_id,
            user_prompt=user_prompt,
            inferred_goal=goal,
            category=category,
            subtasks=subtasks,
            source="LLM_API",
            intent_mode="TASK",
            difficulty=difficulty,
            difficulty_level=difficulty_level,
            task_type=task_type,
            recommended_tools=recommended_tools,
            long_running=long_running,
            long_reason=long_reason,
        )

    def _log_decompose_error(self, err: Exception) -> None:
        """意圖判別降級時留下痕跡（不讓 LLM 失敗被靜默吞掉）。"""
        try:
            print(f"[task_orchestrator] 意圖判別降級至語意向量：{type(err).__name__}: {err}",
                  flush=True)
        except Exception:
            pass

    # 意圖類別 -> 對應的任務規劃建構器（與 semantic_intent.INTENT_PROTOTYPES 類別一致）
    def _semantic_builder_map(self):
        return {
            "SECURITY": self._plan_security_audit_task,
            "GOOGLE": self._plan_google_workspace_task,
            "DESKTOP": self._plan_desktop_ui_task,
            "AI_DISPATCH": self._plan_ai_tool_dispatch_task,
            "CODE": self._plan_code_dev_task,
            "WEB": self._plan_web_research_task,
        }

    async def _semantic_decompose(self, plan_id: str, user_prompt: str,
                                  context_state: Optional[Dict[str, Any]]) -> TaskPlan:
        """最差情況的意圖判別：用『向量語意相似度』取代關鍵字 NLU。
        - 嵌入可用且信心足夠 => 路由到對應任務規劃。
        - 嵌入不可用 / 信心不足 / 判為一般對話 => 安全退回『一般任務』，
          絕不因為出現『安全 / 記憶體 / 威脅』等日常字就自動掃毒。"""
        label, score = None, 0.0
        try:
            try:
                from . import semantic_intent          # 套件內相對匯入
            except Exception:
                import semantic_intent                 # 直接以模組名匯入（相容不同載入方式）
            label, score = await semantic_intent.classify(user_prompt)
        except Exception as e:
            self._log_decompose_error(e)
            label, score = None, 0.0

        builder = self._semantic_builder_map().get(label)
        if builder is None:
            # CHAT / None（嵌入不可用或信心不足）=> 一般任務，不觸發任何資安掃描
            plan = self._plan_general_task(plan_id, user_prompt, context_state)
        else:
            plan = builder(plan_id, user_prompt, context_state)

        triage = self.classify_triage_fast(user_prompt)
        plan.source = "SEMANTIC_VECTOR"
        plan.intent_mode = "TASK"
        plan.difficulty = triage["difficulty"]
        return plan

    def _heuristic_decompose(self, plan_id: str, user_prompt: str, context_state: Optional[Dict[str, Any]]) -> TaskPlan:
        """啟發式本地規則降級備援"""
        p = user_prompt.strip().lower()
        triage = self.classify_triage_fast(user_prompt)

        if triage["intent_mode"] == "CHAT":
            return TaskPlan(
                plan_id=plan_id,
                user_prompt=user_prompt,
                inferred_goal="一般對話與知識解答（免調用系統工具）",
                category="💬 一般對話與問答",
                subtasks=[],
                is_completed=True,
                source="HEURISTIC_FALLBACK",
                intent_mode="CHAT",
                difficulty=triage["difficulty"],
                recommended_tools=[],
            )

        if is_computer_use_request(user_prompt):
            plan = self._plan_computer_use_task(plan_id, user_prompt, context_state)
        elif (
            any(kw in p for kw in ["antigravity", "vscode", "vs code", "codex", "claude code", "cursor", "claude"])
            and any(kw in p for kw in _AI_DISPATCH_ACTION_KEYWORDS)
        ):
            plan = self._plan_ai_tool_dispatch_task(plan_id, user_prompt, context_state)
        elif any(kw in p for kw in [
            "掃毒", "病毒", "木馬", "惡意", "安全", "防火牆", "自癒", "cpr", "入侵",
            "白名單", "黑名單", "記憶體", "殺掉進程", "殺毒", "威脅"
        ]):
            # 註：「行程」原本也在此清單中，但它在中文裡同時是「日曆行程」(schedule) 與
            # 「進程/process」兩種意思，跟下面 Google Workspace 分支的日曆意圖衝突，
            # 導致「看我日曆的行程」被誤判成資安掃描，所以移除，改用更明確的「殺掉進程」。
            plan = self._plan_security_audit_task(plan_id, user_prompt, context_state)
        elif any(kw in p for kw in [
            "信箱", "gmail", "郵件", "寄信", "雲端硬碟", "gdrive", "日曆", "日歷", "行事曆", "行程",
            "calendar", "試算表", "gsheet", "google文件", "gdocs", "工作習慣"
        ]):
            plan = self._plan_google_workspace_task(plan_id, user_prompt, context_state)
        elif any(kw in p for kw in [
            "看畫面", "螢幕", "視窗", "桌面", "點擊", "按鈕", "打字", "輸入", "操作", "點選",
            "查看軟體", "看現在", "看目前", "報錯是什麼", "uia", "無障礙", "介面", "控制項"
        ]):
            plan = self._plan_desktop_ui_task(plan_id, user_prompt, context_state)
        elif any(kw in p for kw in [
            "修復", "報錯", "bug", "代碼", "程式", "整理檔案", "檔案", "目錄", "資料夾",
            "test", "pytest", "git", "執行指令", "建置", "編譯", "讀取檔案"
        ]):
            plan = self._plan_code_dev_task(plan_id, user_prompt, context_state)
        elif any(kw in p for kw in [
            "搜尋", "最新", "找資料", "網頁", "網址", "瀏覽器", "google", "search",
            "新聞", "文件", "api文件", "官網", "查一下", "查詢", "查查"
        ]):
            plan = self._plan_web_research_task(plan_id, user_prompt, context_state)
        else:
            plan = self._plan_general_task(plan_id, user_prompt, context_state)

        plan.source = "HEURISTIC_FALLBACK"
        plan.intent_mode = "TASK"
        plan.difficulty = triage["difficulty"]
        return plan

    def _plan_app_launch_task(self, plan_id: str, prompt: str, target: str) -> TaskPlan:
        return TaskPlan(
            plan_id=plan_id,
            user_prompt=prompt,
            inferred_goal=f"開啟本機軟體「{target}」",
            category="🚀 開啟本機軟體",
            subtasks=[
                SubTask(
                    step_id=1,
                    title=f"在這台電腦找「{target}」",
                    description=f"用 list_installed_software（query=\"{target}\"）查本機安裝的版本",
                    intent_phase="DISCOVERY",
                    allocated_tools=["list_installed_software"],
                ),
                SubTask(
                    step_id=2,
                    title="開啟它",
                    description="用 launch_application 開啟查到的軟體（不在允許清單內會先請使用者同意）",
                    intent_phase="EXECUTION",
                    allocated_tools=["launch_application"],
                ),
            ],
            source="RULE_APP_LAUNCH",
            intent_mode="TASK",
            launch_target=target,
        )

    def _plan_ai_tool_dispatch_task(self, plan_id: str, prompt: str, ctx: Optional[Dict[str, Any]]) -> TaskPlan:
        return TaskPlan(
            plan_id=plan_id,
            user_prompt=prompt,
            inferred_goal=f"自動對本機已開啟的 AI 編碼工具視窗派送提示詞 ({prompt[:30]})",
            category="🤖 AI 編碼工具提示詞派送",
            subtasks=[
                SubTask(
                    step_id=1,
                    title="把提示詞送進指定的 AI 工具視窗",
                    description="判斷使用者指名的工具（antigravity|vscode|codex|claude_code|cursor），直接呼叫 dispatch_ai_coding_prompt 送出提示詞，不要先用 inspect_accessibility_tree 慢慢找輸入框",
                    intent_phase="EXECUTION",
                    allocated_tools=["dispatch_ai_coding_prompt"],
                ),
                SubTask(
                    step_id=2,
                    title="確認有沒有送出成功",
                    description="檢查 dispatch_ai_coding_prompt 回傳的 ok / matched_window / response_snapshot，整合成果總結；若找不到視窗則明確告知使用者該工具未開啟",
                    intent_phase="SYNTHESIS",
                    allocated_tools=["dispatch_ai_coding_prompt"],
                ),
            ]
        )

    def _plan_computer_use_task(self, plan_id: str, prompt: str, ctx: Optional[Dict[str, Any]]) -> TaskPlan:
        return TaskPlan(
            plan_id=plan_id,
            user_prompt=prompt,
            inferred_goal=f"模仿使用者用滑鼠鍵盤操作電腦 ({prompt[:30]})",
            category="🖱️ 模仿使用者操控電腦",
            subtasks=[
                SubTask(
                    step_id=1,
                    title="先看清楚畫面",
                    description="用 list_windows / inspect_accessibility_tree 了解視窗；自繪畫面或看不懂時用 capture_desktop_screen 取得附座標格線的截圖",
                    intent_phase="PERCEPTION",
                    allocated_tools=["list_windows", "inspect_accessibility_tree", "capture_desktop_screen"],
                ),
                SubTask(
                    step_id=2,
                    title="一步一步用滑鼠鍵盤操作",
                    description="一次一個動作：ui_invoke / ui_type 或 click_screen、type_text、computer_key、computer_scroll、computer_drag；"
                                "要開軟體用 launch_application（需使用者核准）。沒有指定目標時做無害示範：開記事本輸入一行「Syntra 操控測試成功」",
                    intent_phase="EXECUTION",
                    allocated_tools=["launch_application", "click_screen", "type_text", "computer_key", "computer_scroll",
                                     "computer_drag", "ui_invoke", "ui_type"],
                ),
                SubTask(
                    step_id=3,
                    title="截圖確認並回報",
                    description="每個動作後重新截圖或讀結構樹確認畫面有變化，最後列出做了哪些步驟與結果",
                    intent_phase="SYNTHESIS",
                    allocated_tools=["capture_desktop_screen", "inspect_accessibility_tree"],
                ),
            ]
        )

    def _plan_desktop_ui_task(self, plan_id: str, prompt: str, ctx: Optional[Dict[str, Any]]) -> TaskPlan:
        return TaskPlan(
            plan_id=plan_id,
            user_prompt=prompt,
            inferred_goal=f"自主感知目標視窗與開啟內容並執行檢查或操作 ({prompt[:30]})",
            category="🖥️ 桌面視窗與內容檢視",
            subtasks=[
                SubTask(
                    step_id=1,
                    title="定位開啟中的視窗與內容",
                    description="調用 list_windows 列出桌面與工作列視窗；若涉及檔案或文件內容先以 read_app_document / read_local_file 讀取完整內容，若涉及介面控制項則搭配 inspect_accessibility_tree",
                    intent_phase="PERCEPTION",
                    allocated_tools=["list_windows", "read_app_document", "read_local_file", "inspect_accessibility_tree"],
                ),
                SubTask(
                    step_id=2,
                    title="分析內容或操作視窗功能",
                    description="針對讀出的完整內容分析問題，或透過 ui_invoke / ui_type / use_app_feature 原生執行操作",
                    intent_phase="EXECUTION",
                    allocated_tools=["read_app_document", "read_local_file", "ui_invoke", "ui_type", "ui_click", "find_app_feature", "use_app_feature"],
                ),
                SubTask(
                    step_id=3,
                    title="確認結果並回報",
                    description="確認內容分析結論或視窗反應變化，直接給出具體成果總結",
                    intent_phase="SYNTHESIS",
                    allocated_tools=["read_app_document", "inspect_accessibility_tree", "ui_read_text"],
                ),
            ]
        )

    def _plan_code_dev_task(self, plan_id: str, prompt: str, ctx: Optional[Dict[str, Any]]) -> TaskPlan:
        return TaskPlan(
            plan_id=plan_id,
            user_prompt=prompt,
            inferred_goal=f"開啟檔案／程式碼完整檢視、問題診斷與驗證修復 ({prompt[:30]})",
            category="💻 程式開發與環境維護",
            subtasks=[
                SubTask(
                    step_id=1,
                    title="讀取目前開啟檔案或專案程式碼",
                    description="優先使用 list_windows + read_app_document 讀取目前編輯器開啟的完整程式碼與行號，並搭配 search_local_files / read_local_file 或 run_background_shell 檢查相關模組",
                    intent_phase="PERCEPTION",
                    allocated_tools=["list_windows", "read_app_document", "read_local_file", "search_local_files", "run_background_shell"],
                ),
                SubTask(
                    step_id=2,
                    title="逐行分析邏輯與語法並修復",
                    description="根據完整程式碼找出語法、邏輯或執行期錯誤（不只看靜態問題面板），整理具體行號與修法或依要求寫入修正",
                    intent_phase="EXECUTION",
                    allocated_tools=["read_local_file", "write_text_file", "run_background_shell", "send_ide_feedback"],
                ),
                SubTask(
                    step_id=3,
                    title="驗證修正結果並回報",
                    description="於背景執行語法或測試驗證確保零報錯，回報具體根因、行號與修正程式碼",
                    intent_phase="VERIFICATION",
                    allocated_tools=["run_background_shell", "read_local_file"],
                ),
            ]
        )

    def _plan_web_research_task(self, plan_id: str, prompt: str, ctx: Optional[Dict[str, Any]]) -> TaskPlan:
        return TaskPlan(
            plan_id=plan_id,
            user_prompt=prompt,
            inferred_goal=f"自主聯網資料搜尋與結構化內容提煉 ({prompt[:30]})",
            category="🌐 聯網搜尋與情報分析",
            subtasks=[
                SubTask(
                    step_id=1,
                    title="上網搜尋",
                    description="調用 web_search 搜尋權威來源，系統自動發布連網透明度通報",
                    intent_phase="PERCEPTION",
                    allocated_tools=["web_search"],
                ),
                SubTask(
                    step_id=2,
                    title="打開找到的網頁讀內容",
                    description="調用 web_fetch 或 browser_navigate 提取網頁細節數據",
                    intent_phase="EXECUTION",
                    allocated_tools=["web_fetch", "browser_extract"],
                ),
                SubTask(
                    step_id=3,
                    title="整理重點給你",
                    description="提煉具體技術結論與來源出處，回報給使用者",
                    intent_phase="SYNTHESIS",
                    allocated_tools=[],
                ),
            ]
        )

    def _plan_google_workspace_task(self, plan_id: str, prompt: str, ctx: Optional[Dict[str, Any]]) -> TaskPlan:
        return TaskPlan(
            plan_id=plan_id,
            user_prompt=prompt,
            inferred_goal=f"Google Workspace 雲端辦公與習慣排程處理 ({prompt[:30]})",
            category="☁️ Google Workspace 雲端協作",
            subtasks=[
                SubTask(
                    step_id=1,
                    title="查看 Google 信箱／雲端硬碟／行事曆",
                    description="自主調用 gmail_list_messages, gdrive_search_files 或 gcalendar_list_events 探測目標",
                    intent_phase="PERCEPTION",
                    allocated_tools=["gmail_list_messages", "gdrive_search_files", "gcalendar_list_events"],
                ),
                SubTask(
                    step_id=2,
                    title="寄信、建檔或修改資料",
                    description="調用對應的 Gmail, Drive, Docs, Sheets 專屬工具完成操作",
                    intent_phase="EXECUTION",
                    allocated_tools=["gmail_send_message", "gdrive_upload_file", "gsheets_action", "gdocs_create_or_append"],
                ),
                SubTask(
                    step_id=3,
                    title="確認完成並附上連結",
                    description="整合建立的資源 ID 與狀態，給予使用者確認回覆",
                    intent_phase="SYNTHESIS",
                    allocated_tools=[],
                ),
            ]
        )

    def _plan_security_audit_task(self, plan_id: str, prompt: str, ctx: Optional[Dict[str, Any]]) -> TaskPlan:
        return TaskPlan(
            plan_id=plan_id,
            user_prompt=prompt,
            inferred_goal=f"系統資安威脅掃描、防篡改排查與自主修復 ({prompt[:30]})",
            category="🛡️ 系統防禦與資安巡檢",
            subtasks=[
                SubTask(
                    step_id=1,
                    title="掃描電腦有沒有可疑程式",
                    description="調用 audit_system_security, scan_memory_injections 或 scan_antivirus 探測威脅",
                    intent_phase="PERCEPTION",
                    allocated_tools=["audit_system_security", "scan_memory_injections", "scan_antivirus"],
                ),
                SubTask(
                    step_id=2,
                    title="處理可疑程式並加強保護",
                    description="對發現的風險執行 kill_threat_process 或 lock_file_anti_tamper",
                    intent_phase="EXECUTION",
                    allocated_tools=["kill_threat_process", "threat_hunter_annihilate", "lock_file_anti_tamper"],
                ),
                SubTask(
                    step_id=3,
                    title="給你一份安全檢查報告",
                    description="總結系統健康狀況、白名單規則與處置日誌",
                    intent_phase="SYNTHESIS",
                    allocated_tools=["get_network_defense_status"],
                ),
            ]
        )

    def _plan_general_task(self, plan_id: str, prompt: str, ctx: Optional[Dict[str, Any]]) -> TaskPlan:
        return TaskPlan(
            plan_id=plan_id,
            user_prompt=prompt,
            inferred_goal=prompt[:40] if len(prompt) > 40 else prompt,
            category="⚡ 通用自主執行計畫",
            subtasks=[
                SubTask(
                    step_id=1,
                    title="先了解目前電腦狀況",
                    description="根據使用者提示詞自動探測相關系統環境、視窗或檔案",
                    intent_phase="PERCEPTION",
                    allocated_tools=["inspect_accessibility_tree", "run_background_shell", "list_windows"],
                ),
                SubTask(
                    step_id=2,
                    title="動手完成你要的事",
                    description="依據探測結果發起對應的工具呼叫與連鎖推進",
                    intent_phase="EXECUTION",
                    allocated_tools=[],
                ),
                SubTask(
                    step_id=3,
                    title="確認結果並回報",
                    description="驗證任務產出品質，直接給出清晰具體的解答或程式碼",
                    intent_phase="SYNTHESIS",
                    allocated_tools=[],
                ),
            ]
        )


# ================================================================ 相依任務並行執行器（原 core/pathways_orchestrator.py 併入）
# 單一總控的非同步 DAG 執行：上游一完成就派發已就緒的下游（不被慢分支卡住）、
# 節點失敗時改用備援函式（fallback_fns）、只擋住依賴它的下游，獨立分支照常完成。
# 拆好的子任務之間有相依關係、又想並行時使用。
import asyncio
import inspect
import time
from typing import Iterable

NodeCallable = Callable[..., Any]


@dataclass
class TaskNode:
    id: str
    fn: NodeCallable
    deps: Tuple[str, ...] = ()
    fallback_fns: Tuple[NodeCallable, ...] = ()
    timeout_sec: Optional[float] = None
    name: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.deps = tuple(self.deps or ())
        self.fallback_fns = tuple(self.fallback_fns or ())
        if not self.name:
            self.name = self.id


@dataclass
class NodeResult:
    id: str
    status: str  # "done" | "remapped" | "failed" | "skipped"
    value: Any = None
    error: str = ""
    attempt_count: int = 0
    remapped_index: int = 0  # 0 = primary, >0 = fallback index
    elapsed_ms: float = 0.0


class PathwaysCycleError(ValueError):
    """DAG 存在循環依賴時拋出。"""


class PathwaysOrchestrator:
    """事件驅動之單一總控非同步 DAG 執行引擎。"""

    def __init__(
        self,
        max_concurrency: int = 6,
        on_event: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> None:
        self.max_concurrency = max(1, int(max_concurrency))
        self.on_event = on_event

    async def _emit(self, event: Dict[str, Any]) -> None:
        if not self.on_event:
            return
        try:
            res = self.on_event(event)
            if inspect.isawaitable(res):
                await res
        except Exception:
            pass

    @staticmethod
    def _validate_dag(nodes: Dict[str, TaskNode]) -> None:
        for nid, node in nodes.items():
            for dep in node.deps:
                if dep not in nodes:
                    raise ValueError(f"TaskNode '{nid}' references unknown dependency '{dep}'")

        state: Dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited

        def dfs(curr: str) -> None:
            st = state.get(curr, 0)
            if st == 1:
                raise PathwaysCycleError(f"Cycle detected involving node '{curr}'")
            if st == 2:
                return
            state[curr] = 1
            for dep in nodes[curr].deps:
                dfs(dep)
            state[curr] = 2

        for nid in nodes:
            if state.get(nid, 0) == 0:
                dfs(nid)

    @staticmethod
    async def _invoke(fn: NodeCallable, dep_outputs: Dict[str, Any], node: TaskNode) -> Any:
        sig = inspect.signature(fn)
        params = sig.parameters
        accepts_ctx = "ctx" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if accepts_ctx:
            res = fn(ctx=dep_outputs)
        elif len(params) == 1:
            res = fn(dep_outputs)
        else:
            res = fn()
        if inspect.isawaitable(res):
            if node.timeout_sec is not None and node.timeout_sec > 0:
                return await asyncio.wait_for(res, timeout=node.timeout_sec)
            return await res
        return res

    async def run(self, nodes_list: Iterable[TaskNode]) -> Dict[str, NodeResult]:
        nodes: Dict[str, TaskNode] = {}
        for n in nodes_list:
            if n.id in nodes:
                raise ValueError(f"Duplicate TaskNode id '{n.id}'")
            nodes[n.id] = n

        if not nodes:
            return {}

        self._validate_dag(nodes)

        dependents: Dict[str, List[str]] = {nid: [] for nid in nodes}
        pending_deps: Dict[str, int] = {}
        for nid, node in nodes.items():
            pending_deps[nid] = len(node.deps)
            for dep in node.deps:
                dependents[dep].append(nid)

        sem = asyncio.Semaphore(self.max_concurrency)
        results: Dict[str, NodeResult] = {}
        active_tasks: Dict[str, asyncio.Task] = {}

        async def _run_node(node: TaskNode) -> NodeResult:
            t0 = time.perf_counter()
            dep_outputs = {d: results[d].value for d in node.deps}
            candidates = (node.fn,) + node.fallback_fns
            last_err = ""

            async with sem:
                await self._emit({"type": "NODE_RUNNING", "node_id": node.id, "name": node.name})
                for idx, fn in enumerate(candidates):
                    try:
                        val = await self._invoke(fn, dep_outputs, node)
                        elapsed = (time.perf_counter() - t0) * 1000.0
                        status = "remapped" if idx > 0 else "done"
                        if idx > 0:
                            await self._emit({
                                "type": "NODE_REMAPPED",
                                "node_id": node.id,
                                "fallback_index": idx,
                            })
                        return NodeResult(
                            id=node.id,
                            status=status,
                            value=val,
                            attempt_count=idx + 1,
                            remapped_index=idx,
                            elapsed_ms=elapsed,
                        )
                    except Exception as exc:
                        last_err = f"{type(exc).__name__}: {exc}"
                        if idx + 1 < len(candidates):
                            await self._emit({
                                "type": "NODE_RETRY_REMAP",
                                "node_id": node.id,
                                "failed_attempt": idx + 1,
                                "error": last_err,
                            })

            elapsed = (time.perf_counter() - t0) * 1000.0
            return NodeResult(
                id=node.id,
                status="failed",
                error=last_err,
                attempt_count=len(candidates),
                remapped_index=0,
                elapsed_ms=elapsed,
            )

        def _schedule(nid: str) -> None:
            active_tasks[nid] = asyncio.create_task(_run_node(nodes[nid]))

        def _mark_skipped_downstream(failed_id: str) -> None:
            queue = list(dependents[failed_id])
            while queue:
                child_id = queue.pop(0)
                if child_id in results or child_id in active_tasks:
                    continue
                results[child_id] = NodeResult(
                    id=child_id,
                    status="skipped",
                    error=f"Upstream dependency '{failed_id}' failed/skipped",
                )
                queue.extend(dependents[child_id])

        for nid, cnt in pending_deps.items():
            if cnt == 0:
                _schedule(nid)

        while active_tasks:
            done_set, _ = await asyncio.wait(
                active_tasks.values(),
                return_when=asyncio.FIRST_COMPLETED,
            )
            finished_ids = [nid for nid, t in active_tasks.items() if t in done_set]
            for nid in finished_ids:
                task = active_tasks.pop(nid)
                res = task.result()
                results[nid] = res
                await self._emit({
                    "type": "NODE_FINISHED",
                    "node_id": nid,
                    "status": res.status,
                    "elapsed_ms": round(res.elapsed_ms, 2),
                })
                if res.status == "failed":
                    _mark_skipped_downstream(nid)
                    continue
                for child_id in dependents[nid]:
                    if child_id in results:
                        continue
                    pending_deps[child_id] -= 1
                    if pending_deps[child_id] == 0:
                        _schedule(child_id)

        return results
