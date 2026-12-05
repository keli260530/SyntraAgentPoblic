# -*- coding: utf-8 -*-
"""
通用影片觀看與時間軸感知引擎（嚴禁寫死任何軟體名稱、網站或固定快捷鍵）。

支援三種通用影片感知模式（皆為純被動觀察，不搶焦點、不干擾觀影、不觸發游標轉圈）：
1. **本機影片檔 (`source="file"`)**：
   透過 OpenCV 動態解碼，以快速時間軸跳轉 + 縮圖灰階差異偵測場景切換點，
   自動擷取具時間戳的關鍵影格，並自動探尋同目錄的外掛字幕檔（.srt / .vtt / .ass / .lrc）。
2. **即時播放視窗 / 螢幕 (`source="window"` / `"screen"`)**：
   透過長駐背景 WGC 擷取在觀察區間內持續抽樣，計算影格變化量自動去重並判斷影片是否正在播放或暫停，
   搭配 Windows 原生 OCR（擷取畫面底部字幕帶）與 OS 無障礙樹（讀取標題、時間軸或即時字幕文字）。
3. **時間軸分鏡拼接 (`build_storyboard`)**：
   將多張關鍵影格拼成附有 `[MM:SS]` 時間標籤的高對比分鏡總覽圖，讓單圖與多圖 VLM 皆能完整理解時間先後與動作變化。
"""
from __future__ import annotations

import base64
import ctypes
import io
import mimetypes
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

from PIL import Image, ImageDraw, ImageFont

try:
    import cv2 as _cv2
except Exception:  # pragma: no cover
    _cv2 = None

try:
    import numpy as _np
except Exception:  # pragma: no cover
    _np = None


