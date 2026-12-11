"""명령어: lms-agent [open|quit|serve|demo|setup|sync|list|grades-check|ask|update|export].
인자 없이 실행하면 앱을 백그라운드로 켜고 화면을 연다(open, 계약 31-1)."""
from __future__ import annotations

import argparse
import getpass
import sys
import tempfile
import time
from pathlib import Path

from . import __version__, appwindow, core, launch
from .canvas import Canvas, CanvasError
from .config import STATE_FILE, data_dir, is_configured, load_config, normalize_url, save_config
from .ics import validate_ics
from .store import Store
from .timeutil import parse_iso

STARTUP_RETRY = (15, 30, 60, 180, 600, 1800)   # 켤 때 첫 동기화가 인터넷 문제로 실패하면 다시 하는 간격(초)

METHOD = {"email": "이메일", "lms": "LMS", "paper": "종이", "unknown": "확인 필요"}


def _out(msg: str = "") -> None:
    print(msg, flush=True)


def _store(home: Path) -> Store:
    return Store(home / STATE_FILE)


def _need_config(cfg: dict) -> None:
    if not is_configured(cfg):
        _out("아직 Canvas 연결이 설정되지 않았습니다. 'lms-agent setup'을 먼저 실행하거나, 'lms-agent'로 화면을 열어 설정하세요.")
        sys.exit(2)


def _open_ui(url: str, settings) -> None:
    appwindow.open_ui(url, appwindow.mode_of(settings))


def _run_server(app, port: int, open_browser: bool, home: Path | None = None) -> None:
    """화면 서버를 켜고 끝날 때까지 기다린다. home을 주면(진짜 앱) 켜진 포트를 적어 두고, 콘솔이 없으면 트레이 아이콘을 띄운다."""
    from .server import serve_in_thread, start_server

    httpd = start_server(app, port)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    serve_in_thread(httpd)
    _out(f"[{time.strftime('%Y-%m-%d %H:%M')}] LMS Agent {__version__} 화면: {url}")
    if home is not None:
        launch.mark_running(home, httpd.server_address[1], __version__)
        if not launch.console_window():
            app.tray = _make_tray(app, url)
    if app.tray is None:
        _out("이 창을 닫거나 Ctrl+C를 누르면 종료됩니다.")
    if open_browser:
        _open_ui(url, app.store.data.get("settings"))
    try:
        if app.tray is not None and app.tray.run():
            while app.stopping:          # 끄기·다시 켜기를 맡은 스레드가 저장을 마치고 프로세스를 끝낸다
                time.sleep(0.2)
            from .features.update import _stop_serving
            _stop_serving(app)           # 윈도를 끄는 중 — 저장을 마치고 끝낸다
            return
        app.tray = None                  # 트레이를 못 쓰면 [앱 끄기]·lms-agent quit로 끈다
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        _out("종료합니다.")
    finally:
        httpd.shutdown()
        if home is not None:
            launch.unmark_running(home)


def _make_tray(app, url: str):
    """트레이 아이콘과 메뉴(계약 31-3). Windows가 아니면 None."""
    import threading

    from . import tray
    from .features.autostart import _quit_now, set_autostart
    from .features.background import cached_status

    if not tray.supported():
        return None

    def show():
        _open_ui(url, app.store.data.get("settings"))

    auto = [False]      # 마지막으로 안 자동 실행 상태 — 메뉴는 작업 스케줄러의 답을 기다리지 않는다

    def look():
        try:
            auto[0] = bool(app.autostart_supported and cached_status(app, "app", app.autostart.status)["enabled"])
        except Exception:   # noqa: BLE001 — 작업 스케줄러가 답하지 않으면 지난 상태 그대로
            pass

    def toggle():
        if app.autostart_supported:
            set_autostart(app, {"enabled": not auto[0]})
            look()

    def items():
        threading.Thread(target=look, daemon=True).start()      # 다음에 열 때 맞게
        busy = app.syncing
        out = [tray.Item("LMS Agent 열기", show, default=True),
               tray.Item("동기화하는 중…" if busy else "지금 동기화", None if busy or not is_configured(app.cfg) else app.sync_in_background)]
        if app.updater.available():
            out.append(tray.Item(f"신규 버전 v{app.updater.latest()} 보기", show))
        return out + [tray.Item(None),
                      tray.Item("컴퓨터를 켜면 앱 열기", toggle, checked=auto[0]),
                      tray.Item(None), tray.Item("끄기", lambda: (app.quit or (lambda: _quit_now(app)))())]

    from importlib import resources
    try:
        icon = Path(str(resources.files("lms_agent").joinpath("data/app.ico")))
    except (OSError, TypeError):
        icon = None
    t = tray.Tray("LMS Agent", items, show, icon if icon and icon.is_file() else None)

    def first_hint():
        """처음 한 번: 창을 닫아도 계속 돈다는 것과 끄는 방법."""
        if app.store.data["settings"].get("tray_hint"):
            return
        moved = bool(app.updater.status().get("changes"))     # 터미널 창에서 쓰다가 막 업데이트한 사람
        title = "이제 검은 창 없이 여기서 돌아요" if moved else "LMS Agent가 켜졌어요"
        for _ in range(40):
            time.sleep(0.5)
            if t.notify(title, "화면을 닫아도 계속 돌아요. 이 아이콘을 누르면 다시 열리고, 오른쪽 단추로 누르면 끌 수 있어요."):
                break
        else:
            return
        try:
            with app.store.locked():
                app.store.reload_if_changed()
                app.store.data["settings"]["tray_hint"] = True
                app.store.write()
        except OSError:
            pass
    threading.Thread(target=look, daemon=True).start()
    threading.Thread(target=first_hint, name="tray-hint", daemon=True).start()
    return t


