"""讀購物網站的商品資料（比價用）：任何網站都適用，不替單一網站寫死。

讀法（由可靠到不可靠）：
  1. 網頁裡給搜尋引擎看的標準商品資料（schema.org JSON-LD 的 Product／Offer／ItemList、meta 標籤）
     → 名稱、價格、庫存狀態（有貨／缺貨／預購）、賣家都是網站自己標的。
  2. 沒有標準資料：從商品標題（h1）往下讀，碰到「下一個商品連結」就停，只取這一段裡的價格與狀態，
     不會把下面「推薦商品」的價格算成這個商品的。
  3. 搜尋結果頁：每個商品連結往外找到含價格的那一格（裡面只有這一個商品），列出名稱、價格、連結。

背景瀏覽器被網站擋（很多購物網站會擋自動化瀏覽器）：改在使用者自己的瀏覽器開分頁讀，讀完關掉。
這跟一般人用瀏覽器看網頁一樣，不繞過任何驗證；真的跳出機器人驗證就停下來交給使用者。
"""
from __future__ import annotations

import asyncio
import ctypes
import json
import os
import re
import subprocess
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

TOOL_SPECS = [{
    "name": "extract_products",
    "description": ("讀購物網站的商品頁或搜尋結果頁，回傳每個商品的名稱、售價、原價、庫存狀態（有貨／缺貨／預購）、賣家、連結。"
                    "比價、找最便宜一定用這個讀價格，不要自己從網頁文字猜（網頁上常有推薦商品的價格，容易抓錯）。"
                    "做法：不用先上網搜尋，直接給每家網站的首頁網址（例如 https://24h.pchome.com.tw/）＋ query 商品名，"
                    "工具會自己找出這家網站的搜尋頁去搜，回傳同款、有貨、最便宜的（cheapest_available）；已經有商品頁網址也可以直接給。"
                    "不要用 web_search 加 site:、引號、OR、型號代碼去找商品頁（條件太多常常搜不到或搜到舊頁）。"
                    "只比 availability 是「有貨」且型號、規格相同的 → 表格裡的價格與連結一律用這個工具回傳的值。"
                    "網站擋背景瀏覽器時會自動改在使用者自己的瀏覽器開分頁讀（讀完關掉）。"),
    "parameters": {"type": "object", "properties": {
        "url": {"type": "string", "description": "網站首頁（工具會自己去搜 query）、搜尋結果頁或商品頁網址"},
        "query": {"type": "string", "description": "要找的商品（例如「MX Master 3S」）；搜尋頁會只留下名稱對得上的"},
        "max_items": {"type": "integer", "description": "搜尋頁最多回傳幾個（預設 8）"}},
        "required": ["url"]},
}]

_PRICE_RE = re.compile(r"(?:NT\$|NTD|TWD|＄|\$)\s*([0-9][0-9,]{0,9})(?:\.\d+)?|([0-9][0-9,]{1,9})\s*元")
_OUT_RE = re.compile(r"已售完|售完|完售|缺貨|補貨中|已停售|停售|暫無庫存|無庫存|貨到通知|到貨通知|可訂購時通知|補貨通知|sold\s*out|out\s*of\s*stock", re.I)
_PRE_RE = re.compile(r"預購|預售|pre-?order", re.I)
_BLOCK_RE = re.compile(r"access denied|403 forbidden|forbidden|captcha|機器人|我不是機器人|驗證您是|請稍候|just a moment|"
                       r"attention required|blocked|拒絕存取|異常流量|unusual traffic", re.I)
_AVAIL = {"instock": "有貨", "in_stock": "有貨", "limitedavailability": "有貨（數量有限）", "onlineonly": "有貨",
          "outofstock": "缺貨", "soldout": "缺貨", "discontinued": "已停售", "preorder": "預購", "presale": "預購",
          "backorder": "缺貨（可預訂）", "instoreonly": "只在門市"}

# 在頁面裡跑：抓標準商品資料、標題下方那一段、搜尋結果的每一格
_JS = r"""
(() => {
  const priceRe = /(?:NT\$|NTD|TWD|＄|\$)\s*([0-9][0-9,]{0,9})|([0-9][0-9,]{1,9})\s*元/;
  const prodRe = /\/(prod|product|products|goods|item|items|gdsale|dp|i)\/|[?&](i_code|gdid|pid|productid|itemid|goodsid|id)=|goodsdetail|\.html?$/i;
  const out = {is_product_url: prodRe.test(location.href.split('#')[0]) && !/search|keyword|[?&]q=/i.test(location.href), url: location.href, title: document.title || '', ld: [], meta: {}, main: null, items: [],
               text_len: document.body ? document.body.innerText.length : 0,
               head: document.body ? document.body.innerText.slice(0, 400) : ''};
  for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
    try {
      const walk = (o) => {
        if (!o || typeof o !== 'object') return;
        if (Array.isArray(o)) { o.forEach(walk); return; }
        const t = [].concat(o['@type'] || []).join(',');
        if (/Product|ItemList|Offer/.test(t)) out.ld.push(o);
        if (o['@graph']) walk(o['@graph']);
      };
      walk(JSON.parse(s.textContent));
    } catch (e) {}
  }
  for (const m of document.querySelectorAll('meta')) {
    const k = (m.getAttribute('property') || m.getAttribute('itemprop') || m.getAttribute('name') || '').toLowerCase();
    if (/price|availability|currency|^og:title$|^product:/.test(k)) out.meta[k] = m.getAttribute('content') || '';
  }
  // 網站自己的搜尋框 → 搜尋網址樣板（商品頁沒標價時，改讀這家網站的搜尋結果）
  for (const f of document.querySelectorAll('form')) {
    const inp = [...f.querySelectorAll('input[name]')].find(i => /^(q|p|k|kw|keyword|keywords|query|search|searchterm|w|s)$/i.test(i.name) && !/hidden|radio|checkbox/.test(i.type))
              || [...f.querySelectorAll('input[type="search"][name]')][0];
    if (!inp) continue;
    try {
      const act = new URL(f.getAttribute('action') || location.pathname, location.href);
      if (act.origin !== location.origin && !act.hostname.endsWith(location.hostname.split('.').slice(-3).join('.'))) continue;
      out.search_template = act.origin + act.pathname + '?' + encodeURIComponent(inp.name) + '={q}';
      break;
    } catch (e) {}
  }
  if (!out.search_template) {
    // 沒有表單（搜尋框用 JavaScript 送出）：從「熱門搜尋」這類連結推出網址樣板（連結文字＝網址裡的關鍵字）
    for (const a of document.querySelectorAll('a[href*="search" i]')) {
      const t = (a.innerText || '').trim();
      if (t.length < 2 || t.length > 20) continue;
      try {
        const u = new URL(a.href);
        if (u.origin !== location.origin) continue;
        const segs = u.pathname.split('/');
        const i = segs.findIndex(x => { try { return decodeURIComponent(x) === t; } catch (e) { return false; } });
        if (i >= 0) { segs[i] = '{q}'; out.search_template = u.origin + segs.join('/'); break; }
        for (const [k, v] of u.searchParams) if (v === t) { u.searchParams.set(k, 'QQQ'); out.search_template = u.href.replace('QQQ', '{q}'); break; }
        if (out.search_template) break;
      } catch (e) {}
    }
  }
  const ip = document.querySelector('[itemprop="price"]');
  if (ip) out.meta['itemprop:price'] = ip.getAttribute('content') || ip.textContent || '';
  const here = location.href.split('#')[0].split('?')[0];
  const isOtherProduct = (a) => {
    if (!a || !a.href) return false;
    const h = a.href.split('#')[0].split('?')[0];
    return h !== here && prodRe.test(a.href) && (a.innerText || a.title || '').trim().length >= 6;
  };
  const h1 = document.querySelector('h1');
  if (h1) {
    const texts = [];
    let n = h1, stop = '';
    const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let last = h1; while (last.lastChild) last = last.lastChild;
    w.currentNode = last;
    let len = 0;
    while (w.nextNode()) {
      const t = w.currentNode;
      const el = t.parentElement;
      if (!el || !(t.textContent || '').trim()) continue;
      const st = getComputedStyle(el);
      if (st.display === 'none' || st.visibility === 'hidden') continue;
      if (el.closest('script,style,noscript')) continue;
      const a = el.closest('a');
      if (isOtherProduct(a)) { stop = (a.innerText || '').trim().slice(0, 60); break; }
      const txt = t.textContent.trim();
      const struck = !!el.closest('del,s,strike') || /line-through/.test(st.textDecorationLine || st.textDecoration || '');
      texts.push(struck ? '~' + txt : txt);
      len += txt.length;
      if (len > 1500) break;
    }
    out.main = {name: h1.innerText.trim(), texts, stop};
  }
  const seen = new Set();
  for (const a of document.querySelectorAll('a[href]')) {
    if (out.items.length >= 60) break;
    const href = a.href.split('#')[0];
    if (!prodRe.test(href) || seen.has(href)) continue;
    let card = a, ok = false;
    for (let i = 0; i < 7 && card.parentElement; i++) {
      card = card.parentElement;
      const links = new Set([...card.querySelectorAll('a[href]')].map(x => x.href.split('#')[0]).filter(h => prodRe.test(h)));
      if (links.size > 2) break;
      if (priceRe.test(card.innerText || '') || /(^|\n)\s*[0-9]{1,3}(,[0-9]{3})+\s*(\n|$)/.test(card.innerText || '')) { ok = true; break; }
    }
    if (!ok) continue;
    const img = a.querySelector('img') || card.querySelector('img');
    const lines = (card.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
    const longest = (arr) => arr.filter(l => !priceRe.test(l)).sort((x, y) => y.length - x.length)[0] || '';
    let name = (a.getAttribute('title') || '').trim() || longest((a.innerText || '').split('\n').map(s => s.trim()));
    if (name.length < 6) name = longest(lines) || (img && img.alt) || name;
    if (!name || name.length < 4) continue;
    const prices = [];
    for (const el of card.querySelectorAll('*')) {
      if (el.children.length) continue;
      const tx = (el.textContent || '').trim();
      if (!(priceRe.test(tx) || /^[0-9]{1,3}(,[0-9]{3})+$/.test(tx)) || tx.length > 30) continue;
      const st = getComputedStyle(el);
      const struck = !!el.closest('del,s,strike') || /line-through/.test(st.textDecorationLine || st.textDecoration || '');
      prices.push((struck ? '~' : '') + tx);
    }
    seen.add(href);
    out.items.push({name: name.slice(0, 160), url: href, prices: prices.slice(0, 6), text: lines.join(' ').slice(0, 300)});
  }
  return out;
})()
"""


