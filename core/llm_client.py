# -*- coding: utf-8 -*-
"""
共用 LLM 連線層（P0：串流 + 原生 tool calling + 連線重用）

- 全程共用一個 httpx.AsyncClient（keep-alive），不再每次請求重新做 TLS 握手。
- 一律用串流（SSE）呼叫：OpenAI 相容 /chat/completions 與 Anthropic /v1/messages。
  文字每到一段就呼叫 on_text(delta)，UI 可以逐字顯示。
- 原生 tool calling：傳入 tools（中性格式 {name, description, parameters}），
  回傳 tool_calls = [{"id", "name", "args"}]，一次可回傳多個（可並行執行）。
- 某個模型 / 端點不支援 tools（回 400 / 422）時自動退回「不帶 tools」重送，
  並記住該模型，回傳 native_tools=False，讓上層改用舊的文字協議（```tool_call 區塊）。
- 對話歷史統一用 OpenAI 格式保存（含 assistant.tool_calls 與 role=tool 訊息），
  送往 Anthropic 時在這裡轉換；送往不支援 tools 的模型時攤平成純文字。
- Anthropic：system 與 tools 加上 prompt caching（cache_control: ephemeral），max_tokens 提高到 8192。
- 其他所有供應商（不寫死哪一家，偵測能力＋失敗就記住不再送）：
  * 帶 prompt_cache_key（同一份 system prompt＋模型用同一把鍵，支援的端點會把請求導到有快取的機器）；
  * 模型是 Claude（例如透過 OpenRouter／LiteLLM 這類 OpenAI 相容轉接）時，system 加 cache_control；
  * 端點回 400／422 說不認識這些欄位 → 記住這個端點，不帶重送一次，之後都不帶；
  * 各家回報的快取命中 token（cached_tokens／prompt_cache_hit_tokens／cache_read_input_tokens）統一記成 usage.cached。
"""
from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Union

import httpx

TextCallback = Optional[Callable[[str], Union[None, Awaitable[None]]]]

ANTHROPIC_VERSION = "2023-06-01"
ANTHROPIC_MAX_TOKENS = 8192
OPENAI_MAX_TOKENS = 16384
OLLAMA_NUM_CTX = 32768


