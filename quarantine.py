"""
Quarantine checks for uploaded clips.

An upload is written to its own private folder under quarantine/ (outside media/, so it
is never listed or served) and must pass every check below before anything reaches the
library. The first failed check rejects the file, and the caller deletes it.

  1. name        .mp4 / .m4v only
  2. structure   the file is a well-formed MP4 from first byte to last: it starts with an
                 'ftyp' block naming an MP4 brand (a QuickTime .mov is refused), is made only
                 of known top-level MP4 blocks whose sizes add up exactly to the file size
                 (nothing hidden before, between or after them: no "polyglot" files that are
                 also a zip, script or program), and has one 'moov' and media data
  3. streams     ffprobe: exactly one video track (H.264, HEVC, AV1 or VP9), audio optional,
                 nothing else (no subtitles, data, attachments or cover art); sane size and
                 length (upload_max_pixels, upload_max_seconds)
  4. decode      ffmpeg decodes every frame of the video; any decoding error rejects it
  5. virus scan  ClamAV, if installed (upload_virus_scan: auto | required | off)
  6. rebuild     the library gets a NEW file written by ffmpeg: only the video track,
                 copied frame by frame, with all metadata, chapters, audio and any other
                 data left behind. The uploaded bytes themselves never reach the library.
                 The rebuilt file is checked again (2 and 3).

ffprobe/ffmpeg are the only programs that read the untrusted file. They run with low
priority, CPU/memory/file-size limits and a timeout, and (where bubblewrap is installed,
as on Raspberry Pi OS) in a sandbox with no network and no access to anything but that
upload's quarantine folder (upload_sandbox: auto | required | off).

Without ffmpeg/ffprobe, uploads are refused (fail closed).

No checker can prove a file harmless; what this guarantees is that only a clean, freshly
written, standard MP4 video that decodes without errors is added.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import struct
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("holo.quarantine")

UPLOAD_EXTENSIONS = (".mp4", ".m4v")
VIDEO_CODECS = ("h264", "hevc", "av1", "vp9")
MP4_BRANDS = {b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6", b"iso7", b"iso8", b"iso9",
              b"mp41", b"mp42", b"avc1", b"hvc1", b"hev1", b"av01", b"M4V ", b"M4VH", b"M4VP",
              b"dash", b"mmp4", b"MSNV"}
TOP_LEVEL_BOXES = {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"uuid", b"udta", b"meta",
                   b"moof", b"mfra", b"sidx", b"ssix", b"styp", b"pdin", b"emsg", b"prft"}
POLAR_MIN_ASPECT = 2.5            # wider than 2.5:1 is an old polar strip (1600x384 is 4.17:1)
POLAR_REFUSED = "polar strips are no longer used; upload the square render (the fan converts it itself)"


class UploadError(Exception):
    """A problem with the uploaded file that the person should see."""


@dataclass
class CheckSettings:
    sandbox: str = "auto"         # auto | required | off  (bubblewrap)
    virus_scan: str = "auto"      # auto | required | off  (ClamAV)
    max_seconds: float = 600
    max_pixels: int = 4096        # largest width or height
    memory_mb: int = 2048         # per ffmpeg/ffprobe run
    timeout_s: float = 300

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> "CheckSettings":
        def mode(key: str) -> str:
            value = config.get(key, "auto")
            value = "off" if value is False else str(value).lower()    # YAML reads a bare off as False
            if value not in ("auto", "required", "off"):
                raise ValueError(f"{key} must be auto, required or off")
            return value
        return cls(sandbox=mode("upload_sandbox"), virus_scan=mode("upload_virus_scan"),
                   max_seconds=float(config.get("upload_max_seconds", 600)),
                   max_pixels=int(config.get("upload_max_pixels", 4096)))


@dataclass
class CheckResult:
    clip: Path                    # the rebuilt clip, inside the quarantine folder
    info: dict[str, Any]          # width, height, codec, duration
    checks: list[str] = field(default_factory=list)       # what passed, for the person uploading
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# 2. MP4 structure
# --------------------------------------------------------------------------
def scan_boxes(path: Path) -> list[tuple[bytes, int, int]]:
    """The file's top-level MP4 blocks [(type, offset, size)], or UploadError if it isn't a clean MP4."""
    total = path.stat().st_size
    boxes: list[tuple[bytes, int, int]] = []
    with path.open("rb") as handle:
        offset = 0
        while offset < total:
            handle.seek(offset)
            header = handle.read(8)
            if len(header) < 8:
                raise UploadError(f"{len(header)} stray bytes at the end of the file")
            size, kind = struct.unpack(">I4s", header)
            header_length = 8
            if size == 1:
                large = handle.read(8)
                if len(large) < 8:
                    raise UploadError("the file is cut off")
                size, header_length = struct.unpack(">Q", large)[0], 16
            elif size == 0:
                size = total - offset                        # "to the end of the file"
            if not boxes and kind != b"ftyp":
                raise UploadError("not an MP4 file (it doesn't start with an MP4 header)")
            if not all(32 <= byte < 127 for byte in kind):
                raise UploadError(f"unreadable data at byte {offset:,}: not part of an MP4")
            if kind not in TOP_LEVEL_BOXES:
                raise UploadError(f"unexpected '{kind.decode()}' block at byte {offset:,}: not part of a normal MP4")
            if size < header_length:
                raise UploadError(f"damaged '{kind.decode()}' block at byte {offset:,}")
            if offset + size > total:
                raise UploadError("the file is cut off (incomplete upload or damaged file)")
            if kind == b"ftyp":
                if boxes:
                    raise UploadError("a second MP4 header inside the file")
                if not 16 <= size <= 1024:
                    raise UploadError("damaged MP4 header")
                handle.seek(offset + header_length)
                body = handle.read(size - header_length)
                major, brands = body[:4], {body[i:i + 4] for i in range(8, len(body) - 3, 4)}
                if major == b"qt  ":
                    raise UploadError("this is a QuickTime .mov, not an MP4: export it as MP4 (H.264)")
                if not ({major} | brands) & MP4_BRANDS:
                    raise UploadError(f"not an MP4 video (file type '{major.decode(errors='replace')}')")
            boxes.append((kind, offset, size))
            offset += size
    kinds = [kind for kind, _, _ in boxes]
    if kinds.count(b"moov") != 1:
        raise UploadError("not a playable MP4 (missing or repeated index block 'moov')")
    if b"mdat" not in kinds and b"moof" not in kinds:
        raise UploadError("not a playable MP4 (no video data)")
    return boxes


# --------------------------------------------------------------------------
# Running ffmpeg / ffprobe on untrusted input
# --------------------------------------------------------------------------
_sandbox_works: bool | None = None


def _bwrap_prefix(work_dir: Path) -> list[str]:
    prefix = ["bwrap", "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
              "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin"]
    if Path("/lib64").exists():
        prefix += ["--symlink", "usr/lib64", "/lib64"]
    for extra in ("/etc/alternatives", "/etc/ld.so.cache", "/etc/ld.so.conf", "/etc/ld.so.conf.d"):
        prefix += ["--ro-bind-try", extra, extra]
    return prefix + ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                     "--bind", str(work_dir), "/work", "--chdir", "/work",
                     "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--"]


def _sandbox_available(work_dir: Path) -> bool:
    global _sandbox_works
    if _sandbox_works is None:
        _sandbox_works = False
        if shutil.which("bwrap"):
            try:
                _sandbox_works = subprocess.run(_bwrap_prefix(work_dir) + ["true"], capture_output=True,
                                                timeout=20).returncode == 0
            except (OSError, subprocess.SubprocessError):
                pass
        log.info("Upload sandbox (bubblewrap): %s", "available" if _sandbox_works else "not available")
    return _sandbox_works


def run_tool(arguments: list[str], work_dir: Path, settings: CheckSettings,
             timeout_s: float | None = None) -> subprocess.CompletedProcess:
    """Run ffmpeg/ffprobe on files in work_dir (referred to by bare file names).

    Low priority, CPU/memory/output-size limits, a timeout, and a no-network sandbox that
    sees only work_dir when bubblewrap works."""
    timeout_s = timeout_s or settings.timeout_s
    command = list(arguments)
    use_sandbox = settings.sandbox != "off" and _sandbox_available(work_dir)
    if settings.sandbox == "required" and not use_sandbox:
        raise UploadError("uploads need the bubblewrap sandbox, which isn't working on this Pi "
                          "(sudo apt install bubblewrap, or set upload_sandbox: auto)")
    if use_sandbox:
        command = _bwrap_prefix(work_dir) + command
    if shutil.which("prlimit"):
        command = ["prlimit", f"--as={settings.memory_mb * 1024 * 1024}", f"--cpu={int(timeout_s) + 10}",
                   f"--fsize={8 * 1024 ** 3}", "--"] + command
    if shutil.which("nice"):
        command = ["nice", "-n", "10"] + command
    try:
        return subprocess.run(command, cwd=work_dir, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        raise UploadError(f"checking took longer than {timeout_s:.0f} s: is the file damaged?") from None


# --------------------------------------------------------------------------
# 3. Streams
# --------------------------------------------------------------------------
def probe_streams(name: str, work_dir: Path, settings: CheckSettings) -> dict[str, Any]:
    result = run_tool(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", name],
                      work_dir, settings, timeout_s=60)
    try:
        data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    if result.returncode != 0 or not data.get("streams"):
        detail = (result.stderr or "").strip().splitlines()
        raise UploadError("not a readable video" + (f" ({detail[-1]})" if detail else ""))
    streams = data["streams"]
    other = sorted({s.get("codec_type", "unknown") for s in streams} - {"video", "audio"})
    if other:
        raise UploadError(f"contains a {' and '.join(other)} track: only video (and audio) is allowed")
    if any((s.get("disposition") or {}).get("attached_pic") for s in streams):
        raise UploadError("contains an embedded picture: only video is allowed")
    videos = [s for s in streams if s.get("codec_type") == "video"]
    if len(videos) != 1:
        raise UploadError(f"has {len(videos)} video tracks: exactly one is allowed")
    video = videos[0]
    codec = video.get("codec_name", "")
    if codec not in VIDEO_CODECS:
        raise UploadError(f"video codec '{codec}' isn't allowed: export as H.264")
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    if not (16 <= width <= settings.max_pixels and 16 <= height <= settings.max_pixels):
        raise UploadError(f"{width}×{height} is outside the allowed size (16 to {settings.max_pixels} pixels)")
    duration = float((data.get("format") or {}).get("duration") or video.get("duration") or 0)
    if not 0 < duration <= settings.max_seconds:
        raise UploadError(f"length {duration:.1f} s is outside the allowed range (up to {settings.max_seconds:.0f} s)")
    format_name = (data.get("format") or {}).get("format_name", "")
    if "mp4" not in format_name.split(","):
        raise UploadError(f"not an MP4 (container '{format_name}')")
    return {"width": width, "height": height, "codec": codec, "duration": duration,
            "audio": any(s.get("codec_type") == "audio" for s in streams)}


def polar_problem(filename: str, info: dict[str, Any]) -> str | None:
    """Why this file looks like an old polar strip, or None."""
    from storage import clean_render_name
    if clean_render_name(Path(filename).stem)[1]:
        return f"{filename} is marked as a polar clip: {POLAR_REFUSED}"
    width, height = info.get("width"), info.get("height")
    if width and height and width / height >= POLAR_MIN_ASPECT:
        return f"{filename} is {width}×{height}, a polar strip: {POLAR_REFUSED}"
    return None


# --------------------------------------------------------------------------
# 4. Decode, 5. virus scan, 6. rebuild
# --------------------------------------------------------------------------
def decode_all(name: str, work_dir: Path, settings: CheckSettings, duration: float) -> None:
    result = run_tool(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-i", name,
                       "-map", "0:v:0", "-f", "null", "-"], work_dir, settings,
                      timeout_s=min(settings.timeout_s, 60 + duration * 10))
    errors = [line for line in (result.stderr or "").strip().splitlines() if line.strip()]
    if result.returncode != 0 or errors:
        raise UploadError("the video doesn't decode cleanly (damaged or tampered): "
                          + (errors[0][:160] if errors else f"ffmpeg exit {result.returncode}"))


def virus_scan(path: Path, settings: CheckSettings) -> str | None:
    """ClamAV verdict: a 'passed' note, None if skipped, or UploadError."""
    if settings.virus_scan == "off":
        return None
    scanner = shutil.which("clamdscan") or shutil.which("clamscan")
    if scanner is None:
        if settings.virus_scan == "required":
            raise UploadError("virus scanning is required but ClamAV isn't installed")
        return None
    command = [scanner, "--no-summary", "--infected"]
    if scanner.endswith("clamdscan"):
        command.append("--fdpass")
    result = subprocess.run(command + [str(path)], capture_output=True, text=True, timeout=600)
    if result.returncode == 1:
        found = (result.stdout or "").strip().split(":", 1)[-1].strip()
        raise UploadError(f"virus scanner flagged the file: {found or 'infected'}")
    if result.returncode != 0:
        if settings.virus_scan == "required":
            raise UploadError(f"virus scan failed: {(result.stderr or result.stdout).strip()[-160:]}")
        log.warning("Virus scan failed, continuing (upload_virus_scan: auto): %s", result.stderr.strip())
        return None
    return "virus scan (ClamAV): clean"


def rebuild(name: str, output: str, work_dir: Path, settings: CheckSettings) -> None:
    result = run_tool(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-i", name,
                       "-map", "0:v:0", "-c", "copy", "-an", "-sn", "-dn",
                       "-map_metadata", "-1", "-map_chapters", "-1",
                       "-fflags", "+bitexact", "-movflags", "+faststart", "-f", "mp4", output],
                      work_dir, settings)
    if result.returncode != 0 or not (work_dir / output).exists():
        raise UploadError("couldn't rebuild the video: " + (result.stderr or "").strip()[-160:])


# --------------------------------------------------------------------------
# All checks
# --------------------------------------------------------------------------
def check_upload(incoming: Path, filename: str, settings: CheckSettings) -> CheckResult:
    """Check an upload sitting in its own quarantine folder; return the rebuilt clean clip.

    Raises UploadError at the first failed check. Everything stays in incoming.parent."""
    work_dir = incoming.parent
    if Path(filename).suffix.lower() not in UPLOAD_EXTENSIONS:
        raise UploadError(f"only MP4 files ({', '.join(UPLOAD_EXTENSIONS)}) can be uploaded")
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        raise UploadError("uploads are switched off: ffmpeg isn't installed on the Pi (sudo apt install ffmpeg)")
    checks = ["file type: .mp4"]

    boxes = scan_boxes(incoming)
    checks.append(f"MP4 structure: {len(boxes)} blocks, nothing hidden before, between or after them")

    info = probe_streams(incoming.name, work_dir, settings)
    if problem := polar_problem(filename, info):
        raise UploadError(problem)
    checks.append(f"tracks: one {info['codec'].upper()} video {info['width']}×{info['height']}, "
                  f"{info['duration']:.1f} s" + (", audio (removed)" if info["audio"] else ""))

    decode_all(incoming.name, work_dir, settings, info["duration"])
    checks.append("every frame decodes without errors")

    if scanned := virus_scan(incoming, settings):
        checks.append(scanned)

    clean_name = "clean.mp4"
    rebuild(incoming.name, clean_name, work_dir, settings)
    clean = work_dir / clean_name
    scan_boxes(clean)
    clean_info = probe_streams(clean_name, work_dir, settings)
    if (clean_info["width"], clean_info["height"], clean_info["codec"]) != (info["width"], info["height"], info["codec"]):
        raise UploadError("the rebuilt video doesn't match the upload")
    dropped = incoming.stat().st_size - clean.stat().st_size
    checks.append("rebuilt as a new file: video only, metadata removed"
                  + (f" ({dropped:,} bytes of other data left behind)" if dropped > 4096 else ""))

    warnings = []
    if not 0.8 <= info["width"] / info["height"] <= 1.25:
        warnings.append(f"Clip is {info['width']}×{info['height']}, not square: it will be letterboxed")
    if info["codec"] != "h264":
        warnings.append(f"Video codec {info['codec']} may not play in every browser; H.264 is safest")
    if settings.sandbox != "off" and not _sandbox_works:
        warnings.append("checked without the sandbox (bubblewrap not available)")
    return CheckResult(clip=clean, info=clean_info, checks=checks, warnings=warnings)


def make_quarantine_folder(root: Path) -> Path:
    """A new private folder for one upload."""
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    import uuid
    folder = root / uuid.uuid4().hex
    folder.mkdir(mode=0o700)
    return folder


def empty_quarantine(root: Path) -> int:
    """Delete leftovers (e.g. after a crash mid-check). Returns how many were removed."""
    if not root.is_dir():
        return 0
    count = 0
    for item in root.iterdir():
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)
        count += 1
    return count
