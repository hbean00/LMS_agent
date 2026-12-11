"""로그인할 때 저절로 켜진 앱·백그라운드 동기화에서도 구글 캘린더에 반영된다(계약 30장, 사용자 제보 2026-12-11).

실제로 있었던 일: 작업 스케줄러가 켜면 현재 폴더가 System32라 프로젝트 폴더의 .env(구글 클라이언트)를 못 찾고,
Canvas 동기화는 되는데 구글 반영만 18일 동안 아무 말 없이 건너뛰었다. 백그라운드 동기화는 작업만 등록돼 있고
실행 스크립트가 없어 돌지 않았는데 화면에는 '켜짐'으로 보였다."""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from lms_agent import autostart, cli, config, core, gsync, notify, schedule
from lms_agent.canvas import Canvas, CanvasError
from lms_agent.config import load_config, save_config
from lms_agent.gcal import SCOPE, GoogleError
from lms_agent.gsync import GoogleLink
from lms_agent.mock_canvas import DEMO_TOKEN, start_mock_canvas
from lms_agent.mock_google import DEMO_CLIENT_ID, DEMO_CLIENT_SECRET, start_mock_google, urls
from lms_agent.server import App
from lms_agent.store import Store

CLIENT = (DEMO_CLIENT_ID, DEMO_CLIENT_SECRET)


def until(fn, what="조건", timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError(f"{what}이(가) 되지 않았습니다")


@pytest.fixture()
def no_client(tmp_path, monkeypatch):
    """로그인 때와 같은 조건: 환경 변수 없음, 현재 폴더(System32 흉내)·데이터 폴더·앱 폴더에 .env 없음."""
    for k in ("LMS_AGENT_GOOGLE_CLIENT_ID", "LMS_AGENT_GOOGLE_CLIENT_SECRET", "LMS_AGENT_CANVAS_URL", "LMS_AGENT_TOKEN"):
        monkeypatch.setenv(k, "x")      # load_dotenv가 나중에 넣은 값도 시험이 끝나면 되돌아가게
        monkeypatch.delenv(k)
    system32 = tmp_path / "System32"
    system32.mkdir()
    monkeypatch.chdir(system32)
    monkeypatch.setattr(config, "app_dir", lambda: None)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("LMS_AGENT_HOME", str(home))
    return home


@pytest.fixture()
def google():
    srv, base = start_mock_google()
    yield srv, urls(base)
    srv.shutdown()


def connect(link):
    """가짜 구글 동의까지."""
    import urllib.parse
    import urllib.request

    class Stop(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    url = link.start("http://127.0.0.1:1/")
    try:
        urllib.request.build_opener(Stop).open(url, timeout=5)
    except urllib.error.HTTPError as e:
        loc = e.headers["Location"]
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)
    link.finish({k: v[0] for k, v in q.items()})


def synced(path):
    """한 번 동기화한 적이 있는 빈 학기(한 번도 안 했으면 반영하지 않는다)."""
    s = Store(path)
    s.data["cache"] = {"fetched_at": "2026-12-01T09:00:00+09:00", "courses": [], "assignments": [], "announcements": [],
                       "conversations": [], "boards": [], "errors": []}
    s.save()
    return s


# ---------------------------------------------------------------- 클라이언트 찾기

def test_client_is_found_from_app_folder_when_started_elsewhere(no_client, tmp_path, monkeypatch):
    assert config.google_client() == (None, None)
    root = tmp_path / "app"
    root.mkdir()
    (root / ".env").write_text("LMS_AGENT_GOOGLE_CLIENT_ID=id-1\nLMS_AGENT_GOOGLE_CLIENT_SECRET=s-1\n", "utf-8")
    monkeypatch.setattr(config, "app_dir", lambda: root)
    assert config.google_client() == ("id-1", "s-1")


def test_app_dir_is_exe_folder_or_source_root(tmp_path, monkeypatch):
    assert config.app_dir() == Path(__file__).resolve().parent.parent       # 소스 폴더에서 돌릴 때 = 저장소 맨 위
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "lms-agent.exe"))
    assert config.app_dir() == tmp_path.resolve()


