"""Encode selected capture steps after Play. FFmpeg only receives validated PNG bytes."""

from dataclasses import dataclass
from functools import cache
import json
import math
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys
import tempfile
import time

from . import config, play_process


MAX_MP4 = 64 * 1024 * 1024
MAX_INPUT = 6 * 1024 * 1024 * 1024
MAX_FRAMES = 1800
MAX_PIXELS = 1_500_000_000
HZ = 60
VERIFY_SECONDS = 30
MAC_PACKAGE_FOLDERS = ("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin")
ENCODER_SECONDS = 5
MAX_METADATA = 2 * 1024 * 1024


@dataclass(frozen=True)
class Video:
    frames: tuple[int, ...]
    fps: "Fraction"
    total: int
    steps: tuple[int, ...]
    rate: float


def schedule(step):
    """Match tc/src/video.rs before source preparation, including integer duration conversion."""
    shot = step.get("capture")
    if not isinstance(shot, dict):
        return None
    wait = shot.get("wait_assets", False)
    if type(wait) is not bool and (type(wait) not in (int, float) or not 0 < wait <= 30):
        raise ValueError("capture.wait_assets must be boolean or seconds in (0, 30]")
    enabled = shot.get("video", False)
    preview = shot.get("preview", False)
    if type(preview) is not bool or ("preview" in shot and enabled is not True):
        raise ValueError("capture.preview must be boolean and requires video=true")
    if type(enabled) is not bool or not enabled and shot.keys() & {"fps", "duration"}:
        raise ValueError("capture.video must be boolean and capture.fps and duration require video=true")
    if not enabled:
        return None
    if "compare" in shot or step.get("optional", False) is not False:
        raise ValueError("Video requires non-optional captures without compare")
    every = step.get("every", 1 / (15 if preview else 30))
    if type(every) not in (int, float) or not 1 / HZ <= every <= 10 or not math.isfinite(every):
        raise ValueError("Video every must be finite and between 1/60 and 10 seconds")
    fps = shot.get("fps", 1 / every)
    if type(fps) not in (int, float) or not .1 <= fps <= HZ or not math.isfinite(fps):
        raise ValueError("capture.fps must be a finite number between 0.1 and 60")
    if "every" in step and abs(fps * every - 1) > 1e-8:
        raise ValueError("capture.fps conflicts with every. Remove every or use 1/fps.")
    if "duration" in shot:
        duration = shot["duration"]
        if "times" in step or type(duration) not in (float, int) or not 0 < duration <= 30:
            raise ValueError("Use capture.duration in (0, 30] seconds or step times, never both")
        frames = duration * fps
        count = round(frames)
        if abs(frames - count) > 1e-7:
            raise ValueError("capture.duration multiplied by fps must give a whole frame count")
    else:
        count = step.get("times", 1)
    if type(count) is not int or not 1 <= count <= MAX_FRAMES:
        raise ValueError("Video requires an integer frame count from 1 to 1800")
    return count, float(fps)


def plan(steps, captures):
    frames = []
    sources = []
    rate = None
    total = 0
    for index, (times, _) in captures.items():
        clip = schedule(steps[index - 1])
        total += times
        if total > MAX_FRAMES:
            raise ValueError("Video supports at most 1800 frames including ordinary captures")
        if not clip:
            continue
        count, fps = clip
        if rate is None:
            rate = fps
        if count != times or abs(rate - fps) > 1e-8:
            raise ValueError("Use one capture.fps for all video steps")
        if sources and index != sources[-1] + 1:
            raise ValueError("Keep video steps adjacent. Record separate clips for sequences with intervening actions.")
        frames.extend(range(total - times + 1, total + 1))
        sources.extend([index] * times)
    if not frames:
        return None
    if any(reference for _, reference in captures.values()):
        raise ValueError("capture.compare and video require separate runs")
    if len(frames) / rate > 30 + 1e-8:
        raise ValueError("Video duration exceeds 30 seconds")
    from fractions import Fraction  # slow to load, and status only looks for the encoder
    return Video(tuple(frames), Fraction(rate).limit_denominator(1_000_000), total, tuple(sources), rate)


def native_steps(steps):
    cleaned = []
    for step in steps:
        shot = step.get("capture")
        if isinstance(shot, dict) and shot.get("video") is False:
            shot = {k: v for k, v in shot.items() if k != "video"}
            step = dict(step, capture=shot or True)
        cleaned.append(step)
    return cleaned


