"""Offline contact sheets. Keep the exact PNG bytes so a sheet survives capture retention."""

import base64
from collections import deque
import hashlib
from html import escape
import os
from pathlib import Path
import struct
import zlib

from . import play_assets, playtest, play_video


MAX_INPUT = 64 * 1024 * 1024
MAX_PNG = 20 * 1024 * 1024
MAX_IMAGES = 100
_PNG_DEPTHS = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}

_PAGE = """<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>StudioWorkflow capture sheet</title>
<style>
body{background:#12151a;color:#f3f6fc;font:15px system-ui;margin:2vw}
h1{font-size:1.3rem}
main{display:grid;gap:16px;grid-template-columns:repeat(var(--columns),minmax(0,1fr))}
figure{display:grid;grid-template-rows:1fr auto;margin:0;background:#202630;break-inside:avoid}
img{width:100%;height:auto;align-self:center}
figcaption{padding:12px;overflow-wrap:anywhere}
code{display:block;color:#b3c8e4;font-size:12px;margin-top:6px}
@media(max-width:600px){main{grid-template-columns:1fr}}
</style>
<body><h1>StudioWorkflow capture sheet</h1>
"""


def _dimensions(data):
    # Check framing and CRCs without decoding pixel buffers on the Play thread.
    if not data.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR") or len(data) < 57:
        raise ValueError("Expected a PNG image")
    width, height, depth, color, compression, filtering, interlace = struct.unpack_from(">IIBBBBB", data, 16)
    if not 1 <= width <= 4096 or not 1 <= height <= 4096:
        raise ValueError("Sheet images must be 1 to 4096 pixels per side")
    if depth not in _PNG_DEPTHS.get(color, ()) or compression or filtering or interlace > 1:
        raise ValueError("Invalid PNG image header")
    view = memoryview(data)
    offset = 8
    palette = pixels = started = ended = False
    for _ in range(4096):
        if offset + 12 > len(data):
            break
        size, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + size
        if end + 4 > len(data) or zlib.crc32(view[offset + 4:end]) != struct.unpack_from(">I", data, end)[0]:
            break
        if (not kind.isalpha() or kind in (b"acTL", b"fcTL", b"fdAT") or kind == b"IHDR" and offset != 8
                or kind[:1].isupper() and kind not in (b"IHDR", b"PLTE", b"IDAT", b"IEND")):
            break
        offset = end + 4
        if kind == b"PLTE":
            if (palette or started or color in (0, 4) or not 0 < size <= 768 or size % 3
                    or color == 3 and size > 3 * (1 << depth)):
                break
            palette = True
        elif kind == b"IDAT":
            if ended or color == 3 and not palette:
                break
            started = True
            pixels |= size > 0
        elif started:
            ended = True
        if kind == b"IEND":
            if pixels and not size and offset == len(data):
                return width, height
            break
    raise ValueError("Expected a complete, static PNG with valid chunk checksums")


def _path(value, extension):
    if not isinstance(value, (str, Path)):
        raise ValueError(f"Expected a local {extension} path")
    path = Path(value).absolute()
    if path.suffix.lower() != extension or path.as_posix().startswith("//"):
        raise ValueError(f"Expected a local {extension} path")
    if os.name == "nt":
        reserved = os.path.isreserved(path) if hasattr(os.path, "isreserved") else path.is_reserved()
        if reserved or ":" in str(path)[2:]:
            raise ValueError(f"Expected a local {extension} path")
    return path


def render(images, output, *, labels=None, columns=2):
    """Compose existing local PNGs in input order. Never replace an existing file."""
    if not isinstance(images, (list, tuple)) or not 1 <= len(images) <= MAX_IMAGES:
        raise ValueError("Supply 1 to 100 PNG images")
    if type(columns) is not int or not 1 <= columns <= 8:
        raise ValueError("Sheet columns must be an integer from 1 to 8")
    paths = [_path(image, ".png") for image in images]
    if labels is None:
        labels = [path.name for path in paths]
    if (not isinstance(labels, (list, tuple)) or len(labels) != len(paths)
            or any(not isinstance(s, str) or not s.strip() or len(s) > 160 or not s.isprintable() for s in labels)):
        raise ValueError("Supply one printable label of 1 to 160 characters per image")
    return _write(paths, _path(output, ".html"), labels, columns)