def test_client_saved_on_connect_works_without_env(no_client, google):
    """한 번 연결했으면 .env를 못 찾는 곳에서 켜도 반영된다. 비밀값은 토큰과 같이 암호화해 둔다(Windows)."""
    home = no_client
    _, u = google
    first = GoogleLink({}, home, CLIENT, urls=u)
    connect(first)
    raw = (home / config.CONFIG_FILE).read_text("utf-8")
    if sys.platform == "win32":
        assert DEMO_CLIENT_SECRET not in raw and "client_enc" in raw
    cfg = load_config(home)
    later = GoogleLink(cfg, home, config.google_client((cfg.get("google") or {}).get("client")), urls=u)
    assert later.available and later.connected
    store = synced(home / "state.json")
    assert later.push(store) is not None and store.data["gcal"]["at"]
    assert DEMO_CLIENT_SECRET not in json.dumps(later.status(store), ensure_ascii=False)   # 화면에는 안 나간다


def test_already_connected_user_gets_client_saved_on_next_start(no_client, google):
    """예전 버전에서 연결해 둔 사람: .env를 찾는 곳에서 한 번 켜면 그때 저장된다."""
    home = no_client
    _, u = google
    link = GoogleLink({}, home, CLIENT, urls=u)
    connect(link)
    cfg = load_config(home)
    cfg["google"].pop("client")
    save_config(cfg, home)
    App(Store(home / "state.json"), home, cfg=load_config(home), google=CLIENT, google_urls=u, gcal_read_every=0)
    assert load_config(home)["google"]["client"] == {"id": CLIENT[0], "secret": CLIENT[1]}


def test_tokens_are_used_with_the_client_that_issued_them(no_client, google):
    """.env의 클라이언트를 다른 것으로 바꿔도, 다시 연결하기 전까지는 토큰을 준 클라이언트로 갱신한다."""
    home = no_client
    _, u = google
    link = GoogleLink({}, home, CLIENT, urls=u)
    connect(link)
    cfg = load_config(home)
    cfg["google"]["tokens"]["expires_at"] = 0           # 갱신이 필요하다
    other = GoogleLink(cfg, home, ("other.apps.googleusercontent.com", "other"), urls=u)
    assert other.push(synced(home / "state.json")) is not None
    assert "other.apps" in other.start("http://127.0.0.1:1/")   # 다시 연결할 때는 지금 .env의 것


def test_state_says_stopped_when_client_is_missing(no_client):
    """연결돼 있는데 클라이언트를 못 찾으면 '자동으로 반영해요'라고 하지 않는다."""
    home = no_client
    link = GoogleLink({"google": {"tokens": {"refresh_token": "r", "access_token": "a", "expires_at": 0, "scope": SCOPE}}},
                      home, (None, None))
    st = link.status(Store(home / "state.json"))
    assert st["connected"] and not st["available"] and st["problem"] == "client_missing"
    ok = GoogleLink({}, home, CLIENT).status(Store(home / "state.json"))
    assert ok["problem"] is None


# ---------------------------------------------------------------- 설정 파일을 두 프로세스가 쓸 때

def test_google_save_never_brings_back_a_logged_out_token(no_client, google):
    """백그라운드 반영이 도는 사이 앱에서 로그아웃했다 → 토큰을 갱신해 저장해도 Canvas 토큰이 되살아나지 않는다."""
    home = no_client
    _, u = google
    save_config({"canvas_url": "https://lms.example.test", "token": "canvas-token-1"}, home)
    link = GoogleLink(load_config(home), home, CLIENT, urls=u)
    connect(link)
    cfg = load_config(home)
    assert cfg["token"] == "canvas-token-1" and cfg["google"]["tokens"]
    cfg.pop("token")                                   # 다른 프로세스(앱)에서 로그아웃
    save_config(cfg, home)
    link.cfg["google"]["tokens"]["expires_at"] = 0
    link.push(synced(home / "state.json"))              # 갱신한 토큰을 저장한다
    after = load_config(home)
    assert "token" not in after and after["google"]["tokens"]["access_token"]


