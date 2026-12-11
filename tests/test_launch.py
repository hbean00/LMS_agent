"""실행 앱(계약 31-1·31-2): 켜져 있으면 창만, 터미널에서는 백그라운드로, 더블클릭이면 이 프로세스가 앱 · 옛 버전 바꿔 켜기 · 끄기 · 앱 창."""
import io
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from lms_agent import __version__, appwindow, cli, launch
from lms_agent import server as server_mod
from lms_agent.server import App, serve_in_thread, start_server
from lms_agent.store import Store

REAL_SPAWN = launch.spawn_background          # conftest가 막기 전의 진짜(가짜 popen으로 시험한다)
URL = "http://127.0.0.1:8765/"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("LMS_AGENT_HOME", str(h))
    return h


@pytest.fixture()
def running(home):
    """이 데이터 폴더로 켜진 앱(끄기는 서버만 닫는다)."""
    app = App(Store(home / "state.json"), home, cfg={}, demo=True, gcal_read_every=0)
    httpd = start_server(app, 0)
    serve_in_thread(httpd)

    def stop():
        httpd.shutdown()
        httpd.server_close()
    app.quit = stop
    yield app
    stop()


@pytest.fixture()
def opened(monkeypatch):
    out = []
    monkeypatch.setattr(appwindow, "open_ui", lambda url, mode="app", **k: out.append((url, mode)) or mode)
    return out


# ---------------------------------------------------------------- 켜기

def test_open_only_shows_the_window_when_already_running(home, running, opened, capsys):
    cli.main(["--port", str(running.port)])                       # 인자 없이(포트만) = open
    assert opened == [(f"http://127.0.0.1:{running.port}/", "app")] and "이미 켜져" in capsys.readouterr().out


def test_open_finds_the_app_on_another_port(home, running, opened):
    """8765를 다른 프로그램이 쓰고 있어 옮겨 간 앱도 찾는다(running.json)."""
    launch.mark_running(home, running.port, __version__)
    cli.main(["open", "--port", "1"])
    assert opened == [(f"http://127.0.0.1:{running.port}/", "app")]


def test_open_uses_the_saved_window_mode(home, running, opened):
    running.store.data["settings"]["open_in"] = "browser"
    running.store.save()
    cli.main(["open", "--port", str(running.port)])
    assert opened[0][1] == "browser"


def test_open_from_a_terminal_starts_the_app_in_the_background(home, opened, monkeypatch, capsys):
    spawned = []
    monkeypatch.setattr(launch, "console_window", lambda: True)
    monkeypatch.setattr(launch, "spawn_background", lambda port, h: spawned.append((port, h)))
    monkeypatch.setattr(launch, "find_running", lambda h, port: {"port": port, "version": __version__} if spawned else None)
    monkeypatch.setattr(cli, "cmd_serve", lambda a: pytest.fail("터미널에 붙은 채로 켰습니다"))
    cli.main(["--port", "8765"])
    assert spawned == [(8765, home)] and opened == [(URL, "app")]
    assert "터미널은 닫아도" in capsys.readouterr().out


def test_open_tells_where_the_log_is_when_it_does_not_start(home, opened, monkeypatch, capsys):
    monkeypatch.setattr(launch, "console_window", lambda: True)
    monkeypatch.setattr(launch, "spawn_background", lambda port, h: None)
    monkeypatch.setattr(launch, "wait_running", lambda h, port: None)
    with pytest.raises(SystemExit):
        cli.main(["open"])
    assert launch.LOG_NAME in capsys.readouterr().out and not opened


def test_open_without_a_terminal_becomes_the_app(home, monkeypatch):
    """더블클릭·바로가기·로그인 때: 또 하나를 띄우지 않고 이 프로세스가 앱이 된다."""
    served = []
    monkeypatch.setattr(launch, "console_window", lambda: False)
    monkeypatch.setattr(launch, "find_running", lambda h, port: None)
    monkeypatch.setattr(cli, "cmd_serve", lambda a: served.append((a.port, a.no_browser)))
    cli.main([])
    assert served == [(8765, False)]


def test_newer_app_replaces_the_older_running_one(home, opened, monkeypatch, capsys):
    quits = []
    monkeypatch.setattr(launch, "console_window", lambda: False)
    monkeypatch.setattr(launch, "find_running", lambda h, port: {"port": 8765, "version": "0.1.0"})
    monkeypatch.setattr(launch, "quit_running", lambda h, port: quits.append(port) or True)
    served = []
    monkeypatch.setattr(cli, "cmd_serve", lambda a: served.append(1))
    cli.main(["open"])
    assert quits == [8765] and served == [1] and not opened
    monkeypatch.setattr(launch, "find_running", lambda h, port: {"port": 8765, "version": "99.0.0"})   # 더 새 것이 켜져 있으면 그대로
    cli.main(["open"])
    assert quits == [8765] and served == [1] and opened == [(URL, "app")]