def _saved_settings(home: Path) -> dict:
    """state.json의 설정만 읽는다(켜진 앱의 창만 열 때 — 저장하지 않음)."""
    import json
    try:
        s = json.loads((home / STATE_FILE).read_text("utf-8")).get("settings")
    except (OSError, ValueError, AttributeError):
        return {}
    return s if isinstance(s, dict) else {}


def cmd_open(args) -> None:
    """앱 열기(인자 없이 실행했을 때): 켜져 있으면 창만 연다. 아니면 터미널에서는 백그라운드로 띄우고, 더블클릭·바로가기면 이 프로세스가 앱이 된다."""
    from .updater import is_newer

    home = data_dir()
    run = launch.find_running(home, args.port)
    if run and is_newer(__version__, run["version"]):     # 옛 버전이 켜져 있다 → 끄고 이 버전으로
        _out(f"켜져 있던 v{run['version']}을 끄고 v{__version__}을 켜요…")
        run = None if launch.quit_running(home, run["port"]) else run
    fresh = run is None
    if fresh:
        if not launch.console_window():
            cmd_serve(args)
            return
        launch.spawn_background(args.port, home)
        run = launch.wait_running(home, args.port)
        if run is None:
            _out(f"앱이 켜지지 않았어요. 까닭은 {home / launch.LOG_NAME} 끝부분에 있어요. 터미널에서 바로 보려면: lms-agent serve")
            sys.exit(1)
    url = f"http://127.0.0.1:{run['port']}/"
    if not args.no_browser:
        _open_ui(url, _saved_settings(home))
    _out(f"LMS Agent {run['version']}{'을 켰어요' if fresh else '이 이미 켜져 있어요'}: {url}")
    if fresh:
        _out("백그라운드에서 돌아요 — 이 터미널은 닫아도 돼요. 끄려면 화면의 설정 → 앱 실행 → [앱 끄기], 또는 lms-agent quit")


def cmd_quit(args) -> None:
    """켜진 앱 끄기."""
    home = data_dir()
    run = launch.find_running(home, args.port)
    if run is None:
        _out("켜져 있는 LMS Agent가 없어요.")
        return
    if not launch.quit_running(home, run["port"]):
        _out("앱이 꺼지지 않았어요. 화면의 설정 → 앱 실행 → [앱 끄기]를 눌러 주세요.")
        sys.exit(1)
    _out("LMS Agent를 껐어요.")


