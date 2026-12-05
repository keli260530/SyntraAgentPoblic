# -*- coding: utf-8 -*-
"""
找其他 AI 一起做：目前的模型自己做不到（例如看不懂圖、推理或寫程式能力不夠）時，請另一個合適的模型幫忙。

- 使用者選的是「智慧路由」→ 直接找（路由本來就是讓系統自己挑模型）。
- 使用者指定了某個模型 → 先問使用者同意，說明目前模型做不到什麼、打算找哪個模型、要它做什麼。
- 找誰由模型路由器依能力挑（雲端或本機都可以），排除目前正在用的模型；不寫死任何模型名稱。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

TOOL_NAME = "ask_other_ai"
NEEDS = {"vision": "看圖", "reasoning": "深度推理", "coding": "寫程式", "general": "一般任務"}
TOOL_SPEC: Dict[str, Any] = {
    "name": TOOL_NAME,
    "description": "你自己做不到或做不好的事（例如你看不懂圖片、推理或寫程式能力不夠），請另一個更合適的 AI 模型幫忙，"
                   "把它的結果拿回來繼續做。使用者用智慧路由時直接找；使用者指定了模型時，系統會先問使用者同意。",
    "parameters": {"type": "object", "properties": {
        "task": {"type": "string", "description": "要請對方做的事（寫清楚、自成一段，對方看不到你們之前的對話）"},
        "need": {"type": "string", "enum": list(NEEDS), "description": "需要哪種能力：vision 看圖、reasoning 深度推理、coding 寫程式、general 其他"},
        "image_path": {"type": "string", "description": "需要對方看的圖片完整路徑（可不填）"},
        "reason": {"type": "string", "description": "為什麼你自己做不到（給使用者看）"}},
        "required": ["task", "need"]},
}
_AUTO = ("", "auto", "auto_router", "default")


def _pick_helper(brain, need: str, has_image: bool, current: str) -> Optional[Dict[str, Any]]:
    router = getattr(brain, "model_router", None)
    if router is None:
        return None
    # 會來求助，代表目前的模型做不到：推理／程式交給高難等級（最強的模型），其他至少是複雜等級
    level = 4 if need in ("reasoning", "coding") else 3
    try:
        cands = router.resolve_candidates(task_type=need, has_image=has_image, preferred="auto_router",
                                          difficulty="CLOUD_API_REQUIRED", level=level)
    except Exception:
        return None
    for c in cands:
        conn = c.get("connection") or {}
        fid = conn.get("full_id") or (c.get("item") or {}).get("full_id")
        if not fid or fid == current or not str(conn.get("api_key") or "").strip():
            continue
        if has_image and not (c.get("capabilities") or {}).get("vision", False):
            continue
        return {"full_id": fid, "name": (c.get("item") or {}).get("display_name") or fid}
    return None


async def run(brain, args: Dict[str, Any], turn_state: Dict[str, Any], model_full_id: Optional[str] = None) -> str:
    task = str(args.get("task") or "").strip()
    need = str(args.get("need") or "general").strip().lower()
    need = need if need in NEEDS else "general"
    if not task:
        return json.dumps({"ok": False, "error": "請寫清楚要請對方做什麼（task）。"}, ensure_ascii=False)
    current = str(turn_state.get("model_used") or model_full_id or "")
    image_b64 = None
    if args.get("image_path"):
        try:
            from pathlib import Path
            from core.smart_file_organizer import _thumbnail_b64
            from core import runtime_paths as _rp
            image_b64 = _thumbnail_b64(Path(_rp.expand_path(str(args["image_path"]))), 1024)
        except Exception as e:
            return json.dumps({"ok": False, "error": f"讀不到圖片：{e}"}, ensure_ascii=False)
    helper = _pick_helper(brain, need, bool(image_b64), current)
    if not helper:
        return json.dumps({"ok": False, "error": f"找不到其他能{NEEDS[need]}的模型。請告訴使用者目前做不到，"
                                                 "並建議到「API Key 接入管理」新增合適的模型。"}, ensure_ascii=False)
    try:
        selected = str(brain.settings_manager.get_raw().get("selected_model", "auto_router") or "")
    except Exception:
        selected = "auto_router"
    auto = selected in _AUTO and (model_full_id or "") in _AUTO
    if not auto:  # 使用者指定了模型：先問同意
        why = str(args.get("reason") or f"目前的模型做不到「{NEEDS[need]}」").strip()
        approved, msg = await brain.security_guard.request_user_approval(
            risk_level="MEDIUM_RISK",
            title=f"目前的模型做不到這件事，要找「{helper['name']}」一起做嗎？",
            reason=f"原因：{why}\n要請對方做的事：{task[:400]}"
                   + ("\n（會附上一張圖片的縮圖）" if image_b64 else ""),
            action_payload={"action": TOOL_NAME, "helper": helper["full_id"], "need": need},
            details={"kind": "permission_request", "what": f"請 {helper['name']} 協助{NEEDS[need]}", "why": why,
                     "risky": False, "tech": task[:800]},
        )
        if not approved:
            return json.dumps({"ok": False, "declined": True,
                               "message": (msg or "使用者沒有同意找其他 AI。")
                               + "請用自己做得到的方式繼續，或直接告訴使用者做不到的部分。"}, ensure_ascii=False)
    res = await brain.call_llm(
        messages=[{"role": "system", "content": "你是被另一個 AI 助手找來協助的模型。請直接完成下面的任務，"
                                                "回覆精簡、只給結果，用繁體中文（程式碼除外）。"},
                  {"role": "user", "content": task}],
        model_full_id=helper["full_id"], image_b64=image_b64,
        task_type=need if need != "general" else None, temperature=0.2,
    )
    if not (isinstance(res, dict) and res.get("ok")):
        return json.dumps({"ok": False, "helper": helper["name"],
                           "error": (res or {}).get("error", "對方沒有回覆")}, ensure_ascii=False)
    return json.dumps({"ok": True, "helper": res.get("model_used") or helper["name"], "asked_user": not auto,
                       "answer": str(res.get("content") or "")[:8000]}, ensure_ascii=False)
