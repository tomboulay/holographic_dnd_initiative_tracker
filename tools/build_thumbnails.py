#!/usr/bin/env python3
"""
Pre-build card thumbnails so the first search on game night doesn't wait.
Thumbnails come from each creature's square clip.
Optional: the server also makes them on demand. Works for a local library and
for cloud storage.

    python3 tools/build_thumbnails.py                     # missing ones only
    python3 tools/build_thumbnails.py --download          # cloud: fetch whole clips when needed
    python3 tools/build_thumbnails.py --download --upload # ...and store the thumbnails in the cloud
                                                          #    next to the clips, for every Pi

Cloud libraries: clips published with tools/publish_clips.py already have
thumbnails, so this is only for older uploads. For those, the first few MB are
tried first. That fails for clips with the MP4 index at the end (Blender's
default), which --download handles by fetching the whole clip once. Downloaded
clips go through the normal cache, so the size cap still applies.
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402  (reuses config, storage and ffmpeg settings)


async def build(args: argparse.Namespace) -> int:
    store = server.CLIPS
    await store.refresh()
    if store.status.get("ok") is False:
        print(f"Library unavailable: {store.status['message']}")
        return 1
    todo = []
    for entry in store.entries.values():
        if entry.kind == "idle" or entry.clip is None:
            continue
        if entry.image and store.local_file(entry.image).exists():
            continue                                    # supplied thumbnail
        target = server.THUMB_CACHE / server.KIND_FOLDERS[entry.kind] / f"{entry.stem}.jpg"
        if not target.exists():
            todo.append((entry, target))
    print(f"{len(store.entries)} clips; {len(todo)} need a thumbnail ({store.backend} library)")

    semaphore = asyncio.Semaphore(args.workers)
    done = failed = uploaded = 0

    async def one(entry, target: Path) -> None:
        nonlocal done, failed, uploaded
        async with semaphore:
            target.parent.mkdir(parents=True, exist_ok=True)
            source = await store.video_head(entry, server.THUMB_HEAD_BYTES)
            if source is not None:
                await asyncio.to_thread(server.ffmpeg_frame, source, target)
            if not target.exists() and args.download and store.backend != "local":
                try:
                    source = await store.ensure_local(entry.clip.path)
                    await asyncio.to_thread(server.ffmpeg_frame, source, target)
                except Exception as error:  # noqa: BLE001
                    print(f"  {entry.clip.path}: {error}")
            if not target.exists():
                failed += 1
                return
            done += 1
            if args.upload and store.backend == "rclone":
                remote = f"{store.remote}/{server.KIND_FOLDERS[entry.kind]}/{entry.stem}.jpg"
                result = await asyncio.to_thread(subprocess.run,
                                                 [store.rclone, "copyto", str(target), remote, *store.extra_flags],
                                                 capture_output=True, text=True)
                if result.returncode == 0:
                    uploaded += 1
                else:
                    print(f"  upload failed for {entry.stem}: {result.stderr.strip()[-200:]}")
            if (done + failed) % 50 == 0:
                print(f"  {done + failed}/{len(todo)}")

    await asyncio.gather(*(one(entry, target) for entry, target in todo))
    print(f"Built {done}" + (f", uploaded {uploaded}" if args.upload else "") +
          (f"; {failed} without a thumbnail" + ("" if args.download else " (try --download)") if failed else ""))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--download", action="store_true",
                        help="cloud: download whole clips whose first MB aren't enough")
    parser.add_argument("--upload", action="store_true",
                        help="cloud: save thumbnails back next to the clips (needs a read-write remote)")
    return asyncio.run(build(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
