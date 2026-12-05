# -*- coding: utf-8 -*-
"""
AI 對 AI：把提示詞交給另一個 AI 工具，等它「真的回答完」，再把回答讀回來。

為什麼不能只看視窗結構樹（UIA）：Antigravity、Claude、Cursor 都是 Electron 程式，UIA 幾乎是空的。
所以這裡用「畫面」判斷：
  1. 送出前先截一張圖＋OCR，當作「原本就在畫面上的字」。
  2. 送出後每隔幾秒截圖；畫面開始變化＝對方開始回答，變化停止並維持 stable_seconds 秒＝回答完。
  3. 回答完後 OCR，扣掉送出前就有的行、扣掉自己送出的提示詞，剩下的就是對方的回答。
如果有 claude / codex 命令列版本且給了專案資料夾，改用命令列（直接拿到完整文字輸出，最可靠）。

本模組只負責機制；權限（應用程式允許清單）、金鑰外洩攔截與內容消毒由 agent_brain 負責。
"""
from __future__ import annotations

import asyncio
import shutil
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

# 畫面縮圖的平均像素差超過這個值才算「有變化」（游標閃爍、轉圈小動畫不會超過）
CHANGE_THRESHOLD = 1.2
DEFAULT_MAX_WAIT = 300.0
DEFAULT_STABLE_SECONDS = 8.0
DEFAULT_START_TIMEOUT = 45.0
REPLY_LIMIT = 12000

# 命令列版本：工具代號 → (執行檔, 唯讀參數組合, 允許改檔參數組合)
CLI_TOOLS: Dict[str, Dict[str, Any]] = {
    "claude_code": {"exe": "claude", "read": ["-p"], "edit": ["-p", "--permission-mode", "acceptEdits"]},
    "codex": {"exe": "codex", "read": ["exec"], "edit": ["exec", "--full-auto"]},
}


# ---------------------------------------------------------------------------
# 畫面比較
# ---------------------------------------------------------------------------
def signature(img) -> Optional[List[int]]:
    """把截圖縮成 96x54 灰階，當作比較用的指紋。"""
    if img is None:
        return None
    try:
        thumb = img.convert("L").resize((96, 54))
        return list(thumb.tobytes())
    except Exception:
        return None


def diff(a: Optional[Sequence[int]], b: Optional[Sequence[int]]) -> float:
    if not a or not b or len(a) != len(b):
        return 255.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def _norm(line: str) -> str:
    return "".join(line.split()).lower()


def new_text(before: str, after: str, sent_prompt: str = "") -> str:
    """after 裡面「送出前沒有」而且「不是自己送出的提示詞」的行。"""
    old = {_norm(l) for l in (before or "").splitlines() if _norm(l)}
    prompt_norm = _norm(sent_prompt or "")
    prompt_lines = {_norm(l) for l in (sent_prompt or "").splitlines() if _norm(l)}
    out: List[str] = []
    for line in (after or "").splitlines():
        n = _norm(line)
        if not n or n in old or n in prompt_lines:
            continue
        # OCR 可能把提示詞切成不同行：整行都是提示詞的一部分就略過
        if len(n) >= 6 and prompt_norm and n in prompt_norm:
            continue
        out.append(line.rstrip())
    return "\n".join(out).strip()


def lazy_flags(reply: str) -> List[str]:
    """回答裡看起來「還沒做完／偷懶／出錯」的跡象，給呼叫端判斷要不要再追問。"""
    r = (reply or "").lower()
    checks = [
        ("todo", "回答裡有 TODO，可能沒做完"),
        ("placeholder", "提到 placeholder（佔位內容）"),
        ("not implemented", "提到 not implemented"),
        ("notimplementederror", "有 NotImplementedError"),
        ("traceback", "畫面上有 Traceback（程式出錯）"),
        ("error:", "畫面上有 error:"),
        ("failed", "畫面上有 failed"),
        ("待實作", "提到「待實作」"),
        ("尚未實作", "提到「尚未實作」"),
        ("略過", "提到「略過」"),
        ("無法", "對方說「無法」做某件事"),
        ("sorry", "對方在道歉，可能沒完成"),
        ("抱歉", "對方在道歉，可能沒完成"),
        ("rate limit", "對方遇到額度限制"),
        ("usage limit", "對方遇到用量上限"),
        ("額度", "對方提到額度"),
    ]
    return [msg for key, msg in checks if key in r]


# ---------------------------------------------------------------------------
# 命令列模式
# ---------------------------------------------------------------------------
def cli_available(tool_hint: str, which: Callable[[str], Optional[str]] = shutil.which) -> Optional[str]:
    spec = CLI_TOOLS.get((tool_hint or "").strip().lower())
    if not spec:
        return None
    return which(spec["exe"])


