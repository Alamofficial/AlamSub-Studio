import argparse
import json
import math
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import winreg
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import av
import numpy as np


ROOT = Path(__file__).resolve().parent
FFMPEG = ROOT / "ffmpeg.exe"
DEFAULT_AREA = (.04, .827, .96, .972)
WIN_FLAGS = subprocess.CREATE_NO_WINDOW
PTS = re.compile(r"\bn:\s*\d+\s+pts:\s*\S+\s+pts_time:\s*([-+\d.eE]+)")


def send(kind, **values):
    print(json.dumps({"type": kind, **values}, ensure_ascii=True), flush=True)


class Cancelled(Exception):
    pass


class DecodeError(Exception):
    pass


def video_info(filename):
    with av.open(filename) as container:
        streams = [s for s in container.streams.video if not s.disposition.attached_pic & s.disposition]
        if not streams:
            raise ValueError("This file has no video stream.")
        stream = max(streams, key=lambda s: s.width * s.height)
        duration = float(container.duration / av.time_base) if container.duration else 0
        if not duration and stream.duration is not None:
            duration = float(stream.duration * stream.time_base)
        rate = float(stream.average_rate or stream.base_rate or 30)
        pixel_format = stream.codec_context.format
        return dict(width=stream.width, height=stream.height, duration=duration, rate=rate, index=stream.index,
                    codec=stream.codec_context.name, pixels=pixel_format.name if pixel_format else "")


def preview(job):
    info = video_info(job["video"])
    requested = job.get("time")
    time = info["duration"] * .055 if requested is None else float(requested)
    time = max(0, min(time, max(0, info["duration"] - .08)))
    command = [str(FFMPEG), "-nostdin", "-v", "error", "-y", "-ss", str(time), "-noautorotate",
               "-i", job["video"], "-map", f"0:{info['index']}", "-an", "-frames:v", "1",
               "-vf", "scale=w='min(iw,1920)':h=-2:flags=lanczos", "-threads", "1", job["image"]]
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=WIN_FLAGS)
    if result.returncode or not Path(job["image"]).is_file():
        raise ValueError("The video preview could not be opened.")
    send("preview", time=time, **info)


