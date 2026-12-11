"""앱 창 열기(계약 31-2): 화면을 주소창 없는 별도 창으로 연다.

크롬 계열 브라우저의 `--app=<주소>`를 쓴다 — 따로 설치하는 것이 없고, 구글 연결·Canvas 토큰 페이지도 진짜 브라우저라 그대로 된다.
기본 브라우저가 크롬 계열이면 그것(로그인해 둔 Canvas를 이어 쓰게), 아니면 Edge·Chrome 순. 못 찾거나 설정이 "browser"면 기본 브라우저 탭.
테스트는 run·opener를 바꿔 실제 창을 띄우지 않는다(conftest도 막아 둔다).
"""
from __future__ import annotations

import ntpath
import os
import shlex
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path

MODES = ("app", "browser")
DEFAULT_MODE = "app"
SIZE = "1280,860"
# --app을 지원하는 크롬 계열(실행 파일 이름). Opera·Firefox·Safari는 없다
_WIN_EXES = ("msedge.exe", "chrome.exe", "whale.exe", "brave.exe", "vivaldi.exe")
_MAC_APPS = ("Google Chrome", "Microsoft Edge", "Whale", "Brave Browser", "Vivaldi")
_LINUX_CMDS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge", "microsoft-edge-stable",
               "naver-whale", "brave-browser", "vivaldi")


def mode_of(settings) -> str:
    m = (settings or {}).get("open_in") if isinstance(settings, dict) else None
    return m if m in MODES else DEFAULT_MODE


# ---------------------------------------------------------------- 브라우저 찾기

def _reg(root: str, path: str, name: str | None = None) -> str | None:
    import winreg
    try:
        with winreg.OpenKey(getattr(winreg, root), path) as k:
            v = winreg.QueryValueEx(k, name)[0]
        return v if isinstance(v, str) else None
    except OSError:
        return None


def _exe_of(command: str | None) -> Path | None:
    """'"C:\\…\\msedge.exe" --single-argument %1' → 실행 파일 경로."""
    s = (command or "").strip()
    if not s:
        return None
    exe = s[1:].split('"', 1)[0] if s.startswith('"') else s.split(".exe", 1)[0] + ".exe"
    return Path(os.path.expandvars(exe))


def _windows_browser(reg=_reg, exists=Path.is_file) -> Path | None:
    found = []
    prog = reg("HKEY_CURRENT_USER", r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice", "ProgId")
    if prog:
        found.append(_exe_of(reg("HKEY_CLASSES_ROOT", prog + r"\shell\open\command")))
    for exe in _WIN_EXES:
        for root in ("HKEY_CURRENT_USER", "HKEY_LOCAL_MACHINE"):
            found.append(_exe_of(reg(root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths" + "\\" + exe)))
    return next((p for p in found if p is not None and ntpath.basename(str(p)).lower() in _WIN_EXES and exists(p)), None)


def app_command(url: str, platform: str | None = None) -> list[str] | None:
    """앱 창을 여는 명령. 크롬 계열 브라우저가 없으면 None."""
    args = [f"--app={url}", f"--window-size={SIZE}"]
    p = platform or sys.platform
    if p == "win32":
        exe = _windows_browser()
        return [str(exe), *args] if exe else None
    if p == "darwin":
        for base in (Path("/Applications"), Path.home() / "Applications"):
            for name in _MAC_APPS:
                if (base / f"{name}.app").is_dir():
                    return ["open", "-na", str(base / f"{name}.app"), "--args", *args]
        return None
    exe = next((w for w in map(shutil.which, _LINUX_CMDS) if w), None)
    return [exe, *args] if exe else None


# ---------------------------------------------------------------- 열기

def _run(args: list[str]) -> None:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    extra = {} if os.name == "nt" else {"start_new_session": True}   # 앱을 꺼도 창이 같이 닫히지 않게
    subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=flags, **extra)


def _open_tab(url: str) -> None:
    webbrowser.open(url)


def open_ui(url: str, mode: str = DEFAULT_MODE, run=None, opener=None) -> str:
    """화면을 연다 → 실제로 연 방식("app" | "browser")."""
    if mode == "app":
        cmd = app_command(url)
        if cmd:
            try:
                (run or _run)(cmd)
                return "app"
            except OSError:
                pass                       # 브라우저가 지워졌거나 막힘 → 평소처럼 탭으로
    (opener or _open_tab)(url)
    return "browser"


def describe(url: str) -> str:
    """지금 앱 창을 여는 명령(진단용)."""
    return " ".join(shlex.quote(a) for a in app_command(url) or ["(기본 브라우저)"])
