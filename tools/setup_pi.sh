#!/usr/bin/env bash
# Raspberry Pi setup for Holo Initiative (Raspberry Pi OS Bookworm, desktop image).
#
#   bash tools/setup_pi.sh                     # base setup: app, service, HDMI kiosk, fan-driver support
#   bash tools/setup_pi.sh --usb 1a86:7523     # + udev rules for the fan's USB ID (from discover_fan.py usb)
#   bash tools/setup_pi.sh --no-kiosk          # skip the HDMI kiosk (fan driven only by USB/Wi-Fi)
#
# Base setup installs:
#   * ffmpeg, Python venv + packages (incl. pyserial / pyusb / httpx for the fan drivers)
#   * systemd service: the tracker starts at boot
#   * HDMI kiosk: the desktop opens http://localhost:8000/holo full-screen
#   * USB fan support: uhubctl, user added to dialout/plugdev, a root helper
#     /usr/local/bin/holofex-mount (mount / unmount / software-unplug the fan's drive)
#     and a sudoers rule allowing exactly that helper and uhubctl without a password
#
# Safe to re-run. Changes outside this folder: /etc/systemd/system/holo-initiative.service,
# /usr/local/bin/holofex-mount, /etc/sudoers.d/holo-initiative, /etc/udev/rules.d/99-holofex.rules
# (only with --usb), ~/.config autostart entries.
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
RUN_USER="$(whoami)"
USB_ID=""
KIOSK=1
while [[ $# -gt 0 ]]; do
  case "$1" in
    --usb) USB_ID="${2:?--usb needs VENDOR:PRODUCT, e.g. 1a86:7523}"; shift 2 ;;
    --no-kiosk) KIOSK=0; shift ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done

# ---------------------------------------------------------------------------
echo "==> Packages"
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv ffmpeg usbutils uhubctl libusb-1.0-0 network-manager curl >/dev/null

echo "==> Python environment"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
"$APP_DIR/.venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"

# ---------------------------------------------------------------------------
echo "==> systemd service"
sudo tee /etc/systemd/system/holo-initiative.service >/dev/null <<EOF
[Unit]
Description=Holo Initiative tracker
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/.venv/bin/python server.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable holo-initiative >/dev/null

# ---------------------------------------------------------------------------
echo "==> USB fan support"
sudo usermod -aG dialout,plugdev "$RUN_USER"

sudo tee /usr/local/bin/holofex-mount >/dev/null <<'HELPER'
#!/usr/bin/env bash
# Root helper for the usb_storage fan driver. Deliberately narrow: it only
# touches /dev/holofex-* or USB sd* devices, only mounts under /mnt/holofex,
# and only toggles the USB device whose VENDOR:PRODUCT it is given.
#   holofex-mount mount   <device> [mount_point]
#   holofex-mount umount  <device> [mount_point]
#   holofex-mount release <vendor:product>     software-unplug (fan regains its card)
#   holofex-mount attach  <vendor:product>     software-replug
set -euo pipefail
action="${1:-}"; target="${2:-}"; mnt="${3:-/mnt/holofex}"

