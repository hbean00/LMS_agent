"""실행 앱의 바로가기와 여는 방식(계약 31-5). 일은 shortcut.py가 한다.

- 바탕화면·시작 메뉴 바로가기는 사용자가 시킬 때만 만들고 지운다. 데모는 만들지 않는다(supported false, 400).
- 앱을 켤 때마다(따로 도는 스레드에서) 이미 있는 우리 바로가기를 지금 경로로 맞추고(refresh), 더 새 exe면 설치본도 바꾼다(sync_installed).
- 여는 방식(open_in)은 settings.open_in: "app"(주소창 없는 앱 창, 기본) | "browser"(브라우저 탭).
- 테스트는 App(..., shortcuts=shortcut.Shortcuts(home, folders={…임시 폴더}))로 실제 바탕화면을 건드리지 않는다.
"""
from __future__ import annotations

import threading

from .. import shortcut
from ..api import ApiError, router

OPEN_IN = ("app", "browser")
NONE = {"supported": False, "desktop": False, "menu": False}


def open_in_of(app) -> str:
    v = (app.store.data.get("settings") or {}).get("open_in")
    return v if v in OPEN_IN else "app"


@router.on_init
def attach(app, options):
    fake = options.get("shortcuts")
    app.shortcuts = fake or shortcut.Shortcuts(app.home)
    app.shortcuts_supported = not app.demo and (fake is not None or shortcut.supported())
    if app.shortcuts_supported and fake is None:
        threading.Thread(target=_at_start, args=(app.shortcuts,), name="shortcut-refresh", daemon=True).start()


def _at_start(shortcuts) -> None:
    for fn in (shortcuts.sync_installed, shortcuts.refresh):
        try:
            fn()
        except (OSError, ValueError):      # 바로가기를 못 고쳐도 앱은 평소처럼 쓴다
            pass


@router.state_section("app")
def app_state(app, ctx):
    """tray = 지금 트레이 아이콘이 떠 있는지, menu_name = 이 OS에서 '시작 메뉴'를 부르는 이름(화면 문구용)."""
    ok = app.shortcuts_supported
    return {"shortcuts": app.shortcuts.status() if ok else dict(NONE), "open_in": open_in_of(app),
            "installed": bool(ok and app.shortcuts.installed()), "tray": bool(getattr(getattr(app, "tray", None), "visible", False)),
            "menu_name": shortcut.LABELS["menu"]}


@router.route("POST", r"/api/app/shortcut")
def set_shortcut(app, body):
    """{"place": "desktop"|"menu", "enabled": bool} → 만들기/지우기 → 새 state. 실패는 400(한국어)."""
    if not app.shortcuts_supported:
        raise ApiError(400, "데모에서는 바로가기를 만들지 않아요. 실제 앱에서 해 주세요" if app.demo
                       else "이 운영체제에서는 바로가기를 만들 수 없어요")
    place, enabled = body.get("place"), body.get("enabled")
    if place not in shortcut.PLACES:
        raise ApiError(400, shortcut.PLACE_HELP)
    if not isinstance(enabled, bool):
        raise ApiError(400, "enabled는 true 또는 false여야 해요")
    try:
        (app.shortcuts.create if enabled else app.shortcuts.remove)(place)
    except ValueError as e:
        raise ApiError(400, str(e)) from None
    except OSError as e:
        why = f"바로가기 파일을 바꾸지 못했어요({e.strerror or type(e).__name__})" if e.errno is not None else str(e)
        raise ApiError(400, why or "바로가기를 바꾸지 못했어요") from None
    return app.state()


@router.route("POST", r"/api/app/open-in")
def set_open_in(app, body):
    """{"mode": "app"|"browser"} → 다음에 앱을 열 때의 모양 → 새 state."""
    mode = body.get("mode")
    if mode not in OPEN_IN:
        raise ApiError(400, "mode는 app(앱 창) 또는 browser(브라우저 탭)여야 해요")
    store = app.store
    with store.locked():
        store.reload_if_changed()
        store.data.setdefault("settings", {})["open_in"] = mode
        store.write()
    return app.state()
