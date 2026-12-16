# -*- coding: utf-8 -*-
"""
作業系統無障礙功能 (Windows UI Automation) 核心引擎
落實 OOP 與模組化 (SOLID)：
使用 Windows 原生 Accessibility API (UIA 3.0) 替代或大幅輔助傳統純像素截圖。

技術優勢：
1. BFS 廣度優先掃描 + 空白容器不佔節點配額：防止深層側邊欄或 DOM 容器吃光節點上限。
2. 跨執行緒 COM 自癒重綁 (Self-Healing Rebind)：記錄 RuntimeId / AutomationId / 名稱指紋，
   跨執行緒或介面局部重繪時自動重綁活體控制項並同步最新座標。
3. 原生語義驅動：支援 Invoke / Toggle / SelectionItem / ExpandCollapse / Value / Text Pattern，
   並在操作捲軸外元件前自動呼叫 ScrollItemPattern.ScrollIntoView()。
"""

import logging
import os
import re
import sys
import time
from collections import deque
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Tuple, Union

try:
    import uiautomation as auto
    import pythoncom
    if hasattr(auto, "Logger") and hasattr(auto.Logger, "SetLogFile"):
        auto.Logger.SetLogFile("")
    UIA_AVAILABLE = True
except ImportError:
    UIA_AVAILABLE = False

import win32gui
import win32process



_INVISIBLE = {"\ufffc", "\u200b", "\u200c", "\u200d", "\u2060", "\ufeff"}


def search_norm(text: str) -> str:
    """搜尋用的正規化：全形轉半形、小寫、去掉空白與看不見的格式字元（例如 PDF 檢視器在數字前後插的方向標記）。"""
    import unicodedata
    t = unicodedata.normalize("NFKC", str(text or "")).lower()
    return "".join(ch for ch in t if not ch.isspace() and ch not in _INVISIBLE
                   and unicodedata.category(ch) != "Cf")


def fuzzy_score(term: str, hay: str) -> float:
    """字面相似度（0～1）：用連續兩字的重疊比例，中英文都適用；只用來列出「最接近的候選」。"""
    if not term or not hay:
        return 0.0
    if len(term) == 1:
        return 0.5 if term in hay else 0.0
    grams = {term[i:i + 2] for i in range(len(term) - 1)}
    hay_grams = {hay[i:i + 2] for i in range(len(hay) - 1)}
    return len(grams & hay_grams) / len(grams)


class AccessibilityNode:
    """
    單一無障礙控制項節點 (Accessibility UI Node)
    封裝 Windows UI Automation Control 的屬性、幾何位置、穩定指紋與控制項 Pattern。
    """

    def __init__(
        self,
        node_id: str,
        name: str,
        control_type: str,
        automation_id: str,
        rect: Tuple[int, int, int, int],  # (left, top, right, bottom)
        value: str = "",
        is_enabled: bool = True,
        is_visible: bool = True,
        is_focused: bool = False,
        supported_patterns: Optional[List[str]] = None,
        raw_control: Any = None,
        hwnd: int = 0,
        runtime_id: Tuple[int, ...] = (),
        is_offscreen: bool = False,
    ):
        self.node_id = node_id  # 例如 "#1", "#2"
        self.name = (name or "").strip()
        self.control_type = control_type or "Unknown"
        self.automation_id = automation_id or ""
        self.rect = rect
        self.value = (value or "").strip()
        self.is_enabled = is_enabled
        self.is_visible = is_visible
        self.is_focused = is_focused
        self.supported_patterns = supported_patterns or []
        self.raw_control = raw_control
        self.hwnd = int(hwnd or 0)
        self.runtime_id = tuple(runtime_id or ())
        self.is_offscreen = bool(is_offscreen)

    @property
    def left(self) -> int:
        return self.rect[0]

    @property
    def top(self) -> int:
        return self.rect[1]

    @property
    def right(self) -> int:
        return self.rect[2]

    @property
    def bottom(self) -> int:
        return self.rect[3]

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def center_point(self) -> Tuple[int, int]:
        return (self.left + self.width // 2, self.top + self.height // 2)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.node_id,
            "name": self.name,
            "type": self.control_type,
            "automation_id": self.automation_id,
            "value": self.value,
            "rect": {
                "left": self.left,
                "top": self.top,
                "width": self.width,
                "height": self.height,
                "center_x": self.center_point[0],
                "center_y": self.center_point[1],
            },
            "enabled": self.is_enabled,
            "focused": self.is_focused,
            "offscreen": self.is_offscreen,
            "patterns": self.supported_patterns,
        }

    def format_line(self, indent: int = 0) -> str:
        """生成簡潔、高語義的 LLM 提示字串"""
        parts = (
            [f"{'  ' * indent}[{self.node_id}] {self.control_type}: '{self.name}'"]
            if self.name
            else [f"{'  ' * indent}[{self.node_id}] {self.control_type}"]
        )

        extras = []
        if self.automation_id:
            extras.append(f"AutoId={self.automation_id}")
        if self.value:
            val_display = self.value if len(self.value) <= 50 else f"{self.value[:47]}..."
            extras.append(f"Val='{val_display}'")
        if self.is_focused:
            extras.append("FOCUSED")
        if self.is_offscreen:
            extras.append("OFFSCREEN")
        if not self.is_enabled:
            extras.append("DISABLED")

        w, h = self.width, self.height
        cx, cy = self.center_point
        extras.append(f"pos=({cx},{cy}) {w}x{h}")

        if extras:
            parts.append(f" ({', '.join(extras)})")
        return "".join(parts)


