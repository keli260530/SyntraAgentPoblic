# -*- coding: utf-8 -*-
"""
網頁操作心得（給參考資料、讓 AI 自己學，不寫死任何網站的操作步驟）。

兩部分：
1. 內建通用網站參考（REFERENCE）：跟著程式一起出貨、唯讀。內容是各類網站共通的觀察與判斷方法，
   讓剛安裝、還沒累積任何經驗的電腦也有基本功。
2. 使用者確認過的心得：每次操作網頁的過程先記成「這一輪的紀錄」；使用者按 👍／👎 時，
   請 AI 回顧那一輪，整理成「可以套用到同類型網站」的心得（不是點哪個按鈕、不含個人資料）。
   全部存在使用者資料夾（文件\\Syntra\\data\\web_insights），不放在程式資料夾。

AI 透過 web_howto 工具查詢：內建參考 ＋ 跟這次有關的已確認心得。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core import runtime_paths as _rp_user  # 使用者資料一律放「文件\Syntra」，不放程式資料夾

_DATA_DIR = _rp_user.writable_data_dir("web_insights")
MAX_EPISODES = 40
MAX_INSIGHTS = 400

# 常見瀏覽器的執行檔名稱（用來判斷「這一輪操作的視窗是不是瀏覽器」，不涉及任何網站）
BROWSER_PROCESSES = {"chrome", "msedge", "firefox", "brave", "opera", "opera_gx", "vivaldi", "arc",
                     "iexplore", "whale", "yandex", "chromium", "librewolf", "waterfox", "thorium"}

TOOL_SPEC = {
    "name": "web_howto",
    "description": "操作網頁（使用者畫面上的瀏覽器、或 Syntra 自己的瀏覽器）之前先查：回傳通用的網站觀察與操作方法，"
                   "以及過去使用者按 👍 確認過、跟這次有關的網站心得（按 👎 的會標成「不要這樣做」）。唯讀。"
                   "心得只是參考，仍要看當下的畫面確認。",
    "parameters": {"type": "object", "properties": {
        "task": {"type": "string", "description": "這次要在網頁上做什麼"},
        "page_title": {"type": "string", "description": "目前網頁或瀏覽器視窗的標題（可省略）"}},
        "required": ["task"]},
}
TOOL_NAMES = {TOOL_SPEC["name"]}
READ_ONLY = {TOOL_SPEC["name"]}

REFERENCE = """### 通用網站參考（任何網站都適用；先看畫面，再對照這些常見情況）
- 先認識網站：標題、導覽列／側邊選單、目前位置的路徑、頁尾連結，判斷這是哪一類網站、目前在第幾層。
  每個網站的名稱與位置都不同，靠內容判斷，不要靠固定字眼找。
- 清單類頁面（課程單元、商品、文章、搜尋結果、檔案夾）：清單常只顯示標題；細節、附件、檔案往往要點進去下一層才看得到。
  清單可能分頁（頁碼、下一頁）或往下捲才載入更多（無限捲動），要確認是否已看到全部項目。
- 檔案與文件：點檔名常開「預覽」（同一分頁的浮層、新分頁或內嵌檢視器）。預覽器通常只載入畫面附近的內容，
  要逐畫面讀完或用它內建的搜尋。下載按鈕與預覽是不同的東西，使用者沒說要下載就只預覽。
- 內容裡的連結（程式、資料、補充頁面、影片）可能才是答案所在；跟任務有關就點開看，看完回原處。
- 表單：必填欄位通常有星號或提示；送出、付款、刪除、發布等不可逆的動作一定先停下來讓使用者確認。
  密碼、驗證碼、付款資料不要自己填，交給使用者。
- 彈出內容：Cookie／同意視窗、登入牆、廣告、對話框會擋住畫面或讓點擊沒效果；先處理（選最保護隱私的選項或關閉），
  需要使用者登入時請使用者自己登入。