def geometry(info, area, profile="precision"):
    x0, y0, x1, y1 = area
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise ValueError("Choose a valid subtitle area.")
    iw, ih = info["width"], info["height"]
    x, y = int(iw * x0 // 2) * 2, int(ih * y0 // 2) * 2
    w, h = int(iw * x1 // 2) * 2 - x, int(ih * y1 // 2) * 2 - y
    if w < 36 or h < 18:
        raise ValueError("The selected subtitle area is too small. Drag a box around the whole line.")
    ratio = min(1, (1160 if profile == "fast" else 1480) / iw, 360 / h)
    out_width, out_height = max(36, round(w * ratio / 2) * 2), max(20, round(h * ratio / 2) * 2)
    return w, h, x, y, out_width, out_height, iw * ratio


def capture_rate(info, profile):
    cap = {"fast": 15, "balanced": 24, "precision": 30}[profile]
    return min(info["rate"], cap)


def adapters():
    names = []
    path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            for index in range(winreg.QueryInfoKey(key)[0]):
                try:
                    with winreg.OpenKey(key, winreg.EnumKey(key, index)) as device:
                        names.append(str(winreg.QueryValueEx(device, "DriverDesc")[0]).lower())
                except OSError:
                    continue
    except OSError:
        pass
    return " ".join(names)


def command_for(job, info, dims, backend, threads):
    w, h, x, y, ow, oh, _ = dims
    command = [str(FFMPEG), "-nostdin", "-hide_banner", "-nostats", "-loglevel", "info", "-filter_threads", "2"]
    if backend == "nvidia":
        command += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-c:v", info["codec"] + "_cuvid",
                    "-crop", f"{y}x{info['height'] - h - y}x{x}x{info['width'] - w - x}",
                    "-resize", f"{math.ceil(ow / 16) * 16}x{math.ceil(oh / 16) * 16}"]
        native = "p010le" if "10" in info["pixels"] else "nv12"
        filters = ["hwdownload", f"format={native}", f"scale={ow}:{oh}:flags=area", "format=gray"]
    elif backend == "intel":
        command += ["-init_hw_device", "qsv=hw,child_device_type=dxva2", "-filter_hw_device", "hw",
                    "-hwaccel", "qsv", "-hwaccel_device", "hw", "-hwaccel_output_format", "qsv"]
        filters = [f"vpp_qsv=cw={w}:ch={h}:cx={x}:cy={y}:w={math.ceil(ow / 16) * 16}:h={math.ceil(oh / 16) * 16}",
                   "hwdownload", "format=nv12", f"scale={ow}:{oh}:flags=area", "format=gray"]
    else:
        if backend == "graphics":
            command += ["-hwaccel", "d3d11va"]
        filters = [f"crop={w}:{h}:{x}:{y}", f"scale={ow}:{oh}:flags=area", "format=gray"]
    command += ["-threads", str(threads), "-noautorotate", "-i", job["video"], "-map", f"0:{info['index']}", "-an"]
    if "limit" in job:
        command += ["-t", str(job["limit"])]
    profile = job.get("profile", "precision")
    rate = capture_rate(info, profile)
    # Drop excess frames before processing or copying the subtitle crop.
    if info["rate"] - rate > .3:
        filters.insert(0, f"fps={rate:g}:round=near")
    filters.append("showinfo=checksum=0")
    command += ["-vf", ",".join(filters), "-fps_mode", "passthrough", "-pix_fmt", "gray",
                "-threads", "1", "-c:v", "rawvideo", "-f", "rawvideo", "pipe:1"]
    return command


class Decoder:
    def __init__(self, command, size, cancel):
        self.cancel = Path(cancel)
        self.times = queue.Queue()
        self.messages = deque(maxlen=10)
        self.process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        creationflags=WIN_FLAGS, bufsize=262144)
        self.width, self.height = size
        self.stop = threading.Event()
        self.error_reader = threading.Thread(target=self._read_log, daemon=True)
        self.watcher = threading.Thread(target=self._watch_cancel, daemon=True)
        self.error_reader.start()
        self.watcher.start()

    def _read_log(self):
        for raw in self.process.stderr:
            line = raw.decode("utf-8", errors="replace")
            stamp = PTS.search(line)
            if stamp:
                self.times.put(float(stamp[1]))
            elif "showinfo" not in line:
                self.messages.append(line.strip())
        self.times.put(None)

    def _watch_cancel(self):
        while not self.stop.wait(.16):
            if self.cancel.exists():
                self.process.terminate()
                break

    def __iter__(self):
        size = self.height * self.width
        while True:
            data = self.process.stdout.read(size)
            if self.cancel.exists():
                raise Cancelled
            if not data:
                break
            if len(data) != size:
                raise DecodeError("The decoder returned an incomplete frame.")
            timestamp = self.times.get(timeout=7)
            if timestamp is None:
                raise DecodeError("A video frame did not have a timestamp.")
            yield np.frombuffer(data, dtype=np.uint8).reshape(self.height, self.width), max(0, timestamp)
        if self.process.wait() != 0:
            raise DecodeError(" ".join(self.messages)[-850:])

    def close(self):
        self.stop.set()
        if self.process.poll() is None:
            self.process.terminate()
        self.process.wait()
        self.process.stdout.close()
        self.error_reader.join(timeout=2)
        self.process.stderr.close()


