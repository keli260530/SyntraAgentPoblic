# -*- coding: utf-8 -*-
"""
Telegram 雙向遠端（和 Discord 一樣）：在手機 Telegram 下指令給 Syntra、收結果，高風險操作的批准卡也會推過去。

- 用長輪詢（getUpdates）：不用開防火牆、不用公開網址，任何 Windows、任何網路（含公司 NAT）都能用。
- 只有白名單裡的聊天（chat id）可以下指令或按批准；白名單空白時一律不接受指令，只回覆對方的 chat id 讓使用者加入設定。
- 指令：/help、/approve <工單>、/reject <工單>、/pin <工單> <PIN>（輸入後會立刻刪掉那則訊息）、/stop 緊急停止；
  其他文字＝交給 AI 執行的任務，結果（含截圖）回傳。
- 批准卡：有「✅ 批准」「🛑 拒絕」按鈕；需要 PIN 的只有拒絕按鈕（PIN 用 /pin 輸入）。
- 所有送出去的文字都先做金鑰脫敏。

設定（settings.json 的 telegram）：enabled、bot_token、allowed_chat_ids、notify_on_security。
"""
from __future__ import annotations

import asyncio
import base64
from typing import Any, Callable, Dict, List, Optional

import httpx

API = "https://api.telegram.org"
MAX_TEXT = 3900
POLL_TIMEOUT = 25


def _ids(raw: Any) -> List[str]:
    if isinstance(raw, str):
        raw = [x for x in raw.replace("，", ",").split(",")]
    return [str(x).strip() for x in (raw or []) if str(x).strip()]


def chunks(text: str, size: int = MAX_TEXT) -> List[str]:
    text = text or ""
    out = []
    while text:
        if len(text) <= size:
            out.append(text)
            break
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return out or [""]


