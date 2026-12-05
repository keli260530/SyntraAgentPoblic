# -*- coding: utf-8 -*-
"""
Syntra 自己的功能目錄（讓對話能直接或間接用到介面上的每一個功能）— 不寫死任何功能清單。

1. 探索：直接讀 Qt 介面（主視窗所有分頁、目前開著的對話框、選單列），
   每個按鈕／勾選框／下拉選單／文字欄位／分頁都是一個功能，位置＝分頁 › 群組 › 名稱，
   說明＝元件自己的提示文字。之後新增的功能下次探索就自動出現。
2. 寫「怎麼做」：每個功能依位置與種類自動產生操作步驟，背景再請 AI 寫用途與常見說法
   （沿用 app_features 的通用目錄格式、語意搜尋、成功經驗紀錄）。
3. 依需求查：拆任務前把相關功能與「怎麼做」放進規劃參考資料；執行時用 find_syntra_feature 查、
   use_syntra_feature 操作（按、切換、選、填）。
4. 安全：會動到資安、權限、帳密、刪除資料的功能，每次都要使用者在批准視窗確認；密碼欄位的值絕不讀出。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import app_features

PROCESS_KEY = "syntra_self"
APP_NAME = "Syntra"
MAX_NAME = 60
EXPLORE_MIN_INTERVAL = 20.0

# 安全邊界（不是功能清單）：位置或名稱帶這些字的功能，改動前一律請使用者確認
SENSITIVE_WORDS = (
    "資安", "安全", "權限", "允許", "授權", "密碼", "pin", "帳密", "憑證", "金鑰", "api key", "token",
    "緊急停止", "kill switch", "防護", "防竄改", "監控", "應用程式", "付款", "交易", "dlc",
)
DESTRUCTIVE_WORDS = ("刪除", "清除", "清空", "移除", "重設", "還原", "解除", "delete", "remove", "reset", "clear")

TOOL_SPECS: List[Dict[str, Any]] = [
    {
        "name": "find_syntra_feature",
        "description": (
            "查 Syntra（你自己這個程式）介面上的功能與怎麼操作：設定、排程、代理、模型、資安、DLC、歷史紀錄…任何按鈕／開關／選項。"
            "使用者要你調整自己的設定或使用某個介面功能時先查。need＝想做的事；"
            "area＝只看某個分頁或對話框（會列出那裡所有功能與目前的值）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "need": {"type": "string", "description": "想做的事（例如『把字放大』『關掉自動更新』）"},
                "area": {"type": "string", "description": "選填：分頁或對話框名稱，列出那裡全部功能與目前值"},
            },
        },
    },
    {
        "name": "use_syntra_feature",
        "description": (
            "操作 Syntra 自己介面上的功能（用 find_syntra_feature 查到的路徑）：按鈕＝按下；開關＝value 填 true/false；"
            "下拉選單＝value 填選項文字；文字／數字欄位＝value 填內容；分頁＝切過去。"
            "打開對話框後會回傳對話框裡的功能，接著再用本工具操作。purpose 寫為什麼要這樣做（給使用者看）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "feature": {"type": "string", "description": "功能路徑（find_syntra_feature 回傳的 id）"},
                "value": {"description": "開關 true/false、選項文字、欄位內容；按鈕與分頁不用填"},
                "purpose": {"type": "string", "description": "為什麼要做（對應使用者的哪個要求）"},
            },
            "required": ["feature", "purpose"],
        },
    },
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"find_syntra_feature"}

_state: Dict[str, Any] = {"main": None, "bridge": None, "brain": None, "loop": None, "explored_at": 0.0,
                          "enrich_started": False}
_bg: set = set()


# ---------------------------------------------------------------- 接上介面
def available() -> bool:
    return _state["main"] is not None and _state["bridge"] is not None


def attach(main_window, brain=None, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
    """在 UI 執行緒呼叫：之後 AI 執行緒可以安全地讀／操作介面。"""
    from PyQt5.QtCore import QObject, pyqtSignal, Qt, QTimer

    class _Bridge(QObject):
        run = pyqtSignal(object)

        def __init__(self):
            super().__init__()
            self.run.connect(self._exec, Qt.QueuedConnection)

        def _exec(self, job):
            fn, fut = job
            if fut.set_running_or_notify_cancel():
                try:
                    fut.set_result(fn())
                except BaseException as e:  # noqa: BLE001
                    fut.set_exception(e)

    _state["main"] = main_window
    _state["bridge"] = _Bridge()
    _state["brain"] = brain
    _state["loop"] = loop
    QTimer.singleShot(4000, lambda: _safe_explore_and_enrich())


def _on_ui(fn: Callable[[], Any]) -> "concurrent.futures.Future":
    fut: concurrent.futures.Future = concurrent.futures.Future()
    if threading.current_thread() is threading.main_thread():
        try:
            fut.set_result(fn())
        except BaseException as e:  # noqa: BLE001
            fut.set_exception(e)
        return fut
    _state["bridge"].run.emit((fn, fut))
    return fut


async def _ui(fn: Callable[[], Any], timeout: float = 15.0) -> Any:
    return await asyncio.wait_for(asyncio.wrap_future(_on_ui(fn)), timeout)


# ---------------------------------------------------------------- 讀介面（UI 執行緒）
def _clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", str(s or ""))
    s = s.replace("&", "").strip()
    return re.sub(r"\s+", " ", s)


def _meaningful(s: str) -> bool:
    return bool(re.search(r"[\w一-鿿]", s or ""))


def _first_line(s: str) -> str:
    return _clean((s or "").split("\n")[0])[:MAX_NAME]


def _form_label(w) -> str:
    from PyQt5.QtWidgets import QFormLayout, QLabel
    p = w.parentWidget()
    lay = p.layout() if p is not None else None
    if isinstance(lay, QFormLayout):
        lab = lay.labelForField(w)
        if isinstance(lab, QLabel):
            return _clean(lab.text()).rstrip("：:")
    if p is not None:
        for lab in p.findChildren(QLabel):
            if lab.buddy() is w:
                return _clean(lab.text()).rstrip("：:")
    return ""


def _name_of(w, kind: str) -> str:
    text = ""
    if kind in ("button", "toggle") and hasattr(w, "text"):
        text = _clean(w.text())
    if kind in ("combo", "text", "number"):
        text = _form_label(w)
    if not _meaningful(text):
        text = _first_line(w.toolTip()) or _first_line(w.accessibleName()) or text
    if not _meaningful(text) and kind == "text":
        text = _first_line(w.placeholderText()) if hasattr(w, "placeholderText") else ""
    return text[:MAX_NAME] if _meaningful(text) else ""


def _kind_of(w) -> Optional[str]:
    from PyQt5.QtWidgets import (QAbstractButton, QCheckBox, QRadioButton, QComboBox, QLineEdit,
                                 QAbstractSpinBox, QTextEdit, QPlainTextEdit)
    if isinstance(w, (QCheckBox, QRadioButton)):
        return "toggle"
    if isinstance(w, QAbstractButton):
        return "toggle" if w.isCheckable() else "button"
    if isinstance(w, QComboBox):
        return "combo"
    if isinstance(w, QAbstractSpinBox):
        return "number"
    if isinstance(w, QLineEdit):
        return "text"
    if isinstance(w, (QTextEdit, QPlainTextEdit)) and not w.isReadOnly():
        return "text"
    return None


def _excluded_roots(win) -> List[Any]:
    """對話輸入框本身不能拿來操作（避免 AI 送訊息給自己／停止自己）。"""
    roots = []
    for attr in ("chat_input_card", "input_text"):
        w = getattr(win, attr, None)
        if w is not None:
            roots.append(w)
    return roots


def _path_of(w, top) -> Tuple[List[str], bool]:
    """分頁名稱、群組標題、列表項目內容 → 路徑；回傳 (路徑, 是否為動態列表項目)。"""
    from PyQt5.QtWidgets import QTabWidget, QGroupBox, QAbstractItemView, QLabel, QStackedWidget
    parts: List[str] = []
    dynamic = False
    child, p = w, w.parentWidget()
    while p is not None and child is not top:
        if isinstance(p, QStackedWidget) and isinstance(p.parentWidget(), QTabWidget):
            tw = p.parentWidget()
            idx = tw.indexOf(child)
            if idx >= 0:
                parts.append(_clean(tw.tabText(idx)) or f"分頁{idx + 1}")
        elif isinstance(p, QGroupBox) and _clean(p.title()):
            parts.append(_clean(p.title()))
        elif isinstance(p, QAbstractItemView) or (p.parentWidget() is not None
                                                  and isinstance(p.parentWidget(), QAbstractItemView)):
            if not dynamic:
                labs = [_clean(l.text()) for l in child.findChildren(QLabel) if _meaningful(_clean(l.text()))]
                parts.append(f"項目「{labs[0][:24]}」" if labs else "列表項目")
                dynamic = True
        child, p = p, p.parentWidget()
    parts.reverse()
    return parts, dynamic


def _reachable(w, top) -> bool:
    """被明確隱藏的元件不算；沒選到的分頁頁面算（切過去就看得到）。"""
    from PyQt5.QtWidgets import QStackedWidget
    p = w
    while p is not None and p is not top:
        parent = p.parentWidget()
        if p.isHidden() and not isinstance(parent, QStackedWidget):
            return False
        p = parent
    return True


def _value_of(w, kind: str) -> Any:
    from PyQt5.QtWidgets import QLineEdit, QComboBox, QAbstractSpinBox
    try:
        if kind == "toggle":
            return bool(w.isChecked()) if w.isCheckable() else None
        if kind == "combo" and isinstance(w, QComboBox):
            return {"current": w.currentText(), "options": [w.itemText(i) for i in range(min(w.count(), 20))]}
        if kind == "number" and isinstance(w, QAbstractSpinBox):
            v = w.value() if hasattr(w, "value") else w.text()
            rng = [w.minimum(), w.maximum()] if hasattr(w, "minimum") else None
            return {"current": v, "range": rng}
        if kind == "text":
            if isinstance(w, QLineEdit):
                if w.echoMode() != QLineEdit.Normal:
                    return "（已隱藏）" if w.text() else ""
                return w.text()[:120]
            return w.toPlainText()[:120]
    except Exception:
        return None
    return None


def _top_windows() -> List[Tuple[str, Any]]:
    from PyQt5.QtWidgets import QApplication, QMenu
    main = _state["main"]
    out: List[Tuple[str, Any]] = [("主視窗", main)] if main is not None else []
    app = QApplication.instance()
    for tw in (app.topLevelWidgets() if app else []):
        if tw is main or not tw.isVisible() or isinstance(tw, QMenu) or not tw.isWindow():
            continue
        title = _clean(tw.windowTitle())
        if title:
            out.append((title, tw))
    return out


def snapshot_sync() -> List[Dict[str, Any]]:
    """（UI 執行緒）讀出目前所有可操作的功能；每筆附 _w 指回元件。"""
    from PyQt5.QtWidgets import QWidget, QTabWidget, QMenuBar, QMenu
    feats: List[Dict[str, Any]] = []
    for area, top in _top_windows():
        excluded = _excluded_roots(top) if top is _state["main"] else []

        def _is_excluded(w):
            return any(w is r or r.isAncestorOf(w) for r in excluded)

        for tw in top.findChildren(QTabWidget):
            if tw.window() is not top or not _reachable(tw, top) or _is_excluded(tw):
                continue
            path, dynamic = _path_of(tw, top)
            for i in range(tw.count()):
                name = _clean(tw.tabText(i))
                if _meaningful(name):
                    feats.append({"name": name[:MAX_NAME], "path": [area] + path, "kind": "tab",
                                  "help": _first_line(tw.tabToolTip(i)), "_w": (tw, i), "dynamic": dynamic})
        for w in top.findChildren(QWidget):
            kind = _kind_of(w)
            if kind is None or w.window() is not top or not _reachable(w, top) or _is_excluded(w):
                continue
            name = _name_of(w, kind)
            if not name:
                continue
            path, dynamic = _path_of(w, top)
            help_text = _clean(w.toolTip()) if _clean(w.toolTip()) != name else ""
            feats.append({"name": name, "path": [area] + path, "kind": kind, "help": help_text[:200],
                          "enabled": w.isEnabled(), "value": _value_of(w, kind), "_w": w, "dynamic": dynamic})
        for bar in top.findChildren(QMenuBar):
            for act in bar.actions():
                menu = act.menu()
                if menu is None:
                    continue
                title = _clean(act.text())
                for sub in menu.actions():
                    nm = _clean(sub.text())
                    if sub.isSeparator() or not _meaningful(nm) or sub.menu() is not None:
                        continue
                    feats.append({"name": nm[:MAX_NAME], "path": [area, title], "kind": "action",
                                  "help": _first_line(sub.toolTip()) if sub.toolTip() != sub.text() else "",
                                  "enabled": sub.isEnabled(), "_w": sub, "dynamic": False})
    # 同一路徑同名（例如列表裡每列都有的按鈕）→ 加序號區分
    seen: Dict[str, int] = {}
    for f in feats:
        fid = app_features.feature_id(f)
        n = seen.get(fid, 0)
        seen[fid] = n + 1
        if n:
            f["name"] = f"{f['name']} #{n + 1}"
            f["dynamic"] = True
    return feats


# ---------------------------------------------------------------- 怎麼做、風險
def how_to(f: Dict[str, Any]) -> str:
    path = [p for p in f.get("path") or [] if p]
    where = " › ".join(path)
    act = {
        "button": f"按「{f['name']}」",
        "action": f"從選單點「{f['name']}」",
        "toggle": f"把「{f['name']}」開關切到需要的狀態（value=true/false）",
        "combo": f"在「{f['name']}」下拉選單選擇選項（value=選項文字）",
        "number": f"在「{f['name']}」填數字（value=數字）",
        "text": f"在「{f['name']}」欄位填入內容（value=文字）",
        "tab": f"切到「{f['name']}」分頁",
    }.get(f.get("kind"), f"使用「{f['name']}」")
    return f"到「{where}」{act}" if where else act


SEARCH_WORDS = ("搜尋", "篩選", "search", "filter")


def is_sensitive(f: Dict[str, Any]) -> bool:
    if f.get("kind") == "text" and any(w in (f.get("name", "") + f.get("help", "")).lower() for w in SEARCH_WORDS):
        return False  # 搜尋／篩選框只影響畫面顯示
    text = " ".join([*(f.get("path") or []), f.get("name", ""), f.get("help", "")]).lower()
    if any(w in text for w in SENSITIVE_WORDS):
        return f.get("kind") != "tab"
    return any(w in text for w in DESTRUCTIVE_WORDS) and f.get("kind") in ("button", "action")


def _public(f: Dict[str, Any], with_value: bool = True) -> Dict[str, Any]:
    out = {"id": app_features.feature_id(f), "kind": f.get("kind"), "how": how_to(f)}
    for k in ("help", "desc"):
        if f.get(k):
            out[k] = f[k]
    if with_value and f.get("value") not in (None, ""):
        out["value"] = f["value"]
    if f.get("enabled") is False:
        out["disabled"] = True
    if is_sensitive(f):
        out["needs_user_confirm"] = True
    return out


# ---------------------------------------------------------------- 存目錄
def _persist(feats: List[Dict[str, Any]]) -> int:
    """把（非動態列表項目的）功能存進通用功能目錄，回傳新增幾個。"""
    with app_features._lock:
        cat = app_features.load(PROCESS_KEY)
        have = {app_features.feature_id(f): f for f in cat["features"]}
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        added = 0
        for f in feats:
            if f.get("dynamic"):
                continue
            fid = app_features.feature_id(f)
            old = have.get(fid)
            if old:
                old["seen"] = now
                old["how"] = how_to(f)
                if f.get("help") and not old.get("help"):
                    old["help"] = f["help"]
                continue
            rec = {"name": f["name"], "path": f["path"], "kind": f["kind"], "how": how_to(f), "seen": now}
            if f.get("help"):
                rec["help"] = f["help"]
            cat["features"].append(rec)
            have[fid] = rec
            added += 1
        cat["process"] = PROCESS_KEY
        cat["explored_at"] = now
        app_features.save(cat)
    return added


def _safe_explore_and_enrich() -> None:
    try:
        feats = snapshot_sync()
        _persist(feats)
        _state["explored_at"] = time.time()
        _start_enrich()
    except Exception:
        pass


def _start_enrich() -> None:
    """背景請 AI 替每個功能寫用途與常見說法（使用者離開電腦時才做，不擋對話）。"""
    main = _state.get("main")
    brain = _state.get("brain") or getattr(main, "agent_brain", None)
    loop = _state.get("loop") or getattr(getattr(main, "async_worker", None), "loop", None)
    llm = getattr(brain, "call_llm", None) if brain is not None else None
    if _state["enrich_started"] or loop is None or not callable(llm):
        return
    _state["enrich_started"] = True

    def _go():
        t = asyncio.ensure_future(app_features.enrich_async(
            PROCESS_KEY, APP_NAME, llm, before_batch=app_features.wait_until_idle))
        _bg.add(t)
        t.add_done_callback(_bg.discard)
    try:
        loop.call_soon_threadsafe(_go)
    except Exception:
        _state["enrich_started"] = False


async def _fresh_snapshot() -> List[Dict[str, Any]]:
    feats = await _ui(snapshot_sync)
    if time.time() - _state["explored_at"] > EXPLORE_MIN_INTERVAL:
        _persist(feats)
        _state["explored_at"] = time.time()
    return feats


def _with_desc(feats: List[Dict[str, Any]]) -> None:
    """把目錄裡 AI 寫好的用途帶到即時讀到的功能上。"""
    cat = app_features.load(PROCESS_KEY)
    by_id = {app_features.feature_id(f): f for f in cat["features"]}
    for f in feats:
        old = by_id.get(app_features.feature_id(f))
        if old and old.get("desc"):
            f["desc"] = old["desc"]


def _area_match(f: Dict[str, Any], area: str) -> bool:
    a = area.strip().lower()
    return any(a in (p or "").lower() for p in f.get("path") or [])


# ---------------------------------------------------------------- 規劃參考（間接理解）
def planning_hint(user_text: str, top: int = 6) -> str:
    """拆任務前：從 Syntra 自己的功能目錄找出可能相關的功能，附上怎麼做。"""
    if not available() or not (user_text or "").strip():
        return ""
    try:
        hits = app_features.search(PROCESS_KEY, user_text, top=top)
    except Exception:
        return ""
    hits = [h for h in hits if h.get("score", 0) >= 0.3]
    if not hits:
        return ""
    lines = []
    for h in hits:
        about = h.get("desc") or h.get("help") or ""
        extra = f"（{about[:70]}）" if about else ""
        conf = "［需使用者確認］" if is_sensitive(h) else ""
        lines.append(f"- {h['id']}：{h.get('how') or how_to(h)}{extra}{conf}")
    return ("[Syntra 自己介面上可能跟這個要求有關的功能與怎麼做（用 use_syntra_feature 操作，"
            "還沒用過的要先用 find_syntra_feature 確認目前狀態）：\n" + "\n".join(lines) + "]")


# ---------------------------------------------------------------- 工具
async def _find(args: Dict[str, Any]) -> Dict[str, Any]:
    need = str(args.get("need") or "").strip()
    area = str(args.get("area") or "").strip()
    feats = await _fresh_snapshot()
    _with_desc(feats)
    if area:
        inside = [f for f in feats if _area_match(f, area)]
        if not inside:
            areas = sorted({f["path"][0] for f in feats if f.get("path")} |
                           {f["name"] for f in feats if f.get("kind") == "tab"})
            return {"ok": False, "error": f"找不到「{area}」", "areas": areas[:60]}
        return {"ok": True, "area": area, "features": [_public(f) for f in inside[:120]]}
    if not need:
        tabs = [_public(f, with_value=False) for f in feats if f.get("kind") == "tab"]
        return {"ok": True, "message": "沒給 need：列出所有分頁，可用 area 看某個分頁的全部功能", "tabs": tabs}
    hits = app_features.search(PROCESS_KEY, need, top=8)
    live = {app_features.feature_id(f): f for f in feats}
    out = []
    for h in hits:
        f = live.get(h["id"])
        item = _public(f) if f else {"id": h["id"], "kind": h.get("kind"), "how": h.get("how") or how_to(h),
                                     "note": "目前畫面上沒有（可能在還沒打開的對話框裡，先打開它所在的位置）"}
        if h.get("desc") and "desc" not in item:
            item["desc"] = h["desc"]
        if h.get("case"):
            item["experience"] = h["case"]
        out.append(item)
    # 動態列表項目（例如每個排程、每個代理）不在目錄裡 → 直接用名稱比對即時畫面
    need_low = need.lower()
    for f in feats:
        if f.get("dynamic") and any(tok and tok in app_features.feature_id(f).lower()
                                    for tok in re.split(r"\s+", need_low)):
            out.append(_public(f))
    if not out:
        return {"ok": True, "features": [], "message": "沒有找到相關功能，可以換個說法，或用 area 列出某個分頁的全部功能"}
    return {"ok": True, "features": out[:14]}


def _resolve(feats: List[Dict[str, Any]], fid: str) -> Optional[Dict[str, Any]]:
    fid = fid.strip()
    for f in feats:
        if app_features.feature_id(f) == fid:
            return f
    name = fid.split("›")[-1].strip()
    cands = [f for f in feats if f["name"] == name]
    return cands[0] if len(cands) == 1 else None


def _apply_sync(f: Dict[str, Any], value: Any) -> Dict[str, Any]:
    """（UI 執行緒）真的去操作；按鈕用排程的方式按，避免對話框 exec_() 卡住這裡。"""
    from PyQt5.QtCore import QTimer
    from PyQt5.QtWidgets import QTabWidget, QStackedWidget, QComboBox, QLineEdit, QAbstractSpinBox, QAction
    kind = f["kind"]
    w = f["_w"]
    if kind == "tab":
        tw, idx = w
        tw.setCurrentIndex(idx)
        return {"done": f"已切到「{f['name']}」分頁"}
    # 先切到它所在的分頁，使用者看得到發生了什麼
    if not isinstance(w, QAction):
        child, p = w, w.parentWidget()
        while p is not None:
            if isinstance(p, QStackedWidget) and isinstance(p.parentWidget(), QTabWidget):
                tw = p.parentWidget()
                i = tw.indexOf(child)
                if i >= 0:
                    tw.setCurrentIndex(i)
            child, p = p, p.parentWidget()
        if not w.isEnabled():
            return {"error": f"「{f['name']}」目前是灰色（不能用），可能要先完成其他設定"}
    if kind == "action":
        if not w.isEnabled():
            return {"error": f"「{f['name']}」目前不能用"}
        QTimer.singleShot(0, w.trigger)
        return {"done": f"已點「{f['name']}」"}
    if kind == "button":
        QTimer.singleShot(0, w.click)
        return {"done": f"已按下「{f['name']}」"}
    if kind == "toggle":
        if value is None:
            QTimer.singleShot(0, w.click)
            return {"done": f"已切換「{f['name']}」"}
        want = value if isinstance(value, bool) else str(value).strip().lower() in ("true", "1", "on", "開", "開啟", "是")
        if w.isCheckable() and bool(w.isChecked()) == want:
            return {"done": f"「{f['name']}」本來就是{'開啟' if want else '關閉'}，沒有變更"}
        QTimer.singleShot(0, w.click)
        return {"done": f"已把「{f['name']}」{'開啟' if want else '關閉'}"}
    if kind == "combo" and isinstance(w, QComboBox):
        target = str(value or "").strip()
        texts = [w.itemText(i) for i in range(w.count())]
        idx = next((i for i, t in enumerate(texts) if t.strip() == target), -1)
        if idx < 0:
            idx = next((i for i, t in enumerate(texts) if target and target.lower() in t.lower()), -1)
        if idx < 0:
            return {"error": f"「{f['name']}」沒有「{target}」這個選項", "options": texts[:30]}
        w.setCurrentIndex(idx)
        try:
            w.activated[int].emit(idx)
        except Exception:
            pass
        return {"done": f"「{f['name']}」已選「{texts[idx]}」"}
    if kind == "number" and isinstance(w, QAbstractSpinBox):
        try:
            num = float(value)
            w.setValue(int(num) if not hasattr(w, "decimals") else num)
        except Exception:
            return {"error": f"「{f['name']}」要填數字"}
        w.editingFinished.emit()
        return {"done": f"「{f['name']}」已設為 {w.value()}"}
    if kind == "text":
        txt = "" if value is None else str(value)
        if isinstance(w, QLineEdit):
            w.setText(txt)
            w.editingFinished.emit()
        else:
            w.setPlainText(txt)
        return {"done": f"已在「{f['name']}」填入內容"}
    return {"error": f"不支援操作這種元件（{kind}）"}


def _status_text_sync() -> str:
    main = _state["main"]
    try:
        return _clean(main.statusBar().currentMessage())
    except Exception:
        return ""


async def _use(brain, args: Dict[str, Any], user_message: str = "") -> Dict[str, Any]:
    fid = str(args.get("feature") or "").strip()
    purpose = str(args.get("purpose") or "").strip()
    value = args.get("value")
    if not fid:
        return {"ok": False, "error": "缺少 feature（先用 find_syntra_feature 查路徑）"}
    before = await _fresh_snapshot()
    f = _resolve(before, fid)
    if f is None:
        return {"ok": False, "error": f"畫面上找不到「{fid}」：它可能在還沒打開的對話框或分頁裡，"
                                      "先用 find_syntra_feature 查它在哪、打開所在位置再操作"}
    if is_sensitive(f):
        guard = getattr(brain, "security_guard", None)
        if guard is None or not hasattr(guard, "request_user_approval"):
            return {"ok": False, "error": "這個功能涉及資安／權限／刪除資料，需要使用者確認，但目前無法顯示確認視窗"}
        shown_val = "（隱藏）" if f.get("kind") == "text" and f.get("value") == "（已隱藏）" else value
        ok, msg = await guard.request_user_approval(
            "HIGH", f"Syntra 想操作自己的「{f['name']}」",
            purpose or "使用者要求調整 Syntra 的設定",
            {"tool": "use_syntra_feature", "feature": app_features.feature_id(f)},
            details={"app": APP_NAME, "what": how_to(f) + (f"（值：{shown_val}）" if shown_val is not None else ""),
                     "why": purpose, "how": app_features.feature_id(f)},
        )
        if not ok:
            return {"ok": False, "error": f"使用者沒有同意：{msg or '已拒絕'}", "rejected": True}
    before_windows = {x["path"][0] for x in before if x.get("path")}
    res = await _ui(lambda: _apply_sync(f, value))
    if "error" in res:
        app_features.record_use(PROCESS_KEY, app_features.feature_id(f), False)
        return {"ok": False, **res}
    await asyncio.sleep(0.8)  # 讓按鈕觸發的動作與對話框出現
    after = await _ui(snapshot_sync)
    new_areas = sorted({x["path"][0] for x in after if x.get("path")} - before_windows)
    out: Dict[str, Any] = {"ok": True, **res}
    if new_areas:
        _with_desc(after)
        out["opened"] = [{"window": a, "features": [_public(x) for x in after if x.get("path") and x["path"][0] == a][:60]}
                         for a in new_areas]
        out["next"] = "對話框已打開，用 use_syntra_feature 操作裡面的功能（填完記得按確定／儲存類按鈕）"
    cur = next((x for x in after if app_features.feature_id(x) == app_features.feature_id(f)), None)
    if cur is not None and cur.get("value") not in (None, ""):
        out["value_now"] = cur["value"]
    status = await _ui(_status_text_sync)
    if status:
        out["status_bar"] = status
    if not f.get("dynamic"):
        fid_real = app_features.feature_id(f)
        app_features.record_use(PROCESS_KEY, fid_real, True)
        if user_message:
            try:
                app_features.learn_case(PROCESS_KEY, fid_real, user_message, ok=True)
            except Exception:
                pass
    return out


async def run_tool(name: str, args: Dict[str, Any], brain=None, user_message: str = "") -> Tuple[str, None]:
    if not available():
        return json.dumps({"ok": False, "error": "Syntra 介面沒有開著（無介面模式），無法操作介面功能"},
                          ensure_ascii=False), None
    try:
        if name == "find_syntra_feature":
            res = await _find(args or {})
        elif name == "use_syntra_feature":
            res = await _use(brain, args or {}, user_message)
        else:
            res = {"ok": False, "error": f"未知工具：{name}"}
    except asyncio.TimeoutError:
        res = {"ok": False, "error": "介面沒有回應（可能有對話框正在等待），請稍後再試"}
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return json.dumps(res, ensure_ascii=False, default=str), None
