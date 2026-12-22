"""mpv video for the multi TV player (Windows and Linux, including the Steam Machine).

libmpv decodes (on the GPU where it can) and Qt draws the frames itself in a QOpenGLWidget, so the overlays can be
ordinary child widgets on top of the video. (The player used VLC until 2026-12: VLC drew into its own native
window, which covered everything, and froze under Xwayland / gamescope.)

The classes keep the small, python-vlc-shaped API the player was written against: Instance.media_new /
media_player_new, MediaPlayer play / stop / set_media / mute / subtitle tracks / snapshot / "playing" event.

Note: libmpv needs LC_NUMERIC=C, and Qt changes the locale when QApplication starts, so the player resets it after.
"""
import os
import threading
import time

if os.name == 'nt':
    # Windows: libmpv-2.dll sits next to this file (from the shinchiro mpv-dev builds)
    _here = os.path.dirname(os.path.abspath(__file__))
    os.add_dll_directory(_here)
    os.environ['PATH'] = _here + os.pathsep + os.environ.get('PATH', '')
import mpv
from PySide6.QtCore import Signal, QTimer
from PySide6.QtGui import QOpenGLContext
from PySide6.QtOpenGLWidgets import QOpenGLWidget


def _proc_address(_, name):
    ctx = QOpenGLContext.currentContext()
    addr = ctx.getProcAddress(name.decode()) if ctx else 0
    return int(addr) if addr else 0


_PROC_FN = mpv.MpvGlGetProcAddressFn(_proc_address)   # keep a reference: libmpv calls it later


class MpvMedia:
    """Stands in for vlc.Media: just the URL."""
    def __init__(self, url):
        self.url = url


class MpvStats:
    """A few of vlc.MediaStats' fields, for the "stats" test command."""
    def __init__(self, player):
        p = player.mpv
        self.decoded_video = player.frames_drawn
        self.displayed_pictures = player.frames_drawn
        self.lost_pictures = p.frame_drop_count or 0
        self.demux_corrupted = 0
        self.demux_discontinuity = 0
        self.input_bitrate = (p.video_bitrate or 0) / 8000.0 / 1000.0


class _MediaRef:
    def __init__(self, player):
        self.player = player

    def get_stats(self, st):
        s = MpvStats(self.player)
        for k, v in vars(s).items():
            setattr(st, k, v)
        return True


class _EventManager:
    """event_attach(type, cb) / event_detach(type): only "playing" (first picture after a (re)start) is used."""
    def __init__(self, player):
        self.player = player

    def event_attach(self, _type, cb):
        self.player.playing_callbacks.append(cb)

    def event_detach(self, _type):
        self.player.playing_callbacks.clear()


