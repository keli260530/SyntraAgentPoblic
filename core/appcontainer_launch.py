# -*- coding: utf-8 -*-
"""
用 Windows AppContainer 真正隔離執行指令（零 VM 開銷）。

原本的沙箱只有 Job Object（限制記憶體／行程數）＋清環境變數，行程仍然是「目前使用者」的一般權限，
可以讀寫使用者所有檔案、連網路，也能呼叫 DPAPI 解開本機加密的 API Key。

AppContainer 是 Edge／UWP 用的同一套隔離：
- 預設讀不到使用者資料夾（文件、桌面、AppData、DPAPI 主金鑰都在裡面）→ 解不開加密金鑰。
- 預設沒有網路能力（沒給 internetClient capability）。
- 只能讀寫特別授權給它的資料夾（這裡只授權沙箱暫存目錄）。

失敗時回傳 None，讓呼叫端決定要不要退回（沙箱執行器會退到 Low Integrity，再不行就拒絕執行）。
"""
from __future__ import annotations

import ctypes
import subprocess
import sys
import threading
from ctypes import wintypes
from typing import Dict, Optional, Tuple

PROFILE_NAME = "Syntra.Sandbox"
last_error = ""   # 最近一次失敗原因（診斷用）

if sys.platform == "win32":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _adv = ctypes.WinDLL("advapi32", use_last_error=True)
    _userenv = ctypes.WinDLL("userenv", use_last_error=True)
    _k32.CreateFileW.restype = wintypes.HANDLE
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                 wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _k32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                                       ctypes.POINTER(ctypes.c_size_t)]
    _k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    _k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                              ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.LocalFree.argtypes = [ctypes.c_void_p]
    _adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    _adv.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
else:  # pragma: no cover
    _k32 = _adv = _userenv = None

EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
STARTF_USESTDHANDLES = 0x00000100
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
HANDLE_FLAG_INHERIT = 0x00000001
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [("AppContainerSid", ctypes.c_void_p),
                ("Capabilities", ctypes.c_void_p),
                ("CapabilityCount", wintypes.DWORD),
                ("Reserved", wintypes.DWORD)]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
                ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


def _container_sid() -> Tuple[ctypes.c_void_p, str]:
    """建立（或取得既有的）AppContainer 設定檔，回傳 (PSID, SID 字串)。"""
    sid = ctypes.c_void_p()
    _userenv.CreateAppContainerProfile.restype = ctypes.c_long
    hr = _userenv.CreateAppContainerProfile(
        ctypes.c_wchar_p(PROFILE_NAME), ctypes.c_wchar_p("Syntra Sandbox"),
        ctypes.c_wchar_p("Syntra isolated command sandbox"), None, 0, ctypes.byref(sid))
    if hr != 0:
        _userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
        hr2 = _userenv.DeriveAppContainerSidFromAppContainerName(ctypes.c_wchar_p(PROFILE_NAME), ctypes.byref(sid))
        if hr2 != 0:
            raise OSError(f"AppContainer 建立失敗 (0x{hr & 0xFFFFFFFF:08X})")
    s = wintypes.LPWSTR()
    if not _adv.ConvertSidToStringSidW(sid, ctypes.byref(s)):
        raise OSError("SID 轉換失敗")
    try:
        sid_str = s.value
    finally:
        _k32.LocalFree(s)
    return sid, sid_str