def to_int(s: Any) -> Optional[int]:
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return int(s)
    m = re.search(r"[0-9][0-9,]*(?:\.\d+)?", str(s))
    if not m:
        return None
    try:
        return int(float(m.group(0).replace(",", "")))
    except ValueError:
        return None


_BARE_PRICE_RE = re.compile(r"^\s*[0-9]{1,3}(?:,[0-9]{3})+\s*$|^\s*[0-9]{2,6}\s*$")


def is_bare_price(text: str, prev: str = "") -> bool:
    """沒有 $ 的價格（網站把幣別畫成圖示）：有千分位逗號的數字，或前一個節點是幣別圖示／符號。"""
    t = (text or "").strip()
    if not _BARE_PRICE_RE.match(t):
        return False
    if "," in t:
        return True
    p = (prev or "").strip()
    return bool(p) and (p in ("$", "NT$", "＄", "NTD", "TWD") or all(0xE000 <= ord(ch) <= 0xF8FF for ch in p))


_NOT_PRICE_CTX = re.compile(r"滿|免運|運費|每期|分期|/月|期\b|回饋|贈|送|加購|起$|券|上限|折\$|折抵|點|紅利|現折|省")
_SALE_LBL = re.compile(r"促銷價|售價|特價|優惠價|網路價|活動價|直購價|現在")
_FINAL_LBL = re.compile(r"折後價|到手價|結帳價|限時價|下殺價|折扣後")   # 比「促銷價」更後面一層的實付價格
_ORIG_LBL = re.compile(r"市售價|原價|定價|建議售價|專櫃價|參考價")


def zone_price(texts: List[str]) -> Tuple[Optional[int], Optional[int]]:
    """商品標題下方那一段文字 → (售價, 原價)。會跳過「滿 $690 免運」「每期 $498」「折 $30」這類不是商品價格的數字；
    有「促銷價／市售價」這類標籤時照標籤分。"""
    sale = orig = None
    final_seen = False
    cands: List[str] = []
    for i, t in enumerate(texts):
        prev = texts[i - 1] if i else ""
        nxt = texts[i + 1] if i + 1 < len(texts) else ""
        bare = bool(_BARE_PRICE_RE.match(t.strip().lstrip("~"))) and (nxt.strip() == "元" or is_bare_price(t.lstrip("~"), prev))
        if not (_PRICE_RE.search(t) and len(t) <= 30) and not bare:
            continue
        if _NOT_PRICE_CTX.search(t) or _NOT_PRICE_CTX.search(prev.strip()[-6:]):
            continue
        v = to_int(t.lstrip("~"))
        if not v:
            continue
        if _ORIG_LBL.search(prev) and orig is None:
            orig = v
            continue
        if _FINAL_LBL.search(prev):   # 「限時折後價 19,999」：實際要付的價；之前抓到的促銷價變成原價
            if sale and sale > v:
                orig = orig or sale
            sale = v
            final_seen = True
            continue
        if _SALE_LBL.search(prev) and sale is None:
            sale = v
            continue
        if _SALE_LBL.search(prev) and final_seen:   # 折後價已經有了：後面的促銷價只是折扣前價格
            orig = orig or (v if v > (sale or 0) else None)
            continue
        cands.append(t)
    p2, o2 = pick_price(cands)
    if final_seen and p2 and sale and p2 > sale:   # 折後價之後才出現的促銷價：當原價
        orig = orig or p2
    sale = sale or p2
    orig = orig or (o2 if o2 and sale and o2 > sale else None)
    return sale, (orig if orig and sale and orig > sale else None)


def zone_price_range(texts: List[str]) -> str:
    """價格區間：「119~179」，或讀畫面時 ~ 不見了變成連著兩個數字「119」「179」（前後不是一串數字，那是數量選單）→ "119~179"。"""
    def bare(i: int) -> bool:
        return 0 <= i < len(texts) and bool(_BARE_PRICE_RE.match(texts[i].strip()))
    for i in range(0, len(texts) - 1):
        a, b = texts[i].strip(), texts[i + 1].strip()
        m = re.fullmatch(r"(\d[\d,]*)\s*[~～]\s*(\d[\d,]*)", a)
        if m and to_int(m.group(2)) and to_int(m.group(1)) and to_int(m.group(2)) > to_int(m.group(1)) >= 10:
            return f"{to_int(m.group(1))}~{to_int(m.group(2))}"
        if bare(i) and i + 2 < len(texts) and texts[i + 1].strip() in ("~", "～", "-", "－") and bare(i + 2):
            lo, hi = to_int(a), to_int(texts[i + 2])
            if lo and hi and hi > lo >= 10:
                return f"{lo}~{hi}"
        if bare(i) and bare(i + 1) and not bare(i - 1) and not bare(i + 2):
            lo, hi = to_int(a), to_int(b)
            if lo and hi and hi > lo >= 20 and hi <= lo * 4:
                return f"{lo}~{hi}"
    return ""


