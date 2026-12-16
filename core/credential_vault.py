# -*- coding: utf-8 -*-
"""
core/credential_vault.py
========================
「個人資訊」（加密）：存放個人基本資料、信用卡、帳號密碼、證件號碼。
（模型用的 API 金鑰不在這裡，統一在「設定 → API」管理，不重複。）

- 位置：使用者資料夾（預設「文件\\Syntra\\vault\\credentials.svault」），不在程式資料夾，重裝／更新不會動到。
- 加密：Windows DPAPI（只有同一台電腦、同一個 Windows 帳號解得開）。沒有 DPAPI 時拒絕存檔，絕不退回明文。
- 每一筆都有獨立的「AI 使用權限」：
    deny = 禁止（AI 連這筆存在都不知道）
    ask  = 每次使用前問使用者
    auto = AI 可自行使用（只在目標視窗的網址網域／執行檔符合「適用網站或程式」時；否則仍會詢問）
  信用卡最高只能到 ask，而且每次都要輸入 PIN（README：嚴禁 Agent 主動付款）。
- AI 永遠看不到實際內容：工具只回傳名稱、類型、可填欄位；真正的值由程式直接填進輸入框。
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from core import runtime_paths as _rp
from core import secure_store

VAULT_FORMAT = 1
POLICIES = ("deny", "ask", "auto")
POLICY_LABELS = {"deny": "🚫 禁止 AI 使用", "ask": "❓ 每次使用前問我", "auto": "✅ AI 可自行使用"}

# 每種類型的欄位：(欄位代號, 顯示名稱, 是否為機密)
KINDS: Dict[str, Dict[str, Any]] = {
    "login": {"label": "🔑 帳號密碼", "fields": [
        ("username", "帳號", False), ("password", "密碼", True), ("url", "網址", False)]},
    "card": {"label": "💳 信用卡", "fields": [
        ("holder", "持卡人姓名", False), ("number", "卡號", True), ("expiry", "有效期限 (MM/YY)", True),
        ("cvc", "安全碼", True)]},
    # 日常填表用的基本個資：AI 經你同意可以「讀取」來填表、寫信、訂位、填收件資料（見 credential_tools.get_profile_info）
    "profile": {"label": "👤 個人基本資料", "fields": [
        ("full_name", "姓名", False), ("english_name", "英文姓名", False), ("nickname", "暱稱／稱呼", False),
        ("mobile", "手機", False), ("phone", "市話", False), ("email", "電子郵件", False),
        ("postal_code", "郵遞區號", False), ("address", "地址", False), ("english_address", "英文地址", False),
        ("company", "公司名稱", False), ("job_title", "職稱", False), ("tax_id", "統一編號（公司發票用）", False),
        ("einvoice_carrier", "電子發票手機條碼", False), ("birthday", "生日", False), ("gender", "性別", False)]},
    # 只放證件號碼；姓名、電話、Email、地址、生日在「個人基本資料」，不重複
    "identity": {"label": "🪪 證件號碼", "fields": [
        ("id_number", "身分證字號", True), ("resident_permit", "居留證號", True),
        ("passport_number", "護照號碼", True), ("driver_license", "駕照號碼", True),
        ("health_card", "健保卡號", True)]},
    # 舊版的「API 金鑰」類型：和「設定 → API」重複，已不提供新增；舊資料仍可查看、編輯、刪除
    "api_key": {"label": "🧩 API 金鑰（舊版，請改到設定 → API）", "fields": [
        ("service", "服務名稱", False), ("key", "金鑰", True)]},
    "note": {"label": "📝 安全筆記", "fields": [("content", "內容", True)]},
}
# 不再提供新增的舊類型（舊資料照樣讀得到）
LEGACY_KINDS = {"api_key"}
# 舊版欄位：已搬到其他類型、不再顯示空白欄位，但舊資料的值保留可看可改
LEGACY_FIELDS: Dict[str, List[tuple]] = {
    "identity": [("full_name", "姓名（舊欄位，建議改存到個人基本資料）", False),
                 ("birthday", "生日（舊欄位）", True), ("phone", "電話（舊欄位）", True),
                 ("email", "電子郵件（舊欄位）", False), ("address", "地址（舊欄位）", True)],
}


def creatable_kinds() -> List[str]:
    return [k for k in KINDS if k not in LEGACY_KINDS]


# 各類型 AI 權限上限（信用卡最高只到「每次詢問」）
MAX_POLICY = {"card": "ask"}
# 新增時的預設權限：保守起見，信用卡與身分資料預設禁止，其他預設每次詢問
DEFAULT_POLICY = {"card": "deny", "identity": "deny", "profile": "ask"}
# AI 可以「讀取內容」的類型（其他類型 AI 只能叫程式代填、看不到值）
READABLE_KINDS = {"profile"}
# 每次使用都要 PIN 的類型
PIN_REQUIRED_KINDS = {"card"}


class VaultError(RuntimeError):
    pass


def vault_path() -> Path:
    return _rp.user_data_root() / "vault" / "credentials.svault"


def clamp_policy(kind: str, policy: str) -> str:
    policy = policy if policy in POLICIES else "deny"
    cap = MAX_POLICY.get(kind)
    if cap and POLICIES.index(policy) > POLICIES.index(cap):
        return cap
    return policy


def allowed_policies(kind: str) -> List[str]:
    cap = MAX_POLICY.get(kind, "auto")
    return [p for p in POLICIES if POLICIES.index(p) <= POLICIES.index(cap)]


def field_defs(kind: str) -> List[tuple]:
    """目前欄位＋舊版欄位（舊資料的值不會因為改版而消失）。"""
    return list((KINDS.get(kind) or KINDS["note"])["fields"]) + list(LEGACY_FIELDS.get(kind, []))


def is_legacy_field(kind: str, field: str) -> bool:
    return any(k == field for k, _l, _s in LEGACY_FIELDS.get(kind, []))


def field_label(kind: str, field: str) -> str:
    for k, lbl, _sec in field_defs(kind):
        if k == field:
            return lbl
    return field


def is_secret_field(kind: str, field: str) -> bool:
    for k, _lbl, sec in field_defs(kind):
        if k == field:
            return sec
    return True


def _mask_hint(kind: str, field: str, value: str) -> str:
    """給 AI／介面看的提示：信用卡只露末四碼，其他機密欄位一律不露。"""
    v = str(value or "")
    if not v:
        return ""
    if kind == "card" and field == "number":
        digits = "".join(ch for ch in v if ch.isdigit())
        return f"•••• {digits[-4:]}" if len(digits) >= 4 else "••••"
    return "••••••"


def normalize_targets(raw: Any) -> List[str]:
    if isinstance(raw, str):
        raw = raw.replace("，", ",").replace("\n", ",").split(",")
    out: List[str] = []
    for t in raw or []:
        s = str(t or "").strip().lower()
        if s.startswith("http://") or s.startswith("https://"):
            s = s.split("://", 1)[1]
        s = s.split("/", 1)[0] if ("." in s and not s.endswith(".exe")) else s
        if s.startswith("www."):
            s = s[4:]
        if s and s not in out:
            out.append(s)
    return out


class CredentialVault:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else vault_path()
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 讀寫
    def _load(self) -> Dict[str, Any]:
        with self._lock:
            if not self.path.exists():
                return {"format": VAULT_FORMAT, "entries": []}
            try:
                raw = secure_store.unprotect(self.path.read_bytes())
            except secure_store.SecureStoreError as e:
                raise VaultError(str(e)) from e
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
                raise VaultError("個人資訊檔案格式不正確")
            return data

    def _save(self, data: Dict[str, Any]) -> None:
        if not secure_store.is_available():
            raise VaultError("這台電腦無法使用 Windows 加密（DPAPI），為了安全不會把帳密存成明文。")
        with self._lock:
            blob = secure_store.protect(json.dumps(data, ensure_ascii=False).encode("utf-8"))
            secure_store._atomic_write(self.path, blob)

    # ------------------------------------------------------------------ 介面用（使用者本人）
    def list_entries(self) -> List[Dict[str, Any]]:
        """給設定頁顯示：不含機密欄位的值（只有遮罩提示）。"""
        return [self._public(e, for_ai=False) for e in self._load()["entries"]]

    def get_entry(self, entry_id: str) -> Optional[Dict[str, Any]]:
        """完整內容（含機密），只給使用者本人的編輯畫面與填入程式使用。"""
        for e in self._load()["entries"]:
            if e.get("id") == entry_id:
                return json.loads(json.dumps(e))
        return None

    def add_entry(self, kind: str, label: str, fields: Dict[str, str], ai_policy: Optional[str] = None,
                  allowed_targets: Any = None) -> str:
        if kind not in KINDS or kind in LEGACY_KINDS:
            raise VaultError(f"不支援的類型：{kind}" + ("（模型 API 金鑰請到「設定 → API」設定）" if kind == "api_key" else ""))
        label = str(label or "").strip()
        if not label:
            raise VaultError("請輸入名稱")
        valid = {k for k, _l, _s in field_defs(kind)}
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        entry = {
            "id": uuid.uuid4().hex[:12],
            "kind": kind,
            "label": label,
            "fields": {k: str(v) for k, v in (fields or {}).items() if k in valid and str(v or "") != ""},
            "ai_policy": clamp_policy(kind, ai_policy or DEFAULT_POLICY.get(kind, "ask")),
            "allowed_targets": normalize_targets(allowed_targets),
            "created": now, "updated": now, "last_used": "", "use_count": 0,
        }
        with self._lock:
            data = self._load()
            data["entries"].append(entry)
            self._save(data)
        return entry["id"]

    def update_entry(self, entry_id: str, label: Optional[str] = None, fields: Optional[Dict[str, str]] = None,
                     ai_policy: Optional[str] = None, allowed_targets: Any = None) -> bool:
        with self._lock:
            data = self._load()
            for e in data["entries"]:
                if e.get("id") != entry_id:
                    continue
                if label is not None and str(label).strip():
                    e["label"] = str(label).strip()
                if fields is not None:
                    valid = {k for k, _l, _s in field_defs(e["kind"])}
                    e["fields"] = {k: str(v) for k, v in fields.items() if k in valid and str(v or "") != ""}
                if ai_policy is not None:
                    e["ai_policy"] = clamp_policy(e["kind"], ai_policy)
                if allowed_targets is not None:
                    e["allowed_targets"] = normalize_targets(allowed_targets)
                e["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
                self._save(data)
                return True
        return False

    def set_policy(self, entry_id: str, ai_policy: str) -> str:
        """回傳實際套用的權限（信用卡會被限制在「每次詢問」）。"""
        entry = self.get_entry(entry_id)
        if entry is None:
            raise VaultError("找不到這筆資料")
        applied = clamp_policy(entry["kind"], ai_policy)
        self.update_entry(entry_id, ai_policy=applied)
        return applied

    def delete_entry(self, entry_id: str) -> bool:
        with self._lock:
            data = self._load()
            before = len(data["entries"])
            data["entries"] = [e for e in data["entries"] if e.get("id") != entry_id]
            if len(data["entries"]) == before:
                return False
            self._save(data)
            return True

    # ------------------------------------------------------------------ AI 用（看不到內容）
    def ai_visible_entries(self) -> List[Dict[str, Any]]:
        """AI 能看到的清單：排除「禁止」的項目，且不含任何機密值。"""
        return [self._public(e, for_ai=True) for e in self._load()["entries"]
                if clamp_policy(e.get("kind", ""), e.get("ai_policy", "deny")) != "deny"]

    def record_use(self, entry_id: str, target: str = "") -> None:
        with self._lock:
            data = self._load()
            for e in data["entries"]:
                if e.get("id") == entry_id:
                    e["last_used"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    e["use_count"] = int(e.get("use_count") or 0) + 1
                    e["last_target"] = str(target or "")[:120]
                    self._save(data)
                    return

    def _public(self, e: Dict[str, Any], for_ai: bool) -> Dict[str, Any]:
        kind = e.get("kind", "note")
        fields = e.get("fields") or {}
        out_fields = []
        for k, lbl, sec in field_defs(kind):
            if k not in fields:
                continue
            item = {"field": k, "label": lbl}
            if sec:
                hint = _mask_hint(kind, k, fields[k])
                if hint:
                    item["hint"] = hint
            elif not for_ai:
                item["value"] = fields[k]
            elif k == "url":
                item["value"] = fields[k]  # 網址不是機密，AI 需要知道要去哪個網站
            out_fields.append(item)
        pub = {
            "id": e.get("id"),
            "kind": kind,
            "kind_label": KINDS.get(kind, {}).get("label", kind),
            "label": e.get("label", ""),
            "ai_policy": clamp_policy(kind, e.get("ai_policy", "deny")),
            "allowed_targets": list(e.get("allowed_targets") or []),
            "fields": out_fields,
        }
        if not for_ai:
            pub.update({"updated": e.get("updated", ""), "last_used": e.get("last_used", ""),
                        "use_count": int(e.get("use_count") or 0), "last_target": e.get("last_target", "")})
        return pub


def target_matches(allowed_targets: List[str], identity: Dict[str, str]) -> bool:
    """「AI 可自行使用」只看不可偽造的線索：網址網域（從網址列讀）或執行檔名稱；不看視窗標題。"""
    host = str(identity.get("host") or "").lower()
    if host.startswith("www."):
        host = host[4:]
    exe = os.path.basename(str(identity.get("exe") or "")).lower()
    exe_stem = exe[:-4] if exe.endswith(".exe") else exe
    for t in normalize_targets(allowed_targets):
        if t.endswith(".exe"):
            if exe and t == exe:
                return True
        elif "." in t:
            if host and (host == t or host.endswith("." + t)):
                return True
        elif exe_stem and t == exe_stem:
            return True
    return False


_default_vault: Optional[CredentialVault] = None


def default_vault() -> CredentialVault:
    global _default_vault
    if _default_vault is None or _default_vault.path != vault_path():
        _default_vault = CredentialVault()
    return _default_vault
