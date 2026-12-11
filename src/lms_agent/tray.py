"""Windows 트레이 아이콘(작업 표시줄 오른쪽) — 계약 31-3. 터미널 창이 없는 앱을 열고·동기화하고·끄는 자리.

- 표준 라이브러리(ctypes)만 쓴다. Windows가 아니면 supported()가 False이고 run()은 바로 False.
- 왼쪽 클릭·두 번 클릭·풍선 알림 클릭 = on_open(두 번 클릭해도 한 번만), 오른쪽 클릭 = 메뉴(열 때마다 items()를 새로 부름).
- run()을 부른 스레드에서 메시지 루프가 돈다. 항목의 run과 on_open은 따로 스레드에서 돌고, 거기서 난 오류는 루프를 멈추지 않는다.
- 로그인 직후에는 작업 표시줄이 아직 없을 수 있다: 아이콘이 올라갈 때까지 retry_seconds(60초) 동안 다시 해 보고 안 되면 False.
  탐색기가 다시 시작되면(TaskbarCreated) 아이콘을 다시 올린다.
- Tray는 한 번 쓴다: stop() 뒤에 run()을 부르면 아이콘을 만들지 않고 바로 True.

메뉴 만들기·글자 자르기·클릭 가리기는 Windows API 없이 도는 함수로 따로 두었다(모든 OS에서 테스트).
"""
from __future__ import annotations

import functools
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

TIP_MAX, TITLE_MAX, BODY_MAX = 127, 63, 255      # NOTIFYICONDATAW의 칸 크기 − 끝의 NUL(UTF-16 단위)
RETRY_SECONDS = 60.0
RETRY_EVERY = 1.0
STOP_WAIT = 2.0                                  # stop()이 아이콘이 지워지기를 기다리는 시간(바로 끝나는 앱이 빈 아이콘을 남기지 않게)

MF_GRAYED, MF_CHECKED, MF_SEPARATOR = 0x1, 0x8, 0x800

WM_NULL, WM_CLOSE, WM_QUERYENDSESSION, WM_ENDSESSION = 0x0000, 0x0010, 0x0011, 0x0016
WM_CONTEXTMENU, WM_TIMER = 0x007B, 0x0113
WM_LBUTTONUP, WM_LBUTTONDBLCLK, WM_RBUTTONUP = 0x0202, 0x0203, 0x0205
NIN_SELECT, NIN_KEYSELECT, NIN_BALLOONUSERCLICK = 0x0400, 0x0401, 0x0405
WM_TRAY, WM_STOP, WM_TIP = 0x8001, 0x8002, 0x8003        # WM_APP + n: 아이콘 사건 · 끝내기 · 설명 바꾸기

NIM_ADD, NIM_MODIFY, NIM_DELETE, NIM_SETVERSION = 0, 1, 2, 4
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO, NIF_SHOWTIP = 0x1, 0x2, 0x4, 0x10, 0x80
NIIF_USER, NIIF_RESPECT_QUIET_TIME = 0x4, 0x80
NOTIFYICON_VERSION_4 = 4
ICON_ID, TIMER_ID = 1, 1


@dataclass
class Item:
    """메뉴 한 줄. label None = 구분선, run None = 흐리게(누를 수 없음), default = 굵게(왼쪽 클릭과 같은 일)."""
    label: str | None
    run: Callable[[], None] | None = None
    checked: bool = False
    default: bool = False


def supported() -> bool:
    return sys.platform == "win32"


# ---------------------------------------------------------------- 화면 없이 도는 부분(모든 OS에서 테스트)

def clip(text, limit: int) -> str:
    """UTF-16으로 limit 단위까지만(넘치면 끝에 …). 그림 문자(두 단위)를 반으로 자르지 않고, NUL은 뺀다(거기서 글이 끊긴다)."""
    text = str(text or "").replace("\0", "")
    if sum(2 if ord(ch) > 0xFFFF else 1 for ch in text) <= limit:
        return text
    out, used = [], 1                             # 1 = 끝에 붙일 …
    for ch in text:
        used += 2 if ord(ch) > 0xFFFF else 1
        if used > limit:
            break
        out.append(ch)
    return "".join(out).rstrip() + "…"


