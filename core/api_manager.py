import asyncio
import base64
import ctypes
from ctypes import wintypes
import datetime
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
import urllib.parse
import httpx

from core.key_detector import sanitize_api_key

# 本地模型服務（Ollama / LM Studio 等）不驗證金鑰，但 OpenAI 相容協定仍需帶 Authorization 標頭
LOCAL_PLACEHOLDER_KEY = "local-no-key"

# 非一般文字對話模型／內部代號／批次端點關鍵字（避免自動排到首選模型導致測試或對話 404/429）
_NON_CHAT_MODEL_KEYWORDS = (
    "embed", "embedding", "moderation", "tts", "whisper", "dall-e", "imagen", "veo", "aqa",
    "lyria", "genie", "robotics", "-live", "transcribe", "native-audio", "-image", ":batch",
    "-argon", "-carbon", "-hydrogen", "-neon", "nano-banana", "computer-use", "bge-", "rerank",
)


def is_chat_capable_model_name(name: str) -> bool:
    nl = (name or "").strip().lower()
    if not nl:
        return False
    return not any(k in nl for k in _NON_CHAT_MODEL_KEYWORDS)


def is_local_endpoint(base_url: str) -> bool:
    """端點是否為本機回環位址（本地模型免填 API Key）"""
    try:
        host = (urllib.parse.urlparse((base_url or "").strip()).hostname or "").lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1")

class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

def _dpapi_protect(text: str) -> str:
    """使用 Windows DPAPI 加密敏感字串，防止電腦上既有的木馬或竊密軟體 (Infostealer) 偷取 API Key"""
    if not text or not text.strip():
        return ""
    if text.startswith("DPAPI:"):
        return text
    try:
        raw_bytes = text.encode("utf-8")
        in_blob = DATA_BLOB(len(raw_bytes), ctypes.cast(ctypes.create_string_buffer(raw_bytes), ctypes.POINTER(ctypes.c_byte)))
        out_blob = DATA_BLOB()
        if ctypes.windll.crypt32.CryptProtectData(ctypes.byref(in_blob), "AgentSecret", None, None, None, 0x01, ctypes.byref(out_blob)):
            enc = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            ctypes.windll.kernel32.LocalFree(out_blob.pbData)
            return "DPAPI:" + base64.b64encode(enc).decode("ascii")
    except Exception:
        pass
    return text

def _dpapi_unprotect(text: str) -> str:
    """解密 Windows DPAPI 密文，僅限本機當前登入者可解密"""
    if not text or not text.startswith("DPAPI:"):
        return text
    try:
        enc = base64.b64decode(text[6:])
        in_blob = DATA_BLOB(len(enc), ctypes.cast(ctypes.create_string_buffer(enc), ctypes.POINTER(ctypes.c_byte)))
        out_blob = DATA_BLOB()
        if ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0x01, ctypes.byref(out_blob)):
            dec = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            ctypes.windll.kernel32.LocalFree(out_blob.pbData)
            return dec.decode("utf-8")
    except Exception:
        pass
    return text


_GEMINI_OPENAI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"


def _normalize_provider(item: Dict[str, Any]) -> bool:
    """修正常見的設定錯誤（實測：使用者新增第二把 Gemini 金鑰時存成 .../v1beta，每次呼叫都 401；
    模型清單還被填成 OpenAI 的 gpt-4o 預設值）。回傳是否有改。"""
    changed = False
    base = str(item.get("base_url") or "").strip().rstrip("/")
    proto = str(item.get("protocol") or "openai").lower()
    if "generativelanguage.googleapis.com" in base and proto == "openai" and not base.endswith("/openai"):
        item["base_url"] = _GEMINI_OPENAI_BASE   # OpenAI 相容協定在 Gemini 只有這個網址
        changed = True
    if "generativelanguage.googleapis.com" in str(item.get("base_url") or ""):
        models = list(item.get("models") or [])
        kept = [m for m in models if not str(m).lower().startswith(("gpt-", "o1", "o3", "o4", "claude"))]
        if len(kept) != len(models):
            item["models"] = kept   # Gemini 不提供 OpenAI／Anthropic 模型
            changed = True
    return changed


