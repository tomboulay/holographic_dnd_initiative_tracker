"""
Fan drivers: how the Raspberry Pi tells the Holofex what to show.

Whenever the active combatant changes, the server calls `show(creature)` on
every driver listed in config.yaml (and `idle()` when the fight is cleared).
Drivers never raise: a fan hiccup must not break the game. Each one records
its last result, which the tracker shows as the "Fan" light in the header.

  Driver        Link   How it works
  ------------  -----  ------------------------------------------------------------
  hdmi          HDMI   Nothing to send: the /holo kiosk page on the Pi's HDMI
                       output already plays the clip. The default.
  http          Wi-Fi  HTTP request built from a template ("play item {slot}")
  tcp           Wi-Fi  Raw bytes to a TCP port on the fan
  udp           Wi-Fi  Raw bytes to a UDP port on the fan
  usb_serial    USB    Bytes/text to a USB serial port (/dev/ttyUSB0, /dev/ttyACM0)
  usb_bulk      USB    Bytes to a vendor-specific USB endpoint (pyusb)
  usb_storage   USB    Fan's card shows up as a USB drive: copy the clip onto it,
                       then software-unplug (or power-cycle) so the fan plays it
  holoscope     Wi-Fi  The HD42 fan / Holoscope app protocol (decoded): the Pi announces
                       itself, the fan connects to the Pi, "play clip N" switches clips
  step          any    Only NEXT/PREV exists (remote, button): press it N times
  shell         any    Run any command you like with the slot/clip filled in

The Holofex has no published control protocol, so the Wi-Fi and USB drivers
are templates: tools/discover_fan.py tells you which link your unit offers,
and README "Connecting the fan" shows how to capture the actual command bytes.

Template placeholders (all drivers that take a template):
  {slot}        playlist position from slots.json   {slot_hex2}  slot as 2 hex digits
  {slot_hex4}   slot as 4 hex digits (big-endian)   {slug}       e.g. monster/Adult Red Dragon
  {name}        label, e.g. "Goblin 2"              {file}       clip file name
  {path}        absolute path of the clip on the Pi
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shlex
import shutil
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable

log = logging.getLogger("holo.drivers")


@dataclass(frozen=True)
class Creature:
    slug: str
    name: str          # display label ("Goblin 2"); "Idle" for the idle clip
    kind: str          # character | monster | idle
    video_path: Path | None
    slot: int | None   # playlist slot on the fan's storage (slots.json); None if not loaded


# --------------------------------------------------------------------------
# Base
# --------------------------------------------------------------------------
class HoloDriver(ABC):
    name = "base"
    needs_slot = True          # False for drivers that send the clip itself
    needs_file = False         # True if show() reads the clip file on the Pi

    def __init__(self, options: dict[str, Any] | None):
        self.options = options or {}
        self.status: dict[str, Any] = {"ok": None, "message": "waiting for first turn", "at": None}

    async def show(self, creature: Creature) -> None:
        if self.needs_slot and creature.slot is None:
            self._report(False, f"{creature.name}: not on the fan's storage "
                                "(run tools/prepare_fan_storage.py)")
            return
        try:
            await self._show(creature)
        except Exception as error:  # noqa: BLE001 - never crash the game over the fan
            self._report(False, f"{creature.name}: {type(error).__name__}: {error}")

    async def idle(self, idle_creature: Creature | None) -> None:
        if idle_creature is not None:
            await self.show(idle_creature)

    async def off(self, idle_creature: Creature | None) -> None:
        """Display switch set to Monitor while the fan has its own driver: stop showing turns."""
        await self.idle(idle_creature)

    async def sleep(self, idle_creature: Creature | None) -> None:
        """Nobody has used the tracker for sleep_after_hours: switch off as far as the fan allows."""
        await self.off(idle_creature)

    @abstractmethod
    async def _show(self, creature: Creature) -> None: ...

    async def close(self) -> None:
        pass

    def rename_slug(self, renamed: dict[str, str], moved: dict[str, str]) -> None:
        """Creatures whose files moved (old slug -> new slug, old path -> new path),
        e.g. a character put in a campaign."""

    def _report(self, ok: bool, message: str) -> None:
        self.status = {"ok": ok, "message": message, "at": time.strftime("%H:%M:%S")}
        (log.error if ok is False else log.info)("[%s] %s", self.name, message)

    @staticmethod
    def fields(creature: Creature) -> dict[str, Any]:
        slot = creature.slot if creature.slot is not None else -1
        return {
            "slot": slot,
            "slot_hex2": f"{slot & 0xFF:02x}",
            "slot_hex4": f"{slot & 0xFFFF:04x}",
            "slug": creature.slug,
            "name": creature.name,
            "file": creature.video_path.name if creature.video_path else "",
            "path": str(creature.video_path) if creature.video_path else "",
        }

    def payload(self, creature: Creature) -> bytes:
        """Build bytes from payload_hex_template or payload_text_template."""
        values = self.fields(creature)
        if "payload_hex_template" in self.options:
            text = self.options["payload_hex_template"].format(**values)
            data = bytes.fromhex(text.replace(" ", ""))
        elif "payload_text_template" in self.options:
            data = self.options["payload_text_template"].format(**values).encode()
            data += self.options.get("line_ending", "").encode().decode("unicode_escape").encode()
        else:
            raise ValueError("set payload_hex_template or payload_text_template")
        return data


async def run_command(command: str, timeout_s: float = 10) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *shlex.split(command), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    output, _ = await asyncio.wait_for(process.communicate(), timeout_s)
    return process.returncode, output.decode(errors="replace").strip()


# --------------------------------------------------------------------------
# HDMI (default)
# --------------------------------------------------------------------------
class HdmiDriver(HoloDriver):
    """The /holo kiosk page follows the game over the WebSocket; nothing to send."""
    name, needs_slot = "hdmi", False

    async def _show(self, creature: Creature) -> None:
        self._report(True, f"HDMI page showing {creature.name}")

    async def off(self, idle_creature: Creature | None) -> None:
        self._report(True, "Hologram mode: HDMI monitor off, the fan shows the turn")

    async def sleep(self, idle_creature: Creature | None) -> None:
        self._report(True, "asleep: HDMI page black")


# --------------------------------------------------------------------------
# Wi-Fi
# --------------------------------------------------------------------------
class HttpDriver(HoloDriver):
    """
    options: url_template, method (GET|POST), body_template, headers, timeout_s
    e.g.  url_template: "http://192.168.4.1:8080/play?index={slot}"
    """
    name = "http"

    def __init__(self, options):
        super().__init__(options)
        import httpx  # imported here so the other drivers work without it
        self.client = httpx.AsyncClient(timeout=float(self.options.get("timeout_s", 3)))

    async def _show(self, creature: Creature) -> None:
        values = self.fields(creature)
        method = self.options.get("method", "GET").upper()
        url = self.options["url_template"].format(**values)
        body = self.options.get("body_template")
        response = await self.client.request(method, url, headers=self.options.get("headers"),
                                             content=body.format(**values) if body else None)
        self._report(response.is_success, f"{method} {url} -> {response.status_code}")

    async def close(self) -> None:
        await self.client.aclose()


class TcpDriver(HoloDriver):
    """options: host, port, payload_hex_template | payload_text_template, timeout_s, read_reply"""
    name = "tcp"

    async def _show(self, creature: Creature) -> None:
        host, port = self.options["host"], int(self.options["port"])
        timeout_s = float(self.options.get("timeout_s", 3))
        data = self.payload(creature)
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout_s)
        try:
            writer.write(data)
            await writer.drain()
            reply = b""
            if self.options.get("read_reply"):
                reply = await asyncio.wait_for(reader.read(256), timeout_s)
        finally:
            writer.close()
        self._report(True, f"tcp {host}:{port} <- {data.hex(' ')}"
                           + (f" (reply {reply.hex(' ')})" if reply else ""))


class UdpDriver(HoloDriver):
    """options: host, port, payload_hex_template | payload_text_template, repeat (default 1)"""
    name = "udp"

    async def _show(self, creature: Creature) -> None:
        host, port = self.options["host"], int(self.options["port"])
        data = self.payload(creature)
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol,
                                                           remote_addr=(host, port))
        try:
            for _ in range(int(self.options.get("repeat", 1))):   # UDP can drop; repeat helps
                transport.sendto(data)
                await asyncio.sleep(0.03)
        finally:
            transport.close()
        self._report(True, f"udp {host}:{port} <- {data.hex(' ')}")


# --------------------------------------------------------------------------
# USB
# --------------------------------------------------------------------------
class UsbSerialDriver(HoloDriver):
    """
    options: port (/dev/holofex-serial, /dev/ttyUSB0, /dev/ttyACM0), baud (115200),
             payload_hex_template | payload_text_template, line_ending ("\\r\\n"), read_reply
    """
    name = "usb_serial"

    async def _show(self, creature: Creature) -> None:
        import serial  # pyserial
        data = self.payload(creature)
        port = self.options.get("port", "/dev/holofex-serial")
        baud = int(self.options.get("baud", 115200))

        def write() -> bytes:
            with serial.Serial(port, baud, timeout=float(self.options.get("timeout_s", 1))) as link:
                link.write(data)
                link.flush()
                return link.read(64) if self.options.get("read_reply") else b""

        reply = await asyncio.to_thread(write)
        self._report(True, f"{port}@{baud} <- {data.hex(' ')}"
                           + (f" (reply {reply.hex(' ')})" if reply else ""))


class UsbBulkDriver(HoloDriver):
    """
    For a vendor-specific USB interface (no serial port, no drive).
    options: vendor_id ("0x1234"), product_id, interface (0), endpoint_out ("0x01"),
             payload_hex_template, timeout_ms (1000)
    Needs the udev rule from tools/setup_pi.sh so the service user can open the device.
    """
    name = "usb_bulk"

    async def _show(self, creature: Creature) -> None:
        import usb.core
        import usb.util
        data = self.payload(creature)
        vendor = int(str(self.options["vendor_id"]), 16)
        product = int(str(self.options["product_id"]), 16)
        interface = int(self.options.get("interface", 0))
        endpoint = int(str(self.options.get("endpoint_out", "0x01")), 16)

        def write() -> int:
            device = usb.core.find(idVendor=vendor, idProduct=product)
            if device is None:
                raise RuntimeError(f"USB device {vendor:04x}:{product:04x} not connected")
            try:
                if device.is_kernel_driver_active(interface):
                    device.detach_kernel_driver(interface)
            except (NotImplementedError, usb.core.USBError):
                pass
            written = device.write(endpoint, data, int(self.options.get("timeout_ms", 1000)))
            usb.util.dispose_resources(device)
            return written

        written = await asyncio.to_thread(write)
        self._report(True, f"usb {vendor:04x}:{product:04x} ep {endpoint:#04x} <- {written} bytes")


class UsbStorageDriver(HoloDriver):
    """
    The fan's SD card appears to the Pi as a USB drive. On every turn change:
      reconnect the drive -> mount -> replace the clip -> unmount -> hand back
    Handing back lets the fan read its card again and play the new clip:
      deauthorize   (default) software-unplug the USB device via the kernel's
                    "authorized" switch; the fan sees the Pi disconnect, and the
                    next turn re-connects it. No cable or power changes.
      power_cycle   switch the USB port's power off/on with uhubctl, rebooting a
                    USB-powered fan so it plays its only clip.
      none          just unmount (for fans that play straight from USB mode).
    Slower than a command link (typically 2-6 s per turn), but needs no protocol.
    Sends the clip itself, so no slots.json is needed.

    options:
      vendor_id: "1234"                     # from tools/discover_fan.py usb
      product_id: "5678"
      device: /dev/holofex-storage          # udev symlink installed by setup_pi.sh --usb
      mount_point: /mnt/holofex
      target_filename: "holo_current.mp4"   # the only clip this driver keeps on the card
      remove_other_clips: false             # true = delete every other video on the card
      handback: deauthorize | power_cycle | none
      power_cycle_command: "sudo uhubctl -l 1-1 -p 2 -a cycle -d 2"
      settle_s: 1.5                         # pause after handing back
    """
    name, needs_slot = "usb_storage", False
    needs_file = True          # the server downloads cloud clips before calling show()
    VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".avi"}
    def __init__(self, options):
        super().__init__(options)
        self.helper = self.options.get("helper_command", "sudo /usr/local/bin/holofex-mount")
        self.lock = asyncio.Lock()
        self.current_hash: str | None = None
        self.usb_id = f"{self.options.get('vendor_id', '')}:{self.options.get('product_id', '')}"

    async def _show(self, creature: Creature) -> None:
        if creature.video_path is None:
            self._report(False, f"{creature.name}: no clip file")
            return
        async with self.lock:   # turns can arrive faster than a copy finishes
            started = time.monotonic()
            digest = _quick_hash(creature.video_path)
            if digest == self.current_hash:
                self._report(True, f"{creature.name} already on the fan")
                return
            device = self.options.get("device", "/dev/holofex-storage")
            mount_point = self.options.get("mount_point", "/mnt/holofex")
            handback = self.options.get("handback", "deauthorize")

            if handback == "deauthorize":
                await self._helper(f"attach {self.usb_id}")
            await self._wait_for_device(device)
            await self._helper(f"mount {device} {mount_point}")
            try:
                await asyncio.to_thread(self._replace_clip, creature.video_path, Path(mount_point))
            finally:
                await self._helper(f"umount {device} {mount_point}")
            if handback == "deauthorize":
                await self._helper(f"release {self.usb_id}")
            elif handback == "power_cycle":
                code, output = await run_command(self.options["power_cycle_command"], timeout_s=20)
                if code:
                    raise RuntimeError(f"power cycle failed: {output}")
            await asyncio.sleep(float(self.options.get("settle_s", 1.5)))
            self.current_hash = digest
            self._report(True, f"{creature.name} copied to fan in {time.monotonic() - started:.1f} s")

    async def _helper(self, arguments: str) -> None:
        code, output = await run_command(f"{self.helper} {arguments}", timeout_s=30)
        if code:
            raise RuntimeError(f"holofex-mount {arguments.split()[0]} failed: {output}")

    def _replace_clip(self, source: Path, mount_point: Path) -> None:
        target = mount_point / self.options.get("target_filename", "holo_current.mp4")
        for existing in mount_point.iterdir():
            if existing.suffix.lower() in self.VIDEO_SUFFIXES and existing != target and \
                    (existing.name.startswith("holo_") or self.options.get("remove_other_clips")):
                existing.unlink()
        temporary = target.with_name(target.name + ".part")
        shutil.copyfile(source, temporary)
        os.replace(temporary, target)
        os.sync()

    async def _wait_for_device(self, device: str) -> None:
        for _ in range(60):   # up to ~15 s for the drive to enumerate
            if Path(device).exists():
                return
            await asyncio.sleep(0.25)
        raise RuntimeError(f"{device} not present - is the fan plugged in and in USB-drive mode?")


def _quick_hash(path: Path) -> str:
    """Size + first/last 64 KB: enough to tell clips apart without reading 20 MB."""
    size = path.stat().st_size
    digest = hashlib.sha1(str(size).encode())
    with path.open("rb") as handle:
        digest.update(handle.read(65536))
        handle.seek(max(0, size - 65536))
        digest.update(handle.read(65536))
    return digest.hexdigest()


# --------------------------------------------------------------------------
# Generic
# --------------------------------------------------------------------------
class ShellDriver(HoloDriver):
    """options: command_template, timeout_s, needs_slot (default true)"""
    name = "shell"

    def __init__(self, options):
        super().__init__(options)
        self.needs_slot = bool(self.options.get("needs_slot", True))
        self.needs_file = "{path}" in self.options.get("command_template", "")

    async def _show(self, creature: Creature) -> None:
        command = self.options["command_template"].format(**self.fields(creature))
        code, output = await run_command(command, float(self.options.get("timeout_s", 10)))
        self._report(code == 0, f"`{command}` exited {code}" + (f": {output[:200]}" if output else ""))


class StepDriver(HoloDriver):
    """
    Only NEXT/PREV available (IR remote via ir-ctl, a GPIO-wired button, a
    next/prev command over serial...). Tracks the slot and presses the short way round.
    options: next_command, prev_command, playlist_length, start_slot, press_delay_s
    POST /api/fan/resync {"slot": N} if someone changes the fan by hand.
    """
    name = "step"

    def __init__(self, options):
        super().__init__(options)
        self.current_slot = int(self.options.get("start_slot", 0))
        self.lock = asyncio.Lock()

    async def _show(self, creature: Creature) -> None:
        length = int(self.options["playlist_length"])
        async with self.lock:
            forward = (creature.slot - self.current_slot) % length
            backward = (self.current_slot - creature.slot) % length
            command, presses = (self.options["next_command"], forward) if forward <= backward \
                else (self.options["prev_command"], backward)
            for _ in range(presses):
                code, output = await run_command(command)
                if code:
                    raise RuntimeError(f"`{command}` failed: {output}")
                await asyncio.sleep(float(self.options.get("press_delay_s", 0.35)))
            self.current_slot = creature.slot
        self._report(True, f"slot {creature.slot} ({presses} presses)")

    def resync(self, slot: int) -> None:
        self.current_slot = slot


# --------------------------------------------------------------------------
# HD42 / Holoscope fan (decoded from captures, 2026-12-19)
# --------------------------------------------------------------------------
class HoloscopeDriver(HoloDriver):
    """
    The HD42 fan (Holoscope app) never accepts connections: the controller is the
    server. The Pi does what the app does:
      * broadcast "<pi ip>HS" to UDP 8988 every 1.5 s until the fan connects,
      * accept the fan's TCP connection on port 6666,
      * send a heartbeat 5A 0D 0D F5 every 2.5 s,
      * play clip N with 5A 87 NN NN F5 (NN counts from 1), pause 5A 03 03 F5,
        resume 5A 04 04 F5, repeat-one-clip 5A 06 06 F5, cycle-all-clips 5A 05 05 F5.
    The fan reports its file list (5A 84 ...) and a status twice a second
    (5A 86 FL CC ...: CC = current clip counted from 0; FL bit 0x08 = playing,
    bit 0x04 = cycling through all clips). The driver puts the fan in repeat-one mode,
    and re-sends "play" if the fan still moves on by itself.

    Only one controller can hold the fan: while the tracker has it, the Holoscope app
    can't see it. Use POST /api/fan/release before uploading clips with the app, and
    POST /api/fan/claim (or restart the service) afterwards.

    Power: on 5A 01 01 F5, standby 5A 02 02 F5 (status flag 0x40 = on). The fan stays
    connected in standby.

    Clips: the tracker uploads creatures' square clips itself (upload(); format in
    holoscope_format.py) and remembers which fan file is which creature in fan_clips.json.
      upload: 5A 84 <n> "<8 digits>.mp4" <xor> F5  ->  fan answers 5A 0E 0E F5
              then the clip data  ->  5A 91 00 00 00 00 00 F5 (repeated) until the fan's
              file list includes the new name
      delete: 5A 80 NN NN F5 (NN = position in the file list, from 1)
    Creatures without an uploaded clip fall back to slots.json (position in the fan's file
    list, from 0), for clips put on the fan with the Holoscope app.

    options:
      announce_ip: auto        # the Pi's address on the fan's network (auto = every network
                               #   the Pi is on, re-checked every few seconds: survives new DHCP
                               #   addresses and a move to another network)
      broadcast: auto          # broadcast address (auto = each network's own, from its netmask)
      port: 6666               # where the fan connects
      announce_port: 8988
      hold_clip: true          # keep the fan on the active creature's clip
      loop: single             # single = repeat the current clip | all = cycle | leave = don't touch
      idle: standby            # when the fight is cleared / Display = Monitor:
                               #   standby (power off) | clip | pause | idle_slot | nothing
                               #   clip = loop the between-fights clip (media/static/), which the
                               #   tracker uploads; standby when Display = Monitor
      idle_minutes: 10         # idle: clip only: standby after this long without a fight (0 = never)
      idle_slot: 0             # used when idle: idle_slot
      clip_map: fan_clips.json # which fan file holds which creature (written by the tracker)
      fps: 19.25               # frame rate of uploaded clips (what the Holoscope app uses)
      mirror: false            # flip uploaded clips left-right
      clean_up: true           # between fights, delete duplicates and unused monsters from the fan
      monster_days: 30         # ...monsters not shown for this long (0 = however long)
      max_clips: 200           # ...and above this many clips, the least recently shown monsters
    """
    name = "holoscope"
    needs_slot = False                           # works out its own slots (uploads + slots.json)
    POWER_ON = bytes.fromhex("5a0101f5")
    POWER_OFF = bytes.fromhex("5a0202f5")
    UPLOAD_DONE = bytes.fromhex("5a9100000000" "00f5")
    HEARTBEAT = bytes.fromhex("5a0d0df500")      # exactly what the app sends
    PAUSE = bytes.fromhex("5a0303f5")
    RESUME = bytes.fromhex("5a0404f5")
    LOOP_ALL = bytes.fromhex("5a0505f5")
    LOOP_SINGLE = bytes.fromhex("5a0606f5")
    MAX_CLIPS = 255                              # "play clip N" has one byte for N

    def __init__(self, options):
        super().__init__(options)
        self.port = int(self.options.get("port", 6666))
        self.announce_port = int(self.options.get("announce_port", 8988))
        self.writer: asyncio.StreamWriter | None = None
        self.fan_ip: str | None = None
        self.files: list[str] = []
        self.clip: int | None = None          # fan's current clip, from 0
        self.playing: bool | None = None
        self.cycling: bool | None = None      # fan moves on to the next clip by itself
        self.last_loop_command = 0.0
        self.wanted: int | None = None        # clip we asked for, from 0
        self.last_command = 0.0
        self.released = False
        self.powered: bool | None = None      # status flag 0x40
        self.last_power = float("-inf")       # when we last switched it
        self.deleting: str | None = None      # file being deleted: it's meant to go from the list
        self.upload_progress = 0.0            # 0-1, of the clip being sent
        self.uploading: str | None = None     # creature being uploaded (blocks other commands)
        self.upload_ready = asyncio.Event()   # fan's 5A 0E 0E F5
        self.files_changed = asyncio.Event()
        self.send_lock = asyncio.Lock()
        self.clip_map_path = Path(self.options.get("clip_map", "fan_clips.json"))
        self.clip_map: dict[str, dict[str, Any]] = self._load_map()
        self.connected = asyncio.Event()
        self.idle_clip: Creature | None = None        # idle: clip, while there's no fight
        self.idle_over = False                        # ...and it has had its idle_minutes
        self.idle_minutes = float(self.options.get("idle_minutes", 10))
        self.idle_timer: asyncio.Task | None = None
        self.on_ready: Callable[[], Awaitable[None]] | None = None    # fan connected and reported its state
        self.on_change: Callable[[], Awaitable[None]] | None = None   # status changed by itself
        self.ready_parts: set[str] = set()            # what it has reported since connecting
        self.tasks: list[asyncio.Task] = []
        self.server: asyncio.AbstractServer | None = None
        self.status = {"ok": None, "message": "waiting for the fan to connect", "at": None}
        loop = asyncio.get_running_loop()
        self.tasks.append(loop.create_task(self._start()))

    # ---- frames ------------------------------------------------------------
    @staticmethod
    def play_frame(clip_from_zero: int) -> bytes:
        number = clip_from_zero + 1
        if not 1 <= number <= 255:
            raise ValueError(f"clip number {number} out of range")
        return bytes([0x5A, 0x87, number, number, 0xF5])

    # ---- connection management ---------------------------------------------
    async def _start(self) -> None:
        self.server = await asyncio.start_server(self._on_fan, "0.0.0.0", self.port)
        self.tasks.append(asyncio.create_task(self._announce_loop()))
        self.tasks.append(asyncio.create_task(self._heartbeat_loop()))
        log.info("[holoscope] waiting for the fan on TCP %s", self.port)

    def _announcements(self) -> list[tuple[str, str]]:
        """(the Pi's address, where to broadcast it) for every network the fan might be on.

        Worked out again every few seconds, so new DHCP addresses, a different subnet size,
        or Wi-Fi coming up late after boot (e.g. at a new location) are all picked up."""
        ip = self.options.get("announce_ip", "auto")
        broadcast = self.options.get("broadcast", "auto")
        if ip not in (None, "auto"):                          # pinned in config.yaml
            if broadcast in (None, "auto"):
                broadcast = ip.rsplit(".", 1)[0] + ".255"
            return [(ip, broadcast)]
        found = local_ipv4_networks()
        if broadcast not in (None, "auto"):
            return [(address, broadcast) for address, _ in found]
        return found

    async def _announce_loop(self) -> None:
        import socket
        targets: list[tuple[str, str]] = []
        checked = 0.0
        while True:
            if self.connected.is_set() or self.released:
                checked = 0.0                                 # re-check networks after a drop
                await asyncio.sleep(1)
                continue
            if time.monotonic() - checked > 10:
                new_targets = self._announcements()
                checked = time.monotonic()
                if new_targets != targets:
                    targets = new_targets
                    where = ", ".join(f"{ip} (broadcast {bc})" for ip, bc in targets) or "no network yet"
                    self._report(None, f"looking for the fan from {where}")
            for ip, broadcast in targets:
                message = f"{ip}HS".encode()
                # The network's own broadcast address, and 255.255.255.255 as a fallback.
                for destination in dict.fromkeys((broadcast, "255.255.255.255")):
                    try:
                        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                            if destination == "255.255.255.255":
                                sock.bind((ip, 0))            # leave through this network
                            sock.sendto(message, (destination, self.announce_port))
                    except OSError as error:
                        log.debug("[holoscope] announce %s -> %s failed: %s", ip, destination, error)
            await asyncio.sleep(1.5)

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(2.5)
            if self.writer is not None and not self.send_lock.locked():
                try:
                    self.writer.write(self.HEARTBEAT)
                    await self.writer.drain()
                except (OSError, ConnectionError):
                    self._drop("heartbeat failed")

    async def _on_fan(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.released or self.writer is not None:
            writer.close()                       # one fan connection at a time
            return
        self.writer, self.fan_ip = writer, writer.get_extra_info("peername")[0]
        self.ready_parts = set()
        self.connected.set()
        self._report(True, f"fan connected from {self.fan_ip}")
        buffer = bytearray()
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                buffer.extend(data)
                for frame in self._frames(buffer):
                    await self._handle(frame)
        except (OSError, ConnectionError):
            pass
        if self.writer is writer:
            self._drop("fan disconnected")

    def _drop(self, why: str, report: bool = True) -> None:
        if self.writer is not None:
            try:
                self.writer.close()
            except Exception:  # noqa: BLE001
                pass
        self.writer = None
        self.connected.clear()
        if report:
            self._report(False, f"{why}; waiting for it to reconnect")

    @staticmethod
    def _frames(buffer: bytearray) -> list[bytes]:
        frames = []
        while True:
            start = buffer.find(0x5A)
            if start < 0:
                buffer.clear()
                return frames
            del buffer[:start]
            if len(buffer) < 2:
                return frames
            kind = buffer[1]
            if kind == 0x86:                      # fixed 11-byte status
                if len(buffer) < 11:
                    return frames
                frames.append(bytes(buffer[:11])); del buffer[:11]
                continue
            if kind == 0x84:                      # 5A 84 <len16> <text> 00 F5
                if len(buffer) < 4:
                    return frames
                total = 4 + int.from_bytes(buffer[2:4], "big") + 2
                if len(buffer) < total:
                    return frames
                frames.append(bytes(buffer[:total])); del buffer[:total]
                continue
            end = buffer.find(0xF5, 2)            # other frames: up to the next F5 that ends one
            while end >= 0 and end + 1 < len(buffer) and buffer[end + 1] != 0x5A:
                end = buffer.find(0xF5, end + 1)
            if end < 0 or (end + 1 == len(buffer) and len(buffer) < 4):
                return frames
            frames.append(bytes(buffer[:end + 1])); del buffer[:end + 1]

    async def _handle(self, frame: bytes) -> None:
        kind = frame[1]
        if kind == 0x84:
            text = frame[4:-2].split(b"\x00")[0].decode(errors="replace")
            wanted = self.files[self.wanted] if self.wanted is not None and self.wanted < len(self.files) else None
            self.files = [name for name in text.split("/") if name]
            if wanted is not None:                  # a deleted clip shifts the ones after it
                self.wanted = self.files.index(wanted) if wanted in self.files else None
            self.files_changed.set()
            self._forget_missing()
            self._heard("files")
        elif kind == 0x0E:
            self.upload_ready.set()
        elif kind == 0x86 and len(frame) == 11:
            checksum = 0
            for byte in frame[2:-2]:
                checksum ^= byte
            if checksum != frame[-2]:
                return
            self.playing = bool(frame[2] & 0x08)
            self.cycling = bool(frame[2] & 0x04)
            if time.monotonic() - self.last_power > 2:      # else it may be from before the command
                self.powered = bool(frame[2] & 0x40)
            self.clip = frame[3]
            self._heard("status")
            if self.send_lock.locked():
                return                              # an upload is running: send nothing
            loop = self.options.get("loop", "single")
            wrong_loop = (loop == "single" and self.cycling) or (loop == "all" and not self.cycling)
            if wrong_loop and time.monotonic() - self.last_loop_command > 3:
                self.last_loop_command = time.monotonic()
                log.info("[holoscope] setting the fan to %s",
                         "repeat the current clip" if loop == "single" else "cycle all clips")
                await self._send(self.LOOP_SINGLE if loop == "single" else self.LOOP_ALL)
            hold = self.options.get("hold_clip", True)
            if (hold and self.wanted is not None and self.playing and self.clip != self.wanted
                    and time.monotonic() - self.last_command > 3):
                log.info("[holoscope] fan moved to clip %s; back to %s", self.clip, self.wanted)
                await self._send(self.play_frame(self.wanted))

    def _heard(self, part: str) -> None:
        """Once per connection, when the fan has reported both its files and its power state."""
        if part in self.ready_parts:
            return
        self.ready_parts.add(part)
        if len(self.ready_parts) == 2 and self.on_ready is not None:
            self.tasks = [task for task in self.tasks if not task.done()]
            self.tasks.append(asyncio.create_task(self.on_ready()))

    async def _send(self, frame: bytes) -> None:
        if self.send_lock.locked() and asyncio.current_task() is not self._lock_owner:
            async with self.send_lock:          # wait for an upload to finish
                pass
        if self.writer is None:
            raise RuntimeError("fan not connected")
        self.writer.write(frame)
        await self.writer.drain()
        self.last_command = time.monotonic()

    _lock_owner: asyncio.Task | None = None

    async def _power(self, on: bool) -> None:
        if on and self.powered is False:
            self.last_power = time.monotonic()
            await self._send(self.POWER_ON)
            self.powered = True
            await asyncio.sleep(1.5)            # let it spin up before choosing a clip
        elif not on and self.powered is not False:
            self.powered = False                    # first: if this is interrupted, the next turn powers up
            self.last_power = time.monotonic()
            await self._send(self.POWER_OFF)

    # ---- clips on the fan ---------------------------------------------------
    def _load_map(self) -> dict[str, dict[str, Any]]:
        try:
            return json.loads(self.clip_map_path.read_text())
        except (OSError, ValueError):
            return {}

    def _save_map(self) -> None:
        temporary = self.clip_map_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.clip_map, indent=1, sort_keys=True))
        os.replace(temporary, self.clip_map_path)

    FORGET_AFTER = 86400                         # seconds a clip must be off the fan's list

    def _forget_missing(self) -> None:
        """Clips deleted from the fan (e.g. with the app) are no longer mapped, but only once they've
        been off its list for a day: the fan has sent lists with clips left out that were still there."""
        if not self.files:
            return
        now, changed, missing = time.time(), False, []
        for name, info in list(self.clip_map.items()):
            if name in self.files:
                changed |= info.pop("missing", None) is not None
            elif name == self.deleting:
                continue
            elif "missing" not in info:
                info["missing"], changed = now, True
                missing.append(name)
            elif now - info["missing"] > self.FORGET_AFTER:
                del self.clip_map[name]
                changed = True
        if missing:
            log.warning("[holoscope] the fan's list (%d clips) leaves out %s", len(self.files), ", ".join(missing))
        if changed:
            self._save_map()

    @property
    def list_incomplete(self) -> bool:
        """Clips we know of have just gone from the fan's list. Clips are deleted by their position in
        it, so nothing may be deleted until that's settled."""
        return not self.files or any("missing" in info for info in self.clip_map.values())

    def copies_of(self, slug: str) -> list[str]:
        """The fan files holding this creature's clip, newest upload first."""
        names = [n for n, info in self.clip_map.items() if info.get("slug") == slug and n in self.files]
        return sorted(names, key=lambda n: self.clip_map[n].get("uploaded", 0), reverse=True)

    def _note_used(self, slot: int) -> None:
        """Remember when a clip was last shown (saved at most once an hour: it's an SD card)."""
        info = self.clip_map.get(self.files[slot]) if slot < len(self.files) else None
        if info is not None and time.time() - info.get("used", 0) > 3600:
            info["used"] = round(time.time())
            self._save_map()

    def rename_slug(self, renamed: dict[str, str], moved: dict[str, str]) -> None:
        """Keep the fan's copy of a clip whose file moved, rather than uploading it again."""
        changed = False
        for info in self.clip_map.values():
            if info.get("slug") in renamed:
                info["slug"] = renamed[info["slug"]]
                info["path"] = moved.get(info.get("path", ""), info.get("path", ""))
                changed = True
        if changed:
            self._save_map()

    def fan_file_for(self, slug: str, source: dict[str, Any] | None = None) -> str | None:
        """The fan file holding this creature's clip (the current version, if `source` given)."""
        newest_first = sorted(self.clip_map.items(), key=lambda item: item[1].get("uploaded", 0), reverse=True)
        for name, info in newest_first:
            if info.get("slug") == slug and (not self.files or name in self.files):
                if source is None or all(info.get(k) == v for k, v in source.items()):
                    return name
        return None

    def slot_for(self, slug: str) -> int | None:
        name = self.fan_file_for(slug)
        if name and name in self.files:
            return self.files.index(name)
        return None

    def _new_name(self) -> str:
        """8 digits like the app's (day, hour, minute, second), unused on the fan."""
        stamp = int(time.strftime("%d%H%M%S"))
        while f"{stamp:08d}" in self.files or f"{stamp:08d}" in self.clip_map:
            stamp += 1
        return f"{stamp:08d}"

    async def upload(self, payload: bytes, slug: str, label: str, source: dict[str, Any]) -> str:
        """Send one converted clip (holoscope_format.encode_clip) to the fan. Returns its file name."""
        await self._wait_connected(10)
        if len(self.files) >= self.MAX_CLIPS:
            raise RuntimeError(f"the fan is full ({self.MAX_CLIPS} clips): clean it up on the Fan tab")
        old = self.fan_file_for(slug)
        name = self._new_name()
        file_name = f"{name}.mp4".encode()
        body = bytes([len(file_name)]) + file_name
        checksum = 0
        for byte in body:
            checksum ^= byte
        async with self.send_lock:
            self._lock_owner = asyncio.current_task()
            self.uploading = label
            try:
                self.upload_ready.clear()
                await self._send(bytes([0x5A, 0x84]) + body + bytes([checksum, 0xF5]))
                try:
                    await asyncio.wait_for(self.upload_ready.wait(), 10)
                except asyncio.TimeoutError:
                    raise RuntimeError("the fan didn't accept the upload") from None
                started = time.monotonic()
                view = memoryview(payload)
                for offset in range(0, len(payload), 65536):
                    if self.writer is None:
                        raise RuntimeError("fan disconnected during the upload")
                    self.writer.write(view[offset:offset + 65536])
                    await self.writer.drain()
                    self.upload_progress = min(1.0, (offset + 65536) / max(len(payload), 1))
                for _ in range(120):                 # "done", until the new file is listed
                    self.files_changed.clear()
                    await self._send(self.UPLOAD_DONE)
                    try:
                        await asyncio.wait_for(self.files_changed.wait(), 0.5)
                    except asyncio.TimeoutError:
                        pass
                    if name in self.files:
                        break
                else:
                    raise RuntimeError("the fan didn't list the new clip")
                seconds = time.monotonic() - started
            finally:
                self.uploading = None
                self.upload_progress = 0.0
                self._lock_owner = None
        self.clip_map[name] = {"slug": slug, "name": label, **source,
                               "uploaded": round(time.time()), "used": round(time.time())}
        self._save_map()
        self._report(True, f"{label}: uploaded to the fan ({len(payload) / 1e6:.1f} MB in {seconds:.0f} s)")
        if old and old != name:
            try:
                await self.delete(old)               # replaced by a newer render
            except RuntimeError as error:            # the new one is there; cleaning up gets the old one later
                log.warning("[holoscope] old copy of %s not deleted: %s", label, error)
        return name

    async def delete(self, name: str) -> None:
        """Delete one clip, and check that it, and nothing else, has gone from the fan's list."""
        if self.send_lock.locked():
            async with self.send_lock:              # an upload changes the positions: wait for it
                pass
        if name not in self.files:
            raise RuntimeError(f"{name} is not on the fan")
        if self.list_incomplete:
            raise RuntimeError("the fan's clip list looks incomplete, so nothing was deleted")
        before = list(self.files)
        number = before.index(name) + 1
        self.deleting = name
        try:
            self.files_changed.clear()
            await self._send(bytes([0x5A, 0x80, number, number, 0xF5]))
            deadline = time.monotonic() + 8
            while name in self.files:
                self.files_changed.clear()
                try:
                    await asyncio.wait_for(self.files_changed.wait(), max(0.01, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    raise RuntimeError(f"the fan didn't confirm deleting {name}") from None
        finally:
            self.deleting = None
        self.clip_map.pop(name, None)
        self._save_map()
        lost = [other for other in before if other != name and other not in self.files]
        if lost:
            raise RuntimeError(f"after deleting {name} the fan's list also leaves out {', '.join(lost)}")

    async def _wait_connected(self, seconds: float = 4) -> None:
        if self.released:
            raise RuntimeError("released for the Holoscope app (POST /api/fan/claim to take it back)")
        try:
            await asyncio.wait_for(self.connected.wait(), seconds)
        except asyncio.TimeoutError:
            raise RuntimeError("fan not connected - is it on and on the same Wi-Fi? "
                               "Close the Holoscope app; only one controller can hold it") from None
        for _ in range(60):                         # its clip list and status follow within a moment: until
            if len(self.ready_parts) == 2:          # then every clip seems missing, and standby goes unnoticed
                break
            await asyncio.sleep(0.05)

    # ---- between-fights clip (idle: clip) --------------------------------------
    @property
    def wants_idle_clip(self) -> bool:
        return self.options.get("idle", "standby") == "clip"

    def _stop_idle(self) -> None:
        self.idle_clip = None
        self.idle_over = False
        if self.idle_timer is not None:
            self.idle_timer.cancel()
            self.idle_timer = None

    async def _play_idle(self) -> None:
        creature = self.idle_clip
        await self._wait_connected()
        if creature is None or creature is not self.idle_clip:
            return                                      # a fight started meanwhile
        if self.slot_for(creature.slug) is None and creature.slot is None:
            self.wanted = None
            await self._power(False)                    # don't leave the last creature up
            self._report(None, "between-fights clip: not on the fan yet")
            return
        await self._show(creature)
        if self.idle_minutes > 0 and self.idle_timer is None and creature is self.idle_clip:
            self.idle_timer = asyncio.create_task(self._idle_timeout())

    async def _idle_timeout(self) -> None:
        await asyncio.sleep(self.idle_minutes * 60)
        self.idle_over = True
        self.wanted = None
        try:
            await self._power(False)
            self._report(True, f"no fight for {self.idle_minutes:g} min: fan in standby")
        except Exception as error:  # noqa: BLE001
            self._report(False, f"idle: {error}")       # resume_idle() does it on reconnecting
        if self.on_change is not None:
            await self.on_change()

    async def resume_idle(self) -> None:
        """The fan (re)connected with no fight on: play the clip, or stay in standby if its time is up."""
        if self.idle_clip is None:
            return
        try:
            if self.idle_over:
                await self._power(False)
                self._report(True, "no fight: fan in standby")
            else:
                await self._play_idle()
        except Exception as error:  # noqa: BLE001
            self._report(False, f"idle: {error}")

    # ---- driver API ----------------------------------------------------------
    async def show(self, creature: Creature) -> None:
        self._stop_idle()
        await super().show(creature)

    async def _show(self, creature: Creature) -> None:
        await self._wait_connected()
        slot = self.slot_for(creature.slug)
        if slot is not None:
            creature = replace(creature, slot=slot)
        if creature.slot is None:
            self.wanted = None
            note = "uploading" if self.uploading else "not on the fan yet"
            self._report(False, f"{creature.name}: {note}")
            return
        await self._power(True)
        if self.files and creature.slot >= len(self.files):
            self._report(False, f"{creature.name}: slot {creature.slot} but the fan has only "
                                f"{len(self.files)} clips")
            return
        self.wanted = creature.slot
        await self._send(self.play_frame(creature.slot))
        self._note_used(creature.slot)
        name = self.files[creature.slot] if self.files else f"#{creature.slot + 1}"
        self._report(True, f"{creature.name}: fan clip {creature.slot + 1} ({name})")

    async def off(self, idle_creature: Creature | None) -> None:
        self._stop_idle()
        try:
            self.wanted = None
            await self._wait_connected()
            if self.options.get("idle", "standby") in ("standby", "clip"):
                await self._power(False)
                self._report(True, "Display set to Monitor: fan in standby")
            else:
                await self._send(self.PAUSE)
                self._report(True, "Display set to Monitor: fan paused")
        except Exception as error:  # noqa: BLE001
            self._report(False, f"off: {error}")

    async def sleep(self, idle_creature: Creature | None) -> None:
        """Motor and LEDs off, whatever the `idle` option says. The fan stays on Wi-Fi."""
        self._stop_idle()
        self.wanted = None                          # or hold_clip would start it again
        if self.released:
            return                                  # the Holoscope app has the fan
        try:
            await self._wait_connected()
            await self._power(False)
            self._report(True, "asleep: fan in standby")
        except Exception as error:  # noqa: BLE001
            self._report(False, f"sleep: {error}")  # fan_ready() does it on reconnecting

    async def idle(self, idle_creature: Creature | None) -> None:
        mode = self.options.get("idle", "standby")
        self._stop_idle()
        try:
            if mode == "clip":
                if idle_creature is not None:
                    self.idle_clip = idle_creature
                    await self._play_idle()
                    return
                mode = "standby"                        # nothing in media/static/
            if mode == "idle_slot" and idle_creature is not None and idle_creature.slot is not None:
                await self.show(idle_creature)
                return
            self.wanted = None
            if mode == "standby":
                await self._wait_connected()
                await self._power(False)
                self._report(True, "fight cleared: fan in standby")
            elif mode == "pause":
                await self._wait_connected()
                await self._send(self.PAUSE)
                self._report(True, "fight cleared: fan paused")
        except Exception as error:  # noqa: BLE001
            self._report(False, f"idle: {error}")

    def release(self) -> None:
        """Let the Holoscope app have the fan (e.g. to upload clips)."""
        self.released = True
        self.wanted = None
        if self.idle_timer is not None:                 # starts again when the fan is claimed back
            self.idle_timer.cancel()
            self.idle_timer = None
        self._drop("released", report=False)
        self._report(None, "released: the Holoscope app can connect now")

    def claim(self) -> None:
        self.released = False
        self._report(None, "claiming: close the Holoscope app; the fan reconnects in a few seconds")

    def describe_fan(self) -> dict[str, Any]:
        return {"connected": self.connected.is_set(), "fan_ip": self.fan_ip, "files": self.files,
                "clip": self.clip, "playing": self.playing, "cycling": self.cycling,
                "powered": self.powered, "uploading": self.uploading, "released": self.released,
                "clips": {name: self.clip_map.get(name, {}).get("name") for name in self.files}}

    async def close(self) -> None:
        self._stop_idle()
        for task in self.tasks:
            task.cancel()
        if self.writer is not None:
            self.writer.close()
        if self.server is not None:
            self.server.close()


DRIVER_TYPES: dict[str, type[HoloDriver]] = {
    "hdmi": HdmiDriver,
    "http": HttpDriver,
    "tcp": TcpDriver,
    "udp": UdpDriver,
    "usb_serial": UsbSerialDriver,
    "usb_bulk": UsbBulkDriver,
    "usb_storage": UsbStorageDriver,
    "shell": ShellDriver,
    "step": StepDriver,
    "holoscope": HoloscopeDriver,
}


def local_ipv4_networks() -> list[tuple[str, str]]:
    """[(address, broadcast address)] for each of this machine's IPv4 networks, loopback excluded.

    Linux (the Pi): from `ip -j -4 addr`, so the broadcast matches the real netmask (a /23 or
    /16 venue network as well as a home /24). Elsewhere, or if that fails: the address used
    for the default route, assuming a /24."""
    import ipaddress
    import socket
    import subprocess
    networks: list[tuple[str, str]] = []
    try:
        output = subprocess.run(["ip", "-j", "-4", "addr", "show", "up"], capture_output=True,
                                text=True, timeout=5).stdout
        for interface in json.loads(output or "[]"):
            if "LOOPBACK" in interface.get("flags", []):
                continue
            for info in interface.get("addr_info", []):
                address = info.get("local")
                if not address or address.startswith("169.254."):
                    continue
                broadcast = info.get("broadcast") or str(ipaddress.ip_network(
                    f"{address}/{info.get('prefixlen', 24)}", strict=False).broadcast_address)
                networks.append((address, broadcast))
    except (OSError, ValueError, subprocess.SubprocessError):
        networks = []
    if networks:
        return networks
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("8.8.8.8", 9))                       # no packet is sent
            address = probe.getsockname()[0]
        return [(address, address.rsplit(".", 1)[0] + ".255")]
    except OSError:
        return []                                               # no network yet: try again shortly


def build_drivers(configs: list[dict[str, Any]] | None) -> list[HoloDriver]:
    drivers = []
    for entry in configs or [{"type": "hdmi"}]:
        driver_type = entry.get("type")
        if driver_type not in DRIVER_TYPES:
            raise ValueError(f"Unknown driver '{driver_type}'. Choose from: {', '.join(DRIVER_TYPES)}")
        drivers.append(DRIVER_TYPES[driver_type](entry.get("options")))
    return drivers