def grant_folder(path: str, sid_str: str) -> bool:
    """授權 AppContainer 讀寫某個資料夾（含子項目）。用 SID 授權，不依賴語系文字。"""
    try:
        r = subprocess.run(["icacls", str(path), "/grant", f"*{sid_str}:(OI)(CI)M", "/Q"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
                           creationflags=CREATE_NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


def has_ace(path: str, sid_str: str) -> bool:
    """這個資料夾的權限清單裡是不是已經有沙箱 SID（用 SID 比對，不依賴語系文字）。"""
    try:
        r = subprocess.run(["icacls", str(path)], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=20, creationflags=CREATE_NO_WINDOW)
        return sid_str.lower() in (r.stdout or "").lower()
    except Exception:
        return False


def grant_read(path: str, sid_str: str, timeout: float = 600.0) -> bool:
    """授權 AppContainer「唯讀＋執行」某個資料夾（含子項目），例如 Python 安裝資料夾。
    只加讀取，沙箱仍然改不到裡面的檔案；第一次對大資料夾套用要一兩分鐘。"""
    if has_ace(path, sid_str):
        return True
    try:
        r = subprocess.run(["icacls", str(path), "/grant", f"*{sid_str}:(OI)(CI)RX", "/C", "/Q"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
                           creationflags=CREATE_NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


SANDBOX_DESKTOP = "Default"
_ui_ready: Dict[str, object] = {}
# WINSTA_ENUMDESKTOPS|READATTRIBUTES|ACCESSGLOBALATOMS|EXITWINDOWS 以外的最小讀取權限 + READ_CONTROL
_WINSTA_MASK = 0x0001 | 0x0002 | 0x0020 | 0x0100 | 0x00020000
# 重要：絕對不可以修改使用者的 WinSta0（整個登入工作階段共用的互動視窗站）。
# 舊版把沙箱 SID 的 ACE 加到 WinSta0 上，結果之後所有新開的 Chromium / Electron 程式
# （Chrome、VS Code、Antigravity、Discord…）的 GPU 子行程都會在沙箱內初始化 USER32 失敗
# （0xC0000142）而閃退，直到重新開機。現在改成和 Chromium 一樣：給沙箱一個「專屬的非互動視窗站」
# 和裡面的桌面，ACE 只加在這個專屬視窗站上，使用者的桌面完全不受影響、任何時候都能開軟體。
_winsta_lock = threading.Lock()


def _edit_window_object_ace(handle: int, sid_str: str, mask: int, add: bool) -> bool:
    """在視窗站／桌面的 DACL 加上（add=True）或移除（add=False）某個 SID 的 ACE。回傳是否有變動。"""
    import win32security
    psid = win32security.ConvertStringSidToSid(sid_str)
    sd = win32security.GetSecurityInfo(handle, win32security.SE_WINDOW_OBJECT,
                                       win32security.DACL_SECURITY_INFORMATION)
    dacl = sd.GetSecurityDescriptorDacl()
    found = [i for i in range(dacl.GetAceCount()) if dacl.GetAce(i)[2] == psid]
    if add:
        if found:
            return False
        dacl.AddAccessAllowedAce(win32security.ACL_REVISION, mask, psid)
    else:
        if not found:
            return False
        for i in reversed(found):
            dacl.DeleteAce(i)
    win32security.SetSecurityInfo(handle, win32security.SE_WINDOW_OBJECT,
                                  win32security.DACL_SECURITY_INFORMATION, None, None, dacl, None)
    return True


def cleanup_stale_winsta_ace() -> bool:
    """清掉舊版殘留在使用者 WinSta0 上的沙箱 ACE。Syntra 啟動時呼叫。
    只動 Syntra 自己的 AppContainer SID；沒有殘留時不做任何寫入。回傳是否有清掉東西。"""
    if sys.platform != "win32":
        return False
    try:
        import win32service
        _userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long
        sid = ctypes.c_void_p()
        if _userenv.DeriveAppContainerSidFromAppContainerName(ctypes.c_wchar_p(PROFILE_NAME), ctypes.byref(sid)) != 0:
            return False
        s = wintypes.LPWSTR()
        try:
            if not _adv.ConvertSidToStringSidW(sid, ctypes.byref(s)):
                return False
            sid_str = s.value
        finally:
            if s:
                _k32.LocalFree(s)
            _adv.FreeSid(sid)
        return _edit_window_object_ace(int(win32service.GetProcessWindowStation()), sid_str,
                                       _WINSTA_MASK, False)
    except Exception:
        return False


def _prepare_ui_objects(sid_str: str) -> Optional[str]:
    """AppContainer 行程初始化 user32 時需要能開啟視窗站與桌面，否則一啟動就 0xC0000142。
    做法和 Chromium 的 alternate window station 一樣：建立一個沙箱專屬的「非互動視窗站」，
    在裡面建桌面，只在這兩個專屬物件上授權沙箱 SID。使用者的 WinSta0 / Default 桌面一律不動。
    視窗站與桌面 handle 在 Syntra 存活期間保留重複使用，Syntra 結束時由系統自動回收。
    回傳 lpDesktop 字串（例如 "Service-0x0-1a2b3c$\\Default"），失敗回傳 None。"""
    global last_error
    cached = _ui_ready.get(sid_str + "#desk")
    if cached:
        return cached  # type: ignore[return-value]
    try:
        import win32service
        with _winsta_lock:
            cached = _ui_ready.get(sid_str + "#desk")
            if cached:
                return cached  # type: ignore[return-value]
            orig = win32service.GetProcessWindowStation()
            # 名稱給 None 由系統產生唯一名稱；WINSTA_ALL_ACCESS | READ_CONTROL | WRITE_DAC
            ws = win32service.CreateWindowStation(None, 0, 0x037F | 0x00020000 | 0x00040000, None)
            _edit_window_object_ace(int(ws), sid_str, _WINSTA_MASK, True)
            # CreateDesktop 只能在「目前行程的視窗站」裡建，短暫切過去再立刻切回（已有視窗的執行緒不受影響）
            ws.SetProcessWindowStation()
            try:
                desk = win32service.CreateDesktop(SANDBOX_DESKTOP, 0, 0x10000000, None)  # GENERIC_ALL
            finally:
                orig.SetProcessWindowStation()
            _edit_window_object_ace(int(desk), sid_str, 0x000F01FF, True)  # DESKTOP_ALL_ACCESS（只限沙箱桌面）
            name_ws = win32service.GetUserObjectInformation(ws, 2)  # UOI_NAME
            lp = name_ws + "\\" + SANDBOX_DESKTOP
            _ui_ready["_keep_ws_" + sid_str] = ws      # handle 要留著，關掉物件就消失
            _ui_ready["_keep_desk_" + sid_str] = desk
            _ui_ready[sid_str + "#desk"] = lp
            return lp
    except Exception as e:
        last_error = f"沙箱專屬視窗站準備失敗：{e}"
        return None


def _env_block(env: Dict[str, str]) -> ctypes.Array:
    items = sorted(env.items(), key=lambda kv: kv[0].upper())
    s = "".join(f"{k}={v}\0" for k, v in items if k and "=" not in k) + "\0"
    return ctypes.create_unicode_buffer(s, len(s))


def _make_pipe() -> Tuple[int, int]:
    """回傳 (讀端, 寫端)；只有寫端可繼承給子行程。"""
    sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    r, w = wintypes.HANDLE(), wintypes.HANDLE()
    if not _k32.CreatePipe(ctypes.byref(r), ctypes.byref(w), ctypes.byref(sa), 0):
        raise ctypes.WinError(ctypes.get_last_error())
    _k32.SetHandleInformation(r, HANDLE_FLAG_INHERIT, 0)
    return r.value, w.value


def _read_all(handle: int, sink: list) -> None:
    buf = ctypes.create_string_buffer(65536)
    n = wintypes.DWORD()
    total = 0
    while True:
        ok = _k32.ReadFile(wintypes.HANDLE(handle), buf, len(buf), ctypes.byref(n), None)
        if not ok or n.value == 0:
            break
        if total < 2_000_000:
            sink.append(buf.raw[:n.value])
            total += n.value


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


_INTERNET_CLIENT_SID = "S-1-15-3-1"   # internetClient capability（固定 SID，不依語系）


def run_in_appcontainer(cmdline: str, cwd: str, env: Dict[str, str], timeout: float,
                        job_handle: Optional[int] = None,
                        allow_network: bool = False) -> Optional[Dict[str, object]]:
    """在 AppContainer 裡執行 cmdline。回傳 {"exit_code", "stdout", "stderr", "timed_out"}；
    無法建立隔離時回傳 None（呼叫端不得默默改成無隔離執行）。"""
    if sys.platform != "win32":
        return None
    try:
        sid, sid_str = _container_sid()
    except Exception:
        return None
    if not grant_folder(cwd, sid_str):
        return None
    desktop = _prepare_ui_objects(sid_str)
    if not desktop:
        return None
    return _spawn_and_wait(cmdline, cwd, env, timeout, job_handle, allow_network, sid, sid_str, desktop)


def _spawn_and_wait(cmdline: str, cwd: str, env: Dict[str, str], timeout: float,
                    job_handle: Optional[int], allow_network: bool, sid, sid_str: str,
                    desktop: str) -> Optional[Dict[str, object]]:
    out_r, out_w = _make_pipe()
    err_r, err_w = _make_pipe()
    # stdin 接 NUL；必須是「可繼承」並列進 HANDLE_LIST，否則沙箱行程初始化會 0xC0000142
    sa_inh = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, True)
    nul = _k32.CreateFileW("NUL", 0x80000000, 3, ctypes.byref(sa_inh), 3, 0, None)  # GENERIC_READ, OPEN_EXISTING
    if not nul or nul == wintypes.HANDLE(-1).value:
        nul = None
    handles_to_close = [out_w, err_w]
    try:
        # 預設不給任何能力：沒有網路、沒有文件庫；allow_network 才加 internetClient
        cap_arr = None
        cap_sid = ctypes.c_void_p()
        if allow_network and _adv.ConvertStringSidToSidW(ctypes.c_wchar_p(_INTERNET_CLIENT_SID), ctypes.byref(cap_sid)):
            cap_arr = (_SID_AND_ATTRIBUTES * 1)(_SID_AND_ATTRIBUTES(cap_sid.value, 0x00000004))  # SE_GROUP_ENABLED
        caps = _SECURITY_CAPABILITIES(sid.value, ctypes.cast(cap_arr, ctypes.c_void_p) if cap_arr else None,
                                      1 if cap_arr else 0, 0)
        inherit_list = [out_w, err_w] + ([nul] if nul else [])
        inherit = (wintypes.HANDLE * len(inherit_list))(*inherit_list)
        size = ctypes.c_size_t()
        _k32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
        attr_buf = ctypes.create_string_buffer(size.value)
        if not _k32.InitializeProcThreadAttributeList(attr_buf, 2, 0, ctypes.byref(size)):
            return None
        try:
            _k32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t,
                                                       ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                                                       ctypes.c_void_p]
            if not _k32.UpdateProcThreadAttribute(attr_buf, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                                                  ctypes.byref(caps), ctypes.sizeof(caps), None, None):
                return None
            if not _k32.UpdateProcThreadAttribute(attr_buf, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                                  inherit, ctypes.sizeof(inherit), None, None):
                return None

            si = _STARTUPINFOEXW()
            si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
            si.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            desk_buf = ctypes.create_unicode_buffer(desktop)
            si.StartupInfo.lpDesktop = ctypes.cast(desk_buf, wintypes.LPWSTR)
            si.StartupInfo.hStdInput = nul
            si.StartupInfo.hStdOutput = out_w
            si.StartupInfo.hStdError = err_w
            si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)
            pi = _PROCESS_INFORMATION()
            cmd_buf = ctypes.create_unicode_buffer(cmdline)
            env_buf = _env_block(env)
            flags = (EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | CREATE_NO_WINDOW
                     | CREATE_UNICODE_ENVIRONMENT | BELOW_NORMAL_PRIORITY_CLASS)
            _k32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                            wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                            ctypes.c_void_p, ctypes.c_void_p]
            if not _k32.CreateProcessW(None, cmd_buf, None, None, True, flags, env_buf, cwd,
                                       ctypes.byref(si), ctypes.byref(pi)):
                global last_error
                last_error = f"CreateProcessW 失敗 (WinError {ctypes.get_last_error()})"
                return None
        finally:
            _k32.DeleteProcThreadAttributeList(attr_buf)
    finally:
        for h in handles_to_close:
            _k32.CloseHandle(wintypes.HANDLE(h))
        if nul:
            _k32.CloseHandle(wintypes.HANDLE(nul))

    try:
        if job_handle:
            if not _k32.AssignProcessToJobObject(wintypes.HANDLE(int(job_handle)), pi.hProcess):
                _k32.TerminateProcess(pi.hProcess, 1)
                return None
        out_chunks: list = []
        err_chunks: list = []
        t1 = threading.Thread(target=_read_all, args=(out_r, out_chunks), daemon=True)
        t2 = threading.Thread(target=_read_all, args=(err_r, err_chunks), daemon=True)
        t1.start()
        t2.start()
        _k32.ResumeThread(pi.hThread)
        wait_ms = INFINITE if timeout is None else int(max(0.1, timeout) * 1000)
        timed_out = _k32.WaitForSingleObject(pi.hProcess, wait_ms) == WAIT_TIMEOUT
        if timed_out:
            if job_handle:
                _k32.TerminateJobObject(wintypes.HANDLE(int(job_handle)), 1)
            _k32.TerminateProcess(pi.hProcess, 1)
            _k32.WaitForSingleObject(pi.hProcess, 5000)
        code = wintypes.DWORD()
        _k32.GetExitCodeProcess(pi.hProcess, ctypes.byref(code))
        t1.join(5)
        t2.join(5)

        def _dec(chunks):
            raw = b"".join(chunks)
            for enc in ("utf-8", "cp950", "latin-1"):
                try:
                    return raw.decode(enc)
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", "replace")
        return {"exit_code": int(code.value) if not timed_out else -2, "stdout": _dec(out_chunks),
                "stderr": _dec(err_chunks), "timed_out": timed_out, "sid": sid_str}
    finally:
        _k32.CloseHandle(pi.hThread)
        _k32.CloseHandle(pi.hProcess)
        _k32.CloseHandle(wintypes.HANDLE(out_r))
        _k32.CloseHandle(wintypes.HANDLE(err_r))
