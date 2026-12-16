# -*- coding: utf-8 -*-
"""
core/local_model_calibrator.py
==============================
輕量級本地模型（「磚塊小模型」）自主能力檢測、動態提示詞護欄增強與「經使用者授權之雲端教師模型校準」引擎。

設計原則：
1. 下載或接入輕量本機模型（如 <=9B、mini、nano、tiny）時，可自動執行結構化能力自測（JSON 工具格式、繁體中文遵循度）。
2. 若偵測為輕量模型或自測分數偏低，自動注入「動態結構化推理與工具護欄 (Prompt Scaffolding)」，避免小模型思考鏈過短導致輸出品質崩壞。
3. 【嚴格互動確認】由於小模型自我修改容易產生退化，任何進階權限／雲端教師模型輔助校準（需消耗商用 API Key），
   一律必須先透過 `security_guard.request_user_approval` 取得使用者明確同意並確認已設定商用 API Key，絕不私自執行！
"""
from __future__ import annotations

import datetime
import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


_SMALL_PARAM_RE = re.compile(r"(?:^|[:\-_])(\d+(?:\.\d+)?)b(?:$|[:\-_])", re.IGNORECASE)
_SMALL_HINTS = ("mini", "nano", "tiny", "micro", "small", "lite", "0.5b", "1b", "1.5b", "2b", "3b", "4b", "7b", "8b")


def is_small_local_model(model_id: str) -> bool:
    """動態判斷是否為參數規模較小、思考鏈較短的輕量本機模型（<= 9B 或含輕量標記）。"""
    raw = (model_id or "").strip().lower()
    if not raw:
        return False
    # 雲端主流商用模型不視為本機磚塊小模型
    if any(p in raw for p in ("gemini-", "claude-", "gpt-4", "gpt-5", "o1", "o3", "o4", "deepseek-chat", "deepseek-reasoner", "mistral-")):
        return False
    m = _SMALL_PARAM_RE.search(raw)
    if m:
        try:
            # 名稱裡有明確的參數量就以它為準（32b 含 "2b"、27b 含 "7b"，不能再用字串比對推翻）
            return float(m.group(1)) <= 9.0
        except ValueError:
            pass
    tokens = set(re.split(r"[:\-_/.\s]+", raw))
    return any(h in tokens for h in _SMALL_HINTS)


