# -*- coding: utf-8 -*-
"""
工具風險分級＋依前例自動核准（減少打擾，但最危險的事永遠要你親自按）。

風險分四級：
- LOW 低：只讀取（看畫面、搜尋、讀網頁、讀信）。
- MEDIUM 中：會操作或修改（點擊、輸入、寫檔、唯讀以外的一般指令）。
- HIGH 高：影響較大（Google 寫入、修改設定、執行技能腳本、MCP 寫入工具）。
- CRITICAL 極高：刪除／破壞性指令、寄信或對外發訊息、帳密與付款、安裝軟體／技能、主動防禦、改 Syntra 資安設定。

依前例自動核准：同一件事（同一個工具＋同一個對象，例如同一條指令、同一個網站、同一個軟體）
你最近已經批准過至少 2 次、批准率 ≥ 85%、而且最近一次是批准 → 下次直接放行，並記在稽核紀錄裡。
- CRITICAL 永遠不自動核准；要輸入 PIN 的（付款、信用卡）也不會。
- 嚴格審查模式（request_review）下不自動核准。
- 你拒絕過一次，同一件事就要重新累積前例。
- 前例 30 天沒再出現就作廢。
- 設定 permissions.precedent_auto_approve = false 可整個關掉。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

LOW, MEDIUM, HIGH, CRITICAL = "LOW", "MEDIUM", "HIGH", "CRITICAL"
LEVELS = (LOW, MEDIUM, HIGH, CRITICAL)
LEVEL_LABELS = {LOW: "低風險", MEDIUM: "中風險", HIGH: "高風險", CRITICAL: "極高風險"}

MIN_APPROVALS = 2
MIN_RATE = 0.85
PRECEDENT_TTL_SEC = 30 * 24 * 3600

# ── 風險分級 ───────────────────────────────────────────────────────────────
_CRITICAL_TOOLS = frozenset({
    "fill_credential", "list_credentials", "get_profile_info", "gmail_send_message", "dispatch_ai_coding_prompt", "send_ide_feedback",
    "install_skill", "configure_api_provider", "add_domain_whitelist", "delete_schedule",
    "kill_threat_process", "block_malicious_ip", "threat_hunter_annihilate", "counter_strike_retaliate",
    "execute_os_cpr", "lock_file_anti_tamper", "unlock_file_anti_tamper", "self_heal_files",
    "ai_predict_and_patch_vulnerability", "citadel_backup_data", "use_syntra_feature",
    "create_custom_tool",   # AI 自造新工具：每次建立都要你親自看過指令模板
})
_CATEGORY_LEVEL = {
    "screen_read": LOW, "web": LOW, "google_read": LOW,
    "browser": MEDIUM, "desktop_control": MEDIUM,
    "google_write": HIGH, "system_config": CRITICAL, "active_defense": CRITICAL, "outbound": CRITICAL,
}
_SHELL_TOOLS = frozenset({"run_background_shell", "run_linux_shell"})
_CALLER_LEVEL = {"TRANSACTION": CRITICAL, "CRITICAL": CRITICAL}
_SEND_RE = re.compile(
    r"(send|post|publish|submit|purchase|checkout|pay|order|delete|remove|uninstall|format|wipe|shred|transfer|"
    r"送出|寄出|傳送|發送|發布|發佈|提交|刪除|移除|清空|付款|支付|購買|結帳|下單|轉帳|匯款|解除安裝|格式化)", re.I)
_LABEL_KEYS = ("target_label", "label", "button", "name", "text", "selector_or_text")


def _action(payload: Dict[str, Any]) -> str:
    return str((payload or {}).get("action") or (payload or {}).get("tool") or "").strip()


def _args(payload: Dict[str, Any]) -> Dict[str, Any]:
    a = (payload or {}).get("args")
    return a if isinstance(a, dict) else {k: v for k, v in (payload or {}).items() if k not in ("action", "tool")}


def classify(payload: Dict[str, Any], caller_risk: str = "") -> Tuple[str, str]:
    """回傳 (風險等級, 中文原因)。"""
    tool = _action(payload)
    args = _args(payload)
    if str(caller_risk or "").upper() in _CALLER_LEVEL:
        return CRITICAL, "涉及付款、交易或需要 PIN 的操作"
    labels = " ".join(str(args.get(k) or "") for k in _LABEL_KEYS)
    if labels.strip() and _SEND_RE.search(labels):
        return CRITICAL, "要按的是送出／刪除／付款這類按鈕"
    if tool in _CRITICAL_TOOLS:
        return CRITICAL, "會對外發送、動到帳密／設定／安裝，或屬於主動防禦"
    if tool in _SHELL_TOOLS:
        try:
            from core.command_policy import classify_command, READ_ONLY, DESTRUCTIVE
            lv, why = classify_command(str(args.get("command") or ""))
        except Exception:
            return HIGH, "執行系統指令"
        if lv == DESTRUCTIVE:
            return CRITICAL, why or "破壞性指令（刪除、格式化、強制推送…）"
        if lv == READ_ONLY:
            return LOW, why or "唯讀指令"
        return MEDIUM, why or "一般指令"
    if tool == "run_skill_script":
        return HIGH, "執行技能腳本（可跑本機程式碼）"
    if tool.startswith("git_"):
        if tool == "git_push" and args.get("force"):
            return CRITICAL, "強制推送會覆蓋遠端版本庫的歷史"
        if tool == "git_push":
            return HIGH, "把提交推送到遠端版本庫（別人看得到）"
        if tool in ("git_commit", "git_pull"):
            return MEDIUM, "修改本機版本庫"
        return LOW, "只讀版本庫"
    if tool == "custom_tool":   # AI 自造工具：用模板展開後的指令分級，再取較高者
        lv_cmd = classify({"action": "run_background_shell", "command": args.get("command") or ""})
        declared = str(args.get("risk_tier") or "").upper()
        lv = max(lv_cmd[0], declared if declared in LEVELS else LOW, key=LEVELS.index)
        return lv, f"自造工具「{args.get('name') or ''}」：{lv_cmd[1]}"
    if tool == "mcp_tool":
        name = str((payload or {}).get("tool") or args.get("tool") or "")
        return (CRITICAL if _SEND_RE.search(name) else HIGH), "MCP 工具可能修改檔案或外部資料"
    if tool == "manage_files":
        return (CRITICAL, "刪除檔案（進資源回收筒）") if args.get("action") == "delete" else (MEDIUM, "建立資料夾／搬移／改名／複製檔案")
    if tool in ("write_text_file", "office_write_section", "edit_word_document"):
        return MEDIUM, "寫入檔案"
    if tool in ("fetch_url", "web_fetch", "browser_navigate"):
        return LOW, "讀取網頁"
    try:
        from core.permissions import _TOOL_CATEGORY
        cat = _TOOL_CATEGORY.get(tool)
    except Exception:
        cat = None
    if cat in _CATEGORY_LEVEL:
        return _CATEGORY_LEVEL[cat], ""
    if _SEND_RE.search(tool):
        return CRITICAL, "看起來會送出、刪除或付款"
    return MEDIUM, ""


# ── 「同一件事」的辨識 ──────────────────────────────────────────────────────
_TARGET_KEYS = ("app", "app_name", "process_name", "window_title", "skill_name", "script_name", "path", "file_path",
                "folder", "to", "recipient", "target", "feature", "name", "target_label", "selector_or_text")


def _host(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url if "://" in url else "https://" + url).hostname or "").lower()
    except Exception:
        return ""


def signature(payload: Dict[str, Any]) -> Optional[str]:
    """把一次操作濃縮成「同一件事」的鍵；認不出對象的回傳 None（就不會自動核准）。"""
    tool = _action(payload)
    if not tool:
        return None
    args = _args(payload)
    if tool in _SHELL_TOOLS:
        cmd = " ".join(str(args.get("command") or "").split())
        return f"{tool}|{cmd.lower()}" if cmd else None
    if tool == "custom_tool":   # 同一個自造工具＋同一條展開後的指令
        cmd = " ".join(str(args.get("command") or "").split())
        return f"custom|{str(args.get('name') or '').lower()}|{cmd.lower()}" if cmd else None
    if tool.startswith("git_"):  # 同一個版本庫（推送再加上遠端與分支）
        repo = str(args.get("repo") or "").strip().lower().rstrip("\\/")
        if not repo:
            return None
        extra = f"|{args.get('remote') or ''}|{args.get('branch') or ''}" if tool == "git_push" else ""
        if tool == "git_commit":   # 提交的範圍不同（全部 vs 指定檔案）就不是同一件事
            paths = sorted(str(p).strip().lower() for p in (args.get("paths") or []))
            extra = f"|all={bool(args.get('stage_all'))}|" + ",".join(paths)[:300]
        return f"{tool}|{repo}{extra}"
    if tool == "mcp_tool":   # 同一個 MCP 子工具＋同樣的參數（參數裡有網址也不能只看主機）
        name = str((payload or {}).get("tool") or "")
        return f"mcp|{name}|" + json.dumps(args.get("args") or args, ensure_ascii=False, sort_keys=True)[:300]
    url = str(args.get("url") or (payload or {}).get("url") or "")
    if url:
        h = _host(url)
        if not h:
            return None
        if classify(payload)[0] == LOW:   # 只讀網頁：同一個網站就算同一件事
            return f"{tool}|host:{h}"
        # 其他帶網址的動作：網址之外的參數（要送出的內容等）也要一樣
        rest = {k: v for k, v in args.items() if k != "url"}
        return f"{tool}|host:{h}|" + json.dumps(rest, ensure_ascii=False, sort_keys=True, default=str)[:300]
    parts = []
    for k in _TARGET_KEYS:
        v = args.get(k)
        if v not in (None, "", [], {}):
            parts.append(f"{k}={str(v).strip().lower()[:160]}")
    # 打字類動作：要打的內容不同就不是同一件事（只比對目標名稱，任何文字都會被自動核准）
    if parts and isinstance(args.get("text"), str) and args.get("text"):
        parts.append("text#" + hashlib.sha256(args["text"].encode("utf-8")).hexdigest()[:16])
    if tool == "run_skill_script":
        return f"{tool}|" + ";".join(parts) if parts else None
    if parts:
        return f"{tool}|" + ";".join(parts)
    # 認不出對象：只有低風險（只讀）的工具可以整個工具算同一件事，其餘不累積前例
    return f"{tool}|*" if classify(payload)[0] == LOW else None


# ── 前例紀錄 ───────────────────────────────────────────────────────────────
_lock = threading.Lock()
_cache: Dict[str, Any] = {"path": None, "data": None}


def _path(data_dir: Optional[Path] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / "approval_precedents.json"
    from core import runtime_paths as _rp
    return _rp.writable_data_dir("security") / "approval_precedents.json"


def _load(data_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    p = _path(data_dir)
    if _cache["path"] == str(p) and _cache["data"] is not None:
        return _cache["data"]
    data: Dict[str, Dict[str, Any]] = {}
    try:
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                data = {k: v for k, v in d.items() if isinstance(v, dict)}
    except Exception:
        data = {}
    _cache.update(path=str(p), data=data)
    return data


def _save(data: Dict[str, Dict[str, Any]], data_dir: Optional[Path] = None) -> None:
    p = _path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def record_decision(payload: Dict[str, Any], approved: bool, caller_risk: str = "",
                    data_dir: Optional[Path] = None, now: Optional[float] = None) -> None:
    """使用者親自按了批准／拒絕：記下來當前例。"""
    sig = signature(payload)
    if not sig:
        return
    level, _ = classify(payload, caller_risk)
    t = now if now is not None else time.time()
    with _lock:
        data = _load(data_dir)
        e = data.get(sig) or {"approved": 0, "rejected": 0}
        if approved:
            e["approved"] = int(e.get("approved", 0)) + 1
        else:  # 拒絕一次：之前的批准作廢，要重新累積
            e["approved"] = 0
            e["rejected"] = int(e.get("rejected", 0)) + 1
        e.update(last=("approved" if approved else "rejected"), last_at=t, level=level)
        data[sig] = e
        _save(data, data_dir)


def precedent(payload: Dict[str, Any], data_dir: Optional[Path] = None,
              now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    sig = signature(payload)
    if not sig:
        return None
    e = _load(data_dir).get(sig)
    if not e:
        return None
    if (now if now is not None else time.time()) - float(e.get("last_at") or 0) > PRECEDENT_TTL_SEC:
        return None
    return dict(e, signature=sig)


def auto_decision(payload: Dict[str, Any], caller_risk: str = "", execution_mode: str = "default",
                  enabled: bool = True, requires_pin: bool = False, data_dir: Optional[Path] = None,
                  now: Optional[float] = None) -> Tuple[bool, str, str]:
    """回傳 (可以自動核准?, 說明, 風險等級)。"""
    level, why = classify(payload, caller_risk)
    if not enabled or os.environ.get("SYNTRA_PRECEDENT_AUTO", "1") == "0":
        return False, "依前例自動核准已關閉", level
    if requires_pin or level == CRITICAL:
        return False, f"{LEVEL_LABELS[CRITICAL]}的操作一律要你親自確認", level
    if str(execution_mode or "").lower() == "request_review":
        return False, "嚴格審查模式：每一步都要你確認", level
    e = precedent(payload, data_dir, now)
    if not e:
        return False, "沒有前例", level
    ok_n, bad_n = int(e.get("approved", 0)), int(e.get("rejected", 0))
    rate = ok_n / max(1, ok_n + bad_n)
    if e.get("last") == "approved" and ok_n >= MIN_APPROVALS and rate >= MIN_RATE:
        return True, f"你之前已批准過 {ok_n} 次同樣的操作（{LEVEL_LABELS[level]}）", level
    return False, f"前例不足（批准 {ok_n} 次、拒絕 {bad_n} 次）", level


def forget_all(data_dir: Optional[Path] = None) -> int:
    """清除所有前例（之後每件事都重新問）。回傳清掉幾筆。"""
    with _lock:
        data = _load(data_dir)
        n = len(data)
        data.clear()
        _save(data, data_dir)
        return n
