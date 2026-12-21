"""
Uploading new character and monster clips from the tracker's Upload tab.

The browser sends each file as the raw body of PUT /api/upload, so a large
clip streams straight into its own private quarantine folder (no multipart parsing,
no size held in memory). Then, per file:
  1. quarantine checks (quarantine.py): MP4 structure, tracks, full decode, optional
     virus scan, polar strips refused; the result is a freshly rebuilt clip
     (video only, no metadata, MP4 index at the front so it starts playing sooner)
  2. make a card thumbnail from the rebuilt clip
  3. write the optional .json sidecar (tags / notes)
  4. hand the rebuilt clip to the clip store: written into media/, or uploaded to the cloud
The caller deletes the quarantine folder afterwards, whatever happened.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from quarantine import (POLAR_MIN_ASPECT, POLAR_REFUSED, CheckSettings, UploadError,  # noqa: F401
                        check_upload, polar_problem, run_tool)
from storage import (KIND_FOLDERS, POLAR_FOLDER, THUMB_FOLDERS, ClipStore, clean_render_name,
                     library_path)

NAME_MAX_LENGTH = 120
TAGS_MAX = 30                   # tags per clip
TAG_MAX_LENGTH = 40
NOTES_MAX_LENGTH = 500
_FORBIDDEN_NAME_CHARS = re.compile(r'[/\\:*?"<>|\x00-\x1f]')


@dataclass
class UploadResult:
    slug: str
    name: str
    kind: str
    path: str
    replaced: bool
    warnings: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)       # quarantine checks passed
    campaign: str = ""                                    # characters/<campaign>/, "" = none

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def clean_name(raw: str) -> str:
    """Keep names as people write them ("Mind Flayer (Arcanist)", "Will-o'-Wisp"), but safe as a file name."""
    name = _FORBIDDEN_NAME_CHARS.sub(" ", raw)
    name = " ".join(name.split()).strip(" .")
    if not name:
        raise UploadError("The name is empty")
    if len(name) > NAME_MAX_LENGTH:
        raise UploadError(f"The name is longer than {NAME_MAX_LENGTH} characters")
    if name.lower() == "idle":
        raise UploadError('"idle" is reserved for the between-fights clip')
    return name


def clean_campaign(raw: str) -> str:
    """A campaign (group) name for characters/<campaign>/: same rules as a creature name, "" = none."""
    if not raw.strip():
        return ""
    try:
        campaign = clean_name(raw)
    except UploadError as error:
        raise UploadError(str(error).replace("The name", "The campaign name")) from None
    if campaign.lower() in (POLAR_FOLDER, *THUMB_FOLDERS):
        raise UploadError(f'"{campaign}" is a reserved folder name; choose another campaign name')
    return campaign


def probe(path: Path) -> dict[str, Any]:
    """Width, height, duration and codec of the first video stream, or UploadError."""
    if not shutil.which("ffprobe"):
        return {}
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height,codec_name:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True)
    data = json.loads(result.stdout or "{}") if result.returncode == 0 else {}
    streams = data.get("streams") or []
    if not streams:
        raise UploadError("This doesn't look like a video file (no video track found)")
    stream = streams[0]
    return {"width": int(stream.get("width") or 0), "height": int(stream.get("height") or 0),
            "codec": stream.get("codec_name", ""),
            "duration": float((data.get("format") or {}).get("duration") or 0)}


def shape_warnings(info: dict[str, Any]) -> list[str]:
    warnings = []
    width, height = info.get("width"), info.get("height")
    if not width or not height:
        return warnings
    if not 0.8 <= width / height <= 1.25:
        warnings.append(f"Clip is {width}×{height}, not square: it will be letterboxed")
    if info.get("codec") not in ("h264", "hevc", "vp9", "av1", ""):
        warnings.append(f"Video codec {info.get('codec')} may not play in the browser; H.264 is safest")
    return warnings


def remux(source: Path, target: Path) -> bool:
    """Lossless rewrite: index first, video only. Returns False if ffmpeg couldn't (keep the original)."""
    if not shutil.which("ffmpeg"):
        return False
    result = subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(source), "-map", "0:v:0", "-c", "copy",
         "-an", "-movflags", "+faststart", str(target)], capture_output=True)
    return result.returncode == 0 and target.exists() and target.stat().st_size > 0