def cmd_serve(args) -> None:
    from . import updater
    from .features.background import start_open_sync
    from .features.update import start_background_checks
    from .server import App, already_running

    home = data_dir()
    if already_running(home, args.port):     # 로그인할 때 창 없이 켜진 앱이 있다 — 하나 더 켜지 않는다(계약 30-6)
        url = f"http://127.0.0.1:{args.port}/"
        _out(f"LMS Agent가 이미 켜져 있어요: {url}")
        if not args.no_browser:
            _open_ui(url, _saved_settings(home))
        return
    store = _store(home)
    up = updater.Updater(store, home)
    up.startup_cleanup()            # 지난 업데이트가 남긴 옛 실행 파일(.old) 지우기
    if up.auto_update_at_start(out=_out):   # 설정에서 켰을 때만(exe·pip). 적용하면 새 버전으로 다시 켜져 돌아오지 않는다
        return
    app = App(store, home)
    app.sync_in_background(retry=STARTUP_RETRY)  # 켤 때마다 바뀐 곳만 확인한다(로그인 직후 인터넷이 없으면 다시)
    start_open_sync(app)            # 켜 둔 동안 정해 둔 간격(기본 3시간)마다 다시
    start_background_checks(app)    # 새 버전 확인은 하루 한 번(설정에서 끌 수 있음, 계약 19장)
    _run_server(app, args.port, not args.no_browser, home)


def cmd_update(args) -> None:
    """터미널에서 새 버전 확인·업데이트. 화면의 [지금 업데이트]와 같은 확인(체크섬)·백업을 거친다."""
    from . import updater

    home = data_dir()
    up = updater.Updater(_store(home), home)
    c = up.check()
    if c.get("error"):
        _out(f"확인하지 못했어요: {c['error']}")
        sys.exit(1)
    if not up.available():
        _out(f"지금 버전(v{__version__})이 최신이에요.")
        return
    _out(f"새 버전이 있어요: v{up.latest()} (지금 v{__version__}). 바뀐 점: {c.get('notes_url') or updater.RELEASES_PAGE}")
    if args.check:
        return
    plan = up.plan()
    if not plan["can_apply"]:
        _out(f"{plan['reason']}. " + (f"직접 하려면: {plan['command']}" if plan["command"] else "릴리스 페이지에서 받아 바꿔 주세요."))
        sys.exit(1)
    if not args.yes and input("지금 업데이트할까요? 데이터는 먼저 백업해요 [y/N] ").strip().lower() not in ("y", "yes", "ㅇ"):
        _out("업데이트하지 않았어요.")
        return
    r = up.prepare()
    if not r.get("ok"):
        _out(r["message"])
        sys.exit(1)
    if r.get("finish"):
        try:
            r["finish"]()
        except OSError as e:
            _out(f"실행 파일을 바꾸지 못했어요({e}). 앱을 모두 닫고 다시 해 보거나 릴리스 페이지에서 받아 주세요.")
            sys.exit(1)
        _out(f"v{up.latest()} 파일로 바꿨어요. 앱을 다시 켜면 새 버전이 열려요.")
        return
    _out(r["message"])


def cmd_demo(args) -> None:
    from .mock_canvas import DEMO_TOKEN, start_mock_canvas
    from .server import App

    from .mock_google import DEMO_CLIENT_ID, DEMO_CLIENT_SECRET, start_mock_google, urls

    mock, base = start_mock_canvas()
    gmock, gbase = start_mock_google()  # 데모의 '구글 캘린더 연결'은 가짜 구글로 간다
    home = Path(tempfile.mkdtemp(prefix="lms-agent-demo-"))
    cfg = {"canvas_url": base, "token": DEMO_TOKEN}
    from . import mock_ai  # 데모의 [AI로 정리]는 가짜 AI(실제 서비스로 글을 보내지 않음)
    from .mock_canvas import DEMO_STUDENT_ID
    store = _store(home)
    # 데모만: 가짜 점수표의 내 줄(가짜 학번)을 찾게 학번을 미리 넣는다 → 성적 화면에 LAB 세부 점수가 보인다(계약 14장).
    # 설정에서 지우면 '학번을 넣으면 내 점수를 찾아 드려요' 안내를 볼 수 있다.
    store.data["settings"].setdefault("student_id", DEMO_STUDENT_ID)
    app = App(store, home, cfg=cfg, demo=True,
              google=(DEMO_CLIENT_ID, DEMO_CLIENT_SECRET), google_urls=urls(gbase),
              ai_runner=mock_ai.runner, ai_command=mock_ai.DEMO_COMMAND)
    app.do_sync()
    _out("데모 모드: 가짜 Canvas·가짜 구글로 실행합니다. 실제 계정에는 접속하지 않습니다.")
    try:
        _run_server(app, args.port, not args.no_browser)
    finally:
        mock.shutdown()
        gmock.shutdown()


