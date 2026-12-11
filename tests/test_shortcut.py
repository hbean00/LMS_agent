"""바탕화면·시작 메뉴 바로가기(계약 31-4·31-5): 만들기·지우기·맞추기, 우리 것만 건드리기, exe 설치, OS별 파일, API, 말로 시키기.
실제 바탕화면·시작 메뉴·설치 폴더는 건드리지 않는다 — 폴더는 folders=, 바로가기 파일은 writer=로 바꾼다(.lnk는 Windows에서만 진짜로 만들어 본다)."""
import json
import os
import plistlib
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from lms_agent import actions, autostart, capabilities, schedule, shortcut
from lms_agent.api import ApiError
from lms_agent.server import App
from lms_agent.shortcut import Link, Shortcuts
from lms_agent.store import Store

WIN = sys.platform == "win32"


class FakeLinks:
    """.lnk 대신 JSON 파일(어느 OS에서나 Windows 규칙을 시험한다)."""

    def __init__(self):
        self.reads = 0

    def write(self, path, link):
        path.write_text(json.dumps([link.target, list(link.args), link.workdir, link.icon]), "utf-8")

    def read(self, path):
        self.reads += 1
        try:
            target, args, workdir, icon = json.loads(path.read_text("utf-8"))
        except ValueError:
            return None
        return Link(target, tuple(args), workdir, icon)

    def stamp_file(self, path):
        return path

    def delete(self, path):
        path.unlink()


class PC:
    """임시 폴더로 만든 PC 하나."""

    def __init__(self, root: Path):
        self.root = root
        self.home = root / "홍 길동" / "데이터"
        self.folders = {k: root / v for k, v in {"desktop": "바탕 화면", "menu": "시작/프로그램", "downloads": "Downloads",
                                                 "temp": "Temp", "local": "Local"}.items()}
        self.folders["desktop"].mkdir(parents=True)
        self.installed = self.folders["local"] / "Programs" / "LMS Agent" / "lms-agent.exe"

    def file(self, rel: str, data: str = "exe") -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(data, "utf-8")
        return p

    def python(self, exe=None, home=None, **kw) -> Shortcuts:
        return Shortcuts(home or self.home, platform="win32", folders=self.folders, writer=kw.pop("writer", None) or FakeLinks(),
                         exe=exe or self.file("Python/python.exe"), frozen=False, **kw)

    def app(self, exe: Path, version="0.9.0", home=None) -> Shortcuts:
        return Shortcuts(home or self.home, platform="win32", folders=self.folders, writer=FakeLinks(), exe=exe, frozen=True,
                         version=version)


@pytest.fixture()
def pc(tmp_path):
    return PC(tmp_path)


