# -*- coding: utf-8 -*-
"""
Shell 指令風險分級（取代原本只有 11 條規則的黑名單）

分三級：
- READ_ONLY   ：確定只讀的指令（列目錄、讀檔、git status、跑測試…）→ 任何模式都直接放行
- DESTRUCTIVE ：會刪改檔案、殺行程、改系統設定、安裝套件、下載執行… → 除了 Turbo 模式都要你按批准
- UNKNOWN     ：判斷不了的其他指令 → Default / 嚴格審查模式要批准；Auto 模式放行；Turbo 放行

指令會先依 ; | && || 換行 拆成多段，每一段都要是 READ_ONLY 整條才算 READ_ONLY；
任一段命中破壞性規則就是 DESTRUCTIVE。
"""
from __future__ import annotations

import re
from typing import List, Tuple

READ_ONLY = "READ_ONLY"
DESTRUCTIVE = "DESTRUCTIVE"
UNKNOWN = "UNKNOWN"

# ---- 破壞性規則：(正則, 說明) ----------------------------------------------------
_DESTRUCTIVE_RULES: List[Tuple[str, str]] = [
    (r"(?<![\w-])(remove-item|rm|del|erase|rd|rmdir|ri)(?![\w-])", "刪除檔案或資料夾"),
    (r"(?<![\w-])(move-item|mv|move|rename-item|ren|rni)(?![\w-])", "搬移或改名檔案"),
    (r"(?<![\w-])(set-content|add-content|out-file|clear-content|clc|new-item|ni|mkdir|md|copy-item|cp|copy|xcopy|robocopy)(?![\w-])", "建立或改寫檔案"),
    # 2>&1、2>$null、>$null、>nul 不會寫檔，不算
    (r"(?<![<>=-])\d?>{1,2}(?![>=])(?!\s*(?:&\d|\$null\b|nul\b))", "把輸出寫入檔案（>、>>）"),
    (r"(?<![\w-])(stop-process|kill|spps|taskkill|tskill)(?![\w-])", "結束其他程式"),
    (r"(?<![\w-])(stop-service|restart-service|set-service|start-service|new-service|sc(\.exe)?\s+(stop|delete|config|create))(?![\w-])", "變更系統服務"),
    (r"(?<![\w-])(shutdown|restart-computer|stop-computer|logoff)(?![\w-])", "關機、重開或登出"),
    (r"(?<![\w-])(set-executionpolicy|set-itemproperty|new-itemproperty|remove-itemproperty|sp)(?![\w-])", "修改系統或登錄檔設定"),
    (r"(?<![\w-])reg(\.exe)?\s+(add|delete|import|copy|restore|load)", "修改登錄檔"),
    (r"(?<![\w-])(bcdedit|diskpart|format|format-volume|clear-disk|initialize-disk|cipher|manage-bde|vssadmin|wbadmin)(?![\w-])", "磁碟或開機設定"),
    (r"(?<![\w-])(icacls|takeown|attrib|cacls)(?![\w-])", "修改檔案權限或屬性"),
    (r"(?<![\w-])net(\.exe)?\s+(user|localgroup|share|use|stop|start)", "帳號、共用或服務設定"),
    (r"(?<![\w-])(netsh|schtasks|register-scheduledtask|unregister-scheduledtask|set-netfirewallrule|new-netfirewallrule)(?![\w-])", "網路、防火牆或排程設定"),
    (r"(?<![\w-])(winget|choco|scoop)\s+(install|uninstall|upgrade|remove)", "安裝或移除軟體"),
    (r"(?<![\w-])(pip3?|python(3)?\s+-m\s+pip|uv\s+pip|conda)\s+(install|uninstall|remove)", "安裝或移除 Python 套件"),
    (r"(?<![\w-])(npm|pnpm|yarn)\s+(install|i|add|uninstall|remove|rm|update|publish)(?![\w-])", "安裝、移除或發佈 npm 套件"),
    (r"(?<![\w-])git\s+(push|pull|fetch|clone|reset|clean|checkout|restore|rebase|merge|commit|stash|rm|mv|branch\s+-[dD]|tag\s+-d|filter-branch|gc|prune)(?![\w-])", "改變 Git 版本庫或與遠端同步"),
    (r"(?<![\w-])(invoke-expression|iex)(?![\w-])", "執行動態產生的程式碼"),
    (r"(?<![\w-])(invoke-webrequest|iwr|invoke-restmethod|irm|curl|wget|start-bitstransfer|certutil)(?![\w-])", "從網路下載或上傳"),
    (r"(?<![\w-])start-process\b.*-verb\s+runas", "要求系統管理員權限"),
    (r"(?<![\w-])(start-process|saps)(?![\w-])", "啟動外部程式"),
    (r"-(enc|encodedcommand|e|ec)\s+[a-z0-9+/=]{16,}", "執行編碼混淆過的指令"),
    (r"(?<![\w-])(python3?|py|node|deno|bun|ruby|perl)\s+.*(-c|-e|--eval)(?![\w-])", "執行內嵌程式碼"),
    (r"(?<![\w-])(powershell|pwsh)(\.exe)?\b.*\s-(enc|encodedcommand|c|command|f|file)(?![\w-])", "另開 PowerShell 執行指令或腳本"),
    (r"(?<![\w-])cmd(\.exe)?\b.*\s/[ckr](?![\w-])", "另開 cmd 執行指令"),
    (r"(?<![\w-])(add-type|invoke-command|icm)(?![\w-])", "動態編譯或遠端/腳本區塊執行"),
    (r"\[[\w.]+\]::", "直接呼叫 .NET 靜態方法"),
    (r"(?<![\w-])(set-mppreference|add-mppreference|remove-mppreference)(?![\w-])", "變更 Defender 設定"),
    # Windows 內建、可以下載或執行遠端程式碼的系統工具（LOLBins）
    (r"(?<![\w-])(mshta|rundll32|regsvr32|msiexec|bitsadmin|wscript|cscript|installutil|msbuild|regasm|regsvcs|"
     r"cmstp|forfiles|pcalua|odbcconf|mavinject|msxsl|wmic|esentutl|expand|extrac32|makecab)(\.exe)?(?![\w-])",
     "Windows 系統工具可下載或執行外部程式碼"),
    (r"net\.webclient|downloadstring|downloadfile|downloaddata|uploadfile|uploadstring|uploaddata|"
     r"system\.net\.http|new-object\s+-com(object)?", "用 .NET／COM 物件下載、上傳或執行"),
    # PowerShell 會改變系統的動詞（Remove-LocalUser、New-LocalUser、Unblock-File、Send-MailMessage…）。
    # 只讀或只影響這個殼層的少數例外放行：Set-Location、Start-Sleep、Set/New/Clear-Variable、Clear-Host、Write-Host/Output
    (r"(?<![\w-])(?!(?:set-location|start-sleep|set-variable|new-variable|clear-variable|clear-host|set-strictmode)(?![\w-]))"
     r"(add|clear|copy|move|new|remove|rename|reset|set|disable|enable|install|uninstall|register|unregister|restart|"
     r"resume|start|stop|suspend|import|export|invoke|update|publish|unpublish|save|grant|revoke|block|unblock|protect|"
     r"unprotect|mount|dismount|initialize|repair|restore|backup|send|edit|expand|compress|connect|disconnect|lock|"
     r"unlock|deny|approve|submit)-[a-z]\w*",
     "PowerShell 會改變系統或資料的指令"),
    # ---- Linux（bash）常見的破壞性指令 ----
    (r"(?<![\w-])(chmod|chown|chgrp|ln|touch|truncate|dd|shred|tee|install|unlink|mkfs(\.\w+)?|mount|umount|crontab|systemctl|service|useradd|userdel|usermod|passwd|sudo|su|apt(-get)?|yum|dnf|pacman|brew|snap)(?![\w-])", "修改檔案、權限或系統（Linux）"),
    (r"(?<![\w-])sed\s+(-[a-z]*i|--in-place)", "直接改寫檔案內容（sed -i）"),
    (r"(?<![\w-])find\s.*\s-(delete|exec|execdir|ok|okdir|fprint|fprintf|fls)(?![\w-])", "find 搭配刪除、寫檔或執行其他指令"),
    (r"(?<![\w-])sort\b.*\s(-o|--output)(?![\w-])", "sort 將結果寫入檔案"),
    (r"(?<![\w-])(xargs|nohup|eval|exec|source|bash|sh|zsh|wsl)(?![\w-])", "另開殼層或間接執行指令"),
    (r"(?<![\w-])(scp|rsync|ssh|nc|ncat|telnet|ftp|sftp)(?![\w-])", "遠端連線或傳輸檔案"),
]
# 指令名稱前後不能緊鄰路徑或副檔名字元，避免 README.md 的「md」、C:\move 的「move」被誤判
_B, _E = r"(?<![\w.\\/:$-])", r"(?![\w.\\/:-])"
_DESTRUCTIVE = [
    (re.compile(p.replace(r"(?<![\w-])", _B).replace(r"(?![\w-])", _E), re.IGNORECASE), why)
    for p, why in _DESTRUCTIVE_RULES
]