def cmd_setup(args) -> None:
    home = data_dir()
    cfg = load_config(home)
    _out("Canvas 연결 설정")
    _out("토큰 발급: Canvas → 계정 → 설정 → '새 액세스 토큰'. 토큰은 이 PC에만 저장됩니다.")
    url = normalize_url(args.url or input(f"Canvas 주소 [{cfg.get('canvas_url') or '예: https://canvas.school.ac.kr'}]: ").strip()
                        or cfg.get("canvas_url", ""))
    token = getpass.getpass("액세스 토큰(입력해도 화면에 보이지 않습니다): ").strip() or cfg.get("token", "")
    if not url or not token:
        _out("주소와 토큰이 모두 필요합니다.")
        sys.exit(2)
    try:
        me = Canvas(url, token).whoami()
    except CanvasError as e:
        _out(f"연결 확인 실패: {e}")
        sys.exit(1)
    path = save_config({**cfg, "canvas_url": url, "token": token}, home)
    _out(f"연결됨: {me.get('name') or '사용자'} — 설정 저장 위치: {path}")


def _toast_reward(store) -> None:
    """백그라운드 동기화: 앱을 안 열어도 보상이 닿게, 오늘 화면에 띄울 보상 중 아직 알리지 않은 하나를 Windows 알림으로
    (계약 11-1). 화면의 축하 카드·메달은 그대로 — 열면 받는다. 알린 보상 id는 state의 reward_toasts에 남겨 다시 알리지 않는다."""
    from . import celebrate
    from .notify import reward_message, toast
    try:
        sem = core.semester_info(store.data.get("cache"), store.view())
        pending = celebrate.state(store, sem, core.annotate(store.view(), sem, store.data.get("cache")))[0]["pending"]
    except Exception:   # 보상 계산이 실패해도 동기화 결과는 그대로
        return
    msg = reward_message(pending, set(store.data.get("reward_toasts") or []))
    if not msg or not toast(msg[0], msg[1]):
        return
    _out(f"  알림: {msg[0]}")
    try:
        with store.locked():
            store.reload_if_changed()
            store.data["reward_toasts"] = (list(store.data.get("reward_toasts") or []) + [msg[2]])[-100:]
            store.write()
    except (OSError, TimeoutError):
        pass


def _toast_briefing(store) -> bool:
    """백그라운드 동기화: 이번 주 작전(코치 브리핑, 계약 22-4)을 주 1회 Windows 알림으로 — 그 주 첫 백그라운드 동기화에서
    (신규 마감 알림에 밀리면 다음 백그라운드 동기화에서). 이번 주에 앱·CLI로 동기화했거나 카드를 닫았으면 알리지 않는다
    (coach.toast_card). 마감·시험 줄만 쓰고 성적은 넣지 않는다. 알린 주는 state의 coach.toasted. 알렸으면 True."""
    from . import coach
    from .notify import briefing_message, toast
    try:
        card = coach.toast_card(store)
    except Exception:   # 브리핑 계산이 실패해도 동기화 결과는 그대로(보상 알림으로 넘어간다)
        return False
    msg = briefing_message(card)
    if not msg or not toast(msg[0], msg[1]):
        return False
    _out(f"  알림: {msg[0]}")
    try:
        with store.locked():
            store.reload_if_changed()
            coach.mark_toasted(store.data, card["created_for"])
            store.write()
    except (OSError, TimeoutError):
        pass
    return True


