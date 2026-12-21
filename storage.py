"""
Where the clips live: a local folder, or a cloud folder (Google Drive, Dropbox,
OneDrive, S3, ...) reached through rclone.

Both backends expose the same layout:
    idle.mp4                      optional, plays between fights
    characters/<Name>.mp4         square clip (the fan converts it itself; also shown on the monitor)
    monsters/<Name>.mp4           (+ optional <Name>.json / .png / .jpg / .webp sidecars)

One square clip per creature. Polar strips (the old 1600x384 hologram format) are
no longer used: anything in a polar/ folder or named "Goblin_polar.mp4",
"Goblin - Polar.mp4", "Goblin (polar).mp4" is ignored. A "_flat", "_square" or
"_monitor" marker is dropped from the name, so "Goblin_square.mp4" is the Goblin.

Cloud backend (rclone)
----------------------
* Listing: `rclone lsjson -R` of the cloud folder, saved to cache/library_index.json
  so the Pi still starts (and runs from cached clips) with no internet.
* Sidecars (.json and thumbnail images) are small and are mirrored in one
  `rclone copy` per rescan.
* Clips are downloaded on demand into cache/ the first time they're needed:
  when a creature is added to initiative (prefetch), when the hologram page
  preloads whoever is next, or at the latest when its turn comes. A clip that
  changed in the cloud (new size or time) is downloaded again.
* The cache is capped (cache_max_gb); least recently used clips are evicted,
  never ones in the current fight.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger("holo.storage")

VIDEO_EXTENSIONS = (".mp4", ".webm", ".mov", ".m4v")
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
KIND_FOLDERS = {"character": "characters", "monster": "monsters"}
FOLDER_KINDS = {folder: kind for kind, folder in KIND_FOLDERS.items()}


POLAR_FOLDER = "polar"                                      # old polar-strip folders: ignored
THUMB_FOLDERS = ("thumbnails", "thumbs")                    # optional image tree mirroring the clip folders
STATIC_FOLDER = "static"                                    # media/static/<any>.mp4: plays between fights
# A trailing marker such as "_polar", " - Polar", "(polar)", ".flat", "-square", "_nonpolar"
_MARKER_SUFFIX = re.compile(
    r"^(?P<base>.+?)[\s_\-.]+[\(\[]?(?P<tag>non[\s_\-]?polar|polar|flat|square|monitor)[\)\]]?$", re.I)
# Blender's frame-range suffix: "Goblin0001-0240", "Goblin_001-120"
BLENDER_FRAME_SUFFIX = re.compile(r"[_\- ]?\d{3,6}-\d{3,6}$")


def split_marker(stem: str) -> tuple[str, bool]:
    """'Goblin_polar' -> ('Goblin', True); 'Goblin_square' / 'Goblin' -> ('Goblin', False)."""
    match = _MARKER_SUFFIX.match(stem.strip())
    if not match:
        return stem.strip(), False
    return match.group("base").strip(), match.group("tag").lower() == "polar"


def clean_render_name(stem: str) -> tuple[str, bool]:
    """A render's file stem -> (creature name, is it marked polar). Strips Blender's frame range first."""
    stem = BLENDER_FRAME_SUFFIX.sub("", stem).strip() or stem
    name, polar = split_marker(stem)
    return BLENDER_FRAME_SUFFIX.sub("", name).strip() or name, polar


def library_path(kind: str, name: str, extension: str = ".mp4", campaign: str = "") -> str:
    """Canonical place for a clip: monsters/Goblin.mp4, characters/<campaign>/Thorin.mp4 (idle.mp4)."""
    folder = "" if kind == "idle" else KIND_FOLDERS[kind] + "/"
    if campaign:
        folder += campaign + "/"
    return f"{folder}{name}{extension}"


def campaign_of(entry: "ClipEntry") -> str:
    """A character's campaign: the first folder inside characters/ ("" = not in a campaign)."""
    return entry.folders[0] if entry.kind == "character" and entry.folders else ""


@dataclass
class ClipFile:
    path: str                       # relative to the library root, e.g. "monsters/Goblin.mp4"
    size: int = 0
    mtime: float = 0.0


