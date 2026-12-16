# -*- coding: utf-8 -*-
"""
工具選擇器 (Tool Router) — 在本機訓練的小模型，幫本機大模型先挑出「這次最可能用到的工具」

問題：Agent 有七十多個工具，本機的 12B / 20B 模型一次看到全部時常常選錯、亂填參數，
而且光是工具定義就吃掉好幾千 tokens 的上下文。
做法：把使用者的話用本機嵌入模型（Ollama bge-m3）算成向量，再用一個在這台電腦上訓練出來的
線性分類層（softmax，純 numpy）替每個工具打分數，只把分數最高的十幾個工具交給本機模型。

安全設計（寧可不篩，也不要篩錯）：
- 沒有訓練過的模型檔、嵌入服務沒開、逾時、把握太低 → 回傳 None，照舊給完整工具清單。
- 只篩「訓練時看過的工具」；MCP、團隊協作等沒看過的工具一律保留。
- 被篩掉的工具仍然可以執行：模型硬是叫了清單外的工具，ToolGuard 認得就照常執行。
- 雲端大模型不套用（它們處理完整清單沒問題）。
- 環境變數 SYNTRA_TOOL_ROUTER=0 可整個關閉。

訓練：python scripts/train_tool_router.py
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None

from . import semantic_intent as _si

ROOT = Path(__file__).resolve().parent.parent
from core import runtime_paths as _rp_user  # 使用者資料一律放「文件\Syntra」，不放程式資料夾
DATA_DIR = _rp_user.writable_data_dir("tool_router")  # 依使用者用法訓練出來的模型與使用紀錄
MODEL_PATH = DATA_DIR / "model.npz"
META_PATH = DATA_DIR / "model.json"
USAGE_PATH = DATA_DIR / "usage.jsonl"
SEED_PATH = Path(__file__).resolve().parent / "tool_router_seeds.json"

NONE_LABEL = "__none__"          # 純聊天、不需要工具
TOP_K = 10                       # 分數最高的幾個工具
FAMILY_TRIGGER_RANK = 4          # 同家族成員排進前幾名，就整個家族一起帶上
MIN_CONFIDENCE = 0.12            # 最高機率低於此值 → 沒把握，不篩
RUNTIME_EMBED_TIMEOUT = float(os.environ.get("SYNTRA_TOOL_ROUTER_TIMEOUT", "4"))

# 不管分數如何都保留的基本工具（查資料、看畫面、跑指令、開軟體）
ALWAYS_KEEP = (
    "web_search", "web_fetch", "run_background_shell", "list_windows", "capture_desktop_screen",
    "watch_video",
    "read_local_file", "search_local_files", "list_installed_software", "launch_application",
    "list_folder", "grep_files",  # 像檔案總管一樣找東西：列資料夾排序計數、逐檔搜尋文字
    "get_system_info",  # 電腦規格與系統設定（不用解析 systeminfo）
    "query_table",  # Excel／CSV 篩選加總計數（程式計算）
    "app_howto", "write_text_file", "edit_word_document", "manage_files", "open_file_in_app",  # 軟體操作知識庫：操作軟體前先查、寫檔一步完成
    "web_howto",  # 操作網頁前先查：通用網站參考＋使用者確認過的網站心得
    "extract_products",  # 購物比價讀價格／庫存（本機選擇器沒重訓前也要看得到）
    "news_search", "market_quote", "calculate",  # 最新新聞、股票匯率行情、精準計算（不靠模型心算）
    "open_url_for_user",  # 使用者自己要看的網頁開在他畫面上的預設瀏覽器（背景瀏覽器使用者看不到）
    "research_app_howto", "type_in_app", "read_app_document", "find_app_feature", "use_app_feature",  # 上網查操作方法；在已開啟的軟體裡輸入文字（read_app_help／save_app_knowledge 沒列出也照樣能執行）
    "declare_long_running_task", "ask_other_ai",  # 長時間任務先告知系統；自己做不到時找其他 AI 幫忙
)
# 一起用才有意義的工具家族
FAMILIES: Dict[str, Sequence[str]] = {
    "ui": ("list_windows", "read_app_document", "read_local_file", "search_local_files",
           "inspect_accessibility_tree", "ui_invoke", "ui_type", "ui_click", "ui_read_text"),
    "app_doc": ("read_app_document", "read_local_file", "search_local_files", "ui_read_text",
                "write_text_file", "edit_word_document", "open_file_in_app", "type_in_app",
                "app_howto", "learn_app_ui", "find_app_feature", "use_app_feature",
                "probe_app_interfaces", "list_demo_playbooks", "run_demo_playbook"),
    "recall": ("recall_activity", "memory_search", "search_local_files", "read_local_file"),
    "files": ("list_folder", "grep_files", "manage_files", "find_duplicate_files", "read_local_file", "search_local_files", "query_table"),
    "screen": ("capture_desktop_screen", "watch_video", "click_screen", "type_text", "ocr_screen",
               "computer_key", "computer_scroll", "computer_drag", "computer_wait", "computer_read_pages"),
    "browser": ("browser_navigate", "browser_screenshot", "browser_extract", "browser_click", "find_places", "extract_products",
                "browser_type", "browser_close", "web_howto", "open_url_for_user"),
    "gmail": ("gmail_list_messages", "gmail_read_message", "gmail_send_message"),
    "credential": ("list_credentials", "fill_credential", "get_profile_info", "list_windows", "inspect_accessibility_tree", "ui_click"),
    "gcalendar": ("gcalendar_list_events", "gcalendar_create_event"),
    "gdrive": ("gdrive_search_files", "gdrive_upload_file"),
    "skills": ("list_installed_skills", "run_skill_script", "install_skill"),
    "file_organize": ("scan_files_for_organize", "apply_file_organization", "clean_up_files", "daily_undo_organize"),
    "agenda": ("agenda_add", "agenda_list", "agenda_find_free", "agenda_update", "agenda_delete",
               "agenda_export", "agenda_import"),
    "schedule": ("create_schedule", "list_schedules", "update_schedule", "delete_schedule",
                 "run_schedule_now", "get_schedule_history", "report_schedule_result"),
    "syntra_self": ("find_syntra_feature", "use_syntra_feature"),
    "default_apps": ("list_default_apps", "set_default_app", "open_file_in_app", "open_url_for_user", "list_installed_skills"),
    "ghost": ("ghost_launch_app", "ghost_list_windows", "ghost_inspect_window", "ghost_click", "ghost_type", "ghost_key", "ghost_scroll", "ghost_close_app"),
}
_FAMILY_OF = {tool: fam for fam, tools in FAMILIES.items() for tool in tools if tool != "list_windows"
              and tool != "capture_desktop_screen"}

_state: Dict[str, Any] = {"mtime": None, "model": None}


def enabled() -> bool:
    return np is not None and os.environ.get("SYNTRA_TOOL_ROUTER", "1").strip().lower() not in ("0", "off", "false")


# ---------------------------------------------------------------- 嵌入
def _active_embed_model() -> str:
    """動態解析當前環境可用的本機嵌入模型，同時保留外部測試覆寫 _si.OLLAMA_EMBED_MODEL 的相容性。"""
    if getattr(_si, "OLLAMA_EMBED_MODEL", "bge-m3") != "bge-m3":
        return _si.OLLAMA_EMBED_MODEL
    return _si._resolve_embed_model()


def embed(texts: Sequence[str], timeout: float = 60.0) -> Optional["np.ndarray"]:
    """用本機動態探測之嵌入模型把文字算成向量。失敗回傳 None。"""
    if np is None or not texts:
        return None
    try:
        body = json.dumps({"model": _active_embed_model(), "input": list(texts),
                           "keep_alive": _si._EMBED_KEEP_ALIVE}).encode("utf-8")
        req = urllib.request.Request(_si.OLLAMA_EMBED_URL, data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        embs = data.get("embeddings")
        if not embs or len(embs) != len(texts):
            return None
        return np.asarray(embs, dtype=np.float32)
    except Exception:
        return None


def featurize(vecs: "np.ndarray", mu: "np.ndarray") -> "np.ndarray":
    """去掉共通成分後正規化（中文短句的向量彼此太像，減掉平均才拉得開）。"""
    x = np.asarray(vecs, dtype=np.float32) - mu
    return x / (np.linalg.norm(x, axis=-1, keepdims=True) + 1e-8)


# ---------------------------------------------------------------- 訓練
def train_classifier(X: "np.ndarray", Y: "np.ndarray", sample_weight: Optional["np.ndarray"] = None,
                     epochs: int = 400, lr: float = 0.05, weight_decay: float = 1e-3,
                     scale: float = 16.0, seed: int = 0):
    """多標籤 softmax 線性分類層，Adam 全批次梯度下降。
    X: (N, D) 已 featurize；Y: (N, L) 每列是目標分布（多個正確工具就平均分）。回傳 (W, b)。"""
    rng = np.random.default_rng(seed)
    n, d = X.shape
    l = Y.shape[1]
    W = (rng.standard_normal((d, l)) * 0.01).astype(np.float32)
    b = np.zeros(l, dtype=np.float32)
    sw = np.ones(n, dtype=np.float32) if sample_weight is None else np.asarray(sample_weight, dtype=np.float32)
    sw = sw / sw.sum()
    mW, vW, mb, vb = np.zeros_like(W), np.zeros_like(W), np.zeros_like(b), np.zeros_like(b)
    b1, b2, eps = 0.9, 0.999, 1e-8
    for t in range(1, epochs + 1):
        logits = scale * (X @ W) + b
        logits -= logits.max(axis=1, keepdims=True)
        p = np.exp(logits)
        p /= p.sum(axis=1, keepdims=True)
        g = (p - Y) * sw[:, None]
        gW = scale * (X.T @ g) + weight_decay * W
        gb = g.sum(axis=0)
        mW = b1 * mW + (1 - b1) * gW
        vW = b2 * vW + (1 - b2) * gW * gW
        mb = b1 * mb + (1 - b1) * gb
        vb = b2 * vb + (1 - b2) * gb * gb
        W -= lr * (mW / (1 - b1 ** t)) / (np.sqrt(vW / (1 - b2 ** t)) + eps)
        b -= lr * (mb / (1 - b1 ** t)) / (np.sqrt(vb / (1 - b2 ** t)) + eps)
    return W, b


def predict_proba(X: "np.ndarray", W: "np.ndarray", b: "np.ndarray", scale: float = 16.0) -> "np.ndarray":
    logits = scale * (X @ W) + b
    logits = logits - logits.max(axis=-1, keepdims=True)
    p = np.exp(logits)
    return p / p.sum(axis=-1, keepdims=True)


def save_model(W, b, mu, labels: List[str], meta: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = MODEL_PATH.with_suffix(".tmp.npz")
    np.savez_compressed(tmp, W=W.astype(np.float16), b=b.astype(np.float32), mu=mu.astype(np.float32))
    os.replace(tmp, MODEL_PATH)
    META_PATH.write_text(json.dumps({**meta, "labels": labels, "embed_model": _active_embed_model()},
                                    ensure_ascii=False, indent=2), encoding="utf-8")
    _state["mtime"] = None


def load_model() -> Optional[Dict[str, Any]]:
    """讀取訓練好的模型（檔案更新會自動重讀）。沒有或不相容回傳 None。"""
    if np is None:
        return None
    try:
        mtime = MODEL_PATH.stat().st_mtime
    except OSError:
        return None
    if _state["mtime"] == mtime:
        return _state["model"]
    model = None
    try:
        meta = json.loads(META_PATH.read_text(encoding="utf-8"))
        with np.load(MODEL_PATH) as z:
            W, b, mu = z["W"].astype(np.float32), z["b"].astype(np.float32), z["mu"].astype(np.float32)
        labels = list(meta["labels"])
        if meta.get("embed_model") == _active_embed_model() and W.shape == (mu.shape[0], len(labels)):
            model = {"W": W, "b": b, "mu": mu, "labels": labels, "meta": meta}
    except Exception:
        model = None
    _state["mtime"], _state["model"] = mtime, model
    return model


# ---------------------------------------------------------------- 挑工具
def pick_from_ranking(ranked: List[str], available: Iterable[str], trained: Iterable[str],
                      keep: Iterable[str] = (), top_k: int = TOP_K) -> List[str]:
    """ranked：依分數高到低的工具名稱（可含 NONE_LABEL）。回傳要給模型看的工具名稱（維持 available 原順序）。"""
    available = list(available)
    avail = set(available)
    trained = set(trained)
    chosen = {t for t in available if t not in trained}            # 沒訓練過的一律保留
    chosen.update(t for t in ALWAYS_KEEP if t in avail)
    chosen.update(t for t in keep if t in avail)
    tools_ranked = [t for t in ranked if t != NONE_LABEL and t in avail]
    chatty = bool(ranked) and ranked[0] == NONE_LABEL                # 看起來只是聊天：少挑一點
    chosen.update(tools_ranked[:max(3, top_k // 2) if chatty else top_k])
    for t in tools_ranked[:FAMILY_TRIGGER_RANK]:
        fam = _FAMILY_OF.get(t)
        if fam:
            chosen.update(m for m in FAMILIES[fam] if m in avail)
    return [t for t in available if t in chosen]


def rank_sync(text: str, timeout: float = RUNTIME_EMBED_TIMEOUT) -> Optional[Dict[str, Any]]:
    """回傳 {"ranked": [工具名稱…], "probs": {名稱: 機率}, "confidence": 最高機率}；不可用回傳 None。"""
    model = load_model()
    if model is None or not (text or "").strip():
        return None
    vec = embed([text.strip()[:2000]], timeout=timeout)
    if vec is None or vec.shape[1] != model["mu"].shape[0]:
        return None
    p = predict_proba(featurize(vec, model["mu"]), model["W"], model["b"],
                      float(model["meta"].get("scale", 16.0)))[0]
    order = np.argsort(p)[::-1]
    labels = model["labels"]
    return {"ranked": [labels[int(i)] for i in order],
            "probs": {labels[int(i)]: float(p[int(i)]) for i in order[:15]},
            "confidence": float(p[int(order[0])])}


_zero_shot_cache: Dict[Tuple[str, ...], Any] = {}


def rank_zero_shot_semantic(text: str, specs: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    零樣本動態語意工具檢索器 (Zero-Shot Semantic Tool Retriever)：
    當使用者電腦尚未訓練 `model.npz`、未安裝 Ollama 嵌入模型，或有動態新增之工具時，
    直接依當前所有工具的 Schema 描述與種子語料建構子詞元張量空間，確保任何環境下本機小模型皆能精準篩選工具。
    """
    clean = (text or "").strip()
    if not clean or len(specs) < 25:
        return None
    try:
        from core.semantic_engine import SemanticConceptSpace
        spec_key = tuple(str(s.get("name") or "") for s in specs if s.get("name"))
        space = _zero_shot_cache.get(spec_key)
        if space is None:
            anchors: Dict[str, List[str]] = {}
            seeds = {}
            if SEED_PATH.exists():
                try:
                    seeds = json.loads(SEED_PATH.read_text(encoding="utf-8")).get("single") or {}
                except Exception:
                    seeds = {}
            for s in specs:
                name = str(s.get("name") or "").strip()
                if not name:
                    continue
                desc = str(s.get("description") or "").strip()
                props = " ".join((s.get("parameters") or {}).get("properties", {}).keys())
                sents = [f"{name.replace('_', ' ')} {props} {desc[:280]}"]
                for seed_txt in (seeds.get(name) or [])[:6]:
                    sents.append(str(seed_txt))
                anchors[name] = sents
            if seeds.get(NONE_LABEL):
                anchors[NONE_LABEL] = [str(x) for x in seeds[NONE_LABEL][:8]]
            space = SemanticConceptSpace(anchors, temperature=0.07)
            if len(_zero_shot_cache) > 8:
                _zero_shot_cache.clear()
            _zero_shot_cache[spec_key] = space

        res = space.query(clean, prefer_neural=False)
        if not res.ranked or res.margin < 0.015:
            return None
        top_prob = float(res.probabilities.get(res.top_label or "", 0.0))
        return {
            "ranked": [lbl for lbl, _ in res.ranked],
            "probs": res.probabilities,
            "confidence": max(top_prob, min(0.95, 0.15 + res.margin * 2.5)),
            "labels": list(spec_key) + ([NONE_LABEL] if NONE_LABEL in res.probabilities else []),
        }
    except Exception:
        return None


