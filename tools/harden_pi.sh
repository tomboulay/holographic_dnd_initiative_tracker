#!/usr/bin/env bash
# Harden the tracker Pi without touching the initiative tool.
#
#   sudo bash tools/harden_pi.sh            # do it
#   sudo bash tools/harden_pi.sh --check    # only show the current state
#
# 1. Turns off services nothing here uses:
#      rpcbind (NFS file sharing, port 111), nfs-blkmap, the NFS client target,
#      cups (printing) and bluetooth.
#    Left alone: ssh, avahi-daemon (<hostname>.local), NetworkManager, lightdm (the kiosk
#    desktop) and holo-initiative.
#    Undo one later with e.g.:  sudo systemctl unmask bluetooth && sudo systemctl enable --now bluetooth
# 2. Installs pending updates now, then turns on automatic *security* updates only
#    (Debian's trixie-security). Raspberry Pi packages (Chromium, the kernel) and ordinary
#    Debian updates are never installed automatically, so nothing big changes before game
#    night, and the Pi never reboots on its own.
#
# Safe to run more than once.

set -euo pipefail

SERVICES_OFF=(rpcbind.socket rpcbind.service nfs-blkmap.service nfs-client.target
              cups.socket cups.path cups.service cups-browsed.service bluetooth.service)
UU_CONF=/etc/apt/apt.conf.d/52holo-security-only
AUTO_CONF=/etc/apt/apt.conf.d/20auto-upgrades

show_state() {
  echo "Services (want: inactive / disabled or masked):"
  for unit in "${SERVICES_OFF[@]}"; do
    printf "  %-24s %-10s %s\n" "$unit" "$(systemctl is-active "$unit" 2>/dev/null || true)" \
      "$(systemctl is-enabled "$unit" 2>/dev/null || true)"
  done
  echo "Still needed (want: active):"
  for unit in ssh avahi-daemon holo-initiative; do
    printf "  %-24s %s\n" "$unit" "$(systemctl is-active "$unit" 2>/dev/null || true)"
  done
  echo "Listening ports:"
  ss -tulnH | awk '{print "  " $1, $5}' | sort -u
  echo "Automatic security updates:"
  if dpkg -s unattended-upgrades >/dev/null 2>&1; then
    echo "  unattended-upgrades installed; timer: $(systemctl is-enabled apt-daily-upgrade.timer 2>/dev/null || true)"
    [ -f "$UU_CONF" ] && echo "  security-only policy: $UU_CONF"
  else
    echo "  not installed"
  fi
  echo "Updates still pending: $(apt list --upgradable 2>/dev/null | grep -c upgradable || true)"
}

if [ "${1:-}" = "--check" ]; then
  show_state
  exit 0
fi
if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo:  sudo bash $0" >&2
  exit 1
fi

echo "== 1. Turning off unused services"
for unit in "${SERVICES_OFF[@]}"; do
  if systemctl list-unit-files --no-legend "$unit" | grep -q .; then
    systemctl disable --now "$unit" >/dev/null 2>&1 || true
    systemctl mask "$unit" >/dev/null 2>&1 || true      # nothing can start it again by accident
    echo "  off: $unit"
  fi
done

echo "== 2. Updates"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
# Keep existing config files if a package ships a new version of one.
apt-get -y -q -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold upgrade
apt-get -y -q install unattended-upgrades

cat > "$UU_CONF" <<'EOF'
// Holo Initiative: automatic updates are Debian security fixes only.
// Raspberry Pi packages (Chromium, kernel) and regular updates stay manual:
//   sudo apt update && sudo apt full-upgrade     (not on game day)
#clear Unattended-Upgrade::Origins-Pattern;
Unattended-Upgrade::Origins-Pattern {
        "origin=Debian,codename=${distro_codename}-security,label=Debian-Security";
};
Unattended-Upgrade::Automatic-Reboot "false";
Unattended-Upgrade::Remove-Unused-Dependencies "false";
EOF
cat > "$AUTO_CONF" <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
systemctl enable --now apt-daily.timer apt-daily-upgrade.timer >/dev/null

echo "== Dry run of the automatic updates (what they would install now):"
unattended-upgrade --dry-run 2>&1 | grep -E "Allowed origins|Packages that will be upgraded|No packages found" || true

echo
show_state
echo
echo "Done. The tracker, kiosk and fan were not touched."
if [ -f /var/run/reboot-required ]; then
  echo "An update asks for a reboot: run 'sudo reboot' when convenient (not mid-game)."
fi
