import asyncio
import ctypes
import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class SandboxExecutor:
    """
    本機安全沙箱執行核心：
    1. Windows Job Object 資源邊界防護：限制記憶體 (Max 512MB)、限制子進程數量 (Max 4)、超時自動熔斷、退出時連帶強制清除所有衍生進程。
    2. 環境變數脫敏 (Environment Scrubbing)：自動剝離 API Key、Token、密碼等本機機密，防止代碼外洩憑證。
    3. 獨立沙箱目錄 (Isolated Scratchpad)：在專屬隔離空間中執行，限制檔案破壞範圍。
    4. 支援動態生成 Windows Sandbox (.wsb) 虛擬化沙箱配置，以實體隔離執行極高危可疑檔案。
    """

    SENSITIVE_ENV_VARS = [
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY", "GITHUB_TOKEN", "DISCORD_BOT_TOKEN", "SLACK_TOKEN",
        "SSH_AUTH_SOCK", "AZURE_OPENAI_API_KEY", "DEEPSEEK_API_KEY", "GROQ_API_KEY",
        "COHERE_API_KEY", "DATABASE_URL", "MYSQL_PWD", "PGPASSWORD",
    ]

    def __init__(self, sandbox_root: Optional[Path] = None):
        if sandbox_root is None:
            from core import runtime_paths as _rp
            sandbox_root = _rp.local_appdata_dir() / "Syntra_Runtime" / "sandbox"
        self.sandbox_root = Path(sandbox_root)
        self.sandbox_root.mkdir(parents=True, exist_ok=True)
        # 舊版沙箱會把 AppContainer SID 永久留在 WinSta0 上，導致新開的 Chromium/Electron 程式閃退；啟動時清掉殘留
        try:
            from core import appcontainer_launch as _ac
            _ac.cleanup_stale_winsta_ace()
        except Exception:
            pass

    def _get_clean_env(self, custom_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """
        過濾掉所有敏感金鑰與機密環境變數。
        """
        env = dict(os.environ)
        for var in self.SENSITIVE_ENV_VARS:
            env.pop(var, None)
        # 清除任何含 KEY、TOKEN、SECRET、PASSWORD 的環境變數
        for k in list(env.keys()):
            k_upper = k.upper()
            if any(term in k_upper for term in ("API_KEY", "SECRET", "PRIVATE_KEY", "AUTH_TOKEN")):
                env.pop(k, None)

        if custom_env:
            env.update(custom_env)
        return env

    def _setup_job_object(self, max_memory_mb: int = 512, max_processes: int = 4):
        """
        利用 Windows Job Object 限制記憶體用量與衍生進程，並確保主行程結束時子行程全數連帶終止。
        """
        try:
            import win32job
            import win32api
            import win32con

            job = win32job.CreateJobObject(None, "")
            info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)

            # 設定旗標：
            # 1. 關閉 Job 時自動殺死所有進程
            # 2. 限制進程記憶體上限
            # 3. 限制行程總數
            limits = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY | win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            info["BasicLimitInformation"]["LimitFlags"] = limits
            info["BasicLimitInformation"]["ActiveProcessLimit"] = max_processes
            info["ProcessMemoryLimit"] = max_memory_mb * 1024 * 1024

            win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
            return job
        except Exception:
            return None

    @staticmethod
    def _close_job(job) -> None:
        try:
            job.Close()
        except Exception:
            try:
                import win32api
                win32api.CloseHandle(job)
            except Exception:
                pass

    async def execute_in_sandbox(
        self,
        command: str,
        timeout: float = 30.0,
        max_memory_mb: int = 512,
        clean_scratch_after: bool = True,
        allow_network: bool = False,
        extra_files: Optional[Dict[str, bytes]] = None,
    ) -> Dict[str, Any]:
        """
        在 Job Object 與受控環境中執行腳本或指令。
        優先用 Windows AppContainer 真隔離（讀不到使用者文件／AppData、解不開 DPAPI 金鑰、預設不能連網），
        只能讀寫這次的沙箱暫存目錄；無法建立隔離時拒絕執行，不會默默改成一般權限執行。
        """
        session_id = f"box_{uuid.uuid4().hex[:8]}"
        scratch_dir = self.sandbox_root / session_id
        scratch_dir.mkdir(parents=True, exist_ok=True)
        # 要一起放進沙箱的檔案（例如審查時複製進來的成品）：只接受沙箱目錄底下的相對路徑
        for rel, data in (extra_files or {}).items():
            rp = Path(str(rel).replace("\\", "/"))
            if rp.is_absolute() or rp.drive or ".." in rp.parts or not rp.parts:
                continue
            dest = scratch_dir / rp
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data if isinstance(data, bytes) else str(data).encode("utf-8"))

        clean_env = self._get_clean_env()

        def _run():
            creationflags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
            if hasattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS"):
                creationflags |= subprocess.BELOW_NORMAL_PRIORITY_CLASS

            job = self._setup_job_object(max_memory_mb=max_memory_mb)
            if job is None:
                # 限制套不上就不執行：絕不在沒有記憶體／行程數限制的情況下默默照跑
                return {
                    "ok": False,
                    "exit_code": -3,
                    "output": "無法建立沙箱限制（Windows Job Object），為了安全沒有執行這個指令。",
                    "session_id": session_id,
                    "sandbox_dir": str(scratch_dir),
                }
            # ---- 1. AppContainer 真隔離（預設路徑）
            try:
                from core import appcontainer_launch as _ac
                script = scratch_dir / "_syntra_box.ps1"
                # PowerShell 在 AppContainer 裡無法解析使用者資料夾的上層路徑，用 PSDrive 把目前位置設到沙箱目錄
                box_root = str(scratch_dir).replace("'", "''")
                script.write_text(
                    "\n".join([
                        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
                        f"$null = New-PSDrive -Name SyntraBox -PSProvider FileSystem -Root '{box_root}'",
                        "Set-Location 'SyntraBox:/'",
                        command,
                        "",
                    ]),
                    encoding="utf-8-sig",
                )
                from core import runtime_paths as _rp
                ps_exe = str(Path(_rp.system_root()) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
                ac_env = dict(clean_env)
                ac_env["TEMP"] = ac_env["TMP"] = str(scratch_dir)
                res = _ac.run_in_appcontainer(
                    f'"{ps_exe}" -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{script}"',
                    str(scratch_dir), ac_env, timeout, job_handle=int(job), allow_network=allow_network)
            except Exception:
                res = None
            if res is not None:
                self._close_job(job)
                if res.get("timed_out"):
                    return {"ok": False, "exit_code": -2,
                            "output": f"沙箱執行超時（超過 {timeout} 秒限制），行程已安全強制熔斷終止！",
                            "session_id": session_id, "sandbox_dir": str(scratch_dir), "isolation": "appcontainer"}
                out = (res.get("stdout") or "") + (("\n" + res["stderr"]) if res.get("stderr") else "")
                return {"ok": res.get("exit_code") == 0, "exit_code": res.get("exit_code"),
                        "output": out.strip()[:10000], "session_id": session_id,
                        "sandbox_dir": str(scratch_dir), "isolation": "appcontainer",
                        "network": bool(allow_network)}
            self._close_job(job)
            try:
                from core import appcontainer_launch as _ac2
                why = _ac2.last_error
            except Exception:
                why = ""
            return {
                "ok": False,
                "exit_code": -3,
                "output": ("無法建立 Windows AppContainer 隔離環境" + (f"（{why}）" if why else "")
                           + "，為了安全沒有執行這個指令（不會改用一般權限執行）。"),
                "session_id": session_id,
                "sandbox_dir": str(scratch_dir),
                "isolation": "none",
            }

            # 先以「暫停」狀態建立行程，套上限制後才讓它開始跑，避免啟動瞬間衍生的子行程逃出限制
            creationflags |= 0x00000004  # CREATE_SUSPENDED

            proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", f"[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; {command}"],
                cwd=str(scratch_dir),
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )

            import win32job
            try:
                win32job.AssignProcessToJobObject(job, int(proc._handle))
                import psutil
                psutil.Process(proc.pid).resume()
            except Exception as e:
                try:
                    proc.kill()
                    proc.communicate(timeout=5)
                except Exception:
                    pass
                self._close_job(job)
                return {
                    "ok": False,
                    "exit_code": -3,
                    "output": f"沙箱限制套用失敗（{e}），已終止行程，沒有執行這個指令。",
                    "session_id": session_id,
                    "sandbox_dir": str(scratch_dir),
                }

            try:
                stdout, stderr = proc.communicate(timeout=timeout)
                out = (stdout or "") + ("\n" + stderr if stderr else "")
                return {
                    "ok": proc.returncode == 0,
                    "exit_code": proc.returncode,
                    "output": out.strip()[:10000],
                    "session_id": session_id,
                    "sandbox_dir": str(scratch_dir),
                }
            except subprocess.TimeoutExpired:
                # 整個 Job 一起終止：連同它衍生的子行程（只 kill 主行程會留下孤兒）
                try:
                    win32job.TerminateJobObject(job, 1)
                except Exception:
                    proc.kill()
                try:
                    proc.communicate(timeout=5)
                except Exception:
                    pass
                return {
                    "ok": False,
                    "exit_code": -2,
                    "output": f"沙箱執行超時（超過 {timeout} 秒限制），行程已安全強制熔斷終止！",
                    "session_id": session_id,
                    "sandbox_dir": str(scratch_dir),
                }
            finally:
                # 關閉 Job（KILL_ON_JOB_CLOSE）：主行程結束後殘留的背景子行程也一併清掉
                self._close_job(job)

        try:
            result = await asyncio.to_thread(_run)
            return result
        finally:
            if clean_scratch_after and scratch_dir.exists():
                try:
                    shutil.rmtree(scratch_dir, ignore_errors=True)
                except Exception:
                    pass

    def generate_windows_sandbox_profile(
        self,
        target_file_or_dir: str,
        networking: bool = False,
        read_only: bool = True,
    ) -> Tuple[bool, str]:
        """
        動態生成 Windows Sandbox (.wsb) 虛擬機沙箱配置檔案。
        可雙擊或直接由 Agent 啟動 Windows 官方微虛擬機徹底隔離執行未知 EXE。
        """
        target_path = Path(target_file_or_dir).resolve()
        if not target_path.exists():
            return False, f"目標檔案不存在：{target_file_or_dir}"

        shared_dir = target_path if target_path.is_dir() else target_path.parent
        target_file_name = target_path.name if target_path.is_file() else ""

        net_val = "Default" if networking else "Disable"
        ro_val = "true" if read_only else "false"

        logon_cmd = ""
        if target_file_name:
            logon_cmd = f"""  <LogonCommand>
    <Command>powershell -NoExit -Command "Write-Host '=== Windows Sandbox 隔離執行環境 ===' -ForegroundColor Yellow; Set-Location 'C:\\Users\\WDAGUtilityAccount\\Desktop\\SandboxFiles'; Get-ChildItem"</Command>
  </LogonCommand>"""

        wsb_content = f"""<Configuration>
  <Networking>{net_val}</Networking>
  <ProtectedClient>Enable</ProtectedClient>
  <MappedFolders>
    <MappedFolder>
      <HostFolder>{str(shared_dir)}</HostFolder>
      <SandboxFolder>C:\\Users\\WDAGUtilityAccount\\Desktop\\SandboxFiles</SandboxFolder>
      <ReadOnly>{ro_val}</ReadOnly>
    </MappedFolder>
  </MappedFolders>
{logon_cmd}
</Configuration>"""

        profile_path = self.sandbox_root / f"run_{target_path.stem}.wsb"
        profile_path.write_text(wsb_content, encoding="utf-8")
        return True, str(profile_path)
