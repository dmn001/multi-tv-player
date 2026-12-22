import sys
import os
import json
import math
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime
import requests
import re
import yaml
import random
from urllib.parse import urlsplit

import true_time

PLAYING_EVENT = "playing"     # mpv_backend's only event: first picture after a (re)start
import shiboken6
from screeninfo import get_monitors
from PIL import Image

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QGridLayout, QFrame,
    QDialog, QPushButton, QHBoxLayout, QVBoxLayout, QLabel,
    QGraphicsDropShadowEffect, QGraphicsOpacityEffect, QComboBox
)
from PySide6.QtCore import (
    Qt, QTimer, QObject, QEvent, QPropertyAnimation, QPoint,
    QParallelAnimationGroup, QRect, Signal
)
from PySide6.QtGui import (
    QGuiApplication, QKeySequence, QShortcut, QKeyEvent, QCursor, QPainter,
    QStandardItemModel, QStandardItem, QColor, QFont, QPen
)

# --- Configuration Loading Function ---
APP_DIR = Path(__file__).resolve().parent

def find_file(name):
    """A file in the current folder, else next to this program (so it can be started from anywhere), else None."""
    for path in (Path(name), APP_DIR / name):
        if path.exists():
            return path
    return None


def load_config(config_filename="config.yaml", example_config_filename="example_config.yaml"):
    path = find_file(config_filename)
    if path is not None:
        print(f"Loading configuration from {path}")
    else:
        path = find_file(example_config_filename)
        if path is None:
            raise FileNotFoundError(f"Neither {config_filename} nor {example_config_filename} found.")
        print(f"Loading configuration from {path} (rename it to {config_filename} for custom settings)")
    with open(path, 'r', encoding='utf-8') as f:
        config = yaml.safe_load(f)
    if not isinstance(config, dict) or not config.get('playlist_url') or not config.get('stream_groups'):
        raise ValueError(f"{path} needs playlist_url and stream_groups")
    # Channel numbers may be written with or without quotes
    config['stream_groups'] = {str(label): [str(n) for n in (group or [])]
                               for label, group in config['stream_groups'].items()}
    return config


def fetch_channels(url, timeout=(3, 10)):
    """The playlist's channels as {number: (name, stream url)}; empty if the server can't be reached."""
    try:
        response = requests.get(url, timeout=timeout)
        response.raise_for_status()
        lines = response.text.splitlines()
    except requests.RequestException as e:
        print(f"Error fetching playlist: {e}")
        return {}
    channels = {}
    for i in range(len(lines) - 1):
        line = lines[i].strip()
        if line.startswith('#EXTINF'):
            name_match = line.split(',', 1)
            channel_name = name_match[1].strip() if len(name_match) > 1 else f"Unknown_{i}"
            chno_match = re.search(r'tvg-chno="(\d+)"', line)
            if chno_match:
                channels[chno_match.group(1)] = (channel_name, lines[i + 1].strip())
    return channels


def tvheadend_url(config):
    """Tvheadend's address for the guide: from epg_url if set, else from playlist_url."""
    parts = urlsplit(config.get('epg_url') or config['playlist_url'])
    path = re.split(r'/(?:playlist|xmltv|api)(?:/|$)', parts.path)[0].rstrip('/')
    return f"{parts.scheme}://{parts.netloc}{path}"


# Choices made in the controller menu (they win over config.yaml). Outside the program folder, so updates keep them.
SETTINGS_FILE = Path.home() / ".config" / "multi-tv-player.json"

def load_settings():
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def save_setting(key, value):
    data = load_settings()
    data[key] = value
    try:
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError as e:
        print(f"Settings not saved: {e}")


class OutlinedLabel(QLabel):
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setRenderHint(QPainter.TextAntialiasing)
        
        text = self.text()
        rect = self.rect()
        align = self.alignment()
        
        painter.setPen(Qt.black)
        painter.setFont(self.font())
        
        outline_width = 2
        for dx in range(-outline_width, outline_width + 1):
            for dy in range(-outline_width, outline_width + 1):
                if dx == 0 and dy == 0:
                    continue
                painter.drawText(rect.translated(dx, dy), align, text)
                
        painter.end()
        super().paintEvent(event)


class _FollowTarget(QObject):
    """Keeps a child overlay placed on its screen: re-run update_position() whenever the screen resizes."""
    def __init__(self, overlay, target):
        super().__init__(overlay)
        self.overlay = overlay
        target.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() in (QEvent.Resize, QEvent.Show) and self.overlay.isVisible():
            self.overlay.update_position()
        return False


def make_child_overlay(widget, target, mouse=False):
    """Overlays are ordinary child widgets of their screen's video widget (mpv draws with OpenGL inside Qt, so
    widgets on top just work). They move with the screen for free; only a resize needs update_position().
    (With VLC they had to be separate top-level windows, because VLC's native video window covered everything.)"""
    widget.setAttribute(Qt.WA_TransparentForMouseEvents, not mouse)   # clicks fall through to the video
    widget.setAttribute(Qt.WA_NoSystemBackground, True)
    _FollowTarget(widget, target)


class ChannelOverlay(QWidget):
    playing_signal = Signal()

    def __init__(self, master_app, target_widget, channel_number, override_number=None):
        super().__init__(target_widget)
        self.target_widget = target_widget
        self.master_app = master_app
        self.real_channel_number = str(channel_number)
        self.override_number = str(override_number) if override_number else None
        self.has_shown_override = False
        
        initial_text = self.override_number if self.override_number else self.real_channel_number
        self.playing_signal.connect(self.show_number)
        
        make_child_overlay(self, target_widget)
        self.setStyleSheet("background-color: transparent;")
        
        self.setFixedSize(120, 84)
        self.setWindowOpacity(1.0)
        
        # Clip widget acts as the window blind pulling down
        self.clip_widget = QWidget(self)
        self.clip_widget.setAttribute(Qt.WA_TranslucentBackground, True)
        self.clip_widget.setStyleSheet("background-color: transparent;")
        self.clip_widget.setGeometry(8, 2, getattr(self, 'clip_w', 110), 60)
        
        self.label = OutlinedLabel(initial_text, self.clip_widget)
        self.label.setGeometry(0, 0, getattr(self, 'clip_w', 110), 60)
        self.label.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        
        self.label.setStyleSheet("""
            QLabel {
                background-color: transparent;
                color: #f7d04f;
                font-family: 'Arial Rounded MT Bold', 'Helvetica Rounded', 'Arial Black', sans-serif;
                font-size: 38px;
                font-weight: bold;
            }
        """)
        
        self.anim_group = QParallelAnimationGroup(self)
        
        self.anim_clip = QPropertyAnimation(self.clip_widget, b"geometry")
        self.anim_clip.setDuration(1600)
        
        self.anim_label = QPropertyAnimation(self.label, b"geometry")
        self.anim_label.setDuration(1600)
        
        self.anim_group.addAnimation(self.anim_clip)
        self.anim_group.addAnimation(self.anim_label)
        self.anim_group.finished.connect(self.hide)
        
        self.hide_timer = QTimer(self)
        self.hide_timer.setInterval(2000)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.timeout.connect(self.start_wipe)
        
    def showEvent(self, event):
        # Qt shows this along with its screen, before show_number(), which only runs once video arrives. An off-air
        # channel never gets there, so start the fade here too or its number stays on for ever (OLED burn-in).
        super().showEvent(event)
        if not self.hide_timer.isActive():
            self.hide_timer.start()

    def start_wipe(self):
        # Start exactly where show_number put it (it used to start 6-16 px off, so the number jumped)
        w = getattr(self, 'clip_w', 110)
        self.anim_clip.setStartValue(QRect(8, 2, w, 60))
        self.anim_clip.setEndValue(QRect(8, 62, w, 0))
        
        self.anim_label.setStartValue(QRect(0, 0, w, 60))
        self.anim_label.setEndValue(QRect(0, -60, w, 60))
        
        self.anim_group.start()
        
    def update_position(self):
        if not self.target_widget.isVisible() or self.target_widget.width() == 0:
            return
        self.move(0, CHANNEL_TOP)                        # tile's top-left, below the Deck's FPS counter

    def show_number(self):
        if hasattr(self, 'real_channel_number') and self.real_channel_number:
            if self.override_number and not self.has_shown_override:
                self.label.setText(self.override_number)
                self.has_shown_override = True
            else:
                self.label.setText(self.real_channel_number)
                
        if not self.target_widget.isVisible() or self.target_widget.width() == 0:
            return
            
        self.anim_group.stop()
        self.clip_widget.setGeometry(8, 2, getattr(self, 'clip_w', 110), 60)
        self.label.setGeometry(0, 0, getattr(self, 'clip_w', 110), 60)
        self.setWindowOpacity(1.0)
        self.update_position()
        self.show()
        self.raise_()
        self.hide_timer.start()

    def attach_player(self, player):
        self.player = player
        self.em = self.player.event_manager()
        # Keep a strong reference to the callback to prevent garbage collection
        self._on_playing_cb = lambda e: self.playing_signal.emit()
        self.em.event_attach(PLAYING_EVENT, self._on_playing_cb)

    def detach_player(self):
        # Stop the player calling back into this overlay before it is released
        try:
            if getattr(self, 'em', None) is not None:
                self.em.event_detach(PLAYING_EVENT)
        except Exception:
            pass
        self.em = None
        self.player = None


class MuteOverlay(ChannelOverlay):
    def __init__(self, master_app, target_widget):
        super().__init__(master_app, target_widget, "")
        try:
            self.playing_signal.disconnect()
        except:
            pass
            
        # Wide enough for "SUB OFF"; in the tile's top-left corner (the channel number steps aside for it)
        self.clip_w = 190
        self.setFixedSize(200, 84)
        self.clip_widget.setGeometry(8, 2, self.clip_w, 60)
        self.label.setGeometry(0, 0, self.clip_w, 60)
        # Re-apply stylesheet with smaller font for text instead of emoji
        self.label.setStyleSheet("""
            QLabel {
                background-color: transparent;
                color: #f7d04f;
                font-family: 'Arial Rounded MT Bold', 'Helvetica Rounded', 'Arial Black', sans-serif;
                font-size: 29px;
                font-weight: bold;
            }
        """)
            
    def show_icon(self, icon_str):
        for o in getattr(self.master_app, 'channel_overlays', []):   # same corner: hide this tile's number
            if getattr(o, 'target_widget', None) is self.target_widget and shiboken6.isValid(o):
                o.anim_group.stop()
                o.hide_timer.stop()
                o.hide()
        self.label.setText(icon_str)
        self.show_number()
        
    def update_position(self):
        if not hasattr(self, 'target_widget') or not self.target_widget.isVisible() or self.target_widget.width() == 0:
            return
            
        self.move(0, CHANNEL_TOP)                        # tile's top-left, below the Deck's FPS counter


def fast_start():
    """Fast start: load every screen at once, with the real channel numbers. On with a .fastboot file, and always
    in TV mode (Steam Machine)."""
    return find_file(".fastboot") is not None or os.environ.get("MTV_TV_MODE") == "1"


class SyncBadge(QWidget):
    """Catch-up indicator, as in the TV apps: a dot in the tile's top-right corner, yellow while the screen is
    playing faster to get back to live (with "-1.2s  1.50x" beside it in full screen), then green for 2 s once
    it is back in sync, then gone. Small corrections stay silent."""
    YELLOW, GREEN = QColor(0xFF, 0xC1, 0x07), QColor(0x2E, 0xCC, 0x40)
    SHOW_S = 0.3                                   # only show catch-ups that start this far over the target

    def __init__(self, master_app, target_widget):
        super().__init__(target_widget)
        make_child_overlay(self, target_widget)
        self.target_widget = target_widget
        self.text = ""
        self.color = self.GREEN
        self.episode = False
        self.adjusting = False
        self.fade = QTimer(self)
        self.fade.setSingleShot(True)
        self.fade.setInterval(2000)
        self.fade.timeout.connect(self._end)
        self.resize(320, 40)

    def _end(self):
        self.episode = False
        self.hide()

    def update_state(self, behind, speed, target, full_screen):
        adjusting = speed > 1.001
        if adjusting and behind - target > self.SHOW_S:
            self.episode = True
        if not self.episode:
            return
        self.text = f"-{behind:.1f}s  {speed:.2f}\u00d7" if adjusting and full_screen else ""
        if adjusting:
            self.fade.stop()
            self.color = self.YELLOW
        elif self.adjusting or self.color != self.GREEN:
            self.color = self.GREEN                    # back in sync: green for 2 s, then the episode ends
            self.fade.start()
        self.adjusting = adjusting
        self.update_position()
        self.update()

    def update_position(self):
        t = self.target_widget
        if not self.episode or not t.isVisible() or t.width() < 50:
            self.hide()
            return
        scale = max(1.0, t.height() / 360.0)
        self.d = int(14 * min(scale, 1.6))
        self.line_h = self.d + 16
        self.resize(int(300 * min(scale, 1.6)), self.line_h * (2 if self.text else 1))
        self.move(t.width() - self.width() - 6, 8)
        if not self.isVisible():
            self.show()
        self.raise_()

    def paintEvent(self, event):
        from PySide6.QtGui import QPainter, QFont
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        d = self.d
        x = self.width() - d - 4
        y = (self.line_h - d) // 2
        p.setPen(QColor(0, 0, 0, 160))
        p.setBrush(self.color)
        p.drawEllipse(x, y, d, d)
        if self.text:
            f = QFont()
            f.setBold(True)
            f.setPixelSize(int(d * 1.15))
            p.setFont(f)
            # below the dot, like Tapo TV: the full-screen clock sits on the dot's line
            r = QRect(0, self.line_h, self.width() - 4, self.line_h)
            p.setPen(QColor(0, 0, 0, 200))
            p.drawText(r.translated(1, 1), Qt.AlignRight | Qt.AlignVCenter, self.text)
            p.setPen(self.YELLOW)
            p.drawText(r, Qt.AlignRight | Qt.AlignVCenter, self.text)


GRID_DEINTERLACE = os.environ.get("MTV_GRID_DEINTERLACE", "1") != "0"   # 0: deinterlace only the 1x1 screen (battery)
GRID_SUBS = os.environ.get("MTV_GRID_SUBS", "1") != "0"   # 0: subtitles hidden in grids of more than 4 (shown in 1x1)
GUIDE_BG_ALPHA = int(os.environ.get("MTV_GUIDE_BG_ALPHA", "180"))   # grid guide background: 0 (clear, outlined text) - 255
FS_GUIDE_BG_ALPHA = 180                                              # 1x1 keeps the dark box
TV_MODE = os.environ.get("MTV_TV_MODE") == "1"      # Steam Gaming Mode: controller, no visible pointer
# Steam Deck / Steam Machine (gamescope). There, pausing the window's updates during a grid <-> full screen switch
# left one patch of the window - the top-left grid screen's spot - un-refreshed: a piece of the guide missing, or
# stuck on screen after it faded (user + gamescope screenshots 2026-12-13). The switch skips that pause there, and
# the guide appears / disappears without fading (mid-fade that patch still lagged a step behind the rest).
UNDER_GAMESCOPE = os.environ.get("XDG_CURRENT_DESKTOP", "").lower() == "gamescope"
# Steam Deck (Steam sets SteamDeck=1): a tap on a grid screen opens it full screen at once (user: the select / unmute
# tap left the guide in the way); B goes back to the grid.
STEAM_DECK = os.environ.get("SteamDeck") == "1"
# Steam Deck: Steam's top-left FPS counter sits over the channel number / MUTE-SUB text, so start below it.
CHANNEL_TOP = int(os.environ.get("MTV_CHANNEL_TOP", "46")) if STEAM_DECK else 0
GUIDE_FONT_SCALE = float(os.environ.get("MTV_GUIDE_FONT_SCALE", "1.0"))   # guide text size (2.0 on a Steam Deck)
GUIDE_COMPACT = os.environ.get("MTV_GUIDE_COMPACT") == "1"   # grid guide: one line each, cut off with "..." (small screens)
GUIDE_FS_SCALE = 1.0 + (GUIDE_FONT_SCALE - 1.0) * 0.6        # full screen has room, so it grows less
GUIDE_FS_WIDTH = 0.77      # 1.38: full-screen guide centred at ~77% of the width (as the Live TV app)
GUIDE_GRID_WIDTH = 0.70    # grid guide ~70% of a tile (3x3); 2x2 and 1x1 keep the 600 px cap
GUIDE_UNDER_CLOCK_GAP = 4  # px between the clock and the guide when the guide sits below it
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class ClockOverlay(QWidget):
    """Full-screen clock ("Saturday 2026-12-12 02:34:58", as in the TV apps) in the top-right corner, on the sync dot's line, from network time
    (true_time.py: Google NTP), so it is right even if this machine's clock is not. Not shown in the grid,
    where the guides fill the top of every screen. Fades in and out with the screen's guide."""
    def __init__(self, master_app):
        super().__init__(master_app)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.text = ""
        self.opacity = 1.0
        self.hide()

    def show_on(self, target, opacity=1.0):
        true_time.sync_if_stale()
        lt = time.localtime(true_time.now())
        text = DAYS[lt.tm_wday] + time.strftime(" %Y-%m-%d %H:%M:%S", lt)
        scale = min(max(1.0, target.height() / 360.0), 1.6)
        d = int(14 * scale)                                  # the sync dot's size (SyncBadge)
        h = d + 16
        self.font_px = int(d * 1.15)                         # same size as the catch-up numbers
        self.resize(int(self.font_px * 17), h)
        if self.parent() is not target:
            self.setParent(target)                           # lives on the full-screen screen
        # right edge just left of the dot (dot: 6 px from the edge + 4 px padding), same line
        self.move(target.width() - 6 - 4 - d - 12 - self.width(), 8)
        if text != self.text or abs(opacity - self.opacity) > 0.01:
            self.text = text
            self.opacity = opacity
            self.update()
        if not self.isVisible():
            self.show()
        self.raise_()

    def paintEvent(self, event):
        from PySide6.QtGui import QPainter, QFont
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setOpacity(self.opacity)
        f = QFont()
        f.setBold(True)
        f.setPixelSize(self.font_px)
        p.setFont(f)
        p.setPen(QColor(0, 0, 0, 200))
        p.drawText(self.rect().translated(2, 2), Qt.AlignRight | Qt.AlignVCenter, self.text)
        p.setPen(QColor(255, 255, 255, 235))
        p.drawText(self.rect(), Qt.AlignRight | Qt.AlignVCenter, self.text)


