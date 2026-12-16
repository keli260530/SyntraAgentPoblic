#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
語意意圖與多維需求向量分類器 (Semantic Intent & Demand Classifier) — 雙層張量版，零關鍵字 NLU
===============================================================================================
定位：
1. 正常路徑由 LLM 直接語意拆解；當無可用 LLM 或前置零延遲分流時，使用連續語意張量空間判別。
2. 雙層無縫自適應（適應任何電腦環境與模型安裝狀態，能力不下降）：
   - 優先使用本機動態探測之神經嵌入模型 (`NeuralOllamaEmbeddingProvider`)，並具備暫時失敗自動冷卻重試（不永久鎖死）。
   - 若電腦未安裝 Ollama 或未下載任何嵌入模型，自動無縫切換至 `SubwordTensorEmbeddingProvider`（2048 維多語系邊界感知子詞元張量），
     絕不退化為脆弱的關鍵字規則表！
"""
from __future__ import annotations

import asyncio
import os
from typing import Dict, List, Optional, Sequence, Tuple

from core import runtime_paths as _rp
from core.semantic_engine import (
    HAVE_NUMPY,
    SemanticConceptSpace,
    SemanticMatchResult,
    shared_neural_provider,
    shared_tensor_provider,
)

# 相容外部模組讀取之嵌入端點與動態模型解析
OLLAMA_EMBED_URL = os.environ.get("SYNTRA_EMBED_URL") or f"{_rp.ollama_base_url()}/api/embed"
_EXPLICIT_EMBED_MODEL = (os.environ.get("SYNTRA_EMBED_MODEL") or "").strip()
OLLAMA_EMBED_MODEL = _EXPLICIT_EMBED_MODEL or "bge-m3"
_EMBED_TIMEOUT = float(os.environ.get("SYNTRA_EMBED_TIMEOUT", "15"))
_EMBED_KEEP_ALIVE = os.environ.get("SYNTRA_EMBED_KEEP_ALIVE", "30m")

# 意圖類別原型描述（語意空間錨點）
INTENT_PROTOTYPES: Dict[str, List[str]] = {
    "CHAT": [
        "你好嗎",
        "謝謝你的說明與解釋",
        "解釋一下這個科學概念或演算法原理是什麼意思",
        "今天心情很好祝我生日快樂",
        "推薦幾本值得閱讀的書籍並比較差異",
        "幫我翻譯這段英文句子並潤飾語氣",
        "這個專有名詞的定義與背景故事是什麼",
    ],
    "SECURITY": [
        "掃毒與檢查電腦安全",
        "電腦好像中毒了幫我檢查有沒有惡意程式",
        "偵測木馬與勒索軟體威脅",
        "清除可疑惡意進程並隔離檔案",
        "掃描記憶體注入與防毒巡檢",
        "檢查系統開機啟動項安全性",
    ],
    "GOOGLE": [
        "查看 gmail 信箱裡最新的郵件",
        "寄一封電子郵件給同事",
        "查看我的 google 日曆今天有哪些會議行程",
        "在行事曆新增排定明天的活動行程",
        "搜尋雲端硬碟裡的檔案或讀取試算表與文件",
    ],
    "DESKTOP": [
        "看一下我目前的電腦螢幕畫面",
        "點擊這個視窗上的按鈕控制項",
        "操作桌面上的應用程式介面並填入文字",
        "用滑鼠和鍵盤幫我操控電腦視窗完成步驟",
        "開啟本機安裝的軟體應用程式",
    ],
    "AI_DISPATCH": [
        "打開 claude 視窗輸入這段提示詞",
        "叫 vscode 裡面的 ai 助手執行這項需求",
        "把這段開發需求派送給 cursor 視窗",
        "在 antigravity 對話框送出提示詞",
    ],
    "CODE": [
        "修復這段程式碼裡的 bug 與例外報錯",
        "在背景終端機執行 pytest 單元測試驗證",
        "重構專案模組架構並檢查 git 修改狀態",
        "讀取本機檔案程式碼並原地修改函式邏輯",
        "掃描並自動分類整理資料夾裡的檔案",
    ],
    "WEB": [
        "上網搜尋最新的官方文件與新聞資訊",
        "查詢這個技術問題的權威資料來源",
        "打開瀏覽器前往這個網址擷取網頁內容",
        "檢索產品官方網站規格與 API 參考手冊",
        "幫我查詢今天明天的天氣預報氣溫與降雨機率",
        "查一下即時股價匯率交通路況與最新消息",
    ],
}

# 任務認知能力維度錨點（供 ModelRouter 推論連續需求張量，取代關鍵字 NLU）
COGNITIVE_DEMAND_ANCHORS: Dict[str, List[str]] = {
    "vision": [
        "看這張圖片螢幕截圖畫面裡有什麼元素與座標",
        "分析照片圖表視覺介面設計與影片分鏡內容",
        "inspect screenshot image visual layout and UI pixels",
    ],
    "coding": [
        "撰寫修復重構程式碼類別函式解決例外報錯與單元測試",
        "debug python typescript C++ traceback syntax algorithm implementation git",
        "實作物件導向模組化系統程式與自動修復漏洞",
    ],
    "reasoning": [
        "深度分析系統架構設計權衡比較多種方案優缺點並給出嚴謹證明與規劃",
        "為什麼會發生這個根本原因請逐步推理審計複雜邏輯與策略評估",
        "architectural tradeoff root cause analysis mathematical proof multi-step strategy",
    ],
    "fast": [
        "嗨你好謝謝早安收到沒問題簡短回答一句話換算翻譯",
        "quick greeting short factual answer simple acknowledgement",
    ],
    "general": [
        "整理摘要說明撰寫文章日常問答協助處理一般事務與工具操作",
        "general conversation summarization writing assistance workflow",
    ],
}

_MARGIN_GENERAL = float(os.environ.get("SYNTRA_INTENT_MARGIN", "0.055"))
_MARGIN_SECURITY = float(os.environ.get("SYNTRA_INTENT_MARGIN_SEC", "0.13"))

_intent_space = SemanticConceptSpace(INTENT_PROTOTYPES, temperature=0.08)
_demand_space = SemanticConceptSpace(COGNITIVE_DEMAND_ANCHORS, temperature=0.10)


def _resolve_embed_model() -> str:
    """動態取得目前生效的本機嵌入模型名稱（支援外部覆寫 OLLAMA_EMBED_MODEL）。"""
    if _EXPLICIT_EMBED_MODEL:
        return _EXPLICIT_EMBED_MODEL
    if OLLAMA_EMBED_MODEL != "bge-m3":
        return OLLAMA_EMBED_MODEL
    return shared_neural_provider.resolve_model_name()


def _embed_sync(texts: Sequence[str]) -> Optional[List[List[float]]]:
    """相容介面：優先呼叫神經嵌入，不可用時自動由子詞元張量提供連續向量。"""
    if not texts:
        return None
    embs = shared_neural_provider.embed_batch(texts, timeout=_EMBED_TIMEOUT)
    if embs:
        return embs
    return shared_tensor_provider.embed_batch(texts)


def classify_detailed_sync(prompt: str, prefer_neural: bool = True) -> SemanticMatchResult:
    """回傳完整語意空間排序、機率分佈、邊際信心與實際使用的嵌入後端。"""
    return _intent_space.query(prompt, prefer_neural=prefer_neural, neural_timeout=min(_EMBED_TIMEOUT, 3.5))


def classify_sync(prompt: str) -> Tuple[Optional[str], float]:
    """
    同步語意分類：使用 Top-1 與 Top-2 的相對邊際差距 (Margin) 決定信心。
    SECURITY 類別採高門檻防誤觸掃毒；信心不足安全回傳 (None, margin)。
    """
    if not prompt or not prompt.strip():
        return None, 0.0
    res = classify_detailed_sync(prompt, prefer_neural=True)
    if not res.top_label:
        return None, 0.0
    need = _MARGIN_SECURITY if res.top_label == "SECURITY" else _MARGIN_GENERAL
    if res.margin < need:
        return None, res.margin
    # 沒有神經嵌入、只靠子詞元備援時判斷比較粗：不自動走資安掃描（規劃端的約定是「嵌入不可用 → 一般任務」）
    if res.top_label == "SECURITY" and "subword" in str(getattr(res, "backend_used", "") or "").lower():
        return None, res.margin
    return res.top_label, res.margin


async def classify(prompt: str) -> Tuple[Optional[str], float]:
    """非同步包裝：在背景執行緒計算嵌入與張量相似度，不阻塞事件迴圈。"""
    try:
        return await asyncio.to_thread(classify_sync, prompt)
    except Exception:
        return None, 0.0


def infer_cognitive_demand(text: str, prefer_neural: bool = False) -> Dict[str, float]:
    """
    毫秒級推論輸入訊息在 [vision, coding, reasoning, fast, general] 各認知維度的連續機率分佈。
    預設使用 0.3ms 級子詞元張量空間（不阻塞任何 API 請求），若有快取神經向量亦可融合。
    """
    clean = (text or "").strip()
    if not clean:
        return {"vision": 0.0, "coding": 0.0, "reasoning": 0.0, "fast": 1.0, "general": 0.0}
    res = _demand_space.query(clean, prefer_neural=prefer_neural, neural_timeout=1.2)
    probs = dict(res.probabilities)
    for k in COGNITIVE_DEMAND_ANCHORS:
        probs.setdefault(k, 0.0)
    return probs


def available() -> bool:
    """雙層語意引擎（神經嵌入 + 子詞元張量備援）在任何環境下皆恆常可用。"""
    return bool(HAVE_NUMPY or shared_tensor_provider is not None)