class LLMClient:
    def __init__(self, transport: Optional[httpx.AsyncBaseTransport] = None):
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None
        self._client_loop = None
        self.no_native_tools: Set[str] = set()    # 已知不支援原生 tools 的 full_id
        self.no_stream_usage: Set[str] = set()    # 已知不接受 stream_options 的端點
        self.no_max_tokens: Set[str] = set()      # 已知不接受 max_tokens 的端點
        self.no_ollama_options: Set[str] = set()  # 已知不接受 Ollama options 的端點
        self.no_cache_key: Set[str] = set()       # 已知不接受 prompt_cache_key 的端點
        self.no_cache_parts: Set[str] = set()     # 已知不接受 content 裡 cache_control 的端點

    # ------------------------------------------------------------------ 連線
    def _http(self) -> httpx.AsyncClient:
        import asyncio
        loop = asyncio.get_running_loop()
        # AsyncClient 綁定建立時的 event loop；換 loop（例如測試或 Discord 另開 loop）就重建
        if self._client is None or self._client.is_closed or self._client_loop is not loop:
            # 同時跑很多代理時，每個串流回覆都佔一條連線（最長數分鐘）：httpx 預設上限 100 條、排隊 10 秒，
            # 第 101 個代理會直接 PoolTimeout。上限可用 SYNTRA_LLM_MAX_CONNECTIONS 調整，排隊等久一點也不要失敗。
            import os as _os
            try:
                max_conn = max(10, int(_os.environ.get("SYNTRA_LLM_MAX_CONNECTIONS", "512")))
            except ValueError:
                max_conn = 512
            self._client = httpx.AsyncClient(
                transport=self._transport,
                timeout=httpx.Timeout(connect=10.0, read=180.0, write=30.0, pool=120.0),
                limits=httpx.Limits(max_connections=max_conn, max_keepalive_connections=min(64, max_conn),
                                    keepalive_expiry=120.0),
            )
            self._client_loop = loop
        return self._client

    async def aclose(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    # ------------------------------------------------------------------ 入口
    async def chat(
        self,
        protocol: str,
        base_url: str,
        api_key: str,
        model_id: str,
        messages: List[Dict[str, Any]],
        full_id: str = "",
        tools: Optional[List[Dict[str, Any]]] = None,
        temperature: float = 0.2,
        on_text: TextCallback = None,
        fallback_messages: Optional[List[Dict[str, Any]]] = None,
        max_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        fallback_messages：退回文字協議時改用的訊息（例如 system prompt 換回 ```tool_call 版本）；未給則沿用 messages。
        max_tokens：只有路由「所有模型都失敗、最後手段」時才會給（用付得起的較短回覆上限再試）；平常用預設上限。
        失敗時若是「餘額只付得起較短回覆」，結果會帶 affordable_tokens，讓路由決定要不要當最後手段。
        回傳 {"ok", "content", "tool_calls", "native_tools", "stop_reason", "streamed", "error", "model_used"}
        streamed=True 代表已經有文字透過 on_text 送出（上層此時不應再換模型重試，避免畫面重複）。
        """
        full_id = full_id or model_id
        use_tools = bool(tools) and full_id not in self.no_native_tools
        protocol = (protocol or "openai").lower()
        if protocol == "anthropic":
            call = self._anthropic
        else:
            async def call(*a):
                return await self._openai(*a, max_tokens=max_tokens)

        res = await call(base_url, api_key, model_id,
                         messages if use_tools else flatten_tool_messages(messages),
                         tools if use_tools else None, temperature, on_text)
        if use_tools and not res["ok"] and not res.get("streamed") and _looks_like_tools_unsupported(res):
            self.no_native_tools.add(full_id)
            use_tools = False
            res = await call(base_url, api_key, model_id, flatten_tool_messages(fallback_messages or messages),
                             None, temperature, on_text)
        res["native_tools"] = use_tools
        res["model_used"] = full_id
        try:  # 每日用量與剩餘額度（顯示在設定 → API）
            from . import api_usage as _usage
            _usage.observe(full_id, base_url, res)
        except Exception:
            pass
        res.pop("resp_headers", None)
        res.pop("error_body", None)
        return res

    # ------------------------------------------------------------------ OpenAI 相容
    async def _openai(self, base_url, api_key, model_id, messages, tools, temperature, on_text,
                      max_tokens: Optional[int] = None):
        url = base_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            url += "/chat/completions"
        if _is_gemini_endpoint(url, model_id):
            messages = with_gemini_signatures(messages)
        else:  # 其他供應商（例如 Mistral）遇到不認識的欄位會回 422：中途換模型時把 Gemini 專用欄位拿掉
            messages = without_extra_content(messages)
        payload: Dict[str, Any] = {
            "model": model_id,
            "messages": messages,
            "temperature": temperature,
            "stream": True,
        }
        if url not in self.no_max_tokens:
            payload["max_tokens"] = int(max_tokens or OPENAI_MAX_TOKENS)
        if ":11434" in url and url not in self.no_ollama_options:
            payload["options"] = {"num_ctx": OLLAMA_NUM_CTX}
        if url not in self.no_stream_usage:
            payload["stream_options"] = {"include_usage": True}  # 串流最後一包附上 token 用量
        if tools:
            payload["tools"] = [{"type": "function", "function": t} for t in tools]
            payload["tool_choice"] = "auto"
        if url not in self.no_cache_key and ":11434" not in url:
            key = prompt_cache_key(model_id, messages, tools)
            if key:
                payload["prompt_cache_key"] = key
        if url not in self.no_cache_parts and wants_cache_parts(model_id):
            payload["messages"] = with_cache_breakpoint(payload["messages"])
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                   "Accept": "text/event-stream"}

        out = _new_result()
        reasoning: List[str] = []
        calls: Dict[int, Dict[str, Any]] = {}
        cur_slot: Dict[int, int] = {}  # 串流 index → calls 的格子編號
        try:
            async with self._http().stream("POST", url, headers=headers, json=payload) as resp:
                out["resp_headers"] = dict(resp.headers)  # 給每日用量／剩餘額度統計（只看限額相關欄位）
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", "replace")
                    if resp.status_code == 400 and "stream_options" in payload and "stream_options" in body:
                        self.no_stream_usage.add(url)
                        return await self._openai(base_url, api_key, model_id, messages, tools, temperature, on_text,
                                                  max_tokens)
                    if resp.status_code == 400 and "max_tokens" in payload and "max_tokens" in body:
                        self.no_max_tokens.add(url)
                        return await self._openai(base_url, api_key, model_id, messages, tools, temperature, on_text)
                    if resp.status_code in (400, 422) and "prompt_cache_key" in payload \
                            and "prompt_cache_key" in body:
                        self.no_cache_key.add(url)
                        return await self._openai(base_url, api_key, model_id, messages, tools, temperature, on_text,
                                                  max_tokens)
                    if resp.status_code in (400, 422) and payload["messages"] is not messages \
                            and "cache_control" in body:
                        self.no_cache_parts.add(url)
                        return await self._openai(base_url, api_key, model_id, messages, tools, temperature, on_text,
                                                  max_tokens)
                    if resp.status_code == 400 and "options" in payload and "options" in body.lower():
                        self.no_ollama_options.add(url)
                        return await self._openai(base_url, api_key, model_id, messages, tools, temperature, on_text,
                                                  max_tokens)
                    # 餘額還有、只是不夠預留這麼長的回覆（OpenRouter：「requested up to 16384 tokens, but can only afford 5561」）：
                    # 這裡不自動縮短（複雜任務會被截斷）；只記下付得起多少，交給路由——先換其他模型，全部失敗才拿來當最後手段
                    afford = _affordable_tokens(resp.status_code, body)
                    if afford:
                        out["affordable_tokens"] = afford
                    _attach_retry(out, resp, body)
                    return _error(out, f"HTTP {resp.status_code}: {body[:500]}", resp.status_code)
                ctype = resp.headers.get("content-type", "")
                if "text/event-stream" not in ctype:
                    # 少數端點忽略 stream=true，直接回整包 JSON
                    data = json.loads((await resp.aread()).decode("utf-8", "replace"))
                    return await _openai_full_json(out, data, on_text)
                async for data in _sse_json(resp):
                    if data.get("usage"):
                        out["usage"] = _openai_usage(data["usage"])
                    choice = (data.get("choices") or [{}])[0]
                    delta = choice.get("delta") or {}
                    text = delta.get("content")
                    if text:
                        out["content"] += text
                        out["streamed"] = True
                        await _emit(on_text, text)
                    if delta.get("reasoning") or delta.get("reasoning_content"):
                        reasoning.append(delta.get("reasoning") or delta.get("reasoning_content"))
                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index") or 0)
                        slot_no = cur_slot.get(idx)
                        slot = calls.get(slot_no) if slot_no is not None else None
                        fn = tc.get("function") or {}
                        # 有些端點（例如 Gemini 的 OpenAI 相容層）多個工具呼叫都用同一個 index，
                        # 只靠新的 id / 新的函式名稱區分 → 遇到就另開一格，避免名稱與參數黏在一起
                        starts_new = slot is None or (
                            slot["name"] and (
                                (tc.get("id") and slot["id"] and tc["id"] != slot["id"])
                                or (fn.get("name") and not tc.get("id") and slot["arguments"])
                            )
                        )
                        if starts_new:
                            slot_no = len(calls)
                            slot = calls[slot_no] = {"id": "", "name": "", "arguments": ""}
                            cur_slot[idx] = slot_no
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        if fn.get("name"):
                            slot["name"] += fn["name"]
                        if fn.get("arguments"):
                            slot["arguments"] += fn["arguments"]
                        if tc.get("extra_content"):  # Gemini 的 thought_signature：下一輪必須原樣送回
                            slot["extra_content"] = tc["extra_content"]
                    if choice.get("finish_reason"):
                        out["stop_reason"] = choice["finish_reason"]
        except httpx.HTTPError as e:
            return _error(out, f"連線錯誤：{type(e).__name__}: {e}")

        # 模型只有「思考」沒有正式回覆（常見於上下文或輸出被截斷）：思考過程不當成回覆顯示，
        # 交給 agent 迴圈要求它補上正式答案
        out["reasoning"] = "".join(reasoning)
        out["tool_calls"] = [_finish_call(c, i) for i, c in sorted(calls.items()) if c["name"]]
        out["ok"] = True
        return out

    # ------------------------------------------------------------------ Anthropic
    async def _anthropic(self, base_url, api_key, model_id, messages, tools, temperature, on_text):
        url = base_url.rstrip("/")
        if not url.endswith("/messages"):
            url += "/messages"
        system_text, anth_msgs = to_anthropic_messages(messages)
        payload: Dict[str, Any] = {
            "model": model_id,
            "max_tokens": ANTHROPIC_MAX_TOKENS,
            "temperature": temperature,
            "messages": anth_msgs,
            "stream": True,
        }
        if system_text:
            # system prompt 很長且每回合不變 → prompt caching
            payload["system"] = [{"type": "text", "text": system_text, "cache_control": {"type": "ephemeral"}}]
        if tools:
            anth_tools = [{"name": t["name"], "description": t.get("description", ""),
                           "input_schema": t.get("parameters") or {"type": "object", "properties": {}}}
                          for t in tools]
            anth_tools[-1]["cache_control"] = {"type": "ephemeral"}
            payload["tools"] = anth_tools
        headers = {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION,
                   "content-type": "application/json", "accept": "text/event-stream"}

        out = _new_result()
        blocks: Dict[int, Dict[str, Any]] = {}
        try:
            async with self._http().stream("POST", url, headers=headers, json=payload) as resp:
                out["resp_headers"] = dict(resp.headers)  # 給每日用量／剩餘額度統計（只看限額相關欄位）
                if resp.status_code >= 400:
                    body = (await resp.aread()).decode("utf-8", "replace")
                    _attach_retry(out, resp, body)
                    return _error(out, f"Anthropic HTTP {resp.status_code}: {body[:500]}", resp.status_code)
                async for ev in _sse_json(resp):
                    et = ev.get("type")
                    if et == "content_block_start":
                        cb = ev.get("content_block") or {}
                        if cb.get("type") == "tool_use":
                            blocks[ev.get("index", 0)] = {"id": cb.get("id", ""), "name": cb.get("name", ""),
                                                         "arguments": ""}
                    elif et == "content_block_delta":
                        d = ev.get("delta") or {}
                        if d.get("type") == "text_delta" and d.get("text"):
                            out["content"] += d["text"]
                            out["streamed"] = True
                            await _emit(on_text, d["text"])
                        elif d.get("type") == "input_json_delta":
                            blk = blocks.get(ev.get("index", 0))
                            if blk is not None:
                                blk["arguments"] += d.get("partial_json", "")
                    elif et == "message_delta":
                        out["stop_reason"] = (ev.get("delta") or {}).get("stop_reason") or out["stop_reason"]
                        if ev.get("usage"):
                            out.setdefault("usage", {"prompt": 0, "completion": 0})
                            out["usage"]["completion"] = int(ev["usage"].get("output_tokens") or 0)
                    elif et == "message_start":
                        u = (ev.get("message") or {}).get("usage") or {}
                        prompt = sum(int(u.get(k) or 0) for k in
                                     ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
                        out["usage"] = {"prompt": prompt, "completion": int(u.get("output_tokens") or 0)}
                        if u.get("cache_read_input_tokens"):
                            out["usage"]["cached"] = int(u["cache_read_input_tokens"])
                    elif et == "error":
                        err = ev.get("error") or {}
                        return _error(out, f"Anthropic 串流錯誤：{err.get('type')}: {err.get('message')}")
        except httpx.HTTPError as e:
            return _error(out, f"連線錯誤：{type(e).__name__}: {e}")

        out["tool_calls"] = [_finish_call(c, i) for i, c in sorted(blocks.items()) if c["name"]]
        out["ok"] = True
        return out


# ====================================================================== 訊息格式轉換
def to_anthropic_messages(messages: List[Dict[str, Any]]):
    """OpenAI 格式 → (system 文字, Anthropic messages)；連續的 tool 結果合併成同一則 user 訊息。"""
    system_parts: List[str] = []
    out: List[Dict[str, Any]] = []

    def push(role: str, blocks: List[Dict[str, Any]]):
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if role == "system":
            system_parts.append(content if isinstance(content, str) else _text_of(content))
        elif role == "tool":
            push("user", [{"type": "tool_result", "tool_use_id": m.get("tool_call_id", ""),
                           "content": content if isinstance(content, str) else _text_of(content)}])
        elif role == "assistant":
            blocks: List[Dict[str, Any]] = []
            if content:
                blocks.extend(_as_blocks(content))
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                blocks.append({"type": "tool_use", "id": tc.get("id", ""), "name": fn.get("name", ""), "input": args})
            if blocks:
                push("assistant", blocks)
        else:
            push("user", _as_blocks(content))
    return "\n".join(p for p in system_parts if p).strip(), out


def flatten_tool_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """給不支援原生 tools 的模型：把 tool_calls / role=tool 攤平成一般文字訊息。"""
    flat: List[Dict[str, Any]] = []
    for m in messages:
        role = m.get("role")
        if role == "tool":
            flat.append({"role": "user", "content": f"[工具 `{m.get('name', '')}` 執行結果]:\n{_text_of(m.get('content'))}"})
        elif role == "assistant" and m.get("tool_calls"):
            parts = [_text_of(m.get("content"))] if m.get("content") else []
            for tc in m["tool_calls"]:
                fn = tc.get("function") or {}
                parts.append("```tool_call\n" + json.dumps(
                    {"tool": fn.get("name", ""), "args": json.loads(fn.get("arguments") or "{}")},
                    ensure_ascii=False) + "\n```")
            flat.append({"role": "assistant", "content": "\n".join(parts)})
        else:
            flat.append({k: v for k, v in m.items() if k in ("role", "content")})
    return flat


