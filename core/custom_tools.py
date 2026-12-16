# -*- coding: utf-8 -*-
"""
AI 自造工具：AI 發現某件事會一直重複做（例如「把某資料夾的 PDF 轉檔」「查某服務狀態」），
可以把它包成一個「指令模板工具」，之後直接呼叫。

安全設計：
- 建立：一律跳批准卡給使用者看完整指令模板、參數與風險等級（極高風險類，永遠不吃前例）。
- 模板只能是一條 PowerShell 指令；參數用 {名稱} 佔位，執行時一律包成 PowerShell 單引號字串
  （連 ‘ ’ 這類 PowerShell 也當引號的全形符號都跳脫），參數值不能變成指令。
- 執行：展開後的整條指令照「指令分級＋對外連線閘道＋依前例核准」走——
  只讀指令直接跑；其他每次依風險詢問（同一條指令批准過多次才照前例放行；嚴格治理模式每次都問）。
- 模板裡不准有模擬鍵盤滑鼠、讀金鑰檔這類指令；環境變數裡的金鑰不會傳給子行程。
- 存在使用者資料夾（文件\\Syntra\\data\\custom_tools\\tools.json），不放程式資料夾。
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MAX_TOOLS = 100
_TIMEOUT = 120
_MAX_OUT = 20_000
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
_PH_RE = re.compile(r"\{([a-z][a-z0-9_]{0,30})\}")
_PS_QUOTES = "'\u2018\u2019\u201a\u201b"   # PowerShell 把這些都當單引號

TOOL_SPECS = [
    {"name": "create_custom_tool",
     "description": "把會重複做的一條 PowerShell 指令包成新工具，之後用 run_custom_tool 呼叫。"
                    "參數在模板裡寫成 {名稱}（不要自己加引號，執行時會自動安全地加上）。"
                    "建立前會跳出卡片讓使用者看過整條模板並同意。",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "工具代號：小寫英文、數字、底線，例如 convert_pdf_folder"},
         "description": {"type": "string", "description": "這個工具做什麼（中文）"},
         "command_template": {"type": "string",
                              "description": "PowerShell 指令模板，例如 Get-ChildItem -Path {folder} -Filter *.pdf"},
         "params": {"type": "array", "items": {"type": "object", "properties": {
             "name": {"type": "string"}, "description": {"type": "string"}, "required": {"type": "boolean"},
             "default": {"type": "string"}}},
             "description": "參數說明；模板裡每個 {名稱} 都要在這裡列出"}},
         "required": ["name", "description", "command_template"]}},
    {"name": "list_custom_tools",
     "description": "列出使用者已同意建立的自造工具（名稱、用途、參數、模板）。要做重複性工作前先看看有沒有現成的。",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "run_custom_tool",
     "description": "執行一個自造工具。依展開後指令的風險：只讀的直接跑，其他會詢問使用者（批准過多次的同一件事會照前例放行）。",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "list_custom_tools 裡的工具代號"},
         "args": {"type": "object", "description": "參數值，例如 {\"folder\": \"D:\\\\報表\"}"}},
         "required": ["name"]}},
    {"name": "delete_custom_tool",
     "description": "刪除一個自造工具（會先問使用者）。",
     "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"list_custom_tools"}

_lock = threading.Lock()


def _path(data_dir: Optional[Path] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / "tools.json"
    from core import runtime_paths as _rp
    return _rp.writable_data_dir("custom_tools") / "tools.json"


def load(data_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    p = _path(data_dir)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(data: Dict[str, Dict[str, Any]], data_dir: Optional[Path] = None) -> None:
    p = _path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def ps_quote(value: Any) -> str:
    """把任意值變成 PowerShell 單引號字串字面值（裡面的內容不會被當指令或變數展開）。"""
    s = "" if value is None else str(value)
    s = s.replace("\x00", "")
    out = []
    for ch in s:
        out.append(ch * 2 if ch in _PS_QUOTES else ch)
    return "'" + "".join(out) + "'"


def placeholders(template: str) -> List[str]:
    seen: List[str] = []
    for m in _PH_RE.finditer(template or ""):
        if m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def expand(tool: Dict[str, Any], args: Dict[str, Any]) -> Tuple[Optional[str], str]:
    args = args if isinstance(args, dict) else {}
    specs = {p["name"]: p for p in tool.get("params") or []}
    values: Dict[str, str] = {}
    for name in placeholders(tool["command_template"]):
        p = specs.get(name, {})
        v = args.get(name)
        if v in (None, ""):
            v = p.get("default")
        if v in (None, "") and p.get("required", True):
            return None, f"缺少參數 {name}（{p.get('description') or ''}）"
        values[name] = ps_quote(v if v is not None else "")
    return _PH_RE.sub(lambda m: values.get(m.group(1), m.group(0)), tool["command_template"]), ""


def _builtin_names() -> set:
    names = set(TOOL_NAMES)
    try:
        from core.tool_labels import TOOL_ACTIONS
        names |= set(TOOL_ACTIONS)
    except Exception:
        pass
    return names


def validate(name: str, template: str, params: List[Dict[str, Any]], guard=None) -> str:
    """建立前檢查；有問題回傳原因。"""
    if not _NAME_RE.match(name or ""):
        return "工具代號只能用小寫英文開頭，加上小寫英文、數字、底線（3～41 個字）"
    if name in _builtin_names() or name.startswith(("git_", "browser_", "ghost_", "mcp_")):
        return f"`{name}` 和內建工具撞名，請換一個"
    t = (template or "").strip()
    if not t or len(t) > 2000:
        return "指令模板不能空白，也不能超過 2000 字"
    if "\n" in t or "\r" in t:
        return "指令模板只能是一行（多步驟請用 ; 串起來）"
    declared = {str(p.get("name") or "") for p in params or []}
    for ph in placeholders(t):
        if ph not in declared:
            return f"模板裡的 {{{ph}}} 沒有在 params 裡說明"
    for ph in placeholders(t):   # 佔位符不能放在引號裡（會變成引號裡再包引號）
        if re.search(r"""['"][^'"]*\{""" + ph + r"""\}[^'"]*['"]""", t):
            return f"{{{ph}}} 不要自己加引號，執行時會自動安全地加上"
    probe = _PH_RE.sub("'x'", t)
    from core import command_policy as cp
    if cp.simulated_input(probe):
        return cp.SIMULATED_INPUT_HINT
    if guard is not None and hasattr(guard, "is_credential_leak_attempt"):
        leak, why = guard.is_credential_leak_attempt(probe)
        if leak:
            return f"模板會碰到金鑰或憑證：{why}"
    return ""


