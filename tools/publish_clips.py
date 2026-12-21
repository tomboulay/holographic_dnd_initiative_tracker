#!/usr/bin/env python3
"""
Publish freshly rendered clips to the clip library (Google Drive or any rclone
remote, or a local/synced folder). Run it on the machine you render on (your Mac).
It does the same as the tracker's Upload tab, for whole folders at a time.

For each clip it:
  1. names it after the creature. Blender's frame range and a _square/_flat marker
     are removed ("Adult Red Dragon0001-0240_square.mp4" -> "Adult Red Dragon"),
  2. skips old polar strips (a "_polar" name or a 1600x384-style frame): the fan
     takes the square clip and converts it itself,
  3. moves the MP4 index to the front (lossless remux, a second or two),
  4. makes a .jpg card thumbnail,
  5. uploads to monsters/<Name>.mp4 (characters/ likewise).
Clips that haven't changed since they were last published are skipped.

Examples
  # a render folder of square clips
  python3 tools/publish_clips.py --kind monster ~/Renders/monsters --to "gdrive:DnD/Holograms"

  # into the Google Drive for desktop folder (it syncs on its own)
  python3 tools/publish_clips.py --kind character ~/Renders/party \\
      --to "~/Library/CloudStorage/GoogleDrive-you@gmail.com/My Drive/DnD/Holograms"

  # one clip, overriding the name
  python3 tools/publish_clips.py --kind monster ~/Renders/x0001-0240.mp4 --name "Mind Flayer (Arcanist)" --to gdrive:DnD/Holograms

Needs ffmpeg (brew install ffmpeg). Uses rclone only when --to is a remote ("name:path").
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from storage import KIND_FOLDERS, VIDEO_EXTENSIONS, clean_render_name, library_path  # noqa: E402
from uploads import (UploadError, clean_name, polar_problem, probe, remux,  # noqa: E402
                     shape_warnings, thumbnail)


def is_remote(destination: str) -> bool:
    # "gdrive:DnD/Holograms" is a remote; "/Users/..." or "C:\\..." is not.
    return bool(re.match(r"^[A-Za-z0-9_\-. ]+:", destination)) and not re.match(r"^[A-Za-z]:\\", destination)


def fingerprint(path: Path, name: str) -> str:
    stat = path.stat()
    return hashlib.sha1(f"{path.resolve()}|{stat.st_size}|{stat.st_mtime}|{name}".encode()).hexdigest()


def run(command: list[str]) -> None:
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{command[0]} failed: {result.stderr.strip()[-400:]}")


def plan(clip: Path, forced_name: str | None) -> tuple[str, list[str]]:
    """(name, warnings) for one render. Raises UploadError for a polar strip."""
    guessed, _ = clean_render_name(clip.stem)
    info = probe(clip)
    if problem := polar_problem(clip.name, info):
        raise UploadError(problem)
    return clean_name(forced_name or guessed), shape_warnings(info)


def publish_one(source: Path, name: str, kind: str, destination: str, dry_run: bool) -> str:
    relative = library_path(kind, name)
    if dry_run:
        return f"would publish {source.name} -> {relative} (+ thumbnail)"
    with tempfile.TemporaryDirectory() as work:
        clip = Path(work) / f"{name}.mp4"
        if not remux(source, clip):
            raise RuntimeError("ffmpeg couldn't read this file")
        items = [(clip, relative)]
        thumb = Path(work) / f"{name}.jpg"
        if thumbnail(clip, thumb):
            items.append((thumb, f"{KIND_FOLDERS[kind]}/{name}.jpg"))
        size_mb = clip.stat().st_size / 1e6
        for item, target_relative in items:
            if is_remote(destination):
                run(["rclone", "copyto", str(item), f"{destination.rstrip('/')}/{target_relative}"])
            else:
                target = Path(destination).expanduser() / target_relative
                target.parent.mkdir(parents=True, exist_ok=True)
                partial = target.with_name(f".{target.name}.part")      # no half-synced files
                shutil.copyfile(item, partial)
                partial.replace(target)
    return f"published {relative} ({size_mb:.1f} MB)"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("sources", nargs="+", type=Path, help="clips and/or folders of clips")
    parser.add_argument("--kind", choices=KIND_FOLDERS, required=True)
    parser.add_argument("--to", required=True, dest="destination",
                        help='rclone remote ("gdrive:DnD/Holograms") or a folder (e.g. the Google Drive for desktop folder)')
    parser.add_argument("--name", help="creature name (only with a single clip)")
    parser.add_argument("--force", action="store_true", help="republish even if unchanged")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("ffmpeg not found (Mac: brew install ffmpeg; Pi: sudo apt install ffmpeg)", file=sys.stderr)
        return 1
    if is_remote(args.destination) and not shutil.which("rclone"):
        print("rclone not found (Mac: brew install rclone), or point --to at a synced folder.", file=sys.stderr)
        return 1

    clips: list[Path] = []
    for source in args.sources:
        source = source.expanduser()
        if source.is_dir():
            clips += sorted(p for p in source.iterdir()
                            if p.suffix.lower() in VIDEO_EXTENSIONS and not p.name.startswith("."))
        elif source.suffix.lower() in VIDEO_EXTENSIONS:
            clips.append(source)
    if not clips:
        print("No clips found.", file=sys.stderr)
        return 1
    if args.name and len(clips) != 1:
        print("--name only works with a single clip.", file=sys.stderr)
        return 1

    plans: dict[Path, str] = {}
    for clip in clips:
        try:
            name, warnings = plan(clip, args.name)
        except UploadError as error:
            print(f"  skipping {clip.name}: {error}")
            continue
        plans[clip] = name
        for warning in warnings:
            print(f"  note, {clip.name}: {warning}")
    targets = list(plans.values())
    clashes = {n for n in targets if targets.count(n) > 1}
    if clashes:
        print("These clips would land on the same file: " + ", ".join(sorted(clashes)), file=sys.stderr)
        return 1

    manifest_path = Path.home() / ".holo_publish_manifest.json"
    manifest: dict[str, str] = json.loads(manifest_path.read_text()) if manifest_path.exists() else {}
    key = lambda clip: f"{args.destination}|{args.kind}|{clip.resolve()}"
    todo = [c for c in plans if args.force or manifest.get(key(c)) != fingerprint(c, plans[c])]
    print(f"{len(plans)} clips, {len(plans) - len(todo)} unchanged, {len(todo)} to publish")

    failures = 0

    def work(clip: Path) -> tuple[Path, str | None, str]:
        try:
            return clip, None, publish_one(clip, plans[clip], args.kind, args.destination, args.dry_run)
        except Exception as error:  # noqa: BLE001
            return clip, str(error), ""

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for clip, error, message in pool.map(work, todo):
            if error:
                failures += 1
                print(f"  FAILED {clip.name}: {error}")
            else:
                print(f"  {message}")
                if not args.dry_run:
                    manifest[key(clip)] = fingerprint(clip, plans[clip])
                    manifest_path.write_text(json.dumps(manifest, indent=1))
    if failures:
        print(f"{failures} of {len(todo)} failed; fix and re-run (published ones are skipped next time).")
    elif not args.dry_run and todo:
        print("Done. The Pi picks new clips up on its next rescan (or press ⟳ in the tracker).")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
