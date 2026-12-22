# multi-tv-player

**New:** runs on Linux and SteamOS (Steam Deck / Steam Machine, in Gaming Mode) with a game controller, set up with one script. See [Linux, Steam Deck and Steam Machine](#linux-steam-deck-and-steam-machine).

A multi-view player for **Tvheadend**: watch up to 9 live channels at once in a grid, with programme guides, subtitles and live catch-up. Runs on Windows and Linux, including a Steam Deck or Steam Machine (SteamOS) with a game controller. Built with Python, PySide6 and mpv. Any M3U playlist served over HTTP also works.

![Latest grid screenshot](2026-07-03_screenshot.png)

![Previous grid screenshot](2026-07-02_screenshot.png)

---

## Key Features

* **Dynamic Grid Layout:** Play multiple streams simultaneously in customizable grid layouts (e.g., 2x2, 3x3) defined via your configuration file.
* **Live Catch-up:** Every screen stays about 0.3 s behind live. A screen that falls behind plays slightly faster (or skips ahead within its buffer) until it's back, shown by a yellow, then green, dot in its corner.
* **Full-screen Clock:** In full screen, the date and time ("Saturday 2026-12-12 02:34:58") appear top right and fade with the guide. The time comes from Google's time servers (NTP), so it is right even if the computer's clock is not. Turn it off in the controller menu (remembered in `~/.config/multi-tv-player.json`) or with `show_clock: false` in the config; with the clock off the guide moves up.
* **Live EPG Overlays:** Each screen shows its programme guide at the top: a progress bar with the start/end time and time left, the programme name, its description and what's next. It is downloaded every 30 seconds and moves on to the next programme the second it starts. `E` (or Y on a controller) hides it. In TV mode (Steam) the guides shown at launch fade after 10 seconds; Y brings them back to stay. The guide is centred and narrower (about 77% of the width in full screen, 70% of a 3x3 tile on PC / Steam Machine) and clears the smaller yellow channel number at the top left. On a Steam Deck the grid guide keeps its old width (its 2x text needs it).
* **Waits for the server:** If Tvheadend can't be reached at start-up, the window says so and keeps trying; the channels start as soon as it answers.
* **Single-Fullscreen & Scroll Surfing:** Double-click any channel in the grid to isolate it in full-screen. While in full-screen, **use your mouse scroll wheel** to surf up and down through the channels. Double-click again to return to the grid.
* **Muted on Launch:** All channels start muted; click one (or press its number) to hear it.
* **Instant Click-to-Mute:** Single-click any video to instantly toggle its audio (and mute all other streams). A clear "VOL" or "MUTE" indicator will flash to confirm your action. 
* **Interactive Hover Controls:** Move your mouse over any feed to reveal quick actions: Mute, Subtitles, Screenshot, and Fullscreen toggles.
* **Numpad Quick-Switch:** Press keys `1`–`9` to instantly isolate the corresponding channel, expanding it to full screen and soloing its audio.
* **Instant Group Switching:** Channels shared between groups keep playing and just move to their new spot (e.g. 3x3 → 2x2), and 1x1 shows the selected channel (the one you hear; else the first tile). The selected channel stays selected in every group that has it. Channels a group drops keep playing hidden for a minute, so switching straight back is instant too.
* **Deinterlacing:** Interlaced channels (most Freeview HD is 1080i) are deinterlaced to 50 fps on the GPU; progressive ones are left alone.
* **Auto-reconnect:** A screen whose stream stops (no new video for 8 seconds, e.g. Tvheadend dropped it) reconnects by itself, waiting longer between tries while it keeps failing.
* **Background Unloading:** Watch one channel full screen for 5 minutes (1 minute on a Steam Deck) and the hidden channels are stopped to save bandwidth, tuners, CPU and battery. They resume automatically when shown again (set `background_unload_minutes` in the config; `0` disables it).
* **Global Control Panel:** A floating companion window provides system-wide toggles (Mute All, Unmute All, Subs, Combined Screenshots) and lets you instantly switch between your predefined channel groups.

---

## Requirements

- **TVHeadend server** or any HTTP playlist serving an M3U-style list (must be accessible at a URL)
- Python 3.10+
- **libmpv**, the mpv library:
  - **Windows:** download `mpv-dev-x86_64-<date>.7z` from
    [shinchiro/mpv-winbuild-cmake releases](https://github.com/shinchiro/mpv-winbuild-cmake/releases) and put
    `libmpv-2.dll` from it next to `multi_tv_player.py`.
  - **Linux:** the system package (e.g. `mpv-libs` / `libmpv2`). See [Linux, Steam Deck and Steam Machine](#linux-steam-deck-and-steam-machine).
- Python packages:
  - `mpv` (python-mpv)
  - `PySide6`
  - `screeninfo`
  - `requests`
  - `Pillow`
  - `PyYAML`

Install dependencies via:

```bash
pip install -r requirements.txt
```

Every screen is libmpv drawn inside Qt (OpenGL), which also works under Wayland / gamescope.

---

## Keyboard Shortcuts

- `M` – Toggle mute/unmute all players
- `Up Arrow` – Unmute all players
- `Down Arrow` – Mute all players
- `S` – Toggle subtitles on/off all players  
- `E` – Toggle the EPG (programme guide) overlays on/off (same as the "Toggle EPG" button)
- `1`–`9` – Instantly isolate the specified player (fullscreen + solo audio). Press the same number again to return to the grid.
- `Esc` – Step back: single channel → grid, full-screen grid → window
- `0` / `F` / `F11` – Toggle True Borderless Fullscreen for the application window.
- `Mouse Scroll Wheel` – (While in single-fullscreen mode) Surf up and down through the available channels.
- `*` / `Ctrl+W` – Instantly close the application (or click the ✕ on the control panel)

Screenshots are saved to: `~/Downloads/tvplayer_screenshots`
Files are named with the timestamp and safe channel name. Combined screenshots merge the grid into one image.

---

## Configuration (`config.yaml`)

All application settings are managed through a **YAML configuration file**. 

A file named `config.yaml` (or `example_config.yaml`) should be present in the folder you start it from, or next to the script. If `config.yaml` doesn't exist, the script will fall back to `example_config.yaml`. It's recommended to **rename `example_config.yaml` to `config.yaml`** and then modify it with your personal settings.

Here's an example of the `config.yaml` structure:

```yaml
# Rename this file to config.yaml for custom settings.

playlist_url: "http://192.168.1.73:9981/playlist" # Your M3U playlist URL
epg_url: "http://192.168.1.73:9981" # Optional: Tvheadend's address for the guide, if not the playlist's server

show_clock: true   # Optional: date and time in full screen (default: on)
background_unload_minutes: 5   # Optional: stop hidden channels after this long in full screen (0 = never)

stream_groups: # Define groups of channel numbers for quick switching
  3x3: ['101', '102', '103', '104', '105', '204', '203', '107', '106']
  2x2: ['101', '102', '103', '104']
  2x2 BBC: ['107', '106', '204', '203']   # groups starting with the same size: going to 2x2 opens the one with the selected channel
  BBC News SD: ['231']
```

---

## Running the App

```bash
python multi_tv_player.py
```

This launches the full-screen video grid. The floating global control panel will appear automatically.

---

## Linux, Steam Deck and Steam Machine

Each tile is an OpenGL widget that mpv draws into, with hardware decoding (VA-API) where available.

Extra packages on Linux: `libmpv` (system package, e.g. `mpv-libs` / `libmpv2`), and `pip install mpv evdev`.

```bash
MTV_TV_MODE=1 python multi_tv_player.py     # TV mode: full screen, controller, no mouse pointer
```

**Live catch-up (mpv):** each screen keeps about 0.3 s of video buffered. A little behind, it plays faster (up to
1.5x, pitch kept) until back on target; 0.8 s or more behind, it skips ahead to the newest video it already has.
A dot in each screen's top-right shows it: yellow while catching up (with e.g. `-1.2s 1.50x` in full screen), then
green for 2 s. Streams are analysed for 1 s instead of ffmpeg's 5 s before playing, so screens start live.

**Game controller (TV mode):**

| Button | Grid | Full screen |
|---|---|---|
| D-pad / left stick | Move the blue selection (its sound plays) | Up / right = next channel, down / left = previous |
| A | Full screen | Back to the grid |
| B | Press twice to quit | Back to the grid |
| X / Y | Subtitles / guide | Subtitles / guide |
| LB / RB | Previous / next channel group | Previous / next channel group |
| Start (☰) | Menu: layout, sound, subtitles, guide, clock on / off, channel list | Same |
| View | The screen's bottom bar: left / right to pick, A to press (the channel box opens a channel list, ☰ the menu) | Same |

**SteamOS (Steam Deck / Steam Machine), one command:** from Desktop Mode (or over SSH), in this folder:

```bash
./install_steamos.sh                  # Arch Linux Distrobox "livetv" + packages, config.yaml, Steam shortcut
./install_steamos.sh --restart-steam  # same, but closes and restarts Steam to add the shortcut while it's running
```

It's safe to run again (finished steps are skipped) and changes nothing outside your home folder. Then edit
`config.yaml` for your Tvheadend and start **Multi TV Player** from the Steam library; Gaming Mode works.

The shortcut runs `run_steamos.sh`, which starts the player in the container and scales the UI to the screen's
height / 1080: the same layout on a 4K TV (2x, sharper) or a Steam Deck (1280x800, 0.74). On a screen under 1000 px
high (the Deck handheld) it also uses 2x guide text, hides subtitles in big grids and stops hidden channels after
1 minute and only deinterlaces the 1x1 screen (battery). Its log is `~/.cache/multi-tv-player.log`.

Guide options (environment): `MTV_GUIDE_FONT_SCALE` (guide text size), `MTV_GUIDE_COMPACT=1` (grid guide one line
each for the title, description and what's next, cut off with "..."), `MTV_GUIDE_BG_ALPHA` (grid guide background,
0 = clear with outlined text, default 180), `MTV_GRID_SUBS=0` (no subtitles in grids of more than 4; 1x1 still
shows them). Y on the controller hides the guide.

On a Steam Deck, tap a screen in the grid to watch it full screen; B goes back to the grid. Under gamescope the
guide appears and disappears without fading (the fade left a stale strip of it on screen there). The yellow channel
number (and MUTE / SUB text) starts below Steam's top-left FPS counter: `MTV_CHANNEL_TOP` (default 46 px on a Deck).

Tested on a Steam Machine (4K TV) and a Steam Deck: a 3x3 grid of HD channels at full frame rate.

`QT_XCB_GL_INTEGRATION=xcb_egl` lets mpv keep VA-API frames on the GPU (decoder `vaapi`, not `vaapi-copy`): on the
Steam Machine a 3x3 grid uses about a third of the CPU.

Settings (environment): `MTV_CATCHUP_TARGET` (0.3), `MTV_CATCHUP_JUMP` (0.8), `MTV_CATCHUP_MAX` (1.5),
`MTV_CATCHUP=0` (off), `MTV_MPV_ANALYZE` (1.0 s), `MTV_MPV_HWDEC` (auto-safe), `MTV_PAD_HIGHLIGHT_MS` (6000),
`MTV_STALL_S` (8, reconnect after this long without new video), `MTV_BG_UNLOAD_MINUTES` (5,
background unloading when the config doesn't set it), `MTV_MPV_DEINTERLACE` (auto; `no` = off),
`MTV_GRID_DEINTERLACE=0` (deinterlace only the 1x1 screen: less CPU and VRAM), `MTV_CHANNEL_TOP` (px below the
top of the screen for the yellow channel number / text; 46 on a Steam Deck to clear the FPS counter).

---

## Notes & Limitations

- **mpv** (libmpv): hardware decoding, live catch-up and sync dots; the game controller works on Linux. The player
  used VLC until December 2026.
- Limited subtitle support, selects first available track.
- Only supports M3U-style playlists served via HTTP.

---

### Simultaneous Playback in TVHeadend 📺

For simultaneous channel playback in **TVHeadend**, a key understanding lies in how digital broadcasts are structured and delivered.

**Muxes (Multiplexes)**  
In **DVB-T/T2** broadcasts, channels are organized into groups called **"muxes"** (multiplexes). Each mux is transmitted on a specific frequency. A single tuner, once tuned to a particular mux, can access all the channels carried on that frequency without requiring additional tuners. *(Note: For Freeview HD in the UK, it's common for multiple HD channels to be grouped on the same high-capacity DVB-T2 mux, allowing a single tuner to access them concurrently.)*

**Multiple Tuners for Different Muxes**  
To view channels from **different muxes concurrently**, you'll need **multiple tuners**. For instance, if BBC ONE HD and BBC News SD are broadcast on separate muxes, watching both at the same time will necessitate two distinct tuners.

**IPTV/Streaming Sources**  
For **IPTV playlists** or servers that provide independent streams, the limitations imposed by muxes generally **do not apply**. Each stream is handled independently, provided your server and network infrastructure can manage the load.

## License

GNU Affero General Public License v3.0 (AGPL-3.0); see [LICENSE](LICENSE). You may use, change and share it, including
commercially, as long as anything you distribute or offer over a network that is based on it is released under the
same licence with its source code. Versions up to commit 44d6e83 (2026-12-13) were released under the MIT License
and stay available under it.
