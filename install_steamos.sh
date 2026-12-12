#!/bin/bash
# Set up Multi TV Player on SteamOS (Steam Deck / Steam Machine). Run it from this folder as the normal user:
#
#     ./install_steamos.sh                 # container + packages + config, and the Steam shortcut if Steam is closed
#     ./install_steamos.sh --restart-steam # also close Steam, add the shortcut and start Steam again
#
# Safe to run again: each step is skipped when already done. Nothing outside your home folder is changed, and
# SteamOS itself is untouched (the packages go into an Arch Linux Distrobox called "livetv").
set -euo pipefail

HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
BOX=livetv
NAME="Multi TV Player"
RESTART_STEAM=0
[ "${1:-}" = "--restart-steam" ] && RESTART_STEAM=1

say() { printf '\n==> %s\n' "$*"; }

command -v distrobox >/dev/null || { echo "distrobox not found (it comes with SteamOS 3.5+)"; exit 1; }

say "1/4 Distrobox '$BOX' (Arch Linux)"
if distrobox list 2>/dev/null | awk -F'|' '{gsub(/ /,"",$2); print $2}' | grep -qx "$BOX"; then
    echo "already there"
else
    distrobox create -n "$BOX" -i docker.io/library/archlinux:latest --yes
fi

say "2/4 Packages inside the container (mpv, PySide6, ...)"
distrobox enter "$BOX" -- sh -c '
    sudo pacman -Syu --noconfirm --needed python python-pip pyside6 mpv mesa python-evdev python-pillow \
        python-requests python-yaml noto-fonts noto-fonts-emoji xorg-xdpyinfo >/dev/null &&
    pip install --break-system-packages --user -q mpv screeninfo vdf &&
    python -c "import PySide6, mpv, evdev, screeninfo, yaml, PIL, requests, vdf; print(\"all imports OK\")"'

say "3/4 config.yaml"
if [ -f "$HERE/config.yaml" ]; then
    echo "already there"
else
    cp "$HERE/example_config.yaml" "$HERE/config.yaml"
    echo "created from example_config.yaml - edit playlist_url / epg_url for your Tvheadend"
fi
chmod +x "$HERE/run_steamos.sh"

say "4/4 Steam shortcut '$NAME'"
add_shortcut() {
    distrobox enter "$BOX" -- python - "$HERE/run_steamos.sh" "$HERE" "$NAME" <<'EOF'
import binascii, glob, os, sys, vdf
exe, start, name = '"%s"' % sys.argv[1], '"%s/"' % sys.argv[2], sys.argv[3]
users = [d for d in glob.glob(os.path.expanduser("~/.local/share/Steam/userdata/*")) if os.path.basename(d).isdigit() and os.path.basename(d) != "0"]
if not users:
    sys.exit("no Steam user found - sign in to Steam once first")
for u in users:
    path = os.path.join(u, "config", "shortcuts.vdf")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    d = vdf.binary_load(open(path, "rb")) if os.path.exists(path) else {"shortcuts": {}}
    sc = d.setdefault("shortcuts", {})
    if any((v.get("AppName") or v.get("appname")) == name for v in sc.values()):
        print(f"already in Steam ({os.path.basename(u)})"); continue
    if os.path.exists(path):
        open(path + ".bak", "wb").write(open(path, "rb").read())
    appid = binascii.crc32((exe + name).encode()) | 0x80000000
    sc[str(len(sc))] = {"appid": appid - (1 << 32), "AppName": name, "Exe": exe, "StartDir": start, "icon": "",
        "ShortcutPath": "", "LaunchOptions": "", "IsHidden": 0, "AllowDesktopConfig": 1, "AllowOverlay": 1,
        "OpenVR": 0, "Devkit": 0, "DevkitGameID": "", "DevkitOverrideAppID": 0, "LastPlayTime": 0,
        "FlatpakAppID": "", "tags": {}}
    open(path, "wb").write(vdf.binary_dumps(d))
    print(f"added to Steam ({os.path.basename(u)}), old list saved as shortcuts.vdf.bak")
EOF
}
if ! pgrep -x steam >/dev/null; then
    add_shortcut
elif [ "$RESTART_STEAM" = 1 ]; then
    echo "closing Steam to add the shortcut (Steam rewrites the list while it runs)..."
    steam -shutdown >/dev/null 2>&1 || true
    for _ in $(seq 300); do pgrep -x steam >/dev/null || break; sleep 0.1; done
    add_shortcut
    (setsid steam >/dev/null 2>&1 &)
    echo "Steam restarted"
else
    echo "Steam is running, so the shortcut wasn't added. Either run again with --restart-steam, or in Steam:"
    echo "  Add a Game -> Add a Non-Steam Game -> Browse -> $HERE/run_steamos.sh, then rename it '$NAME'."
fi

say "Done. Start '$NAME' from the Steam library (Gaming Mode works), or run ./run_steamos.sh"