def test_calendar_made_by_another_process_is_reused(no_client, google):
    """백그라운드가 만든 'LMS 마감' 캘린더를 앱도 쓴다(캘린더가 둘이 되지 않게)."""
    home = no_client
    srv, u = google
    app_link = GoogleLink({}, home, CLIENT, urls=u)
    connect(app_link)
    GoogleLink(load_config(home), home, CLIENT, urls=u).push(synced(home / "state.json"))   # 다른 프로세스
    app_link.push(Store(home / "state.json"))
    assert app_link.cfg["google"]["calendar_id"] == load_config(home)["google"]["calendar_id"]


def test_disconnect_during_push_stays_disconnected(no_client, google):
    home = no_client
    _, u = google
    link = GoogleLink({}, home, CLIENT, urls=u)
    connect(link)
    link.cfg["google"]["tokens"]["expires_at"] = 0
    cal = link.calendar()                               # 반영이 시작됐다
    link.disconnect()
    link._save()
    with pytest.raises(GoogleError):                    # 폐기된 토큰
        cal.ensure_calendar(None)
    assert not link.connected


def test_late_401_does_not_drop_a_fresh_connection(no_client, google):
    """옛 토큰으로 돌던 반영이 401로 끝나기 전에 사용자가 다시 연결했다 → 새 연결은 그대로."""
    home = no_client
    _, u = google
    link = GoogleLink({}, home, CLIENT, urls=u)
    connect(link)
    old = link.calendar()
    connect(link)
    link.drop_tokens(None, used=old)
    assert link.connected


# ---------------------------------------------------------------- 사용자 결정을 덮지 않기

def test_decision_made_during_push_survives(no_client, google, tmp_path, monkeypatch):
    """백그라운드가 구글에 올리는 동안 앱에서 승인한 것이 사라지지 않는다."""
    home = no_client
    _, u = google
    srv, base = start_mock_canvas()
    try:
        path = home / "state.json"
        app_store = Store(path)
        core.sync(Canvas(base, DEMO_TOKEN), app_store)
    finally:
        srv.shutdown()
    target = next(v for v in app_store.view() if v["status"] == "review")
    link = GoogleLink({}, home, CLIENT, urls=u)
    connect(link)
    bg = Store(path)
    real = gsync.desired_events

    def user_acts_meanwhile(store):
        out = real(store)
        app_store.update_user(target["id"], {"decision": "approved"})
        app_store.save()
        return out
    monkeypatch.setattr(gsync, "desired_events", user_acts_meanwhile)
    link.push(bg)
    final = Store(path)
    assert next(v for v in final.view() if v["id"] == target["id"])["decision"] == "approved"
    assert final.data["gcal"]["at"]


# ---------------------------------------------------------------- 실패하면 다시

def test_push_is_retried_after_network_failure(no_client, google, monkeypatch):
    """로그인 직후처럼 인터넷이 아직 없을 때 실패한 반영은 저절로 다시 한다."""
    home = no_client
    _, u = google
    link = GoogleLink({}, home, CLIENT, urls=u, retry=(0.05, 0.05))
    connect(link)
    store = synced(home / "state.json")
    calls = []
    real = link.push

    def flaky(s):
        calls.append(1)
        if len(calls) < 3:
            link.error = "구글에 연결하지 못했습니다"
            raise GoogleError(link.error)
        return real(s)
    monkeypatch.setattr(link, "push", flaky)
    link.push_soon(store)
    until(lambda: (store.data.get("gcal") or {}).get("at"), "다시 반영")
    assert len(calls) == 3 and link.error is None


def test_push_is_not_retried_when_connection_is_gone(no_client, google, monkeypatch):
    home = no_client
    _, u = google
    link = GoogleLink({}, home, CLIENT, urls=u, retry=(0.01,))
    connect(link)
    calls = []

    def gone(s):
        calls.append(1)
        raise GoogleError("구글이 권한을 거부했습니다 (403)", 403)
    monkeypatch.setattr(link, "push", gone)
    link.push_soon(Store(home / "state.json"))
    until(lambda: not link.pushing, "끝")
    time.sleep(0.2)
    assert len(calls) == 1


def make_app(home, **kw):
    return App(Store(home / "state.json"), home, cfg={"canvas_url": "https://lms.example.test", "token": "t-1"},
               demo=True, gcal_read_every=0, **kw)