async def select_specs(text: str, specs: List[Dict[str, Any]], keep: Iterable[str] = ()
                       ) -> Optional[Dict[str, Any]]:
    """替這句話挑工具。回傳 {"specs": 篩選後清單, "top": 前幾名, "confidence"}；
    優先使用本機訓練分類器；若無訓練模型且工具池龐大 (>=25)，自動啟用零樣本語意張量檢索。"""
    if not enabled() or not (text or "").strip():
        return None
    trained_model = load_model()
    res = None
    trained_labels: Iterable[str] = ()
    if trained_model is not None:
        try:
            res = await asyncio.to_thread(rank_sync, text)
            trained_labels = trained_model["labels"]
        except Exception:
            res = None
    elif len(specs) >= 25:
        res = await asyncio.to_thread(rank_zero_shot_semantic, text, specs)
        if res:
            trained_labels = res.get("labels", ())

    if not res or res["confidence"] < MIN_CONFIDENCE:
        return None
    names = [s["name"] for s in specs]
    picked = set(pick_from_ranking(res["ranked"], names, trained_labels, keep, top_k=TOP_K))
    if len(picked) > len(names) * 0.7:      # 幾乎沒省到，不值得讓模型的提示詞快取失效
        return None
    return {"specs": [s for s in specs if s["name"] in picked],
            "top": [t for t in res["ranked"] if t != NONE_LABEL and t in picked][:5],
            "confidence": res["confidence"]}


