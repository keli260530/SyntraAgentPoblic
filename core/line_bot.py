# -*- coding: utf-8 -*-
"""
LINE 雙向遠端（和 Discord／Telegram 一樣）：在 LINE 私訊你的官方帳號，就能跟 Syntra 對話、交代任務、傳檔案給它。

和 Telegram 不同的地方：LINE 是「收到訊息後主動連到你的電腦」（Webhook），所以電腦需要一個網路上找得到的網址。
- 本機只在 127.0.0.1 開一個小伺服器（預設 8766 埠），不對區網開放。
- 自動通道：電腦有裝 cloudflared（Cloudflare Tunnel，免費、不用註冊）時，Syntra 會自己開一條臨時通道，
  拿到 https://xxxx.trycloudflare.com 網址後，用 LINE API 自動把 Webhook 網址設好（網址每次重開都會變，所以每次都自動設）。
  沒裝時狀態會告訴使用者怎麼裝：winget install --id Cloudflare.cloudflared
  也可以自己填固定的公開網址（自己的網域／其他通道服務）。
- 每個請求都驗 LINE 的簽章（X-Line-Signature＝Channel secret 對內文做 HMAC-SHA256），對不上就拒絕。
- 只接受一對一聊天；只有白名單裡的 LINE 使用者 ID 能下指令。白名單空白時一律不接受，只回覆對方的 ID 讓本人加進設定。
- 回覆優先用 reply（免費、不算推播則數）；任務做太久 reply token 過期才改用 push（會算每月免費則數）。
- LINE 不能傳一般檔案（只能傳文字和公開網址的圖片），所以做好的檔案會告訴使用者存在電腦哪裡。

設定（settings.json 的 line）：enabled、channel_secret、access_token、allowed_user_ids、port、
public_url（自己填的固定網址，可空白）、auto_tunnel（預設開）、notify_on_security。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

API = "https://api.line.me/v2/bot"
DATA_API = "https://api-data.line.me/v2/bot"
DEFAULT_PORT = 8766
WEBHOOK_PATH = "/line/webhook"
MAX_BODY = 1_000_000
MAX_TEXT = 4800            # LINE 一則文字上限 5000 字
MAX_MSGS = 5               # 一次 reply／push 最多 5 則
MAX_DOWNLOAD = 25 * 1024 * 1024
REPLY_WINDOW = 50.0        # reply token 要在大約 1 分鐘內用掉；超過就改用 push
_TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
INSTALL_HINT = "winget install --id Cloudflare.cloudflared"


def _ids(raw: Any) -> List[str]:
    if isinstance(raw, str):
        raw = raw.replace("，", ",").split(",")
    return [str(x).strip() for x in (raw or []) if str(x).strip()]


def verify_signature(secret: str, body: bytes, signature: str) -> bool:
    """LINE 簽章：base64(HMAC-SHA256(channel secret, 原始內文))。"""
    if not secret or not signature:
        return False
    mac = base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()).decode("ascii")
    return hmac.compare_digest(mac, signature.strip())


def chunks(text: str, size: int = MAX_TEXT) -> List[str]:
    text = text or ""
    out: List[str] = []
    while text:
        if len(text) <= size:
            out.append(text)
            break
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return out or [""]


def _received_dir() -> Path:
    try:
        from core.runtime_paths import user_data_root
        d = user_data_root() / "遠端收到的檔案"
    except Exception:
        d = Path.home() / "Documents" / "Syntra" / "遠端收到的檔案"
    d.mkdir(parents=True, exist_ok=True)
    return d


def find_cloudflared() -> str:
    """找 cloudflared：PATH → winget／安裝程式常見位置。找不到回空字串。"""
    hit = shutil.which("cloudflared")
    if hit:
        return hit
    cands = []
    for env in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env)
        if base:
            cands.append(Path(base) / "cloudflared" / "cloudflared.exe")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        cands.append(Path(local) / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe")
        pk = Path(local) / "Microsoft" / "WinGet" / "Packages"
        if pk.is_dir():
            cands.extend(pk.glob("Cloudflare.cloudflared*/cloudflared*.exe"))
    for c in cands:
        if c.is_file():
            return str(c)
    return ""


class _QuietHTTPServer:
    """只在 127.0.0.1 監聽的小伺服器（獨占連接埠，別的程式搶不走）。"""

    @staticmethod
    def make(port: int, handler_cls):
        from core.webhook_server import _ExclusiveHTTPServer
        return _ExclusiveHTTPServer(("127.0.0.1", port), handler_cls)


class LineBridge:
    files_supported = False     # LINE 不能傳一般檔案（remote_channels 會跟 AI 說清楚）

    def __init__(self, settings_manager, security_guard, agent_brain, supervisor=None,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.settings_manager = settings_manager
        self.security_guard = security_guard
        self.agent_brain = agent_brain
        self.supervisor = supervisor
        self._transport = transport
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._httpd = None
        self._thread: Optional[threading.Thread] = None
        self._tunnel: Optional[subprocess.Popen] = None
        self._tunnel_try = 0.0
        self.public_url = ""
        self.address: Tuple[str, int] = ("", 0)
        self._busy: set = set()
        self._ui_broadcast_cb: Optional[Callable] = None
        self.status: Dict[str, Any] = {"state": "off", "detail": ""}
        try:
            security_guard.register_approval_callback(self._on_ticket)
        except Exception:
            pass
        try:
            from core import remote_channels
            remote_channels.register("line", self)
        except Exception:
            pass

    # ── 設定 ──────────────────────────────────────────────────────────────
    def cfg(self) -> Dict[str, Any]:
        return (self.settings_manager.get_raw() or {}).get("line") or {}

    def enabled(self) -> bool:
        c = self.cfg()
        return bool(c.get("enabled")) and bool(str(c.get("channel_secret") or "").strip()) \
            and bool(str(c.get("access_token") or "").strip())

    def allowed(self, uid: Any) -> bool:
        return str(uid) in _ids(self.cfg().get("allowed_user_ids"))

    def set_ui_broadcast_callback(self, cb: Callable) -> None:
        self._ui_broadcast_cb = cb

    def _set_status(self, state: str, detail: str) -> None:
        if self.status.get("state") != state or self.status.get("detail") != detail:
            print(f"[line] {detail}", flush=True)
        self.status = {"state": state, "detail": detail, "since": time.time()}

    # ── 生命週期 ───────────────────────────────────────────────────────────
    def running(self) -> bool:
        return self._httpd is not None

    def start(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> bool:
        """啟動本機伺服器＋通道。沒啟用或已在跑就不做事。"""
        if not self.enabled():
            if self.running():
                self.stop()
            self._set_status("off", "沒有啟用，或還沒填 Channel secret／Channel access token")
            return False
        if self.running():
            return False
        self.loop = loop or asyncio.get_running_loop()
        c = self.cfg()
        port = int(c.get("port", DEFAULT_PORT) if c.get("port") is not None else DEFAULT_PORT)   # 0＝隨機（測試用）
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "Syntra"
            sys_version = ""

            def log_message(self, *a):
                pass

            def _reply(self, code: int, obj: Dict[str, Any]) -> None:
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    n = -1
                if n < 0 or n > MAX_BODY:
                    return self._reply(413, {"ok": False})
                body = self.rfile.read(n) if n else b""
                code, obj = bridge.handle_webhook(self.path, {k.lower(): v for k, v in self.headers.items()}, body)
                self._reply(code, obj)

            def do_GET(self):
                self._reply(200 if self.path.split("?")[0] == WEBHOOK_PATH else 404,
                            {"ok": True, "service": "Syntra LINE"})

        try:
            self._httpd = _QuietHTTPServer.make(port, Handler)
        except OSError as e:
            self._httpd = None
            self._set_status("error", f"本機連接埠 {port} 被占用（{e}）：到設定換一個連接埠")
            return False
        self.address = self._httpd.server_address[:2]
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="SyntraLINE", daemon=True)
        self._thread.start()
        manual = str(c.get("public_url") or "").strip().rstrip("/")
        if manual:
            asyncio.run_coroutine_threadsafe(self._use_public_url(manual), self.loop)
        elif c.get("auto_tunnel", True):
            threading.Thread(target=self._start_tunnel, name="SyntraLINETunnel", daemon=True).start()
        else:
            self._set_status("waiting", "已在本機待命；請自己準備公開網址，填到 LINE 後台的 Webhook URL")
        return True

    def stop(self) -> None:
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
        self._httpd = None
        self._stop_tunnel()
        self.public_url = ""
        self._set_status("off", "已停止")

    def sync(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        """設定存檔後呼叫：依目前設定開或關（換了連接埠／網址就重開）。"""
        want = self.enabled()
        port = self.cfg().get("port")
        moved = bool(port) and int(port) != self.address[1]     # 使用者換了連接埠
        if self.running() and (not want or moved):
            self.stop()
        elif want and self.running():
            self._retry_tunnel()
        if want and not self.running():
            self.start(loop)

    # ── 通道（Cloudflare 臨時通道） ───────────────────────────────────────
    def _start_tunnel(self) -> None:
        self._tunnel_try = time.time()
        exe = find_cloudflared()
        if not exe:
            self._set_status("need_tunnel", "LINE 需要公開網址才能連到這台電腦。請先安裝免費的 Cloudflare Tunnel："
                                            f"{INSTALL_HINT}（裝好後重新儲存設定），或在設定填入自己的公開網址")
            return
        self._set_status("connecting", "正在開 Cloudflare 臨時通道…")
        try:
            self._tunnel = subprocess.Popen(
                [exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{self.address[1]}"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                creationflags=0x08000000 if os.name == "nt" else 0)   # CREATE_NO_WINDOW
        except OSError as e:
            self._set_status("error", f"開通道失敗：{e}")
            return
        deadline = time.time() + 60
        url = ""
        out = self._tunnel.stdout
        while out is not None and time.time() < deadline:
            line = out.readline()
            if not line:
                break
            m = _TUNNEL_URL_RE.search(line.decode("utf-8", "replace"))
            if m:
                url = m.group(0)
                break
        if not url:
            self._stop_tunnel()
            self._set_status("error", "Cloudflare 通道沒有給網址（可能是網路擋住了），等一下重新儲存設定再試")
            return
        # 通道的輸出要一直讀掉，不然緩衝區滿了 cloudflared 會卡住
        threading.Thread(target=lambda: [None for _ in iter(out.readline, b"")], daemon=True).start()
        if self.loop is not None:
            asyncio.run_coroutine_threadsafe(self._use_public_url(url), self.loop)

    def _retry_tunnel(self) -> None:
        """通道斷了（網路斷、cloudflared 被關）或使用者剛裝好 cloudflared：每分鐘最多重試一次。"""
        c = self.cfg()
        if str(c.get("public_url") or "").strip() or not c.get("auto_tunnel", True):
            return
        if self.status.get("state") == "connecting" or time.time() - self._tunnel_try < 60:
            return
        if self._tunnel is not None and self._tunnel.poll() is None:
            return
        threading.Thread(target=self._start_tunnel, name="SyntraLINETunnel", daemon=True).start()

    def _stop_tunnel(self) -> None:
        p, self._tunnel = self._tunnel, None
        if p is not None and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    async def _use_public_url(self, base: str) -> None:
        """把 Webhook 網址設到 LINE（不用使用者每次到後台改）。"""
        self.public_url = base.rstrip("/") + WEBHOOK_PATH
        r = await self.api("PUT", "/channel/webhook/endpoint", {"endpoint": self.public_url})
        if r.get("_status", 0) < 300:
            self._set_status("connected", f"已連線：LINE 會把訊息送到 {self.public_url}")
        elif r.get("_status") == 401:
            self._set_status("error", "LINE 拒絕：Channel access token 不對，請到 LINE Developers 重新發行後貼上")
        else:
            self._set_status("error", f"設定 Webhook 網址失敗（HTTP {r.get('_status')}）。可以手動把 "
                                      f"{self.public_url} 貼到 LINE Developers → Messaging API → Webhook URL")

    # ── LINE API ──────────────────────────────────────────────────────────
    def _client(self, timeout: float = 20.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self._transport, trust_env=True)

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {str(self.cfg().get('access_token') or '').strip()}"}

    async def api(self, method: str, path: str, data: Optional[Dict[str, Any]] = None,
                  base: str = API) -> Dict[str, Any]:
        try:
            async with self._client() as c:
                r = await c.request(method, base + path, json=data, headers=self._headers())
            try:
                body = r.json() if r.content else {}
            except ValueError:
                body = {}
            if not isinstance(body, dict):
                body = {"data": body}
            body["_status"] = r.status_code
            if r.status_code == 429:
                self._set_status(self.status.get("state", "connected"),
                                 "LINE 本月的推播則數用完了（免費方案有上限）；回覆訊息不受影響")
            return body
        except Exception as e:
            return {"_status": 0, "message": type(e).__name__}

    def _clean(self, text: str) -> str:
        try:
            from .math_text import render as _render_math   # LINE 不排版 LaTeX
            text = _render_math(text or "")
        except Exception:
            pass
        try:
            return self.security_guard.sanitize_secrets(text or "")
        except Exception:
            return text or ""

    def _messages(self, text: str, quick: Optional[List[Tuple[str, str]]] = None) -> List[Dict[str, Any]]:
        parts = chunks(self._clean(text))
        if len(parts) > MAX_MSGS:      # 超過 5 則：最後一則註明被截斷
            parts = parts[:MAX_MSGS]
            parts[-1] = parts[-1][: MAX_TEXT - 40] + "\n…（太長了，完整內容在電腦上的 Syntra）"
        msgs: List[Dict[str, Any]] = [{"type": "text", "text": p} for p in parts]
        if quick:
            msgs[-1]["quickReply"] = {"items": [{"type": "action", "action": {"type": "message", "label": lb[:20],
                                                                                "text": tx}} for lb, tx in quick]}
        return msgs

    async def reply(self, reply_token: str, text: str, quick=None) -> bool:
        r = await self.api("POST", "/message/reply", {"replyToken": reply_token, "messages": self._messages(text, quick)})
        return r.get("_status", 0) < 300

    async def push(self, user_id: str, text: str, quick=None) -> bool:
        r = await self.api("POST", "/message/push", {"to": user_id, "messages": self._messages(text, quick)})
        return r.get("_status", 0) < 300

    async def respond(self, user_id: str, reply_token: str, started: float, text: str, quick=None) -> bool:
        """在 reply token 還有效時用 reply（免費），否則 push。"""
        if reply_token and time.monotonic() - started < REPLY_WINDOW:
            if await self.reply(reply_token, text, quick):
                return True
        return await self.push(user_id, text, quick)

    async def broadcast(self, text: str, quick=None) -> bool:
        if not self.enabled():
            return False
        sent = False
        for uid in _ids(self.cfg().get("allowed_user_ids")):
            sent = await self.push(uid, text, quick) or sent
        return sent

    async def send_notification(self, content: str = "", files: Optional[List[str]] = None, **_kw) -> bool:
        return await self.send_file_batch(content, files or [])

    async def send_file_batch(self, message: str, files: List[str]) -> bool:
        text = message or ""
        if files:
            names = "\n".join(f"・{Path(f).name}（在電腦：{f}）" for f in files)
            text += ("\n\n📎 做好的檔案：\n" + names +
                     "\nLINE 不能直接傳一般檔案；要在手機上拿檔案，可以改用 Discord 或 Telegram。")
        return await self.broadcast(text.strip() or "（Syntra 通知）")

    async def _show_loading(self, user_id: str) -> None:
        await self.api("POST", "/chat/loading/start", {"chatId": user_id, "loadingSeconds": 60})

    async def _download(self, message_id: str, name: str) -> str:
        try:
            async with self._client(120.0) as c:
                r = await c.get(f"{DATA_API}/message/{message_id}/content", headers=self._headers())
            if r.status_code != 200 or len(r.content) > MAX_DOWNLOAD:
                return ""
            safe = re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or f"line_{message_id}"
            dest = _received_dir() / safe
            k = 2
            while dest.exists():
                dest = dest.with_name(f"{Path(safe).stem}_{k}{Path(safe).suffix}")
                k += 1
            dest.write_bytes(r.content)
            return str(dest)
        except Exception:
            return ""

    # ── 批准卡 ────────────────────────────────────────────────────────────
    def _on_ticket(self, ticket: Dict[str, Any]):
        if not self.enabled() or not self.cfg().get("notify_on_security", True):
            return None
        return self.notify_security_ticket(ticket)

    async def notify_security_ticket(self, ticket: Dict[str, Any]) -> bool:
        tid = ticket.get("id", "")
        is_tx = bool(ticket.get("requires_pin"))
        head = "🚨 需要 PIN 碼的操作" if is_tx else "🛡️ 有操作等你批准"
        text = (f"{head}（{tid}）\n\n操作：{ticket.get('title', '')}\n原因：{ticket.get('reason', '')}\n\n"
                + (f"要放行請輸入：/pin {tid} 你的PIN碼（LINE 不能自動刪訊息，輸入後請自己收回）"
                   if is_tx else "點下面的按鈕，或輸入 /approve " + tid))
        quick = [("🛑 拒絕", f"/reject {tid}")] if is_tx else [("✅ 批准", f"/approve {tid}"), ("🛑 拒絕", f"/reject {tid}")]
        return await self.broadcast(text, quick)

    # ── 收訊息 ────────────────────────────────────────────────────────────
    def handle_webhook(self, path: str, headers: Dict[str, str], body: bytes) -> Tuple[int, Dict[str, Any]]:
        """在伺服器執行緒裡跑：驗簽章、把事件丟回主事件迴圈，馬上回 200（LINE 要求很快回應）。"""
        if path.split("?")[0] != WEBHOOK_PATH:
            return 404, {"ok": False}
        if not self.enabled():
            return 503, {"ok": False}
        if not verify_signature(str(self.cfg().get("channel_secret") or "").strip(), body,
                                headers.get("x-line-signature", "")):
            return 401, {"ok": False, "error": "bad signature"}
        try:
            events = (json.loads(body.decode("utf-8")) or {}).get("events") or []
        except Exception:
            return 400, {"ok": False}
        for ev in events:          # LINE 後台按「驗證」時 events 是空的
            if self.loop is not None:
                asyncio.run_coroutine_threadsafe(self._safe(self.handle_event(ev)), self.loop)
        return 200, {"ok": True}

    async def _safe(self, coro) -> None:
        try:
            await coro
        except Exception as e:
            print(f"[line] 處理訊息出錯：{type(e).__name__}: {e}", flush=True)

    HELP = ("直接打字＝跟 Syntra 對話或交代任務（也可以傳檔案或照片給它）。\n"
            "/approve 工單、/reject 工單：批准或拒絕\n/pin 工單 PIN：需要 PIN 的操作\n/stop：緊急停止所有操作\n"
            "/status：看現在在做什麼")

    async def handle_event(self, ev: Dict[str, Any]) -> None:
        started = time.monotonic()
        if ev.get("type") != "message" or ev.get("mode", "active") != "active":
            return
        src = ev.get("source") or {}
        token = str(ev.get("replyToken") or "")
        if src.get("type") != "user":      # 群組／多人聊天室不接受指令（別人也看得到、也能下指令）
            return
        uid = str(src.get("userId") or "")
        msg = ev.get("message") or {}
        mtype = msg.get("type")
        text = str(msg.get("text") or "").strip() if mtype == "text" else ""
        has_file = mtype in ("file", "image", "video", "audio")
        if not uid or (not text and not has_file):
            return
        if not self.allowed(uid):
            await self.reply(token, f"⛔ 這個帳號還沒有授權遠端操控，所以沒有執行。\n你的 LINE 使用者 ID 是：\n{uid}\n"
                                    "如果是你本人，請到 Syntra 設定 → 遠端 → LINE，貼到「允許的使用者 ID」。")
            return
        low = text.lower()
        cmd, _, _rest = low.partition(" ")
        if cmd in ("/help", "help", "說明", "/start"):
            await self.reply(token, self.HELP)
            return
        if cmd == "/status":
            busy = "正在處理任務" if uid in self._busy else "目前沒有在跑的任務"
            await self.reply(token, f"🟢 Syntra 在線上｜{busy}")
            return
        if cmd == "/pin":
            parts = text.split()
            if len(parts) >= 3:
                _, out = self.security_guard.resolve_approval(parts[1], approved=True, pin_code=parts[2],
                                                              source="LINE PIN")
                out = str(out) + "\n⚠️ LINE 不能自動刪訊息，請長按剛剛含 PIN 的訊息選「收回」。"
            else:
                out = "用法：/pin 工單ID PIN碼"
            await self.reply(token, out)
            return
        if cmd in ("/approve", "/reject"):
            tid = text.split(maxsplit=1)[1].strip() if " " in text else ""
            if not tid:
                await self.reply(token, f"用法：{cmd} 工單ID")
                return
            _, out = self.security_guard.resolve_approval(tid, approved=(cmd == "/approve"), source="LINE Command")
            await self.reply(token, str(out))
            return
        if cmd in ("/stop", "/kill"):
            self.security_guard.emergency_stop_triggered = True
            try:
                if self.supervisor:
                    self.supervisor.stop_supervision("LINE /stop 緊急停止")
            except Exception:
                pass
            await self.reply(token, "🛑 已緊急停止，所有桌面操作暫停。要恢復請回到電腦上解除。")
            return
        if uid in self._busy:
            await self.reply(token, "⏳ 上一個任務還在進行中，完成後再傳新的；要中止請輸入 /stop。")
            return
        self._busy.add(uid)
        try:
            task = text
            if has_file:
                ext = {"image": ".jpg", "video": ".mp4", "audio": ".m4a"}.get(mtype, "")
                saved = await self._download(str(msg.get("id") or ""), str(msg.get("fileName") or f"line_{msg.get('id')}{ext}"))
                if not saved:
                    await self.push(uid, "⚠️ 檔案沒有收到（可能太大或已過期），請改傳小一點的檔案。")
                task = "我傳了檔案給你，請看一下內容並告訴我重點。" + (f"\n\n（使用者附上的檔案已存到：{saved}）" if saved else "")
            if self._ui_broadcast_cb:
                await self._ui_broadcast_cb({"type": "LINE_USER_MSG", "content": task})
            await self._show_loading(uid)
            res = await self.agent_brain.run_chat_turn(
                session_id=f"line_{uid}",
                user_message=("[來自使用者 LINE 遠端訊息；使用者不在電腦前。LINE 不能傳一般檔案，"
                              f"做出來的檔案請告訴他存在電腦哪裡]: {task}"))
            out = str(res.get("reply") or "已完成。")
            await self.respond(uid, token, started, out)
            if self._ui_broadcast_cb:
                await self._ui_broadcast_cb({"type": "LINE_AGENT_REPLY", "reply": out,
                                             "model_used": res.get("model_used", "")})
        finally:
            self._busy.discard(uid)
