"""앱과 구글 캘린더 사이: 연결(OAuth) · 자동 반영 · 반영 기록 · 다른 일정 가져오기.

- 연결: start(redirect_uri) → 브라우저가 구글 동의 후 redirect_uri로 돌아옴 → finish(query).
  redirect_uri는 앱 서버 주소의 루트(http://127.0.0.1:포트/). 루트에 ?state=&code=가 붙어 오면 콜백으로 처리한다.
- 반영: push()가 승인된 일정(+주간 요약)을 'LMS 마감' 캘린더와 맞춘다. gcal.sync는 바뀐 것만 쓴다.
- 근거: 구글이 돌려준 일정 id·updated·링크를 store.data["gcal"]에 남긴다 → 화면의 근거 사슬 마지막 고리.
- 다른 일정 보기(계약 23장): start(read=True)로 읽기 권한만 증분 동의, fetch()/fetch_soon()이 gevents.fetch로 가져온다.
  허용 여부는 토큰의 scope(read_granted) — 구글이 403으로 거절하면 다시 동의할 때까지 허용 안 됨으로 본다(google.read_denied).
- 앱(로그인할 때 저절로 켜짐)과 백그라운드 동기화가 같은 config.json을 쓴다: google 칸만 바꿔 저장하고(config.save_google),
  쓰기 전에 다른 프로세스가 바꾼 것을 따라간다(follow_disk). 클라이언트는 토큰을 받은 것을 같이 저장해 둔다(계약 30장).
토큰·클라이언트 비밀값은 config.json(google.tokens·client)에만 저장하고 화면·로그에 내보내지 않는다.
"""
from __future__ import annotations

import copy
import threading
import time
from pathlib import Path

from . import core
from . import gevents
from .config import read_google, save_google
from .gcal import _RATE_REASONS, GoogleCalendar, GoogleError, OAuthFlow, deadline_window, read_granted, revoke
from .ics import event_description
from .store import file_lock
from .timeutil import iso, now_local, parse_iso

RETRY = (60, 300, 900, 1800, 3600)   # 반영이 인터넷·구글 서버 문제로 실패하면 이만큼 뒤 다시(초). 다 쓰면 마지막 간격으로 계속
PUSH_WAIT, PUSH_STALE = 60.0, 600.0   # 다른 프로세스의 반영을 기다리는 시간 · 이보다 오래된 잠금은 죽은 것으로 본다(초)
CLIENT_MISSING = "구글 연결 정보(클라이언트 ID)를 찾지 못해 반영이 멈췄어요"


def desired_events(store) -> list[dict]:
    """구글에 있어야 할 일정: 캘린더 파일과 같은 대상 + (설정이 켜져 있으면) 주간 요약."""
    from .ics import event_summary

    items, summaries = core.calendar_payload(store)  # .ics와 같은 대상
    out = []
    for it in items:
        due = parse_iso(it.get("due"))
        if not due:
            continue
        start, end = deadline_window(due)
        it = {**it, "course_name": it.get("course_short") or it.get("course_name")}
        out.append({"lms_id": it["id"], "summary": event_summary(it), "description": event_description(it),
                    "start": start, "end": end, "url": it.get("url"), "reminders": [1440, 180]})
    for s in summaries:   # 주간 요약·확인 알림(알림 없음)과 공부 블록(길이 있음, 30분 전 알림 — 계약 22-5)
        out.append({"lms_id": s["uid"].split("@")[0], "summary": s["summary"], "description": s["description"],
                    "start": s["start"], "end": s["end"], "url": s.get("url") or None,
                    "reminders": list(s.get("reminders") or [])})
    return out


def desired_counts(store) -> dict:
    """구글에 있어야 할 일정 수(계약 13-5): {"deadlines": 마감, "summaries": 주간 요약·확인 알림} — desired_events와 같은 대상.
    공부 블록(계약 22-5)이 있으면 "study": 블록 수가 더 붙는다(합 = desired_events 수)."""
    items, summaries = core.calendar_payload(store)
    study = sum(1 for s in summaries if s.get("kind") == "study")
    out = {"deadlines": sum(1 for it in items if parse_iso(it.get("due"))), "summaries": len(summaries) - study}
    if study:
        out["study"] = study
    return out


def never_synced(store) -> bool:
    """한 번도 동기화하지 않은 빈 상태(첫 실행·기록을 지움·state.json이 초기화됨). 이때 맞추면 구글의 일정이 모두 지워진다."""
    return store.data.get("cache") is None and not store.data.get("items")