def _as_blocks(content) -> List[Dict[str, Any]]:
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return [{"type": "text", "text": content or ""}]


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return str(content or "")


# ====================================================================== 小工具
def _new_result() -> Dict[str, Any]:
    return {"ok": False, "content": "", "tool_calls": [], "stop_reason": "", "streamed": False, "error": "",
            "status_code": 0}


def _affordable_tokens(status: int, body: str) -> Optional[int]:
    """402「只付得起 N 個 token」→ 回傳可以改用的回覆上限（留一點緩衝）；不是這種錯誤回 None。
    值不值得拿來用（門檻）由路由依使用者設定決定。"""
    if status != 402:
        return None
    m = re.search(r"can only afford (\d+)", body or "", re.I)
    if not m:
        return None
    n = int(m.group(1)) - 64
    return n if n > 0 else None


def _attach_retry(out: Dict[str, Any], resp: Any, body: str) -> None:
    """額度／限流錯誤：從回應標頭與內容讀出下次可用時間（已用伺服器 Date 校準成電腦時間）。"""
    if resp.status_code not in (402, 403, 429, 400):
        return
    out["error_body"] = body[:8000]  # 完整錯誤內容（額度細節常在 500 字之後），統計完就丟掉
    try:
        from . import quota_cooldown as _qc
        out["retry"] = _qc.parse_retry_time(resp.status_code, dict(resp.headers), body)
        out["host"] = str(getattr(getattr(resp, "request", None), "url", "") and resp.request.url.host or "")
    except Exception:
        pass