def prices_in(text: str) -> List[int]:
    out = []
    for m in _PRICE_RE.finditer(text or ""):
        v = to_int(m.group(1) or m.group(2))
        if v is not None and v > 0:
            out.append(v)
    return out


def availability_of(value: str = "", text: str = "") -> str:
    v = (value or "").rsplit("/", 1)[-1].strip().lower().replace(" ", "")
    if v in _AVAIL:
        return _AVAIL[v]
    if _OUT_RE.search(text or ""):
        return "缺貨"
    if _PRE_RE.search(text or ""):
        return "預購"
    if re.search(r"加入購物車|立即購買|直接購買|馬上買|add\s*to\s*cart|buy\s*now", text or "", re.I):
        return "有貨（頁面有購買按鈕）"
    return "看不出來"


def pick_price(price_texts: List[str]) -> Tuple[Optional[int], Optional[int]]:
    """一串價格文字（劃掉的前面有 ~）→ (售價, 原價)。售價＝沒劃掉的第一個；原價＝劃掉的或比售價高的下一個。"""
    live = [to_int(t) for t in price_texts if not t.startswith("~")]
    struck = [to_int(t[1:]) for t in price_texts if t.startswith("~")]
    live = [v for v in live if v]
    struck = [v for v in struck if v]
    if not live and struck:
        return struck[0], None
    if not live:
        return None, None
    price = live[0]
    orig = next((v for v in struck if v > price), None) or next((v for v in live[1:] if v > price), None)
    return price, orig


def _offer(o: Any) -> Dict[str, Any]:
    if isinstance(o, list):
        o = o[0] if o else {}
    if not isinstance(o, dict):
        return {}
    if isinstance(o.get("offers"), (list, dict)) and not o.get("price"):
        return _offer(o.get("offers"))
    price = o.get("price") or o.get("lowPrice")
    seller = o.get("seller") or {}
    return {"price": to_int(price), "currency": o.get("priceCurrency") or "",
            "availability": str(o.get("availability") or ""), "url": o.get("url") or "",
            "seller": seller.get("name") if isinstance(seller, dict) else str(seller or "")}