def test_startup_sync_retries_until_network_is_up(no_client, monkeypatch):
    app = make_app(no_client)
    tries, failed = [], []

    def do_sync(full=False):
        tries.append(1)
        if len(tries) < 3:
            app.sync_error = "Canvas에 연결하지 못했습니다"
            raise CanvasError(app.sync_error)
        app.sync_error = None
    monkeypatch.setattr(app, "do_sync", do_sync)
    monkeypatch.setattr(app, "emit", lambda ev, **k: failed.append(ev))
    app.sync_in_background(retry=(0.02, 0.02, 0.02)).join(5)
    assert len(tries) == 3 and app.sync_error is None
    assert failed == ["sync_failed"]          # 구글 반영은 Canvas와 별개로 한 번 시도한다


@pytest.mark.parametrize("status", [401, 403])
def test_startup_sync_does_not_retry_bad_token(no_client, monkeypatch, status):
    app = make_app(no_client)
    tries = []

    def do_sync(full=False):
        tries.append(1)
        raise CanvasError("토큰이 올바르지 않습니다", status=status)
    monkeypatch.setattr(app, "do_sync", do_sync)
    app.sync_in_background(retry=(0.01, 0.01)).join(5)
    assert len(tries) == 1


def test_startup_retry_stops_after_logout(no_client, monkeypatch):
    app = make_app(no_client)
    tries = []

    def do_sync(full=False):
        tries.append(1)
        app.session_gen += 1                   # 기다리는 사이 로그아웃·다른 계정 로그인
        raise CanvasError("Canvas에 연결하지 못했습니다")
    monkeypatch.setattr(app, "do_sync", do_sync)
    gen = app.session_gen
    app.sync_in_background(retry=(0.01, 0.01)).join(5)
    assert len(tries) == 1 and app.session_gen == gen + 1


def test_canvas_failure_still_pushes_pending_changes(no_client, monkeypatch):
    app = make_app(no_client, google=CLIENT)
    pushed = threading.Event()
    monkeypatch.setattr(app.google, "push_soon", lambda store: pushed.set())
    app.emit("sync_failed")
    assert pushed.is_set()


# ---------------------------------------------------------------- 연결이 끊긴 것을 알린다

def test_lost_connection_is_remembered_after_restart(no_client, google):
    """구글이 연결을 끊으면(테스트 상태 앱은 7일) 앱을 다시 켜도 '끊겼다'고 알려 주고, 다시 연결하면 지워진다."""
    home = no_client
    srv, u = google
    link = GoogleLink({}, home, CLIENT, urls=u)
    connect(link)
    store = Store(home / "state.json")
    link.drop_tokens(store)
    again = GoogleLink(load_config(home), home, CLIENT, urls=u)
    st = again.status(store)
    assert not st["connected"] and st["problem"] == "lost" and st["lost_at"]
    connect(again)
    st = again.status(store)
    assert st["connected"] and st["problem"] is None and st["lost_at"] is None
    again.disconnect(store)                                 # 사용자가 직접 끊은 것은 '끊겼다'가 아니다
    assert again.status(store)["problem"] is None


def test_background_sync_tells_when_google_is_lost(no_client, google, monkeypatch, capsys):
    home = no_client
    _, u = google
    srv, base = start_mock_canvas()
    try:
        link = GoogleLink({}, home, CLIENT, urls=u)
        connect(link)
        save_config({**load_config(home), "canvas_url": base, "token": DEMO_TOKEN}, home)
        shown = []
        monkeypatch.setattr(notify, "toast", lambda t, b: shown.append(t) or True)

        def gone(self, store):
            self.drop_tokens(store)
            raise GoogleError("구글 연결이 끊겼습니다. 설정에서 다시 연결하세요", 401)
        monkeypatch.setattr(GoogleLink, "push", gone)
        with pytest.raises(SystemExit):
            cli.main(["sync", "--push", "--background"])
        assert any("구글 캘린더 연결이 끊겼" in t for t in shown)
        shown.clear()
        monkeypatch.undo()
    finally:
        srv.shutdown()