def _error(out: Dict[str, Any], msg: str, status: int = 0) -> Dict[str, Any]:
    out["ok"] = False
    out["error"] = msg
    out["status_code"] = status
    return out


# 只認「明確說不支援 tools／function calling」的錯誤；
# 工具定義格式有誤（例如 Gemini 回 400「Invalid function declaration」）不算，免得把會用工具的模型永久降級。
_TOOLS_UNSUPPORTED_RE = re.compile(
    r"(?:does ?n[o']t|do not|not|cannot|can't) (?:yet )?support(?:ed)?(?: the)?(?: native)? "
    r"(?:tools?|tool[ _-]?(?:use|calling|calls|choice)|function[ _-]?(?:calling|calls?))"
    r"|(?:tools?|tool[ _-]?(?:use|calling|choice)|function[ _-]?calling)[\"' ]*(?:is|are)? ?(?:not supported|unsupported)"
    r"|(?:tool[ _-]?(?:use|calling)|function[ _-]?calling) (?:is|are) not (?:enabled|available)"  # Gemini 預覽模型
    r"|unsupported (?:parameter|field|argument)s?[:\s\"']*(?:tools?|tool_choice|functions)\b"
    r"|no endpoints? (?:found )?that supports? (?:tools?|tool[ _-]?(?:use|calling)|function[ _-]?calling)"  # OpenRouter
    r"|unrecogni[sz]ed (?:request )?(?:argument|parameter|field)s?(?: supplied)?[:\s\"']*(?:tools?|tool_choice|functions)\b"
    r"|unknown (?:field|name|parameter)[:\s\"']*(?:tools?|tool_choice|functions)\b"
    r"|extra_forbidden[\s\S]{0,120}\b(?:tools?|tool_choice|functions)\b"
    r"|\b(?:tools?|tool_choice|functions)\b[\s\S]{0,60}extra_forbidden"
)