def encoder_status(root):
    """Discovery only. Exercise the codec only for a requested recording."""
    path, source, ignored = _locate(root, "ffmpeg")
    status = {"found": path is not None, "source": source,
              "status": ("found" if path else "invalid_override" if source == "STUDIOWORKFLOW_FFMPEG"
                         else "invalid_config" if ignored else "missing"),
              "libx264": None}
    if ignored:
        status["video_ffmpeg"] = "ignored"
    return status


def encoder(workspace, job=None):
    binary = _find(workspace, "ffmpeg")
    if not binary:
        return None
    with tempfile.TemporaryDirectory(prefix="sw-codecs-") as scratch:
        result = _media([str(binary), "-nostdin", "-hide_banner", "-loglevel", "error", "-encoders"],
                        scratch, b"", ENCODER_SECONDS, job)
    if result.returncode or not re.search(r"(?m)^[ \t]*V[A-Z.]{5}[ \t]+libx264[ \t]+", result.stdout):
        raise ScheduleError("Local FFmpeg did not list the libx264 video encoder.")
    return binary


def _find(workspace, tool, sibling=None):
    return _locate(workspace, tool, sibling)[0]


@cache
def _windows_drive_api():
    import ctypes
    drive_type = ctypes.WinDLL("kernel32").GetDriveTypeW
    drive_type.argtypes = (ctypes.c_wchar_p,)
    return drive_type


def _locate(workspace, tool, sibling=None):
    """(path, source, ignored). STUDIOWORKFLOW_FFMPEG, then the workspace's video.ffmpeg, then PATH. macOS apps
    start with a short PATH, so the package manager folders come after it there.
    A bad STUDIOWORKFLOW_FFMPEG ends the search. A video.ffmpeg this machine cannot use is ignored
    and the search goes on to PATH. The workspace only names a file: it must be called ffmpeg, be
    local and lie outside the workspace, so a project never selects a binary of its own."""
    name = tool + (".exe" if os.name == "nt" else "")
    if os.name == "nt":
        drive_type = _windows_drive_api()
    override = os.environ.get("STUDIOWORKFLOW_FFMPEG") if tool == "ffmpeg" else None
    source = "PATH" if override is None else "STUDIOWORKFLOW_FFMPEG"
    workspace = Path(workspace).absolute()
    try:
        resolved_root = workspace.resolve()
        root_info = resolved_root.stat()
    except (OSError, RuntimeError, ValueError):
        return None, source, False

    def local(path):
        if (not path.is_absolute() or path.as_posix().startswith("//") or ".." in path.parts
                or path.is_relative_to(workspace) or path.is_relative_to(resolved_root)):
            return False
        if os.name == "nt":
            return (path.suffix.lower() == ".exe" and ":" not in str(path)[2:]
                    and drive_type(path.anchor) in (2, 3, 5, 6))
        return True

    def usable(entry, named):
        try:
            if not local(entry):
                return None
            if os.name != "nt":
                # Skip the component-by-component POSIX resolve for missing PATH entries.
                entry.lstat()
            path = entry.resolve(strict=True)
            if not local(path) or (named and path.name.lower() != name):
                return None
            if not path.is_file() or not os.access(path, os.X_OK):
                return None
            # macOS can resolve a different spelling to the same workspace.
            if os.name != "nt" and any(os.path.samestat(root_info, p.stat()) for p in path.parents):
                return None
            return path
        except (OSError, RuntimeError, ValueError):
            return None

    if override is not None:
        return usable(Path(override), False), source, False
    ignored = False
    if tool == "ffmpeg":
        configured, chosen = config.configured_ffmpeg(workspace)
        if configured:
            path = usable(Path(chosen), True) if chosen else None
            if path is not None:
                return path, "video.ffmpeg", False
            ignored = True
    folders = os.environ.get("PATH", "").split(os.pathsep)
    if sys.platform == "darwin":
        folders.extend(MAC_PACKAGE_FOLDERS)
    if sibling is not None:
        folders.insert(0, sibling.parent)
    for folder in folders:
        path = usable(Path(folder) / name, True)
        if path is not None:
            return path, source, ignored
    return None, source, ignored


class ScheduleError(ValueError):
    pass


