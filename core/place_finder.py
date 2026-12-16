# -*- coding: utf-8 -*-
"""
core/place_finder.py
====================
find_places：找附近的店（餐廳、咖啡廳、加油站…），像人在地圖上找店一樣：

1. 先確定「從哪裡出發」：使用者講的地點（車站、地址、地標）在地圖上查出座標；
   或用 get_current_location 拿到的緯度經度。
2. 用 Syntra 的背景瀏覽器在地圖網站搜尋「類型＋地點」，換幾種說法多查幾次湊足候選
   （沒登入時地圖每次只顯示約 5 筆）。
3. 由程式讀出每家店的名稱、評分、類別、地址、營業狀態與座標；距離由程式用座標計算，
   不讓模型自己估。
4. 依評分（或距離）排序，同一連鎖只留一家，最後幾家再點開讀電話與完整地址。

實測緣由（2026-12-10）：模型自己找時一直換關鍵字搜尋、先猜店名，結果 3 家都是同一連鎖、
評分偏低，還寫了沒有根據的「步行 5–10 分鐘」。
"""
from __future__ import annotations

import asyncio
import json
import math
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

MAPS_BASE = "https://www.google.com/maps"

TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "find_places",
     "description": ("找附近的店家或地點（餐廳、咖啡廳、拉麵、加油站、藥局…）：在地圖上搜尋並由程式讀出每家店的名稱、"
                     "Google 評分、類別、地址、營業狀態、地圖連結，距離由程式用座標算出（直線距離）。"
                     "預設依評分排序、同一連鎖只留一家。找店、推薦附近餐廳時先用這個，不要自己一直換關鍵字搜尋。"
                     "使用者沒說在哪裡：先用 get_current_location，拿不到就問使用者。"
                     "回覆時只寫工具給的資料；步行時間只能寫工具給的估計值並註明是估計。"),
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "要找什麼，例如「拉麵」「咖啡廳 不限時」「24 小時藥局」"},
         "near": {"type": "string", "description": "在哪裡附近：地標、車站、地址或區域，例如「台北車站」"},
         "latitude": {"type": "number", "description": "或直接給出發點緯度（例如 get_current_location 的結果）"},
         "longitude": {"type": "number", "description": "出發點經度"},
         "max_results": {"type": "integer", "description": "要幾家（預設 5，最多 10）"},
         "min_rating": {"type": "number", "description": "最低評分，例如 4.2（可省略）"},
         "max_distance_km": {"type": "number", "description": "最遠幾公里（直線距離，可省略）"},
         "sort": {"type": "string", "enum": ["rating", "distance"], "description": "排序方式，預設 rating（評分高的先）"},
         "open_now": {"type": "boolean", "description": "只要現在營業中的"},
         "allow_same_chain": {"type": "boolean", "description": "允許同一連鎖出現多家（預設 false）"},
         "details": {"type": "boolean", "description": "最後選出的店再讀電話與完整地址（預設 true，會多花一點時間）"}},
         "required": ["query"]}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = set(TOOL_NAMES)

WALK_DETOUR = 1.3        # 實際走路距離約為直線的 1.3 倍（街道不是直線）
WALK_M_PER_MIN = 80      # 一般步行速度約每分鐘 80 公尺

