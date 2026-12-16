# -*- coding: utf-8 -*-
"""
打包可以發給別人下載的 Syntra（乾淨版 zip）。

    python scripts/build_release.py              → dist/Syntra-YYYYMMDD.zip
    python scripts/build_release.py --check      → 只檢查會打包哪些檔、有沒有金鑰外洩，不產生 zip

保護隱私與開源邊界的規則：
1. 個資與執行期資料零夾帶：user_profile/ 與 data/ 一律排除（DATA_ALLOWLIST 為空），Google 憑證、API Key、
   MCP 服務設定、所有 Skill、Claude Mod、對話紀錄、長期記憶、稽核紀錄全部不會被帶走。
2. 公庫排除項零夾帶：tests/（測試檔）、website/ 與 render_server.py 等網頁雲端服務、dlc/ 與閉源防護模組一律排除。
3. 打包前掃描每個檔案內容，發現 API Key / Token / 私鑰（公鑰 PUBLIC KEY 放行）或真實個人路徑就立即中止。
"""
from __future__ import annotations

import argparse
import datetime
import fnmatch
import getpass
import os
import re
import sys
import zipfile
from pathlib import Path
from typing import Iterator, List, Tuple

ROOT = Path(__file__).resolve().parents[1]

DATA_ALLOWLIST: set = set()  # 預設嚴禁夾帶任何本機 data/ 憑證、模型或設定（只發佈程式與安裝本身文件）

EXCLUDE_DIRS = {
    "__pycache__", ".pytest_cache", ".git", ".github", ".venv", ".venv_train", "venv", "env", "node_modules",
    "dist", "build", "training", ".syntra", ".claude", ".claude-plugin", "claude_mods", "claude-mods",
    ".idea", ".vscode", "website", ".wrangler", ".agents", ".agent", "_agents", "_agent", "skills",
    "mcp_services", "mcp-servers", "user_profile", "dlc", "official_security_shield", "guardian", "modules",
    "drivers", "supabase", "deploy", "tests", "reports", "screenshots", "recordings",
}
EXCLUDE_FILES = [
    "*.pyc", "*.pyo", "*.log", "*.jsonl", "*.tmp", "*.bak", "*.dpapi", "*.vault", "*.chat.json",
    "*.pt", "*.pth", "*.onnx", "*.safetensors", "*.gguf", "*.bin", "*.pkl", "*.joblib", "*.ckpt", "*.npz",
    "*.db", "*.sqlite", "*.sqlite3", "*.exe", "*.dll", "*.pyd", "*.enc", "*.skill",
    "@AutomationLog.txt", "test_anti_tamper.txt", "temp_malware_sample_*", "debug_screen.png", "smoke_test.py",
    "tmp_*", "temp_*", "scratch_*", "diag_*.ps1", "remove_killer_software.ps1", "test_*.ps1",
    "Syntra_Setup.exe", "wrangler.jsonc", ".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12",
    "SKILL.md", "CLAUDE.md", "CLAUDE.local.md", "claude_desktop_config.json", "*claude*mod*",
    ".mcp.json", "mcp.json", "mcp_config.json", "mcp_servers.json",
    "credentials.json", "google_token.json", "api_providers.json", "settings.json", "long_term_memory.json",
    "dlc_licenses.json", "dlc_content_keys.json", "signature.json",
    "render_server.py", "requirements-render.txt", "build_protected_dlc.py", "register_discord_ops_commands.py",
    "skill_bench.py", "bench_fixture_app.py", "edit_bench.py", "gaia_bench.py", "generate_redeem_codes.py",
    "train_tool_router.py", "eval_tool_calling.py", "totp_bind.py", "watchdog_immortal.py",
    "apply_custom_icon.py", "訓練_工具選擇器.bat", "開啟_Gemini_Agent.bat", "self_defense_immortal.py", "*wfx-docs*", "*dependency*audit*",
    "gemini_icon.ico", "gemini_icon.png", "custom_agent_icon_original.jpg",
    "harden-defender.ps1", "anti_tamper_minifilter.c", "cdr_engine.py",
    "antivirus_scanner.py", "active_network_guard.py", "hyper_antivirus_sentinel.py",
    "file_integrity_guard.py", "kernel_driver_bridge.py", "mass_malware_storm_shield.py",
    "anti_takeover_guard.py", "memory_injection_sentinel.py", "predictive_immune_engine.py",
    "threat_hunter_tracer.py", "doomsday_data_citadel.py", "self_healing_regenerator.py",
    "counter_strike_offensive.py", "os_resuscitation_cpr.py", "byovd_and_kernel_sentinel.py",
    "totp_authenticator_guard.py", "totp_bind_dialog.py", "adaptive_symbiotic_guardian.py",
]

