"""舊版系統列啟動器的相容入口。

舊版會在背景啟動 `server.py`（網頁版介面）再用瀏覽器 --app 視窗開啟；網頁版介面已移除，
`server.py` 也已刪除。為了讓舊捷徑／開機自動啟動項目仍然有效，這裡改為直接啟動桌面版
`desktop_app.py`（它本身支援 `--tray` 系統列常駐）。
"""

import os
from pathlib import Path
import subprocess
import sys
import time


def _build_command(argv: list) -> list:
    base_dir = Path(__file__).resolve().parent
    args = list(argv)
    # 舊參數 --open-ui 代表「立即開視窗」；desktop_app 預設就會開視窗，因此直接丟掉
    args = [a for a in args if a != "--open-ui"]
    return [sys.executable, str(base_dir / "desktop_app.py"), *args]


def main() -> int:
    base_dir = Path(__file__).resolve().parent
    os.chdir(base_dir)
    cmd = _build_command(sys.argv[1:])
    try:
        from core.user_data_vault import user_vault
        log_file = user_vault.log_file("launcher_debug.log")
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with log_file.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] tray_launcher -> {cmd}\n")
    except Exception:
        pass
    flags = subprocess.DETACHED_PROCESS if hasattr(subprocess, "DETACHED_PROCESS") else 0
    subprocess.Popen(cmd, cwd=str(base_dir), creationflags=flags)
    return 0


if __name__ == "__main__":
    sys.exit(main())