check_device() {
  case "$1" in /dev/holofex-*|/dev/sd[a-z]|/dev/sd[a-z][0-9]) ;; *) echo "refusing device $1" >&2; exit 2 ;; esac
  local real disk
  real="$(readlink -f "$1")"
  disk="$(lsblk -no PKNAME "$real" 2>/dev/null | head -1 || true)"
  disk="${disk:-$(basename "$real")}"
  [[ "$(lsblk -dno TRAN "/dev/$disk" 2>/dev/null || true)" == usb ]] || { echo "refusing non-USB device $1" >&2; exit 2; }
}
check_mount_point() {
  case "$1" in /mnt/holofex|/mnt/holofex/*) ;; *) echo "refusing mount point $1" >&2; exit 2 ;; esac
}
usb_dir() {
  [[ "$1" =~ ^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$ ]] || { echo "bad USB id $1" >&2; exit 2; }
  local vendor="${1%%:*}" product="${1##*:}"
  for dir in /sys/bus/usb/devices/*; do
    [[ -f "$dir/idVendor" ]] || continue
    if [[ "$(cat "$dir/idVendor")" == "${vendor,,}" && "$(cat "$dir/idProduct")" == "${product,,}" ]]; then
      echo "$dir"; return 0
    fi
  done
  echo "USB device $1 not found" >&2; exit 3
}

case "$action" in
  mount)
    check_device "$target"; check_mount_point "$mnt"
    mkdir -p "$mnt"
    mountpoint -q "$mnt" && exit 0
    real="$(readlink -f "$target")"
    fs="$(blkid -o value -s TYPE "$real" || true)"
    opts="noatime"
    case "$fs" in vfat|exfat|ntfs|ntfs3) opts="$opts,uid=${SUDO_UID:-0},gid=${SUDO_GID:-0},umask=022" ;; esac
    mount -o "$opts" "$real" "$mnt" ;;
  umount)
    check_mount_point "$mnt"
    sync
    if mountpoint -q "$mnt"; then umount "$mnt"; fi ;;
  release|attach)
    dir="$(usb_dir "$target")"            # own line, so a lookup failure stops the script
    [[ "$action" == release ]] && value=0 || value=1
    echo "$value" > "$dir/authorized" ;;
  *)
    echo "usage: holofex-mount mount|umount <device> [mnt] | release|attach <vendor:product>" >&2; exit 2 ;;
esac
HELPER
sudo chmod 755 /usr/local/bin/holofex-mount
sudo chown root:root /usr/local/bin/holofex-mount

UHUBCTL="$(command -v uhubctl || echo /usr/sbin/uhubctl)"
echo "$RUN_USER ALL=(root) NOPASSWD: /usr/local/bin/holofex-mount, $UHUBCTL" | \
  sudo tee /etc/sudoers.d/holo-initiative >/dev/null
sudo chmod 440 /etc/sudoers.d/holo-initiative
sudo visudo -cf /etc/sudoers.d/holo-initiative >/dev/null

if [[ -n "$USB_ID" ]]; then
  [[ "$USB_ID" =~ ^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$ ]] || { echo "--usb expects VENDOR:PRODUCT like 1a86:7523" >&2; exit 2; }
  VID="${USB_ID%%:*}"; PID="${USB_ID##*:}"; VID="${VID,,}"; PID="${PID,,}"
  echo "==> udev rules for USB device $VID:$PID"
  sudo tee /etc/udev/rules.d/99-holofex.rules >/dev/null <<EOF
# Holofex fan ($VID:$PID) - stable names and permissions for the Holo Initiative drivers.
# Raw USB access (usb_bulk driver)
SUBSYSTEM=="usb", ATTR{idVendor}=="$VID", ATTR{idProduct}=="$PID", MODE="0660", GROUP="plugdev"
# Serial port (usb_serial driver) -> /dev/holofex-serial
SUBSYSTEM=="tty", ATTRS{idVendor}=="$VID", ATTRS{idProduct}=="$PID", SYMLINK+="holofex-serial", MODE="0660", GROUP="dialout"
# Its SD card as a drive (usb_storage driver) -> /dev/holofex-storage (first partition) and /dev/holofex-disk.
# UDISKS_IGNORE stops the desktop auto-mounting it and popping up a file window on every turn.
SUBSYSTEM=="block", ATTRS{idVendor}=="$VID", ATTRS{idProduct}=="$PID", ENV{DEVTYPE}=="partition", SYMLINK+="holofex-storage", ENV{UDISKS_IGNORE}="1"
SUBSYSTEM=="block", ATTRS{idVendor}=="$VID", ATTRS{idProduct}=="$PID", ENV{DEVTYPE}=="disk", SYMLINK+="holofex-disk", ENV{UDISKS_IGNORE}="1"
EOF
  sudo udevadm control --reload-rules
  sudo udevadm trigger
  echo "    Unplug and re-plug the fan, then check:  ls -l /dev/holofex-*"
fi

# ---------------------------------------------------------------------------
if [[ "$KIOSK" == 1 ]]; then
  echo "==> HDMI kiosk"
  BROWSER="$(command -v chromium-browser || command -v chromium || true)"
  if [[ -z "$BROWSER" ]]; then
    echo "Chromium not found. Use the Raspberry Pi OS desktop image (it includes Chromium)." >&2
    exit 1
  fi
  cat > "$APP_DIR/tools/kiosk.sh" <<EOF
#!/usr/bin/env bash
# Opens the hologram page full-screen on the HDMI output once the tracker is up.
until curl -sf http://localhost:8000/api/state >/dev/null; do sleep 1; done
# --password-store=basic: with desktop auto-login the keyring is never unlocked, and Chromium
# would otherwise stop on an "Unlock login keyring" prompt covering the hologram screen.
exec "$BROWSER" --kiosk --password-store=basic --noerrdialogs --disable-infobars --no-first-run \\
  --autoplay-policy=no-user-gesture-required --disable-session-crashed-bubble \\
  --check-for-update-interval=31536000 \\
  "http://localhost:8000/holo"
EOF
  chmod +x "$APP_DIR/tools/kiosk.sh"
  mkdir -p "$HOME/.config/labwc"
  grep -qs "holo-initiative" "$HOME/.config/labwc/autostart" || \
    echo "$APP_DIR/tools/kiosk.sh &  # holo-initiative" >> "$HOME/.config/labwc/autostart"
  if [[ -f "$HOME/.config/wayfire.ini" ]] && ! grep -qs "holo-initiative" "$HOME/.config/wayfire.ini"; then
    printf '\n[autostart]\nholo = %s  # holo-initiative\n' "$APP_DIR/tools/kiosk.sh" >> "$HOME/.config/wayfire.ini"
  fi
  mkdir -p "$HOME/.config/autostart"
  cat > "$HOME/.config/autostart/holo-initiative.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Holo Initiative kiosk
Exec=$APP_DIR/tools/kiosk.sh
EOF
fi

sudo systemctl restart holo-initiative

cat <<EOF

Done.
  * Tracker:  http://$(hostname).local:8000   (fan status light in the header)
  * raspi-config: turn on Desktop Autologin and turn Screen Blanking off
  * Log out and back in (or reboot) so the dialout/plugdev group change applies

Clips in Google Drive (or another cloud) instead of media/:
  bash tools/setup_cloud.sh

Connecting the fan another way (see README "Connecting the fan"):
  USB:    python3 tools/discover_fan.py usb      then  bash tools/setup_pi.sh --usb VENDOR:PRODUCT
  Wi-Fi:  bash tools/join_fan_wifi.sh "<SSID>" "<password>"   then  python3 tools/discover_fan.py wifi
  Then add the driver to config.yaml and:  sudo systemctl restart holo-initiative
  Test without starting a fight:
    curl -X POST localhost:8000/api/fan/test -H 'content-type: application/json' -d '{"slot": 1}'
EOF
