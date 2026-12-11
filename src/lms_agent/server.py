"""내 PC에서만 열리는 화면 서버(127.0.0.1).

여기는 보안 검사(Host, 세션 값, 본문 크기)와 HTTP만 맡는다. 실제 API는 features/ 의 기능 모듈이
api.router에 등록한다(api.py 맨 위 예시). 계약: docs/CONTRACTS.md.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import secrets
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__, core
from .api import ApiError, Response, StateContext, router
from .canvas import Canvas, CanvasError
from .config import is_configured, load_config
from .features import load_all
from .store import Store

MAX_BODY = 200_000
DRAIN_MAX = 32_000_000   # 거절할 때 비울 본문의 상한(성적 파일 가져오기 한도보다 조금 크게)

load_all()


class App:
    """앱 하나의 상태. 기능 모듈이 on_init으로 서비스(예: app.google)를 붙인다."""

    def __init__(self, store: Store, home: Path, cfg: dict | None = None, demo: bool = False, **options):
        self.store = store
        self.home = home
        self.cfg = cfg if cfg is not None else load_config(home)
        self.demo = demo
        self.options = options        # 예: google=(id, secret), google_urls={…} (데모·테스트용 가짜 구글)
        self.token = secrets.token_urlsafe(24)
        self.port: int | None = None  # start_server가 채운다
        self.lock = threading.Lock()
        self.syncing = False
        self.sync_error: str | None = None
        self.sync_retrying = False    # 켤 때 동기화가 실패해 잠시 뒤 다시 하려고 기다리는 중(화면이 천천히 다시 읽는다)
        self.tray = None              # 트레이 아이콘(Windows, 콘솔이 없을 때만 — 계약 31-3)
        self.stopping = False         # 끄거나 다시 켜는 중(그 일을 하는 스레드가 프로세스를 끝낸다)
        self.session_gen = 0          # 로그인·로그아웃마다 1씩: 그 전에 시작한 동기화는 저장하지 않는다
        for hook in router.init_hooks:
            hook(self, options)

    def canvas(self) -> Canvas:
        return Canvas(self.cfg["canvas_url"], self.cfg["token"])

    def state(self) -> dict:
        ctx = StateContext(self)
        out: dict = {}
        for key, fn in router.sections:
            value = fn(self, ctx)
            if key is None:
                out.update(value)
            else:
                out[key] = value
        return out

    def emit(self, event: str, **kw) -> None:
        for fn in router.listeners.get(event, []):
            fn(self, **kw)

    def do_sync(self, full: bool = False) -> dict:
        if not is_configured(self.cfg):
            raise ValueError("먼저 Canvas 주소와 토큰을 설정하세요")
        with self.lock:
            self.syncing = True
            gen = self.session_gen
            try:
                if not is_configured(self.cfg):  # 잠금을 기다리는 사이 로그아웃됐다
                    return {}
                opts = core.sync_options(self.store, demo_home=self.home if self.demo else None)
                report = core.sync(self.canvas(), self.store, full=full,
                                   still_valid=lambda: self.session_gen == gen and is_configured(self.cfg),
                                   ai_runner=getattr(self, "ai_runner", None),
                                   ai_command=getattr(self, "ai_command", None), **opts)
                self.sync_error = None
            except core.SyncCancelled:
                return {}
            except CanvasError as e:
                self.sync_error = str(e)
                raise
            finally:
                self.syncing = False
        self.emit("changed")
        return report

    def sync_in_background(self, retry: tuple = ()) -> threading.Thread | None:
        """앱을 켤 때 부른다. 화면은 state.syncing이 true인 동안 상태를 다시 물어 본다.
        retry(초)를 주면 인터넷·서버 문제로 실패했을 때 그만큼 뒤 다시 한다 — 로그인하자마자 켜지면 아직 인터넷이 없을 수 있다(계약 30-2)."""
        if not is_configured(self.cfg):
            return None

        def run():
            try:
                attempts()
            finally:
                self.sync_retrying = False

        def attempts():
            for i, delay in enumerate((*retry, None)):
                gen, before = self.session_gen, self.store.data.get("last_sync")
                try:
                    self.do_sync()
                    return
                except CanvasError as e:   # sync_error에 남았다. 화면이 보여 준다
                    if i == 0:
                        self.emit("sync_failed")
                    if not (e.status is None or e.status == 429 or e.status >= 500):
                        return             # 토큰이 틀린 것 같은 문제는 다시 해도 같다
                except ValueError:         # 그 사이 로그아웃했다
                    self.syncing = False
                    return
                except OSError:            # 다른 프로세스가 저장 중(잠금 시간 초과) 등
                    pass
                if delay is None:
                    return
                self.sync_retrying = True
                time.sleep(delay)
                self.sync_retrying = False
                if self.session_gen != gen or not is_configured(self.cfg):
                    return                 # 그 사이 로그아웃했거나 다시 로그인했다(로그인은 스스로 동기화한다)
                if self.store.data.get("last_sync") != before:
                    return                 # 사용자가 직접 눌렀거나 백그라운드 동기화가 먼저 했다

        self.syncing = True  # 스레드가 잠금을 잡기 전에 화면이 먼저 물어봐도 '동기화 중'으로 보이게
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "lms-agent"

        def log_message(self, *args):  # 터미널을 조용히 둔다
            pass

        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _error(self, code: int, msg: str) -> None:
            self._drain()
            self._send(code, json.dumps({"error": msg}, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _drain(self) -> None:
            """읽지 않은 요청 본문을 비운다. 거절(403 등)하고 본문을 남긴 채 닫으면 Windows에서 보내던 쪽이
            응답 대신 '연결이 끊김(10053)'을 볼 수 있다. 너무 큰 본문은 읽지 않는다."""
            if getattr(self, "_body_read", True):
                return
            self._body_read = True
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return
            # 한도를 조금 넘은 본문(예: 다른 경로로 보낸 큰 요청)도 비워야 거절 응답이 그대로 간다 — 아주 큰 것만 읽지 않고 닫는다
            if 0 < n <= DRAIN_MAX:
                left = n
                while left > 0:
                    chunk = self.rfile.read(min(left, 65536))
                    if not chunk:
                        break
                    left -= len(chunk)

        def _host_ok(self) -> bool:
            # DNS 리바인딩 막기: 다른 이름으로 들어온 요청은 받지 않는다
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")

        def _token_ok(self) -> bool:
            return secrets.compare_digest(self.headers.get("X-LMS-Agent") or "", app.token)

        def _body(self, limit: int = MAX_BODY) -> dict:
            """요청 본문(JSON). 경로 처리기가 max_body를 가지면 그만큼까지(성적 파일 가져오기 — 계약 29-1), 아니면 MAX_BODY.
            세션 값 검사를 지난 뒤에만 읽는다(_dispatch)."""
            n = int(self.headers.get("Content-Length") or 0)
            if n > limit:
                raise ValueError("요청이 너무 큽니다")
            self._body_read = True
            data = json.loads((self.rfile.read(n) if n else b"{}").decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError("JSON 객체가 필요합니다")
            return data

        def _dispatch(self, method: str) -> None:
            self._body_read = method == "GET"
            if not self._host_ok():
                return self._error(403, "허용되지 않은 호스트입니다")
            parsed = urlparse(self.path)
            body = {k: v[0] for k, v in parse_qs(parsed.query).items()} if method == "GET" else None
            try:
                app.store.reload_if_changed()  # 백그라운드 동기화가 저장했으면 따라간다
                for route, groups in router.match(method, parsed.path):
                    if route.auth and not self._token_ok():
                        return self._error(403, "화면을 새로 고침하세요(세션 값이 맞지 않습니다)")
                    if body is None:
                        body = self._body(int(getattr(route.handler, "max_body", MAX_BODY) or MAX_BODY))
                    result = route.handler(app, body, **groups)
                    if result is None:  # 이 경로가 맡지 않음 → 다음 후보
                        continue
                    if isinstance(result, Response):
                        return self._send(result.status, result.body, result.ctype, result.headers)
                    return self._send(200, json.dumps(result, ensure_ascii=False).encode("utf-8"),
                                      "application/json; charset=utf-8")
                return self._error(404, "없는 경로입니다")
            except ApiError as e:
                return self._error(e.status, str(e))
            except (ValueError, json.JSONDecodeError) as e:
                return self._error(400, str(e))
            except ConnectionError:          # 화면이 먼저 닫혔다
                return None
            except TimeoutError as e:        # 다른 프로세스가 저장 중 — 응답 없이 끊지 않고 이유를 알린다(계약 30-6)
                return self._error(409, str(e) or "다른 동기화가 저장 중이에요. 잠시 뒤 다시 눌러 주세요")
            except OSError as e:
                return self._error(500, f"파일을 읽거나 쓰지 못했어요({e.strerror or type(e).__name__}). 잠시 뒤 다시 해 주세요")

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

    return Handler


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # Windows의 SO_REUSEADDR은 이미 다른 앱이 듣고 있는 포트에도 겹쳐 붙게 한다(요청은 먼저 붙은 쪽만 받는다) → 켜지 않는다
    allow_reuse_address = os.name != "nt"


def home_key(home: Path) -> str:
    """데이터 폴더를 가리는 값(경로를 드러내지 않게 해시). 이미 켜진 앱이 같은 폴더를 쓰는지 볼 때만 쓴다."""
    return hashlib.sha256(os.path.normcase(str(Path(home).resolve())).encode("utf-8")).hexdigest()[:16]


def ping(home: Path, port: int, timeout: float = 3.0) -> dict | None:
    """이 포트에 같은 데이터 폴더로 켜진 우리 앱이 있으면 {"app", "version", "home"}, 아니면 None(계약 30-6·31-1)."""
    if port == 0:
        return None
    try:                                 # 비어 있으면 바로 안다(닫힌 포트에 접속해 보면 Windows는 2초쯤 걸린다)
        _Server(("127.0.0.1", port), BaseHTTPRequestHandler).server_close()
        return None
    except OSError:
        pass
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/ping", timeout=timeout) as r:
            d = json.loads(r.read(2000).decode("utf-8"))
    except (OSError, ValueError, http.client.HTTPException):
        return None
    return d if isinstance(d, dict) and d.get("app") == "lms-agent" and d.get("home") == home_key(home) else None


def already_running(home: Path, port: int, timeout: float = 3.0) -> bool:
    """이 포트에 같은 데이터 폴더·같은 버전의 우리 앱이 켜져 있는지(로그인할 때 창 없이 켜진 앱)."""
    d = ping(home, port, timeout)
    return d is not None and d.get("version") == __version__


def start_server(app: App, port: int = 8765) -> ThreadingHTTPServer:
    """port가 쓰이고 있으면 다음 번호를 시도한다. port=0이면 아무 빈 포트."""
    last = None
    for p in ([0] if port == 0 else range(port, port + 20)):
        try:
            httpd = _Server(("127.0.0.1", p), make_handler(app))
            app.port = httpd.server_address[1]
            app.httpd = httpd         # 업데이트 뒤 다시 켤 때 포트를 비우려고(features/update.py)
            return httpd
        except OSError as e:
            last = e
    raise OSError(f"빈 포트를 찾지 못했습니다: {last}")


def serve_in_thread(httpd: ThreadingHTTPServer) -> threading.Thread:
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return t
