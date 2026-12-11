"""설정 파일과 데이터 폴더 위치."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

APP_NAME = "lms-agent"
CONFIG_FILE = "config.json"
STATE_FILE = "state.json"
_READ_TRIES = 5


def data_dir() -> Path:
    """사용자별 데이터 폴더. LMS_AGENT_HOME 환경 변수로 바꿀 수 있다."""
    env = os.environ.get("LMS_AGENT_HOME")
    if env:
        return Path(env)
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / APP_NAME


DOTENV_KEYS: set = set()   # 우리 .env가 환경 변수에 넣은 이름 — AI CLI를 띄울 때 빼고 넘긴다(agent_cli.child_env, 계약 21-2)


def load_dotenv(*paths: Path) -> list[Path]:
    """KEY=VALUE 형식의 .env를 읽어 환경 변수에 넣는다(이미 있는 값은 덮지 않음). 값은 출력하지 않는다."""
    loaded = []
    for p in paths:
        try:
            text = Path(p).read_text("utf-8-sig")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
                DOTENV_KEYS.add(key)
        loaded.append(Path(p))
    return loaded


def app_dir() -> Path | None:
    """앱이 놓인 폴더: exe면 그 exe의 폴더, 소스 폴더에서 돌리면 저장소 맨 위. pip로 설치했으면 None."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    root = Path(__file__).resolve().parents[2]
    return root if (root / "src" / "lms_agent").is_dir() else None


def google_client(saved: dict | None = None) -> tuple[str | None, str | None]:
    """구글 OAuth 클라이언트(데스크톱 앱). 환경 변수 → 현재 폴더·데이터 폴더·앱 폴더의 .env → 연결할 때 저장해 둔 것(saved).
    로그인할 때 작업 스케줄러가 켜면 현재 폴더가 System32라, 현재 폴더만 보면 구글 반영이 조용히 멈춘다(계약 30-1)."""
    here = app_dir()
    load_dotenv(Path.cwd() / ".env", data_dir() / ".env", *([here / ".env"] if here else []))
    cid = os.environ.get("LMS_AGENT_GOOGLE_CLIENT_ID")
    if cid:
        return cid, os.environ.get("LMS_AGENT_GOOGLE_CLIENT_SECRET")
    s = saved if isinstance(saved, dict) else {}
    return s.get("id") or None, s.get("secret") or None


def normalize_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def _read_raw(home: Path, strict: bool = False) -> dict:
    """설정 파일 그대로(비밀값은 암호화된 채). 없거나 깨졌으면 {}. 다른 프로세스가 쓰는 순간이면 잠깐 기다려 다시 읽고,
    그래도 못 읽으면 {} — strict면 OSError(고쳐 쓰려고 읽을 때: 못 읽은 것을 '빈 설정'으로 보고 덮으면 로그인이 지워진다)."""
    for i in range(_READ_TRIES):
        try:
            raw = json.loads((home / CONFIG_FILE).read_text("utf-8"))
            return raw if isinstance(raw, dict) else {}
        except (FileNotFoundError, ValueError):
            return {}
        except OSError:
            if i == _READ_TRIES - 1:
                if strict:
                    raise
                return {}
            time.sleep(0.05)
    return {}


def load_config(home: Path | None = None) -> dict:
    home = home or data_dir()
    cfg = _decrypt_secrets(_read_raw(home))
    if os.environ.get("LMS_AGENT_CANVAS_URL"):
        cfg["canvas_url"] = os.environ["LMS_AGENT_CANVAS_URL"]
    if os.environ.get("LMS_AGENT_TOKEN"):
        cfg["token"] = os.environ["LMS_AGENT_TOKEN"]
    if cfg.get("canvas_url"):
        cfg["canvas_url"] = normalize_url(cfg["canvas_url"])
    return cfg


def _config_lock(home: Path):
    """config.json을 읽고 고쳐 쓰는 동안(앱·백그라운드 동기화가 같은 파일을 쓴다). 몇 밀리초면 끝난다."""
    from .store import file_lock
    return file_lock(home / (CONFIG_FILE + ".lock"), 5.0, 30.0, "설정 파일을 다른 프로그램이 쓰고 있어요. 잠시 뒤 다시 해 주세요")


