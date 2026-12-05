# -*- coding: utf-8 -*-
"""
每個 API 的每日用量與剩餘額度（顯示在「設定 → API」）。

資料來源（都不寫死服務商；能拿到什麼就顯示什麼，拿不到就老實說）：
1. 本機自己記：每次呼叫模型的次數與 token（逐小時記，保留 3 天）
2. 回應標頭：任何 x-ratelimit-limit-* / x-ratelimit-remaining-*（例如 Mistral 的每分鐘、每月上限）
3. 額度用完的錯誤：Google 這類會寫出是哪個上限（每天／每分鐘、次數／token）與數值 → 記下來，
   之後用「上限 − 本機今天用量」估算剩餘
4. 帳號查詢端點：試 {base_url}/key 與 {base_url}/credits（OpenRouter 這類有提供：餘額、今天花費），
   不支援的服務商記住不再試
「今天」以服務商的每日重置時間為界（從額度錯誤學到的；不知道就用電腦本地午夜）。
不存任何金鑰。
"""
from __future__ import annotations

import datetime
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

_LOCK = threading.RLock()
_CACHE: Dict[str, Any] = {}
_KEEP_HOURS = 72
_BALANCE_TTL = 10 * 60          # 帳號查詢最多每 10 分鐘一次
_UNSUPPORTED_TTL = 24 * 3600    # 查詢端點不支援：一天後再試


def _file() -> Path:
    from . import runtime_paths as _rp
    d = _rp.writable_data_dir("model_quota")
    d.mkdir(parents=True, exist_ok=True)
    return d / "usage.json"