def everything(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


# ---------------------------------------------------------------- 파이썬으로 돌릴 때

def test_python_shortcut_runs_the_launcher_in_the_data_folder(pc):
    sc = pc.python()
    assert sc.status() == {"supported": True, "desktop": False, "menu": False}
    path = sc.create("desktop")
    assert path == pc.folders["desktop"] / "LMS Agent.lnk"
    link = sc.writer.read(path)
    assert (Path(link.target).name, link.args, link.workdir) == ("python.exe", (str(pc.home / "launch.pyw"),), str(pc.home))
    pc.file("Python/pythonw.exe")                                         # 창 없는 파이썬이 있으면 그것
    menu = sc.create("menu")                                              # 시작 메뉴 폴더는 없으면 만든다
    assert Path(sc.writer.read(menu).target).name == "pythonw.exe"
    assert sc.status() == {"supported": True, "desktop": True, "menu": True} and not sc.installed()
    sc.remove("desktop")
    sc.remove("desktop")                                                  # 이미 없어도 괜찮다
    assert sc.status() == {"supported": True, "desktop": False, "menu": True}
    with pytest.raises(ValueError, match="desktop"):
        sc.create("taskbar")


def test_launcher_finds_the_source_folder_and_keeps_this_data_folder(tmp_path):
    """launch.pyw를 진짜로 돌려 본다(가짜 lms_agent — 앱은 켜지 않는다)."""
    src, home = tmp_path / "소스 폴더'", tmp_path / "데이터 폴더"
    (src / "lms_agent").mkdir(parents=True)
    (src / "lms_agent" / "__init__.py").write_text("", "utf-8")
    (src / "lms_agent" / "cli.py").write_text(
        "import json, os\n"
        "def main(argv):\n"
        "    open('out.json', 'w').write(json.dumps([argv, os.environ['LMS_AGENT_HOME'], os.environ['PYTHONPATH']]))\n", "utf-8")
    home.mkdir()
    (home / "launch.pyw").write_text(shortcut.launcher_text(home, str(src)), "utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("LMS_AGENT_HOME", "PYTHONPATH")}
    subprocess.run([sys.executable, str(home / "launch.pyw")], cwd=tmp_path, env=env, check=True, timeout=60)
    assert json.loads((tmp_path / "out.json").read_text()) == [[], str(home), str(src)]
    subprocess.run([sys.executable, str(home / "launch.pyw")], cwd=tmp_path, env={**env, "LMS_AGENT_HOME": "other"}, check=True, timeout=60)
    assert json.loads((tmp_path / "out.json").read_text())[1] == "other"   # 이미 정해져 있으면 그대로
    assert "SRC = None" in shortcut.launcher_text(home, None)              # pip로 설치했으면 경로를 넣지 않는다


def test_never_overwrites_or_deletes_someone_elses_shortcut(pc):
    sc = pc.python()
    path = sc.path("desktop")
    for other in (Link(str(pc.file("Games/game.exe"))), Link("python.exe", (str(pc.root / "다른 데이터" / "launch.pyw"),)),
                  Link(str(pc.file("Apps/lms-agent.exe")))):               # 파이썬으로 돌 때 exe 바로가기는 우리 것이 아니다
        sc.writer.write(path, other)
        before = path.read_bytes()
        assert sc.status()["desktop"] is False and sc.refresh() == []
        with pytest.raises(ValueError, match="바탕화면에 이름이 같은 다른 바로가기"):
            sc.create("desktop")
        sc.remove("desktop")
        assert path.read_bytes() == before
    path.write_text("바로가기가 아닌 파일", "utf-8")
    with pytest.raises(ValueError):
        sc.create("desktop")
    sc.remove("desktop")
    assert path.exists() and not (pc.home / "launch.pyw").exists()


def test_refresh_fixes_only_this_data_folders_shortcuts(pc, monkeypatch):
    sc = pc.python()
    assert sc.refresh() == [] and not pc.home.exists()                    # 만든 적이 없으면 아무것도 만들지 않는다
    path = sc.create("desktop")
    assert sc.refresh() == []                                             # 그대로면 다시 쓰지 않는다
    before = everything(pc.root)
    assert pc.python(home=pc.root / "시험", exe=pc.file("New/python.exe")).refresh() == []   # 다른 데이터 폴더의 앱은 건드리지 않는다
    (pc.root / "New" / "python.exe").unlink()
    assert everything(pc.root) == before

    new = pc.file("Python314/pythonw.exe")                                # 파이썬을 다시 설치했고 소스 폴더도 옮겼다
    monkeypatch.setattr(shortcut, "_src_dir", lambda: "/옮긴 곳/src")
    moved = pc.python(exe=new)
    assert moved.refresh() == ["desktop"]
    assert moved.writer.read(path).target == str(new) and "/옮긴 곳/src" in (pc.home / "launch.pyw").read_text("utf-8")
    assert not moved.path("menu").exists()
    (pc.home / "launch.pyw").unlink()                                     # 켜는 파일만 사라졌으면 다시 만든다
    assert moved.refresh() == [] and (pc.home / "launch.pyw").exists()


def test_status_does_not_reopen_unchanged_files(pc):
    sc = pc.python()
    sc.create("desktop")
    sc.status()
    n = sc.writer.reads
    for _ in range(5):
        assert sc.status()["desktop"]
    assert sc.writer.reads == n
    sc.writer.write(sc.path("desktop"), Link("C:/다른 프로그램.exe"))
    assert sc.status()["desktop"] is False                                # 파일이 바뀌면 다시 본다


# ---------------------------------------------------------------- exe: 그 자리·설치

def test_exe_in_a_normal_folder_is_used_as_is(pc):
    exe = pc.file("Apps/lms-agent.exe")
    sc = pc.app(exe)
    link = sc.writer.read(sc.create("desktop"))
    assert link == Link(str(exe), (), str(pc.home), str(exe))             # 아이콘도 exe의 것
    assert not pc.installed.exists() and not sc.installed() and not (pc.home / "launch.pyw").exists()
    assert sc.sync_installed() is False


@pytest.mark.parametrize("where", ["Downloads/lms-agent-windows (1).exe", "Temp/압축/lms-agent-windows.exe"])
def test_exe_in_downloads_is_installed_first(pc, where):
    exe = pc.file(where, "v0.9.0")
    (exe.parent / ".env").write_text("LMS_AGENT_GOOGLE_CLIENT_ID=가짜\n", "utf-8")
    sc = pc.app(exe)
    link = sc.writer.read(sc.create("desktop"))
    assert link.target == str(pc.installed) == link.icon and pc.installed.read_text() == "v0.9.0"
    assert (pc.installed.parent / "version.txt").read_text().strip() == "0.9.0" and sc.installed()
    assert (pc.home / ".env").read_text("utf-8") == "LMS_AGENT_GOOGLE_CLIENT_ID=가짜\n"
    assert sorted(p.name for p in pc.installed.parent.iterdir()) == ["lms-agent.exe", "version.txt"]
    (pc.home / ".env").write_text("LMS_AGENT_GOOGLE_CLIENT_ID=내 것\n", "utf-8")
    exe.unlink()                                                          # 내려받은 파일을 치워도 설치본으로 켜진다
    here = pc.app(pc.installed)
    assert here.status()["desktop"] and here.refresh() == []
    here.create("menu")
    assert "내 것" in (pc.home / ".env").read_text("utf-8")


def test_other_peoples_env_is_not_copied(pc):
    exe = pc.file("Downloads/lms-agent-windows.exe")
    pc.file("Downloads/.env", "OTHER_PROJECT_KEY=x\n")
    pc.app(exe).create("desktop")
    assert not (pc.home / ".env").exists()


def test_newer_exe_elsewhere_updates_the_installed_one(pc):
    old = pc.app(pc.file("Downloads/old.exe", "v0.9.0"))
    assert old.sync_installed() is False and not pc.installed.exists()    # 설치한 적이 없으면 설치하지 않는다
    old.create("desktop")
    assert pc.app(pc.file("Apps/new.exe", "v0.10.0"), "0.10.0").sync_installed() is True
    assert pc.installed.read_text() == "v0.10.0" and (pc.installed.parent / "version.txt").read_text().strip() == "0.10.0"
    assert old.sync_installed() is False                                  # 더 옛 것은 덮지 않는다
    old.create("menu")
    assert pc.installed.read_text() == "v0.10.0"
    # 설치본이 스스로 업데이트한 뒤(version.txt는 옛 값) 켜지면 맞춰 둔다 → 옛 내려받은 파일이 덮지 않는다
    pc.installed.write_text("v0.12.0")
    assert pc.app(pc.installed, "0.12.0").sync_installed() is False
    assert pc.app(pc.file("Downloads/mid.exe", "v0.11.0"), "0.11.0").sync_installed() is False
    assert pc.installed.read_text() == "v0.12.0"
    assert pc.python().sync_installed() is False


def test_running_installed_exe_is_moved_aside(pc, monkeypatch):
    pc.app(pc.file("Downloads/a.exe", "v0.9.0")).create("desktop")
    real, blocked = os.replace, []

    def replace(src, dst):
        if Path(dst) == pc.installed and pc.installed.exists():          # 켜져 있는 exe는 덮어쓸 수 없다(이름은 바꿀 수 있다)
            blocked.append(dst)
            raise PermissionError(13, "사용 중")
        real(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    assert pc.app(pc.file("Downloads/b.exe", "v0.9.1"), "0.9.1").sync_installed() is True
    assert blocked and pc.installed.read_text() == "v0.9.1"
    assert sorted(p.name for p in pc.installed.parent.iterdir()) == ["lms-agent.exe", "version.txt"]


def test_refresh_for_exe_repairs_only_broken_shortcuts(pc):
    a = pc.file("Apps/lms-agent-windows.exe")
    path = pc.app(a).create("desktop")
    b = pc.app(pc.file("Tools/lms-agent.exe"))
    assert b.refresh() == [] and b.writer.read(path).target == str(a)     # 잘 열리는 다른 사본은 그대로
    with pytest.raises(ValueError, match="이름이 같은 다른 바로가기"):
        b.create("desktop")
    a.unlink()                                                            # exe를 옮겼다(옛 자리에는 없다)
    assert pc.python().refresh() == [] and b.writer.read(path).target == str(a)   # 파이썬으로 돌 때는 exe 바로가기를 건드리지 않는다
    assert b.refresh() == ["desktop"] and b.writer.read(path).target == str(pc.root / "Tools" / "lms-agent.exe")
    b.writer.write(path, Link(str(pc.root / "없는 게임.exe")))              # 다른 프로그램의 깨진 바로가기
    assert b.refresh() == [] and b.status()["desktop"] is False


def test_moving_from_python_to_exe_repoints_the_shortcut(pc):
    path = pc.python().create("desktop")
    dl = pc.app(pc.file("Downloads/lms-agent-windows.exe"))
    assert dl.refresh() == [] and not pc.installed.exists()               # 잘 열리는데 묻지 않고 설치하지는 않는다
    exe = pc.file("Apps/lms-agent.exe")
    assert pc.app(exe, home=pc.root / "다른 데이터").refresh() == []
    sc = pc.app(exe)
    assert sc.refresh() == ["desktop"] and sc.writer.read(path) == Link(str(exe), (), str(pc.home), str(exe))


def test_patched_frozen_flag_does_not_make_python_an_app(pc, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(pc.file("bin/python3.12")))
    assert Shortcuts(pc.home, platform="win32", folders=pc.folders, writer=FakeLinks()).frozen is False


# ---------------------------------------------------------------- macOS·Linux 파일

def test_macos_app_bundle(tmp_path, monkeypatch):
    home, user = tmp_path / "it's 데이터", tmp_path / "user"
    (user / "Desktop").mkdir(parents=True)
    icon = tmp_path / "app.icns"
    icon.write_bytes(b"icns")
    sc = Shortcuts(home, platform="darwin", user_home=user, exe=tmp_path / "bin dir" / "python3", frozen=False)
    monkeypatch.setattr(sc, "_icon", lambda: str(icon))
    path = sc.create("desktop")
    assert path == user / "Desktop" / "LMS Agent.app" and sc.create("menu") == user / "Applications" / "LMS Agent.app"
    info = plistlib.loads((path / "Contents" / "Info.plist").read_bytes())
    assert (info["CFBundleIdentifier"], info["CFBundleExecutable"], info["LSUIElement"]) == ("kr.lmsagent.shortcut", "LMS Agent", True)
    assert (path / "Contents" / "Resources" / info["CFBundleIconFile"]).read_bytes() == b"icns"
    script = path / "Contents" / "MacOS" / "LMS Agent"
    assert script.read_text("utf-8").startswith("#!/bin/sh\n")
    if not WIN:
        assert os.access(script, os.X_OK)
    assert sc.status() == {"supported": True, "desktop": True, "menu": True} and sc.refresh() == []
    assert Shortcuts(tmp_path / "other", platform="darwin", user_home=user).status()["desktop"] is False
    sc.create("desktop")                                                  # 다시 만들어도 된다
    sc.remove("desktop")
    assert not path.exists() and list((user / "Desktop").iterdir()) == []
    path.mkdir()                                                          # 이름만 같은 남의 앱
    (path / "mine.txt").write_text("x")
    with pytest.raises(ValueError):
        sc.create("desktop")
    sc.remove("desktop")
    assert (path / "mine.txt").exists()


@pytest.mark.skipif(WIN, reason="sh가 필요")
def test_macos_script_quotes_paths(tmp_path):
    home = tmp_path / "it's $HOME 폴더"
    home.mkdir()
    code = home / "a b.py"
    code.write_text("import os, sys; open('out', 'w').write(os.getcwd() + '|' + sys.argv[1])", "utf-8")
    bundle = tmp_path / "LMS Agent.app"
    shortcut.AppBundles().write(bundle, Link(sys.executable, (str(code), 'x "y" $z'), str(home)))
    subprocess.run([str(bundle / "Contents" / "MacOS" / "LMS Agent")], check=True, timeout=60)
    cwd, arg = (home / "out").read_text("utf-8").split("|")
    assert os.path.samefile(cwd, home) and arg == 'x "y" $z'


def test_linux_desktop_entry(tmp_path):
    home, user = tmp_path / "100% 데이터", tmp_path / "user"
    (user / "Desktop").mkdir(parents=True)
    sc = Shortcuts(home, platform="linux", user_home=user, exe=tmp_path / "bin" / "python3", frozen=False)
    path = sc.create("desktop")
    assert path == user / "Desktop" / "lms-agent.desktop"
    assert sc.create("menu") == user / ".local" / "share" / "applications" / "lms-agent.desktop"
    keys = dict(line.split("=", 1) for line in path.read_text("utf-8").splitlines() if "=" in line)
    assert (keys["Type"], keys["Name"], keys["Terminal"]) == ("Application", "LMS Agent", "false")
    launcher = str(home / "launch.pyw").replace("%", "%%")
    assert keys["Exec"].endswith('"' + launcher.replace("\\", "\\\\\\\\") + '"')     # 인용 규칙 다음에 문자열 값 규칙
    assert keys["Path"].replace("\\\\", "\\") == str(home)
    if not WIN:
        assert os.access(path, os.X_OK)
    assert sc.writer.read(path).args == (str(home / "launch.pyw"),)
    assert sc.status() == {"supported": True, "desktop": True, "menu": True} and sc.refresh() == []
    path.write_text("[Desktop Entry]\nName=남의 것\nExec=x\n", "utf-8")
    assert sc.status()["desktop"] is False
    with pytest.raises(ValueError):
        sc.create("desktop")


def test_linux_folders_follow_xdg(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    calls, desk = [], tmp_path / "바탕화면"
    answers = {"out": str(desk) + "\n"}
    monkeypatch.setattr(shortcut, "_run", lambda a: calls.append(a) or answers["out"])
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

    def make():
        return Shortcuts(tmp_path / "data", platform="linux", exe=tmp_path / "python3", frozen=False)
    sc = make()
    assert sc.path("desktop").parent == desk and sc.path("menu").parent == tmp_path / "xdg" / "applications"
    sc.status()
    assert calls == [["xdg-user-dir", "DESKTOP"]]                         # 상태를 물을 때마다 띄우지 않는다
    with pytest.raises(ValueError, match="바탕화면 폴더를 찾지 못했어요"):
        sc.create("desktop")
    answers["out"] = str(tmp_path)                                        # 바탕화면을 꺼 두면 홈 폴더를 알려 준다
    assert make().path("desktop").parent == tmp_path / "Desktop"

    def missing(a):
        raise FileNotFoundError(a[0])
    monkeypatch.setattr(shortcut, "_run", missing)
    assert make().path("desktop").parent == tmp_path / "Desktop"


def test_unsupported_system(tmp_path):
    sc = Shortcuts(tmp_path, platform="freebsd14")
    assert sc.status() == {"supported": False, "desktop": False, "menu": False} and sc.refresh() == []
    with pytest.raises(ValueError, match="운영체제"):
        sc.create("desktop")


# ---------------------------------------------------------------- 진짜 .lnk(Windows, 임시 폴더)

@pytest.mark.skipif(not WIN, reason="Windows 바로가기(COM)")
def test_real_lnk_round_trip_with_korean_paths(pc):
    files = shortcut.LnkFiles()
    path = pc.root / "한글 바로가기.lnk"
    link = Link(str(pc.file("프로그램/가나다.exe")), ("가 나.txt", "plain", 'q"uote'), str(pc.folders["desktop"]),
                str(pc.file("아이콘.ico")))
    results = []

    def work(mode):                                                       # COM이 이미 다른 방식으로 켜진 스레드에서도
        import ctypes
        ole = ctypes.WinDLL("ole32")
        if mode is not None:
            assert ole.CoInitializeEx(None, mode) == 0
        files.write(path, link)
        results.append(files.read(path))
        if mode is not None:
            assert ole.CoInitializeEx(None, mode) == 1                     # S_FALSE: 우리가 남의 COM을 끄지 않았다
            ole.CoUninitialize()
            ole.CoUninitialize()
    for mode in (None, 0, 2):
        t = threading.Thread(target=work, args=(mode,))
        t.start()
        t.join(30)
    assert results == [link] * 3
    (pc.root / "bad.lnk").write_text("바로가기가 아님", "utf-8")
    assert files.read(pc.root / "bad.lnk") is None and files.read(pc.root / "없음.lnk") is None
    with pytest.raises(OSError, match="만들지 못했어요"):
        files.write(pc.root / "없는 폴더" / "x.lnk", link)


@pytest.mark.skipif(not WIN, reason="Windows 바로가기(COM)")
def test_real_lnk_create_refresh_remove(pc):
    sc = pc.python(writer=shortcut.LnkFiles())
    path = sc.create("desktop")
    link = sc.writer.read(path)
    assert (link.target, link.args, link.workdir) == (str(sc.exe), (str(pc.home / "launch.pyw"),), str(pc.home))
    assert sc.status()["desktop"] and sc.refresh() == []
    moved = pc.python(writer=shortcut.LnkFiles(), exe=pc.file("새 파이썬/python.exe"))
    assert moved.refresh() == ["desktop"] and sc.writer.read(path).target == str(moved.exe)
    assert pc.python(writer=shortcut.LnkFiles(), home=pc.root / "다른 데이터").status()["desktop"] is False
    sc.remove("desktop")
    assert not path.exists()


@pytest.mark.skipif(not WIN, reason="Windows 폴더")
def test_known_folders_are_found():
    assert all(shortcut.known_folder(n).is_dir() for n in ("desktop", "menu", "local"))
    assert shortcut.known_folder("nope") is None


# ---------------------------------------------------------------- API·상태·말로 시키기

def no_task(args):
    return subprocess.CompletedProcess(args, 1, "", "")


def make_app(pc, **options) -> App:
    pc.home.mkdir(parents=True, exist_ok=True)
    return App(Store(pc.home / "state.json"), pc.home, cfg={}, scheduler=schedule.Scheduler(pc.home, runner=no_task),
               autostart=autostart.Autostart(pc.home, runner=no_task, platform="win32"), **options)


@pytest.fixture()
def app(pc):
    return make_app(pc, shortcuts=pc.python())


def post(app, path, body):
    return actions._call(app, path, body)


def test_state_and_shortcut_api(app, pc):
    assert app.state()["app"] == {"shortcuts": {"supported": True, "desktop": False, "menu": False}, "open_in": "app", "installed": False,
                                  "tray": False, "menu_name": shortcut.LABELS["menu"]}
    assert post(app, "/api/app/shortcut", {"place": "desktop", "enabled": True})["app"]["shortcuts"]["desktop"] is True
    st = post(app, "/api/app/shortcut", {"place": "desktop", "enabled": False})
    assert st["app"]["shortcuts"] == {"supported": True, "desktop": False, "menu": False}
    for body in ({}, {"place": "taskbar", "enabled": True}, {"place": "menu"}, {"place": "menu", "enabled": 1}, {"place": ["menu"], "enabled": True}):
        with pytest.raises(ApiError) as e:
            post(app, "/api/app/shortcut", body)
        assert e.value.status == 400
    app.shortcuts.path("desktop").write_text("남의 것", "utf-8")
    with pytest.raises(ApiError, match="이름이 같은 다른 바로가기") as e:
        post(app, "/api/app/shortcut", {"place": "desktop", "enabled": True})
    assert e.value.status == 400


def test_state_tells_the_tray_and_the_menu_name(app, pc):
    assert shortcut.MENU_NAMES == {"win32": "시작 메뉴", "darwin": "응용 프로그램 폴더", "linux": "앱 목록"}
    assert app.state()["app"]["menu_name"] == shortcut.MENU_NAMES["linux" if sys.platform.startswith("linux") else sys.platform]

    class Tray:
        visible = False
    app.tray = Tray()
    assert app.state()["app"]["tray"] is False                            # 아이콘을 아직 못 띄웠다
    app.tray.visible = True
    assert app.state()["app"]["tray"] is True
    app.tray = object()                                                   # visible이 없는 가짜
    assert app.state()["app"]["tray"] is False
    demo = make_app(pc, demo=True).state()["app"]
    assert set(demo) == set(app.state()["app"]) and demo["tray"] is False


@pytest.mark.parametrize("error, text", [(PermissionError(13, "Access is denied"), "바꾸지 못했어요"), (OSError("만들지 못했어요(오류 0x1)"), "오류 0x1")])
def test_file_errors_become_korean_400(app, monkeypatch, error, text):
    def fail(path, link):
        raise error
    monkeypatch.setattr(app.shortcuts.writer, "write", fail)
    with pytest.raises(ApiError, match=text) as e:
        post(app, "/api/app/shortcut", {"place": "desktop", "enabled": True})
    assert e.value.status == 400


def test_open_in_is_saved_with_other_processes_changes(app, pc):
    other = Store(pc.home / "state.json")                                 # 백그라운드 동기화가 그 사이 저장했다
    other.data["settings"]["background_hours"] = 6
    other.save()
    assert post(app, "/api/app/open-in", {"mode": "browser"})["app"]["open_in"] == "browser"
    saved = json.loads((pc.home / "state.json").read_text("utf-8"))["settings"]
    assert (saved["open_in"], saved["background_hours"]) == ("browser", 6)
    for mode in (None, "window", ["app"]):
        with pytest.raises(ApiError, match="mode"):
            post(app, "/api/app/open-in", {"mode": mode})
    app.store.data["settings"]["open_in"] = "이상한 값"
    assert app.state()["app"]["open_in"] == "app"


def test_demo_never_makes_shortcuts(pc):
    app = make_app(pc, demo=True, shortcuts=pc.python())
    assert app.state()["app"]["shortcuts"] == {"supported": False, "desktop": False, "menu": False}
    with pytest.raises(ApiError, match="데모"):
        post(app, "/api/app/shortcut", {"place": "desktop", "enabled": True})
    assert capabilities.plan(app, "app.shortcut", {"place": "desktop", "enabled": True})["ok"] is False
    assert list(pc.folders["desktop"].iterdir()) == []


def test_start_refreshes_and_syncs_but_creates_nothing(pc, monkeypatch):
    """앱을 켜면 이미 있는 것만 맞춘다(따로 도는 스레드). 오류가 나도 앱은 켜진다."""
    ran = []
    monkeypatch.setattr(shortcut, "Shortcuts", lambda home: sc)
    sc = pc.python()
    real = sc.refresh
    monkeypatch.setattr(sc, "refresh", lambda: ran.append(real()))

    def locked():
        ran.append("sync")
        raise PermissionError(13, "사용 중")
    monkeypatch.setattr(sc, "sync_installed", locked)

    def start():
        app = make_app(pc)
        for t in threading.enumerate():
            if t.name == "shortcut-refresh":
                t.join(30)
        return app
    assert start().state()["app"]["shortcuts"]["supported"] is True
    assert ran == ["sync", []] and not sc.path("desktop").exists() and not sc.launcher().exists()
    sc.create("desktop")
    sc.writer.write(sc.path("desktop"), Link("/옛 파이썬", (str(sc.launcher()),), str(pc.home)))
    start()
    assert ran[-1] == ["desktop"] and sc.writer.read(sc.path("desktop")).target == str(sc.exe)


def test_capability_shortcut_preview_run_undo(app):
    p = capabilities.plan(app, "app.shortcut", {"place": "바탕화면", "enabled": True})
    assert p["ok"] and (p["tier"], p["undoable"], p["params"]) == ("direct", True, {"place": "desktop", "enabled": True})
    assert p["changes"] == [{"label": "바탕화면 바로가기", "before": "없음", "after": "있음"}] and not app.state()["app"]["shortcuts"]["desktop"]
    r = capabilities.run(app, p)
    assert "바탕화면에 바로가기를 만들었어요" in r["message"] and app.state()["app"]["shortcuts"]["desktop"]
    assert "이미 그 상태" in capabilities.plan(app, "app.shortcut", {"place": "desktop", "enabled": True})["error"]
    capabilities.undo(app, r["undo"])
    assert not app.state()["app"]["shortcuts"]["desktop"]
    r = capabilities.run(app, capabilities.plan(app, "app.shortcut", {"place": shortcut.LABELS["menu"], "enabled": True}))
    post(app, "/api/app/shortcut", {"place": "menu", "enabled": False})   # 그 뒤 화면에서 직접 지움
    with pytest.raises(ApiError) as e:
        capabilities.undo(app, r["undo"])
    assert e.value.status == 409


def test_capability_open_in(app):
    p = capabilities.plan(app, "app.open_in", {"mode": "브라우저 탭"})
    assert p["ok"] and p["changes"] == [{"label": "앱을 여는 방식", "before": "앱 창", "after": "브라우저 탭"}]
    r = capabilities.run(app, p)
    assert app.state()["app"]["open_in"] == "browser" and "브라우저 탭" in r["message"]
    capabilities.undo(app, r["undo"])
    assert app.state()["app"]["open_in"] == "app" and "open_in" not in app.store.data["settings"]


@pytest.mark.parametrize("message, want", [
    ("바탕화면에 바로가기 만들어줘", [("desktop", True)]), ("바탕화면 아이콘 만들어줘", [("desktop", True)]),
    ("시작 메뉴에 추가해줘", [("menu", True)]), ("앱 목록에 추가해줘", [("menu", True)]),
    ("응용 프로그램 폴더에 바로가기 만들어줘", [("menu", True)]), ("바로가기 만들어줘", [("desktop", True)]), ("바탕 화면 바로 가기 만들기", [("desktop", True)]),
    ("바탕화면이랑 시작 메뉴에 바로가기 만들어줘", [("desktop", True), ("menu", True)]),
    ("바로가기 지워줘", [("desktop", False), ("menu", False)]), ("시작 메뉴 바로가기 지워줘", [("menu", False)]),
])
def test_words_for_shortcuts_without_ai(app, message, want):
    r = actions.handle(app.store, message)
    assert [(p["action"], p["params"]["place"], p["params"]["enabled"]) for p in r["proposals"]] == [("shortcut", *w) for w in want]
    assert all(p["rejected_reason"] is None and p["undoable"] and p["title"] in r["answer"] for p in r["proposals"])


@pytest.mark.parametrize("message", ["바로가기 만들지 마", "바로가기 어떻게 만들어?", "바탕화면에 파일 저장해줘", "Canvas 바로가기 만들어줘",
                                     "바탕화면 바로가기 있어?", "바로가기 만드는 방법 알려줘", "시작 프로그램에 추가해줘"])
def test_words_that_are_not_shortcut_commands(app, message):
    r = actions.handle(app.store, message)
    assert r is None or all(p["action"] != "shortcut" for p in r["proposals"])


def test_action_run_undo_and_pane(app):
    def run(place, enabled):
        p = actions.check(app.store, {"action": "shortcut", "params": {"place": place, "enabled": enabled}})
        r = actions.run(app, p)
        return {**p, "applied": True, "_undo": r["undo"]}, r["message"]
    p, msg = run("desktop", True)
    assert msg == "바탕화면에 바로가기를 만들었어요" and app.state()["app"]["shortcuts"]["desktop"]
    again, msg = run("desktop", True)
    assert "이미 있어요" in msg and "되돌릴 것이 없어요" in actions.undo(app, again)["message"]
    actions.undo(app, p)
    assert not app.state()["app"]["shortcuts"]["desktop"]
    with pytest.raises(ApiError) as e:                                    # 이미 없는 것을 또 되돌리지 않는다
        actions.undo(app, p)
    assert e.value.status == 409
    assert "이미 없어요" in run("menu", False)[1]
    assert actions.check(app.store, {"action": "shortcut", "params": {"place": "taskbar", "enabled": True}})["rejected_reason"]
    (q,) = actions.handle(app.store, "바로가기 설정 열어줘")["proposals"]
    assert (q["action"], q["params"]) == ("open_view", {"view": "settings", "pane": "autostart"})