def test_start_failure_is_shown_when_there_is_no_console(home, monkeypatch, capsys):
    said = []
    monkeypatch.setattr(launch, "console_window", lambda: False)
    monkeypatch.setattr(launch, "find_running", lambda h, port: None)
    monkeypatch.setattr(launch, "alert", lambda title, body: said.append((title, body)))
    monkeypatch.setattr(cli, "cmd_serve", lambda a: (_ for _ in ()).throw(OSError("빈 포트를 찾지 못했습니다")))
    with pytest.raises(SystemExit):
        cli.main([])
    assert "켜지 못했어요" in said[0][0] and "빈 포트" in said[0][1] and launch.LOG_NAME in said[0][1]


# ---------------------------------------------------------------- 끄기

def test_quit_command_stops_the_running_app(home, running, capsys):
    cli.main(["quit", "--port", str(running.port)])
    assert "껐어요" in capsys.readouterr().out and server_mod.ping(home, running.port) is None
    cli.main(["quit", "--port", str(running.port)])
    assert "없어요" in capsys.readouterr().out


def test_running_mark_is_removed_only_by_its_owner(home):
    launch.mark_running(home, 8765, "1.0")
    (home / launch.RUNNING).write_text(json.dumps({"port": 1, "pid": os.getpid() + 1, "version": "1"}), "utf-8")
    launch.unmark_running(home)
    assert (home / launch.RUNNING).exists()
    launch.mark_running(home, 8765, "1.0")
    launch.unmark_running(home)
    assert not (home / launch.RUNNING).exists()


def test_stopping_removes_the_tray_icon_first(home, running):
    from lms_agent.features.update import _stop_serving
    order = []

    class FakeTray:
        def stop(self):
            order.append(("tray", running.stopping))
    running.tray = FakeTray()
    launch.mark_running(home, running.port, __version__)
    _stop_serving(running)
    assert order == [("tray", True)] and not (home / launch.RUNNING).exists()


# ---------------------------------------------------------------- 백그라운드로 띄우는 명령·출력

def test_background_process_is_detached_and_logs_to_a_file(home, monkeypatch):
    calls = []
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", "x")
    REAL_SPAWN(8765, home, popen=lambda argv, **k: calls.append((argv, k)))
    (argv, k), = calls
    assert argv[-4:] == ["serve", "--port", "8765", "--no-browser"]
    assert k["stdin"] is subprocess.DEVNULL and Path(k["stdout"].name) == home / launch.LOG_NAME
    assert "_PYI_ARCHIVE_FILE" not in k["env"]                    # 신규 exe가 처음부터 풀게
    assert str(Path(cli.__file__).resolve().parents[1]) in k["env"]["PYTHONPATH"]
    if os.name == "nt":
        assert k["creationflags"] & 0x8 and not k["creationflags"] & 0x10   # 콘솔 없음(새 콘솔 창도 아님)
    else:
        assert k["start_new_session"] is True


def test_output_goes_to_the_log_without_a_console(home, monkeypatch):
    (home / launch.LOG_NAME).write_bytes(b"x" * (launch.LOG_MAX + 1))
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    launch.log_output(home)
    print("한글 기록")
    sys.stdout.close()
    assert (home / launch.LOG_NAME).read_text("utf-8") == "한글 기록\n"          # 커진 옛 기록은 갈아 둔다
    assert (home / "app.old.log").stat().st_size > launch.LOG_MAX


def test_commands_print_to_the_terminal_they_were_called_from(home, monkeypatch):
    """콘솔 없는 exe: 명령은 부른 터미널에 붙어 출력하고, 앱(open·serve)은 붙지 않는다(터미널을 닫으면 같이 꺼지므로)."""
    attached, out = [], io.StringIO()

    def attach():
        attached.append(1)
        sys.stdout = sys.stderr = out
        return True
    monkeypatch.setattr(launch, "attach_terminal", attach)
    monkeypatch.setattr(cli, "cmd_open", lambda a: None)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    cli.main(["list"])
    assert attached == [1] and "항목이 없습니다" in out.getvalue()
    monkeypatch.setattr(sys, "stdout", None)
    cli.main([])
    assert attached == [1] and sys.stdout.name == str(home / launch.LOG_NAME)
    sys.stdout.close()


def test_ancestors_stop_at_the_top_and_on_loops():
    assert launch.ancestors(5, {5: 4, 4: 3, 3: 0}) == [4, 3]
    assert launch.ancestors(5, {5: 4, 4: 5}) == [4, 5]              # 번호가 돌려 쓰여 생긴 고리
    assert launch.ancestors(5, {}) == [] and len(launch.ancestors(1, {n: n + 1 for n in range(1, 99)})) == 8


