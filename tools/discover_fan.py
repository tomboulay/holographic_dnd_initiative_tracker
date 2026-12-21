#!/usr/bin/env python3
"""
Find out how this Holofex can be reached from the Pi, over USB and/or Wi-Fi,
and print the config.yaml / udev snippets to match.

    python3 tools/discover_fan.py usb      # unplug the fan's USB, run, plug in when asked
    python3 tools/discover_fan.py wifi     # list networks; probe the fan if already joined
    python3 tools/discover_fan.py wifi --host 192.168.4.1   # probe a specific address

USB: compares USB devices before and after you plug the fan in, then reports
     whether it appeared as a serial port, a drive (its SD card), or a
     vendor-specific device, with the matching driver and udev rule.
Wi-Fi: shows nearby networks (the fan's is usually named after the product)
     and, once the Pi has joined it (tools/join_fan_wifi.sh), finds the fan's
     address and which TCP ports answer, grabbing any HTTP page or banner.

Read-only: it never writes to the fan.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path

COMMON_PORTS = [21, 22, 23, 53, 80, 81, 443, 554, 1234, 1883, 2000, 3000, 4000, 4321, 5000, 5001,
                5555, 6000, 6666, 7000, 7777, 8000, 8001, 8008, 8080, 8081, 8088, 8686, 8800, 8888,
                8899, 9000, 9001, 9090, 9527, 9999, 10000, 12345, 18080, 20000, 50000]
FAN_NAME_HINT = re.compile(r"holo|fan|3d|hologram|led|display", re.I)


def run(command: list[str]) -> str:
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=20).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""


# --------------------------------------------------------------------------
# USB
# --------------------------------------------------------------------------
def usb_snapshot() -> dict[str, dict[str, str]]:
    devices = {}
    for device in Path("/sys/bus/usb/devices").glob("*"):
        vendor = device / "idVendor"
        if not vendor.exists():
            continue
        read = lambda name: (device / name).read_text().strip() if (device / name).exists() else ""
        devices[device.name] = {"vendor": read("idVendor"), "product": read("idProduct"),
                                "manufacturer": read("manufacturer"), "name": read("product"),
                                "sysname": device.name}
    return devices


def interfaces_of(sysname: str) -> list[dict[str, str]]:
    found = []
    for interface in Path("/sys/bus/usb/devices").glob(f"{sysname}:*"):
        read = lambda name: (interface / name).read_text().strip() if (interface / name).exists() else ""
        driver = (interface / "driver").resolve().name if (interface / "driver").exists() else "none"
        endpoints = [e.name for e in interface.glob("ep_*")]
        found.append({"interface": interface.name, "class": read("bInterfaceClass"),
                      "driver": driver, "endpoints": " ".join(endpoints)})
    return found


def serial_ports() -> set[str]:
    return {str(p) for pattern in ("ttyUSB*", "ttyACM*") for p in Path("/dev").glob(pattern)}


def usb_block_devices() -> list[dict]:
    output = run(["lsblk", "-J", "-o", "NAME,LABEL,SIZE,TRAN,FSTYPE,MOUNTPOINT,VENDOR,MODEL"])
    if not output:
        return []
    disks = json.loads(output).get("blockdevices", [])
    return [d for d in disks if d.get("tran") == "usb"]


def discover_usb() -> None:
    input("Unplug the fan's USB cable from the Pi (leave the fan powered), then press Enter… ")
    before_usb, before_serial = usb_snapshot(), serial_ports()
    before_disks = {d["name"] for d in usb_block_devices()}
    input("Now plug the fan into the Pi by USB and press Enter… ")
    print("Waiting 5 s for it to enumerate…")
    import time
    time.sleep(5)
    new_usb = {k: v for k, v in usb_snapshot().items() if k not in before_usb}
    new_serial = serial_ports() - before_serial
    new_disks = [d for d in usb_block_devices() if d["name"] not in before_disks]

    if not new_usb:
        print("\nNo new USB device appeared. The fan's USB port is probably power-only, or it\n"
              "needs to be switched into a USB/PC mode first (check the manual or the app).\n"
              "Use Wi-Fi (discover_fan.py wifi) or HDMI instead.")
        return

    for device in new_usb.values():
        print(f"\nNew USB device {device['vendor']}:{device['product']}  "
              f"{device['manufacturer']} {device['name']}  (bus path {device['sysname']})")
        for interface in interfaces_of(device["sysname"]):
            print(f"  interface {interface['interface']}  class 0x{interface['class']}  "
                  f"driver={interface['driver']}  endpoints={interface['endpoints']}")
    vendor, product = next(iter(new_usb.values()))["vendor"], next(iter(new_usb.values()))["product"]
    sysname = next(iter(new_usb.values()))["sysname"]

    if new_disks:
        disk = new_disks[0]
        partition = (disk.get("children") or [disk])[0]
        print(f"\n➜ The fan shows up as a USB DRIVE: /dev/{partition['name']} "
              f"({partition.get('fstype') or '?'}, {disk.get('size')}, label {partition.get('label') or '-'})")
        print("  Driver: usb_storage. Its clips can be swapped on every turn.")
        print_udev(vendor, product, "storage")
        if "." in sysname:                     # behind a hub, e.g. Pi 4: "1-1.2" -> hub 1-1, port 2
            hub, _, port = sysname.rpartition(".")
        else:                                  # root port, e.g. Pi 5: "3-1" -> hub 3, port 1
            hub, _, port = sysname.partition("-")
        print(f"""
  config.yaml:
    - type: usb_storage
      options:
        device: /dev/holofex-storage
        mount_point: /mnt/holofex
        vendor_id: "{vendor}"
        product_id: "{product}"
        handback: deauthorize      # if the fan doesn't pick up the new clip, try power_cycle:
        # power_cycle_command: "sudo uhubctl -l {hub} -p {port or '?'} -a cycle -d 2"
