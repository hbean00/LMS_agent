"""트레이 아이콘(계약 31-3): 글자 자르기·메뉴 줄·클릭 가리기는 모든 OS에서, 메시지 루프는 Windows에서 작업 표시줄만 가짜로.
메뉴는 사용자에게 보이지 않는 별도 데스크톱에 띄운다. 진짜 아이콘은 한 번만 올렸다 내리고, 알림(풍선)은 띄우지 않는다."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from lms_agent import tray
from lms_agent.tray import Item

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows 트레이")


def wait(cond, seconds=5.0):
    end = time.monotonic() + seconds
    while not cond():
        if time.monotonic() > end:
            return False
        time.sleep(0.01)
    return True


def units(s):
    return len(s.encode("utf-16-le")) // 2


# ---------------------------------------------------------------- 모든 OS

def test_import_is_safe_off_windows():
    """다른 OS인 척해도 import·만들기·부르기가 모두 안전하다(ctypes.windll·wintypes를 부르지 않는다)."""
    code = ("import sys; sys.platform = 'linux'; sys.modules['ctypes'] = None\n"
            "from lms_agent import tray\n"
            "t = tray.Tray('x', lambda: [], lambda: None)\n"
            "t.tooltip('a'); assert not tray.supported() and t.run() is False and t.notify('a', 'b') is False\n"
            "t.stop(); t.stop(); assert t.run() is False and not t.visible\n")
    env = dict(os.environ, PYTHONPATH=str(Path(tray.__file__).resolve().parent.parent))
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


def test_clip_counts_utf16_and_keeps_pairs_whole():
    assert tray.clip("마감 3개", 127) == "마감 3개"
    assert tray.clip("가" * 127, 127) == "가" * 127
    long = tray.clip("가" * 128, 127)
    assert units(long) == 127 and long.endswith("…")
    for n in range(60, 66):                       # 그림 문자가 경계에 걸려도 반쪽이 남지 않는다
        s = tray.clip("a" * n + "\U0001F600" * 5, 63)
        assert units(s) <= 63
        s.encode("utf-8")
    assert tray.clip("앞\0뒤", 10) == "앞뒤" and tray.clip(None, 10) == ""


def test_menu_rows_ids_flags_and_default():
    a, b = (lambda: None), (lambda: None)
    rows, runs, default = tray.menu_rows([
        Item("앱 열기", a, default=True), Item(None), Item("Q&A\t동기화\n지금", b, checked=True),
        Item("마지막 동기화 3분 전"), Item("끄기", a, default=True)])
    assert rows == [(1, "앱 열기", 0), (0, "", tray.MF_SEPARATOR), (3, "Q&&A 동기화 지금", tray.MF_CHECKED),
                    (4, "마지막 동기화 3분 전", tray.MF_GRAYED), (5, "끄기", 0)]
    assert runs == {1: a, 3: b, 5: a} and default == 1          # 0(고르지 않음)·흐린 줄·구분선은 부를 것이 없다
    assert tray.menu_rows([]) == ([], {}, None)


class Clock:
    now = 100.0

    def __call__(self):
        return self.now


DOWN, UP, DBL = 0x0201, tray.WM_LBUTTONUP, tray.WM_LBUTTONDBLCLK
R_DOWN, R_UP, CTX, SEL, KEY = 0x0204, tray.WM_RBUTTONUP, tray.WM_CONTEXTMENU, tray.NIN_SELECT, tray.NIN_KEYSELECT


@pytest.mark.parametrize("v4, events, opens, menus", [
    (True, [DOWN, UP, SEL], 1, 0),
    (True, [DOWN, UP, SEL, DBL, UP, SEL], 1, 0),
    (True, [KEY, KEY], 1, 0),                     # Enter는 두 번 온다
    (True, [R_DOWN, R_UP, CTX], 0, 1),
    (True, [tray.NIN_BALLOONUSERCLICK], 1, 0),
    (True, [0x0200, 0x0402, 0x0404], 0, 0),       # 움직임·알림 뜸·알림 사라짐
    (False, [DOWN, UP], 1, 0),
    (False, [DOWN, UP, DBL, UP], 1, 0),
    (False, [R_DOWN, R_UP], 0, 1),
])
def test_one_action_per_click(v4, events, opens, menus):
    clock = Clock()
    gate = tray.ClickGate(0.8, clock)
    got = {"open": 0, "menu": 0}
    for e in events:
        clock.now += 0.1
        action = tray.tray_action(e, v4)
        if action == "menu" or (action == "open" and gate.hit()):
            got[action] += 1
    assert got == {"open": opens, "menu": menus}


def test_click_gate_opens_again_later():
    clock = Clock()
    gate = tray.ClickGate(0.8, clock)
    assert gate.hit() and not gate.hit()
    clock.now += 0.79
    assert not gate.hit()
    clock.now += 0.02                             # 버린 클릭은 기다리는 시간을 늘리지 않는다
    assert gate.hit()


def test_callbacks_run_apart_and_errors_stay_there(capsys):
    seen = []
    t = tray.run_apart(lambda: seen.append(threading.current_thread()), "열기")
    t.join(5)
    assert seen == [t] and t.daemon

    def boom():
        raise ValueError("token=비밀")

    t = tray.run_apart(boom, "메뉴")
    t.join(5)
    err = capsys.readouterr().err
    assert "ValueError" in err and "test_tray.py" in err and "비밀" not in err   # 오류 글은 적지 않는다


def test_callback_error_without_stderr(monkeypatch):
    monkeypatch.setattr(sys, "stderr", None)      # 창 없는 exe
    t = tray.run_apart(lambda: 1 / 0, "메뉴")
    t.join(5)
    assert not t.is_alive()


def test_broken_items_still_gives_a_way_to_open():
    def boom():
        raise RuntimeError("x")

    opened = []
    t = tray.Tray("x", boom, lambda: opened.append(1))
    rows, runs, default = t._menu()
    assert [r[1] for r in rows] == ["열기"] and default == 1
    runs[1]()
    assert opened == [1]


def test_calls_without_an_icon_are_ignored(monkeypatch):
    t = tray.Tray("제목", lambda: [], lambda: None)
    t.tooltip("새 설명")
    assert t._tip == "새 설명" and t.notify("a", "b") is False and not t.visible
    t.tooltip("")
    assert t._tip == "제목"
    t0 = time.monotonic()
    t.stop()
    t.stop()
    assert time.monotonic() - t0 < 1
    monkeypatch.setattr(tray, "supported", lambda: True)
    assert t.run() is True                        # 먼저 멈췄으면 아이콘을 만들지 않고 끝난다


# ---------------------------------------------------------------- Windows: 진짜 메시지 루프, 가짜 작업 표시줄

class FakeShell(tray.Tray):
    """Shell_NotifyIcon만 가짜: 화면에 아무것도 올리지 않고 부른 것을 적는다. ok가 False면 작업 표시줄이 없는 때."""

    def __init__(self, *a, ok=True, **k):
        super().__init__(*a, **k)
        self.ok, self.calls = ok, []

    def _shell(self, action, hwnd, flags=0, **fields):
        self.calls.append((action, flags, self._tip, fields))
        return self.ok

    def actions(self):
        return [c[0] for c in self.calls]

    def send(self, msg, wparam=0, lparam=0):
        self._api.PostMessage(self._hwnd, msg, wparam, lparam)


@pytest.fixture
def started():
    """Tray를 따로 스레드에서 돌린다. 끝나면 반드시 멈춘다."""
    running = []

    def start(t, before=None):
        result = []

        def go():
            if before:
                before()
            result.append(t.run())

        th = threading.Thread(target=go, daemon=True)
        th.start()
        running.append((t, th))
        return th, result

    yield start
    for t, th in running:
        t.stop()
        th.join(20)                               # 작업 표시줄이 멈춘 환경에서는 Windows가 몇 초 붙들 수 있다
        assert not th.is_alive()


@windows
def test_struct_size_matches_windows():
    api = tray._api()
    want = 976 if api.ctypes.sizeof(api.ctypes.c_void_p) == 8 else 956
    assert api.ctypes.sizeof(api.NOTIFYICONDATAW) == want


@windows
def test_loop_clicks_tooltip_balloon_and_stop(started):
    opened = []

    def on_open():
        opened.append(threading.current_thread())
        raise RuntimeError("루프는 멈추지 않는다")

    t = FakeShell("LMS Agent", lambda: [], on_open)
    th, result = started(t)
    assert wait(lambda: t.visible)
    assert t.actions() == [tray.NIM_ADD, tray.NIM_SETVERSION] and t._v4
    assert t.run() is False                       # 이미 돌고 있다
    for e in (DOWN, UP, SEL, DBL, UP, SEL):
        t.send(tray.WM_TRAY, 0, e | tray.ICON_ID << 16)
    assert wait(lambda: opened)
    t.tooltip("마감 2개")
    assert wait(lambda: t.calls[-1][0] == tray.NIM_MODIFY and t.calls[-1][2] == "마감 2개")
    assert len(opened) == 1 and opened[0] is not th and th.is_alive()
    assert t.notify("제" * 100, "본" * 300) is True
    info = t.calls[-1][3]
    assert t.calls[-1][1] == tray.NIF_INFO and units(info["szInfoTitle"]) == 63 and units(info["szInfo"]) == 255
    assert t.notify("", "") is False
    t.stop()
    assert t.calls[-1][0] == tray.NIM_DELETE and not t.visible        # stop()이 돌아왔을 때 이미 지워져 있다
    th.join(5)
    assert result == [True] and t.notify("a", "b") is False
    t.tooltip("늦은 설명")


@windows
def test_icon_returns_after_explorer_restart(started):
    t = FakeShell("x", lambda: [], lambda: None, retry_seconds=0.05)
    th, _ = started(t)
    assert wait(lambda: t.visible)
    t.ok = False                                  # 탐색기가 꺼졌다 켜지는 중
    t.send(t._taskbar_created)
    assert wait(lambda: not t.visible)
    time.sleep(0.2)
    assert th.is_alive()                          # 한 번 올라갔던 아이콘은 시간이 지나도 포기하지 않는다
    t.calls.clear()
    t.ok = True
    assert wait(lambda: t.visible) and tray.NIM_ADD in t.actions()


@windows
def test_gives_up_when_there_is_no_taskbar(started):
    t = FakeShell("x", lambda: [], lambda: None, ok=False, retry_seconds=0.2)
    th, result = started(t)
    th.join(5)
    assert result == [False] and t.actions().count(tray.NIM_ADD) >= 2


@windows
def test_stop_while_waiting_for_the_taskbar(started):
    t = FakeShell("x", lambda: [], lambda: None, ok=False)            # 60초 동안 다시 해 본다
    th, result = started(t)
    assert wait(lambda: t.calls)
    t0 = time.monotonic()
    t.stop()
    th.join(5)
    assert result == [True] and time.monotonic() - t0 < 1.5


@windows
@pytest.mark.parametrize("msg, wparam, ends", [
    (tray.WM_CLOSE, 0, True), (tray.WM_ENDSESSION, 1, True), (tray.WM_ENDSESSION, 0, False)])
def test_shutdown_and_close_end_the_loop(started, msg, wparam, ends):
    t = FakeShell("x", lambda: [], lambda: None)
    th, result = started(t)
    assert wait(lambda: t.visible)
    assert t._wndproc(t._hwnd, tray.WM_QUERYENDSESSION, 0, 0) == 1     # 로그아웃을 막지 않는다
    t.send(msg, wparam)
    th.join(5 if ends else 0.2)
    assert result == ([True] if ends else [])


# ---------------------------------------------------------------- Windows: 보이지 않는 데스크톱에 진짜 메뉴

class HiddenDesktop:
    def __init__(self):
        import ctypes
        from ctypes import wintypes as w
        self.ctypes, u = ctypes, ctypes.WinDLL("user32", use_last_error=True)
        self.proc = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)

        def fn(name, restype, *argtypes):
            f = getattr(u, name)
            f.restype, f.argtypes = restype, argtypes
            return f

        create = fn("CreateDesktopW", w.HANDLE, w.LPCWSTR, w.LPCWSTR, w.LPVOID, w.DWORD, w.DWORD, w.LPVOID)
        self.close = fn("CloseDesktop", w.BOOL, w.HANDLE)
        self.use = fn("SetThreadDesktop", w.BOOL, w.HANDLE)
        self.enum = fn("EnumDesktopWindows", w.BOOL, w.HANDLE, self.proc, w.LPARAM)
        self.cls = fn("GetClassNameW", ctypes.c_int, w.HWND, w.LPWSTR, ctypes.c_int)
        self.shown = fn("IsWindowVisible", w.BOOL, w.HWND)
        self.send = fn("SendMessageW", ctypes.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.default = fn("GetMenuDefaultItem", w.UINT, w.HMENU, w.UINT, w.UINT)
        self.count = fn("GetMenuItemCount", ctypes.c_int, w.HMENU)
        self.text = fn("GetMenuStringW", ctypes.c_int, w.HMENU, w.UINT, w.LPWSTR, ctypes.c_int, w.UINT)
        self.handle = create(f"lms-agent-test-{os.getpid()}", None, None, 0, 0x01FF, None)

    def menu(self):
        """지금 열려 있는 메뉴(HMENU). 없으면 None."""
        found = []

        def each(h, _):
            b = self.ctypes.create_unicode_buffer(32)
            self.cls(h, b, 32)
            if b.value == "#32768" and self.shown(h):
                found.append(h)
            return True

        self.enum(self.handle, self.proc(each), 0)
        return (self.send(found[0], 0x01E1, 0, 0) or None) if found else None      # MN_GETHMENU

    def labels(self, menu):
        out = []
        for i in range(self.count(menu)):
            b = self.ctypes.create_unicode_buffer(100)
            self.text(menu, i, b, 100, 0x400)
            out.append(b.value)
        return out


@windows
def test_real_menu_pick_cancel_and_stop(started):
    desk = HiddenDesktop()
    if not desk.handle:
        pytest.skip("데스크톱을 만들 수 없는 환경")
    picked, opens = [], []

    def items():
        opens.append(1)
        return [Item("열기", lambda: picked.append("open"), default=True), Item(None),
                Item(f"동기화 {len(opens)}", lambda: picked.append("sync"))]

    t = FakeShell("x", items, lambda: None)
    th, result = started(t, before=lambda: desk.use(desk.handle))
    assert wait(lambda: t.visible)

    def popup():
        t.send(tray.WM_TRAY, 0, CTX | tray.ICON_ID << 16)
        if not wait(desk.menu):
            if os.environ.get("CI"):
                pytest.skip("메뉴를 띄울 수 없는 환경")
            pytest.fail("메뉴가 열리지 않았다")
        return desk.menu()

    menu = popup()
    assert desk.labels(menu) == ["열기", "", "동기화 1"] and desk.default(menu, 0, 0) == 1
    for key in (0x28, 0x28, 0x0D):                # ↓ ↓ Enter(구분선은 건너뛴다)
        t.send(0x0100, key)
    assert wait(lambda: picked == ["sync"]) and wait(lambda: not t._in_menu)
    assert desk.labels(popup())[2] == "동기화 2"     # 열 때마다 새로
    t.send(0x0100, 0x1B)                          # Esc
    assert wait(lambda: not t._in_menu)
    popup()
    t.stop()                                      # 메뉴가 열려 있어도 바로 끝난다
    th.join(5)
    assert result == [True] and picked == ["sync"] and not desk.menu()
    desk.close(desk.handle)


# ---------------------------------------------------------------- Windows: 진짜 아이콘(잠깐)

@windows
def test_real_icon_comes_and_goes(started):
    t = tray.Tray("LMS Agent 테스트", lambda: [], lambda: None, retry_seconds=2)
    th, result = started(t)
    if not wait(lambda: t.visible or not th.is_alive()) or not t.visible:
        pytest.skip("작업 표시줄이 없는 환경")
    hwnd = t._hwnd
    t.tooltip("LMS Agent 테스트 · 곧 사라집니다")
    time.sleep(0.1)
    assert th.is_alive() and t._shell(tray.NIM_MODIFY, hwnd) is True   # 있는 아이콘만 고칠 수 있다
    t.stop()
    th.join(5)
    assert result == [True] and t._shell(tray.NIM_MODIFY, hwnd) is False
