# -*- coding: utf-8 -*-
"""
Syntra 星樞 · 尺寸受限之智慧模型選擇彈窗 (ModelSelectorPopup)

模組化 OOP 架構（嚴格遵循單一職責與依賴反轉，零寫死模型清單）：
1. `CapabilityBadge` / `ModelOptionEntry` / `FuzzyMatchResult`：不可變領域值物件 (Value Objects)。
2. `IModelMetadataResolver` & `DefaultModelMetadataResolver`：結合 `ModelCapabilityIntrospector`、
   快取本機探測與歷史實戰紀錄 (`model_self_profile`)，動態推導模型能力徽章、適用情境提示與非對話端點警示。
3. `FuzzyModelMatcher`：支援多關鍵字、分隔符無關子字串、字元子序列匹配 (Subsequence) + 邊界加成、
   語意能力標籤檢索（視覺／推理／代碼／高速／本機）與雙字元組容錯比對，並回傳匹配字元索引供高亮繪製。
4. `ModelItemDelegate`：零 Widget 配置開銷之 `QPainter` 自繪委派，呈現品牌向量圖示、關鍵字高亮與能力膠囊標籤。
5. `ModelSelectorPopup`：嚴格限制寬高之單欄捲動彈窗 (`Qt.Popup`)，整合即時搜尋、分類快篩與底部動態提示卡。
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

from PyQt5.QtCore import QEvent, QModelIndex, QPoint, QRect, QRectF, QSize, Qt, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QIcon,
    QKeyEvent,
    QPainter,
    QPen,
    QPixmap,
)
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from core.model_router import CapabilityVector, ModelCapabilityIntrospector, ModelRouter
from ui.model_icons import _draw_brand_qimage, resolve_model_brand

_NON_ALNUM_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9.]+")

# 結構化專用模態詞元（用來動態提示非一般純對話端點，不綁定特定廠商型號版本）
_EMBEDDING_TOKENS = frozenset({"embed", "embedding", "embeddings", "bge", "rerank", "reranker"})
_AUDIO_SPEECH_TOKENS = frozenset({"transcribe", "whisper", "tts", "lyria", "speech", "audio"})
_IMAGE_GEN_TOKENS = frozenset({"imagen", "flux", "sdxl", "dalle"})
_REALTIME_TOKENS = frozenset({"live", "realtime"})
_RESEARCH_TOKENS = frozenset({"research"})


@dataclass(frozen=True)
class CapabilityBadge:
    """單枚能力或狀態提示膠囊徽章。"""
    key: str
    label: str
    fg_hex: str
    bg_hex: str
    border_hex: str


@dataclass(frozen=True)
class ModelOptionEntry:
    """單一可選模型或路由策略之領域實體。"""
    full_id: str
    model_id: str
    short_name: str
    provider_name: str
    display_name: str
    has_key: bool
    is_local: bool
    is_pinned_special: bool
    brand: str
    capabilities: Dict[str, bool]
    badges: Tuple[CapabilityBadge, ...]
    summary_line: str
    hint_title: str
    hint_body: str
    warning_text: str
    search_corpus: str


@dataclass(frozen=True)
class FuzzyMatchResult:
    """模糊搜尋評分與字元高亮座標結果。"""
    entry: ModelOptionEntry
    score: float
    matched_indices: Tuple[int, ...] = ()


class IModelMetadataResolver(Protocol):
    """模型能力與提示中繼資料解析介面。"""

    def resolve_catalog(
        self,
        catalog: Sequence[Dict[str, Any]],
        *,
        include_auto_router: bool = True,
        follow_global_label: Optional[str] = None,
    ) -> List[ModelOptionEntry]:
        ...


class BadgeFactory:
    """統一管理能力徽章配色與語意規格。"""

    @staticmethod
    def auto_router() -> CapabilityBadge:
        return CapabilityBadge("auto", "動態分流", "#38bdf8", "#0c2d48", "#0284c7")

    @staticmethod
    def follow_global() -> CapabilityBadge:
        return CapabilityBadge("follow", "同步全域", "#a78bfa", "#231942", "#7c3aed")

    @staticmethod
    def local() -> CapabilityBadge:
        return CapabilityBadge("local", "🏠本機", "#34d399", "#092e26", "#059669")

    @staticmethod
    def vision() -> CapabilityBadge:
        return CapabilityBadge("vision", "👁️視覺", "#60a5fa", "#132644", "#2563eb")

    @staticmethod
    def reasoning() -> CapabilityBadge:
        return CapabilityBadge("reasoning", "🧠推理", "#c084fc", "#281845", "#9333ea")

    @staticmethod
    def coding() -> CapabilityBadge:
        return CapabilityBadge("coding", "💻代碼", "#38bdf8", "#0f293d", "#0284c7")

    @staticmethod
    def fast() -> CapabilityBadge:
        return CapabilityBadge("fast", "⚡高速", "#fbbf24", "#332409", "#d97706")

    @staticmethod
    def image_gen() -> CapabilityBadge:
        return CapabilityBadge("image_gen", "🎨生圖", "#f472b6", "#38152c", "#db2777")

    @staticmethod
    def realtime() -> CapabilityBadge:
        return CapabilityBadge("realtime", "🎙️即時", "#2dd4bf", "#0b2e2d", "#0d9488")

    @staticmethod
    def warning(label: str) -> CapabilityBadge:
        return CapabilityBadge("warn", label, "#fbbf24", "#3b2308", "#d97706")

    @staticmethod
    def no_key() -> CapabilityBadge:
        return CapabilityBadge("no_key", "🔑未設金鑰", "#94a3b8", "#1e293b", "#475569")


class DefaultModelMetadataResolver:
    """
    動態模型能力與提示解析器：
    整合結構語彙自省、非阻塞快取探測與實戰勝率統計，完全不寫死特定模型清單。
    """

    DEFAULT_PRESETS: Tuple[Tuple[str, str, str], ...] = (
        ("gemini-2.5-flash", "Gemini 2.5 Flash", "Google Gemini"),
        ("gemini-2.5-pro", "Gemini 2.5 Pro", "Google Gemini"),
        ("gpt-4o", "GPT-4o", "OpenAI"),
        ("claude-3-7-sonnet", "Claude 3.7 Sonnet", "Anthropic"),
        ("deepseek-chat", "DeepSeek V3", "DeepSeek"),
    )

    def resolve_catalog(
        self,
        catalog: Sequence[Dict[str, Any]],
        *,
        include_auto_router: bool = True,
        follow_global_label: Optional[str] = None,
    ) -> List[ModelOptionEntry]:
        stats_map = self._load_empirical_stats_safe()
        no_tools_set = self._load_no_native_tools_safe()
        entries: List[ModelOptionEntry] = []

        if follow_global_label is not None:
            entries.append(self._build_follow_global_entry(follow_global_label))

        if include_auto_router:
            ready_cnt = sum(1 for m in catalog if m.get("has_key"))
            entries.append(self._build_auto_router_entry(len(catalog), ready_cnt))

        source_items = list(catalog) if catalog else self._build_fallback_preset_dicts()
        for raw in source_items:
            entries.append(self._build_model_entry(raw, stats_map, no_tools_set))
        return entries

    @staticmethod
    def strip_model_prefix(model_id: str) -> str:
        clean = (model_id or "").strip()
        if clean.lower().startswith("models/"):
            return clean[7:]
        return clean

    @classmethod
    def format_compact_button_label(
        cls,
        entry: Optional[ModelOptionEntry],
        fallback_id: str = "",
        max_chars: int = 26,
    ) -> str:
        if entry is None:
            if not fallback_id or fallback_id == "auto_router":
                return "🤖 智慧自動路由 ▾"
            raw_short = cls.strip_model_prefix(fallback_id.split(":", 1)[-1])
            if len(raw_short) > max_chars:
                raw_short = raw_short[: max_chars - 1] + "…"
            return f"🟢 {raw_short} ▾"
        if entry.full_id == "auto_router":
            return "🤖 智慧自動路由 ▾"
        prefix = "🏠" if entry.is_local else ("🟢" if entry.has_key else "⚪")
        name = entry.short_name or cls.strip_model_prefix(fallback_id)
        if len(name) > max_chars:
            name = name[: max_chars - 1] + "…"
        return f"{prefix} {name} ▾"

    def _build_follow_global_entry(self, label_detail: str) -> ModelOptionEntry:
        subtitle = label_detail.strip() or "自動跟隨主視窗底部目前選定的全域模型或智慧路由"
        return ModelOptionEntry(
            full_id="__follow_global__",
            model_id="__follow_global__",
            short_name="跟隨全域設定",
            provider_name="Syntra 多代理協作",
            display_name="🔗 跟隨全域設定",
            has_key=True,
            is_local=False,
            is_pinned_special=True,
            brand="syntra_auto",
            capabilities={"vision": True, "reasoning": True, "coding": True, "fast": True, "local": False, "chat_ready": True},
            badges=(BadgeFactory.follow_global(),),
            summary_line=subtitle,
            hint_title="🔗 跟隨全域設定 (Follow Global Model)",
            hint_body="此代理不單獨鎖定模型，將即時同步使用主對話框目前選取的模型或智慧自動路由策略。",
            warning_text="",
            search_corpus="跟隨全域設定 follow global sync default 預設 同步",
        )

    def _build_auto_router_entry(self, total_count: int, ready_count: int) -> ModelOptionEntry:
        pool_desc = (
            f"目前已就緒 {ready_count} / {total_count} 個模型端點"
            if total_count > 0
            else "尚未偵測到自訂金鑰，將使用預設連線配置"
        )
        return ModelOptionEntry(
            full_id="auto_router",
            model_id="auto_router",
            short_name="智慧自動路由 (Auto Router)",
            provider_name="Syntra 動態調度核心",
            display_name="🤖 智慧自動路由 (動態分配視覺/推理/代碼)",
            has_key=True,
            is_local=False,
            is_pinned_special=True,
            brand="syntra_auto",
            capabilities={"vision": True, "reasoning": True, "coding": True, "fast": True, "local": True, "chat_ready": True},
            badges=(BadgeFactory.auto_router(),),
            summary_line=f"依任務複雜度 (L1~L4)、視覺看圖與代碼需求自動匹配最佳模型 · {pool_desc}",
            hint_title="🤖 智慧自動路由 (動態分配視覺 / 推理 / 代碼 / 本機優先)",
            hint_body=(
                f"{pool_desc}。系統會即時分析提示詞語意、圖片附件與工具需求，自動挑選最適合的模型；"
                "若單一節點發生逾時或配額滿載，將無感切換健康備援節點。"
            ),
            warning_text="",
            search_corpus="auto_router auto 智慧自動路由 自動分流 動態分配 視覺 推理 代碼 預設 推薦 smart router",
        )

    def _build_fallback_preset_dicts(self) -> List[Dict[str, Any]]:
        return [
            {
                "full_id": pid,
                "provider_id": prov.lower().replace(" ", "_"),
                "provider_name": prov,
                "model_id": pid,
                "display_name": f"{prov} · {pname}",
                "has_key": False,
                "base_url": "",
                "protocol": "openai",
            }
            for pid, pname, prov in self.DEFAULT_PRESETS
        ]

    def _build_model_entry(
        self,
        raw: Dict[str, Any],
        stats_map: Dict[str, Any],
        no_tools_set: set,
    ) -> ModelOptionEntry:
        full_id = str(raw.get("full_id") or raw.get("model_id") or "")
        model_id = str(raw.get("model_id") or full_id)
        short_name = self.strip_model_prefix(model_id)
        provider_name = str(raw.get("provider_name") or raw.get("provider_id") or "外部端點")
        display_name = str(raw.get("display_name") or f"{provider_name} · {model_id}")
        has_key = bool(raw.get("has_key", False))
        base_url = str(raw.get("base_url") or "")
        is_local = ModelRouter.is_local_item(raw)

        cached_local = self._peek_cached_local_profile(base_url, model_id) if is_local else None
        known_no_tools = (full_id in no_tools_set) or (model_id in no_tools_set)
        vec = ModelCapabilityIntrospector.inspect(
            model_id,
            extra_vision_seeds=ModelRouter.VISION_KEYWORDS,
            extra_reasoning_seeds=ModelRouter.REASONING_KEYWORDS,
            extra_coding_seeds=ModelRouter.CODING_KEYWORDS,
            extra_fast_seeds=ModelRouter.FAST_KEYWORDS,
            local_profile=cached_local,
            known_no_native_tools=known_no_tools,
        )
        flags = vec.as_bool_flags()
        special_kind, warning_text = self._detect_special_modality(short_name, has_key, known_no_tools, cached_local)
        chat_ready = special_kind not in ("embedding", "audio_only", "image_only")

        badges = self._compose_badges(
            flags=flags,
            is_local=is_local,
            has_key=has_key,
            special_kind=special_kind,
        )
        summary_line = self._compose_summary_line(provider_name, vec, flags, is_local, special_kind)
        hint_body = self._compose_hint_body(
            vec=vec,
            flags=flags,
            is_local=is_local,
            has_key=has_key,
            special_kind=special_kind,
            warning_text=warning_text,
            empirical=stats_map.get(full_id),
            cached_local=cached_local,
        )
        brand = resolve_model_brand(
            model_id=model_id,
            is_local=is_local,
            provider_info={"name": provider_name, "base_url": base_url},
        )
        search_corpus = self._compose_search_corpus(
            short_name=short_name,
            model_id=model_id,
            provider_name=provider_name,
            full_id=full_id,
            flags=flags,
            is_local=is_local,
            special_kind=special_kind,
        )
        status_dot = "🏠" if is_local else ("🟢" if has_key else "⚪")
        return ModelOptionEntry(
            full_id=full_id,
            model_id=model_id,
            short_name=short_name,
            provider_name=provider_name,
            display_name=display_name,
            has_key=has_key,
            is_local=is_local,
            is_pinned_special=False,
            brand=brand,
            capabilities={
                "vision": bool(flags["vision"] and chat_ready),
                "reasoning": bool(flags["reasoning"] and chat_ready),
                "coding": bool(flags["coding"] and chat_ready),
                "fast": bool(flags["fast"] and chat_ready),
                "local": is_local,
                "chat_ready": chat_ready,
            },
            badges=badges,
            summary_line=summary_line,
            hint_title=f"{status_dot} {provider_name} · {model_id}",
            hint_body=hint_body,
            warning_text=warning_text,
            search_corpus=search_corpus,
        )

    @staticmethod
    def _detect_special_modality(
        short_name: str,
        has_key: bool,
        known_no_tools: bool,
        cached_local: Optional[Dict[str, Any]],
    ) -> Tuple[str, str]:
        low = short_name.lower()
        tokens = set(t for t in _TOKEN_SPLIT_RE.split(low) if t)

        if tokens & _EMBEDDING_TOKENS:
            return (
                "embedding",
                "⚠️ 此為向量嵌入 (Embedding/Rerank) 專用端點，不支援一般聊天對話與工具操作。",
            )
        if (tokens & _AUDIO_SPEECH_TOKENS) and not (tokens & {"omni", "chat"}):
            return (
                "audio_only",
                "⚠️ 此為語音轉寫／音訊生成專用模型，一般任務建議改選標準對話模型或智慧自動路由。",
            )
        if tokens & _IMAGE_GEN_TOKENS:
            return (
                "image_only",
                "⚠️ 此為純影像生成專用模型，一般對話與程式碼任務建議選用標準多模態模型。",
            )
        if "image" in tokens:
            warn = "" if has_key else "🔑 尚未設定此供應商金鑰，請點擊下方按鈕完成設定。"
            return ("image_multimodal", warn)
        if tokens & _REALTIME_TOKENS:
            warn = "" if has_key else "🔑 尚未設定此供應商金鑰，請點擊下方按鈕完成設定。"
            return ("realtime", warn)
        if tokens & _RESEARCH_TOKENS:
            warn = "" if has_key else "🔑 尚未設定此供應商金鑰，請點擊下方按鈕完成設定。"
            return ("research", warn)

        if not has_key:
            return ("", "🔑 尚未設定此供應商 API 金鑰 — 點擊下方「API 設定與金鑰管理」即可配置。")
        if isinstance(cached_local, dict) and cached_local.get("tools") is False:
            return ("", "🔧 本機探測顯示此模型不支援原生 Tool Call，系統將自動改以文字格式解析工具指令。")
        if known_no_tools:
            return ("", "🔧 實測紀錄顯示此端點不支援原生工具呼叫，系統會自動啟用文字指令相容模式。")
        return ("", "")

    @staticmethod
    def _compose_badges(
        *,
        flags: Dict[str, bool],
        is_local: bool,
        has_key: bool,
        special_kind: str,
    ) -> Tuple[CapabilityBadge, ...]:
        out: List[CapabilityBadge] = []
        if is_local:
            out.append(BadgeFactory.local())
        if not has_key and not is_local:
            out.append(BadgeFactory.no_key())

        if special_kind == "embedding":
            out.append(BadgeFactory.warning("⚠️嵌入專用"))
            return tuple(out[:3])
        if special_kind == "audio_only":
            out.append(BadgeFactory.warning("🎵語音/音訊"))
            return tuple(out[:3])
        if special_kind == "image_only":
            out.append(BadgeFactory.image_gen())
            return tuple(out[:3])
        if special_kind == "image_multimodal":
            out.append(BadgeFactory.image_gen())
        elif special_kind == "realtime":
            out.append(BadgeFactory.realtime())

        if flags.get("reasoning"):
            out.append(BadgeFactory.reasoning())
        if flags.get("coding") and len(out) < 3:
            out.append(BadgeFactory.coding())
        if flags.get("vision") and len(out) < 3:
            out.append(BadgeFactory.vision())
        if flags.get("fast") and len(out) < 3:
            out.append(BadgeFactory.fast())
        return tuple(out[:3])

    @staticmethod
    def _compose_summary_line(
        provider_name: str,
        vec: CapabilityVector,
        flags: Dict[str, bool],
        is_local: bool,
        special_kind: str,
    ) -> str:
        traits: List[str] = []
        if vec.param_billions is not None:
            pb = int(vec.param_billions) if vec.param_billions.is_integer() else vec.param_billions
            traits.append(f"{pb}B 參數")

        if special_kind == "embedding":
            traits.append("向量檢索嵌入專用（非對話模型）")
        elif special_kind == "audio_only":
            traits.append("語音轉寫／音訊生成專用端點")
        elif special_kind == "image_only":
            traits.append("純影像生成專用端點")
        elif special_kind == "image_multimodal":
            traits.append("支援影像生成與視覺多模態")
        elif special_kind == "realtime":
            traits.append("低延遲即時互動串流")
        elif special_kind == "research":
            traits.append("長程深度研究與多步檢索")
        else:
            if flags.get("reasoning") and flags.get("coding"):
                traits.append("深度推理與程式研發")
            elif flags.get("reasoning"):
                traits.append("複雜邏輯與深度推理")
            elif flags.get("coding"):
                traits.append("程式碼生成與重構")
            if flags.get("fast"):
                traits.append("低延遲高速回應")
            elif flags.get("vision") and not traits:
                traits.append("多模態圖片理解")

        if not traits:
            traits.append("本機離線推理" if is_local else "通用對話與任務處理")
        return f"{provider_name} · {' / '.join(traits[:2])}"

    @staticmethod
    def _compose_hint_body(
        *,
        vec: CapabilityVector,
        flags: Dict[str, bool],
        is_local: bool,
        has_key: bool,
        special_kind: str,
        warning_text: str,
        empirical: Optional[Dict[str, Any]],
        cached_local: Optional[Dict[str, Any]],
    ) -> str:
        parts: List[str] = []
        if warning_text:
            parts.append(warning_text)

        if special_kind not in ("embedding", "audio_only", "image_only"):
            strengths: List[str] = []
            if flags.get("vision"):
                strengths.append("看圖理解")
            if flags.get("reasoning"):
                strengths.append("複雜推理")
            if flags.get("coding"):
                strengths.append("程式設計")
            if flags.get("fast"):
                strengths.append("極速輕量")
            if strengths:
                parts.append("擅長：" + "、".join(strengths))
            if is_local:
                ctx_str = ""
                if isinstance(cached_local, dict) and cached_local.get("context"):
                    ctx_str = f"（上下文約 {int(cached_local['context']) // 1000}K）"
                parts.append(f"🏠 本機執行零外傳{ctx_str}")
            elif has_key:
                parts.append("☁️ 雲端金鑰就緒（鎖定後將專責執行所有回合）")

        if isinstance(empirical, dict):
            cats = empirical.get("categories") or {}
            ok_cnt = sum(int(v.get("ok") or 0) for v in cats.values() if isinstance(v, dict))
            fail_cnt = sum(int(v.get("fail") or 0) for v in cats.values() if isinstance(v, dict))
            total = ok_cnt + fail_cnt
            if total > 0:
                rate = int(round(ok_cnt * 100.0 / total))
                parts.append(f"📊 歷史實戰 {total} 輪 · 成功率 {rate}%")

        return " ｜ ".join(parts) if parts else "點擊即可切換並鎖定使用此模型。"

    @staticmethod
    def _compose_search_corpus(
        *,
        short_name: str,
        model_id: str,
        provider_name: str,
        full_id: str,
        flags: Dict[str, bool],
        is_local: bool,
        special_kind: str,
    ) -> str:
        tags = [short_name.lower(), model_id.lower(), provider_name.lower(), full_id.lower()]
        if is_local:
            tags.append("local ollama 本機 本地 離線 私密")
        else:
            tags.append("cloud 雲端 api")
        if flags.get("vision"):
            tags.append("vision multimodal 視覺 看圖 圖片 多模態")
        if flags.get("reasoning"):
            tags.append("reasoning thinking 推理 思考 深度 邏輯")
        if flags.get("coding"):
            tags.append("coding code coder 代碼 程式 寫扣 開發")
        if flags.get("fast"):
            tags.append("fast flash lite Quick 高速 輕量 極速 快")
        if special_kind == "embedding":
            tags.append("embedding 嵌入 向量")
        elif special_kind == "audio_only":
            tags.append("audio speech 語音 音訊 轉寫")
        elif special_kind in ("image_only", "image_multimodal"):
            tags.append("image 生圖 繪圖 影像")
        return " ".join(tags)

    @staticmethod
    def _peek_cached_local_profile(base_url: str, model_id: str) -> Optional[Dict[str, Any]]:
        """僅讀取記憶體已暖機之本機模型快取，絕不在開選單時發起網路阻塞請求。"""
        try:
            from core import local_model_profile as lmp
            key = f"{lmp._ollama_root(base_url)}|{model_id}"
            return lmp._CACHE.get(key)
        except Exception:
            return None

    @staticmethod
    def _load_empirical_stats_safe() -> Dict[str, Any]:
        try:
            from core import model_self_profile as msp
            return msp.load_stats()
        except Exception:
            return {}

    @staticmethod
    def _load_no_native_tools_safe() -> set:
        try:
            from core.llm_client import llm_client
            return set(getattr(llm_client, "no_native_tools", set()) or set())
        except Exception:
            return set()


class FuzzyModelMatcher:
    """
    高效能多策略模糊搜尋引擎：
    同時支援多詞元 AND 交集、忽略分隔符子字串、字元子序列對齊高亮、語意能力別名與拼字容錯。
    """

    def filter_and_rank(
        self,
        entries: Sequence[ModelOptionEntry],
        query: str = "",
        category_filter: str = "all",
    ) -> List[FuzzyMatchResult]:
        cat = (category_filter or "all").strip().lower()
        pool = [e for e in entries if self._passes_category(e, cat)]

        raw_q = (query or "").strip().lower()
        if not raw_q:
            return [FuzzyMatchResult(entry=e, score=0.0, matched_indices=()) for e in pool]

        tokens = [t for t in raw_q.split() if t]
        scored: List[Tuple[float, int, FuzzyMatchResult]] = []

        for order_idx, entry in enumerate(pool):
            res = self._match_entry(entry, tokens)
            if res is not None:
                scored.append((res.score, -order_idx, res))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored]

    @staticmethod
    def _passes_category(entry: ModelOptionEntry, category: str) -> bool:
        if category in ("", "all"):
            return True
        if entry.is_pinned_special:
            return False
        return bool(entry.capabilities.get(category, False))

    def _match_entry(
        self,
        entry: ModelOptionEntry,
        tokens: Sequence[str],
    ) -> Optional[FuzzyMatchResult]:
        total_score = 0.0
        highlight_set: set[int] = set()
        short_low = entry.short_name.lower()

        for tok in tokens:
            tok_score, tok_indices = self._score_single_token(tok, short_low, entry)
            if tok_score <= 0.0:
                return None
            total_score += tok_score
            highlight_set.update(tok_indices)

        if entry.is_pinned_special:
            total_score += 12.0
        elif entry.has_key:
            total_score += 8.0
        if entry.capabilities.get("chat_ready", True):
            total_score += 5.0

        return FuzzyMatchResult(
            entry=entry,
            score=round(total_score, 3),
            matched_indices=tuple(sorted(i for i in highlight_set if 0 <= i < len(entry.short_name))),
        )

    def _score_single_token(
        self,
        tok: str,
        short_low: str,
        entry: ModelOptionEntry,
    ) -> Tuple[float, Tuple[int, ...]]:
        # 1. 模型短名稱直接子字串匹配（最高優先）
        pos = short_low.find(tok)
        if pos >= 0:
            boundary_bonus = 35.0 if (pos == 0 or not short_low[pos - 1].isalnum()) else 0.0
            exact_bonus = 40.0 if short_low == tok else 0.0
            tightness = min(20.0, 20.0 * len(tok) / max(1, len(short_low)))
            indices = tuple(range(pos, pos + len(tok)))
            return (130.0 + boundary_bonus + exact_bonus + tightness, indices)

        # 2. 忽略連字號／小數點／斜線之緊湊子字串匹配（例如 "gemini35" 命中 "gemini-3.5-flash"）
        compact_tok = _NON_ALNUM_RE.sub("", tok)
        if len(compact_tok) >= 2:
            compact_chars: List[str] = []
            orig_map: List[int] = []
            for idx, ch in enumerate(short_low):
                if ch.isalnum() or "\u4e00" <= ch <= "\u9fff":
                    compact_chars.append(ch)
                    orig_map.append(idx)
            compact_short = "".join(compact_chars)
            c_pos = compact_short.find(compact_tok)
            if c_pos >= 0:
                mapped = tuple(orig_map[c_pos : c_pos + len(compact_tok)])
                b_bonus = 24.0 if c_pos == 0 else 0.0
                return (102.0 + b_bonus, mapped)

        # 3. 供應商或語意能力語料庫子字串匹配（如 "視覺"、"推理"、"本地"、"openrouter"）
        if tok in entry.search_corpus:
            prov_bonus = 18.0 if tok in entry.provider_name.lower() else 0.0
            return (86.0 + prov_bonus, ())

        # 4. 結構化字元子序列模糊匹配（如 "gm4c" -> "gemini-4-carbon", "g35fl" -> "gemini-3.5-flash-lite"）
        if len(compact_tok) >= 2:
            sub_score, sub_idx = self._subsequence_match(compact_tok, short_low)
            if sub_score > 0.0:
                return (sub_score, sub_idx)

            disp_score, _ = self._subsequence_match(compact_tok, entry.display_name.lower())
            if disp_score > 0.0:
                return (disp_score * 0.85, ())

        # 5. 雙字元組拼字容錯匹配（如 "gemni" -> "gemini", "clud" -> "claude"）
        if len(compact_tok) >= 4:
            sim = self._best_bigram_dice(compact_tok, entry.search_corpus)
            if sim >= 0.60:
                return (42.0 + sim * 20.0, ())

        return (0.0, ())

    @staticmethod
    def _subsequence_match(pattern: str, text: str) -> Tuple[float, Tuple[int, ...]]:
        """具單字邊界優先權之字元子序列匹配，過濾過度鬆散的跨字元雜訊。"""
        p_len = len(pattern)
        t_len = len(text)
        if p_len == 0 or p_len > t_len:
            return (0.0, ())

        # 優先尋找單字邊界（字首或 '-', '.', '_', '/' 之後）或連續字元
        indices: List[int] = []
        cursor = 0
        for ch in pattern:
            best_pos = -1
            scan = cursor
            while scan < t_len:
                pos = text.find(ch, scan)
                if pos < 0:
                    break
                if best_pos < 0:
                    best_pos = pos
                is_boundary = (pos == 0) or (not text[pos - 1].isalnum())
                is_contiguous = bool(indices and pos == indices[-1] + 1)
                if is_contiguous or is_boundary:
                    best_pos = pos
                    break
                scan = pos + 1
            if best_pos < 0:
                return (0.0, ())
            indices.append(best_pos)
            cursor = best_pos + 1

        span = indices[-1] - indices[0] + 1
        # 若跨度過大且命中邊界數太少，視為偶然雜訊不予錄取
        boundary_hits = sum(
            1 for idx in indices if idx == 0 or not text[idx - 1].isalnum()
        )
        contiguous_hits = sum(
            1 for k in range(1, p_len) if indices[k] == indices[k - 1] + 1
        )
        if span > p_len * 4 + 4 and (boundary_hits + contiguous_hits) < max(2, (p_len + 1) // 2):
            return (0.0, ())

        score = (
            48.0
            + contiguous_hits * 11.0
            + boundary_hits * 12.0
            - max(0, span - p_len) * 1.35
        )
        return (max(18.0, score), tuple(indices))

    @staticmethod
    def _best_bigram_dice(token: str, corpus: str) -> float:
        def _bigrams(s: str) -> set[str]:
            return {s[i : i + 2] for i in range(len(s) - 1)}

        t_bi = _bigrams(token)
        if not t_bi:
            return 0.0
        best = 0.0
        for word in _NON_ALNUM_RE.split(corpus):
            if len(word) < 3 or abs(len(word) - len(token)) > 3:
                continue
            w_bi = _bigrams(word)
            if not w_bi:
                continue
            overlap = len(t_bi & w_bi)
            dice = (2.0 * overlap) / (len(t_bi) + len(w_bi))
            if dice > best:
                best = dice
        return best


class ModelItemDelegate(QStyledItemDelegate):
    """
    高效能模型列自繪委派：
    以單次 `QPainter` 繪製選取勾號、品牌向量圖示、關鍵字字元高亮、供應商摘要與右側能力膠囊。
    """
    ROLE_MATCH_RESULT = Qt.UserRole + 101
    ROLE_IS_ACTIVE = Qt.UserRole + 102
    ROW_HEIGHT = 48

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._hovered_row: int = -1
        self._brand_pixmaps: Dict[str, QPixmap] = {}

    def set_hovered_row(self, row: int) -> None:
        self._hovered_row = row

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        return QSize(option.rect.width(), self.ROW_HEIGHT)

    def _get_brand_pixmap(self, brand: str) -> Optional[QPixmap]:
        if brand in self._brand_pixmaps:
            return self._brand_pixmaps[brand]
        qi = _draw_brand_qimage(brand, size=20, phase=0.0)
        if qi is None:
            return None
        pm = QPixmap.fromImage(qi)
        self._brand_pixmaps[brand] = pm
        return pm

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        res: Optional[FuzzyMatchResult] = index.data(self.ROLE_MATCH_RESULT)
        if res is None:
            super().paint(painter, option, index)
            return

        entry = res.entry
        is_active = bool(index.data(self.ROLE_IS_ACTIVE))
        is_selected = bool(option.state & QStyle.State_Selected)
        is_hovered = (index.row() == self._hovered_row)

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        outer = QRectF(option.rect).adjusted(4.0, 2.0, -4.0, -2.0)
        if is_selected:
            painter.setBrush(QColor("#132f4c"))
            painter.setPen(QPen(QColor("#0284c7"), 1.0))
            painter.drawRoundedRect(outer, 8.0, 8.0)
        elif is_hovered:
            painter.setBrush(QColor(255, 255, 255, 14))
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(outer, 8.0, 8.0)
        elif is_active:
            painter.setBrush(QColor(56, 189, 248, 16))
            painter.setPen(QPen(QColor(56, 189, 248, 60), 1.0))
            painter.drawRoundedRect(outer, 8.0, 8.0)

        # 1. 左側啟用勾號 + 品牌圖示 + 金鑰燈號
        left_x = outer.left() + 8.0
        center_y = outer.center().y()

        if is_active:
            f_chk = QFont(option.font)
            f_chk.setPointSizeF(9.5)
            f_chk.setBold(True)
            painter.setFont(f_chk)
            painter.setPen(QColor("#38bdf8"))
            painter.drawText(QRectF(left_x, outer.top(), 14.0, outer.height()), Qt.AlignVCenter | Qt.AlignCenter, "✓")
        left_x += 16.0

        pm = self._get_brand_pixmap(entry.brand)
        if pm is not None and not pm.isNull():
            painter.drawPixmap(int(left_x), int(center_y - 9.0), 18, 18, pm)
        if not entry.is_pinned_special:
            dot_color = QColor("#34d399") if (entry.has_key or entry.is_local) else QColor("#64748b")
            painter.setPen(QPen(QColor("#141923"), 1.2))
            painter.setBrush(dot_color)
            painter.drawEllipse(QRectF(left_x + 12.5, center_y + 3.0, 6.5, 6.5))
        left_x += 25.0

        # 2. 右側能力膠囊徽章（由右向左排版，保留左側文字空間）
        right_limit = outer.right() - 8.0
        badge_font = QFont(option.font)
        badge_font.setPixelSize(10)
        badge_font.setWeight(QFont.Medium)
        painter.setFont(badge_font)
        bfm = QFontMetrics(badge_font)

        for badge in reversed(entry.badges):
            tw = bfm.horizontalAdvance(badge.label) + 10
            bh = 17.0
            bx = right_limit - tw
            if bx < left_x + 135:
                break
            by = outer.top() + 6.5
            b_rect = QRectF(bx, by, float(tw), bh)
            painter.setBrush(QColor(badge.bg_hex))
            painter.setPen(QPen(QColor(badge.border_hex), 0.9))
            painter.drawRoundedRect(b_rect, 4.5, 4.5)
            painter.setPen(QColor(badge.fg_hex))
            painter.drawText(b_rect, Qt.AlignCenter, badge.label)
            right_limit = bx - 4.0

        # 3. 主標題（支援模糊搜尋匹配字元高亮）
        title_avail_w = max(80, int(right_limit - left_x - 4.0))
        title_font = QFont(option.font)
        title_font.setPixelSize(12)
        title_font.setWeight(QFont.DemiBold)
        painter.setFont(title_font)
        tfm = QFontMetrics(title_font)

        self._draw_highlighted_title(
            painter=painter,
            tfm=tfm,
            text=entry.short_name,
            matched_indices=set(res.matched_indices),
            x=left_x,
            y=outer.top() + 5.0,
            max_w=title_avail_w,
            line_h=18.0,
            base_color=QColor("#f8fafc") if (entry.has_key or entry.is_pinned_special) else QColor("#94a3b8"),
            hi_color=QColor("#38bdf8"),
        )

        # 4. 副標題（供應商與能力一句話摘要）
        sub_font = QFont(option.font)
        sub_font.setPixelSize(10)
        painter.setFont(sub_font)
        sfm = QFontMetrics(sub_font)
        sub_w = max(80, int(outer.right() - 10.0 - left_x))
        elided_sub = sfm.elidedText(entry.summary_line, Qt.ElideRight, sub_w)
        sub_color = QColor("#fbbf24") if (entry.warning_text and not entry.capabilities.get("chat_ready", True)) else (
            QColor("#cbd5e1") if is_selected else QColor("#64748b")
        )
        painter.setPen(sub_color)
        painter.drawText(
            QRectF(left_x, outer.top() + 24.0, float(sub_w), 16.0),
            Qt.AlignVCenter | Qt.AlignLeft,
            elided_sub,
        )

        painter.restore()

    @staticmethod
    def _draw_highlighted_title(
        *,
        painter: QPainter,
        tfm: QFontMetrics,
        text: str,
        matched_indices: set[int],
        x: float,
        y: float,
        max_w: int,
        line_h: float,
        base_color: QColor,
        hi_color: QColor,
    ) -> None:
        elided = tfm.elidedText(text, Qt.ElideRight, max_w)
        if not matched_indices:
            painter.setPen(base_color)
            painter.drawText(QRectF(x, y, float(max_w), line_h), Qt.AlignVCenter | Qt.AlignLeft, elided)
            return

        cur_x = x
        # 分段連續同色字元一併繪製以保留字距與效能
        n = len(elided)
        idx = 0
        while idx < n:
            is_elide_tail = (elided[idx] == "…" and idx == n - 1 and len(elided) < len(text))
            is_hi = (not is_elide_tail) and (idx in matched_indices)
            end = idx + 1
            while end < n:
                next_tail = (elided[end] == "…" and end == n - 1 and len(elided) < len(text))
                next_hi = (not next_tail) and (end in matched_indices)
                if next_hi != is_hi:
                    break
                end += 1
            seg = elided[idx:end]
            seg_w = tfm.horizontalAdvance(seg)
            if is_hi:
                bg_r = QRectF(cur_x - 0.5, y + 2.0, float(seg_w) + 1.0, line_h - 4.0)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(56, 189, 248, 38))
                painter.drawRoundedRect(bg_r, 3.0, 3.0)
                painter.setPen(hi_color)
            else:
                painter.setPen(base_color)
            painter.drawText(QRectF(cur_x, y, float(seg_w + 4), line_h), Qt.AlignVCenter | Qt.AlignLeft, seg)
            cur_x += seg_w
            idx = end


class ModelSelectorPopup(QFrame):
    """
    嚴格限制尺寸之單欄模型選擇彈窗：
    - 固定寬度上限與清單捲動高度上限，徹底杜絕多欄位撐滿整個螢幕。
    - 開啟瞬間自動聚焦模糊搜尋框，支援鍵盤 ↑ / ↓ / PgUp / PgDn / Enter / Esc 全流程無滑鼠操作。
    - 內建分類快篩標籤與底部即時模型能力／戰績／注意事項提示面板。
    """
    sig_model_selected = pyqtSignal(str, str)  # (full_id, display_name)
    sig_open_api_manager = pyqtSignal()

    POPUP_WIDTH = 464
    POPUP_MAX_HEIGHT = 472
    LIST_MAX_HEIGHT = 250

    FILTER_TABS: Tuple[Tuple[str, str, str], ...] = (
        ("all", "全部", "顯示所有模型端點"),
        ("vision", "👁️ 視覺", "僅顯示具備圖片／螢幕視覺理解能力的對話模型"),
        ("reasoning", "🧠 推理", "僅顯示擅長深度邏輯思考與架構規劃的模型"),
        ("coding", "💻 代碼", "僅顯示擅長程式碼撰寫與除錯的模型"),
        ("fast", "⚡ 高速", "僅顯示低延遲、輕量快速的模型"),
        ("local", "🏠 本機", "僅顯示本機離線執行（資料不外傳）的模型"),
    )

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        resolver: Optional[IModelMetadataResolver] = None,
        matcher: Optional[FuzzyModelMatcher] = None,
        title_text: str = "Model · 模型選擇與智慧路由",
        show_api_settings_button: bool = True,
    ):
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self._resolver: IModelMetadataResolver = resolver or DefaultModelMetadataResolver()
        self._matcher: FuzzyModelMatcher = matcher or FuzzyModelMatcher()
        self._all_entries: List[ModelOptionEntry] = []
        self._filtered_results: List[FuzzyMatchResult] = []
        self._current_selected_id: str = "auto_router"
        self._active_category: str = "all"
        self._filter_buttons: Dict[str, QPushButton] = {}

        self._build_ui(title_text=title_text, show_api_settings_button=show_api_settings_button)

    def _build_ui(self, *, title_text: str, show_api_settings_button: bool) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self.shell = QFrame(self)
        self.shell.setObjectName("modelSelectorShell")
        self.shell.setStyleSheet("""
            QFrame#modelSelectorShell {
                background: #141923;
                border: 1px solid #334155;
                border-radius: 12px;
            }
        """)
        outer.addWidget(self.shell)

        root = QVBoxLayout(self.shell)
        root.setContentsMargins(10, 9, 10, 9)
        root.setSpacing(6)

        # 1. 標題列與計數器
        hdr = QHBoxLayout()
        hdr.setContentsMargins(2, 0, 2, 0)
        self.lbl_title = QLabel(title_text)
        self.lbl_title.setStyleSheet("color: #cbd5e1; font-size: 11.5px; font-weight: 600; background: transparent; border: none;")
        hdr.addWidget(self.lbl_title)
        hdr.addStretch(1)

        self.lbl_count = QLabel("")
        self.lbl_count.setStyleSheet("color: #94a3b8; font-size: 11px; background: transparent; border: none;")
        hdr.addWidget(self.lbl_count)
        root.addLayout(hdr)

        # 2. 模糊搜尋輸入框
        self.search_input = QLineEdit(self.shell)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setPlaceholderText("🔍 模糊搜尋名稱、縮寫或能力（如 g35fl、4o、推理、本機）...")
        self.search_input.setFixedHeight(32)
        self.search_input.setStyleSheet("""
            QLineEdit {
                background: #0b0f17;
                border: 1px solid #334155;
                border-radius: 8px;
                padding: 0 10px;
                color: #f1f5f9;
                font-size: 12.5px;
                selection-background-color: #0284c7;
            }
            QLineEdit:focus {
                border: 1px solid #38bdf8;
                background: #0d1320;
            }
        """)
        self.search_input.textChanged.connect(self._on_query_changed)
        self.search_input.installEventFilter(self)
        root.addWidget(self.search_input)

        # 3. 能力快篩膠囊列
        chips_row = QHBoxLayout()
        chips_row.setContentsMargins(0, 0, 0, 0)
        chips_row.setSpacing(4)
        for cat_key, cat_label, cat_tip in self.FILTER_TABS:
            btn = QPushButton(cat_label, self.shell)
            btn.setCheckable(True)
            btn.setChecked(cat_key == "all")
            btn.setFixedHeight(23)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(cat_tip)
            btn.setStyleSheet("""
                QPushButton {
                    background: rgba(255, 255, 255, 0.04);
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    border-radius: 6px;
                    color: #94a3b8;
                    font-size: 11px;
                    padding: 0 7px;
                }
                QPushButton:hover {
                    background: rgba(56, 189, 248, 0.14);
                    color: #e2e8f0;
                }
                QPushButton:checked {
                    background: rgba(2, 132, 199, 0.28);
                    border: 1px solid #38bdf8;
                    color: #f0f9ff;
                    font-weight: 600;
                }
            """)
            btn.clicked.connect(lambda checked, k=cat_key: self._on_category_clicked(k))
            self._filter_buttons[cat_key] = btn
            chips_row.addWidget(btn)
        chips_row.addStretch(1)
        root.addLayout(chips_row)

        # 4. 單欄固定高度上限捲動清單（使用 QStackedWidget 固定高度，搜尋過程零跳動）
        self.list_stack = QStackedWidget(self.shell)
        self.list_stack.setMinimumHeight(110)
        self.list_stack.setMaximumHeight(self.LIST_MAX_HEIGHT)

        self.list_widget = QListWidget(self.list_stack)
        self.list_widget.setUniformItemSizes(True)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list_widget.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.list_widget.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.list_widget.setMouseTracking(True)
        self.list_widget.setFocusPolicy(Qt.NoFocus)
        self.list_widget.setStyleSheet("""
            QListWidget {
                background: transparent;
                border: none;
                outline: none;
            }
            QScrollBar:vertical {
                background: rgba(15, 23, 42, 0.45);
                width: 7px;
                margin: 2px 0;
                border-radius: 3px;
            }
            QScrollBar::handle:vertical {
                background: #334155;
                min-height: 28px;
                border-radius: 3px;
            }
            QScrollBar::handle:vertical:hover {
                background: #475569;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
        """)
        self.delegate = ModelItemDelegate(self.list_widget)
        self.list_widget.setItemDelegate(self.delegate)
        self.list_widget.currentRowChanged.connect(self._on_current_row_changed)
        self.list_widget.itemClicked.connect(self._on_item_activated)
        self.list_widget.viewport().installEventFilter(self)
        self.list_stack.addWidget(self.list_widget)

        # 空搜尋結果友善提示
        self.lbl_empty = QLabel("找不到符合條件的模型\n可嘗試縮短關鍵字、切換上方篩選標籤，或按 Esc 重置搜尋", self.list_stack)
        self.lbl_empty.setAlignment(Qt.AlignCenter)
        self.lbl_empty.setStyleSheet("color: #94a3b8; font-size: 12px; background: transparent; border: none;")
        self.list_stack.addWidget(self.lbl_empty)
        root.addWidget(self.list_stack, 1)

        # 5. 底部即時模型能力與注意事項提示面板
        self.hint_card = QFrame(self.shell)
        self.hint_card.setObjectName("modelHintCard")
        hint_lay = QVBoxLayout(self.hint_card)
        hint_lay.setContentsMargins(9, 6, 9, 6)
        hint_lay.setSpacing(2)

        hint_top = QHBoxLayout()
        hint_top.setContentsMargins(0, 0, 0, 0)
        self.lbl_hint_title = QLabel("", self.hint_card)
        self.lbl_hint_title.setStyleSheet("color: #e2e8f0; font-size: 11px; font-weight: 600; background: transparent; border: none;")
        hint_top.addWidget(self.lbl_hint_title, 1)

        self.lbl_key_guide = QLabel("↑↓ 預覽 · Enter 套用", self.hint_card)
        self.lbl_key_guide.setStyleSheet("color: #94a3b8; font-size: 10px; background: transparent; border: none;")
        hint_top.addWidget(self.lbl_key_guide)
        hint_lay.addLayout(hint_top)

        self.lbl_hint_body = QLabel("", self.hint_card)
        self.lbl_hint_body.setWordWrap(True)
        self.lbl_hint_body.setStyleSheet("color: #94a3b8; font-size: 10.5px; background: transparent; border: none;")
        hint_lay.addWidget(self.lbl_hint_body)
        self._apply_hint_card_style(has_warning=False)
        root.addWidget(self.hint_card)

        # 6. 底部 API 金鑰與用量設定入口
        self.btn_api_settings: Optional[QPushButton] = None
        if show_api_settings_button:
            sep = QFrame(self.shell)
            sep.setFixedHeight(1)
            sep.setStyleSheet("background: #263143; border: none;")
            root.addWidget(sep)

            self.btn_api_settings = QPushButton("⚙️ View Usage / API 設定與金鑰管理...", self.shell)
            self.btn_api_settings.setFixedHeight(28)
            self.btn_api_settings.setCursor(Qt.PointingHandCursor)
            self.btn_api_settings.setStyleSheet("""
                QPushButton {
                    background: transparent;
                    border: none;
                    border-radius: 6px;
                    color: #cbd5e1;
                    font-size: 12px;
                    text-align: left;
                    padding: 0 8px;
                }
                QPushButton:hover {
                    background: #0284c7;
                    color: #ffffff;
                }
            """)
            self.btn_api_settings.clicked.connect(self._on_api_settings_clicked)
            root.addWidget(self.btn_api_settings)

    def _apply_hint_card_style(self, *, has_warning: bool) -> None:
        border_c = "rgba(245, 158, 11, 0.45)" if has_warning else "rgba(56, 189, 248, 0.22)"
        bg_c = "#1c1917" if has_warning else "#0d1320"
        self.hint_card.setStyleSheet(
            f"QFrame#modelHintCard {{ background: {bg_c}; border: 1px solid {border_c}; border-radius: 8px; }}"
        )

    # ================= 公開資料載入與彈出定位 API =================

    def set_catalog(
        self,
        catalog: Sequence[Dict[str, Any]],
        current_selected_id: str = "auto_router",
        *,
        include_auto_router: bool = True,
        follow_global_label: Optional[str] = None,
    ) -> None:
        self._current_selected_id = current_selected_id or "auto_router"
        self._all_entries = self._resolver.resolve_catalog(
            catalog,
            include_auto_router=include_auto_router,
            follow_global_label=follow_global_label,
        )
        self._active_category = "all"
        for k, btn in self._filter_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(k == "all")
            btn.blockSignals(False)
        self.search_input.blockSignals(True)
        self.search_input.clear()
        self.search_input.blockSignals(False)
        self._refresh_filtered_list(scroll_to_active=True)

    def set_entries(self, entries: Sequence[ModelOptionEntry], current_selected_id: str) -> None:
        self._current_selected_id = current_selected_id
        self._all_entries = list(entries)
        self._refresh_filtered_list(scroll_to_active=True)

    def current_entries(self) -> List[ModelOptionEntry]:
        return [r.entry for r in self._filtered_results]

    def popup_anchored_to(self, anchor_widget: QWidget) -> None:
        self._constrain_geometry_for_point(anchor_widget.mapToGlobal(QPoint(0, 0)))
        avail = self._screen_available_rect(anchor_widget.mapToGlobal(QPoint(0, 0)))

        top_left = anchor_widget.mapToGlobal(QPoint(0, 0))
        bottom_left = anchor_widget.mapToGlobal(QPoint(0, anchor_widget.height()))

        # 優先向上彈出（貼齊輸入框工具列上方），若上方空間不足則自動改向下彈出
        above_y = top_left.y() - self.height() - 6
        below_y = bottom_left.y() + 6
        if above_y >= avail.top() + 8 or (top_left.y() - avail.top()) >= (avail.bottom() - bottom_left.y()):
            y = max(avail.top() + 8, above_y)
        else:
            y = min(avail.bottom() - self.height() - 8, below_y)

        x = max(avail.left() + 8, min(top_left.x(), avail.right() - self.width() - 8))
        self.move(x, y)
        self.show()
        self.raise_()
        self.activateWindow()
        self.search_input.setFocus(Qt.PopupFocusReason)

    def popup_at_global_pos(self, global_pos: QPoint) -> None:
        self._constrain_geometry_for_point(global_pos)
        avail = self._screen_available_rect(global_pos)

        x = max(avail.left() + 8, min(global_pos.x(), avail.right() - self.width() - 8))
        if global_pos.y() + self.height() + 8 <= avail.bottom():
            y = max(avail.top() + 8, global_pos.y() + 4)
        else:
            y = max(avail.top() + 8, global_pos.y() - self.height() - 4)

        self.move(x, y)
        self.show()
        self.raise_()
        self.activateWindow()
        self.search_input.setFocus(Qt.PopupFocusReason)

    def _screen_available_rect(self, global_pt: QPoint) -> QRect:
        scr = QApplication.screenAt(global_pt) or QApplication.primaryScreen()
        return scr.availableGeometry() if scr is not None else QRect(0, 0, 1920, 1040)

    def _constrain_geometry_for_point(self, global_pt: QPoint) -> None:
        avail = self._screen_available_rect(global_pt)
        w = min(self.POPUP_WIDTH, max(320, avail.width() - 24))
        max_h = min(self.POPUP_MAX_HEIGHT, max(280, avail.height() - 24))

        total_rows = max(1, len(self._all_entries))
        desired_list_h = max(110, min(self.LIST_MAX_HEIGHT, total_rows * ModelItemDelegate.ROW_HEIGHT + 6))
        chrome_overhead = 212 if self.btn_api_settings is not None else 178
        allowed_list_h = max(110, max_h - chrome_overhead)
        final_list_h = min(desired_list_h, allowed_list_h)

        self.list_stack.setFixedHeight(final_list_h)
        self.setFixedWidth(w)
        self.setMinimumHeight(0)
        self.setMaximumHeight(max_h)
        self.adjustSize()
        self.setFixedHeight(min(max_h, self.sizeHint().height()))

    # ================= 內部搜尋過濾、鍵盤導覽與提示同步 =================

    def _on_query_changed(self, _text: str) -> None:
        self._refresh_filtered_list(scroll_to_active=False)

    def _on_category_clicked(self, category_key: str) -> None:
        if self._active_category == category_key and category_key != "all":
            self._active_category = "all"
        else:
            self._active_category = category_key

        for k, btn in self._filter_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(k == self._active_category)
            btn.blockSignals(False)

        self._refresh_filtered_list(scroll_to_active=False)
        self.search_input.setFocus()

    def _refresh_filtered_list(self, *, scroll_to_active: bool) -> None:
        query = self.search_input.text()
        self._filtered_results = self._matcher.filter_and_rank(
            self._all_entries,
            query=query,
            category_filter=self._active_category,
        )

        total_models = sum(1 for e in self._all_entries if not e.is_pinned_special)
        matched_models = sum(1 for r in self._filtered_results if not r.entry.is_pinned_special)
        if query.strip() or self._active_category != "all":
            self.lbl_count.setText(f"符合 {len(self._filtered_results)} 項（模型 {matched_models}/{total_models}）")
        else:
            self.lbl_count.setText(f"共 {total_models} 個模型")

        self.delegate.set_hovered_row(-1)
        self.list_widget.blockSignals(True)
        self.list_widget.clear()

        active_row = 0
        for row_idx, res in enumerate(self._filtered_results):
            item = QListWidgetItem(self.list_widget)
            item.setSizeHint(QSize(self.POPUP_WIDTH - 24, ModelItemDelegate.ROW_HEIGHT))
            is_act = (res.entry.full_id == self._current_selected_id)
            item.setData(ModelItemDelegate.ROLE_MATCH_RESULT, res)
            item.setData(ModelItemDelegate.ROLE_IS_ACTIVE, is_act)
            item.setToolTip(f"{res.entry.hint_title}\n{res.entry.hint_body}")
            if is_act and not query.strip():
                active_row = row_idx

        has_items = len(self._filtered_results) > 0
        self.list_stack.setCurrentWidget(self.list_widget if has_items else self.lbl_empty)

        if has_items:
            self.list_widget.setCurrentRow(active_row)
            if scroll_to_active:
                cur_item = self.list_widget.item(active_row)
                if cur_item is not None:
                    self.list_widget.scrollToItem(cur_item, QAbstractItemView.PositionAtCenter)
        self.list_widget.blockSignals(False)

        if has_items:
            self._update_hint_for_entry(self._filtered_results[active_row].entry)
        else:
            self.lbl_hint_title.setText("🔍 無符合結果")
            self.lbl_hint_body.setText("支援縮寫模糊比對（例如 g35fl、gm4c、cld）或能力搜尋（視覺、推理、代碼、高速、本機）。")
            self._apply_hint_card_style(has_warning=False)

    def _on_current_row_changed(self, row: int) -> None:
        if 0 <= row < len(self._filtered_results):
            self._update_hint_for_entry(self._filtered_results[row].entry)

    @staticmethod
    def _elide_hint_title(fm: QFontMetrics, title: str, max_w: int) -> str:
        """「● 服務商 · 模型」放不下時先縮服務商名稱，模型名稱保持完整（使用者靠它分辨選了哪個模型）；
        字型較寬、縮放較大或服務商名稱很長時都一樣。連模型名稱本身都放不下才從中間省略。"""
        if fm.horizontalAdvance(title) <= max_w:
            return title
        head, sep, tail = title.rpartition(" · ")
        if sep:
            room = max_w - fm.horizontalAdvance(sep + tail)
            if room >= fm.horizontalAdvance("●…"):
                return fm.elidedText(head, Qt.ElideRight, room) + sep + tail
        return fm.elidedText(title, Qt.ElideMiddle, max_w)

    def _update_hint_for_entry(self, entry: ModelOptionEntry) -> None:
        fm = QFontMetrics(self.lbl_hint_title.font())
        max_title_w = max(200, self.POPUP_WIDTH - 140)
        self.lbl_hint_title.setText(self._elide_hint_title(fm, entry.hint_title, max_title_w))
        self.lbl_hint_body.setText(entry.hint_body)
        self._apply_hint_card_style(has_warning=bool(entry.warning_text))

    def _move_selection(self, delta: int) -> None:
        cnt = self.list_widget.count()
        if cnt <= 0:
            return
        cur = self.list_widget.currentRow()
        nxt = max(0, min(cnt - 1, (cur if cur >= 0 else 0) + delta))
        self.list_widget.setCurrentRow(nxt)
        item = self.list_widget.item(nxt)
        if item is not None:
            self.list_widget.scrollToItem(item, QAbstractItemView.EnsureVisible)

    def _commit_current_selection(self) -> None:
        row = self.list_widget.currentRow()
        if 0 <= row < len(self._filtered_results):
            self._emit_and_close(self._filtered_results[row].entry)

    def _on_item_activated(self, item: QListWidgetItem) -> None:
        res: Optional[FuzzyMatchResult] = item.data(ModelItemDelegate.ROLE_MATCH_RESULT)
        if res is not None:
            self._emit_and_close(res.entry)

    def _emit_and_close(self, entry: ModelOptionEntry) -> None:
        self._current_selected_id = entry.full_id
        self.close()
        self.sig_model_selected.emit(entry.full_id, entry.display_name)

    def _on_api_settings_clicked(self) -> None:
        self.close()
        self.sig_open_api_manager.emit()

    def eventFilter(self, obj: Any, event: QEvent) -> bool:
        if obj is self.search_input and event.type() == QEvent.KeyPress:
            ke: QKeyEvent = event  # type: ignore[assignment]
            key = ke.key()
            if key == Qt.Key_Down:
                self._move_selection(1)
                return True
            if key == Qt.Key_Up:
                self._move_selection(-1)
                return True
            if key == Qt.Key_PageDown:
                self._move_selection(5)
                return True
            if key == Qt.Key_PageUp:
                self._move_selection(-5)
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                self._commit_current_selection()
                return True
            if key == Qt.Key_Escape:
                if self.search_input.text() or self._active_category != "all":
                    self.search_input.clear()
                    if self._active_category != "all":
                        self._on_category_clicked("all")
                    return True
                self.close()
                return True

        if obj is self.list_widget.viewport():
            if event.type() == QEvent.MouseMove:
                pos = event.pos()  # type: ignore[attr-defined]
                idx = self.list_widget.indexAt(pos)
                row = idx.row() if idx.isValid() else -1
                if row != self.delegate._hovered_row:
                    self.delegate.set_hovered_row(row)
                    self.list_widget.viewport().update()
                    if 0 <= row < len(self._filtered_results):
                        self._update_hint_for_entry(self._filtered_results[row].entry)
            elif event.type() == QEvent.Leave:
                if self.delegate._hovered_row != -1:
                    self.delegate.set_hovered_row(-1)
                    self.list_widget.viewport().update()
                    cur = self.list_widget.currentRow()
                    if 0 <= cur < len(self._filtered_results):
                        self._update_hint_for_entry(self._filtered_results[cur].entry)

        return super().eventFilter(obj, event)