# ---------------------------------------------------------------- 使用紀錄（之後重新訓練用）
def log_usage(text: str, tool_steps: List[Dict[str, Any]], sanitize=None) -> None:
    """把「使用者說了什麼 → 實際成功用了哪些工具」記到本機，下次訓練時當教材。只存在這台電腦。"""
    if not enabled():
        return
    try:
        ok_tools: List[str] = []
        for s in tool_steps or []:
            name, preview = s.get("tool"), str(s.get("result_preview") or "")
            if not name or s.get("status") != "DONE" or preview.lstrip()[:1] in ("❌", "🛑", "🔁", "⚠"):
                continue
            if '"ok": false' in preview[:80].lower() or name in ok_tools:
                continue
            ok_tools.append(name)
        text = (text or "").strip()
        if not ok_tools or not text or len(text) > 400:
            return
        if sanitize:
            text = sanitize(text)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with open(USAGE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps({"text": text, "tools": ok_tools, "ts": int(time.time())},
                               ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------- 教材
def builtin_specs() -> List[Dict[str, Any]]:
    """Agent 內建的全部工具定義（不含 MCP）。訓練與評測用。"""
    from .agent_brain import AgentBrain
    from .tool_schemas import build_tool_specs
    from .local_tools import TOOL_SPECS as local_specs
    from .computer_use import TOOL_SPECS as cu_specs
    from .app_skills import TOOL_SPECS as app_specs
    from .smart_file_organizer import TOOL_SPECS as file_specs
    from .long_term_memory import TOOL_SPECS as mem_specs
    from .ghost_desktop_worker import TOOL_SPECS as ghost_specs
    from .credential_tools import TOOL_SPECS as cred_specs
    from .git_tools import TOOL_SPECS as git_specs
    from .custom_tools import TOOL_SPECS as custom_specs
    from .web_insights import TOOL_SPEC as web_spec
    from .schedule_tools import TOOL_SPECS as sched_specs
    return list(sched_specs) + (
        [web_spec] +
        build_tool_specs(AgentBrain.SYSTEM_PROMPT)
        + list(mem_specs)
        + list(local_specs)
        + list(cu_specs)
        + list(app_specs)
        + list(file_specs)
        + list(ghost_specs)
        + list(cred_specs)
        + list(git_specs)
        + list(custom_specs)
    )


def load_examples(specs: List[Dict[str, Any]], include_usage: bool = True, usage_limit: int = 2000
                  ) -> List[Dict[str, Any]]:
    """組出訓練教材：[{"text", "tools": [...], "weight", "source"}]。
    來源：① 每個工具自己的說明文字 ② 人工寫的例句 (tool_router_seeds.json) ③ 本機實際使用紀錄。"""
    names = {s["name"] for s in specs}
    out: List[Dict[str, Any]] = []
    for s in specs:
        desc = (s.get("description") or "").strip()
        if desc:
            out.append({"text": desc[:300], "tools": [s["name"]], "weight": 1.0, "source": "description"})
    seeds = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    for tool, sents in (seeds.get("single") or {}).items():
        if tool != NONE_LABEL and tool not in names:
            continue
        for t in sents:
            out.append({"text": t, "tools": [tool], "weight": 1.0, "source": "seed"})
    for item in seeds.get("multi") or []:
        tools = [t for t in item.get("tools", []) if t in names]
        if tools and item.get("text"):
            out.append({"text": item["text"], "tools": tools, "weight": 1.0, "source": "seed"})
    if include_usage and USAGE_PATH.exists():
        rows = []
        for line in USAGE_PATH.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
        seen = set()
        for r in reversed(rows[-usage_limit:]):
            tools = [t for t in r.get("tools", []) if t in names]
            text = str(r.get("text") or "").strip()
            if tools and text and text not in seen:
                seen.add(text)
                out.append({"text": text, "tools": tools, "weight": 0.5, "source": "usage"})
    return out
