# -*- coding: utf-8 -*-
"""
core/tool_labels.py
===================
把工具呼叫（工具名稱 + 參數）轉成使用者看得懂的白話描述，供聊天室步驟列顯示用。
未知工具一律退回「使用工具：<名稱>」，不會丟例外。
"""
from typing import Any, Dict

# 工具名稱 -> 白話動作
TOOL_ACTIONS: Dict[str, str] = {
    "list_windows": "查看目前開著哪些視窗",
    "inspect_accessibility_tree": "讀取視窗裡有哪些按鈕和欄位",
    "ui_invoke": "按下按鈕",
    "ui_type": "在欄位裡打字",
    "ui_click": "點擊畫面上的項目",
    "ui_read_text": "讀取視窗裡的文字",
    "inspect_window_background": "看一下視窗畫面",
    "capture_desktop_screen": "截圖看整個螢幕",
    "watch_video": "觀看並分析影片內容",
    "ocr_screen": "辨識螢幕上的文字",
    "recall_activity": "查你之前在電腦上看過的東西",
    "memory_search": "在長期記憶裡找相關的事",
    "list_demo_playbooks": "查看錄好的操作劇本",
    "run_demo_playbook": "重播錄好的操作劇本",
    "probe_app_interfaces": "檢查軟體有沒有更快的控制方式",
    "computer_read_pages": "逐畫面讀完文件",
    "click_screen": "用滑鼠點擊螢幕",
    "type_text": "用鍵盤打字",
    "send_ide_feedback": "把訊息送到編輯器",
    "dispatch_ai_coding_prompt": "把提示詞送進 AI 工具",
    "app_howto": "查這個軟體的操作手冊",
    "web_howto": "查網站操作參考與以前學到的心得",
    "learn_app_ui": "自動探索軟體的選單與按鈕",
    "check_app_updates": "檢查軟體有沒有更新、改了什麼",
    "scan_files_for_organize": "看看資料夾裡每個檔案的內容",
    "apply_file_organization": "依內容把檔案分類到資料夾",
    "clean_up_files": "把不重要的檔案移到資源回收筒",
    "list_credentials": "查看「個人資訊」裡允許使用的項目（看不到內容）",
    "fill_credential": "從「個人資訊」填入帳號／密碼／卡號（內容不顯示）",
    "get_profile_info": "讀取你存的個人基本資料（姓名、電話、Email、地址…）",
    "declare_long_running_task": "告訴系統接下來會跑很久",
    "ask_other_ai": "請其他 AI 幫忙",
    "write_text_file": "建立或寫入檔案（會先問你同意）",
    "list_default_apps": "查看預設程式設定",
    "set_default_app": "變更預設程式設定（會先問你同意）",
    "manage_files": "建立資料夾／搬移／改名／刪除檔案（會先問你同意）",
    "team_edit_file": "原地精準修改檔案（多代理鎖定共編）",
    "board_post": "在多代理共享看板同步進度與分工",
    "board_read": "查看多代理共享看板與隊友改動紀錄",
    "spawn_subagent": "派發子代理平行協作",
    "wait_subagents": "等待子代理完成並彙整結果",
    "check_progress": "查看隊友做到哪",
    "team_verify_code": "在沙箱裡執行檢查程式（審查用）",
    "take_over_work": "收回隊友的半成品轉派或自己接手",
    "hand_over_leadership": "把組長交給隊友（自己 token 快用完時）",
    "wait_teammate": "等隊友那一步完成再接著做",
    "send_to_agent": "傳訊息給團隊內其他代理",
    "list_team": "查看多代理團隊狀態",
    "open_file_in_app": "用指定軟體開啟檔案",
    "read_app_help": "讀這個軟體的說明文件",
    "research_app_howto": "上網查這個軟體的操作方法",
    "save_app_knowledge": "把學到的操作方法記下來",
    "type_in_app": "在軟體視窗裡輸入文字",
    "read_app_document": "讀出開著的文件內容",
    "office_write_section": "只寫 Word 的某一節／Excel 的某張工作表",
    "edit_word_document": "直接修改 Word 檔內容（取代文字／加段落，會先問你同意）",
    "find_app_feature": "在軟體的功能目錄裡找功能",
    "use_app_feature": "打開軟體的某個內建功能",
    "list_installed_software": "查看電腦裡安裝了哪些軟體",
    "launch_application": "開啟軟體",
    "ghost_launch_app": "在隔離幽靈桌面背景開啟軟體",
    "ghost_list_windows": "查看幽靈桌面中的視窗",
    "ghost_inspect_window": "檢視幽靈桌面視窗畫面與元件",
    "ghost_click": "在幽靈桌面視窗內無干擾點擊",
    "ghost_type": "在幽靈桌面視窗內無干擾打字",
    "ghost_key": "在幽靈桌面視窗內送出按鍵",
    "ghost_scroll": "在幽靈桌面視窗內捲動畫面",
    "ghost_close_app": "關閉幽靈桌面中的視窗",
    "run_background_shell": "在背景執行指令",
    "git_status": "查看 Git 版本庫狀態",
    "git_diff": "查看 Git 修改內容",
    "git_log": "查看 Git 提交紀錄",
    "git_commit": "建立 Git 提交",
    "git_pull": "從遠端拉取 Git 更新",
    "git_push": "推送 Git 提交到遠端",
    "create_custom_tool": "建立新的自造工具（要你同意）",
    "list_custom_tools": "查看自造工具",
    "run_custom_tool": "執行自造工具",
    "delete_custom_tool": "刪除自造工具",
    "run_linux_shell": "執行 Linux 指令",
    "sandbox_execute": "在沙盒裡執行指令",
    "web_search": "上網搜尋",
    "web_fetch": "讀取網頁內容",
    "browser_navigate": "在背景瀏覽器讀取網頁",
    "open_url_for_user": "在你的瀏覽器打開網頁",
    "browser_screenshot": "擷取網頁畫面",
    "browser_extract": "讀取網頁上的文字和連結",
    "browser_click": "點擊網頁上的項目",
    "browser_type": "在網頁欄位裡打字",
    "browser_close": "關閉瀏覽器",
    "search_local_files": "搜尋電腦裡的檔案",
    "read_local_file": "讀取檔案內容",
    "list_folder": "列出資料夾內容",
    "get_system_info": "查看電腦系統資訊",
    "get_current_location": "取得目前位置（Windows 定位）",
    "find_places": "在地圖上找附近的店（評分、地址、距離）",
    "extract_products": "讀購物網站的商品價格與庫存（比價用）",
    "agenda_add": "新增行程到行事曆",
    "agenda_list": "查看行事曆行程",
    "agenda_find_free": "在行事曆找空檔",
    "agenda_update": "修改行程",
    "agenda_delete": "刪除行程",
    "agenda_export": "匯出行程（.ics）",
    "agenda_import": "匯入行事曆檔（.ics）",
    "find_images": "找可合法使用的圖片",
    "send_to_phone": "傳訊息或檔案到你的手機",
    "text_to_speech": "把文字念成語音檔",
    "news_search": "查最新新聞（多個新聞來源）",
    "market_quote": "查股票、匯率、加密貨幣行情",
    "calculate": "精準計算（Excel 公式）",
    "query_table": "篩選與統計表格",
    "grep_files": "在檔案裡搜尋文字",
    "find_duplicate_files": "找內容相同的檔案",
    "notify_discord": "發送 Discord 通知",
    "cdr_sanitize_file": "清理檔案中的可疑內容",
    "scan_antivirus": "掃描病毒",
    "audit_system_security": "檢查系統安全設定",
    "kill_threat_process": "關閉可疑程式",
    "lock_file_anti_tamper": "鎖定檔案防止被修改",
    "configure_api_provider": "設定 AI 服務連線",
    "install_skill": "安裝技能",
    "run_skill_script": "執行技能腳本",
    "list_installed_skills": "查看已安裝的技能",
    "gmail_list_messages": "查看 Gmail 信件",
    "gmail_send_message": "寄出 Gmail",
    "gdrive_search_files": "搜尋 Google 雲端硬碟",
    "gdrive_upload_file": "上傳到 Google 雲端硬碟",
    "gdocs_create_or_append": "編輯 Google 文件",
    "gsheets_action": "編輯 Google 試算表",
    "gcalendar_list_events": "查看 Google 行事曆",
    "syntax_error": "工具呼叫格式有誤",
    "queue_inject": "吸收佇列中的補充指示",
}

