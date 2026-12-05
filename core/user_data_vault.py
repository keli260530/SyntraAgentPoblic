# -*- coding: utf-8 -*-
"""
core/user_data_vault.py
=======================
使用者資訊與程式主體硬性隔離儲存閘道 (OOP User Data Isolation Vault)

設計原則：
1. 單一存取入口 (Single Gateway)：所有使用者個資、偏好設定、API 連線配置、對話紀錄、長期記憶、
   習慣畫像、排程、MCP 設定與執行期日誌，一律透過 `UserDataVault` 物件介面調用，禁止各模組自行在
   主程式目錄 (`runtime_base_dir()`) 下直接建立或寫入檔案。
2. 主程式目錄防污染守衛 (`ProgramDirIsolationGuard`)：任何預設路徑解析皆驗證不得落於主程式目錄內；
   若環境變數誤指入主程式目錄，自動重導向至作業系統標準隔離目錄 (`Documents/Syntra` 或 `%LOCALAPPDATA%/Syntra`)。
3. 執行緒安全與原子寫入：內建檔案鎖與 `.tmp -> replace` 原子替換，避免跨執行緒或多代理同時讀寫損毀。
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from core import runtime_paths as _rp


class ProgramDirectoryIsolationError(PermissionError):
    """當試圖在受保護的主程式目錄內直接建立預設使用者資訊檔時拋出。"""


class UserDataVault:
    """
    物件導向的使用者資訊與執行期資料隔離服務。
    嚴格區分：
    - `program_root`: 唯讀主程式目錄（僅存放程式碼、資源與內建模組，禁止寫入使用者資訊）
    - `vault_root`: 外部隔離之使用者資料根目錄（`Documents\\Syntra` 或 `%LOCALAPPDATA%\\Syntra`）
    - `profile_dir`: 個人隱私畫像與漫遊資料夾（`vault_root/user_profile` 或自訂雲端掛載目錄）
    - `data_dir`: 執行期設定、學習知識庫與快取資料夾（`vault_root/data`）
    - `logs_dir`: 隔離日誌目錄（`vault_root/data/logs`）
    """

    def __init__(
        self,
        custom_vault_root: Optional[Path] = None,
        allow_custom_in_tests: bool = False,
    ):
        self._lock = threading.RLock()
        self._custom_vault_root = Path(custom_vault_root).resolve() if custom_vault_root else None
        self._allow_custom_in_tests = bool(allow_custom_in_tests or custom_vault_root is not None)

    @property
    def program_root(self) -> Path:
        return _rp.runtime_base_dir().resolve()

    def is_inside_program_dir(self, target: Path | str) -> bool:
        try:
            p = Path(target).resolve()
            p.relative_to(self.program_root)
            return True
        except Exception:
            return False

    def ensure_isolated_path(self, path: Path | str, *, allow_explicit_override: bool = False) -> Path:
        """
        確保目標路徑不會直接建立在主程式檔案目錄下。
        若發現預設路徑意外指向主程式目錄，自動重導向至外部隔離區。
        """
        resolved = Path(path).expanduser()
        if not allow_explicit_override and not self._allow_custom_in_tests:
            if self.is_inside_program_dir(resolved):
                try:
                    rel = resolved.resolve().relative_to(self.program_root)
                except Exception:
                    rel = Path(resolved.name)
                parts = rel.parts
                if parts and parts[0].lower() in ("user_profile", "data", "skills"):
                    safe_root = _rp.user_data_root()
                    return (safe_root / rel).resolve()
                return (_rp.writable_data_dir("isolated") / resolved.name).resolve()
        return resolved

    @property
    def vault_root(self) -> Path:
        if self._custom_vault_root is not None:
            return self._custom_vault_root
        root = _rp.user_data_root()
        if self.is_inside_program_dir(root):
            fallback = _rp.local_appdata_dir() / _rp.USER_DATA_FOLDER_NAME
            fallback.mkdir(parents=True, exist_ok=True)
            return fallback
        return root

    @property
    def data_dir(self) -> Path:
        if self._custom_vault_root is not None:
            d = self._custom_vault_root / "data"
        else:
            d = _rp.writable_data_dir()
            d = self.ensure_isolated_path(d)
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def profile_dir(self) -> Path:
        if self._custom_vault_root is not None:
            p = self._custom_vault_root / "user_profile"
        else:
            try:
                from core.user_profile_manager import user_profile_manager
                p = Path(user_profile_manager.profile_dir)
            except Exception:
                p = _rp.writable_profile_dir()
            p = self.ensure_isolated_path(p)
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def logs_dir(self) -> Path:
        d = self.data_subdir("logs")
        return d

    @property
    def skills_dir(self) -> Path:
        if self._custom_vault_root is not None:
            d = self._custom_vault_root / "skills"
        else:
            d = self.ensure_isolated_path(_rp.user_skills_dir())
        d.mkdir(parents=True, exist_ok=True)
        return d

    def data_subdir(self, *parts: str) -> Path:
        target = self.data_dir.joinpath(*parts)
        target.mkdir(parents=True, exist_ok=True)
        return target

    def profile_subdir(self, *parts: str) -> Path:
        target = self.profile_dir.joinpath(*parts)
        target.mkdir(parents=True, exist_ok=True)
        return target

    def data_file(self, *parts: str) -> Path:
        target = self.data_dir.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def profile_file(self, *parts: str) -> Path:
        target = self.profile_dir.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def log_file(self, filename: str) -> Path:
        return self.logs_dir / filename

    # ---- 標準化核心使用者資產定位 --------------------------------------------
    @property
    def settings_file(self) -> Path:
        return self.data_file("settings.json")

    @property
    def api_providers_file(self) -> Path:
        return self.data_file("api_providers.json")

    @property
    def mcp_servers_file(self) -> Path:
        return self.data_file("mcp_servers.json")

    @property
    def long_term_memory_file(self) -> Path:
        return self.profile_file("long_term_memory.json")

    @property
    def habit_profile_file(self) -> Path:
        return self.profile_file("user_habit_profile.json")

    @property
    def schedules_file(self) -> Path:
        return self.profile_file("schedules.json")

    @property
    def chat_history_dir(self) -> Path:
        return self.profile_subdir("chat_history")

    @property
    def workspace_file(self) -> Path:
        return self.profile_file("agent_workspace.json")

    # ---- 執行緒安全讀寫 API --------------------------------------------------
    def read_json(self, path: Path, default: Any = None) -> Any:
        with self._lock:
            if not path.exists():
                return default
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return default

    def write_json_atomic(self, path: Path, payload: Any, indent: int = 2) -> None:
        safe_path = self.ensure_isolated_path(path, allow_explicit_override=self._allow_custom_in_tests)
        with self._lock:
            safe_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = safe_path.with_name(f".{safe_path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=indent), encoding="utf-8")
            os.replace(tmp, safe_path)

    def append_jsonl(self, path: Path, record: Dict[str, Any]) -> None:
        safe_path = self.ensure_isolated_path(path, allow_explicit_override=self._allow_custom_in_tests)
        with self._lock:
            safe_path.parent.mkdir(parents=True, exist_ok=True)
            with safe_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")


# 全域使用者隔離資料保險庫單例
user_vault = UserDataVault()


def bootstrap_user_isolation() -> UserDataVault:
    """
    在任何入口點（desktop_app / server / syntra_headless）啟動時呼叫：
    1. 確保舊資料遷移與外部隔離目錄建立完成。
    2. 安裝執行期隱私防上傳與單例路徑同步掛鉤。
    3. 抑制第三方 UIA 在主程式工作目錄下產生 @AutomationLog.txt。
    """
    _ = user_vault.data_dir
    _ = user_vault.profile_dir
    try:
        from core.user_profile_manager import install_runtime_hooks, user_profile_manager
        install_runtime_hooks()
        user_profile_manager.sync_runtime_instances()
    except Exception:
        pass
    suppress_cwd_automation_logs()
    return user_vault


def suppress_cwd_automation_logs() -> None:
    """防止 uiautomation 在主程式目錄下寫入 @AutomationLog.txt，並清理殘留空日誌。"""
    try:
        import uiautomation as auto
        if hasattr(auto, "Logger") and hasattr(auto.Logger, "SetLogFile"):
            auto.Logger.SetLogFile("")
    except Exception:
        pass
    try:
        leaked_log = _rp.runtime_base_dir() / "@AutomationLog.txt"
        if leaked_log.is_file():
            leaked_log.unlink(missing_ok=True)
    except Exception:
        pass
