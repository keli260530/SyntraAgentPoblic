"""匿名安裝代號：需要讓後端分辨「是哪一台裝的」時用這個，不送電腦名稱（常含使用者真名）。

第一次呼叫時隨機產生、存在使用者資料夾；刪除使用者資料後會重新產生，不能反推出任何個人資訊。
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Optional

_FILE = "install_id.txt"
_PATTERN = re.compile(r"^syntra-[0-9a-f]{32}$")


def get_install_id(data_dir: Optional[Path] = None) -> str:
    if data_dir is None:
        from .runtime_paths import writable_data_dir
        data_dir = writable_data_dir()
    path = Path(data_dir) / _FILE
    try:
        cur = path.read_text(encoding="utf-8").strip()
        if _PATTERN.match(cur):
            return cur
    except Exception:
        pass
    new_id = "syntra-" + uuid.uuid4().hex
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(new_id, encoding="utf-8")
    except Exception:
        pass  # 寫不進去就只用這一次，不影響兌換
    return new_id
