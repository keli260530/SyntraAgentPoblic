# -*- coding: utf-8 -*-
"""
長駐 Windows OCR 引擎（Windows.Media.Ocr）。

舊做法每次都冷啟動一個 powershell.exe 並重新載入 WinRT（約 1.5~2.5 秒），而且只回傳文字，
把每個字的位置（BoundingRect）丟掉了。這裡改成：

- 一條長駐的 PowerShell 程序，用 stdin/stdout 一行一個請求；第一次之後每張圖只要幾十到幾百毫秒。
- 回傳每一行與每個字的方框，呼叫端可以換算回螢幕座標，直接點「確認」之類的文字。
- 長駐程序壞掉／逾時就殺掉重開；再失敗就退回一次性執行，不影響原本功能。
- 閒置太久（預設 5 分鐘）自動關閉，不常駐吃資源。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_END = "__SYNTRA_OCR_END__"

_SERVER_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$t) { $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op)); [void]$task.Wait(-1); $task.Result }
[void][Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
[void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
Write-Output '__SYNTRA_OCR_READY__'
while ($true) {
    $p = [Console]::In.ReadLine()
    if ($null -eq $p -or $p -eq '__QUIT__') { break }
    try {
        if ($null -eq $engine) { throw 'NO_OCR_ENGINE' }
        $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($p)) ([Windows.Storage.StorageFile])
        $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        try {
            $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
        } finally { $stream.Dispose() }
        $lines = @()
        foreach ($line in $result.Lines) {
            $ws = @()
            foreach ($w in $line.Words) {
                $r = $w.BoundingRect
                $ws += ,@{ t = $w.Text; x = [int]$r.X; y = [int]$r.Y; w = [int]$r.Width; h = [int]$r.Height }
            }
            $lines += ,@{ text = $line.Text; words = $ws }
        }
        Write-Output (@{ ok = $true; lines = $lines } | ConvertTo-Json -Depth 6 -Compress)
    } catch {
        Write-Output (@{ ok = $false; error = [string]$_ } | ConvertTo-Json -Compress)
    }
    Write-Output '__SYNTRA_OCR_END__'
}
"""

_CJK = r"[　-鿿＀-￯]"
_CJK_GAP = re.compile(rf"(?<={_CJK})\s+(?={_CJK})")


def _join_words(words: List[Dict[str, Any]]) -> str:
    """把一行的字接回去：中文字之間不加空白，其他照 Windows OCR 原樣用空白分隔。"""
    return _CJK_GAP.sub("", " ".join(str(w.get("t", "")) for w in words)).strip()


