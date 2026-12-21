#!/usr/bin/env python3
"""
Load a session's clips onto the fan's own storage and write slots.json.

Only needed for drivers that select clips by playlist number: http, tcp, udp,
usb_serial, usb_bulk, step, shell. (hdmi and usb_storage send the clip itself.)

The fan plays files from its SD card in file-name order, so this script writes
  001_idle.mp4, 002_<kind>_<name>.mp4, 003_...
and records creature -> slot in slots.json for the server.

Where --dest points:
  * the fan's SD card in a card reader (Mac or Pi), or
  * the fan's storage mounted over USB:  sudo /usr/local/bin/holofex-mount mount /dev/holofex-storage /mnt/holofex
    (then --dest /mnt/holofex, and unmount + eject afterwards; see README)

Examples
  python3 tools/prepare_fan_storage.py --roster sessions/2026-12-19.txt --dest /mnt/holofex --clean
  python3 tools/prepare_fan_storage.py --roster sessions/2026-12-19.txt --dest /tmp/stage --dry-run

Works with a local or a cloud library (clips are downloaded first if needed).

Roster file: one creature per line as "monster/<file name without .mp4>" or
"character/<...>", e.g. "monster/Adult Red Dragon". Blank lines and # comments
are ignored. Tip: the tracker's GET /api/state lists tonight's slugs.

Keep session rosters to what the card and the fan's menu can handle comfortably
(a few dozen clips), especially with the step driver.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))
import server  # noqa: E402  (same library - local folder or cloud - as the tracker)


async def fetch_clips(slugs: list[str], include_idle: bool) -> tuple[list[tuple[str, Path]], list[str]]:
    """Resolve slugs to local square clips, downloading from cloud storage if needed."""
    store = server.CLIPS
    await store.refresh()
    idle = store.entries.get("__idle__")
    wanted = (["__idle__"] if include_idle and idle and idle.clip else []) + slugs
    found, missing = [], []
    for slug in dict.fromkeys(wanted):              # de-duplicate, keep order
        entry = store.entries.get(slug)
        clip = entry.clip if entry else None
        if clip is None:
            missing.append(slug)
            continue
        if store.backend != "local" and not store.is_local(clip.path):
            print(f"  downloading {clip.path} ...")
        found.append((slug, await store.ensure_local(clip.path)))
    return found, missing


def safe_part(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()[:40]


def encode(source: Path, target: Path, size: int, max_seconds: float | None) -> None:
    command = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(source)]
    if max_seconds:
        command += ["-t", str(max_seconds)]
    command += ["-vf", f"scale={size}:{size}:force_original_aspect_ratio=decrease,"
                       f"pad={size}:{size}:(ow-iw)/2:(oh-ih)/2:color=black,format=yuv420p",
                "-an", "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                "-profile:v", "high", "-level", "4.0", "-movflags", "+faststart", str(target)]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--roster", type=Path, required=True)
    parser.add_argument("--dest", type=Path, required=True, help="mounted fan storage or staging folder")
    parser.add_argument("--slots-file", type=Path, default=server.CONFIG["slots_file"])
    parser.add_argument("--slot-base", type=int, choices=(0, 1), default=0,
                        help="number the first clip 0 or 1, matching how the fan's protocol counts")
    parser.add_argument("--no-idle", action="store_true", help="don't put the library's idle clip first")
    parser.add_argument("--reencode", action="store_true",
                        help="re-encode to a square H.264 clip (only if the fan rejects your renders)")
    parser.add_argument("--size", type=int, default=1024, help="square size for --reencode")
    parser.add_argument("--max-seconds", type=float, help="trim clips when re-encoding")
    parser.add_argument("--clean", action="store_true",
                        help="first delete NNN_*.mp4 files in --dest (only files this script makes)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.reencode and not shutil.which("ffmpeg"):
        print("ffmpeg not found (sudo apt install ffmpeg)", file=sys.stderr)
        return 1

    slugs = [line.strip() for line in args.roster.read_text().splitlines()
             if line.strip() and not line.strip().startswith("#")]
    try:
        jobs, missing = asyncio.run(fetch_clips(slugs, include_idle=not args.no_idle))
    except Exception as error:  # noqa: BLE001
        print(f"Couldn't get the clips: {error}", file=sys.stderr)
        return 1
    if missing:
        print("Can't load these onto the fan: " + ", ".join(missing), file=sys.stderr)
        return 1

    if not args.dry_run:
        args.dest.mkdir(parents=True, exist_ok=True)
        if args.clean:
            for old in args.dest.glob("[0-9][0-9][0-9]_*.mp4"):
                old.unlink()

    slots: dict[str, int] = {}
    for position, (slug, clip) in enumerate(jobs):
        slot = position + args.slot_base
        label = "idle" if slug == "__idle__" else f"{slug.split('/')[0]}_{safe_part(clip.stem)}"
        target = args.dest / f"{position + 1:03d}_{label}.mp4"
        slots[slug] = slot
        print(f"slot {slot:>3}  {slug:<45} -> {target.name}")
        if args.dry_run:
            continue
        if args.reencode:
            encode(clip, target, args.size, args.max_seconds)
        else:
            shutil.copyfile(clip, target)

    idle_slot = slots.pop("__idle__", None)
    payload = {"slot_base": args.slot_base, "idle_slot": idle_slot, "slots": slots}
    if args.dry_run:
        print(json.dumps(payload, indent=2))
        return 0
    subprocess.run(["sync"])
    args.slots_file.write_text(json.dumps(payload, indent=2))
    print(f"\nWrote {len(slots)} slots to {args.slots_file}. Press ⟳ in the tracker to pick them up.")
    print("Open the Holofex app once to confirm the clips appear in this order, and set it to")
    print("loop a single clip rather than cycling the playlist.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
