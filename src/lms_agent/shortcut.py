"""바탕화면·시작 메뉴 바로가기(계약 31-4).

- Windows: `LMS Agent.lnk` — ctypes로 IShellLinkW·IPersistFile을 부른다(프로그램을 띄우지 않고, 한글 경로도).
  폴더는 SHGetKnownFolderPath로 찾는다(OneDrive로 옮긴 바탕화면도).
- macOS: 작은 묶음 `LMS Agent.app`(~/Desktop · ~/Applications). Linux: `lms-agent.desktop`(바탕화면 · 앱 목록).
- 가리키는 것: exe면 exe(인자 없음), 파이썬이면 pythonw.exe(없으면 이 파이썬) + 데이터 폴더의 launch.pyw.
  exe가 내려받기·임시 폴더에 있으면(Windows) `%LOCALAPPDATA%\\Programs\\LMS Agent\\lms-agent.exe`로 복사해 그것을 가리킨다.
- **우리 것만 건드린다**: 이 데이터 폴더의 launch.pyw를 켜는 바로가기이거나 이 exe(설치본 포함)를 가리킬 때만 우리 것.
  이름이 같아도 다른 것을 가리키면 덮어쓰지도 지우지도 않는다(만들기는 ValueError).

테스트는 platform·folders·writer(바로가기 파일을 읽고 쓰는 것)·exe·frozen·version을 바꿔 실제 바탕화면·시작 메뉴·설치 폴더를 건드리지 않는다.
"""
from __future__ import annotations

import ctypes
import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from . import __version__, updater
from .autostart import _exec_arg, _unlink, _write
from .schedule import _src_dir

NAME = "LMS Agent"
PLACES = ("desktop", "menu")
LAUNCHER = "launch.pyw"
EXE_NAME = "lms-agent.exe"
VERSION_FILE = "version.txt"
BUNDLE_ID = "kr.lmsagent.shortcut"
DESCRIPTION = "LMS Agent: Canvas 마감·성적 학기 관리자"
FILES = {"win32": NAME + ".lnk", "darwin": NAME + ".app", "linux": "lms-agent.desktop"}
ICONS = {"win32": "app.ico", "darwin": "app.icns", "linux": "app.png"}


def _platform(platform: str | None = None) -> str:
    p = platform or sys.platform
    return "linux" if p.startswith("linux") else p


MENU_NAMES = {"win32": "시작 메뉴", "darwin": "응용 프로그램 폴더", "linux": "앱 목록"}
LABELS = {"desktop": "바탕화면", "menu": MENU_NAMES.get(_platform(), "시작 메뉴")}      # 이 OS에서 부르는 이름(화면·능력·문구가 함께 쓴다)
PLACE_HELP = f"place는 desktop({LABELS['desktop']}) 또는 menu({LABELS['menu']})여야 해요"


def supported(platform: str | None = None) -> bool:
    return _platform(platform) in FILES


@dataclass(frozen=True)
class Link:
    """바로가기 하나가 담는 것."""
    target: str
    args: tuple = ()
    workdir: str = ""
    icon: str = ""


# ---------------------------------------------------------------- 경로 비교

def _real(p) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def _same(a, b) -> bool:
    return bool(a and b) and _real(a) == _real(b)


def _points(link: Link) -> tuple:
    """가리키는 것만. Windows는 .lnk가 경로를 고쳐 적으므로(대소문자·짧은 이름) 파일로, 다른 OS는 글자로 비교한다
    (가상 환경의 파이썬은 원래 파이썬으로 이어지는 링크라 파일로 보면 같아 보인다)."""
    return tuple(_real(x) if x and os.name == "nt" else x for x in (link.target, link.icon, *link.args))


def _inside(path, folder) -> bool:
    try:
        return os.path.commonpath([_real(path), _real(folder)]) == _real(folder)
    except ValueError:          # 드라이브가 다르다
        return False


# ---------------------------------------------------------------- Windows: 폴더와 .lnk (ctypes COM)

class _GUID(ctypes.Structure):
    _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]