class _OcrServer:
    def __init__(self, idle_shutdown_sec: float = 300.0):
        self._proc: Optional[subprocess.Popen] = None
        self._script: Optional[str] = None
        self._lock = threading.Lock()
        self._last_used = 0.0
        self._idle_shutdown_sec = idle_shutdown_sec
        self._reaper: Optional[threading.Thread] = None

    # ---------------- 程序管理
    def _start(self, timeout: float) -> None:
        self._stop()
        fd, script = tempfile.mkstemp(suffix=".ps1", prefix="syntra_ocr_")
        os.close(fd)
        Path(script).write_text(_SERVER_PS, encoding="utf-8-sig")
        self._script = script
        self._proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        line = self._readline(timeout)
        if line is None or "__SYNTRA_OCR_READY__" not in line:
            self._stop()
            raise RuntimeError("OCR 引擎啟動失敗")
        if self._reaper is None or not self._reaper.is_alive():
            self._reaper = threading.Thread(target=self._reap_idle, daemon=True, name="syntra-ocr-reaper")
            self._reaper.start()

    def _stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.poll() is None:
                    try:
                        proc.stdin.write("__QUIT__\n")
                        proc.stdin.flush()
                        proc.wait(timeout=1.5)
                    except Exception:
                        pass
                if proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
        if self._script:
            try:
                os.remove(self._script)
            except OSError:
                pass
            self._script = None

    def _reap_idle(self) -> None:
        while True:
            time.sleep(30)
            with self._lock:
                if self._proc is None:
                    return
                if time.time() - self._last_used > self._idle_shutdown_sec:
                    self._stop()
                    return

    def _readline(self, timeout: float) -> Optional[str]:
        """有逾時的 readline：用另一條執行緒讀，主執行緒等。"""
        proc = self._proc
        if proc is None or proc.stdout is None:
            return None
        box: List[Optional[str]] = [None]

        def _rd():
            try:
                box[0] = proc.stdout.readline()
            except Exception:
                box[0] = None

        t = threading.Thread(target=_rd, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            return None
        return box[0] if box[0] else None

    # ---------------- 請求
    def recognize(self, path: str, timeout: float = 30.0) -> Dict[str, Any]:
        with self._lock:
            self._last_used = time.time()
            for attempt in range(2):
                if self._proc is None or self._proc.poll() is not None:
                    self._start(timeout=max(10.0, timeout))
                try:
                    self._proc.stdin.write(str(path) + "\n")
                    self._proc.stdin.flush()
                except Exception:
                    self._stop()
                    continue
                payload = None
                deadline = time.time() + timeout
                while time.time() < deadline:
                    ln = self._readline(max(0.1, deadline - time.time()))
                    if ln is None:
                        break
                    ln = ln.strip()
                    if ln == _END:
                        break
                    if ln.startswith("{"):
                        payload = ln
                if payload is None:
                    self._stop()   # 卡住或壞掉 → 下一輪重開
                    continue
                self._last_used = time.time()
                data = json.loads(payload)
                if not data.get("ok"):
                    err = str(data.get("error") or "")
                    if "NO_OCR_ENGINE" in err:
                        raise RuntimeError("這台電腦沒有可用的 Windows OCR 語言套件")
                    raise RuntimeError(err[-300:] or "OCR 失敗")
                return data
            raise RuntimeError("OCR 引擎沒有回應")

    def shutdown(self) -> None:
        with self._lock:
            self._stop()


_server = _OcrServer()


def _normalize(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    lines = data.get("lines") or []
    if isinstance(lines, dict):   # PowerShell 只有一個元素時不會包成陣列
        lines = [lines]
    out = []
    for ln in lines:
        words = ln.get("words") or []
        if isinstance(words, dict):
            words = [words]
        words = [w for w in words if isinstance(w, dict)]
        if not words:
            continue
        x0 = min(int(w["x"]) for w in words)
        y0 = min(int(w["y"]) for w in words)
        x1 = max(int(w["x"]) + int(w["w"]) for w in words)
        y1 = max(int(w["y"]) + int(w["h"]) for w in words)
        out.append({"text": _join_words(words), "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0,
                    "words": [{"text": str(w["t"]), "x": int(w["x"]), "y": int(w["y"]),
                               "w": int(w["w"]), "h": int(w["h"])} for w in words]})
    return out


def ocr_image_lines(path: str, timeout: float = 30.0) -> List[Dict[str, Any]]:
    """對圖片做 OCR，回傳每行文字與方框（圖片像素座標）：
    [{"text", "x", "y", "w", "h", "words": [{"text","x","y","w","h"}]}]"""
    return _normalize(_server.recognize(str(Path(path).resolve()), timeout=timeout))


def shutdown() -> None:
    _server.shutdown()


# ---------------------------------------------------------------- 找字
def _norm_text(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def find_text(lines: List[Dict[str, Any]], query: str, max_hits: int = 10) -> List[Dict[str, Any]]:
    """在 OCR 結果裡找文字。先找完全吻合的連續字組，再退回包含該字串的整行。
    回傳 [{"text", "x", "y", "w", "h", "exact": bool}]（圖片像素座標）。"""
    q = _norm_text(query)
    if not q:
        return []
    hits: List[Dict[str, Any]] = []
    for ln in lines:
        words = ln.get("words") or []
        before = len(hits)
        # 連續字組：找出剛好拼成 query 的最短連續字
        for i in range(len(words)):
            acc = ""
            for j in range(i, len(words)):
                acc += _norm_text(words[j]["text"])
                if len(acc) > len(q) + 4:
                    break
                if q in acc:
                    seg = words[i:j + 1]
                    x0 = min(w["x"] for w in seg)
                    y0 = min(w["y"] for w in seg)
                    x1 = max(w["x"] + w["w"] for w in seg)
                    y1 = max(w["y"] + w["h"] for w in seg)
                    hits.append({"text": "".join(w["text"] for w in seg), "x": x0, "y": y0,
                                 "w": x1 - x0, "h": y1 - y0, "exact": acc == q})
                    break
            else:
                continue
        if len(hits) == before and q in _norm_text(ln.get("text")):
            hits.append({"text": ln["text"], "x": ln["x"], "y": ln["y"], "w": ln["w"], "h": ln["h"], "exact": False})
    # 有完全吻合的就只留完全吻合的；再去重（同一行可能從不同起點命中）
    if any(h["exact"] for h in hits):
        hits = [h for h in hits if h["exact"]]
    uniq, seen = [], set()
    for h in sorted(hits, key=lambda h: (not h["exact"], h["w"] * h["h"])):
        key = (h["x"] // 4, h["y"] // 4)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(h)
    return uniq[:max_hits]