def _push_google(home: Path, store: Store, background: bool) -> bool:
    """구글 캘린더에 반영(연결돼 있을 때만). 실패했으면 False. 왜 건너뛰었는지도 적는다(background.log)."""
    from .config import google_client
    from .gcal import GoogleError
    from .gsync import CLIENT_MISSING, GoogleLink, never_synced

    cfg = load_config(home)      # 동기화하는 사이 앱이 다시 연결·로그아웃했을 수 있다
    link = GoogleLink(cfg, home, google_client((cfg.get("google") or {}).get("client")))
    if link.problem == "client_missing":
        _out(f"  구글 반영 건너뜀: {CLIENT_MISSING}. .env를 {home} 폴더에 두거나 앱을 한 번 직접 열어 주세요")
        return True
    link.remember_client()
    if link.connected and never_synced(store):
        _out("  구글: 아직 동기화한 적이 없어 건너뜀")
        return True
    try:
        g = link.push(store)
    except (GoogleError, OSError) as e:      # OSError: 앱이 반영하는 중이라 기다리다 시간 초과 등
        _out(f"  구글 반영 실패: {e}")
        if background and link.problem == "lost" and store.data["settings"].get("notify", True):
            from .notify import toast   # 끊긴 뒤로는 연결이 없어 다시 알리지 않는다
            toast("LMS Agent · 구글 캘린더 연결이 끊겼어요", "앱의 설정 → 구글 캘린더에서 다시 연결하면 밀린 일정도 함께 들어가요")
        return False
    if g is None:
        _out("  구글: 연결이 끊긴 상태(건너뜀) — 앱의 설정에서 다시 연결해 주세요" if link.problem == "lost"
             else "  구글: 연결 안 됨(건너뜀)")
        return True
    _out(f"  구글: 신규 {g['created']} · 수정 {g['updated']} · 삭제 {g['deleted']} · 그대로 {g['unchanged']}")
    for e in g["errors"][:3]:
        _out(f"  경고: {e}")
    return True


def cmd_sync(args) -> None:
    home = data_dir()
    cfg = load_config(home)
    _need_config(cfg)
    store = _store(home)
    by = "background" if args.background else "cli"
    stamp = time.strftime("%Y-%m-%d %H:%M")
    try:
        # 백그라운드로 도는 동안 앱에서 로그아웃하면 저장하지 않는다(설정 파일의 토큰이 바뀌었는지 본다)
        r = core.sync(Canvas(cfg["canvas_url"], cfg["token"]), store, by=by,
                      still_valid=lambda: load_config(home).get("token") == cfg["token"],
                      **core.sync_options(store))
    except core.SyncCancelled as e:
        _out(f"[{stamp}] {e}")
        return
    except (CanvasError, TimeoutError) as e:
        _out(f"[{stamp}] 동기화 실패: {e}")
        if args.push:            # Canvas가 안 돼도 그동안의 결정은 구글에 반영한다
            _push_google(home, store, args.background)
        sys.exit(1)
    _out(f"[{stamp}] 확인 {r['checked']}곳 · 건너뜀 {r['skipped']}곳 → 찾은 마감 {r['candidates']}개"
         f"(검토 필요 {r['needs_review']}), 신규 {len(r['new_items'])}개")
    for e in r["errors"]:
        _out(f"  경고: {e}")
    if args.background and store.data["settings"].get("notify", True):  # 앱을 안 열어도 알 수 있게
        from .notify import new_deadlines_message, toast
        view = store.view()
        core.annotate(view, core.semester_info(store.data.get("cache"), view), store.data.get("cache"))
        msg = new_deadlines_message(r, view)
        if msg and toast(*msg):
            _out(f"  알림: {msg[0]}")
        elif not _toast_briefing(store):   # 알림은 한 번에 하나: 신규 마감 > 주간 브리핑(주 1회) > 보상
            _toast_reward(store)           # (못 알린 브리핑·보상은 다음 동기화 때)
    if args.push and not _push_google(home, store, args.background):
        sys.exit(1)


def _ai_settings() -> dict:
    """설정 → AI 도움의 실행기 설정(ai_provider·ai_custom·ai_model)만 읽는다(쓰지 않음)."""
    path = data_dir() / STATE_FILE
    if not path.exists():
        return {}
    return dict(_store(data_dir()).data.get("settings") or {})


def cmd_ai_eval(args) -> None:
    """AI CLI 하네스 평가 묶음(evals)을 실제 CLI로 돌린다. 데모 문장만 보낸다(내 강의 글은 보내지 않음).
    --provider로 실행기를 고른다(없으면 설정대로, 기본 auto) — 계약 21-3."""
    from . import agent_cli

    want = args.provider or None
    if want and want != "auto" and want not in agent_cli.ADAPTERS:
        _out(f"모르는 실행기예요: {want} (가능: auto, {', '.join(agent_cli.ADAPTERS)})")
        sys.exit(2)
    settings = _ai_settings()
    plan, why = agent_cli.select(settings, want=want)
    if plan is None:
        _out(why + ("" if want and want != "claude" else ". claude를 설치했다면 LMS_AGENT_AI_CLI에 전체 경로를 넣어 보세요."))
        sys.exit(2)
    where = "이 PC 안에서" if plan.local else "그 AI 서비스로"
    _out(f"{plan.name}({plan.cli})로 데모 문장 {len(agent_cli.EVAL_CASES)}개를 시험해요 — 데모 문장만 {where} 보내요.")

    def show(done, total, c):
        mark = "통과" if c["passed"] else "실패"
        why_ = "" if c["passed"] else f" — {c.get('problem') or c.get('error')}"
        _out(f"  [{mark}] {c['name']} ({c['task']}, {c['attempts']}회, {c['duration_ms']}ms){why_}")

    r = agent_cli.run_evals(provider=plan, progress=show)
    _out(f"{r['cli']}: {r['passed']}/{r['total']} 통과")
    sys.exit(0 if r["passed"] == r["total"] else 1)