class MpvPlayer:
    """Stands in for vlc.MediaPlayer."""
    def __init__(self, hwdec=None):
        self.mpv = mpv.MPV(vo='libmpv', hwdec=hwdec or os.environ.get('MTV_MPV_HWDEC', 'auto-safe'),
                           cache='yes', demuxer_readahead_secs=30, force_seekable=True,
                           # Freeview HD is mostly 1080i: deinterlace streams flagged interlaced (on the GPU with
                           # hardware decoding, 50 fps out); progressive ones are left alone.
                           deinterlace=os.environ.get('MTV_MPV_DEINTERLACE', 'auto'),
                           # ffmpeg reads 5 s of a stream to analyse it before playing, which left every screen
                           # 5 s behind live at the start. 1 s still finds the video, audio and DVB subtitles.
                           demuxer_lavf_analyzeduration=float(os.environ.get('MTV_MPV_ANALYZE', '1.0')),
                           keep_open='no', idle='yes', input_default_bindings=False, osc=False,
                           sub_auto='no', ytdl=False, terminal=False)
        self.media = None
        self.widget = None
        self.frames_drawn = 0
        self.playing_callbacks = []
        self._want_play = False
        self._muted = False
        self._state = 'Stopped'
        self.speed = 1.0
        self.last_retune = 0.0
        self.last_progress = time.monotonic()   # when new video last arrived (stall watchdog)
        self._last_cache_end = None
        self.stall_fails = 0
        self.last_jump = 0.0
        self.jumps = 0
        self.first_pic = None        # time of the first picture after play(); cleared once in sync
        self._await_first = False
        self._announced = False
        self.mpv.register_event_callback(self._on_event)

    # --- events ---------------------------------------------------------------------------------------------
    def _on_event(self, ev):
        eid = ev.event_id.value
        if eid == mpv.MpvEventID.PLAYBACK_RESTART:      # first frame after load / seek: VLC's "Playing"
            self._state = 'Playing'
            if self._await_first:
                self._await_first = False
                self.first_pic = time.monotonic()
                announced, self._announced = self._announced, True
                for cb in [] if announced else list(self.playing_callbacks):   # nor after a catch-up jump: same channel
                    try:
                        cb(None)
                    except Exception as e:
                        print(f"mpv playing callback: {e}")
                try:
                    size = self.mpv.video_params or {}         # can go back to None at any moment: read it once
                    print(f"mpv: first picture {self.first_pic - self.play_at:.1f}s after play "
                          f"(decoder {self.mpv.hwdec_current or 'software'}, {size.get('w')}x{size.get('h')})")
                except Exception:
                    pass
        elif eid == mpv.MpvEventID.END_FILE:
            self._state = 'Ended'

    def event_manager(self):
        return _EventManager(self)

    # --- live catch-up --------------------------------------------------------------------------------------
    def catchup_tick(self):
        """Keep about CATCHUP_TARGET of video buffered ahead of the picture, like the TV apps: anything more is
        played off a little faster (audio keeps its pitch), and far behind means reconnect to jump to live."""
        now = time.monotonic()
        if self._watchdog(now):
            return
        if self._state != 'Playing':
            return
        buffered = self.buffered()
        if buffered is None:
            return
        if buffered > CATCHUP_RETUNE_S and now - self.last_retune > CATCHUP_RETUNE_COOLDOWN_S:
            self.last_retune = now
            print(f"catch-up: {buffered:.1f}s behind -> reconnect ({self.media.url.split('/')[-1] if self.media else ''})")
            self._set_speed(1.0)
            self.play(reconnect=True)
            return
        if buffered > CATCHUP_JUMP_S and now - self.last_jump > CATCHUP_JUMP_COOLDOWN_S:
            # Far behind (e.g. Tvheadend's ~5 s burst on connect): the newer video is already in mpv's buffer,
            # so skip straight to it instead of playing it all off at 1.5x. No reconnect needed.
            try:
                end = self.mpv.demuxer_cache_time
                if end is not None:
                    self.last_jump = now
                    self.jumps += 1
                    self.mpv.seek(end - CATCHUP_JUMP_TO_S, 'absolute')
                    print(f"catch-up: {buffered:.1f}s behind -> jump to live")
                    return
            except Exception as e:
                print(f"catch-up: jump failed ({e})")
        catching = self.speed > 1.001
        if buffered > CATCHUP_START_S or (catching and buffered > CATCHUP_DONE_S):
            speed = min(CATCHUP_MAX_SPEED, max(CATCHUP_MIN_SPEED, 1.0 + CATCHUP_GAIN * (buffered - CATCHUP_TARGET_S)))
        else:
            speed = 1.0
            if self.first_pic is not None and buffered <= CATCHUP_DONE_S:
                name = self.media.url.split('/')[-1].split('?')[0] if self.media else ''
                try:
                    fps = self.mpv.estimated_vf_fps
                    vid = f", {fps:.0f} fps" if fps else ""
                except Exception:
                    vid = ""
                print(f"catch-up: {name} in sync {now - self.first_pic:.1f}s after its first picture ({self.jumps} jumps{vid})")
                self.first_pic = None
        if abs(speed - self.speed) >= 0.02 or (speed == 1.0) != (self.speed == 1.0):
            self._set_speed(speed)
        self.behind = buffered

    def _watchdog(self, now):
        """A stream that stops delivering (Tvheadend dropped it, overloaded, network blip) is reconnected: no
        new video for STALL_S, or mpv ended it. Waits longer between tries while it keeps failing."""
        if not self._want_play or self.media is None or self.widget is None or self.widget.ctx is None:
            return False
        try:
            end = self.mpv.demuxer_cache_time
        except Exception:
            end = None
        if end is not None and end != self._last_cache_end:
            self._last_cache_end = end
            self.last_progress = now
            if self._state == 'Playing':
                self.stall_fails = 0
            return False
        wait = min(STALL_MAX_WAIT_S, STALL_S * (2 ** self.stall_fails))
        if (self._state == 'Ended' or now - self.last_progress > STALL_S) and now - self.last_progress > wait:
            self.stall_fails += 1
            name = self.media.url.split('/')[-1].split('?')[0]
            print(f"stall: {name} no new video for {now - self.last_progress:.0f}s -> reconnect (try {self.stall_fails})")
            self._set_speed(1.0)
            self.play(reconnect=True)
            self.last_progress = now
            return True
        return False

    def buffered(self):
        """Seconds of stream read ahead of the picture. demuxer-cache-duration reads 0 on channels whose sparse
        DVB subtitle stream has nothing queued, so measure the read-ahead end against the play position."""
        try:
            end, pos = self.mpv.demuxer_cache_time, self.mpv.time_pos
            if end is not None and pos is not None:
                return max(0.0, end - pos)
            return self.mpv.demuxer_cache_duration
        except Exception:
            return None

    def _set_speed(self, speed):
        self.speed = speed
        try:
            self.mpv.speed = speed
        except Exception:
            pass

    # --- media / playback -----------------------------------------------------------------------------------
    def set_media(self, media):
        self.media = media

    def get_media(self):
        return _MediaRef(self) if self.media else None

    def play(self, reconnect=False):
        self._want_play = True
        if not reconnect:
            self._announced = False      # say "playing" (the channel number) once per tune, not on every reconnect
        if self.media is None:
            return -1
        if self.widget is None or self.widget.ctx is None:
            return 0                                   # starts once the GL widget is ready (initializeGL)
        self._state = 'Opening'
        self._await_first = True
        self.play_at = time.monotonic()
        self.last_progress = self.play_at
        self._last_cache_end = None
        self.first_pic = None
        self.mpv.mute = self._muted
        self.mpv.play(self.media.url)
        return 0

    def stop(self):
        self._want_play = False
        self._state = 'Stopped'
        try:
            self.mpv.command('stop')
        except Exception:
            pass

    def detach_widget(self):
        """Free mpv's drawing side. GUI thread only (Qt aborts if an OpenGL context is used from another one)."""
        self._want_play = False
        self.released = True
        if self.widget is not None:
            self.widget.detach()

    def release(self):
        self.detach_widget()             # does nothing if it was already detached
        try:
            self.mpv.terminate()
        except Exception:
            pass

    def get_state(self):
        return self._state

    # --- sound ----------------------------------------------------------------------------------------------
    def audio_get_mute(self):
        return 1 if self._muted else 0

    def audio_set_mute(self, muted):
        self._muted = bool(muted)
        try:
            self.mpv.mute = self._muted
        except Exception:
            pass

    # --- subtitles (VLC style: list of (id, name); -1 = off) ------------------------------------------------
    def video_get_spu_description(self):
        try:
            subs = [t for t in (self.mpv.track_list or []) if t.get('type') == 'sub']
        except Exception:
            return []
        if not subs:
            return []
        out = [(-1, b'Disable')]
        for t in subs:
            name = t.get('title') or t.get('lang') or f"Track {t.get('id')}"
            out.append((int(t['id']), str(name).encode()))
        return out

    def video_get_spu(self):
        try:
            sid = self.mpv.current_tracks.get('sub') if self.mpv.current_tracks else None
            return int(sid['id']) if sid else -1
        except Exception:
            return -1

    def set_deinterlace(self, on):
        try:
            self.mpv.deinterlace = os.environ.get('MTV_MPV_DEINTERLACE', 'auto') if on else 'no'
        except Exception:
            pass

    def set_sub_hidden(self, hidden):
        """Hide / show the subtitles without changing the chosen track (a grid too small to read them)."""
        try:
            self.mpv.sub_visibility = not hidden
        except Exception:
            pass

    def video_set_spu(self, track_id):
        self.mpv.sid = 'no' if track_id is None or track_id < 0 else int(track_id)
        return 0

    # --- misc -----------------------------------------------------------------------------------------------
    def video_take_snapshot(self, _num, path, _w, _h):
        try:
            self.mpv.screenshot_to_file(path, includes='subtitles')
            return 0
        except Exception:
            return -1


