#!/usr/bin/env python3
"""
Talk to the HD42 / Holoscope hologram fan the way the phone app does, and log
everything, so we can learn the app's commands.

How this fan works (worked out from captures, 2026-12-19):
  * The fan does NOT listen on any port. The app is the server.
  * The app broadcasts "<its IP>HS" (ASCII) to UDP port 8988 every ~1.5 s.
  * The fan then opens a TCP connection to that IP on port 6666.
  * Frames start with 0x5A and end with 0xF5. Seen from the fan:
      5A 8D ...   device info (name, MAC, hotspot name, home Wi-Fi name)
      5A 84 ...   file list, e.g. "19193114/19194007/19194044/19194455"
      5A 86 ...   status ~2x/s: byte 3 bit 0x08 = playing, bit 0x04 = cycling through all
                  clips; byte 4 = current clip index; byte 9 = XOR of bytes 2..8
  From the app: 5A 87 NN NN F5 play clip NN (from 1), 5A 03 03 F5 pause, 5A 04 04 F5 resume,
                5A 05 05 F5 cycle all clips, 5A 06 06 F5 repeat one clip, 5A 0D 0D F5 heartbeat
      5A 8F ...   unknown (00 when paused, 0A when playing)

Modes
-----
  listen  The Pi plays the phone: it announces itself, the fan connects to the Pi,
          and the Pi prints the fan's file list and live status. Sends nothing to
          the fan. Close the Holoscope app first so the fan picks the Pi.

      python3 tools/fan_relay.py listen

  relay   The Pi sits between the fan and the real app and logs both directions.
          This is how we capture the app's commands (play clip N, pause, ...).
          1. Close Holoscope on the phone.
          2. Start:  python3 tools/fan_relay.py relay --phone 192.168.1.50
          3. Wait for "fan connected", then open Holoscope. The relay connects to the
             app as if it were the fan and passes everything through.
          4. In the app: tap clip 1, 2, 3, pause, play. Ctrl-C when done.
          The log (fan-relay.log) is what to upload.

Read-only towards the fan: this tool never makes up commands. In relay mode it only
forwards what the real app sends.
"""

from __future__ import annotations

import argparse
import asyncio
import socket
import sys
import time
from datetime import datetime
from functools import reduce
from pathlib import Path

ANNOUNCE_PORT = 8988
FAN_PORT = 6666            # the fan connects here (on the app, or on the Pi)


