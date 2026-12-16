# -*- coding: utf-8 -*-
"""
模型額度暫停：服務商回「額度用完／餘額不足／請求太頻繁」時，記下「下次可以用的時間」，
這段期間路由不再挑它（不浪費時間一直重試），時間到自動恢復。

時間怎麼來（依可信度）：
1. 回應標頭 Retry-After（秒數或 HTTP 日期）
2. 回應標頭 X-RateLimit-Reset / x-ratelimit-reset-*（Unix 秒、毫秒或「6m0s」這種長度）
3. 回應內容裡的 retryDelay（Gemini：「37s」）或「retry in 12.5s」字樣
4. 都沒有：每半小時重新測一次（時間到放行一次，又失敗再等半小時）
使用者指定的模型不受暫停影響：立刻測試，不能用就直接回覆原因。

時間校準：服務商給的是「它的時鐘」上的絕對時間；用同一個回應的 Date 標頭算出電腦時鐘和伺服器時鐘的差，
換算成電腦時間再存，電腦時間不準也不會提早或太晚恢復。
資料存在使用者資料夾（跨重啟保留）；不存任何金鑰。
"""
from __future__ import annotations

import email.utils
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

_LOCK = threading.RLock()
_CACHE: Dict[str, Any] = {}

# 服務商沒給恢復時間時：固定每半小時重新測一次（時間到就放行一次，又失敗再等半小時）
RETEST_SECONDS = 30 * 60
_MAX_WAIT = 7 * 24 * 3600
_QUOTA_WORDS = re.compile(r"quota|rate.?limit|resource.?exhausted|too many requests|insufficient|credits?|balance|"
                          r"billing|payment|額度|餘額", re.I)


def _file() -> Path:
    from . import runtime_paths as _rp
    d = _rp.writable_data_dir("model_quota")
    d.mkdir(parents=True, exist_ok=True)
    return d / "cooldowns.json"


def _load() -> Dict[str, Any]:
    if "data" in _CACHE:
        return _CACHE["data"]
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    data.setdefault("entries", {})
    data.setdefault("clock_offsets", {})
    _CACHE["data"] = data
    return data


def _save(data: Dict[str, Any]) -> None:
    try:
        f = _file()
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(f)
    except Exception:
        pass


def reset_cache() -> None:
    _CACHE.clear()


# ───────────────────────── 時間解析 ─────────────────────────
def _hdr(headers: Optional[Mapping[str, str]], name: str) -> str:
    if not headers:
        return ""
    for k, v in headers.items():
        if str(k).lower() == name.lower():
            return str(v or "").strip()
    return ""


def _duration_seconds(text: str) -> Optional[float]:
    """「37s」「1.5s」「6m0s」「1h2m3s」「250ms」→ 秒數。"""
    t = str(text or "").strip().lower()
    if not t:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", t):
        return float(t)
    total, matched = 0.0, False
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(ms|h|m|s)", t):
        matched = True
        total += float(num) * {"ms": 0.001, "h": 3600, "m": 60, "s": 1}[unit]
    return total if matched else None


def server_clock_offset(headers: Optional[Mapping[str, str]], local_now: float) -> Optional[float]:
    """伺服器時鐘 − 電腦時鐘（秒）。用回應的 Date 標頭；沒有就回 None。"""
    d = _hdr(headers, "date")
    if not d:
        return None
    try:
        server = email.utils.parsedate_to_datetime(d).timestamp()
    except Exception:
        return None
    return server - local_now


def _epoch_from_reset(value: str) -> Optional[float]:
    """X-RateLimit-Reset：可能是 Unix 秒、Unix 毫秒，或一段長度（6m0s）。回傳伺服器時鐘的絕對時間，長度則回 None。"""
    v = str(value or "").strip()
    if re.fullmatch(r"\d{12,14}", v):
        return int(v) / 1000.0
    if re.fullmatch(r"\d{9,11}(\.\d+)?", v):
        return float(v)
    return None