def test_cli_says_why_google_was_skipped(no_client, capsys):
    """background.log를 보면 왜 건너뛰었는지 알 수 있다(연결은 돼 있는데 클라이언트를 못 찾음)."""
    home = no_client
    srv, base = start_mock_canvas()
    try:
        save_config({"canvas_url": base, "token": DEMO_TOKEN,
                     "google": {"tokens": {"refresh_token": "r", "access_token": "a", "expires_at": 0, "scope": SCOPE}}}, home)
        cli.main(["sync", "--push", "--background"])
    finally:
        srv.shutdown()
    assert "클라이언트" in capsys.readouterr().out


# ---------------------------------------------------------------- 작업은 있는데 실행 스크립트가 없을 때

class Tasks:
    """schtasks 흉내: 이름 → 등록된 XML."""
    def __init__(self):
        self.xml = {}

    def __call__(self, args):
        name = args[args.index("/TN") + 1]
        if args[1] == "/Create":
            self.xml[name] = open(args[args.index("/XML") + 1], encoding="utf-16").read()
        elif args[1] == "/Delete":
            self.xml.pop(name, None)
        elif name not in self.xml:
            return subprocess.CompletedProcess(args, 1, "", "not found")
        return subprocess.CompletedProcess(args, 0, self.xml.get(name, ""), "")


def test_missing_background_script_is_made_again(tmp_path, monkeypatch):
    monkeypatch.setattr(schedule, "supported", lambda: True)
    run = Tasks()
    s = schedule.Scheduler(tmp_path, runner=run)
    assert s.repair() is False and not s.launcher().exists()       # 켠 적이 없으면 만들지 않는다
    s.enable(3)
    s.launcher().unlink()
    assert s.repair() is True and s.launcher().exists()
    other = schedule.Scheduler(tmp_path / "other", runner=run)     # 다른 데이터 폴더의 작업은 건드리지 않는다
    assert other.repair() is False and not other.launcher().exists()


def test_missing_autostart_script_is_made_again(tmp_path):
    run = Tasks()
    a = autostart.Autostart(tmp_path, runner=run, platform="win32", user_home=tmp_path)
    assert a.repair(True) is False and not a.launcher().exists()
    a.enable(True)
    a.launcher().unlink()
    assert a.repair(False) is True and "--no-browser" in a.launcher().read_text("utf-16")
    other = autostart.Autostart(tmp_path / "other", runner=run, platform="win32", user_home=tmp_path)
    assert other.repair(True) is False


def test_state_warns_when_background_script_is_missing(no_client, monkeypatch):
    monkeypatch.setattr(schedule, "supported", lambda: True)
    s = schedule.Scheduler(no_client, runner=Tasks())
    app = make_app(no_client, scheduler=s)
    s.enable(3)
    assert app.state()["background"]["error"] is None
    s.launcher().unlink()
    bg = app.state()["background"]
    assert bg["enabled"] and "실행 스크립트" in bg["error"]


def test_push_button_does_not_pretend_when_client_is_missing(no_client):
    from lms_agent.api import ApiError
    from lms_agent.features.google import push
    app = make_app(no_client, google=(None, None))
    app.cfg["google"] = {"tokens": {"refresh_token": "r", "access_token": "a", "expires_at": 0, "scope": SCOPE}}
    with pytest.raises(ApiError, match="클라이언트"):
        push(app, {})


# ================================================================ /code-review(2026-12-11)에서 찾은 것 — 계약 30-5·30-6

@pytest.fixture()
def demo_store(no_client):
    """가짜 Canvas를 한 번 동기화한 저장소."""
    srv, base = start_mock_canvas()
    try:
        s = Store(no_client / "state.json")
        core.sync(Canvas(base, DEMO_TOKEN), s)
    finally:
        srv.shutdown()
    return s


def managed(link):
    return link.calendar()._list_managed(f"/calendars/{link.cfg['google']['calendar_id']}/events")


def test_empty_state_never_wipes_the_calendar(no_client, google, demo_store):
    """기록이 지워진 PC에서 Canvas가 안 될 때 켜도(sync_failed → 반영) 구글 일정을 지우지 않는다."""
    link = GoogleLink({}, no_client, CLIENT, urls=google[1])
    connect(link)
    assert link.push(demo_store)["created"] > 5
    n = len(managed(link))
    assert link.push(Store(no_client / "wiped.json")) is None
    assert len(managed(link)) == n