class AccessibilityEngine:
    """
    作業系統無障礙自動化引擎 (OS Accessibility Automation Engine)
    封裝 Windows UI Automation Core 核心操作，支援 BFS 結構樹、跨執行緒自癒重綁與原生 Pattern 調用。
    """

    SIGNIFICANT_TYPES = {
        "Button", "Edit", "Document", "Text", "CheckBox", "RadioButton",
        "ComboBox", "MenuItem", "TabItem", "TreeItem", "ListItem",
        "Hyperlink", "Slider", "ToolBar", "SplitButton", "Window", "Group", "Pane",
    }

    CONTAINER_TYPES = {"Window", "Pane", "Group", "Tab", "Tree", "List", "ToolBar", "MenuBar"}

    def __init__(self):
        self._cached_nodes: Dict[str, AccessibilityNode] = {}
        self._last_hwnd: int = 0
        # 穩定編號：同一個視窗裡的同一個元件，每次讀樹（含篩選搜尋）都拿到同一個 #編號。
        # 否則模型拿上一次的編號去按，可能按到完全不同的元件（例如標題列的「關閉」）。
        self._stable_ids: Dict[int, Dict[str, Any]] = {}

    def stable_node_id(self, hwnd: int, runtime_id: Tuple[int, ...], control_type: str, name: str,
                       automation_id: str, used: set) -> str:
        """依 UIA RuntimeId（元件存在期間不變）給編號；拿不到時用「類型＋名稱＋AutomationId」。
        同一次讀樹裡不重複（used）；新元件接著往後編，舊編號不會被別的元件拿走。"""
        reg = self._stable_ids.setdefault(int(hwnd or 0), {"next": 0, "map": {}})
        if len(self._stable_ids) > 40:   # 只記最近的幾十個視窗
            for k in list(self._stable_ids)[:-40]:
                self._stable_ids.pop(k, None)
        key = ("rt",) + tuple(runtime_id) if runtime_id else ("sig", control_type, name, automation_id)
        nid = reg["map"].get(key)
        if nid is None or nid in used:
            reg["next"] += 1
            nid = f"#{reg['next']}"
            if key not in reg["map"]:
                reg["map"][key] = nid
        used.add(nid)
        return nid

    @staticmethod
    def _node_pid(node) -> int:
        try:
            import win32process
            return int(win32process.GetWindowThreadProcessId(int(node.hwnd or 0))[1])
        except Exception:
            return 0

    def _process_popup_windows(self, node) -> set:
        """同一個程式目前看得到的頂層視窗（用來找展開後新跳出的選單）。"""
        pid = self._node_pid(node)
        out: set = set()
        if not pid:
            return out
        try:
            import win32process

            def cb(h, _):
                try:
                    if win32gui.IsWindowVisible(h) and win32process.GetWindowThreadProcessId(h)[1] == pid:
                        out.add(int(h))
                except Exception:
                    pass
                return True
            win32gui.EnumWindows(cb, None)
        except Exception:
            pass
        return out

    def _describe_new_popups(self, node, before: set) -> str:
        """展開選單後新跳出的視窗：讀出裡面的選單項目（附穩定編號），併入目前的元件清單，讓模型直接按。"""
        new = [h for h in self._process_popup_windows(node) if h not in before]
        if not new:
            return ""
        keep = dict(self._cached_nodes)
        keep_hwnd = self._last_hwnd
        lines: List[str] = []
        serial = 0
        for h in new[:3]:
            try:
                res = self.dump_window_tree(h, 6, 60)
            except Exception:
                continue
            text = res[0] if isinstance(res, tuple) else str(res)
            # 彈出視窗是另一個 hwnd，編號也從 #1 開始；直接併入會蓋掉主視窗同編號的元件（按 #3 變成按到選單第 3 項）。
            # 所以改成 #m1、#m2… 這種不會和主視窗衝突的編號，畫面文字也一起換掉
            remap: Dict[str, str] = {}
            for old_id, node in list(self._cached_nodes.items()):
                serial += 1
                new_id = f"#m{serial}"
                remap[old_id] = new_id
                try:
                    node.node_id = new_id
                except Exception:
                    pass
                keep[new_id] = node
            for ln in text.splitlines():
                s = ln.strip()
                if not (s.startswith("[#") and ("MenuItem" in s or "Button" in s or "CheckBox" in s)):
                    continue
                m = re.match(r"\[(#\d+)\]", s)
                if m and m.group(1) in remap:
                    s = "[" + remap[m.group(1)] + "]" + s[m.end():]
                lines.append(s)
        self._cached_nodes = keep          # 主視窗的元件編號照樣可用
        self._last_hwnd = keep_hwnd
        return "\n".join(lines[:40])

    @contextmanager
    def com_initialized(self):
        """確保跨線程 (Worker Thread / asyncio.to_thread) 呼叫時 Windows COM 正確初始化"""
        has_init = False
        try:
            pythoncom.CoInitialize()
            has_init = True
        except Exception:
            pass
        try:
            yield
        finally:
            if has_init:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    def is_available(self) -> bool:
        return UIA_AVAILABLE

    @staticmethod
    def _is_control_alive(ctrl: Any) -> bool:
        """檢查快取之 COM Control 實例在目前執行緒是否仍有效（避免跨 STA apartment 失效）。"""
        if ctrl is None:
            return False
        if not hasattr(type(ctrl), "ControlTypeName") and "ControlTypeName" not in getattr(ctrl, "__dict__", {}):
            # 鴨子型別測試替身或輕量物件未定義 ControlTypeName 屬性時，視為有效實例
            return True
        try:
            _ = ctrl.ControlTypeName
            return True
        except Exception:
            return False

    @staticmethod
    def _extract_rect_tuple(rect: Any) -> Optional[Tuple[int, int, int, int]]:
        try:
            if hasattr(rect, "left"):
                return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
            if len(rect) >= 4:
                return (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        except Exception:
            pass
        return None

    def resolve_live_control(self, node: AccessibilityNode, max_search_nodes: int = 350) -> Any:
        """
        自癒重綁 (Self-Healing COM Rebind)：
        若快取的 `node.raw_control` 因跨執行緒 COM 卸載或介面局部重繪而失效，
        自動於目前 COM 執行緒以 `RuntimeId` -> `AutomationId` -> `(ControlType, Name)` -> `ControlFromPoint`
        重新解析活體元件並同步最新座標。
        """
        ctrl = node.raw_control
        if self._is_control_alive(ctrl):
            return ctrl
        if not UIA_AVAILABLE:
            return ctrl

        target_hwnd = int(node.hwnd or self._last_hwnd or 0)
        want_rid = tuple(node.runtime_id or ())
        want_aid = (node.automation_id or "").strip().lower()
        want_name = (node.name or "").strip().lower()
        want_type = (node.control_type or "").strip().lower()

        best_ctrl = None
        best_score = -1

        if target_hwnd and win32gui.IsWindow(target_hwnd):
            try:
                root = auto.ControlFromHandle(target_hwnd)
                if root is not None:
                    q = deque([(root, 0)])
                    visited = 0
                    while q and visited < max_search_nodes:
                        cur, depth = q.popleft()
                        visited += 1
                        try:
                            if want_rid:
                                cur_rid = cur.GetRuntimeId()
                                if cur_rid and tuple(int(x) for x in cur_rid) == want_rid:
                                    best_ctrl = cur
                                    best_score = 100
                                    break
                            cur_type = (cur.ControlTypeName or "").replace("Control", "").strip().lower()
                            cur_aid = (cur.AutomationId or "").strip().lower()
                            cur_name = (cur.Name or "").strip().lower()
                            score = 0
                            if want_aid and cur_aid == want_aid:
                                score += 60
                            if want_name and cur_name == want_name:
                                score += 30
                            elif want_name and want_name in cur_name:
                                score += 15
                            if want_type and cur_type == want_type:
                                score += 10
                            if score > best_score and score >= 35:
                                best_score = score
                                best_ctrl = cur
                                if score >= 90:
                                    break
                            if depth < 14:
                                for ch in (cur.GetChildren() or []):
                                    q.append((ch, depth + 1))
                        except Exception:
                            continue
            except Exception:
                pass

        if best_ctrl is None and node.width > 0 and node.height > 0:
            try:
                cx, cy = node.center_point
                pt_ctrl = auto.ControlFromPoint(cx, cy)
                # 舊座標上現在的元件：名稱或類型要對得上才用，版面重排後那裡可能是完全不同的按鈕（例如「刪除」）
                if self._is_control_alive(pt_ctrl):
                    pt_name = str(getattr(pt_ctrl, "Name", "") or "").strip().lower()
                    pt_type = str(getattr(pt_ctrl, "ControlTypeName", "") or "").replace("Control", "")
                    want_n = str(node.name or "").strip().lower()
                    want_t = str(node.control_type or "").replace("Control", "")
                    if (want_n and pt_name == want_n) or (not want_n and want_t and pt_type == want_t):
                        best_ctrl = pt_ctrl
            except Exception:
                pass

        if best_ctrl is not None:
            node.raw_control = best_ctrl
            try:
                new_rect = self._extract_rect_tuple(best_ctrl.BoundingRectangle)
                if new_rect and (new_rect[2] > new_rect[0] and new_rect[3] > new_rect[1]):
                    node.rect = new_rect
            except Exception:
                pass
            return best_ctrl
        return ctrl

    def ensure_onscreen(self, ctrl: Any, node: Optional[AccessibilityNode] = None) -> bool:
        """若目標控制項位於捲軸可視區外 (`IsOffscreen`)，自動呼叫 `ScrollItemPattern.ScrollIntoView()` 並更新座標。"""
        if ctrl is None:
            return False
        offscreen = bool(getattr(node, "is_offscreen", False))
        if not offscreen:
            try:
                offscreen = bool(ctrl.IsOffscreen)
            except Exception:
                offscreen = False
        if not offscreen:
            return True
        try:
            scroll_pat = ctrl.GetScrollItemPattern() if hasattr(ctrl, "GetScrollItemPattern") else None
            if scroll_pat:
                scroll_pat.ScrollIntoView()
                time.sleep(0.06)
                if node is not None:
                    node.is_offscreen = False
                    new_rect = self._extract_rect_tuple(ctrl.BoundingRectangle)
                    if new_rect and (new_rect[2] > new_rect[0] and new_rect[3] > new_rect[1]):
                        node.rect = new_rect
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def try_expand_collapse(ctrl: Any) -> Optional[str]:
        """針對下拉式選單、折疊區段、樹狀展開節點嘗試原生 `ExpandCollapsePattern`。"""
        if ctrl is None or not hasattr(ctrl, "GetExpandCollapsePattern"):
            return None
        try:
            ec = ctrl.GetExpandCollapsePattern()
            if not ec:
                return None
            state = int(getattr(ec, "ExpandCollapseState", 0))
            if state == 3:
                return None
            if state == 1:
                ec.Collapse()
                return "native_collapse"
            ec.Expand()
            return "native_expand"
        except Exception:
            return None

    def dump_window_tree(
        self,
        hwnd: int = 0,
        max_depth: int = 6,
        max_nodes: int = 100,
        query: str = "",
    ) -> Tuple[str, Dict[str, Any]]:
        """
        以 BFS 廣度優先掃描指定視窗的無障礙結構樹，避免深層子樹獨佔節點配額，
        同時記錄穩定指紋 (`runtime_id`, `hwnd`, `is_offscreen`) 供後續自癒重綁與自動捲動。

        query：只列出名稱／值／AutomationId 含有其中任一關鍵字的元件（以空白或 | 分隔），
        並且搜尋整棵樹（不受 max_depth 限制），用來找藏在深層、平常列不到的元件。
        """
        import re as _re
        raw_terms = [t for t in _re.split(r"[\s|,，、]+", str(query or "")) if t.strip()]
        terms = [t for t in (search_norm(t) for t in raw_terms) if t]
        near: List[Tuple[float, int, Dict[str, Any]]] = []   # 找不到時給「最接近的元件」
        if not UIA_AVAILABLE:
            return "系統未就緒：缺少 uiautomation 函式庫支援。", {}

        self._cached_nodes.clear()
        self._last_hwnd = int(hwnd or 0)

        with self.com_initialized():
            try:
                target_hwnd = int(hwnd or 0)
                if target_hwnd != 0 and win32gui.IsWindow(target_hwnd):
                    win_title = (win32gui.GetWindowText(target_hwnd) or "視窗").strip()
                    root_ctrl = auto.ControlFromHandle(target_hwnd)
                else:
                    fg_hwnd = win32gui.GetForegroundWindow()
                    if fg_hwnd and win32gui.IsWindow(fg_hwnd):
                        target_hwnd = int(fg_hwnd)
                        self._last_hwnd = target_hwnd
                        root_ctrl = auto.ControlFromHandle(target_hwnd)
                        win_title = win32gui.GetWindowText(target_hwnd) or "前景視窗"
                    else:
                        win_title = "目前焦點視窗 / 全螢幕"
                        root_ctrl = auto.GetFocusedControl() or auto.GetRootControl()

                if not root_ctrl:
                    return f"無法取得視窗 (HWND: {target_hwnd}) 的無障礙控制項物件。", {}

                lines: List[str] = [
                    "=== 視窗無障礙語意樹 (Accessibility UI Tree) ===",
                    f"目標視窗: {win_title} (HWND: {target_hwnd})",
                    "說明: 括號前標籤如 [#1], [#2] 為元素 ID，可直接調用 ui_invoke 或 ui_type 操作。",
                    "--------------------------------------------------",
                ]

                node_counter = 0
                used_ids: set = set()
                nodes_dict: Dict[str, AccessibilityNode] = {}
                queue = deque([(root_ctrl, 0, 0)])
                visited_raw = 0
                max_raw_visit = max(int(max_nodes or 100) * 8, 800)
                if terms:   # 搜尋模式：走遍整棵樹找符合名稱的元件
                    max_depth = 24
                    max_raw_visit = 6000
                    lines.append(f"搜尋條件：名稱／值含有「{' | '.join(raw_terms)}」的元件（已搜尋整棵樹；"
                                 "比對時忽略空白、大小寫、全形半形與看不見的字元）")

                while queue and node_counter < max_nodes and visited_raw < max_raw_visit:
                    ctrl, logical_depth, raw_depth = queue.popleft()
                    visited_raw += 1
                    if logical_depth > max_depth or raw_depth > 24:
                        continue

                    try:
                        c_type = ctrl.ControlTypeName or "Unknown"
                        if c_type.endswith("Control"):
                            c_type = c_type[:-7]
                        name = (ctrl.Name or "").strip()
                        rect_tuple = self._extract_rect_tuple(ctrl.BoundingRectangle) or (0, 0, 0, 0)
                        w = rect_tuple[2] - rect_tuple[0]
                        h = rect_tuple[3] - rect_tuple[1]

                        is_offscreen = False
                        try:
                            is_offscreen = bool(ctrl.IsOffscreen)
                        except Exception:
                            pass

                        if (w <= 0 or h <= 0) and not is_offscreen:
                            continue

                        patterns = []
                        val = ""
                        try:
                            lp = ctrl.GetLegacyIAccessiblePattern() if hasattr(ctrl, "GetLegacyIAccessiblePattern") else None
                            if lp:
                                val = lp.Value or ""
                        except Exception:
                            pass
                        try:
                            vp = ctrl.GetValuePattern() if hasattr(ctrl, "GetValuePattern") else None
                            if vp:
                                val = vp.Value or val
                                patterns.append("Value")
                        except Exception:
                            pass
                        for pat_method, pat_label in (
                            ("GetInvokePattern", "Invoke"),
                            ("GetTogglePattern", "Toggle"),
                            ("GetSelectionItemPattern", "Select"),
                            ("GetExpandCollapsePattern", "ExpandCollapse"),
                            ("GetScrollItemPattern", "ScrollItem"),
                        ):
                            try:
                                if hasattr(ctrl, pat_method) and getattr(ctrl, pat_method)():
                                    patterns.append(pat_label)
                            except Exception:
                                pass

                        auto_id = ""
                        try:
                            auto_id = (ctrl.AutomationId or "").strip()
                        except Exception:
                            pass

                        runtime_id: Tuple[int, ...] = ()
                        try:
                            rid = ctrl.GetRuntimeId()
                            if rid:
                                runtime_id = tuple(int(x) for x in rid)
                        except Exception:
                            pass

                        is_focused = False
                        try:
                            is_focused = bool(ctrl.HasKeyboardFocus)
                        except Exception:
                            pass

                        is_enabled = True
                        try:
                            is_enabled = bool(ctrl.IsEnabled)
                        except Exception:
                            pass

                        is_empty_container = (
                            c_type in ("Group", "Pane", "Custom", "Window")
                            and not name and not val and not patterns and not is_focused
                        )
                        is_significant = (
                            not is_empty_container
                            and (
                                c_type in self.SIGNIFICANT_TYPES
                                or bool(name)
                                or bool(val)
                                or bool(patterns)
                                or is_focused
                            )
                        )

                        if terms:
                            hay = search_norm(f"{name}\n{val}\n{auto_id}")
                            emit = is_significant and any(t in hay for t in terms)
                            if not emit and is_significant and (name or val):
                                score = max(fuzzy_score(t, search_norm(name or val)) for t in terms)
                                if score >= 0.33:
                                    near.append((score, len(near), dict(
                                        name=name, control_type=c_type, automation_id=auto_id, rect=rect_tuple,
                                        value=val, is_enabled=is_enabled, is_visible=not is_offscreen,
                                        is_focused=is_focused, supported_patterns=patterns, raw_control=ctrl,
                                        hwnd=target_hwnd, runtime_id=runtime_id, is_offscreen=is_offscreen)))
                                    if len(near) > 60:
                                        near.sort(key=lambda x: (-x[0], x[1]))
                                        del near[12:]
                        else:
                            emit = is_significant or raw_depth == 0
                        if emit:
                            node_counter += 1
                            node_id = self.stable_node_id(target_hwnd, runtime_id, c_type, name, auto_id, used_ids)
                            node = AccessibilityNode(
                                node_id=node_id,
                                name=name,
                                control_type=c_type,
                                automation_id=auto_id,
                                rect=rect_tuple,
                                value=val,
                                is_enabled=is_enabled,
                                is_visible=not is_offscreen,
                                is_focused=is_focused,
                                supported_patterns=patterns,
                                raw_control=ctrl,
                                hwnd=target_hwnd,
                                runtime_id=runtime_id,
                                is_offscreen=is_offscreen,
                            )
                            nodes_dict[node_id] = node
                            lines.append(node.format_line(indent=min(logical_depth, 8)))

                        next_logical = logical_depth if is_empty_container else (logical_depth + 1)
                        if next_logical <= max_depth and raw_depth < 24:
                            for child in (ctrl.GetChildren() or []):
                                queue.append((child, next_logical, raw_depth + 1))
                    except Exception:
                        pass

                self._cached_nodes = nodes_dict

                if terms and len(nodes_dict) == 0:
                    lines.append(f"(整棵樹裡沒有完全符合「{' | '.join(raw_terms)}」的元件)")
                    near.sort(key=lambda x: (-x[0], x[1]))
                    if near:
                        lines.append("最接近的元件（字面相似，請自己判斷是不是要找的東西）：")
                        for _score, _i, kw in near[:8]:
                            node_counter += 1
                            node = AccessibilityNode(node_id=self.stable_node_id(
                                target_hwnd, kw.get("runtime_id") or (), kw.get("control_type", ""),
                                kw.get("name", ""), kw.get("automation_id", ""), used_ids), **kw)
                            nodes_dict[node.node_id] = node
                            lines.append(node.format_line(indent=1))
                        self._cached_nodes = nodes_dict
                    lines.append("(畫面上不一定有這個字眼：建議不帶 query 看整頁有哪些區塊、標題、清單，"
                                 "從結構判斷目標在哪裡；或先展開／點進對應的選單、分頁再找)")
                elif len(nodes_dict) == 0:
                    lines.append("(此視窗未暴露標準無障礙元素，可能為純 GPU/DirectX 自繪視窗)")
                elif not terms and queue and (node_counter >= max_nodes or visited_raw >= max_raw_visit):
                    lines.append(f"(只列出前 {node_counter} 個元件，還有元件沒列出。要找特定按鈕或選項，"
                                 "請帶 query 參數用名稱搜尋整棵樹，例如 {\"query\": \"儲存\"}，"
                                 "再用回傳的 #ID 呼叫 ui_invoke，比猜座標點擊可靠)")

                return "\n".join(lines), {k: v.to_dict() for k, v in nodes_dict.items()}

            except Exception as e:
                return f"讀取無障礙結構樹失敗：{str(e)}", {}

    def get_focused_element_info(self) -> Dict[str, Any]:
        """獲取目前聚焦控制項之詳細屬性"""
        if not UIA_AVAILABLE:
            return {"ok": False, "error": "缺少 uiautomation 庫"}

        with self.com_initialized():
            try:
                ctrl = auto.GetFocusedControl()
                if not ctrl:
                    return {"ok": False, "error": "目前沒有任何控制項獲得焦點"}

                rect = ctrl.BoundingRectangle
                rect_tup = (rect.left, rect.top, rect.right, rect.bottom)
                node = AccessibilityNode(
                    node_id="#focus",
                    name=ctrl.Name,
                    control_type=ctrl.ControlTypeName,
                    automation_id=ctrl.AutomationId,
                    rect=rect_tup,
                    value=getattr(ctrl.GetValuePattern(), "Value", "") if hasattr(ctrl, "GetValuePattern") and ctrl.GetValuePattern() else "",
                    is_focused=True,
                    raw_control=ctrl,
                )
                return {"ok": True, "node": node.to_dict()}
            except Exception as e:
                return {"ok": False, "error": str(e)}

    def invoke_element_by_id(self, element_id: str) -> Dict[str, Any]:
        """
        利用 Windows 原生 InvokePattern / TogglePattern / SelectionItemPattern / ExpandCollapsePattern
        直接觸發目標元件，並內建跨執行緒 COM 自癒重綁與捲軸外自動 ScrollIntoView。
        """
        node = self._find_node_by_id_or_name(element_id)
        if not node:
            return {"ok": False, "error": f"找不到無障礙元素：[{element_id}]，請先執行 inspect_accessibility_tree 更新元件清單。"}

        with self.com_initialized():
            ctrl = self.resolve_live_control(node)
            if not ctrl:
                return {"ok": False, "error": f"節點 [{element_id}] 缺少原始控制項實例。"}
            self.ensure_onscreen(ctrl, node)

            # -1. 數值類元件（微調框、滑桿、捲軸、進度條）：「按」它沒有意義，退回點擊中心還可能改到數值。
            #     人只是看值：直接回報目前的值，不做任何動作；真的要改請用 ui_type 填入新值。
            if str(node.control_type or "").replace("Control", "") in ("Spinner", "Slider", "ScrollBar", "ProgressBar"):
                cur = node.value
                try:
                    vp = ctrl.GetValuePattern()
                    cur = (vp.Value if vp else "") or cur
                except Exception:
                    pass
                return {
                    "ok": False,
                    "action": "no_action_value_control",
                    "element_id": node.node_id,
                    "name": node.name,
                    "value": cur,
                    "error": (f"[{node.name or node.control_type}] 是調整數值的欄位，目前的值是「{cur}」。"
                              "要讀值不需要按它，這次沒有做任何動作（避免改到設定）；使用者要求修改時才用 ui_type 填入新值。"),
                }

            # 0. 分頁／清單／樹狀項目：人是「選取」它。有些框架（例如 Qt 的分頁）宣稱支援 Invoke，
            #    但呼叫後畫面不會切換，所以這類元素先用 SelectionItemPattern
            if str(node.control_type or "").replace("Control", "") in ("TabItem", "ListItem", "TreeItem", "DataItem"):
                try:
                    sel_first = ctrl.GetSelectionItemPattern()
                    if sel_first:
                        sel_first.Select()
                        return {
                            "ok": True,
                            "action": "native_select",
                            "element_id": node.node_id,
                            "name": node.name,
                            "type": node.control_type,
                            "message": f"已選取 [{node.name or node.control_type}]（分頁／項目用「選取」切換）。",
                        }
                except Exception as e:
                    logging.debug(f"SelectionItemPattern（優先）失敗: {e}")

            # 0b. 會展開的選單項目（例如選單列的「說明」）：用 ExpandCollapse 打開。
            #     Qt 等框架對選單列項目呼叫 Invoke 會回報成功，但選單根本沒打開。
            if str(node.control_type or "").replace("Control", "") == "MenuItem":
                try:
                    ec = ctrl.GetExpandCollapsePattern()
                    state = int(getattr(ec, "ExpandCollapseState", 3)) if ec else 3
                    if ec and state == 1:   # 已展開 → 再按一次就是收起（和以前的切換行為一致）
                        ec.Collapse()
                        return {
                            "ok": True, "action": "native_collapse", "element_id": node.node_id,
                            "name": node.name, "type": node.control_type,
                            "message": f"已收起選單 [{node.name}]。",
                        }
                    if ec and state != 3:   # 3 = LeafNode（沒有子選單的項目，照常 Invoke）
                        before = self._process_popup_windows(node)
                        ec.Expand()
                        time.sleep(0.4)
                        items = self._describe_new_popups(node, before)
                        return {
                            "ok": True,
                            "action": "native_expand",
                            "element_id": node.node_id,
                            "name": node.name,
                            "type": node.control_type,
                            "message": (f"已展開選單 [{node.name}]。" + (f"選單裡的項目：\n{items}\n可直接用 ui_invoke 按其中一項。"
                                        if items else "（沒讀到彈出選單的項目，可用 inspect_accessibility_tree 再讀一次）")),
                        }
                except Exception as e:
                    logging.debug(f"ExpandCollapsePattern 失敗: {e}")
                # 選單裡的最終項目（例如「關於」）：像人一樣「點」它。用 UIA Invoke 時，若它開的是對話框，
                # 程式會在處理 Invoke 的當下一直等對話框關掉，整個程式的無障礙介面都會逾時、讀不到對話框內容。
                # 實體點擊會立刻返回，對話框也讀得到。
                try:
                    cx, cy = node.center_point
                    if node.width > 0 and node.height > 0:
                        from .desktop_input import real_input
                        with real_input():
                            ctrl.Click(simulateMove=False)
                        time.sleep(0.4)
                        return {
                            "ok": True,
                            "action": "menu_click",
                            "element_id": node.node_id,
                            "name": node.name,
                            "coords": (cx, cy),
                            "message": (f"已點選選單項目 [{node.name}]。如果它會開對話框，"
                                        "請用 list_windows 找新視窗，再用 inspect_accessibility_tree 讀內容。"),
                        }
                except Exception as e:
                    logging.debug(f"選單項目點擊失敗，改用 Invoke: {e}")

            # 1. 優先嘗試 InvokePattern (原生按鈕點擊)
            try:
                invoke_pat = ctrl.GetInvokePattern()
                if invoke_pat:
                    invoke_pat.Invoke()
                    return {
                        "ok": True,
                        "action": "native_invoke",
                        "element_id": node.node_id,
                        "name": node.name,
                        "type": node.control_type,
                        "message": f"已成功以無障礙原生 InvokePattern 觸發 [{node.name or node.control_type}]！",
                    }
            except Exception as e:
                logging.debug(f"InvokePattern 失敗: {e}")

            # 2. 嘗試 TogglePattern (核取方塊 / 開關)
            try:
                toggle_pat = ctrl.GetTogglePattern()
                if toggle_pat:
                    toggle_pat.Toggle()
                    return {
                        "ok": True,
                        "action": "native_toggle",
                        "element_id": node.node_id,
                        "name": node.name,
                        "type": node.control_type,
                        "message": f"已成功以無障礙原生 TogglePattern 切換 [{node.name or node.control_type}] 狀態！",
                    }
            except Exception as e:
                logging.debug(f"TogglePattern 失敗: {e}")

            # 3. 嘗試 SelectionItemPattern (清單/分頁選中)
            try:
                sel_pat = ctrl.GetSelectionItemPattern()
                if sel_pat:
                    sel_pat.Select()
                    return {
                        "ok": True,
                        "action": "native_select",
                        "element_id": node.node_id,
                        "name": node.name,
                        "type": node.control_type,
                        "message": f"已成功以無障礙原生 SelectionItemPattern 選中 [{node.name or node.control_type}]！",
                    }
            except Exception as e:
                logging.debug(f"SelectionItemPattern 失敗: {e}")

            # 4. 嘗試 ExpandCollapsePattern (折疊區段 / 下拉選單)
            ec_action = self.try_expand_collapse(ctrl)
            if ec_action:
                return {
                    "ok": True,
                    "action": ec_action,
                    "element_id": node.node_id,
                    "name": node.name,
                    "type": node.control_type,
                    "message": f"已成功以無障礙原生 ExpandCollapsePattern 切換 [{node.name or node.control_type}]！",
                }

            # 5. 若控制項未實作原生 Action Pattern，退回以無障礙精確座標點擊中心 (誤差為 0)
            cx, cy = node.center_point
            try:
                from .desktop_input import real_input
                with real_input():   # 實體點擊：多代理時跟其他代理輪流用滑鼠
                    ctrl.Click(simulateMove=False)
                return {
                    "ok": True,
                    "action": "uia_click",
                    "element_id": node.node_id,
                    "name": node.name,
                    "coords": (cx, cy),
                    "message": f"該元件無原生 Invoke，已精準點擊其無障礙中心座標 ({cx}, {cy})。",
                }
            except Exception as e:
                return {"ok": False, "error": f"調用失敗：{str(e)}"}

    def set_element_value_by_id(self, element_id: str, value: str) -> Dict[str, Any]:
        """
        利用 Windows 原生 ValuePattern 直接填入文字，內建跨執行緒 COM 自癒重綁與自動捲動進視口。
        """
        node = self._find_node_by_id_or_name(element_id)
        if not node:
            return {"ok": False, "error": f"找不到無障礙元素：[{element_id}]"}

        with self.com_initialized():
            ctrl = self.resolve_live_control(node)
            if not ctrl:
                return {"ok": False, "error": f"節點 [{element_id}] 缺少原始控制項實例。"}
            self.ensure_onscreen(ctrl, node)

            # 1. 優先原生 ValuePattern
            try:
                val_pat = ctrl.GetValuePattern()
                if val_pat:
                    val_pat.SetValue(value)
                    return {
                        "ok": True,
                        "action": "native_set_value",
                        "element_id": node.node_id,
                        "name": node.name,
                        "value_set": value,
                        "message": f"已成功以無障礙原生 ValuePattern 寫入文字至 [{node.name or node.control_type}]！",
                    }
            except Exception as e:
                logging.debug(f"ValuePattern 失敗: {e}")

            # 2. 次選：先聚焦，再使用 SendKeys
            try:
                from .desktop_input import real_input
                with real_input():   # 實體打字（要搶焦點）：多代理時跟其他代理輪流用鍵盤
                    ctrl.SetFocus()
                    time.sleep(0.05)
                    ctrl.SendKeys(value)
                return {
                    "ok": True,
                    "action": "uia_sendkeys",
                    "element_id": node.node_id,
                    "name": node.name,
                    "value_set": value,
                    "message": f"已聚焦該元件並寫入文字：{value}",
                }
            except Exception as e:
                return {"ok": False, "error": f"寫入文字失敗：{str(e)}"}

    def read_element_full_text(self, element_id: str) -> Dict[str, Any]:
        """
        深度提取無障礙元素或文件的完整純文字（利用 TextPattern 或 ValuePattern），
        完全無需 OCR 或看圖辨識！
        """
        node = self._find_node_by_id_or_name(element_id)
        if not node:
            return {"ok": False, "error": f"找不到元素 [{element_id}]"}

        with self.com_initialized():
            ctrl = self.resolve_live_control(node)
            if not ctrl:
                return {"ok": False, "error": "缺少原始控制項實例"}

            text_content = ""
            try:
                txt_pat = ctrl.GetTextPattern()
                if txt_pat:
                    text_content = txt_pat.DocumentRange.GetText(-1)
            except Exception:
                pass

            if not text_content:
                try:
                    val_pat = ctrl.GetValuePattern()
                    if val_pat:
                        text_content = val_pat.Value or ""
                except Exception:
                    pass

            if not text_content:
                text_content = ctrl.Name or ""

            return {
                "ok": True,
                "element_id": node.node_id,
                "name": node.name,
                "type": node.control_type,
                "text": text_content,
                "length": len(text_content),
            }

    def _find_node_by_id_or_name(self, query: str) -> Optional[AccessibilityNode]:
        """按 ID (如 #1) 或名稱查找快取的無障礙節點"""
        clean = (query or "").strip()
        if not clean.startswith("#") and (clean.isdigit() or re.fullmatch(r"m\d+", clean)):
            clean = f"#{clean}"   # 模型有時省略 #（3、m2）

        if clean in self._cached_nodes:
            return self._cached_nodes[clean]

        q_low = clean.lower()
        for n in self._cached_nodes.values():
            if n.name.lower() == q_low or n.automation_id.lower() == q_low:
                return n

        for n in self._cached_nodes.values():
            if q_low in n.name.lower():
                return n

        return None


# 全域單例
accessibility_engine = AccessibilityEngine()
