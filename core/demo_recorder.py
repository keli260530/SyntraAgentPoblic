# -*- coding: utf-8 -*-
"""
「看我做一次」示範錄製器（Watch-Me-Do）：使用者親自操作一次，Syntra 記下每一步的 UI 指紋，
存成帶參數的確定性劇本；之後重播不需要 LLM、不需要截圖。

錄製什麼（只在使用者按下「開始錄製」到「停止」之間，畫面上會一直顯示錄製中）：
- 滑鼠左鍵點擊：點到的 UI 元件指紋（程式、視窗標題、控制項類型、名稱、AutomationId、祖先路徑）
  ＋點擊位置在視窗中的相對比例（找不到元件時的備援）。
- 文字輸入：不記錄按鍵！而是在焦點離開輸入框時讀那個欄位「最後的值」——密碼欄位一律略過。
  每個輸入值自動變成劇本參數（以欄位名稱命名），重播時可以換成別的值。
- 只額外記 Enter／Tab／Esc 三個按鍵（常用來送出／換欄位／關閉）。
- Syntra 自己的視窗不記錄。

重播：依指紋在目標程式的視窗裡找元件（AutomationId → 名稱＋類型 → 相對座標），
點擊優先用 InvokePattern，輸入優先用 ValuePattern，找不到就停下來回報第幾步失敗，不亂點。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

VK_LBUTTON, VK_RETURN, VK_TAB, VK_ESCAPE = 0x01, 0x0D, 0x09, 0x1B
_KEYS = {VK_RETURN: "{Enter}", VK_TAB: "{Tab}", VK_ESCAPE: "{Esc}"}
_TEXT_TYPES = {"EditControl", "DocumentControl", "ComboBoxControl"}


def _data_dir() -> Path:
    from core import runtime_paths as _rp
    return Path(_rp.writable_data_dir("demo_playbooks"))


def _slug(name: str) -> str:
    s = re.sub(r"[\\/:*?\"<>|\s]+", "_", (name or "").strip())[:60]
    return s or time.strftime("demo_%Y%m%d_%H%M%S")


def _param_name(label: str, used: Dict[str, int]) -> str:
    base = re.sub(r"[^\w㐀-鿿]+", "_", (label or "").strip()).strip("_")[:30] or "text"
    n = used.get(base, 0)
    used[base] = n + 1
    return base if n == 0 else f"{base}_{n + 1}"


# ================================================================ 指紋
def _fingerprint(ctrl) -> Dict[str, Any]:
    fp: Dict[str, Any] = {
        "type": getattr(ctrl, "ControlTypeName", ""),
        "name": (getattr(ctrl, "Name", "") or "")[:120],
        "automation_id": (getattr(ctrl, "AutomationId", "") or "")[:120],
        "class": (getattr(ctrl, "ClassName", "") or "")[:80],
    }
    path: List[str] = []
    try:
        p = ctrl.GetParentControl()
        depth = 0
        while p is not None and depth < 6:
            nm = (p.Name or "").strip()
            if nm:
                path.append(f"{p.ControlTypeName}:{nm[:40]}")
            p = p.GetParentControl()
            depth += 1
    except Exception:
        pass
    fp["ancestors"] = path
    return fp


def _top_window_info(hwnd: int) -> Dict[str, Any]:
    import psutil
    import win32gui
    import win32process
    top = win32gui.GetAncestor(hwnd, 2) or hwnd   # GA_ROOT
    _, pid = win32process.GetWindowThreadProcessId(top)
    try:
        exe = psutil.Process(pid).name()
    except Exception:
        exe = ""
    rect = win32gui.GetWindowRect(top)
    return {"hwnd": int(top), "pid": int(pid), "process": exe, "title": win32gui.GetWindowText(top) or "", "rect": rect}


# ================================================================ 錄製
class DemoRecorder:
    def __init__(self):
        self.recording = False
        self.name = ""
        self.steps: List[Dict[str, Any]] = []
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.on_step: Optional[Callable[[Dict[str, Any]], None]] = None
        self.started_at = 0.0

    def start(self, name: str = "") -> bool:
        if self.recording:
            return False
        self.name = name or time.strftime("示範_%m%d_%H%M")
        self.steps = []
        self.recording = True
        self.started_at = time.time()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="syntra-demo-recorder")
        self._thread.start()
        return True

    def stop(self) -> List[Dict[str, Any]]:
        self.recording = False
        if self._thread:
            self._thread.join(3)
        return list(self.steps)

    def _add(self, step: Dict[str, Any]) -> None:
        step["t"] = round(time.time() - self.started_at, 2)
        with self._lock:
            self.steps.append(step)
        if self.on_step:
            try:
                self.on_step(step)
            except Exception:
                pass

    def _loop(self) -> None:
        import ctypes
        import uiautomation as auto
        import win32gui
        user32 = ctypes.windll.user32
        my_pid = os.getpid()
        prev_down = {vk: False for vk in (VK_LBUTTON, *_KEYS)}
        focused_edit = None      # (control, fingerprint, window info, 初始值)
        last_focus_check = 0.0
        with auto.UIAutomationInitializerInThread():
            while self.recording:
                try:
                    # --- 點擊
                    down = bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)
                    if down and not prev_down[VK_LBUTTON]:
                        pt = win32gui.GetCursorPos()
                        hwnd = win32gui.WindowFromPoint(pt)
                        info = _top_window_info(hwnd) if hwnd else {}
                        if info and info.get("pid") != my_pid:
                            ctrl = auto.ControlFromPoint(pt[0], pt[1])
                            l, t, r, b = info["rect"]
                            rel = (round((pt[0] - l) / max(1, r - l), 4), round((pt[1] - t) / max(1, b - t), 4))
                            self._add({"action": "click", "window": {k: info[k] for k in ("process", "title")},
                                       "target": _fingerprint(ctrl) if ctrl else {}, "rel": rel})
                    prev_down[VK_LBUTTON] = down
                    # --- Enter / Tab / Esc
                    for vk, label in _KEYS.items():
                        d = bool(user32.GetAsyncKeyState(vk) & 0x8000)
                        if d and not prev_down[vk]:
                            fg = win32gui.GetForegroundWindow()
                            info = _top_window_info(fg) if fg else {}
                            if info and info.get("pid") != my_pid:
                                if focused_edit is not None:
                                    self._flush_edit(focused_edit)
                                    focused_edit = None
                                self._add({"action": "key", "keys": label,
                                           "window": {k: info[k] for k in ("process", "title")}})
                        prev_down[vk] = d
                    # --- 焦點離開輸入框時讀最後的值（不記按鍵）
                    now = time.time()
                    if now - last_focus_check > 0.15:
                        last_focus_check = now
                        f = auto.GetFocusedControl()
                        same = (focused_edit is not None and f is not None
                                and auto.ControlsAreSame(f, focused_edit[0]))
                        if not same:
                            if focused_edit is not None:
                                self._flush_edit(focused_edit)
                                focused_edit = None
                            if f is not None and f.ControlTypeName in _TEXT_TYPES and f.ProcessId != my_pid:
                                if not self._is_password(f):
                                    info = _top_window_info(f.NativeWindowHandle or win32gui.GetForegroundWindow())
                                    focused_edit = (f, _fingerprint(f), info, self._value(f))
                except Exception:
                    pass
                time.sleep(0.03)
            if focused_edit is not None:
                self._flush_edit(focused_edit)

    @staticmethod
    def _is_password(ctrl) -> bool:
        try:
            return bool(ctrl.Element.CurrentIsPassword)
        except Exception:
            return True   # 判斷不了就當密碼，不記

    @staticmethod
    def _value(ctrl) -> str:
        try:
            return ctrl.GetValuePattern().Value or ""
        except Exception:
            try:
                return ctrl.GetTextPattern().DocumentRange.GetText(2000) or ""
            except Exception:
                return ""

    def _flush_edit(self, fe) -> None:
        ctrl, fp, info, initial = fe
        val = self._value(ctrl)
        if val != initial and val.strip():
            self._add({"action": "type", "window": {k: info.get(k, "") for k in ("process", "title")},
                       "target": fp, "value": val[:2000]})


# ================================================================ 編譯成劇本
def compile_playbook(name: str, steps: List[Dict[str, Any]], sanitize: Optional[Callable[[str], str]] = None) -> Dict[str, Any]:
    """原始步驟 → 劇本：連續的同欄位輸入合併、輸入值變成參數、相鄰重複點擊去掉。"""
    sanitize = sanitize or (lambda s: s)
    out: List[Dict[str, Any]] = []
    params: Dict[str, Dict[str, str]] = {}
    used: Dict[str, int] = {}
    for st in steps:
        if out and st["action"] == "click" and out[-1]["action"] == "click" and out[-1].get("target") == st.get("target") \
                and st.get("t", 0) - out[-1].get("t", 0) < 0.4:
            continue   # 雙擊的第二下
        if st["action"] == "type":
            if out and out[-1]["action"] == "type" and out[-1]["target"] == st["target"]:
                out.pop()
            label = st["target"].get("name") or st["target"].get("automation_id") or "text"
            pname = _param_name(label, used)
            params[pname] = {"label": label, "example": sanitize(st["value"])}
            st = {**st, "value": "{{" + pname + "}}"}
        out.append(st)
    apps = sorted({s["window"]["process"] for s in out if s.get("window", {}).get("process")})
    return {"name": name, "created": time.strftime("%Y-%m-%d %H:%M"), "apps": apps,
            "params": params, "steps": out, "version": 1}


def save_playbook(pb: Dict[str, Any], data_dir: Optional[Path] = None) -> Path:
    d = Path(data_dir or _data_dir())
    d.mkdir(parents=True, exist_ok=True)
    p = d / (_slug(pb["name"]) + ".json")
    p.write_text(json.dumps(pb, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


def list_playbooks(data_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    d = Path(data_dir or _data_dir())
    out = []
    for p in sorted(d.glob("*.json")) if d.exists() else []:
        try:
            pb = json.loads(p.read_text(encoding="utf-8"))
            out.append({"name": pb.get("name"), "apps": pb.get("apps"), "steps": len(pb.get("steps") or []),
                        "params": {k: v.get("label") for k, v in (pb.get("params") or {}).items()},
                        "created": pb.get("created")})
        except Exception:
            continue
    return out


def load_playbook(name: str, data_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    d = Path(data_dir or _data_dir())
    p = d / (_slug(name) + ".json")
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    for q in d.glob("*.json") if d.exists() else []:
        try:
            pb = json.loads(q.read_text(encoding="utf-8"))
            if pb.get("name") == name:
                return pb
        except Exception:
            continue
    return None


# ================================================================ 重播
def _find_window(win: Dict[str, str]):
    """依程式名稱找視窗；同程式多個視窗時挑標題最像的。"""
    import uiautomation as auto
    proc = (win.get("process") or "").lower()
    title = win.get("title") or ""
    best, best_score = None, -1.0
    for w in auto.GetRootControl().GetChildren():
        try:
            if not w.NativeWindowHandle:
                continue
            info = _top_window_info(w.NativeWindowHandle)
            if info["process"].lower() != proc:
                continue
            a, b = set(title), set(info["title"])
            score = len(a & b) / max(1, len(a | b))
            if score > best_score:
                best, best_score = w, score
        except Exception:
            continue
    return best


def _find_control(root, fp: Dict[str, Any], timeout: float = 4.0):
    import uiautomation as auto
    ctype = fp.get("type") or "Control"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if fp.get("automation_id") and not fp["automation_id"].isdigit():
                c = getattr(root, ctype)(AutomationId=fp["automation_id"], searchDepth=25) if hasattr(root, ctype) \
                    else root.Control(AutomationId=fp["automation_id"], searchDepth=25)
                if c.Exists(0.2, 0):
                    return c
            if fp.get("name"):
                c = getattr(root, ctype)(Name=fp["name"], searchDepth=25) if hasattr(root, ctype) \
                    else root.Control(Name=fp["name"], searchDepth=25)
                if c.Exists(0.2, 0):
                    return c
        except Exception:
            pass
        time.sleep(0.3)
    return None


def _fill(text: str, params: Dict[str, str]) -> str:
    return re.sub(r"\{\{(\w+)\}\}", lambda m: str(params.get(m.group(1), "")), text or "")


def replay(pb: Dict[str, Any], params: Optional[Dict[str, Any]] = None, step_delay: float = 0.35,
           should_stop: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
    """確定性重播；任何一步找不到目標就停下來回報。參數沒給就用錄製時的值。"""
    import uiautomation as auto
    vals = {k: v.get("example", "") for k, v in (pb.get("params") or {}).items()}
    vals.update({k: str(v) for k, v in (params or {}).items()})
    done: List[str] = []
    with auto.UIAutomationInitializerInThread():
        for i, st in enumerate(pb.get("steps") or [], 1):
            if should_stop and should_stop():
                return {"ok": False, "stopped_at": i, "done": done, "error": "已被停止"}
            win = _find_window(st.get("window") or {})
            if win is None:
                return {"ok": False, "failed_step": i, "done": done,
                        "error": f"第 {i} 步找不到 {st.get('window', {}).get('process')} 的視窗（請先開啟該軟體）"}
            try:
                win.SetActive()
            except Exception:
                pass
            act = st["action"]
            if act == "key":
                auto.SendKeys(st["keys"], waitTime=0.05)
                done.append(f"{i}. 按 {st['keys']}")
            elif act in ("click", "type"):
                fp = st.get("target") or {}
                ctrl = _find_control(win, fp) if (fp.get("name") or fp.get("automation_id")) else None
                if act == "click":
                    if ctrl is not None:
                        try:
                            ctrl.GetInvokePattern().Invoke()
                        except Exception:
                            ctrl.Click(simulateMove=False)
                    elif st.get("rel"):
                        rect = win.BoundingRectangle
                        x = int(rect.left + st["rel"][0] * (rect.right - rect.left))
                        y = int(rect.top + st["rel"][1] * (rect.bottom - rect.top))
                        auto.Click(x, y, waitTime=0.05)
                    else:
                        return {"ok": False, "failed_step": i, "done": done, "error": f"第 {i} 步找不到要點的元件「{fp.get('name')}」"}
                    done.append(f"{i}. 點「{fp.get('name') or fp.get('automation_id') or '位置'}」")
                else:
                    if ctrl is None:
                        return {"ok": False, "failed_step": i, "done": done, "error": f"第 {i} 步找不到輸入欄位「{fp.get('name')}」"}
                    text = _fill(st.get("value", ""), vals)
                    try:
                        ctrl.GetValuePattern().SetValue(text)
                    except Exception:
                        ctrl.Click(simulateMove=False)
                        auto.SendKeys("{Ctrl}a", waitTime=0.05)
                        auto.SendKeys(text.replace("{", "{{").replace("}", "}}"), waitTime=0.02)
                    done.append(f"{i}. 在「{fp.get('name') or fp.get('automation_id')}」輸入")
            time.sleep(step_delay)
    return {"ok": True, "done": done, "params_used": vals}


# ================================================================ 給 agent 的工具
TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "list_demo_playbooks",
     "description": "列出使用者用「看我做一次」錄好的操作劇本（名稱、用到的軟體、可替換的參數）。有符合的劇本就優先重播，不必再一步步摸索。",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "run_demo_playbook",
     "description": "重播一個錄好的操作劇本（不需截圖、不需模型推理，速度快且穩定）。params 填要替換的參數值（名稱見 list_demo_playbooks）。會先請使用者同意。",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "劇本名稱"},
         "params": {"type": "object", "description": "參數值，例如 {\"金額\": \"1200\"}；沒給的用錄製時的值"}},
         "required": ["name"]}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"list_demo_playbooks"}

recorder = DemoRecorder()


async def run_tool(name: str, args: Dict[str, Any], brain=None) -> str:
    import asyncio
    if name == "list_demo_playbooks":
        pbs = list_playbooks()
        return json.dumps(pbs, ensure_ascii=False, indent=1) if pbs else "（目前沒有錄好的劇本。使用者可以在設定的「桌面助手」按「看我做一次」錄製）"
    if name == "run_demo_playbook":
        pb = load_playbook(str(args.get("name") or ""))
        if pb is None:
            return f"❌ 找不到劇本：{args.get('name')}"
        params = args.get("params") if isinstance(args.get("params"), dict) else {}
        guard = getattr(brain, "security_guard", None)
        if guard is not None:
            ok, msg = await guard.request_user_approval(
                risk_level="HIGH_RISK", title=f"Syntra 想要：重播操作劇本「{pb['name']}」",
                reason=f"會在 {', '.join(pb.get('apps') or [])} 依序執行 {len(pb.get('steps') or [])} 個步驟（點擊／輸入）。",
                action_payload={"action": "run_demo_playbook", "args": {"name": pb["name"], "params": params}},
                details={"kind": "permission_request", "what": f"重播劇本 {pb['name']}",
                         "why": "會操作你的軟體介面", "tech": json.dumps(params, ensure_ascii=False)[:500]})
            if not ok:
                return f"❌ 使用者沒有同意：{msg or '已拒絕'}"
            stop = lambda: bool(getattr(guard, "emergency_stop_triggered", False))
        else:
            stop = None
        res = await asyncio.to_thread(replay, pb, params, 0.35, stop)
        return json.dumps(res, ensure_ascii=False, indent=1)
    return f"❌ 未知的工具：{name}"