class ChannelPicker(QWidget):
    """Controller channel list (like the TV app's): every channel with what's on now, the current one
    highlighted. Up / down = one channel, LB / RB = a page, A = watch it on that screen, B = close."""
    ROWS = 13

    def __init__(self, master_app):
        super().__init__(master_app)                     # a child of the main window, over every screen
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.master_app = master_app
        self.overlay = None
        self.row = 0
        self.hide()

    def open(self, overlay):
        self.overlay = overlay
        self.row = max(0, overlay.channel_dropdown.currentIndex())
        m = self.master_app
        self.resize(min(900, m.width() - 80), 60 + self.ROWS * 46)
        self.move((m.width() - self.width()) // 2, (m.height() - self.height()) // 2)
        self.show()
        self.raise_()
        self.update()

    def close_picker(self):
        self.hide()
        self.overlay = None

    def key(self, name):
        """Returns True while the list stays open."""
        n = self.master_app.channel_dropdown_model.rowCount()
        if name in ("up", "down"):
            self.row = (self.row + (-1 if name == "up" else 1)) % max(1, n)
        elif name in ("lb", "rb", "left", "right"):
            self.row = max(0, min(n - 1, self.row + (-self.ROWS if name in ("lb", "left") else self.ROWS)))
        elif name == "a":
            o = self.overlay
            self.close_picker()
            if o is not None and o.channel_dropdown.currentIndex() != self.row:
                o.channel_dropdown.setCurrentIndex(self.row)      # tunes that screen, as the PC drop-down does
            return False
        elif name in ("b", "back", "quit"):
            self.close_picker()
            return False
        self.update()
        return True

    def paintEvent(self, event):
        from PySide6.QtGui import QPainter
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(15, 15, 20, 225))
        p.drawRoundedRect(self.rect(), 14, 14)
        model = self.master_app.channel_dropdown_model
        n = model.rowCount()
        cur = self.overlay.channel_dropdown.currentIndex() if self.overlay else -1
        first = max(0, min(self.row - self.ROWS // 2, n - self.ROWS))
        f = QFont()
        f.setPixelSize(24)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor(170, 170, 170))
        p.drawText(QRect(24, 10, self.width() - 48, 40), Qt.AlignLeft | Qt.AlignVCenter, "Channels")
        p.drawText(QRect(24, 10, self.width() - 48, 40), Qt.AlignRight | Qt.AlignVCenter,
                   "A = watch    B = close    LB / RB = page")
        f.setPixelSize(26)
        for i in range(self.ROWS):
            r = first + i
            if r >= n:
                break
            y = 56 + i * 46
            box = QRect(12, y, self.width() - 24, 42)
            if r == self.row:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(0x2A, 0x9B, 0xF0, 200))
                p.drawRoundedRect(box, 8, 8)
            f.setBold(r == cur)
            p.setFont(f)
            p.setPen(QColor(255, 255, 255) if r == self.row else QColor(0xF7, 0xD0, 0x4F) if r == cur else QColor(225, 225, 225))
            p.drawText(box.adjusted(14, 0, -14, 0), Qt.AlignLeft | Qt.AlignVCenter,
                       p.fontMetrics().elidedText(model.item(r).text(), Qt.ElideRight, box.width() - 28))


class PadMenu(QWidget):
    """Controller menu (Start, or the bar's ☰ button), with the Live TV app's rows. Up / down = row, left / right =
    choice, A = use it, B / Start = close. Yellow = the current setting, blue = where you are."""
    ROW_H = 78

    def __init__(self, master_app):
        super().__init__(master_app)                     # a child of the main window, over every screen
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.master_app = master_app
        self.row = 0
        self.col = 0
        self.hide()

    def rows(self):
        """(title, choices, current choice or -1, action(choice))"""
        m = self.master_app
        one = m.single_fs_active or len(m.players) == 1
        muted = [bool(getattr(o, 'desired_mute', True)) for o in m.overlays]
        if one:
            i = m.pad_target()
            sound = ("SOUND", ["On", "Mute"], 1 if not (0 <= i < len(muted)) or muted[i] else 0,
                     lambda c: m.mute_all() if c else m.mute_only(m.pad_target()))
        else:
            on = muted.count(False)
            sound = ("SOUND", ["Selected screen", "All", "Mute all"],
                     2 if on == 0 else 1 if on == len(muted) else 0,
                     lambda c: (lambda: m.mute_only(m.pad_target()), m.unmute_all, m.mute_all)[c]())
        return [
            ("LAYOUT", m.all_groups_labels, m.current_group_index, m.pad_switch_group),
            sound,
            ("SUBTITLES", ["On", "Off"], 0 if any(o.sub_state for o in m.overlays) else 1,
             lambda c: m.subs_all_off() if c else m.subs_all_on()),
            ("GUIDE", ["Auto", "Always"], 1 if m.epg_mode == 'locked' else 0,
             lambda c: m.toggle_epg() if (m.epg_mode == 'locked') != bool(c) else None),
            ("CLOCK  (full screen)", ["On", "Off"], 0 if m.show_clock else 1, lambda c: m.set_show_clock(c == 0)),
            ("CHANNELS", ["Channel list..."], -1, lambda c: m.open_picker()),
        ]

    def open(self):
        self.row = 0
        self.col = self.rows()[0][2]
        m = self.master_app
        self.resize(min(900, m.width() - 40), 64 + len(self.rows()) * self.ROW_H + 10)
        self.move((m.width() - self.width()) // 2, max(0, (m.height() - self.height()) // 2))
        self.show()
        self.raise_()
        self.update()

    def key(self, name):
        rows = self.rows()
        if name in ("up", "down"):
            self.row = (self.row + (-1 if name == "up" else 1)) % len(rows)
            self.col = max(0, rows[self.row][2])         # start on the current setting
        elif name in ("left", "right"):
            self.col = (self.col + (-1 if name == "left" else 1)) % len(rows[self.row][1])
        elif name == "a":
            if rows[self.row][0] == "CHANNELS":
                self.hide()
            rows[self.row][3](self.col)
            if self.isVisible():
                self.raise_()                            # a new layout's screens would cover it
        elif name in ("b", "back", "start"):
            self.hide()
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(15, 15, 20, 235))
        p.drawRoundedRect(self.rect(), 14, 14)
        f = QFont()
        f.setBold(True)
        f.setPixelSize(24)
        p.setFont(f)
        p.setPen(QColor(170, 170, 170))
        head = QRect(24, 10, self.width() - 48, 40)
        p.drawText(head, Qt.AlignLeft | Qt.AlignVCenter, "Menu")
        p.drawText(head, Qt.AlignRight | Qt.AlignVCenter, "A = select    B = close")
        for r, (title, choices, cur, _action) in enumerate(self.rows()):
            y = 58 + r * self.ROW_H
            f.setPixelSize(17)
            p.setFont(f)
            p.setPen(QColor(0x9A, 0xA4, 0xAE))
            p.drawText(QRect(24, y, self.width() - 48, 24), Qt.AlignLeft | Qt.AlignVCenter, title)
            f.setPixelSize(23)
            p.setFont(f)
            x = 20
            for c, label in enumerate(choices):
                box = QRect(x, y + 26, p.fontMetrics().horizontalAdvance(label) + 36, 42)
                focus = r == self.row and c == self.col
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(0x2A, 0x9B, 0xF0, 200) if focus else QColor(60, 60, 68, 220))
                p.drawRoundedRect(box, 8, 8)
                p.setPen(QColor(0xF7, 0xD0, 0x4F) if c == cur else QColor(235, 235, 235))
                p.drawText(box, Qt.AlignCenter, label)
                x += box.width() + 10


class PadToast(QWidget):
    """A short message at the bottom of the window ("Press B again to quit")."""
    def __init__(self, parent, text):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.text = text
        self.resize(460, 64)
        self.hide()

    def popup(self):
        w = self.parentWidget()
        self.move((w.width() - self.width()) // 2, w.height() - self.height() - 70)
        self.show()
        self.raise_()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(15, 15, 20, 235))
        p.drawRoundedRect(self.rect(), 14, 14)
        f = QFont()
        f.setBold(True)
        f.setPixelSize(28)
        p.setFont(f)
        p.setPen(QColor(255, 255, 255))
        p.drawText(self.rect(), Qt.AlignCenter, self.text)


