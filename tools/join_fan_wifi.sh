#!/usr/bin/env bash
# Join the Holofex's own Wi-Fi network on the Pi's built-in Wi-Fi (wlan0),
# without breaking the Pi's normal connection.
#
#   bash tools/join_fan_wifi.sh "<fan SSID>" "<fan password>" [interface]
#
# The Pi keeps reaching your home network (and your laptop reaches the
# tracker) over Ethernet or a second USB Wi-Fi adapter. The fan network is set
# to "never-default", so internet traffic never tries to go through the fan.
# Reconnects automatically at boot and whenever the fan is switched on.
#
# Find the SSID/password: the fan's manual, a sticker on the base, or your
# phone's Wi-Fi details while the Holofex app is connected.
set -euo pipefail
SSID="${1:?usage: join_fan_wifi.sh SSID PASSWORD [interface]}"
PASSWORD="${2:-}"
IFACE="${3:-wlan0}"
NAME="holofex"

if ! ip route | grep -q '^default' ; then
  echo "Note: this Pi has no other network right now. Plug in Ethernet (or a USB Wi-Fi"
  echo "adapter on your home network) so your laptop can still reach the tracker."
fi

sudo nmcli connection delete "$NAME" >/dev/null 2>&1 || true
if [[ -n "$PASSWORD" ]]; then
  sudo nmcli connection add type wifi ifname "$IFACE" con-name "$NAME" ssid "$SSID" \
    wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PASSWORD" >/dev/null
else
  sudo nmcli connection add type wifi ifname "$IFACE" con-name "$NAME" ssid "$SSID" >/dev/null
fi
sudo nmcli connection modify "$NAME" \
  ipv4.never-default yes ipv6.never-default yes ipv6.method ignore \
  connection.autoconnect yes connection.autoconnect-retries 0
sudo nmcli connection up "$NAME"

echo
ip -4 addr show "$IFACE" | grep inet || true
echo "Joined. Next:  python3 tools/discover_fan.py wifi --interface $IFACE"
echo
echo "If the fan uses true Wi-Fi Direct (P2P) and never appears as a normal network,"
echo "see README 'Wi-Fi Direct (P2P) fans' for the wpa_cli steps."
