# -*- coding: utf-8 -*-
"""
智慧模型路由器 (Intelligent Capability-Matrix & Bayesian Utility Model Router)

OOP 模組化架構（零關鍵字 NLU 誤判、全電腦環境與跨世代模型自適應）：
1. `ModelCapabilityIntrospector`：透過邊界化結構語彙（Tokenized Structural Traits：參數量級、模態標記、推理世代、
   實際 Ollama `/api/show` 能力與 GPU VRAM 適配度、`no_native_tools` 實測反饋）動態推導連續能力張量，不依賴寫死舊模型清單。
2. 任務的「語意」一律由規劃 AI（task_orchestrator 的 LLM 規劃）直接理解後給出：任務類型 task_type、
   難度等級 difficulty_level（1 簡單 / 2 一般 / 3 複雜 / 4 高難）與類別 category。
   路由器自己不再做關鍵字或向量語意猜測；沒拿到就當「一般」，只有「有圖片」這種客觀事實會直接決定 vision。
3. 難度分工（主軸）：每一級難度有需要的模型實力門檻——實力不足重扣分、實力過剩小扣分（簡單事不佔用旗艦），
   簡單任務重速度、高難任務重推理。
4. `EmpiricalPerformanceEstimator`：實戰戰績只做「有上限的微調」（同類別優先、樣本少時自動縮小），不能蓋過分工。
5. `ModelRouter`：使用者指定模型時嚴格鎖定；自動模式依上述計分排序，並整合節點冷卻與容錯降級。
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
import math
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger("model_router")

import contextvars as _cv
# 呼叫端放一個 dict 進來，call_llm 每試一個模型就寫進 "model"：
# 模型卡住被逾時中止時，呼叫端才知道是哪一個卡住、讓它先冷卻，重試改用別家（不然重試又選到同一個卡住的模型）
INFLIGHT_MODEL: "_cv.ContextVar[Optional[Dict[str, str]]]" = _cv.ContextVar("syntra_inflight_model", default=None)

_MODEL_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9.]+")
_PARAM_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)b$")

# ── 難度分工 ──────────────────────────────────────────────────────────────
# 規劃 AI 判斷的難度等級 → 這一級需要的模型「實力」門檻（0~1，對應 CapabilityVector.strength()）
LEVEL_LABELS: Dict[int, str] = {1: "簡單", 2: "一般", 3: "複雜", 4: "高難"}
LEVEL_NEED: Dict[int, float] = {1: 0.35, 2: 0.55, 3: 0.70, 4: 0.82}
TASK_TYPES = ("vision", "reasoning", "coding", "agent", "writing", "fast", "general")
TASK_TYPE_LABELS: Dict[str, str] = {
    "vision": "👁️ 看圖", "reasoning": "🧠 推理", "coding": "💻 程式", "agent": "🖱️ 操作電腦",
    "writing": "✍️ 寫作", "fast": "⚡ 快速回應", "general": "🛡️ 一般",
}


def level_from_difficulty(difficulty: str = "LOCAL_CAPABLE", level: Any = None) -> int:
    """難度等級（1~4）；規劃 AI 沒給等級時，用舊的二分難度換算（本機可勝任→一般、需雲端→複雜）。"""
    try:
        lv = int(level)
        if lv in LEVEL_NEED:
            return lv
    except (TypeError, ValueError):
        pass
    return 3 if str(difficulty or "").upper() == "CLOUD_API_REQUIRED" else 2


def difficulty_from_level(level: int) -> str:
    return "CLOUD_API_REQUIRED" if int(level) >= 3 else "LOCAL_CAPABLE"


@dataclass
class CapabilityVector:
    """模型在多維度上的連續能力評分 (0.0 ~ 1.0) 與布林門檻視圖。"""
    vision: float = 0.0
    reasoning: float = 0.35
    coding: float = 0.35
    fast: float = 0.45
    tool_use: float = 0.70
    writing: float = 0.55
    tier_quality: float = 0.50
    param_billions: Optional[float] = None
    rated_strength: Optional[float] = None  # AI 評過的綜合實力（model_tier_book）；有就優先用
    rated_skills: bool = False              # 各項專長是否來自 AI 評分（否則是名稱推估）
    is_chat: bool = True

    def as_bool_flags(self) -> Dict[str, bool]:
        return {
            "vision": self.vision >= 0.5,
            "reasoning": self.reasoning >= 0.6,
            "coding": self.coding >= 0.6,
            "fast": self.fast >= 0.55,
        }

    def strength(self) -> float:
        """綜合實力（0~1），用來和難度等級的門檻比對：AI 評過就用評分，否則用名稱推估。"""
        if self.rated_strength is not None:
            return round(float(self.rated_strength), 3)
        return round(0.6 * self.tier_quality + 0.2 * self.reasoning + 0.2 * self.coding, 3)

    def skill(self, task_type: str) -> Optional[float]:
        """這類任務最需要的那項專長分數；general／fast 沒有單一專長，回傳 None。"""
        return {
            "vision": self.vision, "reasoning": self.reasoning, "coding": self.coding,
            "agent": self.tool_use, "writing": self.writing,
        }.get(task_type)

    def fit(self, task_type: str) -> float:
        """對「這一類任務」的實力（用來對難度門檻）：取綜合實力與該項專長的「較弱者」——
        不會那一項的不接那類難題；整體偏弱的小模型也不因單項分數高就去硬撐複雜任務。
        專長高的好處另外在任務類型吻合度加分。"""
        sk = self.skill(task_type)
        if sk is None:
            return self.strength()
        return round(min(self.strength(), float(sk)), 3)


class ModelCapabilityIntrospector:
    """
    結構化模型能力自省器：
    以正規化詞元邊界（而非脆弱子字串）加上動態端點探測與實測紀錄，評估任何已知或未來新世代模型。
    """

    # 模態與架構詞元特徵（依詞元或明確架構家族匹配，可隨外部擴充）
    MULTIMODAL_FAMILIES = frozenset({"gemini", "claude", "pixtral", "llava", "qwen2.5vl", "qwen3vl", "minicpm"})
    MULTIMODAL_TOKENS = frozenset({"vision", "vl", "vlm", "omni", "4o", "4.1", "4.5", "5", "gemma3", "gemma4", "sonnet", "opus", "haiku"})
    TEXT_ONLY_OVERRIDES = frozenset({"coder", "starcoder", "codestral", "qwq", "embed", "embedding", "bge", "whisper"})
    # 不是對話模型（嵌入、OCR、語音、生圖、補全、即時語音、長時間研究代理）：自動路由不分派，只有使用者指定時才用
    NON_CHAT_TOKENS = frozenset({
        "embed", "embedding", "bge", "rerank", "ocr", "fim", "tts", "whisper", "transcribe", "voxtral",
        "audio", "realtime", "moderation", "image", "imagen", "veo", "lyria", "research",
    })

    REASONING_TOKENS = frozenset({
        "reasoner", "reasoning", "thinking", "r1", "r2", "o1", "o3", "o4", "qwq",
        "opus", "fable", "sonnet", "pro", "ultra", "nemotron", "deepthink",
    })
    CODING_TOKENS = frozenset({
        "coder", "codestral", "starcoder", "devstral", "sonnet", "opus", "pro",
        "4o", "4.1", "5", "v3", "r1", "qwen2.5", "qwen3", "deepseek",
    })
    FAST_TOKENS = frozenset({
        "flash", "mini", "nano", "lite", "haiku", "turbo", "fast", "instant", "small", "versatile",
    })
    FLAGSHIP_TOKENS = frozenset({"opus", "fable", "pro", "ultra", "sonnet", "4o", "4.1", "5", "r1", "o3", "o4", "v3", "large"})

    @classmethod
    def is_chat_model(cls, model_id: str) -> bool:
        tokens = {t for t in _MODEL_TOKEN_SPLIT_RE.split((model_id or "").lower()) if t}
        return not (tokens & cls.NON_CHAT_TOKENS)

    @classmethod
    def inspect(
        cls,
        model_id: str,
        *,
        extra_vision_seeds: Sequence[str] = (),
        extra_reasoning_seeds: Sequence[str] = (),
        extra_coding_seeds: Sequence[str] = (),
        extra_fast_seeds: Sequence[str] = (),
        local_profile: Optional[Dict[str, Any]] = None,
        known_no_native_tools: bool = False,
    ) -> CapabilityVector:
        raw = (model_id or "").strip().lower()
        # 移除 provider 前綴（如 ollama: / google/）只分析模型本體與家族
        # 冒號前是服務商（ollama:qwen2.5:7b、openrouter:meta-llama/x:free）才去掉；
        # 冒號後是 :free／:Q4_K_M 這類標籤就保留模型本體，不能把整個名字換成 "free"
        head, _, after_colon = raw.partition(":")
        target = after_colon if after_colon and "/" not in head and "." not in head else raw
        tokens = [t for t in _MODEL_TOKEN_SPLIT_RE.split(target) if t]
        tok_set = set(tokens)

        # 1. 解析參數量級 (例如 1.5b, 7b, 14b, 32b, 70b)
        param_b: Optional[float] = None
        for t in tokens:
            m = _PARAM_SIZE_RE.match(t)
            if m:
                try:
                    param_b = float(m.group(1))
                    break
                except ValueError:
                    pass

        # 2. 視覺多模態能力
        has_text_only_tag = bool(tok_set & cls.TEXT_ONLY_OVERRIDES) and not bool(tok_set & {"vl", "vision", "omni"})
        vision = 0.0
        if not has_text_only_tag:
            if tok_set & cls.MULTIMODAL_TOKENS or any(fam in target for fam in cls.MULTIMODAL_FAMILIES):
                vision = 0.85
            elif any(s.lower() in raw for s in extra_vision_seeds):
                vision = 0.80

        # 3. 深度推理能力
        reasoning = 0.35
        if tok_set & cls.REASONING_TOKENS or any(s.lower() in raw for s in extra_reasoning_seeds):
            reasoning = 0.88
        elif any(fam in target for fam in ("claude-3-7", "claude-4", "gemini-2.5", "gemini-3", "gemini-4", "gpt-4.1", "gpt-5", "qwen3")):
            reasoning = 0.82
        elif param_b is not None:
            reasoning = min(0.85, max(0.20, 0.22 + math.log10(max(1.0, param_b)) * 0.34))

        # 4. 程式研發能力
        coding = 0.35
        if tok_set & cls.CODING_TOKENS or any(s.lower() in raw for s in extra_coding_seeds):
            coding = 0.86
        elif reasoning >= 0.80:
            coding = 0.82
        elif param_b is not None:
            coding = min(0.84, max(0.20, 0.24 + math.log10(max(1.0, param_b)) * 0.33))

        # 5. 高速輕量能力
        fast = 0.40
        if tok_set & cls.FAST_TOKENS or any(s.lower() in raw for s in extra_fast_seeds):
            fast = 0.90
        elif param_b is not None:
            if param_b <= 9.0:
                fast = 0.88
            elif param_b <= 16.0:
                fast = 0.68
            elif param_b >= 40.0:
                fast = 0.25

        # 6. 綜合模型層級品質 (Tier Quality)
        tier = 0.52
        if tok_set & cls.FLAGSHIP_TOKENS:
            tier = 0.88
        if "lite" in tok_set or "nano" in tok_set:
            tier = min(tier, 0.42)
        if param_b is not None:
            tier = min(0.86, max(0.25, 0.26 + math.log10(max(1.0, param_b)) * 0.32))

        tool_use = 0.30 if known_no_native_tools else 0.80

        # 7. 若有本機 Ollama /api/show 實測能力，以實測事實覆寫推論值！
        if isinstance(local_profile, dict):
            if local_profile.get("vision") is True:
                vision = 0.92
            elif local_profile.get("vision") is False:
                vision = 0.0
            if local_profile.get("tools") is True:
                tool_use = 0.92
            elif local_profile.get("tools") is False:
                tool_use = 0.05

        return CapabilityVector(
            vision=vision,
            reasoning=reasoning,
            coding=coding,
            fast=fast,
            tool_use=tool_use,
            tier_quality=tier,
            param_billions=param_b,
        )


class EmpiricalPerformanceEstimator:
    """實戰戰績 → 有上限的微調分數。

    - 優先看「同類別」（規劃 AI 給的 category）的戰績；該類別樣本不足才看整體。
    - 樣本越少影響越小（收縮），最多 ±MAX_BONUS 分，永遠蓋不過難度分工。
    """

    MAX_BONUS = 12.0
    MIN_SAMPLES = 3
    BASELINE = 0.70  # 勝率高於此加分、低於此扣分

    @staticmethod
    def _clean_category(category: str) -> str:
        try:
            from core.model_self_profile import _clean_category
            return _clean_category(category)
        except Exception:
            return (category or "").strip()

    @classmethod
    def score_bonus(cls, full_id: str, task_type: str = "", category: str = "",
                    stats: Optional[Dict[str, Any]] = None) -> float:
        if not full_id:
            return 0.0
        try:
            if stats is None:
                from core import model_self_profile as msp
                stats = msp.load_stats()
            entry = (stats or {}).get(full_id)
            if not isinstance(entry, dict):
                return 0.0
            cats = entry.get("categories") or {}
            ok = fail = 0
            cat = cls._clean_category(category) if category else ""
            c = cats.get(cat) if cat else None
            if isinstance(c, dict) and int(c.get("ok") or 0) + int(c.get("fail") or 0) >= cls.MIN_SAMPLES:
                ok, fail = int(c.get("ok") or 0), int(c.get("fail") or 0)
            else:
                ok = sum(int(v.get("ok") or 0) for v in cats.values() if isinstance(v, dict))
                fail = sum(int(v.get("fail") or 0) for v in cats.values() if isinstance(v, dict))
            n = ok + fail
            if n < cls.MIN_SAMPLES:
                return 0.0
            win_rate = (ok + 1.0) / (n + 2.0)          # Laplace 平滑
            confidence = n / (n + 6.0)                 # 樣本少 → 影響小
            bonus = (win_rate - cls.BASELINE) * 40.0 * confidence
            return round(max(-cls.MAX_BONUS, min(cls.MAX_BONUS, bonus)), 2)
        except Exception:
            return 0.0


class ModelRouter:
    """
    智慧模型分配器：規劃 AI 理解語意 → 依難度分工挑模型 → 戰績微調 → 冷卻與容錯降級。
    """

    # 保留可擴充種子清單供外部掛鉤（如 app_discovery_and_launcher）動態附加新型號
    VISION_KEYWORDS: List[str] = [
        "vision", "vl", "gemini", "gpt-4o", "gpt-4.1", "gpt-5", "claude-3", "claude-4",
        "omni", "llava", "pixtral", "qwen-vl", "qwen2-vl", "qwen2.5-vl", "qwen3-vl",
        "deepseek-vl", "gemma3", "gemma4", "mistral-small3",
    ]
    REASONING_KEYWORDS: List[str] = [
        "reasoner", "r1", "o1", "o3", "o4", "thinking", "gemini-2.5-pro", "gemini-3",
        "claude-3-7", "claude-4", "qwq", "deepseek-r1", "nemotron", "gpt-oss", "qwen3",
    ]
    CODING_KEYWORDS: List[str] = [
        "coder", "codestral", "claude-3-7", "claude-3-5", "claude-4", "gpt-4o", "gpt-4.1", "gpt-5",
        "gemini-2.5-pro", "gemini-3", "deepseek-coder", "deepseek-v3", "starcoder",
        "deepseek-reasoner", "gpt-oss", "gemma3", "qwen2.5-coder", "qwen3",
    ]
    FAST_KEYWORDS: List[str] = [
        "flash", "mini", "nano", "lite", "haiku", "8b", "7b", "12b", "4b", "3b", "1.5b",
        "gemma3", "versatile", "fast", "deepseek-chat",
    ]

    def __init__(self, api_manager: Any):
        self.api_manager = api_manager
        self.routing_logs: List[Dict[str, Any]] = []
        self._node_cooldowns: Dict[str, float] = {}
        self._failure_streaks: Dict[str, int] = {}

    def report_node_failure(self, full_id: str, cooldown_sec: float = 45.0) -> None:
        """Pathways 風格節點故障冷卻（支援連續失敗指數退避，最高 300 秒）。"""
        if not full_id:
            return
        streak = self._failure_streaks.get(full_id, 0) + 1
        self._failure_streaks[full_id] = streak
        backoff = min(300.0, max(1.0, float(cooldown_sec)) * (1.5 ** min(streak - 1, 4)))
        self._node_cooldowns[full_id] = time.time() + backoff

    def report_node_success(self, full_id: str) -> None:
        if full_id:
            self._node_cooldowns.pop(full_id, None)
            self._failure_streaks.pop(full_id, None)

    def is_node_healthy(self, full_id: str) -> bool:
        until = self._node_cooldowns.get(full_id)
        if until is None:
            return True
        if time.time() >= until:
            self._node_cooldowns.pop(full_id, None)
            return True
        return False

    @staticmethod
    def is_local_item(item: Dict[str, Any]) -> bool:
        """判斷候選模型是否為本機零成本端點（Ollama / LM Studio / llama.cpp）。"""
        burl = (item.get("base_url") or "").lower()
        pid = (item.get("provider_id") or "").lower()
        return "127.0.0.1" in burl or "localhost" in burl or "::1" in burl or "ollama" in pid

    def inspect_capability_vector(
        self,
        model_id: str,
        *,
        base_url: str = "",
        full_id: str = "",
        probe_local: bool = False,
    ) -> CapabilityVector:
        local_prof = None
        if probe_local and ("127.0.0.1" in base_url or "localhost" in base_url):
            try:
                from core import local_model_profile as lmp
                local_prof = lmp.model_profile(base_url, model_id)
            except Exception:
                local_prof = None
        no_tools = False
        try:
            from core.llm_client import llm_client
            no_tools = bool(full_id and full_id in llm_client.no_native_tools)
        except Exception:
            pass
        vec = ModelCapabilityIntrospector.inspect(
            model_id,
            extra_vision_seeds=self.VISION_KEYWORDS,
            extra_reasoning_seeds=self.REASONING_KEYWORDS,
            extra_coding_seeds=self.CODING_KEYWORDS,
            extra_fast_seeds=self.FAST_KEYWORDS,
            local_profile=local_prof,
            known_no_native_tools=no_tools,
        )
        vec.is_chat = ModelCapabilityIntrospector.is_chat_model(model_id)
        try:  # AI 評過的實力與「是不是對話模型」優先於名稱推估
            from core import model_tier_book
            rated = model_tier_book.lookup(model_id)
            if rated:
                if rated.get("strength") is not None:   # 只有實測紀錄、還沒評分的模型沒有 strength
                    vec.rated_strength = float(rated.get("strength"))
                vec.is_chat = bool(rated.get("chat", vec.is_chat)) and vec.is_chat
                sk = rated.get("skills")
                if isinstance(sk, dict):
                    vec.reasoning = float(sk.get("reasoning", vec.reasoning))
                    vec.coding = float(sk.get("coding", vec.coding))
                    vec.vision = float(sk.get("vision", vec.vision))
                    vec.tool_use = float(sk.get("agent", vec.tool_use))
                    vec.writing = float(sk.get("writing", vec.writing))
                    vec.fast = float(sk.get("speed", vec.fast))
                    vec.rated_skills = True
                measured = rated.get("measured")
                if isinstance(measured, dict):   # 之前實測過的事實（Ollama 現在沒開也記得）
                    if measured.get("vision") is False:
                        vec.vision = 0.0
                    elif measured.get("vision") is True:
                        vec.vision = max(vec.vision, 0.7)
                    if measured.get("tools") is False:
                        vec.tool_use = min(vec.tool_use, 0.05)
        except Exception:
            pass
        # 實測事實（本機 /api/show、實際呼叫回報不支援工具）優先於 AI 的印象
        if isinstance(local_prof, dict):
            if local_prof.get("vision") is True:
                vec.vision = max(vec.vision, 0.8)
            elif local_prof.get("vision") is False:
                vec.vision = 0.0
            if local_prof.get("tools") is False:
                vec.tool_use = min(vec.tool_use, 0.05)
        if no_tools:
            vec.tool_use = min(vec.tool_use, 0.3)
        return vec

    def classify_model(self, model_id: str) -> Dict[str, bool]:
        """回傳模型四大核心能力布林字典（相容既有介面，內部由結構化能力自省器驅動）。"""
        return self.inspect_capability_vector(model_id).as_bool_flags()

    def infer_task_type(
        self,
        messages: List[Dict[str, Any]],
        has_image: bool = False,
        explicit_type: Optional[str] = None,
    ) -> str:
        """任務類型：vision | reasoning | coding | agent | writing | fast | general。

        語意由規劃 AI 直接理解後給（explicit_type）；路由器自己不猜。
        只有「這一輪有圖片」這種客觀事實會直接決定 vision；其餘沒給就當 general。"""
        if has_image:
            return "vision"
        t = (explicit_type or "").strip().lower()
        return t if t in TASK_TYPES else "general"

    def _compute_utility(
        self,
        item: Dict[str, Any],
        vec: CapabilityVector,
        task_type: str,
        has_image: bool,
        difficulty: str,
        level: Optional[int] = None,
        category: str = "",
        stats: Optional[Dict[str, Any]] = None,
    ) -> float:
        local = self.is_local_item(item)
        fid = item.get("full_id") or ""
        lv = level_from_difficulty(difficulty, level)
        gap = vec.fit(task_type) - LEVEL_NEED[lv]   # 用「這類任務」的實力對門檻，不只看綜合分
        score = 0.0

        # 1. 難度分工（主軸）：實力不足重扣；實力過剩小扣（簡單事不佔用旗艦，省時間與額度）
        score += 60.0 - gap * 25.0 if gap >= 0 else 60.0 + gap * 160.0
        if lv == 1:
            score += vec.fast * 20.0           # 簡單：回得快最重要
        elif lv == 4:
            score += vec.reasoning * 20.0      # 高難：推理能力最重要
        if lv >= 3:
            score += vec.tool_use * 8.0        # 複雜任務多半要連續呼叫工具

        # 2. 本機：一般以下且實力夠時優先（資料不外傳、零成本）；複雜以上交給雲端
        if local:
            if lv <= 2 and gap >= -0.05:
                score += 20.0
            elif lv == 3:
                score -= 5.0
            elif lv >= 4:
                score -= 15.0

        # 3. 任務類型（規劃 AI 判斷）的能力吻合度
        if has_image or task_type == "vision":
            score += vec.vision * 30.0
            if vec.vision < 0.5:
                score -= 120.0                 # 看不懂圖的模型不能接圖片任務
        elif task_type == "reasoning":
            score += vec.reasoning * 15.0
        elif task_type == "coding":
            score += vec.coding * 15.0
        elif task_type == "agent":
            score += vec.tool_use * 15.0
            if vec.tool_use < 0.3:
                score -= 60.0                  # 不會呼叫工具的模型不能接操作電腦的任務
        elif task_type == "writing":
            score += vec.writing * 15.0
        elif task_type == "fast":
            score += vec.fast * 15.0

        # 4. 實戰戰績：有上限的微調（同類別優先），蓋不過分工
        score += EmpiricalPerformanceEstimator.score_bonus(fid, task_type, category, stats=stats)
        return round(score, 3)

    def _strict_target(self, catalog: List[Dict[str, Any]], preferred: str) -> Optional[Dict[str, Any]]:
        target = next((m for m in catalog if m["full_id"] == preferred or m["model_id"] == preferred), None)
        if target is None and ":" in preferred:
            prov_id, mod_id = preferred.split(":", 1)
            conn = self.api_manager.get_connection(preferred) or {}
            target = {
                "provider_id": prov_id,
                "provider_name": prov_id,
                "model_id": mod_id,
                "full_id": preferred,
                "display_name": f"[{prov_id}] {mod_id}",
                "protocol": conn.get("protocol", "openai"),
                "base_url": conn.get("base_url", "http://127.0.0.1:11434/v1" if "ollama" in prov_id.lower() else ""),
                "has_key": bool(conn.get("api_key")),
            }
        return target

    def resolve_candidates(
        self,
        task_type: str = "general",
        has_image: bool = False,
        preferred: Optional[str] = None,
        difficulty: str = "LOCAL_CAPABLE",
        level: Optional[int] = None,
        category: str = "",
        max_candidates: int = 8,
        soft_preferred: str = "",
    ) -> List[Dict[str, Any]]:
        """生成有序候選模型清單。

        - 使用者指定模型：嚴格鎖定只用那一個（不偷換）。
        - 自動模式：依「難度分工 → 任務類型吻合 → 戰績微調」排序；冷卻中的排後面；最多 max_candidates 個，
          避免全部失敗時一路試幾百個模型。"""
        catalog = self.api_manager.get_models_catalog()
        lv = level_from_difficulty(difficulty, level)
        task_type = "vision" if has_image else (task_type if task_type in TASK_TYPES else "general")
        pref = (preferred or "").strip()

        def make(item: Dict[str, Any], reason: str, vec: Optional[CapabilityVector] = None,
                 strict: bool = False) -> Dict[str, Any]:
            v = vec or self.inspect_capability_vector(item["model_id"], base_url=item.get("base_url", ""),
                                                      full_id=item["full_id"])
            return {
                "item": item,
                "connection": self.api_manager.get_connection(item["full_id"]),
                "capabilities": v.as_bool_flags(),
                "capability_vector": v,
                "routing_reason": reason,
                "task_type": task_type,
                "difficulty": difficulty,
                "difficulty_level": lv,
                "strict_locked": strict,
            }

        # ★ 使用者指定模型 → 嚴格鎖定
        if pref and pref not in ("auto", "auto_router", "default"):
            target = self._strict_target(catalog, pref)
            if target is not None:
                return [make(target, f"🔒 使用者指定模型：{target['display_name']}", strict=True)]

        # ★ 自動模式 → 難度分工
        pool = [m for m in catalog if m.get("has_key")] or list(catalog)
        try:  # 額度用完、還沒到恢復時間的模型／服務商先不排（全部都在暫停時才保留當最後手段）
            from . import quota_cooldown as _qc
            pool = [m for m in pool if _qc.is_available(m["full_id"])] or pool
        except Exception:
            pass
        vecs = [(m, self.inspect_capability_vector(m["model_id"], base_url=m.get("base_url", ""),
                                                   full_id=m["full_id"])) for m in pool]
        vecs = [(m, v) for m, v in vecs if v.is_chat] or vecs   # 嵌入／OCR／語音／生圖等不分派
        try:
            from core import model_self_profile as msp
            stats = msp.load_stats()
        except Exception:
            stats = {}

        scored: List[Tuple[float, int, Dict[str, Any], CapabilityVector]] = []
        for idx, (m, v) in enumerate(vecs):
            s = self._compute_utility(m, v, task_type, has_image, difficulty, level=lv, category=category, stats=stats)
            scored.append((s, idx, m, v))
        scored.sort(key=lambda t: (-t[0], t[1]))

        tag = f"🧭 難度分工（{LEVEL_LABELS[lv]}・{TASK_TYPE_LABELS.get(task_type, '🛡️ 一般')}）"
        candidates = [make(m, f"{tag} -> [{m['display_name']}]", vec=v) for _s, _i, m, v in scored]

        healthy = [c for c in candidates if self.is_node_healthy(c["item"]["full_id"])]
        cooling = [c for c in candidates if not self.is_node_healthy(c["item"]["full_id"])]
        for c in cooling:
            c["routing_reason"] = f"⏳ 最近失敗、冷卻中 | {c['routing_reason']}"
        ordered = healthy + cooling
        # 團隊分派的模型（core/team_roster）：排第一，但不鎖死——失敗照常換下一個候選
        soft = (soft_preferred or "").strip()
        if soft:
            hit = next((c for c in ordered if c["item"]["full_id"] == soft), None)
            if hit is not None and self.is_node_healthy(soft):
                ordered.remove(hit)
                hit["routing_reason"] = f"👥 團隊分派 | {hit['routing_reason']}"
                ordered.insert(0, hit)
        return ordered[:max(1, int(max_candidates))] if max_candidates else ordered

    def log_routing_event(self, event: Dict[str, Any]) -> None:
        self.routing_logs.append(event)
        if len(self.routing_logs) > 100:
            self.routing_logs.pop(0)
