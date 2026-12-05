# -*- coding: utf-8 -*-
"""
長期記憶：跨對話記住使用者的偏好與重要事實（只存在本機 data/long_term_memory.json）。

- 模型可用三個工具：memory_save（記住）、memory_forget（忘掉）、memory_list（列出）。
- 每一輪對話開始時，把記憶以「[長期記憶]」區塊附在使用者訊息前，讓新對話也知道。
- 存檔前會先過一次金鑰 / 密碼遮罩，避免把機密寫進記憶。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

MAX_ITEMS = 2_000          # 有相關度召回後可以存比較多
PROMPT_MAX_CHARS = 2_000
RECENT_ALWAYS = 8          # 召回模式下一定附上的最新幾筆

TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "memory_save",
     "description": "把一件需要長期記住的事存進長期記憶（跨對話有效）。只在使用者明確要你記住、"
                    "或表達穩定偏好（例如稱呼、語言、常用專案路徑、做事習慣）時使用；不要存一次性的內容或任何密碼金鑰。",
     "parameters": {"type": "object", "properties": {
         "fact": {"type": "string", "description": "要記住的事，一句話寫清楚，例如：使用者偏好用繁體中文、回答要簡短"}},
         "required": ["fact"]}},
    {"name": "memory_forget",
     "description": "刪除一筆長期記憶。id 可從 memory_list 取得；也可以給一段文字，刪除內容包含它的記憶。",
     "parameters": {"type": "object", "properties": {
         "id": {"type": "string", "description": "記憶 id 或要比對的文字"}}, "required": ["id"]}},
    {"name": "memory_list",
     "description": "列出目前所有長期記憶（含 id）。",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "memory_search",
     "description": "用關鍵字在長期記憶裡找相關的事（記憶很多、這輪沒自動附上時用）。",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "要找的內容，例如：報告格式、專案路徑"},
         "limit": {"type": "integer", "description": "最多幾筆，預設 10"}}, "required": ["query"]}},
]
TOOL_NAMES = {t["name"] for t in TOOL_SPECS}
READ_ONLY = {"memory_list", "memory_search"}


def _norm(s: str) -> str:
    return "".join(s.lower().split())


class LongTermMemory:
    def __init__(self, path: Optional[Path] = None, sanitize: Optional[Callable[[str], str]] = None):
        self._uses_default_profile = path is None
        if path is None:
            from core.user_data_vault import user_vault
            self.path = user_vault.long_term_memory_file
        else:
            self.path = Path(path)
        self.sanitize = sanitize or (lambda s: s)
        self._lock = threading.Lock()
        self.recall_query = ""     # 這一輪使用者的問題（agent_turn 組 Prompt 前設定），用來挑相關記憶
        self._index = None         # (檔案簽章, 記憶體內 sqlite 連線)

    def _load(self) -> List[Dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save(self, items: List[Dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            return self._load()

    def add(self, fact: str, source: str = "agent") -> Tuple[bool, str]:
        fact = self.sanitize((fact or "").strip())[:500]
        if not fact:
            return False, "內容是空的，沒有存。"
        with self._lock:
            items = self._load()
            if any(_norm(i["text"]) == _norm(fact) for i in items):
                return False, "這件事已經記住了。"
            items.append({"id": uuid.uuid4().hex[:8], "text": fact, "source": source,
                          "created": time.strftime("%Y-%m-%d %H:%M")})
            self._save(items[-MAX_ITEMS:])
        return True, f"已記住：{fact}"

    def remove(self, key: str) -> Tuple[int, List[str]]:
        key = (key or "").strip()
        with self._lock:
            items = self._load()
            keep, gone = [], []
            for i in items:
                if key and (i["id"] == key or _norm(key) in _norm(i["text"])):
                    gone.append(i["text"])
                else:
                    keep.append(i)
            if gone:
                self._save(keep)
        return len(gone), gone

    # ---- 相關度召回（SQLite FTS5 trigram，記憶體內索引，檔案改了才重建）----------------
    def _fts(self, items: List[Dict[str, Any]]):
        import sqlite3
        try:
            st = self.path.stat()
            sig = (st.st_mtime_ns, st.st_size, len(items))
        except OSError:
            sig = (0, 0, len(items))
        if self._index and self._index[0] == sig:
            return self._index[1]
        con = sqlite3.connect(":memory:", check_same_thread=False)
        try:
            con.execute("CREATE VIRTUAL TABLE m USING fts5(id UNINDEXED, text, tokenize='trigram')")
        except sqlite3.OperationalError:
            con.execute("CREATE VIRTUAL TABLE m USING fts5(id UNINDEXED, text)")
        con.executemany("INSERT INTO m(id, text) VALUES (?, ?)", [(i["id"], i["text"]) for i in items])
        self._index = (sig, con)
        return con

    @staticmethod
    def _query_terms(q: str) -> Tuple[List[str], List[str]]:
        """拆出 FTS 查詢用的片段：英數詞（≥3 字）＋中文每 3 字一段；另外回傳 2 字中文詞做子字串比對。"""
        import re
        terms: List[str] = []
        shorts: List[str] = []
        for w in re.findall(r"[A-Za-z0-9_.\-]+|[㐀-鿿豈-﫿]+", q or ""):
            if w[0].isascii():
                if len(w) >= 3:
                    terms.append(w)
            else:
                if len(w) >= 3:
                    terms += [w[k:k + 3] for k in range(len(w) - 2)]
                shorts += [w[k:k + 2] for k in range(len(w) - 1)]   # 中文雙字詞（週報、主題）
        return list(dict.fromkeys(terms))[:40], shorts

    def search(self, query: str, limit: int = 10) -> List[Dict[str, Any]]:
        """依相關度排序的記憶（任一片段命中即可，bm25 排序）。"""
        import sqlite3
        items = self.list()
        if not items or not (query or "").strip():
            return []
        terms, shorts = self._query_terms(query)
        by_id = {i["id"]: i for i in items}
        hits: List[Dict[str, Any]] = []
        if terms:
            expr = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
            try:
                with self._lock:
                    con = self._fts(items)
                    rows = con.execute("SELECT id FROM m WHERE m MATCH ? ORDER BY bm25(m) LIMIT ?",
                                       (expr, int(limit))).fetchall()
                hits = [by_id[r[0]] for r in rows if r[0] in by_id]
            except sqlite3.Error:
                hits = []
        if len(hits) < limit and shorts:
            # 中文雙字詞 trigram 查不到 → 子字串比對，依「越少記憶含有的詞越重要」（IDF）加權排序
            import math
            n = len(items)
            df = {sw: sum(1 for i in items if sw in i["text"]) for sw in set(shorts)}
            scored = []
            for idx, i in enumerate(items):
                if i in hits:
                    continue
                score = sum(math.log((n + 1) / (df[sw] + 0.5)) for sw in set(shorts) if df[sw] and sw in i["text"])
                if score > 0.5:
                    scored.append((score, idx, i))
            scored.sort(key=lambda x: (-x[0], -x[1]))
            hits += [i for _, _, i in scored[: limit - len(hits)]]
        return hits[:limit]

    def _recall_prompt(self, items: List[Dict[str, Any]], query: str) -> str:
        picked: List[Dict[str, Any]] = []
        seen = set()
        for i in self.search(query, limit=20) + list(reversed(items[-RECENT_ALWAYS:])):
            if i["id"] not in seen:
                seen.add(i["id"])
                picked.append(i)
        lines, used = [], 0
        for i in picked:
            line = f"- {i['text']}"
            if used + len(line) > PROMPT_MAX_CHARS:
                break
            lines.append(line)
            used += len(line)
        return (f"[長期記憶：以下是和這次要求最相關的記憶與最近記住的事（共 {len(items)} 筆，需要更多可用 memory_search），"
                "請自然地遵守，不必複述]\n" + "\n".join(lines))

    def as_prompt(self, query: Optional[str] = None) -> str:
        items = self.list()
        if not items:
            return ""
        query = self.recall_query if query is None else query
        if query and sum(len(i["text"]) + 3 for i in items) > PROMPT_MAX_CHARS:
            return self._recall_prompt(items, query)   # 放不下全部 → 依這一輪的問題召回
        lines, used = [], 0
        for i in reversed(items):  # 新的優先
            line = f"- {i['text']}"
            if used + len(line) > PROMPT_MAX_CHARS:
                break
            lines.append(line)
            used += len(line)
        return "[長期記憶：以下是使用者先前要你記住的事，請自然地遵守，不必複述]\n" + "\n".join(reversed(lines))

    # ---- 給 agent 迴圈用 -------------------------------------------------------
    def run_tool(self, name: str, args: Dict[str, Any]) -> str:
        if name == "memory_save":
            ok, msg = self.add(str(args.get("fact", "")))
            return ("✅ " if ok else "ℹ️ ") + msg
        if name == "memory_forget":
            n, gone = self.remove(str(args.get("id", "")))
            return f"✅ 已刪除 {n} 筆：" + "；".join(gone) if n else "ℹ️ 找不到符合的記憶。"
        if name == "memory_search":
            hits = self.search(str(args.get("query", "")), int(args.get("limit") or 10))
            return json.dumps(hits, ensure_ascii=False, indent=1) if hits else "（沒有相關的長期記憶）"
        if name == "memory_list":
            items = self.list()
            return json.dumps(items, ensure_ascii=False, indent=1) if items else "（目前沒有長期記憶）"
        return f"❌ 未知的記憶工具：{name}"


_default: Optional[LongTermMemory] = None


def get_memory(sanitize: Optional[Callable[[str], str]] = None) -> LongTermMemory:
    global _default
    if _default is None:
        _default = LongTermMemory(sanitize=sanitize)
    elif sanitize is not None:
        _default.sanitize = sanitize
    return _default