def _timing(visual, video):
    shots = visual.get("captures") if isinstance(visual, dict) else None
    if (not isinstance(shots, list) or len(shots) != video.total or type(visual.get("frames")) is not int
            or visual["frames"] != video.total or not 1 <= video.total <= MAX_FRAMES):
        raise ScheduleError("Incomplete video frame sequence. Check the failed step and Play time limits.")
    count = len(video.frames)
    rate = visual.get("video_fps")
    required = {"simulation_hz": HZ, "video_frames": count, "video_requested": count, "video_intervals": count}
    if (visual.get("mode") != "play" or visual.get("sampling_complete") is not True
            or type(rate) not in (int, float) or not .1 <= rate <= HZ
            or abs(rate - video.rate) > 1e-8 or type(visual.get("png_bytes")) is not int
            or any(type(visual.get(k)) is not int or visual[k] != v for k, v in required.items())):
        raise ScheduleError("Missing or inconsistent video timing. Update play_test and check the requested fps.")
    start = None
    render_ms = 0
    for offset, (index, step) in enumerate(zip(video.frames, video.steps)):
        shot = shots[index - 1]
        if not isinstance(shot, dict):
            raise ScheduleError("Missing video frame report.")
        tick, seconds = shot.get("simulation_tick"), shot.get("game_time")
        if (type(shot.get("video_step")) is not int or shot["video_step"] != step
                or type(shot.get("video_index")) is not int or shot["video_index"] != offset + 1
                or type(tick) is not int or not 0 <= tick <= 2**53
                or type(seconds) not in (float, int) or not 0 <= seconds <= 2**53
                or abs(tick / HZ - seconds) > 1e-6):
            raise ScheduleError("Video frame order or simulation time changed. Check the capture steps.")
        if start is None:
            start = tick
        if tick != start + math.floor(offset * HZ / rate + .5):
            raise ScheduleError("Video timing does not match fps on the 60 Hz simulation clock.")
        ms = shot.get("ms")
        elapsed = ms.get("total") if isinstance(ms, dict) else None
        if type(elapsed) is not int or not 0 <= elapsed <= 600_000:
            render_ms = None
        elif render_ms is not None:
            render_ms += elapsed
    ticks = math.floor(count * HZ / rate + .5)
    timing = {"simulation_hz": HZ, "simulation_fps": count * HZ / ticks,
              "simulation_seconds": ticks / HZ, "start_tick": start, "end_tick": start + ticks}
    if render_ms:
        timing.update(render_wall_seconds=render_ms / 1000, render_fps=count * 1000 / render_ms)
    return timing


def _intervals(steps, visual, video, timing):
    if not isinstance(steps, list) or len(steps) < video.steps[-1]:
        raise ScheduleError("Missing Play video step reports.")
    first = 0
    for offset, step in enumerate(video.steps, 1):
        if offset < len(video.steps) and video.steps[offset] == step:
            continue
        entry = steps[step - 1]
        detail = entry.get("video") if isinstance(entry, dict) else None
        count = offset - first
        start = visual["captures"][video.frames[first] - 1]["simulation_tick"]
        end = timing["start_tick"] + math.floor(offset * HZ / visual["video_fps"] + .5)
        expected = {"requested": count, "completed_intervals": count, "start_tick": start, "expected_end_tick": end}
        if (not isinstance(detail, dict) or type(entry.get("i")) is not int or entry["i"] != step
                or type(entry.get("times", 1)) is not int or entry.get("times", 1) != count
                or type(entry.get("done", count)) is not int or entry.get("done", count) != count
                or entry.get("ok") is not True or type(detail.get("fps")) not in (int, float)
                or detail["fps"] != visual["video_fps"]
                or any(type(detail.get(k)) is not int or detail[k] != v for k, v in expected.items())):
            raise ScheduleError("A Play video step has missing or inconsistent capture intervals.")
        first = offset


