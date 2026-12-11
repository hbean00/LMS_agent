"""실행 방식(계약 31-1): 터미널 없이 백그라운드로 도는 앱.

- 켜진 앱 찾기: 켜지면 `<데이터 폴더>/running.json`에 포트·버전을 적는다. 믿지는 않고 `/api/ping`으로 확인한다(같은 데이터 폴더인지 해시로).
- 터미널에서 `lms-agent`를 부르면 앱을 터미널과 떨어진 프로세스로 띄운다 — 터미널을 닫아도 계속 돈다.
- Windows exe는 콘솔 없는 프로그램이라 출력할 곳이 없다: 앱은 `app.log`에, 명령(sync·grades-check 등)은 부른 터미널에 붙어 출력한다.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

LOG_NAME = "app.log"
LOG_MAX = 1_000_000
RUNNING = "running.json"
_TOKEN = re.compile(r'name="lms-agent-token" content="([^"]+)"')


# ---------------------------------------------------------------- 터미널·출력

def console_window() -> bool:
    """이 프로세스에 콘솔이 있는지(Windows). 다른 OS는 터미널에 붙어 있는지."""
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.kernel32.GetConsoleWindow.restype = ctypes.c_void_p
        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    for s in (sys.stdin, sys.stdout):
        try:
            if s is not None and s.isatty():
                return True
        except (ValueError, OSError):
            pass
    return False


def ancestors(pid: int, parents: dict, limit: int = 8) -> list[int]:
    """pid의 부모·조부모… (가까운 것부터). parents = {pid: 부모 pid}. 번호가 돌려 쓰여 고리가 생겨도 멈춘다."""
    out = []
    while len(out) < limit:
        pid = parents.get(pid, 0)
        if not pid or pid in out:
            break
        out.append(pid)
    return out


def _parents() -> dict:
    """지금 도는 프로세스들의 {pid: 부모 pid}(Windows)."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("base", wintypes.LONG), ("flags", wintypes.DWORD), ("exe", wintypes.WCHAR * 260)]
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k.CreateToolhelp32Snapshot(0x2, 0)                   # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return {}
    out, e = {}, Entry()
    e.dwSize = ctypes.sizeof(Entry)
    try:
        ok = k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out[e.pid] = e.parent
            ok = k.Process32NextW(snap, ctypes.byref(e))
    finally:
        k.CloseHandle(snap)
    return out


def attach_terminal() -> bool:
    """콘솔 없는 exe를 터미널에서 명령으로 불렀을 때: 그 터미널에 붙어 출력한다. 붙었으면 True.
    한 파일 exe는 압축을 푸는 프로세스가 사이에 끼어 부모에게는 콘솔이 없다 → 콘솔이 있는 가장 가까운 조상을 찾는다."""
    if sys.platform != "win32" or sys.stdout is not None:
        return False
    import ctypes
    k = ctypes.windll.kernel32
    if not any(k.AttachConsole(ctypes.c_uint32(p)) for p in ancestors(os.getpid(), _parents())):
        return False
    try:
        enc = f"cp{k.GetConsoleOutputCP()}"
        sys.stdout = open("CONOUT$", "w", encoding=enc, errors="replace", buffering=1)
        sys.stderr = open("CONOUT$", "w", encoding=enc, errors="replace", buffering=1)
        sys.stdin = open("CONIN$", "r", encoding=f"cp{k.GetConsoleCP()}", errors="replace")
        print()                                                 # 터미널이 이미 다음 줄 표시를 찍었다
        return True
    except (OSError, LookupError):
        return False


