"""Game controller input for the multi TV player (Linux: SteamOS / Steam Machine).

In Steam's Gaming Mode, Steam turns the Steam Controller into a virtual Xbox-style gamepad for the app (Steam
Input, "Gamepad" layout). This reads that gamepad with evdev and hands simple button names to the Qt window:

    up / down / left / right   D-pad (the left stick works too)
    a, b, x, y, lb, rb, start, back

Optional: if python-evdev isn't installed (Windows), start_gamepad() returns None and nothing changes.
"""
import os
import threading
import time

try:
    import evdev
    from evdev import ecodes
except ImportError:  # Windows / no evdev: no controller support
    evdev = None

from PySide6.QtCore import QObject, Signal

QUIT_HOLD_S = 1.5                  # hold B this long to quit the player

BUTTONS = {
    "BTN_SOUTH": "a", "BTN_A": "a",
    "BTN_EAST": "b", "BTN_B": "b",
    "BTN_NORTH": "x", "BTN_X": "x",     # Xbox layout: BTN_NORTH is X, BTN_WEST is Y (evdev naming quirk)
    "BTN_WEST": "y", "BTN_Y": "y",
    "BTN_TL": "lb", "BTN_TR": "rb",
    "BTN_START": "start", "BTN_SELECT": "back",
    "BTN_DPAD_UP": "up", "BTN_DPAD_DOWN": "down", "BTN_DPAD_LEFT": "left", "BTN_DPAD_RIGHT": "right",
}
STICK_THRESHOLD = 0.6      # fraction of the stick's range that counts as a press


class Gamepad(QObject):
    pressed = Signal(str)

    def __init__(self):
        super().__init__()
        self._stop = False
        threading.Thread(target=self._run, daemon=True).start()
        fifo = os.environ.get("MTV_PAD_FIFO")      # testing: `echo a > $MTV_PAD_FIFO` acts as a button press
        if fifo:
            threading.Thread(target=self._fifo, args=(fifo,), daemon=True).start()

    def _fifo(self, path):
        if not os.path.exists(path):
            os.mkfifo(path)
        while not self._stop:
            with open(path) as f:
                for line in f:
                    for name in line.split():
                        self.pressed.emit(name)

    def stop(self):
        self._stop = True

    @staticmethod
    def _find():
        """The first device that looks like a gamepad (has a south / A button)."""
        best = None
        for path in evdev.list_devices():
            try:
                d = evdev.InputDevice(path)
                keys = d.capabilities().get(ecodes.EV_KEY, [])
                if ecodes.BTN_SOUTH in keys:
                    # Steam's virtual pad first ("Microsoft X-Box 360 pad" / "Steam Virtual Gamepad")
                    if best is None or "x-box" in d.name.lower() or "virtual" in d.name.lower():
                        best = d
            except OSError:
                pass
        return best

    def _run(self):
        while not self._stop:
            dev = self._find()
            if dev is None:
                time.sleep(3)          # controller not connected yet: look again
                continue
            print(f"Gamepad: {dev.name} ({dev.path})")
            stick = {}                 # axis -> -1 / 0 / 1 (so a held stick is one press)
            hold = None                # timer for "hold B to quit"
            ranges = {}
            try:
                for code, info in dev.capabilities().get(ecodes.EV_ABS, []):
                    ranges[code] = (info.min, info.max)
                for e in dev.read_loop():
                    if self._stop:
                        return
                    if e.type == ecodes.EV_KEY and e.code == ecodes.BTN_EAST:
                        # Hold B for QUIT_HOLD_S = quit (a tap is still "back")
                        if e.value == 1:
                            hold = threading.Timer(QUIT_HOLD_S, lambda: self.pressed.emit("quit"))
                            hold.daemon = True
                            hold.start()
                        elif e.value == 0 and hold is not None:
                            hold.cancel()
                    if e.type == ecodes.EV_KEY and e.value == 1:
                        names = ecodes.BTN.get(e.code) or ecodes.KEY.get(e.code)
                        for n in names if isinstance(names, (list, tuple)) else [names]:   # A/B/X/Y come as a tuple of aliases
                            if n in BUTTONS:
                                self.pressed.emit(BUTTONS[n])
                                break
                    elif e.type == ecodes.EV_ABS:
                        if e.code in (ecodes.ABS_HAT0X, ecodes.ABS_HAT0Y):          # D-pad on Xbox pads
                            v = e.value
                        elif e.code in (ecodes.ABS_X, ecodes.ABS_Y) and e.code in ranges:   # left stick
                            lo, hi = ranges[e.code]
                            mid, half = (lo + hi) / 2, (hi - lo) / 2 or 1
                            f = (e.value - mid) / half
                            v = 1 if f > STICK_THRESHOLD else -1 if f < -STICK_THRESHOLD else 0
                        else:
                            continue
                        if stick.get(e.code, 0) == v:
                            continue
                        stick[e.code] = v
                        if v == 0:
                            continue
                        horizontal = e.code in (ecodes.ABS_HAT0X, ecodes.ABS_X)
                        self.pressed.emit(("right" if v > 0 else "left") if horizontal else ("down" if v > 0 else "up"))
            except OSError:
                print("Gamepad disconnected")
                time.sleep(1)


def start_gamepad(on_press):
    """Start reading the controller; on_press(name) runs on the Qt thread. None if evdev isn't available."""
    if evdev is None:
        return None
    pad = Gamepad()
    pad.pressed.connect(on_press)
    return pad
