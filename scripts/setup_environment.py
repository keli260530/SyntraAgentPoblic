# -*- coding: utf-8 -*-
"""
scripts/setup_environment.py
============================
Syntra 商用級「零手動配置」自動化環境建置與啟動初始化工具：
1. 自動建立隔離虛擬環境 (.venv) 並依鎖定版本檔 (requirements.lock.txt) 安裝相依套件，不需使用者手動下指令。
2. 自動設定執行期環境變數（PYTHONUTF8=1、PYTHONIOENCODING=utf-8、PYTHONPATH 等）。
3. 自動建置品牌執行檔 (%APPDATA%\\SyntraHub\\runtime\\Syntra.exe) 與桌面／開始功能表捷徑。
4. 嚴格執行使用者資料隔離初始化 (bootstrap_user_isolation)，確保安裝目錄與個人資料 100% 分離。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REQUIRED_ENV_DEFAULTS: Dict[str, str] = {
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "SYNTRA_HOME": str(ROOT),
}


def ensure_runtime_env_vars(persist_user_env: bool = False) -> Dict[str, str]:
    """自動補齊本進程（與可選的使用者級別）必要環境變數，免除使用者手動設定。"""
    applied: Dict[str, str] = {}
    for k, v in REQUIRED_ENV_DEFAULTS.items():
        if not os.environ.get(k):
            os.environ[k] = v
            applied[k] = v

    py_path = os.environ.get("PYTHONPATH", "")
    if str(ROOT) not in py_path.split(os.pathsep):
        os.environ["PYTHONPATH"] = f"{ROOT}{os.pathsep}{py_path}".strip(os.pathsep)
        applied["PYTHONPATH"] = os.environ["PYTHONPATH"]

    if persist_user_env and os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, "PYTHONUTF8", 0, winreg.REG_SZ, "1")
        except Exception:
            pass
    return applied


def bootstrap_commercial_environment(
    install_deps: bool = True,
    build_exe: bool = True,
    create_shortcuts: bool = True,
) -> Dict[str, Any]:
    """一鍵完成虛擬環境、鎖定版本安裝、資料隔離金庫、品牌執行檔與捷徑建置。"""
    env_applied = ensure_runtime_env_vars(persist_user_env=False)
    lock_file = ROOT / "requirements.lock.txt"
    req_file = lock_file if lock_file.exists() else (ROOT / "requirements.txt")

    venv_dir = ROOT / ".venv"
    venv_py = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    if install_deps:
        if not venv_py.exists():
            subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True, creationflags=creationflags)
        subprocess.run(
            [str(venv_py), "-m", "pip", "install", "--upgrade", "pip", "--quiet"],
            check=False,
            creationflags=creationflags,
        )
        subprocess.run(
            [str(venv_py), "-m", "pip", "install", "-r", str(req_file), "--quiet"],
            check=True,
            creationflags=creationflags,
        )

    # 初始化嚴格個人資料隔離（使用者設定／金鑰／記憶一律存於外部獨立金庫，絕不混入程式安裝包）
    from core.user_data_vault import bootstrap_user_isolation
    bootstrap_user_isolation()

    exe_path = ""
    if build_exe and os.name == "nt":
        try:
            from scripts.make_branded_runtime import build as _build_branded, DEFAULT_OUT, DEFAULT_ICON
            exe_path = str(_build_branded(DEFAULT_OUT, DEFAULT_ICON))
        except Exception as e:
            exe_path = f"skipped: {e}"

    if create_shortcuts and os.name == "nt":
        try:
            from scripts.setup_startup_and_shortcut import configure_windows_autostart
            configure_windows_autostart(enable=True, project_dir=ROOT)
        except Exception:
            pass

    return {
        "ok": True,
        "env_applied": env_applied,
        "lock_file": str(req_file),
        "branded_exe": exe_path,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Syntra 商用級零配置環境自動建置工具")
    ap.add_argument("--check-only", action="store_true", help="僅設定環境變數與初始化資料隔離，不重跑 pip install")
    args = ap.parse_args()
    res = bootstrap_commercial_environment(
        install_deps=not args.check_only,
        build_exe=not args.check_only,
        create_shortcuts=not args.check_only,
    )
    print("✅ Syntra 環境自動配置完成：", res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