def parse_retry_time(status: int, headers: Optional[Mapping[str, str]], body: str,
                     local_now: Optional[float] = None) -> Dict[str, Any]:
    """從一次失敗的回應算出「電腦時間的下次可用時間」。
    回傳 {"until": 電腦時間 or None, "source": 依據, "offset": 伺服器−電腦秒差 or None}。"""
    now = time.time() if local_now is None else local_now
    offset = server_clock_offset(headers, now)
    off = offset or 0.0

    def absolute(server_ts: float, src: str):
        return {"until": server_ts - off, "source": src, "offset": offset}

    def relative(sec: float, src: str):
        return {"until": now + max(0.0, sec), "source": src, "offset": offset}

    ra = _hdr(headers, "retry-after")
    if ra:
        if re.fullmatch(r"\d+(\.\d+)?", ra):
            return relative(float(ra), "Retry-After")
        try:
            return absolute(email.utils.parsedate_to_datetime(ra).timestamp(), "Retry-After（日期）")
        except Exception:
            pass

    # 標頭或內容裡夾帶的重置時間（OpenRouter 會把上游標頭放進 error.metadata.headers）
    blobs: Dict[str, str] = {}
    for k in ("x-ratelimit-reset", "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens",
              "anthropic-ratelimit-requests-reset", "anthropic-ratelimit-tokens-reset"):
        if _hdr(headers, k):
            blobs[k] = _hdr(headers, k)
    data: Any = None
    try:
        data = json.loads(body) if body else None
    except Exception:
        data = None
    if isinstance(data, list) and data:
        data = data[0]
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        meta_h = ((err.get("metadata") or {}).get("headers") or {}) if isinstance(err.get("metadata"), dict) else {}
        for k, v in (meta_h.items() if isinstance(meta_h, dict) else []):
            if "reset" in str(k).lower():
                blobs[str(k).lower()] = str(v)
    candidates = []
    for k, v in blobs.items():
        ep = _epoch_from_reset(v)
        if ep:
            candidates.append(absolute(ep, k))
            continue
        try:  # Anthropic 用 ISO 時間
            from datetime import datetime
            candidates.append(absolute(datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp(), k))
            continue
        except Exception:
            pass
        sec = _duration_seconds(v)
        if sec is not None:
            candidates.append(relative(sec, k))
    if candidates:
        return max(candidates, key=lambda c: c["until"])   # 多個限制時要等最晚的那個

    # Gemini：error.details[].retryDelay = "37s"
    if isinstance(err, dict):
        for det in err.get("details") or []:
            if isinstance(det, dict) and det.get("retryDelay"):
                sec = _duration_seconds(det["retryDelay"])
                if sec is not None:
                    return relative(sec, "retryDelay")
    m = re.search(r"retry (?:in|after) (\d+(?:\.\d+)?)\s*(ms|s|sec|seconds?|m|min|minutes?|h|hours?)?", body or "", re.I)
    if m:
        unit = (m.group(2) or "s").lower()
        mult = 0.001 if unit == "ms" else 60 if unit.startswith("m") and unit != "ms" else 3600 if unit.startswith("h") else 1
        return relative(float(m.group(1)) * mult, "回應內容")
    return {"until": None, "source": "", "offset": offset}


# ───────────────────────── 記錄與查詢 ─────────────────────────
def scope_key(full_id: str, status: int) -> str:
    """一律只暫停回錯的那個模型：實測 OpenRouter 餘額不足時付費模型回 402，同帳號的免費模型照樣能用，
    整個帳號一起停會誤殺可用的模型。"""
    return str(full_id or "")


# 402 裡代表「帳號沒餘額／沒開方案」的說法：同帳號所有付費模型都一樣不能用（免費模型照常）
NO_BALANCE_RE = re.compile(r"credit|balance|afford|payment|insufficient|subscription|billing", re.I)
PAID_SCOPE = "#paid"


def is_free_model(full_id: str) -> bool:
    mid = str(full_id or "").split(":", 1)[-1].lower()
    return mid.endswith(":free") or mid.endswith("/free")


# HTTP 402 的標準狀態文字，每個 402 都可能帶；它本身不代表「帳號沒餘額」，不能拿來判斷
_STATUS_PHRASE_RE = re.compile(r"payment\s+required", re.I)


def is_no_balance(status: int, error_text: str = "") -> bool:
    text = _STATUS_PHRASE_RE.sub(" ", error_text or "")
    return status == 402 and bool(NO_BALANCE_RE.search(text))


def is_quota_error(status: int, error_text: str = "") -> bool:
    if status == 402:
        return True
    if status == 429:
        return True
    return status in (403, 400) and bool(_QUOTA_WORDS.search(error_text or "")) and "quota" in (error_text or "").lower()


