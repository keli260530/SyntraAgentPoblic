import asyncio
import base64
import contextvars
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
import httpx
import websockets

MAX_MSG = 1900                 # Discord 單則上限 2000 字，留一點給前綴
MAX_UPLOAD = 24 * 1024 * 1024  # 一般伺服器上傳上限 25MB
# 這些關閉代碼代表「設定錯了」，一直重連沒有用、還會被 Discord 限制登入次數：停下來告訴使用者怎麼修
FATAL_CLOSE = {
    4004: "Bot Token 錯誤或已失效：請到 Discord Developer Portal → Bot → Reset Token，貼到設定裡",
    4010: "分片設定錯誤", 4011: "這個 Bot 加入的伺服器太多，需要分片",
    4012: "Gateway 版本錯誤", 4013: "Intents 設定錯誤",
    4014: "沒有開啟 Message Content Intent：Discord Developer Portal → 你的應用程式 → Bot → "
          "Privileged Gateway Intents → 打開「MESSAGE CONTENT INTENT」後存檔",
}
_ATTACH_HOSTS = ("cdn.discordapp.com", "media.discordapp.net")


def chunks(text: str, size: int = MAX_MSG) -> List[str]:
    """長訊息切成多則：盡量在換行切，不切斷程式碼區塊的開頭結尾。"""
    text = text or ""
    out: List[str] = []
    while text:
        if len(text) <= size:
            out.append(text)
            break
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        part, text = text[:cut], text[cut:].lstrip("\n")
        if part.count("```") % 2 == 1:     # 程式碼區塊被切開：這則補結尾、下一則補開頭
            part += "\n```"
            text = "```\n" + text
        out.append(part)
    return out or [""]


def _received_dir() -> Path:
    try:
        from core.runtime_paths import user_data_root
        d = user_data_root() / "遠端收到的檔案"
    except Exception:
        d = Path.home() / "Documents" / "Syntra" / "遠端收到的檔案"
    d.mkdir(parents=True, exist_ok=True)
    return d


# 正在處理的這則訊息是從哪個頻道（或私訊）來的：處理期間送出的回覆、檔案、批准按鈕都回到同一個地方
_REPLY_CHANNEL: contextvars.ContextVar[str] = contextvars.ContextVar("discord_reply_channel", default="")