def ask_via_cli(tool_hint: str, prompt_text: str, workspace_dir: str, allow_edits: bool = False,
                timeout: float = DEFAULT_MAX_WAIT, runner=subprocess.run,
                which: Callable[[str], Optional[str]] = shutil.which) -> Dict[str, Any]:
    exe = cli_available(tool_hint, which)
    if not exe:
        return {"ok": False, "error": f"找不到 {tool_hint} 的命令列版本"}
    spec = CLI_TOOLS[tool_hint.strip().lower()]
    args = [exe, *(spec["edit"] if allow_edits else spec["read"]), prompt_text]
    t0 = time.monotonic()
    try:
        cp = runner(args, cwd=workspace_dir or None, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return {"ok": False, "mode": "cli", "finished": False, "error": f"{tool_hint} 超過 {int(timeout)} 秒沒有回答完"}
    except Exception as e:
        return {"ok": False, "mode": "cli", "error": f"執行 {tool_hint} 命令列失敗：{e}"}
    reply = (cp.stdout or "").strip()
    err = (cp.stderr or "").strip()
    res: Dict[str, Any] = {
        "ok": cp.returncode == 0 and bool(reply),
        "mode": "cli",
        "finished": True,
        "allow_edits": allow_edits,
        "seconds": round(time.monotonic() - t0, 1),
        "reply_text": reply[:REPLY_LIMIT],
    }
    if len(reply) > REPLY_LIMIT:
        res["reply_truncated"] = True
    if cp.returncode != 0:
        res["error"] = f"{tool_hint} 結束碼 {cp.returncode}：{err[:600]}"
    res["warnings"] = lazy_flags(reply + "\n" + err)
    return res


# ---------------------------------------------------------------------------
# 視窗模式
# ---------------------------------------------------------------------------
async def ask_via_window(
    desk,
    tool_hint: str,
    prompt_text: str,
    *,
    press_enter: bool = True,
    max_wait: float = DEFAULT_MAX_WAIT,
    stable_seconds: float = DEFAULT_STABLE_SECONDS,
    start_timeout: float = DEFAULT_START_TIMEOUT,
    poll: float = 2.0,
    stop_check: Callable[[], bool] = lambda: False,
    ocr: Optional[Callable[[Any], str]] = None,
    sleep=asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    target = desk.find_ai_coding_tool_window(tool_hint)
    if not target:
        return {"ok": False, "error": f"找不到「{tool_hint}」的已開啟視窗，請先開啟該 AI 工具（或其對話面板）。"}
    hwnd = int(target["hwnd"])
    if ocr is None:
        from core.computer_use import _ocr_pil as ocr  # Windows 內建 OCR

    def grab():
        try:
            img, _meta = desk.capture_window_background(hwnd, draw_grid=False, allow_gdi_fallback=True)
            return img
        except Exception:
            return None

    def read(img) -> str:
        if img is None:
            return ""
        try:
            return ocr(img) or ""
        except Exception:
            return ""

    before_img = await asyncio.to_thread(grab)
    before_text = await asyncio.to_thread(read, before_img)
    before_sig = signature(before_img)

    send_res = await desk.send_feedback_to_ide_window(hwnd=hwnd, feedback_text=prompt_text, press_enter=press_enter)
    base: Dict[str, Any] = {
        "mode": "window",
        "matched_window": {"hwnd": hwnd, "title": target.get("title"), "process_name": target.get("process_name")},
        "send_result": send_res,
    }
    if not send_res.get("ok"):
        return {**base, "ok": False, "error": send_res.get("message") or send_res.get("error") or "送出失敗"}

    t0 = clock()
    last_sig = before_sig
    last_change = t0
    started = False
    reason = "timeout"
    last_img = before_img
    while True:
        if stop_check():
            reason = "stopped"
            break
        await sleep(poll)
        img = await asyncio.to_thread(grab)
        now = clock()
        sig = signature(img)
        if img is not None:
            last_img = img
        if sig is not None and diff(sig, last_sig) > CHANGE_THRESHOLD:
            started = started or diff(sig, before_sig) > CHANGE_THRESHOLD
            last_sig = sig
            last_change = now
        elif started and now - last_change >= stable_seconds:
            reason = "stable"
            break
        if not started and now - t0 >= start_timeout:
            reason = "no_change"
            break
        if now - t0 >= max_wait:
            reason = "timeout"
            break

    after_text = await asyncio.to_thread(read, last_img)
    reply = new_text(before_text, after_text, prompt_text)
    res: Dict[str, Any] = {
        **base,
        "ok": reason == "stable" and bool(reply),
        "finished": reason == "stable",
        "stopped_because": reason,
        "seconds": round(clock() - t0, 1),
        "reply_text": reply[:REPLY_LIMIT],
    }
    if len(reply) > REPLY_LIMIT:
        res["reply_truncated"] = True
    if reason == "no_change":
        res["error"] = (f"送出後 {int(start_timeout)} 秒畫面都沒有變化：可能沒送進對話框、對方沒有在回答，"
                        "或對話面板沒開。請確認後再試。")
    elif reason == "timeout":
        res["error"] = f"等了 {int(max_wait)} 秒對方還在變化（可能還沒回答完）；reply_text 是目前畫面上讀到的部分。"
    elif reason == "stopped":
        res["error"] = "使用者按了緊急停止。"
    elif not reply:
        res["error"] = "畫面有變化，但讀不到新增的文字（可能回答在畫面外，需捲動，或文字太小 OCR 讀不到）。"
    res["warnings"] = lazy_flags(reply)
    return res


async def ask_peer(desk, tool_hint: str, prompt_text: str, *, workspace_dir: str = "", allow_edits: bool = False,
                   prefer: str = "auto", **window_kw) -> Dict[str, Any]:
    """prefer: auto（有命令列＋專案資料夾就用命令列，否則視窗）| cli | window"""
    use_cli = prefer == "cli" or (prefer == "auto" and workspace_dir and cli_available(tool_hint))
    if use_cli:
        return await asyncio.to_thread(ask_via_cli, tool_hint, prompt_text, workspace_dir, allow_edits,
                                       float(window_kw.get("max_wait", DEFAULT_MAX_WAIT)))
    return await ask_via_window(desk, tool_hint, prompt_text, **window_kw)