# AI 編碼工具代號 -> 顯示名稱
_AI_TOOL_NAMES = {
    "claude_code": "Claude Code",
    "claude": "Claude",
    "vscode": "VS Code",
    "codex": "Codex",
    "cursor": "Cursor",
    "antigravity": "Antigravity",
}

# 依序挑第一個有值的參數當作補充說明
_DETAIL_KEYS = (
    "prompt_text", "text", "query", "url", "command", "target_path", "file_path",
    "path", "question", "selector_or_text", "target_label", "message", "skill_name", "target",
)


def _short(value: Any, limit: int = 40) -> str:
    s = " ".join(str(value).split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def describe_tool_call(tool: str, args: Any) -> Dict[str, str]:
    """回傳 {"action": 白話動作, "detail": 補充說明（可能為空字串）}"""
    tool = str(tool or "")
    action = TOOL_ACTIONS.get(tool) or f"使用工具：{tool or '未知'}"
    if not isinstance(args, dict):
        return {"action": action, "detail": ""}

    if tool == "dispatch_ai_coding_prompt":
        hint = str(args.get("tool_hint") or "").strip().lower()
        name = _AI_TOOL_NAMES.get(hint, hint or "AI 工具")
        action = f"把提示詞送進 {name}"

    detail = ""
    for key in _DETAIL_KEYS:
        val = args.get(key)
        if val not in (None, "", [], {}):
            detail = f"「{_short(val)}」"
            break
    return {"action": action, "detail": detail}