def cmd_ai_providers(args) -> None:
    """찾은 AI CLI와 상태(계약 21-3): 도움말을 읽어 비대화·도구 끄기 옵션을 확인한다(글은 보내지 않음)."""
    from . import agent_cli

    settings = _ai_settings()
    ents = agent_cli.providers(settings, probe_now=True)
    label = {"ready": "사용 가능", "needs_check": "확인 필요", "missing": "없음"}
    for e in ents:
        bits = [label.get(e["status"], e["status"])]
        if e["status"] == "ready":
            bits.append("안전" if e["safe"] else "도구 확인 안 됨")
        if e.get("local") and e["status"] == "ready":
            bits.append("이 PC 안에서만")
        head = f"[{' · '.join(bits)}] {e['id']:<8} {e['name']}"
        extra = [x for x in [e.get("path_hint") and f"명령 {e['path_hint']}", e.get("version") and f"v{e['version']}",
                             e.get("model") and f"모델 {e['model']}"] if x]
        _out(head + (f" — {', '.join(extra)}" if extra else ""))
        if e.get("flags") and e["status"] == "ready":
            _out(f"      옵션: {' · '.join(e['flags'])}")
        if e["status"] != "ready" and e.get("note"):
            _out(f"      {e['note']}")
        if e["id"] == "custom" and e["status"] == "ready":
            _out(f"      주의: {agent_cli.CUSTOM_WARNING}")
    cur = agent_cli.pick(ents, settings)
    want = settings.get("ai_provider") or "auto"
    _out(f"설정: {want} → 지금 쓰는 것: {cur['id'] if cur else '없음'}"
         + ("" if cur else f" ({agent_cli.why_not({e['id']: e for e in ents}.get(want), want)})"))


def _print_thread(th: dict, message: str) -> None:
    by = {"ai": "AI", "rules": "규칙 검색"}.get(th.get("by"), "?")
    _out(f"질문: {message}")
    if th.get("status") == "error":
        _out(f"답을 만들지 못했어요: {th.get('error')}")
        return
    _out(f"답({by}): {th.get('answer')}")
    if th.get("results"):
        _out("찾은 글:")
        for r in th["results"][:5]:
            when = (r.get("posted_at") or "")[:10]
            _out(f"  · [{r.get('course_short') or '과목 미상'}] {r.get('title') or ''} ({when}) — "
                 f"{' '.join(str(r.get('snippet') or '').split())[:90]}")
    props = th.get("proposals") or []
    if not props:
        return
    _out("제안:")
    for i, p in enumerate(props, 1):
        state = ("반영함" if p.get("applied") else "설명" if p.get("type") == "note"
                 else "반영 가능" if not p.get("rejected_reason") else f"반영 안 됨: {p['rejected_reason']}")
        _out(f"  {i}. [{state}] {p.get('summary') or p.get('type')}")
        if p.get("evidence"):
            src = f" ({p.get('source_title')})" if p.get("source_title") else ""
            _out(f"     근거: \"{' '.join(str(p['evidence']).split())[:150]}\"{src}")
        if p.get("reason"):
            _out(f"     이유: {p['reason']}")