def _frames(visual, folder, video, job=None, *, metrics=None):
    timing = _timing(visual, video)
    if metrics is not None:
        metrics.update(timing)
    size = None
    files = []
    remaining = MAX_INPUT
    selected = set(video.frames)
    pixels = 0
    for index, shot in enumerate(visual["captures"], 1):
        if job is not None:
            job.raise_if_cancelled()
        path = folder / f"frame-{index:03}.png"
        if (not isinstance(shot, dict) or type(shot.get("frame")) is not int or shot["frame"] != index
                or shot.get("run") != folder.name or not isinstance(shot.get("path"), str)
                or Path(shot["path"]) != path):
            raise ScheduleError("Unexpected frame order or path in the Play report.")
        width, height = shot.get("width"), shot.get("height")
        if not all(type(v) is int and 1 <= v <= 4096 for v in (width, height)) or width * height > 4194304:
            raise ScheduleError("Video frames cannot exceed 4096 per side or 4,194,304 pixels each.")
        pixels += width * height
        if pixels > MAX_PIXELS:
            raise ScheduleError("Captures exceed 1,500,000,000 pixels. Reduce resolution or duration.")
        try:
            info = path.lstat()
        except OSError as error:
            raise ScheduleError(f"Frame {index} is missing or inaccessible.") from error
        remaining -= info.st_size
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 45 <= info.st_size <= 20 * 1024 * 1024
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or remaining < 0):
            raise ScheduleError("Video requires regular PNG files up to 20 MiB each and 6 GiB total.")
        if index not in selected:
            if shot.keys() & {"video_index", "video_step", "simulation_tick"}:
                raise ScheduleError("Unexpected video timing on an ordinary PNG.")
            continue
        if size not in (None, (width, height)):
            raise ScheduleError("Video frames require one fixed size. Choose a fixed capture region.")
        size = width, height
        files.append((path, info))
    if visual["png_bytes"] != MAX_INPUT - remaining:
        raise ScheduleError("PNG sizes differ from the video report. Check the capture directory.")
    return files, size


def _blocks(files, size, directory_fd):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    header = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + struct.pack(">II", *size) + b"\x08\x06\0\0\0"
    for path, info in files:
        fd = os.open(path if directory_fd is None else path.name, flags, dir_fd=directory_fd)
        with os.fdopen(fd, "rb") as source:
            current = os.fstat(fd)
            if (not os.path.samestat(info, current) or current.st_size != info.st_size
                    or current.st_mtime_ns != info.st_mtime_ns or current.st_nlink != 1):
                raise ValueError("Frame changed")
            if source.read(len(header)) != header:
                raise ValueError("Unexpected PNG header")
            yield header
            remaining = info.st_size - len(header)
            while remaining:
                block = source.read(min(remaining, 64 * 1024))
                if not block:
                    raise ValueError("Incomplete PNG")
                remaining -= len(block)
                yield block
            current = os.fstat(fd)
            if (source.read(1) or current.st_size != info.st_size or current.st_nlink != 1
                    or current.st_mtime_ns != info.st_mtime_ns):
                raise ValueError("Frame changed")


def _media(command, scratch, payload, timeout, job):
    env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR")}
    env.update(TMP=scratch, TEMP=scratch, TMPDIR=scratch, HOME=scratch, USERPROFILE=scratch)
    if job is not None:
        with job.lock:
            job.raise_if_cancelled()
            job._io_ready.clear()
    return play_process.run(command, input=payload, env=env, timeout=timeout, job=job, fail_on_stderr=True,
                            stdout_limit=MAX_METADATA, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _encode(binary, scratch, blocks, video, size, timeout, job):
    count = len(video.frames)
    scale = video.fps.numerator
    scale *= max(1, math.ceil(1000 / scale))
    pad = ["-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2"] if any(v % 2 for v in size) else []
    # One packet per input picture, in presentation order. No B-frame reorder or rate conversion.
    command = [str(binary), "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-n",
               "-filter_threads", "1", "-progress", "pipe:1", "-nostats", "-protocol_whitelist", "pipe",
               "-f", "image2pipe", "-framerate", str(video.fps), "-c:v", "png", "-threads", "1",
               "-max_pixels", "4194304", "-i", "pipe:0", "-frames:v", str(count),
               "-map", "0:v:0", "-an", "-sn", "-dn", "-map_metadata", "-1", *pad, "-fps_mode", "passthrough",
               "-c:v", "libx264", "-threads", "1", "-bf", "0", "-preset", "veryfast", "-pix_fmt", "yuv420p",
               "-crf", "20", "-maxrate", "16M", "-bufsize", "24M", "-video_track_timescale", str(scale),
               "-movie_timescale", str(scale), "-movflags", "+faststart", "-fs", str(MAX_MP4), "-f", "mp4", "video.mp4"]
    result = _media(command, scratch, blocks, timeout, job)
    progress = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if (result.returncode or progress.get("progress") != "end" or progress.get("frame", "").strip() != str(count)
            or any(progress.get(key, "0").strip() != "0" for key in ("dup_frames", "drop_frames"))):
        raise RuntimeError("Incomplete encode")
    path = Path(scratch) / "video.mp4"
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 16 < info.st_size < MAX_MP4
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise RuntimeError("Invalid MP4 file")
    return path, info


def _uint(value):
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,19}", value.strip()):
        return int(value)
    raise ValueError("Invalid packet integer")