def _load() -> Dict[str, Any]:
    if "data" in _CACHE:
        return _CACHE["data"]
    try:
        data = json.loads(_file().read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    for k in ("hours", "headers", "limits", "balance", "resets"):
        data.setdefault(k, {})
    _CACHE["data"] = data
    return data


def _save() -> None:
    try:
        f = _file()
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(_load(), ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(f)
    except Exception:
        pass


def reset_cache() -> None:
    _CACHE.clear()


def provider_of(full_id: str) -> str:
    full_id = str(full_id or "")
    return full_id.split(":", 1)[0] if ":" in full_id else full_id


def _hour_key(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H")


def _hour_ts(key: str) -> float:
    return datetime.datetime.strptime(key, "%Y-%m-%d %H").timestamp()


# ───────────────────────── 記錄 ─────────────────────────
def _hdr_items(headers: Optional[Mapping[str, str]]):
    for k, v in (headers or {}).items():
        yield str(k).lower(), str(v)


def _learn_limits_from_error(model: str, body: str, now: float) -> List[Dict[str, Any]]:
    """從額度錯誤學上限：Google QuotaFailure（quotaId 帶 PerDay／PerMinute）＋ 訊息裡的 limit: N。"""
    learned: List[Dict[str, Any]] = []
    try:
        data = json.loads(body)
    except Exception:
        return learned
    if isinstance(data, list) and data:
        data = data[0]
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return learned
    msg = str(err.get("message") or "")
    values = {}
    for metric, val in re.findall(r"metric:\s*([\w./-]+)\s*,\s*limit:\s*(\d+)", msg):
        values[metric] = int(val)
    for det in err.get("details") or []:
        if not isinstance(det, dict):
            continue
        for v in det.get("violations") or []:
            qid = str(v.get("quotaId") or "")
            metric = str(v.get("quotaMetric") or "")
            window = "day" if "perday" in qid.lower() else "minute" if "perminute" in qid.lower() else ""
            if not window:
                continue
            kind = "tokens" if "token" in (qid + metric).lower() else "requests"
            value = v.get("quotaValue")
            if value is None:
                value = values.get(metric)
            learned.append({"model": (v.get("quotaDimensions") or {}).get("model") or model, "window": window,
                            "kind": kind, "limit": int(value) if value is not None else None, "at": now,
                            "id": qid})
    return learned


def observe(full_id: str, base_url: str, res: Dict[str, Any], now: Optional[float] = None) -> None:
    """每次呼叫模型後記錄（成功、失敗都記）。"""
    if not full_id:
        return
    now = time.time() if now is None else now
    prov = provider_of(full_id)
    with _LOCK:
        data = _load()
        hk = _hour_key(now)
        bucket = data["hours"].setdefault(prov, {}).setdefault(hk, {})
        m = bucket.setdefault(full_id, {"req": 0, "ok": 0, "tok": 0, "cost": 0.0})
        m["req"] += 1
        if res.get("ok"):
            m["ok"] += 1
            u = res.get("usage") or {}
            m["tok"] += int(u.get("total_tokens") or (int(u.get("prompt_tokens") or u.get("prompt") or 0)
                                                     + int(u.get("completion_tokens") or u.get("completion") or 0)))
            try:
                m["cost"] = round(m["cost"] + float(u.get("cost") or 0), 6)
            except Exception:
                pass
        # 回應標頭裡的上限／剩餘
        snap = {}
        for k, v in _hdr_items(res.get("resp_headers")):
            mm = re.match(r"x-ratelimit-(limit|remaining)-?(.*)$", k)
            if mm and re.fullmatch(r"-?\d+(\.\d+)?", v.strip()):
                snap.setdefault(mm.group(2) or "default", {})[mm.group(1)] = float(v)
        if snap:
            data["headers"][prov] = {"at": now, "values": snap}
        # 額度錯誤 → 學上限；有每日上限又有恢復時間 → 記下每日重置時間
        if int(res.get("status_code") or 0) == 429:
            body = str(res.get("error_body") or str(res.get("error") or "").split(": ", 1)[-1])
            learned = _learn_limits_from_error(full_id, body, now)
            for item in learned:
                data["limits"].setdefault(full_id, {})[f"{item['window']}:{item['kind']}"] = item
            until = (res.get("retry") or {}).get("until")
            if until and any(i["window"] == "day" for i in learned):
                data["resets"][prov] = {"next": float(until), "at": now}
        # 清掉太舊的
        cutoff = _hour_key(now - _KEEP_HOURS * 3600)
        for p, hours in data["hours"].items():
            for h in [h for h in hours if h < cutoff]:
                hours.pop(h, None)
        _save()


# ───────────────────────── 帳號查詢（有提供才有） ─────────────────────────
def _num(v: Any) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except Exception:
        return None


def fetch_balance(prov: str, base_url: str, api_key: str, force: bool = False,
                  now: Optional[float] = None, http=None) -> Optional[Dict[str, Any]]:
    """試 {base_url}/key 與 {base_url}/credits；回傳 {credits_left, usage_today, limit_remaining, ...}。"""
    now = time.time() if now is None else now
    base = str(base_url or "").rstrip("/")
    if not base or not api_key or "127.0.0.1" in base or "localhost" in base:
        return None
    with _LOCK:
        cached = _load()["balance"].get(prov)
    if cached and not force:
        ttl = _UNSUPPORTED_TTL if cached.get("unsupported") else _BALANCE_TTL
        if now - float(cached.get("at") or 0) < ttl:
            return None if cached.get("unsupported") else cached
    import httpx
    client = http or httpx.Client(timeout=10, trust_env=False)
    info: Dict[str, Any] = {"at": now}
    try:
        for path in ("/key", "/credits"):
            try:
                r = client.get(base + path, headers={"Authorization": f"Bearer {api_key}"})
            except Exception:
                continue
            if r.status_code != 200:
                continue
            try:
                d = r.json()
            except Exception:
                continue
            d = d.get("data", d) if isinstance(d, dict) else {}
            if not isinstance(d, dict):
                continue
            if "total_credits" in d:
                tc, tu = _num(d.get("total_credits")), _num(d.get("total_usage"))
                if tc is not None and tu is not None:
                    info["credits_total"], info["credits_used"] = tc, tu
                    info["credits_left"] = round(tc - tu, 6)
            for src, dst in (("limit_remaining", "limit_remaining"), ("limit", "limit"),
                             ("usage_daily", "usage_today"), ("limit_reset", "limit_reset"),
                             ("is_free_tier", "is_free_tier")):
                if d.get(src) is not None:
                    info[dst] = d[src]
    finally:
        if http is None:
            client.close()
    if len(info) == 1:
        info["unsupported"] = True
    with _LOCK:
        _load()["balance"][prov] = info
        _save()
    return None if info.get("unsupported") else info


# ───────────────────────── 給設定頁的摘要 ─────────────────────────
def _day_start(prov: str, now: float) -> float:
    """這個服務商「今天」從什麼時候算起：學到的每日重置時間（往前推到最近一次），不知道就用本地午夜。"""
    r = (_load()["resets"].get(prov) or {}).get("next")
    if r:
        r = float(r)
        while r > now:
            r -= 86400
        while r + 86400 <= now:
            r += 86400
        return r
    d = datetime.datetime.fromtimestamp(now)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def usage_today(prov: str, now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    now = time.time() if now is None else now
    start = _day_start(prov, now)
    out: Dict[str, Dict[str, Any]] = {}
    with _LOCK:
        for hk, models in (_load()["hours"].get(prov) or {}).items():
            # 逐小時記錄：開始時間落在今天範圍內的那一格才算（重置時間在整點附近，誤差最多一小時）
            if _hour_ts(hk) + 3600 <= start:
                continue
            for fid, m in models.items():
                t = out.setdefault(fid, {"req": 0, "ok": 0, "tok": 0, "cost": 0.0})
                for k in t:
                    t[k] += m.get(k, 0)
    return out


def provider_summary(prov: str, base_url: str = "", now: Optional[float] = None) -> Dict[str, Any]:
    """一個服務商今天的用量、剩餘額度（能知道多少就給多少）、暫停中的模型。"""
    now = time.time() if now is None else now
    used = usage_today(prov, now)
    with _LOCK:
        data = _load()
        hdr = data["headers"].get(prov)
        bal = data["balance"].get(prov)
        limits = {fid: v for fid, v in data["limits"].items() if provider_of(fid) == prov}
    is_local = "127.0.0.1" in base_url or "localhost" in base_url
    remain_lines: List[str] = []
    if is_local:
        remain_lines.append("本機模型，不限額度")
    if bal and not bal.get("unsupported"):
        if bal.get("credits_left") is not None:
            left = float(bal["credits_left"])
            line = (f"帳戶餘額 ${left:.4f}（儲值 ${bal.get('credits_total', 0):.2f}，"
                    f"已用 ${bal.get('credits_used', 0):.4f}）")
            if left <= 0:
                line += " → 餘額已用完：付費模型可能被拒絕（HTTP 402），免費模型仍可使用"
            remain_lines.append(line)
        if bal.get("limit_remaining") is not None:
            remain_lines.append(f"金鑰剩餘額度 ${float(bal['limit_remaining']):.4f}")
        if bal.get("usage_today") is not None:
            remain_lines.append(f"今天已花費 ${float(bal['usage_today']):.4f}")
    if hdr and now - float(hdr.get("at") or 0) < 24 * 3600:
        label = {"req-minute": "每分鐘請求", "tokens-minute": "每分鐘 token", "tokens-month": "每月 token",
                 "req-day": "每天請求", "requests": "請求", "tokens": "token"}
        for win, v in sorted(hdr["values"].items()):
            if "remaining" in v or "limit" in v:
                rem = v.get("remaining")
                lim = v.get("limit")
                name = label.get(win, win)
                txt = f"{name}：剩 {int(rem)}" if rem is not None else f"{name}："
                if lim is not None:
                    txt += f" / 上限 {int(lim)}"
                remain_lines.append(txt + f"（{datetime.datetime.fromtimestamp(hdr['at']).strftime('%H:%M')} 回應）")
    models: List[Dict[str, Any]] = []
    for fid in sorted(set(used) | set(limits), key=lambda f: -used.get(f, {}).get("req", 0)):
        u = used.get(fid, {"req": 0, "ok": 0, "tok": 0, "cost": 0.0})
        row = {"model": fid.split(":", 1)[-1], "full_id": fid, "req": u["req"], "ok": u["ok"], "tok": u["tok"]}
        day_req = (limits.get(fid) or {}).get("day:requests")
        day_tok = (limits.get(fid) or {}).get("day:tokens")
        if day_req and day_req.get("limit") is not None:
            row["day_limit_req"] = day_req["limit"]
            row["day_left_req"] = max(0, int(day_req["limit"]) - u["ok"])
        if day_tok and day_tok.get("limit") is not None:
            row["day_limit_tok"] = day_tok["limit"]
            row["day_left_tok"] = max(0, int(day_tok["limit"]) - u["tok"])
        try:
            from . import quota_cooldown as _qc
            until = _qc.blocked_until(fid, now)
            if until:
                row["paused_until"] = until
        except Exception:
            pass
        models.append(row)
    return {
        "provider": prov, "is_local": is_local, "day_start": _day_start(prov, now),
        "today_req": sum(u["req"] for u in used.values()), "today_ok": sum(u["ok"] for u in used.values()),
        "today_tok": sum(u["tok"] for u in used.values()),
        "remaining": remain_lines, "models": models,
        "remaining_known": bool(remain_lines) or any("day_left_req" in m or "day_left_tok" in m for m in models),
    }


def format_summary(name: str, s: Dict[str, Any], max_models: int = 6) -> str:
    """設定頁顯示用的純文字。"""
    start = datetime.datetime.fromtimestamp(s["day_start"]).strftime("%m-%d %H:%M")
    lines = [f"今天（{start} 起）：呼叫 {s['today_req']} 次、成功 {s['today_ok']} 次、{s['today_tok']:,} tokens"]
    if s["remaining"]:
        lines += ["剩餘：" + r for r in s["remaining"]]
    elif not s["is_local"]:
        lines.append("剩餘：這家服務商沒有提供額度查詢；額度用完時會自動記下上限，之後就能估算剩餘")
    for m in s["models"][:max_models]:
        t = f"・{m['model']}：今天 {m['req']} 次"
        if "day_left_req" in m:
            t += f"，每日上限 {m['day_limit_req']} 次 → 估計剩 {m['day_left_req']} 次"
        if "day_left_tok" in m:
            t += f"，每日 token 上限 {m['day_limit_tok']:,} → 估計剩 {m['day_left_tok']:,}"
        if m.get("paused_until"):
            t += f"，⏳ 暫停到 {datetime.datetime.fromtimestamp(m['paused_until']).strftime('%m-%d %H:%M')}"
        lines.append(t)
    if len(s["models"]) > max_models:
        lines.append(f"…另有 {len(s['models']) - max_models} 個模型")
    return "\n".join(lines)