def _guid(text: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


KNOWN_FOLDERS = {"desktop": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641", "menu": "A77F5D77-2E2B-44C3-A6A2-ABA601054A51",
                 "downloads": "374DE290-123F-4565-9164-39C4925E467B", "local": "F1B32785-6FBA-4FCF-9D55-7B8E7F157091"}
CLSID_SHELL_LINK = "00021401-0000-0000-C000-000000000046"
IID_SHELL_LINK_W = "000214F9-0000-0000-C000-000000000046"
IID_PERSIST_FILE = "0000010B-0000-0000-C000-000000000046"
E_ACCESSDENIED = 0x80070005
RPC_E_CHANGED_MODE = 0x80010106
_BUF = 4096


def known_folder(name: str) -> Path | None:
    """Windows의 알려진 폴더(desktop·menu=시작 메뉴의 프로그램·downloads·local). 못 찾으면 None."""
    if sys.platform != "win32" or name not in KNOWN_FOLDERS:
        return None
    shell, ole = ctypes.WinDLL("shell32"), ctypes.WinDLL("ole32")   # 따로 연 DLL: 다른 모듈의 windll 함수 모양을 바꾸지 않게
    get = shell.SHGetKnownFolderPath
    get.argtypes = [ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    get.restype = ctypes.c_long
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole.CoTaskMemFree.restype = None
    out = ctypes.c_void_p()
    hr = get(ctypes.byref(_guid(KNOWN_FOLDERS[name])), 0, None, ctypes.byref(out))
    try:
        return Path(ctypes.wstring_at(out.value)) if hr >= 0 and out.value else None
    finally:
        ole.CoTaskMemFree(out)      # 실패해도 풀어야 한다(문서)


def _check(hr: int, what: str) -> int:
    if hr < 0:
        code = hr & 0xFFFFFFFF
        why = " — 폴더 권한이나 Windows 보안의 '제어된 폴더 액세스'가 막았을 수 있어요" if code == E_ACCESSDENIED else ""
        raise OSError(f"{what}(오류 0x{code:08X}){why}")
    return hr


def _method(obj, index: int, *argtypes):
    """COM 개체의 가상 함수표 index번째 함수(HRESULT를 정수로 돌려준다)."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtbl[index])
    return lambda *args: fn(obj, *args)


@contextmanager
def _shell_link():
    """(IShellLinkW, IPersistFile). 이 스레드의 COM을 켜고, 켠 만큼만 끈다."""
    ole = ctypes.WinDLL("ole32")
    ole.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole.CoInitializeEx.restype = ctypes.c_long
    ole.CoUninitialize.argtypes = []
    ole.CoUninitialize.restype = None
    ole.CoCreateInstance.argtypes = [ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(_GUID),
                                     ctypes.POINTER(ctypes.c_void_p)]
    ole.CoCreateInstance.restype = ctypes.c_long
    what = "Windows 바로가기 기능을 쓰지 못했어요"
    init = ole.CoInitializeEx(None, 0x2 | 0x4)      # APARTMENTTHREADED | DISABLE_OLE1DDE
    # S_OK·S_FALSE(이미 켜져 있음)는 CoUninitialize로 짝을 맞춘다. 다른 방식으로 이미 켜져 있으면 그대로 쓰고 끄지 않는다
    if init < 0 and init & 0xFFFFFFFF != RPC_E_CHANGED_MODE:
        _check(init, what)
    link, file = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        _check(ole.CoCreateInstance(ctypes.byref(_guid(CLSID_SHELL_LINK)), None, 1,       # CLSCTX_INPROC_SERVER
                                    ctypes.byref(_guid(IID_SHELL_LINK_W)), ctypes.byref(link)), what)
        _check(_method(link, 0, ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))(
            ctypes.byref(_guid(IID_PERSIST_FILE)), ctypes.byref(file)), what)
        yield link, file
    finally:
        for p in (file, link):
            if p.value:
                _method(p, 2)()                     # Release
        if init >= 0:
            ole.CoUninitialize()


def _split_args(text: str) -> tuple:
    """명령줄 인자 → 목록(Windows의 규칙 그대로)."""
    if not text.strip():
        return ()
    shell, kernel = ctypes.WinDLL("shell32"), ctypes.WinDLL("kernel32")
    shell.CommandLineToArgvW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int)]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    n = ctypes.c_int()
    argv = shell.CommandLineToArgvW("x " + text, ctypes.byref(n))     # 첫 칸은 프로그램 이름 자리
    if not argv:
        return (text,)
    try:
        return tuple(argv[i] for i in range(1, n.value))
    finally:
        kernel.LocalFree(argv)


class LnkFiles:
    """Windows .lnk 읽기·쓰기. 함수 번호는 shobjidl_core.h의 IShellLinkW·objidl.h의 IPersistFile 순서."""

    def write(self, path: Path, link: Link) -> None:
        what = "바로가기를 만들지 못했어요"
        text = ctypes.c_wchar_p
        with _shell_link() as (obj, file):
            _check(_method(obj, 20, text)(link.target), what)                              # SetPath
            _check(_method(obj, 11, text)(subprocess.list2cmdline(link.args)), what)       # SetArguments
            _check(_method(obj, 9, text)(link.workdir), what)                              # SetWorkingDirectory
            _check(_method(obj, 7, text)(DESCRIPTION), what)                               # SetDescription
            if link.icon:
                _check(_method(obj, 17, text, ctypes.c_int)(link.icon, 0), what)           # SetIconLocation
            _check(_method(file, 6, text, ctypes.c_int)(str(path), 1), what)               # IPersistFile::Save

    def read(self, path: Path) -> Link | None:
        """읽지 못하는 파일(바로가기가 아님)이면 None."""
        buf = ctypes.create_unicode_buffer(_BUF)

        def get(index, *more, types=()):
            buf.value = ""
            hr = _method(obj, index, ctypes.c_wchar_p, ctypes.c_int, *types)(buf, _BUF, *more)
            return os.path.expandvars(buf.value) if hr >= 0 else ""

        with _shell_link() as (obj, file):
            if _method(file, 5, ctypes.c_wchar_p, ctypes.c_uint32)(str(path), 0x40) < 0:   # Load(읽기, 다른 쪽을 막지 않음)
                return None
            target = get(3, None, 0x4, types=(ctypes.c_void_p, ctypes.c_uint32))           # GetPath(SLGP_RAWPATH)
            args = get(10)
            workdir = get(8)
            icon = get(16, ctypes.byref(ctypes.c_int()), types=(ctypes.POINTER(ctypes.c_int),))
        return Link(target, _split_args(args), workdir, icon)

    def stamp_file(self, path: Path) -> Path:
        return path

    def delete(self, path: Path) -> None:
        _unlink(path)


# ---------------------------------------------------------------- macOS: LMS Agent.app

def app_script(link: Link) -> str:
    q = shlex.quote
    return "\n".join(["#!/bin/sh",
                      "# LMS Agent 바로가기(설정에서 만들고 지울 수 있어요)",
                      f"cd {q(link.workdir)} 2>/dev/null || cd /",
                      "exec " + " ".join(q(a) for a in (link.target, *link.args))]) + "\n"


class AppBundles:
    """macOS의 작은 .app 묶음. 무엇을 가리키는지는 Info.plist의 LMSAgentLink에 적어 둔다."""

    def write(self, path: Path, link: Link) -> None:
        tmp = path.with_name(f".{path.name}.tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            _write(tmp / "Contents" / "MacOS" / NAME, app_script(link), 0o755)
            (tmp / "Contents" / "Resources").mkdir()
            if link.icon and Path(link.icon).is_file():
                shutil.copyfile(link.icon, tmp / "Contents" / "Resources" / ICONS["darwin"])
            info = {"CFBundleName": NAME, "CFBundleDisplayName": NAME, "CFBundleExecutable": NAME,
                    "CFBundleIdentifier": BUNDLE_ID, "CFBundlePackageType": "APPL", "CFBundleIconFile": ICONS["darwin"],
                    "CFBundleInfoDictionaryVersion": "6.0", "CFBundleShortVersionString": __version__,
                    "LSUIElement": True, "LMSAgentLink": {**asdict(link), "args": list(link.args)}}
            (tmp / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
            self.delete(path)
            os.replace(tmp, path)
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    def read(self, path: Path) -> Link | None:
        try:
            info = plistlib.loads(self.stamp_file(path).read_bytes())
        except (OSError, ValueError, plistlib.InvalidFileException):
            return None
        return _link_of(info.get("LMSAgentLink")) if isinstance(info, dict) and info.get("CFBundleIdentifier") == BUNDLE_ID else None

    def stamp_file(self, path: Path) -> Path:
        return path / "Contents" / "Info.plist"

    def delete(self, path: Path) -> None:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.exists():
            shutil.rmtree(path)


# ---------------------------------------------------------------- Linux: .desktop

_KEY = "X-LMSAgent-Link="


def _value(s: str) -> str:
    return s.replace("\\", "\\\\")      # 데스크톱 항목의 문자열 값 규칙


def desktop_text(link: Link) -> str:
    exec_line = " ".join(_exec_arg(a) for a in (link.target, *link.args))
    lines = ["[Desktop Entry]", "Type=Application", f"Name={NAME}", f"Comment={DESCRIPTION}",
             "Exec=" + _value(exec_line).replace("%", "%%"), "Path=" + _value(link.workdir)]
    if link.icon:
        lines.append("Icon=" + _value(link.icon))
    return "\n".join(lines + ["Terminal=false", "Categories=Education;Office;",
                              _KEY + _value(json.dumps({**asdict(link), "args": list(link.args)}))]) + "\n"


class DesktopFiles:
    """Linux 데스크톱 항목. 무엇을 가리키는지는 X-LMSAgent-Link에 적어 둔다."""

    def write(self, path: Path, link: Link) -> None:
        _write(path, desktop_text(link), 0o755)      # 바탕화면의 항목은 실행 권한이 있어야 켜진다

    def read(self, path: Path) -> Link | None:
        try:
            line = next((x for x in path.read_text("utf-8").splitlines() if x.startswith(_KEY)), None)
            return _link_of(json.loads(line[len(_KEY):].replace("\\\\", "\\"))) if line else None
        except (OSError, ValueError):
            return None

    def stamp_file(self, path: Path) -> Path:
        return path

    def delete(self, path: Path) -> None:
        _unlink(path)


def _link_of(d) -> Link | None:
    if not isinstance(d, dict) or not isinstance(d.get("target"), str) or not isinstance(d.get("args"), list):
        return None
    return Link(d["target"], tuple(str(a) for a in d["args"]), str(d.get("workdir") or ""), str(d.get("icon") or ""))


WRITERS = {"win32": LnkFiles, "darwin": AppBundles, "linux": DesktopFiles}


def _run(args: list[str]) -> str:
    return subprocess.run(args, capture_output=True, text=True, timeout=5).stdout


# ---------------------------------------------------------------- 파이썬으로 돌릴 때 켜는 작은 파일

def launcher_text(home: Path, src: str | None) -> str:
    return f'''# LMS Agent: 바로가기가 켜는 파일이에요. 앱이 켤 때마다 지금 경로로 다시 써요(고쳐도 남지 않아요)
import os
import sys

SRC = {src!r}
if SRC:
    sys.path.insert(0, SRC)
    os.environ["PYTHONPATH"] = os.pathsep.join(p for p in (SRC, os.environ.get("PYTHONPATH")) if p)   # 앱이 다시 켤 때도
os.environ.setdefault("LMS_AGENT_HOME", {str(home)!r})
try:
    from lms_agent.cli import main
except ImportError as e:
    text = ("LMS Agent를 켜지 못했어요. 앱 폴더를 옮겼거나 지웠다면 앱을 한 번 직접 켠 뒤 "
            "설정에서 바로가기를 다시 만들어 주세요.\\n\\n" + str(e))
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, "{NAME}", 0x30)
    sys.exit(text)
main([])
'''


# ---------------------------------------------------------------- 만들기·지우기·맞추기

class Shortcuts:
    """바로가기 관리자. folders = {"desktop", "menu", "downloads", "temp", "local"} 중 쓸 것만(주면 실제 폴더는 보지 않는다),
    writer = 바로가기 파일을 읽고 쓰는 것(write(path, Link)·read(path)·stamp_file(path)·delete(path)).
    exe = 지금 돌고 있는 실행 파일(exe 또는 파이썬)."""

    def __init__(self, home: Path, platform: str | None = None, user_home: Path | None = None, folders: dict | None = None,
                 writer=None, install_dir: Path | None = None, exe: Path | None = None, frozen: bool | None = None,
                 version: str | None = None):
        self.home = Path(os.path.abspath(str(home)))
        self.platform = _platform(platform)
        self.supported = supported(self.platform)
        self.folders = folders
        self._user_home = Path(user_home) if user_home is not None else None
        self.writer = writer or (WRITERS[self.platform]() if self.supported else None)
        self._install_dir = Path(install_dir) if install_dir is not None else None
        self.exe = Path(os.path.abspath(str(exe or sys.executable)))
        # sys.frozen만 켜진 채 파이썬이 돌고 있으면(테스트) exe로 보지 않는다 — 파이썬을 '설치본'으로 복사하지 않게
        self.frozen = bool(frozen) if frozen is not None else \
            bool(getattr(sys, "frozen", False)) and not self.exe.name.lower().startswith("python")
        self.version = version or __version__
        self._seen: dict = {}        # 바로가기 파일 → (고친 시각·크기, 우리 것인지) — 화면이 물을 때마다 .lnk를 열지 않게
        self._xdg: Path | None = None
        self._lock = threading.RLock()

    # 폴더 ----------------------------------------------------------
    def folder(self, name: str) -> Path | None:
        if self.folders is not None:
            p = self.folders.get(name)
            return Path(p) if p else None
        home = self._user_home or Path.home()
        if self.platform == "win32":
            if name == "temp":
                return Path(tempfile.gettempdir()) if self._user_home is None else None
            if self._user_home is None:
                return known_folder(name)
            return home.joinpath(*{"desktop": ("Desktop",), "downloads": ("Downloads",), "local": ("AppData", "Local"),
                                   "menu": ("AppData", "Roaming", "Microsoft", "Windows", "Start Menu", "Programs")}[name])
        if name == "desktop":
            return self._linux_desktop() if self.platform == "linux" and self._user_home is None else home / "Desktop"
        if name == "menu":
            if self.platform == "darwin":
                return home / "Applications"
            xdg = os.environ.get("XDG_DATA_HOME")
            base = Path(xdg) if self._user_home is None and xdg and Path(xdg).is_absolute() else home / ".local" / "share"
            return base / "applications"
        return None

    def _linux_desktop(self) -> Path:
        """바탕화면 폴더(이름이 '바탕화면'일 수도 있다). 없거나 꺼 두었으면(홈 폴더를 알려 줌) ~/Desktop."""
        if self._xdg is None:
            try:
                out = _run(["xdg-user-dir", "DESKTOP"]).strip()
            except (OSError, subprocess.SubprocessError):
                out = ""
            ok = out and os.path.isabs(out) and not _same(out, Path.home())
            self._xdg = Path(out) if ok else Path.home() / "Desktop"
        return self._xdg

    def path(self, place: str) -> Path:
        """그 자리의 바로가기 파일 경로(있는지는 보지 않는다)."""
        if place not in PLACES:
            raise ValueError(PLACE_HELP)
        if not self.supported:
            raise ValueError("이 운영체제에서는 바로가기를 만들 수 없어요")
        base = self.folder(place)
        if base is None:
            raise ValueError(f"{LABELS[place]} 폴더를 찾지 못했어요")
        return base / FILES[self.platform]

    def launcher(self) -> Path:
        return self.home / LAUNCHER

    # 우리 것인지 -----------------------------------------------------
    def _launches_us(self, link: Link) -> bool:
        return len(link.args) == 1 and _same(link.args[0], self.launcher())

    def _mine(self, link: Link | None) -> bool:
        """이 데이터 폴더의 launch.pyw를 켜거나(파이썬), exe로 돌 때 이 exe·설치본·사라진 옛 LMS Agent exe를 가리키는지."""
        if link is None:
            return False
        if self._launches_us(link):
            return True
        if not self.frozen or link.args or not link.target:
            return False
        if _same(link.target, self.exe) or _same(link.target, self.installed_exe()):
            return True
        return bool(re.search(r"lms[-_ ]?agent[^\\/]*$", link.target, re.I)) and not os.path.exists(link.target)

    def _has(self, place: str) -> bool:
        try:
            path = self.path(place)
            st = self.writer.stamp_file(path).stat()
            key = (st.st_mtime_ns, st.st_size)
            hit = self._seen.get(path)
            if hit is None or hit[0] != key:
                hit = self._seen[path] = (key, self._mine(self.writer.read(path)))
            return hit[1]
        except (OSError, ValueError):
            return False

    def status(self) -> dict:
        """{"supported", "desktop", "menu"} — 우리 바로가기가 그 자리에 있는지."""
        if not self.supported:
            return {"supported": False, "desktop": False, "menu": False}
        return {"supported": True, "desktop": self._has("desktop"), "menu": self._has("menu")}

    # 무엇을 가리킬지 ---------------------------------------------------
    def _icon(self) -> str:
        src = Path(__file__).resolve().parent / "data" / ICONS[self.platform]
        if not src.is_file():
            return ""
        if self.frozen and self.platform == "linux":     # exe 안의 파일은 앱이 꺼지면 사라진다
            src = Path(shutil.copyfile(src, self.home / src.name))
        return str(src)

    def _link(self) -> Link:
        """지금 만들 바로가기. 필요하면 exe를 설치하고(내려받기·임시 폴더일 때) launch.pyw를 쓴다."""
        self.home.mkdir(parents=True, exist_ok=True)
        if self.frozen:
            exe = self.install() if self._transient() else self.exe
            return Link(str(exe), (), str(self.home), str(exe) if self.platform == "win32" else self._icon())
        exe = self.exe
        if self.platform == "win32":
            pyw = exe.with_name("pythonw.exe")
            exe = pyw if pyw.exists() else exe
        self._write_launcher()
        return Link(str(exe), (str(self.launcher()),), str(self.home), self._icon())

    def _write_launcher(self) -> None:
        text = launcher_text(self.home, _src_dir())
        try:
            if self.launcher().read_text("utf-8") == text:
                return
        except (OSError, ValueError):
            pass
        _write(self.launcher(), text)

    # 만들기·지우기 -----------------------------------------------------
    def create(self, place: str) -> Path:
        path = self.path(place)
        with self._lock:
            if os.path.lexists(path) and not self._mine(self.writer.read(path)):
                raise ValueError(f"{LABELS[place]}에 이름이 같은 다른 바로가기({path.name})가 있어요. "
                                 "그것을 지우거나 이름을 바꾼 뒤 다시 해 주세요")
            if place == "menu":
                path.parent.mkdir(parents=True, exist_ok=True)
            elif not path.parent.is_dir():
                raise ValueError(f"{LABELS[place]} 폴더를 찾지 못했어요")
            link = self._link()
            self.writer.write(path, link)
            self._seen.pop(path, None)
        return path

    def remove(self, place: str) -> None:
        """우리 바로가기만 지운다(없거나 남의 것이면 그대로). launch.pyw는 작업 표시줄에 고정한 사본이 쓸 수 있어 남긴다."""
        path = self.path(place)
        with self._lock:
            if os.path.lexists(path) and self._mine(self.writer.read(path)):
                self.writer.delete(path)
            self._seen.pop(path, None)

    def refresh(self) -> list[str]:
        """앱을 켤 때: 이미 있는 우리 바로가기가 옛 경로·아이콘을 가리키면 지금 것으로. 고친 자리 목록을 돌려준다.
        다른 데이터 폴더의 것, 잘 열리는 exe 바로가기(다른 곳의 사본 포함)는 건드리지 않는다."""
        done: list[str] = []
        if not self.supported:
            return done
        with self._lock:
            if not self.frozen and self.launcher().exists():
                self._write_launcher()
            for place in PLACES:
                try:
                    path = self.path(place)
                except ValueError:
                    continue
                link = self.writer.read(path) if path.exists() else None
                if not self._mine(link) or (self.frozen and self._works(link)):
                    continue
                want = self._link()
                if _points(link) == _points(want):
                    continue
                self.writer.write(path, want)
                self._seen.pop(path, None)
                done.append(place)
        return done

    def _works(self, link: Link) -> bool:
        """exe로 돌 때 그대로 둘 바로가기: 가리키는 exe가 있거나, 파이썬용이 잘 열리는데 이 exe는 곧 치울 자리(내려받기)에 있다."""
        if not os.path.exists(link.target):
            return False
        return not self._launches_us(link) or (self.launcher().exists() and self._transient() and not self.installed())

    # 설치(Windows exe) -------------------------------------------------
    def _transient(self) -> bool:
        """설치할 수 있고(Windows exe) 지금 exe가 내려받기·임시 폴더에 있는지 — 치우면 바로가기가 깨진다."""
        if self.installed_exe() is None:
            return False
        return any(f and _inside(self.exe, f) for f in (self.folder("downloads"), self.folder("temp")))

    def installed_exe(self) -> Path | None:
        """설치본 자리(있는지는 보지 않는다). Windows exe가 아니면 None."""
        if not self.frozen or self.platform != "win32":
            return None
        if self._install_dir is None:
            local = self.folder("local")
            if local is None:
                return None
            self._install_dir = local / "Programs" / NAME
        return self._install_dir / EXE_NAME

    def installed(self) -> bool:
        """설치본이 있는지(Windows exe로 돌 때만 True일 수 있다)."""
        dst = self.installed_exe()
        return dst is not None and dst.is_file()

    def _installed_version(self) -> str | None:
        try:
            return updater.clean_version((self.installed_exe().parent / VERSION_FILE).read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def install(self) -> Path:
        """지금 exe를 설치 폴더로 복사하고(없거나 더 옛 버전일 때만) 그 경로를 돌려준다."""
        dst = self.installed_exe()
        if dst is None or _same(self.exe, dst):
            return self.exe
        with self._lock:
            now = self._installed_version()
            if not dst.is_file() or now is None or updater.is_newer(self.version, now):
                self._copy_exe(dst)
            self._copy_env()
        return dst

    def _copy_exe(self, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        new = dst.with_name(dst.name + ".new")
        try:
            shutil.copyfile(self.exe, new)
            try:
                os.replace(new, dst)
            except PermissionError:              # 설치본이 켜져 있다: 이름을 .old로 바꾸고 그 자리에(updater와 같은 방법)
                updater.swap_executable(dst, new)
        except OSError:
            updater.cleanup_executable(dst, files=[new])
            raise
        _write(dst.parent / VERSION_FILE, self.version + "\n")
        self._clean_old(dst)

    def _clean_old(self, dst: Path) -> None:
        updater.cleanup_executable(dst, files=[p for p in updater.leftover_files(dst) if not p.name.endswith(".new")])

    def _copy_env(self) -> None:
        """exe 옆의 우리 .env(구글 연결용 값)를 데이터 폴더에도 — 설치본 옆에는 없다. 이미 있으면 그대로. 내용은 어디에도 적지 않는다."""
        src, dst = self.exe.parent / ".env", self.home / ".env"
        try:
            if not dst.exists() and b"LMS_AGENT_" in src.read_bytes():
                shutil.copy2(src, dst)
        except OSError:
            pass

    def sync_installed(self) -> bool:
        """앱을 켤 때: 다른 곳의 더 새 exe가 켜졌으면 설치본도 바꾼다(바꿨으면 True).
        설치본이 스스로 업데이트했으면 version.txt를 맞춘다 — 아니면 옛 exe가 새 설치본을 덮을 수 있다."""
        if not self.installed():
            return False
        dst = self.installed_exe()
        with self._lock:
            now = self._installed_version()
            if _same(self.exe, dst):
                if now != updater.clean_version(self.version):
                    _write(dst.parent / VERSION_FILE, self.version + "\n")
                return False
            self._clean_old(dst)
            if now is None or not updater.is_newer(self.version, now):
                return False
            self._copy_exe(dst)
            return True