def _probe_packets(text, size, count):
    report = json.loads(text)
    stream, = report["streams"]
    if (stream["codec_name"] != "h264" or stream["codec_type"] != "video"
            or (_uint(stream["width"]), _uint(stream["height"])) != size
            or _uint(stream["nb_frames"]) != count or len(report["packets"]) != count):
        raise ValueError("Unexpected MP4 stream")
    packets = []
    for packet in report["packets"]:
        flags = packet["flags"]
        if not isinstance(flags, str) or "C" in flags or "D" in flags:
            raise ValueError("Corrupt or discarded packet")
        packets.append(tuple(_uint(packet[key]) for key in ("dts", "pts", "duration", "size")))
    return stream["time_base"], packets, _uint(stream["duration_ts"])


def _crc_packets(text, size, count):
    # framecrc with stream copy reads compressed packets without decoding or synthesizing frames.
    fields = {}
    packets = []
    for line in text.splitlines():
        if line.startswith("#"):
            key, _, value = line.partition(":")
            if key in ("#tb 0", "#codec_id 0", "#dimensions 0"):
                if key in fields:
                    raise ValueError("Duplicate stream metadata")
                fields[key] = value.strip()
            continue
        row = [cell.strip() for cell in line.split(",")]
        if (len(packets) >= count or len(row) < 6 or row[0] != "0" or not re.fullmatch(r"0x[0-9a-fA-F]+", row[5])
                or any(cell.startswith("F=") and int(cell[2:], 0) & 6 for cell in row[6:])):
            raise ValueError("Invalid framecrc packet")
        packets.append(tuple(_uint(cell) for cell in row[1:5]))
    if (fields["#codec_id 0"] != "h264" or fields["#dimensions 0"] != f"{size[0]}x{size[1]}"
            or len(packets) != count):
        raise ValueError("Unexpected framecrc stream")
    return fields["#tb 0"], packets, None


def _inspect_packets(text, probe, video, size, file_bytes):
    padded = tuple(n + n % 2 for n in size)
    count = len(video.frames)
    parse = _probe_packets if probe else _crc_packets
    clock, packets, duration = parse(text, padded, count)
    if not re.fullmatch(r"[1-9][0-9]{0,9}/[1-9][0-9]{0,9}", clock):
        raise ValueError("Invalid MP4 time base")
    from fractions import Fraction
    base = Fraction(clock)
    frames_per_tick = base * video.fps
    end = used = 0
    for dts, pts, delta, length in packets:
        if dts != pts or pts != end or not length or delta * frames_per_tick.numerator != frames_per_tick.denominator:
            raise ValueError("MP4 packet cadence changed")
        end += delta
        used += length
    if used >= file_bytes or duration not in (None, end):
        raise ValueError("MP4 length changed")
    seconds = end * base
    return {"source": "ffprobe" if probe else "ffmpeg_framecrc", "time_base": clock,
            "frames": len(packets), "fps": float(len(packets) / seconds), "duration_seconds": float(seconds)}


def _verify(binary, workspace, scratch, video, size, file_bytes, job):
    probe = _find(workspace, "ffprobe", binary)
    source = ["-protocol_whitelist", "file", "-f", "mov", "-i", "video.mp4"]
    if probe:
        command = [str(probe), "-v", "error", "-threads", "1", "-select_streams", "v:0",
                   "-show_packets", "-show_streams", "-show_entries",
                   "stream=codec_type,codec_name,width,height,time_base,duration_ts,nb_frames:packet=dts,pts,duration,size,flags",
                   "-of", "json", *source]
    else:
        command = [str(binary), "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror", "-copyts",
                   "-threads", "1", *source, "-map", "0:v:0", "-c:v", "copy", "-copytb", "1",
                   "-avoid_negative_ts", "disabled", "-f", "framecrc", "pipe:1"]
    try:
        result = _media(command, scratch, b"", VERIFY_SECONDS, job)
        if result.returncode:
            raise ValueError("Media inspection failed")
        return _inspect_packets(result.stdout, probe, video, size, file_bytes)
    except (KeyError, TypeError, ValueError, OSError, RuntimeError) as error:
        if job is not None:
            job.raise_if_cancelled()
        tool = "ffprobe" if probe else "FFmpeg framecrc (ffprobe unavailable)"
        raise ScheduleError(f"{tool} could not confirm the MP4 frame count, presentation times and duration.") from error