def thumbnail(source: Path, target: Path) -> bool:
    if not shutil.which("ffmpeg"):
        return False
    for seek in ("1", "0"):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", seek, "-i", str(source),
                        "-frames:v", "1", "-vf", "scale=200:-2", "-q:v", "4", str(target)],
                       capture_output=True)
        if target.exists():
            return True
    return False


def clean_tags(tags: list[str], notes: str) -> tuple[list[str], str]:
    tags = [" ".join(_FORBIDDEN_NAME_CHARS.sub(" ", t).split())[:TAG_MAX_LENGTH] for t in tags]
    tags = list(dict.fromkeys(t for t in tags if t))[:TAGS_MAX]
    notes = "".join(ch for ch in notes if ch == "\n" or ch >= " ")[:NOTES_MAX_LENGTH]
    return tags, notes


async def process_upload(store: ClipStore, incoming: Path, *, kind: str, filename: str,
                         name: str | None, tags: list[str], notes: str,
                         settings: CheckSettings, campaign: str = "") -> UploadResult:
    """Check a received file in quarantine and, only if every check passes, add the rebuilt
    clip to the library. `incoming` sits alone in its quarantine folder; the caller deletes
    that folder afterwards whatever happens."""
    if kind not in KIND_FOLDERS:
        raise UploadError("Choose Characters or Monsters")
    guessed_name, _ = clean_render_name(Path(filename).stem)
    final_name = clean_name(name or guessed_name)
    campaign = clean_campaign(campaign) if kind == "character" else ""   # characters/<campaign>/
    tags, notes = clean_tags(tags, notes)

    result = await asyncio.to_thread(check_upload, incoming, filename, settings)
    incoming.unlink(missing_ok=True)                 # the original bytes go no further
    work_dir, clip, extension = result.clip.parent, result.clip, ".mp4"
    warnings = list(result.warnings)

    slug = f"{kind}/{campaign}/{final_name}" if campaign else f"{kind}/{final_name}"
    existing = store.entries.get(slug)
    current = existing.clip if existing else None
    replaced = current is not None
    relative = library_path(kind, final_name, extension, campaign)
    if current is not None:
        if Path(current.path).suffix.lower() == extension:
            relative = current.path          # replace in place, keeping your naming/folders
        else:
            warnings.append(f"The older file {current.path} is a different format and "
                            "is still there; delete it so it can't be picked instead")

    await store.add_file(clip, relative)
    beside = f"{relative.rsplit('/', 1)[0]}/{final_name}"   # sidecars sit next to the clip
    thumb_name = "thumb.jpg"
    for seek in ("1", "0"):                  # very short clips have no frame at 1 s
        await asyncio.to_thread(run_tool, ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
                                           "-ss", seek, "-i", clip.name, "-frames:v", "1",
                                           "-vf", "scale=200:-2", "-q:v", "4", thumb_name],
                                work_dir, settings, 60)
        if (work_dir / thumb_name).exists():
            await store.add_file(work_dir / thumb_name, f"{beside}.jpg")
            break
    if tags or notes:
        sidecar = work_dir / "meta.json"
        previous = store.read_meta(existing) if existing else {}
        previous.update({k: v for k, v in (("tags", tags), ("notes", notes)) if v})
        sidecar.write_text(json.dumps(previous, indent=2, ensure_ascii=False))
        await store.add_file(sidecar, f"{beside}.json")
    return UploadResult(slug=slug, name=final_name, kind=kind, path=relative, replaced=replaced,
                        warnings=warnings, checks=result.checks, campaign=campaign)