# 讀結果清單：每張卡片的名稱、地圖連結、評分（從「4.3 顆星」這類圖示說明讀）、卡片文字
_CARDS_JS = r"""
(() => {
  const seen = new Set(); const out = [];
  for (const a of document.querySelectorAll('a[href*="/maps/place/"]')) {
    const href = a.href; if (seen.has(href)) continue; seen.add(href);
    const card = a.closest('[role="article"]') || a.parentElement || a;
    const stars = [...card.querySelectorAll('[role="img"][aria-label]')].map(e => e.getAttribute('aria-label') || '');
    out.push({name: a.getAttribute('aria-label') || '', href: href, stars: stars, text: (card.innerText || '').slice(0, 600)});
  }
  return {url: location.href, cards: out};
})()
"""
_SCROLL_JS = r"""
(() => { const f = document.querySelector('[role="feed"]'); if (f) { f.scrollBy(0, 2000); return true; } return false; })()
"""
# 點開某家店後讀右側面板：地址、電話、網站、營業時間（從按鈕的說明文字讀，不靠版面位置）
_DETAIL_JS = r"""
(() => {
  const labels = [...document.querySelectorAll('[aria-label]')].map(e => (e.getAttribute('aria-label') || '').trim());
  const pick = (re) => { for (const l of labels) { const m = l.match(re); if (m) return m[1].trim(); } return ''; };
  // 訂位／線上點餐／官網：從連結的文字或說明讀網址（地圖上的「預訂」常連到 LINE、inline 等訂位服務）
  const link = (re) => { for (const e of document.querySelectorAll('a[href]')) {
      if (re.test((e.innerText || '').trim()) || re.test((e.getAttribute('aria-label') || '').trim())) return e.href; }
    return ''; };
  return {url: location.href,
          booking_url: link(/^(預訂|訂位|預約|立即訂位|Reserve|Book( a table)?)\b/i),
          order_url: link(/^(線上點餐|外帶點餐|Order online)/i),
          website_url: link(/^(網站|Website)\s*[:：]/i),
          address: pick(/^(?:地址|Address)\s*[:：]\s*(.+)$/i),
          phone: pick(/^(?:電話號碼|Phone)\s*[:：]\s*(.+)$/i),
          website: pick(/^(?:網站|Website)\s*[:：]\s*(.+)$/i),
          hours: pick(/^(星期.+?、.+?)(?:, 複製營業時間)?$/)};
})()
"""

_COORD_RE = re.compile(r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)")
_AT_RE = re.compile(r"/@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?),")
_RATING_RE = re.compile(r"(\d(?:\.\d)?)\s*(?:顆星|stars?)", re.I)
_OPEN_RE = re.compile(r"(營業中|即將打烊|即將營業|已打烊|暫停營業|永久歇業|Open|Closes soon|Closed|Opens soon|Temporarily closed|Permanently closed)", re.I)