class ApiManager:
    """
    多組 API Key 與自訂 Provider 接入管理器：
    支援使用者手動新增、編輯、刪除多組 API 連線（Gemini / OpenAI / Anthropic / DeepSeek / OpenRouter 等）。
    持久化存儲於 data/providers.json。
    """

    PRESETS = {
        "gemini": {
            "name": "Google Gemini (OpenAI 兼容)",
            "protocol": "openai",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "models": ["gemini-2.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        },
        "openai": {
            "name": "OpenAI 官方",
            "protocol": "openai",
            "base_url": "https://api.openai.com/v1",
            "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini"],
        },
        "anthropic": {
            "name": "Anthropic Claude",
            "protocol": "anthropic",
            "base_url": "https://api.anthropic.com/v1",
            "models": ["claude-sonnet-4-20250514", "claude-3-7-sonnet-latest", "claude-3-5-haiku-latest"],
        },
        "deepseek": {
            "name": "DeepSeek 官方",
            "protocol": "openai",
            "base_url": "https://api.deepseek.com/v1",
            "models": ["deepseek-chat", "deepseek-reasoner"],
        },
        "openrouter": {
            "name": "OpenRouter",
            "protocol": "openai",
            "base_url": "https://openrouter.ai/api/v1",
            "models": ["openai/gpt-4o-mini", "google/gemini-2.5-flash", "anthropic/claude-3.5-haiku"],
        },
        "groq": {
            "name": "Groq 高速推理",
            "protocol": "openai",
            "base_url": "https://api.groq.com/openai/v1",
            "models": ["llama-3.3-70b-versatile", "mixtral-8x7b-32768"],
        },
        "nvidia": {
            "name": "NVIDIA NIM",
            "protocol": "openai",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "models": ["deepseek-ai/deepseek-r1", "meta/llama-3.2-11b-vision-instruct", "nvidia/llama-3.1-nemotron-70b-instruct"],
        },
        "ollama": {
            "name": "Ollama 本地模型",
            "protocol": "openai",
            "base_url": "http://127.0.0.1:11434/v1",
            "models": [],
        },
    }

    def __init__(self, data_dir: Optional[Path] = None):
        from core import runtime_paths as _rp
        self.data_dir = Path(data_dir) if data_dir is not None else _rp.writable_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.file_path = self.data_dir / "api_providers.json"
        self.providers: List[Dict[str, Any]] = self._load()
        self.security_guard = None
        self._change_callbacks: List[Callable] = []

    def set_security_guard(self, security_guard: Any):
        self.security_guard = security_guard

    def register_change_callback(self, cb: Callable):
        """註冊 API 異動通知監聽器 (當有新增、修改、刪除時觸發)"""
        if not hasattr(self, "_change_callbacks"):
            self._change_callbacks = []
        self._change_callbacks.append(cb)

    def _notify_change(self, event_type: str, info: Dict[str, Any], source: str):
        """推播 API 異動即時安全通知給所有監聽通道 (Discord, System Tray, Web, Audit Log)"""
        if not hasattr(self, "_change_callbacks"):
            self._change_callbacks = []

        action_map = {
            "ADDED": ("🟢 新增 API Provider", "新增了"),
            "MODIFIED": ("🟡 修改 API Provider", "修改了"),
            "DELETED": ("🔴 刪除 API Provider", "刪除了"),
        }
        header, verb = action_map.get(event_type, ("ℹ️ API 異動", "異動了"))

        msg = (
            f"🔔 **【API 設定異動安全通知】**\n"
            f"系統檢測到 {source} {verb} API 連線設定：\n"
            f"• **動作類別**：{header}\n"
            f"• **服務商名稱**：`{info['name']}` (ID: `{info['id']}`)\n"
            f"• **端點 (Base URL)**：`{info['base_url']}`\n"
            f"• **協定類型**：`{info['protocol'].upper()}`\n"
            f"• **金鑰狀態**：`{info['masked_key']}`\n"
            f"• **異動明細**：{', '.join(info['changes'])}\n"
            f"• **異動來源**：`{source}`\n"
            f"• **紀錄時間**：`{info['timestamp']}`\n"
            f"⚠️ *若非你本人操作，請立刻檢查金鑰或按下緊急停止 (Ctrl+Alt+Q)！*"
        )

        for cb in self._change_callbacks:
            try:
                res = cb(event_type, info, source, msg)
                if asyncio.iscoroutine(res):
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(res)
                    except RuntimeError:
                        pass
            except Exception:
                pass

    def _default_providers(self) -> List[Dict[str, Any]]:
        # 預設範本清單（未填 Key）
        return [
            {
                "id": "gemini_default",
                "name": "Google Gemini",
                "protocol": "openai",
                "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "api_key": "",
                "models": ["gemini-2.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
                "enabled": True,
            },
            {
                "id": "openai_default",
                "name": "OpenAI",
                "protocol": "openai",
                "base_url": "https://api.openai.com/v1",
                "api_key": "",
                "models": ["gpt-4o", "gpt-4.1", "o3-mini"],
                "enabled": True,
            },
            {
                "id": "anthropic_default",
                "name": "Anthropic Claude",
                "protocol": "anthropic",
                "base_url": "https://api.anthropic.com/v1",
                "api_key": "",
                "models": ["claude-3-7-sonnet-latest", "claude-3-5-sonnet-latest"],
                "enabled": True,
            },
            {
                "id": "deepseek_default",
                "name": "DeepSeek",
                "protocol": "openai",
                "base_url": "https://api.deepseek.com/v1",
                "api_key": "",
                "models": ["deepseek-chat", "deepseek-reasoner"],
                "enabled": True,
            },
            {
                "id": "openrouter_default",
                "name": "OpenRouter",
                "protocol": "openai",
                "base_url": "https://openrouter.ai/api/v1",
                "api_key": "",
                "models": ["google/gemini-2.5-pro", "anthropic/claude-3.7-sonnet", "openai/gpt-4o"],
                "enabled": True,
            },
        ]

    def _load(self) -> List[Dict[str, Any]]:
        if self.file_path.exists():
            try:
                data = json.loads(self.file_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    deduped: List[Dict[str, Any]] = []
                    seen_cloud_keys: set = set()
                    for item in data:
                        raw_k = item.get("api_key", "")
                        if raw_k:
                            item["api_key"] = sanitize_api_key(_dpapi_unprotect(raw_k))
                        _normalize_provider(item)
                        k_clean = (item.get("api_key") or "").strip()
                        if k_clean and k_clean != LOCAL_PLACEHOLDER_KEY and not is_local_endpoint(item.get("base_url", "")):
                            # 只去掉「金鑰、網址、協定都一樣」的真重複；同一把金鑰接不同端點（原生／相容模式）是使用者刻意設的，不能刪
                            dup_key = (k_clean, str(item.get("base_url") or "").rstrip("/").lower(),
                                       str(item.get("protocol") or "").lower())
                            if dup_key in seen_cloud_keys:
                                continue
                            seen_cloud_keys.add(dup_key)
                        deduped.append(item)
                    if len(deduped) != len(data):
                        self._save(deduped)
                    return deduped
            except Exception:
                pass
        defaults = self._default_providers()
        self._save(defaults)
        return defaults

    def find_provider_by_key(self, api_key: str, exclude_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """檢查指定雲端 API Key 是否已存在於既有清單中（本地免金鑰端點不列入重複判定）。"""
        target_k = sanitize_api_key(api_key)
        if not target_k or target_k == LOCAL_PLACEHOLDER_KEY:
            return None
        for p in self.providers:
            if exclude_id and p.get("id") == exclude_id:
                continue
            if is_local_endpoint(p.get("base_url", "")):
                continue
            existing_k = sanitize_api_key(p.get("api_key", ""))
            if existing_k and existing_k == target_k:
                return p
        return None

    def _save(self, providers: List[Dict[str, Any]]):
        to_save = []
        for p in providers:
            item = dict(p)
            k = item.get("api_key", "")
            if k:
                item["api_key"] = _dpapi_protect(k)
            to_save.append(item)
        self.file_path.write_text(
            json.dumps(to_save, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save(self):
        self._save(self.providers)

    def get_providers(self, mask_keys: bool = True) -> List[Dict[str, Any]]:
        results = []
        for p in self.providers:
            item = dict(p)
            key = item.get("api_key", "").strip()
            item["has_key"] = bool(key)
            if mask_keys:
                item["masked_key"] = (
                    f"{key[:4]}...{key[-4:]}" if len(key) > 8 else ("已設定" if key else "未設定")
                )
                item["api_key"] = ""
            results.append(item)
        return results

    def has_usable_model(self) -> bool:
        """是否至少接好一個能用的模型（任一家雲端填了 Key，或本機端點免 Key）。不假設哪一家。"""
        return any(item.get("has_key") for item in self.get_models_catalog())

    def get_models_catalog(self) -> List[Dict[str, Any]]:
        catalog = []
        for p in self.providers:
            if not p.get("enabled", True):
                continue
            # 本地端點免 Key 即可使用，視同「有 Key」以免被路由器排除
            has_key = bool(p.get("api_key", "").strip()) or is_local_endpoint(p.get("base_url", ""))
            models = p.get("models") or ["default-model"]
            for m in models:
                m_str = m.strip() if isinstance(m, str) else str(m)
                full_id = f"{p['id']}:{m_str}"
                catalog.append({
                    "full_id": full_id,
                    "provider_id": p["id"],
                    "provider_name": p.get("name", p["id"]),
                    "model_id": m_str,
                    "display_name": f"{p.get('name', p['id'])} · {m_str}",
                    "has_key": has_key,
                    "base_url": p.get("base_url", ""),
                    "protocol": p.get("protocol", "openai"),
                })
        return catalog

    def get_connection(self, full_model_id: Optional[str] = None) -> Dict[str, Any]:
        """依 full_model_id (格式 'provider_id:model_name') 取得連線設定"""
        catalog = self.get_models_catalog()

        target_item = None
        if full_model_id:
            for item in catalog:
                if item["full_id"] == full_model_id or item["model_id"] == full_model_id:
                    target_item = item
                    break

        # 優先回傳有 Key 的目標，若無指定則找第一個有 Key 的
        if not target_item:
            for item in catalog:
                if item["has_key"]:
                    target_item = item
                    break

        if not target_item and catalog:
            target_item = catalog[0]

        if target_item:
            # 找到原始 provider 取得未遮罩之 api_key
            prov = next((p for p in self.providers if p["id"] == target_item["provider_id"]), {})
            api_key = prov.get("api_key", "").strip()
            if not api_key and is_local_endpoint(prov.get("base_url", "")):
                api_key = LOCAL_PLACEHOLDER_KEY
            return {
                "provider_id": prov.get("id", ""),
                "provider_name": prov.get("name", ""),
                "model_id": target_item["model_id"],
                "full_id": target_item["full_id"],
                "api_key": api_key,
                "base_url": prov.get("base_url", "").strip(),
                "protocol": prov.get("protocol", "openai"),
            }

        return {
            "provider_id": "",
            "provider_name": "未設定",
            "model_id": "gemini-2.5-pro",
            "full_id": "",
            "api_key": "",
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "protocol": "openai",
        }

    def upsert_provider(self, data: Dict[str, Any], source: str = "User") -> Dict[str, Any]:
        if self.security_guard and hasattr(self.security_guard, "validate_api_provider"):
            valid, err_msg, _ = self.security_guard.validate_api_provider(data, caller_is_agent=(source == "Agent 自主操作"))
            if not valid:
                raise ValueError(err_msg)

        pid = (data.get("id") or f"custom_{len(self.providers) + 1}").strip()
        name = (data.get("name") or pid).strip()
        protocol = data.get("protocol", "openai").strip().lower()
        base_url = data.get("base_url", "").strip()
        new_key = sanitize_api_key(data.get("api_key", ""))
        enabled = data.get("enabled", True)

        raw_models = data.get("models") or []
        if isinstance(raw_models, str):
            raw_list = [m.strip() for m in raw_models.replace("，", ",").split(",") if m.strip()]
        else:
            raw_list = [str(m).strip() for m in raw_models if str(m).strip()]
        models = list(dict.fromkeys([m[7:] if m.startswith("models/") else m for m in raw_list if m]))
        if not models:
            models = ["default-model"]

        # 尋找是否已有此 provider（先查 ID；若 ID 為新項目但同一把雲端 API Key 已存在，強制合併至既有項目，禁止重複新增兩筆）
        idx = next((i for i, p in enumerate(self.providers) if p["id"] == pid), None)
        deduped_existing = False
        if new_key and not is_local_endpoint(base_url):
            dup_prov = self.find_provider_by_key(new_key, exclude_id=(pid if idx is not None else None))
            if dup_prov is not None:
                dup_idx = next((i for i, p in enumerate(self.providers) if p["id"] == dup_prov["id"]), None)
                if dup_idx is not None:
                    if idx is not None and idx != dup_idx:
                        # 若正在把另一筆舊項目改成跟 dup_prov 一樣的 Key，移除多餘那筆並合併至 dup_prov
                        self.providers.pop(idx)
                        dup_idx = next((i for i, p in enumerate(self.providers) if p["id"] == dup_prov["id"]), None)
                    idx = dup_idx
                    pid = dup_prov["id"]
                    deduped_existing = True
                    # 若傳入的是自動編號名稱（例如『Google Gemini (金鑰 #2)』），保留原本既有項目的名稱（如『#1』）
                    if "(金鑰 #" in name and dup_prov.get("name"):
                        name = dup_prov["name"]
        changes = []
        if idx is not None:
            existing = self.providers[idx]
            event_type = "MODIFIED"
            if existing.get("name") != name:
                changes.append(f"名稱: {existing.get('name')} -> {name}")
            if existing.get("base_url") != base_url:
                changes.append(f"端點: {existing.get('base_url')} -> {base_url}")
            if existing.get("protocol") != protocol:
                changes.append(f"協定: {existing.get('protocol')} -> {protocol}")
            if new_key and "..." not in new_key and new_key != existing.get("api_key"):
                changes.append("API Key 已更新")
                existing["api_key"] = new_key
            if existing.get("models") != models:
                changes.append(f"模型清單更新 ({len(models)} 個模型)")
            if not changes:
                changes.append("設定內容覆寫保存")

            existing["name"] = name
            existing["protocol"] = protocol
            existing["base_url"] = base_url
            existing["models"] = models
            existing["enabled"] = enabled
            target = existing
        else:
            event_type = "ADDED"
            changes.append("建立全新 API Provider 項目")
            target = {
                "id": pid,
                "name": name,
                "protocol": protocol,
                "base_url": base_url,
                "api_key": new_key,
                "models": models,
                "enabled": enabled,
            }
            self.providers.append(target)

        self.save()

        # 產生脫敏 Key 資訊供通知使用
        active_key = target.get("api_key", "")
        masked_key = f"{active_key[:4]}...{active_key[-4:]}" if len(active_key) > 8 else ("已設定" if active_key else "未設定")

        info = {
            "id": pid,
            "name": name,
            "protocol": protocol,
            "base_url": base_url,
            "models": models,
            "masked_key": masked_key,
            "changes": changes,
            "source": source,
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        self._notify_change(event_type, info, source=source)
        if deduped_existing:
            return {**target, "deduplicated_existing": True}
        return target

    def delete_provider(self, provider_id: str, source: str = "User") -> bool:
        initial_len = len(self.providers)
        deleted_item = next((p for p in self.providers if p["id"] == provider_id), None)
        self.providers = [p for p in self.providers if p["id"] != provider_id]
        if len(self.providers) < initial_len:
            self.save()
            if deleted_item:
                active_key = deleted_item.get("api_key", "")
                masked_key = f"{active_key[:4]}...{active_key[-4:]}" if len(active_key) > 8 else ("已設定" if active_key else "未設定")
                info = {
                    "id": provider_id,
                    "name": deleted_item.get("name", provider_id),
                    "protocol": deleted_item.get("protocol", "openai"),
                    "base_url": deleted_item.get("base_url", ""),
                    "models": deleted_item.get("models", []),
                    "masked_key": masked_key,
                    "changes": ["已被刪除並從系統中移除"],
                    "source": source,
                    "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
                self._notify_change("DELETED", info, source=source)
            return True
        return False

    async def fetch_available_models(
        self, api_key: str, base_url: str, protocol: str = "openai"
    ) -> Dict[str, Any]:
        """
        向服務商端點動態查詢該 API Key 支援的所有可用模型清單 (支援 Google Gemini 雙通道、OpenAI、Anthropic 等)
        """
        key = sanitize_api_key(api_key)
        url_base = base_url.strip().rstrip("/")
        proto = protocol.lower()

        if not key and is_local_endpoint(url_base):
            key = LOCAL_PLACEHOLDER_KEY
        if not key:
            return {"ok": False, "error": "尚未輸入 API Key！", "models": []}

        # 針對 Google Gemini (專有原生 REST + OpenAI 雙通道自動容錯)
        is_gemini = "googleapis.com" in url_base or key.startswith("AIzaSy")
        if is_gemini:
            gemini_models = await self._fetch_gemini_models_dual_channel(key, url_base)
            if gemini_models.get("ok"):
                return gemini_models
            # 若專有管道未成功，繼續執行通用 OpenAI 相容邏輯

        if not url_base:
            return {"ok": False, "error": "Base URL 端點不能為空！", "models": []}

        try:
            if url_base.endswith("/chat/completions"):
                url_base = url_base[:-len("/chat/completions")]
            elif url_base.endswith("/messages"):
                url_base = url_base[:-len("/messages")]

            if proto == "anthropic":
                url = f"{url_base}/models" if not url_base.endswith("/models") else url_base
                headers = {
                    "x-api-key": key,
                    "anthropic-version": "2023-06-01",
                }
            else:
                url = f"{url_base}/models" if not url_base.endswith("/models") else url_base
                headers = {
                    "Authorization": f"Bearer {key}",
                }

            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.get(url, headers=headers)
                # 若 404 且 url_base 缺少 /v1，嘗試補上 /v1
                if resp.status_code == 404 and not url_base.endswith("/v1") and proto != "anthropic":
                    fallback_url = f"{url_base}/v1/models"
                    resp = await client.get(fallback_url, headers=headers)

                if resp.status_code >= 300:
                    return {
                        "ok": False,
                        "error": f"HTTP {resp.status_code}: {resp.text[:200]}",
                        "models": [],
                    }
                data = resp.json()
                models: List[str] = []
                if isinstance(data, dict):
                    if "data" in data and isinstance(data["data"], list):
                        for item in data["data"]:
                            if isinstance(item, dict) and "id" in item:
                                models.append(str(item["id"]))
                            elif isinstance(item, str):
                                models.append(item)
                    elif "models" in data and isinstance(data["models"], list):
                        for item in data["models"]:
                            if isinstance(item, dict):
                                mid = item.get("id") or item.get("name")
                                if mid:
                                    if str(mid).startswith("models/"):
                                        mid = str(mid)[7:]
                                    models.append(str(mid))
                            elif isinstance(item, str):
                                models.append(item)
                elif isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and "id" in item:
                            models.append(str(item["id"]))
                        elif isinstance(item, str):
                            models.append(item)

                models = self._sort_and_filter_models(models)
                return {
                    "ok": True,
                    "models": models,
                    "count": len(models),
                    "message": f"成功獲取 {len(models)} 個可用模型",
                }
        except Exception as e:
            return {"ok": False, "error": f"抓取模型清單失敗：{e}", "models": []}

    async def _fetch_gemini_models_dual_channel(self, api_key: str, base_url: str) -> Dict[str, Any]:
        """
        Google Gemini 雙通道模型抓取：
        1. 優先嘗試 OpenAI 相容端點 (/v1beta/openai/models)
        2. 容錯降級嘗試 Google 官方原生端點 (/v1beta/models?key=...)
        3. 自動過濾出具備文字/對話生成能力 (generateContent) 的可用模型
        """
        async with httpx.AsyncClient(timeout=10.0) as client:
            # 通道 1: OpenAI 相容端點（Google 回傳 id 常帶 'models/' 前綴，統一剝除以相容 /chat/completions）
            openai_url = "https://generativelanguage.googleapis.com/v1beta/openai/models"
            try:
                r1 = await client.get(openai_url, headers={"Authorization": f"Bearer {api_key}"})
                if r1.status_code == 200:
                    data = r1.json()
                    raw_ids = [
                        (m["id"][7:] if str(m["id"]).startswith("models/") else str(m["id"]))
                        for m in data.get("data", [])
                        if isinstance(m, dict) and "id" in m
                    ]
                    models = [mid for mid in raw_ids if is_chat_capable_model_name(mid)]
                    if models:
                        sorted_models = self._sort_and_filter_models(models)
                        return {"ok": True, "models": sorted_models, "count": len(sorted_models), "source": "gemini_openai"}
            except Exception:
                pass

            # 通道 2: Google 官方原生端點 (支援 query param 或 header)
            native_url = f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}"
            try:
                r2 = await client.get(native_url, headers={"x-goog-api-key": api_key})
                if r2.status_code == 200:
                    data = r2.json()
                    models = []
                    for item in data.get("models", []):
                        if not isinstance(item, dict):
                            continue
                        name = item.get("name", "")
                        if name.startswith("models/"):
                            name = name[7:]
                        methods = item.get("supportedGenerationMethods", [])
                        # 僅保留支援生成對話/文字內容且非純語音/影像/實驗代號的模型
                        if ("generateContent" in methods or not methods) and is_chat_capable_model_name(name):
                            models.append(name)
                    if models:
                        sorted_models = self._sort_and_filter_models(models)
                        return {"ok": True, "models": sorted_models, "count": len(sorted_models), "source": "gemini_native"}
                elif r2.status_code >= 400:
                    return {"ok": False, "error": f"Google 端點回應 HTTP {r2.status_code}: {r2.text[:200]}", "models": []}
            except Exception as e:
                return {"ok": False, "error": f"Google Gemini 端點連線失敗: {e}", "models": []}

        return {"ok": False, "error": "無法從 Google Gemini 端點取得模型清單 (請檢查 API Key 是否正確或網路是否通暢)", "models": []}

    def _sort_and_filter_models(self, models: List[str]) -> List[str]:
        """將抓取到的模型進行去重與動態世代排序（自動識別最新世代如 Gemini 4 / GPT-5 / Claude 4 置頂，並將非對話模型排至末尾）"""
        import re as _re
        cleaned_in = [
            (m.strip()[7:] if m.strip().startswith("models/") else m.strip())
            for m in models
            if m and m.strip()
        ]
        unique = list(dict.fromkeys(cleaned_in))

        def priority(name: str) -> tuple:
            nl = name.lower()
            if not is_chat_capable_model_name(nl):
                return (99, 0.0, nl)
            # 動態解析主版本號（如 gemini-4.0 -> 4.0, gemini-2.5 -> 2.5, gpt-5 -> 5.0, claude-4 -> 4.0）
            m_ver = _re.search(r"(?:gemini|gpt|claude|deepseek|llama|qwen)[-_]?(\d+(?:\.\d+)?)", nl)
            ver = float(m_ver.group(1)) if m_ver else 0.0
            if "gemini-" in nl or nl.startswith("gemini"):
                return (1, -ver, nl)
            if "claude-" in nl or nl.startswith("claude"):
                return (2, -ver, nl)
            if nl.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-")):
                o_ver = _re.search(r"\bo(\d+)\b", nl)
                eff = float(o_ver.group(1)) + 1.5 if o_ver else ver
                return (3, -eff, nl)
            if "deepseek" in nl:
                return (4, -ver, nl)
            return (20, -ver, nl)

        unique.sort(key=priority)
        return unique

    async def refresh_all_provider_models(self) -> Dict[str, Any]:
        """
        自動走訪所有已設定金鑰（或本地端點）的 API Provider，主動向官方端點抓取最新模型清單
        （例如 Google 發布新一代 Gemini 4、OpenAI / Anthropic 發布新模型時自動併入，不刪除使用者既有模型）。
        """
        added_total = 0
        updated_providers: List[str] = []
        new_models_by_provider: Dict[str, List[str]] = {}

        for p in list(self.providers):
            if not p.get("enabled", True):
                continue
            base_url = str(p.get("base_url") or "").strip()
            api_key = str(p.get("api_key") or "").strip()
            protocol = str(p.get("protocol") or "openai").strip()
            if not base_url:
                continue
            if not api_key and not is_local_endpoint(base_url):
                continue

            res = await self.fetch_available_models(api_key=api_key, base_url=base_url, protocol=protocol)
            if not res.get("ok") or not res.get("models"):
                continue

            fetched = [m for m in res["models"] if is_chat_capable_model_name(m)]
            if not fetched:
                continue

            existing = list(p.get("models") or [])
            existing_set = set(existing)
            fresh = [m for m in fetched if m not in existing_set]
            if fresh:
                merged = self._sort_and_filter_models(existing + fresh)
                p["models"] = merged
                added_total += len(fresh)
                updated_providers.append(p["id"])
                new_models_by_provider[p["id"]] = fresh[:10]

        if added_total > 0:
            self._save(self.providers)
        return {
            "ok": True,
            "added_count": added_total,
            "updated_providers": updated_providers,
            "new_models": new_models_by_provider,
        }

    # 針對無專屬前綴（如 Mistral 純英數金鑰）或通用 sk- 金鑰，於預設端點回 401 時並行自動探測官方服務商
    _AMBIGUOUS_SK_OFFICIAL_ENDPOINTS = (
        ("Mistral AI", "openai", "https://api.mistral.ai/v1"),
        ("DeepSeek", "openai", "https://api.deepseek.com/v1"),
        ("OpenAI 官方", "openai", "https://api.openai.com/v1"),
        ("OpenRouter", "openai", "https://openrouter.ai/api/v1"),
        ("Together AI", "openai", "https://api.together.xyz/v1"),
        ("Cohere", "openai", "https://api.cohere.com/compatibility/v1"),
        ("Cerebras", "openai", "https://api.cerebras.ai/v1"),
        ("SambaNova", "openai", "https://api.sambanova.ai/v1"),
        ("Moonshot Kimi", "openai", "https://api.moonshot.cn/v1"),
        ("SiliconFlow", "openai", "https://api.siliconflow.cn/v1"),
        ("阿里雲百煉 Qwen", "openai", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    )

    @staticmethod
    def _is_auth_invalid_response(status_code: int, body_text: str) -> bool:
        bl = (body_text or "").lower()
        if status_code == 401:
            return True
        if status_code in (400, 403) and any(
            sig in bl
            for sig in (
                "api_key_invalid",
                "api key not valid",
                "invalid_api_key",
                "incorrect api key",
                "authentication_error",
                "invalid x-api-key",
                "unauthorized",
            )
        ):
            return True
        return False

    async def _probe_ambiguous_sk_endpoint(self, key: str, current_url: str) -> Optional[Dict[str, Any]]:
        """當通用 sk-... 金鑰在預設端點回 401 時，並行向各官方 /models 端點驗證屬於哪一家服務商。"""
        cur_norm = current_url.rstrip("/").lower()

        async def _try_one(comp: str, proto: str, b_url: str) -> Optional[Dict[str, Any]]:
            if b_url.rstrip("/").lower() == cur_norm:
                return None
            res = await self.fetch_available_models(api_key=key, base_url=b_url, protocol=proto)
            if res.get("ok") and res.get("models"):
                return {"company": comp, "protocol": proto, "base_url": b_url, "models": res["models"]}
            return None

        tasks = [_try_one(c, p, u) for c, p, u in self._AMBIGUOUS_SK_OFFICIAL_ENDPOINTS]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for item in results:
            if isinstance(item, dict) and item.get("base_url"):
                return item
        return None

    async def test_connection_params(
        self,
        api_key: str,
        base_url: str,
        protocol: str = "openai",
        test_model: Optional[str] = None,
        candidate_models: Optional[List[str]] = None,
        allow_endpoint_probe: bool = False,
        provider_name: str = "",
        probe_other_providers: bool = False,
    ) -> Dict[str, Any]:
        """
        多階段智慧 API Key 與模型連線驗證：
        1. 自動清理誤貼空白／引號／Bearer 前綴，並依金鑰前綴或名稱修正被誤填為預設 OpenAI 的 Base URL。
        2. 先透過 /models 驗證金鑰有效並動態取得該帳號支援的模型；若預設端點回 401 且允許自動探測，自動並行匹配正確官方端點。
        3. 若單一首選模型遇 404（已下架）、429（該預覽模型免費層配額為 0）、503（單一模型尖峰擁塞）或 400（推理模型不接受 max_tokens），
           優先切換高可用常駐模型實測，找到真正可回傳 HTTP 200 的模型並回報 working_model！
        """
        from core.key_detector import ApiKeyDetector
        key = sanitize_api_key(api_key)
        url_base = base_url.strip().rstrip("/")
        proto = (protocol or "openai").strip().lower()

        if not key and is_local_endpoint(url_base):
            key = LOCAL_PLACEHOLDER_KEY
        if not key:
            return {"ok": False, "error": "尚未填入 API Key！"}

        detected_company = ""
        # 若允許端點校正（使用者未手動鎖定自建端點），且目前端點為空或停留在預設 api.openai.com，先用金鑰前綴＋名稱智慧校正端點
        if allow_endpoint_probe or not url_base:
            det = ApiKeyDetector().detect_and_suggest(key, [], manual_override_name=provider_name or None)
            if det.get("detected") and det.get("base_url"):
                det_url = det["base_url"].rstrip("/")
                if not url_base or (url_base.lower() == "https://api.openai.com/v1" and det_url.lower() != "https://api.openai.com/v1"):
                    url_base = det_url
                    proto = det["protocol"]
                    detected_company = det["company"]
                    if test_model and test_model.startswith("gpt-"):
                        sugg = det.get("suggested_models") or []
                        test_model = sugg[0] if sugg else None
                    if candidate_models and all(str(cm).startswith("gpt-") for cm in candidate_models):
                        candidate_models = list(det.get("suggested_models") or [])

        if not url_base:
            return {"ok": False, "error": "端點 Base URL 不得為空！"}

        models_verified_ok = False
        fetched_chat_models: List[str] = []

        # Stage 1: 查詢 /models 驗證金鑰並取得真實可用模型清單
        if not is_local_endpoint(url_base):
            m_res = await self.fetch_available_models(api_key=key, base_url=url_base, protocol=proto)
            if m_res.get("ok") and m_res.get("models"):
                models_verified_ok = True
                fetched_chat_models = [m for m in m_res["models"] if is_chat_capable_model_name(m)]
            else:
                err_txt = str(m_res.get("error") or "")
                auth_failed = "401" in err_txt or "invalid" in err_txt.lower() or "unauthorized" in err_txt.lower()
                if allow_endpoint_probe and auth_failed and not probe_other_providers:
                    # 認不出的金鑰不能拿去其他服務商一家一家試（等於把金鑰送給十家第三方）
                    return {
                        "ok": False, "invalid_key": True,
                        "error": (f"API Key 在 {url_base} 驗證失敗：{err_txt}。如果這是其他服務商的金鑰，"
                                  "請在「服務商」選擇正確的公司，或填入它的 Base URL 後再測試。"),
                    }
                if (
                    allow_endpoint_probe and probe_other_providers and auth_failed
                ):
                    matched_ep = await self._probe_ambiguous_sk_endpoint(key, url_base)
                    if matched_ep:
                        url_base = matched_ep["base_url"]
                        proto = matched_ep["protocol"]
                        detected_company = matched_ep["company"]
                        models_verified_ok = True
                        fetched_chat_models = [m for m in matched_ep["models"] if is_chat_capable_model_name(m)]
                        if test_model and test_model.startswith("gpt-"):
                            test_model = fetched_chat_models[0] if fetched_chat_models else None
                        if candidate_models and all(str(cm).startswith("gpt-") for cm in candidate_models):
                            candidate_models = list(fetched_chat_models[:4])
                elif self._is_auth_invalid_response(401 if "HTTP 401" in err_txt else 400, err_txt):
                    return {"ok": False, "invalid_key": True, "error": f"API Key 無效或端點不符：{err_txt}"}

        # Stage 2: 組裝待測候選模型佇列（首選模型第 1 順位，緊接著放入常駐高可用模型於第 2~4 順位，避免被數十個預覽模型擠出前 6 名！）
        probe_queue: List[str] = []

        def _push_cand(m_name: Optional[str]):
            if not m_name:
                return
            c = m_name.strip()
            if c.startswith("models/"):
                c = c[7:]
            if c and c != "default-model" and c not in probe_queue and is_chat_capable_model_name(c):
                probe_queue.append(c)

        _push_cand(test_model)

        # 緊接在首選模型之後優先排入常駐高可用輕量模型（防止前排滿滿都是免費配額為 0 的預覽模型）
        if "googleapis.com" in url_base or key.startswith("AIza"):
            for gm in ("gemini-2.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-2.0-flash"):
                if not fetched_chat_models or gm in fetched_chat_models:
                    _push_cand(gm)
        elif "openrouter.ai" in url_base:
            for orm in ("openai/gpt-4o-mini", "google/gemini-2.5-flash"):
                _push_cand(orm)
            for fm in fetched_chat_models:
                if fm.endswith(":free"):
                    _push_cand(fm)
                    break
        elif "mistral.ai" in url_base:
            for mm in ("open-mistral-nemo", "mistral-small-latest", "codestral-latest"):
                if not fetched_chat_models or mm in fetched_chat_models:
                    _push_cand(mm)

        for cm in (candidate_models or []):
            _push_cand(cm)

        for fm in fetched_chat_models:
            _push_cand(fm)

        if not probe_queue:
            probe_queue.append("gpt-4o-mini" if proto == "openai" else "claude-3-5-haiku-latest")

        probe_queue = probe_queue[:6]
        orig_first = (test_model or "").strip().removeprefix("models/")
        last_error = ""
        all_transient_503_or_429 = True
        saw_billing_402 = False

        try:
            import time as _time
            _t_start = _time.monotonic()
            async with httpx.AsyncClient(timeout=12.0) as client:
                for cand_model in probe_queue:
                    if proto == "anthropic":
                        url = f"{url_base}/messages" if not url_base.endswith("/messages") else url_base
                        headers = {
                            "x-api-key": key,
                            "anthropic-version": "2023-06-01",
                            "Content-Type": "application/json",
                        }
                        payload: Dict[str, Any] = {
                            "model": cand_model,
                            "max_tokens": 16,
                            "messages": [{"role": "user", "content": "ping"}],
                        }
                    else:
                        url = url_base if url_base.endswith("/chat/completions") else f"{url_base}/chat/completions"
                        headers = {
                            "Authorization": f"Bearer {key}",
                            "Content-Type": "application/json",
                        }
                        payload = {
                            "model": cand_model,
                            "messages": [{"role": "user", "content": "ping"}],
                            "max_tokens": 16,
                        }

                    # 介面最多等 25 秒：剩不到一次請求的時間就停，回報目前為止的結果，而不是讓介面整個逾時
                    if _time.monotonic() - _t_start > 18.0:
                        last_error = last_error or "測試逾時"
                        break
                    try:
                        resp = await client.post(url, headers=headers, json=payload)
                    except (httpx.TimeoutException, httpx.TransportError) as net_e:
                        # 單一模型回應太慢或連線中斷：換下一個候選模型，不要讓整個測試失敗
                        last_error = f"{cand_model} 沒有回應（{type(net_e).__name__}）"
                        continue
                    # OpenAI o1 / o3 / gpt-5 等推理模型不接受 max_tokens（要求 max_completion_tokens 或省略）
                    if resp.status_code == 400 and proto != "anthropic" and "max_tokens" in resp.text:
                        retry_payload = {
                            "model": cand_model,
                            "messages": [{"role": "user", "content": "ping"}],
                            "max_completion_tokens": 32,
                        }
                        resp = await client.post(url, headers=headers, json=retry_payload)
                        if resp.status_code == 400 and "max_completion_tokens" in resp.text:
                            resp = await client.post(
                                url,
                                headers=headers,
                                json={"model": cand_model, "messages": [{"role": "user", "content": "ping"}]},
                            )

                    if resp.status_code < 300:
                        switched = bool(orig_first and cand_model != orig_first)
                        note = f"（原首選 `{orig_first}` 無配額或已停用，已自動切換為可用模型 `[{cand_model}]`）" if switched else ""
                        ep_note = f"（已自動匹配官方端點：{detected_company}）" if detected_company else ""
                        return {
                            "ok": True,
                            "working_model": cand_model,
                            "switched_model": switched,
                            "detected_base_url": url_base,
                            "detected_protocol": proto,
                            "detected_company": detected_company,
                            "fetched_models": fetched_chat_models,
                            "message": f"✅ 連線成功！HTTP {resp.status_code}，模型 [{cand_model}] 回應正常。{note}{ep_note}",
                        }

                    body_snip = resp.text[:300]
                    last_error = f"HTTP {resp.status_code} ({cand_model}): {body_snip}"
                    if self._is_auth_invalid_response(resp.status_code, body_snip):
                        return {"ok": False, "invalid_key": True, "error": f"API Key 驗證失敗（HTTP {resp.status_code}）：{body_snip}"}
                    if resp.status_code == 402:
                        saw_billing_402 = True
                    if resp.status_code not in (402, 429, 502, 503, 504):
                        all_transient_503_or_429 = False

            # 若 /models 已成功驗證金鑰且取得模型清單（100% 證明金鑰有效），僅因帳號尚未開通方案 (402) 或端點暫時限流 (429/503)，仍允許儲存並給出精確說明
            if models_verified_ok and fetched_chat_models and (all_transient_503_or_429 or saw_billing_402):
                best_m = fetched_chat_models[0] if (saw_billing_402 and fetched_chat_models) else probe_queue[0]
                if saw_billing_402:
                    msg_ok = (
                        f"✅ API Key 本身驗證有效（已成功連通並取得 {len(fetched_chat_models)} 個模型）！\n"
                        f"⚠️ 提醒：服務商推論端點回傳 HTTP 402（帳號尚未啟用免費實驗方案或尚未設定 API 額度），請至該服務商後台開啟方案後即可開始對話。"
                    )
                else:
                    msg_ok = (
                        f"✅ API Key 驗證有效（已成功連通並取得 {len(fetched_chat_models)} 個模型）！\n"
                        f"註：目前服務商推論端點暫時尖峰限流／忙碌（{last_error[:120]}），金鑰本身正常可用。"
                    )
                return {
                    "ok": True,
                    "working_model": best_m,
                    "degraded_warning": True,
                    "billing_notice": saw_billing_402,
                    "detected_base_url": url_base,
                    "detected_protocol": proto,
                    "detected_company": detected_company,
                    "fetched_models": fetched_chat_models,
                    "message": msg_ok,
                }
            return {"ok": False, "error": last_error or "連線測試未通過"}
        except Exception as e:
            return {"ok": False, "error": f"連線例外：{type(e).__name__} {e}".strip()}

    async def test_connection(self, provider_id: str) -> Dict[str, Any]:
        """測試指定 Provider 的 API Key 與端點連線（自動支援候選模型容錯）"""
        prov = next((p for p in self.providers if p["id"] == provider_id), None)
        if not prov:
            return {"ok": False, "error": f"找不到 Provider ID: {provider_id}"}

        api_key = prov.get("api_key", "").strip()
        base_url = prov.get("base_url", "").strip().rstrip("/")
        protocol = prov.get("protocol", "openai")
        models = prov.get("models") or ["gemini-2.5-flash"]
        test_model = models[0] if models else None

        return await self.test_connection_params(
            api_key,
            base_url,
            protocol,
            test_model=test_model,
            candidate_models=models,
            allow_endpoint_probe=(base_url == "https://api.openai.com/v1"),
            provider_name=prov.get("name", ""),
        )