""")
        print("  To see which USB ports can switch power (for power_cycle):  sudo uhubctl")
    if new_serial:
        port = sorted(new_serial)[0]
        print(f"\n➜ The fan shows up as a SERIAL PORT: {port}")
        print("  Driver: usb_serial. You still need the command bytes (README: capture the protocol).")
        print_udev(vendor, product, "serial")
        print("""
  config.yaml:
    - type: usb_serial
      options:
        port: /dev/holofex-serial
        baud: 115200                       # try 9600 / 57600 / 115200
        payload_hex_template: "REPLACE {slot_hex2} REPLACE"
""")
        print(f"  Watch what it says on its own:  python3 -m serial.tools.miniterm {port} 115200")
    if not new_disks and not new_serial:
        print("\n➜ Vendor-specific USB device (no drive, no serial port).")
        print("  Driver: usb_bulk. Needs the command bytes and the OUT endpoint shown above.")
        print_udev(vendor, product, "bulk")
        print(f"""
  config.yaml:
    - type: usb_bulk
      options:
        vendor_id: "0x{vendor}"
        product_id: "0x{product}"
        interface: 0
        endpoint_out: "0x01"              # an OUT endpoint from the list above (ep_01, ep_02…)
        payload_hex_template: "REPLACE {{slot_hex2}} REPLACE"
""")


def print_udev(vendor: str, product: str, mode: str) -> None:
    print(f"  Install the stable device name + permissions:  "
          f"sudo bash tools/setup_pi.sh --usb {vendor}:{product}")


# --------------------------------------------------------------------------
# Wi-Fi
# --------------------------------------------------------------------------
def default_gateway(interface: str) -> str | None:
    for line in run(["ip", "route", "show", "dev", interface]).splitlines():
        if line.startswith("default via"):
            return line.split()[2]
    # Fan networks often have no default route (never-default); use the subnet's .1
    for line in run(["ip", "-4", "addr", "show", interface]).splitlines():
        match = re.search(r"inet (\d+\.\d+\.\d+)\.\d+/", line)
        if match:
            return f"{match.group(1)}.1"
    return None


async def probe_port(host: str, port: int) -> tuple[int, str] | None:
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 1.5)
    except (OSError, asyncio.TimeoutError):
        return None
    banner = ""
    try:
        if port in (80, 81, 8000, 8001, 8008, 8080, 8081, 8088, 8800, 8888, 9000, 9090, 18080):
            writer.write(f"GET / HTTP/1.0\r\nHost: {host}\r\n\r\n".encode())
            await writer.drain()
        data = await asyncio.wait_for(reader.read(300), 1.5)
        banner = data.decode(errors="replace").replace("\r", "").split("\n\n")[0][:200]
    except (OSError, asyncio.TimeoutError):
        pass
    finally:
        writer.close()
    return port, banner


async def scan(host: str, full: bool) -> list[tuple[int, str]]:
    ports = range(1, 65536) if full else COMMON_PORTS
    semaphore = asyncio.Semaphore(200)

    async def limited(port):
        async with semaphore:
            return await probe_port(host, port)

    results = await asyncio.gather(*(limited(p) for p in ports))
    return [r for r in results if r]


def discover_wifi(host: str | None, interface: str, full: bool) -> None:
    networks = run(["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY,CHAN", "dev", "wifi", "list", "--rescan", "yes"])
    if networks:
        print("Nearby Wi-Fi networks (likely fan networks marked ➜):")
        for line in sorted(set(networks.splitlines())):
            ssid = line.split(":")[0]
            if ssid:
                print(f"  {'➜' if FAN_NAME_HINT.search(ssid) else ' '} {line}")
        print("Join the fan's network with:  bash tools/join_fan_wifi.sh \"<SSID>\" \"<password>\"\n")
    host = host or default_gateway(interface)
    if not host:
        print(f"{interface} has no address. Join the fan's network first, then re-run.")
        return
    print(f"Probing {host} ({'all 65535' if full else len(COMMON_PORTS)} TCP ports)…")
    open_ports = asyncio.run(scan(host, full))
    if not open_ports:
        print("No TCP ports answered. The app may use UDP, or only talk while the app is open.\n"
              "Capture the app's traffic (README) to see what it uses.")
        return
    for port, banner in open_ports:
        print(f"  open {port:>5}  {banner.splitlines()[0] if banner else ''}")
    first = open_ports[0][0]
    print(f"""
Next: capture the Holofex app selecting clips 1, 2, 3 (README "capture the protocol"),
then fill in one of these in config.yaml:

  - type: http
    options:
      url_template: "http://{host}:{first}/REPLACE?index={{slot}}"
  - type: tcp
    options: {{host: {host}, port: {first}, payload_hex_template: "REPLACE {{slot_hex2}} REPLACE"}}
  - type: udp
    options: {{host: {host}, port: REPLACE, payload_hex_template: "REPLACE {{slot_hex2}} REPLACE"}}
""")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("usb")
    wifi = sub.add_parser("wifi")
    wifi.add_argument("--host", help="fan IP (default: the gateway/.1 on --interface)")
    wifi.add_argument("--interface", default="wlan0")
    wifi.add_argument("--full", action="store_true", help="scan all 65535 TCP ports (~1 min)")
    args = parser.parse_args()
    if sys.platform != "linux":
        print("Run this on the Raspberry Pi.")
        return 1
    if args.mode == "usb":
        discover_usb()
    else:
        discover_wifi(args.host, args.interface, args.full)
    return 0


if __name__ == "__main__":
    sys.exit(main())
