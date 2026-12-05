# -*- coding: utf-8 -*-
"""
治理模式總開關：一個設定決定 AI 有多「謹慎」，各安全／品質功能依這個等級取預設值。

等級（設定 governance_level，或環境變數 SYNTRA_GOVERNANCE）：
- relaxed 寬鬆：回答不額外查證、同樣的事批准過就照前例放行、高難任務不多跑投票（最省錢最快）。
- balanced 平衡（預設）：有讀外部資料才查證、照前例放行、只有最難的推理／分析任務才投票。
- strict 嚴格：每個有事實的回答都查證、不照前例自動放行、內網連線每次都問、
  失敗時「關閉」而不是放行（fail-closed）：查證沒完成會明講、自造工具每次執行都要批准。

優先順序：環境變數 > 使用者單獨設定的開關 > 治理等級的預設值；
但「嚴格」只會讓事情更謹慎——單獨開關想放寬也不會生效。
對外連線閘道的基本規則（擋雲端中繼資料、擋金鑰外流）任何等級都不放寬。
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional

LEVELS = ("relaxed", "balanced", "strict")
DEFAULT_LEVEL = "balanced"
LEVEL_LABELS = {"relaxed": "寬鬆", "balanced": "平衡", "strict": "嚴格"}
LEVEL_HINTS = {
    "relaxed": "最快最省：不額外查證回答、批准過的事照前例放行、不多跑投票。",
    "balanced": "建議：讀過外部資料的回答才查證、照前例放行、只有最難的推理任務投票。",
    "strict": "最謹慎：每個回答都查證、每次都問你、查證失敗會明講、自造工具每次都要批准。",
}

_POLICY: Dict[str, Dict[str, Any]] = {
    "relaxed": {"answer_verification": "off", "precedent_auto": True, "ensemble": "off",
                "fail_closed": False, "private_host_memory_sec": 30 * 60, "custom_tool_precedent": True},
    "balanced": {"answer_verification": "auto", "precedent_auto": True, "ensemble": "auto",
                 "fail_closed": False, "private_host_memory_sec": 30 * 60, "custom_tool_precedent": True},
    "strict": {"answer_verification": "always", "precedent_auto": False, "ensemble": "auto",
               "fail_closed": True, "private_host_memory_sec": 0, "custom_tool_precedent": False},
}


def level(settings: Optional[Dict[str, Any]] = None) -> str:
    lv = (os.environ.get("SYNTRA_GOVERNANCE") or "").strip().lower()
    if not lv and isinstance(settings, dict):
        lv = str(settings.get("governance_level") or "").strip().lower()
    return lv if lv in LEVELS else DEFAULT_LEVEL


def policy(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """目前等級的有效設定（已套用單獨開關；嚴格等級只會更謹慎）。"""
    lv = level(settings)
    out = dict(_POLICY[lv], level=lv, label=LEVEL_LABELS[lv])
    s = settings if isinstance(settings, dict) else {}
    perms = s.get("permissions") if isinstance(s.get("permissions"), dict) else {}
    strict = lv == "strict"

    # 依前例自動核准：單獨開關可以關；嚴格等級一律關
    if "precedent_auto_approve" in perms and not strict:
        out["precedent_auto"] = bool(perms["precedent_auto_approve"])

    # 回答查證：單獨設定可覆蓋，但嚴格等級不准比 always 寬
    av = str(s.get("answer_verification") or "").strip().lower()
    if av in ("off", "auto", "always") and not strict:
        out["answer_verification"] = av

    # 高難任務投票
    ens = str(s.get("ensemble_voting") or "").strip().lower()
    if ens in ("off", "auto"):
        out["ensemble"] = ens
    return out


def fail_closed(settings: Optional[Dict[str, Any]] = None) -> bool:
    return bool(policy(settings)["fail_closed"])


def set_level(settings_manager: Any, lv: str) -> str:
    lv = (lv or "").strip().lower()
    if lv not in LEVELS:
        raise ValueError(f"治理等級只能是 {', '.join(LEVELS)}")
    settings_manager.set("governance_level", lv)
    apply_runtime(settings_manager.get_raw())
    return lv


def apply_runtime(settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把等級套到執行中的模組（對外連線閘道的內網批准記憶時間）。"""
    p = policy(settings)
    try:
        from core import egress_gateway as eg
        eg.set_approval_ttl(int(p["private_host_memory_sec"]))
    except Exception:
        pass
    return p


def describe(settings: Optional[Dict[str, Any]] = None) -> str:
    p = policy(settings)
    av = {"off": "不查證", "auto": "讀過外部資料才查證", "always": "每個回答都查證"}[p["answer_verification"]]
    return (f"治理等級：{p['label']}（{LEVEL_HINTS[p['level']]}）\n"
            f"- 回答查證：{av}\n"
            f"- 依前例自動核准：{'開' if p['precedent_auto'] else '關'}\n"
            f"- 高難任務多路投票：{'開' if p['ensemble'] == 'auto' else '關'}\n"
            f"- 失敗時：{'關閉並明講（fail-closed）' if p['fail_closed'] else '照原樣放行（fail-open）'}")