def cmd_ask(args) -> None:
    """에이전트에게 묻기(계약 20장)를 터미널에서. 같은 질문의 답이 이미 있으면 --apply N은 다시 묻지 않고 그 제안을 반영한다."""
    from . import agent

    home = data_dir()
    store = _store(home)
    try:
        msg, cid = agent.check_message(args.message, args.course, store)
    except ValueError as e:
        _out(str(e))
        sys.exit(2)
    names = [n for n in [load_config(home).get("user_name")] if n]
    th = None
    if args.apply:
        th = next((t for t in reversed(agent.threads(store)) if t.get("message") == msg and t.get("course_id") == cid
                   and t.get("status") == "done"), None)
    if th is None:
        with store.locked():
            store.reload_if_changed()
            th = agent.new_thread(store, msg, cid)
            store.write()
        ai_on = bool(store.data["settings"].get("ai_cli"))
        if ai_on:
            _out("AI에게 묻는 중이에요(수십 초 걸릴 수 있어요)…")
        agent.run_job(store, th["id"], msg, cid, ai_enabled=ai_on, names=names)   # 실행기는 설정대로(계약 21-3)
        th = agent.find_thread(store, th["id"]) or th
    _print_thread(th, msg)
    if not args.apply:
        if any(not p.get("rejected_reason") and p.get("type") != "note" and not p.get("applied")
               for p in th.get("proposals") or []):
            _out(f"반영하려면: lms-agent ask \"{msg}\"" + (f" --course {cid}" if cid else "") + " --apply 번호")
        return
    try:
        with store.locked():
            store.reload_if_changed()
            p = agent.apply(store, th["id"], args.apply - 1, names=names)
            store.write()
    except (LookupError, ValueError, agent.AgentConflict) as e:
        _out(f"반영하지 못했어요: {e}")
        sys.exit(1)
    _out(f"반영했어요: {p.get('summary')}" + (" — 확인함에 후보로 넣었어요(승인해 주세요)" if p.get("by") == "rules"
                                              and p.get("type") == "add_deadline" else ""))


def cmd_list(args) -> None:
    store = _store(data_dir())
    groups = {"review": "검토 필요", "scheduled": "일정", "no_deadline": "마감 근거 없음"}
    for status, label in groups.items():
        rows = [v for v in store.view() if v["status"] == status]
        if not rows:
            continue
        _out(f"[{label}] {len(rows)}개")
        for v in rows:
            due = parse_iso(v["due"])
            when = f"{due:%m/%d %H:%M}" if due else "  마감 없음"
            _out(f"  {when}  {v['course_name']} · {v['title']} ({METHOD.get(v['method'], '')})")
    if not store.data["items"]:
        _out("항목이 없습니다. 먼저 'lms-agent sync'를 실행하세요.")


def cmd_grades_check(args) -> None:
    """성적 파일 진단(계약 27-3): 파일·출처마다 찾음→받음→읽음→점수표→내 줄→후보→연결→추정 중 어디서 멈췄는지.
    학번·다른 학생 정보·토큰·주소는 찍지 않는다 — 베타테스터가 그대로 붙여 보내도 된다(내 점수 숫자는 --scores일 때만)."""
    from . import gradetrace

    home = data_dir()
    if not (home / STATE_FILE).exists():
        _out("아직 저장된 내용이 없어요. 먼저 'lms-agent sync'를 실행하거나 'lms-agent'로 화면을 열어 동기화하세요.")
        sys.exit(2)
    _out(gradetrace.report_text(_store(home), show_all=args.all, show_scores=args.scores, version=__version__))


def cmd_export(args) -> None:
    store = _store(data_dir())
    text = core.calendar_text(store, record=True)
    problems = validate_ics(text)
    if problems:
        _out("캘린더 파일 검사 실패: " + "; ".join(problems))
        sys.exit(1)
    out = Path(args.output)
    out.write_bytes(text.encode("utf-8"))
    store.save()
    _out(f"{text.count('BEGIN:VEVENT')}개 일정을 저장했습니다: {out.resolve()}")


