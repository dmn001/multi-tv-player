# Diagnostic: N streams with libmpv drawn inside Qt (QOpenGLWidget per tile), all in one window.
import os, sys, ctypes, time
from PySide6.QtWidgets import QApplication, QWidget, QGridLayout
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtCore import Signal, Slot, QTimer
from PySide6.QtGui import QOpenGLContext
import mpv

def get_proc(_, name):
    ctx = QOpenGLContext.currentContext()
    addr = ctx.getProcAddress(name.decode()) if ctx else 0
    return int(addr) if addr else 0

class Tile(QOpenGLWidget):
    frame = Signal()
    def __init__(self, url):
        super().__init__()
        self.url = url
        self.player = mpv.MPV(vo="libmpv", hwdec=os.environ.get("HWDEC", "auto-safe"), mute=True,
                              cache="yes", demuxer_readahead_secs=1, sid="no")
        self.ctx = None; self.frames = 0
        self.frame.connect(self.update)
    def initializeGL(self):
        self._proc = mpv.MpvGlGetProcAddressFn(get_proc)
        self.ctx = mpv.MpvRenderContext(self.player, "opengl", opengl_init_params={"get_proc_address": self._proc})
        self.ctx.update_cb = self.frame.emit
        self.player.play(self.url)
    def paintGL(self):
        if self.ctx:
            r = self.devicePixelRatio()
            self.ctx.render(flip_y=True, opengl_fbo={"w": int(self.width()*r), "h": int(self.height()*r),
                                                     "fbo": self.defaultFramebufferObject()})
            self.frames += 1

urls = [l.split(" ", 1)[1].strip() for l in open("/tmp/chs")]
n = int(os.environ.get("N", "9"))
app = QApplication(sys.argv)
import locale; locale.setlocale(locale.LC_NUMERIC, "C")
w = QWidget(); g = QGridLayout(w); g.setContentsMargins(0, 0, 0, 0); g.setSpacing(0)
tiles = [Tile(urls[i % len(urls)]) for i in range(n)]
cols = 3 if n > 4 else 2 if n > 1 else 1
for i, t in enumerate(tiles): g.addWidget(t, i // cols, i % cols)
w.setStyleSheet("background:black"); w.showFullScreen()
def report():
    print("fps:", [t.frames // 5 for t in tiles],
          "drops:", [t.player.frame_drop_count for t in tiles],
          "hw:", [t.player.hwdec_current for t in tiles], flush=True)
    for t in tiles: t.frames = 0
tm = QTimer(); tm.timeout.connect(report); tm.start(5000)
app.exec()