@dataclass
class ClipEntry:
    kind: str                       # character | monster | idle
    stem: str                       # path inside the kind folder, no extension/marker: "Goblin" or
                                    # "Monster_Manual_2025/Goblin Warrior/Goblin Warrior" (nested libraries)
    clip: ClipFile | None = None    # the square clip
    image: str | None = None        # relative path of a supplied thumbnail
    meta_file: str | None = None    # relative path of the .json sidecar

    @property
    def slug(self) -> str:
        return "__idle__" if self.kind == "idle" else f"{self.kind}/{self.stem}"

    @property
    def video(self) -> str:
        """The clip's path - for messages."""
        return self.clip.path if self.clip else ""

    @property
    def name_stem(self) -> str:
        """The file name part: the creature's name."""
        return self.stem.rsplit("/", 1)[-1]

    @property
    def folders(self) -> list[str]:
        """Folders between the kind folder and the file (nested libraries)."""
        return self.stem.split("/")[:-1]


def entries_from_listing(files: list[tuple[str, int, float]]) -> dict[str, ClipEntry]:
    """
    Turn (relative path, size, mtime) rows into ClipEntry objects keyed by slug.

    Clips may sit at any depth inside characters/ and monsters/. The file name is the creature's
    name; the folders keep same-named creatures apart. Old polar strips are skipped: any file
    under a polar/ folder, and videos named with a polar marker (Goblin_polar.mp4).
    Images (thumbnails) sit beside the clip with the same name, or in a thumbnails/ tree
    mirroring the clip folders; an image there with a unique file name also matches by name.
    """
    entries: dict[str, ClipEntry] = {}
    static_clip: ClipFile | None = None                       # first clip in static/
    sidecars: dict[tuple[str, str], dict[str, str]] = {}
    loose_images: dict[tuple[str, str], list[str]] = {}       # (kind, lowercase name) -> thumbnails/ images
    for relative, size, mtime in files:
        parts = relative.split("/")
        if any(part.startswith(".") for part in parts) or any(p.lower() == POLAR_FOLDER for p in parts[:-1]):
            continue
        stem, dot, extension = parts[-1].rpartition(".")
        if not dot:
            continue
        extension = f".{extension.lower()}"

        base, polar = split_marker(stem)
        if polar and extension in VIDEO_EXTENSIONS:          # Goblin_polar.mp4: an old polar strip
            continue
        if parts[0].lower() == STATIC_FOLDER:                # static/<any name>.mp4
            if extension in VIDEO_EXTENSIONS and len(parts) == 2:
                if static_clip is None or relative.lower() < static_clip.path.lower():   # first by name
                    static_clip = ClipFile(relative, size, mtime)
            continue
        if parts[0] not in FOLDER_KINDS:                     # library root: only idle clips
            if len(parts) == 1 and base.lower() == "idle" and extension in VIDEO_EXTENSIONS:
                entry = entries.setdefault("__idle__", ClipEntry(kind="idle", stem="idle"))
                entry.clip = entry.clip or ClipFile(relative, size, mtime)
            continue

        kind = FOLDER_KINDS[parts[0]]
        inner = parts[1:]
        in_thumbs = False
        if len(inner) >= 2 and inner[0].lower() in THUMB_FOLDERS:            # monsters/thumbnails/<tree>
            in_thumbs, inner = True, inner[1:]
        key = "/".join([*inner[:-1], base])

        if extension in VIDEO_EXTENSIONS:
            if in_thumbs:
                continue
            entry = entries.setdefault(f"{kind}/{key}", ClipEntry(kind=kind, stem=key))
            entry.clip = entry.clip or ClipFile(relative, size, mtime)
        elif extension in IMAGE_EXTENSIONS:
            image_key = "/".join([*inner[:-1], stem])
            sidecars.setdefault((kind, image_key), {}).setdefault("image", relative)
            if in_thumbs:
                loose_images.setdefault((kind, stem.lower()), []).append(relative)
        elif extension == ".json" and not in_thumbs:
            sidecars.setdefault((kind, key), {})["meta"] = relative
    if static_clip:                                           # static/ wins over idle.mp4
        idle = entries.setdefault("__idle__", ClipEntry(kind="idle", stem="idle"))
        idle.clip = static_clip
    for entry in entries.values():
        extra = sidecars.get((entry.kind, entry.stem), {})
        entry.image = extra.get("image")
        if entry.image is None:
            candidates = loose_images.get((entry.kind, entry.name_stem.lower()), [])
            if len(candidates) == 1:
                entry.image = candidates[0]
        entry.meta_file = extra.get("meta")
    return entries