def save_config(cfg: dict, home: Path | None = None) -> Path:
    home = home or data_dir()
    with _config_lock(home):
        return _write_raw(_encrypt_secrets(cfg), home)


def save_login(cfg: dict, home: Path) -> Path:
    """로그인·로그아웃: google 칸은 파일에 있는 그대로 두고 나머지를 바꾼다(그 사이 백그라운드가 갱신한 구글 토큰을 덮지 않게)."""
    with _config_lock(home):
        raw, new = _read_raw(home, strict=True), _encrypt_secrets(cfg)
        if isinstance(raw.get("google"), dict):
            new = {**new, "google": raw["google"]}
        return _write_raw(new, home)


def read_google(home: Path) -> dict | None:
    """설정 파일의 google 칸(푼 것). 파일·칸이 없거나 풀지 못하면 None."""
    raw = _read_raw(home)
    if not isinstance(raw.get("google"), dict):
        return None
    g = _decrypt_secrets({"google": raw["google"]}).get("google") or {}
    return None if "tokens_enc" in raw["google"] and "tokens" not in g else g


def save_google(google: dict, home: Path) -> Path:
    """설정 파일에서 google 칸만 바꾼다. 앱과 백그라운드 동기화가 같은 파일을 쓰므로, 저마다 들고 있던 설정 전체를 쓰면
    그 사이 로그아웃한 Canvas 토큰을 되살리거나 새 로그인을 덮는다(계약 30-3)."""
    with _config_lock(home):
        raw = _read_raw(home, strict=True)
        raw["google"] = _encrypt_secrets({"google": google})["google"]
        return _write_raw(raw, home)


def _write_raw(raw: dict, home: Path) -> Path:
    from .store import _replace   # Windows에서 다른 프로세스가 잠깐 열고 있으면 다시
    home.mkdir(parents=True, exist_ok=True)
    path = home / CONFIG_FILE
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")   # 동시에 쓰는 쪽과 섞이지 않게
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), "utf-8")
    try:
        os.chmod(tmp, 0o600)  # 암호화를 못 하는 OS에서는 본인만 읽게라도
    except OSError:
        pass
    try:
        _replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return path


# 파일에 저장할 때만 비밀값을 Windows 암호화로 바꾼다. 앱 안의 cfg는 평소처럼 평문 키(token, google.tokens·client)를 쓴다.
_GOOGLE_SECRETS = ("tokens", "client")


def _encrypt_secrets(cfg: dict) -> dict:
    from . import vault
    if not vault.available():
        return cfg
    out = dict(cfg)
    if out.get("token"):
        out["token_enc"] = vault.encrypt_text(out.pop("token"))
    g = out.get("google")
    if isinstance(g, dict):
        g = dict(g)
        for k in _GOOGLE_SECRETS:
            if g.get(k):
                g[k + "_enc"] = vault.encrypt_text(json.dumps(g.pop(k)))
        out["google"] = g
    return out


def _decrypt_secrets(cfg: dict) -> dict:
    from . import vault
    if not isinstance(cfg, dict):
        return {}
    out = dict(cfg)
    try:
        if out.get("token_enc"):
            out["token"] = vault.decrypt_text(out.pop("token_enc"))
        g = out.get("google")
        if isinstance(g, dict):
            g = dict(g)
            for k in _GOOGLE_SECRETS:
                if g.get(k + "_enc"):
                    g[k] = json.loads(vault.decrypt_text(g.pop(k + "_enc")))
            out["google"] = g
    except (OSError, ValueError):  # 다른 PC·계정에서 옮겨 온 설정: 다시 로그인하게 비운다
        out.pop("token_enc", None)
        if isinstance(out.get("google"), dict):
            out["google"] = {k: v for k, v in out["google"].items() if not k.endswith("_enc")}
    return out


def is_configured(cfg: dict) -> bool:
    return bool(cfg.get("canvas_url") and cfg.get("token"))
