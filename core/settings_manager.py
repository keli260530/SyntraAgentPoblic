import datetime
import hashlib
import json
import os
import secrets
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.permissions import default_permissions

# 智慧路由「最後手段」：每個可用模型都失敗、也沒有快恢復的，才在餘額只付得起較短回覆的模型上縮短上限試一次
SHORT_BUDGET_MIN, SHORT_BUDGET_MAX = 1024, 16384
ROUTING_DEFAULTS: Dict[str, Any] = {"short_budget_enabled": True, "short_budget_min_tokens": 4096}


def routing_settings(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """讀出路由設定（缺的欄位用預設值補上）。"""
    out = dict(ROUTING_DEFAULTS)
    r = (raw or {}).get("routing")
    if isinstance(r, dict):
        out.update({k: r[k] for k in ROUTING_DEFAULTS if k in r})
    return out


class SettingsManager:
    """
    管理 Agent 的本機設定、資安 PIN 碼雜湊驗證、Discord Bot 設定與 OpenCode 自訂路徑。
    """

    def __init__(self, data_dir: Optional[Path] = None):
        from core import runtime_paths as _rp
        self._custom_data_dir = data_dir is not None
        self.base_dir = _rp.runtime_base_dir()
        self.data_dir = Path(data_dir) if data_dir is not None else _rp.writable_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_file = self.data_dir / "settings.json"
        self.audit_log_file = self.data_dir / "audit_log.jsonl"
        self.session_token = secrets.token_urlsafe(24)
        self._settings: Dict[str, Any] = self._load()

    def _default_settings(self) -> Dict[str, Any]:
        # 預設交易安全 PIN 為 "0000" 的雜湊，提示使用者可在 UI 修改
        default_salt = secrets.token_hex(8)
        default_pin_hash = self._hash_pin("0000", default_salt)
        return {
            "language": "zh_TW",
            "selected_model": "",
            "custom_opencode_paths": [],
            "custom_providers": [],
            "discord": {
                "enabled": False,
                "bot_token": "",
                "channel_id": "",
                "webhook_url": "",
                "notify_on_web": True,
                "notify_on_supervision": True,
                "notify_on_security": True,
            },
            "security": {
                "pin_salt": default_salt,
                "pin_hash": default_pin_hash,
                "pin_is_default": True,
                "redact_sensitive_windows": True,
                "strict_transaction_block": True,
                "trusted_domains": [
                    "github.com",
                    "stackoverflow.com",
                    "docs.python.org",
                    "developer.mozilla.org",
                    "pypi.org",
                    "npmjs.com",
                    "google.com",
                    "bing.com",
                    "duckduckgo.com",
                ],
            },
            "dnd": {
                "auto_detect_game": True,
                "auto_detect_video": True,
                "protect_homework_focus": True,
                "user_idle_Wait_seconds": 4.0,
                "manual_dnd": False,
            },
            "supervisor": {
                "max_consecutive_failures": 3,
                "poll_interval_seconds": 5.0,
                "auto_send_feedback": True,
            },
            "autostart_enabled": True,
            "onboarding_completed": False,
            "permissions": default_permissions(),
        }

    def _hash_pin(self, pin: str, salt: str) -> str:
        return hashlib.sha256(f"{salt}:{pin.strip()}".encode("utf-8")).hexdigest()

    def _load(self) -> Dict[str, Any]:
        defaults = self._default_settings()
        if self.settings_file.exists():
            try:
                loaded = json.loads(self.settings_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        if isinstance(v, dict) and isinstance(defaults.get(k), dict):
                            defaults[k].update(v)
                        else:
                            defaults[k] = v
            except Exception:
                pass
        self._save_dict(defaults)
        return defaults

    def _save_dict(self, data: Dict[str, Any]):
        self.settings_file.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def save(self):
        self._save_dict(self._settings)

    def get_all(self, mask_secrets: bool = True) -> Dict[str, Any]:
        data = json.loads(json.dumps(self._settings))
        if mask_secrets:
            sec = data.get("security", {})
            sec.pop("pin_hash", None)
            sec.pop("pin_salt", None)
            disc = data.get("discord", {})
            token = disc.get("bot_token", "")
            disc["has_bot_token"] = bool(token)
            disc["bot_token_masked"] = (
                f"{token[:6]}...{token[-4:]}" if len(token) > 12 else ("已設定" if token else "")
            )
            disc.pop("bot_token", None)
            tg = data.get("telegram") or {}
            tok = str(tg.pop("bot_token", "") or "")
            if tg or tok:
                tg["has_bot_token"] = bool(tok)
                data["telegram"] = tg
            ln = data.get("line") or {}
            ln_secret = str(ln.pop("channel_secret", "") or "")
            ln_token = str(ln.pop("access_token", "") or "")
            if ln or ln_secret or ln_token:
                ln["has_channel_secret"] = bool(ln_secret)
                ln["has_access_token"] = bool(ln_token)
                data["line"] = ln
            wh = data.get("webhook") or {}
            sec = str(wh.pop("secret", "") or "")
            if wh or sec:
                wh["has_secret"] = bool(sec)
                data["webhook"] = wh
        return data

    def get_raw(self) -> Dict[str, Any]:
        return self._settings

    def get(self, key: str, default: Any = None) -> Any:
        """安全取得單一設定項"""
        return self._settings.get(key, default)

    def set(self, key: str, value: Any):
        """安全設定並即時持久化單一設定項"""
        self._settings[key] = value
        self.save()

    def get_language(self) -> str:
        return self._settings.get("language", "zh_TW")

    def set_language(self, lang: str):
        self._settings["language"] = str(lang)
        self.save()

    def update_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if "language" in payload and str(payload["language"]).strip():
            self._settings["language"] = str(payload["language"]).strip()
        if "selected_model" in payload:
            self._settings["selected_model"] = str(payload["selected_model"])
        if "custom_opencode_paths" in payload and isinstance(payload["custom_opencode_paths"], list):
            self._settings["custom_opencode_paths"] = [
                str(p).strip() for p in payload["custom_opencode_paths"] if str(p).strip()
            ]
        if "custom_providers" in payload and isinstance(payload["custom_providers"], list):
            self._settings["custom_providers"] = payload["custom_providers"]

        if "discord" in payload and isinstance(payload["discord"], dict):
            d_in = payload["discord"]
            for k in ("enabled", "channel_id", "webhook_url", "notify_on_web", "notify_on_supervision", "notify_on_security"):
                if k in d_in:
                    self._settings["discord"][k] = d_in[k]
            if "bot_token" in d_in and d_in["bot_token"] and "..." not in str(d_in["bot_token"]):
                self._settings["discord"]["bot_token"] = str(d_in["bot_token"]).strip()
            if "allowed_user_ids" in d_in:   # 誰可以從 Discord 下指令（空白＝誰都不行）
                raw = d_in["allowed_user_ids"]
                if isinstance(raw, str):
                    raw = raw.replace("，", ",").split(",")
                self._settings["discord"]["allowed_user_ids"] = [str(x).strip() for x in raw or [] if str(x).strip()]

        # 治理等級與它管的單獨選項（空字串＝跟著治理等級）
        if payload.get("governance_level") in ("relaxed", "balanced", "strict"):
            self._settings["governance_level"] = payload["governance_level"]
        for key, ok in (("answer_verification", ("", "off", "auto", "always")), ("ensemble_voting", ("", "off", "auto"))):
            if key in payload and str(payload[key] or "") in ok:
                if payload[key]:
                    self._settings[key] = str(payload[key])
                else:
                    self._settings.pop(key, None)
        if any(k in payload for k in ("governance_level", "answer_verification", "ensemble_voting")):
            try:
                from core import governance as _gov
                _gov.apply_runtime(self._settings)
            except Exception:
                pass

        # Telegram 雙向遠端（Token 只在有填新值時更新）
        if isinstance(payload.get("telegram"), dict):
            t_in, t_out = payload["telegram"], self._settings.setdefault("telegram", {})
            for k in ("enabled", "notify_on_security"):
                if k in t_in:
                    t_out[k] = bool(t_in[k])
            if "allowed_chat_ids" in t_in:
                raw_ids = t_in["allowed_chat_ids"]
                if isinstance(raw_ids, str):
                    raw_ids = raw_ids.replace("，", ",").split(",")
                t_out["allowed_chat_ids"] = [str(x).strip() for x in raw_ids or [] if str(x).strip()]
            if str(t_in.get("bot_token") or "").strip():
                t_out["bot_token"] = str(t_in["bot_token"]).strip()
        # LINE 雙向遠端（密鑰／Token 只在有填新值時更新）
        if isinstance(payload.get("line"), dict):
            l_in, l_out = payload["line"], self._settings.setdefault("line", {})
            for k in ("enabled", "notify_on_security", "auto_tunnel"):
                if k in l_in:
                    l_out[k] = bool(l_in[k])
            if "allowed_user_ids" in l_in:
                raw_ids = l_in["allowed_user_ids"]
                if isinstance(raw_ids, str):
                    raw_ids = raw_ids.replace("，", ",").split(",")
                l_out["allowed_user_ids"] = [str(x).strip() for x in raw_ids or [] if str(x).strip()]
            if "public_url" in l_in:
                l_out["public_url"] = str(l_in["public_url"] or "").strip()
            if "port" in l_in:
                try:
                    l_out["port"] = max(1024, min(65535, int(l_in["port"])))
                except (TypeError, ValueError):
                    pass
            for k in ("channel_secret", "access_token"):
                if str(l_in.get(k) or "").strip():
                    l_out[k] = str(l_in[k]).strip()
        # 通用 Webhook（密鑰由程式產生，只能「重新產生」不能手填）
        if isinstance(payload.get("webhook"), dict):
            w_in, w_out = payload["webhook"], self._settings.setdefault("webhook", {})
            for k in ("enabled", "allow_task_field"):
                if k in w_in:
                    w_out[k] = bool(w_in[k])
            if "host" in w_in and str(w_in["host"]).strip():
                w_out["host"] = str(w_in["host"]).strip()
            if "port" in w_in:
                try:
                    w_out["port"] = max(1024, min(65535, int(w_in["port"])))
                except (TypeError, ValueError):
                    pass
            if "instructions" in w_in:
                w_out["instructions"] = str(w_in["instructions"] or "")[:2000]
            if w_in.get("regenerate_secret") or (w_out.get("enabled") and not w_out.get("secret")):
                import secrets as _secrets
                w_out["secret"] = _secrets.token_urlsafe(32)

        if "dnd" in payload and isinstance(payload["dnd"], dict):
            self._settings["dnd"].update(payload["dnd"])

        if "supervisor" in payload and isinstance(payload["supervisor"], dict):
            self._settings["supervisor"].update(payload["supervisor"])

        if "routing" in payload and isinstance(payload["routing"], dict):
            r_in, r_out = payload["routing"], self._settings.setdefault("routing", dict(ROUTING_DEFAULTS))
            if "short_budget_enabled" in r_in:
                r_out["short_budget_enabled"] = bool(r_in["short_budget_enabled"])
            if "short_budget_min_tokens" in r_in:
                try:
                    n = int(r_in["short_budget_min_tokens"])
                except (TypeError, ValueError):
                    n = ROUTING_DEFAULTS["short_budget_min_tokens"]
                r_out["short_budget_min_tokens"] = max(SHORT_BUDGET_MIN, min(SHORT_BUDGET_MAX, n))

        if "permissions" in payload and isinstance(payload["permissions"], dict):
            perms = self._settings.setdefault("permissions", default_permissions())
            for section in ("google_scopes", "agent", "features", "apps"):
                if isinstance(payload["permissions"].get(section), dict):
                    perms.setdefault(section, {}).update(payload["permissions"][section])
            if "precedent_auto_approve" in payload["permissions"]:  # 依前例自動核准開關
                perms["precedent_auto_approve"] = bool(payload["permissions"]["precedent_auto_approve"])

        if "security" in payload and isinstance(payload["security"], dict):
            s_in = payload["security"]
            for k in ("redact_sensitive_windows", "strict_transaction_block", "trusted_domains"):
                if k in s_in:
                    self._settings["security"][k] = s_in[k]
            if "new_pin" in s_in and str(s_in["new_pin"]).strip():
                self.set_pin(str(s_in["new_pin"]).strip())

        self.save()
        return self.get_all(mask_secrets=True)

    def set_pin(self, new_pin: str):
        salt = secrets.token_hex(8)
        self._settings["security"]["pin_salt"] = salt
        self._settings["security"]["pin_hash"] = self._hash_pin(new_pin, salt)
        self._settings["security"]["pin_is_default"] = False
        self.save()

    def verify_pin(self, pin: str) -> bool:
        sec = self._settings.get("security", {})
        salt = sec.get("pin_salt", "")
        expected = sec.get("pin_hash", "")
        if not salt or not expected:
            return False
        return secrets.compare_digest(self._hash_pin(pin, salt), expected)

    def append_audit_log(self, event_type: str, detail: Dict[str, Any]):
        import datetime

        record = {
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
            "type": event_type,
            **detail,
        }
        try:
            with self.audit_log_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def get_recent_audit_logs(self, limit: int = 50, filter_type: Optional[str] = None) -> List[Dict[str, Any]]:
        if not self.audit_log_file.exists():
            return []
        lines = self.audit_log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        results = []
        for line in reversed(lines):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
                if filter_type and item.get("type") != filter_type:
                    continue
                results.append(item)
                if len(results) >= limit:
                    break
            except Exception:
                continue
        return results

    def _onboarding_marker_file(self) -> Optional[Path]:
        """跨搬移／跨重開機的首次引導已顯示標記檔（自訂 data_dir 測試環境不共用本機標記）。"""
        if getattr(self, "_custom_data_dir", False):
            return None
        appdata = os.environ.get("APPDATA", "")
        base = Path(appdata) / "SyntraHub" if appdata else (Path.home() / "AppData" / "Roaming" / "SyntraHub")
        return base / ".onboarding_shown"

    def is_onboarding_completed(self) -> bool:
        if bool(self._settings.get("onboarding_completed", False)):
            return True
        marker = self._onboarding_marker_file()
        return bool(marker and marker.exists())

    def set_onboarding_completed(self, completed: bool = True) -> None:
        self._settings["onboarding_completed"] = bool(completed)
        self.save()
        marker = self._onboarding_marker_file()
        if marker is not None:
            try:
                if completed:
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.write_text(datetime.datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
                else:
                    marker.unlink(missing_ok=True)
            except Exception:
                pass