class ClipStore(ABC):
    """Common interface used by the server and the tools."""

    backend = "base"

    def __init__(self) -> None:
        self.entries: dict[str, ClipEntry] = {}
        self.index: dict[str, tuple[ClipEntry, ClipFile]] = {}   # relative path -> owner
        self.status: dict[str, Any] = {"backend": self.backend, "ok": None, "message": "not scanned yet"}

    def _set_entries(self, rows: list[tuple[str, int, float]]) -> None:
        self.entries = entries_from_listing(rows)
        self.index = {e.clip.path: (e, e.clip) for e in self.entries.values() if e.clip}

    def lookup(self, relative: str) -> tuple[ClipEntry, ClipFile] | None:
        return self.index.get(relative)

    @abstractmethod
    async def add_file(self, source: Path, relative: str) -> None:
        """Put a finished file (clip, thumbnail, sidecar) into the library at `relative`."""

    @abstractmethod
    async def refresh(self) -> dict[str, ClipEntry]:
        """Re-list the library. Must not raise; on failure keep the last good listing."""

    @abstractmethod
    def local_file(self, relative: str) -> Path:
        """Where this file is (or will be) on the Pi."""

    def is_local(self, relative: str) -> bool:
        return self.local_file(relative).exists()

    async def ensure_local(self, relative: str) -> Path:
        """Return a local path, downloading first if needed. Raises if impossible."""
        path = self.local_file(relative)
        if not path.exists():
            raise FileNotFoundError(relative)
        return path

    def read_meta(self, entry: ClipEntry) -> dict[str, Any]:
        if not entry.meta_file:
            return {}
        path = self.local_file(entry.meta_file)
        if not path.exists():
            return {}
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError as error:
            log.warning("Bad JSON in %s: %s", entry.meta_file, error)
            return {}

    async def video_head(self, entry: ClipEntry, max_bytes: int) -> Path | None:
        """A local file with (at least the start of) the clip, for thumbnailing."""
        if entry.clip is None:
            return None
        return self.local_file(entry.clip.path) if self.is_local(entry.clip.path) else None

    def pin(self, relatives: set[str]) -> None:
        """Files the cache must not evict (clips in the current fight)."""

    def cache_summary(self) -> dict[str, Any]:
        return {}


# --------------------------------------------------------------------------
# Local folder
# --------------------------------------------------------------------------
class LocalStore(ClipStore):
    backend = "local"

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root
        for folder in KIND_FOLDERS.values():
            (root / folder).mkdir(parents=True, exist_ok=True)

    async def refresh(self) -> dict[str, ClipEntry]:
        def walk() -> list[tuple[str, int, float]]:
            rows = []

            def add(path: Path) -> None:
                stat = path.stat()
                rows.append((path.relative_to(self.root).as_posix(), stat.st_size, stat.st_mtime))

            static = self.root / STATIC_FOLDER
            for folder in (self.root, static):                                         # idle clips
                if folder.is_dir():
                    for path in folder.iterdir():
                        if path.is_file():
                            add(path)
            for kind_folder in KIND_FOLDERS.values():                                 # any depth
                top = self.root / kind_folder
                for folder, subfolders, names in os.walk(top, followlinks=True):
                    subfolders[:] = sorted(d for d in subfolders if not d.startswith("."))
                    for name in names:
                        if not name.startswith("."):
                            add(Path(folder) / name)
            return rows

        self._set_entries(await asyncio.to_thread(walk))
        self.status = {"backend": "local", "ok": True, "message": f"{self.root}",
                       "at": time.strftime("%H:%M:%S")}
        return self.entries

    def local_file(self, relative: str) -> Path:
        return self.root / relative

    async def add_file(self, source: Path, relative: str) -> None:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.part")
        await asyncio.to_thread(shutil.copy2, source, temporary)
        os.replace(temporary, target)


