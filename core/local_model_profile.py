# -*- coding: utf-8 -*-
"""
本機模型實際能力偵測（不寫死任何模型名稱）：
- 直接問 Ollama 每個模型「支不支援工具呼叫／看圖」與「檔案多大」（/api/show、/api/tags）。
- 偵測這台電腦的顯示卡記憶體，判斷模型放不放得進顯示卡；放不下的會有一大半跑在 CPU 上，非常慢。
路由用這些結果排序：要用工具的回合不派給不支援工具的模型；放不下顯示卡的模型排在雲端模型後面（仍保留當斷網備援）。
任何偵測失敗都回傳「不知道」（None），不影響原本的路由。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.request
from typing import Any, Dict, Optional

_CACHE: Dict[str, Dict[str, Any]] = {}
_CACHE_TTL = 600.0
_VRAM: Dict[str, Any] = {}


def _ollama_root(base_url: str) -> str:
    root = (base_url or "").rstrip("/")
    for suffix in ("/v1", "/api"):
        if root.endswith(suffix):
            root = root[: -len(suffix)]
    return root


def _post_json(url: str, payload: Dict[str, Any], timeout: float = 2.5) -> Optional[Dict[str, Any]]:
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return None


def _get_json(url: str, timeout: float = 2.5) -> Optional[Dict[str, Any]]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return None


def model_profile(base_url: str, model_id: str, fetch=None) -> Dict[str, Any]:
    """{"tools": bool|None, "vision": bool|None, "size": bytes|None}；問不到就是 None。fetch 可注入假資料供測試。"""
    key = f"{_ollama_root(base_url)}|{model_id}"
    hit = _CACHE.get(key)
    if hit and time.time() - hit["_ts"] < _CACHE_TTL:
        return hit
    prof: Dict[str, Any] = {"tools": None, "vision": None, "size": None, "context": None}
    root = _ollama_root(base_url)
    show = fetch("show", model_id) if fetch else _post_json(f"{root}/api/show", {"model": model_id})
    if isinstance(show, dict) and isinstance(show.get("capabilities"), list):
        caps = {str(c).lower() for c in show["capabilities"]}
        prof["tools"] = "tools" in caps
        prof["vision"] = "vision" in caps
        if fetch is None:  # 真的問過 Ollama 才記：實測事實讓 Ollama 沒開時路由也知道能不能看圖、呼叫工具
            try:
                from core import model_tier_book
                model_tier_book.record_measured(model_id, vision=prof["vision"], tools=prof["tools"])
            except Exception:
                pass
    if isinstance(show, dict):
        for k, v in (show.get("model_info") or {}).items():
            if str(k).endswith(".context_length") and isinstance(v, (int, float)):
                prof["context"] = int(v)  # 模型理論上限
                break
        m = re.search(r"num_ctx\s+(\d+)", str(show.get("parameters") or ""))
        if m:
            prof["context"] = min(prof["context"] or 10**9, int(m.group(1)))
    # 實際執行時開的上下文（Ollama 常只開 4K～16K，比模型上限小很多）：模型已載入時以這個為準，
    # 沒載入時用 Ollama 的預設值（環境變數 OLLAMA_CONTEXT_LENGTH）
    env_ctx = (os.environ.get("OLLAMA_CONTEXT_LENGTH") or "").strip()
    if env_ctx.isdigit():
        prof["context"] = min(prof["context"] or 10**9, int(env_ctx))
    ps = fetch("ps", model_id) if fetch else _get_json(f"{root}/api/ps")
    if isinstance(ps, dict):
        for m in ps.get("models") or []:
            if (m.get("name") == model_id or m.get("model") == model_id) and m.get("context_length"):
                prof["context"] = min(prof["context"] or 10**9, int(m["context_length"]))
                break
    tags = fetch("tags", model_id) if fetch else _get_json(f"{root}/api/tags")
    if isinstance(tags, dict):
        for m in tags.get("models") or []:
            if m.get("name") == model_id or m.get("model") == model_id:
                prof["size"] = int(m.get("size") or 0) or None
                break
    prof["_ts"] = time.time()
    _CACHE[key] = prof
    return prof


def gpu_vram_bytes(runner=None) -> Optional[int]:
    """這台電腦最大一張顯示卡的記憶體（NVIDIA 用 nvidia-smi；其他廠牌讀 Windows 顯示卡資訊）。問不到回傳 None。"""
    if "value" in _VRAM and runner is None:
        return _VRAM["value"]
    best: Optional[int] = None
    run = runner or (lambda cmd: subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=4,
                                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout)
    try:
        out = run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"])
        vals = [int(float(x.strip())) * 1024 * 1024 for x in (out or "").splitlines() if x.strip()]
        best = max(vals) if vals else None
    except Exception:
        best = None
    if best is None and runner is None:
        best = _registry_vram_bytes()   # AMD / Intel：顯示卡驅動寫在登錄檔的 64 位元記憶體大小
    if best is None:
        try:  # 最後才用 AdapterRAM：它是 32 位元欄位，最多只能表示 4GB
            out = run(["powershell", "-NoProfile", "-Command",
                       "(Get-CimInstance Win32_VideoController | Measure-Object AdapterRAM -Maximum).Maximum"])
            v = int(str(out).strip() or 0)
            # 接近 4GB 的值多半是「被截斷」：實際可能是 8GB、16GB，當作不知道，不拿來判斷放不放得下
            best = v if 512 * 1024 * 1024 < v < 4 * 1024 ** 3 - 64 * 1024 ** 2 else None
        except Exception:
            best = None
    if runner is None:
        _VRAM["value"] = best
    return best


_DISPLAY_CLASS = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"


def _registry_vram_bytes() -> Optional[int]:
    """讀每張顯示卡驅動登記的 HardwareInformation.qwMemorySize（64 位元，不受 4GB 上限影響）。"""
    try:
        import winreg
    except ImportError:
        return None
    best: Optional[int] = None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _DISPLAY_CLASS) as cls:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(cls, i)
                except OSError:
                    break
                i += 1
                if not sub.isdigit():
                    continue
                try:
                    with winreg.OpenKey(cls, sub) as k:
                        raw, _t = winreg.QueryValueEx(k, "HardwareInformation.qwMemorySize")
                except OSError:
                    continue
                v = int.from_bytes(raw[:8], "little") if isinstance(raw, (bytes, bytearray)) else int(raw)
                if v > 512 * 1024 * 1024:
                    best = max(best or 0, v)
    except OSError:
        return None
    return best


def fits_gpu(size: Optional[int], vram: Optional[int], headroom: float = 0.9) -> Optional[bool]:
    """模型檔放得進顯示卡嗎（保留一成給上下文與系統）。資訊不足回傳 None。"""
    if not size or not vram:
        return None
    return size <= vram * headroom