def local_ip_towards(target: str) -> str:
    """The Pi's own address on the route to `target` (no packets are sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((target, 9))
        return probe.getsockname()[0]


SHOW_BYTES = 96          # longer frames/chunks are shortened in the log (the .bin files keep everything)


def hexdump(data: bytes) -> str:
    shown = data[:SHOW_BYTES]
    text = "".join(chr(b) if 32 <= b < 127 else "." for b in shown)
    more = f"  ... +{len(data) - SHOW_BYTES} bytes ({len(data)} total)" if len(data) > SHOW_BYTES else ""
    return f"{shown.hex(' ')}  |{text}|{more}"


class RawDump:
    """Every byte of one direction, in order, plus an index of when each chunk arrived."""
    def __init__(self, log_path: Path, direction: str):
        stem = log_path.with_suffix("")
        self.data = open(f"{stem}.{direction}.bin", "ab")
        self.index = open(f"{stem}.{direction}.idx", "a", buffering=1)

    def write(self, chunk: bytes) -> None:
        offset = self.data.tell()
        self.data.write(chunk)
        self.data.flush()
        self.index.write(f"{datetime.now().strftime('%H:%M:%S.%f')[:-3]} offset={offset} length={len(chunk)}\n")


def split_frames(buffer: bytearray) -> list[bytes]:
    """Pull complete 5A ... F5 frames off the front of the buffer (best effort)."""
    frames = []
    while True:
        start = buffer.find(0x5A)
        if start < 0:
            buffer.clear()
            return frames
        del buffer[:start]
        # A frame ends at an F5 that is followed by the next 5A or by the end of what we have.
        end = -1
        search = 1
        while True:
            candidate = buffer.find(0xF5, search)
            if candidate < 0:
                break
            if candidate + 1 == len(buffer) or buffer[candidate + 1] == 0x5A:
                end = candidate
                break
            search = candidate + 1
        if end < 0:
            return frames
        frames.append(bytes(buffer[:end + 1]))
        del buffer[:end + 1]


def describe(frame: bytes) -> str:
    """Human-readable meaning of the frames we understand so far."""
    if len(frame) < 3:
        return ""
    kind = frame[1]
    if kind == 0x86 and len(frame) == 11:
        ok = reduce(lambda a, b: a ^ b, frame[2:-2]) == frame[-2]
        playing = bool(frame[2] & 0x08)
        cycling = bool(frame[2] & 0x04)
        return (f"STATUS clip={frame[3]} {'playing' if playing else 'paused'} "
                f"{'cycle-all' if cycling else 'repeat-one'} "
                f"flags=0x{frame[2]:02x} rest={frame[4:9].hex(' ')} checksum={'ok' if ok else 'BAD'}")
    if kind == 0x84 and len(frame) > 4 and frame[2] + 5 == len(frame):     # app -> fan: upload request
        return f"UPLOAD {frame[3:3 + frame[2]].decode(errors='replace')}"
    if kind == 0x84:
        names = frame[4:-2].split(b"\x00")[0].decode(errors="replace")
        return f"FILES {names.split('/') if names else []}"
    if kind == 0x8D:
        strings = [s.decode(errors="replace") for s in frame[3:-1].split(b"\x00") if len(s) >= 3]
        return f"DEVICE {strings}"
    if kind == 0x8F:
        return f"0x8F value={frame[3]:#04x}"
    names = {0x01: "POWER ON", 0x02: "STANDBY (power off)", 0x03: "PAUSE", 0x04: "RESUME",
             0x05: "LOOP: cycle all clips", 0x06: "LOOP: repeat one clip", 0x0E: "READY for upload",
             0x91: "UPLOAD DONE"}
    if kind in names:
        return names[kind]
    if kind == 0x87 and len(frame) == 5:
        return f"PLAY clip {frame[2]}"
    if kind == 0x80 and len(frame) == 5:
        return f"DELETE clip {frame[2]}"
    return f"type 0x{kind:02x}"


class Logger:
    def __init__(self, path: Path):
        self.handle = path.open("a", buffering=1)
        self.write(f"===== session started {datetime.now().isoformat(timespec='seconds')} =====")

    def write(self, line: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        print(f"{stamp} {line}")
        self.handle.write(f"{stamp} {line}\n")


async def announce(my_ip: str, broadcast: str, port: int, stop: asyncio.Event, log: Logger) -> None:
    """Broadcast '<ip>HS' like the app does, until a fan connects."""
    message = f"{my_ip}HS".encode()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        log.write(f"announcing {message.decode()!r} to {broadcast}:{port} every 1.5 s")
        while not stop.is_set():
            try:
                sock.sendto(message, (broadcast, port))
            except OSError as error:
                log.write(f"announce failed: {error}")
            try:
                await asyncio.wait_for(stop.wait(), 1.5)
            except asyncio.TimeoutError:
                pass


REPEATING_TYPES = (0x84, 0x86, 0x8F)     # the fan re-sends these constantly
KNOWN_TYPES = {0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x0D, 0x0E, 0x80, 0x87, 0x84, 0x86, 0x8D, 0x8F, 0x91}
FIXED_LENGTHS = {0x01: 4, 0x02: 4, 0x03: 4, 0x04: 4, 0x05: 4, 0x06: 4, 0x0E: 4, 0x80: 5, 0x87: 5, 0x86: 11, 0x91: 8}     # known frames of fixed size


async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter | None,
               label: str, log: Logger, quiet_status: bool, raw: "RawDump | None" = None) -> None:
    """Copy bytes from reader to writer (if any), logging decoded frames; file transfers are summarised."""
    pending = bytearray()
    last_by_type: dict[int, bytes] = {}
    bulk = 0                 # bytes since the last recognisable frame (a file transfer, probably)
    while True:
        data = await reader.read(65536)
        if not data:
            if bulk:
                log.write(f"{label} (bulk data ended: {bulk} bytes since the last frame)")
            log.write(f"{label}: connection closed")
            return
        if writer is not None:
            writer.write(data)
            await writer.drain()
        if raw is not None:
            raw.write(data)
        before = bulk
        bulk += len(data)
        pending.extend(data)
        if len(pending) > 1_000_000:          # never hold a whole video in memory
            del pending[:-4096]
        logged_any = False
        for frame in split_frames(pending):
            # Inside a file transfer 5A...F5 also turns up by chance: ignore unknown types that
            # are long, or that arrive in a big chunk while a transfer is running.
            unknown = (len(frame) < 2 or frame[1] not in KNOWN_TYPES
                       or len(frame) != FIXED_LENGTHS.get(frame[1], len(frame)))
            if unknown and (len(frame) > 32 or (before and len(data) >= 4096)):
                continue
            if quiet_status and len(frame) > 1 and frame[1] in REPEATING_TYPES:
                if last_by_type.get(frame[1]) == frame:
                    bulk = 0
                    logged_any = True          # recognised, just not worth repeating
                    continue
                last_by_type[frame[1]] = frame
            if bulk - len(data) > 0 and not logged_any and before >= 4096:
                log.write(f"{label} (bulk data: {before} bytes before this frame)")
            log.write(f"{label} {describe(frame):<70} {hexdump(frame)}")
            logged_any = True
            bulk = 0
        if not logged_any:
            if before == 0 or len(data) < 64:
                log.write(f"{label} (partial) {hexdump(data)}")
            if before // 262144 != bulk // 262144:
                log.write(f"{label} ... {bulk} bytes so far")


async def run(args: argparse.Namespace) -> int:
    log = Logger(Path(args.log))
    my_ip = args.my_ip or local_ip_towards(args.phone or "8.8.8.8")
    broadcast = args.broadcast or my_ip.rsplit(".", 1)[0] + ".255"
    fan_connected = asyncio.Event()
    done = asyncio.Event()

    async def on_fan(fan_reader: asyncio.StreamReader, fan_writer: asyncio.StreamWriter) -> None:
        peer = fan_writer.get_extra_info("peername")
        log.write(f"fan connected from {peer[0]}:{peer[1]}")
        fan_connected.set()
        if args.mode == "listen":
            await pump(fan_reader, None, "FAN->PI   ", log, quiet_status=not args.verbose)
            fan_writer.close()
            fan_connected.clear()
            return
        # relay: connect to the real app as if we were the fan
        log.write(f"open Holoscope on the phone now; connecting to {args.phone}:{args.phone_port} …")
        early = bytearray()
        phone_reader = phone_writer = None
        while phone_writer is None:
            try:
                phone_reader, phone_writer = await asyncio.wait_for(
                    asyncio.open_connection(args.phone, args.phone_port), 2)
            except (OSError, asyncio.TimeoutError):
                try:   # keep what the fan says meanwhile, so the app gets the device info
                    chunk = await asyncio.wait_for(fan_reader.read(65536), 1)
                    if not chunk:
                        log.write("fan disconnected before the app was reachable")
                        return
                    early.extend(chunk)
                except asyncio.TimeoutError:
                    pass
        log.write(f"connected to the app at {args.phone}:{args.phone_port}; relaying both directions")
        if early:
            # Pass on what the fan said while we waited (device info, file list, status).
            phone_writer.write(bytes(early))
            await phone_writer.drain()
            seen_types = set()
            for frame in split_frames(bytearray(early)):
                if frame[1] in seen_types and frame[1] in REPEATING_TYPES:
                    continue
                seen_types.add(frame[1])
                log.write(f"FAN->APP   {describe(frame):<70} {hexdump(frame)}  (sent while waiting)")
        await asyncio.gather(
            pump(fan_reader, phone_writer, "FAN->APP  ", log, quiet_status=not args.verbose,
                 raw=RawDump(Path(args.log), "fan2app")),
            pump(phone_reader, fan_writer, "APP->FAN  ", log, quiet_status=False,
                 raw=RawDump(Path(args.log), "app2fan")),
            return_exceptions=True)
        for writer in (fan_writer, phone_writer):
            writer.close()
        fan_connected.clear()
        log.write("relay ended; announcing again")

    server = await asyncio.start_server(on_fan, "0.0.0.0", args.listen_port)

    async def on_extra(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer, here = writer.get_extra_info("peername"), writer.get_extra_info("sockname")
        port = here[1]
        log.write(f"EXTRA connection from {peer[0]}:{peer[1]} to port {port}")
        target = None
        if args.phone:
            try:
                target = await asyncio.wait_for(asyncio.open_connection(args.phone, port), 3)
            except (OSError, asyncio.TimeoutError) as error:
                log.write(f"EXTRA :{port} can't reach the app on that port ({error}); logging only")
        if target is None:
            await pump(reader, None, f"EXTRA:{port}>", log, False, RawDump(Path(args.log), f"extra{port}-in"))
        else:
            t_reader, t_writer = target
            await asyncio.gather(
                pump(reader, t_writer, f"FAN:{port}->APP", log, False, RawDump(Path(args.log), f"extra{port}-fan2app")),
                pump(t_reader, writer, f"APP:{port}->FAN", log, False, RawDump(Path(args.log), f"extra{port}-app2fan")),
                return_exceptions=True)
            t_writer.close()
        writer.close()

    extra_servers = []
    for port in filter(None, (p.strip() for p in args.also_listen.split(","))):
        extra_servers.append(await asyncio.start_server(on_extra, "0.0.0.0", int(port)))
        log.write(f"also listening on TCP {port}")
    log.write(f"{args.mode} mode; listening on TCP {args.listen_port} at {my_ip}")
    if args.mode == "relay":
        log.write("make sure Holoscope is CLOSED until the fan has connected here")

    async def announcer_loop() -> None:
        while not done.is_set():
            stop = asyncio.Event()
            task = asyncio.create_task(announce(my_ip, broadcast, args.announce_port, stop, log))
            await fan_connected.wait()
            stop.set()
            await task
            while fan_connected.is_set() and not done.is_set():
                await asyncio.sleep(0.5)

    # Type a note + Enter in this terminal ("power off", "upload start") to mark the log.
    def on_note() -> None:
        line = sys.stdin.readline()
        if line == "":
            asyncio.get_running_loop().remove_reader(sys.stdin)
        elif line.strip():
            log.write(f"===== NOTE: {line.strip()} =====")
    try:
        asyncio.get_running_loop().add_reader(sys.stdin, on_note)
        log.write("type a note and press Enter at any time to mark the log (e.g. 'power off')")
    except (ValueError, OSError, NotImplementedError):
        pass

    try:
        async with server:
            await announcer_loop()
    except asyncio.CancelledError:
        pass
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("listen", "relay"))
    parser.add_argument("--phone", help="phone's IP (relay mode), e.g. 192.168.1.50")
    parser.add_argument("--my-ip", help="the Pi's IP to announce (default: worked out automatically)")
    parser.add_argument("--broadcast", help="broadcast address (default: <my subnet>.255)")
    parser.add_argument("--log", default="fan-relay.log")
    parser.add_argument("--verbose", action="store_true", help="log every repeated status frame too")
    parser.add_argument("--also-listen", default="", metavar="PORTS",
                        help="comma-separated extra TCP ports to accept and log (if the fan opens a second "
                             "connection for file transfers), e.g. 6667,8080")
    parser.add_argument("--listen-port", type=int, default=FAN_PORT, help=argparse.SUPPRESS)   # for testing
    parser.add_argument("--phone-port", type=int, default=FAN_PORT, help=argparse.SUPPRESS)
    parser.add_argument("--announce-port", type=int, default=ANNOUNCE_PORT, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.mode == "relay" and not args.phone:
        parser.error("relay mode needs --phone <phone IP>")
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nstopped")
        return 0


if __name__ == "__main__":
    sys.exit(main())