- 動態網頁：點了之後內容常在同一頁換掉（網址可能沒變），也可能要等一下才載入；每一步都重新看畫面確認變化。
- 分頁標籤：瀏覽器分頁（視窗頂端）和網頁裡的頁籤／選單是不同的東西；使用者說「第幾頁」時，先看兩者各有什麼再判斷。
- 搜尋：網站內建的搜尋框常比自己翻找快；找不到時換同義詞、中英文說法，或改看網站結構。
- 地圖、店家、評分、商品價格這類資料，通常要開啟網頁後才由程式載入：web_fetch 讀不到時，用 browser_navigate 開同一個網址再讀。
- 購物比價：不用先上網搜尋，每家網站直接 extract_products(url=那家網站首頁, query=商品名)，工具會用網站自己的搜尋找同款、有貨、最便宜的；不要用 web_search 加 site:、引號、OR、型號代碼去找商品頁。只比型號、規格相同而且有貨的；表格的價格與連結照工具回傳的值，運費沒讀到就寫「頁面未標示」。
  找「附近的店」：直接用 find_places（程式在地圖上搜尋、讀評分地址、用座標算距離、同一連鎖只留一家）；
  它失敗時才自己在地圖網站搜尋「關鍵字＋地點」讀結果清單。距離、步行時間只能用工具算出的數字。