def _looks_like_tools_unsupported(res: Dict[str, Any]) -> bool:
    if res.get("status_code") not in (400, 404, 422, 501):
        return False
    return bool(_TOOLS_UNSUPPORTED_RE.search((res.get("error") or "").lower()))


def sanitize_tool_name(raw_name: Any) -> str:
    """清理本機模型（如 gpt-oss Harmony 格式）外洩進工具名稱的控制標記。
    例：
    - 'assistant<|channel|>functions.launch_application' -> 'launch_application'
    - 'list_installed_software<|channel|>commentary' -> 'list_installed_software'
    - 'functions.web_search<|constrain|>json' -> 'web_search'
    """
    import re
    s = str(raw_name or "").strip()
    if not s:
        return ""
    m_fn = re.search(r"(?:functions|function|tools|tool)\.([A-Za-z_][A-Za-z0-9_.\-]*)", s, re.IGNORECASE)
    if m_fn:
        s = m_fn.group(1)
    if "<|" in s:
        noise = {"assistant", "user", "system", "commentary", "analysis", "final", "json", "call", "channel"}
        segs = [seg.strip() for seg in re.split(r"<\|[^|>]*\|>", s) if seg.strip()]
        chosen = ""
        for seg in segs:
            cand = re.sub(r"^(?:to=)?(?:functions|function|tools|tool)\.", "", seg, flags=re.IGNORECASE).strip()
            tok = re.match(r"^[A-Za-z_][A-Za-z0-9_.\-]*", cand)
            if tok and tok.group(0).lower() not in noise:
                chosen = tok.group(0)
                break
        s = chosen if chosen else s.split("<|", 1)[0].strip()
    for prefix in ("functions.", "function.", "tools.", "tool."):
        if s.lower().startswith(prefix):
            s = s[len(prefix):]
    return s.strip()