# (名稱, 規則)；只回報檔名與行號，不輸出命中的內容
SECRET_PATTERNS: List[Tuple[str, "re.Pattern[str]"]] = [
    ("Google API Key", re.compile(r"AIza[0-9A-Za-z_\-]{35}")),
    ("OpenAI / Anthropic / OpenRouter API Key", re.compile(r"\bsk-(?:proj-|ant-|or-v1-)?[A-Za-z0-9_\-]{20,}")),
    ("NVIDIA API Key", re.compile(r"\bnvapi-[A-Za-z0-9_\-]{20,}")),
    ("Groq API Key", re.compile(r"\bgsk_[A-Za-z0-9]{20,}")),
    ("xAI API Key", re.compile(r"\bxai-[A-Za-z0-9]{20,}")),
    ("HuggingFace Token", re.compile(r"\bhf_[A-Za-z0-9]{20,}")),
    ("AWS Access Key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub Token (Classic)", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("GitHub Token (Fine-Grained PAT)", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("Slack Token", re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}")),
    ("Discord Bot Token", re.compile(r"\b[MNO][A-Za-z\d_\-]{23,27}\.[A-Za-z\d_\-]{6}\.[A-Za-z\d_\-]{27,40}\b")),
    ("Discord Webhook", re.compile(r"discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]{30,}")),
    ("Google OAuth 存取權杖", re.compile(r"\bya29\.[A-Za-z0-9_\-]{20,}")),
    ("Google OAuth 更新權杖", re.compile(r"\b1//0[A-Za-z0-9_\-]{30,}")),
    ("JWT / Supabase Token", re.compile(r"\beyJhbGciOi[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+")),
    ("私鑰", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----")),
    ("Google OAuth 用戶端密碼", re.compile(r"GOCSPX-[A-Za-z0-9_\-]{20,}")),
]
# 嚴禁任何預設白名單放行機密或 OAuth 憑證
ALLOWED_SECRET_FILES: dict = {}

TEXT_SUFFIXES = {".py", ".json", ".jsonc", ".md", ".txt", ".bat", ".ps1", ".vbs", ".ini", ".cfg", ".toml", ".yaml",
                 ".yml", ".html", ".js", ".css", ".cs", ".c", ".h", ".ts", ".sql", ".spec", ".iss", ".sh", ".env", ".xml", ".csv"}


def _excluded(rel: Path) -> bool:
    parts = rel.parts
    if any(p in EXCLUDE_DIRS for p in parts[:-1]):
        return True
    if parts[0] == "data":
        return not (len(parts) == 2 and parts[1] in DATA_ALLOWLIST)
    name = parts[-1]
    return any(fnmatch.fnmatch(name, pat) for pat in EXCLUDE_FILES)


def iter_release_files(root: Path = ROOT) -> Iterator[Path]:
    out: List[Path] = []
    for cur_dir, dirs, filenames in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDE_DIRS)
        cur_path = Path(cur_dir)
        for fn in sorted(filenames):
            rel = (cur_path / fn).relative_to(root)
            if not _excluded(rel):
                out.append(rel)
    out.sort()
    yield from out


def _build_personal_path_patterns() -> List[Tuple[str, "re.Pattern[str]"]]:
    pats: List[Tuple[str, "re.Pattern[str]"]] = []
    username = (os.environ.get("USERNAME") or getpass.getuser() or Path.home().name or "").strip()
    safe_names = {"user", "demouser", "tester", "public", "default", "administrator", "runner"}
    if username and username.lower() not in safe_names:
        pats.append((
            "本機開發者個人路徑",
            re.compile(rf"[A-Za-z]:(?:\\\\|\\|/)+Users(?:\\\\|\\|/)+{re.escape(username)}\b", re.I),
        ))
    pats.append((
        "寫死的 Windows Users 真實個人路徑",
        re.compile(
            r"[A-Za-z]:(?:\\\\|\\|/)+Users(?:\\\\|\\|/)+"
            r"(?!User\b|DemoUser\b|Tester\b|Public\b|Default\b|WDAGUtilityAccount\b|Administrator\b|<User>\b|\$|\{)"
            r"[A-Za-z0-9._\-]{2,}",
            re.I,
        ),
    ))
    return pats


PERSONAL_PATH_PATTERNS = _build_personal_path_patterns()


def scan_secrets(root: Path, files: List[Path]) -> List[str]:
    problems = []
    for rel in files:
        if rel.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError as e:
            problems.append(f"{rel}: 無法讀取（{e}）")
            continue
        posix = rel.as_posix()
        for label, pat in SECRET_PATTERNS:
            if posix in ALLOWED_SECRET_FILES.get(label, set()):
                continue
            for m in pat.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                problems.append(f"{posix}:{line}  疑似 {label}")
        for label, pat in PERSONAL_PATH_PATTERNS:
            for m in pat.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                problems.append(f"{posix}:{line}  疑似 {label}")
    return problems


def build(out: Path, root: Path = ROOT) -> Tuple[int, int]:
    files = list(iter_release_files(root))
    out.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for rel in files:
            z.write(root / rel, Path("Syntra") / rel)
            total += (root / rel).stat().st_size
        # 空的 data/ 說明檔：首次啟動時程式會自動建立預設設定
        z.writestr("Syntra/data/README.txt",
                   "這個資料夾存放你個人的設定與登入資料（API Key、Google 登入、對話紀錄）。\n"
                   "請勿把這個資料夾分享給別人。\n")
    return len(files), total


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):  # 中文 Windows 主控台預設 cp950，印 ✅/❌ 會當掉
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="打包乾淨、不含個人資料的 Syntra 發佈檔")
    ap.add_argument("--check", action="store_true", help="只檢查，不產生 zip")
    ap.add_argument("--out", default=None, help="輸出 zip 路徑")
    args = ap.parse_args(argv)

    files = list(iter_release_files())
    data_files = [f.as_posix() for f in files if f.parts[0] == "data"]
    print(f"將打包 {len(files)} 個檔案；data/ 只包含：{', '.join(data_files) or '（無）'}")

    if data_files:
        print(f"❌ 發現非預期 data/ 檔案：{', '.join(data_files)}")
        return 2
    print("✅ data/ 隔離檢查通過：不含本機憑證、API Key、模型或個人設定")

    problems = scan_secrets(ROOT, files)
    if problems:
        print("\n❌ 發現疑似金鑰，已中止打包（請移除後再試）：")
        for p in problems:
            print("   ", p)
        return 2
    print("✅ 金鑰掃描通過：沒有發現 API Key / Token / 私鑰")
    if args.check:
        return 0

    out = Path(args.out) if args.out else ROOT / "dist" / f"Syntra-{datetime.date.today():%Y%m%d}.zip"
    n, size = build(out)
    print(f"✅ 已產生 {out}（{n} 個檔案，原始大小 {size / 1_048_576:.1f} MB，壓縮後 {out.stat().st_size / 1_048_576:.1f} MB）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
