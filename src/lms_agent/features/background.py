"""백그라운드 동기화 설정: 작업 스케줄러 등록 상태와 켜기·끄기. 계약 8장.

실제 등록은 사용자가 설정 화면에서 켤 때만 일어난다. 데모는 등록하지 않는다(supported=false).
테스트는 App(..., scheduler=가짜)로 실제 작업 스케줄러를 건드리지 않는다.
"""
from __future__ import annotations

import subprocess
import threading
import time
from datetime import timedelta

from .. import schedule
from ..api import ApiError, router
from ..config import is_configured
from ..timeutil import now_local, parse_iso

STATUS_TTL = 60.0        # 작업 스케줄러 상태를 다시 묻는 간격(초)
OPEN_SYNC_GAP = 1800.0   # 켜 둔 앱의 자동 동기화: 실패했어도 이보다 자주 하지 않는다(초)


@router.on_init
def attach(app, options):
    app.scheduler = options.get("scheduler") or schedule.Scheduler(app.home)
    app.background_supported = (options.get("scheduler") is not None) or (schedule.supported() and not app.demo)
    # 백그라운드 동기화를 켠 적이 있으면 실행 스크립트를 지금의 파이썬·exe 경로로 다시 쓴다
    # (파이썬을 다시 설치·옮기거나 exe로 바꾸면 예전 경로가 남아 백그라운드 동기화가 조용히 멈추던 문제).
    # 스크립트가 없을 때만 작업 스케줄러를 묻는다 — 앱 켜기를 늦추지 않게 따로
    if app.background_supported and options.get("scheduler") is None:
        if app.scheduler.launcher().exists():
            _repair(app)
        else:
            threading.Thread(target=_repair, args=(app,), name="background-repair", daemon=True).start()


def cached_status(app, key: str, ask):
    """작업 스케줄러에 물은 결과를 잠깐(STATUS_TTL) 기억한다 — 화면이 상태를 읽을 때마다 schtasks를 띄우면 그것이 절반 넘게 걸린다.
    켜기·끄기 뒤에는 forget_status로 지운다. 오류는 기억하지 않는다."""
    box = app.__dict__.setdefault("task_status", {})
    hit = box.get(key)
    if hit is None or time.monotonic() - hit[0] > STATUS_TTL:
        hit = box[key] = (time.monotonic(), ask())
    return hit[1]


def forget_status(app) -> None:
    app.__dict__.pop("task_status", None)


def open_sync_due(app, last_try: float | None, now=None) -> bool:
    """켜 둔 앱이 다시 동기화할 때인지: 마지막 동기화(앱·백그라운드 어느 쪽이든)가 정해 둔 간격보다 오래됐고 지금 도는 중이 아니다."""
    if not is_configured(app.cfg) or app.syncing or app.sync_retrying:
        return False
    if last_try is not None and time.monotonic() - last_try < OPEN_SYNC_GAP:
        return False
    hours = (app.store.data.get("settings") or {}).get("background_hours")
    hours = hours if hours in schedule.INTERVALS else 3
    last = parse_iso(app.store.data.get("last_sync"))
    return last is None or (now or now_local()) - last >= timedelta(hours=hours)


def start_open_sync(app, every: float = 600.0) -> threading.Thread:
    """cli serve만 부른다: 로그인할 때 켜진 앱을 며칠씩 켜 두어도 신규 마감이 앱과 구글 캘린더에 들어오게(계약 30-2)."""
    def loop():
        last_try = None
        while True:
            time.sleep(every)
            try:
                app.store.reload_if_changed()
                if open_sync_due(app, last_try):
                    last_try = time.monotonic()
                    app.do_sync()
            except Exception:   # noqa: BLE001 — Canvas 오류는 sync_error에 남는다. 다음 차례에 다시
                pass

    t = threading.Thread(target=loop, name="open-sync", daemon=True)
    t.start()
    return t


def _repair(app) -> None:
    try:
        if app.scheduler.repair():
            forget_status(app)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass


@router.state_section("background")
def background_state(app, ctx):
    runs = [r for r in (app.store.data.get("runs") or []) if r.get("by") == "background"]
    last = runs[-1] if runs else None
    if not app.background_supported:
        return {"supported": False, "enabled": False, "interval_hours": None, "command": None,
                "last_run": last and last.get("finished_at"), "error": None}
    try:
        st = cached_status(app, "sync", app.scheduler.status)
        err = None
        if st["enabled"] and not app.scheduler.launcher().exists():
            err = "백그라운드 동기화의 실행 스크립트가 없어 돌지 못하고 있어요. 껐다가 다시 켜 주세요"
    except (OSError, ValueError, subprocess.SubprocessError) as e:  # schtasks가 없거나 응답이 이상할 때
        st, err = {"enabled": False, "interval_hours": None}, f"작업 스케줄러를 확인하지 못했습니다: {e}"
    return {"supported": True, "enabled": st["enabled"],
            "interval_hours": st["interval_hours"] or app.store.data["settings"].get("background_hours", 3),
            "command": app.scheduler.command_text(),
            "last_run": last and last.get("finished_at"),
            "error": err or (last and "; ".join(last.get("errors") or [])) or None}


@router.route("POST", r"/api/background")
def set_background(app, body):
    if not app.background_supported:
        raise ApiError(400, "백그라운드 동기화는 Windows에서만 지원합니다(데모에서는 꺼져 있습니다)")
    enabled = bool(body.get("enabled"))
    hours = int(body.get("interval_hours") or app.store.data["settings"].get("background_hours", 3))
    forget_status(app)
    if enabled:
        app.scheduler.enable(hours)  # 잘못된 간격이면 ValueError → 400
        app.store.data["settings"]["background_hours"] = hours
        app.store.save()
    else:
        app.scheduler.disable()
    return app.state()
