"""앱 아이콘 만들기(표준 라이브러리만): 버건디 바탕에 흰 달력과 체크 표시 → src/lms_agent/data/app.ico · app.png · app.icns

    python scripts/make_icon.py

그림을 바꿀 때만 돌린다(결과 파일을 저장소에 넣어 둔다). 좌표는 0~1, 모양은 거리 함수로 그려 크기마다 또렷하다.
고려대학교 캐릭터(web/characters/ku)는 변형할 수 없어 아이콘에 쓰지 않는다(NOTICE.md).
"""
from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "src" / "lms_agent" / "data"
BURGUNDY = (0x90, 0x0A, 0x31)
WHITE = (255, 255, 255)
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def box(x, y, cx, cy, hx, hy, r):
    """둥근 네모까지의 거리(안쪽이 음수)."""
    qx, qy = abs(x - cx) - hx + r, abs(y - cy) - hy + r
    return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - r


def seg(x, y, ax, ay, bx, by, w):
    """굵기 w의 둥근 선까지의 거리."""
    px, py, dx, dy = x - ax, y - ay, bx - ax, by - ay
    t = max(0.0, min(1.0, (px * dx + py * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - dx * t, py - dy * t) - w / 2


def shapes(small: bool):
    """(색, 거리 함수) 목록, 아래부터. 작은 크기는 선을 굵게 하고 고리를 뺀다."""
    w = 0.10 if small else 0.072
    out = [(BURGUNDY, lambda x, y: box(x, y, .5, .5, .5, .5, .22))]
    if small:
        out += [(WHITE, lambda x, y: box(x, y, .5, .52, .33, .31, .07)),
                (BURGUNDY, lambda x, y: box(x, y, .5, .345, .33, .035, 0)),
                (BURGUNDY, lambda x, y: min(seg(x, y, .35, .60, .46, .71, w), seg(x, y, .46, .71, .66, .49, w)))]
    else:
        out += [(WHITE, lambda x, y: box(x, y, .5, .545, .295, .265, .06)),
                (BURGUNDY, lambda x, y: box(x, y, .5, .395, .295, .016, 0)),
                (BURGUNDY, lambda x, y: min(seg(x, y, .36, .20, .36, .315, .105), seg(x, y, .64, .20, .64, .315, .105))),
                (WHITE, lambda x, y: min(seg(x, y, .36, .20, .36, .315, .055), seg(x, y, .64, .20, .64, .315, .055))),
                (BURGUNDY, lambda x, y: min(seg(x, y, .375, .60, .465, .69, w), seg(x, y, .465, .69, .635, .505, w)))]
    return out


def render(n: int) -> bytes:
    """n×n RGBA."""
    layers, out = shapes(n <= 24), bytearray()
    for j in range(n):
        for i in range(n):
            x, y = (i + .5) / n, (j + .5) / n
            r = g = b = a = 0.0
            for (cr, cg, cb), d in layers:
                c = max(0.0, min(1.0, .5 - d(x, y) * n))      # 가장자리 한 픽셀만 부드럽게
                if c:
                    r, g, b = cr * c + r * (1 - c), cg * c + g * (1 - c), cb * c + b * (1 - c)
                    a = c + a * (1 - c)
            out += bytes((round(r / a) if a else 0, round(g / a) if a else 0, round(b / a) if a else 0, round(a * 255)))
    return bytes(out)


def png(n: int, rgba: bytes) -> bytes:
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + rgba[i * n * 4:(i + 1) * n * 4] for i in range(n))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def dib(n: int, rgba: bytes) -> bytes:
    """ico 안의 32비트 비트맵(작은 크기는 PNG보다 이것이 어디서나 잘 읽힌다)."""
    rows = []
    for j in reversed(range(n)):
        row = rgba[j * n * 4:(j + 1) * n * 4]
        rows.append(b"".join(bytes((row[k + 2], row[k + 1], row[k], row[k + 3])) for k in range(0, n * 4, 4)))
    mask = b"\0" * (((n + 31) // 32) * 4 * n)
    return struct.pack("<IiiHHIIiiII", 40, n, n * 2, 1, 32, 0, 0, 0, 0, 0, 0) + b"".join(rows) + mask


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    img = {n: render(n) for n in sorted({*ICO_SIZES, 512})}
    parts = [(n, png(n, img[n]) if n >= 128 else dib(n, img[n])) for n in ICO_SIZES]
    head, body, off = struct.pack("<HHH", 0, 1, len(parts)), b"", 6 + 16 * len(parts)
    for n, data in parts:
        head += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(data), off + len(body))
        body += data
    (OUT / "app.ico").write_bytes(head + body)
    (OUT / "app.png").write_bytes(png(256, img[256]))
    icns = b"".join(k + struct.pack(">I", len(d) + 8) + d for k, d in
                    ((b"ic07", png(128, img[128])), (b"ic08", png(256, img[256])), (b"ic09", png(512, img[512]))))
    (OUT / "app.icns").write_bytes(b"icns" + struct.pack(">I", len(icns) + 8) + icns)
    for f in ("app.ico", "app.png", "app.icns"):
        print(f, (OUT / f).stat().st_size)


if __name__ == "__main__":
    main()