def main(argv: list[str] | None = None) -> None:
    given = list(sys.argv[1:] if argv is None else argv)
    if sys.stdout is None or sys.stderr is None:      # 콘솔 없는 exe·pythonw(계약 31-1)
        command = next((a for a in given if not a.startswith("-")), "open")
        if command in ("open", "serve") or not launch.attach_terminal():
            launch.log_output(data_dir())
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    p = argparse.ArgumentParser(prog="lms-agent", description="Canvas에서 마감이 안 보이는 과제까지 찾아 캘린더로 모아 줍니다.")
    p.add_argument("--version", action="version", version=f"lms-agent {__version__}")
    sub = p.add_subparsers(dest="cmd")
    for name, fn, help_ in (("open", cmd_open, "앱을 백그라운드로 켜고 화면 열기(기본)"), ("serve", cmd_serve, "이 터미널에서 앱 켜기(터미널을 닫으면 꺼짐)"),
                            ("demo", cmd_demo, "가짜 데이터로 체험")):
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("--port", type=int, default=8765)
        sp.add_argument("--no-browser", action="store_true", help="브라우저를 자동으로 열지 않음")
        sp.set_defaults(fn=fn)
    sp = sub.add_parser("quit", help="켜진 앱 끄기")
    sp.add_argument("--port", type=int, default=8765)
    sp.set_defaults(fn=cmd_quit)
    sp = sub.add_parser("setup", help="Canvas 주소와 토큰 설정")
    sp.add_argument("--url")
    sp.set_defaults(fn=cmd_setup)
    sp = sub.add_parser("sync", help="Canvas에서 바뀐 곳만 다시 읽기")
    sp.add_argument("--push", action="store_true", help="끝나면 구글 캘린더에 반영")
    sp.add_argument("--background", action="store_true", help="작업 스케줄러가 실행할 때(실행 기록에 표시)")
    sp.set_defaults(fn=cmd_sync)
    sub.add_parser("list", help="찾은 마감 보기").set_defaults(fn=cmd_list)
    sp = sub.add_parser("grades-check", help="성적 파일 진단(파일마다 어디서 멈췄는지 — 그대로 붙여 보내도 돼요)")
    sp.add_argument("--all", action="store_true", help="성적과 관계없어 보이는 첨부·제외한 과목까지 모두")
    sp.add_argument("--scores", action="store_true", help="내 점수·평균·표준편차 숫자도 함께(기본은 '있음'만)")
    sp.set_defaults(fn=cmd_grades_check)
    sp = sub.add_parser("ask", help="에이전트에게 묻기(예: \"기말고사 날짜가 안 보여요\")")
    sp.add_argument("message", help="물어볼 내용(500자 이하)")
    sp.add_argument("--course", help="과목 id(이 과목 글만 찾기)")
    sp.add_argument("--apply", type=int, metavar="N", help="N번 제안을 반영(같은 질문의 답이 있으면 다시 묻지 않음)")
    sp.set_defaults(fn=cmd_ask)
    sp = sub.add_parser("google-test", help="구글 캘린더 연결 시험(데모 일정으로)")
    sp.add_argument("--mine", action="store_true", help="데모 대신 내 승인된 일정으로 시험")
    sp.set_defaults(fn=lambda a: sys.exit(__import__("lms_agent.gtest", fromlist=["run"]).run(mine=a.mine, out=_out)))
    sp = sub.add_parser("ai-eval", help="AI CLI 하네스 평가(데모 문장으로 실제 CLI 시험)")
    sp.add_argument("--provider", help="실행기: auto, claude, codex, gemini, opencode, copilot, ollama, custom(없으면 설정대로)")
    sp.set_defaults(fn=cmd_ai_eval)
    sub.add_parser("ai-providers", help="찾은 AI CLI와 상태(도움말로 옵션 확인)").set_defaults(fn=cmd_ai_providers)
    sp = sub.add_parser("update", help="새 버전 확인·업데이트(데이터를 먼저 백업)")
    sp.add_argument("--check", action="store_true", help="확인만 하고 바꾸지 않음")
    sp.add_argument("-y", "--yes", action="store_true", help="묻지 않고 업데이트")
    sp.set_defaults(fn=cmd_update)
    sp = sub.add_parser("export", help="캘린더 파일(.ics) 저장")
    sp.add_argument("-o", "--output", default="lms-deadlines.ics")
    sp.set_defaults(fn=cmd_export)
    if not any(a in sub.choices for a in given) and not {"-h", "--help", "--version"} & set(given):
        given = ["open"] + given        # 인자 없이(또는 --port·--no-browser만) 실행 = 앱 열기
    args = p.parse_args(given)
    if not getattr(args, "fn", None):
        p.print_help()
        return
    if args.fn not in (cmd_open, cmd_serve) or launch.console_window():
        args.fn(args)
        return
    try:                        # 콘솔 없이 켜지는 앱: 오류를 볼 곳이 없으므로 기록하고 알린다
        args.fn(args)
    except Exception as e:      # noqa: BLE001
        import traceback
        traceback.print_exc()
        launch.alert("LMS Agent를 켜지 못했어요", f"{e}\n\n자세한 내용: {data_dir() / launch.LOG_NAME}")
        sys.exit(1)


if __name__ == "__main__":
    main()