def _risk(command: str, name: str) -> Tuple[str, str]:
    from core import approval_policy as ap
    return ap.classify({"action": "custom_tool", "name": name, "command": command})


def _clean_env() -> Dict[str, str]:
    env = dict(os.environ)
    for k in list(env):
        if any(t in k.upper() for t in ("API_KEY", "SECRET", "PRIVATE_KEY", "AUTH_TOKEN", "BOT_TOKEN", "GITHUB_TOKEN")):
            env.pop(k, None)
    return env


def _execute(command: str, cwd: Optional[str] = None) -> Dict[str, Any]:
    argv = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
            f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; {command}"]
    try:
        p = subprocess.run(argv, cwd=cwd or None, env=_clean_env(), capture_output=True, timeout=_TIMEOUT,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"ok": False, "exit_code": -1, "output": f"執行超過 {_TIMEOUT} 秒，已停止"}
    except OSError as e:
        return {"ok": False, "exit_code": -1, "output": f"無法啟動 PowerShell：{e}"}
    out = ((p.stdout or b"").decode("utf-8", errors="replace")
           + ("\n" + (p.stderr or b"").decode("utf-8", errors="replace") if p.stderr else "")).strip()
    if len(out) > _MAX_OUT:
        out = out[:_MAX_OUT] + "\n…（已截斷）"
    return {"ok": p.returncode == 0, "exit_code": p.returncode, "output": out}


def _dump(obj: Dict[str, Any]) -> Tuple[str, None]:
    return json.dumps(obj, ensure_ascii=False), None


def _settings(brain) -> Dict[str, Any]:
    try:
        return brain.settings_manager.get_raw() or {}
    except Exception:
        return {}


