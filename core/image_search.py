# -*- coding: utf-8 -*-
"""
找可以合法使用的圖片（簡報、Word 報告、海報用），下載到本機給 write_text_file 的 ![說明](路徑) 用。

來源都是公開、免金鑰、授權清楚的圖庫：
- Openverse（WordPress 基金會維護，彙整 Flickr、Wikimedia 等 CC 授權／公眾領域圖片）
- Wikimedia Commons（備援）
每張都回傳作者、授權、原始頁面，AI 要把「圖片來源」寫在圖說或備忘稿。
所有連線經過對外連線閘道（egress_gateway）。
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

UA = "Syntra/1.0 (desktop assistant; image search for user documents)"

TOOL_SPECS = [{
    "name": "find_images",
    "description": ("找可以合法使用的照片／插圖（CC 授權或公眾領域），下載到本機並回傳檔案路徑、尺寸、作者、授權。"
                    "做簡報、Word 報告、海報需要配圖時用：拿到路徑後在 write_text_file 內容裡寫 ![說明](路徑)，"
                    "並把回傳的 credit（圖片來源）寫進圖說或備忘稿。query 用英文關鍵字效果最好（例如 beach cleanup volunteers）。"
                    "不要用來找名人、商標或個人照片。"),
    "parameters": {"type": "object", "properties": {
        "query": {"type": "string", "description": "要找的畫面（英文效果最好，例如 solar panels on roof）"},
        "count": {"type": "integer", "description": "要幾張（預設 3，最多 8）"},
        "orientation": {"type": "string", "enum": ["any", "landscape", "portrait", "square"],
                        "description": "版面方向：簡報用 landscape（預設 any）"},
        "commercial": {"type": "boolean", "description": "只要可商用、可修改的授權（預設 true）"}},
        "required": ["query"]},
}]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}

_LICENSE_NAMES = {"cc0": "CC0 公眾領域", "pdm": "公眾領域", "by": "CC BY", "by-sa": "CC BY-SA", "by-nd": "CC BY-ND",
                  "by-nc": "CC BY-NC", "by-nc-sa": "CC BY-NC-SA", "by-nc-nd": "CC BY-NC-ND"}


def image_dir() -> Path:
    from core.runtime_paths import user_data_root
    d = user_data_root() / "圖片素材"
    d.mkdir(parents=True, exist_ok=True)
    return d


async def _get(client, url: str, max_bytes: int = 3_000_000):
    from core import egress_gateway as eg
    return await eg.safe_get(client, url, tool="find_images", max_bytes=max_bytes)


def _ok_shape(w: int, h: int, orientation: str) -> bool:
    if not w or not h:
        return True
    r = w / h
    return {"landscape": r >= 1.2, "portrait": r <= 0.85, "square": 0.85 < r < 1.2}.get(orientation, True)


async def _openverse(client, q: str, n: int, orientation: str, commercial: bool) -> List[Dict[str, Any]]:
    params = {"q": q, "page_size": str(min(40, n * 5)), "mature": "false"}
    if commercial:
        params["license_type"] = "commercial,modification"
    if orientation in ("landscape", "portrait", "square"):
        params["aspect_ratio"] = {"landscape": "wide", "portrait": "tall", "square": "square"}[orientation]
    r = await _get(client, "https://api.openverse.org/v1/images/?" + urllib.parse.urlencode(params))
    if r.status_code != 200:
        return []
    out = []
    for it in json.loads(r.text).get("results", []):
        lic = str(it.get("license") or "").lower()
        out.append({"url": it.get("url"), "w": it.get("width") or 0, "h": it.get("height") or 0,
                    "title": it.get("title") or "", "creator": it.get("creator") or "",
                    "tags": " ".join(str(t.get("name", "")) for t in (it.get("tags") or [])[:30] if isinstance(t, dict)),
                    "license": (_LICENSE_NAMES.get(lic, lic.upper()) + (f" {it['license_version']}" if it.get("license_version") and lic not in ("cc0", "pdm") else "")),
                    "page": it.get("foreign_landing_url") or it.get("url"), "source": it.get("source") or "openverse"})
    return out


async def _commons(client, q: str, n: int, commercial: bool) -> List[Dict[str, Any]]:
    params = {"action": "query", "generator": "search", "gsrsearch": f"{q} filetype:bitmap", "gsrnamespace": "6",
              "gsrlimit": str(min(30, n * 5)), "prop": "imageinfo", "iiprop": "url|extmetadata|size",
              "iiurlwidth": "1600", "format": "json"}
    r = await _get(client, "https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(params))
    if r.status_code != 200:
        return []
    pages = (json.loads(r.text).get("query") or {}).get("pages") or {}
    out = []
    for p in sorted(pages.values(), key=lambda x: x.get("index", 0)):
        ii = (p.get("imageinfo") or [{}])[0]
        meta = ii.get("extmetadata") or {}
        lic = str((meta.get("LicenseShortName") or {}).get("value") or "")
        if commercial and re.search(r"\bNC\b|non-?commercial|fair use", lic, re.I):
            continue
        artist = re.sub(r"<[^>]+>", "", str((meta.get("Artist") or {}).get("value") or "")).strip()
        out.append({"url": ii.get("thumburl") or ii.get("url"), "w": ii.get("thumbwidth") or ii.get("width") or 0,
                    "h": ii.get("thumbheight") or ii.get("height") or 0,
                    "title": p.get("title", "").replace("File:", ""), "creator": artist[:80], "license": lic or "見原始頁面",
                    "page": ii.get("descriptionurl") or "", "source": "Wikimedia Commons"})
    return out


_STOP = {"a", "an", "the", "of", "and", "or", "in", "on", "with", "for", "to", "at", "photo", "photos", "image",
         "images", "picture", "pictures", "wild", "animal", "animals", "wildlife", "high", "quality", "hd", "stock"}


def _terms(q: str) -> List[str]:
    return [w for w in re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", q.lower()) if w not in _STOP and len(w) >= 2]


_NOT_REAL_RE = re.compile(r"mascot|statue|sculpture|figurine|logo|cartoon|clip ?art|illustration|drawing|toy|plush|"
                          r"costume|sign|poster|stamp|吉祥物|雕像|公仔|卡通|插畫|標誌", re.I)


def relevance(c: Dict[str, Any], terms: List[str]) -> float:
    """標題＋標籤裡有幾成查詢關鍵字（「結冰池塘」不算「黑熊森林」）；
    查詢沒要的「雕像／吉祥物／卡通」打折排後面（使用者要的是真實照片）。"""
    if not terms:
        return 1.0
    hay = (str(c.get("title", "")) + " " + str(c.get("tags", ""))).lower()
    hay = re.sub(r"[_\-./]", " ", hay)
    score = sum(1 for t in terms if t in hay) / len(terms)
    title = str(c.get("title", ""))
    if _NOT_REAL_RE.search(title) and not _NOT_REAL_RE.search(" ".join(terms)):
        score *= 0.4
    return score


def relaxed_queries(q: str) -> List[str]:
    """找不到時逐步放寬：原句 → 去掉修飾詞 → 前兩個關鍵詞。"""
    out = [q]
    core = " ".join(_terms(q))
    if core and core != q.lower():
        out.append(core)
    words = core.split()
    if len(words) > 2:
        out.append(" ".join(words[:2]))
    return list(dict.fromkeys(out))


async def find_images(query: str, count: int = 3, orientation: str = "any", commercial: bool = True) -> Dict[str, Any]:
    import httpx
    from PIL import Image
    q = re.sub(r"\s+", " ", str(query or "")).strip()[:120]
    if not q:
        return {"ok": False, "error": "請提供要找的畫面（query）"}
    n = max(1, min(int(count or 3), 8))
    orientation = (orientation or "any").lower()
    folder = image_dir() / re.sub(r"[^\w一-鿿-]+", "_", q)[:40]
    folder.mkdir(parents=True, exist_ok=True)
    got: List[Dict[str, Any]] = []
    errors: List[str] = []
    async with httpx.AsyncClient(headers={"User-Agent": UA}, timeout=20.0, follow_redirects=False) as client:
        cands: List[Dict[str, Any]] = []
        terms = _terms(q)
        for qq in relaxed_queries(q):
            for fn in (lambda: _openverse(client, qq, n, orientation, commercial), lambda: _commons(client, qq, n, commercial)):
                good = [c for c in cands if relevance(c, terms) >= 0.5]
                if len(good) >= n * 2:
                    break
                try:
                    cands += await fn()
                except Exception as e:
                    errors.append(f"{type(e).__name__}: {str(e)[:80]}")
            if len([c for c in cands if relevance(c, terms) >= 0.5]) >= n:
                break
        # 相關的排前面；完全不相關（標題標籤一個關鍵字都沒有）的不要
        cands = sorted((c for c in cands if relevance(c, terms) > 0), key=lambda c: -relevance(c, terms))
        seen = set()
        for c in cands:
            if len(got) >= n:
                break
            url = c.get("url") or ""
            if not url.startswith("http") or url in seen or not _ok_shape(c["w"], c["h"], orientation):
                continue
            if c["w"] and c["h"] and max(c["w"], c["h"]) < 500:
                continue                       # 太小，放大會糊
            seen.add(url)
            try:
                r = await _get(client, url, max_bytes=12_000_000)
                if r.status_code != 200 or r.truncated or not r.content:
                    continue
                img = Image.open(io.BytesIO(r.content))
                img.load()
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
                if max(img.size) > 1920:      # 簡報／文件用不到更大，縮小省空間
                    img.thumbnail((1920, 1920))
                w, h = img.size
                if not _ok_shape(w, h, orientation) or max(w, h) < 500:
                    continue
                name = hashlib.sha1(url.encode()).hexdigest()[:10] + ".jpg"
                path = folder / name
                img.save(path, "JPEG", quality=88)
            except Exception as e:
                errors.append(f"{type(e).__name__}")
                continue
            credit = f"圖片來源：{c['creator'] or '佚名'}／{c['license']}（{c['source']}）"
            try:   # 簡報／Word 放這張圖時會自動標來源
                path.with_suffix(".credit.txt").write_text(credit, encoding="utf-8")
            except OSError:
                pass
            got.append({"path": str(path), "width": w, "height": h, "title": c["title"][:100],
                        "credit": credit, "page": c["page"]})
    if not got:
        return {"ok": False, "query": q, "error": "找不到合適的圖片" + ("（英文關鍵字通常比較好找）" if re.search(r"[一-鿿]", q) else ""),
                "details": errors[:3]}
    return {"ok": True, "query": q, "images": got, "folder": str(folder),
            "note": ("在簡報／Word 內容寫 ![說明](path) 放圖，並把 credit 寫進圖說或備忘稿（授權要求標示作者）。"
                     "拿到的幾張都用上：分配到不同頁（封面、重點頁各一張），不要只放一張；先看 title 確認內容符合再用。")}


async def run_tool(name: str, args: Dict[str, Any], brain=None):
    from core import security_guard as _sg
    res = await find_images(args.get("query", ""), args.get("count", 3), args.get("orientation", "any"),
                            args.get("commercial", True) is not False)
    text = json.dumps(res, ensure_ascii=False, indent=1)
    guard = getattr(brain, "security_guard", None)
    if guard is not None:
        try:
            text = guard.sanitize_untrusted_content(text, source_label="find_images")
        except Exception:
            pass
    return text, None
