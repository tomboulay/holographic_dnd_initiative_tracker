"""
Convert a square MP4 into the clip format the HD42 / Holoscope fan stores, and back.

Decoded from a capture of the Holoscope app uploading one clip (2026-12-19):

  upload   = u32 LE header  +  one record per frame
  record   = u32 LE length L  +  L bytes:  1600 zero bytes  +  JPEG, zero-padded to a multiple of 4
  JPEG     = 384 x 480 baseline, 4:2:0, quality 95: one polar frame
  polar    = each of the 480 rows is one angle step over half a turn; the 384 columns are
             the two arms of the LED bar, 192 LEDs each, read from the rim inwards:
               columns 192..383: arm A, LED radius 383-col, angle  row/480 * 180 deg
               columns   0..191: arm B, LED radius 191-col, angle (row/480 * 180) + 180 deg
  header   = 11950 for a clip of 230 frames. Taken here to be the duration in ms
             (230 frames / 11.95 s = 19.25 fps). Not yet checked against the source clip.

The 1600 zero bytes per frame are probably an audio slot (silent clips send zeros).
"""
from __future__ import annotations

import json
import shutil
import struct
import subprocess
from io import BytesIO
from pathlib import Path
from typing import Iterator

import numpy as np
from PIL import Image

ROWS, COLS, ARM = 480, 384, 192           # polar frame: angle steps x LEDs (two arms)
AUDIO_BYTES = 1600                        # per-frame block the app fills with zeros
JPEG_QUALITY = 95
DEFAULT_FPS = 230 / 11.95                 # what the app's upload works out to (about 19.25)
SOURCE_SIZE = 2 * ARM                     # square frames are scaled to 384 x 384 first


def polar_maps(mirror: bool = False) -> tuple[np.ndarray, np.ndarray]:
    """For every polar pixel, the (y, x) pixel of the 384x384 square frame it shows."""
    rows, cols = np.mgrid[0:ROWS, 0:COLS].astype(np.float64)
    arm_a = cols >= ARM
    radius = np.where(arm_a, (COLS - 1) - cols, (ARM - 1) - cols) + 0.5     # LED centre, 0.5..191.5
    angle = np.pi * rows / ROWS + np.where(arm_a, 0.0, np.pi)
    centre = SOURCE_SIZE / 2
    x = centre + (-1 if mirror else 1) * radius * np.cos(angle)
    y = centre - radius * np.sin(angle)                                    # image y grows downwards
    xi = np.clip(np.floor(x), 0, SOURCE_SIZE - 1).astype(np.intp)
    yi = np.clip(np.floor(y), 0, SOURCE_SIZE - 1).astype(np.intp)
    return yi, xi


def probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height,nb_frames,r_frame_rate:format=duration",
                          "-of", "json", str(path)], capture_output=True, text=True, check=True)
    data = json.loads(out.stdout)
    stream = (data.get("streams") or [{}])[0]
    return {"width": stream.get("width"), "height": stream.get("height"),
            "duration": float(data.get("format", {}).get("duration") or 0)}


def square_frames(path: Path, fps: float) -> Iterator[np.ndarray]:
    """Decode the clip at `fps`, centre-cropped to a square and scaled to 384x384 RGB."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is not installed")
    vf = (f"fps={fps:.4f},crop='min(iw,ih)':'min(iw,ih)',"
          f"scale={SOURCE_SIZE}:{SOURCE_SIZE}:flags=area,format=rgb24")
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", str(path), "-vf", vf, "-an",
                             "-f", "rawvideo", "-"], stdout=subprocess.PIPE)
    frame_bytes = SOURCE_SIZE * SOURCE_SIZE * 3
    try:
        while True:
            chunk = proc.stdout.read(frame_bytes)
            if len(chunk) < frame_bytes:
                break
            yield np.frombuffer(chunk, np.uint8).reshape(SOURCE_SIZE, SOURCE_SIZE, 3)
    finally:
        proc.stdout.close()
        proc.wait()
        if proc.returncode not in (0, None):
            raise RuntimeError(f"ffmpeg failed on {path.name} (exit {proc.returncode})")


def encode_frame(square: np.ndarray, maps: tuple[np.ndarray, np.ndarray]) -> bytes:
    polar = square[maps[0], maps[1]]
    buffer = BytesIO()
    Image.fromarray(polar).save(buffer, "JPEG", quality=JPEG_QUALITY, subsampling=2)
    jpeg = buffer.getvalue()
    jpeg += b"\x00" * (-len(jpeg) % 4)
    body = b"\x00" * AUDIO_BYTES + jpeg
    return struct.pack("<I", len(body)) + body


def encode_clip(path: Path, fps: float = DEFAULT_FPS, mirror: bool = False) -> bytes:
    """The whole upload payload (header + frame records) for a square clip."""
    maps = polar_maps(mirror)
    records = [encode_frame(frame, maps) for frame in square_frames(path, fps)]
    if not records:
        raise RuntimeError(f"{path.name}: no frames decoded")
    duration_ms = round(len(records) * 1000 / fps)
    return struct.pack("<I", duration_ms) + b"".join(records)


def decode_records(payload: bytes) -> tuple[int, list[bytes]]:
    """Header value and the JPEG of each frame (for checking captures and our own output)."""
    header = struct.unpack("<I", payload[:4])[0]
    offset, jpegs = 4, []
    while offset + 4 <= len(payload):
        length = struct.unpack("<I", payload[offset:offset + 4])[0]
        if length == 0 or offset + 4 + length > len(payload):
            break
        body = payload[offset + 4: offset + 4 + length]
        jpeg = body[AUDIO_BYTES:]
        jpegs.append(jpeg[:jpeg.rfind(b"\xff\xd9") + 2])
        offset += 4 + length
    return header, jpegs


def polar_to_square(polar: np.ndarray, size: int = SOURCE_SIZE, mirror: bool = False) -> np.ndarray:
    """Preview: what a polar frame looks like on the fan."""
    ys, xs = np.mgrid[0:size, 0:size].astype(np.float64)
    scale = ARM / (size / 2)
    dx = (xs + 0.5 - size / 2) * scale * (-1 if mirror else 1)
    dy = (size / 2 - (ys + 0.5)) * scale
    radius = np.hypot(dx, dy)
    angle = np.mod(np.arctan2(dy, dx), 2 * np.pi)
    arm_a = angle < np.pi
    row = (np.where(arm_a, angle, angle - np.pi) / np.pi * ROWS).astype(np.intp) % ROWS
    col = np.where(arm_a, (COLS - 1) - radius, (ARM - 1) - radius)
    inside = (radius < ARM)
    col = np.clip(np.floor(col), 0, COLS - 1).astype(np.intp)
    out = np.zeros((size, size, 3), np.uint8)
    out[inside] = polar[row[inside], col[inside]]
    return out


if __name__ == "__main__":       # python3 holoscope_format.py clip.mp4 out.bin  (or  --preview capture.bin)
    import sys
    if sys.argv[1] == "--preview":
        header, jpegs = decode_records(Path(sys.argv[2]).read_bytes())
        print(f"header {header}, {len(jpegs)} frames")
        polar = np.asarray(Image.open(BytesIO(jpegs[len(jpegs) // 2])).convert("RGB"))
        Image.fromarray(polar_to_square(polar)).save(sys.argv[3] if len(sys.argv) > 3 else "preview.png")
    else:
        data = encode_clip(Path(sys.argv[1]))
        Path(sys.argv[2]).write_bytes(data)
        print(f"{len(data)} bytes")