_SUBTITLE_EXTS = (".srt", ".vtt", ".ass", ".ssa", ".lrc")
_PS_ENV_RE = re.compile(r"\$env:([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)
_KNOWN_FOLDER_GUIDS = {
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
    "videos": "{18989B1D-99B5-455B-841C-AB7C74E4DDFC}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
}
_FOLDER_ALIAS_MAP = {
    "desktop": "desktop", "桌面": "desktop",
    "downloads": "downloads", "download": "downloads", "下載": "downloads", "下載區": "downloads",
    "videos": "videos", "video": "videos", "影片": "videos", "視訊": "videos", "視頻": "videos",
    "documents": "documents", "document": "documents", "文件": "documents", "我的文件": "documents",
    "recordings": "recordings", "recording": "recordings", "錄影": "recordings", "錄製": "recordings",
}


def get_runtime_base_dir() -> Path:
    """動態取得執行期根目錄（同時支援原始碼執行與 PyInstaller 打包執行檔）。"""
    from core import runtime_paths as _rp
    return _rp.runtime_base_dir()


def discover_known_folders() -> Dict[str, Path]:
    """動態偵測目前使用者電腦上真實的系統媒體與工作目錄（不寫死任何使用者名稱或磁碟機）。"""
    from core import runtime_paths as _rp
    return _rp.discover_user_media_folders()


def expand_dynamic_path(raw: str) -> str:
    """展開各種動態路徑寫法（引號、file:/// URI、$env:VAR、%VAR%、$VAR、~）。"""
    from core import runtime_paths as _rp
    return _rp.expand_path(raw)


def _looks_like_video_file(p: Path) -> bool:
    """動態透過 MIME 型別判斷檔案是否為影片（不靠寫死單一格式）。"""
    if not p.is_file():
        return False
    mime, _ = mimetypes.guess_type(str(p))
    if mime and mime.startswith("video/"):
        return True
    # 常見影片容器於部分 Windows 登錄檔未註冊 MIME（如 .mkv/.flv/.ts/.m4v）
    return p.suffix.lower() in (".mkv", ".webm", ".m4v", ".flv", ".ts", ".m2ts", ".mov", ".mp4", ".avi", ".wmv")


def _newest_video_in_dir(folder: Path) -> Optional[Path]:
    try:
        vids = [f for f in folder.iterdir() if _looks_like_video_file(f)]
    except OSError:
        return None
    if not vids:
        return None
    vids.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    return vids[0]


def resolve_video_path(
    raw_path: str,
    *,
    extra_search_dirs: Optional[Sequence[Path]] = None,
    allow_windows_search: bool = True,
) -> Tuple[Optional[Path], Dict[str, Any]]:
    """
    動態適應各種路徑寫法以定位本機影片檔：
    - 展開環境變數（%USERPROFILE%、$env:USERPROFILE、~、file:///）
    - 展開邏輯資料夾前綴（桌面/xxx、下載/xxx、影片/xxx、錄影/xxx）至真實 OS 已知資料夾
    - 若傳入資料夾，自動挑選該資料夾內最新修改的影片檔
    - 若為相對路徑或僅檔名，動態依序搜尋工作目錄、目前目錄、錄影目錄、OS 已知媒體目錄與 Windows 搜尋索引
    """
    expanded = expand_dynamic_path(raw_path)
    if not expanded:
        return None, {"resolution": "empty", "searched_dirs": []}

    known = discover_known_folders()

    # 1. 邏輯資料夾前綴轉換（例：「桌面/demo.mp4」、「影片」、「downloads\clip.mp4」）
    norm_slash = expanded.replace("\\", "/")
    parts = [seg for seg in norm_slash.split("/") if seg]
    if parts:
        head_key = _FOLDER_ALIAS_MAP.get(parts[0].lower())
        if head_key and head_key in known:
            mapped = known[head_key].joinpath(*parts[1:]) if len(parts) > 1 else known[head_key]
            expanded = str(mapped)

    direct = Path(expanded)
    if direct.is_file():
        return direct.resolve(), {"resolution": "direct_file", "searched_dirs": [str(direct.parent)]}
    if direct.is_dir():
        newest = _newest_video_in_dir(direct)
        if newest is not None:
            return newest.resolve(), {"resolution": "newest_in_dir", "searched_dirs": [str(direct)]}
        return None, {"resolution": "dir_has_no_video", "searched_dirs": [str(direct)]}

    # 2. 相對路徑或僅檔名：在動態探索到的目錄清單中依序尋找
    search_dirs: List[Path] = []
    seen_dirs = set()

    def _add_dir(d: Optional[Path]):
        if d is None:
            return
        try:
            r = d.resolve()
        except Exception:
            r = d
        key = str(r).lower()
        if key not in seen_dirs and r.is_dir():
            seen_dirs.add(key)
            search_dirs.append(r)

    for d in (extra_search_dirs or ()):
        _add_dir(Path(d))
    _add_dir(Path.cwd())
    _add_dir(get_runtime_base_dir())
    for k in ("recordings", "videos", "downloads", "desktop", "documents", "onedrive", "onedriveconsumer", "onedrivecommercial"):
        _add_dir(known.get(k))

    rel_p = Path(expanded)
    name_low = rel_p.name.lower()
    stem_low = rel_p.stem.lower()
    stem_candidates: List[Path] = []

    for base in search_dirs:
        cand = base / rel_p
        if cand.is_file():
            return cand.resolve(), {"resolution": "relative_match", "searched_dirs": [str(d) for d in search_dirs]}
        try:
            for item in base.iterdir():
                if not item.is_file():
                    continue
                ilow = item.name.lower()
                if ilow == name_low:
                    return item.resolve(), {"resolution": "filename_match", "searched_dirs": [str(d) for d in search_dirs]}
                if _looks_like_video_file(item) and (item.stem.lower() == stem_low or (len(stem_low) >= 2 and stem_low in ilow)):
                    stem_candidates.append(item)
        except OSError:
            continue

    if stem_candidates:
        stem_candidates.sort(key=lambda f: (f.stem.lower() != stem_low, -f.stat().st_mtime))
        return stem_candidates[0].resolve(), {
            "resolution": "fuzzy_media_match",
            "searched_dirs": [str(d) for d in search_dirs],
            "candidates": [str(c) for c in stem_candidates[:5]],
        }

    # 3. 最後退回 Windows 本機搜尋索引（完全動態，涵蓋自訂磁碟機或深層資料夾）
    if allow_windows_search and len(name_low) >= 2:
        try:
            from core import local_tools
            hits = local_tools.search_files(rel_p.name, max_results=10)
            for h in hits:
                hp = Path(h.get("path", ""))
                if hp.is_file() and _looks_like_video_file(hp):
                    return hp.resolve(), {"resolution": "windows_search_index", "searched_dirs": [str(d) for d in search_dirs]}
        except Exception:
            pass

    return None, {"resolution": "not_found", "searched_dirs": [str(d) for d in search_dirs[:8]]}


def _open_video_capture(path: Path) -> Any:
    """以 OpenCV 開啟影片，於 Windows 自動容錯處理中文／Unicode／長路徑（退回 8.3 短路徑）。"""
    cap = _cv2.VideoCapture(str(path))
    if cap.isOpened():
        return cap
    cap.release()
    if os.name == "nt":
        try:
            buf = ctypes.create_unicode_buffer(1024)
            n = ctypes.windll.kernel32.GetShortPathNameW(str(path), buf, 1024)
            if 0 < n < 1024 and buf.value:
                cap2 = _cv2.VideoCapture(buf.value)
                if cap2.isOpened():
                    return cap2
                cap2.release()
        except Exception:
            pass
    return _cv2.VideoCapture(str(path))


def _load_ui_font(size: int = 16) -> Any:
    """動態從作業系統字型目錄尋找可用字型，不寫死特定磁碟機路徑。"""
    from core import runtime_paths as _rp
    for fp in _rp.system_font_paths(("msjh.ttc", "segoeui.ttf", "arial.ttf")):
        try:
            return ImageFont.truetype(str(fp), size)
        except Exception:
            continue
    return ImageFont.load_default()
_TIME_SRT_RE = re.compile(
    r"(?P<h1>\d{1,2}):(?P<m1>\d{2}):(?P<s1>\d{2})[,.](?P<ms1>\d{1,3})\s*-->\s*"
    r"(?P<h2>\d{1,2}):(?P<m2>\d{2}):(?P<s2>\d{2})[,.](?P<ms2>\d{1,3})"
)
_TIME_VTT_SHORT_RE = re.compile(
    r"(?P<m1>\d{1,2}):(?P<s1>\d{2})\.(?P<ms1>\d{1,3})\s*-->\s*"
    r"(?P<m2>\d{1,2}):(?P<s2>\d{2})\.(?P<ms2>\d{1,3})"
)
_TIME_LRC_RE = re.compile(r"\[(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\](.*)")
_HTML_TAG_RE = re.compile(r"<[^>]+>|\{\\[^}]+\}")


def format_timestamp(seconds: float) -> str:
    sec = max(0, int(round(float(seconds or 0.0))))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def probe_video_capabilities() -> Dict[str, Any]:
    """於執行期動態探測本機可用的影片感知與轉錄能力，不預設亦不寫死任何外部軟體。"""
    wgc_ok = False
    try:
        from core import wgc_capture
        wgc_ok = bool(wgc_capture.is_available())
    except Exception:
        wgc_ok = False

    ocr_ok = False
    try:
        from core import local_tools  # noqa: F401
        ocr_ok = hasattr(local_tools, "ocr_image_file")
    except Exception:
        ocr_ok = False

    whisper_backend = None
    for mod in ("faster_whisper", "whisper"):
        try:
            __import__(mod)
            whisper_backend = mod
            break
        except Exception:
            pass
    if not whisper_backend and shutil.which("whisper"):
        whisper_backend = "whisper_cli"

    yt_dlp_ok = bool(shutil.which("yt-dlp"))
    if not yt_dlp_ok:
        try:
            __import__("yt_dlp")
            yt_dlp_ok = True
        except Exception:
            yt_dlp_ok = False

    return {
        "opencv": _cv2 is not None,
        "numpy": _np is not None,
        "wgc": wgc_ok,
        "windows_ocr": ocr_ok,
        "ffmpeg": bool(shutil.which("ffmpeg")),
        "ffprobe": bool(shutil.which("ffprobe")),
        "yt_dlp": yt_dlp_ok,
        "asr_backend": whisper_backend,
    }


def _to_seconds(h: int, m: int, s: int, ms: int) -> float:
    return h * 3600.0 + m * 60.0 + s + (ms / 1000.0)


def parse_subtitle_file(
    path: Path,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    max_entries: int = 200,
) -> List[Dict[str, Any]]:
    """解析常見純文字字幕檔（.srt / .vtt / .ass / .ssa / .lrc），依時間範圍過濾。"""
    p = Path(path)
    if not p.is_file():
        return []
    raw = p.read_bytes()[:2_000_000]
    text = ""
    for enc in ("utf-8-sig", "utf-8", "utf-16", "cp950", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        return []

    ext = p.suffix.lower()
    entries: List[Dict[str, Any]] = []

    if ext in (".srt", ".vtt"):
        blocks = re.split(r"\r?\n\s*\r?\n", text.strip())
        for blk in blocks:
            lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
            if not lines:
                continue
            ts_idx = -1
            t0 = t1 = 0.0
            for idx, ln in enumerate(lines):
                m = _TIME_SRT_RE.search(ln)
                if m:
                    t0 = _to_seconds(int(m["h1"]), int(m["m1"]), int(m["s1"]), int(m["ms1"].ljust(3, "0")[:3]))
                    t1 = _to_seconds(int(m["h2"]), int(m["m2"]), int(m["s2"]), int(m["ms2"].ljust(3, "0")[:3]))
                    ts_idx = idx
                    break
                m2 = _TIME_VTT_SHORT_RE.search(ln)
                if m2:
                    t0 = _to_seconds(0, int(m2["m1"]), int(m2["s1"]), int(m2["ms1"].ljust(3, "0")[:3]))
                    t1 = _to_seconds(0, int(m2["m2"]), int(m2["s2"]), int(m2["ms2"].ljust(3, "0")[:3]))
                    ts_idx = idx
                    break
            if ts_idx < 0:
                continue
            body = " ".join(lines[ts_idx + 1 :])
            body = _HTML_TAG_RE.sub("", body).strip()
            if body:
                entries.append({"start": round(t0, 2), "end": round(t1, 2), "text": body})

    elif ext in (".ass", ".ssa"):
        for ln in text.splitlines():
            if not ln.startswith("Dialogue:"):
                continue
            parts = ln.split(",", 9)
            if len(parts) < 10:
                continue
            def _ass_t(s: str) -> float:
                m = re.match(r"\s*(\d+):(\d{2}):(\d{2})\.(\d{1,2})", s)
                if not m:
                    return 0.0
                return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 100.0
            t0 = _ass_t(parts[1])
            t1 = _ass_t(parts[2])
            body = _HTML_TAG_RE.sub("", parts[9].replace("\\N", " ").replace("\\n", " ")).strip()
            if body:
                entries.append({"start": round(t0, 2), "end": round(t1, 2), "text": body})

    elif ext == ".lrc":
        for ln in text.splitlines():
            m = _TIME_LRC_RE.match(ln.strip())
            if not m:
                continue
            ms_str = (m.group(3) or "0").ljust(3, "0")[:3]
            t0 = _to_seconds(0, int(m.group(1)), int(m.group(2)), int(ms_str))
            body = m.group(4).strip()
            if body:
                entries.append({"start": round(t0, 2), "end": round(t0 + 2.0, 2), "text": body})

    filtered: List[Dict[str, Any]] = []
    for e in entries:
        if end_sec is not None and end_sec > 0 and e["start"] > end_sec:
            continue
        if start_sec > 0 and e["end"] < start_sec:
            continue
        filtered.append(e)
        if len(filtered) >= max_entries:
            break
    return filtered


def discover_sidecar_subtitles(video_path: Path) -> Optional[Path]:
    """自動掃描影片同資料夾與常見相對字幕子目錄（Subs / Subtitles / 字幕）中與檔名相符的外掛字幕檔。"""
    vp = Path(video_path)
    if not vp.parent.is_dir():
        return None
    stem_low = vp.stem.lower()
    # 1. 完全同名優先（例：foo.mp4 -> foo.srt）
    for ext in _SUBTITLE_EXTS:
        cand = vp.with_suffix(ext)
        if cand.is_file():
            return cand
    # 2. 同目錄語言後綴次之（例：foo.zh-TW.srt / foo.en.vtt）
    search_dirs: List[Path] = [vp.parent]
    try:
        for sub in sorted(vp.parent.iterdir()):
            if sub.is_dir() and sub.name.lower() in ("subs", "subtitles", "subtitle", "sub", "字幕", "captions"):
                search_dirs.append(sub)
    except OSError:
        pass

    for d in search_dirs:
        try:
            for f in sorted(d.iterdir()):
                if not (f.is_file() and f.suffix.lower() in _SUBTITLE_EXTS):
                    continue
                flow = f.stem.lower()
                if flow == stem_low or flow.startswith(stem_low + ".") or (d != vp.parent and stem_low in flow):
                    return f
        except OSError:
            continue
    return None


def _frame_signature(img: Image.Image) -> Any:
    """產生極輕量 (96x54) 灰階特徵，用於快速偵測畫面變化與去重。"""
    small = img.convert("L").resize((96, 54), Image.Resampling.BILINEAR)
    if _np is not None:
        return _np.asarray(small, dtype=_np.float32)
    return list(small.getdata())


def _frame_diff(sig_a: Any, sig_b: Any) -> float:
    """計算兩張影格之間的平均亮度變化（0.0 ~ 255.0）。"""
    if sig_a is None or sig_b is None:
        return 255.0
    if _np is not None:
        return float(_np.mean(_np.abs(sig_a - sig_b)))
    return sum(abs(a - b) for a, b in zip(sig_a, sig_b)) / max(1, len(sig_a))


def extract_keyframes_from_file(
    file_path: str,
    *,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    max_frames: int = 8,
    scene_threshold: float = 12.0,
    include_subtitles: bool = True,
    extra_search_dirs: Optional[Sequence[Path]] = None,
) -> Dict[str, Any]:
    """
    從本機影片檔動態抽取關鍵影格（場景切換優先 + 全段時間覆蓋）與同目錄字幕。
    路徑自動動態適應環境變數、相對路徑、邏輯資料夾名與系統已知目錄；不依賴特定播放器。
    """
    if _cv2 is None:
        return {"ok": False, "error": "本機尚未安裝 OpenCV (cv2)，無法直接解碼影片檔。"}

    p, res_info = resolve_video_path(file_path, extra_search_dirs=extra_search_dirs)
    if p is None or not p.is_file():
        return {
            "ok": False,
            "error": f"找不到影片檔案：{file_path}（已動態搜尋：{', '.join(res_info.get('searched_dirs') or [])}）",
            "path_resolution": res_info,
        }

    cap = _open_video_capture(p)
    if not cap.isOpened():
        return {"ok": False, "error": f"無法開啟或解碼此影片格式：{p.name}"}

    try:
        fps = float(cap.get(_cv2.CAP_PROP_FPS) or 0.0)
        total_frames = int(cap.get(_cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(_cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(_cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        duration = (total_frames / fps) if (fps > 0 and total_frames > 0) else 0.0

        s0 = max(0.0, float(start_sec or 0.0))
        s1 = float(end_sec) if (end_sec is not None and float(end_sec) > s0) else duration
        if duration > 0:
            s0 = min(s0, max(0.0, duration - 0.1))
            s1 = min(s1, duration) if s1 > 0 else duration
        if s1 <= s0:
            s1 = max(s0 + 1.0, duration)

        max_f = max(1, min(int(max_frames or 8), 16))
        # 先掃描較密的候選點（最多 max_f * 4，上限 36），再挑出場景切換最大且均勻覆蓋的關鍵幀
        probe_n = min(36, max(max_f * 3, max_f + 4))
        span = max(0.0, s1 - s0)
        if probe_n <= 1 or span <= 0.05:
            timestamps = [s0]
        else:
            step = span / (probe_n - 1)
            timestamps = [s0 + i * step for i in range(probe_n)]

        candidates: List[Dict[str, Any]] = []
        prev_sig = None
        for ts in timestamps:
            cap.set(_cv2.CAP_PROP_POS_MSEC, ts * 1000.0)
            ok, bgr = cap.read()
            if not ok or bgr is None:
                continue
            rgb = _cv2.cvtColor(bgr, _cv2.COLOR_BGR2RGB)
            img = Image.fromarray(rgb, "RGB")
            sig = _frame_signature(img)
            delta = _frame_diff(prev_sig, sig) if prev_sig is not None else 255.0
            prev_sig = sig
            candidates.append({
                "timestamp_sec": round(ts, 2),
                "label": format_timestamp(ts),
                "delta": round(delta, 2),
                "image": img,
            })

        if not candidates:
            return {"ok": False, "error": f"無法從影片讀取有效畫面：{p.name}"}

        # 挑選關鍵幀：保留首尾錨點 + 場景差異顯著的畫面，確保時間軸均勻覆蓋
        if len(candidates) <= max_f:
            chosen = candidates
        else:
            chosen_idx = {0, len(candidates) - 1}
            # 先選高場景變化點（大於 scene_threshold）
            ranked = sorted(
                range(1, len(candidates) - 1),
                key=lambda i: candidates[i]["delta"],
                reverse=True,
            )
            for idx in ranked:
                if len(chosen_idx) >= max_f:
                    break
                if candidates[idx]["delta"] >= scene_threshold:
                    # 避免相鄰索引太擠，除非還缺格
                    if all(abs(idx - c) >= 2 for c in chosen_idx):
                        chosen_idx.add(idx)
            # 若仍不足 max_f，補齊時間均勻分佈點
            if len(chosen_idx) < max_f:
                for k in range(1, max_f - 1):
                    idx = round(k * (len(candidates) - 1) / (max_f - 1))
                    chosen_idx.add(idx)
                    if len(chosen_idx) >= max_f:
                        break
            chosen = [candidates[i] for i in sorted(chosen_idx)[:max_f]]

        subtitles: List[Dict[str, Any]] = []
        sub_path: Optional[Path] = None
        if include_subtitles:
            sub_path = discover_sidecar_subtitles(p)
            if sub_path is not None:
                subtitles = parse_subtitle_file(sub_path, start_sec=s0, end_sec=s1 if end_sec else None)

        return {
            "ok": True,
            "source": "file",
            "meta": {
                "file_path": str(p),
                "filename": p.name,
                "width": width,
                "height": height,
                "fps": round(fps, 2),
                "duration_sec": round(duration, 2),
                "duration_label": format_timestamp(duration),
                "segment": [round(s0, 2), round(s1, 2)],
                "subtitle_file": sub_path.name if sub_path else None,
                "sampled_candidates": len(candidates),
                "selected_frames": len(chosen),
            },
            "frames": chosen,
            "subtitles": subtitles,
        }
    finally:
        cap.release()


def _ocr_subtitle_band(img: Image.Image) -> str:
    """使用 Windows 原生 OCR 讀取畫面底部約 24% 字幕區文字（失敗靜默回傳空字串）。"""
    try:
        from core.local_tools import ocr_image_file
    except Exception:
        return ""

    w, h = img.size
    if w < 120 or h < 120:
        return ""
    crop = img.crop((int(w * 0.05), int(h * 0.74), int(w * 0.95), int(h * 0.98)))
    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        crop.convert("RGB").save(tmp, "PNG")
        txt = ocr_image_file(tmp) or ""
        return " ".join(txt.split()).strip()
    except Exception:
        return ""
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def observe_live_window(
    desktop_controller: Any,
    *,
    hwnd: int = 0,
    duration_sec: float = 8.0,
    sample_interval: float = 1.2,
    max_frames: int = 6,
    scene_threshold: float = 4.5,
    extract_subtitles: bool = True,
    read_uia_text: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """
    以非侵入式背景擷取（長駐 WGC）持續觀察正在播放的視窗或整個螢幕。
    絕不搶奪前景焦點、不送滑鼠鍵盤輸入、不導致游標轉圈。
    """
    dur = max(1.0, min(float(duration_sec or 8.0), 45.0))
    interval = max(0.35, min(float(sample_interval or 1.2), 5.0))
    max_f = max(1, min(int(max_frames or 6), 12))

    # 預先釘選長駐 WGC Session（若可用），確保觀察期間零建毀抖動
    pinned_sess = None
    try:
        from core import wgc_capture
        if wgc_capture.is_available() and hasattr(wgc_capture, "acquire_persistent_session"):
            if hwnd and int(hwnd) > 0:
                pinned_sess = wgc_capture.acquire_persistent_session(
                    hwnd=int(hwnd), include_cursor=False, min_interval_ms=80
                )
            else:
                pinned_sess = wgc_capture.acquire_persistent_session(
                    monitor_index=1, include_cursor=False, min_interval_ms=80
                )
    except Exception:
        pinned_sess = None

    raw_samples: List[Dict[str, Any]] = []
    window_title = ""
    t_start = clock_fn()
    prev_sig = None
    max_delta = 0.0

    try:
        while True:
            elapsed = max(0.0, clock_fn() - t_start)
            if hwnd and int(hwnd) > 0:
                img, meta = desktop_controller.capture_window_background(int(hwnd), draw_grid=False)
                if not window_title and isinstance(meta, dict):
                    window_title = str(meta.get("title") or "")
            else:
                img, meta = desktop_controller.capture_desktop(draw_grid=False)
                window_title = window_title or "主螢幕全畫面"

            if img is not None:
                sig = _frame_signature(img)
                delta = _frame_diff(prev_sig, sig) if prev_sig is not None else 255.0
                if prev_sig is not None:
                    max_delta = max(max_delta, delta)
                prev_sig = sig
                raw_samples.append({
                    "timestamp_sec": round(elapsed, 2),
                    "label": f"+{format_timestamp(elapsed)}",
                    "delta": round(delta, 2),
                    "image": img,
                })

            if elapsed >= dur or len(raw_samples) >= max_f * 4:
                break
            remaining = dur - (clock_fn() - t_start)
            if remaining <= 0:
                break
            sleep_fn(min(interval, remaining))
    finally:
        if pinned_sess is not None:
            try:
                from core import wgc_capture
                wgc_capture.release_persistent_session(pinned_sess, stop_if_unused=False)
            except Exception:
                pass

    if not raw_samples:
        return {"ok": False, "error": f"無法擷取目標畫面（HWND={hwnd}，視窗可能已關閉或受保護）。"}

    # 去重與關鍵影格挑選
    distinct: List[Dict[str, Any]] = [raw_samples[0]]
    for sample in raw_samples[1:]:
        if sample["delta"] >= scene_threshold:
            distinct.append(sample)
    if len(raw_samples) > 1 and len(distinct) == 1:
        # 畫面完全靜止時仍保留首尾兩幀以供比對確認
        distinct.append(raw_samples[-1])

    if len(distinct) > max_f:
        idxs = {0, len(distinct) - 1}
        ranked = sorted(range(1, len(distinct) - 1), key=lambda i: distinct[i]["delta"], reverse=True)
        for i in ranked:
            if len(idxs) >= max_f:
                break
            idxs.add(i)
        chosen = [distinct[i] for i in sorted(idxs)[:max_f]]
    else:
        chosen = distinct

    # 畫面底部字幕區 OCR（僅對去重後的關鍵影格執行，並去除重複行）
    ocr_captions: List[Dict[str, Any]] = []
    if extract_subtitles:
        last_txt = ""
        for fr in chosen:
            txt = _ocr_subtitle_band(fr["image"])
            if txt and txt != last_txt:
                ocr_captions.append({"time": fr["label"], "text": txt})
                last_txt = txt

    # 透過 OS 無障礙樹讀取標題、時間進度或即時字幕元件（零寫死）
    uia_excerpt = ""
    if read_uia_text and hwnd and int(hwnd) > 0:
        try:
            acc = getattr(desktop_controller, "accessibility", None)
            if acc is not None:
                tree_txt, _ = acc.dump_window_tree(int(hwnd), max_depth=3, max_nodes=35)
                if tree_txt:
                    uia_excerpt = tree_txt[:1500]
        except Exception:
            uia_excerpt = ""

    is_changing = max_delta >= scene_threshold
    return {
        "ok": True,
        "source": "window" if (hwnd and int(hwnd) > 0) else "screen",
        "meta": {
            "hwnd": int(hwnd or 0),
            "title": window_title,
            "observed_seconds": round(max(0.0, clock_fn() - t_start), 2),
            "samples_taken": len(raw_samples),
            "selected_frames": len(chosen),
            "max_frame_delta": round(max_delta, 2),
            "is_changing": is_changing,
            "playback_state_hint": "畫面持續變化（正在播放）" if is_changing else "畫面幾乎靜止（可能已暫停、靜態簡報或低動態畫面）",
        },
        "frames": chosen,
        "ocr_captions": ocr_captions,
        "uia_excerpt": uia_excerpt,
    }


def build_storyboard(
    frames: Sequence[Dict[str, Any]],
    *,
    max_cols: int = 3,
    tile_width: int = 480,
) -> Optional[Image.Image]:
    """將帶時間標籤的關鍵影格列表拼接為高對比時間軸分鏡圖。"""
    valid = [f for f in frames if isinstance(f, dict) and f.get("image") is not None]
    if not valid:
        return None
    if len(valid) == 1:
        img = valid[0]["image"].convert("RGB").copy()
        draw = ImageDraw.Draw(img)
        label = str(valid[0].get("label") or "00:00")
        draw.rectangle([8, 8, 12 + len(label) * 11, 34], fill=(15, 23, 42))
        draw.text((14, 13), label, fill=(125, 211, 252))
        return img

    cols = max(1, min(int(max_cols or 3), len(valid)))
    rows = (len(valid) + cols - 1) // cols

    # 依第一張長寬比決定每格高度
    w0, h0 = valid[0]["image"].size
    aspect = (h0 / max(1, w0))
    tw = max(240, int(tile_width))
    th = max(135, min(420, int(round(tw * aspect))))
    pad = 8

    canvas_w = cols * tw + (cols + 1) * pad
    canvas_h = rows * th + (rows + 1) * pad
    canvas = Image.new("RGB", (canvas_w, canvas_h), (15, 23, 42))
    draw = ImageDraw.Draw(canvas)

    font = _load_ui_font(16)

    for idx, item in enumerate(valid):
        r, c = divmod(idx, cols)
        x = pad + c * (tw + pad)
        y = pad + r * (th + pad)
        tile = item["image"].convert("RGB").resize((tw, th), Image.Resampling.BILINEAR)
        canvas.paste(tile, (x, y))

        label = f"#{idx + 1} [{item.get('label') or format_timestamp(item.get('timestamp_sec', 0))}]"
        badge_w = min(tw - 12, 16 + len(label) * 9)
        draw.rectangle([x + 6, y + 6, x + 6 + badge_w, y + 32], fill=(15, 23, 42))
        draw.text((x + 12, y + 10), label, fill=(56, 189, 248), font=font)

    return canvas


def image_to_base64_jpeg(img: Image.Image, max_dim: int = 1600, quality: int = 84) -> str:
    rgb = img.convert("RGB")
    w, h = rgb.size
    if max(w, h) > max_dim:
        scale = max_dim / float(max(w, h))
        rgb = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=quality, optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def watch_video(
    *,
    desktop_controller: Any = None,
    source: str = "auto",
    file_path: str = "",
    hwnd: int = 0,
    duration_sec: float = 8.0,
    sample_interval: float = 1.2,
    start_sec: float = 0.0,
    end_sec: float = 0.0,
    max_frames: int = 6,
    extract_subtitles: bool = True,
    extra_search_dirs: Optional[Sequence[Path]] = None,
) -> Dict[str, Any]:
    """
    統一影片觀察入口：
    - 自動依參數判斷要觀察本機影片檔、指定視窗或整個螢幕。
    - 回傳時間軸分鏡圖 (storyboard_b64)、每張關鍵幀時間戳、字幕/OCR 文字與本機能力資訊。
    """
    src = (source or "auto").strip().lower()
    fp = (file_path or "").strip()
    if src == "auto":
        if fp:
            src = "file"
        elif hwnd and int(hwnd) > 0:
            src = "window"
        else:
            src = "screen"

    caps = probe_video_capabilities()
    if src == "file":
        if not fp:
            return {"ok": False, "error": "source='file' 時必須提供 file_path。", "capabilities": caps}
        res = extract_keyframes_from_file(
            fp,
            start_sec=start_sec,
            end_sec=end_sec if (end_sec and end_sec > start_sec) else None,
            max_frames=max_frames,
            include_subtitles=extract_subtitles,
            extra_search_dirs=extra_search_dirs,
        )
    else:
        if desktop_controller is None:
            return {"ok": False, "error": "缺少桌面擷取控制器，無法觀察即時視窗或螢幕畫面。", "capabilities": caps}
        target_hwnd = int(hwnd or 0) if src == "window" else 0
        res = observe_live_window(
            desktop_controller,
            hwnd=target_hwnd,
            duration_sec=duration_sec,
            sample_interval=sample_interval,
            max_frames=max_frames,
            extract_subtitles=extract_subtitles,
        )

    if not res.get("ok"):
        res["capabilities"] = caps
        return res

    frames = res.get("frames") or []
    storyboard = build_storyboard(frames, max_cols=3, tile_width=480)
    storyboard_b64 = image_to_base64_jpeg(storyboard, max_dim=1680, quality=85) if storyboard else None

    # 組合供多模態 VLM 閱讀的結構化時間軸摘要文字
    meta = res.get("meta") or {}
    lines: List[str] = [f"【影片觀察來源：{res.get('source')}】"]
    if res.get("source") == "file":
        lines.append(
            f"檔案：{meta.get('filename')}｜解析度 {meta.get('width')}x{meta.get('height')}｜"
            f"總長 {meta.get('duration_label')}｜本次抽樣區間 {format_timestamp(meta['segment'][0])} ~ {format_timestamp(meta['segment'][1])}（共 {len(frames)} 張關鍵影格）"
        )
    else:
        lines.append(
            f"視窗：{meta.get('title') or '螢幕'} (HWND={meta.get('hwnd')})｜"
            f"觀察 {meta.get('observed_seconds')} 秒、取樣 {meta.get('samples_taken')} 次、精選 {len(frames)} 張關鍵影格｜"
            f"動態狀態：{meta.get('playback_state_hint')}"
        )

    timeline_str = " → ".join(f"#{i+1}({f['label']})" for i, f in enumerate(frames))
    lines.append(f"時間軸順序：{timeline_str}")

    subtitles = res.get("subtitles") or []
    if subtitles:
        lines.append("\n【外掛字幕內容】")
        for s in subtitles[:80]:
            lines.append(f"[{format_timestamp(s['start'])}] {s['text']}")

    ocr_caps = res.get("ocr_captions") or []
    if ocr_caps:
        lines.append("\n【畫面底部字幕區 OCR】")
        for c in ocr_caps[:40]:
            lines.append(f"[{c['time']}] {c['text']}")

    uia_txt = (res.get("uia_excerpt") or "").strip()
    if uia_txt:
        lines.append(f"\n【視窗無障礙控制項摘要】\n{uia_txt[:1000]}")

    res["storyboard_img"] = storyboard
    res["storyboard_b64"] = storyboard_b64
    res["capabilities"] = caps
    res["summary_context"] = "\n".join(lines)
    return res
