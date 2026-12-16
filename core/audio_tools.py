# -*- coding: utf-8 -*-
"""
文字轉語音（像 NotebookLM 的「語音摘要」）：用 Windows 內建的語音合成（SAPI），不用網路、不用金鑰。

- 依文字語言自動挑電腦上有的聲音（中文挑跟使用者地區相同的中文聲音、英文挑英文聲音），沒有就用預設聲音
- 先把 Markdown 符號拿掉（#、**、表格線、網址），念起來才自然
- 一律存到使用者資料夾「文件\\Syntra\\語音」，不會覆蓋使用者其他檔案
"""
from __future__ import annotations

import re
import threading
import time
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TOOL_SPECS = [{
    "name": "text_to_speech",
    "description": ("把文字念成語音檔（.wav），用 Windows 內建語音、不用網路。適合：把新聞簡報／讀書重點／會議摘要做成"
                    "可以邊通勤邊聽的「語音摘要」、幫小朋友念課文或英文單字、把報告念出來檢查。"
                    "text 寫成口語稿（像主持人在講：開場→重點→結尾，不要念網址、表格）；會自動挑跟文字語言相符的聲音。"
                    "做好後可用 open_file_in_app 播放。"),
    "parameters": {"type": "object", "properties": {
        "text": {"type": "string", "description": "要念的內容（口語稿，最多約 2 萬字）"},
        "name": {"type": "string", "description": "檔名（不含路徑），例如「今日新聞摘要」"},
        "rate": {"type": "integer", "description": "語速 -5（慢）～ 5（快），預設 0；給小朋友或語言學習可用 -2"},
        "voice": {"type": "string", "description": "指定聲音名稱的一部分（例如 Hanhan、Zira）；不填自動挑"}},
        "required": ["text"]},
}]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
_LOCK = threading.Lock()   # SAPI 同時只念一段


def audio_dir() -> Path:
    from core.runtime_paths import user_data_root
    d = user_data_root() / "語音"
    d.mkdir(parents=True, exist_ok=True)
    return d


def speakable(md: str) -> str:
    """Markdown → 念得出來的文字。"""
    t = md or ""
    t = re.sub(r"```[\s\S]*?```", " ", t)                      # 程式碼不念
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)                 # 圖片
    t = re.sub(r"\[([^\]]+)\]\((?:https?://)?[^)]*\)", r"\1", t)  # 連結只念文字
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"^\s*\|?\s*:?-{3,}.*$", " ", t, flags=re.M)     # 表格分隔線
    t = t.replace("|", "，")
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)
    t = re.sub(r"^\s*(?:[-*•]|\d+[.)、])\s+", "", t, flags=re.M)
    t = re.sub(r"[*_`>~]+", "", t)
    try:
        from core.math_text import render
        t = render(t)
    except Exception:
        pass
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{2,}", "\n", t)
    return t.strip()


def _lang_of(text: str) -> str:
    cjk = len(re.findall(r"[一-鿿]", text))
    kana = len(re.findall(r"[぀-ヿ]", text))
    hangul = len(re.findall(r"[가-힯]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if kana > 5:
        return "ja"
    if hangul > 5:
        return "ko"
    if cjk >= latin / 4 and cjk > 0:
        return "zh"
    return "en"


# SAPI 的 Language 屬性是十六進位 LCID（404＝zh-TW、804＝zh-CN、C04＝zh-HK、409＝en-US…）
_LCID_LANG = {"404": "zh", "804": "zh", "c04": "zh", "1004": "zh", "411": "ja", "412": "ko"}


def _voice_lang(lcid: str) -> str:
    lc = (lcid or "").lower().split(";")[0]
    if lc in _LCID_LANG:
        return _LCID_LANG[lc]
    try:
        primary = int(lc, 16) & 0x3FF
    except ValueError:
        return ""
    return {0x09: "en", 0x04: "zh", 0x11: "ja", 0x12: "ko", 0x07: "de", 0x0C: "fr", 0x0A: "es"}.get(primary, "")


def pick_voice(voices: List[Tuple[str, str]], text: str, want: str = "", user_lcid: str = "") -> int:
    """voices＝[(名稱, LCID)]。回傳要用的索引：指定名稱 → 文字語言＋使用者地區相同 → 文字語言相同 → 0。"""
    if want:
        for i, (name, _l) in enumerate(voices):
            if want.lower() in name.lower():
                return i
    lang = _lang_of(text)
    same = [i for i, (_n, l) in enumerate(voices) if _voice_lang(l) == lang]
    if user_lcid:
        for i in same:
            if voices[i][1].lower().split(";")[0] == user_lcid.lower():
                return i
    return same[0] if same else 0


def _user_lcid() -> str:
    try:
        import ctypes
        return format(ctypes.windll.kernel32.GetUserDefaultLCID() & 0xFFFF, "x")
    except Exception:
        return ""


def synthesize(text: str, out: Path, rate: int = 0, voice: str = "") -> Dict[str, Any]:
    import pythoncom
    import win32com.client
    pythoncom.CoInitialize()
    try:
        sp = win32com.client.Dispatch("SAPI.SpVoice")
        toks = list(sp.GetVoices())
        voices = [(t.GetDescription(), str(t.GetAttribute("Language") or "")) for t in toks]
        if not voices:
            return {"ok": False, "error": "這台電腦沒有安裝任何語音（設定 → 時間與語言 → 語音 可以加）"}
        idx = pick_voice(voices, text, voice, _user_lcid())
        sp.Voice = toks[idx]
        sp.Rate = max(-10, min(10, int(rate or 0)))
        stream = win32com.client.Dispatch("SAPI.SpFileStream")
        fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
        fmt.Type = 22                     # 22kHz 16bit 單聲道：清楚、檔案不大
        stream.Format = fmt
        stream.Open(str(out), 3, False)   # SSFMCreateForWrite
        try:
            sp.AudioOutputStream = stream
            sp.Speak(text, 0)
        finally:
            stream.Close()
        lang_ok = _voice_lang(voices[idx][1]) == _lang_of(text)
        return {"ok": True, "voice": voices[idx][0], "voice_matches_language": lang_ok}
    finally:
        pythoncom.CoUninitialize()


def run_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    text = speakable(str(args.get("text") or ""))
    if not text:
        return {"ok": False, "error": "沒有可以念的文字"}
    if len(text) > 20000:
        text = text[:20000]
    base = re.sub(r"[\\/:*?\"<>|\r\n]+", "_", str(args.get("name") or "").strip())[:60] or time.strftime("語音_%Y%m%d_%H%M%S")
    out = audio_dir() / f"{Path(base).stem}.wav"
    k = 2
    while out.exists():
        out = audio_dir() / f"{Path(base).stem}_{k}.wav"
        k += 1
    with _LOCK:
        try:
            res = synthesize(text, out, int(args.get("rate") or 0), str(args.get("voice") or ""))
        except Exception as e:
            return {"ok": False, "error": f"語音合成失敗：{type(e).__name__}: {str(e)[:120]}"}
    if not res.get("ok"):
        return res
    try:
        with wave.open(str(out)) as w:
            secs = w.getnframes() / float(w.getframerate())
    except Exception:
        secs = 0
    res.update({"path": str(out), "seconds": round(secs, 1), "chars": len(text)})
    if not res.get("voice_matches_language"):
        res["note"] = ("電腦上沒有跟這段文字同語言的聲音，用了預設聲音（可能念不好）。"
                       "可到 Windows 設定 → 時間與語言 → 語音 → 新增語音。")
    return res
