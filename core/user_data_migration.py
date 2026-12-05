# -*- coding: utf-8 -*-
"""
一次性把舊版放在程式資料夾裡的「使用者資料」複製到新的使用者資料夾（文件\\Syntra）。

- 只複製、不刪除：舊檔留在原地，使用者確認新位置一切正常後可自行刪除（不替使用者刪資料）。
- 不覆蓋：新位置已經有的檔案一律保留新位置的版本。
- 不搬程式主體與資安引擎的檔案：隔離區（惡意樣本）、防竄改備份、誘餌檔、沙箱、資安稽核紀錄、
  任何可執行檔都留在程式資料夾，絕不放進「文件」（可能被雲端同步或被使用者誤開）。
- 做完在新位置留一份 .migrated_from_program.json 紀錄，之後不再重複搬。
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

MARKER = ".migrated_from_program.json"

# 程式主體／資安引擎自己的檔案：不是使用者資料，留在程式資料夾
_SKIP_DIRS = {"quarantine", "canaries", "canary_vault", "integrity_vault", "sandbox", "cdr_cleaned",
              "__pycache__", ".git"}
_SKIP_EXTS = {".exe", ".dll", ".sys", ".scr", ".com", ".bat", ".cmd", ".ps1", ".vbs", ".msi", ".canary", ".pyc"}
_SKIP_NAME_PARTS = ("temp_malware", "canary", "kernel_sentinel_audit", "counter_strike_audit", "citadel_audit",
                    "os_cpr_audit", "threat_hunter_audit", "self_healing_audit", "hot_patches_applied",
                    "launcher_debug", "debug_screen", ".syntra_write_probe")
# 資安引擎放在 data 根目錄的誘餌檔（看起來像機密，其實是偵測勒索軟體用的陷阱）
_DECOY_NAMES = {"cloud_database_secrets.json", "company_master_credentials.docx", "financial_audit_report_2025.xlsx"}


def _is_program_artifact(rel: Path) -> bool:
    parts = [p.lower() for p in rel.parts]
    if any(p in _SKIP_DIRS for p in parts):
        return True
    name = parts[-1] if parts else ""
    if name in _DECOY_NAMES or os.path.splitext(name)[1] in _SKIP_EXTS:
        return True
    return any(k in name for k in _SKIP_NAME_PARTS)


def _copy_tree(src: Path, dst: Path, log: Dict[str, Any]) -> None:
    if not src.is_dir():
        return
    for path in src.rglob("*"):
        try:
            rel = path.relative_to(src)
            if _is_program_artifact(rel):
                if path.is_file():
                    log["skipped_program_files"] += 1
                continue
            target = dst / rel
            if path.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if target.exists():
                log["kept_existing"] += 1
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            log["copied"] += 1
        except Exception as e:  # 被鎖住或權限不足的單一檔案略過，不影響其他檔案
            log["errors"].append(f"{path.name}: {type(e).__name__}")
            if len(log["errors"]) > 50:
                log["errors"] = log["errors"][-50:]


def migrate_legacy_user_data(root: Path, legacy: Optional[Dict[str, Path]] = None, force: bool = False) -> Dict[str, Any]:
    """把舊版程式資料夾裡的 data/、user_profile/、skills/ 複製到 root 底下（同名子資料夾）。"""
    if os.environ.get("SYNTRA_SKIP_MIGRATION") == "1" and not force:
        return {"ok": True, "skipped": "disabled"}
    root = Path(root)
    marker = root / MARKER
    if marker.exists() and not force:
        return {"ok": True, "skipped": "already_migrated"}
    if legacy is None:
        from core import runtime_paths as _rp
        legacy = _rp.legacy_program_data_dirs()
    log: Dict[str, Any] = {"copied": 0, "kept_existing": 0, "skipped_program_files": 0, "errors": [], "sources": {}}
    root.mkdir(parents=True, exist_ok=True)
    for name, src in legacy.items():
        src = Path(src)
        dst = root / name
        try:
            if not src.is_dir() or src.resolve() == dst.resolve():
                continue
        except Exception:
            continue
        log["sources"][name] = str(src)
        _copy_tree(src, dst, log)
    log["migrated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    log["note"] = ("舊資料只複製、沒有刪除。確認新位置一切正常後，可以自行刪除程式資料夾裡的舊檔"
                   "（隔離區、防竄改備份等資安檔案請保留在程式資料夾）。")
    try:
        marker.write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")
        _write_readme(root)
    except Exception:
        pass
    return {"ok": True, **log}


def _write_readme(root: Path) -> None:
    readme = root / "README_這是什麼資料夾.txt"
    if readme.exists():
        return
    readme.write_text(
        "這是 Syntra（星樞）的使用者資料資料夾，和程式本體分開存放。\n"
        "裡面有：設定與 API 金鑰（data/settings.json、data/api_providers.json）、MCP 設定、技能（skills/）、\n"
        "使用者資訊（user_profile/）、系統學到的軟體操作手冊與經驗（data/app_*）、聊天紀錄等。\n"
        "重裝或更新程式不會動到這裡。請不要把這個資料夾分享給別人（含金鑰與個人資料）。\n"
        "要換位置：設定環境變數 SYNTRA_USER_DATA_DIR 指到新資料夾後重新啟動 Syntra。\n",
        encoding="utf-8",
    )