def test_simultaneous_pushes_make_one_calendar(no_client, google, demo_store):
    """앱과 백그라운드 동기화가 동시에, 또는 앱 안에서 자동 반영과 [지금 반영]이 겹쳐도 캘린더·일정은 하나씩."""
    srv, u = google
    a = GoogleLink({}, no_client, CLIENT, urls=u)
    connect(a)
    b = GoogleLink(load_config(no_client), no_client, CLIENT, urls=u)
    gate, out = threading.Barrier(3), []

    def go(link):
        gate.wait()
        out.append(link.push(Store(no_client / "state.json")))
    ts = [threading.Thread(target=go, args=(x,)) for x in (a, a, b)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    assert len(out) == 3 and len(srv.data["calendars"]) == 1
    assert sorted(r["created"] > 0 for r in out) == [False, False, True]
    ids = [e["extendedProperties"]["private"]["lmsId"] for e in managed(a)]
    assert len(ids) == len(set(ids)) and not (no_client / "google.lock").exists()


def test_past_deadlines_stay_in_google_after_the_term_ends(no_client, google, demo_store):
    """학기가 끝나 Canvas가 과목을 더 주지 않아도 지난 마감은 구글에 남는다. 사용자가 제외한 것·앞으로의 것은 지운다."""
    link = GoogleLink({}, no_client, CLIENT, urls=google[1])
    connect(link)
    items = demo_store.calendar_items()
    past, dropped, future = items[0], items[1], items[2]
    for it, due in ((past, "2020-03-02T23:59"), (dropped, "2020-03-03T23:59"), (future, "2099-03-04T23:59")):
        demo_store.update_user(it["id"], {"due": due})
    link.push(demo_store)
    demo_store.update_user(dropped["id"], {"decision": "rejected"})
    demo_store.data["items"] = [it for it in demo_store.data["items"] if it["id"] == dropped["id"]]   # 과목이 사라졌다
    link.push(demo_store)
    left = {e["extendedProperties"]["private"]["lmsId"] for e in managed(link)}
    assert past["id"] in left and dropped["id"] not in left and future["id"] not in left
    assert not any(x.startswith("week-") for x in left)


def test_push_stops_at_once_when_the_network_drops(no_client, google, demo_store, monkeypatch):
    """도중에 인터넷이 끊기면 남은 항목마다 20초씩 기다리지 않는다(자동 재시도가 이어서 맞춘다)."""
    from lms_agent.gcal import GoogleCalendar
    link = GoogleLink({}, no_client, CLIENT, urls=google[1])
    connect(link)
    real, tries = GoogleCalendar._call, []

    def call(self, method, path, params=None, body=None):
        if method == "POST" and path.endswith("/events"):
            tries.append(1)
            raise GoogleError("구글에 연결하지 못했습니다. 인터넷 연결을 확인하세요")
        return real(self, method, path, params, body)
    monkeypatch.setattr(GoogleCalendar, "_call", call)
    with pytest.raises(GoogleError, match="연결하지 못했"):
        link.push(demo_store)
    assert len(tries) == 1


def test_failed_fetch_does_not_block_the_next_one(no_client, google, monkeypatch):
    """로그인 직후 실패한 '다른 일정' 가져오기는 최소 간격에 세지 않는다 → 동기화가 되면 바로 다시."""
    from lms_agent import gevents
    link = GoogleLink({}, no_client, CLIENT, urls=google[1])
    monkeypatch.setattr(GoogleLink, "read_granted", property(lambda self: True))
    monkeypatch.setattr(GoogleLink, "connected", property(lambda self: True))
    monkeypatch.setattr(gevents, "enabled", lambda store: True)
    results = iter([{"ok": False}, {"ok": True}])
    monkeypatch.setattr(gevents, "fetch", lambda link, store: next(results))
    store = Store(no_client / "state.json")
    assert link.fetch_soon(store)
    until(lambda: not link.fetching, "첫 가져오기")
    assert link.fetch_soon(store, min_gap=120) is True
    until(lambda: not link.fetching, "둘째 가져오기")
    assert link.fetch_soon(store, min_gap=120) is False       # 성공한 뒤에는 간격을 지킨다


def test_state_shows_retrying(no_client, google, monkeypatch):
    """다시 하려고 기다리는 동안 화면이 알 수 있다 → 천천히 다시 읽어 성공하면 오류 문구가 사라진다."""
    app = make_app(no_client, google=CLIENT, google_urls=google[1])
    st = app.state()
    assert st["sync_retrying"] is False and st["google"]["retrying"] is False
    gate = threading.Event()
    monkeypatch.setattr(app, "do_sync", lambda full=False: (_ for _ in ()).throw(CanvasError("끊김")) if not gate.is_set() else None)
    t = app.sync_in_background(retry=(0.3,))
    until(lambda: app.sync_retrying, "기다리는 중")
    assert app.state()["sync_retrying"] is True
    gate.set()
    t.join(5)
    assert app.state()["sync_retrying"] is False
    app.google._retry_later(app.store)
    assert app.state()["google"]["retrying"] is True
    app.google._cancel_retry()
    until(lambda: not app.google.retrying, "취소")


def test_login_keeps_google_changed_by_background(no_client, google):
    """로그인·로그아웃 저장이 그 사이 백그라운드가 바꾼 구글 칸을 옛 값으로 덮지 않는다."""
    home = no_client
    save_config({"canvas_url": "https://lms.example.test", "token": "t-1", "google": {"calendar_id": "old"}}, home)
    mine = load_config(home)
    config.save_google({"calendar_id": "new"}, home)            # 다른 프로세스
    config.save_login({**mine, "token": "t-2"}, home)
    after = load_config(home)
    assert after["token"] == "t-2" and after["google"] == {"calendar_id": "new"}
    assert not (home / "config.json.lock").exists() and not list(home.glob("*.tmp"))


def test_refused_read_does_not_throw_the_state_away(tmp_path, monkeypatch):
    """다른 프로세스·백신이 잠깐 잡고 있어 읽기가 거부돼도 state.json을 '깨진 파일'로 치우지 않는다."""
    from lms_agent import store as store_mod
    monkeypatch.setattr(store_mod, "REPLACE_WAIT", 0)
    path = tmp_path / "state.json"
    s = Store(path)
    s.data["manual"] = [{"id": "keep"}]
    s.save()
    real, n = Path.read_text, [0]

    def refuse(times):
        n[0] = 0

        def read(self, *a, **k):
            if self.name == "state.json" and n[0] < times:
                n[0] += 1
                raise PermissionError(13, "in use")
            return real(self, *a, **k)
        monkeypatch.setattr(Path, "read_text", read)
    refuse(3)
    assert Store(path).data["manual"] == [{"id": "keep"}]        # 잠깐이면 다시 읽는다
    refuse(10 ** 6)
    s.mtime = None
    with pytest.raises(OSError):                                 # 끝내 못 읽으면 오류 — 파일도 메모리도 그대로
        s.reload_if_changed()
    assert s.data["manual"] == [{"id": "keep"}] and path.exists() and not (tmp_path / "state.broken.json").exists()


def test_broken_state_is_still_set_aside(tmp_path):
    (tmp_path / "state.json").write_text("{ not json", "utf-8")
    assert Store(tmp_path / "state.json").data["items"] == []
    assert (tmp_path / "state.broken.json").read_text("utf-8") == "{ not json"


def test_lock_waits_when_windows_reports_permission_error(tmp_path, monkeypatch):
    """Windows에서 막 지워지는 잠금 파일을 열면 FileExistsError가 아니라 PermissionError — 기다렸다 다시 잡는다."""
    import os as _os
    from lms_agent import store as store_mod
    real, n = _os.open, [0]

    def flaky(path, *a, **k):
        if str(path).endswith(".lock") and n[0] < 3:
            n[0] += 1
            raise PermissionError(13, "delete pending")
        return real(path, *a, **k)
    monkeypatch.setattr(store_mod.os, "open", flaky)
    s = Store(tmp_path / "state.json")
    s.save()
    assert n[0] == 3 and s.path.exists()
    monkeypatch.setattr(store_mod, "LOCK_WAIT", 0.05)
    n[0] = -10 ** 6
    with pytest.raises(PermissionError):                         # 정말 쓸 수 없는 폴더면 원래 오류
        s.save()


def serve(app, port=0):
    from lms_agent.server import serve_in_thread, start_server
    httpd = start_server(app, port)
    serve_in_thread(httpd)
    return httpd


def test_busy_store_answers_409_instead_of_dropping_the_connection(no_client, monkeypatch):
    import urllib.request
    app = make_app(no_client)
    httpd = serve(app)

    def post():
        req = urllib.request.Request(f"http://127.0.0.1:{app.port}/api/settings", data=b'{"notify": false}', method="POST",
                                     headers={"X-LMS-Agent": app.token})
        try:
            return urllib.request.urlopen(req, timeout=10).status, None
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())["error"]
    try:
        monkeypatch.setattr(app.store, "save", lambda: (_ for _ in ()).throw(TimeoutError("다른 동기화가 저장 중입니다")))
        assert post() == (409, "다른 동기화가 저장 중입니다")
        monkeypatch.setattr(app.store, "save", lambda: (_ for _ in ()).throw(PermissionError(13, "in use", "C:/secret/path")))
        code, msg = post()
        assert code == 500 and "secret" not in msg
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_second_start_finds_the_running_app(no_client, tmp_path, monkeypatch, capsys):
    """로그인할 때 창 없이 켜진 앱이 있으면 또 실행해도 하나 더 켜지 않고 그 화면을 연다(Windows는 같은 포트에 겹쳐 붙었다)."""
    from lms_agent import server
    app = make_app(no_client)
    httpd = serve(app)
    try:
        assert server.already_running(no_client, app.port)
        assert not server.already_running(tmp_path / "other-home", app.port)          # 다른 데이터 폴더
        monkeypatch.setattr(server, "__version__", "99.0.0")
        assert not server.already_running(no_client, app.port)                        # 다른 버전(업데이트한 exe)
        monkeypatch.undo()
        monkeypatch.setenv("LMS_AGENT_HOME", str(no_client))
        opened = []
        monkeypatch.setattr(cli.appwindow, "open_ui", lambda url, mode: opened.append(url))
        monkeypatch.setattr(cli, "_run_server", lambda *a: pytest.fail("앱을 하나 더 켰습니다"))
        cli.main(["serve", "--port", str(app.port)])
        assert opened == [f"http://127.0.0.1:{app.port}/"] and "이미 켜져" in capsys.readouterr().out
        other = make_app(no_client)                                                   # 그래도 켜면 다른 포트
        h2 = serve(other, app.port)
        assert other.port != app.port
        h2.shutdown()
        h2.server_close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert not server.already_running(no_client, app.port)                            # 꺼진 뒤에는 바로 안다


