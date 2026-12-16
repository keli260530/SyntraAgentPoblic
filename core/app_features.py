# -*- coding: utf-8 -*-
"""
軟體功能目錄（依需求自己學）— 不寫死任何軟體、按鈕名稱或步驟。

做法（對每個軟體都一樣，只用 Windows 無障礙介面的標準元件）：
1. 探索：讀目前畫面的按鈕；把每個「分頁」（TabItem）切過去讀那一頁的按鈕；把「選單列」每個選單展開讀子項目再收起來。
   只做「切換分頁、展開／收合選單」這兩種不會改動資料的動作，從不按任何按鈕；結束後切回原本的分頁。
   出現在每個分頁都有的控制項 = 常駐功能（例如快速存取列），不歸到某個分頁。
2. 存成功能目錄：每個功能記「名稱、位置（分頁 › 群組）、軟體自己的說明文字、快捷鍵」。
3. 依需求查：用使用者這句話跟目錄比對（有本機向量模型就用語意比對，沒有就用字詞重疊），
   找出這個軟體裡可能相關的功能與路徑，交給模型。
4. 用 use_app_feature 打開那個功能（切到它的分頁再按它），成功／失敗都記下來，下次排序參考。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core import runtime_paths as _rp

FEATURE_KINDS = {"button", "split_button", "menu", "toggle", "combo", "link"}
MAX_FEATURES = 3000
MAX_NAME = 60
_lock = threading.Lock()


# ---------------------------------------------------------------- 儲存
def _safe(process_name: str) -> str:
    base = os.path.splitext((process_name or "unknown").lower())[0]
    return re.sub(r"[^\w\-]+", "_", base) or "unknown"


def _path(process_name: str, data_dir: Optional[Path] = None) -> Path:
    return (data_dir or _rp.writable_data_dir("app_features")) / f"{_safe(process_name)}.json"


def load(process_name: str, data_dir: Optional[Path] = None) -> Dict[str, Any]:
    p = _path(process_name, data_dir)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("features"), list):
            d.setdefault("areas", {})
            d.setdefault("uses", {})
            d.setdefault("cases", {})
            return d
    except Exception:
        pass
    return {"process": process_name, "areas": {}, "features": [], "uses": {}, "cases": {}, "explored_at": ""}


def save(cat: Dict[str, Any], data_dir: Optional[Path] = None) -> Path:
    p = _path(cat.get("process") or "unknown", data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cat, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)
    return p


def feature_id(f: Dict[str, Any]) -> str:
    return " › ".join([x for x in (f.get("path") or []) if x] + [f.get("name", "")])


_personal: Optional[List[str]] = None


def _personal_tokens() -> List[str]:
    """使用者自己的帳號名稱（介面右上角常有登入者名字的按鈕）——那是個資不是功能，不記。"""
    global _personal
    if _personal is None:
        toks = set()
        for v in (os.environ.get("USERNAME"), os.environ.get("USERDOMAIN")):
            if v:
                toks.add(v.strip().lower())
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(256)
            size = ctypes.c_ulong(256)
            if ctypes.windll.secur32.GetUserNameExW(3, buf, ctypes.byref(size)):  # 顯示名稱
                full = buf.value.strip().lower()
                toks.add(full)
                toks.update(p for p in re.split(r"[\s,]+", full) if len(p) >= 2)
        except Exception:
            pass
        _personal = [t for t in toks if t]
    return _personal


def _looks_personal(name: str) -> bool:
    low = name.lower()
    if re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", low) or re.search(r"\d{6,}", low):
        return True
    # 整個詞比對（前後不是英數字）：帳號叫 tim 時，Time／Timer／Optimize 不是個資；中文名字沒有詞界線，照子字串比
    for t in _personal_tokens():
        if not t:
            continue
        if re.fullmatch(r"[a-z0-9._-]+", t):
            if len(t) >= 2 and re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", low):
                return True
        elif t in low:
            return True
    return False


def merge(cat: Dict[str, Any], area: str, metas: Sequence[Dict[str, Any]]) -> int:
    """把一個區域（分頁／選單／目前畫面）讀到的控制項併進目錄，回傳新增幾個。"""
    have = {feature_id(f): f for f in cat["features"]}
    added = 0
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    for m in metas:
        name = (m.get("name") or "").strip()
        if not name or len(name) > MAX_NAME or m.get("kind") not in FEATURE_KINDS or _looks_personal(name):
            continue
        group = [x.strip() for x in str(m.get("where") or "").split(">") if x.strip()]
        path = ([area] if area else []) + [g for g in group if g != area][-2:]
        f = {"name": name, "path": path, "kind": m.get("kind")}
        help_text = (m.get("help_text") or m.get("description") or "").strip()
        if help_text:
            f["help"] = help_text[:200]
        if m.get("shortcut"):
            f["shortcut"] = m["shortcut"]
        fid = feature_id(f)
        old = have.get(fid)
        if old:
            old["seen"] = now
            if help_text and not old.get("help"):
                old["help"] = f["help"]
            continue
        f["seen"] = now
        cat["features"].append(f)
        have[fid] = f
        added += 1
    if len(cat["features"]) > MAX_FEATURES:
        cat["features"] = cat["features"][-MAX_FEATURES:]
    return added


def mark_common(cat: Dict[str, Any], per_area: Dict[str, set]) -> None:
    """每個分頁都看得到的控制項（快速存取列、狀態列…）不屬於任何一個分頁 → 移到常駐。"""
    areas = [a for a in per_area if a]
    if len(areas) < 2:
        return
    common = set.intersection(*(per_area[a] for a in areas))
    if not common:
        return
    keep: Dict[str, Dict[str, Any]] = {}
    for f in cat["features"]:
        if f.get("path") and f["path"][0] in areas and f["name"] in common:
            g = dict(f, path=f["path"][1:])
            keep.setdefault(feature_id(g), g)
        else:
            keep.setdefault(feature_id(f), f)
    cat["features"] = list(keep.values())


# ---------------------------------------------------------------- 探索（UI Automation）
def _children(ctrl) -> list:
    try:
        return list(ctrl.GetChildren())
    except Exception:
        return []


def _find_all(root, type_name: str, max_depth: int = 12, limit: int = 60) -> list:
    out, stack = [], [(root, 0)]
    seen = 0
    while stack and len(out) < limit and seen < 4000:
        c, d = stack.pop()
        seen += 1
        try:
            if c.ControlTypeName == type_name:
                out.append(c)
                continue
        except Exception:
            continue
        if d < max_depth:
            stack.extend((ch, d + 1) for ch in reversed(_children(c)))
    return out


def _is_selected(tab) -> bool:
    try:
        return bool(tab.GetSelectionItemPattern().IsSelected)
    except Exception:
        return False


def _select(tab) -> bool:
    try:
        tab.GetSelectionItemPattern().Select()
        return True
    except Exception:
        return False


_TYPE_KIND = {"ButtonControl": "button", "SplitButtonControl": "split_button", "MenuItemControl": "menu",
              "CheckBoxControl": "toggle", "RadioButtonControl": "toggle", "ComboBoxControl": "combo",
              "HyperlinkControl": "link"}
# 這些容器的名稱就是功能的「群組」（例如功能區裡的一個區塊、一條工具列）
_GROUP_TYPES = {"GroupControl", "ToolBarControl", "MenuBarControl", "PaneControl"}
# 內容區（文件本文、清單、樹狀、表格）裡的東西是使用者的資料，不是軟體功能 → 不往下讀
_CONTENT_TYPES = {"DocumentControl", "ListControl", "TreeControl", "DataGridControl", "TableControl", "EditControl"}


def _metas(auto, hwnd: int, max_nodes: int = 5000, max_seconds: float = 5.0) -> List[Dict[str, Any]]:
    """讀視窗裡看得到的功能控制項：名稱、所在群組、軟體自己的說明文字、快捷鍵。"""
    root = auto.ControlFromHandle(int(hwnd))
    if root is None:
        return []
    # 標題列那一條（帳號名稱、文件檔名、最小化／關閉）不是軟體功能，而且可能是個資 → 不收
    title_bottom = None
    doc_title = ""
    try:
        import ctypes
        import win32gui
        dpi = ctypes.windll.user32.GetDpiForWindow(int(hwnd)) or 96
        top = win32gui.GetWindowRect(int(hwnd))[1]
        title_bottom = top + int(56 * dpi / 96)
        doc_title = re.split(r"\s+[-–—]\s+", win32gui.GetWindowText(int(hwnd)).strip())[0].strip("‪‬ ")
    except Exception:
        pass
    out: List[Dict[str, Any]] = []
    stack = [(root, 0, ())]
    visited = 0
    t0 = time.monotonic()
    while stack and visited < max_nodes and time.monotonic() - t0 < max_seconds:
        c, depth, groups = stack.pop()
        visited += 1
        try:
            ctype = c.ControlTypeName
            name = (c.Name or "").strip()
        except Exception:
            continue
        if ctype in _CONTENT_TYPES and depth > 0:
            continue
        try:
            if getattr(c, "IsOffscreen", False):
                continue
        except Exception:
            pass
        kind = _TYPE_KIND.get(ctype)
        in_title_bar = False
        if kind and title_bottom is not None:
            try:
                in_title_bar = c.BoundingRectangle.bottom <= title_bottom
            except Exception:
                pass
        if doc_title and len(doc_title) >= 2 and doc_title in name.replace("‪", "").replace("‬", ""):
            in_title_bar = True
        if kind and name and len(name) <= MAX_NAME and not in_title_bar:
            m = {"name": name, "kind": kind, "where": " > ".join(groups)}
            for attr in ("HelpText", "FullDescription"):
                try:
                    v = (getattr(c, attr, "") or "").strip()
                except Exception:
                    v = ""
                if v and v.lower() != name.lower():
                    m["help_text"] = v[:200]
                    break
            try:
                m["shortcut"] = (c.AcceleratorKey or "").strip()
            except Exception:
                pass
            out.append(m)
        next_groups = groups
        if ctype in _GROUP_TYPES and name and len(name) <= 40:
            next_groups = (groups + (name,))[-2:]
        if depth < 40:
            stack.extend((ch, depth + 1, next_groups) for ch in reversed(_children(c)))
    return out


def explore_sync(hwnd: int, process_name: str, max_seconds: float = 25.0,
                 should_stop: Optional[Callable[[], bool]] = None, only_new: bool = True,
                 data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """探索一個已開啟的視窗，把功能併進目錄。只切分頁、展開／收合選單，不按任何按鈕。"""
    import uiautomation as auto
    stop = should_stop or (lambda: False)
    t0 = time.monotonic()
    res: Dict[str, Any] = {"ok": True, "areas_explored": [], "added": 0, "interrupted": False}
    init = getattr(auto, "UIAutomationInitializerInThread", None)
    ctx = init() if init else None
    try:
        if ctx is not None:
            ctx.__enter__()
        root = auto.ControlFromHandle(int(hwnd))
        if root is None:
            return {"ok": False, "error": "讀不到這個視窗的介面"}
        with _lock:
            cat = load(process_name, data_dir)
        tabs = [t for t in _find_all(root, "TabItemControl") if (t.Name or "").strip()]
        original = next((t for t in tabs if _is_selected(t)), None)
        cur_area = (original.Name or "").strip() if original is not None else ""
        per_area: Dict[str, set] = {}
        metas = _metas(auto, hwnd)
        per_area[cur_area] = {m["name"] for m in metas}
        res["added"] += merge(cat, cur_area, metas)
        cat["areas"].setdefault(cur_area or "(主畫面)", {})["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        # 1) 分頁：一個一個切過去讀，最後切回原本那頁
        try:
            for tab in tabs:
                if stop() or time.monotonic() - t0 > max_seconds:
                    res["interrupted"] = True
                    break
                name = (tab.Name or "").strip()
                if not name or name == cur_area or (only_new and name in cat["areas"]):
                    continue
                if not _select(tab):
                    continue
                time.sleep(0.45)
                metas = _metas(auto, hwnd)
                per_area[name] = {m["name"] for m in metas}
                res["added"] += merge(cat, name, metas)
                cat["areas"][name] = {"kind": "tab", "at": time.strftime("%Y-%m-%d %H:%M:%S")}
                res["areas_explored"].append(name)
        finally:
            if original is not None and not _is_selected(original):
                _select(original)
        mark_common(cat, per_area)
        # 2) 選單列：展開讀子項目再收起
        for bar in _find_all(root, "MenuBarControl", max_depth=6, limit=3):
            for mi in _children(bar):
                if stop() or time.monotonic() - t0 > max_seconds:
                    res["interrupted"] = True
                    break
                name = (getattr(mi, "Name", "") or "").strip()
                if not name or (only_new and name in cat["areas"]):
                    continue
                try:
                    ec = mi.GetExpandCollapsePattern()
                    ec.Expand()
                except Exception:
                    continue
                time.sleep(0.35)
                items = _menu_items(auto, mi)
                try:
                    ec.Collapse()
                except Exception:
                    pass
                res["added"] += merge(cat, name, [{"name": n, "kind": "menu", "shortcut": s} for n, s in items])
                cat["areas"][name] = {"kind": "menu", "at": time.strftime("%Y-%m-%d %H:%M:%S")}
                res["areas_explored"].append(name)
        cat["explored_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with _lock:
            save(cat, data_dir)
        res["features"] = len(cat["features"])
        return res
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}
    finally:
        if ctx is not None:
            try:
                ctx.__exit__(None, None, None)
            except Exception:
                pass


def _menu_items(auto, mi) -> List[Tuple[str, str]]:
    """展開後的子選單：有的程式掛在選單項目底下，有的是另外一個彈出視窗（同一個程式的 MenuControl）。"""
    found: List[Tuple[str, str]] = []
    sources = _children(mi)
    try:
        pid = mi.ProcessId
        sources += [w for w in _children(auto.GetRootControl())
                    if w.ControlTypeName == "MenuControl" and w.ProcessId == pid]
    except Exception:
        pass
    for src in sources:
        cands = [src] if src.ControlTypeName == "MenuItemControl" else _children(src)
        for c in cands:
            try:
                if c.ControlTypeName == "MenuItemControl" and (c.Name or "").strip():
                    found.append(((c.Name or "").strip(), (c.AcceleratorKey or "").strip()))
            except Exception:
                continue
    return list(dict.fromkeys(found))


def needs_exploring(cat: Dict[str, Any]) -> bool:
    return not cat.get("explored_at")


# ---------------------------------------------------------------- 讓 AI 自己寫出每個功能的用途
def idle_seconds() -> float:
    """離上次鍵盤／滑鼠操作幾秒。"""
    try:
        import win32api
        return max(0.0, (win32api.GetTickCount() - win32api.GetLastInputInfo()) / 1000.0)
    except Exception:
        return 0.0


async def wait_until_idle(min_idle: float = 90.0, poll: float = 15.0) -> None:
    """等使用者離開電腦（一段時間沒操作）才繼續，免得背景學習跟使用者的對話搶同一個模型。"""
    while idle_seconds() < min_idle:
        await asyncio.sleep(poll)


_enriching: set = set()


async def enrich_async(process_name: str, app_name: str, call_llm: Callable[..., Any], batch: int = 10,
                       max_batches: int = 200, data_dir: Optional[Path] = None,
                       before_batch: Optional[Callable[[], Any]] = None) -> int:
    """按鈕名稱通常很短，使用者的說法卻五花八門——請模型依「名稱＋位置＋軟體說明」
    寫一句用途和常見說法，存進目錄，之後查詢就對得上。回傳補了幾個。
    before_batch：每一批前先等（例如等使用者離開電腦），同一個軟體同時只跑一份。"""
    key = _safe(process_name)
    if key in _enriching:
        return 0
    _enriching.add(key)
    try:
        return await _enrich(process_name, app_name, call_llm, batch, max_batches, data_dir, before_batch)
    finally:
        _enriching.discard(key)


async def _enrich(process_name, app_name, call_llm, batch, max_batches, data_dir, before_batch) -> int:
    with _lock:
        cat = load(process_name, data_dir)
    # 用功能的識別碼記待辦，不用清單位置：每批之間會重新讀檔，清單可能被別的探索截掉或重排
    todo = [feature_id(f) for f in cat["features"] if needs_enrich(f)]
    done = 0
    fails = 0
    for start in range(0, min(len(todo), batch * max_batches), batch):
        if before_batch is not None:
            await before_batch()
        by_id_now = {feature_id(f): f for f in cat["features"]}
        chunk = [fid for fid in todo[start:start + batch] if fid in by_id_now]
        if not chunk:
            continue
        items = [{"id": n, "feature": fid,
                  **({"help": by_id_now[fid]["help"]} if by_id_now[fid].get("help") else {})}
                 for n, fid in enumerate(chunk)]
        prompt = (f"下面是從軟體「{app_name}」介面上讀到的功能（位置 › 名稱，以及軟體自己的說明）。\n"
                  "請依你對這個軟體的了解，替每一個寫：desc＝一句繁體中文說它能做什麼；"
                  "say＝使用者想用它時至少 3 種常見說法，要包含它能做出的具體種類或結果的名稱"
                  "（例如某個「匯出」功能 → say: [\"存成 PDF\", \"轉成圖片\", \"另存別的格式\"]）。"
                  "when＝1～2 個「使用者沒直接說出這個功能，但用了它結果會更好」的情況"
                  "（例如同一個「匯出」功能 → when: [\"要把檔案給沒裝這個軟體的人看\"]）；這種情況不明顯就給空陣列。"
                  "不確定的就寫你最合理的推測，不要留空。\n"
                  '只回傳 JSON 陣列：[{"id": 0, "desc": "…", "say": ["…", "…", "…"], "when": ["…"]}]\n'
                  + json.dumps(items, ensure_ascii=False))
        try:
            resp = await call_llm([{"role": "user", "content": prompt}], temperature=0.1)
            raw = resp.get("content", "") if isinstance(resp, dict) else str(resp or "")
            m = re.search(r"\[[\s\S]*\]", raw)
            parsed = json.loads(m.group(0)) if m else []
        except Exception:
            parsed = []
        got = {}
        for it in parsed if isinstance(parsed, list) else []:
            if isinstance(it, dict) and isinstance(it.get("id"), int) and 0 <= it["id"] < len(chunk):
                d = str(it.get("desc") or "").strip()
                say = it.get("say") if isinstance(it.get("say"), list) else []
                say = [str(x).strip() for x in say if str(x).strip()][:8]
                when = it.get("when") if isinstance(it.get("when"), list) else []
                when = [str(x).strip()[:80] for x in when if str(x).strip()][:3]
                if d or say:
                    got[chunk[it["id"]]] = (d[:160], say, when)
        if not got:
            fails += 1
            if fails >= 2:   # 連續兩批沒結果（模型不回或格式不對）→ 下次再試
                break
            continue
        fails = 0
        with _lock:
            cat = load(process_name, data_dir)
            by_id = {feature_id(f): f for f in cat["features"]}
            for fid, (d, say, when) in got.items():
                f = by_id.get(fid)
                if f is not None:
                    f["desc"] = d or "（用途不明）"
                    if say:
                        f["say"] = say
                    f["when"] = when
                    done += 1
            save(cat, data_dir)
    return done


# ---------------------------------------------------------------- 依需求查
def _grams(s: str) -> set:
    s = re.sub(r"\s+", " ", (s or "").lower())
    words = set(re.findall(r"[a-z0-9]{2,}", s))
    han = re.sub(r"[^㐀-鿿]", "", s)
    return words | {han[i:i + 2] for i in range(len(han) - 1)}


def needs_enrich(f: Dict[str, Any]) -> bool:
    """還沒請模型寫用途說明，或還沒寫「什麼情況適合用」。"""
    return not f.get("desc") or "when" not in f


def _text(f: Dict[str, Any]) -> str:
    return " ".join([f.get("name", ""), f.get("help", ""), f.get("desc", ""), " ".join(f.get("say") or []),
                     " ".join(f.get("when") or []), " ".join(f.get("path") or [])])


def _phrase_hit(q: set, phrase: str) -> float:
    """這個說法有多少比例出現在使用者的話裡（「畫折線圖」→ 使用者說「加上折線圖」= 2/3）。"""
    g = _grams(phrase)
    if not g:
        return 0.0
    hit = len(q & g)
    frac = hit / len(g)
    # 只碰巧共用一個詞（「上一個」vs「做一個趨勢圖」的「一個」）不算數；整個說法都出現才算
    return frac if (hit >= 2 or frac >= 1.0) else frac * 0.3


def _lexical(need: str, f: Dict[str, Any]) -> float:
    q = _grams(need)
    if not q:
        return 0.0
    name_hit = _phrase_hit(q, f.get("name", ""))
    say_hit = max([_phrase_hit(q, s) for s in (f.get("say") or [])] or [0.0])
    all_g = _grams(_text(f))
    cover = len(q & all_g) / max(1, len(q))          # 使用者的話有多少被這個功能的文字涵蓋
    return max(name_hit, 0.9 * say_hit, 0.5 * cover)


_emb_cache: Dict[str, Any] = {}


def _matrix(texts: List[str], key: str):
    """一批文字的向量（正規化、快取）；沒有本機向量模型回傳 None。"""
    import numpy as np
    from core import tool_router
    sig = (key, len(texts), hash(tuple(texts)))
    mat = _emb_cache.get(sig)
    if mat is None:
        mat = tool_router.embed(texts, timeout=30.0)
        if mat is None:
            return None
        mat = mat / (np.linalg.norm(mat, axis=1, keepdims=True) + 1e-9)
        if len(_emb_cache) >= 8:
            _emb_cache.clear()
        _emb_cache[sig] = mat
    return mat


def _qvec(need: str):
    import numpy as np
    from core import tool_router
    q = tool_router.embed([need[:500]], timeout=6.0)
    if q is None:
        return None
    return q[0] / (np.linalg.norm(q[0]) + 1e-9)


def _semantic(need: str, feats: List[Dict[str, Any]], key: str, q=None) -> Optional[List[float]]:
    """有本機向量模型就用語意比對（「折線圖」能對到說明寫著「插入圖表…」的按鈕）；沒有回傳 None。"""
    try:
        mat = _matrix([_text(f)[:300] for f in feats], key)
        q = _qvec(need) if q is None else q
        if mat is None or q is None:
            return None
        return [float(x) for x in mat @ q]
    except Exception:
        return None


# ---------------------------------------------------------------- 從經驗學「什麼話該用哪個功能」
# 不寫規則、不做語意分類：只記事實——使用者說了哪句話、最後成功用了哪個功能。
# 下次有類似的話（字面或向量相近），就把這段經驗跟功能一起附給模型，由模型自己判斷這次要不要用。
CASE_WINDOW = 1800          # 同一個軟體，上一句話之後多久內又用了某功能，算「後來才補要的」
_recent: Dict[str, List[Dict[str, Any]]] = {}
_KIND_WEIGHT = {"asked": 1.0, "later": 0.85}


def note_request(process_name: str, text: str, now: Optional[float] = None) -> None:
    """記下這一輪跟這個軟體有關的話（只放記憶體，給 learn_case 判斷「先前那句」用）。"""
    text = (text or "").strip()
    if not text:
        return
    lst = _recent.setdefault(_safe(process_name), [])
    lst.append({"t": now or time.time(), "text": text[:300]})
    del lst[:-6]


def learn_case(process_name: str, fid: str, request: str, ok: bool = True,
               data_dir: Optional[Path] = None, now: Optional[float] = None) -> int:
    """這句話最後成功用了這個功能 → 記成它的一個「使用情境」。
    同一個軟體的上一句話（不久前）沒用到它、這一句才用 → 上一句也記下來，標成「使用者後來才補要的」：
    例如先說「做財務報表」、接著才說「要有趨勢圖」，下次再有人要做報表，模型就看得到這段經驗。"""
    request = (request or "").strip()[:300]
    if not ok or not request or not fid:
        return 0
    from core import app_experience
    now = now or time.time()
    adds = [(request, "asked")]
    prev = [r for r in _recent.get(_safe(process_name)) or []
            if 0 <= now - r["t"] <= CASE_WINDOW
            and r["text"] != request and app_experience.similarity(r["text"], request) < 0.9]
    if prev:
        adds.append((prev[-1]["text"], "later"))
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    with _lock:
        cat = load(process_name, data_dir)
        cases = cat["cases"].setdefault(fid, [])
        for text, kind in adds:
            ex = next((c for c in cases if c.get("text") == text), None)
            if ex is not None:
                ex["n"] = int(ex.get("n", 1)) + 1
                if kind == "asked":
                    ex["kind"] = "asked"
                ex["last"] = stamp
                continue
            cases.append({"text": text, "kind": kind, "n": 1, "last": stamp})
            n += 1
        del cases[:-30]
        save(cat, data_dir)
    return n


def judge_cases(request: str, liked: bool, data_dir: Optional[Path] = None, threshold: float = 0.85) -> int:
    """使用者對某一輪按 👍／👎：跟那句話一樣的使用情境 → 👍 標成確認過；👎 刪掉（那次用錯功能了）。"""
    from core import app_experience
    request = (request or "").strip()
    d = data_dir or _rp.writable_data_dir("app_features")
    if not request or not d.exists():
        return 0
    changed = 0
    with _lock:
        for p in d.glob("*.json"):
            try:
                cat = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            cases_all = cat.get("cases") or {}
            touched = False
            for fid in list(cases_all):
                keep = []
                for c in cases_all[fid]:
                    if app_experience.similarity(c.get("text", ""), request) >= threshold:
                        touched = True
                        changed += 1
                        if liked:
                            c["confirmed"] = True
                            keep.append(c)
                    else:
                        keep.append(c)
                if keep:
                    cases_all[fid] = keep
                else:
                    cases_all.pop(fid)
            if touched:
                cat["cases"] = cases_all
                save(cat, data_dir)
    return changed


def _case_scores(need: str, cat: Dict[str, Any], key: str, q=None) -> Dict[str, Tuple[float, Dict[str, Any]]]:
    """每個有使用經驗的功能：這句話跟它以前的使用情境有多像（取最像的那一筆）。"""
    from core import app_experience
    flat = [(fid, c) for fid, cs in (cat.get("cases") or {}).items() for c in cs if c.get("text")]
    if not flat:
        return {}
    sims = [app_experience.similarity(need, c["text"]) for _, c in flat]
    if q is not None:
        try:
            mat = _matrix([c["text"] for _, c in flat], key + "#cases")
            if mat is not None:
                cos = [float(x) for x in mat @ q]
                sims = [max(a, (b - 0.45) / 0.45) for a, b in zip(sims, cos)]
        except Exception:
            pass
    best: Dict[str, Tuple[float, Dict[str, Any]]] = {}
    for (fid, c), sim in zip(flat, sims):
        w = _KIND_WEIGHT.get(c.get("kind"), 0.8) * (1.1 if c.get("confirmed") else 1.0)
        sc = min(1.0, max(0.0, sim)) * w
        if sc > best.get(fid, (0.0, {}))[0]:
            best[fid] = (sc, c)
    return best


def search(process_name: str, need: str, top: int = 6, data_dir: Optional[Path] = None,
           semantic: bool = True) -> List[Dict[str, Any]]:
    cat = load(process_name, data_dir)
    feats = cat["features"]
    if not feats or not (need or "").strip():
        return []
    key = _safe(process_name)
    q = None
    if semantic:
        try:
            q = _qvec(need)
        except Exception:
            q = None
    lex = [_lexical(need, f) for f in feats]
    sem = _semantic(need, feats, key, q) if q is not None else None
    cases = _case_scores(need, cat, key, q)
    uses = cat.get("uses") or {}
    scored = []
    for i, f in enumerate(feats):
        s = lex[i] if sem is None else max(lex[i], (sem[i] - 0.35) / 0.65)
        fid = feature_id(f)
        cs, case = cases.get(fid, (0.0, None))
        s = max(s, cs)
        u = uses.get(fid) or {}
        s += 0.1 * min(3, u.get("ok", 0)) - 0.1 * min(3, u.get("fail", 0))
        scored.append((s, i, case if cs >= 0.3 else None))
    scored.sort(key=lambda x: (-x[0], x[1]))
    out = []
    for s, i, case in scored[:top]:
        if s < (0.25 if sem is None else 0.1):
            break
        f = dict(feats[i], id=feature_id(feats[i]), score=round(s, 3))
        if case:
            f["case"] = {"text": case["text"], "kind": case.get("kind"), "n": case.get("n", 1)}
        out.append(f)
    return out


def record_use(process_name: str, fid: str, ok: bool, data_dir: Optional[Path] = None) -> None:
    with _lock:
        cat = load(process_name, data_dir)
        u = cat["uses"].setdefault(fid, {"ok": 0, "fail": 0})
        u["ok" if ok else "fail"] += 1
        u["last"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save(cat, data_dir)


def render_hint(app_name: str, hits: List[Dict[str, Any]], explored: bool) -> str:
    if hits:
        lines = []
        for h in hits:
            about = h.get("help") or h.get("desc") or ""
            extra = f"（{about[:80]}）" if about else ""
            sc = f"［{h['shortcut']}］" if h.get("shortcut") else ""
            if h.get("when"):
                extra += f"［適合用在：{'；'.join(h['when'][:2])}］"
            c = h.get("case")
            if c:
                times = f"{c['n']} 次" if c.get("n", 1) > 1 else ""
                if c.get("kind") == "later":
                    extra += f"［經驗：以前使用者說「{c['text'][:60]}」之後，又另外要求了這個功能{('（' + times + '）') if times else ''}］"
                else:
                    extra += f"［經驗：以前使用者說「{c['text'][:60]}」時，成功用了這個功能{('（' + times + '）') if times else ''}］"
            lines.append(f"- {h['id']}{sc}{extra}")
        return (f"[從「{app_name}」自己的介面學到、可能跟這個要求有關的功能（還沒驗證過的要邊做邊確認畫面）：\n"
                + "\n".join(lines)
                + f"\n要用軟體內建的功能時，用 use_app_feature(app=\"{app_name}\", feature=上面的路徑) 打開它，"
                  "再用 inspect_accessibility_tree／ui_invoke 完成接下來出現的對話框。不要用文字或符號假裝做出這個功能。]\n")
    if explored:
        return (f"[「{app_name}」的介面裡沒找到跟這個要求明顯相關的功能。如果需要軟體的某個功能，"
                f"先用 find_app_feature 換個說法再找，或用 research_app_howto 查官方做法。]\n")
    return ""


# ---------------------------------------------------------------- 打開功能
def open_feature_sync(hwnd: int, process_name: str, fid: str, data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """切到功能所在的分頁／展開它所在的選單，再按下它（只按這一個）。"""
    import uiautomation as auto
    cat = load(process_name, data_dir)
    f = next((x for x in cat["features"] if feature_id(x) == fid), None)
    if f is None:
        cands = [x for x in cat["features"] if x.get("name") == fid.split("›")[-1].strip()]
        f = cands[0] if cands else None
    if f is None:
        return {"ok": False, "error": f"功能目錄裡沒有「{fid}」，請先用 find_app_feature 找到正確的路徑。"}
    init = getattr(auto, "UIAutomationInitializerInThread", None)
    ctx = init() if init else None
    try:
        if ctx is not None:
            ctx.__enter__()
        root = auto.ControlFromHandle(int(hwnd))
        area = (f.get("path") or [""])[0]
        area_kind = (cat["areas"].get(area) or {}).get("kind")
        menu_parent = None
        if area and area_kind == "tab":
            tab = next((t for t in _find_all(root, "TabItemControl") if (t.Name or "").strip() == area), None)
            if tab is not None and not _is_selected(tab):
                _select(tab)
                time.sleep(0.45)
        elif area and area_kind == "menu":
            for bar in _find_all(root, "MenuBarControl", max_depth=6, limit=3):
                menu_parent = next((m for m in _children(bar) if (m.Name or "").strip() == area), None)
                if menu_parent is not None:
                    try:
                        menu_parent.GetExpandCollapsePattern().Expand()
                        time.sleep(0.35)
                    except Exception:
                        pass
                    break
        target = None
        scopes = [root]
        if menu_parent is not None:
            try:
                pid = menu_parent.ProcessId
                scopes = [menu_parent] + [w for w in _children(auto.GetRootControl())
                                          if w.ControlTypeName == "MenuControl" and w.ProcessId == pid] + scopes
            except Exception:
                pass
        for sc in scopes:
            stack = [(sc, 0)]
            while stack and target is None:
                c, d = stack.pop()
                try:
                    if (c.Name or "").strip() == f["name"] and c.ControlTypeName in (
                            "ButtonControl", "SplitButtonControl", "MenuItemControl", "CheckBoxControl",
                            "ComboBoxControl", "HyperlinkControl", "RadioButtonControl"):
                        if not getattr(c, "IsOffscreen", False):
                            target = c
                            break
                except Exception:
                    continue
                if d < 16:
                    stack.extend((ch, d + 1) for ch in reversed(_children(c)))
            if target is not None:
                break
        if target is None:
            return {"ok": False, "error": f"畫面上找不到「{f['name']}」（介面可能改了，或被收在別的地方）。"}
        how = ""
        for meth, label in (("GetInvokePattern", "invoke"), ("GetExpandCollapsePattern", "expand"),
                            ("GetTogglePattern", "toggle")):
            try:
                pat = getattr(target, meth)()
                if pat is None:
                    continue
                if label == "invoke":
                    pat.Invoke()
                elif label == "expand":
                    pat.Expand()
                else:
                    pat.Toggle()
                how = label
                break
            except Exception:
                continue
        if not how:
            target.Click(simulateMove=False)
            how = "click"
        return {"ok": True, "feature": feature_id(f), "how": how}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}
    finally:
        if ctx is not None:
            try:
                ctx.__exit__(None, None, None)
            except Exception:
                pass