- 只報告真的看到、讀到的內容；沒看完就說看到哪裡。"""


# ---------------------------------------------------------------- 小工具
def _path(name: str, data_dir: Optional[Path]) -> Path:
    d = data_dir or _DATA_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d / name


def _similarity(a: str, b: str) -> float:
    try:
        from core.app_experience import similarity
        return float(similarity(a, b))
    except Exception:
        import difflib
        return difflib.SequenceMatcher(None, a or "", b or "").ratio()


def _bigrams(text: str) -> set:
    t = re.sub(r"\s+", "", (text or "").lower())
    return {t[i:i + 2] for i in range(len(t) - 1)}


def _overlap(a: str, b: str) -> float:
    ga, gb = _bigrams(a), _bigrams(b)
    return len(ga & gb) / len(ga) if ga and gb else 0.0


def _mask(text: str) -> str:
    try:
        from core.smart_file_organizer import mask_sensitive
        return mask_sensitive(text)
    except Exception:
        return text


def _proc_of_hwnd(hwnd: int) -> str:
    try:
        import psutil
        import win32process
        _, pid = win32process.GetWindowThreadProcessId(int(hwnd))
        return psutil.Process(pid).name().lower().removesuffix(".exe")
    except Exception:
        return ""


def _title_of_hwnd(hwnd: int) -> str:
    try:
        import win32gui
        return win32gui.GetWindowText(int(hwnd)) or ""
    except Exception:
        return ""


def browser_titles(tool_steps: List[Dict[str, Any]], proc_fn: Callable[[int], str] = _proc_of_hwnd,
                   title_fn: Callable[[int], str] = _title_of_hwnd) -> List[str]:
    """這一輪操作過的瀏覽器視窗標題（沒操作瀏覽器就回傳空清單）。"""
    titles: List[str] = []
    seen_h = set()
    for st in tool_steps or []:
        tool = str(st.get("tool") or "")
        if tool.startswith("browser_"):
            if "Syntra 自己的瀏覽器" not in titles:
                titles.append("Syntra 自己的瀏覽器")
            continue
        try:
            h = int((st.get("args") or {}).get("hwnd") or 0)
        except (TypeError, ValueError):
            h = 0
        if not h or h in seen_h:
            continue
        seen_h.add(h)
        if proc_fn(h) in BROWSER_PROCESSES:
            t = title_fn(h).strip()
            if t and t not in titles:
                titles.append(t)
    return titles


def _trace(tool_steps: List[Dict[str, Any]], sanitize: Callable[[str], str], limit: int = 40) -> List[str]:
    out = []
    for st in (tool_steps or [])[:limit]:
        args = json.dumps(st.get("args") or {}, ensure_ascii=False)[:160]
        res = str(st.get("result_preview") or "").replace("\n", " ")[:220]
        out.append(_mask(sanitize(f"{st.get('tool')} {args} → {res}")))
    return out


# ---------------------------------------------------------------- 每一輪的紀錄
def record_episode(user_message: str, tool_steps: List[Dict[str, Any]], final_text: str,
                   sanitize: Callable[[str], str] = lambda s: s, data_dir: Optional[Path] = None,
                   titles: Optional[List[str]] = None) -> bool:
    """有操作瀏覽器的回合先記下來（不算學會；等使用者按 👍／👎 才整理成心得）。"""
    titles = titles if titles is not None else browser_titles(tool_steps)
    if not titles or not (user_message or "").strip():
        return False
    ep = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "request": _mask(sanitize(user_message))[:600],
          "titles": [_mask(sanitize(t))[:120] for t in titles[:5]],
          "trace": _trace(tool_steps, sanitize), "reply": _mask(sanitize(final_text or ""))[:800]}
    p = _path("episodes.jsonl", data_dir)
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    lines = (lines + [json.dumps(ep, ensure_ascii=False)])[-MAX_EPISODES:]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def find_episode(request: str, data_dir: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    p = _path("episodes.jsonl", data_dir)
    if not p.exists():
        return None
    req = _mask(request or "")
    for line in reversed(p.read_text(encoding="utf-8").splitlines()):
        try:
            ep = json.loads(line)
        except ValueError:
            continue
        if _similarity(ep.get("request", ""), req) >= 0.85:
            return ep
    return None


# ---------------------------------------------------------------- 心得
def load_insights(data_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    p = _path("insights.json", data_dir)
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_insights(items: List[Dict[str, Any]], data_dir: Optional[Path]) -> None:
    items = sorted(items, key=lambda x: (x.get("confirmed", 0), x.get("last", "")), reverse=True)[:MAX_INSIGHTS]
    _path("insights.json", data_dir).write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")


def merge_insights(new: List[Dict[str, Any]], site: str, site_type: str, liked: bool,
                   data_dir: Optional[Path] = None) -> int:
    """把新心得併進去：意思幾乎一樣的就累加確認次數，不重複存；跟新的 👎 相反的舊心得降級。"""
    items = load_insights(data_dir)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    added = 0
    for it in new:
        text = str(it.get("text") or "").strip()[:160]
        kind = "avoid" if (str(it.get("kind")) == "avoid" or not liked) else "do"
        if len(text) < 6:
            continue
        same = next((x for x in items if x.get("kind") == kind and _similarity(x.get("text", ""), text) >= 0.8), None)
        if same:
            same["confirmed"] = int(same.get("confirmed", 1)) + 1
            same["last"] = now
            for key, val in (("site", site), ("site_type", site_type)):
                if val and val not in str(same.get(key, "")):
                    same[key] = (str(same.get(key, "")) + "、" + val).strip("、")[:120]
        else:
            items.append({"kind": kind, "text": text, "site": site[:80], "site_type": site_type[:40],
                          "confirmed": 1, "first": now, "last": now})
            added += 1
        if kind == "avoid":   # 使用者說這樣不對：意思相近的「建議做法」降級
            for x in items:
                if x.get("kind") == "do" and _similarity(x.get("text", ""), text) >= 0.8:
                    x["confirmed"] = max(0, int(x.get("confirmed", 1)) - 1)
    items = [x for x in items if x.get("kind") == "avoid" or int(x.get("confirmed", 1)) > 0]
    _save_insights(items, data_dir)
    return added


_DISTILL_PROMPT = """你在幫一個電腦助理整理「操作網頁的心得」。下面是它某一次操作網頁的過程，使用者表示：{verdict}。
請回顧過程，整理出下次在「同一類型的網站」也用得上的心得。

規則：
1. 寫觀察與判斷的方法：要找的東西通常在哪一層、怎麼認出來、怎麼確認做對了、要注意什麼陷阱。
2. 不要寫元件編號（#12）、座標、視窗代碼，也不要寫這次的個人資料（姓名、帳號、學號、課程或檔案的具體名稱、網址參數）。
3. {kind_rule}
4. site 是網站名稱（從視窗標題判斷，不確定就給空字串）；site_type 是你判斷的網站類型，用簡短的一般名稱。
5. 最多 4 則，每則不超過 80 個字，用繁體中文。
只回傳 JSON：{{"site": "...", "site_type": "...", "insights": [{{"kind": "do 或 avoid", "text": "..."}}]}}