def _finish_call(c: Dict[str, Any], idx: int) -> Dict[str, Any]:
    raw = c.get("arguments") or "{}"
    try:
        args = json.loads(raw)
        if not isinstance(args, dict):
            args = {"value": args}
    except json.JSONDecodeError:
        args = {"__raw_arguments__": raw}
    clean_name = sanitize_tool_name(c.get("name", ""))
    out = {"id": c.get("id") or f"call_{idx}", "name": clean_name, "args": args}
    if c.get("extra_content"):
        out["extra_content"] = c["extra_content"]
    return out


# Gemini 官方說明：歷史裡的工具呼叫若沒有 thought_signature（例如前一步由別的模型產生），
# 可填這個特殊值略過驗證，否則整個請求會被 400 拒絕
GEMINI_SKIP_SIGNATURE = "skip_thought_signature_validator"


def _is_gemini_endpoint(url: str, model_id: str) -> bool:
    return "generativelanguage.googleapis.com" in url or str(model_id or "").lower().startswith("gemini")


def without_extra_content(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """移除工具呼叫上的 extra_content（Gemini 專用），不改動原始歷史。"""
    if not any(m.get("role") == "assistant" and any("extra_content" in tc for tc in (m.get("tool_calls") or []))
               for m in messages):
        return messages
    out: List[Dict[str, Any]] = []
    for m in messages:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            m = dict(m)
            m["tool_calls"] = [{k: v for k, v in tc.items() if k != "extra_content"} for tc in m["tool_calls"]]
        out.append(m)
    return out


def with_gemini_signatures(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """送給 Gemini 前：每個 assistant 工具呼叫都要帶 thought_signature；缺的補上略過值（不改動原始歷史）。"""
    fixed: List[Dict[str, Any]] = []
    for m in messages:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            calls = []
            for tc in m["tool_calls"]:
                sig = ((tc.get("extra_content") or {}).get("google") or {}).get("thought_signature")
                if not sig:
                    tc = dict(tc)
                    tc["extra_content"] = {"google": {"thought_signature": GEMINI_SKIP_SIGNATURE}}
                calls.append(tc)
            m = dict(m)
            m["tool_calls"] = calls
        fixed.append(m)
    return fixed


async def _emit(cb: TextCallback, text: str):
    if not cb or not text:
        return
    try:
        r = cb(text)
        if hasattr(r, "__await__"):
            await r
    except Exception:
        pass


async def _sse_json(resp: httpx.Response):
    """逐行解析 SSE，產出每個 data: 的 JSON 物件。"""
    async for line in resp.aiter_lines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            yield json.loads(data)
        except json.JSONDecodeError:
            continue


async def _openai_full_json(out: Dict[str, Any], data: Dict[str, Any], on_text: TextCallback) -> Dict[str, Any]:
    msg = ((data.get("choices") or [{}])[0]).get("message") or {}
    content = msg.get("content") or ""
    out["reasoning"] = msg.get("reasoning") or msg.get("reasoning_content") or ""
    out["content"] = content
    if content:
        out["streamed"] = True
        await _emit(on_text, content)
    out["tool_calls"] = [
        _finish_call({"id": tc.get("id"), "name": (tc.get("function") or {}).get("name", ""),
                      "arguments": (tc.get("function") or {}).get("arguments", ""),
                      "extra_content": tc.get("extra_content")}, i)
        for i, tc in enumerate(msg.get("tool_calls") or [])
    ]
    out["tool_calls"] = [c for c in out["tool_calls"] if c["name"]]
    if data.get("usage"):
        out["usage"] = _openai_usage(data["usage"])
    out["ok"] = True
    return out


def _openai_usage(u: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"prompt": int(u.get("prompt_tokens") or 0), "completion": int(u.get("completion_tokens") or 0)}
    cached = cached_tokens(u)
    if cached:
        out["cached"] = cached
    if u.get("cost") is not None:  # OpenRouter 會回這次花了多少錢
        try:
            out["cost"] = float(u["cost"])
        except (TypeError, ValueError):
            pass
    return out


# ====================================================================== 提示快取（各家通用）
def _system_text(messages: List[Dict[str, Any]]) -> str:
    for m in messages or []:
        if m.get("role") == "system":
            return _text_of(m.get("content"))
    return ""


def prompt_cache_key(model_id: str, messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]]) -> str:
    """同一個模型＋同一份 system prompt＋同一組工具 → 同一把鍵（不含使用者內容，只是雜湊）。"""
    import hashlib
    sys_text = _system_text(messages)
    if len(sys_text) < 1024:   # 太短的提示各家都不快取，不必帶
        return ""
    names = ",".join(sorted(str(t.get("name") or "") for t in tools or []))
    h = hashlib.sha256(f"{model_id}\n{names}\n{sys_text}".encode("utf-8", "replace")).hexdigest()[:32]
    return f"syntra-{h}"