class TelegramBridge:
    def __init__(self, settings_manager, security_guard, agent_brain, supervisor=None,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.settings_manager = settings_manager
        self.security_guard = security_guard
        self.agent_brain = agent_brain
        self.supervisor = supervisor
        self._transport = transport
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._offset = 0
        self._ui_broadcast_cb: Optional[Callable] = None
        self._busy: set = set()
        self.status: Dict[str, Any] = {"state": "off", "detail": ""}
        try:
            security_guard.register_approval_callback(self._on_ticket)
        except Exception:
            pass
        try:
            from core import remote_channels
            remote_channels.register("telegram", self)
        except Exception:
            pass

    # ── 設定 ──────────────────────────────────────────────────────────────
    def cfg(self) -> Dict[str, Any]:
        return (self.settings_manager.get_raw() or {}).get("telegram") or {}

    def _token(self) -> str:
        return str(self.cfg().get("bot_token") or "").strip()

    def enabled(self) -> bool:
        c = self.cfg()
        return bool(c.get("enabled")) and bool(self._token())

    def allowed(self, chat_id: Any) -> bool:
        return str(chat_id) in _ids(self.cfg().get("allowed_chat_ids"))

    def set_ui_broadcast_callback(self, cb: Callable) -> None:
        self._ui_broadcast_cb = cb

    # ── 生命週期 ───────────────────────────────────────────────────────────
    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._poll_loop())

    def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()

    def _client(self, timeout: float = 20.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self._transport, trust_env=True)

    async def api(self, method: str, data: Optional[Dict[str, Any]] = None, files=None,
                  timeout: float = 20.0) -> Dict[str, Any]:
        token = self._token()
        if not token:
            return {"ok": False, "description": "沒有設定 Telegram Bot Token"}
        try:
            async with self._client(timeout) as c:
                if files:
                    r = await c.post(f"{API}/bot{token}/{method}", data=data or {}, files=files)
                else:
                    r = await c.post(f"{API}/bot{token}/{method}", json=data or {})
            return r.json()
        except Exception as e:
            return {"ok": False, "description": f"{type(e).__name__}"}   # 不回傳含 token 的錯誤網址

    # ── 送訊息 ────────────────────────────────────────────────────────────
    def _clean(self, text: str) -> str:
        try:
            from .math_text import render as _render_math   # Telegram 不排版 LaTeX
            text = _render_math(text or "")
        except Exception:
            pass
        try:
            return self.security_guard.sanitize_secrets(text or "")
        except Exception:
            return text or ""

    async def send(self, chat_id: Any, text: str, buttons: Optional[List[List[Dict[str, str]]]] = None,
                   photo_b64: Optional[str] = None) -> bool:
        text = self._clean(text)
        ok = True
        parts = chunks(text)
        for i, part in enumerate(parts):
            data: Dict[str, Any] = {"chat_id": chat_id, "text": part, "disable_web_page_preview": True}
            if buttons and i == len(parts) - 1:
                data["reply_markup"] = {"inline_keyboard": buttons}
            ok = bool((await self.api("sendMessage", data)).get("ok")) and ok
        if photo_b64:
            try:
                img = base64.b64decode(photo_b64)
                await self.api("sendPhoto", {"chat_id": str(chat_id)}, files={"photo": ("screen.jpg", img, "image/jpeg")})
            except Exception:
                pass
        return ok

    async def send_file_batch(self, message: str, files: List[str]) -> bool:
        """傳文字＋檔案給所有授權的聊天（send_to_phone 用）。"""
        if not self.enabled():
            return False
        from pathlib import Path
        ok = await self.broadcast(message) if message else True
        for cid in _ids(self.cfg().get("allowed_chat_ids")):
            for f in files or []:
                p = Path(f)
                try:
                    with open(p, "rb") as fh:
                        r = await self.api("sendDocument", {"chat_id": str(cid)},
                                           files={"document": (p.name, fh.read())}, timeout=120)
                    ok = bool(r.get("ok")) and ok
                except OSError:
                    ok = False
        return ok

    async def _download_file(self, file_id: str, name: str) -> str:
        """使用者在 Telegram 傳來的檔案／照片 → 存到「文件\\Syntra\\遠端收到的檔案」（Bot API 上限 20MB）。"""
        import re as _re
        from pathlib import Path
        info = await self.api("getFile", {"file_id": file_id})
        fp = ((info or {}).get("result") or {}).get("file_path")
        if not fp:
            return ""
        try:
            from core.runtime_paths import user_data_root
            folder = user_data_root() / "遠端收到的檔案"
        except Exception:
            folder = Path.home() / "Documents" / "Syntra" / "遠端收到的檔案"
        folder.mkdir(parents=True, exist_ok=True)
        name = _re.sub(r'[\\/:*?"<>|\r\n]+', "_", name or Path(fp).name)[:120] or "file"
        dest = folder / name
        k = 2
        while dest.exists():
            dest = folder / f"{Path(name).stem}_{k}{Path(name).suffix}"
            k += 1
        try:
            async with self._client(60) as c:
                r = await c.get(f"{API}/file/bot{self._token()}/{fp}")
            if r.status_code == 200 and len(r.content) <= 20 * 1024 * 1024:
                dest.write_bytes(r.content)
                return str(dest)
        except Exception:
            pass
        return ""

    async def broadcast(self, text: str, buttons=None, photo_b64: Optional[str] = None) -> bool:
        if not self.enabled():
            return False
        sent = False
        for cid in _ids(self.cfg().get("allowed_chat_ids")):
            sent = await self.send(cid, text, buttons, photo_b64) or sent
        return sent

    # ── 批准卡 ────────────────────────────────────────────────────────────
    def _on_ticket(self, ticket: Dict[str, Any]):
        if not self.enabled() or not self.cfg().get("notify_on_security", True):
            return None
        return self.notify_security_ticket(ticket)

    async def notify_security_ticket(self, ticket: Dict[str, Any]) -> bool:
        tid = ticket.get("id", "")
        is_tx = bool(ticket.get("requires_pin"))
        tier = (ticket.get("details") or {}).get("risk_tier_label") or ""
        head = "🚨 需要 PIN 碼的操作" if is_tx else "🛡️ 有操作等你批准"
        text = (f"{head}（{tid}）{('｜' + tier) if tier else ''}\n\n"
                f"操作：{ticket.get('title', '')}\n原因：{ticket.get('reason', '')}\n\n"
                + (f"要放行請輸入：/pin {tid} 你的PIN碼（訊息會立刻被刪掉）" if is_tx else "按下面的按鈕，或輸入 /approve " + tid))
        row = [] if is_tx else [{"text": "✅ 批准", "callback_data": f"ap:{tid}"}]
        row.append({"text": "🛑 拒絕", "callback_data": f"rj:{tid}"})
        return await self.broadcast(text, [row], ticket.get("screenshot_b64"))

    # ── 收訊息 ────────────────────────────────────────────────────────────
    async def _poll_loop(self) -> None:
        while self._running:
            if not self.enabled():
                await asyncio.sleep(5)
                continue
            res = await self.api("getUpdates", {"offset": self._offset, "timeout": POLL_TIMEOUT,
                                                "allowed_updates": ["message", "callback_query"]},
                                 timeout=POLL_TIMEOUT + 10)
            if not res.get("ok"):
                code = res.get("error_code")
                why = {401: "Bot Token 錯誤或已失效（到 @BotFather 用 /token 重新取得）",
                       404: "Bot Token 錯誤（找不到這個機器人）",
                       409: "這個機器人同時被別的程式接收訊息（另一台電腦的 Syntra，或設定了 webhook）"}.get(code)
                msg = f"Telegram 連不上：{why}" if why else f"Telegram 連線失敗：{res.get('description') or '網路問題'}"
                if self.status.get("detail") != msg:
                    print(f"[telegram] {msg}", flush=True)
                self.status = {"state": "error", "detail": msg}
                await asyncio.sleep(60 if why else 8)    # 設定錯了就慢慢試，等使用者改
                continue
            if self.status.get("state") != "connected":
                self.status = {"state": "connected", "detail": "已連線"}
            for upd in res.get("result") or []:
                self._offset = max(self._offset, int(upd.get("update_id", 0)) + 1)
                try:
                    await self.handle_update(upd)
                except Exception as e:
                    print(f"[telegram] 處理訊息失敗：{type(e).__name__}: {e}", flush=True)

    async def handle_update(self, upd: Dict[str, Any]) -> None:
        if upd.get("callback_query"):
            await self._on_callback(upd["callback_query"])
        elif upd.get("message"):
            await self._on_message(upd["message"])

    async def _on_callback(self, cq: Dict[str, Any]) -> None:
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        data = str(cq.get("data") or "")
        if not self.allowed(chat_id):
            await self.api("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": "⛔ 這個聊天沒有授權"})
            return
        kind, _, tid = data.partition(":")
        if kind in ("ap", "rj") and tid:
            _, reply = self.security_guard.resolve_approval(tid, approved=(kind == "ap"), source="Telegram Button")
        else:
            reply = "未知的按鈕"
        await self.api("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": str(reply)[:190]})
        if msg.get("message_id"):
            await self.api("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg["message_id"],
                                                      "reply_markup": {"inline_keyboard": []}})
        await self.send(chat_id, str(reply))
        if self._ui_broadcast_cb:
            await self._ui_broadcast_cb({"type": "TELEGRAM_ACTION", "message": reply})

    async def _on_message(self, m: Dict[str, Any]) -> None:
        chat_id = (m.get("chat") or {}).get("id")
        text = str(m.get("text") or m.get("caption") or "").strip()
        doc = m.get("document") or {}
        photo = (m.get("photo") or [{}])[-1]      # 最大那張
        has_file = bool(doc.get("file_id") or photo.get("file_id"))
        if (not text and not has_file) or chat_id is None:
            return
        if not self.allowed(chat_id):
            await self.send(chat_id, f"⛔ 這個聊天還沒有授權遠端操控。\n你的 chat id 是 {chat_id}，"
                                     "如果是你本人，請到 Syntra 設定 → Telegram，把它加進「允許的聊天 ID」。")
            return
        low = text.lower()
        cmd, _, rest = low.partition(" ")
        cmd = cmd.split("@", 1)[0]
        if cmd in ("/start", "/help"):
            await self.send(chat_id, "直接打字＝交給 Syntra 執行的任務。\n/approve 工單、/reject 工單：批准或拒絕\n"
                                     "/pin 工單 PIN：需要 PIN 的操作\n/stop：緊急停止所有操作")
            return
        if cmd == "/pin":
            parts = text.split()
            if m.get("message_id"):   # PIN 不能留在聊天紀錄裡
                await self.api("deleteMessage", {"chat_id": chat_id, "message_id": m["message_id"]})
            if len(parts) >= 3:
                _, reply = self.security_guard.resolve_approval(parts[1], approved=True, pin_code=parts[2],
                                                                source="Telegram PIN")
            else:
                reply = "用法：/pin 工單ID PIN碼"
            await self.send(chat_id, str(reply))
            return
        if cmd in ("/approve", "/reject"):
            tid = text.split(maxsplit=1)[1].strip() if " " in text else ""
            if not tid:
                await self.send(chat_id, f"用法：{cmd} 工單ID")
                return
            _, reply = self.security_guard.resolve_approval(tid, approved=(cmd == "/approve"), source="Telegram Command")
            await self.send(chat_id, str(reply))
            return
        if cmd in ("/stop", "/kill"):
            self.security_guard.emergency_stop_triggered = True
            try:
                if self.supervisor:
                    self.supervisor.stop_supervision("Telegram /stop 緊急停止")
            except Exception:
                pass
            await self.send(chat_id, "🛑 已緊急停止，所有桌面操作暫停。要恢復請回到電腦上解除。")
            return
        if chat_id in self._busy:
            await self.send(chat_id, "⏳ 上一個任務還在進行中，完成後再傳新的。")
            return
        self._busy.add(chat_id)
        shown = text
        try:
            if has_file and self.allowed(chat_id):
                saved = await self._download_file(doc.get("file_id") or photo.get("file_id"),
                                                   doc.get("file_name") or f"photo_{m.get('message_id', '')}.jpg")
                if not saved:
                    await self.send(chat_id, "⚠️ 檔案沒有收到（Telegram Bot 只能收 20MB 以內的檔案）。")
                text = (text or "我傳了檔案給你，請看一下內容並告訴我重點。") + \
                    (f"\n\n（使用者附上的檔案已存到：{saved}）" if saved else "")
            if self._ui_broadcast_cb:
                await self._ui_broadcast_cb({"type": "TELEGRAM_USER_MSG", "content": text})
            await self.send(chat_id, f"🤖 收到，正在處理：{(shown or '（檔案）')[:80]}")
            await self.api("sendChatAction", {"chat_id": chat_id, "action": "typing"})
            res = await self.agent_brain.run_chat_turn(session_id=f"telegram_{chat_id}",
                                                       user_message=("[來自使用者 Telegram 遠端指令；使用者不在電腦前，"
                                                                     f"做出來的檔案請用 send_to_phone 傳給他]: {text}"))
            reply = str(res.get("reply") or "已完成。")
            await self.send(chat_id, reply, photo_b64=res.get("screenshot_b64"))
            if self._ui_broadcast_cb:
                await self._ui_broadcast_cb({"type": "TELEGRAM_AGENT_REPLY", "reply": reply,
                                             "model_used": res.get("model_used", "")})
        finally:
            self._busy.discard(chat_id)