# Live catch-up (same idea as the Android TV apps): hold ~0.3 s of buffer, drain any more by playing faster.
CATCHUP_TARGET_S = float(os.environ.get('MTV_CATCHUP_TARGET', '0.3'))
CATCHUP_START_S = CATCHUP_TARGET_S + 0.2      # start speeding up above this...
CATCHUP_DONE_S = CATCHUP_TARGET_S + 0.05      # ...and stop once back within 50 ms of the target
CATCHUP_GAIN = 1.0                            # +100 % speed per second over the target
CATCHUP_MIN_SPEED = 1.10                      # no slow crawl onto the target
CATCHUP_MAX_SPEED = float(os.environ.get('MTV_CATCHUP_MAX', '1.5'))                     # with sound: still listenable (pitch kept)
CATCHUP_JUMP_S = float(os.environ.get('MTV_CATCHUP_JUMP', '0.8'))   # further behind: skip ahead in the buffer (tested 0.5-2.0: 0.8 reached green fastest)
CATCHUP_JUMP_COOLDOWN_S = float(os.environ.get('MTV_CATCHUP_JUMP_COOLDOWN', '5.0'))
CATCHUP_JUMP_TO_S = float(os.environ.get('MTV_CATCHUP_JUMP_TO', str(CATCHUP_TARGET_S)))  # land this far behind
CATCHUP_RETUNE_S = 10.0                       # further behind: reconnect (a connect burst of ~5 s is drained instead)
CATCHUP_RETUNE_COOLDOWN_S = 20.0
STALL_S = float(os.environ.get('MTV_STALL_S', '8'))   # no new video this long: reconnect
STALL_MAX_WAIT_S = 60.0                               # retry gap doubles while it keeps failing, up to this


