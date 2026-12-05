# -*- coding: utf-8 -*-
"""
模型實力表：由大語言模型直接判斷「每個模型擅長什麼、不會什麼、是不是對話模型」，不寫死任何模型名單。

- 每個模型記錄綜合實力與各項專長（0~1）：推理、程式、看圖（0＝看不懂圖）、操作電腦／呼叫工具、
  中文寫作、回應速度。路由器依任務類型用對應的專長分數分工。

- 新出現的模型（使用者新增 API、服務商上架新型號）會在背景請 AI 評分一次，結果存在
  「文件\\Syntra\\data\\model_learning\\model_tiers.json」，之後路由直接查表。
- 還沒評過的模型，路由器退回用名稱推估（ModelCapabilityIntrospector）。
- 評分只做一次，不會每輪都花額度；評分失敗會隔一段時間再試。
"""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional

_LOCK = threading.Lock()
_BATCH = 60
_RETRY_AFTER_SEC = 600.0

_state: Dict[str, Any] = {"running": False, "last_attempt": 0.0}
# 專長項目（順序＝請 AI 回覆的陣列順序，綜合分數在最前面、chat 在最後面）
SKILLS = ("reasoning", "coding", "vision", "agent", "writing", "speed")
SKILL_LABELS = {"reasoning": "推理", "coding": "程式", "vision": "看圖", "agent": "操作電腦",
                "writing": "中文寫作", "speed": "速度"}
FORMAT_VERSION = 2
_cache: Dict[str, Any] = {"path": None, "mtime": None, "data": {}}