def past_and_gone(store, now=None):
    """gcal.sync의 spare: 앱에서 항목 자체가 사라진 지난 마감은 구글에 남긴다(학기가 끝나면 Canvas가 그 과목을 더 주지 않는다).
    사용자가 제외·숨긴 것은 항목이 남아 있으므로 지금처럼 지운다. 주간 요약·확인 알림·공부 블록은 남기지 않는다."""
    ids = {str(it.get("id")) for it in store.data.get("items") or []}
    now = now or now_local()

    def spare(lms_id: str, ev: dict) -> bool:
        if lms_id in ids or lms_id.startswith(("week-", "review-", "study-")):
            return False
        end = parse_iso(str((ev.get("end") or {}).get("dateTime") or ""))
        return end is not None and end < now
    return spare


def _temporary(e: GoogleError) -> bool:
    """잠시 뒤 다시 하면 될 실패인지: 인터넷 없음(status 없음)·요청 많음·구글 서버 오류."""
    return e.status is None or e.status == 429 or e.status >= 500 or e.reason in _RATE_REASONS


class GoogleLink:
    def __init__(self, cfg: dict, home: Path, client: tuple[str | None, str | None],
                 urls: dict | None = None, save=None, retry: tuple = RETRY):
        self.cfg = cfg
        self.home = home
        self.client_id, self.client_secret = client
        self.urls = urls or {}
        self._save = save or self._save_disk
        self._seen = read_google(home)         # 마지막으로 읽거나 쓴 파일의 google 칸(다른 프로세스가 바꿨는지 가린다)
        self.cfg_lock = threading.RLock()      # google 칸을 읽고 바꿔 저장하는 동안(반영·가져오기·연결이 따로 돈다)
        self.flow: OAuthFlow | None = None
        self.lock = threading.Lock()
        self.push_lock = threading.Lock()      # 반영은 한 번에 하나(앱 안) — 다른 프로세스와는 google.lock 파일로
        self.pushing = False
        self.again = False
        self.error: str | None = None
        self.retry = tuple(retry)
        self.retry_n = 0
        self.retry_timer: threading.Timer | None = None
        # 다른 일정 가져오기(계약 23-2): 백그라운드 한 번에 하나, 도중에 또 부르면 끝난 뒤 한 번 더
        self.fetching = False
        self.fetch_again = False
        self.fetch_started: float | None = None   # 마지막 가져오기 시작(time.monotonic) — 동기화 뒤·15분마다 가져오기의 최소 간격

    # ------------------------------------------------------------ 설정의 google 칸

    def _g(self) -> dict:
        return self.cfg.get("google") or {}

    def _change(self, drop: tuple = (), **values) -> None:
        """google 칸에서 drop을 빼고 values를 넣어 저장한다."""
        with self.cfg_lock:
            self.cfg["google"] = {**{k: v for k, v in self._g().items() if k not in drop}, **values}
            self._save()

    def follow_disk(self) -> None:
        """다른 프로세스(백그라운드 동기화·앱)가 바꿔 저장한 google 칸을 따라간다: 만든 캘린더 id, 갱신한 토큰, 다시 연결한 것."""
        with self.cfg_lock:
            disk = read_google(self.home)
            if disk is not None and disk != self._seen:
                self._seen = disk
                self.cfg["google"] = copy.deepcopy(disk)

    def _save_disk(self) -> None:
        save_google(self._g(), self.home)
        self._seen = copy.deepcopy(self._g())

    def remember_client(self) -> None:
        """연결돼 있는데 클라이언트를 저장해 둔 적이 없으면 지금 것을 저장한다 — .env를 못 찾는 곳에서 켜져도 반영되게."""
        if self.available and self.connected and not self._saved_client():
            try:
                self._change(client={"id": self.client_id, "secret": self.client_secret})
            except OSError:
                pass

    def _saved_client(self) -> dict:
        c = self._g().get("client")
        return c if isinstance(c, dict) and c.get("id") else {}

    def _token_client(self) -> tuple[str | None, str | None]:
        """토큰을 갱신할 클라이언트: 토큰은 그것을 준 클라이언트로만 갱신된다. id가 같으면 .env 쪽(비밀값을 바꿨을 수 있다)."""
        c = self._saved_client()
        if c and c["id"] != self.client_id:
            return c["id"], c.get("secret")
        return self.client_id, self.client_secret

    # ------------------------------------------------------------ 상태

    @property
    def available(self) -> bool:
        return bool(self.client_id) and not str(self.client_id).startswith("AIza")

    @property
    def connected(self) -> bool:
        return bool(self._g().get("tokens"))

    @property
    def problem(self) -> str | None:
        """반영이 멈춘 까닭: "client_missing"(연결돼 있는데 클라이언트를 못 찾음) | "lost"(구글이 연결을 끊음) | None."""
        if self.connected:
            return None if self.available else "client_missing"
        return "lost" if self._g().get("lost_at") else None

    @property
    def blocked(self) -> str | None:
        """멈춘 까닭과 할 일(한국어 한 줄). 문제가 없으면 None — 처음부터 연결하지 않은 것은 여기서 다루지 않는다."""
        return {"client_missing": CLIENT_MISSING + ". 설정 → 구글 캘린더의 안내를 봐 주세요",
                "lost": "구글이 연결을 끊었어요. 설정 → 구글 캘린더에서 다시 연결해 주세요"}.get(self.problem)

    @property
    def read_granted(self) -> bool:
        """토큰에 다른 일정 읽기 권한(목록·일정)이 둘 다 있고, 구글이 그 뒤로 403으로 거절하지 않았음(계약 23-1)."""
        g = self.cfg.get("google") or {}
        return bool(self.connected and read_granted((g.get("tokens") or {}).get("scope"))
                    and not g.get("read_denied"))

    @property
    def flow_purpose(self) -> str | None:
        """진행 중인 동의의 목적: "read"(다른 일정 보기) | "connect" | None."""
        return None if self.flow is None else ("read" if self.flow.read else "connect")

    def status(self, store) -> dict:
        g = store.data.get("gcal") or {}
        return {"available": self.available, "connected": self.connected, "pushing": self.pushing,
                "retrying": self.retrying, "problem": self.problem, "lost_at": self._g().get("lost_at") if not self.connected else None,
                "error": self.error, "last_push": g.get("at"),
                "last_result": {k: g.get(k) for k in ("created", "updated", "deleted", "unchanged")} if g else None,
                "desired": desired_counts(store), "calendar_link": None,
                "read": gevents.read_state(self, store)}

    # ------------------------------------------------------------ 연결

    def start(self, redirect_uri: str, read: bool = False) -> str:
        """동의 화면 주소. read=True면 연결된 상태에서 읽기 권한만 더 묻는다(증분 동의, 계약 23-1)."""
        if not self.available:
            raise GoogleError("구글 연결용 클라이언트 ID가 없습니다(.env의 LMS_AGENT_GOOGLE_CLIENT_ID)")
        if read and not self.connected:
            raise GoogleError(gevents.NOT_CONNECTED)
        self.flow = OAuthFlow(self.client_id, redirect_uri, client_secret=self.client_secret,
                              **{k: self.urls[k] for k in ("auth_url", "token_url") if k in self.urls})
        return self.flow.authorization_url(read=read)

    def finish(self, query: dict) -> dict:
        """동의에서 돌아옴 → {"purpose": "connect"|"read", "read_granted": bool}. 실패는 GoogleError(한국어).
        읽기 동의가 실패·취소돼도 지금의 쓰기 연결(토큰)은 그대로 둔다."""
        purpose = self.flow_purpose or "connect"
        if query.get("error"):
            self.flow = None
            if purpose == "read":
                raise GoogleError("다른 일정 보기 권한 요청이 취소됐어요(구글 캘린더 반영은 그대로예요)"
                                  if query["error"] == "access_denied" else "구글이 다른 일정 보기 권한을 거절했어요")
            raise GoogleError("구글 연결이 취소됐습니다" if query["error"] == "access_denied"
                              else "구글이 연결을 거절했습니다")
        if not self.flow:
            raise GoogleError("연결을 다시 시작하세요(앱을 다시 켰다면 처음부터)")
        old = self._g().get("tokens") if purpose == "read" else None
        tokens = self.flow.exchange(query.get("code", ""), query.get("state", ""), old=old)
        self.flow = None
        self.follow_disk()
        # 다시 동의했다 — 예전 거절·끊김 표시는 지운다. 토큰을 준 클라이언트도 같이 저장한다
        self._change(drop=("read_denied", "lost_at"), tokens=tokens,
                     client={"id": self.client_id, "secret": self.client_secret})
        self.error = None
        return {"purpose": purpose, "read_granted": self.read_granted}

    def disconnect(self, store=None) -> None:
        """토큰 폐기·삭제(구글 캘린더의 일정은 남김). store를 주면 가져온 다른 일정과 '다른 일정 보기' 설정도 지운다(계약 23-1)."""
        self.follow_disk()
        t = self._g().get("tokens") or {}
        tok = t.get("refresh_token") or t.get("access_token")
        self._change(drop=("tokens", "read_denied", "lost_at"))
        self._cancel_retry()
        if tok:
            revoke(tok, **({"revoke_url": self.urls["revoke_url"]} if "revoke_url" in self.urls else {}))
        if store is not None:
            self._wipe_events(store, everything=True)

    def _set_tokens(self, old: str, tokens: dict) -> None:
        """갱신한 토큰 저장. 그 사이 연결을 해제했거나 다시 연결했으면(갱신 토큰이 old가 아님) 버린다."""
        with self.cfg_lock:
            self.follow_disk()
            if (self._g().get("tokens") or {}).get("refresh_token") == old:
                self._change(tokens=tokens)

    def calendar(self) -> GoogleCalendar:
        """지금 토큰으로 만든 API 클라이언트(갱신한 토큰은 config에 저장된다). 연결이 없으면 GoogleError 401."""
        self.follow_disk()
        tokens = self._g().get("tokens")
        base = [(tokens or {}).get("refresh_token")]

        def keep(new: dict) -> None:
            self._set_tokens(base[0], new)
            base[0] = new.get("refresh_token")       # 구글이 갱신 토큰을 바꿔 주면 다음부터는 그것

        cid, secret = self._token_client()
        return GoogleCalendar(tokens, cid, client_secret=secret, on_tokens=keep,
                              **{k: self.urls[k] for k in ("api_base", "token_url") if k in self.urls})

    def drop_tokens(self, store=None, used: GoogleCalendar | None = None) -> None:
        """구글이 연결을 끊었다(401·invalid_grant): 토큰을 지우고 끊긴 때를 남긴다(앱을 다시 켜도 안내하게). store를 주면 가져온
        다른 일정도 지운다(설정은 남김). used를 주면 그 클라이언트가 쓰던 연결일 때만 — 그 사이 다시 연결했으면 그대로 둔다."""
        with self.cfg_lock:
            self.follow_disk()
            now = (self._g().get("tokens") or {}).get("refresh_token")
            if used is not None and now != used.refresh_token:
                return
            if now:
                self._change(drop=("tokens", "read_denied"), lost_at=iso(now_local()))
        if store is not None:
            self._wipe_events(store)

    def mark_read_denied(self) -> None:
        """구글이 읽기를 403으로 거절했다 → 다시 동의할 때까지 read_granted false."""
        self._change(read_denied=True)

    @staticmethod
    def _wipe_events(store, everything: bool = False) -> None:
        try:
            with store.locked():
                store.reload_if_changed()
                gevents.wipe(store, everything=everything)
                store.write()
        except (OSError, TimeoutError):
            gevents.wipe(store, everything=everything)   # 파일은 다음 저장 때(메모리에서는 이미 지움)

    # ------------------------------------------------------------ 반영

    def push(self, store) -> dict | None:
        """지금 상태를 구글에 맞춘다. 연결 안 됐거나 아직 동기화한 적이 없으면 None.
        앱과 백그라운드 동기화가 함께 올리면 캘린더·일정이 두 개씩 생기므로 한 번에 하나만 한다(기다리다 안 되면 TimeoutError)."""
        if not (self.available and self.connected) or never_synced(store):
            return None
        with self.push_lock, file_lock(self.home / "google.lock", PUSH_WAIT, PUSH_STALE,
                                       "다른 곳에서 구글 캘린더에 반영하는 중이에요. 잠시 뒤 다시 해 주세요"):
            return self._push(store)

    def _push(self, store) -> dict:
        cal = None
        try:
            cal = self.calendar()
            known = self._g().get("calendar_id")
            cal_id = cal.ensure_calendar(known)
            if cal_id != known:
                self._change(calendar_id=cal_id)
            r = cal.sync(cal_id, desired_events(store), spare=past_and_gone(store))
        except GoogleError as e:
            self.error = str(e)
            if e.status == 401 and "다시 연결" in str(e):
                self.drop_tokens(store, used=cal)   # 연결이 끊김 — 가져온 다른 일정도 지운다(계약 23-1)
            raise
        self.error = "; ".join(r["errors"][:3]) or None
        done = {"at": iso(now_local()), **{k: r[k] for k in ("created", "updated", "deleted", "unchanged")},
                "errors": r["errors"], "events": r["events"]}
        # 올리는 몇 초 사이에 다른 프로세스(앱에서 승인·백그라운드 동기화)가 저장했을 수 있다 → 다시 읽고 이 칸만 바꿔 쓴다
        try:
            with store.locked():
                store.reload_if_changed()
                store.data["gcal"] = done
                store.write()
        except OSError:                        # 잠금 시간 초과 포함 — 구글에는 이미 들어갔다. 다음 저장 때 파일에 남는다
            store.data["gcal"] = done
        return r

    def push_soon(self, store) -> None:
        """백그라운드로 반영. 반영 중에 또 바뀌면 끝난 뒤 한 번 더 한다. 인터넷·구글 서버 문제로 실패하면 잠시 뒤 다시(RETRY)."""
        if not (self.available and self.connected):
            return
        self._cancel_retry()
        self._push_thread(store)

    def _push_thread(self, store) -> None:
        with self.lock:
            if self.pushing:
                self.again = True
                return
            self.pushing = True

        def run():
            while True:
                retry = False
                try:
                    r = self.push(store)
                    retry = bool(r and r["errors"]) and self.retry_n < len(self.retry)   # 일부만 올라감: 몇 번만
                except GoogleError as e:
                    retry = _temporary(e)     # 문구는 self.error에 남았다
                except OSError:
                    retry = True
                except Exception as e:        # noqa: BLE001 — 예상 못 한 문제로 '반영하는 중'에 멈춰 있지 않게
                    self.error = f"구글 캘린더에 반영하다 문제가 생겼어요({type(e).__name__})"
                with self.lock:
                    if self.again:
                        self.again = False
                        continue
                    self.pushing = False
                    if retry:
                        self._retry_later(store)
                    else:
                        self.retry_n = 0
                    return

        threading.Thread(target=run, name="gcal-push", daemon=True).start()

    def _retry_later(self, store) -> None:
        """self.lock을 잡고 부른다."""
        if not self.retry:
            return
        delay = self.retry[min(self.retry_n, len(self.retry) - 1)]
        self.retry_n += 1

        def again():
            if self.available and self.connected:
                self._push_thread(store)
        self.retry_timer = threading.Timer(delay, again)
        self.retry_timer.daemon = True
        self.retry_timer.start()

    @property
    def retrying(self) -> bool:
        """실패한 반영을 잠시 뒤 다시 하려고 기다리는 중."""
        return self.retry_timer is not None and self.retry_timer.is_alive()

    def _cancel_retry(self) -> None:
        with self.lock:
            if self.retry_timer is not None:
                self.retry_timer.cancel()
                self.retry_timer = None
            self.retry_n = 0

    # ------------------------------------------------------------ 다른 일정 가져오기(계약 23-2)

    def fetch(self, store) -> dict:
        """지금 가져온다(이 스레드에서). gevents.fetch 참고."""
        return gevents.fetch(self, store)

    def fetch_soon(self, store, min_gap: float = 0) -> bool:
        """백그라운드로 가져온다(켜져 있고 연결·허용됐을 때만). 가져오는 중에 또 부르면 끝난 뒤 한 번 더.
        min_gap(초)을 주면 마지막 가져오기를 시작한 지 그만큼 지나지 않았거나 가져오는 중이면 건너뛴다(동기화 뒤·15분마다).
        시작했거나 예약했으면 True."""
        if not (self.available and self.read_granted and gevents.enabled(store)):
            return False
        with self.lock:
            if min_gap and (self.fetching or (self.fetch_started is not None
                                                and time.monotonic() - self.fetch_started < min_gap)):
                return False
            if self.fetching:
                self.fetch_again = True
                return True
            self.fetching = True
            self.fetch_started = time.monotonic()

        def run():
            while True:
                ok = False
                try:
                    ok = bool(gevents.fetch(self, store).get("ok"))
                except Exception:   # noqa: BLE001 — 가져오기 실패가 앱을 멈추게 하지 않는다(오류는 read.error에)
                    pass
                with self.lock:
                    if not ok:
                        self.fetch_started = None   # 실패한 것은 최소 간격에 세지 않는다(다음 동기화 뒤에 바로 다시)
                    if not self.fetch_again:
                        self.fetching = False
                        return
                    self.fetch_again = False
                    self.fetch_started = time.monotonic()

        threading.Thread(target=run, name="gcal-read", daemon=True).start()
        return True