@pytest.mark.skipif(sys.platform != "win32", reason="Windows의 실제 프로세스 목록")
def test_parents_include_this_process():
    assert launch._parents()[os.getpid()] == os.getppid()


# ---------------------------------------------------------------- 앱 창

def reg_of(values):
    return lambda root, path, name=None: values.get((path.rsplit("\\", 1)[-1] if name is None else path.rsplit("\\", 1)[-1]))


def test_windows_browser_prefers_the_default_one():
    chrome, edge = r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    values = {"UserChoice": "ChromeHTML", "command": f'"{chrome}" --single-argument %1', "msedge.exe": edge}
    name = lambda p: None if p is None else str(p).replace("/", "\\")          # noqa: E731
    assert name(appwindow._windows_browser(reg_of(values), lambda p: True)) == chrome
    values["command"] = r'"C:\Program Files\Mozilla Firefox\firefox.exe" -osint -url "%1"'           # 앱 창을 못 여는 브라우저 → Edge
    assert name(appwindow._windows_browser(reg_of(values), lambda p: True)) == edge
    assert appwindow._windows_browser(reg_of(values), lambda p: False) is None                        # 지워진 브라우저


def test_open_ui_falls_back_to_a_tab(monkeypatch):
    monkeypatch.setattr(appwindow, "app_command", lambda url: ["edge", "--app=" + url])
    ran, tabs = [], []
    assert appwindow.open_ui(URL, "app", run=ran.append, opener=tabs.append) == "app" and ran == [["edge", "--app=" + URL]]
    assert appwindow.open_ui(URL, "browser", run=ran.append, opener=tabs.append) == "browser" and tabs == [URL]

    def broken(cmd):
        raise FileNotFoundError(cmd[0])
    assert appwindow.open_ui(URL, "app", run=broken, opener=tabs.append) == "browser"
    monkeypatch.setattr(appwindow, "app_command", lambda url: None)
    assert appwindow.open_ui(URL, "app", run=broken, opener=tabs.append) == "browser" and len(tabs) == 3


def test_app_command_per_platform(tmp_path, monkeypatch):
    monkeypatch.setattr(appwindow.shutil, "which", lambda c: "/usr/bin/chromium" if c == "chromium" else None)
    assert appwindow.app_command(URL, "linux")[:2] == ["/usr/bin/chromium", "--app=" + URL]
    monkeypatch.setattr(appwindow.shutil, "which", lambda c: None)
    assert appwindow.app_command(URL, "linux") is None
    monkeypatch.setattr(appwindow.Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / "Applications" / "Vivaldi.app").mkdir(parents=True)
    cmd = appwindow.app_command(URL, "darwin")
    assert cmd[:2] == ["open", "-na"] and cmd[3] == "--args" and cmd[4] == "--app=" + URL


def test_mode_of_is_safe():
    assert appwindow.mode_of({"open_in": "browser"}) == "browser"
    for bad in (None, {}, {"open_in": "x"}, {"open_in": 3}, []):
        assert appwindow.mode_of(bad) == "app"


# ---------------------------------------------------------------- 아이콘

def test_icons_are_bundled_and_served(home, running):
    data = Path(cli.__file__).parent / "data"
    ico = (data / "app.ico").read_bytes()
    assert ico[:4] == b"\0\0\1\0" and ico[4] >= 6 and (data / "app.icns").read_bytes()[:4] == b"icns"
    with urllib.request.urlopen(f"http://127.0.0.1:{running.port}/icon.png", timeout=10) as r:
        assert r.headers["Content-Type"] == "image/png" and r.read() == (data / "app.png").read_bytes()
    assert "data/app.ico" in (Path(__file__).parent.parent / "pyproject.toml").read_text("utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows의 실제 프로세스")
def test_real_background_app_starts_and_quits(home):
    """진짜로 콘솔 없이 띄우고(창은 열지 않음) ping으로 찾은 뒤 quit로 끈다."""
    with __import__("socket").socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (home / "state.json").write_text(json.dumps({"settings": {"tray_hint": True, "update_check": False}}), "utf-8")
    REAL_SPAWN(port, home)
    run = launch.wait_running(home, port, 40)
    try:
        assert run == {"port": port, "version": __version__}, (home / launch.LOG_NAME).read_text("utf-8", "replace")
    finally:
        done = launch.quit_running(home, port)
    assert done
    for _ in range(50):
        if not (home / launch.RUNNING).exists():
            break
        time.sleep(0.1)
    assert not (home / launch.RUNNING).exists()
