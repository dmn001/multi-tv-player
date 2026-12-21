#!/bin/bash
# Start Multi TV Player on SteamOS (Steam Deck / Steam Machine), in Gaming Mode or the desktop.
# install_steamos.sh sets this up and adds it to Steam. It runs the player in the "livetv" Distrobox and
# scales the UI to the screen: height / 1080, so the layout is the same on a 4K TV (2x) or the Deck (0.74).
# Small screens (under 1000 px high, the Deck handheld) also get 2x guide text, no subtitles in big grids and
# hidden channels stopped after 1 minute in full screen (5 elsewhere), for battery.

HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
LOG="${MTV_LOG:-$HOME/.cache/multi-tv-player.log}"
mkdir -p "$(dirname "$LOG")"
echo "=== $(date) start" >> "$LOG"

H=$(xdpyinfo -display "${DISPLAY:-:0}" 2>/dev/null | awk '/dimensions/{split($2,a,"x"); print a[2]; exit}')
SCALE=$(awk -v h="${H:-1080}" 'BEGIN{printf "%.4f", h/1080}')
GUIDE=1.0; GSUBS=1; BGMIN=5; GDEINT=1
if [ "${H:-1080}" -lt 1000 ]; then
    GUIDE=2.0; GSUBS=0; BGMIN=1; GDEINT=0   # battery: hidden channels stop after 1 min, only 1x1 deinterlaced
fi
echo "screen height ${H:-?} -> UI scale $SCALE, guide text $GUIDE" >> "$LOG"

cd "$HERE" || exit 1
# If Steam force-closed the player last time, Podman can still think the container's disk is mounted and refuses the
# first start ("creating temporary passwd file ... no such file"). That failed start clears it, so just try again.
for try in 1 2 3; do
before=$(wc -l < "$LOG")
/usr/bin/distrobox enter livetv -- env MTV_TV_MODE=1 PYTHONUNBUFFERED=1 \
     QT_QPA_PLATFORM=xcb QT_XCB_GL_INTEGRATION=xcb_egl QT_SCALE_FACTOR="$SCALE" \
     MTV_GUIDE_FONT_SCALE="$GUIDE" MTV_GRID_SUBS="$GSUBS" MTV_BG_UNLOAD_MINUTES="$BGMIN" MTV_GRID_DEINTERLACE="$GDEINT" DISPLAY="$DISPLAY" \
     python multi_tv_player.py >> "$LOG" 2>&1
tail -n +$((before + 1)) "$LOG" | grep -q "unable to start container" || break
echo "container didn't start (try $try), trying again" >> "$LOG"
done
# Player closed: stop the container too. Left running, Steam thinks the game is still open and won't start it again.
podman stop -t 2 livetv >> "$LOG" 2>&1