使用者的要求：{request}
操作的網頁視窗：{titles}
操作過程（工具 參數 → 結果摘要）：
{trace}
最後的回覆：{reply}"""


def _parse_json(text: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


async def learn_from_feedback(brain, request: str, liked: bool, reason: str = "",
                              data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """使用者按了 👍／👎：找到那一輪的網頁操作紀錄，請 AI 整理成心得存起來。"""
    ep = find_episode(request, data_dir)
    if not ep:
        return {"ok": False, "learned": 0, "reason": "這一輪沒有操作網頁的紀錄"}
    verdict = "做對了，結果正確" if liked else f"做得不對（{reason or '結果不正確或沒完成'}）"
    kind_rule = ("這次做對了：寫成 kind=do 的建議做法；過程中走過的冤枉路可以寫成 kind=avoid。" if liked
                 else "這次做錯了：寫成 kind=avoid，說明哪裡判斷錯、下次應該改怎麼觀察或判斷。")
    prompt = _DISTILL_PROMPT.format(verdict=verdict, kind_rule=kind_rule, request=ep.get("request", ""),
                                    titles="、".join(ep.get("titles") or []),
                                    trace="\n".join(ep.get("trace") or [])[:6000], reply=ep.get("reply", ""))
    try:
        res = await brain.call_llm(messages=[{"role": "user", "content": prompt}], temperature=0.1)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "learned": 0, "reason": f"整理心得失敗：{type(e).__name__}"}
    data = _parse_json(str((res or {}).get("content") or ""))
    if not data or not isinstance(data.get("insights"), list):
        return {"ok": False, "learned": 0, "reason": "模型沒有回傳可用的心得"}
    clean = []
    for it in data["insights"][:4]:
        if isinstance(it, dict):
            text = _mask(str(it.get("text") or ""))
            if re.search(r"#\d+|\(\s*\d{2,4}\s*,\s*\d{2,4}\s*\)|hwnd", text, re.I):
                continue   # 帶元件編號或座標的不是可轉移的心得
            clean.append({"kind": it.get("kind"), "text": text})
    n = merge_insights(clean, _mask(str(data.get("site") or "")), str(data.get("site_type") or ""), liked, data_dir)
    return {"ok": True, "learned": len(clean), "new": n, "site_type": data.get("site_type", "")}


def relevant_insights(task: str, page_title: str = "", k: int = 8,
                      data_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    items = load_insights(data_dir)
    if not items:
        return []
    q = f"{task} {page_title}"

    def score(x: Dict[str, Any]) -> float:
        s = _overlap(x.get("text", ""), q) + 0.8 * _overlap(f"{x.get('site', '')} {x.get('site_type', '')}", q)
        if page_title and x.get("site") and any(part and part in page_title
                                                 for part in str(x["site"]).split("、")):
            s += 1.0       # 同一個網站
        return s + min(int(x.get("confirmed", 1)), 5) * 0.05
    ranked = sorted(items, key=score, reverse=True)
    return ranked[:k]


def render(task: str, page_title: str = "", data_dir: Optional[Path] = None) -> str:
    parts = [REFERENCE]
    found = relevant_insights(task, page_title, data_dir=data_dir)
    if found:
        lines = ["", "### 過去使用者確認過的網站心得（參考用，仍以當下畫面為準）"]
        for x in found:
            tag = "✅ 建議" if x.get("kind") == "do" else "⛔ 避免"
            where = "／".join(v for v in (x.get("site_type"), x.get("site")) if v)
            lines.append(f"- {tag}（{where or '一般網站'}，確認 {x.get('confirmed', 1)} 次）：{x.get('text')}")
        parts.append("\n".join(lines))
    else:
        parts.append("\n（還沒有使用者確認過的網站心得；做完後使用者按 👍 就會學起來。）")
    return "\n".join(parts)


async def run_tool(name: str, args: Dict[str, Any], brain=None):
    if name == TOOL_SPEC["name"]:
        return render(str(args.get("task") or ""), str(args.get("page_title") or "")), None
    return f"未知的工具：{name}", None
