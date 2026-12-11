"""바뀐 점(계약 19-6): 앱에 든 changelog.json — 건너뛴 버전까지 모두, 최근 목록, 업데이트 상태 칸."""
from lms_agent import __version__, changelog


def test_entries_sorted_and_current_version_listed():
    vs = [e["version"] for e in changelog.entries()]
    assert vs and vs == sorted(vs, key=changelog._key, reverse=True)
    assert __version__ in vs, "새 버전을 낼 때 data/changelog.json에 바뀐 점을 적어 주세요"
    assert all(e["title"] and e["items"] for e in changelog.entries())


def test_between_includes_skipped_versions():
    got = [e["version"] for e in changelog.between("0.7.3", "0.8.2")]
    assert got == ["0.8.2", "0.8.1", "0.8.0"]
    assert changelog.between("0.8.2", "0.8.2") == [] and changelog.between(None, None) == []
    assert [e["version"] for e in changelog.between("v0.8.1", "0.8.2-rc1")] == ["0.8.2"]


def test_recent_is_capped_and_not_newer_than_current():
    got = changelog.recent("0.8.1", n=3)
    assert [e["version"] for e in got] == ["0.8.1", "0.8.0", "0.7.3"]


def test_update_status_has_changes_after_update(tmp_path):
    from lms_agent import updater
    from lms_agent.store import Store
    s = Store(tmp_path / "state.json")
    up = updater.Updater(s, tmp_path, fetch=lambda *a, **k: None)
    up._save({"applied": {"version": __version__, "from": "0.7.3", "at": "2026-11-15T10:00:00+09:00"}})
    st = up.status()
    assert st["updated"]["from"] == "0.7.3" and st["changes"] and st["changes"][0]["version"] == __version__
    assert "0.7.3" not in [e["version"] for e in st["changes"]] and st["changelog"]
    up.dismiss()                                   # 배너를 닫으면 바뀐 점 팝업도 다시 안 뜬다
    assert up.status()["changes"] == [] and up.status()["changelog"]


# ---------------------------------------------------------------- 쓰는 방법이 바뀐 버전의 안내(계약 31-6)

def test_guide_tells_before_and_after():
    e = next(e for e in changelog.entries() if e["version"] == "0.9.0")
    g = e["guide"]
    assert g["id"] == "launch" and g["title"] and "그대로" in g["intro"]
    assert {"켜기", "창을 닫으면", "다시 열기", "완전히 끄기"} <= {r["what"] for r in g["rows"]}
    assert all(r["before"] and r["after"] for r in g["rows"])
    assert all(r.get("plain") for r in g["rows"] if "달력 아이콘" in r["after"])     # 트레이가 없는 OS에서 없는 것을 가리키지 않게
    assert changelog._guide({"rows": [{"what": "x"}]}) is None and changelog._guide("x") is None


def test_people_who_replaced_the_file_themselves_also_see_the_guide(tmp_path):
    """앱 안에서 누르지 않고 exe를 바꿔 넣거나 pip·git으로 올려도 바뀐 점과 안내가 한 번 나온다."""
    import json

    from lms_agent import updater
    from lms_agent.store import Store
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"app_version": "0.8.5", "last_sync": "2026-12-11T10:00:00+09:00", "settings": {}}), "utf-8")   # update 칸이 없는 기록
    s = Store(path)
    up = updater.Updater(s, tmp_path, fetch=lambda *a, **k: None)
    st = up.status()
    assert st["updated"]["from"] == "0.8.5" and any(e["guide"] for e in st["changes"])
    up.dismiss()
    assert up.status()["changes"] == []
    assert updater.Updater(Store(path), tmp_path, fetch=lambda *a, **k: None).status()["changes"] == []   # 다시 켜도 안 나온다


def test_in_app_update_record_is_kept(tmp_path):
    import json

    from lms_agent.store import Store
    path = tmp_path / "state.json"
    applied = {"version": __version__, "from": "0.8.4", "at": "2026-12-11T10:00:00+09:00", "how": "exe"}
    path.write_text(json.dumps({"app_version": "0.8.5", "settings": {}, "update": {"applied": applied}}), "utf-8")
    assert Store(path).data["update"]["applied"] == applied


def test_existing_users_keep_their_browser_tab_until_they_choose(tmp_path):
    import json

    from lms_agent.appwindow import mode_of
    from lms_agent.store import Store
    path = tmp_path / "state.json"

    def mode(**data):
        path.write_text(json.dumps(data), "utf-8")
        return mode_of(Store(path).data["settings"])
    used = {"app_version": "0.8.5", "last_sync": "2026-12-11T10:00:00+09:00"}
    assert mode(**used, settings={"notify": True}) == "browser"
    assert mode(**used, settings={"open_in": "app"}) == "app"                     # 고른 것은 그대로
    assert mode(app_version="0.8.5", settings={}) == "app"                        # 켜 보기만 한 사람
    assert mode_of(Store(tmp_path / "new.json").data["settings"]) == "app"        # 처음 쓰는 사람


def test_release_notes_have_the_guide_and_changes():
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "scripts"))
    try:
        import release_notes
    finally:
        sys.path.pop(0)
    text = release_notes.notes("v" + __version__)
    e = next(e for e in changelog.entries() if e["version"] == __version__)
    assert e["title"] in text and all(x in text for x in e["items"])
    assert "| | 전에는 | 이제는 |" in release_notes.notes("v0.9.0")
    assert "body_path: notes.md" in (root / ".github" / "workflows" / "release.yml").read_text("utf-8")