def from_page(data: Dict[str, Any], query: str = "", max_items: int = 8, category: str = "") -> Dict[str, Any]:
    """頁面抓到的原始資料 → 整理好的商品清單。"""
    url = data.get("url") or ""
    host = urllib.parse.urlparse(url).netloc
    products: List[Dict[str, Any]] = []
    for o in data.get("ld") or []:
        types = ",".join(o.get("@type") if isinstance(o.get("@type"), list) else [str(o.get("@type") or "")])
        if "ItemList" in types:
            for el in o.get("itemListElement") or []:
                it = el.get("item") if isinstance(el, dict) and isinstance(el.get("item"), dict) else el
                if not isinstance(it, dict):
                    continue
                off = _offer(it.get("offers"))
                if it.get("name") and off.get("price"):
                    card_url = next((c.get("url") for c in data.get("items") or [] if c.get("name") and
                                     (str(it["name"])[:20] in c["name"] or c["name"][:20] in str(it["name"]))), "")
                    products.append({"name": str(it["name"])[:160], "price": off["price"], "original_price": None,
                                     "availability": availability_of(off.get("availability")),
                                     "url": it.get("url") or off.get("url") or card_url or url, "seller": off.get("seller") or "",
                                     "source": "網站標準商品資料（列表）"})
        elif "Product" in types:
            off = _offer(o.get("offers"))
            if off.get("price"):
                name = re.split(r"\s+[|｜]\s+", str(o.get("name") or data.get("title") or ""))[0]
                products.append({"name": name[:160], "price": off["price"], "original_price": None,
                                 "availability": availability_of(off.get("availability")),
                                 "url": url, "seller": off.get("seller") or "", "source": "網站標準商品資料"})
    is_search = bool(re.search(r"search|keyword|[?&](q|p|k|kw|query)=", url, re.I)) and not data.get("is_product_url")
    merge_cards = is_search and len(products) < 3   # 搜尋頁的標準資料只有一兩筆：再補上頁面上的商品格
    kind = "product" if (len(products) == 1 and not is_search) else ("list" if products else "")
    main = data.get("main") or {}
    if kind == "product" and main.get("texts"):
        # 標準資料沒有原價時，從標題下方那一段補（只補比售價高的）
        _p, orig = zone_price(main["texts"])
        if orig and orig > products[0]["price"]:
            products[0]["original_price"] = orig
        if products[0]["availability"] == "看不出來":
            products[0]["availability"] = availability_of("", " ".join(main["texts"])[:600])
    if kind == "product" and products and main.get("texts"):
        zt = " ".join(main["texts"])[:2500]
        if products[0]["availability"] == "看不出來" or (products[0]["availability"].startswith("有貨") and _OUT_RE.search(zt)):
            products[0]["availability"] = availability_of("", zt)
    if not products and main.get("name"):
        zone = [t for t in main.get("texts") or []]
        core = re.sub(r"^[【\[][^】\]]*[】\]]\s*", "", main["name"])[:14]
        starts = [i for i, t in enumerate(zone) if core and t.strip().startswith(core) and not re.match(r"top\d", t)]
        if starts:   # 商品標題前面常是「推薦商品」清單：從標題那一行開始讀
            zone = zone[starts[-1]:]
        price, orig = zone_price(zone)
        rng = zone_price_range(zone[:60])
        if rng:
            price = to_int(rng.split("~")[0])
        meta_price = to_int(data.get("meta", {}).get("product:price:amount") or data.get("meta", {}).get("og:price:amount")
                            or data.get("meta", {}).get("itemprop:price"))
        price = price or meta_price
        zone_txt = " ".join(zone)[:2500]
        avail = availability_of(data.get("meta", {}).get("product:availability", ""), zone_txt)
        if price or avail in ("缺貨", "預購", "已停售") or data.get("is_product_url"):
            kind = "product"
            products.append({"name": main["name"][:160], "price": price, "original_price": orig,
                             "availability": avail if (price or avail != "看不出來") else "看不出來（頁面沒有標價：可能預購、缺貨或要登入）",
                             "url": url, "seller": "", "source": "商品標題下方的文字（下一個商品之前）",
                             **({"price_range": rng} if rng else {})})
            main = {**main, "texts": zone}
    if not products or merge_cards:
        have = {p.get("url") for p in products}
        for it in data.get("items") or []:
            if it.get("url") in have:
                continue
            price, orig = pick_price(it.get("prices") or [])
            if not price:
                continue
            products.append({"name": it["name"], "price": price, "original_price": orig,
                             "availability": availability_of("", it.get("text", "")),
                             "url": it["url"], "seller": "", "source": "搜尋結果的商品格", "_text": it.get("text", "")})
        if products:
            kind = "list"
    if is_search:   # 標準資料沒給商品網址（只有搜尋頁網址）→ 用名稱、價格對到頁面上那一格的商品頁
        cards = [c for c in data.get("items") or [] if c.get("url")]
        for p in products:
            if p.get("url") != url:
                continue
            for c in cards:
                cn = c.get("name") or ""
                same_name = p["name"][:24] in cn or cn[:24] in p["name"]
                if same_name and (not p.get("price") or p["price"] in (pick_price(c.get("prices") or [])[0], None)
                                  or str(p["price"]) in " ".join(c.get("prices") or []).replace(",", "")):
                    p["url"] = c["url"]
                    break
    dropped = 0
    if query and kind == "list":
        from .web_auditor import relevance_score
        q_rel = strip_colors(query) or query
        keep = [p for p in products if relevance_score(q_rel, p["name"]) >= 0.5 and model_tokens_match(query, p["name"])]
        dropped = len(products) - len(keep)
        products = keep
    for p in products:
        p["site"] = host
        ztxt = " ".join((main.get("texts") or [])[:40]) if kind == "product" else ""
        ptxt = p.pop('_text', '')
        if kind == "product":   # 商品頁上看得到的所有價格（折後價、促銷價…）：用來確認搜尋頁的價格
            p["prices_on_page"] = sorted({v for v in (to_int(x) for x in re.findall(r"\d{1,3}(?:,\d{3})+|\d{3,6}", ztxt)) if v})[:12]
        if p.get("price"):   # 「119~179 元」：依規格不同的價格區間，最低價不一定是使用者要的那一種
            for m in re.finditer(r"(\d[\d,]*)\s*[~～]\s*(\d[\d,]*)", f"{ptxt} {ztxt}"):
                lo, hi = to_int(m.group(1)), to_int(m.group(2))
                if lo and hi and hi > lo >= 10 and p["price"] in (lo, hi):
                    p["price_range"] = f"{lo}~{hi}"
                    p["price"] = lo
                    break
        par = _PARALLEL_RE.search(f"{p['name']} {ptxt} {ztxt}")
        if par and not _PARALLEL_RE.search(query or ""):
            p["different_version"] = f"「{par.group(0)}」（不是台灣公司貨，保固不同）：要和公司貨分開列，不要直接比最便宜"
            continue
        acc = accessory_note(query, p["name"]) if query else ""
        vn = variant_note(query, p["name"]) if query else ""
        sc = spec_conflict(f"{query} {category}", p["name"])
        if sc:
            p["different_version"] = f"規格不一樣：{sc}，不是使用者要的那一款，不能拿來比最便宜"
        elif vn:
            p["different_version"] = f"名稱有「{vn.strip()}」（組合、加購或別的版本）：和使用者要的可能不是同一款，不要直接拿來比最便宜"
        elif acc:
            p["different_version"] = f"看起來是配件（{acc}），不是使用者要的商品本身，不能拿來比價"
    cat = category_word(category or query)
    if cat and kind == "list" and any(cat in p["name"] for p in products):   # 有幾個名稱有「主機」→ 沒有的多半是遊戲、配件
        for p in products:
            if cat not in p["name"] and not p.get("different_version"):
                p["different_version"] = f"名稱沒有「{cat}」：可能是遊戲、配件或別的東西，不是使用者要的那種商品"
    same = sorted(p["price"] for p in products if p.get("price") and not p.get("different_version"))
    if kind == "list" and len(same) >= 3:   # 比同款中位數低很多：多半是配件、點數卡、評分數字或標錯
        mid = same[len(same) // 2]
        for p in products:
            if p.get("price") and not p.get("different_version") and p["price"] < mid * 0.35:
                p["different_version"] = (f"價格 {p['price']} 比其他同款（約 {mid}）低太多，可能是配件、點數卡、"
                                          "評分數字或標錯，不能拿來比最便宜")
    if kind == "list" and query:   # 同一款、有貨的排前面（模型常只看前幾個）；排好再截，免得前幾格全是配件
        products.sort(key=lambda p: (bool(p.get("different_version")),
                                     p["availability"] in ("缺貨", "預購", "已停售", "缺貨（可預訂）"), p.get("price") or 10**9))
    products = products[:max(1, max_items)]
    return {"kind": kind or "none", "products": products, "dropped_irrelevant": dropped}


_VARIANT_RE = re.compile(r"\s?[+＋]\s?(?=[^\d\s+＋])|同捆|兩入|二入|雙入|超值組|入組|主機組|lite|combo|鍵鼠組|套組|組合|for\s*mac|mac\s*版|企業版|b2b|盒損|福利品|整新|二手|拆封|展示品|mini|pro\b|plus|max\b|ultra|(?:(?<![A-Za-z\d])|(?<=ml)|(?<=ML)|(?<=mL)|(?<=g)|(?<=入)|(?<=瓶)|(?<=罐)|(?<=包))[x×*＊]\s?(?:[2-9]|\d{2,})(?![\d.])|(?<![\d.])(?:[2-9]|\d{2,})\s?(?:入|瓶|罐|包)(?:組|裝)?(?![\w])", re.I)


_COLOR_RE = re.compile(r"(石墨|珍珠|太空|午夜|星光|玫瑰|霧|消光|亮)?(黑|白|灰|銀|金|紅|藍|綠|粉|紫|黃|橘|棕|咖啡)色?|"
                       r"\b(black|white|grey|gray|silver|gold|red|blue|green|pink|purple)\b", re.I)


def strip_colors(query: str) -> str:
    """顏色字不拿來篩商品（網站常把黑色寫成「石墨灰」「石墨黑」），只拿掉括號裡或單獨的顏色字。"""
    return re.sub(r"\s+", " ", _COLOR_RE.sub(" ", re.sub(r"[（(][^）)]*[）)]", " ", query or ""))).strip()


def model_tokens_match(query: str, name: str) -> bool:
    """型號要對：含數字的型號字（3S、2、1000XM5）要緊跟在它前面那個英文字後面（Master 3S、Pro 2、WH-1000XM5），
    中間只能隔幾個符號或中文字（「Pro(第2代)」「Nintendo 任天堂 Switch 2」）。
    所以 MX Master 4、MX Anywhere 3S、AirPods Pro 3、「AirPods Pro 1/2 保護殼」都不算。"""
    n = (name or "").lower()
    words = re.findall(r"[A-Za-z0-9+]+", strip_colors(query))
    first = True
    for i, w in enumerate(words):
        if not re.search(r"\d", w) or _UNIT_TOKEN_RE.match(w):
            continue   # 容量、尺寸交給 spec_conflict 比（128GB＝128G）
        core = re.escape(w.lower())
        prev = next((x for x in reversed(words[:i]) if not re.search(r"\d", x) and len(x) >= 2), "") if first else ""
        gap = r"[^a-z0-9]{0,6}(?:[a-z]{1,2}\d{1,2}[^a-z0-9]{1,6})?"   # 「iPad Air M3 11吋」中間夾一個短代號也算
        pat = (re.escape(prev.lower()) + gap if prev else r"(?<![a-z0-9])") + core + r"(?![a-z0-9])"
        if not re.search(pat, n):
            return False
        first = False
    return True


_SPEC_PATTERNS = (
    ("晶片", re.compile(r"(?<![A-Za-z0-9])(M\d{1,2})(?:\s?(?:Pro|Max|Ultra))?(?![A-Za-z0-9])"), lambda m: m.group(1).upper()),
    ("容量", re.compile(r"(?<![\d.])(\d+)\s?(TB|T|GB|G)(?![A-Za-z])", re.I),
     lambda m: str(int(m.group(1)) * (1024 if m.group(2).upper().startswith("T") else 1))),
    ("體積", re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s?(ml|mL|ML|毫升|cc|L|公升)(?![A-Za-wyz])"),
     lambda m: str(round(float(m.group(1)) * (1000 if m.group(2) in ("L", "公升") else 1)))),
    ("尺寸", re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s?(?:吋|inch|英吋|\")"), lambda m: m.group(1)),
)


def spec_conflict(query: str, name: str) -> str:
    """使用者指定的規格（M3、128GB、750ml、11 吋）和商品名稱寫的不一樣 → 回傳「晶片 M4（要 M3）」；名稱沒寫就不算衝突。"""
    cell = re.compile(r"行動網路|cellular|\bcell\b|\blte\b|\b5g\b|4g\b", re.I)
    if re.search(r"wi-?fi", query or "", re.I) and not cell.search(query or "") and cell.search(name or ""):
        return "網路 Wi-Fi＋行動網路（使用者要 Wi-Fi 版）"
    for label, rx, norm in _SPEC_PATTERNS:
        want = {norm(m) for m in rx.finditer(query or "")}
        if not want:
            continue
        have = {norm(m) for m in rx.finditer(name or "")}
        if have and not (have & want):
            return f"{label} {'/'.join(sorted(have))}（使用者要 {'/'.join(sorted(want))}）"
    return ""


def strip_part_numbers(text: str) -> str:
    """拿掉料號（MTJV3TA/A、A2968 這種），型號字（WH-1000XM5、MX Master 3S 的 3S）留著：網站搜尋常找不到料號。"""
    keep = set(model_phrase(text).split())

    def drop(m: "re.Match[str]") -> str:
        w = m.group(0)
        return w if w in keep or w.split("/")[0] in keep else " "
    return re.sub(r"\s+", " ", re.sub(r"(?<![\w-])(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{5,}(?:/[A-Z]{1,2})?(?![\w-])",
                                     drop, text or "")).strip()


_UNIT_TOKEN_RE = re.compile(r"^\d+(?:\.\d+)?(?:ml|l|cc|g|kg|mg|gb|g|tb|t|mm|cm|m|w|mah|v|hz|入|吋)$", re.I)
_SHORT_MODEL_RE = re.compile(r"^[A-Za-z]{1,2}\d{1,2}[A-Za-z]?$")   # M3、A17、S9 這種晶片／代號


def model_phrase(query: str) -> str:
    """「羅技 Logitech MX Master 3S 無線滑鼠（黑色）」→「MX Master 3S」（含數字的型號字和它前面最多兩個英文字）。
    容量、尺寸這類單位字（750ml、128GB）不算型號；型號後面緊接的短代號（iPad Air 11 M3 的 M3）一起留著。
    找不到英文型號（「李施德霖 漱口水 750ml」）→ 回空字串，呼叫端改用完整名稱。"""
    words = re.findall(r"[A-Za-z0-9+]+", strip_colors(query))
    for i, w in enumerate(words):
        if re.search(r"\d", w) and not _UNIT_TOKEN_RE.match(w):
            pre = [x for x in words[max(0, i - 2):i] if not re.search(r"\d", x) and len(x) >= 2]
            if not pre and not re.search(r"[A-Za-z]", w):
                continue
            tail = []
            for x in words[i + 1:i + 3]:
                if _SHORT_MODEL_RE.match(x) and not _UNIT_TOKEN_RE.match(x):
                    tail.append(x)
                else:
                    break
            return " ".join(pre + [w] + tail)
    return ""


_ACCESSORY_RE = re.compile(
    r"保護殼|保護套|保護貼|保護膜|玻璃貼|螢幕貼|保貼|貼膜|防丟繩|掛繩|吊繩|耳塞帽|耳塞|耳帽|耳翼|耳機殼|耳機套|耳罩套|耳墊|"
    r"收納包|收納盒|收納袋|收納殼|充電線|傳輸線|轉接頭|轉接器|充電座|充電器|支架|手把套|類比套|搖桿帽|清潔筆|清潔組|"
    r"替換|副廠|周邊|配件|(?<![不])適用\s*(?:於)?\s*[A-Za-z0-9]|專用(?:殼|套|貼|包|線)", re.I)


_PARALLEL_RE = re.compile(r"(?<!非)平行輸入|平輸|水貨|海外版|國際版|日版|美版|港版|陸版")
_CAT_STOP = re.compile(r"價格|售價|推薦|最便宜|便宜|比價|哪家|多少錢?|現貨|公司貨|台灣|中文版|版本?|無線|藍牙|降噪|黑色|白色|新款|全新")


def category_from_message(message: str, query: str) -> str:
    """使用者原話裡、型號後面緊接著的商品種類（「Switch 2 主機在…」→ 主機；「WH-1000XM5 無線降噪耳機，」→ 耳機）。"""
    mp = model_phrase(query)
    if not mp or not message:
        return ""
    m = re.search(r"[\s\-_]*".join(re.escape(w) for w in mp.split()), message, re.I)
    if not m:
        return ""
    tail = re.match(r"\s*([\u4e00-\u9fff]{2,8})", message[m.end():])
    if not tail:
        return ""
    w = re.split(r"[在的於和與跟及要買給比是有]", tail.group(1))[0]
    return category_word(w)


def category_word(query: str) -> str:
    """使用者說的商品種類：查詢最後一個中文詞的最後兩個字（「無線滑鼠」→滑鼠、「主機」→主機、「降噪耳機」→耳機）。"""
    words = [w for w in re.findall(r"[\u4e00-\u9fff]{2,}", re.sub(r"[（(][^）)]*[）)]", " ", query or ""))
             if _CAT_STOP.sub("", w) and not re.fullmatch(r"公尺|公分|公斤|公克|公升|毫升|英吋|吋|入|件|組|個|台", w)]
    if not words:
        return ""
    w = _CAT_STOP.sub("", words[-1])
    return w[-2:] if len(w) >= 2 else ""


def accessory_note(query: str, name: str) -> str:
    """商品名稱像配件（保護殼、耳塞、充電線、「適用 AirPods」…）而使用者沒說要配件 → 回傳那個字。"""
    q = query or ""
    for m in _ACCESSORY_RE.finditer(name or ""):
        w = m.group(0)
        if w.rstrip("0123456789 ").lower() not in q.lower() and not _ACCESSORY_RE.search(q):
            return w.strip()
    return ""


def variant_note(query: str, name: str) -> str:
    """商品名稱有使用者沒說的版本字（Lite、For Mac、企業版、盒損…）→ 回傳那幾個字，提醒不是同一款。"""
    q = (query or "").lower()
    found = [m.group(0) for m in _VARIANT_RE.finditer(name or "") if m.group(0).lower() not in q]
    return "、".join(dict.fromkeys(found))


def looks_blocked(data: Dict[str, Any]) -> bool:
    head = f"{data.get('title', '')} {data.get('head', '')}"
    if data.get("ld") or data.get("items"):
        return False
    if data.get("search_template") and not _BLOCK_RE.search(head):   # 首頁還在載入，但已經找得到搜尋網址
        return False
    return bool(_BLOCK_RE.search(head)) or int(data.get("text_len") or 0) < 200


# ---------------------------------------------------------------- 使用者自己的瀏覽器（網站擋背景瀏覽器時）
def parse_uia_sequence(items: List[Tuple[str, str, str]], title: str, page_url: str) -> Dict[str, Any]:
    """無障礙樹讀到的 [(種類, 文字, 網址)] → 跟 _JS 一樣格式的原始資料（盡力而為）。"""
    data: Dict[str, Any] = {"is_product_url": bool(re.search(r"/(prod|product|products|goods|item|items|gdsale|dp|i)/|[?&](i_code|gdid|pid|productid|itemid|goodsid)=|goodsdetail", page_url, re.I))
                            and not re.search(r"search|keyword", page_url, re.I), "url": page_url, "title": title, "ld": [], "meta": {}, "main": None, "items": [],
                            "text_len": sum(len(n) for _k, n, _u in items), "head": " ".join(n for _k, n, _u in items[:40])[:400]}
    prod_re = re.compile(r"/(prod|product|products|goods|item|items|gdsale|dp|i)/|[?&](i_code|gdid|pid|productid|itemid|goodsid|id)=|goodsdetail|\.html?$", re.I)
    # 搜尋頁：商品連結後面幾個節點裡出現價格
    seen = set()
    for i, (k, name, url) in enumerate(items):
        if k != "link" or not url or url in seen or len(name.strip()) < 6 or not prod_re.search(url):
            continue
        prices = []
        prev = ""
        for k2, n2, u2 in items[i + 1:i + 16]:
            if k2 == "link" and u2 and u2 != url and prod_re.search(u2) and len(n2.strip()) >= 6:
                break
            if (_PRICE_RE.search(n2) and len(n2) <= 30) or is_bare_price(n2, prev):
                prices.append(n2.strip())
            prev = n2
        if any("," in x or _PRICE_RE.search(x) for x in prices):   # 有正常價格時，旁邊的小數字是評分、評價數
            prices = [x for x in prices if "," in x or _PRICE_RE.search(x)]
        if prices:
            seen.add(url)
            near = [n0 for k0, n0, _u0 in items[max(0, i - 2):i] if k0 != "link"]   # 商品名稱上面的標語（平行輸入、預購…）
            after = []
            for k2, n2, u2 in items[i + 1:i + 16]:
                if k2 == "link" and u2 and u2 != url and prod_re.search(u2):
                    break
                after.append(n2)
            data["items"].append({"name": name.strip()[:160], "url": url, "prices": prices[:4],
                                  "text": " ".join(near + [name] + after)[:300]})
    data["search_template"] = search_template_from_links([(n, u) for k, n, u in items if k == "link"], page_url)
    # 商品頁：從和網頁標題對得上的那段文字往下，到下一個商品連結為止
    key = re.split(r"\s+[-|｜]\s+", title or "")[0].strip()
    if key:
        def _norm(x: str) -> str:
            return re.sub(r"[【】\[\]「」\s]", "", x or "").lower()
        nk = _norm(key)
        cands = [(i, _norm(n)) for i, (k, n, _u) in enumerate(items)
                 if k == "text" and len(n.strip()) >= 6 and (_norm(n) in nk or nk in _norm(n))]
        # 最像標題的那一個：完全一樣 > 包含整個標題 > 標題裡最長的一段（不要停在選單裡的品牌名）
        best = sorted(cands, key=lambda c: (c[1] != nk, nk not in c[1], -len(c[1])))
        start = best[0][0] if best else None
        if start is not None:
            texts = []
            for k, n, u in items[start + 1:start + 160]:   # 「可訂購時通知我」常在分期、配送說明後面
                if k == "link" and u and prod_re.search(u) and len(n.strip()) >= 6 and u.split("?")[0] != page_url.split("?")[0]:
                    break
                if n.strip():
                    texts.append(n.strip())
            data["main"] = {"name": key, "texts": texts, "stop": ""}
    return data


def search_template_from_links(links: List[Tuple[str, str]], page_url: str) -> str:
    """「熱門搜尋」這類連結（連結文字＝網址裡的關鍵字）→ 這家網站的搜尋網址樣板，{q} 是關鍵字的位置。"""
    origin = "{0.scheme}://{0.netloc}".format(urllib.parse.urlparse(page_url))
    for text, href in links:
        t = (text or "").strip()
        if not (2 <= len(t) <= 20) or "search" not in (href or "").lower():
            continue
        u = urllib.parse.urlparse(href)
        if "{0.scheme}://{0.netloc}".format(u) != origin:
            continue
        segs = u.path.split("/")
        for i, seg in enumerate(segs):
            if urllib.parse.unquote(seg) == t:
                segs[i] = "{q}"
                return origin + "/".join(segs)
        qs = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
        for k, v in qs:
            if v == t:
                rest = urllib.parse.urlencode([(a, b) for a, b in qs if a != k])
                return origin + u.path + "?" + urllib.parse.quote(k) + "={q}" + ("&" + rest if rest else "")
    return ""


_BLANK_TITLE_RE = re.compile(r"新分頁|new tab|about:blank|^未命名|^untitled|^載入中|^loading", re.I)
_BROWSER_SUFFIX_RE = re.compile(r"\s+[-–—]\s+(Google Chrome|Microsoft​? Edge|Mozilla Firefox|Brave|Opera).*$")


def _browser_windows(auto, exe_name: str) -> Dict[int, Any]:
    import psutil
    out: Dict[int, Any] = {}
    for w in auto.GetRootControl().GetChildren():
        try:
            if psutil.Process(w.ProcessId).name().lower() == exe_name:
                out[w.NativeWindowHandle] = w
        except Exception:
            continue
    return out


def close_tab_by_title(win, page_title: str) -> bool:
    """用分頁自己的「關閉」按鈕關掉指定的分頁（UIA Invoke，不動滑鼠鍵盤、不用搶前景）。"""
    import uiautomation as auto
    key = (page_title or "").strip()[:30]
    if not key:
        return False
    try:
        for c, _d in auto.WalkControl(win, maxDepth=14):
            if c.ControlTypeName == "TabItemControl" and (c.Name or "").strip()[:30] == key:
                for b in c.GetChildren():
                    if b.ControlTypeName == "ButtonControl":
                        try:
                            b.GetInvokePattern().Invoke()
                            return True
                        except Exception:
                            continue
    except Exception:
        pass
    return False


def _tab_ids(auto, win) -> Dict[Tuple[int, ...], Any]:
    """視窗裡所有分頁（TabItem）的 UIA RuntimeId → 控制項。RuntimeId 在分頁存在期間不變，用來認出「新開的那一頁」。"""
    out: Dict[Tuple[int, ...], Any] = {}
    try:
        for c, _d in auto.WalkControl(win, maxDepth=14):
            if c.ControlTypeName == "TabItemControl":
                try:
                    out[tuple(c.GetRuntimeId())] = c
                except Exception:
                    continue
    except Exception:
        pass
    return out


def _close_tab_item(tab) -> bool:
    """按這個分頁自己的關閉鈕（不動滑鼠鍵盤，也不會關到別的分頁）。"""
    try:
        for b in tab.GetChildren():
            if b.ControlTypeName == "ButtonControl":
                try:
                    b.GetInvokePattern().Invoke()
                    return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


def _read_in_user_browser_sync(url: str, exe: str, open_timeout: float = 20.0, read_timeout: float = 15.0) -> Dict[str, Any]:
    import uiautomation as auto
    from . import user_browser_search as ubs
    with auto.UIAutomationInitializerInThread():
        exe_name = os.path.basename(exe).lower()
        wins_before = _browser_windows(auto, exe_name)
        before = {h: (w.Name or "") for h, w in wins_before.items()}
        tabs_before: set = set()
        for w in wins_before.values():
            tabs_before |= set(_tab_ids(auto, w).keys())
        subprocess.Popen([exe, url], close_fds=True)
        # 背景程式不能把視窗搶到最前面（Windows 擋搶焦點），所以不看前景。認「新出現的分頁」（RuntimeId 之前沒有），
        # 不是「標題有變的視窗」：使用者自己切分頁、或 "(3) Inbox" 這種會自己變的標題都會被誤認成我們開的頁
        win = None
        my_tab = None
        opened_title = ""
        deadline = time.time() + open_timeout
        while time.time() < deadline and win is None:
            time.sleep(0.5)
            for h, w in _browser_windows(auto, exe_name).items():
                new_tabs = [t for k, t in _tab_ids(auto, w).items() if k not in tabs_before]
                if new_tabs:
                    name = w.Name or ""
                    if name and not _BLANK_TITLE_RE.search(name):
                        win, my_tab, opened_title = w, new_tabs[-1], name
                        break
                elif h not in before:  # 全新視窗但讀不到分頁列：整個視窗都是我們開的
                    name = w.Name or ""
                    if name and not _BLANK_TITLE_RE.search(name):
                        win, opened_title = w, name
                        break
                elif not tabs_before and (w.Name or "") != before.get(h, ""):
                    # 這個瀏覽器（或這台電腦的無障礙設定）完全讀不到分頁列：退回舊做法「看標題變了的視窗」來讀，
                    # 但讀完不關任何分頁（認不出哪一頁是我們開的，寧可留著也不能關到使用者的）
                    name = w.Name or ""
                    if name and not _BLANK_TITLE_RE.search(name):
                        win, opened_title = w, name
                        break
        if win is None:
            return {"ok": False, "error": "使用者的瀏覽器沒有開出這個網頁（逾時）"}
        new_window = win.NativeWindowHandle not in before
        hwnd = win.NativeWindowHandle
        ubs._enable_web_accessibility(hwnd)
        seq: List[Tuple[str, str, str]] = []
        title = opened_title
        try:
            for _ in range(8):
                time.sleep(1.2)
                title = win.Name or title
                seq = []
                t0 = time.time()
                for c, _d in auto.WalkControl(win, maxDepth=45):
                    if time.time() - t0 > read_timeout:
                        break
                    ct = c.ControlTypeName
                    if ct == "HyperlinkControl":
                        u = ""
                        try:
                            u = c.GetValuePattern().Value or ""
                        except Exception:
                            pass
                        seq.append(("link", c.Name or "", u))
                    elif ct in ("TextControl", "HeaderControl", "HeaderItemControl"):
                        seq.append(("text", c.Name or "", ""))
                if sum(1 for _k, n, _u in seq if n.strip()) > 40 and any(k == "link" for k, _n, _u in seq):
                    break
        finally:
            # 一定關掉自己開的那個分頁；只用「新開分頁」本身的關閉鈕，絕不按標題找（使用者可能有同標題分頁）
            # 也絕不對前景送 Ctrl+W（那會關掉使用者目前正在看的分頁）
            closed = _close_tab_item(my_tab) if my_tab is not None else False
            if not closed and my_tab is None and new_window:
                try:  # 整個視窗是我們開的而且只有這一頁：關掉視窗
                    win.GetWindowPattern().Close()
                except Exception:
                    pass
        return {"ok": True, "seq": seq, "title": _BROWSER_SUFFIX_RE.sub("", title)}


def _tpl_cache_path():
    from .runtime_paths import user_data_root
    return user_data_root() / "cache" / "shop_search_templates.json"


def remember_search_template(page_url: str, tpl: str) -> None:
    """記住這家網站的搜尋網址格式（讀到過一次就記）：之後首頁被擋，也能直接去搜尋頁。"""
    host = urllib.parse.urlparse(page_url).netloc.lower()
    if not host or "{q}" not in (tpl or "") or urllib.parse.urlparse(tpl).netloc.lower() != host:
        return
    try:
        path = _tpl_cache_path()
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if data.get(host) != tpl:
            data[host] = tpl
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def known_search_template(page_url: str) -> str:
    try:
        path = _tpl_cache_path()
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return str(data.get(urllib.parse.urlparse(page_url).netloc.lower()) or "")
    except Exception:  # noqa: BLE001
        return ""


async def _read_in_user_browser(brain, url: str) -> Dict[str, Any]:
    from . import user_browser_search as ubs
    desktop = getattr(brain, "desktop", None)
    if desktop is None or not hasattr(desktop, "wait_for_safe_foreground_slot"):
        return {"ok": False, "error": "沒有桌面控制，不能用使用者的瀏覽器"}
    exe, err = ubs._browser_exe(brain)
    if err:
        return {"ok": False, "error": err}
    async with ubs._get_lock():
        ok, why = await desktop.wait_for_safe_foreground_slot(
            max_wait_seconds=3.0, action=f"在您的預設瀏覽器開新分頁讀取商品頁（{urllib.parse.urlparse(url).netloc}），讀完會關掉")
        if not ok:
            return {"ok": False, "error": f"現在不能用畫面：{why}"}
        res = await asyncio.to_thread(_read_in_user_browser_sync, url, exe)
    if not res.get("ok"):
        return res
    data = parse_uia_sequence(res["seq"], res["title"], url)
    if _BLOCK_RE.search(f"{res['title']} {data['head']}") and not data["items"]:
        return {"ok": False, "blocked_by_site": True,
                "error": "網站在使用者的瀏覽器也跳出機器人驗證或拒絕存取。不能繞過：請使用者自己打開看，或改查別家。"}
    return {"ok": True, "data": data, "browser": os.path.splitext(os.path.basename(exe))[0]}


async def extract_products(brain, args: Dict[str, Any]) -> Dict[str, Any]:
    url = str(args.get("url") or "").strip()
    if re.match(r"^[\w-]+(\.[\w-]+)+/?$", url):   # 只給網域（momoshop.com.tw）→ 當首頁
        url = "https://" + url
    if not re.match(r"^https?://", url):
        return {"ok": False, "error": "請給完整網址（http 或 https 開頭）"}
    query = str(args.get("query") or "").strip()
    _pu = urllib.parse.urlparse(url)
    is_home = _pu.path in ("", "/") and not _pu.query
    max_items = max(1, min(int(args.get("max_items") or 8), 30))
    wa = getattr(brain, "web_auditor", None) if brain else None
    if wa is not None and hasattr(wa, "egress_check"):
        blocked = await wa.egress_check(url, "讀購物網站的商品價格", "extract_products")
        if blocked:
            return {"ok": False, "error": blocked}
    bc = getattr(brain, "browser_controller", None) if brain else None
    data: Optional[Dict[str, Any]] = None
    via = ""
    note = ""
    if bc is not None:
        try:
            nav = await bc.navigate(url)
            for _ in range(6):        # 動態網頁：價格常晚一點才出來
                await asyncio.sleep(1.0)
                data = (await bc.evaluate_js(_JS)).get("value") or {}
                if (data.get("ld") or data.get("items") or (data.get("main") or {}).get("texts")) \
                        and (data.get("search_template") or _ > 3):   # 頁首的搜尋連結常晚一點才載入
                    break
            via = "Syntra 背景瀏覽器"
            if nav and not nav.get("ok") and not data:
                note = str(nav.get("error") or "")
        except Exception as e:  # noqa: BLE001
            note = f"背景瀏覽器讀取失敗：{e}"
            data = None
    if (data is None or looks_blocked(data)) and is_home and query and not args.get("_no_follow"):
        known = known_search_template(url)   # 首頁被擋：之前記住過這家的搜尋網址就直接去搜尋頁
        if known:
            q0 = model_phrase(query) or strip_colors(query) or query
            return await extract_products(brain, {**args, "url": known.replace("{q}", urllib.parse.quote(q0)),
                                                  "query": q0, "_category": args.get("_category") or query, "_home_query": query})
    if data is None or looks_blocked(data):
        ub = await _read_in_user_browser(brain, url)
        if not ub.get("ok"):
            return {"ok": False, "url": url, **({"blocked_by_site": True} if ub.get("blocked_by_site") else {}),
                    "error": ("背景瀏覽器被這個網站擋下（很多購物網站會擋自動化瀏覽器）；" if data is not None else "")
                    + str(ub.get("error") or note or "讀不到這個網頁")}
        data = ub["data"]
        via = f"您的 {ub['browser']}（網站擋背景瀏覽器，改用一般瀏覽器開分頁讀，讀完已關掉）"
    tpl0 = str(data.get("search_template") or "")
    if tpl0:
        remember_search_template(data.get("url") or url, tpl0)
    if is_home and query and not args.get("_no_follow"):   # 給的是首頁：直接用這家網站自己的搜尋去找
        if tpl0:
            q0 = model_phrase(query) or strip_colors(query) or query
            return await extract_products(brain, {**args, "url": tpl0.replace("{q}", urllib.parse.quote(q0)),
                                                  "query": q0, "_category": args.get("_category") or query, "_home_query": query})
        return {"ok": False, "url": url, "error": "這個首頁找不到網站自己的搜尋網址；請改給這家網站的搜尋結果頁或商品頁網址。"}
    res = from_page(data, query, max_items, str(args.get("_category") or ""))
    prods = res["products"]
    out: Dict[str, Any] = {"ok": bool(prods), "url": data.get("url") or url, "page_title": data.get("title") or "",
                           "page_kind": {"product": "商品頁", "list": "搜尋／列表頁"}.get(res["kind"], "看不出來"),
                           "products": prods, "read_via": via}
    if res["dropped_irrelevant"]:
        out["dropped_irrelevant"] = res["dropped_irrelevant"]
    tpl = str(data.get("search_template") or "")
    # 商品頁（不論有沒有標價）或讀不到東西的頁面：再讀這家網站的搜尋結果，找同款、有貨、最便宜的那個。
    # 比價時單一商品頁不一定是這家最便宜的賣場；網址錯了（搜尋路徑不對、商品下架）也靠這個救回來。
    home_q = str(args.get("_home_query") or "")
    if home_q and res["kind"] == "list" and tpl and not args.get("_no_follow") \
            and not any(not p.get("different_version") for p in prods):
        # 從首頁搜的短關鍵字只搜到配件、別的版本：用完整商品名再搜一次
        # 完整商品名，但拿掉料號（MTJV3TA/A 這種）：網站搜尋常找不到料號
        full = strip_part_numbers(strip_colors(home_q))
        if full and full != query:
            url2 = tpl.replace("{q}", urllib.parse.quote(full))
            sub2 = await extract_products(brain, {"url": url2, "query": full, "_category": args.get("_category") or home_q,
                                                  "max_items": max_items, "_no_follow": True})
            if any(not p.get("different_version") for p in sub2.get("products") or []):
                return sub2
    if (res["kind"] == "product" and prods) or not prods:
        # 搜尋字要短：只用型號那幾個字（MX Master 3S），顏色、「無線滑鼠」這類字一多，網站反而搜不到
        q = model_phrase(query) or strip_colors(query) or (re.sub(r"\s*[-|｜].*$", "", prods[0]["name"]) if prods else "")
        if tpl and q and query:
            out["site_search_url"] = tpl.replace("{q}", urllib.parse.quote(q))
            if not prods:
                why = "這頁讀不到商品（網址可能不對或商品已下架）"
            elif not prods[0].get("price") or prods[0]["availability"] in ("缺貨", "已停售", "預購"):
                why = f"這個商品頁沒有可買的價格（{prods[0]['availability'] if prods[0].get('price') else '沒標價'}）"
            else:
                why = "單一商品頁不一定是這家最便宜的賣場"
            out["next_step"] = (f"{why}。已自動讀這家網站的搜尋結果（same_site_search）："
                                "比價時用 same_site_search.cheapest_available（同款、有貨、最便宜），沒有才用這個商品頁。")
            if not args.get("_no_follow"):   # 自動多讀一層：模型常不會自己去讀搜尋頁
                sub = await extract_products(brain, {"url": out["site_search_url"], "query": q, "_category": args.get("_category") or query,
                                                     "max_items": 6, "_no_follow": True})
                full = strip_colors(query)
                if full and full != q and not any(not p.get("different_version") for p in sub.get("products") or []):
                    # 短關鍵字只搜到配件（AirPods Pro 2 → 一堆保護殼）：用完整商品名再搜一次
                    url2 = tpl.replace("{q}", urllib.parse.quote(full))
                    sub2 = await extract_products(brain, {"url": url2, "query": full, "_category": args.get("_category") or query,
                                                          "max_items": 6, "_no_follow": True})
                    if any(not p.get("different_version") for p in sub2.get("products") or []):
                        sub, out["site_search_url"] = sub2, url2
                out["same_site_search"] = {k: sub.get(k) for k in ("ok", "url", "products", "cheapest_available", "error")
                                           if sub.get(k) is not None}
                if sub.get("products"):
                    out["ok"] = True
    if res["kind"] == "product" and prods and not prods[0].get("price"):
        out["ok"] = True
        out["message"] = "這是商品頁，但頁面上這個商品沒有標價（下面的推薦商品價格不算）。可以改讀該網站搜尋這個商品的結果頁。"
    in_stock = [p for p in prods if p.get("price") and not p.get("different_version")
                and p["availability"] not in ("缺貨", "預購", "已停售", "缺貨（可預訂）")]
    if res["kind"] == "list" and in_stock and not args.get("_no_stock_check"):
        # 搜尋頁的商品格常看不出庫存：最便宜的那幾個打開商品頁確認，缺貨的換下一個（最多看 3 個）
        checked = 0
        for cand in sorted(in_stock, key=lambda p: p["price"]):
            # 最便宜的那個一定打開商品頁確認價格和庫存（搜尋頁的價格可能是區間的最低價、或折扣前後不同）
            if checked >= 3 or not cand.get("url") or cand["url"] == out["url"]:
                break
            checked += 1
            try:
                det = await extract_products(brain, {"url": cand["url"], "query": query, "_no_follow": True,
                                                     "_no_stock_check": True, "max_items": 1})
                d0 = (det.get("products") or [{}])[0]
                if d0.get("different_version") or (d0.get("name") and not model_tokens_match(query, d0["name"])):
                    d0 = {}   # 商品頁讀到的不是同一款（轉址、下架換成別的商品）：不拿來改價格和庫存
                if d0.get("availability") and d0["availability"] != "看不出來":
                    cand["availability"] = d0["availability"] + "（已開商品頁確認）"
                if d0.get("price_range"):
                    cand["price_range"] = d0["price_range"]
                elif d0.get("price") and d0["price"] != cand["price"]:
                    cand["price_on_product_page"] = d0["price"]
                    if cand["price"] in (d0.get("prices_on_page") or []):
                        cand["price_note"] = (f"商品頁也有標 {cand['price']}（折後價），另一個 {d0['price']} 多半是折扣前的促銷價：以 {cand['price']} 為準")
                    else:
                        cand["price_note"] = (f"搜尋頁標 {cand['price']}，商品頁標 {d0['price']}：兩邊不一樣，表格兩個都寫出來，請使用者以商品頁為準")
            except Exception:  # noqa: BLE001
                break
            if not re.search(r"缺貨|預購|停售", cand["availability"]):
                break
        in_stock = [p for p in in_stock if not re.search(r"缺貨|預購|停售", p["availability"])]
    if in_stock:
        best = min(in_stock, key=lambda p: p["price"])
        out["cheapest_available"] = {"name": best["name"], "price": best["price"], "url": best["url"],
                                     "availability": best["availability"]}
        if best.get("price_range"):
            out["cheapest_available"]["price_range"] = best["price_range"]
            out["cheapest_available"]["price_note"] = (f"頁面標的是價格區間 {best['price_range']}（依規格／口味不同），"
                                                       "最低價不一定是使用者要的那一種：表格要寫區間，不能只寫最低價")
    out["notes"] = ["表格的商品連結用 products[].url（商品頁），不要放搜尋頁網址。",
                    "「最便宜」只能從有貨、沒有 different_version 的商品裡選；缺貨的另外註明，不要和有貨的並列最便宜。",
                    "price 是頁面標的售價（新台幣，不含運費、折價券、點數回饋）；original_price 是劃掉的原價。",
                    "availability 是「缺貨／預購／已停售」的不能當成最便宜推薦，表格裡要標出來。",
                    "availability 是「看不出來」就寫「頁面未標示」，不能寫成有貨；但看不出來不等於缺貨，價格最低的照樣可以說最便宜（註明庫存未標示）。",
                    "different_version 是平行輸入的要另外標明；有 price_range 的要寫區間，有 price_note 的照它說明。",
                    "名稱要和使用者要的型號、規格（顏色、版本、Lite／Pro、For Mac）一致才放在一起比。",
                    "運費、到貨速度這個工具不一定讀得到：沒讀到就寫「頁面未標示」，不要猜。"]
    if not prods:
        out["error"] = ("這頁讀不到商品價格" + (f"（{note}）" if note else "")
                        + "。如果是商品頁，可能沒有標價（預購、缺貨或需要登入）；可以改讀該網站的搜尋結果頁。")
    return out


async def run_tool(name: str, args: Dict[str, Any], brain=None) -> Tuple[str, Optional[str]]:
    if name == "extract_products":
        return json.dumps(await extract_products(brain, args or {}), ensure_ascii=False, indent=1), None
    return json.dumps({"ok": False, "error": f"未知工具：{name}"}, ensure_ascii=False), None
