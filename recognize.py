import math
import json
import queue
import re
import struct
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import onnxruntime as ort
from scipy import ndimage


ROOT = Path(__file__).resolve().parent
CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


def clean_text(value):
    return re.sub(r"\s+", "", value).strip("|/\\_~`'\"‧")


def chinese(value):
    count = len(CJK.findall(value))
    return count and count >= len(value) * .55


def stencil(image):
    return (image >= 210) & (ndimage.minimum_filter(image, size=7) <= 174)


class WindowsOcr:
    def __init__(self):
        self.process = subprocess.Popen(
            [str(ROOT / "Ocr.exe")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def read(self, image):
        if self.process.poll() is not None:
            return []
        height, width = image.shape
        try:
            self.process.stdin.write(struct.pack("<II", width, height) + image.tobytes())
            self.process.stdin.flush()
            reply = self.process.stdout.readline()
        except OSError:
            return []
        result = []
        for field in reply.decode("utf-8", errors="replace").strip().split("\t"):
            if ":" in field:
                box, text = field.split(":", 1)
                result.append((tuple(map(int, box.split(","))), clean_text(text)))
        return result

    def close(self):
        if self.process.stdin:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


def session(path, provider, adapter=0):
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    options.log_severity_level = 3
    options.add_session_config_entry("session.intra_op.allow_spinning", "0")
    if provider == "DmlExecutionProvider":
        options.enable_mem_pattern = False
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    providers = [(provider, {"device_id": str(adapter)})] if provider == "DmlExecutionProvider" else [provider]
    instance = ort.InferenceSession(str(ROOT / "models" / path), options, providers=providers)
    instance.disable_fallback()
    return instance


def resize(image, height, width):
    return ndimage.zoom(image, (height / image.shape[0], width / image.shape[1]), order=1, prefilter=False)


class PaddleOcr:
    def __init__(self, gpu=False, adapter=0):
        self.adapter = adapter
        self.provider = "DmlExecutionProvider" if gpu and "DmlExecutionProvider" in ort.get_available_providers() else "CPUExecutionProvider"
        self.device = "CPU"
        self.rec = self._load("rec")
        self.labels = [""] + self.rec.get_modelmeta().custom_metadata_map["character"].splitlines() + [" "]
        self.rec_name = self.rec.get_inputs()[0].name
        self.det = None

    def _load(self, kind):
        model = f"ch_PP-OCRv3_{kind}_infer.onnx"
        try:
            loaded = session(model, self.provider, self.adapter)
            if self.provider not in loaded.get_providers():
                self.provider = "CPUExecutionProvider"
                self.device = "CPU"
            return loaded
        except Exception:
            if self.provider == "CPUExecutionProvider":
                raise
            self.provider = "CPUExecutionProvider"
            self.device = "CPU"
            return session(model, self.provider)

    def _run(self, kind, batch):
        model = getattr(self, kind)
        if model is None or self.provider not in model.get_providers() or model.get_providers()[0] != self.provider:
            model = self._load(kind)
            setattr(self, kind, model)
        try:
            output = model.run(None, {model.get_inputs()[0].name: batch})[0]
            self.device = "DirectML" if self.provider == "DmlExecutionProvider" else "CPU"
            return output
        except Exception:
            if self.provider == "CPUExecutionProvider":
                raise
            self.provider = "CPUExecutionProvider"
            self.device = "CPU"
            return self._run(kind, batch)

    def read(self, images):
        if not images:
            return []
        scaled = [resize(img, 48, max(12, min(1100, math.ceil(48 * img.shape[1] / img.shape[0])))) for img in images]
        width = max(img.shape[1] for img in scaled)
        if self.provider == "DmlExecutionProvider":
            width = next(size for size in (160, 320, 480, 640, 960, 1152) if size >= width)
        batch = np.zeros((len(scaled), 3, 48, width), dtype=np.float32)
        for index, image in enumerate(scaled):
            batch[index, :, :, :image.shape[1]] = image.astype(np.float32) / 127.5 - 1
        output = self._run("rec", batch)
        readings = []
        for indices, probabilities in zip(output.argmax(axis=2), output.max(axis=2), strict=True):
            active = (indices != 0) & (indices != np.roll(indices, 1))
            active[0] = indices[0] != 0
            chosen = probabilities[active]
            text = clean_text("".join(self.labels[i] for i in indices[active]))
            readings.append((text, float(chosen.mean()) if len(chosen) else 0.0, float(chosen.min()) if len(chosen) else 0.0))
        return readings

    def boxes(self, image):
        h, w = image.shape
        ratio = min(1, 960 / w, 256 / h)
        ow, oh = max(64, round(w * ratio / 32) * 32), max(64, round(h * ratio / 32) * 32)
        reduced = resize(image, oh, ow).astype(np.float32) / 255
        batch = np.repeat(reduced[None, None, :, :], 3, axis=1)
        mean, std = np.array([.485, .456, .406], np.float32), np.array([.229, .224, .225], np.float32)
        batch = (batch - mean[None, :, None, None]) / std[None, :, None, None]
        output = self._run("det", batch)[0, 0]
        labels, _ = ndimage.label(output > .35)
        regions = []
        for box in ndimage.find_objects(labels):
            if box is None:
                continue
            rows, cols = box
            if rows.stop - rows.start < 4 or cols.stop - cols.start < 4:
                continue
            if output[box].mean() < .42:
                continue
            thickness = min(rows.stop - rows.start, cols.stop - cols.start)
            pad = max(2, round(thickness * .36))
            y0, y1 = (max(0, rows.start - pad), min(oh, rows.stop + pad))
            x0, x1 = (max(0, cols.start - pad), min(ow, cols.stop + pad))
            regions.append((round(x0 * w / ow), round(y0 * h / oh), round(x1 * w / ow), round(y1 * h / oh)))
        return join_words(regions)


def join_words(regions):
    lines = []
    for x0, y0, x1, y1 in sorted(regions):
        height = y1 - y0
        for index, (l, t, r, b) in enumerate(lines):
            if abs(y0 + y1 - t - b) < height and x0 - r < height and min(b, y1) - max(t, y0) > height * .42:
                lines[index] = min(l, x0), min(t, y0), max(r, x1), max(b, y1)
                break
        else:
            lines.append((x0, y0, x1, y1))
    return lines


@dataclass(frozen=True)
class Reading:
    text: str
    score: float
    box: tuple
    review: bool


class GpuPaddle:
    """Keep a stalled GPU driver outside the decoding and OCR process."""
    def __init__(self, adapter):
        self.device = "CPU"
        self.fallback = None
        self.first = True
        self.child = subprocess.Popen([sys.executable, "-B", str(ROOT / "gpu_worker.py"), str(adapter)],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)

    def _request(self, method, images):
        if self.child is not None:
            child = self.child
            reply = queue.Queue(maxsize=1)

            def communicate():
                try:
                    child.stdin.write(struct.pack("<BB", method, len(images)))
                    for image in images:
                        child.stdin.write(struct.pack("<II", *image.shape))
                        child.stdin.write(image.tobytes())
                    child.stdin.flush()
                    reply.put(json.loads(child.stdout.readline()))
                except (OSError, ValueError):
                    reply.put(None)

            thread = threading.Thread(target=communicate, daemon=True)
            thread.start()
            try:
                result = reply.get(timeout=9 if self.first else 2.5)
            except queue.Empty:
                result = None
            self.first = False
            if result is not None and result.get("device") == "DirectML":
                self.device = "DirectML"
                return result["value"]
            self.close()
            thread.join(timeout=.3)
        if self.fallback is None:
            self.fallback = PaddleOcr()
        self.device = "CPU fallback"
        return self.fallback.read(images) if method == 1 else self.fallback.boxes(images[0])

    def read(self, images):
        return self._request(1, images)

    def boxes(self, image):
        return self._request(2, [image])

    def close(self):
        if self.child is not None:
            child, self.child = self.child, None
            if child.poll() is None:
                child.kill()
            child.wait()


class Reader:
    def __init__(self, glyph, gpu=False, fast=False, adapter=0):
        self.fast = fast
        self.paddle = GpuPaddle(adapter) if gpu and "DmlExecutionProvider" in ort.get_available_providers() else PaddleOcr()
        try:
            self.win = WindowsOcr()
        except OSError:
            self.win = None
        self.glyph = glyph

    def close(self):
        if isinstance(self.paddle, GpuPaddle):
            self.paddle.close()
        if self.win:
            self.win.close()

    def in_layout(self, box, shape):
        x0, y0, x1, y1 = box
        h, w = shape
        height, width = y1 - y0, x1 - x0
        return (
            self.glyph * .47 <= height <= self.glyph * 1.95 and width >= self.glyph * .35
            and abs((x0 + x1) / 2 - w / 2) <= max(w * .19, self.glyph * 1.6)
            and y1 > h * .13 and y0 < h * .91
        )

    def _rank(self, readings, native):
        scores = {}
        for text, mean, low in readings:
            if chinese(text):
                value = .86 * mean + .14 * low
                scores.setdefault(text, []).append(value)
        if native:
            scores.setdefault(native, []).append(.76)
        if not scores:
            return "", 0.0
        def strength(word):
            values = scores[word]
            agreement = min(.105, .037 * (len(values) - 1))
            return max(values) + agreement + (.015 if word == native else 0)
        selected = max(scores, key=strength)
        return selected, min(1.0, strength(selected))

    def _candidate(self, image, box, native, native_agreement=False):
        x0, y0, x1, y1 = box
        h, w = image.shape
        pad = max(3, round(self.glyph * .17))
        center = w / 2
        if abs((x0 + x1) / 2 - center) <= self.glyph * .72:
            half = max(center - x0, x1 - center)
            x0, x1 = round(center - half), round(center + half)
        crop = image[max(0, y0 - pad):min(h, y1 + pad), max(0, x0 - pad):min(w, x1 + pad)]
        if min(crop.shape) < 2:
            return None
        contrast = np.clip((249 - crop.astype(np.int16)) * 3, 0, 255).astype(np.uint8)
        mask = np.where(stencil(crop), 0, 255).astype(np.uint8)
        readings = self.paddle.read([crop, contrast, mask])
        text, confidence = self._rank(readings, native)
        if (native_agreement and len(native) >= 3 and len(text) == len(native)
                and len(CJK.findall(native)) == len(native) and sum(a != b for a, b in zip(native, text)) == 1):
            alternate = [bottom for candidate, _, bottom in readings if candidate == text]
            if alternate and max(alternate) < .91:
                text, confidence = native, .90
        if not text or confidence < .75 or len(text) > 65:
            return None
        native_conflict = native and native != text
        paddle_conflict = any(candidate != text and mean >= .89 for candidate, mean, _ in readings)
        return Reading(text, confidence, (x0, y0, x1, y1), bool(confidence < .88 or native_conflict or paddle_conflict))

    def read(self, image, mask, detector=True):
        readings = []
        h, w = image.shape
        if self.win:
            masks = (np.where(mask, 0, 255).astype(np.uint8), image)
            native_boxes = {}
            for version, canvas in enumerate(masks):
                border = 255 if version == 0 else 0
                for padded_box, original in self.win.read(np.pad(canvas, 10, constant_values=border)):
                    if not chinese(original):
                        continue
                    box = tuple(value - 10 for value in padded_box)
                    if not self.in_layout(box, image.shape):
                        continue
                    x0, _, x1, _ = box
                    if (x1 - x0) < len(original) * self.glyph * .30:
                        continue
                    native_boxes.setdefault(original, {})[version] = box
                if self.fast and version == 0 and len(native_boxes) == 1:
                    text, boxes = next(iter(native_boxes.items()))
                    candidate = self._candidate(image, boxes[0], text)
                    if candidate and candidate.text == text and not candidate.review and candidate.score >= .94:
                        return [candidate]
            for original, boxes in sorted(native_boxes.items(), key=lambda entry: (len(entry[1]), len(entry[0])), reverse=True)[:3]:
                box = next(iter(boxes.values()))
                candidate = self._candidate(image, box, original, len(boxes) == 2)
                if candidate:
                    readings.append(candidate)
        if detector and (not readings or max(item.score for item in readings) < .88):
            boxes = [box for box in self.paddle.boxes(image) if self.in_layout(box, image.shape)]
            for box in sorted(boxes, key=lambda b: abs((b[0] + b[2]) / 2 - w / 2))[:3]:
                item = self._candidate(image, box, "")
                if item and item.score >= .86:
                    readings.append(item)
        readings.sort(key=lambda item: item.score, reverse=True)
        accepted = []
        for item in readings:
            x0, y0, x1, y1 = item.box
            if any(min(y1, old.box[3]) - max(y0, old.box[1]) > min(y1 - y0, old.box[3] - old.box[1]) * .4 for old in accepted):
                continue
            accepted.append(item)
        return sorted(accepted[:2], key=lambda item: item.box[1])