def test_open_app_syncs_again_after_the_interval(no_client):
    from datetime import timedelta

    from lms_agent.features.background import open_sync_due
    from lms_agent.timeutil import iso, now_local
    app = make_app(no_client)
    now = now_local()
    d = app.store.data
    assert open_sync_due(app, None, now)                                              # 동기화한 적 없음
    d["last_sync"] = iso(now - timedelta(hours=2))
    assert not open_sync_due(app, None, now)                                          # 기본 3시간
    d["settings"]["background_hours"] = 1
    assert open_sync_due(app, None, now)
    assert not open_sync_due(app, time.monotonic(), now)                              # 방금 해 봤다(실패 포함)
    app.syncing = True
    assert not open_sync_due(app, None, now)
    app.syncing = False
    app.cfg.pop("token")                                                              # 로그아웃
    assert not open_sync_due(app, None, now)


def test_schtasks_is_not_asked_on_every_state(no_client, monkeypatch):
    monkeypatch.setattr(schedule, "supported", lambda: True)
    run, asked = Tasks(), []
    s = schedule.Scheduler(no_client, runner=lambda a: asked.append(a[1]) or run(a))
    app = make_app(no_client, scheduler=s)
    from lms_agent.features.background import set_background
    for _ in range(5):
        assert app.state()["background"]["enabled"] is False
    assert asked.count("/Query") == 1
    assert set_background(app, {"enabled": True, "interval_hours": 6})["background"]["enabled"] is True   # 켜면 바로 다시 묻는다
    assert set_background(app, {"enabled": False})["background"]["enabled"] is False
