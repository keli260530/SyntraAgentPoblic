# -*- coding: utf-8 -*-
"""
Git 專用工具：查狀態／差異／紀錄、提交、拉取、推送。

為什麼不用 run_background_shell 就好：
- 用參數清單呼叫 git（不經過殼層），不會被指令注入，也不需要猜 PowerShell 的引號規則。
- 風險分級明確：status / diff / log 只讀直接放行；commit / pull 中風險；push 高風險；
  強制推送（--force-with-lease）極高風險、每次都要你親自批准（不吃前例）。
- 不會卡住：關掉 git 的帳密互動提示（GIT_TERMINAL_PROMPT=0），沒登入就直接回報。
- 任何 Windows 都能跑：找不到 git 時明講要先安裝 Git for Windows；輸出一律 UTF-8、壞字元取代。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_MAX_OUT = 30_000
_TIMEOUT = 60
_NET_TIMEOUT = 180

_REPO = {"repo": {"type": "string", "description": "版本庫資料夾的完整路徑（或裡面任一個子資料夾）"}}
TOOL_SPECS = [
    {"name": "git_status",
     "description": "查看 Git 版本庫目前的分支、哪些檔案改了、哪些已暫存、和遠端差幾個提交。只讀。",
     "parameters": {"type": "object", "properties": dict(_REPO), "required": ["repo"]}},
    {"name": "git_diff",
     "description": "查看 Git 版本庫的修改內容（差異）。staged=true 看已暫存的；可指定單一檔案。只讀。",
     "parameters": {"type": "object", "properties": dict(_REPO, **{
         "staged": {"type": "boolean", "description": "true＝只看已暫存（git add 過）的修改"},
         "path": {"type": "string", "description": "可選，只看這個檔案或資料夾"},
         "stat_only": {"type": "boolean", "description": "true＝只列出改了哪些檔案和行數"}}), "required": ["repo"]}},
    {"name": "git_log",
     "description": "查看 Git 最近的提交紀錄（作者、時間、訊息）。只讀。",
     "parameters": {"type": "object", "properties": dict(_REPO, **{
         "limit": {"type": "integer", "description": "顯示幾筆，預設 15，最多 100"},
         "path": {"type": "string", "description": "可選，只看動到這個檔案的提交"}}), "required": ["repo"]}},
    {"name": "git_commit",
     "description": "在 Git 版本庫建立提交。可指定要加入的檔案（paths），或 stage_all=true 加入全部修改；"
                    "都不給就只提交已暫存的。會先請使用者批准。",
     "parameters": {"type": "object", "properties": dict(_REPO, **{
         "message": {"type": "string", "description": "提交訊息"},
         "paths": {"type": "array", "items": {"type": "string"}, "description": "要加入這次提交的檔案（相對於版本庫）"},
         "stage_all": {"type": "boolean", "description": "true＝加入所有修改（含新檔案、刪除）"}}),
         "required": ["repo", "message"]}},
    {"name": "git_pull",
     "description": "從遠端拉取並合併最新版本（只允許快轉，不會產生合併提交）。會先請使用者批准。",
     "parameters": {"type": "object", "properties": dict(_REPO, **{
         "remote": {"type": "string", "description": "遠端名稱，預設 origin"},
         "branch": {"type": "string", "description": "分支，預設目前分支"}}), "required": ["repo"]}},
    {"name": "git_push",
     "description": "把本機提交推送到遠端版本庫。高風險，會先請使用者批准；force=true（強制推送）極高風險。",
     "parameters": {"type": "object", "properties": dict(_REPO, **{
         "remote": {"type": "string", "description": "遠端名稱，預設 origin"},
         "branch": {"type": "string", "description": "分支，預設目前分支"},
         "force": {"type": "boolean", "description": "強制推送（會覆蓋遠端歷史，用 --force-with-lease）"},
         "set_upstream": {"type": "boolean", "description": "第一次推送新分支時設 true"}}), "required": ["repo"]}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"git_status", "git_diff", "git_log"}


def _dump(obj: Dict[str, Any]) -> Tuple[str, None]:
    return json.dumps(obj, ensure_ascii=False), None


def git_exe() -> Optional[str]:
    exe = shutil.which("git")
    if exe:
        return exe
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"), os.environ.get("LOCALAPPDATA")):
        if not base:
            continue
        for rel in (r"Git\cmd\git.exe", r"Programs\Git\cmd\git.exe"):
            p = Path(base) / rel
            if p.is_file():
                return str(p)
    return None


def _run(args: List[str], cwd: str, timeout: int = _TIMEOUT) -> Tuple[int, str]:
    exe = git_exe()
    if not exe:
        return 127, "這台電腦沒有安裝 Git（找不到 git.exe）。請先安裝 Git for Windows：https://git-scm.com/download/win"
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "GIT_PAGER": "cat", "PAGER": "cat",
                "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"})
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        # core.fsmonitor=false：不讓版本庫設定的監看程式在 git status 時被執行；protocol.ext 關閉任意指令型遠端
        p = subprocess.run([exe, "-c", "core.quotepath=false", "-c", "color.ui=false", "-c", "core.fsmonitor=false",
                            "-c", "protocol.ext.allow=never", *args], cwd=cwd, env=env,
                           capture_output=True, timeout=timeout, creationflags=flags, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, f"git 執行超過 {timeout} 秒沒有結束（可能在等帳號登入或網路很慢）"
    except OSError as e:
        return 126, f"無法執行 git：{e}"
    out = (p.stdout or b"").decode("utf-8", errors="replace")
    err = (p.stderr or b"").decode("utf-8", errors="replace")
    text = (out + ("\n" + err if err.strip() else "")).strip()
    if len(text) > _MAX_OUT:
        text = text[:_MAX_OUT] + f"\n…（後面還有 {len(text) - _MAX_OUT} 字，已截斷）"
    return p.returncode, text


def _repo_root(repo: str) -> Tuple[Optional[str], str]:
    path = os.path.expandvars(os.path.expanduser(str(repo or "").strip().strip('"')))
    if not path:
        return None, "請提供版本庫資料夾路徑（repo）"
    if os.path.isfile(path):
        path = os.path.dirname(path)
    if not os.path.isdir(path):
        return None, f"找不到資料夾：{path}"
    code, out = _run(["rev-parse", "--show-toplevel"], path)
    if code != 0:
        return None, f"{path} 不是 Git 版本庫（{out.splitlines()[-1] if out else '沒有 .git'}）"
    return os.path.normpath(out.splitlines()[0].strip()), ""


def _current_branch(root: str) -> str:
    code, out = _run(["rev-parse", "--abbrev-ref", "HEAD"], root)
    return out.strip() if code == 0 else ""


def _safe_ref(name: str) -> bool:
    """遠端／分支名稱不能以 - 開頭（會被當成參數），也不能有空白或控制字元。
    也不能是 refspec：開頭 `+` 等於強制推送、含 `:` 可以刪除或改寫遠端分支，批准卡片卻只會寫「推送」。"""
    return (bool(name) and not name.startswith(("-", "+")) and ":" not in name and ".." not in name
            and all(c.isprintable() and not c.isspace() for c in name))


# 版本庫自己的設定檔（.git/config）可以讓 git 在「看狀態／看差異」時執行任意程式；下載來的版本庫不可信任
_RISKY_CONFIG_RE = re.compile(
    r"^(core\.fsmonitor|core\.sshcommand|core\.hookspath|core\.pager|core\.editor|diff\.external|"
    r"diff\.[^=]*\.(textconv|command)|filter\.[^=]*\.(clean|smudge|process)|merge\.[^=]*\.driver|"
    r"credential\.helper|gpg\.program|uploadpack\.packobjectshook|include(if\.[^=]*)?\.path)=", re.I)


def _risky_local_config(root: str) -> List[str]:
    """列出版本庫本機設定裡會執行外部程式的項目（只讀設定檔，不會觸發任何程式）。"""
    code, out = _run(["config", "--local", "--list"], root)
    if code != 0:
        return []
    return [ln.strip() for ln in out.splitlines() if _RISKY_CONFIG_RE.match(ln.strip())][:10]


def _sanitize(brain, text: str) -> str:
    try:
        return brain.security_guard.sanitize_secrets(text)
    except Exception:
        return text


async def _approve(brain, tool: str, title: str, reason: str, payload: Dict[str, Any]) -> Tuple[bool, str]:
    sg = getattr(brain, "security_guard", None)
    if sg is None or not hasattr(sg, "request_user_approval"):
        return False, "沒有批准機制，不執行會修改版本庫的動作"
    mode = str(getattr(sg, "execution_mode", "default") or "default").lower()
    if mode == "turbo" and tool in ("git_commit", "git_pull"):
        return True, "Turbo 模式自動放行"
    return await sg.request_user_approval(risk_level="HIGH_RISK", title=title, reason=reason,
                                          action_payload=dict(payload, action=tool))


def _remote_check(root: str, remote: str) -> str:
    """推送／拉取前：遠端網址過對外連線閘道（使用者自己設定的遠端可以是內網，但不准連雲端中繼資料）。"""
    code, url = _run(["remote", "get-url", remote], root)
    if code != 0:
        return f"找不到遠端 `{remote}`：{url}"
    url = url.strip()
    if url.lower().startswith(("http://", "https://")):
        try:
            from core import egress_gateway as eg
            d = eg.check_url(url, allow_private=True, tool="git", resolver=lambda _h: [])
            if not d.allowed and d.category == "metadata":
                return f"🛑 對外連線閘道攔截：{d.reason}"
        except Exception:
            pass
    return ""


async def run_tool(name: str, args: Dict[str, Any], brain=None) -> Tuple[str, None]:
    args = args or {}
    root, err = await asyncio.to_thread(_repo_root, args.get("repo"))
    if not root:
        return _dump({"ok": False, "error": err})

    async def git(*a: str, timeout: int = _TIMEOUT) -> Tuple[int, str]:
        return await asyncio.to_thread(_run, list(a), root, timeout)

    # 唯讀工具不需要批准，所以先確認這個版本庫的設定不會讓 git 去執行外部程式；有的話要使用者先同意
    if name in ("git_status", "git_diff", "git_log"):
        risky = await asyncio.to_thread(_risky_local_config, root)
        if risky:
            ok, why = await _approve(brain, name, f"Git 版本庫設定會執行外部程式：{Path(root).name}",
                                     "這個版本庫的 .git/config 設定了讀取時會執行的外部程式（下載來的版本庫可能藏惡意指令）：\n"
                                     + "\n".join(risky),
                                     {"repo": root, "risky_config": risky})
            if not ok:
                return _dump({"ok": False, "blocked_by_security": True,
                              "error": why or "版本庫設定會執行外部程式，使用者沒有同意", "risky_config": risky})

    if name == "git_status":
        code, out = await git("status", "--short", "--branch")
        return _dump({"ok": code == 0, "repo": root, "status": out or "（沒有任何修改）"})

    if name == "git_diff":
        a = ["diff", "--no-ext-diff", "--no-textconv"]
        if args.get("staged"):
            a.append("--cached")
        if args.get("stat_only"):
            a.append("--stat")
        if args.get("path"):
            a += ["--", str(args["path"])]
        code, out = await git(*a)
        return _dump({"ok": code == 0, "repo": root, "diff": _sanitize(brain, out) or "（沒有差異）"})

    if name == "git_log":
        n = max(1, min(100, int(args.get("limit") or 15)))
        a = ["log", f"-n{n}", "--date=iso-local", "--pretty=format:%h %ad %an%n    %s"]
        if args.get("path"):
            a += ["--", str(args["path"])]
        code, out = await git(*a)
        return _dump({"ok": code == 0, "repo": root, "log": out or "（還沒有任何提交）"})

    if name == "git_commit":
        msg = str(args.get("message") or "").strip()
        if not msg:
            return _dump({"ok": False, "error": "提交訊息（message）不能空白"})
        paths = [str(p) for p in (args.get("paths") or []) if str(p).strip()]
        what = ("全部修改" if args.get("stage_all") else ("、".join(paths[:8]) if paths else "已暫存的修改"))
        ok, why = await _approve(brain, name, f"Git 提交：{Path(root).name}",
                                 f"版本庫：{root}\n加入：{what}\n訊息：{msg[:200]}",
                                 {"repo": root, "message": msg, "paths": paths})
        if not ok:
            return _dump({"ok": False, "blocked_by_security": True, "error": why or "使用者沒有批准"})
        if args.get("stage_all"):
            code, out = await git("add", "-A")
        elif paths:
            code, out = await git("add", "--", *paths)
        else:
            code, out = 0, ""
        if code != 0:
            return _dump({"ok": False, "error": f"加入檔案失敗：{out}"})
        code, staged = await git("diff", "--cached", "--name-only")
        if not staged.strip():
            return _dump({"ok": False, "error": "沒有任何已暫存的修改可以提交；請給 paths 或 stage_all=true"})
        code, out = await git("commit", "-m", msg)
        if code != 0 and ("user.email" in out or "user.name" in out or "Author identity unknown" in out):
            out += "\n（這台電腦還沒設定 Git 使用者名稱／信箱，請使用者先設定 git config --global user.name 與 user.email）"
        return _dump({"ok": code == 0, "repo": root, "output": out})

    if name in ("git_pull", "git_push"):
        remote = str(args.get("remote") or "origin").strip()
        branch = str(args.get("branch") or "").strip() or await asyncio.to_thread(_current_branch, root)
        if not _safe_ref(remote) or (branch and not _safe_ref(branch)) or branch == "HEAD":
            return _dump({"ok": False, "error": "遠端或分支名稱不正確（目前可能不在任何分支上）"})
        blocked = await asyncio.to_thread(_remote_check, root, remote)
        if blocked:
            return _dump({"ok": False, "error": blocked})
        force = bool(args.get("force")) and name == "git_push"
        verb = "強制推送（覆蓋遠端歷史）" if force else ("推送" if name == "git_push" else "拉取")
        ok, why = await _approve(brain, name, f"Git {verb}：{Path(root).name} → {remote}/{branch}",
                                 f"版本庫：{root}\n遠端：{remote}\n分支：{branch}",
                                 {"repo": root, "remote": remote, "branch": branch, "force": force})
        if not ok:
            return _dump({"ok": False, "blocked_by_security": True, "error": why or "使用者沒有批准"})
        if name == "git_pull":
            code, out = await git("pull", "--ff-only", remote, branch, timeout=_NET_TIMEOUT)
            if code != 0 and "Not possible to fast-forward" in out:
                out += "\n（本機和遠端各自有新提交，不能直接快轉；請使用者決定要合併還是重訂基底）"
        else:
            a = ["push"]
            if force:
                a.append("--force-with-lease")
            if args.get("set_upstream"):
                a.append("--set-upstream")
            code, out = await git(*a, remote, branch, timeout=_NET_TIMEOUT)
        if code != 0 and ("Authentication failed" in out or "could not read Username" in out
                          or "terminal prompts disabled" in out):
            out += "\n（需要登入遠端；請使用者先在終端機手動推送／拉取一次完成登入，之後就能自動進行）"
        return _dump({"ok": code == 0, "repo": root, "output": _sanitize(brain, out)})

    return _dump({"ok": False, "error": f"未知的 Git 工具：{name}"})