def log_output(home: Path) -> None:
    """출력할 곳이 없으면 app.log에 덧붙인다(1MB가 넘으면 한 번 갈아 둔다)."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        home.mkdir(parents=True, exist_ok=True)
        path = home / LOG_NAME
        if path.exists() and path.stat().st_size > LOG_MAX:
            os.replace(path, path.with_suffix(".old.log"))
        f = open(path, "a", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        return
    sys.stdout = sys.stdout or f
    sys.stderr = sys.stderr or f


def alert(title: str, body: str) -> None:
    """콘솔이 없을 때 켜지 못한 까닭을 알린다(Windows 대화 상자)."""
    if sys.platform == "win32" and not console_window():
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, body[:1500], title, 0x10 | 0x10000)   # 오류 아이콘, 맨 앞으로


# ---------------------------------------------------------------- 켜진 앱 찾기·끄기

def mark_running(home: Path, port: int, version: str) -> None:
    try:
        (home / RUNNING).write_text(json.dumps({"port": port, "pid": os.getpid(), "version": version}), "utf-8")
    except OSError:
        pass


def unmark_running(home: Path) -> None:
    """이 프로세스가 적은 것만 지운다(그 사이 다른 앱이 켜졌으면 그대로)."""
    path = home / RUNNING
    try:
        if json.loads(path.read_text("utf-8")).get("pid") == os.getpid():
            path.unlink()
    except (OSError, ValueError, AttributeError):
        pass


def find_running(home: Path, port: int) -> dict | None:
    """이 데이터 폴더로 켜진 앱 → {"port", "version"}. 부른 포트를 먼저, 다음은 running.json에 적힌 포트(8765가 쓰이고 있어 옮겨 간 경우)."""
    from .server import ping
    ports = [port]
    try:
        p = json.loads((home / RUNNING).read_text("utf-8")).get("port")
        if isinstance(p, int) and 0 < p < 65536 and p not in ports:
            ports.append(p)
    except (OSError, ValueError, AttributeError):
        pass
    for p in ports:
        d = ping(home, p)
        if d is not None:
            return {"port": p, "version": str(d.get("version") or "")}
    return None


def quit_running(home: Path, port: int, timeout: float = 45.0) -> bool:
    """켜진 앱을 끈다(화면의 [앱 끄기]와 같은 길 — 돌던 동기화가 저장을 마칠 때까지 기다린다). 꺼졌으면 True."""
    from .server import ping
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{port}"
    try:
        with opener.open(base + "/", timeout=10) as r:
            m = _TOKEN.search(r.read().decode("utf-8", "replace"))
        if not m:
            return False
        req = urllib.request.Request(base + "/api/app/quit", data=b"{}", method="POST", headers={"X-LMS-Agent": m.group(1)})
        opener.open(req, timeout=10).close()
    except OSError:
        return False
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if ping(home, port) is None:
            return True
        time.sleep(0.3)
    return False


# ---------------------------------------------------------------- 백그라운드로 띄우기

def background_argv(port: int) -> list[str]:
    """터미널과 떨어져 돌 앱의 명령(창은 부른 쪽이 연다)."""
    from .autostart import serve_command
    return serve_command(open_browser=False, port=port)


def spawn_background(port: int, home: Path, popen=subprocess.Popen) -> None:
    """앱을 따로 띄운다. 출력은 app.log. 소스 폴더에서 돌릴 때는 PYTHONPATH를 넘긴다."""
    from .schedule import _src_dir
    from .updater import clean_env
    env = clean_env()
    src = _src_dir()
    if src:
        env["PYTHONPATH"] = os.pathsep.join(x for x in (src, env.get("PYTHONPATH")) if x)
    env["PYTHONIOENCODING"] = "utf-8"
    home.mkdir(parents=True, exist_ok=True)
    with open(home / LOG_NAME, "ab") as log:
        kw = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": log, "env": env}
        argv = background_argv(port)
        if os.name != "nt":
            popen(argv, start_new_session=True, **kw)
            return
        flags = 0x00000008 | 0x00000200              # DETACHED_PROCESS(콘솔 없음) | CREATE_NEW_PROCESS_GROUP(Ctrl+C가 안 감)
        try:                                         # 터미널을 닫으면 함께 끝내는 작업(Job)에서도 떨어져 나간다
            popen(argv, creationflags=flags | 0x01000000, **kw)
        except OSError:
            popen(argv, creationflags=flags, **kw)


def wait_running(home: Path, port: int, timeout: float = 60.0) -> dict | None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        run = find_running(home, port)
        if run:
            return run
        time.sleep(0.3)
    return None