class MpvInstance:
    """Stands in for vlc.Instance. Also runs the catch-up check for all its players, 4 times a second."""
    def __init__(self):
        self.players = []
        self.timer = None

    def media_new(self, url):
        return MpvMedia(url)

    def media_player_new(self):
        p = MpvPlayer()
        self.players.append(p)
        if self.timer is None and os.environ.get('MTV_CATCHUP', '1') != '0':
            self.timer = QTimer()
            self.timer.setInterval(250)
            self.timer.timeout.connect(self._tick)
            self.timer.start()
        return p

    def _tick(self):
        for p in list(self.players):
            if p.mpv is None or getattr(p, 'released', False):
                self.players.remove(p)
                continue
            p.catchup_tick()

    def release(self):
        pass


def _native_display():
    """Qt's X11 / Wayland display for mpv's renderer. With it (and EGL: QT_XCB_GL_INTEGRATION=xcb_egl on X11)
    VA-API frames stay on the GPU ("vaapi") instead of being copied back to the CPU and up again ("vaapi-copy")."""
    try:
        from PySide6.QtGui import QGuiApplication
        ni = QGuiApplication.instance().nativeInterface()
        name = type(ni).__name__
        if name == 'QX11Application' and ni.display():
            return {'x11_display': ni.display()}
        if name == 'QWaylandApplication' and ni.display():
            return {'wl_display': ni.display()}
    except Exception:
        pass
    return {}


class MpvVideoWidget(QOpenGLWidget):
    """The tile's video surface: mpv renders each frame into this widget's framebuffer."""
    frame_ready = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.player = None
        self.ctx = None
        self._lock = threading.Lock()
        self.frame_ready.connect(self.update)

    def attach(self, player):
        self.player = player
        player.widget = self
        if self.ctx is None and self.isValid():
            self.makeCurrent()
            self._make_ctx()
            self.doneCurrent()

    def detach(self):
        with self._lock:
            if self.ctx is not None:
                try:
                    self.makeCurrent()
                    self.ctx.free()
                    self.doneCurrent()
                except Exception:
                    pass
                self.ctx = None
        if self.player is not None:
            self.player.widget = None
        self.player = None

    def _make_ctx(self):
        if self.player is None:
            return
        self.ctx = mpv.MpvRenderContext(self.player.mpv, 'opengl',
                                        opengl_init_params={'get_proc_address': _PROC_FN}, **_native_display())
        self.ctx.update_cb = self.frame_ready.emit         # from mpv's thread; queued to the GUI thread
        if self.player._want_play:
            self.player.play()

    def initializeGL(self):
        self.context().aboutToBeDestroyed.connect(self._ctx_lost)
        self._make_ctx()

    def _ctx_lost(self):
        # The GL context goes when the widget is reparented to another window: free mpv's side, rebuild later
        with self._lock:
            if self.ctx is not None:
                try:
                    self.makeCurrent()
                    self.ctx.free()
                    self.doneCurrent()
                except Exception:
                    pass
                self.ctx = None

    def paintGL(self):
        with self._lock:
            if self.ctx is None:
                return
            r = self.devicePixelRatio()
            self.ctx.render(flip_y=True, opengl_fbo={'w': int(self.width() * r), 'h': int(self.height() * r),
                                                     'fbo': self.defaultFramebufferObject()})
        if self.player is not None:
            self.player.frames_drawn += 1