def menu_rows(items) -> tuple[list[tuple[int, str, int]], dict[int, Callable[[], None]], int | None]:
    """항목들 → (줄 [(번호, 글, MF_ 표시)], {번호: run}, 굵게 할 번호). 번호는 1부터(0은 '아무것도 고르지 않음')."""
    rows, runs, default = [], {}, None
    for n, it in enumerate(items, 1):
        if it.label is None:
            rows.append((0, "", MF_SEPARATOR))
            continue
        text = " ".join(str(it.label).split()).replace("&", "&&")     # & 하나는 밑줄 글자, 탭은 단축키 칸이 된다
        rows.append((n, text, (MF_CHECKED if it.checked else 0) | (0 if it.run else MF_GRAYED)))
        if it.run:
            runs[n] = it.run
        if it.default and default is None:
            default = n
    return rows, runs, default


def tray_action(event: int, v4: bool) -> str | None:
    """아이콘 사건 → "open" | "menu" | None. 버전 4와 그 전은 같은 클릭에 다른 사건을 보낸다
    (버전 4는 LBUTTONUP 뒤에 NIN_SELECT, RBUTTONUP 뒤에 CONTEXTMENU도 보내므로 한쪽만 봐야 두 번 되지 않는다)."""
    if event in (WM_LBUTTONDBLCLK, NIN_KEYSELECT, NIN_BALLOONUSERCLICK) or event == (NIN_SELECT if v4 else WM_LBUTTONUP):
        return "open"
    if event == (WM_CONTEXTMENU if v4 else WM_RBUTTONUP):
        return "menu"
    return None


class ClickGate:
    """한 번의 동작에 한 번만: 두 번 클릭(클릭 → 두 번 클릭 → 클릭)과 Enter(두 번 옴)의 뒤따르는 사건을 버린다."""

    def __init__(self, window: float, clock: Callable[[], float] = time.monotonic):
        self.window, self.clock, self.last = window, clock, None

    def hit(self) -> bool:
        now = self.clock()
        if self.last is not None and now - self.last < self.window:
            return False
        self.last = now
        return True


def _log(what: str, e: BaseException) -> None:
    """종류와 위치만 적는다(오류 글에는 주소·토큰이 섞일 수 있다). 창 없는 앱은 stderr가 없을 수도 있다."""
    try:
        tb, where = e.__traceback__, ""
        while tb is not None:
            where = f" ({os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno})"
            tb = tb.tb_next
        if sys.stderr is not None:
            print(f"트레이: {what} 중 오류 {type(e).__name__}{where}", file=sys.stderr)
    except Exception:
        pass


def run_apart(fn: Callable[[], None], what: str) -> threading.Thread | None:
    """따로 스레드에서 부른다. 오류는 적기만 한다."""
    def work():
        try:
            fn()
        except Exception as e:
            _log(what, e)

    t = threading.Thread(target=work, name="tray-" + what, daemon=True)
    try:
        t.start()
    except RuntimeError as e:          # 스레드를 더 만들 수 없음·끝나는 중
        _log(what, e)
        return None
    return t


# ---------------------------------------------------------------- Windows API

