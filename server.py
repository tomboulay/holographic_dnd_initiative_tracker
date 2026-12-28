"""
Holo Initiative - drag-and-drop D&D initiative tracker whose active combatant
plays on a hologram fan, or full-screen on a monitor on the Raspberry Pi's HDMI port.

Run:  python3 server.py              (reads config.yaml next to this file)
Open: http://<pi>.local:8000/        tracker (laptop / tablet)
      http://localhost:8000/holo     monitor output - Chromium kiosk on the Pi's HDMI port

One square clip per creature. The fan driver (holoscope, USB, Wi-Fi...: see
config.yaml, drivers.py and README "Connecting the fan") gets the same square
clip the monitor shows. The tracker's Display switch picks where each turn
plays: Monitor (HDMI) or Hologram (the fan). New clips can be uploaded from
the tracker's Upload tab.

All browsers stay in sync over a WebSocket.

Clip library: a local folder (media/) or a cloud folder such as Google Drive
(storage: in config.yaml; see storage.py and README "Clips in Google Drive").
Either way the layout is:
characters/<Name>.mp4
monsters/<Name>.mp4              e.g. "Adult Red Dragon.mp4", "goblin_boss.mp4"
idle.mp4                         optional, plays between fights
Optional sidecars next to a clip:
  <Name>.png|jpg|webp            thumbnail (otherwise generated on demand by ffmpeg)
  <Name>.json                    {"name": "...", "tags": ["undead", "CR 5"], "notes": "AC 15 · HP 45"}
Tags are searchable, so "undead" or "cr 5" finds matching monsters.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import uvicorn
import yaml
from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection

from dm import COOKIE, MIN_LENGTH, DMAccess
from drivers import Creature, HoloDriver, StepDriver, build_drivers
from storage import ClipEntry, ClipStore, LocalStore, build_store, campaign_of
from quarantine import UPLOAD_EXTENSIONS, CheckSettings, empty_quarantine, make_quarantine_folder
from uploads import UploadError, clean_campaign, process_upload

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.yaml"
KIND_FOLDERS = {"character": "characters", "monster": "monsters"}
RECENT_LIMIT = 24
MAX_ADD_COUNT = 20

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("holo")


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
def load_config() -> dict[str, Any]:
    config = (yaml.safe_load(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else None) or {}
    config.setdefault("media_root", "./media")
    config.setdefault("thumb_cache", "./media/.thumbs")
    config.setdefault("state_file", "./state.json")
    config.setdefault("host", "0.0.0.0")
    config.setdefault("port", 8000)
    config.setdefault("thumbnail_workers", 2)   # concurrent ffmpeg jobs; keep low on a Pi
    config.setdefault("slots_file", "./slots.json")
    config.setdefault("drivers", [{"type": "hdmi"}])
    config.setdefault("default_display_mode", "monitor")  # where turns play until someone flips the switch
    config.setdefault("hdmi_in_hologram", "off")        # monitor during Hologram turns: off | static | mirror
    config.setdefault("hdmi_rotation", 0)               # HDMI page turned clockwise: 0 | 90 | 180 | 270 (90 = portrait)
    config.setdefault("upload_max_mb", 1024)
    config.setdefault("quarantine_dir", "./quarantine")  # uploads wait here (outside media/) until checked
    config.setdefault("deleted_dir", "./deleted")       # deleted characters' files wait here (outside media/)...
    config.setdefault("keep_deleted_days", 30)          # ...this long; 0 = delete for good straight away
    config.setdefault("upload_password", "")            # set to require a password on the Upload tab
    config.setdefault("dm_password", "")                # passcode for the "DM only" switch; empty = chosen on the page
    config.setdefault("dm_file", "./dm.json")
    config.setdefault("sleep_after_hours", 4)           # nobody using the tracker: fan off, monitor black; 0 = never
    for key in ("media_root", "thumb_cache", "state_file", "slots_file", "quarantine_dir", "deleted_dir", "dm_file"):
        path = Path(config[key]).expanduser()
        config[key] = path if path.is_absolute() else (APP_DIR / path).resolve()
    return config


CONFIG = load_config()
THUMB_CACHE: Path = CONFIG["thumb_cache"]
CLIPS: ClipStore = build_store(CONFIG, APP_DIR)
IS_CLOUD = CLIPS.backend != "local"
RESCAN_MINUTES = float((CONFIG.get("storage") or {}).get("rescan_minutes", 15 if IS_CLOUD else 0))
SLEEP_AFTER_HOURS = float(CONFIG["sleep_after_hours"] or 0)       # 0 = never
TIDY_SECONDS = 60
DISPLAY_MODES = ("monitor", "fan")
_OLD_DISPLAY_MODES = {"flat": "monitor", "polar": "fan"}     # names used before polar clips were dropped


ROTATIONS = (0, 90, 180, 270)


def rotation_from(value: Any) -> int:
    """Degrees clockwise for the HDMI page, snapped to a quarter turn (bad values: 0)."""
    try:
        degrees = round(float(value) / 90) * 90 % 360
    except (TypeError, ValueError):
        return 0
    return int(degrees)


def display_mode_from(value: Any) -> str | None:
    """'monitor' | 'fan' (also the old 'flat' | 'polar'), else None."""
    value = _OLD_DISPLAY_MODES.get(str(value).lower(), str(value).lower())
    return value if value in DISPLAY_MODES else None

QUARANTINE_DIR: Path = CONFIG["quarantine_dir"]
DELETED_DIR: Path = CONFIG["deleted_dir"]
KEEP_DELETED_DAYS = float(CONFIG["keep_deleted_days"] or 0)
UPLOAD_CHECKS = CheckSettings.from_config(CONFIG)


# --------------------------------------------------------------------------
# Creature library
# --------------------------------------------------------------------------
def display_name_from_stem(stem: str) -> str:
    """
    File names are the monster names. Keep them as written ("Mind Flayer (Arcanist)",
    "Half-Dragon", "Beholder's Spawn"); only tidy all-lowercase snake_case names
    such as "goblin_boss" -> "Goblin Boss".
    """
    name = stem.replace("_", " ").strip().rstrip(".").strip() or stem
    name = " ".join(name.split())
    if name == name.lower():
        name = " ".join(word[:1].upper() + word[1:] for word in name.split(" "))
    return name


_BOOK_YEAR = re.compile(r"(19|20)\d\d")


def folder_context(entry: ClipEntry, name: str, skip: int = 0) -> list[str]:
    """
    Short labels from a nested clip's folders, shown under the name and searchable:
    "Monster_Manual_2014/D/Devils/Erinyes/Erinyes Old/Erinyes" -> ["2014", "Devils", "Old"].
    Drops A-Z index folders and the creature's own folder; a book folder becomes its year.
    `skip` leaves out the first folders (a character's campaign, shown on its own).
    """
    labels: list[str] = []
    name_key = name.lower()
    for position, folder in enumerate(entry.folders[skip:]):
        label = " ".join(folder.replace("_", " ").split())
        if len(label) == 1 and label.isalpha():
            continue                                              # A-Z index folders
        if position == 0 and (year := _BOOK_YEAR.search(label)) and "manual" in label.lower():
            label = year.group(0)
        lowered = label.lower()
        if lowered == name_key:
            continue
        if name_key in lowered:                                   # "Erinyes Old" -> "Old"
            label = " ".join(re.sub(re.escape(name), " ", label, flags=re.I).split())
            if not label:
                continue
        if label not in labels:
            labels.append(label)
    return labels


def load_slots() -> dict[str, int]:
    """slots.json (written by tools/prepare_fan_storage.py): creature slug -> playlist slot."""
    slots_file: Path = CONFIG["slots_file"]
    if not slots_file.exists():
        return {}
    data = json.loads(slots_file.read_text())
    slots = {str(k): int(v) for k, v in data.get("slots", {}).items()}
    if data.get("idle_slot") is not None:
        slots["__idle__"] = int(data["idle_slot"])
    return slots


async def build_library() -> dict[str, dict[str, Any]]:
    """
    Returns {slug: creature} from the clip store's listing. slug = "<kind>/<file stem>",
    so a character and a monster may share a file name. No video is read here:
    thumbnails are made lazily by /thumb and clips are fetched when needed.
    """
    entries = await CLIPS.refresh()
    slots = load_slots()
    library: dict[str, dict[str, Any]] = {}
    for slug, entry in entries.items():
        if entry.kind == "idle":
            continue
        meta = CLIPS.read_meta(entry)
        name = meta.get("name") or display_name_from_stem(entry.name_stem)
        campaign = campaign_of(entry)
        library[slug] = {
            "slug": slug,
            "kind": entry.kind,
            "name": name,
            "where": folder_context(entry, name, skip=1 if campaign else 0),   # e.g. ["2014", "Devils", "Old"]
            "campaign": campaign,                     # characters/<campaign>/...: "" = not in a campaign
            "tags": [str(tag) for tag in meta.get("tags", [])],
            "notes": meta.get("notes", ""),
            "video_url": media_url(entry.clip.path) if entry.clip else None,
            "thumb_url": f"/thumb/{entry.kind}/{quote(entry.stem, safe='/')}",
            "slot": slots.get(slug),
        }
    # Same name and same short folder labels (e.g. ".../Chimera Updated.mp4" next to
    # ".../Chimera Updated/Chimera Updated.mp4"): show those creatures' full folder paths.
    groups: dict[tuple[str, str, str, tuple[str, ...]], list[dict[str, Any]]] = {}
    for creature in library.values():
        groups.setdefault((creature["kind"], creature["campaign"], creature["name"].lower(), tuple(creature["where"])),
                          []).append(creature)
    for clash in (group for group in groups.values() if len(group) > 1):
        for creature in clash:
            entry = CLIPS.entries[creature["slug"]]
            folders = entry.folders[1:] if creature["campaign"] else entry.folders
            creature["where"] = [" ".join(folder.replace("_", " ").split()) for folder in folders] or ["(top level)"]
    # slots.json may also name a creature ("Goblin Warrior": 2) instead of giving its full slug;
    # that applies to every creature with that name that has no slot of its own.
    by_name = {key.lower(): value for key, value in slots.items() if key not in library and "/" not in key}
    if by_name:
        for creature in library.values():
            if creature["slot"] is None:
                creature["slot"] = by_name.get(creature["name"].lower())
    log.info("Library (%s): %d characters, %d monsters", CLIPS.backend,
             sum(c["kind"] == "character" for c in library.values()),
             sum(c["kind"] == "monster" for c in library.values()))
    return library


def media_url(relative: str) -> str:
    return "/media/" + quote(relative, safe="/")


def idle_entry() -> ClipEntry | None:
    return CLIPS.entries.get("__idle__")


thumbnail_semaphore: asyncio.Semaphore | None = None
# For cloud clips without a supplied thumbnail, only the first few MB are fetched to grab a frame.
# That works when the MP4 index (moov) is at the front - tools/publish_clips.py makes sure of it.
THUMB_HEAD_BYTES = int(float(CONFIG.get("thumbnail_head_mb", 6)) * 1_000_000)


async def thumbnail_for(kind: str, stem: str) -> Path | None:
    """Supplied image > cached frame > new frame from the clip (or, in the cloud, its first few MB)."""
    entry = CLIPS.entries.get(f"{kind}/{stem}")
    if entry is None:
        return None
    if entry.image and CLIPS.local_file(entry.image).exists():
        return CLIPS.local_file(entry.image)
    cached = THUMB_CACHE / KIND_FOLDERS[kind] / f"{stem}.jpg"
    if cached.exists():
        return cached
    if not shutil.which("ffmpeg"):
        return None
    async with thumbnail_semaphore:
        if cached.exists():  # another request made it while we waited
            return cached
        try:
            source = await CLIPS.video_head(entry, THUMB_HEAD_BYTES)
        except Exception as error:  # noqa: BLE001
            log.warning("No thumbnail source for %s: %s", entry.video, error)
            return None
        if source is None:
            return None
        cached.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(ffmpeg_frame, source, cached)
    return cached if cached.exists() else None


def ffmpeg_frame(video: Path, target: Path) -> None:
    for seek in ("1", "0"):  # very short clips have no frame at 1 s
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", seek, "-i", str(video),
                        "-frames:v", "1", "-vf", "scale=200:-2", "-q:v", "4", str(target)],
                       capture_output=True)
        if target.exists():
            return


# --------------------------------------------------------------------------
# Encounter state
# --------------------------------------------------------------------------
TURN_GRACE_SECONDS = 1.0   # a second browser's Next/Prev this soon after the first is the same press


class Combatant(BaseModel):
    uid: str = Field(default_factory=lambda: uuid.uuid4().hex[:10])
    slug: str
    kind: Literal["character", "monster"]
    label: str                      # "Goblin 2" - unique within the encounter
    initiative: float | None = None
    dead: bool = False              # dead monsters lose their turns; dead characters keep them (death saves)

    @property
    def skipped(self) -> bool:
        return self.dead and self.kind == "monster"


class Encounter(BaseModel):
    order: list[Combatant] = []
    active_index: int | None = None   # None = fight not started / cleared
    round: int = 0


class PublicView(BaseModel):
    """The fight as it was when the DM turned "DM only" on, plus what players add themselves."""
    encounter: Encounter
    recent: list[str] = []
    since: str = ""                   # HH:MM


Role = Literal["dm", "player", "screen"]   # screen = the /holo monitor page


class SavedState(BaseModel):
    encounter: Encounter = Encounter()
    recent: list[str] = []            # most recently added slugs, newest first
    display_mode: str | None = None   # monitor | fan (old files: flat | polar); None = config default
    hdmi_rotation: int | None = None  # degrees clockwise; None = config default
    public: PublicView | None = None  # what players see while "DM only" is on; None = off


class EncounterStore:
    def __init__(self, drivers: list[HoloDriver], library: dict[str, dict[str, Any]]) -> None:
        self.drivers = drivers
        self._shown_uid: str | None = "__startup__"   # forces a fan update at boot
        self._fan_task: asyncio.Task | None = None
        self._sync_lock = asyncio.Lock()
        self._sync_again = False
        self.downloading: set[str] = set()            # slugs being fetched from the cloud
        self.library = library
        saved = self._load()
        self.encounter = saved.encounter
        self.recent = [slug for slug in saved.recent if slug in self.library]
        self.display_mode: str = (display_mode_from(saved.display_mode)
                                  or display_mode_from(CONFIG["default_display_mode"]) or "monitor")
        self.hdmi_rotation: int = rotation_from(saved.hdmi_rotation if saved.hdmi_rotation is not None
                                                else CONFIG["hdmi_rotation"])
        self.public: PublicView | None = saved.public    # set = "DM only" is on
        self.dm = DMAccess(CONFIG["dm_file"], str(CONFIG["dm_password"] or ""))
        self.sockets: dict[WebSocket, Role] = {}
        self.lock = asyncio.Lock()
        self.asleep = False                           # nobody has used the tracker for sleep_after_hours
        self.last_activity = time.monotonic()
        self.fan_wants_fight = False                  # upload the list's creatures too, not just the queue
        self.fan_queue: list[str] = []                # creatures to put on the fan before the session (Fan tab)
        self.fan_sending: str | None = None           # slug being converted or sent now
        self.fan_errors: dict[str, str] = {}          # slug -> why it couldn't be sent
        self.fan_seconds: list[float] = []            # how long the last few took, for the estimate
        self.next_tidy = time.monotonic() + 60         # let the fan connect and settle first
        self.last_turn: tuple[str | None, float] = (None, float("-inf"))   # who pressed Next/Prev last, and when

    def _load(self) -> SavedState:
        state_file: Path = CONFIG["state_file"]
        if not state_file.exists():
            return SavedState()
        try:
            saved = SavedState.model_validate_json(state_file.read_text())
        except Exception as error:  # noqa: BLE001
            log.warning("Ignoring unreadable state file: %s", error)
            return SavedState()
        for encounter in filter(None, (saved.encounter, saved.public and saved.public.encounter)):
            active = encounter.order[encounter.active_index] if encounter.active_index is not None \
                and 0 <= encounter.active_index < len(encounter.order) else None
            encounter.order = [c for c in encounter.order if c.slug in self.library]
            encounter.active_index = encounter.order.index(active) if active in encounter.order else \
                (0 if active is not None and encounter.order else None)
        return saved

    def _save(self) -> None:
        saved = SavedState(encounter=self.encounter, recent=self.recent, display_mode=self.display_mode,
                           hdmi_rotation=self.hdmi_rotation, public=self.public)
        CONFIG["state_file"].write_text(saved.model_dump_json(indent=2))

    def active(self) -> Combatant | None:
        index = self.encounter.active_index
        return self.encounter.order[index] if index is not None else None

    # ---- what goes where ---------------------------------------------------
    @property
    def has_fan(self) -> bool:
        """Is a fan driver (holoscope, USB, Wi-Fi...) configured, besides the HDMI monitor?"""
        return any(d.name != "hdmi" for d in self.drivers)

    @property
    def hdmi_shows(self) -> str:
        """What the HDMI page does during a turn: clip | off (black) | static (between-fights clip)."""
        if self.display_mode == "monitor" or not self.has_fan:   # no fan driver: the monitor always plays
            return "clip"
        setting = CONFIG.get("hdmi_in_hologram", "off")
        setting = "off" if setting is False else str(setting).lower()     # YAML reads a bare off as False
        return {"mirror": "clip", "static": "static"}.get(setting, "off")

    @property
    def fan_on(self) -> bool:
        """Do the fan drivers get turns? The Display switch turns the fan on (Hologram) or off (Monitor)."""
        return self.display_mode == "fan"

    def snapshot(self, role: Role = "dm") -> dict[str, Any]:
        """The state message for one kind of viewer. Everyone gets the real fight, except while
        "DM only" is on: then players get the frozen one and the monitor only the current turn."""
        full = self._full_snapshot()
        full.update(private=self.public is not None, dm=role == "dm", dm_passcode=self.dm.has_passcode,
                    dm_passcode_fixed=self.dm.fixed)
        if self.public is None:
            return full
        full["private_since"] = self.public.since
        if role == "dm":
            full["public_order"] = [c.model_dump() for c in self.public.encounter.order]
            return full
        # Nothing here may hint at what the DM is doing: no upcoming names, recent picks,
        # clip downloads or fan messages (they name creatures).
        if role == "screen":
            active = self.active()
            encounter = Encounter(order=[active] if active else [], active_index=0 if active else None,
                                  round=self.encounter.round)
        else:
            encounter = self.public.encounter
        active = encounter.order[encounter.active_index] if encounter.active_index is not None else None
        full.update(encounter=encounter.model_dump(), active_uid=active.uid if active else None,
                    recent=self.public.recent if role == "player" else [], fan=self.quiet_fan_status(),
                    clips={**full["clips"], "missing": [], "downloading": [], "library": {}})
        return full

    def quiet_fan_status(self) -> list[dict[str, Any]]:
        return [{"driver": d["driver"], "ok": d["ok"], "message": "working" if d["ok"] else "see the DM's page",
                 "at": None} for d in self.fan_status()]

    def _full_snapshot(self) -> dict[str, Any]:
        active = self.active()
        return {"type": "state", "encounter": self.encounter.model_dump(),
                "active_uid": active.uid if active else None, "recent": self.recent,
                "fan": self.fan_status(),
                "needs_slots": any(d.needs_slot for d in self.drivers),
                "display_mode": self.display_mode,
                "hdmi_rotation": self.hdmi_rotation,
                "has_fan": self.has_fan,
                "fan_clips": any(hasattr(d, "upload") for d in self.drivers),      # show the Fan tab
                "hdmi_shows": self.hdmi_shows,
                "asleep": self.asleep,
                "clips": self.clip_status()}

    def needed_files(self, slug: str) -> list[str]:
        entry = CLIPS.entries.get(slug)
        return [entry.clip.path] if entry and entry.clip else []

    def clip_status(self) -> dict[str, Any]:
        """(Cloud) which fight clips aren't on the Pi yet."""
        slugs = {c.slug for c in self.encounter.order if c.slug in CLIPS.entries}
        missing = sorted(s for s in slugs
                         if any(not CLIPS.is_local(path) for path in self.needed_files(s))) if IS_CLOUD else []
        return {"cloud": IS_CLOUD,
                "missing": missing,
                "downloading": sorted(self.downloading),
                "library": {**CLIPS.status, **CLIPS.cache_summary()}}

    # ---- uploading clips to the fan (holoscope) ------------------------------
    def start_fan_sync(self, fight: bool = True) -> None:
        """Upload the fight's creatures that aren't on the fan yet (in the background), then the queue
        from the Fan tab. fight=False: a fight that hasn't started isn't uploaded."""
        self.fan_wants_fight = self.active() is not None or fight or (self.fan_wants_fight and self.busy)
        if any(hasattr(d, "upload") for d in self.drivers):
            asyncio.create_task(self.sync_fan())

    def idle_clip_missing(self, driver: HoloDriver) -> bool:
        """idle: clip - does the fan still need the (current) between-fights clip?"""
        entry = idle_entry()
        if self.asleep or not getattr(driver, "wants_idle_clip", False) or not self.fan_on or self.active() is not None \
                or entry is None or entry.clip is None:
            return False
        return driver.fan_file_for("__idle__", self.clip_source(entry.clip)) is None

    def sync_idle_clip(self) -> None:
        if any(self.idle_clip_missing(d) and d.connected.is_set() for d in self.drivers):
            self.start_fan_sync()

    async def fan_ready(self, driver: HoloDriver) -> None:
        """The fan has just (re)connected, e.g. a few seconds after the Pi booted."""
        if self.asleep:
            await driver.sleep(None)
        elif self.active() is not None and self.fan_on and driver.wanted is None:
            async with self.lock:                      # it was away when its turn was sent (e.g. on waking)
                self._shown_uid = "__fan_ready__"
                await self.commit()
        elif self.active() is None and self.fan_on:
            await driver.resume_idle()
            self.sync_idle_clip()
        await self.broadcast_fan()

    async def broadcast_fan(self) -> None:
        await self.broadcast({"type": "fan", "fan": self.fan_status()})

    @staticmethod
    def clip_source(clip: Any) -> dict[str, Any]:
        return {"path": clip.path, "size": clip.size, "mtime": round(clip.mtime)}

    async def sync_fan(self) -> None:
        if self._sync_lock.locked():
            self._sync_again = True
            return
        async with self._sync_lock:
            self._sync_again = True
            while self._sync_again:
                self._sync_again = False
                for driver in (d for d in self.drivers if hasattr(d, "upload")):
                    await self._sync_driver(driver)

    async def _sync_driver(self, driver: HoloDriver) -> None:
        if not driver.connected.is_set():
            await self.broadcast({"type": "notice", "error": True,
                                  "message": "Fan not found: clips not uploaded (is it on? Holoscope app closed?)"})
            return
        try:
            import holoscope_format
        except ImportError as error:
            await self.broadcast({"type": "notice", "error": True,
                                  "message": f"Can't convert clips for the fan: {error} (pip install numpy pillow)"})
            return
        options = driver.options
        done, tried = 0, set()
        # Worked out again after every clip, so a fight that starts meanwhile goes first.
        while todo := self.fan_todo(driver, tried):
            slug, clip, source = todo[0]
            tried.add(slug)
            queued = slug in self.fan_queue
            if len(driver.files) >= driver.MAX_CLIPS and not load_slots():
                await self.make_room(driver)
            name = "Between-fights clip" if slug == "__idle__" else self.library.get(slug, {}).get("name", slug)
            await self.broadcast({"type": "notice", "message":
                                  f"Uploading {name} to the fan ({done + 1}/{done + len(todo)})…"})
            self.fan_sending = slug
            await self.broadcast({"type": "fan_clips"})
            started = time.monotonic()
            try:
                if self._fan_task is not None and not self._fan_task.done():
                    await asyncio.wait({self._fan_task}, timeout=10)     # show the right clip first: it can't change
                local = await CLIPS.ensure_local(clip.path)              # while the fan is receiving one
                payload = await asyncio.to_thread(
                    holoscope_format.encode_clip, local,
                    float(options.get("fps", holoscope_format.DEFAULT_FPS)), bool(options.get("mirror", False)))
                await driver.upload(payload, slug, name, source)
            except Exception as error:  # noqa: BLE001
                log.error("Upload of %s failed: %s", name, error)
                await self.broadcast({"type": "notice", "error": True, "message": f"{name}: upload failed: {error}"})
                if not driver.connected.is_set():
                    return                             # the queue waits for the fan to come back
                if queued:
                    self.fan_errors[slug] = str(error)
                    self.unqueue(slug)
                continue
            finally:
                self.fan_sending = None
            done += 1
            self.fan_seconds = [*self.fan_seconds, time.monotonic() - started][-5:]
            self.unqueue(slug)
            await self.broadcast({"type": "fan_clips"})
            active = self.active()
            if (active.slug if active else "__idle__") == slug:  # its turn is now (or no fight): show it
                self._shown_uid = "__uploaded__"
                await self.commit()
            else:
                await self.broadcast({"type": "fan", "fan": self.fan_status()})
        if tried:
            await self.broadcast({"type": "fan_clips"})
        if done:
            await self.broadcast({"type": "notice", "message": f"Fan clips ready ({done} uploaded)"})

    def fan_todo(self, driver: HoloDriver, skip: set[str]) -> list[tuple[str, Any, dict[str, Any]]]:
        """[(slug, clip, source)] to put on the fan, in order: the between-fights clip, a running fight from
        the current turn on, then what was queued on the Fan tab. The queue waits during a fight: the fan
        can't change clips while it's receiving one."""
        order = self.encounter.order
        start = self.encounter.active_index or 0
        slugs = [order[(start + i) % len(order)].slug for i in range(len(order))] if self.fan_wants_fight else []
        if self.idle_clip_missing(driver):
            slugs.insert(0, "__idle__")
        if self.active() is None:
            slugs += self.fan_queue
        todo = []
        for slug in dict.fromkeys(slugs):
            entry = CLIPS.entries.get(slug)
            clip = entry.clip if entry else None
            if clip is None:
                self.unqueue(slug)                     # deleted meanwhile
                continue
            source = self.clip_source(clip)
            if driver.fan_file_for(slug, source) is not None:
                self.unqueue(slug)
            elif slug not in skip:
                todo.append((slug, clip, source))
        return todo

    def unqueue(self, slug: str) -> None:
        self.fan_queue = [queued for queued in self.fan_queue if queued != slug]

    async def make_room(self, driver: HoloDriver) -> None:
        """The fan is at its limit: delete one clip that can go, least useful first."""
        groups = self.fan_leftovers(driver, all_monsters=True)
        try:
            await self.clean_fan(driver, [name for group in groups.values() for name in group][:1])
        except Exception as error:  # noqa: BLE001
            log.error("Could not make room on the fan: %s", error)

    def queue_for_fan(self, driver: HoloDriver, slugs: list[str]) -> dict[str, int]:
        """Fan tab: send these to the fan before the session. Those already there are kept for longer."""
        wanted = []
        ready = 0
        for slug in dict.fromkeys(slugs):
            entry = CLIPS.entries[slug]
            name = driver.fan_file_for(slug, self.clip_source(entry.clip))
            if name is not None and name in driver.files:
                driver.clip_map[name]["used"] = round(time.time())       # so cleaning up doesn't take it
                ready += 1
            elif slug not in self.fan_queue and slug != self.fan_sending:
                wanted.append(slug)
        # What can't be cleaned away, plus the queue, has to fit under max_clips.
        going = {n for group in self.fan_leftovers(driver, all_monsters=True).values() for n in group}
        going -= {n for slug in slugs for n in driver.copies_of(slug)}
        room = self.max_clips(driver) - (len(driver.files) - len(going)) - len(self.fan_queue)
        if len(wanted) > room:
            raise HTTPException(409, f"Too many for the fan: there's room for {max(room, 0)} more")
        for slug in wanted:
            self.fan_errors.pop(slug, None)
        self.fan_queue += wanted
        driver._save_map()
        return {"queued": len(wanted), "ready": ready}

    # ---- keeping the fan from filling up (it can play 255 clips) ---------------
    def fan_leftovers(self, driver: HoloDriver, all_monsters: bool = False) -> dict[str, list[str]]:
        """Fan files that can go: {"duplicates": older copies of a creature's clip,
        "deleted": creatures no longer in the library, "monsters": not used lately, or too many}.
        Never the between-fights clip, or a creature's only copy while it's in the fight."""
        options, clips = driver.options, driver.clip_map
        in_fight = {c.slug for view in filter(None, (self, self.public)) for c in view.encounter.order}
        in_fight.update(self.fan_queue)
        found: dict[str, list[str]] = {"duplicates": [], "deleted": [], "monsters": []}
        monsters = []
        for slug in dict.fromkeys(info.get("slug", "") for info in clips.values()):
            copies = driver.copies_of(slug)
            if not copies:
                continue
            entry = CLIPS.entries.get(slug)
            source = self.clip_source(entry.clip) if entry and entry.clip else None
            keep = driver.fan_file_for(slug, source) if source else None
            keep = keep if keep in copies else copies[0]
            found["duplicates"] += [name for name in copies if name != keep]
            if slug in in_fight or slug == "__idle__":
                continue
            if entry is None and self.library:
                found["deleted"].append(keep)
            elif slug.startswith("monster/"):
                monsters.append(keep)
        monsters.sort(key=lambda name: clips[name].get("used", 0))         # least recently shown first
        days = float(options.get("monster_days", 30) or 0)
        spare = len(driver.files) - len(found["duplicates"]) - len(found["deleted"]) - self.max_clips(driver)
        for name in monsters:
            used = clips[name].get("used")
            if used is None:                           # from before this was recorded: count from now
                used = clips[name]["used"] = round(time.time())
            if all_monsters or len(found["monsters"]) < spare or (days > 0 and time.time() - used > days * 86400):
                found["monsters"].append(name)
        return found

    @staticmethod
    def max_clips(driver: HoloDriver) -> int:
        return min(int(driver.options.get("max_clips", 200) or driver.MAX_CLIPS), driver.MAX_CLIPS)

    async def clean_fan(self, driver: HoloDriver, names: list[str]) -> int:
        """Delete these files from the fan, stopping at the first problem. Returns how many went.
        Call with _sync_lock held, so that no upload moves the clips meanwhile."""
        done = 0
        for name in names:
            label = driver.clip_map.get(name, {}).get("name", "unrecognized")
            await driver.delete(name)
            done += 1
            log.info("Cleaned %s (%s) off the fan", label, name)
        return done

    async def tidy_fan(self) -> None:
        """Once a minute: the automatic clean-up. Only between fights with the fan running."""
        for driver in (d for d in self.drivers if hasattr(d, "upload")):
            if self.fan_queue and self.active() is None and driver.connected.is_set() and not self.busy:
                self.start_fan_sync(fight=False)       # the fan was away; carry on
                continue
            if not driver.options.get("clean_up", True) or self.asleep or self.active() is not None \
                    or not driver.connected.is_set() or not driver.powered or driver.list_incomplete \
                    or self._sync_lock.locked() or time.monotonic() < self.next_tidy or load_slots():
                continue                               # slots.json counts positions: deleting would shift them
            names = [name for group in self.fan_leftovers(driver).values() for name in group]
            if names:
                await self.run_clean_up(driver, names)

    async def run_clean_up(self, driver: HoloDriver, names: list[str]) -> None:
        async with self._sync_lock:
            before = len(driver.files)
            try:
                if not driver.powered:                 # in standby: wake it for this
                    await driver._power(True)
                await self.clean_fan(driver, names)
                message, error = f"Fan cleaned up: {before - len(driver.files)} clips removed, {len(driver.files)} left", False
            except Exception as problem:  # noqa: BLE001
                self.next_tidy = time.monotonic() + 6 * 3600        # don't keep trying
                message, error = f"Fan clean-up stopped: {problem}", True
                log.error(message)
        await self.broadcast({"type": "notice", "message": message, "error": error})
        await self.broadcast({"type": "fan_clips"})
        async with self.lock:
            self._shown_uid = "__cleaned__"            # positions have changed: show the current clip again
            await self.commit()
        if self._sync_again:                           # a sync was asked for meanwhile
            self.start_fan_sync(fight=self.fan_wants_fight)

    async def delete_from_fan(self, slug: str) -> None:
        """A character was deleted: free the space of its copy on the fan. If the fan is away the
        copy stays there; it's harmless."""
        async with self._sync_lock:                    # not while clips are being uploaded
            for driver in (d for d in self.drivers if hasattr(d, "upload")):
                name = None if slug in CLIPS.entries else driver.fan_file_for(slug)    # uploaded again: keep
                if name is None or name not in driver.files or not driver.connected.is_set():
                    continue
                try:
                    await driver.delete(name)
                    log.info("Deleted %s from the fan (%s)", slug, name)
                except Exception as error:  # noqa: BLE001
                    log.warning("Could not delete %s from the fan: %s", slug, error)
        if self._sync_again:                           # a sync was asked for meanwhile
            self.start_fan_sync(fight=self.fan_wants_fight)

    def fan_status(self) -> list[dict[str, Any]]:
        return [{"driver": d.name, **d.status} for d in self.drivers]

    def index_of(self, uid: str) -> int:
        for index, combatant in enumerate(self.encounter.order):
            if combatant.uid == uid:
                return index
        raise HTTPException(404, "Combatant not found")

    def next_label(self, slug: str) -> str:
        """First copy keeps the plain name; adding a second renames the first to 'X 1'.
        Counts every combatant with that name, so two different "Bat" clips (e.g. the 2014
        and 2025 books) become "Bat 1" and "Bat 2" as well."""
        base = self.library[slug]["name"]
        key = base.lower()
        same = [c for c in self.encounter.order
                if self.library.get(c.slug, {}).get("name", "").lower() == key]
        if not same:
            return base
        for combatant in same:
            if combatant.label == base:
                combatant.label = f"{base} 1"
        used = {c.label for c in self.encounter.order}
        number = 2
        while f"{base} {number}" in used:
            number += 1
        return f"{base} {number}"

    def add_public(self, combatant: Combatant) -> None:
        """A player added a character while "DM only" is on: show it in the players' list too."""
        order = self.public.encounter.order
        order.append(combatant.model_copy())
        labels = {c.uid: c.label for c in self.encounter.order if c.slug == combatant.slug}
        for shown in order:                      # "Jin" became "Jin 1"
            shown.label = labels.get(shown.uid, shown.label)
        self.public.recent = [combatant.slug] + [s for s in self.public.recent if s != combatant.slug]
        self.public.recent = self.public.recent[:RECENT_LIMIT]

    def remember(self, slug: str) -> None:
        self.recent = [slug] + [s for s in self.recent if s != slug]
        self.recent = self.recent[:RECENT_LIMIT]

    async def commit(self) -> None:
        self._save()
        CLIPS.pin({path for c in self.encounter.order for path in self.needed_files(c.slug)})
        await self.broadcast_state()
        self.prefetch_upcoming()
        active = self.active()
        uid = active.uid if active else None
        if uid != self._shown_uid:
            self._shown_uid = uid
            previous, self._fan_task = self._fan_task, None
            self._fan_task = asyncio.create_task(self._update_fan(active, previous))
            if active is None and self.fan_queue:      # the fight is over: go on with the queue
                self.start_fan_sync(fight=False)

    # ---- cloud prefetch ---------------------------------------------------
    # ---- sleep ---------------------------------------------------------------
    @property
    def busy(self) -> bool:
        """Clips are being converted for or sent to the fan: don't switch it off halfway."""
        return self._sync_lock.locked()

    async def sleep(self) -> None:
        """Fan in standby and a black monitor. The fight itself isn't touched."""
        async with self.lock:
            if self.asleep:
                return
            log.info("No activity for %g h: fan and monitor off", SLEEP_AFTER_HOURS)
            self.asleep = True
            self._shown_uid = "__asleep__"             # commit() -> _update_fan() puts the drivers to sleep
            await self.commit()

    async def activity(self) -> None:
        """Somebody used the tracker: start the countdown again, and wake up if asleep."""
        self.last_activity = time.monotonic()
        if not self.asleep:
            return
        async with self.lock:
            if self.asleep:
                log.info("Waking up")
                self.asleep = False
                self._shown_uid = "__awake__"          # send the current turn again
                await self.commit()

    def prefetch(self, slug: str) -> None:
        """Start downloading a creature's needed clips in the background (no-op if local or going)."""
        if not IS_CLOUD or slug in self.downloading:
            return
        paths = [p for p in self.needed_files(slug) if not CLIPS.is_local(p)]
        if paths:
            asyncio.create_task(self._fetch(slug, paths))

    async def _fetch(self, slug: str, paths: list[str]) -> None:
        self.downloading.add(slug)
        await self.broadcast_state()
        try:
            for path in paths:
                await CLIPS.ensure_local(path)
        except Exception as error:  # noqa: BLE001
            log.error("Download failed for %s: %s", slug, error)
            await self.broadcast({"type": "notice", "error": True,
                                  "message": f"Couldn't download {slug.split('/', 1)[-1]}: {error}"})
        finally:
            self.downloading.discard(slug)
            await self.broadcast_state()

    def prefetch_upcoming(self) -> None:
        """Everyone in the fight, active and next first, so turn changes never wait."""
        order = self.encounter.order
        if not order:
            return
        start = self.encounter.active_index or 0
        for offset in range(len(order)):
            self.prefetch(order[(start + offset) % len(order)].slug)

    async def creature_for(self, combatant: Combatant | None) -> Creature | None:
        """Turn a combatant (or None = idle) into what the drivers need."""
        needs_file = any(getattr(d, "needs_file", False) for d in self.drivers)

        async def path_of(entry: ClipEntry | None) -> Path | None:
            """The fan drivers get the creature's square clip."""
            clip = entry.clip if entry else None
            if clip is None:
                return None
            if needs_file:
                try:
                    return await CLIPS.ensure_local(clip.path)
                except Exception as error:  # noqa: BLE001
                    log.error("Clip unavailable for fan driver: %s", error)
                    return None
            return CLIPS.local_file(clip.path) if CLIPS.is_local(clip.path) else None

        if combatant is None:
            entry = idle_entry()
            slot = load_slots().get("__idle__")
            if entry is None and slot is None:
                return None
            return Creature(slug="__idle__", name="Idle", kind="idle",
                            video_path=await path_of(entry), slot=slot)
        info = self.library[combatant.slug]
        return Creature(slug=combatant.slug, name=combatant.label, kind=combatant.kind,
                        video_path=await path_of(CLIPS.entries.get(combatant.slug)),
                        slot=info.get("slot"))

    async def _update_fan(self, active: Combatant | None, previous: asyncio.Task | None) -> None:
        # Run fan updates in order: a slow USB copy must finish before the next starts.
        if previous and not previous.done():
            await previous
        if self._fan_task is not None and asyncio.current_task() is not self._fan_task:
            return   # a newer turn change is already queued; skip this stale one
        if self.asleep:
            idle = await self.creature_for(None)
            await asyncio.gather(*(driver.sleep(idle) for driver in self.drivers))
            await self.broadcast_fan()
            return
        creature = await self.creature_for(active)
        jobs = []
        for driver in self.drivers:
            if driver.name != "hdmi" and not self.fan_on:
                jobs.append(driver.off(creature if active is None else await self.creature_for(None)))
            elif driver.name == "hdmi" and active is not None and self.hdmi_shows != "clip":
                jobs.append(driver.off(None))
            elif active is None:
                jobs.append(driver.idle(creature))
            else:
                jobs.append(driver.show(creature))
        await asyncio.gather(*jobs)
        await self.broadcast_fan()
        if active is None:
            self.sync_idle_clip()

    async def broadcast(self, message: dict[str, Any]) -> None:
        """Send a message to every browser. While "DM only" is on, notices (they name creatures)
        go to the DM only, and fan messages are toned down for everyone else."""
        texts: dict[Role, str | None] = {}
        for socket, role in list(self.sockets.items()):
            if role not in texts:
                texts[role] = json.dumps(message)
                if message["type"] == "state":
                    texts[role] = json.dumps(self.snapshot(role))
                elif self.public is not None and role != "dm":
                    if message["type"] == "notice":
                        texts[role] = None
                    elif message["type"] == "fan":
                        texts[role] = json.dumps({"type": "fan", "fan": self.quiet_fan_status()})
            if texts[role] is None:
                continue
            try:
                await socket.send_text(texts[role])
            except Exception:  # noqa: BLE001
                self.sockets.pop(socket, None)

    async def broadcast_state(self) -> None:
        await self.broadcast({"type": "state"})


# --------------------------------------------------------------------------
# API models
# --------------------------------------------------------------------------
class AddRequest(BaseModel):
    slug: str
    position: int | None = None        # None = append
    count: int = Field(1, ge=1, le=MAX_ADD_COUNT)
    initiative: float | None = None


class MoveRequest(BaseModel):
    uid: str
    position: int                      # index after the item is taken out


class UidRequest(BaseModel):
    uid: str


class SeenTurn(BaseModel):
    active_uid: str | None = None      # None = fight not started
    round: int = 0


class TurnRequest(BaseModel):
    """Lets the server spot two people pressing Next for the same turn. Both fields are
    optional: a plain POST always moves the turn."""
    client: str | None = None          # random id of the browser window
    seen: SeenTurn | None = None       # the turn on that browser's screen when it was pressed


class ResyncRequest(BaseModel):
    slot: int


class InitiativeRequest(BaseModel):
    uid: str
    initiative: float | None


# --------------------------------------------------------------------------
# DM only
# --------------------------------------------------------------------------
def viewer(connection: HTTPConnection) -> Role:
    return "dm" if store.dm.is_dm(connection.cookies.get(COOKIE)) else "player"


def dm_controls(role: Role = Depends(viewer)) -> Role:
    """For things players can't do while "DM only" is on. When it's off, everyone can."""
    if store.public is not None and role != "dm":
        raise HTTPException(403, "\"DM only\" is on: only the DM can do that")
    return role


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------
store: EncounterStore
upload_slot: asyncio.Semaphore


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global store, thumbnail_semaphore, upload_slot
    thumbnail_semaphore = asyncio.Semaphore(int(CONFIG["thumbnail_workers"]))
    upload_slot = asyncio.Semaphore(1)             # check one upload at a time: gentle on the Pi
    if leftovers := empty_quarantine(QUARANTINE_DIR):
        log.info("Removed %d unfinished upload(s) from quarantine", leftovers)
    for entry in CONFIG["drivers"] or []:          # holoscope: keep fan_clips.json next to this file
        if entry.get("type") == "holoscope":
            options = entry.setdefault("options", {}) or {}
            entry["options"] = options
            options["clip_map"] = str(APP_DIR / options.get("clip_map", "fan_clips.json"))
    await asyncio.to_thread(purge_deleted)
    store = EncounterStore(build_drivers(CONFIG["drivers"]), await build_library())
    log.info("Fan drivers: %s", ", ".join(d.name for d in store.drivers))
    for driver in store.drivers:
        if hasattr(driver, "on_ready"):
            driver.on_ready = partial(store.fan_ready, driver)
            driver.on_change = store.broadcast_fan
    await store.commit()     # put the fan in the right state after a reboot mid-fight
    rescanner = asyncio.create_task(periodic_rescan()) if RESCAN_MINUTES > 0 else None
    sleeper = asyncio.create_task(sleep_when_unused()) if SLEEP_AFTER_HOURS > 0 else None
    tidier = asyncio.create_task(tidy_regularly()) if any(hasattr(d, "upload") for d in store.drivers) else None
    yield
    for task in filter(None, (rescanner, sleeper, tidier)):
        task.cancel()
    for driver in store.drivers:
        await driver.close()


async def sleep_when_unused() -> None:
    limit = SLEEP_AFTER_HOURS * 3600
    while True:
        await asyncio.sleep(min(30, limit / 4))
        try:
            if not store.asleep and not store.busy and time.monotonic() - store.last_activity >= limit:
                await store.sleep()
        except Exception as error:  # noqa: BLE001
            log.error("Going to sleep failed: %s", error)


async def tidy_regularly() -> None:
    while True:
        await asyncio.sleep(TIDY_SECONDS)
        try:
            await store.tidy_fan()
        except Exception as error:  # noqa: BLE001
            log.error("Fan clean-up failed: %s", error)


async def periodic_rescan() -> None:
    """Pick up newly uploaded clips without anyone pressing ⟳."""
    while True:
        await asyncio.sleep(RESCAN_MINUTES * 60)
        try:
            await rescan()
        except Exception as error:  # noqa: BLE001
            log.error("Periodic rescan failed: %s", error)


async def rescan(renamed: dict[str, str] | None = None, moved: dict[str, str] | None = None) -> int:
    """Re-read the library. `renamed` (old slug -> new slug, after moving files) keeps those
    creatures in the fight and the recent list instead of dropping them; `moved` is their
    files (old path -> new path)."""
    library = await build_library()
    async with store.lock:
        if renamed:
            for view in filter(None, (store, store.public)):
                for combatant in view.encounter.order:
                    combatant.slug = renamed.get(combatant.slug, combatant.slug)
                view.recent = [renamed.get(slug, slug) for slug in view.recent]
            for driver in store.drivers:
                driver.rename_slug(renamed, moved or {})
        fingerprint = lambda lib: {k: (v["name"], v["tags"], v["slot"], v["video_url"], v["campaign"])
                                   for k, v in lib.items()}
        changed = fingerprint(library) != fingerprint(store.library)
        store.library = library
        for encounter in [store.encounter] + ([store.public.encounter] if store.public else []):
            encounter.order = [c for c in encounter.order if c.slug in library] \
                if library else encounter.order      # never wipe the fight on an empty/failed listing
            if encounter.active_index is not None and encounter.active_index >= len(encounter.order):
                encounter.active_index = 0 if encounter.order else None
        if renamed:
            store._save()
    if changed:
        await store.broadcast({"type": "library_changed"})
    await store.broadcast_state()
    store.sync_idle_clip()         # a new clip in media/static/
    store.prefetch_upcoming()      # re-fetch fight clips that changed in the cloud
    return len(library)


class ActivityMiddleware:
    """What counts as someone using the tracker: opening its page, or any change (every POST and
    PUT, including the page's own /api/activity for clicks and typing). Pages that are merely
    left open, reconnect or reload pictures don't count, and neither does the monitor's page."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and (scope["method"] in ("POST", "PUT")
                                        or (scope["method"], scope["path"]) == ("GET", "/")):
            await store.activity()
        await self.app(scope, receive, send)


app = FastAPI(title="Holo Initiative", lifespan=lifespan)
app.add_middleware(ActivityMiddleware)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")


@app.api_route("/media/{relative:path}", methods=["GET", "HEAD"])
async def media(relative: str):
    """Serve a clip, fetching it from the cloud first if it isn't on the Pi yet."""
    if CLIPS.lookup(relative) is None:      # only files in the library listing, nothing else on disk
        raise HTTPException(404)
    try:
        path = await CLIPS.ensure_local(relative)
    except Exception as error:  # noqa: BLE001
        raise HTTPException(503, f"Clip not available: {error}")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=3600"})


@app.get("/")
async def tracker_page():
    return FileResponse(APP_DIR / "static" / "index.html")


@app.get("/holo")
async def holo_page():
    return FileResponse(APP_DIR / "static" / "holo.html")


@app.get("/thumb/{kind}/{stem:path}")
async def thumbnail(kind: str, stem: str):
    if kind not in KIND_FOLDERS or any(part in ("", "..") or part.startswith(".") for part in stem.split("/")):
        raise HTTPException(404)
    path = await thumbnail_for(kind, stem)
    if path is None:
        raise HTTPException(404)
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/library")
async def get_library():
    idle = idle_entry()
    return {"creatures": list(store.library.values()),
            "idle": media_url(idle.clip.path) if idle and idle.clip else None,
            "status": {**CLIPS.status, **CLIPS.cache_summary()}}


@app.post("/api/library/rescan")
async def rescan_library():
    count = await rescan()
    return {"count": count, "status": CLIPS.status}


@app.post("/api/library/download")
async def download_fight(role: Role = Depends(dm_controls)):
    """Fetch every clip in the current fight now (before the session starts)."""
    for combatant in store.encounter.order:
        store.prefetch(combatant.slug)
    return store.snapshot(role)


@app.get("/api/state")
async def get_state(role: Role = Depends(viewer)):
    return store.snapshot(role)


@app.post("/api/activity")
async def note_activity():
    """Someone is clicking or typing on the page. ActivityMiddleware has already taken note."""
    return {"asleep": store.asleep}


@app.post("/api/add")
async def add_combatants(request: AddRequest, role: Role = Depends(viewer)):
    async with store.lock:
        if request.slug not in store.library:
            raise HTTPException(404, f"Unknown creature '{request.slug}'")
        encounter = store.encounter
        limited = store.public is not None and role != "dm"
        if limited:
            if store.library[request.slug]["kind"] != "character":
                raise HTTPException(403, "\"DM only\" is on: players can only add characters")
            request.position = None      # their list isn't the real one, so its positions mean nothing
        position = len(encounter.order) if request.position is None else \
            max(0, min(request.position, len(encounter.order)))
        for offset in range(request.count):
            combatant = Combatant(slug=request.slug, kind=store.library[request.slug]["kind"],
                                  label=store.next_label(request.slug),
                                  initiative=request.initiative)
            encounter.order.insert(position + offset, combatant)
            if limited:
                store.add_public(combatant)
        if encounter.active_index is not None and position <= encounter.active_index:
            encounter.active_index += request.count   # same creature keeps the turn
        store.remember(request.slug)
        await store.commit()      # commit() also starts the clip download if it's in the cloud
    if store.encounter.active_index is not None:
        store.start_fan_sync()    # joined a running fight: upload it if needed
    return store.snapshot(role)


@app.post("/api/move")
async def move_combatant(request: MoveRequest, role: Role = Depends(dm_controls)):
    async with store.lock:
        encounter = store.encounter
        active = store.active()
        combatant = encounter.order.pop(store.index_of(request.uid))
        encounter.order.insert(max(0, min(request.position, len(encounter.order))), combatant)
        if active is not None:  # the turn follows the creature, not the row
            encounter.active_index = encounter.order.index(active)
        await store.commit()
    return store.snapshot(role)


@app.post("/api/remove")
async def remove_combatant(request: UidRequest, role: Role = Depends(dm_controls)):
    async with store.lock:
        encounter = store.encounter
        index = store.index_of(request.uid)
        encounter.order.pop(index)
        if encounter.active_index is not None:
            if not encounter.order:
                encounter.active_index = None
            elif index < encounter.active_index:
                encounter.active_index -= 1
            elif index == encounter.active_index and encounter.active_index >= len(encounter.order):
                encounter.active_index = 0        # removed the last creature mid-turn: wrap
                encounter.round += 1
        await store.commit()
    return store.snapshot(role)


@app.post("/api/initiative")
async def set_initiative(request: InitiativeRequest, role: Role = Depends(viewer)):
    async with store.lock:
        if store.public is not None and role != "dm":
            # Only what players can see decides the answer, so it can't be used to find hidden changes.
            shown = next((c for c in store.public.encounter.order if c.uid == request.uid), None)
            if shown is None:
                raise HTTPException(404, "Combatant not found")
            if shown.kind != "character":
                raise HTTPException(403, "\"DM only\" is on: players can only change characters' scores")
            shown.initiative = request.initiative
            for combatant in store.encounter.order:
                if combatant.uid == request.uid:
                    combatant.initiative = request.initiative
        else:
            store.encounter.order[store.index_of(request.uid)].initiative = request.initiative
        await store.commit()
    return store.snapshot(role)


def step_turn(encounter: Encounter, direction: int) -> None:
    """Move the turn one creature forward (1) or back (-1), passing over dead monsters and
    counting rounds at the top of the order. If everyone left is a dead monster, plain step.
    Going back stops at the start of round 1."""
    order = encounter.order
    if not any(not c.skipped for c in order):
        candidates = range(1, 2)
    else:
        candidates = range(1, len(order) + 1)
    index, round_ = encounter.active_index, encounter.round
    for _ in candidates:
        index += direction
        if index >= len(order):
            index, round_ = 0, round_ + 1
        elif index < 0:
            if round_ <= 1:
                return                          # nothing earlier than the first turn
            index, round_ = len(order) - 1, round_ - 1
        if not order[index].skipped or len(candidates) == 1:
            break
    encounter.active_index, encounter.round = index, round_


def sort_order(encounter: Encounter, active: Combatant | None) -> None:
    """Highest initiative first; ties keep their current order; blanks sink to the bottom."""
    encounter.order.sort(key=lambda c: (c.initiative is None, -(c.initiative or 0)))
    if active is not None:
        encounter.active_index = encounter.order.index(active)


@app.post("/api/sort")
async def sort_by_initiative(role: Role = Depends(dm_controls)):
    async with store.lock:
        sort_order(store.encounter, store.active())
        await store.commit()
    return store.snapshot(role)


def turn_already_moved(request: TurnRequest | None) -> bool:
    """True if this Next/Prev was meant for a turn someone else has just changed: the browser
    was showing an older turn, or another browser moved it less than TURN_GRACE_SECONDS ago
    (its screen had updated, but the person was already reaching for the button)."""
    if request is None:
        return False
    if request.seen is not None:
        active = store.active()
        if (request.seen.active_uid, request.seen.round) != (active.uid if active else None, store.encounter.round):
            return True
    client, moved_at = store.last_turn
    return (request.client is not None and client is not None and client != request.client
            and time.monotonic() - moved_at < TURN_GRACE_SECONDS)


def turn_moved(request: TurnRequest | None) -> None:
    store.last_turn = (request.client if request else None, time.monotonic())


@app.post("/api/next")
async def next_turn(request: TurnRequest | None = None, role: Role = Depends(dm_controls)):
    async with store.lock:
        if turn_already_moved(request):
            return {**store.snapshot(role), "ignored": True}
        encounter = store.encounter
        if not encounter.order:
            raise HTTPException(400, "Initiative is empty")
        starting = encounter.active_index is None
        if starting:
            sort_order(encounter, None)       # entered initiative scores set the order
            encounter.active_index, encounter.round = 0, 1
            if encounter.order[0].skipped:    # a dead monster at the top
                step_turn(encounter, 1)
                encounter.round = 1
        else:
            step_turn(encounter, 1)
        turn_moved(request)
        await store.commit()
    if starting:
        store.start_fan_sync()        # upload any creature not on the fan yet
    return store.snapshot(role)


@app.post("/api/prev")
async def previous_turn(request: TurnRequest | None = None, role: Role = Depends(dm_controls)):
    async with store.lock:
        if turn_already_moved(request):
            return {**store.snapshot(role), "ignored": True}
        encounter = store.encounter
        if encounter.active_index is None:
            raise HTTPException(400, "Fight has not started")
        step_turn(encounter, -1)
        turn_moved(request)
        await store.commit()
    return store.snapshot(role)


class DeadRequest(BaseModel):
    uid: str
    dead: bool = True


@app.post("/api/dead")
async def set_dead(request: DeadRequest, role: Role = Depends(dm_controls)):
    """Mark a combatant dead (or alive again). Dead monsters are skipped by Next/Prev;
    dead characters still get their turn. A monster killed on its own turn keeps the
    turn until Next."""
    async with store.lock:
        store.encounter.order[store.index_of(request.uid)].dead = request.dead
        await store.commit()
    return store.snapshot(role)


@app.post("/api/activate")
async def activate(request: UidRequest, role: Role = Depends(dm_controls)):
    async with store.lock:
        store.encounter.active_index = store.index_of(request.uid)
        store.encounter.round = max(store.encounter.round, 1)
        await store.commit()
    return store.snapshot(role)


@app.post("/api/clear")
async def clear_initiative(role: Role = Depends(dm_controls)):
    async with store.lock:
        store.encounter = Encounter()
        await store.commit()
    return store.snapshot(role)


class DMLogin(BaseModel):
    passcode: str = Field(max_length=200)
    create: bool = False        # choosing the passcode, the first time


class PrivateRequest(BaseModel):
    on: bool


@app.post("/api/dm/login")
async def dm_login(login: DMLogin, request: Request, response: Response):
    """Make this browser the DM's. With create, choose the passcode (only if there is none yet)."""
    address = request.client.host if request.client else "?"
    if wait := store.dm.wait_seconds(address):
        raise HTTPException(429, f"Too many wrong passcodes: try again in {wait} s")
    if login.create:
        if store.dm.has_passcode:
            raise HTTPException(409, "Someone has already chosen the DM passcode: enter that one")
        if len(login.passcode) < MIN_LENGTH:
            raise HTTPException(400, f"Use at least {MIN_LENGTH} characters")
        store.dm.set_passcode(login.passcode)
        await store.broadcast_state()
    elif not store.dm.has_passcode:
        raise HTTPException(400, "No DM passcode has been chosen yet")
    elif not store.dm.matches(login.passcode):
        store.dm.failed(address)
        raise HTTPException(401, "Wrong DM passcode")
    store.dm.succeeded(address)
    response.set_cookie(COOKIE, store.dm.data["token"], max_age=365 * 86400, httponly=True, samesite="strict")
    return store.snapshot("dm")


@app.post("/api/dm/logout")
async def dm_logout(response: Response):
    response.delete_cookie(COOKIE, httponly=True, samesite="strict")
    return store.snapshot("player")


@app.post("/api/dm/private")
async def set_private(request: PrivateRequest, role: Role = Depends(viewer)):
    """The "DM only" switch. On: players keep seeing the fight as it is now. Off: they see it all."""
    if role != "dm":
        raise HTTPException(403, "Only the DM can change this")
    async with store.lock:
        if request.on and store.public is None:
            store.public = PublicView(encounter=store.encounter.model_copy(deep=True), recent=list(store.recent),
                                      since=time.strftime("%H:%M"))
        elif not request.on:
            store.public = None
        store._save()
        await store.broadcast_state()
        await store.broadcast_fan()
    return store.snapshot(role)


class FanTestRequest(BaseModel):
    slug: str | None = None     # test with a creature's clip/slot...
    slot: int | None = None     # ...or a raw slot number


@app.get("/api/fan/status")
async def fan_status(role: Role = Depends(dm_controls)):
    return {"drivers": store.fan_status()}


@app.post("/api/fan/test")
async def fan_test(request: FanTestRequest, role: Role = Depends(dm_controls)):
    """Send one creature or slot to every driver without touching the fight."""
    if request.slug:
        if request.slug not in store.library:
            raise HTTPException(404, f"Unknown creature '{request.slug}'")
        info = store.library[request.slug]
        clip = CLIPS.entries[request.slug].clip
        try:
            video_path = await CLIPS.ensure_local(clip.path) if clip else None
        except Exception as error:  # noqa: BLE001
            raise HTTPException(503, f"Clip not available: {error}")
        creature = Creature(slug=request.slug, name=info["name"], kind=info["kind"],
                            video_path=video_path,
                            slot=request.slot if request.slot is not None else info.get("slot"))
    elif request.slot is not None:
        creature = Creature(slug="__test__", name=f"slot {request.slot}", kind="test",
                            video_path=None, slot=request.slot)
    else:
        raise HTTPException(400, "Give a slug or a slot")
    await asyncio.gather(*(d.show(creature) for d in store.drivers))
    await store.broadcast({"type": "fan", "fan": store.fan_status()})
    return {"drivers": store.fan_status()}


@app.get("/api/fan/device")
async def fan_device(role: Role = Depends(dm_controls)):
    """What the HD42/Holoscope fan reports: its file list (slot order), current clip, connection."""
    return {d.name: d.describe_fan() for d in store.drivers if hasattr(d, "describe_fan")}


@app.post("/api/fan/release")
async def fan_release(role: Role = Depends(dm_controls)):
    """Let go of the fan so the Holoscope app can connect (to upload or manage clips)."""
    for driver in store.drivers:
        if hasattr(driver, "release"):
            driver.release()
    await store.broadcast({"type": "fan", "fan": store.fan_status()})
    return {"drivers": store.fan_status()}


def clip_fan() -> HoloDriver:
    driver = next((d for d in store.drivers if hasattr(d, "upload")), None)
    if driver is None:
        raise HTTPException(404, "No fan that the tracker uploads clips to")
    return driver


@app.get("/api/fan/clips")
async def fan_clips(role: Role = Depends(dm_controls)):
    """How full the fan is, and what cleaning up would delete."""
    driver = clip_fan()
    label = lambda name: driver.clip_map.get(name, {}).get("name", name)
    kinds = [driver.clip_map.get(name, {}).get("slug", "").split("/")[0] for name in driver.files]
    groups = store.fan_leftovers(driver, all_monsters=True)
    return {"connected": driver.connected.is_set(), "count": len(driver.files), "limit": driver.MAX_CLIPS,
            "max_clips": store.max_clips(driver), "automatic": bool(driver.options.get("clean_up", True)) and not load_slots(),
            "monster_days": driver.options.get("monster_days", 30),
            "characters": kinds.count("character"), "monsters": kinds.count("monster"),
            "duplicates": [label(n) for n in groups["duplicates"]], "deleted": [label(n) for n in groups["deleted"]],
            "removable_monsters": [label(n) for n in groups["monsters"]],
            "unrecognized": [n for n in driver.files if n not in driver.clip_map],
            "clips": [fan_clip(driver, name, position, groups) for position, name in enumerate(driver.files)],
            "queue": store.fan_queue, "sending": store.fan_sending, "progress": round(driver.upload_progress, 2),
            "errors": store.fan_errors, "paused": bool(store.fan_queue) and store.active() is not None,
            "seconds_each": round(sum(store.fan_seconds) / len(store.fan_seconds)) if store.fan_seconds else 40}


def fan_clip(driver: HoloDriver, file: str, position: int, groups: dict[str, list[str]]) -> dict[str, Any]:
    """One clip on the fan, for the Fan tab. state: ready | old (a newer version is in the library) |
    duplicate | deleted (no longer in the library) | unrecognized."""
    info = driver.clip_map.get(file)
    playing = bool(driver.powered and driver.playing and driver.clip == position)
    if info is None:
        return {"file": file, "slug": None, "name": file, "state": "unrecognized", "used": None, "playing": playing}
    slug = info.get("slug", "")
    entry = CLIPS.entries.get(slug)
    state = "ready"
    if file in groups["duplicates"]:
        state = "duplicate"
    elif entry is None or entry.clip is None:
        state = "deleted"
    elif any(info.get(key) != value for key, value in store.clip_source(entry.clip).items()):
        state = "old"
    return {"file": file, "slug": slug, "name": info.get("name", file), "state": state, "used": info.get("used"),
            "playing": playing}


class PrepareRequest(BaseModel):
    slugs: list[str] = Field(max_length=255)


@app.post("/api/fan/prepare")
async def fan_prepare(request: PrepareRequest, role: Role = Depends(dm_controls)):
    """Put these creatures' clips on the fan now, so nobody waits for them in the fight. Uploads run one
    after another in the background, and wait while a fight is running."""
    driver = clip_fan()
    for slug in request.slugs:
        entry = CLIPS.entries.get(slug)
        if slug == "__idle__" or entry is None or entry.clip is None:
            raise HTTPException(404, f"Unknown creature '{slug}'")
    result = store.queue_for_fan(driver, request.slugs)
    if result["queued"] and driver.connected.is_set():
        store.start_fan_sync(fight=False)
    await store.broadcast({"type": "fan_clips"})
    return {**result, "connected": driver.connected.is_set(), "paused": store.active() is not None}


class CancelRequest(BaseModel):
    slug: str | None = None      # None = the whole queue


@app.post("/api/fan/prepare/cancel")
async def fan_prepare_cancel(request: CancelRequest, role: Role = Depends(dm_controls)):
    """Take a creature (or everything) out of the queue. The clip being sent now still finishes."""
    for slug in [request.slug] if request.slug else [*store.fan_queue, *store.fan_errors]:
        store.unqueue(slug)
        store.fan_errors.pop(slug, None)
    await store.broadcast({"type": "fan_clips"})
    return {"queue": store.fan_queue}


class CleanUpRequest(BaseModel):
    monsters: bool = False       # every monster that isn't in the fight, not just unused ones
    unrecognized: bool = False   # clips the tracker didn't upload (e.g. put there with the app)
    files: list[str] | None = None      # just these files instead (names from GET /api/fan/clips)


@app.post("/api/fan/cleanup")
async def fan_cleanup(request: CleanUpRequest, role: Role = Depends(dm_controls)):
    """Delete duplicates and leftovers from the fan now. Runs in the background; a notice says when it's done."""
    driver = clip_fan()
    if store.active() is not None:
        raise HTTPException(409, "Clean up the fan after the fight")
    if not driver.connected.is_set():
        raise HTTPException(409, "The fan isn't connected")
    if store.busy:
        raise HTTPException(409, "Clips are being uploaded to the fan: try again in a minute")
    if driver.list_incomplete:
        raise HTTPException(409, "The fan's clip list looks incomplete: try again later")
    groups = store.fan_leftovers(driver, all_monsters=request.monsters)
    names = [name for group in groups.values() for name in group]
    if request.unrecognized:
        names += [name for name in driver.files if name not in driver.clip_map]
    if request.files is not None:
        names = [name for name in dict.fromkeys(request.files) if name in driver.files]
    if names:
        asyncio.create_task(store.run_clean_up(driver, names))
    return {"deleting": len(names)}


class FanFileRequest(BaseModel):
    file: str


@app.post("/api/fan/delete")
async def fan_delete(request: FanFileRequest, role: Role = Depends(dm_controls)):
    """Delete one clip from the fan (names as listed by GET /api/fan/device)."""
    for driver in store.drivers:
        if hasattr(driver, "delete"):
            try:
                await driver.delete(request.file)
            except RuntimeError as error:
                raise HTTPException(400, str(error)) from None
    return {name: d.describe_fan() for d in store.drivers if hasattr(d, "describe_fan")
            for name in [d.name]}


@app.post("/api/fan/sync")
async def fan_sync(role: Role = Depends(dm_controls)):
    """Upload the current fight's creatures that aren't on the fan yet."""
    store.start_fan_sync()
    return {"started": True}


@app.post("/api/fan/claim")
async def fan_claim(role: Role = Depends(dm_controls)):
    """Take the fan back after using the Holoscope app (close the app first)."""
    for driver in store.drivers:
        if hasattr(driver, "claim"):
            driver.claim()
    await store.broadcast({"type": "fan", "fan": store.fan_status()})
    return {"drivers": store.fan_status()}


@app.post("/api/fan/resync")
async def fan_resync(request: ResyncRequest, role: Role = Depends(dm_controls)):
    """Tell step drivers which slot the fan is really on (after touching it by hand)."""
    for driver in store.drivers:
        if isinstance(driver, StepDriver):
            driver.resync(request.slot)
    return {"ok": True}


class DisplayRequest(BaseModel):
    mode: Literal["monitor", "fan", "flat", "polar"]    # flat / polar: old names, still accepted


@app.post("/api/display")
async def set_display_mode(request: DisplayRequest, role: Role = Depends(dm_controls)):
    """Where turns play: the HDMI monitor, or the hologram fan."""
    mode = display_mode_from(request.mode)
    async with store.lock:
        changed = store.display_mode != mode
        store.display_mode = mode
        if changed:
            store._shown_uid = "__display_switched__"   # re-send the current turn: fan on / off
        await store.commit()          # saves, broadcasts, and downloads the newly needed clips
    return store.snapshot(role)


class RotationRequest(BaseModel):
    degrees: Literal[0, 90, 180, 270]


@app.post("/api/hdmi/rotation")
async def set_hdmi_rotation(request: RotationRequest, role: Role = Depends(dm_controls)):
    """Turn the HDMI page clockwise (90 = a monitor mounted in portrait). The kiosk follows at once."""
    async with store.lock:
        store.hdmi_rotation = request.degrees
        store._save()
        await store.broadcast_state()
    return store.snapshot(role)


def check_upload_password(request: Request) -> None:
    password = CONFIG.get("upload_password") or ""
    if password and not hmac.compare_digest(request.headers.get("x-upload-password", "").encode(),
                                            str(password).encode()):
        raise HTTPException(401, "Upload password required")


@app.put("/api/upload")
async def upload_clip(request: Request, kind: str, filename: str, name: str = "",
                      tags: str = "", notes: str = "", campaign: str = "", role: Role = Depends(viewer)):
    """
    Body: the raw square MP4. Query: kind (character|monster), filename (original name,
    for the extension and name guessing), optional name, tags (comma-separated), notes,
    campaign (characters only: saved in characters/<campaign>/).
    Header X-Upload-Password if upload_password is set.

    The file is written to its own folder in quarantine/ (outside media/) and only a rebuilt
    copy that passes every check in quarantine.py reaches the library. The quarantine folder
    is deleted afterwards either way, so a rejected file is gone.
    """
    check_upload_password(request)
    if kind not in KIND_FOLDERS:
        raise HTTPException(400, "Choose Characters or Monsters")
    if kind == "monster":
        dm_controls(role)
    if kind == "character":
        campaign = known_campaign(campaign)                              # before receiving anything
    if Path(filename).suffix.lower() not in UPLOAD_EXTENSIONS:          # before receiving anything
        raise HTTPException(400, f"{filename}: only MP4 files ({', '.join(UPLOAD_EXTENSIONS)}) can be uploaded")
    limit = int(float(CONFIG["upload_max_mb"]) * 1_000_000)
    declared = int(request.headers.get("content-length") or 0)
    if declared > limit:
        raise HTTPException(413, f"File is larger than the {CONFIG['upload_max_mb']} MB upload limit")

    folder = make_quarantine_folder(QUARANTINE_DIR)
    incoming = folder / "upload.bin"
    received = 0
    try:
        with incoming.open("wb") as handle:
            async for chunk in request.stream():
                received += len(chunk)
                if received > limit:
                    raise HTTPException(413, f"File is larger than the {CONFIG['upload_max_mb']} MB upload limit")
                handle.write(chunk)
        if received == 0:
            raise HTTPException(400, "Empty file")
        async with upload_slot:
            result = await process_upload(
                CLIPS, incoming, kind=kind, filename=filename, name=name.strip() or None,
                tags=[t.strip() for t in tags.split(",") if t.strip()], notes=notes.strip(),
                settings=UPLOAD_CHECKS, campaign=campaign)
    except UploadError as error:
        log.warning("Upload refused: %s (%s, %d bytes): %s", filename, request.client.host if request.client
                    else "?", received, error)
        raise HTTPException(400, f"Refused: {error}")
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001
        log.exception("Upload failed")
        raise HTTPException(500, f"Upload failed: {error}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)     # the quarantine folder, whatever happened
    log.info("Uploaded %s (%s)%s", result.name, result.kind,
             " - replaced the old clip" if result.replaced else "")
    THUMB_CACHE.joinpath(KIND_FOLDERS[result.kind], f"{result.slug.split('/', 1)[1]}.jpg").unlink(missing_ok=True)
    await rescan()                    # the new clip shows up in every open tracker
    return result.as_dict()


def known_campaign(raw: str) -> str:
    """A usable campaign name, spelled like an existing campaign that differs only in case."""
    try:
        campaign = clean_campaign(raw)
    except UploadError as error:
        raise HTTPException(400, str(error))
    existing = {campaign_of(entry).lower(): campaign_of(entry) for entry in CLIPS.entries.values()}
    return existing.get(campaign.lower(), campaign) if campaign else ""


def remove_empty_folders(folder: Path, top: Path) -> None:
    """Tidy up an emptied campaign folder (and its parents, up to `top`)."""
    while folder != top and top in folder.parents and not any(folder.iterdir()):
        folder.rmdir()
        folder = folder.parent


class CampaignRequest(BaseModel):
    slug: str
    campaign: str = ""          # "" = not in a campaign (straight in characters/)


@app.post("/api/campaign")
async def set_campaign(request: CampaignRequest):
    """
    Move a character into a campaign folder: characters/<campaign>/<file>, with its thumbnail
    and .json sidecar. It keeps its place in the fight, and the fan keeps its uploaded copy.
    Local library only: for a cloud library, move the files in the cloud folder.
    """
    entry = CLIPS.entries.get(request.slug)
    if entry is None or entry.kind != "character" or entry.clip is None:
        raise HTTPException(404, "Unknown character")
    if not isinstance(CLIPS, LocalStore):
        raise HTTPException(400, "Campaigns of a cloud library are its folders: move the files there, then rescan")
    campaign = known_campaign(request.campaign)
    if campaign == campaign_of(entry):
        return {"slug": entry.slug, "campaign": campaign}
    kind_folder = KIND_FOLDERS["character"]
    new_stem = f"{campaign}/{entry.name_stem}" if campaign else entry.name_stem
    new_slug = f"character/{new_stem}"
    if new_slug in CLIPS.entries:
        where = f"in {campaign}" if campaign else "with no campaign"
        raise HTTPException(409, f"There is already a character called {entry.name_stem} {where}")
    clip_folder = entry.clip.path.rsplit("/", 1)[0]
    target_folder = f"{kind_folder}/{campaign}" if campaign else kind_folder
    # The clip and the sidecars next to it (an image in a thumbnails/ tree stays where it is).
    moves = {relative: f"{target_folder}/{relative.rsplit('/', 1)[1]}"
             for relative in (entry.clip.path, entry.image, entry.meta_file)
             if relative and relative.rsplit("/", 1)[0] == clip_folder}
    for target in moves.values():
        if CLIPS.local_file(target).exists():
            raise HTTPException(409, f"{target} already exists")

    def move_files() -> None:
        CLIPS.local_file(target_folder).mkdir(parents=True, exist_ok=True)
        for source, target in moves.items():
            os.rename(CLIPS.local_file(source), CLIPS.local_file(target))
        remove_empty_folders(CLIPS.local_file(clip_folder), CLIPS.local_file(kind_folder))
        cached = THUMB_CACHE / kind_folder / f"{entry.stem}.jpg"
        if cached.exists():
            moved = THUMB_CACHE / kind_folder / f"{new_stem}.jpg"
            moved.parent.mkdir(parents=True, exist_ok=True)
            os.replace(cached, moved)

    await asyncio.to_thread(move_files)
    log.info("Moved %s to %s", entry.slug, f"campaign {campaign}" if campaign else "no campaign")
    await rescan({entry.slug: new_slug}, moves)
    return {"slug": new_slug, "campaign": campaign}


class DeleteRequest(BaseModel):
    slug: str


@app.post("/api/character/delete")
async def delete_character(body: DeleteRequest, request: Request, role: Role = Depends(dm_controls)):
    """
    Take a character's MP4 (with the .json and image next to it) out of the library. The files
    wait in deleted/ for keep_deleted_days, so a mistake can be undone by moving them back.
    Not while the character is in the fight. Needs the upload password, if one is set.
    Local library only: for a cloud library, delete the file in the cloud folder.
    """
    check_upload_password(request)
    if not isinstance(CLIPS, LocalStore):
        raise HTTPException(400, "This is a cloud library: delete the file in the cloud folder, then rescan")
    async with store.lock:                             # nobody can add the character meanwhile
        entry = CLIPS.entries.get(body.slug)
        if entry is None or entry.kind != "character" or entry.clip is None:
            raise HTTPException(404, "Unknown character")
        if any(c.slug == entry.slug for c in store.encounter.order):
            raise HTTPException(409, f"{entry.name_stem} is in the fight: take them out of the list first")
        if store.public and any(c.slug == entry.slug for c in store.public.encounter.order):
            raise HTTPException(409, f"Players still see {entry.name_stem} in their list: turn off DM only first")
        clip_folder = entry.clip.path.rsplit("/", 1)[0]
        files = [relative for relative in (entry.clip.path, entry.image, entry.meta_file)
                 if relative and relative.rsplit("/", 1)[0] == clip_folder]
        try:
            await asyncio.to_thread(discard_files, files)
        except OSError as error:
            log.exception("Deleting %s failed", entry.slug)
            raise HTTPException(500, f"Could not delete {entry.name_stem}: {error}") from None
        THUMB_CACHE.joinpath(KIND_FOLDERS["character"], f"{entry.stem}.jpg").unlink(missing_ok=True)
        CLIPS.entries.pop(entry.slug)
        store.library.pop(entry.slug, None)
    log.info("Deleted %s (%s)", entry.slug, f"kept in {DELETED_DIR} for {KEEP_DELETED_DAYS:g} days"
             if KEEP_DELETED_DAYS > 0 else "for good")
    await store.broadcast({"type": "library_changed"})
    await rescan()
    asyncio.create_task(store.delete_from_fan(entry.slug))
    return {"slug": entry.slug, "name": entry.name_stem, "kept_days": max(KEEP_DELETED_DAYS, 0)}


def discard_files(files: list[str]) -> None:
    """Move library files to deleted/<date>-<time>-<id>/<same path>, or delete them if none are kept."""
    if KEEP_DELETED_DAYS > 0:
        folder = DELETED_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
        for relative in files:
            target = folder / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(CLIPS.local_file(relative), target)
    else:
        for relative in files:
            CLIPS.local_file(relative).unlink(missing_ok=True)
    # The files were all in one folder: the clip's.
    remove_empty_folders(CLIPS.local_file(files[0]).parent, CLIPS.local_file(files[0].split("/", 1)[0]))
    purge_deleted()


def purge_deleted() -> None:
    """Remove what has been in deleted/ longer than keep_deleted_days. Only touches folders named
    by discard_files(), going by the date in the name."""
    if KEEP_DELETED_DAYS <= 0 or not DELETED_DIR.is_dir():
        return                                         # 0: leave what an earlier setting kept
    for folder in DELETED_DIR.iterdir():
        if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", folder.name) or folder.is_symlink():
            continue
        try:
            deleted_at = time.mktime(time.strptime(folder.name[:15], "%Y%m%d-%H%M%S"))
        except ValueError:
            continue
        if time.time() - deleted_at > KEEP_DELETED_DAYS * 86400:
            shutil.rmtree(folder, ignore_errors=True)
            log.info("Removed %s: deleted more than %g days ago", folder.name, KEEP_DELETED_DAYS)


@app.get("/api/upload/settings")
async def upload_settings():
    return {"password_required": bool(CONFIG.get("upload_password")),
            "max_mb": CONFIG["upload_max_mb"],
            "extensions": list(UPLOAD_EXTENSIONS),
            "storage": CLIPS.backend}


@app.websocket("/ws")
async def websocket_endpoint(socket: WebSocket, screen: bool = False):
    """?screen=1 is the /holo monitor page."""
    await socket.accept()
    role: Role = "screen" if screen else viewer(socket)
    store.sockets[socket] = role
    await socket.send_text(json.dumps(store.snapshot(role)))
    try:
        while True:
            await socket.receive_text()
    except WebSocketDisconnect:
        store.sockets.pop(socket, None)


if __name__ == "__main__":
    uvicorn.run(app, host=CONFIG["host"], port=int(CONFIG["port"]), log_level="info")