class DiscordBotBridge:
    """
    雙向 Discord Bot 遠端互動與通知中心 (原生支援 Discord Gateway v10 WebSocket + REST API + Webhook)：
    1. 即時推播：上網透明通報、AI 寫程式監督進度/熔斷警報、高風險與交易攔截工單（附帶遮罩後截圖）。
    2. 雙向互動按鈕與指令：
       - 直接在手機/電腦 Discord 點擊按鈕「✅ 批准放行」、「🛑 拒絕攔截」、「▶️ 恢復監督重試」。
       - 涉及金流交易時，可在 Discord 輸入 `!pin <工單ID> <安全PIN碼>` 完成二次驗證放行（訊息會盡量立刻刪掉）。
       - 在打遊戲或離開座位時，直接在 Discord 頻道打字下達新任務給 Agent；可以附檔案（Agent 會拿到檔案路徑）。
       - `!help` 指令說明、`!status` 看 Syntra 現在在做什麼。
    3. 穩定性：斷線自動重連（Discord 要求重連、Session 失效都會處理）、設定錯誤（Token／Intent）會停下並說明怎麼修、
       長回覆自動分則、被限速會等一下再送、同一頻道一次只跑一個任務。
    """

    DISCORD_API_BASE = "https://discord.com/api/v10"
    GATEWAY_URL = "wss://gateway.discord.gg/?v=10&encoding=json"

    def __init__(self, settings_manager, security_guard, supervisor, agent_brain,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.settings_manager = settings_manager
        self.security_guard = security_guard
        self.supervisor = supervisor
        self.agent_brain = agent_brain
        self._transport = transport

        self._ws_task: Optional[asyncio.Task] = None
        self._running = False
        self._bot_user_id: Optional[str] = None
        self._ui_broadcast_cb: Optional[Callable] = None
        self._seq: Optional[int] = None
        self._busy: Dict[str, str] = {}          # 頻道 → 正在跑的任務
        self.status: Dict[str, Any] = {"state": "off", "detail": "", "since": time.time()}
        self._fatal_token = ""                   # 因為設定錯誤停下時的 token（換了 token 才再試）
        self._dm_channels: Dict[str, str] = {}   # 使用者 ID → 和他的私訊頻道 ID
        try:
            from core import remote_channels
            remote_channels.register("discord", self)
        except Exception:
            pass

    def set_ui_broadcast_callback(self, cb: Callable):
        self._ui_broadcast_cb = cb

    def start(self):
        if self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
        self._running = True
        self._ws_task = asyncio.create_task(self._gateway_loop())

    def stop(self):
        self._running = False
        if self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
        self._set_status("off")

    def _set_status(self, state: str, detail: str = "") -> None:
        if self.status.get("state") != state or self.status.get("detail") != detail:
            self.status = {"state": state, "detail": detail, "since": time.time()}
            if state == "error":
                print(f"[discord] {detail}", flush=True)

    def _get_cfg(self) -> Dict[str, Any]:
        return self.settings_manager.get_raw().get("discord", {})

    def enabled(self) -> bool:
        c = self._get_cfg()
        return bool(c.get("enabled")) and bool((c.get("bot_token") or c.get("webhook_url") or "").strip())

    def _client(self, timeout: float = 15.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self._transport)

    async def _post(self, client: httpx.AsyncClient, url: str, **kw) -> Optional[httpx.Response]:
        """送出；被限速（429）就照 Discord 給的秒數等一下再送一次。"""
        for _ in range(3):
            resp = await client.post(url, **kw)
            if resp.status_code != 429:
                return resp
            try:
                wait = float(resp.json().get("retry_after", 1.0))
            except Exception:
                wait = 1.0
            await asyncio.sleep(min(max(wait, 0.2), 10.0))
        return resp

    def _sanitize(self, text: str) -> str:
        try:
            return self.security_guard.sanitize_secrets(text or "")
        except Exception:
            return text or ""

    async def send_notification(
        self,
        content: str,
        embed: Optional[Dict[str, Any]] = None,
        components: Optional[list] = None,
        screenshot_b64: Optional[str] = None,
        files: Optional[List[str]] = None,
    ) -> bool:
        cfg = self._get_cfg()
        if not cfg.get("enabled", False):
            return False

        # ▼ 嚴密資安過濾：所有推播至 Discord 的訊息均強制進行金鑰脫敏
        content = self._sanitize(content)
        if embed:
            if "description" in embed and isinstance(embed["description"], str):
                embed["description"] = self._sanitize(embed["description"])
            if "title" in embed and isinstance(embed["title"], str):
                embed["title"] = self._sanitize(embed["title"])
            for f in embed.get("fields", []):
                if "value" in f and isinstance(f["value"], str):
                    f["value"] = self._sanitize(f["value"])

        bot_token = (cfg.get("bot_token") or "").strip()
        # 回覆訊息：回到使用者傳來的地方（頻道或私訊）；主動通知：設定的頻道，沒設頻道就私訊主人
        channel_id = _REPLY_CHANNEL.get() or (cfg.get("channel_id") or "").strip()
        webhook_url = (cfg.get("webhook_url") or "").strip()
        if bot_token and not channel_id and not webhook_url:
            channel_id = await self._owner_dm_channel(bot_token)
        if bot_token and channel_id:
            url = f"{self.DISCORD_API_BASE}/channels/{channel_id}/messages"
            headers = {"Authorization": f"Bot {bot_token}"}
        elif webhook_url:
            url, headers = webhook_url, {}
            components = None          # Webhook 不支援互動按鈕
        else:
            return False

        parts = chunks(content) if content else [""]
        attach: List[tuple] = []
        if screenshot_b64:
            try:
                attach.append(("screenshot.jpg", base64.b64decode(screenshot_b64), "image/jpeg"))
            except Exception:
                pass
        for fp in files or []:
            try:
                p = Path(fp)
                if p.is_file() and p.stat().st_size <= MAX_UPLOAD:
                    attach.append((p.name, p.read_bytes(), "application/octet-stream"))
            except OSError:
                pass
        ok = True
        try:
            async with self._client() as client:
                for i, text in enumerate(parts):
                    last = i == len(parts) - 1
                    payload: Dict[str, Any] = {"content": text}
                    if last and embed:
                        payload["embeds"] = [embed]
                    if last and components:
                        payload["components"] = components
                    if not payload["content"] and not payload.get("embeds") and not (last and attach):
                        continue
                    if last and attach:
                        payload["attachments"] = [{"id": k, "filename": n} for k, (n, _b, _t) in enumerate(attach)]
                        mp = {f"files[{k}]": (n, b, t) for k, (n, b, t) in enumerate(attach)}
                        resp = await self._post(client, url, headers=headers,
                                                data={"payload_json": json.dumps(payload, ensure_ascii=False)}, files=mp)
                    else:
                        resp = await self._post(client, url, headers={**headers, "Content-Type": "application/json"},
                                                json=payload)
                    ok = ok and resp is not None and resp.status_code < 300
                    if resp is not None and resp.status_code in (401, 403, 404):
                        self._set_status("error", f"送訊息失敗（HTTP {resp.status_code}）：檢查 Bot Token、頻道 ID，"
                                                  "以及 Bot 在這個頻道有沒有「傳送訊息／附加檔案」權限")
                        return False
        except Exception as e:
            print(f"[discord] 送訊息失敗：{type(e).__name__}: {e}", flush=True)
            return False
        return ok

    async def _owner_dm_channel(self, bot_token: str) -> str:
        """沒有設定頻道時，主動通知改用私訊傳給白名單裡的第一位（通常就是電腦主人）。"""
        users = self._allowed_users()
        if not users:
            return ""
        uid = users[0]
        if uid in self._dm_channels:
            return self._dm_channels[uid]
        try:
            async with self._client() as client:
                r = await self._post(client, f"{self.DISCORD_API_BASE}/users/@me/channels",
                                     headers={"Authorization": f"Bot {bot_token}", "Content-Type": "application/json"},
                                     json={"recipient_id": uid})
            if r is not None and r.status_code < 300:
                cid = str((r.json() or {}).get("id") or "")
                if cid:
                    self._dm_channels[uid] = cid
                return cid
        except Exception as e:
            print(f"[discord] 開私訊失敗：{type(e).__name__}: {e}", flush=True)
        return ""

    async def send_file(self, path: str, message: str = "") -> bool:
        return await self.send_notification(content=message or f"📎 {Path(path).name}", files=[path])


    async def notify_security_ticket(self, ticket: Dict[str, Any]):
        cfg = self._get_cfg()
        if not cfg.get("notify_on_security", True):
            return

        tid = ticket["id"]
        is_tx = ticket.get("requires_pin", False)
        color = 0xEF4444 if is_tx else 0xF59E0B
        badge = "🚨 【金流/交易攔截】需 PIN 碼二次確認" if is_tx else "🛡️ 【高風險操作攔截】待批准"

        embed = {
            "title": f"{badge} ({tid})",
            "description": (
                f"**操作項目**：{ticket['title']}\n"
                f"**攔截原因**：{ticket['reason']}\n\n"
                + (
                    f"🔐 **放行方式**：請在 Discord 直接輸入：\n`!pin {tid} 你的PIN碼`\n或點擊下方拒絕按鈕攔截。"
                    if is_tx
                    else "請直接點擊下方按鈕 **批准** 或 **拒絕**，或輸入 `!approve " + tid + "`"
                )
            ),
            "color": color,
        }

        buttons = []
        if not is_tx:
            buttons.append({
                "type": 2,
                "style": 3,  # Success Green
                "label": "✅ 批准執行",
                "custom_id": f"sec_approve:{tid}",
            })
        buttons.append({
            "type": 2,
            "style": 4,  # Danger Red
            "label": "🛑 拒絕並攔截",
            "custom_id": f"sec_reject:{tid}",
        })
        components = [{"type": 1, "components": buttons}]

        await self.send_notification(
            content=f"⚠️ **資安防護閘門觸發** (`{tid}`)",
            embed=embed,
            components=components,
            screenshot_b64=ticket.get("screenshot_b64"),
        )

    async def notify_web_activity(self, record: Dict[str, Any]):
        cfg = self._get_cfg()
        if not cfg.get("notify_on_web", True):
            return
        embed = {
            "title": f"🌐 上網內容透明回報：{record.get('title', '')[:80]}",
            "url": record.get("url", ""),
            "description": (
                f"**連線目的**：{record.get('purpose', '')}\n"
                f"**網址**：{record.get('url', '')}\n"
                f"**內容重點摘要**：\n{record.get('summary', '')[:600]}"
            ),
            "color": 0x38BDF8,
        }
        await self.send_notification(content="", embed=embed)

    async def notify_supervisor_event(self, entry: Dict[str, Any]):
        cfg = self._get_cfg()
        if not cfg.get("notify_on_supervision", True):
            return
        ev = entry.get("event", "")
        if ev not in (
            "SUPERVISION_COMPLETED",
            "SUPERVISION_CIRCUIT_BREAK",
            "SUPERVISION_FEEDBACK_SENT",
            "SUPERVISION_DEFERRED_DND",
        ):
            return

        color = 0x22C55E if ev == "SUPERVISION_COMPLETED" else (0xEF4444 if ev == "SUPERVISION_CIRCUIT_BREAK" else 0x818CF8)
        components = None
        if ev == "SUPERVISION_CIRCUIT_BREAK":
            components = [
                {
                    "type": 1,
                    "components": [
                        {
                            "type": 2,
                            "style": 1,
                            "label": "▶️ 重置熔斷並繼續重試 3 次",
                            "custom_id": "sup_resume",
                        },
                        {
                            "type": 2,
                            "style": 4,
                            "label": "⏹️ 停止監督",
                            "custom_id": "sup_stop",
                        },
                    ],
                }
            ]

        embed = {
            "title": f"🔭 AI 寫程式監督回報 ({ev})",
            "description": entry.get("message", ""),
            "color": color,
        }
        await self.send_notification(
            content="",
            embed=embed,
            components=components,
            screenshot_b64=entry.get("screenshot_b64"),
        )


    async def _gateway_loop(self):
        """原生 Discord Gateway v10 WebSocket 常駐連線：接收手機/遠端指令與按鈕互動。
        斷線自動重連（間隔逐步拉長到 60 秒）；Token／Intent 錯誤停下來等使用者改設定。"""
        backoff = 2.0
        while self._running:
            cfg = self._get_cfg()
            bot_token = (cfg.get("bot_token") or "").strip()
            target_channel = (cfg.get("channel_id") or "").strip()

            if not cfg.get("enabled") or not bot_token:
                self._set_status("off", "沒有啟用或沒有 Bot Token")
                await asyncio.sleep(5.0)
                continue
            if self._fatal_token and bot_token == self._fatal_token:
                await asyncio.sleep(10.0)     # 設定還沒改：不要一直重連（Discord 每天限制登入次數）
                continue
            self._fatal_token = ""
            self._set_status("connecting")
            try:
                async with websockets.connect(self.GATEWAY_URL, max_size=16 * 1024 * 1024) as ws:
                    hello = json.loads(await ws.recv())
                    heartbeat_interval = hello["d"]["heartbeat_interval"] / 1000.0
                    self._seq = None

                    # Identify (Intents: GUILDS=1 | GUILD_MESSAGES=512 | DIRECT_MESSAGES=4096 | MESSAGE_CONTENT=32768 -> 37377)
                    await ws.send(json.dumps({"op": 2, "d": {
                        "token": bot_token, "intents": 37377,
                        "properties": {"os": "windows", "browser": "syntra", "device": "syntra"}}}))

                    async def _heartbeat():
                        while self._running:
                            await asyncio.sleep(heartbeat_interval)
                            try:
                                await ws.send(json.dumps({"op": 1, "d": self._seq}))
                            except Exception:
                                break

                    hb_task = asyncio.create_task(_heartbeat())
                    try:
                        async for raw_msg in ws:
                            packet = json.loads(raw_msg)
                            op = packet.get("op")
                            t = packet.get("t")
                            d = packet.get("d") or {}
                            if packet.get("s") is not None:
                                self._seq = packet["s"]

                            if op == 1:              # Discord 要我們立刻送心跳
                                await ws.send(json.dumps({"op": 1, "d": self._seq}))
                            elif op == 7:            # Discord 要求重連
                                break
                            elif op == 9:            # Session 失效：等一下重新登入
                                await asyncio.sleep(2.0)
                                break
                            elif op == 11:
                                continue
                            elif t == "READY":
                                user_obj = d.get("user") or {}
                                self._bot_user_id = user_obj.get("id")
                                self._set_status("connected", f"已連線（{user_obj.get('username', 'bot')}）")
                                backoff = 2.0
                            elif t == "INTERACTION_CREATE":
                                asyncio.create_task(self._safe(self._handle_interaction(d, bot_token)))
                            elif t == "MESSAGE_CREATE":
                                asyncio.create_task(self._safe(self._handle_message(d, target_channel)))
                    finally:
                        hb_task.cancel()
                    code = getattr(ws, "close_code", None)
                    if code in FATAL_CLOSE:
                        raise websockets.exceptions.ConnectionClosedError(None, None)
            except asyncio.CancelledError:
                break
            except Exception as e:
                code = None
                for attr in ("rcvd", "sent"):
                    frame = getattr(e, attr, None)
                    if frame is not None and getattr(frame, "code", None):
                        code = frame.code
                        break
                code = code or getattr(e, "code", None)
                if code in FATAL_CLOSE:
                    self._fatal_token = bot_token
                    self._set_status("error", f"Discord 拒絕連線（{code}）：{FATAL_CLOSE[code]}")
                    continue
                self._set_status("connecting", f"連線中斷（{type(e).__name__}），{int(backoff)} 秒後重連")
            if self._running:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    async def _safe(self, coro):
        try:
            await coro
        except Exception as e:
            print(f"[discord] 處理訊息失敗：{type(e).__name__}: {e}", flush=True)

    def _allowed_users(self) -> List[str]:
        allowed = self._get_cfg().get("allowed_user_ids") or []
        if isinstance(allowed, str):
            allowed = [u.strip() for u in allowed.replace("，", ",").split(",") if u.strip()]
        return [str(u) for u in allowed]

    async def _handle_interaction(self, d: Dict[str, Any], bot_token: str):
        """處理使用者在 Discord 點擊互動按鈕 (批准/拒絕/恢復監督)"""
        user_info = d.get("user") or d.get("member", {}).get("user") or {}
        author_id = str(user_info.get("id", ""))
        allowed_users = self._allowed_users()

        interaction_id = d.get("id")
        interaction_token = d.get("token")
        cb_url = f"{self.DISCORD_API_BASE}/interactions/{interaction_id}/{interaction_token}/callback"

        if author_id not in allowed_users:     # 白名單空白＝誰都不能按（和 Telegram 一樣）
            try:
                async with self._client(10.0) as client:
                    await client.post(cb_url, json={"type": 4, "data": {
                        "content": f"⛔ 存取拒絕：你的 Discord 帳號 (ID: {author_id}) 未在授權白名單內！", "flags": 64}})
            except Exception:
                pass
            return

        data = d.get("data") or {}
        custom_id = data.get("custom_id", "")

        reply_text = "已收到操作。"
        if custom_id.startswith("sec_approve:"):
            tid = custom_id.split(":", 1)[1]
            _, msg = self.security_guard.resolve_approval(tid, approved=True, source="Discord Button")
            reply_text = msg
        elif custom_id.startswith("sec_reject:"):
            tid = custom_id.split(":", 1)[1]
            _, msg = self.security_guard.resolve_approval(tid, approved=False, source="Discord Button")
            reply_text = msg
        elif custom_id == "sup_resume":
            self.supervisor.resume_after_circuit_break()
            reply_text = "▶️ 已從 Discord 重置智慧熔斷計數，繼續自動監督 AI 寫程式！"
        elif custom_id == "sup_stop":
            self.supervisor.stop_supervision("由 Discord 按鈕停止監督")
            reply_text = "⏹️ 已從 Discord 停止 AI 監督循環。"

        try:
            async with self._client(10.0) as client:
                await client.post(cb_url, json={"type": 4, "data": {"content": reply_text}})
        except Exception:
            pass

        if self._ui_broadcast_cb:
            await self._ui_broadcast_cb({"type": "DISCORD_ACTION", "message": reply_text})

    async def _delete_message(self, channel_id: str, message_id: str) -> bool:
        """刪掉含 PIN 的訊息（Bot 在伺服器要有「管理訊息」權限；私訊刪不了別人的訊息）。"""
        token = (self._get_cfg().get("bot_token") or "").strip()
        if not (token and channel_id and message_id):
            return False
        try:
            async with self._client(10.0) as client:
                r = await client.delete(f"{self.DISCORD_API_BASE}/channels/{channel_id}/messages/{message_id}",
                                        headers={"Authorization": f"Bot {token}"})
                return r.status_code < 300
        except Exception:
            return False

    async def _download_attachments(self, atts: List[Dict[str, Any]]) -> List[str]:
        """使用者在 Discord 附的檔案：下載到「文件\\Syntra\\遠端收到的檔案」，只接受 Discord 自己的檔案網址。"""
        from urllib.parse import urlparse
        saved: List[str] = []
        folder = _received_dir()
        async with self._client(60.0) as client:
            for a in atts[:5]:
                url = str(a.get("url") or "")
                host = urlparse(url).hostname or ""
                if not url.startswith("https://") or not host.endswith(_ATTACH_HOSTS):
                    continue
                if int(a.get("size") or 0) > MAX_UPLOAD:
                    continue
                name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", str(a.get("filename") or "file"))[:120] or "file"
                dest = folder / name
                k = 2
                while dest.exists():
                    dest = folder / f"{Path(name).stem}_{k}{Path(name).suffix}"
                    k += 1
                try:
                    r = await client.get(url)
                    if r.status_code == 200 and len(r.content) <= MAX_UPLOAD:
                        dest.write_bytes(r.content)
                        saved.append(str(dest))
                except Exception:
                    continue
        return saved

    def _status_text(self) -> str:
        busy = "；".join(f"{v[:40]}" for v in self._busy.values())
        return (f"🟢 Syntra 在線上｜Discord：{self.status.get('detail') or self.status.get('state')}\n"
                + (f"⏳ 正在處理：{busy}" if busy else "目前沒有在跑的遠端任務"))

    HELP = ("**Syntra 遠端指令**\n"
            "• 直接打字＝跟 Syntra 對話或交代任務（可以附檔案，例如「幫我把這份 PDF 整理成重點」）；"
            "在設定的頻道或直接私訊 Bot 都可以\n"
            "• `!status` 看現在在做什麼\n"
            "• `!approve <工單>`／`!reject <工單>` 批准或拒絕；`!pin <工單> <PIN>` 放行需要 PIN 的操作\n"
            "• `!stop` 緊急停止所有桌面操作")

    async def _handle_message(self, d: Dict[str, Any], target_channel: str):
        """處理使用者在 Discord 頻道或私訊（DM）輸入的文字指令或遠端對話。回覆一律回到訊息來的地方。"""
        author = d.get("author") or {}
        if author.get("bot") or (self._bot_user_id and author.get("id") == self._bot_user_id):
            return
        ch_id = str(d.get("channel_id", ""))
        is_dm = not d.get("guild_id")            # 私訊沒有伺服器 ID
        if not is_dm and target_channel and ch_id != target_channel:
            return                                # 伺服器裡的其他頻道：不理
        token = _REPLY_CHANNEL.set(ch_id)
        try:
            await self._handle_message_in(d, ch_id, is_dm)
        finally:
            _REPLY_CHANNEL.reset(token)

    async def _handle_message_in(self, d: Dict[str, Any], ch_id: str, is_dm: bool):
        author = d.get("author") or {}

        author_id = str(author.get("id", ""))
        allowed_users = self._allowed_users()
        if is_dm and author_id in allowed_users:
            self._dm_channels[author_id] = ch_id  # 記住私訊頻道：之後的提醒也可以私訊給他

        if author_id not in allowed_users:
            # 白名單空白時一律不接受（之前空白＝任何人都能操控這台電腦）；告訴對方 ID，本人才能加進設定
            if not allowed_users:
                await self.send_notification(
                    f"⛔ 還沒有設定誰可以從 Discord 下指令，所以沒有執行。\n如果你是這台電腦的主人，你的 Discord ID 是 `{author_id}`："
                    "請到 Syntra 設定 → Discord →「允許下指令的使用者 ID」貼上。")
            else:
                await self.send_notification(
                    f"⛔ **【遠端操控存取拒絕】** 來自 Discord 使用者 `{author.get('username')}` (ID: `{author_id}`) 的指令已被阻斷。\n"
                    f"該帳號未在系統授權白名單內，嚴禁外部未授權人員遠端操控本機！")
            return

        content = (d.get("content") or "").strip()
        atts = d.get("attachments") or []
        if not content and not atts:
            return
        low = content.lower()

        # 1. 支援 `!pin <ticket_id> <PIN碼>` 放行交易（含 PIN 的訊息盡量立刻刪掉）
        if low.startswith("!pin"):
            parts = content.split()
            deleted = await self._delete_message(ch_id, str(d.get("id", "")))
            if len(parts) >= 3:
                tid, pin = parts[1], parts[2]
                _, msg = self.security_guard.resolve_approval(tid, approved=True, pin_code=pin, source="Discord PIN")
                if not deleted:
                    msg += ("\n⚠️ 私訊裡 Bot 不能刪你的訊息，請自己把含 PIN 的那則刪掉。" if is_dm else
                            "\n⚠️ 沒辦法自動刪掉含 PIN 的訊息（Bot 需要「管理訊息」權限），請自己刪掉。")
                await self.send_notification(msg)
                if self._ui_broadcast_cb:
                    await self._ui_broadcast_cb({"type": "SECURITY_RESOLVED", "ticket_id": tid, "message": msg})
            else:
                await self.send_notification("用法：`!pin <工單ID> <安全PIN碼>`")
            return

        if low.startswith("!approve ") or low.startswith("!reject "):
            tid = content.split(maxsplit=1)[1].strip()
            _, msg = self.security_guard.resolve_approval(tid, approved=low.startswith("!approve"),
                                                          source="Discord Command")
            await self.send_notification(msg)
            return

        if low in ("!stop", "!kill"):
            self.security_guard.emergency_stop_triggered = True
            try:
                self.supervisor.stop_supervision("Discord !stop 緊急停止")
            except Exception:
                pass
            await self.send_notification("🛑 已執行緊急停止 (Kill Switch)，所有桌面操作與監督已暫停！")
            return

        if low in ("!help", "!h", "/help", "help", "說明"):
            await self.send_notification(self.HELP)
            return
        if low in ("!status", "!狀態"):
            await self.send_notification(self._status_text())
            return

        # 4. 一般遠端任務：同一個頻道一次只跑一個（同時下兩個任務會搶同一個對話）
        if ch_id in self._busy:
            await self.send_notification(f"⏳ 上一個任務還在跑（{self._busy[ch_id][:40]}），完成後再傳給我；"
                                         "要中止請輸入 `!stop`。")
            return
        self._busy[ch_id] = content or "（附檔）"
        try:
            files = await self._download_attachments(atts) if atts else []
            if atts and not files:
                await self.send_notification("⚠️ 附檔沒有收到（超過 25MB 或下載失敗），請改用較小的檔案。")
            task = content or "我傳了檔案給你，請看一下內容並告訴我重點。"
            if files:
                task += "\n\n（使用者附上的檔案已存到：\n" + "\n".join(files) + "）"
            if self._ui_broadcast_cb:
                await self._ui_broadcast_cb({"type": "DISCORD_USER_MSG",
                                             "user": author.get("username", "DiscordUser"), "content": task})

            await self.send_notification(f"🤖 收到，正在處理：`{(content or '附檔')[:80]}`…")
            res = await self.agent_brain.run_chat_turn(
                session_id="discord_remote",
                user_message=("[來自使用者 Discord 遠端指令；使用者不在電腦前，做出來的檔案請用 send_to_phone 傳給他]: "
                              + task),
            )
            reply = res.get("reply", "已完成處理。")
            try:
                from .math_text import render as _render_math   # Discord 不排版 LaTeX
                reply = _render_math(reply)
            except Exception:
                pass
            await self.send_notification(content=f"💬 **Agent 回覆**：\n{reply}",
                                         screenshot_b64=res.get("screenshot_b64"))
            if self._ui_broadcast_cb:
                await self._ui_broadcast_cb({"type": "DISCORD_AGENT_REPLY", "reply": reply,
                                             "model_used": res.get("model_used", "")})
        finally:
            self._busy.pop(ch_id, None)
