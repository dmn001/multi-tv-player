"""Network time (SNTP) for the on-screen clock, so it is right even when the machine's own clock is not.

A Python version of the TV apps' TrueTime: asks time.google.com several times and keeps the sample with the
smallest round trip (falling back to time.cloudflare.com, then pool.ntp.org). The result is anchored to
time.monotonic(), which never jumps, so later changes to the system clock don't affect it. Re-syncs in the
background once per 10-minute slot (:00, :10, :20 ...); until the first sync it uses the system clock.
"""
import socket
import struct
import threading
import time

SERVERS = ("time.google.com", "time.cloudflare.com", "pool.ntp.org")
SAMPLES = 6
RESYNC_S = 600
RETRY_S = 60                      # after a failed attempt (e.g. offline)
NTP_EPOCH_OFFSET = 2208988800     # 1900 -> 1970

_lock = threading.Lock()
_anchor_true = None               # true epoch seconds at _anchor_mono
_anchor_mono = 0.0
_last_offset = 0.0                # true - system clock, seconds
_last_rtt = 0.0
_last_slot = -1
_next_try = 0.0
_syncing = False


def now():
    """Best-known true time in epoch seconds (the system clock until the first sync lands)."""
    a = _anchor_true
    return time.time() if a is None else a + (time.monotonic() - _anchor_mono)


def is_synced():
    return _anchor_true is not None


def describe():
    if not is_synced():
        return "system clock (network time unreachable)"
    if abs(_last_offset) < 0.5:
        drift = "system clock is right"
    else:
        drift = f"system clock {abs(_last_offset):.1f} s {'ahead' if _last_offset < 0 else 'behind'}"
    return f"Google NTP ({drift}, rtt {_last_rtt * 1000:.0f} ms)"


def sync_if_stale():
    """Cheap: call it often. Syncs in a background thread if never synced or a new 10-minute slot started."""
    global _syncing
    mono = time.monotonic()
    with _lock:
        if _syncing or mono < _next_try:
            return
        if is_synced() and int(now() // RESYNC_S) == _last_slot:
            return
        _syncing = True
    threading.Thread(target=_sync, name="ntp", daemon=True).start()


def _sync():
    global _syncing, _last_slot, _next_try
    try:
        for host in SERVERS:
            if _sync_with(host):
                _last_slot = int(now() // RESYNC_S)
                print(f"clock: {describe()} via {host}")
                return
        _next_try = time.monotonic() + RETRY_S
    finally:
        _syncing = False


def _sync_with(host):
    global _anchor_true, _anchor_mono, _last_offset, _last_rtt
    best = None
    try:
        addr = socket.getaddrinfo(host, 123, socket.AF_INET, socket.SOCK_DGRAM)[0][4]
    except OSError:
        return False
    for _ in range(SAMPLES):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(1.0)
                t0_mono, t0 = time.monotonic(), time.time()
                s.sendto(b"\x1b" + 47 * b"\0", addr)          # SNTP v3 client request
                data, _ = s.recvfrom(48)
                t3_mono = time.monotonic()
        except OSError:
            continue
        if len(data) < 48:
            continue
        rx_s, rx_f, tx_s, tx_f = struct.unpack("!II II", data[32:48])
        if tx_s == 0:
            continue
        server_rx = rx_s - NTP_EPOCH_OFFSET + rx_f / 2 ** 32
        server_tx = tx_s - NTP_EPOCH_OFFSET + tx_f / 2 ** 32
        rtt = (t3_mono - t0_mono) - (server_tx - server_rx)
        true_at_t3 = server_tx + rtt / 2
        if best is None or rtt < best[0]:
            best = (rtt, true_at_t3, t3_mono, true_at_t3 - (t0 + (t3_mono - t0_mono)))
    if best is None:
        return False
    with _lock:
        _last_rtt, _anchor_true, _anchor_mono, _last_offset = best
    return True