def blocks(frames, rate, width, height):
    size = max(18, min(round(rate * 14), (106 * 1024 * 1024) // (width * height)))
    overlap = max(4, min(size // 4, round(rate * .80)))
    buffer = np.empty((size + overlap * 2, height, width), dtype=np.uint8)
    timestamps = np.empty(len(buffer))
    count = 0
    first = 0
    for image, time in frames:
        buffer[count], timestamps[count] = image, time
        count += 1
        if count == len(buffer):
            yield buffer[:count], timestamps[:count], first, count - overlap
            buffer[:overlap * 2] = buffer[-overlap * 2:].copy()
            timestamps[:overlap * 2] = timestamps[-overlap * 2:].copy()
            first = overlap
            count = overlap * 2
    if count > first:
        yield buffer[:count], timestamps[:count], first, count


@dataclass
class Cue:
    start: float
    end: float
    text: str
    score: float
    review: bool


def template(frames, mask, box, index, glyph):
    x0, y0, x1, y1 = box
    h, w = mask.shape
    x0, y0 = max(x0 - 3, 0), max(y0 - 3, 0)
    x1, y1 = min(x1 + 3, w), min(y1 + 3, h)
    actual = mask[y0:y1, x0:x1]
    stable = (frames[max(0, index - 1), y0:y1, x0:x1] >= 190) & (frames[min(len(frames) - 1, index + 1), y0:y1, x0:x1] >= 190)
    py, px = np.nonzero(actual & stable)
    if len(px) < max(16, glyph * .55):
        return None
    skip = max(1, len(px) // 1000)
    py, px = py[::skip] + y0, px[::skip] + x0
    subseq = frames[:, py, px]
    confidence = (subseq >= 192).mean(axis=1)
    match = confidence >= .83
    start, end = index, index + 1
    while start > 0 and match[start - 1]:
        start -= 1
    while end < len(frames) and match[end]:
        end += 1
    return start, end


def scan(frames, times, first, limit, rate, reader, glyph, cancel, fast=False):
    from recognize import stencil

    height, width = frames.shape[1:]
    step = max(1, round(rate * .155))
    min_frames = max(2, round(rate * .15))
    skip_until = first
    center = width // 2
    middle = slice(max(0, center - round(glyph * 1.12)), min(width, center + round(glyph * 1.12)))
    for index in range(first, limit, step):
        if cancel.exists():
            raise Cancelled
        if index < skip_until:
            continue
        image = frames[index]
        visible = image[:, middle] > 210
        base = max(15, round(glyph * .73))
        if visible.sum() < base:
            continue
        previous = frames[max(0, index - 2), :, middle]
        if np.count_nonzero(visible & (previous >= 200)) < base:
            continue
        mask = stencil(image)
        if np.count_nonzero(mask[:, middle]) < base:
            continue
        old = stencil(previous)
        static = np.count_nonzero(mask[:, middle] & old)
        if static < base * .7:
            continue
        items = reader.read(image, mask, detector=static >= base)
        accepted = []
        for item in items:
            matching = template(frames, mask, item.box, index, glyph)
            if matching and matching[1] - matching[0] >= min_frames:
                accepted.append((item, matching))
        if not accepted:
            continue
        if len(accepted) > 1:
            starts = [span[0] for _, span in accepted]
            ends = [span[1] for _, span in accepted]
            if max(starts) - min(starts) > round(rate * .23) or max(ends) - min(ends) > round(rate * .28):
                accepted.sort(key=lambda item: item[0].score, reverse=True)
                accepted = accepted[:1]
        start = min(span[0] for _, span in accepted)
        end = max(span[1] for _, span in accepted)
        skip_until = max(index + 1, end)
        middle_index = (start + end - 1) // 2
        if (abs(middle_index - index) >= max(3, round(rate * .20)) and len(accepted) == 1
                and (not fast or accepted[0][0].review or accepted[0][0].score < .94)):
            original = accepted[0][0]
            middle_frame = frames[middle_index]
            alternatives = reader.read(middle_frame, stencil(middle_frame), detector=False)
            if alternatives:
                alternative = max(alternatives, key=lambda item: item.score)
                same_line = abs(sum(alternative.box[1::2]) - sum(original.box[1::2])) < glyph
                if same_line and (alternative.score >= original.score - .06 or original.text in alternative.text):
                    accepted = [(alternative, (start, end))]
        value = "\n".join(item.text for item, _ in accepted)
        confidence = min(item.score for item, _ in accepted)
        end_time = float(times[end]) if end < len(times) else float(times[-1] + 1 / rate)
        yield Cue(float(times[start]), end_time, value, confidence, any(item.review for item, _ in accepted))


def editor_merge(cues):
    ordered = sorted(cues, key=lambda cue: (cue.start, cue.end))
    merged = []
    for item in ordered:
        if merged:
            last = merged[-1]
            overlap = last.end - item.start
            if item.text == last.text and overlap >= -.039:
                last.end = max(last.end, item.end)
                last.score = max(last.score, item.score)
                last.review = last.review and item.review
                continue
            if overlap > 0:
                length = min(last.end - last.start, item.end - item.start)
                if overlap > length * .55:
                    if item.score > last.score + .035 or (item.score >= last.score - .055 and last.text in item.text):
                        last.text, last.score = item.text, item.score
                        last.review = item.review
                    last.end = max(last.end, item.end)
                    continue
                last.end = item.start
        if item.end - item.start >= .08:
            merged.append(item)
    return [item for item in merged if item.end - item.start >= .08]


def timestamp(time):
    seconds, ms = divmod(max(0, round(time * 1000)), 1000)
    minutes, s = divmod(seconds, 60)
    h, m = divmod(minutes, 60)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def save_srt(cues, filename, cancel):
    target = Path(filename)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, suffix=".tmp", delete=False, encoding="utf-8", newline="\r\n") as out:
            tmp = Path(out.name)
            for i, cue in enumerate(cues, 1):
                out.write(f"{i}\n{timestamp(cue.start)} --> {timestamp(cue.end)}\n{cue.text}\n\n")
        if cancel.exists():
            raise Cancelled
        os.replace(tmp, target)
    finally:
        if tmp is not None and tmp.exists():
            tmp.unlink()


def extract(job):
    from gpu_adapters import adapters as dxgi_adapters
    from recognize import Reader

    info = video_info(job["video"])
    profile = job.get("profile", "precision")
    if profile not in ("fast", "balanced", "precision"):
        raise ValueError("Choose a valid quality mode.")
    dims = geometry(info, job.get("area", DEFAULT_AREA), profile)
    _, _, _, _, width, height, full_width = dims
    glyph = max(13, min(63, full_width * .032))
    cancel = Path(job["cancel"])
    rate = max(1, capture_rate(info, profile))
    total = min(info["duration"], job.get("limit", info["duration"]))
    threads = max(2, min(5, (os.cpu_count() or 4) - 2))
    hardware = job.get("hardware", "auto")
    detected = adapters() if hardware != "cpu" else ""
    devices = dxgi_adapters() if hardware != "cpu" else []
    adapter, _, vendor, memory = max(devices, key=lambda device: device[3], default=(0, "", 0, 0))
    discrete = memory >= 768 * 1024 * 1024 or vendor == 0x10DE
    reader = Reader(glyph, hardware == "gpu" or hardware == "auto" and discrete, profile == "fast", adapter)
    failures = []
    try:
        backends = ["cpu"]
        if hardware != "cpu" and info["codec"] in ("hevc", "h264", "av1", "vp9", "mpeg2video"):
            backends = (["graphics", "intel"] if discrete or "radeon" in detected else ["intel", "graphics"]) + backends
            if "nvidia" in detected and info["codec"] in ("hevc", "h264", "av1", "vp9"):
                backends.insert(0, "nvidia")
        for backend in backends:
            if cancel.exists():
                raise Cancelled
            started = time.monotonic()
            send("progress", seconds=0, total=total, cues=0, backend=backend, work=0, ocr=reader.paddle.device)
            decoder = Decoder(command_for(job, info, dims, backend, threads), (width, height), cancel)
            cues = []
            try:
                processed = 0
                for frames, times, begin, end in blocks(decoder, rate, width, height):
                    cues.extend(scan(frames, times, begin, end, rate, reader, glyph, cancel, profile == "fast"))
                    processed += end - begin
                    send("progress", seconds=float(times[end - 1]), total=total, cues=len(cues), backend=backend,
                         work=time.monotonic() - started, ocr=reader.paddle.device)
                if not processed:
                    raise DecodeError("The decoder produced no frames.")
                break
            except (DecodeError, queue.Empty) as error:
                failures.append(str(error))
                if backend == backends[-1]:
                    raise ValueError("The video could not be decoded. " + failures[-1]) from error
            finally:
                decoder.close()
    finally:
        reader.close()
    cues = editor_merge(cues)
    if not cues:
        raise ValueError("No Chinese subtitles found in the selected area. Try drawing a tighter box around a visible subtitle.")
    save_srt(cues, job["output"], cancel)
    flagged = [i for i, cue in enumerate(cues, 1) if cue.review]
    send("done", cues=len(cues), review=len(flagged), flagged=flagged, output=job["output"],
         backend=backend, ocr=reader.paddle.device)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["preview", "extract"])
    parser.add_argument("job")
    args = parser.parse_args()
    job = json.loads(Path(args.job).read_text(encoding="utf-8-sig"))
    try:
        (preview if args.mode == "preview" else extract)(job)
    except Cancelled:
        send("cancelled")
    except (OSError, ValueError, RuntimeError) as error:
        send("error", message=str(error))
        sys.exit(1)


if __name__ == "__main__":
    main()