# --------------------------------------------------------------------------
# Cloud via rclone
# --------------------------------------------------------------------------
class RcloneStore(ClipStore):
    """
    remote:        "gdrive:DnD/Holograms"   (an rclone remote + folder)
    cache_dir:     where downloaded clips are kept on the Pi
    cache_max_gb:  size cap for downloaded clips (sidecars don't count)
    rclone:        path to the rclone binary
    extra_flags:   extra rclone flags, e.g. ["--drive-shared-with-me"] for a shared folder
    """

    backend = "rclone"

    def __init__(self, remote: str, cache_dir: Path, cache_max_gb: float = 20,
                 rclone: str = "rclone", extra_flags: list[str] | None = None,
                 download_workers: int = 2) -> None:
        super().__init__()
        self.remote = remote.rstrip("/")
        self.cache_dir = cache_dir
        self.cache_max_bytes = int(cache_max_gb * 1024 ** 3)
        self.rclone = rclone
        self.extra_flags = extra_flags or []
        self.index_file = cache_dir / "library_index.json"
        self.usage_file = cache_dir / "cache_usage.json"
        self.download_slots = asyncio.Semaphore(download_workers)
        self.locks: dict[str, asyncio.Lock] = {}
        self.pinned: set[str] = set()
        self.usage: dict[str, float] = self._load_usage()
        self.on_download: Callable[[str, str], Any] | None = None   # (relative, "start"|"done"|"error")
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.status = {"backend": "rclone", "ok": None, "message": f"{self.remote}: not scanned yet"}

    # ---- rclone plumbing -------------------------------------------------
    async def _rclone(self, *arguments: str, timeout_s: float = 300) -> str:
        if not shutil.which(self.rclone) and not Path(self.rclone).exists():
            raise RuntimeError("rclone is not installed (run tools/setup_cloud.sh)")
        process = await asyncio.create_subprocess_exec(
            self.rclone, *arguments, *self.extra_flags,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout_s)
        except asyncio.TimeoutError:
            process.kill()
            raise RuntimeError(f"rclone {arguments[0]} timed out after {timeout_s:.0f} s")
        if process.returncode != 0:
            message = stderr.decode(errors="replace").strip().splitlines()
            raise RuntimeError(f"rclone {arguments[0]} failed: {message[-1] if message else process.returncode}")
        return stdout.decode(errors="replace")

    def remote_path(self, relative: str) -> str:
        return f"{self.remote}/{relative}"

    # ---- listing ---------------------------------------------------------
    async def refresh(self) -> dict[str, ClipEntry]:
        started = time.monotonic()
        try:
            listing = json.loads(await self._rclone("lsjson", "-R", "--files-only", "--no-mimetype",
                                                    self.remote, timeout_s=180))
            rows = [(item["Path"], int(item.get("Size", 0)), _parse_time(item.get("ModTime")))
                    for item in listing]
            # Mirror the small sidecars (thumbnails + .json) in one pass.
            await self._rclone("copy", self.remote, str(self.cache_dir),
                               "--ignore-case", "--include", "{characters,monsters}/**.{json,png,jpg,jpeg,webp}",
                               "--max-size", "5M", timeout_s=600)
            self.index_file.write_text(json.dumps(rows))
            self._set_entries(rows)
            self.status = {"backend": "rclone", "ok": True,
                           "message": f"{self.remote}: {len(self.entries)} clips "
                                      f"(listed in {time.monotonic() - started:.1f} s)",
                           "at": time.strftime("%H:%M:%S")}
        except Exception as error:  # noqa: BLE001 - fall back to the last listing
            rows = json.loads(self.index_file.read_text()) if self.index_file.exists() else []
            if rows and not self.entries:
                self._set_entries([tuple(row) for row in rows])
            self.status = {"backend": "rclone", "ok": False,
                           "message": f"Offline - using the saved list ({len(self.entries)} clips; "
                                      f"only downloaded ones can play). {error}",
                           "at": time.strftime("%H:%M:%S")}
            log.error("[rclone] %s", self.status["message"])
        return self.entries

    # ---- files -----------------------------------------------------------
    def local_file(self, relative: str) -> Path:
        return self.cache_dir / relative

    def is_local(self, relative: str) -> bool:
        path = self.local_file(relative)
        if not path.exists():
            return False
        found = self.lookup(relative)
        if found is None or not found[1].size:
            return True
        listed = found[1]
        stat = path.stat()
        # Re-download if the cloud copy changed (rclone keeps the cloud mod time on download).
        return stat.st_size == listed.size and abs(stat.st_mtime - listed.mtime) < 2

    async def add_file(self, source: Path, relative: str) -> None:
        """Upload to the cloud, and keep a copy in the cache so it plays at once."""
        try:
            await self._rclone("copyto", str(source), self.remote_path(relative), timeout_s=1800)
        except RuntimeError as error:
            if re.search(r"insufficient|permission|403|forbidden|read.?only", str(error), re.I):
                raise RuntimeError("the Pi's cloud access is read-only - re-run tools/setup_cloud.sh and "
                                   "choose full 'drive' scope, or publish from your Mac") from error
            raise
        cached = self.local_file(relative)
        cached.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(shutil.copy2, source, cached)   # same mtime as the upload
        if Path(relative).suffix.lower() in VIDEO_EXTENSIONS:
            self._touch(relative)

    async def ensure_local(self, relative: str) -> Path:
        path = self.local_file(relative)
        lock = self.locks.setdefault(relative, asyncio.Lock())
        async with lock:                       # one download per file, however many asks
            if self.is_local(relative):
                self._touch(relative)
                return path
            if self.status.get("ok") is False and path.exists():
                return path                    # offline: an older copy beats nothing
            async with self.download_slots:
                await self._notify(relative, "start")
                started = time.monotonic()
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    await self._rclone("copyto", self.remote_path(relative), str(path), timeout_s=900)
                except Exception:
                    await self._notify(relative, "error")
                    raise
                log.info("[rclone] downloaded %s (%.1f MB) in %.1f s", relative,
                         path.stat().st_size / 1e6, time.monotonic() - started)
            self._touch(relative)
            await asyncio.to_thread(self._evict)
            await self._notify(relative, "done")
            return path

    async def video_head(self, entry: ClipEntry, max_bytes: int) -> Path | None:
        """For thumbnails without downloading whole clips: fetch only the first bytes of the
        clip. Works when the MP4 index is at the front (publish_clips.py / uploads do that)."""
        if entry.clip is None:
            return None
        if self.is_local(entry.clip.path):
            return self.local_file(entry.clip.path)
        head = self.cache_dir / ".heads" / f"{entry.kind}-{entry.stem}{Path(entry.clip.path).suffix}"
        if not head.exists():
            head.parent.mkdir(parents=True, exist_ok=True)
            process = await asyncio.create_subprocess_exec(
                self.rclone, "cat", "--count", str(max_bytes), self.remote_path(entry.clip.path),
                *self.extra_flags, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            data, _ = await asyncio.wait_for(process.communicate(), 120)
            if process.returncode != 0 or not data:
                return None
            head.write_bytes(data)
        return head

    async def _notify(self, relative: str, state: str) -> None:
        if self.on_download:
            result = self.on_download(relative, state)
            if asyncio.iscoroutine(result):
                await result

    # ---- cache bookkeeping ----------------------------------------------
    def pin(self, relatives: set[str]) -> None:
        self.pinned = set(relatives)

    def _load_usage(self) -> dict[str, float]:
        try:
            return json.loads(self.usage_file.read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def _touch(self, relative: str) -> None:
        self.usage[relative] = time.time()
        try:
            self.usage_file.write_text(json.dumps(self.usage))
        except OSError:
            pass

    def _cached_clips(self) -> list[tuple[str, Path]]:
        clips = []
        folders = ["", *KIND_FOLDERS.values()]
        for folder in folders:
            directory = self.cache_dir / folder
            if not directory.is_dir():
                continue
            for path in directory.iterdir():
                if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS:
                    clips.append((path.relative_to(self.cache_dir).as_posix(), path))
        return clips

    def _evict(self) -> None:
        clips = self._cached_clips()
        total = sum(path.stat().st_size for _, path in clips)
        if total <= self.cache_max_bytes:
            return
        for relative, path in sorted(clips, key=lambda item: self.usage.get(item[0], 0)):
            if total <= self.cache_max_bytes * 0.9:   # free a little extra so we don't evict every download
                break
            if relative in self.pinned or Path(relative).stem.lower() == "idle":
                continue
            size = path.stat().st_size
            path.unlink(missing_ok=True)
            self.usage.pop(relative, None)
            total -= size
            log.info("[rclone] evicted %s from cache", relative)
        self.usage_file.write_text(json.dumps(self.usage))

    def cache_summary(self) -> dict[str, Any]:
        clips = self._cached_clips()
        used = sum(path.stat().st_size for _, path in clips)
        return {"cached_clips": len(clips), "cache_gb": round(used / 1024 ** 3, 2),
                "cache_max_gb": round(self.cache_max_bytes / 1024 ** 3, 1)}


def _parse_time(text: str | None) -> float:
    if not text:
        return 0.0
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def build_store(config: dict[str, Any], app_dir: Path) -> ClipStore:
    """config.yaml -> store. `storage:` absent = local media_root (the original behaviour)."""
    storage = config.get("storage") or {}
    backend = storage.get("backend", "local")
    if backend == "local":
        return LocalStore(config["media_root"])
    if backend == "rclone":
        if not storage.get("remote"):
            raise ValueError("storage.remote is required for the rclone backend, e.g. gdrive:DnD/Holograms")
        cache_dir = Path(storage.get("cache_dir", "./cloud_cache")).expanduser()
        cache_dir = cache_dir if cache_dir.is_absolute() else (app_dir / cache_dir).resolve()
        return RcloneStore(remote=storage["remote"], cache_dir=cache_dir,
                           cache_max_gb=float(storage.get("cache_max_gb", 20)),
                           rclone=storage.get("rclone", "rclone"),
                           extra_flags=list(storage.get("extra_flags", [])),
                           download_workers=int(storage.get("download_workers", 2)))
    raise ValueError(f"Unknown storage backend '{backend}' (use local or rclone)")


def run_sync(coroutine):
    """Helper for the command-line tools."""
    return asyncio.run(coroutine)