def record(full_id: str, status: int, retry: Optional[Dict[str, Any]] = None, error_text: str = "",
           host: str = "", local_now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """記下一次額度相關失敗；回傳這筆暫停紀錄（不是額度問題回 None）。"""
    if not full_id or not is_quota_error(status, error_text):
        return None
    now = time.time() if local_now is None else local_now
    retry = retry or {}
    key = scope_key(full_id, status)
    with _LOCK:
        data = _load()
        prev = data["entries"].get(key) or {}
        if prev.get("until") and now < float(prev["until"]):
            # 還在同一次暫停中（例如同一輪裡同帳號的其他模型也失敗）：不累加次數，只在服務商給了更晚的時間時延後
            new_until = retry.get("until")
            if new_until and float(new_until) > float(prev["until"]):
                prev["until"] = min(float(new_until), now + _MAX_WAIT)
                prev["source"] = retry.get("source") or prev.get("source")
                _save(data)
            return dict(prev)
        streak = int(prev.get("streak") or 0) + 1
        until = retry.get("until")
        source = retry.get("source") or ""
        if _ZERO_LIMIT.search(error_text or ""):
            # Gemini 等：「limit: 0」代表免費方案根本不給用這個模型，等幾十秒也不會好
            until, source = now + NO_FREE_TIER_SECONDS, "免費方案沒有開放這個模型（limit: 0），明天再測"
        elif not until or until <= now:
            until = now + RETEST_SECONDS
            source = "服務商沒有提供恢復時間，半小時後重新測試"
        until = min(float(until), now + _MAX_WAIT)
        entry = {
            "key": key, "status": status, "until": until, "source": source, "streak": streak,
            "since": prev.get("since") or now, "last_error": (error_text or "")[:300],
            "scope": "provider" if key != full_id else "model", "example_model": full_id,
        }
        data["entries"][key] = entry
        if is_no_balance(status, error_text) and ":" in full_id and not is_free_model(full_id):
            # 帳號沒餘額：同帳號的付費模型一起暫停，路由才不會每輪都被幾百個付費模型佔滿候選名額
            pkey = full_id.split(":", 1)[0] + PAID_SCOPE
            data["entries"][pkey] = dict(entry, key=pkey, scope="paid")
        if host and retry.get("offset") is not None:
            data["clock_offsets"][host] = {"offset": round(float(retry["offset"]), 3), "at": now}
        _save(data)
        return dict(entry)


BUSY_SECONDS = 3 * 60            # 伺服器忙碌（503／overloaded）：暫時的，幾分鐘後再試
NO_FREE_TIER_SECONDS = 24 * 3600  # 免費方案根本沒開放這個模型（limit: 0）：等一天再測，期間不浪費嘗試次數
_BUSY_WORDS = re.compile(r"high demand|overloaded|unavailable|try again later|temporarily", re.I)
_ZERO_LIMIT = re.compile(r"limit:\s*0\b|free.?tier[^\n]{0,80}limit:\s*0", re.I)


def is_busy_error(status: int, error_text: str = "") -> bool:
    return status in (503, 529) or (status in (500, 502) and bool(_BUSY_WORDS.search(error_text or "")))


def record_busy(full_id: str, status: int, error_text: str = "", local_now: Optional[float] = None
                ) -> Optional[Dict[str, Any]]:
    """伺服器暫時忙碌：短暫跳過這個模型（不累加退避次數），下一輪先用別的模型。"""
    if not full_id or not is_busy_error(status, error_text):
        return None
    now = time.time() if local_now is None else local_now
    with _LOCK:
        data = _load()
        prev = data["entries"].get(full_id) or {}
        if prev.get("until") and float(prev["until"]) > now + BUSY_SECONDS:
            return dict(prev)       # 已經有更長的額度暫停，不要縮短
        entry = dict(prev, key=full_id, status=status, until=now + BUSY_SECONDS, source="伺服器忙碌，幾分鐘後再試",
                     streak=int(prev.get("streak") or 0), since=prev.get("since") or now,
                     last_error=(error_text or "")[:300], scope="model", example_model=full_id)
        data["entries"][full_id] = entry
        _save(data)
        return dict(entry)


MISSING_SECONDS = 24 * 3600      # 服務商說沒有這個模型（404）：模型清單過期，等一天再測


def record_missing(full_id: str, status: int, error_text: str = "", local_now: Optional[float] = None
                   ) -> Optional[Dict[str, Any]]:
    """呼叫回 404（模型不存在／已下架）：這個模型暫停一天，不要每輪都浪費一次嘗試。"""
    if not full_id or status != 404:
        return None
    now = time.time() if local_now is None else local_now
    with _LOCK:
        data = _load()
        prev = data["entries"].get(full_id) or {}
        entry = dict(prev, key=full_id, status=404, until=now + MISSING_SECONDS,
                     source="服務商回報沒有這個模型（可能已下架），明天再測",
                     streak=int(prev.get("streak") or 0) + 1, since=prev.get("since") or now,
                     last_error=(error_text or "")[:300], scope="model", example_model=full_id)
        data["entries"][full_id] = entry
        _save(data)
        return dict(entry)


def record_too_large(full_id: str, error_text: str = "", local_now: Optional[float] = None
                     ) -> Optional[Dict[str, Any]]:
    """單次請求上限太小（精簡工具後還是放不下）：這個模型暫停一天，自動路由改用其他模型。"""
    if not full_id:
        return None
    now = time.time() if local_now is None else local_now
    with _LOCK:
        data = _load()
        prev = data["entries"].get(full_id) or {}
        entry = dict(prev, key=full_id, status=413, until=now + MISSING_SECONDS,
                     source="單次請求上限比 Syntra 的基本提示詞還小（免費方案限制），明天再測",
                     streak=int(prev.get("streak") or 0) + 1, since=prev.get("since") or now,
                     last_error=(error_text or "")[:300], scope="model", example_model=full_id)
        data["entries"][full_id] = entry
        _save(data)
        return dict(entry)


def blocked_until(full_id: str, local_now: Optional[float] = None) -> Optional[float]:
    """還在暫停中就回傳恢復時間（電腦時間）；可以用回 None。時間到的紀錄會自動解除（保留連續次數供下次退避）。"""
    now = time.time() if local_now is None else local_now
    full_id = str(full_id or "")
    keys = [full_id] + ([full_id.split(":", 1)[0]] if ":" in full_id else [])
    if ":" in full_id and not is_free_model(full_id):
        keys.append(full_id.split(":", 1)[0] + PAID_SCOPE)
    with _LOCK:
        data = _load()
        changed = False
        found = None
        for k in keys:
            e = data["entries"].get(k)
            if not e:
                continue
            if e.get("until") and now < float(e["until"]):
                found = max(found or 0.0, float(e["until"]))
            elif e.get("until"):
                e["until"] = None          # 時間到：自動恢復，下一次失敗會從更長的退避開始
                e["restored_at"] = now
                changed = True
        if changed:
            _save(data)
        return found


def is_available(full_id: str, local_now: Optional[float] = None) -> bool:
    return blocked_until(full_id, local_now) is None


def clear(full_id: str) -> None:
    """成功呼叫後清掉這個模型與其服務商的紀錄。"""
    full_id = str(full_id or "")
    keys = [full_id] + ([full_id.split(":", 1)[0]] if ":" in full_id else [])
    if ":" in full_id and not is_free_model(full_id):
        keys.append(full_id.split(":", 1)[0] + PAID_SCOPE)
    with _LOCK:
        data = _load()
        # 不能用 any()：它找到第一筆就停，後面的服務商／付費帳號暫停會漏清
        removed = [data["entries"].pop(k, None) for k in keys]
        if any(r is not None for r in removed):
            _save(data)


def active(local_now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    """目前暫停中的項目（給介面或 AI 說明用）。"""
    now = time.time() if local_now is None else local_now
    with _LOCK:
        return {k: dict(v) for k, v in _load()["entries"].items() if v.get("until") and now < float(v["until"])}


def describe(entry: Dict[str, Any]) -> str:
    until = entry.get("until")
    when = time.strftime("%m-%d %H:%M", time.localtime(until)) if until else "?"
    what = {"provider": "整個服務商帳號", "paid": "這個帳號的所有付費模型（免費模型照常）"}.get(
        entry.get("scope"), "這個模型")
    reason = {402: "餘額／方案不足", 429: "額度用完或請求太頻繁", 404: "沒有這個模型"}.get(int(entry.get("status") or 0), "額度問題")
    return f"{entry.get('key')}：{reason}，{what}暫停到 {when}（依據：{entry.get('source') or '退避'}）"
