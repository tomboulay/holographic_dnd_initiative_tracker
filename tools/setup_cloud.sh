#!/usr/bin/env bash
# Connect the Pi to a clip library in Google Drive (or any rclone-supported cloud).
#
#   bash tools/setup_cloud.sh                                  # Google Drive, folder "DnD/Holograms"
#   bash tools/setup_cloud.sh --folder "Games/Holo Library"    # a different Drive folder
#   bash tools/setup_cloud.sh --remote dropbox --folder Holo   # an rclone remote you set up yourself
#
# Steps: installs rclone, signs in to Google Drive if needed (headless flow:
# you approve on your Mac), checks the folder layout, and prints the
# config.yaml block to paste in. Nothing is uploaded or deleted.
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
REMOTE="gdrive"
FOLDER="DnD/Holograms"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --remote) REMOTE="${2:?}"; shift 2 ;;
    --folder) FOLDER="${2:?}"; shift 2 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done

echo "==> rclone"
if ! command -v rclone >/dev/null; then
  sudo apt-get update -qq && sudo apt-get install -y -qq rclone >/dev/null
fi
rclone version | head -1

if ! rclone listremotes | grep -qx "${REMOTE}:"; then
  if [[ "$REMOTE" != "gdrive" ]]; then
    echo "No rclone remote named '$REMOTE'. Create it with:  rclone config" >&2
    exit 1
  fi
  cat <<'EOF'

==> Sign in to Google Drive
rclone's setup questions will appear next. Answer them like this:

  n) New remote                         ->  n
  name>                                 ->  gdrive
  Storage>                              ->  drive          (Google Drive)
  client_id> / client_secret>           ->  Enter, Enter   (or your own client ID; see README)
  scope>                                ->  1  drive            (needed for the tracker's Upload tab and
                                                                 build_thumbnails.py --upload)
                                            2  drive.readonly   (if you only ever publish from your Mac)
  service_account_file>                 ->  Enter
  Edit advanced config?                 ->  n
  Use web browser to automatically
  authenticate rclone with remote?      ->  n              (the Pi has no browser)

  rclone now prints a line like
        rclone authorize "drive" "eyJzY29wZSI6..."
  On your Mac:  brew install rclone   then paste that whole line into Terminal.
  A browser opens; sign in with the Google account that owns the clips and allow access.
  The Mac prints a token ({"access_token": ...}); paste it back here at  config_token>

  Configure this as a Shared Drive?     ->  n   (y only if the clips are in a Shared Drive)
  Keep this "gdrive" remote?            ->  y
  then                                  ->  q   to quit

EOF
  read -r -p "Press Enter to start rclone config… " _
  rclone config
fi

echo
echo "==> Checking ${REMOTE}:${FOLDER}"
if ! DIRS="$(rclone lsf --dirs-only "${REMOTE}:${FOLDER}" 2>&1)"; then
  echo "Can't read ${REMOTE}:${FOLDER}: $DIRS" >&2
  echo "Check the folder name (case matters). Top level of the remote:" >&2
  rclone lsf --dirs-only "${REMOTE}:" | head -20 >&2 || true
  echo "If the folder was shared with you rather than yours, add it to My Drive" >&2
  echo "(Drive: right-click > Organize > Add shortcut) or use extra_flags: [\"--drive-shared-with-me\"]." >&2
  exit 1
fi
for needed in characters/ monsters/; do
  if ! grep -qx "$needed" <<<"$DIRS"; then
    echo "  missing folder: ${FOLDER}/${needed%/}  (create it in Drive, then publish clips into it)"
  fi
done
MONSTERS="$(rclone lsf --files-only --include '*.{mp4,mov,m4v,webm}' "${REMOTE}:${FOLDER}/monsters" 2>/dev/null | wc -l)"
CHARACTERS="$(rclone lsf --files-only --include '*.{mp4,mov,m4v,webm}' "${REMOTE}:${FOLDER}/characters" 2>/dev/null | wc -l)"
echo "  found $MONSTERS monster clips and $CHARACTERS character clips"

FREE_GB="$(df -BG --output=avail "$APP_DIR" | tail -1 | tr -dc '0-9')"
SUGGEST=$(( FREE_GB > 40 ? 20 : (FREE_GB / 2 > 1 ? FREE_GB / 2 : 1) ))

cat <<EOF

==> Add this to $APP_DIR/config.yaml (replace any existing storage: block):

storage:
  backend: rclone
  remote: "${REMOTE}:${FOLDER}"
  cache_dir: ./cloud_cache        # downloaded clips live here
  cache_max_gb: ${SUGGEST}             # ${FREE_GB} GB free on this disk now
  rescan_minutes: 15              # how often to look for newly published clips
  # extra_flags: ["--drive-shared-with-me"]   # only for a folder shared with you
thumb_cache: ./cloud_cache/.thumbs

Then:  sudo systemctl restart holo-initiative
The header shows "☁ cloud · ready" once the library is listed.
Optional, once:  .venv/bin/python tools/build_thumbnails.py   (cards for clips published without thumbnails)
EOF
