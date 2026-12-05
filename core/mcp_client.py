# -*- coding: utf-8 -*-
"""
MCP（Model Context Protocol）用戶端：本機 stdio 伺服器＋遠端 Streamable HTTP 伺服器

讀 data/mcp_servers.json 裡 enabled 的伺服器，以子行程啟動，用 JSON-RPC 2.0（一行一則訊息）溝通：
initialize → notifications/initialized → tools/list → tools/call。
取得的工具轉成原生 tool calling 規格，名稱為 mcp__<伺服器id>__<工具名>，與內建工具一起交給模型。

設計重點：
- 不擋聊天：agent 啟動時在背景暖機（第一次 npx 可能要下載套件），聊天時只用「已經就緒」的工具。
- 每台伺服器各自的真實狀態（就緒 / 失敗原因 / 工具數）可由 status() 查詢，不再顯示寫死的 READY。
- 工具的 annotations.readOnlyHint 用來判斷能否並行、要不要跳批准視窗。
- 設定有 "url" 的是遠端伺服器（Streamable HTTP）：POST JSON-RPC，回應可能是 JSON 或 SSE 串流；
  支援 Mcp-Session-Id、session 過期自動重新初始化、自訂 headers（如 Authorization）。
- 斷線自動重連：伺服器意外結束後，下次用到它的工具（或列工具時）會以退避間隔自動重啟，不必重開程式。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROTOCOL_VERSION = "2025-06-18"
START_TIMEOUT = 90.0     # 第一次 npx -y 可能要下載套件
CALL_TIMEOUT = 120.0
RECONNECT_BACKOFF = (5.0, 15.0, 30.0, 60.0, 120.0)   # 第 n 次重連前至少要隔幾秒
_NAME_OK = re.compile(r"[^a-zA-Z0-9_-]")


class McpError(Exception):
    pass


class McpServer:
    def __init__(self, cfg: Dict[str, Any], cwd: Path):
        self.id = str(cfg.get("id") or cfg.get("name") or "server")
        self.name = cfg.get("name") or self.id
        self.command = cfg.get("command", "")
        self.args = [str(a) for a in cfg.get("args") or []]
        self.env = {str(k): str(v) for k, v in (cfg.get("env") or {}).items()}
        self.cwd = Path(cfg.get("cwd") or cwd)
        self.proc: Optional[asyncio.subprocess.Process] = None
        self.tools: List[Dict[str, Any]] = []
        self.state = "STOPPED"   # STOPPED / STARTING / READY / FAILED
        self.error = ""
        self._next_id = 0
        self._pending: Dict[int, asyncio.Future] = {}
        self._reader: Optional[asyncio.Task] = None
        self.was_ready = False        # 曾經成功連上過 → 掛掉時值得自動重連
        self.reconnects = 0
        self._last_attempt = 0.0
        self._restart_lock: Optional[asyncio.Lock] = None

    async def ensure_alive(self) -> bool:
        """掛掉了就依退避間隔自動重啟；回傳目前是否可用。"""
        if self.state == "READY":
            return True
        if self.state == "STARTING" or not self.was_ready:
            return False
        if self._restart_lock is None:
            self._restart_lock = asyncio.Lock()
        async with self._restart_lock:
            if self.state == "READY":
                return True
            wait = RECONNECT_BACKOFF[min(self.reconnects, len(RECONNECT_BACKOFF) - 1)]
            if time.time() - self._last_attempt < wait:
                return False
            self._last_attempt = time.time()
            self.reconnects += 1
            prev_err = self.error
            self.state = "STOPPED"
            await self.stop()
            await self.start()
            if self.state == "READY":
                self.reconnects = 0
                return True
            self.error = f"{self.error}（自動重連第 {self.reconnects} 次失敗；先前：{prev_err}）"
            return False

    # ------------------------------------------------------------------ 生命週期
    async def start(self) -> None:
        self.state, self.error = "STARTING", ""
        from core.npx_resolver import resolve
        cmd, run_args, self.direct_node = resolve(self.command, self.args)  # 已下載過就跳過 npx 外殼
        exe = shutil.which(cmd) or cmd
        if not shutil.which(exe) and not Path(exe).exists():
            self.state, self.error = "FAILED", f"找不到執行檔：{self.command}"
            return
        env = dict(os.environ)
        env.update(self.env)
        try:
            self.proc = await asyncio.create_subprocess_exec(
                exe, *run_args, cwd=str(self.cwd), env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=32 * 1024 * 1024,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:
            self.state, self.error = "FAILED", f"無法啟動：{e}"
            return
        self._stderr_tail: List[str] = []
        self._reader = asyncio.create_task(self._read_loop())
        asyncio.create_task(self._drain_stderr())
        try:
            init = await self.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"roots": {"listChanged": False}},
                "clientInfo": {"name": "syntra-agent", "version": "1.0"},
            }, timeout=START_TIMEOUT)
            await self.notify("notifications/initialized")
            self.server_info = init.get("serverInfo", {})
            await self.refresh_tools()
            self.state = "READY"
            self.was_ready = True
        except Exception as e:
            tail = " | ".join(self._stderr_tail[-3:])
            self.state, self.error = "FAILED", f"{type(e).__name__}: {e}" + (f"（伺服器訊息：{tail[:300]}）" if tail else "")
            await self.stop()

    async def stop(self) -> None:
        if self.proc and self.proc.returncode is None:
            try:
                import psutil
                parent = psutil.Process(self.proc.pid)
                for p in parent.children(recursive=True) + [parent]:
                    try:
                        p.kill()
                    except psutil.NoSuchProcess:
                        pass
            except Exception:
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except Exception:
                pass
        if self.proc is not None:
            transport = getattr(self.proc, "_transport", None)
            if transport is not None:
                transport.close()  # 關閉管線，避免結束時印出 unclosed transport 警告
        if self._reader:
            self._reader.cancel()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(McpError("伺服器已停止"))
        self._pending.clear()
        if self.state != "FAILED":
            self.state = "STOPPED"

    # ------------------------------------------------------------------ JSON-RPC
    async def _send(self, msg: Dict[str, Any]) -> None:
        if not self.proc or self.proc.stdin is None or self.proc.returncode is not None:
            raise McpError("伺服器未在執行")
        self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        await self.proc.stdin.drain()

    async def request(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = CALL_TIMEOUT):
        self._next_id += 1
        rid = self._next_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    async def _read_loop(self) -> None:
        assert self.proc and self.proc.stdout
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                break
            try:
                msg = json.loads(line.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                continue
            if "id" in msg and ("result" in msg or "error" in msg):
                fut = self._pending.get(msg["id"])
                if fut and not fut.done():
                    if "error" in msg:
                        err = msg["error"] or {}
                        fut.set_exception(McpError(f"{err.get('code')}: {err.get('message')}"))
                    else:
                        fut.set_result(msg.get("result") or {})
            elif "id" in msg and "method" in msg:
                await self._answer_server_request(msg)
            elif msg.get("method") == "notifications/tools/list_changed":
                asyncio.create_task(self.refresh_tools())
        if self.state == "READY":
            self.state, self.error = "FAILED", "伺服器意外結束"
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(McpError("伺服器意外結束"))

    async def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                break
            self._stderr_tail.append(line.decode("utf-8", "replace").strip())
            del self._stderr_tail[:-20]

    async def _answer_server_request(self, msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        if method == "ping":
            result: Dict[str, Any] = {}
        elif method == "roots/list":
            result = {"roots": [{"uri": self.cwd.resolve().as_uri(), "name": self.cwd.name}]}
        else:
            await self._send({"jsonrpc": "2.0", "id": msg["id"],
                              "error": {"code": -32601, "message": f"Method not supported: {method}"}})
            return
        await self._send({"jsonrpc": "2.0", "id": msg["id"], "result": result})

    # ------------------------------------------------------------------ 工具
    async def refresh_tools(self) -> None:
        tools, cursor = [], None
        while True:
            res = await self.request("tools/list", {"cursor": cursor} if cursor else {}, timeout=START_TIMEOUT)
            tools.extend(res.get("tools") or [])
            cursor = res.get("nextCursor")
            if not cursor:
                break
        self.tools = tools

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Tuple[str, Optional[str]]:
        res = await self.request("tools/call", {"name": name, "arguments": arguments or {}})
        texts, image = [], None
        for block in res.get("content") or []:
            t = block.get("type")
            if t == "text":
                texts.append(block.get("text", ""))
            elif t == "image" and not image:
                image = block.get("data")
                texts.append(f"[圖片 {block.get('mimeType', '')}]")
            elif t == "resource":
                r = block.get("resource") or {}
                texts.append(r.get("text") or f"[資源 {r.get('uri', '')}]")
            elif t == "resource_link":
                texts.append(f"[資源連結 {block.get('uri', '')}]")
        if not texts and res.get("structuredContent") is not None:
            texts.append(json.dumps(res["structuredContent"], ensure_ascii=False))
        out = "\n".join(texts).strip() or "(工具沒有回傳內容)"
        if res.get("isError"):
            out = "❌ 工具回報錯誤：" + out
        return out[:20000], image


class McpHttpServer(McpServer):
    """遠端 MCP 伺服器（Streamable HTTP）。設定：{"id", "name", "url", "headers": {...}}"""

    def __init__(self, cfg: Dict[str, Any], cwd: Path):
        super().__init__(cfg, cwd)
        self.url = str(cfg.get("url") or "")
        self.headers = {str(k): str(v) for k, v in (cfg.get("headers") or {}).items()}
        self.session_id: Optional[str] = None
        self._client = None
        self._stderr_tail: List[str] = []

    async def start(self) -> None:
        self.state, self.error = "STARTING", ""
        if not self.url.lower().startswith(("http://", "https://")):
            self.state, self.error = "FAILED", f"網址格式不正確：{self.url}"
            return
        try:
            import httpx
            self._client = httpx.AsyncClient(timeout=httpx.Timeout(CALL_TIMEOUT, connect=20.0), follow_redirects=True,
                                             event_hooks={"request": [self._egress_hook]})
            self.session_id = None
            init = await self.request("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"roots": {"listChanged": False}},
                "clientInfo": {"name": "syntra-agent", "version": "1.0"},
            }, timeout=START_TIMEOUT)
            self.server_info = init.get("serverInfo", {})
            await self.notify("notifications/initialized")
            await self.refresh_tools()
            self.state = "READY"
            self.was_ready = True
        except Exception as e:
            self.state, self.error = "FAILED", f"{type(e).__name__}: {e}"
            await self._close_client()

    async def _egress_hook(self, request) -> None:
        """對外連線閘道（每個請求、包含轉址後的都檢查）：
        網址是使用者自己設定的，所以本機／內網可以連；但雲端中繼資料一律擋，
        轉址到別的主機時不准帶著使用者設定的自訂標頭（可能是金鑰）過去。"""
        from core import egress_gateway as eg
        url = str(request.url)
        d = eg.check_url(url, method="GET", allow_private=True, tool=f"mcp:{self.name}",
                         resolver=lambda _h: [])   # 不在事件迴圈裡同步查 DNS；字面位址與中繼資料主機名稱照擋
        if not d.allowed and d.category == "metadata":
            raise eg.EgressBlocked(d)
        import urllib.parse as _up
        home = (_up.urlsplit(self.url).hostname or "").lower()
        if (request.url.host or "").lower() != home and self.headers:
            raise eg.EgressBlocked(eg.Decision(
                eg.BLOCK, f"MCP 伺服器把請求轉到別的主機 `{request.url.host}`，不能把你設定的標頭（可能含金鑰）帶過去",
                "credential", url))

    async def _close_client(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            except Exception:
                pass
            self._client = None

    async def stop(self) -> None:
        if self._client is not None and self.session_id:
            try:   # 規格：結束時 DELETE 釋放 session（伺服器不支援也沒關係）
                await self._client.delete(self.url, headers=self._headers(), timeout=5)
            except Exception:
                pass
        await self._close_client()
        if self.state != "FAILED":
            self.state = "STOPPED"

    def _headers(self) -> Dict[str, str]:
        h = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
             "MCP-Protocol-Version": PROTOCOL_VERSION, **self.headers}
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        return h

    async def _post(self, msg: Dict[str, Any], want_id: Optional[int], timeout: float) -> Optional[Dict[str, Any]]:
        if self._client is None:
            raise McpError("伺服器未連線")
        async with self._client.stream("POST", self.url, json=msg, headers=self._headers(), timeout=timeout) as resp:
            sid = resp.headers.get("mcp-session-id")
            if sid:
                self.session_id = sid
            if resp.status_code == 404 and self.session_id and msg.get("method") != "initialize":
                raise _SessionExpired()
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", "replace")[:300]
                raise McpError(f"HTTP {resp.status_code}: {body}")
            if resp.status_code == 202 or want_id is None:
                return None
            ctype = resp.headers.get("content-type", "")
            if "text/event-stream" in ctype:
                data_lines: List[str] = []
                async for line in resp.aiter_lines():
                    if line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                        continue
                    if line.strip() == "" and data_lines:
                        payload, data_lines = "\n".join(data_lines), []
                        try:
                            ev = json.loads(payload)
                        except json.JSONDecodeError:
                            continue
                        for item in (ev if isinstance(ev, list) else [ev]):
                            done = await self._handle_incoming(item, want_id)
                            if done is not None:
                                return done
                raise McpError("串流結束但沒有收到回應")
            data = json.loads((await resp.aread()).decode("utf-8", "replace") or "{}")
            for item in (data if isinstance(data, list) else [data]):
                done = await self._handle_incoming(item, want_id)
                if done is not None:
                    return done
            raise McpError("回應中沒有對應的結果")

    async def _handle_incoming(self, item: Dict[str, Any], want_id: Optional[int]) -> Optional[Dict[str, Any]]:
        if "id" in item and ("result" in item or "error" in item) and item.get("id") == want_id:
            if "error" in item:
                err = item["error"] or {}
                raise McpError(f"{err.get('code')}: {err.get('message')}")
            return item.get("result") or {}
        if "id" in item and "method" in item:   # 伺服器在串流中反問（ping、roots/list）
            asyncio.create_task(self._answer_server_request(item))
        elif item.get("method") == "notifications/tools/list_changed":
            asyncio.create_task(self.refresh_tools())
        return None

    async def _send(self, msg: Dict[str, Any]) -> None:
        await self._post(msg, None, 30.0)

    async def request(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = CALL_TIMEOUT):
        self._next_id += 1
        rid = self._next_id
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        try:
            try:
                return await asyncio.wait_for(self._post(msg, rid, timeout), timeout + 5)
            except _SessionExpired:
                # session 過期：重新初始化一次再重送
                self.session_id = None
                await self.request("initialize", {
                    "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                    "clientInfo": {"name": "syntra-agent", "version": "1.0"}}, timeout=START_TIMEOUT)
                await self.notify("notifications/initialized")
                return await asyncio.wait_for(self._post(msg, rid, timeout), timeout + 5)
        except (McpError, asyncio.TimeoutError):
            raise
        except Exception as e:
            if self.state == "READY":
                self.state, self.error = "FAILED", f"連線中斷：{type(e).__name__}: {e}"
            raise McpError(f"連線失敗：{type(e).__name__}: {e}")


class _SessionExpired(Exception):
    pass


def make_server(cfg: Dict[str, Any], cwd: Path) -> McpServer:
    """有 url 沒有 command 的是遠端 Streamable HTTP 伺服器，其餘是本機 stdio 子行程。"""
    return McpHttpServer(cfg, cwd) if cfg.get("url") and not cfg.get("command") else McpServer(cfg, cwd)


class McpManager:
    PREFIX = "mcp__"

    def __init__(self, config_path: Optional[Path] = None, cwd: Optional[Path] = None):
        from core.user_data_vault import user_vault
        base = Path(__file__).resolve().parent.parent
        self.config_path = Path(config_path) if config_path is not None else user_vault.mcp_servers_file
        self._legacy_config_path = base / "data" / "mcp_servers.json"
        self.cwd = cwd or base
        self.servers: Dict[str, McpServer] = {}
        self._tool_map: Dict[str, Tuple[McpServer, Dict[str, Any]]] = {}
        self._warm_task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------ 設定 / 暖機
    def _load_config(self) -> List[Dict[str, Any]]:
        target = self.config_path if self.config_path.exists() else getattr(self, "_legacy_config_path", self.config_path)
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            return [s for s in data if s.get("enabled", True) and (s.get("command") or s.get("url"))]
        except Exception:
            return []

    async def warm_up(self) -> None:
        """啟動所有 enabled 伺服器（並行）。重複呼叫只會跑一次。"""
        if self._warm_task is None:
            self._warm_task = asyncio.ensure_future(self._start_all())
        await asyncio.shield(self._warm_task)

    def ensure_warming(self) -> None:
        if self._warm_task is None:
            try:
                self._warm_task = asyncio.ensure_future(self._start_all())
            except RuntimeError:
                pass

    async def _start_all(self) -> None:
        for cfg in self._load_config():
            sid = _NAME_OK.sub("_", str(cfg.get("id") or cfg.get("name")))
            self.servers[sid] = make_server(dict(cfg, id=sid), self.cwd)
        await asyncio.gather(*(s.start() for s in self.servers.values()), return_exceptions=True)
        self._rebuild_map()

    def _rebuild_map(self) -> None:
        self._tool_map.clear()
        for s in self.servers.values():
            if s.state != "READY":
                continue
            for t in s.tools:
                name = (self.PREFIX + s.id + "__" + _NAME_OK.sub("_", t.get("name", "")))[:64]
                self._tool_map[name] = (s, t)

    # ------------------------------------------------------------------ 給 agent 用
    def ready_specs(self) -> List[Dict[str, Any]]:
        """目前已就緒的 MCP 工具規格（中性格式）。不會等待；掛掉的伺服器在背景依退避間隔自動重連。"""
        self._schedule_reconnects()
        self._rebuild_map()
        specs = []
        for name, (s, t) in self._tool_map.items():
            schema = t.get("inputSchema") or {"type": "object", "properties": {}}
            if schema.get("type") != "object":
                schema = {"type": "object", "properties": {}}
            desc = f"[MCP · {s.name}] " + (t.get("description") or t.get("title") or t.get("name", ""))
            specs.append({"name": name, "description": desc[:900], "parameters": schema})
        return specs

    def _schedule_reconnects(self) -> None:
        for s in self.servers.values():
            if s.state == "FAILED" and s.was_ready:
                try:
                    asyncio.ensure_future(s.ensure_alive())
                except RuntimeError:
                    pass

    def _server_for_tool_name(self, name: str) -> Optional[McpServer]:
        rest = name[len(self.PREFIX):] if name.startswith(self.PREFIX) else ""
        for sid in sorted(self.servers, key=len, reverse=True):
            if rest.startswith(sid + "__"):
                return self.servers[sid]
        return None

    def is_mcp_tool(self, name: str) -> bool:
        return name.startswith(self.PREFIX)

    def is_read_only(self, name: str) -> bool:
        entry = self._tool_map.get(name)
        return bool(entry and (entry[1].get("annotations") or {}).get("readOnlyHint"))

    def is_destructive(self, name: str) -> bool:
        entry = self._tool_map.get(name)
        if not entry:
            return True
        ann = entry[1].get("annotations") or {}
        if ann.get("readOnlyHint"):
            return False
        if "destructiveHint" in ann:
            return bool(ann["destructiveHint"])
        return bool(re.search(r"write|edit|delete|remove|move|rename|create|upload|send|post|update|set|kill|exec|run|commit|push",
                              entry[1].get("name", ""), re.I))

    async def call(self, name: str, args: Dict[str, Any]) -> Tuple[str, Optional[str]]:
        entry = self._tool_map.get(name)
        server = entry[0] if entry else self._server_for_tool_name(name)
        if server is not None and server.state != "READY":
            await server.ensure_alive()          # 掛掉的伺服器先自動重連
            self._rebuild_map()
            entry = self._tool_map.get(name)
        if not entry:
            why = f"：{server.error}" if server is not None and server.error else "（伺服器可能已停止）"
            return f"❌ 找不到 MCP 工具：{name}{why}", None
        server, tool = entry
        if server.state != "READY":
            return f"❌ MCP 伺服器「{server.name}」目前不可用：{server.error}", None
        for attempt in range(2):
            try:
                return await server.call_tool(tool["name"], args)
            except asyncio.TimeoutError:
                return f"❌ MCP 工具逾時（>{CALL_TIMEOUT:.0f} 秒）：{name}", None
            except McpError as e:
                # 呼叫途中伺服器掛掉 → 重連後重試一次（只重試唯讀工具，避免重複執行有副作用的操作）
                if attempt == 0 and server.state != "READY" and self.is_read_only(name):
                    server._last_attempt = 0.0
                    if await server.ensure_alive():
                        self._rebuild_map()
                        continue
                return f"❌ MCP 工具錯誤：{e}", None
        return f"❌ MCP 工具錯誤：{name}", None

    def status(self) -> List[Dict[str, Any]]:
        return [{"id": s.id, "name": s.name, "state": s.state, "error": s.error,
                 "transport": "http" if isinstance(s, McpHttpServer) else "stdio", "reconnects": s.reconnects,
                 "tools": [t.get("name") for t in s.tools] if s.state == "READY" else []}
                for s in self.servers.values()]

    async def shutdown(self) -> None:
        await asyncio.gather(*(s.stop() for s in self.servers.values()), return_exceptions=True)


# 全域單例
mcp_manager = McpManager()
