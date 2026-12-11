"""GitHub 릴리스 본문: data/changelog.json의 그 버전 바뀐 점 + 쓰는 방법 안내(표) + 받는 법.

    python scripts/release_notes.py v0.9.0 > notes.md

앱의 '새 버전이 나왔어요 · 바뀐 점 보기'가 이 페이지를 연다 — 업데이트하기 전에 무엇이 달라지는지 알 수 있게.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def notes(version: str) -> str:
    v = version.lstrip("v")
    data = json.loads((ROOT / "src" / "lms_agent" / "data" / "changelog.json").read_text("utf-8"))
    e = next((x for x in data if x["version"] == v), None)
    if e is None:
        raise SystemExit(f"data/changelog.json에 {v}의 바뀐 점이 없습니다")
    out = [f"## {e['title']}", ""]
    g = e.get("guide")
    if g:
        out += [f"### {g['title']}", "", g["intro"], "", "| | 전에는 | 이제는 |", "|---|---|---|"]
        out += [f"| **{r['what']}** | {r.get('before', '')} | {r['after']} |" for r in g["rows"]]
        out += ["", "업데이트하면 앱이 같은 내용을 한 번 보여 주고, 그 자리에서 고를 수 있어요.", ""]
    out += ["### 바뀐 점", ""] + [f"- {x}" for x in e["items"]]
    out += ["", "### 받는 법", "",
            "- **이미 쓰고 있다면**: 앱 위쪽의 [지금 업데이트]를 누르세요. 기록은 먼저 백업해요.",
            "- **처음이라면**: Windows는 `lms-agent-windows.exe`를 받아 더블클릭하세요. ‘Windows의 PC 보호’가 뜨면 추가 정보 → 실행을 누르세요(서명하지 않은 앱이라 나와요. `SHA256SUMS.txt`로 파일을 확인할 수 있어요)."]
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(notes(sys.argv[1]), end="")