def wants_cache_parts(model_id: str) -> bool:
    """OpenAI 相容端點後面其實是 Claude（OpenRouter、LiteLLM 等轉接）：需要明確標記快取斷點。"""
    mid = (model_id or "").lower()
    return "claude" in mid or mid.startswith("anthropic/")


def with_cache_breakpoint(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 system 訊息改成 content parts 並在最後加 cache_control（不改原本的 list）。"""
    out, done = [], False
    for m in messages or []:
        if not done and m.get("role") == "system":
            text = _text_of(m.get("content"))
            if len(text) >= 1024:
                m = dict(m, content=[{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}])
            done = True
        out.append(m)
    return out


def cached_tokens(u: Dict[str, Any]) -> int:
    """各家回報快取命中 token 的欄位不同，統一取出。"""
    if not isinstance(u, dict):
        return 0
    for path in (("prompt_tokens_details", "cached_tokens"), ("input_tokens_details", "cached_tokens"),
                 ("prompt_cache_hit_tokens",), ("cache_read_input_tokens",), ("cached_tokens",),
                 ("cached_content_token_count",)):
        cur: Any = u
        for k in path:
            cur = cur.get(k) if isinstance(cur, dict) else None
        try:
            if cur:
                return int(cur)
        except (TypeError, ValueError):
            continue
    return 0


# 全域單例
llm_client = LLMClient()