def _path(data_dir: Optional[Path] = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / "model_tiers.json"
    from core import runtime_paths as _rp
    return _rp.writable_data_dir("model_learning") / "model_tiers.json"


def _key(model_id: str) -> str:
    return (model_id or "").strip().lower()


def load(data_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    p = _path(data_dir)
    try:
        mtime = p.stat().st_mtime if p.exists() else None
    except OSError:
        mtime = None
    if _cache["path"] == str(p) and _cache["mtime"] == mtime:
        return _cache["data"]
    data: Dict[str, Dict[str, Any]] = {}
    try:
        if mtime is not None:
            d = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                data = {k: v for k, v in d.items() if isinstance(v, dict)}
    except Exception:
        data = {}
    _cache.update(path=str(p), mtime=mtime, data=data)
    return data


def lookup(model_id: str, data_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    """回傳 {"strength": 0~1, "skills": {專長: 0~1}, "chat": bool}；沒評過回傳 None。"""
    return load(data_dir).get(_key(model_id))


def save_ratings(ratings: Dict[str, Dict[str, Any]], data_dir: Optional[Path] = None) -> None:
    if not ratings:
        return
    with _LOCK:
        data = dict(load(data_dir))
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        for mid, r in ratings.items():
            old = data.get(_key(mid)) or {}
            entry = dict(r, rated_at=stamp)
            if isinstance(old.get("measured"), dict):   # 實測事實不因重新評分而消失
                entry["measured"] = dict(old["measured"], **(r.get("measured") or {}))
            data[_key(mid)] = entry
        p = _path(data_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
        _cache["mtime"] = None  # 下次讀取重新載入


def record_measured(model_id: str, data_dir: Optional[Path] = None, **facts: bool) -> None:
    """記下實際測到的能力事實（vision＝能不能看圖、tools＝能不能原生呼叫工具）。
    實測事實優先於 AI 的印象，重新評分也會保留。"""
    facts = {k: bool(v) for k, v in facts.items() if k in ("vision", "tools") and v is not None}
    k = _key(model_id)
    if not k or not facts:
        return
    with _LOCK:
        data = dict(load(data_dir))
        entry = dict(data.get(k) or {})
        measured = dict(entry.get("measured") or {})
        if all(measured.get(f) == v for f, v in facts.items()):
            return
        measured.update(facts)
        entry["measured"] = measured
        data[k] = entry
        p = _path(data_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
        _cache["mtime"] = None


def _complete(entry: Optional[Dict[str, Any]]) -> bool:
    return bool(entry) and isinstance(entry.get("skills"), dict) and int(entry.get("v") or 1) >= FORMAT_VERSION


def unrated(model_ids: Iterable[str], data_dir: Optional[Path] = None) -> List[str]:
    """還沒評過、或只有舊版「單一分數」沒有專長資料的模型。"""
    book = load(data_dir)
    out, seen = [], set()
    for mid in model_ids:
        k = _key(mid)
        if k and not _complete(book.get(k)) and k not in seen:
            seen.add(k)
            out.append(mid)
    return out


_PROMPT = """你是 AI 模型專家。下面是一批 AI 模型的 ID（可能含服務商前綴，例如 google/、anthropic/）。
請依你的知識，評估每個模型「擅長什麼、不會什麼」，每項 0~10 分：
1. 綜合：當「通用助理＋操作電腦」的整體實力。10＝目前最頂尖旗艦；8＝很強的旗艦；6＝中等主力；4＝輕量小模型；2＝很弱或過時。
2. 推理：數學、邏輯、深度分析、長篇規劃。
3. 程式：寫程式、除錯、改大型專案。
4. 看圖：看得懂圖片／螢幕截圖的程度；完全不能輸入圖片的填 0。
5. 操作電腦：呼叫工具（function calling）、連續多步驟執行任務不迷路；不支援工具呼叫的填 0~2。
6. 中文寫作：繁體中文理解與寫作、翻譯、摘要的品質。
7. 速度：回應快不快（輕量模型高、大型推理模型低）。
8. chat：是一般對話模型填 true；嵌入、OCR、語音轉文字、文字轉語音、生圖、生影片、審核、補全(FIM)、
   長時間研究代理等「不能當對話助理用」的填 false（其他項目照樣估）。
原則：同一家族裡旗艦（opus / pro / ultra）高於主力（sonnet / flash），主力高於輕量（haiku / lite / nano / mini）；
新世代通常高於舊世代；參數越小通常越弱；專門的模型（例如 coder、vl、reasoner）在專長項目要明顯高於綜合分。
不認識的模型依名稱合理推估，不要漏掉任何一個。
只輸出一個 JSON 物件，不要其他文字，格式：
{"模型ID": [綜合, 推理, 程式, 看圖, 操作電腦, 中文寫作, 速度, true或false], ...}"""


def _score(v: Any) -> Optional[float]:
    try:
        return round(max(0.0, min(10.0, float(v))) / 10.0, 2)
    except (TypeError, ValueError):
        return None


def parse_ratings(text: str, asked: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """把 AI 的回覆解析成 {model_id: {"strength", "skills", "chat"}}；只收這次問到的模型。
    相容舊格式 [分數, chat]（沒有專長資料，之後會再補評）。"""
    m = re.search(r"\{[\s\S]*\}", text or "")
    if not m:
        return {}
    try:
        raw = json.loads(m.group(0))
    except Exception:
        return {}
    wanted = {_key(x): x for x in asked}
    for x in asked:  # AI 常把「~anthropic/xxx-latest」的 ~ 省掉
        wanted.setdefault(_key(x).lstrip("~"), x)
    out: Dict[str, Dict[str, Any]] = {}
    for k, v in (raw or {}).items():
        mid = wanted.get(_key(k)) or wanted.get(_key(k).lstrip("~"))
        if mid is None:
            continue
        overall, chat, skills = None, True, None
        if isinstance(v, (list, tuple)) and v:
            nums = [x for x in v if not isinstance(x, bool)]
            bools = [x for x in v if isinstance(x, bool)]
            chat = bools[0] if bools else True
            overall = _score(nums[0]) if nums else None
            if len(nums) >= 1 + len(SKILLS):
                vals = [_score(x) for x in nums[1:1 + len(SKILLS)]]
                if all(x is not None for x in vals):
                    skills = dict(zip(SKILLS, vals))
        elif isinstance(v, dict):
            overall = _score(v.get("overall", v.get("score", v.get("strength"))))
            chat = bool(v.get("chat", True))
            vals = {sk: _score(v.get(sk)) for sk in SKILLS}
            if all(x is not None for x in vals.values()):
                skills = vals
        elif isinstance(v, (int, float)):
            overall = _score(v)
        if overall is None:
            continue
        overall = max(0.1, overall)
        entry: Dict[str, Any] = {"strength": overall, "chat": bool(chat)}
        if skills:
            entry["skills"] = skills
            entry["v"] = FORMAT_VERSION
        out[mid] = entry
    return out


def describe(model_id: str, data_dir: Optional[Path] = None) -> str:
    """給人看的一行：擅長／不擅長什麼。沒評過回傳空字串。"""
    e = lookup(model_id, data_dir)
    if not e or not isinstance(e.get("skills"), dict):
        return ""
    sk = e["skills"]
    good = [SKILL_LABELS[k] for k in SKILLS if sk.get(k, 0) >= 0.75]
    bad = [SKILL_LABELS[k] for k in SKILLS if sk.get(k, 0) <= 0.35]
    parts = [f"綜合 {round(float(e.get('strength', 0)) * 10, 1)}/10"]
    if good:
        parts.append("擅長：" + "、".join(good))
    if bad:
        parts.append("不擅長：" + "、".join(bad))
    return "；".join(parts)


async def rate_models(call_llm: Callable[..., Awaitable[Dict[str, Any]]], model_ids: List[str],
                      data_dir: Optional[Path] = None) -> int:
    """請 AI 幫這批模型評分並存檔；回傳評到的數量。"""
    total = 0
    for i in range(0, len(model_ids), _BATCH):
        batch = model_ids[i:i + _BATCH]
        res = await call_llm(
            messages=[{"role": "system", "content": _PROMPT},
                      {"role": "user", "content": "\n".join(batch)}],
            temperature=0.0,
            task_type="reasoning",
            difficulty_level=4,   # 要「認識很多模型」的知識：交給最強的模型評（只評一次）
        )
        if not (isinstance(res, dict) and res.get("ok")):
            break
        ratings = parse_ratings(str(res.get("content") or ""), batch)
        save_ratings(ratings, data_dir)
        total += len(ratings)
    return total


def ensure_rated_in_background(brain: Any) -> None:
    """有還沒評過的模型就在背景評一次（同時間只跑一個、失敗隔 10 分鐘再試）。"""
    if _state["running"] or time.time() - float(_state["last_attempt"]) < _RETRY_AFTER_SEC:
        return
    try:
        catalog = brain.api_manager.get_models_catalog()
    except Exception:
        return
    todo = unrated(m.get("model_id", "") for m in catalog if m.get("has_key"))
    if not todo:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _state["running"] = True
    _state["last_attempt"] = time.time()

    async def _job():
        try:
            await rate_models(brain.call_llm, todo)
        except Exception as e:
            print(f"[model_tier_book] 模型評分失敗：{type(e).__name__}: {e}", flush=True)
        finally:
            _state["running"] = False

    loop.create_task(_job())