class PadHighlight(QWidget):
    """Controller selection: a blue frame around the selected tile (a child of the main window, so it is
    drawn over the video by Qt itself). Fades away a few seconds after the last controller press."""
    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.hide()

    def paintEvent(self, event):
        from PySide6.QtGui import QPainter, QPen, QColor
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = 5
        p.setPen(QPen(QColor(0, 0, 0, 140), w + 4))
        p.drawRect(self.rect().adjusted(w // 2 + 2, w // 2 + 2, -(w // 2 + 2), -(w // 2 + 2)))
        p.setPen(QPen(QColor(0x2A, 0x9B, 0xF0), w))       # the TV apps' focus blue
        p.drawRect(self.rect().adjusted(w // 2 + 2, w // 2 + 2, -(w // 2 + 2), -(w // 2 + 2)))


class OverlayControls(QWidget):
    def __init__(self, master_app, target_widget, player, index):
        super().__init__(target_widget)
        self.master_app = master_app
        self.target_widget = target_widget
        self.player = player
        self.index = index
        
        make_child_overlay(self, target_widget, mouse=True)
        
        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 10, 0)
        
        btn_style = """
            QPushButton {
                background-color: rgba(30, 30, 30, 220);
                border-radius: 5px;
                color: white;
                font-size: 14px;
                font-weight: bold;
                padding: 5px 10px;
            }
            QPushButton:hover {
                background-color: rgba(70, 70, 70, 255);
                color: #00FF00;
            }
        """
        
        self.mute_btn = QPushButton("🔊 [ON]")
        self.mute_btn.setStyleSheet(btn_style)
        self.mute_btn.clicked.connect(self.toggle_mute)
        
        self.sub_btn = QPushButton("SUB [OFF]")
        self.sub_btn.setStyleSheet(btn_style)
        self.sub_btn.clicked.connect(self.toggle_subtitles)
        
        self.scr_btn = QPushButton("📸")
        self.scr_btn.setStyleSheet(btn_style)
        self.scr_btn.clicked.connect(self.take_screenshot)
            
        self.fs_btn = QPushButton("🗖")
        self.fs_btn.setStyleSheet(btn_style)
        self.fs_btn.clicked.connect(self.toggle_fullscreen)
        
        self.rand_btn = QPushButton("?")
        self.rand_btn.setStyleSheet(btn_style)
        self.rand_btn.clicked.connect(self.on_random_channel_clicked)
        
        self.prev_btn = QPushButton("<")
        self.prev_btn.setStyleSheet(btn_style)
        self.prev_btn.clicked.connect(self.on_prev_channel_clicked)
        
        self.next_btn = QPushButton(">")
        self.next_btn.setStyleSheet(btn_style)
        self.next_btn.clicked.connect(self.on_next_channel_clicked)
        
        self.menu_btn = QPushButton("☰ Menu")           # TV mode: the controller menu
        self.menu_btn.setStyleSheet(btn_style)
        self.menu_btn.clicked.connect(lambda: self.master_app.open_pad_menu())

        # Add channel dropdown
        self.channel_dropdown = QComboBox()
        self.channel_dropdown.wheelEvent = lambda event: event.ignore()
        self.channel_dropdown.setMaxVisibleItems(30)
        self.channel_dropdown.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.channel_dropdown.setMinimumContentsLength(12)   # can shrink to fit a small grid tile
        
        # Fix dropdown rendering behind the main window when "Always on Top" is active
        popup = self.channel_dropdown.view().window()
        popup.setWindowFlags(popup.windowFlags() | Qt.WindowStaysOnTopHint)
        
        self.channel_dropdown.setStyleSheet("""
            QComboBox {
                background-color: rgba(30, 30, 30, 220);
                color: white;
                border: 1px solid #555;
                padding: 5px 10px;
                border-radius: 5px;
                font-weight: bold;
                font-size: 14px;
            }
            QComboBox::drop-down {
                border-left: 1px solid #555;
            }
            QComboBox QAbstractItemView {
                background-color: rgba(60, 60, 60, 255);
                color: white;
                selection-background-color: rgba(100, 100, 100, 255);
            }
        """)
        
        self.channel_dropdown.setModel(self.master_app.channel_dropdown_model)
            
        current_streams = self.master_app.stream_groups[self.master_app.current_group_index]
        if self.index < len(current_streams):
            current_url = current_streams[self.index][1]
            row = self.master_app._channel_url_to_row.get(current_url)
            if row is not None:
                self.channel_dropdown.setCurrentIndex(row)
                    
        self.channel_dropdown.currentIndexChanged.connect(self.on_channel_dropdown_changed)
        
        layout.addWidget(self.mute_btn)
        layout.addWidget(self.sub_btn)
        layout.addWidget(self.scr_btn)
        layout.addWidget(self.fs_btn)
        layout.addWidget(self.rand_btn)
        layout.addWidget(self.channel_dropdown)
        layout.addWidget(self.prev_btn)
        layout.addWidget(self.next_btn)
        layout.addWidget(self.menu_btn)
        self.menu_btn.setVisible(os.environ.get("MTV_TV_MODE") == "1")
        if os.environ.get("MTV_TV_MODE") == "1":
            self.scr_btn.setVisible(False)       # TV: no use for a screenshot button
        
        # A child widget has no window opacity: fade with an opacity effect (windowOpacity() reads it)
        self.opacity_effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self.opacity_effect)
        self.anim = QPropertyAnimation(self.opacity_effect, b"opacity")
        self.anim.setDuration(250)
        self.anim.finished.connect(self._on_anim_finished)
        self.setWindowOpacity(0.0)
        
        self.hide_timer = QTimer(self)
        self.hide_timer.setInterval(1500)
        self.hide_timer.setSingleShot(True)
        self.hide_timer.timeout.connect(self.fade_out)
        
        self.sub_state = False
        self.sub_wanted = master_app.subs_wanted      # what the user chose; sub_state = what is showing now
        if not self.sub_wanted:
            player.video_set_spu(-1)

        # Auto-enable subtitles once the stream loads
        self.init_sub_timer = QTimer(self)
        self.init_sub_timer.timeout.connect(self._try_init_subs)
        QTimer.singleShot(3600, lambda: self.init_sub_timer.start(1000))
        self._sub_attempts = 0

    def detach_player(self):
        # Called before the player is released so no pending timer touches it
        self.init_sub_timer.stop()
        self.hide_timer.stop()
        self.player = None

    def _try_init_subs(self):
        if self.player is None or not self.sub_wanted:
            self.init_sub_timer.stop()
            return
        self._sub_attempts += 1
        tracks = self.player.video_get_spu_description() or []
        valid_tracks = [t[0] for t in tracks if t[0] != -1]
        if valid_tracks:
            self.set_subtitles(True)
            self.init_sub_timer.stop()
        elif self._sub_attempts > 10:
            self.init_sub_timer.stop()

    def toggle_mute(self):
        current_mute = self.player.audio_get_mute()
        if current_mute == -1:
            current_mute = 1
        is_muted = not current_mute
        self.set_mute_ui(is_muted)
        
        text = "MUTE" if is_muted else "VOL"
        if hasattr(self.master_app, 'mute_overlays') and self.index < len(self.master_app.mute_overlays):
            self.master_app.mute_overlays[self.index].show_icon(text)

    def set_mute_ui(self, muted):
        self.desired_mute = bool(muted)
        self.player.audio_set_mute(muted)
        self.mute_btn.setText(f"{'🔇' if muted else '🔊'} [{'OFF' if muted else 'ON'}]")

    def reapply_mute(self):
        # A mute set before the stream has started can be lost, so apply the
        # chosen state again every time this player starts playing
        if self.player is not None and hasattr(self, 'desired_mute'):
            self.player.audio_set_mute(self.desired_mute)

    def toggle_subtitles(self):
        self.sub_wanted = not self.sub_state
        self.set_subtitles(self.sub_wanted)
        self.master_app.flash_status([self.index], "SUB ON" if self.sub_state else "SUB OFF")

    def set_subtitles(self, state):
        if state:
            tracks = self.player.video_get_spu_description() or []
            for track in tracks:
                track_id = track[0]
                if track_id != -1:
                    self.player.video_set_spu(track_id)
                    self.sub_btn.setText(f"SUB [ON]")
                    self.sub_state = True
                    print(f"Player {self.index+1}: Subtitles ON track: {track_id}")
                    break
        else:
            self.player.video_set_spu(-1)
            self.sub_btn.setText(f"SUB [OFF]")
            self.sub_state = False
            print(f"Player {self.index+1}: Subtitles OFF")

    def check_sub_state(self):
        # Called after a delay to sync state
        if self.player is None:
            return
        current_sub_id = self.player.video_get_spu()
        if current_sub_id != -1:
            self.sub_state = True
            self.sub_btn.setText("SUB [ON]")
        else:
            self.sub_state = False
            self.sub_btn.setText("SUB [OFF]")

    def take_screenshot(self):
        self.master_app.take_screenshot_one(self.index)

    def toggle_fullscreen(self):
        self.master_app.toggle_single_fullscreen(self.index)
        
    def on_prev_channel_clicked(self):
        self.master_app.cycle_channel(self.index, -1)
        
    def on_next_channel_clicked(self):
        self.master_app.cycle_channel(self.index, 1)
        
    def on_random_channel_clicked(self):
        numbers = list(self.master_app.channels_by_number)
        if numbers:
            self.master_app.tune(self.index, random.choice(numbers))

    def windowOpacity(self):
        return self.opacity_effect.opacity()

    def setWindowOpacity(self, v):
        self.opacity_effect.setOpacity(v)

    def update_position(self):
        if not self.target_widget.isVisible() or self.target_widget.width() == 0:
            return
        
        rect = self.target_widget.geometry()
        # Never wider than its own screen (the channel name box shrinks; it used to run into the next tile)
        self.setMaximumWidth(rect.width())
        # Full screen has room: show the whole channel and programme name; in the grid the box may shrink
        fs = getattr(self.master_app, 'single_fs_active', False)
        self.channel_dropdown.setMinimumWidth(min(520, rect.width() // 3) if fs else 0)
        self.adjustSize()
        if self.width() > rect.width():
            self.resize(rect.width(), self.height())
        self.move((rect.width() - self.width()) // 2, rect.height() - self.height())

    def fade_in(self):
        self.hide_timer.stop()
        is_fading_in = self.anim.state() == QPropertyAnimation.Running and self.anim.endValue() == 1.0
        if self.isVisible() and (self.windowOpacity() >= 1.0 or is_fading_in):
            return
        
        self.channel_dropdown.setVisible(True)
        self.rand_btn.setVisible(len(self.master_app.players) == 1)
        self.prev_btn.setVisible(True)
        self.next_btn.setVisible(True)
        self.update_position()
        
        self.show()
        self.raise_()
        
        if self.windowOpacity() < 1.0 and not is_fading_in:
            self.anim.stop()
            self.anim.setStartValue(self.windowOpacity())
            self.anim.setEndValue(1.0)
            self.anim.start()

    def on_channel_dropdown_changed(self, index):
        if index >= 0:
            self.master_app.tune(self.index, self.channel_dropdown.itemData(index))

    def fade_out(self):
        if hasattr(self, 'channel_dropdown') and self.channel_dropdown.view().isVisible():
            self.hide_timer.start(2500)
            return
            
        is_fading_out = self.anim.state() == QPropertyAnimation.Running and self.anim.endValue() == 0.0
        if self.windowOpacity() > 0.0 and not is_fading_out:
            self.anim.stop()
            self.anim.setStartValue(self.windowOpacity())
            self.anim.setEndValue(0.0)
            self.anim.start()

    def _on_anim_finished(self):
        if self.windowOpacity() == 0.0:
            self.hide()

    def hide_instantly(self):
        self.anim.stop()
        self.hide_timer.stop()
        self.setWindowOpacity(0.0)
        self.anim.setEndValue(0.0)
        self.hide()

    def mouseDoubleClickEvent(self, event):
        self.toggle_fullscreen()
        super().mouseDoubleClickEvent(event)

from PySide6.QtGui import QPainter, QColor, QFont, QPen
from PySide6.QtCore import QRect, QSize, Qt

class SmoothProgressBar(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(24)
        self.start_ts = None
        self.stop_ts = None
        self.start_str = ""
        self.stop_str = ""
        self.is_fs = False
        self.update_timer = QTimer(self)
        self.update_timer.setInterval(1000)
        self.update_timer.timeout.connect(self.update)
        self.update_timer.start()

    def set_fullscreen(self, is_fs):
        self.is_fs = is_fs
        self.scale = GUIDE_FS_SCALE if is_fs else GUIDE_FONT_SCALE
        self.setFixedHeight(round((34 if is_fs else 24) * self.scale))
        self.update()

    def update_data(self, start_ts, stop_ts, start_str, stop_str):
        self.start_ts = start_ts
        self.stop_ts = stop_ts
        self.start_str = start_str
        self.stop_str = stop_str
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        
        rect = self.rect()
        bg_color = QColor(40, 40, 40, 255)
        painter.setBrush(bg_color)
        painter.setPen(Qt.NoPen)
        painter.drawRoundedRect(rect, rect.height()/2, rect.height()/2)
        
        if self.start_ts is None or self.stop_ts is None:
            painter.end()
            return
            
        now = int(true_time.now())       # the same clock as now / next and the full-screen clock
        total = self.stop_ts - self.start_ts
        elapsed = now - self.start_ts
        
        if total <= 0:
            painter.end()
            return
            
        progress_pct = max(0.0, min(1.0, elapsed / total))
        
        hue = max(0, min(120, int(120 - (progress_pct * 100 * 1.2))))
        fill_color = QColor.fromHsl(hue, int(255 * 0.9), int(255 * 0.45))
        painter.setBrush(fill_color)
        fill_rect = QRect(rect.x(), rect.y(), int(rect.width() * progress_pct), rect.height())
        painter.setClipRect(fill_rect)
        painter.drawRoundedRect(rect, rect.height()/2, rect.height()/2)
        painter.setClipping(False)
        
        painter.setPen(QPen(Qt.white))
        font = painter.font()
        font.setPointSizeF((14 if self.is_fs else 10) * min(1.6, getattr(self, 'scale', 1.0)))   # three texts share the bar
        font.setBold(True)
        painter.setFont(font)
        
        left_text = f"{self.start_str} - {self.stop_str}"
        margin = int(rect.height() / 2) + 2
        painter.drawText(rect.adjusted(margin, 0, 0, 0), Qt.AlignLeft | Qt.AlignVCenter, left_text)
        
        dur_hours = total // 3600
        dur_mins = (total % 3600) // 60
        if dur_hours > 0:
            dur_str = f"{dur_hours}h {dur_mins}m"
        else:
            dur_str = f"{dur_mins}m"
        pct_str = f"{progress_pct*100:.1f}%"
        center_text = f"{dur_str} ({pct_str})"
        painter.drawText(rect, Qt.AlignCenter, center_text)
        
        remaining = max(0, self.stop_ts - now)
        rem_hours = remaining // 3600
        rem_mins = (remaining % 3600) // 60
        rem_secs = remaining % 60
        if rem_hours > 0:
            right_text = f"{rem_hours}:{rem_mins:02d}:{rem_secs:02d}"
        else:
            right_text = f"{rem_mins:02d}:{rem_secs:02d}"
        painter.drawText(rect.adjusted(0, 0, -margin, 0), Qt.AlignRight | Qt.AlignVCenter, right_text)
        painter.end()

class GuideLabel(QLabel):
    """QLabel that, with set_elide(True), shows one line cut off with "..." instead of wrapping."""
    _elide = False

    def set_elide(self, on):
        self._elide = on
        self.setWordWrap(not on)
        self.updateGeometry()

    def minimumSizeHint(self):
        sz = super().minimumSizeHint()
        return QSize(0, self.fontMetrics().height()) if self._elide else sz

    def sizeHint(self):
        sz = super().sizeHint()
        return QSize(sz.width(), self.fontMetrics().height()) if self._elide else sz

    def hasHeightForWidth(self):
        return False if self._elide else super().hasHeightForWidth()

    def paintEvent(self, event):
        outline = getattr(self, "outline", False)   # clear guide background: dark outline keeps text readable
        if not self._elide and not outline:
            return super().paintEvent(event)
        p = QPainter(self)
        p.setFont(self.font())
        if self._elide:
            flags, text = Qt.AlignLeft | Qt.AlignVCenter, self.fontMetrics().elidedText(self.text(), Qt.ElideRight, self.width())
        else:
            flags, text = Qt.AlignLeft | Qt.AlignTop | Qt.TextWordWrap, self.text()
        r = self.rect()
        if outline:                              # text drawn 8 times in black around it: cheap, repaints only on change
            p.setPen(QColor(0, 0, 0, 230))
            for dx, dy in ((-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0), (-1, 1), (0, 1), (1, 1)):
                p.drawText(r.translated(dx, dy), flags, text)
            p.drawText(r.translated(2, 2), flags, text)
        p.setPen(self.palette().color(self.foregroundRole()))
        p.drawText(r, flags, text)
        p.end()


class EPGOverlay(QWidget):
    def __init__(self, master_app, target_widget, channel_name):
        super().__init__(target_widget)
        self.master_app = master_app
        self.target_widget = target_widget
        self.channel_name = channel_name
        
        make_child_overlay(self, target_widget)
        
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        
        self.bg_frame = QFrame(self)
        self.bg_frame.setObjectName("epgBg")
        self.bg_frame.setStyleSheet("""
            #epgBg {
                background-color: rgba(0, 0, 0, %d);
                border-radius: 8px;
                border: none;
            }
            QLabel {
                color: white;
                background: transparent;
                margin: 0px;
                padding: 0px;
                border: none;
            }
        """ % GUIDE_BG_ALPHA)
        self._bg_style = self.bg_frame.styleSheet()
        main_layout.addWidget(self.bg_frame)
        
        self.layout = QVBoxLayout(self.bg_frame)
        self.layout.setContentsMargins(10, 0, 10, 5)
        self.layout.setSpacing(0)
        
        self.progress_bar = SmoothProgressBar()
        
        self.now_label = GuideLabel("NOW: Fetching EPG...")
        self.now_label.setStyleSheet("font-weight: bold; font-size: 14px;")
        
        self.desc_label = GuideLabel("")
        self.desc_label.setStyleSheet("font-size: 12px; color: #dddddd;")
        self.desc_label.setWordWrap(True)
        
        self.next_label = GuideLabel("")
        self.next_label.setStyleSheet("font-size: 13px; color: #aaaaaa;")
        
        self.layout.addWidget(self.progress_bar)
        self.layout.addWidget(self.now_label)
        self.layout.addWidget(self.desc_label)
        self.layout.addWidget(self.next_label)
        
        self.setFixedWidth(380)
        self.hide()
        
        self.opacity_effect = QGraphicsOpacityEffect(self)
        if not UNDER_GAMESCOPE:         # gamescope: no fade, painted directly (see UNDER_GAMESCOPE)
            self.setGraphicsEffect(self.opacity_effect)
        self.opacity_effect.setOpacity(0.0)
        
        self.anim = QPropertyAnimation(self.opacity_effect, b"opacity")
        self.anim.setDuration(300)

    def windowOpacity(self):
        return self.opacity_effect.opacity()

    def _drop_effect_cache(self):
        eff = getattr(self, 'opacity_effect', None)
        if eff is not None:
            eff.setEnabled(False)
            eff.setEnabled(True)
        self.update()

    def resizeEvent(self, event):
        # The opacity effect keeps a picture of the guide at its old size; after a resize (grid <-> full screen, a
        # taller / shorter programme text) that stale picture showed clipped. Turning the effect off and on drops it.
        super().resizeEvent(event)
        self._drop_effect_cache()

    def moveEvent(self, event):
        # Moves too (full screen Up / Down shows the next screen, whose guide was last placed for the grid).
        super().moveEvent(event)
        self._drop_effect_cache()
        
    def update_fonts(self, is_single_fs):
        """Width and text sizes for grid / full screen. MTV_GUIDE_FONT_SCALE enlarges the text and
        MTV_GUIDE_COMPACT=1 leaves only the time bar and title in the grid (a Steam Deck: big enough to read without
        covering the pictures; full screen still shows everything). Restyles only when something changed."""
        s = GUIDE_FS_SCALE if is_single_fs else GUIDE_FONT_SCALE
        w = self.target_widget.width() if hasattr(self, 'target_widget') else 1920
        if is_single_fs:
            # Full screen: centred, ~77% of the width - clears the channel number on both sides
            width, sizes = max(200, min(w - 8, round(w * GUIDE_FS_WIDTH))), (25, 19, 19)
        elif STEAM_DECK:
            # Steam Deck grid: keep the width it had (its 2x guide text needs it)
            width, sizes = min(600, max(200, w - 8)), (15, 13, 13)
        else:
            width, sizes = min(600, max(200, min(w - 8, round(w * GUIDE_GRID_WIDTH)))), (15, 13, 13)
        key = (is_single_fs, width)
        if key == getattr(self, '_font_key', None):
            return False
        self._font_key = key
        self.setFixedWidth(width)
        now_px, desc_px, next_px = (round(x * s) for x in sizes)
        self.now_label.setStyleSheet(f"font-weight: bold; font-size: {now_px}px; color: white; border: none; padding: 0px; margin: 0px; background: transparent;")
        self.desc_label.setStyleSheet(f"font-size: {desc_px}px; color: #eeeeee; border: none; padding: 0px; margin: 0px; background: transparent;")
        self.progress_bar.set_fullscreen(is_single_fs)
        self.next_label.setStyleSheet(f"font-size: {next_px}px; color: #cccccc; border: none; padding: 0px; margin: 0px; background: transparent;")
        alpha = FS_GUIDE_BG_ALPHA if is_single_fs else GUIDE_BG_ALPHA
        self.bg_frame.setStyleSheet(self._bg_style.replace("rgba(0, 0, 0, %d)" % GUIDE_BG_ALPHA, "rgba(0, 0, 0, %d)" % alpha))
        for lab in (self.now_label, self.desc_label, self.next_label):
            lab.outline = alpha < 120
            lab.update()
        compact = GUIDE_COMPACT and not is_single_fs    # grid on a small screen: three single lines
        for lab in (self.now_label, self.desc_label, self.next_label):
            lab.set_elide(compact)
        return True

    def update_position(self):
        if not hasattr(self, 'target_widget') or not self.target_widget.isVisible() or self.target_widget.width() == 0:
            return
        is_fs = getattr(self.master_app, 'single_fs_active', False)
        rect = self.target_widget.geometry()
        if self.update_fonts(is_fs):
            self.layout.invalidate()
            h = self.layout.heightForWidth(self.width()) if self.layout.hasHeightForWidth() else self.layout.sizeHint().height()
            self.setFixedHeight(h)          # (resizeEvent drops the opacity effect's stale picture)
        # Clock on: sit below it (as the TV app does), the clock's line is the sync dot's line. Clock off: top.
        top = 0
        if self._under_clock(is_fs):
            scale = min(max(1.0, rect.height() / 360.0), 1.6)
            top = 8 + int(14 * scale) + 16 + GUIDE_UNDER_CLOCK_GAP
        self.move((rect.width() - self.width()) // 2, top)

    def _under_clock(self, is_fs):
        """True when the top-right clock is shown on this screen (full screen, or a 1x1 group)."""
        m = self.master_app
        if not getattr(m, 'show_clock', False):
            return False
        videos = getattr(m, 'videos', [])
        if is_fs:
            idx = getattr(m, 'single_fs_index', -1)
            return 0 <= idx < len(videos) and videos[idx] is self.target_widget
        return len(videos) == 1 and videos[0] is self.target_widget
        
    def hide_instantly(self):
        self.anim.stop()
        self.opacity_effect.setOpacity(0.0)
        self.hide()
        
    def update_data(self, data):
        if not data:
            if self.now_label.text() != "No EPG Data":
                self.now_label.setText("No EPG Data")
                self.desc_label.setText("")
                self.progress_bar.update_data(None, None, "", "")
                self.next_label.setText("")
                self.update_position()
            return
            
        new_now = f"{data.get('now_title', '')}"
        new_desc = data.get('desc', '')
        new_next = f"NEXT: {data.get('next_title')} ({data.get('next_time', '')})" if data.get('next_title') else ""
        
        needs_resize = False
        if self.now_label.text() != new_now:
            self.now_label.setText(new_now)
            needs_resize = True
        if self.desc_label.text() != new_desc:
            self.desc_label.setText(new_desc)
            needs_resize = True
        if self.next_label.text() != new_next:
            self.next_label.setText(new_next)
            needs_resize = True
            
        time_str = data.get('now_time', ' - ')
        parts = time_str.split(' - ')
        start_str = parts[0].strip() if len(parts) > 0 else ""
        stop_str = parts[1].strip() if len(parts) > 1 else ""
        
        self.progress_bar.update_data(data.get('start_ts'), data.get('stop_ts'), start_str, stop_str)
        
        if needs_resize:
            self.layout.invalidate()
            h = self.layout.heightForWidth(self.width()) if self.layout.hasHeightForWidth() else self.layout.sizeHint().height()
            self.setFixedHeight(h)
            self.update_position()
        
    def show_instantly(self):
        if not getattr(self.master_app, 'show_epg_overlays', True):
            return
            
        self.update_position()          # size and place it first, so its first frame isn't at the old size
        self.show()
        self.anim.stop()
        self.opacity_effect.setOpacity(1.0)
        self.raise_()

    def fade_in(self):
        if not getattr(self.master_app, 'show_epg_overlays', True):
            return
        if not self.target_widget.isVisible():
            return          # its screen is hidden (another one is full screen): don't show at the old grid spot
        is_fading_in = self.anim.state() == QPropertyAnimation.Running and self.anim.endValue() == 1.0
        if self.isVisible() and (self.windowOpacity() >= 1.0 or is_fading_in):
            return
            
        self.update_position()
        self.show()
        self.raise_()
        
        if UNDER_GAMESCOPE:
            self.anim.stop()
            self.opacity_effect.setOpacity(1.0)
            return
        if self.windowOpacity() < 1.0 and not is_fading_in:
            self.anim.stop()
            self.anim.setStartValue(self.windowOpacity())
            self.anim.setEndValue(1.0)
            self.anim.start()

    def fade_out(self):
        if UNDER_GAMESCOPE:
            self.anim.stop()
            self.opacity_effect.setOpacity(0.0)
            self.hide()
            return
        is_fading_out = self.anim.state() == QPropertyAnimation.Running and self.anim.endValue() == 0.0
        if self.windowOpacity() > 0.0 and not is_fading_out:
            self.anim.stop()
            self.anim.setStartValue(self.windowOpacity())
            self.anim.setEndValue(0.0)
            self.anim.start()

from PySide6.QtCore import QThread, Signal
from datetime import datetime

def _hhmm(ts):
    return datetime.fromtimestamp(ts).strftime('%H:%M')


def now_next(events_by_channel, now):
    """({channel: now / next details}, time of the next programme start or end) from events sorted by start."""
    parsed, change = {}, math.inf
    for cname, events in events_by_channel.items():
        now_event, next_event = None, None
        for i, e in enumerate(events):
            if e['start'] <= now < e['stop']:
                now_event = e
                next_event = events[i + 1] if i + 1 < len(events) else None
                change = min(change, e['stop'])
                break
            if e['start'] > now:
                next_event = e
                break
        if next_event and next_event['start'] > now:
            change = min(change, next_event['start'])
        d = {}
        if now_event:
            d.update(now_title=now_event.get('title', 'No Title'),
                     now_time=f"{_hhmm(now_event['start'])} - {_hhmm(now_event['stop'])}",
                     desc=now_event.get('subtitle', '') or now_event.get('description', ''),
                     start_ts=now_event['start'], stop_ts=now_event['stop'])
        if next_event:
            d.update(next_title=next_event.get('title', 'No Title'),
                     next_time=f"{_hhmm(next_event['start'])} - {_hhmm(next_event['stop'])}")
        if d:
            parsed[cname] = d
    return parsed, change


class EPGFetcher(QThread):
    """Downloads the guide every 30 s. The app itself moves "now" on to "next" the second a programme ends."""
    REFRESH_S = 30
    EVENTS = 2000          # soonest first: about 18 hours of 94 channels
    data_ready = Signal(object)

    def __init__(self, tvh_url):
        super().__init__()
        self.tvh_url = tvh_url
        self._stop_event = threading.Event()

    def stop(self):
        self._stop_event.set()

    def run(self):
        url = f"{self.tvh_url}/api/epg/events/grid"
        with requests.Session() as session:
            while not self._stop_event.is_set():
                try:
                    true_time.sync_if_stale()          # programme changes follow network time, like the clock
                    resp = session.get(url, params={"start": 0, "limit": self.EVENTS}, timeout=5)
                    resp.raise_for_status()
                    events = {}
                    for e in resp.json().get('entries', []):
                        if 'start' in e and 'stop' in e:
                            events.setdefault(e.get('channelName', ''), []).append(e)
                    for channel_events in events.values():
                        channel_events.sort(key=lambda e: e['start'])
                    if not self._stop_event.is_set():
                        self.data_ready.emit(events)
                except Exception as e:
                    if not self._stop_event.is_set():
                        print(f"EPG Fetch error: {e}")
                self._stop_event.wait(self.REFRESH_S)  # wakes immediately on stop


class MultiPlayerApp(QMainWindow):
    channels_loaded = Signal(object)      # from the background loader: {number: (name, url)}
    channels_waiting = Signal(str)        # ... or why there are none yet

    def __init__(self, config):
        super().__init__()
        self.setWindowTitle("multi-tv-player")
        self.setMinimumSize(640, 480)
        self.setContentsMargins(0, 0, 0, 0)
        
        # We apply this universally to KILL any default Qt margins or lines
        self.setStyleSheet("background-color: black; border: none;")

        self.central_widget = QWidget()
        self.central_widget.setStyleSheet("background-color: black; margin: 0px; padding: 0px; border: none;")
        self.setCentralWidget(self.central_widget)
        self.grid_layout = QGridLayout(self.central_widget)
        self.grid_layout.setContentsMargins(0, 0, 0, 0)
        self.grid_layout.setSpacing(0)

        self.is_fullscreen = False
        self.players = []
        self.videos = []
        self.overlays = []
        self.channel_overlays = []
        self.mute_overlays = []
        
        self.show_epg_overlays = True
        self.epg_mode = 'hover'
        self.epg_events = {}
        self.epg_data = {}
        self.epg_next_change = math.inf
        self.epg_overlays = []
        self._guides_always = False           # turned on by the user (Y / E / menu), not by themselves
        self.auto_guide_timer = QTimer(self)
        self.auto_guide_timer.setSingleShot(True)
        self.auto_guide_timer.timeout.connect(self._auto_guides_done)
        self.grid_rows = 2
        self.grid_cols = 2
        
        self.single_fs_active = False
        self.single_fs_index = -1

        self._inhibit_bus_name = None
        self._inhibit_iface = None
        self._start_keep_awake()

        self.config = config
        self.all_groups_labels = list(self.config['stream_groups'].keys())
        self.current_group_index = 0
        self._kept_channel = None             # see switch_group
        self.subs_wanted = True               # the last "all subtitles" on / off choice; new screens follow it

        # Shown while there is nothing to play (server not reachable, or a group without any known channel)
        self.status_label = QLabel(self.central_widget)
        self.status_label.setAlignment(Qt.AlignCenter)
        self.status_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.status_label.setStyleSheet("color: #dddddd; font-size: 28px; background: transparent;")
        self.status_label.hide()

        # The channel list sometimes comes back empty or short at start-up (seen on the Steam Machine), or the server
        # isn't up yet: then the window opens anyway and a background thread keeps trying.
        channels = fetch_channels(self.config['playlist_url'], timeout=3)      # short: the window waits for this one
        complete = bool(channels) and not self._missing_channels(channels)
        self._set_channels(channels if complete else {})
        self._load_stop = threading.Event()
        if not complete:
            # A window that gets its first OpenGL widget after it is shown is re-created by Qt: have one from the start
            from PySide6.QtOpenGLWidgets import QOpenGLWidget
            self._gl_placeholder = QOpenGLWidget(self.central_widget)
            self._gl_placeholder.setGeometry(0, 0, 1, 1)
            self.channels_loaded.connect(self._on_channels_loaded)
            self.channels_waiting.connect(self._show_status)
            threading.Thread(target=self._channel_loader, name="channels", daemon=True).start()

        # Set application palette to pure black just in case
        palette = self.palette()
        palette.setColor(self.backgroundRole(), Qt.black)
        self.setPalette(palette)

        # Background unloading: after watching one channel full screen for a while,
        # stop the hidden players so they stop using bandwidth, tuners, CPU and battery (default 5 minutes; 1 on a Steam Deck via run_steamos.sh).
        # Set background_unload_minutes in the config to change the delay (0 = never).
        # Full-screen clock (fades with the guide): the controller menu's choice, else show_clock in the config, else on
        self.show_clock = bool(load_settings().get('show_clock', self.config.get('show_clock', True)))
        self.bg_unload_delay_ms = int(float(self.config.get('background_unload_minutes', os.environ.get('MTV_BG_UNLOAD_MINUTES', 5))) * 60 * 1000)
        self.bg_unloaded = set()
        self.bg_unload_timer = QTimer(self)
        self.bg_unload_timer.setSingleShot(True)
        self.bg_unload_timer.timeout.connect(self._unload_background_players)

        # Warm pool: tiles dropped by a group switch keep playing (hidden, muted) for a
        # minute, so switching back to a group that uses them again is instant
        self.warm_pool = []
        self.warm_timer = QTimer(self)
        self.warm_timer.timeout.connect(self._expire_warm_pool)

        # Video: libmpv drawn inside Qt (mpv_backend.py). On Windows it needs libmpv-2.dll next to this file.
        from mpv_backend import MpvInstance
        self.instance = MpvInstance()
        self.setup_players(self.stream_groups[self.current_group_index])
        if not complete:
            self._show_status("Loading the channel list..." if channels else self._no_server_text())

        self.epg_fetcher = EPGFetcher(tvheadend_url(self.config))
        self.epg_fetcher.data_ready.connect(self.on_epg_events)
        self.epg_fetcher.start()

        # Shortcuts
        QShortcut(QKeySequence("M"), self, self.handle_mute_toggle, context=Qt.ApplicationShortcut)
        QShortcut(QKeySequence("S"), self, self.handle_sub_toggle, context=Qt.ApplicationShortcut)
        QShortcut(QKeySequence("E"), self, self.toggle_epg, context=Qt.ApplicationShortcut)
        for i in range(1, 10):
            QShortcut(QKeySequence(str(i)), self, lambda checked=False, idx=i-1: self.handle_number_shortcut(idx), context=Qt.ApplicationShortcut)
            
        QShortcut(QKeySequence("F11"), self, self.toggle_app_fullscreen, context=Qt.ApplicationShortcut)
        QShortcut(QKeySequence("F"), self, self.toggle_app_fullscreen, context=Qt.ApplicationShortcut)
        QShortcut(QKeySequence("0"), self, self.toggle_app_fullscreen, context=Qt.ApplicationShortcut)
        QShortcut(QKeySequence("Esc"), self, self.handle_escape, context=Qt.ApplicationShortcut)
        QShortcut(QKeySequence("*"), self, self.close, context=Qt.ApplicationShortcut)
        QShortcut(QKeySequence("Ctrl+W"), self, self.close, context=Qt.ApplicationShortcut)
        QShortcut(QKeySequence("Up"), self, self.unmute_all, context=Qt.ApplicationShortcut)
        QShortcut(QKeySequence("Down"), self, self.mute_all, context=Qt.ApplicationShortcut)
        
        QShortcut(QKeySequence("Left"), self, lambda: self.handle_arrow_cycle(-1), context=Qt.ApplicationShortcut)
        QShortcut(QKeySequence("Right"), self, lambda: self.handle_arrow_cycle(1), context=Qt.ApplicationShortcut)

        # Game controller (Linux / Steam Machine; see gamepad.py). D-pad picks a screen (its sound on),
        # A = full screen / back, B = back, D-pad in full screen = surf, X = subtitles, Y = guide,
        # LB / RB = channel group, Start = menu (sound, clock...), View = the screen's bottom bar (left/right + A).
        # B twice in the grid = quit (or Steam button -> Exit game).
        self.sync_badges = {}
        self.sync_timer = QTimer(self)
        self.sync_timer.setInterval(250)
        self.sync_timer.timeout.connect(self._sync_ui_tick)
        self.sync_timer.start()
        self.pad_sel = 0
        self.pad_hl = PadHighlight(self)
        self.pad_hl_timer = QTimer(self)
        self.pad_hl_timer.setSingleShot(True)
        self.pad_hl_timer.setInterval(int(os.environ.get("MTV_PAD_HIGHLIGHT_MS", "6000")))
        self.pad_hl_timer.timeout.connect(self.pad_hl.hide)
        try:
            from gamepad import start_gamepad
            self._gamepad = start_gamepad(self.on_gamepad)
        except Exception as e:
            print(f"Gamepad: not available ({e})")
            self._gamepad = None
            
        # Default main window size to 1080p instead of forcing borderless fullscreen
        self.resize(1920, 1080)

        # Hover checker (40ms = 25Hz, plenty responsive for hover fades)
        self.hover_timer = QTimer(self)
        self.hover_timer.setInterval(40)
        self.hover_timer.timeout.connect(self.check_hover)
        self.hover_timer.start()
        
        self.installEventFilter(self)

    # --- channel list ---
    def _missing_channels(self, channels):
        wanted = {n for g in self.config['stream_groups'].values() for n in g}
        return sorted(wanted - set(channels))

    def _set_channels(self, channels):
        self.channels_by_number = channels
        self._build_channel_dropdown_model()
        self.stream_groups_numbers = [[n for n in g if n in channels] for g in self.config['stream_groups'].values()]
        self.stream_groups = [[channels[n] for n in group] for group in self.stream_groups_numbers]
        self.original_stream_groups = [list(group) for group in self.stream_groups]

    def _no_server_text(self):
        parts = urlsplit(self.config['playlist_url'])      # (not the whole address: it can hold a password)
        return f"No channel list from {parts.hostname}{f':{parts.port}' if parts.port else ''}\nTrying again..."

    def _channel_loader(self):
        """Background thread: fetch the channel list until it arrives. Channels still missing after 4 tries are
        left out; an unreachable server is retried for as long as the player is open."""
        attempt = 1
        while not self._load_stop.wait(2 if attempt < 4 else 10):
            attempt += 1
            channels = fetch_channels(self.config['playlist_url'])
            if self._load_stop.is_set():
                return
            missing = self._missing_channels(channels)
            try:
                if channels and (not missing or attempt >= 4):
                    if missing:
                        print(f"Channels not in the server's list: {', '.join(missing)}")
                    self.channels_loaded.emit(channels)
                    return
                if not channels:
                    self.channels_waiting.emit(self._no_server_text())
            except RuntimeError:           # the window has gone
                return

    def _on_channels_loaded(self, channels):
        if self._load_stop.is_set():
            return
        print(f"Channel list: {len(channels)} channels")
        self._set_channels(channels)
        self.setup_players(self.stream_groups[self.current_group_index])
        self._refresh_now_next()

    def _show_status(self, text):
        """A message in the middle of the window while no screen is showing; '' hides it."""
        self.status_label.setText(text)
        self.status_label.setGeometry(self.central_widget.rect())
        self.status_label.setVisible(bool(text))

    def _apply_grid_subs(self):
        """MTV_GRID_SUBS=0: subtitles hidden on every screen while a grid of more than 4 is showing; the 1x1
        screen shows them (the SUB on/off choice is kept). MTV_GRID_DEINTERLACE=0: only the 1x1 screen is
        deinterlaced."""
        if GRID_SUBS and GRID_DEINTERLACE:
            return
        hide_grid = not self.single_fs_active and len(self.videos) > 4
        key = (hide_grid, self.single_fs_index if self.single_fs_active else None, len(self.players))
        if key == getattr(self, '_grid_subs_key', None):
            return
        self._grid_subs_key = key
        for i, pl in enumerate(self.players):
            if not GRID_SUBS and hasattr(pl, 'set_sub_hidden'):
                pl.set_sub_hidden(hide_grid)
            if not GRID_DEINTERLACE and hasattr(pl, 'set_deinterlace'):
                # small grid tiles hide the combing; 50 fps deinterlacing nearly doubled the Deck's CPU
                pl.set_deinterlace(self.single_fs_active and i == self.single_fs_index)

    def _sync_ui_tick(self):
        """Show each screen's catch-up (mpv backend) with a sync dot, like the TV apps."""
        self._epg_tick()
        self._apply_grid_subs()
        try:
            from mpv_backend import CATCHUP_TARGET_S
        except Exception:
            return
        live = set()
        for i, pl in enumerate(self.players):
            if not hasattr(pl, 'speed') or i >= len(self.videos):
                continue
            v = self.videos[i]
            live.add(id(v))
            b = self.sync_badges.get(id(v))
            if b is not None and not shiboken6.isValid(b):
                b = None                                   # deleted along with its old screen
            if b is None or b.target_widget is not v:
                b = self.sync_badges[id(v)] = SyncBadge(self, v)
            b.update_state(getattr(pl, 'behind', 0.0) or 0.0, pl.speed, CATCHUP_TARGET_S, self.single_fs_active)
        for k in [k for k in self.sync_badges if k not in live]:
            b = self.sync_badges.pop(k)
            if shiboken6.isValid(b):
                b.deleteLater()
        self._clock_tick()

    def _clock_tick(self):
        """Full-screen clock: on when one screen fills the window (full screen or a 1x1 group)."""
        if not getattr(self, 'show_clock', False):
            return
        if not hasattr(self, 'clock') or not shiboken6.isValid(self.clock):
            self.clock = ClockOverlay(self)                # (it lives on a screen, and goes if that screen does)
        idx = None
        if self.isVisible() and not self.isMinimized():
            if self.single_fs_active and 0 <= self.single_fs_index < len(self.videos):
                idx = self.single_fs_index
            elif len(self.videos) == 1:
                idx = 0
        # Shown and faded together with that screen's guide (glance at the time while checking what's on)
        guide = self.epg_overlays[idx] if idx is not None and idx < len(self.epg_overlays) else None
        opacity = guide.windowOpacity() if guide is not None and guide.isVisible() else 0.0
        if guide is not None and not getattr(guide, '_clock_linked', False):
            guide._clock_linked = True                     # follow its fade smoothly, not just every 250 ms
            guide.anim.valueChanged.connect(lambda _v: self._clock_tick())
        target = self.videos[idx] if idx is not None else None
        if target is not None and target.isVisible() and opacity > 0.01:
            self.clock.show_on(target, opacity)
        else:
            self.clock.hide()

    def pad_flash_guide(self):
        """Guide off: show the selected screen's guide for a few seconds, like hovering on the PC."""
        if getattr(self, 'epg_mode', 'locked') != 'hover' or not self.epg_overlays:
            return
        idx = self.single_fs_index if self.single_fs_active else min(self.pad_sel, len(self.epg_overlays) - 1)
        if not (0 <= idx < len(self.epg_overlays)):
            return
        new = self.epg_overlays[idx]
        old = getattr(self, 'pad_epg', None)
        if old is not None and old is not new:
            old.fade_out()
        self.pad_epg = new
        new.update_position()
        new.fade_in()
        if not hasattr(self, 'pad_epg_timer'):
            self.pad_epg_timer = QTimer(self)
            self.pad_epg_timer.setSingleShot(True)
            self.pad_epg_timer.setInterval(4000)
            self.pad_epg_timer.timeout.connect(self._pad_epg_done)
        self.pad_epg_timer.start()

    def _pad_epg_done(self):
        e, self.pad_epg = getattr(self, 'pad_epg', None), None
        if e is not None and getattr(self, 'epg_mode', 'locked') == 'hover':
            e.fade_out()

    def update_pad_highlight(self, show=False):
        """Put the controller frame on the selected tile (show=True: a press, so show it and restart the fade)."""
        hl = getattr(self, 'pad_hl', None)
        if hl is None:
            return
        if self.single_fs_active or len(self.videos) < 2:      # one channel showing: nothing to choose between
            hl.hide()
            return
        if not show and not hl.isVisible():
            return
        v = self.videos[min(self.pad_sel, len(self.videos) - 1)]
        hl.setGeometry(v.geometry())
        hl.raise_()
        hl.show()
        hl.update()
        self.pad_hl_timer.start()

    def _reposition_all_overlays(self):
        """The screens' overlays are their children and follow them by themselves. Left to place here: the
        controller frame (a child of the main window) and the floating control panel (a separate window)."""
        if not self.isVisible():
            return
        self.update_pad_highlight()
        if hasattr(self, 'controls_window'):
            self.controls_window.position_bottom_center()

    def check_hover(self):
        pos = QCursor.pos()
        now = time.time()
        
        # Track idle time
        if not hasattr(self, 'last_mouse_pos') or self.last_mouse_pos != pos:
            self.last_mouse_pos = pos
            self.last_mouse_move_time = now
            
        idle_time = now - getattr(self, 'last_mouse_move_time', now)
        mouse_is_idle = idle_time >= 1.6

        single_fs = getattr(self, 'single_fs_active', False)
        single_fs_idx = getattr(self, 'single_fs_index', -1)
        force_active = single_fs and now < getattr(self, 'force_show_overlays_until', 0)
        video_to_idx = {v: idx for idx, v in enumerate(self.videos)} if force_active else None

        all_overlays = list(self.overlays)
        if getattr(self, 'epg_mode', 'locked') == 'hover':
            all_overlays.extend(getattr(self, 'epg_overlays', []))
        for overlay in all_overlays:
            if overlay is getattr(self, 'pad_bar', None) or overlay is getattr(self, 'pad_epg', None):
                continue                       # opened with the controller: it closes itself
            target = overlay.target_widget
            if not target.isVisible():
                continue
                
            video_rect = target.rect()
            mapped_video_pos = target.mapFromGlobal(pos)
            
            # Add a 50px margin of error to swallow any Qt geometry desyncs after DWM transitions
            margin = 50
            over_video = (-margin <= mapped_video_pos.x() <= video_rect.width() + margin) and \
                         (-margin <= mapped_video_pos.y() <= video_rect.height() + margin)
            
            is_forced = force_active and video_to_idx.get(target, -1) == single_fs_idx
            if is_forced:
                over_video = True
                mouse_is_idle = False
            
            over_overlay = overlay.isVisible() and overlay.rect().contains(overlay.mapFromGlobal(pos))
            
            if over_video or over_overlay:
                # A pointer left resting on the bar must not keep it on screen for ever (OLED burn-in). In TV mode the
                # pointer is invisible, so there it gets no extra time.
                if mouse_is_idle and (not over_overlay or idle_time >= self.REST_ON_BAR_S or TV_MODE):
                    if overlay.windowOpacity() > 0 or overlay.isVisible():
                        overlay.fade_out()
                else:
                    overlay.fade_in()
            else:
                if overlay.windowOpacity() > 0 or overlay.isVisible():
                    overlay.fade_out()
                    
        # Check if mouse is hovering over the main application window
        mapped_main = self.mapFromGlobal(pos)
        over_main_window = self.rect().contains(mapped_main)
                    
        # Cursor hiding logic
        if os.environ.get("MTV_TV_MODE") == "1":
            return                                     # TV mode: never shown
        if mouse_is_idle and over_main_window:
            if not getattr(self, '_cursor_hidden', False):
                QApplication.setOverrideCursor(Qt.BlankCursor)
                self._cursor_hidden = True
        else:
            if getattr(self, '_cursor_hidden', False):
                QApplication.restoreOverrideCursor()
                self._cursor_hidden = False
                    
        # Fade controls window based on mouse activity
        if hasattr(self, 'controls_window'):
            controls = self.controls_window
            
            if single_fs:
                # Completely hide the global controls in single fullscreen
                if controls.opacity_effect.opacity() > 0 or controls.isVisible():
                    controls.fade_out()
            else:
                over_controls = controls.isVisible() and controls.rect().contains(controls.mapFromGlobal(pos))
                
                # Make the HUD disappear faster (0.5s) than the video controls
                hud_is_idle = idle_time >= 0.5
                
                if (hud_is_idle and not over_controls) or not over_main_window:
                    if controls.opacity_effect.opacity() > 0 or controls.isVisible():
                        controls.fade_out()
                elif over_main_window:
                    controls.fade_in()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.status_label.setGeometry(self.central_widget.rect())
        self._reposition_all_overlays()

    def moveEvent(self, event):
        super().moveEvent(event)
        if hasattr(self, 'controls_window'):
            self.controls_window.position_bottom_center()

    def showEvent(self, event):
        super().showEvent(event)
        import sys
        import os
        if sys.platform == 'win32':
            try:
                import ctypes
                from ctypes.wintypes import BOOL
                hwnd = int(self.winId())
                
                # 1. Force Windows DWM to use Dark Mode for the window frame (fixes white borders and titlebar)
                DWMWA_USE_IMMERSIVE_DARK_MODE = 20
                ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(BOOL(True)), ctypes.sizeof(BOOL))
                
                # Disable DWM window transitions/animations (fixes maximize/fullscreen animation delay)
                DWMWA_TRANSITIONS_FORCEDISABLE = 3
                ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_TRANSITIONS_FORCEDISABLE, ctypes.byref(BOOL(True)), ctypes.sizeof(BOOL))
                
                # 2. Force the window class background brush to black (fixes 1px white line when true fullscreen)
                GCLP_HBRBACKGROUND = -10
                BLACK_BRUSH = 4
                GetStockObject = ctypes.windll.gdi32.GetStockObject
                GetStockObject.restype = ctypes.c_void_p
                
                if ctypes.sizeof(ctypes.c_void_p) == 8:
                    SetClassLongPtr = ctypes.windll.user32.SetClassLongPtrW
                    SetClassLongPtr.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
                else:
                    SetClassLongPtr = ctypes.windll.user32.SetClassLongW
                    SetClassLongPtr.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
                    
                SetClassLongPtr(hwnd, GCLP_HBRBACKGROUND, GetStockObject(BLACK_BRUSH))

                # 3. Paint the (hidden) caption black too, so no light pixels can leak at the top edge
                from ctypes.wintypes import DWORD
                DWMWA_CAPTION_COLOR = 35
                caption = DWORD(0x00000000)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_CAPTION_COLOR, ctypes.byref(caption), ctypes.sizeof(caption))
                self._set_fullscreen_frame(self.isFullScreen())
            except Exception as e:
                print(f"Windows API hack failed: {e}")

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Wheel:
            delta = event.angleDelta().y() if hasattr(event, 'angleDelta') else 0
            if delta != 0:
                direction = 1 if delta < 0 else -1
                self.handle_arrow_cycle(direction)
                return True
                
        if event.type() == QEvent.MouseButtonRelease:
            if obj in self.videos:
                index = self.videos.index(obj)
                
                if getattr(self, 'single_fs_active', False):
                    # In single fullscreen, only the lower third toggles mute
                    pos_y = event.position().y() if hasattr(event, 'position') else event.pos().y()
                    if pos_y <= obj.height() * (2/3):
                        return super().eventFilter(obj, event)

                if event.button() == Qt.LeftButton:
                    if getattr(self, '_ignore_next_release', False):
                        self._ignore_next_release = False
                        return super().eventFilter(obj, event)

                    if STEAM_DECK and not getattr(self, 'single_fs_active', False) and len(self.videos) > 1:
                        self.pad_sel = index             # (see STEAM_DECK) tap = this screen full screen
                        self.toggle_single_fullscreen(index)
                        return super().eventFilter(obj, event)
                        
                    if hasattr(self, '_single_click_timer') and self._single_click_timer.isActive():
                        return super().eventFilter(obj, event)
                        
                    self._single_click_timer = QTimer(self)
                    self._single_click_timer.setSingleShot(True)
                    self._single_click_timer.timeout.connect(lambda idx=index: self.handle_single_click(idx, is_left_click=True))
                    self._single_click_timer.start(250)
                    
                elif event.button() == Qt.RightButton:
                    self.handle_single_click(index, is_left_click=False)
                
        elif event.type() == QEvent.MouseButtonDblClick and event.button() == Qt.LeftButton:
            self._ignore_next_release = True
            if hasattr(self, '_single_click_timer') and self._single_click_timer.isActive():
                self._single_click_timer.stop()
            if obj in self.videos:
                index = self.videos.index(obj)
                self.toggle_single_fullscreen(index)
        # Qt needs a bool: let the event carry on as normal (returning None printed a RuntimeWarning each time)
        return super().eventFilter(obj, event)

    def handle_arrow_cycle(self, direction):
        # Only tune channels if in 1x1 mode
        current_streams = self.stream_groups[self.current_group_index]
        if len(current_streams) == 1:
            self.cycle_channel(0, direction)
        else:
            # Grid mode: scroll/arrows navigate the grid indices
            if self.single_fs_active and self.single_fs_index >= 0:
                # Cycle fullscreen index instantly
                next_idx = self.single_fs_index + direction
                if 0 <= next_idx < len(self.players):
                    self.mute_only(next_idx)
                    if not (self.single_fs_active and self.single_fs_index == next_idx):
                        self.toggle_single_fullscreen(next_idx)
            else:
                # Cycle unmuted video focus in grid and jump to fullscreen
                unmuted_indices = [i for i, o in enumerate(self.overlays) if o.player.audio_get_mute() == 0]
                if unmuted_indices:
                    next_idx = unmuted_indices[0]
                    if 0 <= next_idx < len(self.players):
                        self.mute_only(next_idx)
                        self.toggle_single_fullscreen(next_idx)
                else:
                    self.mute_only(0)
                    self.toggle_single_fullscreen(0)

    def _sorted_channels(self):
        """[(number, (name, url))] in channel number order."""
        return sorted(self.channels_by_number.items(),
                      key=lambda item: int(item[0]) if str(item[0]).isdigit() else 999999)

    def tune(self, index, channel_num):
        """Switch screen `index` to a channel, and bring its number, guide and channel box up to date."""
        channel_num = str(channel_num)
        streams = self.stream_groups[self.current_group_index]
        if not (0 <= index < len(self.players) and index < len(streams)) or channel_num not in self.channels_by_number:
            return
        channel = self.channels_by_number[channel_num]
        try:
            player = self.players[index]
            player.set_media(self.create_media(channel[1]))
            player.play()
            streams[index] = channel

            self.epg_overlays[index].channel_name = channel[0]
            self.epg_overlays[index].update_data(self.epg_data.get(channel[0], {}))
            self.channel_overlays[index].real_channel_number = channel_num
            self.channel_overlays[index].show_number()

            dropdown = self.overlays[index].channel_dropdown
            dropdown.blockSignals(True)
            dropdown.setCurrentIndex(self._channel_num_to_row.get(channel_num, -1))
            dropdown.blockSignals(False)
        except Exception as e:
            print(f"Error switching channel: {e}")

    def cycle_channel(self, video_index, direction):
        streams = self.stream_groups[self.current_group_index]
        if video_index >= len(self.players) or video_index >= len(streams):
            return
        channels = self._sorted_channels()
        urls = [data[1] for _num, data in channels]
        if streams[video_index][1] in urls:
            i = urls.index(streams[video_index][1])
            self.tune(video_index, channels[(i + direction) % len(channels)][0])

    def handle_single_click(self, index, is_left_click=True):
        if index < len(self.overlays):
            unmuted_indices = [i for i, o in enumerate(self.overlays) if not o.player.audio_get_mute()]
            
            if is_left_click:
                # If the user clicked the ONLY unmuted video, toggle it off (mute it)
                if len(unmuted_indices) == 1 and unmuted_indices[0] == index:
                    self.overlays[index].toggle_mute()
                else:
                    for i, overlay in enumerate(self.overlays):
                        is_currently_muted = overlay.player.audio_get_mute()
                        if is_currently_muted == -1:
                            is_currently_muted = 1
                        if i == index:
                            if is_currently_muted:
                                overlay.toggle_mute()
                        else:
                            if not is_currently_muted:
                                overlay.toggle_mute()
                    self.fs_grid_direction_up = True
            else:
                self.overlays[index].toggle_mute()
                if not self.overlays[index].player.audio_get_mute():
                    # If we just unmuted it, set direction up
                    self.fs_grid_direction_up = True
                
            # Remember the last unmuted video if there is exactly 1 unmuted
            new_unmuted = [i for i, o in enumerate(self.overlays) if not o.player.audio_get_mute()]
            if len(new_unmuted) == 1:
                self.last_unmuted_index = new_unmuted[0]

    def update_window_state(self):
        app_fs = getattr(self, 'app_fs_active', False)
        want = bool(app_fs or self.single_fs_active)
        if want == getattr(self, '_in_fs', False):
            return
        self._in_fs = want
        if sys.platform == 'win32':
            self._win_fullscreen(want)
            return
        if want:
            self._was_maximized = self.isMaximized()
            self.showFullScreen()
        else:
            self.showNormal()
            if getattr(self, '_was_maximized', False):
                self.showMaximized()

    def _win_fullscreen(self, on):
        """Windows full screen without Qt's showFullScreen(). A window that exactly covers the monitor and is
        drawn with OpenGL (mpv) gets "exclusive" full screen from Windows: the monitor shows the video directly
        and the overlay windows (guide, numbers, bar, clock) disappear, with flicker as it switches. So: no
        title bar and a thin border whose colour is "none", with the window exactly the monitor's size, so the
        drawn (client) area is 1 px smaller than the screen and Windows keeps compositing (Qt's own fix)."""
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        hwnd = wintypes.HWND(int(self.winId()))
        GWL_STYLE = -16
        WS_CAPTION, WS_THICKFRAME, WS_BORDER = 0x00C00000, 0x00040000, 0x00800000
        SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x0004, 0x0010, 0x0020

        class WINDOWPLACEMENT(ctypes.Structure):
            _fields_ = [("length", wintypes.UINT), ("flags", wintypes.UINT), ("showCmd", wintypes.UINT),
                        ("ptMinPosition", wintypes.POINT), ("ptMaxPosition", wintypes.POINT),
                        ("rcNormalPosition", wintypes.RECT)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

        u.GetWindowLongW.restype = ctypes.c_long
        if on:
            wp = WINDOWPLACEMENT(); wp.length = ctypes.sizeof(wp)
            u.GetWindowPlacement(hwnd, ctypes.byref(wp))
            self._win_saved = (u.GetWindowLongW(hwnd, GWL_STYLE), wp)
            style = (self._win_saved[0] & ~(WS_CAPTION | WS_THICKFRAME)) | WS_BORDER
            u.SetWindowLongW(hwnd, GWL_STYLE, ctypes.c_long(style))
            mi = MONITORINFO(); mi.cbSize = ctypes.sizeof(mi)
            u.GetMonitorInfoW(u.MonitorFromWindow(hwnd, 2), ctypes.byref(mi))
            r = mi.rcMonitor
            u.SetWindowPos(hwnd, None, r.left, r.top, r.right - r.left, r.bottom - r.top,
                           SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
            self._set_fullscreen_frame(True)
        else:
            saved = getattr(self, '_win_saved', None)
            self._set_fullscreen_frame(False)
            if saved:
                style, wp = saved
                u.SetWindowLongW(hwnd, GWL_STYLE, ctypes.c_long(style))
                u.SetWindowPlacement(hwnd, ctypes.byref(wp))
                u.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0001 | 0x0002 | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        QTimer.singleShot(150, self._reposition_all_overlays)

    def _set_fullscreen_frame(self, is_fs):
        # Windows 11 keeps drawing its 1px DWM window border (light grey/white) and
        # rounded corners even when the window covers the whole screen, which shows up
        # as a white line along the top edge and in the top-left corner. Turn the
        # border and corner rounding off while fullscreen and restore them afterwards.
        if sys.platform != 'win32':
            return
        try:
            import ctypes
            from ctypes.wintypes import DWORD
            hwnd = int(self.winId())
            DWMWA_WINDOW_CORNER_PREFERENCE = 33
            DWMWA_BORDER_COLOR = 34
            DWMWCP_DEFAULT, DWMWCP_DONOTROUND = 0, 1
            DWMWA_COLOR_DEFAULT, DWMWA_COLOR_NONE = 0xFFFFFFFF, 0xFFFFFFFE
            attrs = (
                (DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_DONOTROUND if is_fs else DWMWCP_DEFAULT),
                (DWMWA_BORDER_COLOR, DWMWA_COLOR_NONE if is_fs else DWMWA_COLOR_DEFAULT),
            )
            for attr, val in attrs:
                v = DWORD(val)
                # Returns an error HRESULT on Windows 10 (attributes unsupported) - harmless
                ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), ctypes.sizeof(v))
        except Exception as e:
            print(f"DWM fullscreen frame fix failed: {e}")

    def toggle_app_fullscreen(self):
        app_fs = getattr(self, 'app_fs_active', False)
        single_fs = self.single_fs_active
        
        if not hasattr(self, 'fs_grid_direction_up'):
            self.fs_grid_direction_up = True
            
        unmuted = [i for i, o in enumerate(self.overlays) if not o.player.audio_get_mute()]
        has_single_unmuted = (len(unmuted) == 1)
        
        target_index = -1
        if has_single_unmuted:
            target_index = unmuted[0]
        elif len(unmuted) == 0 and hasattr(self, 'last_unmuted_index'):
            target_index = self.last_unmuted_index
            
        if not app_fs and not single_fs:
            # Max Window -> Full Screen Grid
            self.app_fs_active = True
            self.fs_grid_direction_up = True
            self.update_window_state()
            
        elif single_fs:
            # Full Screen 1 Vid -> Full Screen Grid
            self.toggle_single_fullscreen(self.single_fs_index)
            self.app_fs_active = True
            self.fs_grid_direction_up = False
            self.update_window_state()
            
        elif app_fs and not single_fs:
            # We are in Full Screen Grid. Check direction.
            if self.fs_grid_direction_up:
                # Full Screen Grid -> Full Screen 1 Vid
                if target_index != -1:
                    final_target = target_index
                else:
                    final_target = getattr(self, 'locked_audio_index', -1)
                    if final_target == -1:
                        final_target = getattr(self, 'last_single_fs_index', 0)
                        
                self.toggle_single_fullscreen(final_target)
                self.app_fs_active = True
                self.fs_grid_direction_up = False
            else:
                # Full Screen Grid -> Max Window
                self.app_fs_active = False
                self.fs_grid_direction_up = True
                self.update_window_state()

    QUIT_AGAIN_MS = 3000

    def pad_quit_press(self):
        """B with nothing left to go back from: the first press asks, a second one within 3 s quits."""
        if not hasattr(self, 'quit_toast'):
            self.quit_toast = PadToast(self, "Press B again to quit")
            self.quit_timer = QTimer(self)
            self.quit_timer.setSingleShot(True)
            self.quit_timer.setInterval(self.QUIT_AGAIN_MS)
            self.quit_timer.timeout.connect(self.quit_toast.hide)
        if self.quit_timer.isActive():
            print("Gamepad: B twice -> quit")
            self.close()
            return
        self.quit_toast.popup()
        self.quit_timer.start()

    def pad_target(self):
        """The screen the controller acts on: the full-screen one, else the selected one."""
        return self.single_fs_index if self.single_fs_active else min(self.pad_sel, len(self.overlays) - 1)

    def pad_switch_group(self, group_index, step=False):
        """Change layout with the controller. The selection stays on the same channel (see switch_group)."""
        if group_index == self.current_group_index:
            return
        self.pad_sel = self.switch_group(group_index, max(0, self.pad_target()), step)
        QTimer.singleShot(60, self._pad_highlight_moved)     # once the new layout has settled

    def _pad_highlight_moved(self):
        self.update_pad_highlight()
        menu = getattr(self, 'pad_menu', None)
        if menu is not None and menu.isVisible():
            menu.raise_()                                    # the frame stays behind the menu

    def set_show_clock(self, on):
        """Full-screen clock on / off from the menu: remembered, and the guide moves to suit."""
        self.show_clock = bool(on)
        save_setting('show_clock', self.show_clock)
        if not on and hasattr(self, 'clock') and shiboken6.isValid(self.clock):
            self.clock.hide()
        for o in self.epg_overlays:
            o.update_position()
        self.pad_flash_guide()                           # the clock shows with the guide: see the result now

    def open_picker(self, overlay=None):
        if overlay is None:
            idx = self.pad_target()
            if not (0 <= idx < len(self.overlays)):
                return
            overlay = self.overlays[idx]
        if not hasattr(self, 'picker'):
            self.picker = ChannelPicker(self)
        self.picker.open(overlay)

    def open_pad_menu(self):
        self.close_pad_bar()
        if not hasattr(self, 'pad_menu'):
            self.pad_menu = PadMenu(self)
        self.pad_menu.open()

    def on_gamepad(self, name):
        if name not in ("b", "stats") and hasattr(self, 'quit_timer') and self.quit_timer.isActive():
            self.quit_timer.stop()                       # any other button: not quitting after all
            self.quit_toast.hide()
        menu = getattr(self, 'pad_menu', None)
        if menu is not None and menu.isVisible() and name not in ("stats", "quit"):
            menu.key(name)
            return
        if (name in ("up", "down", "left", "right", "a") and not getattr(self, '_guides_dismissed', False)
                and os.environ.get("MTV_TV_MODE") == "1"):
            # Launch shows every guide; the first selection fades them all (like the PC after a click).
            # From then on the selected screen's guide shows for a few seconds; Y brings them all back.
            self._guides_dismissed = True
            if getattr(self, 'epg_mode', 'locked') == 'locked':
                self.epg_mode = 'hover'
                for o in self.epg_overlays:
                    o.fade_out()
        self._on_gamepad(name)
        if name not in ("stats", "x", "y", "start", "quit", "back") and getattr(self, "pad_bar", None) is None:
            # after the layout settles (full screen <-> grid), frame the selected tile
            QTimer.singleShot(60, lambda: self.update_pad_highlight(show=True))
            if name in ("up", "down", "left", "right", "a", "b", "lb", "rb"):
                QTimer.singleShot(80, self.pad_flash_guide)

    PAD_FOCUS_STYLE = "QPushButton { border: 3px solid #2A9BF0; background-color: rgba(42, 155, 240, 120); }"

    def _pad_bar_buttons(self):
        o = self.pad_bar
        return [b for b in (o.mute_btn, o.sub_btn, o.fs_btn, o.rand_btn, o.channel_dropdown, o.prev_btn, o.next_btn, o.menu_btn)
                if b.isVisible()]

    def _pad_bar_paint(self):
        btns = self._pad_bar_buttons()
        if not btns:
            return
        self.pad_bar_focus %= len(btns)
        for i, b in enumerate(btns):
            base = getattr(b, '_base_style', None)
            if base is None:
                base = b._base_style = b.styleSheet()
            focus = self.PAD_FOCUS_STYLE if isinstance(b, QPushButton) else self.PAD_FOCUS_STYLE.replace("QPushButton", "QComboBox")
            b.setStyleSheet(base + (focus if i == self.pad_bar_focus else ""))

    def open_pad_bar(self):
        """View button: show the selected screen's bottom bar; D-pad left/right picks a button, A presses it,
        B / View closes it (it also closes itself after 10 s untouched)."""
        idx = self.single_fs_index if self.single_fs_active else min(self.pad_sel, len(self.overlays) - 1)
        if idx < 0 or idx >= len(self.overlays):
            return
        self.pad_bar = self.overlays[idx]
        self.pad_bar_focus = 0
        self.pad_bar.fade_in()
        self.pad_bar.hide_timer.stop()
        self._pad_bar_paint()
        if not hasattr(self, 'pad_bar_timer'):
            self.pad_bar_timer = QTimer(self)
            self.pad_bar_timer.setSingleShot(True)
            self.pad_bar_timer.setInterval(10000)
            self.pad_bar_timer.timeout.connect(self.close_pad_bar)
        self.pad_bar_timer.start()

    def close_pad_bar(self):
        o = getattr(self, 'pad_bar', None)
        if o is None:
            return
        self.pad_bar = None
        for b in (o.mute_btn, o.sub_btn, o.fs_btn, o.rand_btn, o.channel_dropdown, o.prev_btn, o.next_btn, o.menu_btn):
            if getattr(b, '_base_style', None) is not None:
                b.setStyleSheet(b._base_style)
        o.fade_out()

    def _on_gamepad(self, name):
        picker = getattr(self, 'picker', None)
        if picker is not None and picker.isVisible() and name != "stats":
            picker.key(name)
            return
        if getattr(self, 'pad_bar', None) is not None and name not in ("stats", "quit"):
            self.pad_bar_timer.start()
            if name in ("left", "right"):
                self.pad_bar_focus += -1 if name == "left" else 1
                self._pad_bar_paint()
            elif name == "a":
                btns = self._pad_bar_buttons()
                target = btns[self.pad_bar_focus % len(btns)] if btns else None
                if isinstance(target, QComboBox):          # the channel box: open the controller channel list
                    o = self.pad_bar
                    self.close_pad_bar()
                    self.open_picker(o)
                    return
                if target is not None:
                    target.click()
                if self.pad_bar is not None:
                    QTimer.singleShot(100, lambda: (self.pad_bar and (self.pad_bar.fade_in(), self.pad_bar.update_position(), self._pad_bar_paint())))
            else:
                self.close_pad_bar()       # B / View closes; anything else closes and does its normal job
                if name not in ("b", "back"):
                    self._on_gamepad(name)
            return
        if name == "back":
            self.open_pad_bar()
            return
        if name == "quit":           # test pipe only
            print("Gamepad: quit")
            self.close()
            return
        if name == "stats":          # diagnostics (test pipe only)
            for i, pl in enumerate(self.players):
                if hasattr(pl, 'catchup_tick'):
                    print(f"stats {i+1}: frames={pl.frames_drawn} behind={pl.buffered() or -1:.2f}s pos={pl.mpv.time_pos or 0:.1f} dur={pl.mpv.demuxer_cache_duration or 0:.2f} "
                          f"speed={pl.speed:.2f} state={pl.get_state()}")
            return
        count = len(self.players)
        if count == 0 and name not in ("b", "y", "lb", "rb", "start"):
            return                       # nothing playing (yet): only quit, the menu and changing group
        if self.single_fs_active:
            # Up = next channel, down = previous, like a TV remote and the Live TV app on the Chromecast
            if name in ("down", "left"):
                self.handle_arrow_cycle(-1)
            elif name in ("up", "right"):
                self.handle_arrow_cycle(1)
            elif name in ("a", "b"):
                self.pad_sel = self.single_fs_index
                self.toggle_single_fullscreen(self.single_fs_index)
            if self.single_fs_active:
                self.pad_sel = self.single_fs_index
        else:
            n = self.grid_cols
            row, col = divmod(min(self.pad_sel, count - 1), n)
            rows = (count + n - 1) // n
            moved = True
            if name == "left":
                col = (col - 1) % min(n, count - row * n)      # the last row can be shorter
            elif name == "right":
                col = (col + 1) % min(n, count - row * n)
            elif name == "up":
                row = (row - 1) % rows
            elif name == "down":
                row = (row + 1) % rows
            else:
                moved = False
            if moved:
                self.pad_sel = min(row * n + col, count - 1)
                self._kept_channel = None
                self.mute_only(self.pad_sel)          # the selected screen is the one you hear
            elif name == "a":
                self.toggle_single_fullscreen(min(self.pad_sel, count - 1))
            elif name == "b":
                self.pad_quit_press()
        if name == "x":
            self.handle_sub_toggle()
        elif name == "y":
            self.toggle_epg()
        elif name in ("lb", "rb"):
            groups = len(self.stream_groups)
            self.pad_switch_group((self.current_group_index + (1 if name == "rb" else -1)) % groups, step=True)
        elif name == "start":
            self.open_pad_menu()

    def handle_escape(self):
        # Esc steps back one level: single channel -> grid, full-screen grid -> window
        if self.single_fs_active:
            self.toggle_single_fullscreen(self.single_fs_index)
        elif getattr(self, 'app_fs_active', False):
            self.app_fs_active = False
            self.fs_grid_direction_up = True
            self.update_window_state()

    def toggle_single_fullscreen(self, index):
        if not 0 <= index < len(self.videos):
            return
        self._kept_channel = None           # a new choice of channel
        if getattr(self, 'pad_hl', None) is not None:
            self.pad_hl.hide()          # controller frame: gone at once (it lingered through the switch)
        if not UNDER_GAMESCOPE:             # (see UNDER_GAMESCOPE)
            self.setUpdatesEnabled(False)
        try:
            self._switch_single_fullscreen(index)
        finally:
            if not UNDER_GAMESCOPE:
                self.setUpdatesEnabled(True)
        self._update_background_unload()

    def _switch_single_fullscreen(self, index):
        if self.single_fs_active and self.single_fs_index == index:
            # Restore grid
            for v in self.videos:
                v.show()
            self.single_fs_active = False
            self.single_fs_index = -1
            self.overlays[index].fs_btn.setText("🗖")
            for chan_overlay in getattr(self, 'channel_overlays', []):
                chan_overlay.show_number()
                
            self.update_window_state()
        else:
            # Go single fullscreen
            import time
            self.force_show_overlays_until = time.time() + 1.6
            for i, v in enumerate(self.videos):
                if i != index:
                    v.hide()
                    self.overlays[i].hide_instantly()
                    if i < len(getattr(self, 'epg_overlays', [])):
                        self.epg_overlays[i].hide_instantly()
                    if i < len(getattr(self, 'channel_overlays', [])):
                        self.channel_overlays[i].hide()
                    if i < len(getattr(self, 'mute_overlays', [])):
                        self.mute_overlays[i].hide()
                        self.mute_overlays[i].hide_timer.stop()
            self.videos[index].show()
            self.single_fs_active = True
            
            # Switch EPG to hover mode instantly
            if getattr(self, 'epg_mode', 'locked') == 'locked':
                self.epg_mode = 'hover'
                self._guides_always = False
                
            if index < len(getattr(self, 'epg_overlays', [])):
                self.epg_overlays[index].fade_in()
            
            if self.single_fs_index != -1 and self.single_fs_index != index:
                self.overlays[self.single_fs_index].fs_btn.setText("🗖")
                
            self.single_fs_index = index
            self.last_single_fs_index = index
            self.overlays[index].fs_btn.setText("🗖")
            
            # Automatically unmute this video and mute all others
            self.mute_only(index)
            
            if index < len(self.channel_overlays):
                self.channel_overlays[index].show_number()
                
            self.update_window_state()

    def _update_background_unload(self):
        if self.single_fs_active:
            # The channel now on screen must be playing; restart the countdown for the rest
            self._reload_player(self.single_fs_index)
            if self.bg_unload_delay_ms > 0:
                self.bg_unload_timer.start(self.bg_unload_delay_ms)
        else:
            # Back to the grid: bring every unloaded player back, slightly staggered
            self.bg_unload_timer.stop()
            step = 0 if fast_start() else 250
            for k, i in enumerate(sorted(self.bg_unloaded)):
                QTimer.singleShot(k * step, lambda i=i: self._reload_player(i))

    def _unload_background_players(self):
        if not self.single_fs_active:
            return
        newly = [i for i in range(len(self.players)) if i != self.single_fs_index and i not in self.bg_unloaded]
        for i in newly:
            self.players[i].stop()
            self.bg_unloaded.add(i)
        if newly:
            print(f"Unloaded {len(newly)} background players after {self.bg_unload_delay_ms // 60000} min on one channel")

    def _reload_player(self, i):
        if i not in self.bg_unloaded or i >= len(self.players):
            return
        self.bg_unloaded.discard(i)
        self.players[i].play()
        # Subtitle track selection is lost on stop, so re-enable it once the stream is back
        overlay = self.overlays[i]
        if overlay.sub_state and overlay.player is not None:
            overlay._sub_attempts = 0
            overlay.init_sub_timer.start(1000)

    def _build_channel_dropdown_model(self):
        self.channel_dropdown_model = QStandardItemModel(self)
        self._channel_url_to_row = {}
        self._channel_num_to_row = {}
        for row, (num, data) in enumerate(self._sorted_channels()):
            name, url = data
            num_str = str(num)
            item = QStandardItem(f"{num_str} - {name}")
            item.setData(num_str, Qt.UserRole)
            self.channel_dropdown_model.appendRow(item)
            self._channel_num_to_row[num_str] = row
            if url not in self._channel_url_to_row:
                self._channel_url_to_row[url] = row

    def _update_dropdown_epg_labels(self, epg_data):
        model = self.channel_dropdown_model
        for row in range(model.rowCount()):
            item = model.item(row)
            channel_num = item.data(Qt.UserRole)
            channel_data = self.channels_by_number.get(str(channel_num))
            if channel_data:
                channel_name = channel_data[0]
                now_title = epg_data.get(channel_name, {}).get('now_title', '')
                if now_title and now_title != "No Title":
                    new_text = f"{channel_num} - {channel_name} ({now_title})"
                else:
                    new_text = f"{channel_num} - {channel_name}"
                if item.text() != new_text:
                    item.setText(new_text)

    def on_epg_events(self, events):
        self.epg_events = events
        self._refresh_now_next()

    def _epg_tick(self):
        """4 times a second: the moment any programme starts or ends, update now / next."""
        if true_time.now() >= self.epg_next_change:
            self._refresh_now_next()

    def _refresh_now_next(self):
        self.epg_data, self.epg_next_change = now_next(self.epg_events, true_time.now())
        for overlay in self.epg_overlays:
            overlay.update_data(self.epg_data.get(overlay.channel_name, {}))
        for entry in self.warm_pool:
            epg = entry['tile'].epg
            epg.update_data(self.epg_data.get(epg.channel_name, {}))
        self._update_dropdown_epg_labels(self.epg_data)

        if self.epg_mode == 'locked':
            for o in self.epg_overlays:
                if o.target_widget.isVisible() and o.windowOpacity() == 0.0:
                    o.fade_in()

    def toggle_epg(self):
        self._guides_always = self.epg_mode != 'locked'
        if getattr(self, 'epg_mode', 'locked') == 'locked':
            self.epg_mode = 'hover'
            for o in self.epg_overlays: 
                o.hide_instantly()
        else:
            self.epg_mode = 'locked'
            for o in self.epg_overlays: 
                o.fade_in()

    def _release_players(self):
        # Overlays are detached first. mpv's drawing side belongs to each widget's OpenGL context, which Qt only
        # allows on this (GUI) thread: from a worker thread Qt aborts the program. The slow part, ending each mpv,
        # then runs in parallel so TVHeadend tuners and the process are released quickly.
        self.warm_timer.stop()
        players_to_release = list(self.players)
        self.players.clear()

        for entry in self.warm_pool:
            tile = entry['tile']
            tile.overlay.detach_player()
            tile.chan.detach_player()
            players_to_release.append(tile.player)
            self.grid_layout.removeWidget(tile.video)
            for w in (tile.video, tile.overlay, tile.epg, tile.chan, tile.mute):
                w.deleteLater()
        self.warm_pool.clear()

        for overlay in self.overlays:
            overlay.detach_player()
        for chan_overlay in self.channel_overlays:
            chan_overlay.detach_player()

        for p in players_to_release:
            try:
                p.stop()
                p.detach_widget()
            except Exception as e:
                print(f"Error stopping player: {e}")

        def _release(p):
            try:
                p.release()
            except Exception as e:
                print(f"Error releasing player: {e}")

        if players_to_release:
            with ThreadPoolExecutor(max_workers=len(players_to_release)) as pool:
                list(pool.map(_release, players_to_release))

    def _start_keep_awake(self):
        """Prevent the display from dimming or sleeping while live TV is open."""
        if sys.platform == 'win32':
            try:
                import ctypes
                # ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001 | 0x00000002)
            except Exception as e:
                print(f"Keep-awake (Windows) failed: {e}")
        elif sys.platform.startswith('linux'):
            try:
                from PySide6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage
                bus_name = "mtv_inhibit"
                bus = QDBusConnection.connectToBus(QDBusConnection.SessionBus, bus_name)
                if bus.isConnected():
                    iface = QDBusInterface(
                        "org.freedesktop.ScreenSaver",
                        "/org/freedesktop/ScreenSaver",
                        "org.freedesktop.ScreenSaver",
                        bus,
                    )
                    if iface.isValid():
                        reply = iface.call("Inhibit", "Multi TV Player", "Playing live TV")
                        if reply.type() == QDBusMessage.ReplyMessage and reply.arguments():
                            self._inhibit_bus_name = bus_name
                            self._inhibit_iface = iface
                            print(f"Keep-awake: org.freedesktop.ScreenSaver inhibited (cookie {reply.arguments()[0]})")
                        else:
                            print(f"Keep-awake: ScreenSaver.Inhibit failed: {reply.errorMessage()}")
                            QDBusConnection.disconnectFromBus(bus_name)
                    else:
                        QDBusConnection.disconnectFromBus(bus_name)
            except Exception as e:
                print(f"Keep-awake (D-Bus) failed: {e}")

    def _stop_keep_awake(self):
        if sys.platform == 'win32':
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)  # ES_CONTINUOUS
            except Exception:
                pass
        elif self._inhibit_bus_name:
            try:
                from PySide6.QtDBus import QDBusConnection
                self._inhibit_iface = None
                QDBusConnection.disconnectFromBus(self._inhibit_bus_name)
            except Exception:
                pass
            self._inhibit_bus_name = None

    def closeEvent(self, event):
        self._stop_keep_awake()
        self._load_stop.set()
        self.sync_timer.stop()
        self.epg_fetcher.stop()
        # Stop timers and hide all top-level overlays before hiding the main
        # window so nothing lingers on screen while the players shut down.
        self.hover_timer.stop()
        self.bg_unload_timer.stop()
        self.warm_timer.stop()
        if hasattr(self, 'load_timer'):
            self.load_timer.stop()
        for o in self.overlays:
            o.hide_instantly()
        for o in self.epg_overlays:
            o.hide_instantly()
        for o in (*self.channel_overlays, *self.mute_overlays):
            o.hide_timer.stop()
            o.anim_group.stop()
            o.hide()
        if hasattr(self, 'controls_window'):
            self.controls_window.hide()
        for w in QApplication.topLevelWidgets():
            if w is not self:
                w.hide()
        self.hide()
        self._release_players()
        self.epg_fetcher.wait(8000)       # longer than its request timeout: Qt aborts if a running thread is deleted
        try:
            self.instance.release()
        except Exception as e:
            print(f"Error releasing the player instance: {e}")
        super().closeEvent(event)

    def create_media(self, channel_url):
        return self.instance.media_new(channel_url)

    WARM_POOL_SECONDS = 60
    REST_ON_BAR_S = 5          # a still mouse on a screen's bar or guide: hide it after this long

    def _tile(self, i):
        from types import SimpleNamespace
        return SimpleNamespace(player=self.players[i], video=self.videos[i], overlay=self.overlays[i],
                               epg=self.epg_overlays[i], chan=self.channel_overlays[i], mute=self.mute_overlays[i])

    def _create_tile(self, i, name, url):
        from types import SimpleNamespace
        player = self.instance.media_player_new()
        player.set_media(self.create_media(url))

        from mpv_backend import MpvVideoWidget
        video_widget = MpvVideoWidget(self)              # mpv draws into this (OpenGL)
        video_widget.setStyleSheet("background-color: black; border: none;")
        self.grid_layout.addWidget(video_widget, i // self.grid_cols, i % self.grid_cols)
        # Clicks, double clicks, wheel and resizes on the video
        video_widget.installEventFilter(self)
        video_widget.attach(player)
        
        overlay = OverlayControls(self, video_widget, player, i)
        
        epg_overlay = EPGOverlay(self, video_widget, name)
        if hasattr(self, 'epg_data') and name in self.epg_data:
            epg_overlay.update_data(self.epg_data[name])
        
        channel_number = next((n for n, data in self.channels_by_number.items() if data[1] == url), "")
        
        # User requested hardcoded display overrides for the first 6 channels
        # Grid Top Row: 24, 109, 63
        # Grid Second Row: 87, 18, 247
        override_numbers = ["24", "109", "63", "87", "18", "247"]
        initial_override = None
        if not fast_start() and i < len(override_numbers):
            initial_override = override_numbers[i]
            
        chan_overlay = ChannelOverlay(self, video_widget, channel_number, initial_override)
        chan_overlay.attach_player(player)
        
        mute_overlay = MuteOverlay(self, video_widget)
        
        # Everything starts muted; click a channel (or press its number) to hear it
        should_mute = True
        overlay.set_mute_ui(should_mute)
        chan_overlay.playing_signal.connect(overlay.reapply_mute)
        
        QTimer.singleShot(1000, overlay.check_sub_state)
        return SimpleNamespace(player=player, video=video_widget, overlay=overlay,
                               epg=epg_overlay, chan=chan_overlay, mute=mute_overlay)

    def _hide_tile_overlays(self, tile):
        tile.overlay.hide_instantly()
        tile.epg.hide_instantly()
        for o in (tile.chan, tile.mute):
            o.hide_timer.stop()
            o.anim_group.stop()
            o.hide()

    def _destroy_tile(self, tile):
        tile.overlay.detach_player()
        tile.chan.detach_player()
        try:
            tile.player.stop()
            tile.player.release()
        except Exception as e:
            print(f"Error releasing player: {e}")
        self.grid_layout.removeWidget(tile.video)
        for w in (tile.video, tile.overlay, tile.epg, tile.chan, tile.mute):
            w.deleteLater()

    def _park_tile(self, tile, stream):
        # Keep a dropped tile playing (hidden + muted) so switching back is instant
        import time
        self.grid_layout.removeWidget(tile.video)
        tile.video.hide()
        self._hide_tile_overlays(tile)
        tile.overlay.set_mute_ui(True)
        self.warm_pool.append({'url': stream[1], 'tile': tile, 'expires': time.time() + self.WARM_POOL_SECONDS})
        if not self.warm_timer.isActive():
            self.warm_timer.start(5000)

    def _expire_warm_pool(self):
        import time
        now = time.time()
        for entry in [e for e in self.warm_pool if e['expires'] <= now]:
            self.warm_pool.remove(entry)
            self._destroy_tile(entry['tile'])
        if not self.warm_pool:
            self.warm_timer.stop()

    def setup_players(self, streams, old_streams=None):
        # Tiles (player + video + overlays) already showing a channel the new group
        # needs are reused and just moved, so those streams don't reload.
        old_tiles = [self._tile(i) for i in range(len(self.players))]
        old_streams = list(old_streams or [])
        cold = set(self.bg_unloaded)                        # stopped by background unloading
        not_started = set(getattr(self, 'load_queue', []))  # still waiting in the staggered load
        self.bg_unload_timer.stop()
        self.bg_unloaded.clear()
        if hasattr(self, 'load_timer'):
            self.load_timer.stop()
        self.load_queue = []

        # Match each slot of the new group to an existing tile: current grid first, then warm pool
        unused = list(range(len(old_tiles)))
        sources = []
        for name, url in streams:
            src = None
            for i in unused:
                if i < len(old_streams) and old_streams[i][1] == url:
                    src = ('grid', i)
                    unused.remove(i)
                    break
            if src is None:
                for entry in self.warm_pool:
                    if entry['url'] == url:
                        src = ('pool', entry)
                        self.warm_pool.remove(entry)
                        break
            sources.append(src)

        # Old tiles the new group doesn't use: keep playing ones warm for a minute, free the rest
        for i in unused:
            if i < len(old_streams) and i not in cold and i not in not_started:
                self._park_tile(old_tiles[i], old_streams[i])
            else:
                self._destroy_tile(old_tiles[i])

        for video in self.videos:
            self.grid_layout.removeWidget(video)
        self.players, self.videos, self.overlays = [], [], []
        self.channel_overlays, self.mute_overlays, self.epg_overlays = [], [], []

        self.single_fs_active = False
        self.single_fs_index = -1

        num_streams = len(streams)
        if num_streams == 1:
            self.grid_rows, self.grid_cols = 1, 1
        elif num_streams <= 4:
            self.grid_rows, self.grid_cols = 2, 2
        else:
            self.grid_rows, self.grid_cols = 3, 3

        new_indices = []   # tiles that still need play() through the staggered load
        reused = []
        remap = {}         # old grid index -> new grid index
        for j, ((name, url), src) in enumerate(zip(streams, sources)):
            if src is None:
                tile = self._create_tile(j, name, url)
                new_indices.append(j)
            else:
                if src[0] == 'grid':
                    i = src[1]
                    tile = old_tiles[i]
                    remap[i] = j
                    if i in not_started:
                        new_indices.append(j)
                    elif i in cold:
                        tile.player.play()
                        if tile.overlay.sub_state:
                            tile.overlay._sub_attempts = 0
                            tile.overlay.init_sub_timer.start(1000)
                else:
                    tile = src[1]['tile']
                reused.append(tile)
            tile.overlay.index = j
            self.players.append(tile.player)
            self.videos.append(tile.video)
            self.overlays.append(tile.overlay)
            self.epg_overlays.append(tile.epg)
            self.channel_overlays.append(tile.chan)
            self.mute_overlays.append(tile.mute)
            if src is not None:  # new tiles were added to the grid in _create_tile
                self.grid_layout.addWidget(tile.video, j // self.grid_cols, j % self.grid_cols)
            tile.video.show()

        # Keep remembered positions pointing at the same tiles
        if getattr(self, 'last_unmuted_index', None) is not None:
            if self.last_unmuted_index in remap:
                self.last_unmuted_index = remap[self.last_unmuted_index]
            else:
                del self.last_unmuted_index
        self.last_single_fs_index = remap.get(getattr(self, 'last_single_fs_index', 0), 0)

        # Reused tiles: flash their channel numbers and restore locked EPG overlays
        for tile in reused:
            tile.chan.show_number()
            if getattr(self, 'epg_mode', 'hover') == 'locked' and tile.epg.windowOpacity() == 0.0:
                tile.epg.fade_in()

        if new_indices:
            self.epg_mode = 'hover'
            # Staggered loading
            load_order_1_based = [5, 1, 3, 2, 4, 6, 7, 8, 9]
            self.load_queue = [x - 1 for x in load_order_1_based if (x - 1) in new_indices]
            self.load_queue += [j for j in new_indices if j not in self.load_queue]

            if not hasattr(self, 'load_timer'):
                self.load_timer = QTimer(self)
                self.load_timer.timeout.connect(self._load_next_stream)

            if fast_start():
                self.load_timer.setInterval(0)
            else:
                self.load_timer.setInterval(1000)

            # Start the first stream immediately, and the timer will handle the rest
            self._load_next_stream()
            self.load_timer.start()

        if self.players:
            self._show_status("")
        elif self.channels_by_number:
            self._show_status("None of this group's channels are in the server's channel list")

        if hasattr(self, 'controls_window'):
            self.controls_window.raise_()

    def _load_next_stream(self):
        if not hasattr(self, 'load_queue') or not self.load_queue:
            if hasattr(self, 'load_timer'):
                self.load_timer.stop()
            return
            
        idx = self.load_queue.pop(0)
        is_fastboot = fast_start()
        delay = 0 if is_fastboot else 3600
        
        if idx < len(self.players) and idx < len(self.channel_overlays):
            self.players[idx].play()
            if getattr(self, 'epg_mode', 'locked') == 'locked' and idx < len(getattr(self, 'epg_overlays', [])):
                if self.epg_overlays[idx].windowOpacity() == 0.0:
                    QTimer.singleShot(delay, self.epg_overlays[idx].show_instantly)
            
            if not self.load_queue:
                QTimer.singleShot(delay, self._auto_lock_epg)

    AUTO_GUIDE_S = 10          # TV mode: guides that came up by themselves go again after this long

    def _auto_guides_done(self):
        """TV mode: nobody asked for these guides (launch, or a group with new screens), so don't leave them on an
        OLED TV for hours. Turned on with Y or the menu ("Always") they stay."""
        if self.epg_mode == 'locked' and not self._guides_always:
            self._guides_dismissed = True
            self.epg_mode = 'hover'
            for o in self.epg_overlays:
                o.fade_out()

    def _auto_lock_epg(self):
        if TV_MODE:
            self.auto_guide_timer.start(self.AUTO_GUIDE_S * 1000)
        if getattr(self, 'epg_mode', 'hover') != 'locked':
            self.epg_mode = 'locked'
            for o in getattr(self, 'epg_overlays', []):
                if o.windowOpacity() == 0.0:
                    o.show_instantly()

    def showFullScreenOnMonitor(self, monitor_index):
        # Kept for reference, but we default to 1080p normal window now
        monitors = get_monitors()
        if monitor_index >= len(monitors):
            monitor_index = 0

        mon = monitors[monitor_index]
        self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.setGeometry(mon.x, mon.y, mon.width, mon.height)
        self.show()
        self.showFullScreen()

    def _same_size_group(self, group_index, url, step):
        """With several groups of one size ("2x2", "2x2 BBC"): the one that has the selected channel. Asking for the
        first one ("2x2") finds it; stepping with LB / RB (`step`) finds it from any of them. Asked for from the group
        that has it, the other one opens, so every group can still be reached."""
        def size(label):
            found = re.match(r'\d+x\d+\b', label)
            return found.group() if found else None
        groups = self.original_stream_groups
        same = [g for g, label in enumerate(self.all_groups_labels)
                if size(label) and size(label) == size(self.all_groups_labels[group_index])]
        has_it = [g for g in same if url in [u for _name, u in groups[g]]]
        if has_it and group_index not in has_it and self.current_group_index not in has_it \
                and (step or group_index == same[0]):
            return has_it[0]
        return group_index

    def switch_group(self, group_index, selected=None, step=False):
        """Show another group and stay on the same channel. `selected`: the controller's screen; with the mouse or
        keyboard it is the full-screen one, else the only one with sound. A group without that channel falls back
        to its first screen, but the channel is remembered and picked up again by the next group that has it.
        Returns the index of the selected screen."""
        if not 0 <= group_index < len(self.stream_groups) or group_index == self.current_group_index:
            return selected or 0
        old_streams = self.stream_groups[self.current_group_index]
        audible = [i for i, p in enumerate(self.players) if not p.audio_get_mute()]
        pad = selected is not None
        if not pad:
            selected = self.single_fs_index if self.single_fs_active else audible[0] if len(audible) == 1 else None

        stream, sound = None, len(audible) == 1
        kept, self._kept_channel = self._kept_channel, None
        if kept and old_streams and old_streams[0][1] == kept['shown'] and (selected == 0 if pad else not audible):
            stream = kept['stream']                          # still on the stand-in screen: back to the real choice
            sound = sound if pad else kept['sound']
        elif selected is not None and 0 <= selected < len(old_streams):
            stream = old_streams[selected]

        if stream is not None and self.all_groups_labels[group_index] != '1x1':
            group_index = self._same_size_group(group_index, stream[1], step)
        self.current_group_index = group_index
        print(f"Switched to group {group_index}")
        streams = list(self.original_stream_groups[group_index])
        if self.all_groups_labels[group_index] == '1x1' and (stream or old_streams):
            streams = [stream or old_streams[0]]             # 1x1 shows the selected channel (else the first screen)
        self.stream_groups[group_index] = streams
        self.setup_players(streams, old_streams)

        urls = [url for _name, url in streams]
        found = stream is not None and stream[1] in urls
        new = urls.index(stream[1]) if found else 0
        if stream is not None and not found:
            self._kept_channel = {'stream': stream, 'sound': sound, 'shown': urls[0] if urls else None}
        if sound and self.players and (found or pad):
            self.mute_only(new)                              # the selected screen is the one you hear
        QTimer.singleShot(1000, self._restore_subs)
        return new

    # --- Global Actions ---
    def handle_mute_toggle(self):
        if not self.players: return
        any_unmuted = any(not p.audio_get_mute() for p in self.players)
        if any_unmuted:
            self.mute_all()
        else:
            self.unmute_all()
        self.flash_status(self._visible_tiles(), "MUTE" if any_unmuted else "VOL")

    def handle_sub_toggle(self):
        if not self.players: return
        any_subs_on = any(o.sub_state for o in self.overlays)
        if any_subs_on:
            self.subs_all_off()
        else:
            self.subs_all_on()
        self.flash_status(self._visible_tiles(), "SUB OFF" if any_subs_on else "SUB ON")

    def _visible_tiles(self):
        if self.single_fs_active:
            return [self.single_fs_index]
        return list(range(len(self.videos)))

    def flash_status(self, indexes, text):
        """Show "MUTE" / "VOL" / "SUB ON" / "SUB OFF" for a few seconds in the top-left of these screens."""
        for i in indexes:
            if 0 <= i < len(getattr(self, 'mute_overlays', [])):
                self.mute_overlays[i].show_icon(text)

    def handle_number_shortcut(self, idx):
        if idx >= len(self.players):
            return
            
        if self.single_fs_active and self.single_fs_index == idx:
            # User pressed the same number while in fullscreen. Toggle back to grid.
            self.toggle_single_fullscreen(idx)
        else:
            # User pressed a new number. Solo the audio and isolate the video.
            self.mute_only(idx)
            # If it's not already the active fullscreen, trigger it
            if not (self.single_fs_active and self.single_fs_index == idx):
                self.toggle_single_fullscreen(idx)

    def mute_only(self, index):
        if index >= len(self.overlays): return
        for i, overlay in enumerate(self.overlays):
            overlay.set_mute_ui(i != index)

    def unmute_all(self):
        for overlay in self.overlays:
            overlay.set_mute_ui(False)

    def mute_all(self):
        for overlay in self.overlays:
            overlay.set_mute_ui(True)

    def subs_all_on(self):
        self._subs_all(True)

    def subs_all_off(self):
        self._subs_all(False)

    def _subs_all(self, on):
        self.subs_wanted = on
        for overlay in self.overlays + [entry['tile'].overlay for entry in self.warm_pool]:
            overlay.sub_wanted = on
            overlay.set_subtitles(on)

    def _restore_subs(self):
        """After a group switch: subtitles on for the screens that want them."""
        for overlay in self.overlays:
            if overlay.sub_wanted:
                overlay.set_subtitles(True)

    def take_screenshot_one(self, i):
        downloads = Path.home() / "Downloads" / "tvplayer_screenshots"
        downloads.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        channel_name = self.stream_groups[self.current_group_index][i][0]
        filename = self._generate_safe_filename(channel_name, timestamp)
        filepath = downloads / filename
        if self._take_snapshot(self.players[i], filepath):
            print(f"Screenshot saved for player {i+1} at {filepath}")

    def take_screenshot_all(self):
        downloads = Path.home() / "Downloads" / "tvplayer_screenshots"
        downloads.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        for i, player in enumerate(self.players):
            channel_name = self.stream_groups[self.current_group_index][i][0]
            filename = self._generate_safe_filename(channel_name, timestamp)
            filepath = downloads / filename
            if self._take_snapshot(player, filepath):
                print(f"Screenshot saved for player {i+1} at {filepath}")

    def take_combined_screenshot(self):
        downloads = Path.home() / "Downloads" / "tvplayer_screenshots"
        downloads.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        snapshots = []
        temp_files = []
        for i, player in enumerate(self.players):
            channel_name = self.stream_groups[self.current_group_index][i][0]
            filename = self._generate_safe_filename(channel_name, timestamp)
            filepath = downloads / filename
            if self._take_snapshot(player, filepath):
                with Image.open(filepath) as im:
                    snapshots.append((i, im.convert("RGB")))
                temp_files.append(filepath)
        if not snapshots: return
        num_images = len(snapshots)
        cols = self.grid_cols
        rows = (len(self.players) + cols - 1) // cols
        if num_images == 1:
            print(f"Screenshot saved at {temp_files[0]}")
            return
        # Channels can differ in resolution (e.g. SD vs HD), so scale every snapshot to the
        # largest one - otherwise tiles get cropped or leave gaps. Each tile keeps its grid
        # slot, so a failed snapshot leaves a black tile instead of shifting the others.
        width, height = max((img.size for _, img in snapshots), key=lambda sz: sz[0] * sz[1])
        combined_img = Image.new('RGB', (width * cols, height * rows))
        for slot, img in snapshots:
            if img.size != (width, height):
                img = img.resize((width, height), Image.LANCZOS)
            x = (slot % cols) * width
            y = (slot // cols) * height
            combined_img.paste(img, (x, y))
        combined_filename = downloads / f"{timestamp}_combined_grid.jpg"
        combined_img.save(combined_filename, "JPEG", quality=90)
        for file_path in temp_files:
            try: file_path.unlink()
            except Exception: pass
        print(f"Combined screenshot saved at {combined_filename}")

    def _generate_safe_filename(self, channel_name, timestamp):
        safe_channel_name = "".join(c if c.isalnum() or c in ('-', '_') else "_" for c in channel_name.replace(" ", "_")).rstrip("_")
        return f"{timestamp}_-_{safe_channel_name}.jpg"

    def _take_snapshot(self, player, final_filepath):
        temp_png = final_filepath.with_suffix('.png')
        result = player.video_take_snapshot(0, str(temp_png), 0, 0) == 0
        if not result or not temp_png.exists(): return False
        img = Image.open(temp_png)
        img.convert("RGB").save(final_filepath, "JPEG", quality=90)
        temp_png.unlink()
        return True


class ControlsWindow(QWidget):
    def __init__(self, master_app, all_groups_labels):
        super().__init__(master_app.central_widget)
        self.master_app = master_app
        self.all_groups_labels = all_groups_labels
        
        self.setStyleSheet("""
            #BgFrame {
                background-color: rgba(30, 30, 30, 220);
                border: 1px solid rgba(100, 100, 100, 100);
                border-radius: 10px;
            }
            QPushButton {
                background-color: rgba(60, 60, 60, 200);
                color: white;
                border: 1px solid #555;
                padding: 5px 15px;
                border-radius: 5px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: rgba(90, 90, 90, 255);
                border: 1px solid #00aa00;
                color: #00FF00;
            }
        """)
        
        self.bg_frame = QFrame(self)
        self.bg_frame.setObjectName("BgFrame")
        
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.addWidget(self.bg_frame)
        
        self.layout = QGridLayout(self.bg_frame)
        # Reduced padding so the borders aren't too large
        self.layout.setContentsMargins(15, 10, 15, 10)
        self.layout.setVerticalSpacing(10)
        
        self.build_controls_ui()
        QTimer.singleShot(500, self.position_bottom_center)
        
        self.opacity_effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self.opacity_effect)
        
        self.anim = QPropertyAnimation(self.opacity_effect, b"opacity")
        self.anim.setDuration(250)
        self.anim.finished.connect(self._on_anim_finished)
        self.opacity_effect.setOpacity(0.0)
        
        self._drag_pos = None
        self._dragged = False

    def position_bottom_center(self):
        self.adjustSize()
        if not self.parent(): return
        rect = self.parent().rect()
        w, h = self.width(), self.height()
        
        hour = datetime.now().hour
        if hour >= 19 or hour < 7:
            # 7pm to 7am: Center on the bottom-left tile
            x = int((rect.width() / self.master_app.grid_cols - w) / 2)
        else:
            x = (rect.width() - w) // 2

        y = rect.height() - h - 55
        self.move(x, y)

    def mousePressEvent(self, event):
        global_pos = event.globalPosition().toPoint() if hasattr(event, 'globalPosition') else event.globalPos()
        self._drag_pos = global_pos - self.mapToGlobal(QPoint(0,0))
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None:
            global_pos = event.globalPosition().toPoint() if hasattr(event, 'globalPosition') else event.globalPos()
            # Map global position back to parent coordinates for child widget moving
            local_pos = self.parent().mapFromGlobal(global_pos - self._drag_pos)
            self.move(local_pos)
            event.accept()
            
    def mouseReleaseEvent(self, event):
        self._drag_pos = None
        event.accept()

    def eventFilter(self, obj, event):
        if isinstance(obj, QPushButton):
            if event.type() == QEvent.MouseButtonPress:
                global_pos = event.globalPosition().toPoint() if hasattr(event, 'globalPosition') else event.globalPos()
                self._drag_pos = global_pos - self.mapToGlobal(QPoint(0,0))
                self._press_global_pos = global_pos
                self._dragged = False
                
            elif event.type() == QEvent.MouseMove:
                if self._drag_pos is not None:
                    global_pos = event.globalPosition().toPoint() if hasattr(event, 'globalPosition') else event.globalPos()
                    
                    if not self._dragged and hasattr(self, '_press_global_pos'):
                        diff = global_pos - self._press_global_pos
                        if diff.manhattanLength() > 5:
                            self._dragged = True
                            
                    if self._dragged:
                        local_pos = self.parent().mapFromGlobal(global_pos - self._drag_pos)
                        self.move(local_pos)
                        return True
                    
            elif event.type() == QEvent.MouseButtonRelease:
                self._drag_pos = None
                if getattr(self, '_dragged', False):
                    # Cancel the click if we dragged
                    self._dragged = False
                    return True
        return super().eventFilter(obj, event)

    def build_controls_ui(self):
        buttons = []

        # 0. X button (top-right) - closes the whole app, same as * / Ctrl+W
        exit_btn = QPushButton("✕")
        exit_btn.setToolTip("Exit")
        exit_btn.setFixedSize(26, 26)
        exit_btn.setStyleSheet("""
            QPushButton { padding: 0px; font-size: 14px; }
            QPushButton:hover { background-color: rgba(200, 30, 30, 255); border: 1px solid #ff5555; color: white; }
        """)
        exit_btn.clicked.connect(self.master_app.close)
        self.layout.addWidget(exit_btn, 0, 1, Qt.AlignRight)
        
        # 1. Global actions
        global_actions = [
            ("Unmute All", self.master_app.unmute_all),
            ("Mute All", self.master_app.mute_all),
            ("All Subs ON", self.master_app.subs_all_on),
            ("All Subs OFF", self.master_app.subs_all_off),
            ("Screenshots", self.master_app.take_screenshot_all),
            ("Combined Screenshot", self.master_app.take_combined_screenshot),
            ("Toggle EPG", self.master_app.toggle_epg),
            ("Full Screen", self.master_app.toggle_app_fullscreen)
        ]
        
        for label, slot in global_actions:
            btn = QPushButton(label)
            btn.clicked.connect(slot)
            buttons.append(btn)
            
        # 2. Group presets
        for i, label in enumerate(self.all_groups_labels):
            btn = QPushButton(label)
            btn.clicked.connect(lambda checked, i=i: self.master_app.switch_group(i))
            buttons.append(btn)
            
        # Layout in 2 columns
        for i, btn in enumerate(buttons):
            row = i // 2 + 1  # row 0 holds the X button
            col = i % 2
            self.layout.addWidget(btn, row, col)
            
        for btn in self.findChildren(QPushButton):
            btn.installEventFilter(self)

    def fade_in(self):
        if not self.isVisible():
            self.show()
            self.raise_()
        elif self.opacity_effect.opacity() == 1.0:
            pass # Avoid calling raise_() continuously when fully visible, as it interrupts mouse dragging
            
        is_fading_in = self.anim.state() == QPropertyAnimation.Running and self.anim.endValue() == 1.0
        if self.opacity_effect.opacity() < 1.0 and not is_fading_in:
            self.anim.stop()
            self.anim.setStartValue(self.opacity_effect.opacity())
            self.anim.setEndValue(1.0)
            self.anim.start()

    def fade_out(self):
        is_fading_out = self.anim.state() == QPropertyAnimation.Running and self.anim.endValue() == 0.0
        if self.opacity_effect.opacity() > 0.0 and not is_fading_out:
            self.anim.stop()
            self.anim.setStartValue(self.opacity_effect.opacity())
            self.anim.setEndValue(0.0)
            self.anim.start()

    def _on_anim_finished(self):
        if self.opacity_effect.opacity() == 0.0:
            self.hide()


if __name__ == "__main__":
    import sys
    import os
    import signal
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    if sys.platform == 'win32':
        try:
            import ctypes
            hwnd = ctypes.windll.kernel32.GetConsoleWindow()
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
        except Exception:
            pass

    try:
        config = load_config()
    except Exception as e:
        print(f"Error loading config: {e}")
        sys.exit(1)

    q_app = QApplication(sys.argv)
    import locale
    locale.setlocale(locale.LC_NUMERIC, "C")         # libmpv (Linux backend) needs it; Qt changed it
    main_app = MultiPlayerApp(config)
    
    # By default show video window full screen on the non-primary monitor
    screens = QGuiApplication.screens()
    primary = QGuiApplication.primaryScreen()
    target_screen = primary
    for s in screens:
        if s != primary:
            target_screen = s
            break
            
    # In PySide6, moving an unshown window often gets ignored when going fullscreen/maximized.
    # We must show it normally first, bind it to the target screen's window handle, move it, then maximize it.
    main_app.showNormal()
    if main_app.windowHandle():
        main_app.windowHandle().setScreen(target_screen)
    main_app.move(target_screen.geometry().topLeft())
    QTimer.singleShot(100, main_app.showMaximized)

    all_groups_labels = list(config['stream_groups'].keys())
    if os.environ.get("MTV_TV_MODE") == "1":
        # TV / Steam Gaming Mode: always full screen, driven by the controller (no floating control panel)
        QApplication.setOverrideCursor(Qt.BlankCursor)
        main_app._cursor_hidden = True
        main_app.app_fs_active = True
        QTimer.singleShot(300, main_app.update_window_state)
    else:
        controls = ControlsWindow(main_app, all_groups_labels)
        main_app.controls_window = controls
        controls.show()
    
    # When the main window is closed, quit the application
    q_app.setQuitOnLastWindowClosed(True)

    sys.exit(q_app.exec())