# ---------------------------------------------------------------------------- 純計算（可測試）
def haversine_km(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371.0088 * 2 * math.asin(math.sqrt(h))


def coords_from_url(url: str) -> Optional[Tuple[float, float]]:
    m = _COORD_RE.search(url or "")
    if m:
        return float(m.group(1)), float(m.group(2))
    return None


def center_from_url(url: str) -> Optional[Tuple[float, float]]:
    m = _AT_RE.search(url or "")
    return (float(m.group(1)), float(m.group(2))) if m else None


def chain_key(name: str) -> str:
    """同一連鎖的不同分店視為同一家：去掉括號、分店名（XX店／XX館）與空白後面的部分。"""
    n = re.sub(r"[（(\[【].*?[）)\]】]", " ", name or "")
    n = re.split(r"\s+|[-–—|｜/／·]", n.strip())[0]
    n = re.sub(r"(台灣總店|總店|本店|旗艦店|[^\s]{0,8}?(分店|店|館))$", "", n)
    return n.lower() or (name or "").lower()


def same_chain(a: str, b: str) -> bool:
    """兩個店名是不是同一連鎖的不同分店。

    有空白／符號隔開的（「鳥人拉麵 中山店」）用 chain_key 就分得出來；中文店名常常整串連在一起
    （「麥當勞台北車站店」「麥當勞信義店」），沒有字典分不出品牌在哪裡結束，所以再看：
    兩個都以 店／館 結尾，而且開頭有 3 個字以上相同 → 視為同一連鎖。"""
    ka, kb = chain_key(a), chain_key(b)
    if ka == kb:
        return True
    if not (re.search(r"(店|館)$", ka) and re.search(r"(店|館)$", kb)):
        return False
    n = 0
    for x, y in zip(ka, kb):
        if x != y:
            break
        n += 1
    return n >= 3 and n < min(len(ka), len(kb))


def parse_card(card: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    name = str(card.get("name") or "").strip()
    href = str(card.get("href") or "")
    if not name or not href:
        return None
    rating = None
    for s in card.get("stars") or []:
        m = _RATING_RE.search(s)
        if m:
            rating = float(m.group(1))
            break
    lines = [ln.strip() for ln in str(card.get("text") or "").splitlines() if ln.strip() and ln.strip() != name]
    if rating is None:
        for ln in lines:
            if re.fullmatch(r"\d\.\d", ln):
                rating = float(ln)
                break
    category = address = status = ""
    for ln in lines:
        if "·" in ln and not category and not _OPEN_RE.search(ln.split("·")[0]):
            parts = [p.strip() for p in ln.split("·") if p.strip()]
            if parts:
                category = parts[0]
                address = parts[-1] if len(parts) > 1 else ""
        m = _OPEN_RE.search(ln)
        if m and not status:
            status = ln
    coords = coords_from_url(href)
    return {"name": name, "rating": rating, "category": category, "address": address,
            "status": status, "maps_url": href.split("?")[0] if "/data=" in href else href,
            "lat": coords[0] if coords else None, "lon": coords[1] if coords else None}


def is_open(status: str) -> Optional[bool]:
    s = (status or "").lower()
    if not s:
        return None
    if any(k in s for k in ("已打烊", "暫停營業", "永久歇業", "closed")) and "closes soon" not in s:
        return False
    if any(k in s for k in ("營業中", "即將打烊", "open", "closes soon")):
        return True
    return None


def rank_places(places: List[Dict[str, Any]], origin: Optional[Tuple[float, float]], *, sort: str = "rating",
                max_results: int = 5, min_rating: Optional[float] = None, max_distance_km: Optional[float] = None,
                open_now: bool = False, allow_same_chain: bool = False) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """去重、算距離、篩選、排序、同一連鎖只留一家。回傳（結果, 各原因被排除的數量）。"""
    dropped = {"duplicate": 0, "rating": 0, "distance": 0, "closed": 0, "same_chain": 0, "permanently_closed": 0}
    uniq: Dict[str, Dict[str, Any]] = {}
    for p in places:
        key = (p.get("name") or "") + "|" + (p.get("address") or "")
        if key in uniq:
            dropped["duplicate"] += 1
            continue
        uniq[key] = dict(p)
    items = list(uniq.values())
    for p in items:
        if origin and p.get("lat") is not None:
            km = haversine_km(origin, (p["lat"], p["lon"]))
            p["distance_km"] = round(km, 2)
            p["walk_minutes_estimate"] = max(1, round(km * 1000 * WALK_DETOUR / WALK_M_PER_MIN))
    kept = []
    for p in items:
        st = p.get("status") or ""
        if "永久歇業" in st or "permanently closed" in st.lower():
            dropped["permanently_closed"] += 1
            continue
        if min_rating is not None and (p.get("rating") is None or p["rating"] < min_rating):
            dropped["rating"] += 1
            continue
        if max_distance_km is not None and p.get("distance_km") is not None and p["distance_km"] > max_distance_km:
            dropped["distance"] += 1
            continue
        if open_now and is_open(st) is False:
            dropped["closed"] += 1
            continue
        kept.append(p)

    far = 99999.0
    if sort == "distance":
        kept.sort(key=lambda p: (p.get("distance_km", far), -(p.get("rating") or 0)))
    else:
        kept.sort(key=lambda p: (-(p.get("rating") or 0), p.get("distance_km", far)))
    out: List[Dict[str, Any]] = []
    chains: List[str] = []
    for p in kept:
        if not allow_same_chain and any(same_chain(p["name"], c) for c in chains):
            dropped["same_chain"] += 1
            continue
        chains.append(p["name"])
        out.append(p)
        if len(out) >= max_results:
            break
    return out, {k: v for k, v in dropped.items() if v}


def search_urls(query: str, near: str, origin: Optional[Tuple[float, float]]) -> List[str]:
    """沒登入時每次只顯示約 5 筆：換幾種說法多查幾次（類型＋地點、類型＋附近、評價最高的類型）。"""
    q = query.strip()
    urls = []
    if near:
        urls.append(f"{MAPS_BASE}/search/{quote(q + ' ' + near)}?hl=zh-TW")
    if origin:
        urls.append(f"{MAPS_BASE}/search/{quote(q)}/@{origin[0]:.6f},{origin[1]:.6f},16z?hl=zh-TW")
        urls.append(f"{MAPS_BASE}/search/{quote('評價最高的 ' + q)}/@{origin[0]:.6f},{origin[1]:.6f},15z?hl=zh-TW")
    elif near:
        urls.append(f"{MAPS_BASE}/search/{quote('評價最高的 ' + q + ' ' + near)}?hl=zh-TW")
    if not urls:
        urls.append(f"{MAPS_BASE}/search/{quote(q)}?hl=zh-TW")
    return urls


# ---------------------------------------------------------------------------- 瀏覽器操作
async def _egress_ok(brain, url: str) -> Optional[str]:
    wa = getattr(brain, "web_auditor", None) if brain else None
    if wa is not None and hasattr(wa, "egress_check"):
        return await wa.egress_check(url, "找附近的店（地圖）", "find_places")
    return None


async def _wait_cards(bc, tries: int = 12) -> Dict[str, Any]:
    last: Dict[str, Any] = {}
    for _ in range(tries):
        await asyncio.sleep(0.8)
        last = (await bc.evaluate_js(_CARDS_JS)).get("value") or {}
        if last.get("cards"):
            break
    return last


async def _collect(bc, url: str, scrolls: int = 2) -> Tuple[List[Dict[str, Any]], str]:
    await bc.navigate(url)
    page = await _wait_cards(bc)
    for _ in range(scrolls):
        moved = (await bc.evaluate_js(_SCROLL_JS)).get("value")
        if not moved:
            break
        await asyncio.sleep(1.2)
        page = (await bc.evaluate_js(_CARDS_JS)).get("value") or page
    cards = [c for c in (parse_card(x) for x in page.get("cards") or []) if c]
    return cards, str(page.get("url") or "")


async def _geocode(bc, near: str) -> Optional[Tuple[float, float]]:
    """在地圖上搜尋地點名稱；地圖會移到那個地點，網址裡的 @緯度,經度 就是座標。"""
    await bc.navigate(f"{MAPS_BASE}/search/{quote(near)}?hl=zh-TW")
    for _ in range(12):
        await asyncio.sleep(0.8)
        url = str((await bc.evaluate_js("location.href")).get("value") or "")
        c = coords_from_url(url)
        if c:
            return c
        if "/@" in url and "/place/" in url:
            return center_from_url(url)
        if "/@" in url and "/search/" in url:
            # 搜尋結果是清單（地點名稱不明確）：用第一個結果的座標
            page = (await bc.evaluate_js(_CARDS_JS)).get("value") or {}
            for card in page.get("cards") or []:
                c = coords_from_url(str(card.get("href") or ""))
                if c:
                    return c
            return center_from_url(url)
    return None


async def _details(bc, place: Dict[str, Any]) -> None:
    """點開這家店（從地圖搜尋店名＋地址），讀電話、完整地址、網站、營業時間。"""
    await bc.navigate(f"{MAPS_BASE}/search/{quote(place['name'] + ' ' + (place.get('address') or ''))}?hl=zh-TW")
    info: Dict[str, Any] = {}
    for _ in range(10):
        await asyncio.sleep(0.8)
        info = (await bc.evaluate_js(_DETAIL_JS)).get("value") or {}
        if info.get("address") or info.get("phone"):
            break
        # 還停在清單：點第一個名稱相同的結果
        await bc.evaluate_js("(() => { const a = [...document.querySelectorAll('a[href*=\"/maps/place/\"]')]"
                             f".find(x => (x.getAttribute('aria-label') || '') === {json.dumps(place['name'])});"
                             " if (a) a.click(); })()")
    for k in ("phone", "website", "hours", "booking_url", "order_url", "website_url"):
        if info.get(k):
            place[k] = info[k]
    if info.get("address"):
        place["full_address"] = info["address"]


async def find_places(brain, args: Dict[str, Any]) -> Dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "請說要找什麼，例如「拉麵」「咖啡廳」"}
    near = str(args.get("near") or "").strip()
    max_results = max(1, min(int(args.get("max_results") or 5), 10))
    sort = "distance" if str(args.get("sort") or "").lower() == "distance" else "rating"
    origin: Optional[Tuple[float, float]] = None
    try:
        if args.get("latitude") is not None and args.get("longitude") is not None:
            origin = (float(args["latitude"]), float(args["longitude"]))
    except (TypeError, ValueError):
        origin = None
    if origin is None and not near:
        return {"ok": False, "need_location": True,
                "message": "不知道要找哪裡附近：先用 get_current_location 取得位置，拿不到就問使用者在哪裡（地標、車站或地址）。"}

    bc = getattr(brain, "browser_controller", None) if brain else None
    if bc is None:
        return {"ok": False, "error": "背景瀏覽器無法使用"}
    blocked = await _egress_ok(brain, MAPS_BASE + "/")
    if blocked:
        return {"ok": False, "error": blocked}

    tried: List[str] = []
    try:
        if origin is None and near:
            origin = await _geocode(bc, near)
        candidates: List[Dict[str, Any]] = []
        for url in search_urls(query, near, origin):
            cards, landed = await _collect(bc, url)
            tried.append(url)
            candidates += cards
            if origin is None and near:
                origin = center_from_url(landed)
        results, dropped = rank_places(
            candidates, origin, sort=sort, max_results=max_results,
            min_rating=args.get("min_rating"), max_distance_km=args.get("max_distance_km"),
            open_now=bool(args.get("open_now")), allow_same_chain=bool(args.get("allow_same_chain")))
        if args.get("details", True):
            for p in results:
                try:
                    await _details(bc, p)
                except Exception:
                    pass
    except Exception as e:
        return {"ok": False, "error": f"讀地圖時發生錯誤：{e}", "searched": tried}

    for p in results:
        p.pop("lat", None)
        p.pop("lon", None)
    out: Dict[str, Any] = {
        "ok": bool(results), "query": query, "near": near or "（座標）",
        "origin": {"lat": round(origin[0], 5), "lon": round(origin[1], 5)} if origin else None,
        "sort": "評分高的先" if sort == "rating" else "近的先",
        "candidates_seen": len(candidates), "results": results, "excluded": dropped,
        "source": "Google 地圖（Syntra 背景瀏覽器讀取；沒登入時看不到評論數）",
        "notes": ["distance_km 是程式用座標算的直線距離；walk_minutes_estimate 是估計（直線×1.3、每分鐘 80 公尺），回覆時要註明「約」「估計」。",
                  "評分是 Google 地圖上的星等；沒有評論數，評分相近時不要說哪家「最好」。",
                  "要「大家怎麼說」：對前幾家用 web_search 找「店名 食記／評價」並打開 1～2 篇讀，回覆附來源。",
                  "使用者要自己看地圖：用 open_url_for_user 開 maps_url。",
                  "網路訂位：有 booking_url 就從那裡訂（可能是 LINE、inline 等訂位服務）；沒有就看 website_url，再沒有就給使用者電話。"
                  "填資料用 get_profile_info（會先問使用者），按下最後的確認／送出前一定要停下來讓使用者確認；"
                  "需要登入、簡訊驗證碼或付訂金時交給使用者。"],
    }
    if not results:
        out["message"] = (f"看了 {len(candidates)} 家候選，依條件篩完沒有符合的"
                          f"（排除原因：{dropped or '沒有讀到店家'}）。可以放寬評分、距離或換說法再找。")
    return out


async def run_tool(name: str, args: Dict[str, Any], brain=None) -> Tuple[str, Optional[str]]:
    if name == "find_places":
        return json.dumps(await find_places(brain, args or {}), ensure_ascii=False, indent=1), None
    return json.dumps({"ok": False, "error": f"未知工具：{name}"}, ensure_ascii=False), None
