"""逐步確認：畫面上的下一步開始前，先確認上一步真的達成；沒達成就先回頭把它完成。

做法（系統把關，不靠模型自律）：
- 畫面動作（點擊、打字、按鍵、拖曳、ui_invoke…）做完，看工具自己量到的結果：
  失敗、被使用者打斷、或 verification 顯示畫面完全沒變化 → 記成「上一步未確認」，並拍一張狀態快照。
- 下一個畫面動作要開始前：
  1. 重做上一步（同一個工具、同一個目標）→ 放行，這就是「回頭完成」。
  2. 中間已經看過畫面（截圖、讀結構樹等唯讀工具）→ 放行，模型手上已經有證據。
  3. 再拍一次快照跟剛才比：畫面其實有變（效果比較慢才出現）→ 上一步算達成，放行。
  4. 都不是 → 擋下這一步，請模型先確認上一步、沒完成就先補完。
- 同一個未確認的步驟最多擋 MAX_BLOCKS 次，避免卡死。
"""
from __future__ import annotations

import json
from typing import Any, Callable, Dict, Optional

MAX_BLOCKS = 2
_KEY = "step_gate_pending"
_TARGET_KEYS = ("x", "y", "element_id", "hwnd", "target_label", "label", "text", "keys", "app", "target", "path")


def _parse(out: str) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(out)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _target(args: Dict[str, Any]) -> tuple:
    return tuple((k, str(args.get(k))[:80]) for k in _TARGET_KEYS if args.get(k) not in (None, ""))


def _summary(name: str, args: Dict[str, Any]) -> str:
    bits = [f"{k}={v}" for k, v in _target(args)[:3]]
    return f"`{name}`" + (f"（{', '.join(bits)}）" if bits else "")


def unachieved_reason(out: str) -> str:
    """工具結果看得出「沒達成」就回傳原因；看不出來（或沒有量測）回空字串。"""
    data = _parse(out or "")
    if data is None:
        return ""
    if data.get("interrupted_by_user"):
        return "途中被使用者打斷、沒做完"
    if data.get("deferred_by_dnd") or data.get("use_ghost"):
        return "因為使用者在用電腦而沒有執行"
    if data.get("ok") is False:
        return "執行失敗：" + str(data.get("message") or data.get("error") or "")[:120]
    ver = data.get("verification")
    if isinstance(ver, dict) and ver.get("ui_changed") is False:
        return "做完後畫面、視窗標題、焦點都沒有任何變化，看不出有沒有生效"
    return ""


def note_after(turn_state: Optional[Dict[str, Any]], name: str, args: Dict[str, Any], out: str,
               is_action: bool, read_only: bool, snapshot: Optional[Callable[[], Any]] = None) -> None:
    if turn_state is None:
        return
    pending = turn_state.get(_KEY)
    if not is_action:
        if pending and read_only:
            pending["checked"] = True     # 模型看過畫面了
        return
    reason = unachieved_reason(out)
    if not reason:
        turn_state.pop(_KEY, None)
        return
    snap = None
    if snapshot is not None and "畫面" in reason:
        try:
            snap = snapshot()
        except Exception:
            snap = None
    turn_state[_KEY] = {"tool": name, "target": _target(args), "summary": _summary(name, args),
                        "reason": reason, "snap": snap, "blocks": 0, "checked": False}


def check_before(turn_state: Optional[Dict[str, Any]], name: str, args: Dict[str, Any], is_action: bool,
                 snapshot: Optional[Callable[[], Any]] = None,
                 changed: Optional[Callable[[Any, Any], bool]] = None) -> Optional[str]:
    """回傳要擋下的訊息；None 代表可以做。"""
    if turn_state is None or not is_action:
        return None
    p = turn_state.get(_KEY)
    if not p:
        return None
    if name == p["tool"] and _target(args) == p["target"]:
        return None                       # 回頭重做上一步
    if p.get("checked"):
        turn_state.pop(_KEY, None)
        return None
    if p.get("snap") is not None and snapshot is not None and changed is not None:
        try:
            if changed(p["snap"], snapshot()):
                turn_state.pop(_KEY, None)    # 效果比較慢才出現：上一步其實達成了
                return None
        except Exception:
            pass
    if p["blocks"] >= MAX_BLOCKS:
        turn_state.pop(_KEY, None)
        return None
    p["blocks"] += 1
    return (f"⛔ 先確認上一步：上一步 {p['summary']} {p['reason']}。\n"
            f"在做下一步（`{name}`）之前，請先截圖或讀結構樹確認上一步是否真的完成；"
            "沒完成就先回頭重做，或改用別的方法把它完成，確認達成後再繼續下一步。")
