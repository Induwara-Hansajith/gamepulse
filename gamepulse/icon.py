"""Generate a crisp neon-red GamePulse multi-resolution .ico using only Python stdlib."""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _pulse_y(nx: float) -> float:
    """Normalized pulse ECG waveform in [-1, 1]."""
    if nx < -0.58 or nx > 0.58:
        return 0.0
    if -0.26 <= nx <= -0.14:
        return -0.24 * math.sin(((nx + 0.26) / 0.12) * math.pi)
    if -0.14 < nx <= -0.02:
        return 0.68 * ((nx + 0.14) / 0.12) - 0.24 * (1 - (nx + 0.14) / 0.12)
    if -0.02 < nx <= 0.10:
        return 0.68 - 1.16 * ((nx + 0.02) / 0.12)
    if 0.10 < nx <= 0.22:
        return -0.48 + 0.48 * ((nx - 0.10) / 0.12)
    if 0.26 <= nx <= 0.44:
        return 0.16 * math.sin(((nx - 0.26) / 0.18) * math.pi)
    return 0.0


def _render_icon_png(size: int = 64) -> bytes:
    raw = bytearray()
    cx = (size - 1) / 2.0
    cy = (size - 1) / 2.0
    radius = size * 0.44
    corner = size * 0.22
    stroke = max(1.3, size * 0.068)

    for y in range(size):
        raw.append(0)
        for x in range(size):
            dx = abs(x - cx) - (radius - corner)
            dy = abs(y - cy) - (radius - corner)
            sdf = math.hypot(max(dx, 0.0), max(dy, 0.0)) + min(max(dx, dy), 0.0) - corner

            alpha = max(0.0, min(1.0, 0.5 - sdf))
            if alpha <= 0.0:
                raw.extend((0, 0, 0, 0))
                continue

            # Deep obsidian-crimson background gradient
            t = y / max(1, size - 1)
            r = int(13 + 22 * (1 - t))
            g = int(6 + 4 * (1 - t))
            b = int(9 + 7 * (1 - t))

            # Neon red outer border
            if -max(1.4, size * 0.032) <= sdf <= 0.4:
                r, g, b = 255, 23, 68

            nx = (x - cx) / (size * 0.5)
            ny = -(y - cy) / (size * 0.5)
            target = _pulse_y(nx)
            dist = abs(ny - target) * (size * 0.5)
            if abs(nx) <= 0.62 and dist <= stroke:
                mix = max(0.0, min(1.0, 1.0 - dist / stroke))
                if nx < 0.02:
                    pr, pg, pb = 255, 23, 68
                else:
                    pr, pg, pb = 255, 92, 119
                r = int(r + (pr - r) * (0.58 + 0.42 * mix))
                g = int(g + (pg - g) * (0.58 + 0.42 * mix))
                b = int(b + (pb - b) * (0.58 + 0.42 * mix))
            elif abs(nx) <= 0.62 and dist <= stroke * 2.2:
                glow = (1.0 - dist / (stroke * 2.2)) * 0.42
                r = min(255, int(r + 255 * glow))
                g = min(255, int(g + 28 * glow))
                b = min(255, int(b + 64 * glow))

            raw.extend((r, g, b, int(round(alpha * 255))))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=9)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def ensure_icon(dest_path: Path, sizes: tuple[int, ...] = (64,)) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    images = [(sz, _render_icon_png(sz)) for sz in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries = bytearray()
    payload = bytearray()
    for sz, png_bytes in images:
        dim = 0 if sz >= 256 else sz
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_bytes), offset))
        payload.extend(png_bytes)
        offset += len(png_bytes)
    dest_path.write_bytes(header + bytes(entries) + bytes(payload))
    return dest_path
