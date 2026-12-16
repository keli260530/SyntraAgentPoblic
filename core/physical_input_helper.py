"""真人輸入監看＋即時攔截小幫手（獨立程序）。

1. 監看：用低階鍵盤／滑鼠掛勾記下「使用者親手」操作的時間，寫進具名共用記憶體給 Syntra 讀。
   模擬輸入（SendInput 等，含 Syntra 自己的點擊）會被 Windows 標成 INJECTED，不算使用者。
2. 即時攔截（輸入防火牆）：Syntra 開始動滑鼠鍵盤前會「上膛」（寫入 arm 時間）。上膛期間只要使用者
   親手碰了滑鼠或鍵盤，之後所有模擬的按下／移動／滾輪都在這裡被直接丟掉——不必等 Syntra 主程式發現，
   在 Windows 把輸入送出去之前就擋住，所以 AI 的動作不可能再落到使用者正在用的畫面上。
   「放開」類（放開按鍵、放開滑鼠鍵）一律放行，不會害按鍵卡住。
3. 接手瞬間收尾：使用者接手時，若 AI 正按著鍵（例如 Ctrl）或滑鼠鍵（拖曳中），先把使用者的輸入暫存
   （最多約 0.3 秒），由這裡替 AI 放開那些鍵（拖曳中先按 Esc 取消拖曳），再把使用者的輸入原樣補送——
   使用者按的鍵不會跟 AI 的 Ctrl 混成快捷鍵，滑鼠也不會拖著 AI 的東西走。

放在獨立程序是為了：Syntra 主程式忙碌（Python GIL 被佔住）時，掛勾回呼不會被拖慢，
使用者的滑鼠鍵盤不會因此卡頓，Windows 也不會因逾時把掛勾拆掉。父程序結束時自動結束。
刻意不 import 專案其他模組，啟動快、佔用小。

用法：python -I physical_input_helper.py <父程序 PID> <共用記憶體名稱> [測試標記]
（測試標記只給實機測試用：帶這個 dwExtraInfo 的模擬輸入當成「真人」，用來驗證攔截；
  它只會讓 AI 停手，不會讓任何輸入多被放行。）
共用記憶體（little-endian uint64 × 8，時間皆為 GetTickCount64 毫秒）：
  0 最後真人輸入  8 真人輸入次數  16 心跳                    ← 小幫手寫
 24 上膛時間      32 上膛有效期限                             ← Syntra 寫（0＝沒上膛）
 40 已攔下的模擬輸入數  48 使用者接手時間  56 接手方式（1 滑鼠、2 鍵盤） ← 小幫手寫
"""
import ctypes
import mmap
import struct
import sys
import threading
from ctypes import wintypes

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_QUIT = 0x0012
WM_MOUSEMOVE, WM_MOUSEWHEEL, WM_MOUSEHWHEEL = 0x0200, 0x020A, 0x020E
WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0201, 0x0202, 0x0204, 0x0205
WM_MBUTTONDOWN, WM_MBUTTONUP, WM_XBUTTONDOWN, WM_XBUTTONUP = 0x0207, 0x0208, 0x020B, 0x020C
WM_KEYUP, WM_SYSKEYUP = 0x0101, 0x0105
INJ_MOUSE = 0x01 | 0x02     # LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED
INJ_KEY = 0x10 | 0x02       # LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED
LLKHF_EXTENDED = 0x01
MAGIC = 0x53594E54          # 小幫手自己補送／放開的輸入帶這個標記，防火牆放行、也不算使用者
SIZE = 64
HEAD = struct.Struct("<QQQ")
PAIR = struct.Struct("<QQ")
U64 = struct.Struct("<Q")
RELEASE_WINDOW_MS = 300     # 暫存使用者輸入最多這麼久，逾時一律放行（絕不卡住使用者）

# 滑鼠訊息 → (按鍵代號, 是否按下)
BTN = {WM_LBUTTONDOWN: ("L", True), WM_LBUTTONUP: ("L", False), WM_RBUTTONDOWN: ("R", True),
       WM_RBUTTONUP: ("R", False), WM_MBUTTONDOWN: ("M", True), WM_MBUTTONUP: ("M", False),
       WM_XBUTTONDOWN: ("X", True), WM_XBUTTONUP: ("X", False)}
# SendInput 的 MOUSEEVENTF_*：(按下, 放開)
BTN_FLAGS = {"L": (0x0002, 0x0004), "R": (0x0008, 0x0010), "M": (0x0020, 0x0040), "X": (0x0080, 0x0100)}

LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
u32.SetWindowsHookExW.restype = wintypes.HHOOK
u32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
u32.CallNextHookEx.restype = LRESULT
u32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
u32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
k32.GetTickCount64.restype = ctypes.c_ulonglong
k32.OpenProcess.restype = wintypes.HANDLE
k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]


class MS(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KB(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


u32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
u32.SendInput.restype = wintypes.UINT


class Firewall:
    """掛勾邏輯（不碰 Windows，方便單元測試）：決定每個事件放行或攔下，並記錄 AI 正按著的鍵。

    shm 是可用 struct.*_from／pack_into 讀寫的緩衝區；send(list) 負責真的送出輸入（測試時換成假的）。"""

    def __init__(self, shm, send=None, tick=None, test_user_tag=0):
        self.shm = shm
        self.test_user_tag = test_user_tag
        self.send = send or send_inputs
        self.tick = tick or k32.GetTickCount64
        self.last = 0
        self.events = 0
        self.pt = None
        self.blocked = 0
        self.held_keys = {}          # vk → (scan, extended)：AI 按下還沒放開的鍵
        self.held_btns = set()       # AI 按下還沒放開的滑鼠鍵
        self.phys_down = set()       # 使用者實際按著的鍵（放開 AI 的鍵時跳過這些）
        self.queue = []              # 收尾期間暫存的使用者輸入（依序補送）
        self.releasing_until = 0
        self.lock = threading.Lock()
        self.wake = threading.Event()

    # ---- 共用記憶體
    def armed_at(self, now):
        arm, lease = PAIR.unpack_from(self.shm, 24)
        return arm if (arm and now <= lease) else 0

    def blocking(self, now):
        arm = self.armed_at(now)
        return bool(arm) and self.last > arm

    def write_head(self):
        HEAD.pack_into(self.shm, 0, self.last, self.events, self.tick())
        U64.pack_into(self.shm, 40, self.blocked)

    def _note_physical(self, now, kind):
        """記錄真人輸入；上膛中第一次接手就記下時間，必要時開始收尾。回傳 True 代表這個事件要先暫存。"""
        arm = self.armed_at(now)
        self.last, self.events = now, self.events + 1
        HEAD.pack_into(self.shm, 0, self.last, self.events, now)   # 立刻寫，Syntra 讀到的永遠是即時的
        if not arm or now <= arm:                            # 沒上膛，或是上膛同一刻（不算接手）
            return False
        if U64.unpack_from(self.shm, 48)[0] <= arm:          # 這次上膛後第一次接手
            PAIR.pack_into(self.shm, 48, now, kind)
            if self.held_keys or self.held_btns:
                self.releasing_until = now + RELEASE_WINDOW_MS
                self.wake.set()
        return self.releasing_until and now <= self.releasing_until

    # ---- 掛勾回呼：回傳 True＝攔下（不交給 Windows）
    def on_mouse(self, msg, ms):
        now = self.tick()
        btn = BTN.get(msg)
        if ms.flags & INJ_MOUSE and not (self.test_user_tag and ms.dwExtraInfo == self.test_user_tag):
            if ms.dwExtraInfo == MAGIC:
                return False
            if btn and not btn[1]:                         # 放開一律放行
                self.held_btns.discard(btn[0])
                return False
            if self.blocking(now):
                self.blocked += 1
                U64.pack_into(self.shm, 40, self.blocked)
                return True
            if btn:
                self.held_btns.add(btn[0])
            return False
        pt, old = (ms.pt.x, ms.pt.y), self.pt
        self.pt = pt
        if msg == WM_MOUSEMOVE and old and abs(pt[0] - old[0]) + abs(pt[1] - old[1]) < 3:
            return False                                   # 手震不算接手
        hold = self._note_physical(now, 1)
        if hold or self._in_release(now):
            if msg == WM_MOUSEMOVE:
                return True                                # 收尾那一瞬間的移動直接略過
            with self.lock:
                if self._in_release(now):
                    self.queue.append(("m", msg, ms.mouseData))
                    return True
        return False

    def on_key(self, msg, kb):
        now = self.tick()
        up = msg in (WM_KEYUP, WM_SYSKEYUP)
        if kb.flags & INJ_KEY and not (self.test_user_tag and kb.dwExtraInfo == self.test_user_tag):
            if kb.dwExtraInfo == MAGIC:
                return False
            if up:
                self.held_keys.pop(kb.vkCode, None)
                return False
            if self.blocking(now):
                self.blocked += 1
                U64.pack_into(self.shm, 40, self.blocked)
                return True
            self.held_keys[kb.vkCode] = (kb.scanCode, bool(kb.flags & LLKHF_EXTENDED))
            return False
        if up:
            self.phys_down.discard(kb.vkCode)
        else:
            self.phys_down.add(kb.vkCode)
        hold = self._note_physical(now, 2)
        if hold or self._in_release(now):
            with self.lock:
                if self._in_release(now):
                    self.queue.append(("k", kb.vkCode, kb.scanCode, bool(kb.flags & LLKHF_EXTENDED), up))
                    return True
        return False

    def _in_release(self, now):
        return bool(self.releasing_until) and now <= self.releasing_until

    # ---- 收尾（在另一條執行緒跑，不能在掛勾回呼裡送輸入）
    def release_and_replay(self):
        events = []
        if self.held_btns:
            events += [key_input(0x1B, 0, False, False), key_input(0x1B, 0, False, True)]   # Esc 取消拖曳
            for b in list(self.held_btns):
                events.append(mouse_input(BTN_FLAGS[b][1]))
            self.held_btns.clear()
        for vk, (scan, ext) in list(self.held_keys.items()):
            if vk not in self.phys_down:
                events.append(key_input(vk, scan, ext, True))
        self.held_keys.clear()
        if events:
            self.send(events)
        while True:
            with self.lock:
                q, self.queue = self.queue, []
                if not q:
                    self.releasing_until = 0
                    return
            out = []
            for item in q:
                if item[0] == "k":
                    _, vk, scan, ext, up = item
                    out.append(key_input(vk, scan, ext, up))
                else:
                    _, msg, data = item
                    b = BTN.get(msg)
                    if b:
                        out.append(mouse_input(BTN_FLAGS[b[0]][0 if b[1] else 1], data >> 16 if b[0] == "X" else 0))
                    elif msg in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                        out.append(mouse_input(0x0800 if msg == WM_MOUSEWHEEL else 0x1000,
                                               ctypes.c_short(data >> 16).value & 0xFFFFFFFF))
            if out:
                self.send(out)


def key_input(vk, scan, ext, up):
    i = INPUT(type=1)
    i.u.ki = KEYBDINPUT(vk, scan, (0x0001 if ext else 0) | (0x0002 if up else 0), 0, MAGIC)
    return i


def mouse_input(flags, data=0):
    i = INPUT(type=0)
    i.u.mi = MOUSEINPUT(0, 0, data, flags, 0, MAGIC)
    return i


def send_inputs(events):
    arr = (INPUT * len(events))(*events)
    u32.SendInput(len(events), arr, ctypes.sizeof(INPUT))


def main() -> int:
    ppid, name = int(sys.argv[1]), sys.argv[2]
    shm = mmap.mmap(-1, SIZE, tagname=name)
    fw = Firewall(shm, test_user_tag=int(sys.argv[3]) if len(sys.argv) > 3 else 0)
    parent = k32.OpenProcess(0x00100000, False, ppid)   # SYNCHRONIZE
    tid = k32.GetCurrentThreadId()
    stop = threading.Event()

    def on_mouse(n, wp, lp):
        if n >= 0:
            try:
                if fw.on_mouse(wp, ctypes.cast(lp, ctypes.POINTER(MS)).contents):
                    return 1
            except Exception:
                pass
        return u32.CallNextHookEx(None, n, wp, lp)

    def on_key(n, wp, lp):
        if n >= 0:
            try:
                if fw.on_key(wp, ctypes.cast(lp, ctypes.POINTER(KB)).contents):
                    return 1
            except Exception:
                pass
        return u32.CallNextHookEx(None, n, wp, lp)

    def writer():
        while not stop.is_set():
            fw.write_head()
            if parent and k32.WaitForSingleObject(parent, 100) == 0:   # 父程序結束了
                break
            if not parent:
                stop.wait(0.1)
        u32.PostThreadMessageW(tid, WM_QUIT, 0, 0)

    def releaser():
        while not stop.is_set():
            if fw.wake.wait(0.5):
                fw.wake.clear()
                try:
                    fw.release_and_replay()
                except Exception:
                    fw.releasing_until = 0

    procs = [HOOKPROC(on_mouse), HOOKPROC(on_key)]
    hooks = [u32.SetWindowsHookExW(WH_MOUSE_LL, procs[0], None, 0),
             u32.SetWindowsHookExW(WH_KEYBOARD_LL, procs[1], None, 0)]
    if not all(hooks):
        return 2
    threading.Thread(target=writer, daemon=True).start()
    threading.Thread(target=releaser, daemon=True).start()
    msg = wintypes.MSG()
    while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        u32.TranslateMessage(ctypes.byref(msg))
        u32.DispatchMessageW(ctypes.byref(msg))
    stop.set()
    for h in hooks:
        u32.UnhookWindowsHookEx(h)
    return 0


if __name__ == "__main__":
    sys.exit(main())