@functools.lru_cache(maxsize=None)
def _api() -> SimpleNamespace:
    """user32·shell32의 함수 모양(64비트에서 핸들이 잘리지 않게 모두 적는다). Windows에서만 부른다.
    ctypes.windll이 아니라 따로 연다: 거기 적은 모양은 다른 모듈과 섞인다."""
    import ctypes
    from ctypes import wintypes as w

    LRESULT, UINT_PTR, P = ctypes.c_ssize_t, ctypes.c_size_t, ctypes.POINTER
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", w.DWORD), ("Data2", w.WORD), ("Data3", w.WORD), ("Data4", ctypes.c_ubyte * 8)]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
                    ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * (TIP_MAX + 1)),
                    ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * (BODY_MAX + 1)),
                    ("uVersion", w.UINT), ("szInfoTitle", w.WCHAR * (TITLE_MAX + 1)), ("dwInfoFlags", w.DWORD),
                    ("guidItem", GUID), ("hBalloonIcon", w.HICON)]

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", w.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", w.HINSTANCE), ("hIcon", w.HICON),
                    ("hCursor", w.HANDLE), ("hbrBackground", w.HBRUSH), ("lpszMenuName", w.LPCWSTR),
                    ("lpszClassName", w.LPCWSTR)]

    user, shell, kernel = (ctypes.WinDLL(n) for n in ("user32", "shell32", "kernel32"))

    def fn(dll, name, restype, *argtypes):
        f = getattr(dll, name)
        f.restype, f.argtypes = restype, argtypes
        return f

    return SimpleNamespace(
        ctypes=ctypes, MSG=w.MSG, POINT=w.POINT, NOTIFYICONDATAW=NOTIFYICONDATAW, WNDCLASSW=WNDCLASSW, WNDPROC=WNDPROC,
        GetModuleHandle=fn(kernel, "GetModuleHandleW", w.HMODULE, w.LPCWSTR),
        Shell_NotifyIcon=fn(shell, "Shell_NotifyIconW", w.BOOL, w.DWORD, P(NOTIFYICONDATAW)),
        RegisterClass=fn(user, "RegisterClassW", w.ATOM, P(WNDCLASSW)),
        UnregisterClass=fn(user, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE),
        CreateWindowEx=fn(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID),
        DestroyWindow=fn(user, "DestroyWindow", w.BOOL, w.HWND),
        DefWindowProc=fn(user, "DefWindowProcW", LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
        GetMessage=fn(user, "GetMessageW", w.BOOL, P(w.MSG), w.HWND, w.UINT, w.UINT),
        DispatchMessage=fn(user, "DispatchMessageW", LRESULT, P(w.MSG)),
        PostMessage=fn(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM),
        RegisterWindowMessage=fn(user, "RegisterWindowMessageW", w.UINT, w.LPCWSTR),
        ChangeWindowMessageFilterEx=fn(user, "ChangeWindowMessageFilterEx", w.BOOL, w.HWND, w.UINT, w.DWORD, w.LPVOID),
        SetTimer=fn(user, "SetTimer", UINT_PTR, w.HWND, UINT_PTR, w.UINT, w.LPVOID),
        KillTimer=fn(user, "KillTimer", w.BOOL, w.HWND, UINT_PTR),
        GetDoubleClickTime=fn(user, "GetDoubleClickTime", w.UINT),
        GetSystemMetrics=fn(user, "GetSystemMetrics", ctypes.c_int, ctypes.c_int),
        LoadImage=fn(user, "LoadImageW", w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT, ctypes.c_int, ctypes.c_int, w.UINT),
        LoadIcon=fn(user, "LoadIconW", w.HICON, w.HINSTANCE, w.LPVOID),          # 이름 자리에 번호를 넣으므로 LPVOID
        DestroyIcon=fn(user, "DestroyIcon", w.BOOL, w.HICON),
        CreatePopupMenu=fn(user, "CreatePopupMenu", w.HMENU),
        AppendMenu=fn(user, "AppendMenuW", w.BOOL, w.HMENU, w.UINT, UINT_PTR, w.LPCWSTR),
        SetMenuDefaultItem=fn(user, "SetMenuDefaultItem", w.BOOL, w.HMENU, w.UINT, w.UINT),
        TrackPopupMenu=fn(user, "TrackPopupMenu", ctypes.c_int, w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, w.HWND, w.LPVOID),
        EndMenu=fn(user, "EndMenu", w.BOOL),
        DestroyMenu=fn(user, "DestroyMenu", w.BOOL, w.HMENU),
        GetCursorPos=fn(user, "GetCursorPos", w.BOOL, P(w.POINT)),
        SetForegroundWindow=fn(user, "SetForegroundWindow", w.BOOL, w.HWND),
    )


# ---------------------------------------------------------------- 트레이

class Tray:
    """title = 처음 설명(아이콘에 마우스를 올리면 보이는 글), items = 메뉴를 열 때마다 부름(루프 스레드에서 — 오래 걸리면 안 됨)."""

    def __init__(self, title: str, items: Callable[[], list[Item]], on_open: Callable[[], None],
                 icon: Path | None = None, retry_seconds: float = RETRY_SECONDS):
        self.title = title
        self.items = items
        self.on_open = on_open
        self.icon = icon
        self.retry_seconds = retry_seconds
        self._tip = clip(title, TIP_MAX)
        self._lock = threading.Lock()             # _hwnd·_visible·_thread가 바뀌는 순간만 잡는다(Windows를 부르는 동안은 잡지 않음)
        self._stopping = threading.Event()
        self._done = threading.Event()            # 루프가 정리까지 끝났음(돌고 있지 않으면 켜짐)
        self._done.set()
        self._thread: int | None = None
        self._hwnd: int | None = None
        self._visible = False
        # 여기부터는 루프 스레드만 쓴다
        self._api = None
        self._proc = None                         # 창 함수: 파이썬이 치우면 Windows가 없는 곳을 부르므로 붙들어 둔다
        self._hicon = None
        self._v4 = False
        self._taskbar_created = 0
        self._gate = ClickGate(0.8)
        self._in_menu = False
        self._quit = False
        self._ever_shown = False
        self._gave_up = False
        self._deadline = 0.0

    # 어느 스레드에서나 ------------------------------------------------
    @property
    def visible(self) -> bool:
        """지금 아이콘이 올라가 있는지."""
        return self._visible

    def run(self) -> bool:
        """부른 스레드에서 메시지 루프. stop() 뒤 True, 아이콘을 끝내 올리지 못했으면(또는 이미 돌고 있으면) False."""
        if not supported():
            return False
        with self._lock:
            if self._thread is not None:
                return False
            if self._stopping.is_set():
                return True
            self._thread = threading.get_ident()
            self._done.clear()
        try:
            return self._loop()
        except Exception as e:
            _log("루프", e)
            return False
        finally:
            with self._lock:
                self._thread = None
            self._done.set()

    def stop(self) -> None:
        """아이콘을 지우고 run()을 끝낸다. 지워질 때까지 잠깐(STOP_WAIT) 기다린다. 여러 번·run() 전에 불러도 된다."""
        self._stopping.set()
        self._post(WM_STOP)
        if self._thread != threading.get_ident():
            self._done.wait(STOP_WAIT)

    def notify(self, title: str, body: str) -> bool:
        """풍선 알림(Windows 10·11에서는 토스트로 보임). 아이콘이 없거나 Windows가 받지 않으면 False. 누르면 on_open.
        잠금 화면에도 보일 수 있으므로 성적 같은 내용은 넣지 않는다(호출하는 쪽 책임)."""
        title, body = clip(title, TITLE_MAX), clip(body, BODY_MAX)
        if not body:                              # 본문이 비면 Windows는 알림을 지우라는 뜻으로 읽는다
            title, body = "", clip(title, BODY_MAX)
        with self._lock:
            hwnd = self._hwnd if self._visible else None
        if hwnd is None or not body:
            return False
        try:
            return self._shell(NIM_MODIFY, hwnd, NIF_INFO, szInfoTitle=title, szInfo=body, hBalloonIcon=self._hicon,
                               dwInfoFlags=(NIIF_USER if self._hicon else 0) | NIIF_RESPECT_QUIET_TIME)
        except Exception as e:
            _log("알림", e)
            return False

    def tooltip(self, text: str) -> None:
        """설명을 바꾼다(빈 글이면 처음 설명). 아이콘이 아직 없으면 올라갈 때 이 글로 올라간다."""
        tip = clip(text, TIP_MAX) or clip(self.title, TIP_MAX)
        if tip != self._tip:
            self._tip = tip
            self._post(WM_TIP)

    def _post(self, msg: int) -> None:
        with self._lock:                          # 창을 없애기 전에 루프가 _hwnd를 비우므로 남의 창에 가지 않는다
            if self._hwnd is not None:
                self._api.PostMessage(self._hwnd, msg, 0, 0)

    def _shell(self, action: int, hwnd, flags: int = 0, **fields) -> bool:
        """Shell_NotifyIconW 한 번. 설명은 늘 함께 보낸다(버전 4는 SHOWTIP이 없으면 설명을 숨긴다)."""
        api = self._api
        d = api.NOTIFYICONDATAW()
        d.cbSize, d.hWnd, d.uID = api.ctypes.sizeof(d), hwnd, ICON_ID
        d.uFlags, d.szTip = flags | NIF_TIP | NIF_SHOWTIP, self._tip
        for k, v in fields.items():
            setattr(d, k, v)
        return bool(api.Shell_NotifyIcon(action, api.ctypes.byref(d)))

    # 루프 스레드 ------------------------------------------------------
    def _loop(self) -> bool:
        api = self._api = _api()
        inst = api.GetModuleHandle(None)
        wc = api.WNDCLASSW()
        self._proc = wc.lpfnWndProc = api.WNDPROC(self._wndproc)
        wc.hInstance, wc.lpszClassName = inst, f"LMSAgentTray.{os.getpid()}.{id(self):x}"
        if not api.RegisterClass(api.ctypes.byref(wc)):
            return False
        hwnd, own_icon = None, False
        try:
            self._taskbar_created = api.RegisterWindowMessage("TaskbarCreated")
            # 보이지 않는 보통 창: 메시지 전용 창(HWND_MESSAGE)은 TaskbarCreated 같은 방송을 받지 못한다. 0x80 = WS_EX_TOOLWINDOW
            hwnd = api.CreateWindowEx(0x80, wc.lpszClassName, clip(self.title, TIP_MAX), 0, 0, 0, 0, 0, None, None, inst, None)
            if not hwnd:
                return False
            api.ChangeWindowMessageFilterEx(hwnd, self._taskbar_created, 1, None)     # 관리자 권한으로 켰을 때도 받게
            self._gate.window = api.GetDoubleClickTime() / 1000 + 0.3                 # 두 번째 클릭을 누르고 있는 시간까지
            self._hicon, own_icon = self._load_icon()
            with self._lock:
                self._hwnd = hwnd
            # stop()은 표시부터 하고 메시지를 보낸다: 위에서 창을 알린 뒤에 표시를 보면 어느 순서로 와도 놓치지 않는다
            if not self._stopping.is_set():
                self._deadline = time.monotonic() + self.retry_seconds
                self._show(hwnd)
                msg = api.MSG()
                while not self._quit and api.GetMessage(api.ctypes.byref(msg), None, 0, 0) > 0:
                    api.DispatchMessage(api.ctypes.byref(msg))
            return not self._gave_up
        finally:
            with self._lock:
                self._hwnd, self._visible = None, False
            if hwnd:
                self._shell(NIM_DELETE, hwnd)
                api.DestroyWindow(hwnd)           # 타이머도 함께 없어진다
            api.UnregisterClass(wc.lpszClassName, inst)
            if own_icon:
                api.DestroyIcon(self._hicon)
            self._hicon = None

    def _load_icon(self):
        """(아이콘, 우리가 만든 것인지). 파일을 못 읽으면 Windows의 기본 프로그램 아이콘(함께 쓰는 것이라 없애지 않는다)."""
        api = self._api
        if self.icon is not None:
            cx, cy = api.GetSystemMetrics(49), api.GetSystemMetrics(50)               # SM_CXSMICON, SM_CYSMICON
            h = api.LoadImage(None, str(self.icon), 1, cx, cy, 0x10)                  # IMAGE_ICON, LR_LOADFROMFILE
            if h:
                return h, True
        return api.LoadIcon(None, 32512), False                                       # IDI_APPLICATION

    def _add(self, hwnd) -> bool:
        flags = dict(flags=NIF_MESSAGE | NIF_ICON, uCallbackMessage=WM_TRAY, hIcon=self._hicon)
        # 작업 표시줄이 늦게 답하면 실패라고 하고도 올라가 있을 수 있다: 고치기가 되면 이미 있는 것
        if not (self._shell(NIM_ADD, hwnd, **flags) or self._shell(NIM_MODIFY, hwnd, **flags)):
            return False
        self._v4 = self._shell(NIM_SETVERSION, hwnd, uVersion=NOTIFYICON_VERSION_4)
        return True

    def _show(self, hwnd) -> None:
        """아이콘 올리기. 안 되면 타이머로 다시(그 사이에도 stop()을 받는다). 한 번도 못 올리고 시간이 다 되면 포기."""
        if self._add(hwnd):
            self._api.KillTimer(hwnd, TIMER_ID)
            self._ever_shown = True
            with self._lock:
                self._visible = True
        elif not self._ever_shown and time.monotonic() >= self._deadline:
            self._gave_up = True
            self._end(hwnd)
        else:
            self._api.SetTimer(hwnd, TIMER_ID, int(1000 * min(RETRY_EVERY, max(self.retry_seconds, 0.05))), None)

    def _end(self, hwnd) -> None:
        self._quit = True
        if self._in_menu:
            self._api.EndMenu()
        self._api.PostMessage(hwnd, WM_NULL, 0, 0)      # 창 함수가 GetMessage 안에서 불렸을 때도 루프가 깨어나게

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_TRAY:
                self._on_event(hwnd, lparam & 0xFFFF)   # 버전 4는 위쪽에 아이콘 번호가 있고, 그 전은 사건만 있다
                return 0
            if msg == WM_TIMER and wparam == TIMER_ID:
                self._show(hwnd)
                return 0
            if msg == WM_TIP:
                if self._visible:
                    self._shell(NIM_MODIFY, hwnd)
                return 0
            if msg in (WM_STOP, WM_CLOSE):              # WM_CLOSE: taskkill 등이 보낸 '끝내 주세요'
                self._end(hwnd)
                return 0
            if msg == WM_QUERYENDSESSION:
                return 1                                # 로그아웃·종료를 막지 않는다
            if msg == WM_ENDSESSION:
                if wparam:                              # 0이면 종료가 취소된 것
                    self._end(hwnd)
                return 0
            if msg == self._taskbar_created and msg:
                with self._lock:
                    self._visible = False
                self._shell(NIM_DELETE, hwnd)           # 화면 배율이 바뀔 때도 온다(그때는 아직 있다)
                self._show(hwnd)
                return 0
        except Exception as e:
            _log("메시지 처리", e)
            return 0
        return self._api.DefWindowProc(hwnd, msg, wparam, lparam)

    def _on_event(self, hwnd, event: int) -> None:
        action = tray_action(event, self._v4)
        if action == "open" and self._gate.hit():
            run_apart(self.on_open, "열기")
        elif action == "menu" and not self._in_menu:
            self._in_menu = True
            try:
                chosen = self._popup(hwnd)
            finally:
                self._in_menu = False
            if chosen is not None:
                run_apart(chosen, "메뉴")

    def _menu(self):
        try:
            return menu_rows(self.items())
        except Exception as e:                          # 메뉴를 못 만들어도 앱은 열 수 있게
            _log("메뉴 만들기", e)
            return menu_rows([Item("열기", self.on_open, default=True)])

    def _popup(self, hwnd) -> Callable[[], None] | None:
        """메뉴를 띄우고 고른 항목의 run(고르지 않았으면 None)."""
        api = self._api
        rows, runs, default = self._menu()
        menu = api.CreatePopupMenu() if rows else None
        if not menu:
            return None
        try:
            for n, text, flags in rows:
                api.AppendMenu(menu, flags, n, text)
            if default is not None:
                api.SetMenuDefaultItem(menu, default, 0)
            pt = api.POINT()
            api.GetCursorPos(api.ctypes.byref(pt))
            api.SetForegroundWindow(hwnd)               # 없으면 다른 곳을 눌러도 메뉴가 닫히지 않는다
            # TPM_RETURNCMD | TPM_NONOTIFY | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON (화면 밖이면 Windows가 자리를 옮긴다)
            n = api.TrackPopupMenu(menu, 0x100 | 0x80 | 0x20 | 0x2, pt.x, pt.y, 0, hwnd, None)
            api.PostMessage(hwnd, WM_NULL, 0, 0)        # 이어서 다시 열 때 바로 닫히지 않게(Windows 문서의 방법)
            return runs.get(n)
        finally:
            api.DestroyMenu(menu)
