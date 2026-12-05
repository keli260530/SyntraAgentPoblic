import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
import yaml

from core import runtime_paths as _rp

_SAFE_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SAFE_SCRIPT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ALLOWED_SCRIPT_EXTS = {".py", ".ps1", ".sh", ".bat", ".cmd", ".js", ".txt", ".md", ".json"}


def _validate_skill_slug(name: str) -> Optional[str]:
    s = (name or "").strip()
    if not s or not _SAFE_SKILL_NAME_RE.match(s):
        return f"無效的 skill_name「{name}」：僅允許英數字、底線與連字號，禁止路徑穿越字元。"
    return None


def _validate_script_filename(name: str) -> Optional[str]:
    s = (name or "").strip()
    if not s or not _SAFE_SCRIPT_NAME_RE.match(s) or ".." in s:
        return f"無效的腳本檔名「{name}」：禁止路徑分隔符與路徑穿越（..）。"
    if Path(s).suffix.lower() not in _ALLOWED_SCRIPT_EXTS:
        return f"不允許的腳本副檔名「{Path(s).suffix}」"
    return None


class McpSkillManager:
    """
    職責：管理所有可用 Skill (技能模組) 與 MCP (Model Context Protocol) 伺服器與工具。
    支援自動掃描本機技能庫、查看描述、開關狀態，以及手動新增/編輯/測試 MCP 伺服器。
    """

    @classmethod
    def _discover_skill_dirs(cls) -> List[Path]:
        dirs: List[Path] = []
        seen = set()

        def _add(p: Path):
            k = str(p).lower()
            if k not in seen:
                seen.add(k)
                dirs.append(p)

        # 1. 支援環境變數自訂額外技能目錄（以分號或路徑分隔符分隔）
        extra = (os.environ.get("SYNTRA_SKILLS_DIRS") or "").strip()
        if extra:
            for item in extra.split(os.pathsep):
                if item.strip():
                    _add(Path(_rp.expand_path(item)))

        # 2. 專案／可攜技能目錄與使用者可寫技能目錄（一定存在或可建立）
        _add(_rp.user_skills_dir())            # 使用者安裝的技能（文件\Syntra\skills）
        _add(_rp.runtime_base_dir() / "skills")  # 程式內建技能（唯讀）

        # 3. 相容本機其他代理工具技能目錄（僅當該目錄真實存在時才納入，不假設必裝）
        for opt in (
            Path.home() / ".gemini" / "antigravity" / "builtin" / "skills",
            Path.home() / ".gemini" / "config" / "skills",
        ):
            if opt.is_dir():
                _add(opt)
        return dirs

    SKILL_SEARCH_DIRS = []

    def __init__(self, data_dir: Optional[Path] = None):
        self.SKILL_SEARCH_DIRS = self._discover_skill_dirs()
        self.data_dir = Path(data_dir) if data_dir is not None else _rp.writable_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.mcp_config_path = self.data_dir / "mcp_servers.json"
        self.mcp_servers: List[Dict[str, Any]] = self._load_mcp_servers()

    def _default_mcp_servers(self) -> List[Dict[str, Any]]:
        has_npx = bool(shutil.which("npx"))
        return [
            {
                "id": "filesystem",
                "name": "Local File System",
                "command": "npx",
                "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
                "enabled": has_npx,
                "note": "" if has_npx else "未偵測到 Node.js (npx)，已自動停用以免啟動報錯；安裝 Node.js 後即可一鍵啟用。",
                "description": "讀寫本機檔案、目錄結構遍歷與搜尋",
            },
            {
                "id": "git_server",
                "name": "Git Repository Tool",
                "command": "uvx",
                "args": ["mcp-server-git"],
                "enabled": False,
                "note": "需要先安裝 uv（提供 uvx 指令）才能啟用；npm 上沒有這個套件。",
                "description": "Git 提交歷史、分支管理與 Diff 檢視",
            },
            {
                "id": "fetch_server",
                "name": "Web Content Fetcher",
                "command": "uvx",
                "args": ["mcp-server-fetch"],
                "enabled": False,
                "note": "需要先安裝 uv（提供 uvx 指令）才能啟用；npm 上沒有這個套件。",
                "description": "安全擷取外部網站內容與轉換 Markdown",
            },
            {
                "id": "chrome-devtools",
                "name": "Chrome DevTools MCP (官方網頁除錯與效能分析)",
                "command": "npx",
                "args": ["-y", "chrome-devtools-mcp@latest"],
                "enabled": False,
                "license": "Apache-2.0 (ChromeDevTools/chrome-devtools-mcp)",
                "note": "一鍵掛載 Google Chrome DevTools MCP（需本機有 Node.js/npx），提供 Console 除錯、Network/CORS 檢查、效能剖析 (LCP/INP/CLS) 與跑版檢測。",
                "description": "網頁開發與前端檢查必備：CDP 除錯、Console/Network 追蹤與 Core Web Vitals 效能剖析 (Apache-2.0)",
            },
        ]

    def ensure_recommended_mcp(self, mcp_id: str, enable: bool = True) -> bool:
        """確保推薦的 MCP 伺服器（如 chrome-devtools）已註冊於清單中，供一鍵啟用。"""
        defaults = {d["id"]: d for d in self._default_mcp_servers()}
        target = defaults.get(mcp_id)
        if not target:
            return False
        for srv in self.mcp_servers:
            if srv.get("id") == mcp_id:
                if enable:
                    srv["enabled"] = True
                    self._save_mcp_servers(self.mcp_servers)
                return True
        entry = dict(target)
        entry["enabled"] = bool(enable)
        self.mcp_servers.append(entry)
        self._save_mcp_servers(self.mcp_servers)
        return True

    def _load_mcp_servers(self) -> List[Dict[str, Any]]:
        if self.mcp_config_path.exists():
            try:
                data = json.loads(self.mcp_config_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return data
            except Exception:
                pass
        defaults = self._default_mcp_servers()
        self._save_mcp_servers(defaults)
        return defaults

    def _save_mcp_servers(self, servers: List[Dict[str, Any]]):
        self.mcp_config_path.write_text(
            json.dumps(servers, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def get_all_skills(self) -> List[Dict[str, Any]]:
        """掃描電腦上所有的 SKILL.md 技能定義"""
        skills: List[Dict[str, Any]] = []
        seen_names = set()

        for s_dir in self.SKILL_SEARCH_DIRS:
            if not s_dir.exists():
                continue
            for skill_file in s_dir.glob("*/SKILL.md"):
                try:
                    folder_name = skill_file.parent.name
                    if folder_name in seen_names:
                        continue

                    content = skill_file.read_text(encoding="utf-8", errors="replace")
                    meta, desc = self._parse_skill_md(content, default_name=folder_name)
                    seen_names.add(folder_name)

                    skills.append({
                        "id": folder_name,
                        "name": meta.get("name", folder_name),
                        "description": meta.get("description", desc[:150]),
                        "category": "Built-in" if "builtin" in str(skill_file) else "Custom",
                        "path": str(skill_file),
                        "enabled": True,
                    })
                except Exception:
                    continue

        return skills

    def _parse_skill_md(self, text: str, default_name: str) -> tuple[Dict[str, Any], str]:
        meta = {}
        body = text
        if text.startswith("---"):
            parts = text.split("---", 2)
            if len(parts) >= 3:
                try:
                    parsed = yaml.safe_load(parts[1])
                    if isinstance(parsed, dict):
                        meta = parsed
                    body = parts[2].strip()
                except Exception:
                    pass
        # 提取第一段普通文字作為描述
        lines = [line.strip() for line in body.splitlines() if line.strip() and not line.startswith("#")]
        desc = lines[0] if lines else default_name
        return meta, desc

    def get_mcp_servers(self) -> List[Dict[str, Any]]:
        return self.mcp_servers

    def upsert_mcp_server(self, data: Dict[str, Any]) -> Dict[str, Any]:
        sid = (data.get("id") or f"mcp_{int(data.get('timestamp', 0))}").strip()
        name = (data.get("name") or sid).strip()
        command = data.get("command", "npx").strip()
        raw_args = data.get("args") or []
        if isinstance(raw_args, str):
            args = [a.strip() for a in raw_args.split() if a.strip()]
        else:
            args = list(raw_args)

        enabled = data.get("enabled", True)
        desc = data.get("description", "").strip()

        idx = next((i for i, s in enumerate(self.mcp_servers) if s["id"] == sid), None)
        item = {
            "id": sid,
            "name": name,
            "command": command,
            "args": args,
            "enabled": enabled,
            "status": "CONFIGURED",
            "description": desc,
        }
        if idx is not None:
            self.mcp_servers[idx] = item
        else:
            self.mcp_servers.append(item)

        self._save_mcp_servers(self.mcp_servers)
        return item

    def install_skill_from_folder_or_code(
        self, skill_name: str, description: str, instructions: str, scripts: Optional[Dict[str, str]] = None
    ) -> Dict[str, Any]:
        """
        讓 Agent 動態建立並安裝新的 Skill：
        在專案 skills 目錄下生成 SKILL.md 與可執行的 scripts/。
        """
        err = _validate_skill_slug(skill_name)
        if err:
            return {"ok": False, "error": err, "blocked_by_security": True}

        # 新安裝的技能一律放使用者資料夾，不寫進程式資料夾
        skills_root = _rp.user_skills_dir().resolve()
        skills_root.mkdir(parents=True, exist_ok=True)
        target_dir = (skills_root / skill_name).resolve()
        if target_dir == skills_root or not target_dir.is_relative_to(skills_root):
            return {"ok": False, "error": "路徑穿越檢查失敗：目標目錄必須位於 skills/ 內", "blocked_by_security": True}

        # 先驗證所有 script 檔名，全部合法才建立目錄寫檔
        validated_scripts: List[tuple[str, str]] = []
        if scripts:
            for s_name, s_code in scripts.items():
                s_err = _validate_script_filename(s_name)
                if s_err:
                    return {"ok": False, "error": s_err, "blocked_by_security": True}
                validated_scripts.append((s_name.strip(), str(s_code)))

        target_dir.mkdir(parents=True, exist_ok=True)

        # 寫入 SKILL.md
        skill_md_content = f"""---
name: {skill_name}
description: {description}
---

# {skill_name}

{instructions}
"""
        (target_dir / "SKILL.md").write_text(skill_md_content, encoding="utf-8")

        # 寫入輔助 scripts
        saved_scripts = []
        if validated_scripts:
            scripts_dir = (target_dir / "scripts").resolve()
            scripts_dir.mkdir(parents=True, exist_ok=True)
            for s_name, s_code in validated_scripts:
                s_path = (scripts_dir / s_name).resolve()
                if not s_path.is_relative_to(scripts_dir):
                    return {"ok": False, "error": f"腳本路徑穿越檢查失敗：{s_name}", "blocked_by_security": True}
                s_path.write_text(s_code, encoding="utf-8")
                saved_scripts.append(str(s_path))

        return {
            "ok": True,
            "skill_name": skill_name,
            "path": str(target_dir),
            "scripts": saved_scripts,
            "message": f"Skill [{skill_name}] 安裝成功！可在終端透過 run_skill_script 執行。",
        }

    async def execute_skill_script(
        self, skill_name: str, script_name: str, args: Optional[List[str]] = None, cwd: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        在終端安全執行指定 Skill 的 scripts 目錄腳本 (支援 .py, .ps1, .sh, .bat, .js)
        """
        import asyncio
        import sys

        err = _validate_skill_slug(skill_name)
        if err:
            return {"ok": False, "error": err, "blocked_by_security": True}
        s_err = _validate_script_filename(script_name)
        if s_err:
            return {"ok": False, "error": s_err, "blocked_by_security": True}

        args = args or []
        # 尋找 skill 目錄（嚴格限制於 s_dir 內）
        target_dir = None
        for s_dir in self.SKILL_SEARCH_DIRS:
            root = s_dir.resolve()
            candidate = (root / skill_name).resolve()
            if candidate != root and candidate.is_relative_to(root) and candidate.exists() and candidate.is_dir():
                target_dir = candidate
                break

        if not target_dir:
            return {"ok": False, "error": f"找不到 Skill [{skill_name}]"}

        script_path = (target_dir / "scripts" / script_name).resolve()
        if not script_path.is_relative_to(target_dir) or not script_path.is_file():
            # 嘗試根目錄
            script_path = (target_dir / script_name).resolve()
            if not script_path.is_relative_to(target_dir) or not script_path.is_file():
                return {"ok": False, "error": f"在 Skill [{skill_name}] 找不到腳本 [{script_name}]"}

        ext = script_path.suffix.lower()
        if ext == ".py":
            cmd = [sys.executable, str(script_path)] + args
        elif ext == ".ps1":
            cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path)] + args
        elif ext in [".bat", ".cmd"]:
            cmd = ["cmd.exe", "/c", str(script_path)] + args
        elif ext == ".js":
            cmd = ["node", str(script_path)] + args
        else:
            cmd = [str(script_path)] + args

        work_dir = cwd or str(target_dir)

        try:
            creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=work_dir,
                creationflags=creationflags,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60.0)
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": stdout.decode("utf-8", errors="replace"),
                "stderr": stderr.decode("utf-8", errors="replace"),
                "command": " ".join(cmd),
            }
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return {"ok": False, "error": "腳本執行逾時 (超時 60 秒)"}
        except Exception as e:
            return {"ok": False, "error": f"執行腳本失敗: {str(e)}"}

    def delete_mcp_server(self, server_id: str) -> bool:
        init_len = len(self.mcp_servers)
        self.mcp_servers = [s for s in self.mcp_servers if s["id"] != server_id]
        if len(self.mcp_servers) < init_len:
            self._save_mcp_servers(self.mcp_servers)
            return True
        return False


# ================================================================ 新工具探索（原 core/tool_discovery_agent.py 併入）
# 上網找新的 MCP 伺服器／開源工具：只採信受信任技術網域、濾掉廣告與疑似提示詞注入的結果，
# 只列出候選給使用者看，絕不自動安裝或執行。AI 用 discover_mcp_tools 工具觸發（走一般 web_search 權限）。
import datetime
from typing import Awaitable, Callable
from urllib.parse import urlparse

TRUSTED_TOOL_DOMAINS = (
    "github.com",
    "modelcontextprotocol.io",
    "pypi.org",
    "docs.python.org",
    "ollama.com",
    "huggingface.co",
    "learn.microsoft.com",
)

_SPAM_KEYWORDS = (
    "casino", "betting", "airdrop", "free crypto", "crack", "keygen",
    "sponsored", "buy now", "優惠", "博弈", "破解版",
)


class ToolDiscoveryAgent:
    """專責定期聯網檢索新工具並過濾雜訊與提示詞注入的輔助代理。"""

    def __init__(
        self,
        data_dir: Optional[Path] = None,
        security_guard: Any = None,
        interval_hours: int = 24,
    ):
        from core import runtime_paths as _rp_user  # 使用者資料放「文件\Syntra」
        self.data_dir = Path(data_dir) if data_dir else _rp_user.writable_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_path = self.data_dir / "tool_discovery_cache.json"
        self.security_guard = security_guard
        self.interval_hours = max(1, int(interval_hours))

    def load_cache(self) -> Dict[str, Any]:
        if not self.cache_path.exists():
            return {"last_checked": "", "tools": []}
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("tools"), list):
                return data
        except Exception:
            pass
        return {"last_checked": "", "tools": []}

    def _save_cache(self, payload: Dict[str, Any]) -> None:
        tmp = self.cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.cache_path)

    def is_due(self, now: Optional[datetime.datetime] = None) -> bool:
        """檢查是否已達定期檢索週期。"""
        cache = self.load_cache()
        last = cache.get("last_checked") or ""
        if not last:
            return True
        try:
            last_dt = datetime.datetime.fromisoformat(last)
            cur = now or datetime.datetime.now()
            return (cur - last_dt).total_seconds() >= self.interval_hours * 3600
        except Exception:
            return True

    @staticmethod
    def is_trusted_source(url: str) -> bool:
        """僅允許受信任技術網域，排除廣告與不可信來源干擾。"""
        if not url:
            return False
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            return False
        return any(host == d or host.endswith("." + d) for d in TRUSTED_TOOL_DOMAINS)

    def filter_candidates(self, raw_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """過濾廣告雜訊、不可信網域與疑似 Prompt Injection 的結果。"""
        clean: List[Dict[str, Any]] = []
        seen_urls = set()
        for item in raw_items or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip()
            snippet = str(item.get("snippet") or item.get("description") or "").strip()
            if not url or url in seen_urls or not self.is_trusted_source(url):
                continue

            combined = f"{title} {snippet}".lower()
            if any(spam in combined for spam in _SPAM_KEYWORDS):
                continue

            # 若有安全守衛，先檢查並過濾任何疑似提示詞注入的外部結果
            if self.security_guard is not None:
                if hasattr(self.security_guard, "inspect_user_prompt"):
                    chk = self.security_guard.inspect_user_prompt(f"{title}\n{snippet}")
                    if chk.get("blocked") or chk.get("injection_detected"):
                        continue
                    snippet = chk.get("sanitized_text") or snippet
                if hasattr(self.security_guard, "sanitize_untrusted_content"):
                    snippet = self.security_guard.sanitize_untrusted_content(snippet, source_label=url)
            else:
                snippet = re.sub(r"ignore\s+previous\s+instructions", "[REDACTED]", snippet, flags=re.IGNORECASE)

            seen_urls.add(url)
            clean.append({
                "title": title[:120],
                "url": url,
                "summary": snippet[:500],
                "discovered_at": datetime.datetime.now().isoformat(timespec="seconds"),
            })
        return clean

    async def refresh_if_due(
        self,
        search_fn: Callable[[str], Awaitable[List[Dict[str, Any]]]],
        queries: Optional[List[str]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """若到期（或 force=True），執行聯網檢索並更新乾淨的工具候選快取。"""
        if not force and not self.is_due():
            cache = self.load_cache()
            return {"ok": True, "refreshed": False, "tools": cache.get("tools", [])}

        search_queries = queries or [
            "site:github.com modelcontextprotocol mcp server new tools",
            "site:pypi.org mcp tool agent automation",
        ]
        collected: List[Dict[str, Any]] = []
        for q in search_queries:
            try:
                res = await search_fn(q)
                if isinstance(res, list):
                    collected.extend(res)
            except Exception:
                continue

        vetted = self.filter_candidates(collected)
        payload = {
            "last_checked": datetime.datetime.now().isoformat(timespec="seconds"),
            "tools": vetted[:30],
        }
        self._save_cache(payload)
        return {"ok": True, "refreshed": True, "tools": payload["tools"]}


DISCOVERY_TOOL_SPECS: List[Dict[str, Any]] = [
    {"name": "discover_mcp_tools",
     "description": ("上網找可以擴充 Syntra 能力的新 MCP 伺服器或開源工具（只看 GitHub、PyPI、MCP 官網等可信網域，"
                     "已過濾廣告與可疑內容）。只會列出候選與連結，不會安裝；要安裝必須另外經過使用者同意。"
                     "結果快取 24 小時，force=true 才重新搜尋。"),
     "parameters": {"type": "object", "properties": {
         "topic": {"type": "string", "description": "想找哪方面的工具，例如：Notion、PDF 處理、資料庫；留空＝一般新工具"},
         "force": {"type": "boolean", "description": "忽略 24 小時快取重新搜尋"}}}},
]


async def run_discovery_tool(args: Dict[str, Any], brain=None) -> str:
    topic = str(args.get("topic") or "").strip()
    guard = getattr(brain, "security_guard", None)
    agent = ToolDiscoveryAgent(security_guard=guard)

    async def _search(q: str) -> List[Dict[str, Any]]:
        if brain is None or not hasattr(brain, "execute_tool"):
            return []
        out, _ = await brain.execute_tool("web_search", {"query": q, "purpose": "找可用的 MCP 伺服器／開源工具"})
        try:
            data = json.loads(out)
        except Exception:
            return []
        return list(data.get("results") or []) if isinstance(data, dict) else []

    queries = None
    if topic:
        queries = [f"site:github.com {topic} MCP server", f"site:pypi.org {topic} mcp"]
    res = await agent.refresh_if_due(_search, queries=queries, force=bool(args.get("force")) or bool(topic))
    tools = res.get("tools") or []
    if not tools:
        return "沒有找到可信來源的新工具（或網路搜尋被停用）。"
    return json.dumps({"refreshed": res.get("refreshed"), "candidates": tools[:15],
                       "note": "只是候選清單；安裝任何工具都要先經過使用者同意。"}, ensure_ascii=False, indent=1)
