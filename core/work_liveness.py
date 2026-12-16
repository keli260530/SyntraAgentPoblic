# -*- coding: utf-8 -*-
"""
判斷「沒有輸出」是在努力做事，還是真的卡住了（只看作業系統提供的資訊，不認任何工具或模型名稱）：

- 自己的程序與它開出來的子程序（例如執行中的指令、轉檔程式、MCP 伺服器）有沒有在用 CPU。
- 本機模型伺服器（依目前模型的連線網址找出在那個連接埠聽的程序）有沒有在用 CPU——
  本機模型在想長回答或處理大量內容時，Syntra 自己是閒著等的，但模型伺服器是滿載的。
"""
from __future__ import annotations

import time
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

try:
    import psutil
except Exception:  # pragma: no cover
    psutil = None


def _tree_cpu_seconds(pid: Optional[int] = None) -> float:
    if psutil is None:
        return 0.0
    try:
        root = psutil.Process(pid) if pid else psutil.Process()
        procs = [root] + root.children(recursive=True)
    except Exception:
        return 0.0
    total = 0.0
    for p in procs:
        try:
            t = p.cpu_times()
            total += float(t.user) + float(t.system)
        except Exception:
            continue
    return total


class TreeActivity:
    """記住上次量到的 CPU 時間，下次問「這段期間有沒有在做事」。"""

    def __init__(self, pid: Optional[int] = None, min_cpu_ratio: float = 0.02):
        self.pid = pid
        self.min_cpu_ratio = min_cpu_ratio
        self._last = (time.monotonic(), _tree_cpu_seconds(pid))

    def busy(self) -> Optional[bool]:
        """上次量到現在，CPU 使用超過一小段比例就算在做事；量不到回傳 None。"""
        if psutil is None:
            return None
        now, cpu = time.monotonic(), _tree_cpu_seconds(self.pid)
        t0, c0 = self._last
        self._last = (now, cpu)
        span = max(0.001, now - t0)
        return (cpu - c0) / span >= self.min_cpu_ratio


def _listening_pid(port: int) -> Optional[int]:
    if psutil is None or not port:
        return None
    try:
        for c in psutil.net_connections(kind="tcp"):
            if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port and c.pid:
                return c.pid
    except Exception:
        return None
    return None


_SERVER_CACHE: Dict[int, Tuple[float, Optional[int]]] = {}


def local_server_busy(base_url: str, sample_sec: float = 0.5) -> Optional[bool]:
    """本機模型伺服器（127.0.0.1／localhost 上的連接埠）現在有沒有在運算。不是本機網址或量不到回傳 None。"""
    try:
        u = urlparse(base_url or "")
        if (u.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
            return None
        port = u.port or (443 if u.scheme == "https" else 80)
    except Exception:
        return None
    hit = _SERVER_CACHE.get(port)
    if hit and time.monotonic() - hit[0] < 60 and hit[1]:
        pid = hit[1]
    else:
        # 只在真的重新查過時才更新時間；命中快取不續命，否則 60 秒永遠不會到、伺服器重啟換了 pid 也查不到
        pid = _listening_pid(port)
        _SERVER_CACHE[port] = (time.monotonic(), pid)
    try:
        if pid and not psutil.pid_exists(pid):
            pid = _listening_pid(port)
            _SERVER_CACHE[port] = (time.monotonic(), pid)
    except Exception:
        pass
    if not pid:
        return None
    try:
        p = psutil.Process(pid)
        c0 = sum(p.cpu_times()[:2])
        time.sleep(sample_sec)
        c1 = sum(p.cpu_times()[:2])
        return (c1 - c0) / sample_sec >= 0.05
    except Exception:
        return None


def fmt_elapsed(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60} 分 {s % 60} 秒" if s >= 60 else f"{s} 秒"