# ---- 只讀白名單（每一段的開頭）----------------------------------------------------
_READ_ONLY_HEADS = [
    r"get-[\w-]+", r"(dir|ls|gci|gi|gp|gc|cat|type|more|tree|pwd|gl|cd|sl|set-location|push-location|pop-location)",
    r"select-string|sls|findstr|find|where(\.exe)?|where-object|\?|select-object|select|sort-object|sort|group-object|measure-object|measure",
    r"format-(table|list|wide)|ft|fl|out-string|out-host|write-output|write-host|echo|convertto-json|convertfrom-json",
    r"test-path|resolve-path|split-path|join-path|test-connection|compare-object",
    r"whoami|hostname|ipconfig|systeminfo|tasklist|ver|date|time|ping|nslookup|tracert|netstat|route\s+print|arp\s+-a",
    r"git\s+(status|log|diff|show|blame|branch|remote|rev-parse|ls-files|describe|shortlog|config\s+--get|tag)",
    r"(python3?|py|node|npm|pip3?|git|dotnet|java|cargo|rustc|go)\s+(--version|-v|version)",
    r"pip3?\s+(list|show|freeze|check)", r"npm\s+(ls|list|outdated|view|test|run\s+test)", r"cargo\s+(test|check|build)",
    r"(python3?|py)\s+-m\s+(pytest|unittest|pyflakes|py_compile|mypy|ruff\s+check)", r"pytest", r"ruff\s+check",
    # ---- Linux（bash）常見的只讀指令 ----
    r"head|tail|wc|grep|egrep|fgrep|rg|less|file|stat|du|df|uname|basename|dirname|realpath|readlink",
    r"uniq|cut|tr|column|nl|diff|cmp|id|uptime|free|ps|which|type|ll|la|true|false|printf",
]
_READ_ONLY = re.compile(r"^\s*(" + "|".join(_READ_ONLY_HEADS) + r")(?![\w-])", re.IGNORECASE)