def _recovery(video, size):
    pad = ["-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2"] if any(n % 2 for n in size) else []
    return {"instructions": "In the PNG directory replace argv[0] with a trusted absolute FFmpeg path. "
                            "Run these arguments without a shell. The manual MP4 is unverified.",
            "argv": ["<absolute-ffmpeg>", "-nostdin", "-n", "-filter_threads", "1", "-xerror",
                     "-protocol_whitelist", "file", "-f", "image2", "-framerate", str(video.fps),
                     "-start_number", str(video.frames[0]), "-start_number_range", "1", "-c:v", "png",
                     "-threads", "1", "-max_pixels", "4194304", "-i", "frame-%03d.png",
                     "-frames:v", str(len(video.frames)), "-an", *pad, "-fps_mode", "passthrough",
                     "-c:v", "libx264", "-threads", "1", "-bf", "0", "-preset", "veryfast",
                     "-pix_fmt", "yuv420p", "-crf", "20", "-maxrate", "16M", "-bufsize", "24M",
                     "-movflags", "+faststart", "video-manual.mp4"]}


def publish(area, visual, video, job, steps):
    captured = visual.get("video_frames") if isinstance(visual, dict) else None
    result = {"ok": False, "requested_fps": video.rate, "requested_frames": len(video.frames),
              "captured_frames": captured if type(captured) is int and 0 <= captured <= MAX_FRAMES else None}
    output = area.run / "video.mp4"
    phase, timeout = "FFmpeg codec discovery", ENCODER_SECONDS
    try:
        with area.directory(area.run) as fd, tempfile.TemporaryDirectory(prefix="sw-video-") as scratch:
            area.inspect(assets=False)
            try:
                output.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ScheduleError("A video already exists for this run.")
            timing = {}
            files, size = _frames(visual, area.run, video, job, metrics=timing)
            _intervals(steps, visual, video, timing)
            result.update(timing)
            result["recovery"] = _recovery(video, size)
            binary = encoder(area.root, job)
            if not binary:
                raise ScheduleError("FFmpeg unavailable. Set video.ffmpeg in studio-workflow.json or "
                                    "STUDIOWORKFLOW_FFMPEG to a trusted absolute local FFmpeg outside the "
                                    "workspace or use PATH with libx264.")
            result.pop("recovery")
            phase = "FFmpeg"
            timeout = min(300, max(90, 30 + math.ceil(len(files) * math.prod(size) / 6_000_000)))
            frames = _blocks(files, size, fd)
            started = time.monotonic()
            try:
                path, info = _encode(binary, scratch, frames, video, size, timeout, job)
            finally:
                frames.close()
                result["encode_wall_seconds"] = round(time.monotonic() - started, 6)
            with path.open("rb") as data:
                if not os.path.samestat(info, os.fstat(data.fileno())) or data.read(8)[4:] != b"ftyp":
                    raise RuntimeError("Invalid MP4 header")
                phase, timeout = "MP4 verification", VERIFY_SECONDS
                started = time.monotonic()
                try:
                    verified = _verify(binary, area.root, scratch, video, size, info.st_size, job)
                finally:
                    result["verification_wall_seconds"] = round(time.monotonic() - started, 6)
                current = path.lstat()
                if (not os.path.samestat(info, current) or current.st_size != info.st_size
                        or current.st_mtime_ns != info.st_mtime_ns or current.st_nlink != 1):
                    raise ScheduleError("The MP4 changed during verification.")
                data.seek(0)
                area.publish(output, data, job, expected=info)
            result.update(ok=True, path=str(output), frames=verified["frames"], fps=verified["fps"],
                          duration_seconds=verified["duration_seconds"], verification=verified)
    except subprocess.TimeoutExpired:
        hint = "Check local FFmpeg with libx264." if "recovery" in result else "Reduce frame size or count."
        result["error"] = f"{phase} exceeded {timeout} seconds. PNGs kept. {hint}"
    except ScheduleError as error:
        result["error"] = f"{error} PNGs kept."
    except (RuntimeError, ValueError, OSError):
        if job is not None:
            job.raise_if_cancelled()
        result["error"] = ("Could not encode video. Check local FFmpeg with libx264, ordered PNGs of "
                           "one size, 6 GiB input and 64 MiB output limits. PNGs kept.")
    return result