class _Document:
    """Hold verified PNGs and encode them in blocks as CaptureArea.publish reads."""

    def __init__(self):
        self.parts = deque()

    def text(self, value):
        self.parts.append(value.encode())

    def png(self, data):
        self.parts.append(memoryview(data))

    def read(self, size):
        if not self.parts or not size:
            return b""
        part = self.parts.popleft()
        if isinstance(part, memoryview):
            # Only the last block of a PNG may need base64 padding.
            count = max(1, size // 4) * 3
            if len(part) > count:
                self.parts.appendleft(part[count:])
                part = part[:count]
            part = base64.b64encode(part)
        if len(part) > size:
            self.parts.appendleft(part[size:])
            part = part[:size]
        return part


def _write(paths, output, labels, columns, *, area=None, job=None, omitted=0):
    columns = min(columns, len(paths))
    document = _Document()
    document.text(_PAGE)
    if omitted:
        document.text(f"<p>{len(paths)} frames shown, {omitted} omitted.</p>")
    document.text(f'<main style="--columns:{columns}">\n')
    remaining = MAX_INPUT
    images = []
    for path, label in zip(paths, labels, strict=True):
        if job is not None:
            job.raise_if_cancelled()
        try:
            data = play_assets._read(area or playtest.CaptureArea(path.parent), path, min(MAX_PNG, remaining))
        except ValueError as error:
            raise ValueError("Sheet requires unchanged regular PNG files up to 20 MiB each and 64 MiB total") from error
        remaining -= len(data)
        width, height = _dimensions(data)
        digest = hashlib.sha256(data).hexdigest()
        images.append({"label": label, "width": width, "height": height, "sha256": digest})
        title = escape(label)
        document.text(f'<figure><img loading="lazy" alt="{title}" src="data:image/png;base64,')
        document.png(data)
        document.text(f'"><figcaption><strong>{title}</strong> &middot; {width} &times; {height}'
                      f'<code>SHA-256 {digest}</code></figcaption></figure>\n')
    document.text("</main></body></html>\n")
    publisher = area or playtest.CaptureArea(output.parent)
    publisher.publish(output, document, job)
    return {"ok": True, "path": str(output), "format": "html", "frames": len(images), "columns": columns,
            "omitted": omitted, "images": images}


def _steps(request, report):
    # Play records cumulative frame attempts, including optional steps that ended early.
    frames = []
    steps = report.get("steps")
    for index, step in enumerate(request.get("steps") or [], 1):
        if "capture" not in step:
            continue
        entry = steps[index - 1] if isinstance(steps, list) and index <= len(steps) else None
        end = entry.get("frames") if isinstance(entry, dict) else None
        if type(end) is not int:
            clip = play_video.schedule(step)
            end = len(frames) + (clip[0] if clip else int(step.get("times") or 1))
        if not len(frames) <= end <= play_video.MAX_FRAMES:
            break
        frames.extend([index] * (end - len(frames)))
    return frames


def _label(shot, steps, device):
    frame = shot["frame"]
    parts = [device, f"Frame {frame:03}"]
    if frame <= len(steps):
        parts.append(f"Step {steps[frame - 1]}")
    seconds = shot.get("game_time")
    if type(seconds) in (int, float) and 0 <= seconds <= 1e9:
        parts.append(f"{seconds:.3f} s")
    return " \u00b7 ".join(parts)


def create(job, report):
    """Publish before report.json, while the full capture metadata is still available."""
    try:
        area = job.captures
        visual = report.get("visual")
        shots = visual.get("captures") if isinstance(visual, dict) else None
        if area is None or area.run is None or not isinstance(shots, list) or not 1 <= len(shots) <= play_video.MAX_FRAMES:
            raise ValueError("No capture sequence available for a sheet")
        device = job.request.get("device") or "Default"
        if isinstance(device, list):
            device = device[0]
        if not isinstance(device, str) or not device.isprintable():
            raise ValueError("Invalid capture device label")
        device = device[:80]
        steps = _steps(job.request, report)
        count = min(MAX_IMAGES, len(shots))
        while count:
            paths, labels = [], []
            previous = 0
            for index in range(count):
                job.raise_if_cancelled()
                shot = shots[index * (len(shots) - 1) // max(1, count - 1)]
                frame = shot.get("frame") if isinstance(shot, dict) else None
                if type(frame) is not int or not previous < frame <= play_video.MAX_FRAMES:
                    raise ValueError("Invalid sheet frame number")
                previous = frame
                path = area.run / f"frame-{frame:03}.png"
                if shot.get("run") != area.run.name or not isinstance(shot.get("path"), str) or Path(shot["path"]) != path:
                    raise ValueError("Unexpected sheet frame path")
                paths.append(path)
                labels.append(_label(shot, steps, device))
            with area.directory(area.run):
                total = sum(playtest._plain(path).st_size for path in paths)
            if total <= MAX_INPUT:
                return _write(paths, area.run / "sheet.html", labels, 2, area=area, job=job, omitted=len(shots) - count)
            count //= 2
        raise ValueError("Sheet inputs exceed 64 MiB")
    except (OSError, ValueError) as error:
        return {"ok": False, "error": str(error)}