class LocalModelCalibrator:
    """管理本機小模型自測紀錄、動態提示詞護欄與經使用者同意的商用模型輔助校準。"""

    def __init__(self, data_dir: Optional[Path] = None):
        from core import runtime_paths as _rp
        self.data_dir = Path(data_dir) if data_dir is not None else _rp.writable_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.store_path = self.data_dir / "local_model_calibration.json"

    def _load(self) -> Dict[str, Any]:
        if not self.store_path.exists():
            return {"models": {}}
        try:
            data = json.loads(self.store_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("models"), dict):
                return data
        except Exception:
            pass
        return {"models": {}}

    def _save(self, state: Dict[str, Any]) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.store_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.store_path)

    def get_record(self, model_id: str) -> Optional[Dict[str, Any]]:
        return self._load().get("models", {}).get(model_id)

    async def evaluate_local_model(
        self,
        model_id: str,
        call_llm_fn: Callable[..., Any],
    ) -> Dict[str, Any]:
        """
        對本機模型執行 2 項輕量級自主能力檢測：
        1. JSON 結構化指令遵循度
        2. 繁體中文精確問答與邏輯檢查
        """
        score = 0
        issues: List[str] = []

        # 測試 1: 嚴格 JSON 結構輸出
        r1 = await call_llm_fn(
            messages=[
                {"role": "system", "content": "只輸出合法 JSON 物件，不要加任何解釋。"},
                {"role": "user", "content": '請輸出 {"status": "ok", "sum": 15}（7+8 的結果）'},
            ],
            model_full_id=model_id,
            tools=[],
        )
        txt1 = str((r1 or {}).get("content") or "").strip()
        try:
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt1.strip(), flags=re.IGNORECASE)
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict) and int(parsed.get("sum", -1)) == 15:
                score += 50
            else:
                issues.append("JSON 數值邏輯偏差")
        except Exception:
            issues.append("JSON 結構輸出不穩定")

        # 測試 2: 繁體中文遵循與條列準確性
        r2 = await call_llm_fn(
            messages=[
                {"role": "system", "content": "請一律使用繁體中文精簡回答。"},
                {"role": "user", "content": "請用一句繁體中文說明什麼是備份。"},
            ],
            model_full_id=model_id,
            tools=[],
        )
        txt2 = str((r2 or {}).get("content") or "").strip()
        if len(txt2) >= 6 and any("\u4e00" <= ch <= "\u9fff" for ch in txt2):
            score += 50
        else:
            issues.append("繁體中文回覆過短或缺漏")

        passed = score >= 100
        state = self._load()
        rec = {
            "model_id": model_id,
            "score": score,
            "passed": passed,
            "issues": issues,
            "needs_scaffold": (not passed) or is_small_local_model(model_id),
            "teacher_examples": state.get("models", {}).get(model_id, {}).get("teacher_examples", []),
            "tested_at": datetime.datetime.now().isoformat(timespec="seconds"),
        }
        state.setdefault("models", {})[model_id] = rec
        self._save(state)
        return rec

    def get_prompt_scaffold(self, model_id: str) -> str:
        """針對輕量小模型或自測未滿分模型，回傳動態結構化思考與工具呼叫護欄提示詞。"""
        rec = self.get_record(model_id)
        if rec is not None and not rec.get("needs_scaffold") and not rec.get("teacher_examples"):
            return ""
        if rec is None and not is_small_local_model(model_id):
            return ""

        lines = [
            "【輕量模型品質穩定護欄】",
            "1. 執行任何工具前，先在心裡確認「目標是否已開啟／參數欄位是否齊全」，一次只做明確有根據的一步，禁止編造不存在的工具名稱或網址。",
            "2. 呼叫工具時嚴格遵守定義的參數名稱與型別，絕對不可在工具名稱中混入 `<|...|>` 或額外前綴。",
            "3. 回覆使用者一律使用自然、完整的繁體中文，表格與連結務必寫完整不可截斷。",
        ]
        examples = (rec or {}).get("teacher_examples") or []
        if examples:
            lines.append("4. 已校準示範準則：")
            for ex in examples[:3]:
                lines.append(f"   - {ex}")
        return "\n".join(lines)

    async def request_cloud_teacher_calibration(
        self,
        model_id: str,
        security_guard: Any,
        api_manager: Any,
        call_llm_fn: Callable[..., Any],
    ) -> Dict[str, Any]:
        """
        當小模型自測未達標、需要動用商用雲端模型進行提示詞／少樣本對齊校準時：
        1. 先檢查是否有可用的商用雲端 API Key；若無，明確提示使用者設定商用 API Key。
        2. 強制透過 `security_guard.request_user_approval` 取得使用者明確同意後才呼叫雲端模型！
        """
        cloud_model = None
        for p in getattr(api_manager, "providers", []):
            base = str(p.get("base_url") or "")
            key = str(p.get("api_key") or "").strip()
            if p.get("enabled", True) and key and key != "local-no-key" and "127.0.0.1" not in base and "localhost" not in base:
                models = p.get("models") or []
                if models:
                    cloud_model = f"{p['id']}:{models[0]}"
                    break

        if not cloud_model:
            return {
                "ok": False,
                "requires_api_key": True,
                "message": f"本機小模型 `{model_id}` 自測表現偏弱，若要進行進階校準增強，請先於「API 管理」設定一組商用模型 API Key（如 Gemini / OpenAI / Claude）。",
            }

        approved, msg = await security_guard.request_user_approval(
            risk_level="HIGH_RISK",
            title=f"是否允許使用雲端商用模型 ({cloud_model}) 協助校準小模型 `{model_id}`？",
            reason="小模型思考鏈較短，自測未達滿分；為避免讓小模型自己改自己越改越亂，需經您同意後呼叫一次商用 API 產生專屬校準準則。",
            action_payload={"action": "calibrate_local_model", "target_model": model_id, "teacher_model": cloud_model},
        )
        if not approved:
            return {"ok": False, "declined": True, "message": msg or "使用者未授權雲端校準，僅啟用內建基礎護欄。"}

        rec = self.get_record(model_id) or {}
        weak_points = "、".join(rec.get("issues") or ["工具參數精確度與繁體中文完整度"])
        res = await call_llm_fn(
            messages=[
                {"role": "system", "content": "你是模型提示詞校準專家。請輸出 3 條極簡繁體中文規則（每條不超過 45 字），專門補強小模型的弱點。"},
                {"role": "user", "content": f"目標小模型：{model_id}\n實測弱點：{weak_points}\n請給出 3 條直接可注入 system prompt 的精準行為規範。"},
            ],
            model_full_id=cloud_model,
            tools=[],
        )
        if not (res or {}).get("ok"):
            return {"ok": False, "error": (res or {}).get("error", "雲端教師模型呼叫失敗")}

        rules = [
            re.sub(r"^[\-\*\d\.\s]+", "", ln).strip()
            for ln in str(res.get("content") or "").splitlines()
            if len(ln.strip()) >= 6
        ][:3]

        state = self._load()
        entry = state.setdefault("models", {}).setdefault(model_id, {"model_id": model_id, "needs_scaffold": True})
        entry["teacher_examples"] = rules
        entry["calibrated_by"] = cloud_model
        entry["calibrated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        self._save(state)
        return {"ok": True, "model_id": model_id, "teacher_model": cloud_model, "rules": rules}


local_model_calibrator = LocalModelCalibrator()