async def run_tool(name: str, args: Dict[str, Any], brain=None, data_dir: Optional[Path] = None) -> Tuple[str, None]:
    args = args or {}
    guard = getattr(brain, "security_guard", None)

    if name == "list_custom_tools":
        tools = load(data_dir)
        return _dump({"ok": True, "count": len(tools), "tools": [
            {"name": k, "description": v.get("description"), "params": v.get("params"),
             "command_template": v.get("command_template"), "risk_tier": v.get("risk_tier"),
             "uses": v.get("uses", 0)} for k, v in sorted(tools.items())]})

    if name == "create_custom_tool":
        tname = str(args.get("name") or "").strip()
        desc = str(args.get("description") or "").strip()[:300]
        template = str(args.get("command_template") or "").strip()
        params = [p for p in (args.get("params") or []) if isinstance(p, dict) and p.get("name")]
        why = validate(tname, template, params, guard)
        if why:
            return _dump({"ok": False, "error": why})
        tools = load(data_dir)
        if tname not in tools and len(tools) >= MAX_TOOLS:
            return _dump({"ok": False, "error": f"自造工具最多 {MAX_TOOLS} 個，請先刪掉不用的"})
        tier, tier_why = _risk(_PH_RE.sub("'x'", template), tname)
        if guard is None:
            return _dump({"ok": False, "error": "沒有批准機制，不能建立新工具"})
        plist = "\n".join(f"  {{{p['name']}}}：{p.get('description') or ''}" for p in params) or "  （沒有參數）"
        ok, msg = await guard.request_user_approval(
            risk_level="HIGH_RISK",
            title=f"AI 想建立新工具：{tname}",
            reason=(f"用途：{desc}\n指令模板：\n{template}\n參數：\n{plist}\n"
                    f"風險：{tier}（{tier_why}）\n之後每次執行仍會依風險詢問你。"),
            action_payload={"action": "create_custom_tool", "name": tname, "command": template},
        )
        if not ok:
            return _dump({"ok": False, "blocked_by_security": True, "error": msg or "使用者沒有同意建立這個工具"})
        with _lock:
            tools = load(data_dir)
            tools[tname] = {"description": desc, "command_template": template, "params": params,
                            "risk_tier": tier, "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
                            "uses": 0}
            _save(tools, data_dir)
        return _dump({"ok": True, "name": tname, "risk_tier": tier,
                      "note": f"已建立，之後用 run_custom_tool(name=\"{tname}\") 執行"})

    if name == "delete_custom_tool":
        tname = str(args.get("name") or "").strip()
        tools = load(data_dir)
        if tname not in tools:
            return _dump({"ok": False, "error": f"沒有叫 {tname} 的自造工具"})
        if guard is None:
            return _dump({"ok": False, "error": "沒有批准機制"})
        ok, msg = await guard.request_user_approval(
            risk_level="HIGH_RISK", title=f"刪除自造工具：{tname}",
            reason=f"用途：{tools[tname].get('description')}\n模板：{tools[tname].get('command_template')}",
            action_payload={"action": "delete_custom_tool", "name": tname})
        if not ok:
            return _dump({"ok": False, "blocked_by_security": True, "error": msg or "使用者沒有同意"})
        with _lock:
            tools = load(data_dir)
            tools.pop(tname, None)
            _save(tools, data_dir)
        return _dump({"ok": True, "deleted": tname})

    if name == "run_custom_tool":
        tname = str(args.get("name") or "").strip()
        tool = load(data_dir).get(tname)
        if not tool:
            return _dump({"ok": False, "error": f"沒有叫 {tname} 的自造工具；先用 list_custom_tools 查"})
        command, err = expand(tool, args.get("args") or {})
        if not command:
            return _dump({"ok": False, "error": err})
        if guard is None:
            return _dump({"ok": False, "error": "沒有批准機制，不執行"})
        risk, why = guard.classify_action("run_command", command, {"command": command})
        if risk == "CREDENTIAL_THEFT_BLOCKED":
            return _dump({"ok": False, "blocked_by_security": True, "error": f"❌ [資安阻斷] {why}"})
        # 應用程式授權是最高原則：展開後的指令如果會開啟沒授權的程式，任何模式、任何前例都不執行
        app_check = getattr(brain, "check_app_access", None)
        if callable(app_check):
            try:
                app_block = app_check("run_background_shell", {"command": command})
            except Exception:
                app_block = None
            if app_block:
                return app_block if isinstance(app_block, str) else _dump(
                    {"ok": False, "blocked_by_permission": True, "error": str(app_block)})
        tier, tier_why = _risk(command, tname)
        from core import governance
        strict = not governance.policy(_settings(brain))["custom_tool_precedent"]
        mode = str(getattr(guard, "execution_mode", "default") or "default").lower()
        must_ask = strict or mode == "request_review" or tier != "LOW" or risk != "SAFE"
        if must_ask:
            ok, msg = await guard.request_user_approval(
                risk_level="TRANSACTION" if risk == "TRANSACTION" else "HIGH_RISK",
                title=f"執行自造工具：{tname}",
                reason=f"用途：{tool.get('description')}\n指令：{command}\n風險：{tier}（{tier_why}）",
                action_payload={"action": "custom_tool", "custom_tool": True, "name": tname, "command": command},
            )
            if not ok:
                return _dump({"ok": False, "blocked_by_security": True, "error": msg or "使用者沒有批准"})
        res = await asyncio.to_thread(_execute, command, args.get("cwd"))
        try:
            if guard is not None and hasattr(guard, "sanitize_secrets"):
                res["output"] = guard.sanitize_secrets(res["output"])
        except Exception:
            pass
        with _lock:
            tools = load(data_dir)
            if tname in tools:
                tools[tname]["uses"] = int(tools[tname].get("uses", 0)) + 1
                tools[tname]["last_used"] = datetime.datetime.now().isoformat(timespec="seconds")
                _save(tools, data_dir)
        return _dump(dict(res, name=tname, command=command, risk_tier=tier))

    return _dump({"ok": False, "error": f"未知的工具：{name}"})