# 任何可能包裝/展開子指令、腳本區塊、混淆或重導向的語法，一律禁止被判定為 READ_ONLY
_SAFE_REDIRECT_RE = re.compile(r"(?:\d?>&\d|\d?>\s*(?:\$null\b|nul\b))", re.IGNORECASE)
_READ_ONLY_FORBIDDEN_RE = re.compile(
    r"\$\(|`|\{|\}|<\(|>\(|\^|::|(?<!\d>)(?<!>)&(?!&)|[<>]",
    re.IGNORECASE,
)

# 依 ; | && || & 換行 拆段（保留 2>&1 等重導向裡的 &）
_SPLIT = re.compile(r"\s*(?:;|\|\||&&|\||(?<!\d>)(?<!>)&(?!&)|\r?\n)\s*")


def split_segments(command: str) -> List[str]:
    return [s for s in _SPLIT.split(command or "") if s.strip()]


def classify_command(command: str) -> Tuple[str, str]:
    """回傳 (等級, 原因)。"""
    cmd = (command or "").strip()
    if not cmd:
        return READ_ONLY, "空指令"
    for rx, why in _DESTRUCTIVE:
        if rx.search(cmd):
            return DESTRUCTIVE, why
    stripped_safe = _SAFE_REDIRECT_RE.sub("", cmd)
    if _READ_ONLY_FORBIDDEN_RE.search(stripped_safe):
        return UNKNOWN, "包含子指令展開、腳本區塊、重導向或特殊殼層符號"
    segs = split_segments(cmd)
    if segs and all(_READ_ONLY.match(s) for s in segs):
        return READ_ONLY, "只讀查詢指令"
    return UNKNOWN, "無法確認是否只讀的指令"


# ---- 用指令模擬鍵盤／滑鼠：一律不准（不分執行模式）--------------------------------
# 這類輸入會送到「當時在前景的任何視窗」，也會繞過多代理排隊用桌面、不准打進使用者檔案等保護。
_SIMULATED_INPUT = re.compile(
    r"sendkeys|sendwait\s*\(|keybd_event|sendinput|mouse_event|setcursorpos|appactivate|"
    r"(?:post|send)message[aw]?\b.*\bwm_(?:key|char|sys|lbutton|rbutton)|"
    r"pyautogui|pynput|pydirectinput|\bkeyboard\.(?:write|press|send|type)\b|\bmouse\.(?:click|move|press)\b|"
    r"autoit|autohotkey|\.ahk\b|nircmdc?(?:\.exe)?\s+send|xdotool|ydotool|wtype\b",
    re.IGNORECASE)


def simulated_input(command: str) -> str:
    """指令裡有模擬按鍵／滑鼠的寫法就回傳命中的片段，沒有回傳空字串。"""
    m = _SIMULATED_INPUT.search(command or "")
    if not m or classify_command(command)[0] == READ_ONLY:  # 例如 Select-String 搜尋 SendKeys 這個字只是查詢
        return ""
    return m.group(0)


SIMULATED_INPUT_HINT = ("不能用指令模擬按鍵或滑鼠（SendKeys、keybd_event、pyautogui 之類）：這種輸入會打進當時在前景的任何視窗，"
                        "也會繞過排隊用桌面與「不准打進使用者檔案」的保護。請改用 ui_type／ui_invoke（不必搶前景）、"
                        "type_text／computer_key（會排隊用桌面）；滑鼠操作有內建工具：點擊用 click_screen／ui_click，"
                        "按住拖曳（畫圖形、框選、移動、調整大小）用 computer_drag，滾輪用 computer_scroll；"
                        "Word／Excel 的內容可用 office_write_section；改現有 Word 檔（取代文字、加段落）用 edit_word_document。這些工具都能用，不是做不到。")


def needs_approval(level: str, execution_mode: str) -> bool:
    """依你在輸入框選的執行模式決定要不要跳批准視窗。"""
    mode = (execution_mode or "default").lower()
    if level == READ_ONLY:
        return False
    if mode == "turbo":
        return False
    if mode == "auto":
        return level == DESTRUCTIVE
    return True  # default / request_review：只要不是確定只讀就問
