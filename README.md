# Holo Initiative

![Holo Initiative's tracker page with twelve numbered features: search and drag, hologram or monitor, one-tap turns, live on the fan, initiative scores, marking combatants dead, characters by campaign, safe uploads, portrait screens, getting clips onto the fan before the session, DM only, and automatic clean-up and sleep](docs/features.png)

A drag-and-drop D&D initiative tracker running on a Raspberry Pi. Whoever's
turn it is appears on a [Holofex HoloXG2C 42 cm hologram fan](https://holofex.com/en-us/products/holoxg2c-42cm-cover)
("HD42" in this README and the code), or on a monitor plugged into the Pi's HDMI port. The
fan is driven over Wi-Fi by the `holoscope` driver (other **USB** / **Wi-Fi** drivers are
there too: see [Connecting the fan](#connecting-the-fan)). Each creature has one **square** clip (e.g. 1024×1024): the
fan converts it itself, and the monitor shows it as it is. The header's **Display** switch
picks where each turn plays, and **↻ Screen** turns the HDMI picture for a monitor in portrait.
Characters can be grouped into **campaigns** for different groups playing at the same table, and
**💀** marks a combatant dead: dead monsters lose their turns, dead characters keep theirs for
death saves. New clips can be added from the **Upload** tab, and the **Fan** tab shows which clips
the fan holds and sends more before the session, so nobody waits for them in the fight.
**🔓 DM only** hides the DM's preparations from players, and the fan and monitor go to sleep
when nobody has used the tracker for 4 hours. Clips can live
on the Pi or in **Google Drive** and other clouds (see [Clips in Google Drive](#clips-in-google-drive)).

**Hardware it was built for**
- **Fan:** [Holofex HoloXG2C, 42 cm](https://holofex.com/en-us/products/holoxg2c-42cm-cover), the model the `holoscope` driver and the
  protocol notes in [Connecting the fan](#connecting-the-fan) were worked out on. Other Holofex
  fans that use the Holoscope app may work the same way, but haven't been tested.
- **Raspberry Pi** 4 or 5 running Raspberry Pi OS (64-bit, with desktop), on the same Wi-Fi as the fan.
- **Optional:** a monitor or TV on the Pi's HDMI port, and a laptop, tablet or phone to run the fight.

```
 Any browser                                Raspberry Pi                   Outputs
┌────────────┬────────────┬──────────┐     ┌────────────────────────┐     ┌──────────────┐
│ Characters │ Initiative │ Monsters │     │ server.py (FastAPI)    │     │ HD42 fan     │
│            │            │          │Wi-Fi│   fight, search,       │Wi-Fi│ square clips │
│ search     │ Next       │ search   │<───>│   thumbnails, uploads  │  ┌─>│              │
│ drag ────> │ Prev       │ <── drag │     │ drivers.py: holoscope ─┼──┘  └──────────────┘
│            │ End Fight  │          │     │                        │HDMI ┌──────────────┐
└────────────┴────────────┴──────────┘     │ Chromium kiosk: /holo ─┼────>│ Monitor / TV │
                                           └────────────────────────┘     └──────────────┘
```

## Try it on a laptop

No Pi or fan needed to see it work (Python 3.11+ and ffmpeg):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python server.py            # then open http://localhost:8000 (and /holo for the display)
```

The repository ships no creature clips, only `media/static/magical_mote_1024.mp4`, the clip
that plays between fights. Add your own square MP4s to `media/monsters/` and
`media/characters/` (or use the **Upload** tab), then press ⟳. Without a fan, comment out the
`holoscope` driver in `config.yaml`; turns then play on the display page.

## Using it

**Adding combatants**
- **Search monsters**: press <kbd>/</kbd> from anywhere and type. Search ignores
  word order, case, accents and punctuation ("dragon red" finds Adult Red
  Dragon). Tags from sidecars are searchable too ("undead", "cr 5"). If nothing
  matches, it falls back to close spellings ("owlbr" → Owlbear).
- <kbd>Enter</kbd> adds the highlighted result, and the search box stays
  selected so you can type the next one straight away. <kbd>↑↓←→</kbd> move the
  highlight; <kbd>Esc</kbd> clears.
- **Quantities**: type `4 goblin` (or `4x goblin`) and press Enter to get
  Goblin 1–4 in one go (maximum 20).
- **Or drag** any card to an exact spot in the initiative list, or tap **+** on
  a card. Dragging also works from a roster popped out into its own window (⧉).
- An empty search shows **Recently used** first, then everything A–Z, 120 to a page: **Next page ›** and
  **‹ Back** under the list turn the pages, and it says which names the page covers. Cards
  show **×N** when that creature is already in the fight.

**Campaigns** (Characters panel)
- If several groups play at the same table over time, keep each group's characters in a
  **campaign**: the menu above the character search shows one campaign at a time, or
  **All campaigns**, grouped. Search and *Recently used* stay inside the chosen campaign.
  The choice is remembered per browser, and a popped-out Characters window follows it.
- **New campaign…** in that menu starts one. The 📁 button on a character card moves it to
  another campaign (or to *No campaign*), even mid-fight: it keeps its place in the order and
  the fan keeps its copy of the clip.
- A campaign is just a folder, `media/characters/<campaign>/`, so you can also organize them
  by hand and press ⟳. Two campaigns can each have their own "Thorin". Monsters are shared by
  every campaign. Moving with 📁 needs clips stored on the Pi; with Google Drive storage, move
  the files in the Drive folder instead.

**Getting the fan ready before the session** (Fan tab, with the HD42 fan)

![The Fan tab: on the left, the clips on the fan with their pictures and when each was last used; on the right, a search box to send more, and three clips on their way with a progress bar](docs/fan-tab.png)

- **On the fan** lists every clip the fan holds, which one is playing, and any that are out of date, duplicates or
  not from this tracker. **Remove** takes one off (between fights).
- **Get ready for the session** sends clips ahead of time, so nobody waits in the fight. Set up the initiative list and press
  **Send everyone in the list**, or search and press **Send** for creatures who may turn up later. On the Upload tab, tick
  **Also put them on the fan** to send new files straight on.
- Clips go one after another, about 30-60 seconds each. You can close the page. During a fight the queue waits, because the
  fan can't change turns while it receives a clip. Restarting the tracker empties the queue.

**Deleting a character**
- 📁 on the character's card, then **Delete…**, removes their MP4 (with its thumbnail and `.json`) from the
  library and from the fan. Take them out of the fight first.
- **Changed your mind?** The files wait 30 days on the Pi in `deleted/<date>/characters/…`. Move them back into
  `media/characters/` and press ⟳. Change the time with `keep_deleted_days` in `config.yaml` (`0` = delete for good
  straight away).
- It asks for the upload password if one is set, and only the DM can do it while [DM only](#dm-only) is on. With
  Google Drive storage, delete the file in the Drive folder instead.

**Running the fight**
- **Start fight**, then **Next ▶** (or <kbd>Space</kbd>/<kbd>→</kbd>). **◀ Prev**
  (<kbd>←</kbd>) undoes a turn. The round counter advances at the top of the order.
- Type initiative rolls into the rows. **Start fight** puts the order highest first (ties keep
  their current order, rows without a score go to the bottom). Mid-fight, **Sort** re-sorts after
  changing a score, or just drag rows into order.
- **💀 on a row marks that creature dead** (click again to bring it back). A dead **monster** is
  greyed out and **Next / Prev skip it**, also in the monitor's "Next:" line. A dead **character**
  is struck through but **keeps its turn** for death saves. It's per combatant: Goblin 2 can die
  while Goblin 1 fights on. A monster killed on its own turn keeps the turn until you press Next.
- **Double-click a row, or a card in either roster, to see its clip** in a pop-up. Only your browser shows it: the
  fan and monitor carry on. For a row, **Jump to this turn** in the pop-up makes it that combatant's turn. Close it
  with <kbd>Esc</kbd> or a click outside; <kbd>Space</kbd> doesn't change turns while it's open.
- Drag a row back to a roster, or click ×, to remove it. If the active creature is removed, the turn passes on.
- **End Fight** (called **Clear** before the fight starts; click twice) ends the fight and
  empties the list. The monitor plays the between-fights clip if you
  have one, otherwise it goes black. The fan can play it too (see `idle: clip` in
  [Connecting the fan](#connecting-the-fan)).
- Every open browser stays in sync, and the fight survives a Pi reboot.
- Several people can have it open at once: see [Several people at once](#several-people-at-once).

**Display: Hologram or Monitor** (header switch)
- **▭ Monitor** plays each turn on the HDMI monitor: the square clip, letterboxed, with the
  creature's name underneath. The fan is paused.
- **◎ Hologram** plays each turn on the fan, using the same square clip. The monitor goes
  black, or follows `hdmi_in_hologram` in `config.yaml` (`static` = the between-fights clip,
  `mirror` = the clip too).
- The switch is remembered across reboots. It only appears when a fan driver is configured;
  without one, turns always play on the monitor.
- **↻ Screen** (header) turns the HDMI picture 90° clockwise per click: 0° → 90° (a monitor
  mounted in portrait) → 180° → 270° → 0°. The kiosk follows at once, and it's remembered across
  reboots. The page is rotated in the browser, so the Pi's display settings stay untouched.
  `/holo?rotate=90` overrides it for one browser.

**Sleep**
- When nobody has used the tracker for 4 hours, the fan goes to standby (motor and LEDs off) and the
  monitor goes black, even if the page is still open or a fight is running. Change the time with
  `sleep_after_hours` in `config.yaml` (`0` = never).
- Clicking, typing, scrolling or opening the page in any browser counts as use. A page that's just left
  open doesn't.
- Open pages show **Asleep**. Click or press any key and the fan and monitor pick up where they left
  off; that first click or key only wakes them. The fight, turn and settings don't change.
- The monitor shows a black picture; it isn't switched off, so its backlight may stay on.
- Fans other than the HD42 do whatever they do when Display is on Monitor, which may not stop them.

### Several people at once

Any number of laptops, tablets and phones can open `http://<pi>:8000` at the same time. There
are no accounts and nothing to log in to: everyone sees and controls the **same fight**, unless
the DM turns on [DM only](#dm-only).

- **Changes appear everywhere at once**: adding, moving or removing combatants, scores, turns and
  💀 show up in every browser, on the monitor and on the fan. A browser that loses its connection
  reconnects by itself and catches up.
- **Two people pressing Next (or Prev) for the same turn move it once.** For a second after
  someone changes the turn, presses from other browsers are ignored, with the message "Someone
  else just changed the turn". Quick repeat presses in one browser all count.
- **A score you're typing stays put** while others change the fight. If two people edit the same
  score, the last one saved wins.
- **Shared by everyone:** the fight, the Display switch and ↻ Screen. **Separate for each
  browser:** the campaign shown in the Characters panel, and searches.
- **Everyone has full control by default**, and there's no undo: anyone can remove a combatant
  or end the fight, and players who open the page can see the monsters waiting in the list. For a
  surprise, turn on [DM only](#dm-only).
- The Upload tab can ask for a password (`upload_password` in `config.yaml`). See
  [Security](#security).

### DM only

**🔓 DM only** in the header hides the DM's changes from players. The first time, you choose a DM
passcode; after that, the browser you used stays the DM's until you press **DM sign out**. Enter
the passcode on any other device to make it a DM's too.

While it's on:
- **Players see the fight as it was when you turned it on.** Whatever you add, remove, reorder, score
  or mark dead stays hidden, and the turn on their page doesn't move.
- **Players can still add characters and enter characters' scores.** These reach your list straight
  away (new characters go at the end). Everything else is for the DM only: monsters, order, turns,
  💀, End Fight, the Display switch, ↻ Screen, uploading monster clips and deleting characters.
- **You see the real fight.** Combatants players can't see are tagged **HIDDEN**, and ones that look
  different to them **CHANGED** (hover to see what they see).
- **The monitor and the fan show each turn as usual**, so a hidden monster is revealed on its turn. The
  monitor's "Next: …" line is left out, so it can't give one away early.

Turn it off and everyone sees the whole fight again. It survives a reboot. Forgot the passcode? Delete
`dm.json` on the Pi and restart the tracker, or set `dm_password` in `config.yaml`. If it was on, it stays on until you
sign in with the new passcode and turn it off.

### Uploading clips

**Upload tab**
- Drop MP4 files (or click to choose), pick **Monsters** or **Player characters**, check
  the names, and press **Upload**. Each file shows what will happen: *new monster* or
  *replaces Goblin's clip*.
- Player characters can go into a **campaign**: pick one or type a new name (it starts as the
  campaign chosen in the Characters panel). They're saved in `media/characters/<campaign>/`.
- Clips are **square** (e.g. 1024×1024). Old polar strips (1600×384, or a `_polar` name)
  are refused: upload the square render instead.
- Names drop Blender's frame numbers and a `_square` / `_flat` marker:
  `Mind Flayer0001-0240_square.mp4` → **Mind Flayer**. Optional search tags are saved with the clip.
- **Only MP4s are accepted, and each one waits in quarantine until checked** (`quarantine.py`).
  The upload goes into a private `quarantine/` folder outside `media/`, and must pass:
  a well-formed MP4 from the first byte to the last (nothing hidden before, between or after
  its blocks, no QuickTime .mov, no other file type renamed .mp4), exactly one video track
  (H.264/HEVC/AV1/VP9, audio optional, no subtitles, data or attachments) of a sane size and
  length, every frame decoding without errors, and a ClamAV virus scan if ClamAV is installed.
  ffmpeg/ffprobe read the file in a no-network bubblewrap sandbox that sees only that upload,
  with CPU, memory and time limits. Polar strips are refused.
- Only a **rebuilt** copy (the video track copied into a new file, metadata, audio and any other
  data left behind, index at the front so it starts playing faster) joins the library, with a
  card thumbnail. A file that fails is deleted and the reason is shown on the Upload tab and in
  the log. It then appears in every open tracker. With cloud storage it's uploaded to the cloud
  and also kept on the Pi. Clips copied straight into `media/` or published with
  `publish_clips.py` don't go through quarantine.
- The **Library** panel counts the characters and monsters.
- Anyone on your home network can open the tracker. Set `upload_password` in
  `config.yaml` if you'd like the Upload tab to ask for one.

## Your clips

```
media/
  static/Tavern.mp4                     optional: plays on repeat between fights (any file name;
                                        the first by name if there are several; wins over idle.mp4)
  idle.mp4                              older alternative to static/
  characters/Lyra Moonwhisper.mp4       square clip
  characters/Curse of Strahd/Ireena.mp4 a character in the "Curse of Strahd" campaign
  monsters/Adult Red Dragon.mp4         file name = monster name, exactly as you want it shown
  monsters/Mind Flayer (Arcanist).mp4
  monsters/goblin_boss.mp4              all-lowercase snake_case is tidied to "Goblin Boss"
```

One square clip per creature. A `_square`, `_flat` or `_monitor` marker after the name is
dropped, so renders can be dropped in as they come out of Blender (`Goblin_square.mp4` is
the Goblin). **Polar strips are ignored**: anything inside a `polar/` folder, and videos named
`Goblin_polar.mp4`, `Goblin - Polar.mp4` or `Goblin (polar).mp4`. ("Polar Bear.mp4" stays a
polar bear: the marker has to come after the name.) The Upload tab and `publish_clips.py`
always file clips the canonical way.

Optional files next to a clip:
- `Adult Red Dragon.png` (or .jpg/.webp): your own card thumbnail. Otherwise
  one is made from the clip by ffmpeg the first time it's shown, and cached.
- `Adult Red Dragon.json`: `{"tags": ["dragon", "CR 17"], "notes": "AC 19 · HP 256"}`.
  Tags make it searchable; notes show on hover. `"name"` overrides the file name.

**Folders inside `characters/` and `monsters/` are fine**, at any depth. The first folder
inside `characters/` is the character's **campaign** (see *Using it*). A monster library can be
organized by book:

```
media/monsters/Monster_Manual_2025/Erinyes/Erinyes.mp4
media/monsters/Monster_Manual_2014/D/Devils/Erinyes/Erinyes Old/Erinyes.mp4
media/monsters/thumbnails/Monster_Manual_2025/Erinyes/Erinyes.png   optional thumbnail tree
```

The file name is still the creature's name. The folders show in small print under it
(`2014 · Devils · Old`: a book folder becomes its year, A–Z index folders and the
creature's own folder are left out) and are searchable, so "erinyes 2014" or
"bat giant" finds the right one among same-named clips.
Thumbnails go beside the clip or in a `thumbnails/` tree with the same folders.
In `slots.json` a creature's key is its full path (`"monster/Monster_Manual_2025/Erinyes/Erinyes"`),
or just its name (`"Erinyes": 2`) to give every clip of that name the same fan clip.

After adding clips, press ⟳ in the header (or restart the service). There is
no database: the folder is the library.

**Rendering:** use a pure black background (black is invisible on a hologram fan),
H.264 MP4, and a seamless 8–15 s loop, square: 1024×1024 or smaller keeps playback smooth on
a Pi. The fan converts the square clip itself. On the monitor the page adds the name in teal
(characters) or red (monsters). Open `/holo?debug=1` to see the screen's real pixel size next
to the clip's.

## Clips in Google Drive

Keep the whole library (1000+ renders) in Google Drive. Your laptop publishes into
it, and the Pi lists it, downloads clips as they're needed, and keeps a local
cache. Any cloud rclone supports works the same way (Dropbox, OneDrive, Box,
S3/B2, a NAS over SFTP…). Only the remote name changes.

```
Laptop: Blender renders ── tools/publish_clips.py ──> Google Drive: DnD/Holograms/
                                                     ├─ characters/  Lyra Moonwhisper.mp4 + .jpg
                                                     ├─ monsters/    Adult Red Dragon.mp4 + .jpg (+ .json)
                                                     └─ idle.mp4

Pi:  rclone lists the folder every 15 min
     a clip joins a fight ──> download to cloud_cache/ ──> fan
```

**How it behaves at the table**
- Search covers the whole cloud library. Listing only reads names, so 1,000+
  clips list in seconds. Thumbnails and `.json` sidecars are mirrored to the Pi.
- Adding a creature to initiative starts its download straight away. The row shows
  **⬇ downloading** until it's on the Pi, and the header chip shows how many fight clips
  are still on their way. Downloads finish while you set up the encounter, so turn changes
  stay instant. If a turn does come up first, the monitor page waits for that clip.
- A clip re-rendered in the cloud is noticed on the next rescan and fetched again.
- The cache keeps the most recently used clips up to `cache_max_gb`. It never
  evicts anything in the current fight.
- **Offline**: the Pi keeps a saved copy of the list. Everything already downloaded
  still plays, the chip turns amber (**☁ offline**), and a clip never downloaded shows
  an error toast. Tip: build tonight's encounters while online. Their clips stay cached.

**1. Publish from your laptop** (needs ffmpeg and rclone; with Homebrew: `brew install ffmpeg rclone`)
```bash
python3 tools/publish_clips.py --kind monster ~/Renders/monsters --to "gdrive:DnD/Holograms"
python3 tools/publish_clips.py --kind character ~/Renders/party  --to "gdrive:DnD/Holograms"
```
- Names come from the file name, with Blender's frame-range suffix removed
  (`Adult Red Dragon0001-0240.mp4` → *Adult Red Dragon*). `--name` overrides it for a single clip.
- Each clip is remuxed losslessly so its MP4 index is at the front, and gets a `.jpg` card
  thumbnail. Unchanged clips are skipped next time, so you can re-run it after every render batch.
- With **Google Drive for desktop**, you can publish into the synced folder instead of using rclone:
  `--to "~/Library/CloudStorage/GoogleDrive-you@gmail.com/My Drive/DnD/Holograms"`.
- Already uploaded clips straight from Blender? They work as they are. Run
  `tools/build_thumbnails.py --download --upload` on the Pi once to give them thumbnails.
  For that, the Pi's remote needs full `drive` scope, not read-only.
- For the laptop's own rclone remote, run `rclone config` once and create a `gdrive`
  remote with scope `1` (drive), letting it open the browser.
- Polar strips (a `_polar` name or a 1600×384-style frame) are skipped with a note, the same
  as on the Upload tab.

**2. Connect the Pi**
```bash
bash tools/setup_cloud.sh                       # or --folder "Your/Drive Folder"
```
It installs rclone and walks you through Google sign-in. The Pi has no browser, so you
approve on your laptop with one pasted command. It then checks the folder and prints the
`storage:` block for `config.yaml`. Choose full `drive` access if you'll use the
tracker's **Upload** tab with cloud storage. Read-only is enough if you only publish
from your laptop. Then `sudo systemctl restart holo-initiative`.

Notes:
- **Your own Google client ID** (optional, recommended for 1000+ files): rclone's shared
  ID is rate-limited across all its users. The rclone Google Drive docs ("Making your own
  client_id") take about 5 minutes; paste the ID/secret during setup.
- **Shared folders**: if the library is shared with you, add a shortcut to it in My Drive, or
  set `extra_flags: ["--drive-shared-with-me"]`. For a Shared Drive, answer *y* to
  the Shared Drive question during setup.
- **Space**: clips are typically 5–30 MB, so a 20 GB cache holds several hundred.
  The SD card's free space is checked when you run `setup_cloud.sh`.
- **Only the clips in use are downloaded**: the square clips of the creatures in the fight.
- **Fan drivers** get the same square clip. `usb_storage` and `shell` (with `{path}`) get the
  downloaded file, and `prepare_fan_storage.py` downloads a session's clips before copying
  them to the fan.

## Raspberry Pi setup (one time)

1. Flash **Raspberry Pi OS (64-bit, with desktop)**. Optionally connect a monitor or TV to
   the Pi's HDMI port (on a Pi 4/5 use **HDMI 0**, the port nearest the power socket).
2. Copy this folder to the Pi, e.g. `~/holo-initiative`, then run:
   ```bash
   cd ~/holo-initiative && bash tools/setup_pi.sh
   ```
   This installs ffmpeg and the Python packages, starts the tracker at boot
   (systemd), and makes the desktop open the display page full-screen with
   autoplay allowed.
3. In `sudo raspi-config`: turn on **Desktop Autologin** and turn **Screen
   Blanking off**.
4. Copy your clips into `media/` and, optionally, pre-build the thumbnails so the
   first search on game night is instant:
   ```bash
   .venv/bin/python tools/build_thumbnails.py      # ~2–4 min for 1000 clips on a Pi
   ```
5. Reboot. The monitor shows the display page, and you run the game from
   **http://&lt;pi-hostname&gt;.local:8000** on your laptop or iPad.

`setup_pi.sh` also installs everything the USB and Wi-Fi drivers need. That
covers pyserial, pyusb, httpx, uhubctl and the `dialout`/`plugdev` groups. It also
adds a small root helper `/usr/local/bin/holofex-mount` and a sudo rule allowing only
that helper and `uhubctl`, so nothing extra is needed until you pick a driver.
Use `--no-kiosk` if there's no monitor on the HDMI port.

Display tips:
- `?label=0` hides the name caption; `?mask=1` crops the clip to a circle.
- A Pi 5 has no hardware H.264 decoder, but its CPU plays one 1024×1024 loop
  fine. Avoid 4K clips.

## Connecting the fan

| Link | Driver | Turn switch | Needs the fan's protocol? | Session prep |
|---|---|---|---|---|
| HDMI monitor (not the fan) | `hdmi` (default) | instant | no | none |
| USB, fan's card shows up as a drive | `usb_storage` | ~2–6 s (copies the clip) | **no** | none |
| USB, fan shows up as a serial port | `usb_serial` | instant | yes, captured bytes | `prepare_fan_storage.py` |
| USB, vendor-specific device | `usb_bulk` | instant | yes, captured bytes | `prepare_fan_storage.py` |
| Wi-Fi (fan's own network) | `http` / `tcp` / `udp` | instant | yes, captured request | `prepare_fan_storage.py` |
| Remote / button with Next/Prev only | `step` | ~0.3 s per press | no | `prepare_fan_storage.py` |

**What's known vs. what you'll find out.** Holofex publishes no control protocol for
the HoloXG2C. Officially it's loaded over Wi-Fi Direct from the Holofex app or from its SD card.
Every driver here is built and tested against stand-ins (HTTP/TCP/UDP servers,
a virtual serial port, a folder as the fan's drive). What *your* unit accepts is
found with the steps below. The fan's USB port might also be power-only, in which case
USB control isn't possible and Wi-Fi is the route.

Slot-based drivers (serial, bulk, Wi-Fi, step) pick clips by playlist number.
Before a session, load that night's clips onto the fan's card in a fixed order,
and the tracker learns the slots:
```bash
.venv/bin/python tools/prepare_fan_storage.py --roster sessions/tonight.txt --dest <fan card> --clean
```
Cards whose clip isn't on the fan show **no slot**. If one comes up anyway,
the header's **Fan** light turns red and says why.

Test any driver without starting a fight, then watch the Fan light or the log:
```bash
curl -X POST localhost:8000/api/fan/test -H 'content-type: application/json' -d '{"slot": 1}'
curl -X POST localhost:8000/api/fan/test -H 'content-type: application/json' -d '{"slug": "monster/Goblin"}'
journalctl -u holo-initiative -f
```

### Holofex HoloXG2C (HD42) / Holoscope app (decoded)

The [HoloXG2C](https://holofex.com/en-us/products/holoxg2c-42cm-cover) fan's protocol has been worked out from captures of the Holoscope app, and the
`holoscope` driver speaks it:
- The fan never accepts connections. **The controller is the server**: the app (or the Pi)
  broadcasts `"<its IP>HS"` on UDP 8988, and the fan connects back on TCP 6666.
- Play clip N = `5A 87 NN NN F5` (N counts from 1), pause = `5A 03 03 F5`, resume =
  `5A 04 04 F5`, cycle all clips = `5A 05 05 F5`, repeat one clip = `5A 06 06 F5`,
  heartbeat = `5A 0D 0D F5` every 2.5 s. The fan reports its file list and, twice a second,
  which clip is playing (status flags: `0x08` playing, `0x04` cycling).

Setup:
1. In the Holoscope app: **Settings → Router**, then join your home Wi-Fi (2.4 GHz). Reserve
   its address in the router.
2. Load clips onto the fan with the Holoscope app. The order you upload them is the
   fan's clip order.
3. Enable the driver in `config.yaml` (`- type: holoscope`), **close the Holoscope app**, and
   `sudo systemctl restart holo-initiative`.
4. `curl localhost:8000/api/fan/device` should show `"connected": true` and the fan's clip list.
5. Map creatures to clips in `slots.json`, counting from 0 in that list:
   `{"slots": {"monster/Goblin": 0, "monster/Lich": 1}}`. Then press ⟳ in the tracker.
6. Test without a fight: `curl -X POST localhost:8000/api/fan/test -H 'content-type: application/json' -d '{"slot": 1}'`

**Which clips you need:** the square renders. The fan's clips are square MP4s converted on
the way (by the Holoscope app, or by the tracker itself, below); polar strips aren't used.
The Pi's HDMI port drives a normal monitor, which shows the same square clip.
The Display switch picks where each turn plays: **▭ Monitor** (the default) = the HDMI
monitor, fan paused; **◎ Hologram** = the fan, monitor black (`hdmi_in_hologram: off`; or
`static` for the between-fights clip, `mirror` for both). Between fights the monitor plays
`media/static/` in either mode, and so does the fan in Hologram mode with `idle: clip` (below).

**Clips go onto the fan by themselves.** Pressing Start fight uploads every creature in the
fight that isn't on the fan yet (also one added to a running fight), converted the way the
Holoscope app converts them (`holoscope_format.py`: 384×480 polar JPEG frames). Expect about
30 s per 10-second clip over Wi-Fi. If a creature's turn comes before its upload finishes,
the Fan light says "not on the fan yet" and the creature appears on the fan as soon as its
upload is done. `fan_clips.json` remembers which fan file is which creature, so the next
fight uploads nothing; a newer render of the same file replaces the old clip on the fan.
`POST /api/fan/sync` uploads the current fight now; `POST /api/fan/delete {"file": "19215625"}`
removes a clip (names from `GET /api/fan/device`). Clips loaded with the app still work through
`slots.json`.

**Keeping the fan from filling up.** The fan can play 255 clips. Between fights, while it's running, the tracker
deletes from it:
- duplicates, and clips of creatures no longer in the library;
- monsters it hasn't shown for `monster_days` (30);
- above `max_clips` (200), the least recently shown monsters.

Characters, the between-fights clip and anyone in the list stay. Only the fan's copy goes, so a monster is uploaded
again the next time a fight needs it. The **Fan** tab shows how full the fan is, and **Clean up now** there also removes every
monster that isn't in the list. Clips put there with the Holoscope app are only removed if you press their own button.
`clean_up: false` turns the automatic part off, and it's always off if you use `slots.json`, which counts positions on
the fan. The fan deletes by position, so the tracker checks its list after each one and stops if anything is unexpected.

**Between fights** (option `idle` of the `holoscope` driver in `config.yaml`; restart the service
after changing it):

| `idle:` | With Display on Hologram and no fight running, the fan… |
|---|---|
| `clip` | loops the clip in `media/static/`, then goes to standby after `idle_minutes` |
| `standby` | powers down straight away (motor and LEDs off, still on Wi-Fi) |
| `pause` | freezes on the last picture |
| `idle_slot` | plays a clip loaded with the Holoscope app (`idle_slot` in `slots.json`) |
| `nothing` | is left alone |

With `idle: clip`:
- The tracker uploads the clip to the fan by itself, once, and again only if you replace the file
  (press ⟳ afterwards). Until it's uploaded the fan stays in standby.
- It starts when the fight ends, when Display is switched to Hologram, and when the fan connects
  after the Pi starts.
- `idle_minutes: 10` stops the fan spinning in an empty room: after 10 minutes it goes to
  standby, and the next fight powers it up again. Adding combatants before the fight doesn't
  restart the 10 minutes. `0` = never stop. The monitor keeps playing the clip.
- Without a clip in `media/static/` (or `idle.mp4`) it works like `standby`.

With `clip` or `standby`, the fan is also in standby while Display is on Monitor.

During a fight the driver keeps the fan on the active creature. It switches the fan to
"repeat one clip" (option `loop: single`), and as a safety net switches it back if it ever
moves on anyway.

**Using the Holoscope app again** (e.g. to upload clips): `curl -X POST localhost:8000/api/fan/release`,
use the app, close it, then `curl -X POST localhost:8000/api/fan/claim`.

**Taking it to another location:** nothing on the Pi needs changing. Neither the Pi's nor the
fan's address is stored anywhere. Until the fan connects, the Pi announces itself every 1.5 s
on every network it's on, with each network's real broadcast address (home /24 or a larger
venue network alike), and re-checks its networks every 10 s, so a Wi-Fi that comes up late or
a new DHCP address is picked up. The Fan light shows "looking for the fan from <address>".
The one thing the Pi can't do is put the **fan** on the new Wi-Fi: either set the new network
in the Holoscope app (Settings → Router, 2.4 GHz), or bring a travel router (or phone hotspot)
with the same name and password as home, so both the fan and the Pi join it on their own.

`tools/fan_relay.py` is the tool these commands were captured with. Run it in relay mode if you want
to capture more of the app's commands (single-clip loop, brightness …).

### USB

1. **Identify it.** Leave the fan powered, then run:
   ```bash
   python3 tools/discover_fan.py usb      # it asks you to unplug, then plug in the fan's USB
   ```
   It reports whether the fan appeared as a **drive**, a **serial port** or a
   **vendor-specific device**, and prints its `VENDOR:PRODUCT` ID and a ready-made
   `config.yaml` block. If nothing appears, the port is power-only (or needs a
   "PC/USB mode" switched on in the fan's menu or app).
2. **Give it a stable name and permissions:**
   ```bash
   bash tools/setup_pi.sh --usb 1a86:7523   # your ID; re-plug the fan; check: ls -l /dev/holofex-*
   ```
   This creates `/dev/holofex-storage` / `/dev/holofex-serial` and stops the desktop
   from auto-mounting the fan's card.
3. **Drive mode (`usb_storage`).** Paste the printed block into `config.yaml` and
   restart. No protocol needed. On each turn the Pi reconnects the drive in software,
   swaps in `holo_current.mp4`, unmounts, and software-unplugs again so the fan reads its card
   and plays the new clip. The fan's own clips are left alone unless `remove_other_clips: true`.
   If the fan doesn't pick up the change, try `handback: power_cycle` with the `uhubctl`
   command `discover_fan.py` printed (`sudo uhubctl` lists which ports can switch power;
   that only helps if the fan is powered from the Pi's USB). Try it with
   `/api/fan/test` before game night: you'll see how long a switch takes on your unit.
4. **Serial or vendor-specific (`usb_serial` / `usb_bulk`).** You need the bytes
   that mean "play clip N":
   - Serial: first just listen with `python3 -m serial.tools.miniterm /dev/holofex-serial 115200`
     (try 9600/57600 too). Some controllers print a menu or accept text commands like
     `help` or `?`.
   - If Holofex software talks to the fan over USB from a computer, capture it:
     Linux `sudo modprobe usbmon` + Wireshark on `usbmon<bus>`; Windows USBPcap + Wireshark.
     Select clip 1, 2, 3 and look for the bytes that change 00 → 01 → 02. Put them in
     `payload_hex_template` with `{slot_hex2}` where the number goes.

### Wi-Fi

The Pi's built-in Wi-Fi joins the fan's network. The Pi stays on your home network
over **Ethernet** or a **USB Wi-Fi adapter**, so your laptop can still reach the tracker.

1. **Join the fan's network** (SSID/password from the manual, a sticker, or your
   phone's Wi-Fi settings while the Holofex app is connected):
   ```bash
   bash tools/join_fan_wifi.sh "HoloFan-XXXX" "password"
   ```
   It's set to reconnect automatically and never to carry internet traffic.
2. **Find the fan and its open ports:**
   ```bash
   python3 tools/discover_fan.py wifi          # add --full to scan all 65535 ports
   ```
3. **Capture what the Holofex app sends** (about 15 minutes):
   - Android: install **PCAPdroid**, capture only the Holofex app, join the fan's
     network, and in the app select clip 1, then 2, then 3. Export the `.pcap` and open it in
     Wireshark. iPhone: on a Mac, `rvictl -s <UDID>` then Wireshark on `rvi0`.
   - Find the request whose number changes as you pick clips 1, 2, 3. If the first
     clip is numbered 1 rather than 0, run `prepare_fan_storage.py` with `--slot-base 1`.
     An HTTP request goes in the `http` driver's `url_template` as `{slot}`.
     Raw bytes go in `tcp`/`udp` `payload_hex_template` as `{slot_hex2}`.
   - If the app *uploads* a clip and then plays it rather than selecting one, use
     the `shell` driver to run a small script that repeats that upload + play
     with `{path}` (the clip on the Pi).
4. Add the driver to `config.yaml`, `sudo systemctl restart holo-initiative`,
   load the session with `prepare_fan_storage.py`, and test with `/api/fan/test`.

**Wi-Fi Direct (P2P) fans.** If the fan never shows up as an ordinary network, it may
use true Wi-Fi Direct. Connect with `wpa_cli`:
```bash
sudo wpa_cli -i wlan0 p2p_find; sleep 10; sudo wpa_cli -i wlan0 p2p_peers
sudo wpa_cli -i wlan0 p2p_connect <fan MAC> pbc        # creates an interface like p2p-wlan0-0
python3 tools/discover_fan.py wifi --interface p2p-wlan0-0
```
NetworkManager can interfere with this. If it does, set
`nmcli device set wlan0 managed no` first.

## Files

| File | Purpose |
|---|---|
| `server.py` | FastAPI app: library scan, on-demand thumbnails, encounter state, REST + WebSocket |
| `static/index.html` | Tracker: three panes, search, drag-and-drop, keyboard shortcuts |
| `static/holo.html` | Monitor output (kiosk on HDMI): crossfades on each turn, preloads the next clip |
| `dm.py` | "DM only" switch: passcode and the DM's cookie |
| `uploads.py` | Upload tab: names, tags, thumbnail, saves the checked clip to the library |
| `quarantine.py` | Upload checks: MP4 structure, tracks, full decode, virus scan, sandbox, rebuild |
| `storage.py` | Clip library: local folder, or cloud via rclone (listing, on-demand downloads, cache) |
| `drivers.py` | Fan drivers: `hdmi`, `usb_storage`, `usb_serial`, `usb_bulk`, `http`, `tcp`, `udp`, `step`, `shell` |
| `tools/setup_pi.sh` | Pi setup: packages, service, HDMI kiosk, USB helper + sudo rule; `--usb ID` adds udev rules |
| `tools/fan_relay.py` | HD42 fan: let the Pi act as the controller (listen) or sit between the fan and the app and log (relay) |
| `tools/discover_fan.py` | Finds what the fan offers over USB or Wi-Fi and prints matching config |
| `tools/join_fan_wifi.sh` | Joins the fan's Wi-Fi on wlan0 without taking over the Pi's internet route |
| `tools/prepare_fan_storage.py` | Loads a session's clips onto the fan's card in order and writes `slots.json` |
| `tools/publish_clips.py` | Laptop: name, remux and thumbnail square renders, upload to Drive (or a synced folder) |
| `tools/setup_cloud.sh` | Pi: install rclone, Google sign-in, check the folder, print the config |
| `tools/build_thumbnails.py` | Thumbnail pre-build; `--download --upload` backfills cloud thumbnails |
| `tools/harden_pi.sh` | Pi: turn off unused services, security-only automatic updates (`--check` to just look) |
| `config.yaml` | Paths, port, clip storage, and which fan drivers are active (examples inside) |

## API (for a foot pedal, Stream Deck, or scripts)

The main use is other ways to advance through the initiative order without touching the tracker page: a foot
pedal, a Stream Deck button or a script that sends `POST /api/next` (or `/api/prev` to go back):

```bash
curl -X POST http://<pi>:8000/api/next
```

A pedal or button that acts as a keyboard needs no API: set it to press <kbd>Space</kbd> with the tracker's
**Initiative** tab open, in front, with no pop-up open and the cursor not in a text box. While **DM only** is on,
`/api/next` and `/api/prev` need the DM's sign-in (`/api/dm/login`, then send its cookie).

Everything else the page does is available too. Requests are `POST` unless marked otherwise, and `?` means optional:

`POST /api/next`, `/api/prev` (optional `{client, seen: {active_uid, round}}` ignores a press for a turn that has already moved), `/api/clear`, `/api/sort`,
`/api/add {slug, count?, position?, initiative?}`, `/api/move {uid, position}`,
`/api/remove {uid}`, `/api/dead {uid, dead}`, `/api/initiative {uid, initiative}`, `/api/activate {uid}`,
`/api/library/rescan`, `/api/library/download` (fetch every clip in the fight now),
`/api/display {mode: monitor|fan}`, `/api/hdmi/rotation {degrees: 0|90|180|270}`, `PUT /api/upload?kind=&filename=&name=&tags=&campaign=` (body = the file),
`/api/dm/login {passcode, create}`, `/api/dm/logout`, `/api/dm/private {on}`, `/api/campaign {slug, campaign}` (move a character; `""` = no campaign),
`/api/character/delete {slug}` (header `X-Upload-Password` if one is set),
`/api/fan/test {slug? | slot?}`, `/api/fan/resync {slot}`, `/api/fan/release`, `/api/fan/claim`, `GET /api/fan/device`,
`GET /api/fan/clips`, `/api/fan/cleanup {monsters, unrecognized, files?}`,
`/api/fan/prepare {slugs}` (send clips ahead of time), `/api/fan/prepare/cancel {slug?}`;
`GET /api/state`, `/api/library`, `/api/fan/status`; WebSocket `/ws`.
A creature's slug is `monster/<file name without .mp4>`, or `character/<campaign>/<name>`.

## Security

- The tracker has **no login**: anyone on the same network can run the fight, except while
  [DM only](#dm-only) is on. The DM passcode travels over plain HTTP, so don't reuse a real password. Use it on a
  network you trust (home, or your own travel router), not open venue Wi-Fi.
- Set `upload_password` in `config.yaml` so only you can add clips. Uploads are checked in
  quarantine and only a rebuilt, clean MP4 reaches the library (see the Upload tab notes above).
- `tools/harden_pi.sh` turns off services the Pi doesn't need and enables security-only updates.
  Using SSH keys instead of passwords and a firewall allowing only ports 22, 8000, 6666 (the fan)
  and 5353/udp (`<hostname>.local`) are also recommended.

## Credits

Built with the help of [Claude Opus 5.5](https://www.anthropic.com/claude) by Anthropic, used
through Claude Code for design, code, testing on the Pi and documentation.

**Miniatures shown in the pictures above:** characters created with
[HeroForge](https://www.heroforge.com), monsters created by mz4250
([patreon.com/mz4250](https://www.patreon.com/mz4250)).

## Disclaimer

Not affiliated with or endorsed by Holofex (maker of the HoloXG2C fan) or the makers of the
Holoscope app.
The fan protocol notes and the `holoscope` driver come from observing the app's own traffic to
a fan the author owns, for interoperability. Use them at your own risk; they may stop working
with a firmware update. "D&D" and "Dungeons & Dragons" are trademarks of Wizards of the Coast;
this project is unofficial and ships no game content.

## License

MIT, see [LICENSE](LICENSE). This covers the code, the documentation and
`media/static/magical_mote_1024.mp4`, but not the miniatures pictured in `docs/features.png` and `docs/fan-tab.png`,
which belong to their creators (see [Credits](#credits)).

