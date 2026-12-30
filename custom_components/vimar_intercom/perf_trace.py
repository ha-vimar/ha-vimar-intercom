"""End-to-end trace of calls and views: how fast, and how good (off by default).

Speed: every stage of a call, from the SIP packet to the picture on the phone, is
noted with one monotonic clock. Quality: every media leg (panel to us, us to the
phone, the phone's voice to us, that voice to the panel) is watched for what a
person would see or hear: frozen or damaged picture, holes in the sound, a voice
too faint to hear, delay piling up. The file is read with ``tools/analyze_trace.py``.

Turning it on: create the empty file ``.vimar_trace_enabled`` in Home Assistant's
configuration folder. It is looked for when the integration starts and then at
the keepalive's pace (every few seconds); removing it turns the trace off.
Events go to ``vimar_trace.jsonl`` in the temporary folder, one JSON object a line:

    {"ts_mono_ms": 81234.567, "ts_wall": 1766480000.123, "call_seq": 3,
     "session_id": 1, "layer": "sip", "event": "rx_200_invite", "meta": {"cseq": 7}}

Rules this module keeps:

* Off, a hook costs one attribute check: call sites are ``if trace.ON: ...``.
* On, it never blocks the event loop. An event is a tuple appended to a bounded
  queue; a thread formats and writes it.
* It cannot leak. ``meta`` keeps numbers only and every name must match
  ``_NAME``: the writer drops anything else, so an address, a SIP URI, a key or
  a token passed by mistake never reaches the file. Call-IDs and HomeKit session
  ids become small counters. Of the sound it keeps how loud it was over a whole
  call, never samples; of the picture, its size.
* The file stops at MAX_BYTES and is readable by its owner only.
* It observes. Nothing here changes what the integration does, on either
  transport, and a hook that fails is logged once: the call goes on.
"""
from __future__ import annotations

import array
import functools
import json
import logging
import math
import os
import re
import stat
import struct
import sys
import tempfile
import threading
import time
from collections import OrderedDict, deque

_LOGGER = logging.getLogger(__name__)

TOGGLE_NAME = ".vimar_trace_enabled"
FILE_NAME = "vimar_trace.jsonl"
MAX_BYTES = 16 * 1024 * 1024
QUEUE_MAX = 20_000
FLUSH_S = 0.5
STATS_EVERY_S = 2.0
SERIES_MAX = 20_000

#: The only thing a hook reads when the trace is off.
ON = False

Ref = tuple[int, int]          # (call_seq, session_id)
NO_CALL: Ref = (0, 0)          # events of no call: REGISTER, the Home tile's photo
PAUSED: Ref = (-1, 0)          # view held between two rings: drop hold-period noise

_NAME = re.compile(r"[a-z][a-z0-9_]{0,47}")
_SIP_METHODS = frozenset({"invite", "ack", "bye", "cancel", "options", "info", "message",
                          "register", "notify", "update", "refer", "prack", "subscribe"})

_toggle: str | None = None
_path: str | None = None  # None: FILE_NAME in the temp folder, looked up in _open()
_writer: _Writer | None = None
_full = False                  # MAX_BYTES reached: off until the toggle is removed

# The call the events belong to. A view opening with no call up starts one before
# its INVITE exists, so what comes before the INVITE is in the same waterfall.
_seq = 0
_sid = 0
_live = False                  # the current call has not ended (nor is it hanging up)
_bound = False                 # it has a Call-ID
_cids: OrderedDict[str, int] = OrderedDict()
_invite_at: OrderedDict[str, float] = OrderedDict()    # when an INVITE came in
_failed: set[str] = set()      # hooks whose failure is already in the log
# Metrics being collected, by whose they are and by (layer, name).
_metrics: OrderedDict[Ref, dict[tuple[str, str], object]] = OrderedDict()


def safe(hook):
    """A hook must never break the call it watches."""
    @functools.wraps(hook)
    def guarded(*args, **kwargs):
        try:
            return hook(*args, **kwargs)
        except Exception:  # noqa: BLE001
            if hook.__name__ not in _failed:
                _failed.add(hook.__name__)
                _LOGGER.warning("Performance trace: %s failed", hook.__name__, exc_info=True)
            return None
    return guarded


# ─── on and off ──────────────────────────────────────────────────────────────

def configure(toggle: str | None, path: str | None = None) -> None:
    """Where the toggle file is looked for, and where the events go."""
    global _toggle, _path
    _toggle = toggle
    _path = path


def refresh() -> bool:
    """Follow the toggle file. Touches the disk: call it in the executor."""
    global _full
    if not _toggle or not os.path.exists(_toggle):
        _full = False
        close()
    elif not ON and not _full:
        _open()
    return ON


def _open() -> None:
    global ON, _writer, _path
    # Here and not in configure(): gettempdir() tries the folder by writing to it,
    # and configure() runs on the event loop.
    _path = _path or os.path.join(tempfile.gettempdir(), FILE_NAME)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_APPEND
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(_path, flags, 0o600)
    except OSError as err:
        _LOGGER.warning("Performance trace not started: %s", err.strerror)
        return
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
        os.close(fd)
        _LOGGER.warning("Performance trace not started: %s is not a regular file owned by us", _path)
        return
    _metrics.clear()
    _writer = _Writer(fd)
    _writer.start()
    ON = True
    _LOGGER.warning("Performance trace ON: call timings go to %s. Remove %s to stop it",
                    _path, TOGGLE_NAME)
    event("trace", "start", NO_CALL)


def close() -> None:
    """Off. The writer empties its queue and closes the file on its own."""
    global ON, _writer
    writer, _writer, ON = _writer, None, False
    if writer is not None:
        writer.finish()
        _LOGGER.warning("Performance trace OFF")


class _Writer(threading.Thread):
    def __init__(self, fd: int) -> None:
        super().__init__(name="vimar-trace", daemon=True)
        self.queue: deque[tuple] = deque()
        self.dropped = 0
        self._fd = fd
        self._size = os.fstat(fd).st_size
        self._end = threading.Event()

    def finish(self) -> None:
        self._end.set()

    def run(self) -> None:
        global _full
        try:
            last = False
            while not last:
                last = self._end.wait(FLUSH_S)
                if not self._flush():
                    _full = True
                    if _writer is self:
                        close()
                    return
        finally:
            os.close(self._fd)

    def _flush(self) -> bool:
        lines = []
        while self.queue:
            lines.append(_format(self.queue.popleft()))
        if self.dropped:
            dropped, self.dropped = self.dropped, 0
            lines.append(_format((time.monotonic(), time.time(), NO_CALL, "trace", "dropped",
                                  {"events": dropped})))
        data = "".join(lines).encode()
        if not data:
            return True
        if self._size + len(data) > MAX_BYTES:
            _LOGGER.warning("Performance trace stopped: %s reached %d MB", _path, MAX_BYTES >> 20)
            return False
        try:
            os.write(self._fd, data)
        except OSError as err:
            _LOGGER.warning("Performance trace stopped: %s", err.strerror)
            return False
        self._size += len(data)
        return True


def _format(item: tuple) -> str:
    """One line, or "" for an event with a name that is not one of ours."""
    mono, wall, ref, layer, name, meta = item
    if callable(meta):         # worked out here, off the event loop
        meta = meta()
        if not meta:           # and nothing came of it
            return ""
    if not (_NAME.fullmatch(layer) and _NAME.fullmatch(name)):
        return ""
    clean = {}
    for key, value in meta.items():
        if isinstance(value, bool):
            value = int(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                continue
            value = round(value, 2)
        if isinstance(value, int | float) and _NAME.fullmatch(key):
            clean[key] = value
    return json.dumps({"ts_mono_ms": round(mono * 1000, 3), "ts_wall": round(wall, 3),
                       "call_seq": int(ref[0]), "session_id": int(ref[1]),
                       "layer": layer, "event": name, "meta": clean},
                      separators=(",", ":")) + "\n"


# ─── events ──────────────────────────────────────────────────────────────────

def _put(layer: str, name: str, ref: Ref | None, at: float | None, meta) -> None:
    writer = _writer
    if writer is None or ref == PAUSED:
        return
    if len(writer.queue) >= QUEUE_MAX:
        writer.dropped += 1
        return
    now, wall = time.monotonic(), time.time()
    if at is not None:
        now, wall = at, wall - (now - at)
    writer.queue.append((now, wall, ref or (_seq, 0), layer, name, meta))


def event(layer: str, name: str, ref: Ref | None = None, *, at: float | None = None, **meta) -> None:
    """Note an event. ref: whose it is (default: the current call); at: when it
    happened (time.monotonic()), if not now."""
    _put(layer, name, ref, at, meta)


def ms_since(start: float) -> float:
    return (time.monotonic() - start) * 1000


# ─── whose event it is ───────────────────────────────────────────────────────

def current() -> Ref:
    """The newest call, also just after its end."""
    return (_seq, 0)


def live() -> Ref:
    """The call that is up, or NO_CALL."""
    return (_seq, 0) if _live else NO_CALL


def ref_of(cid: str | None) -> Ref:
    """The call with this Call-ID, or NO_CALL."""
    return (_cids.get(cid or "", 0), 0)


def view_opening() -> None:
    """A view opens. With no call up, or one hanging up, it starts the next one."""
    global _seq, _live, _bound
    if not _live:
        _seq += 1
        _live, _bound = True, False


@safe
def call_start(cid: str, *, incoming: bool) -> None:
    """A dialog begins. An outgoing one joins the view that asked for it."""
    global _seq, _live, _bound
    if incoming or _bound or not _live:
        _seq += 1
    _live = _bound = True
    _cids[cid] = _seq
    while len(_cids) > 32:
        _cids.popitem(last=False)
    if incoming:
        event("call", "incoming", at=_invite_at.pop(cid, None))
    else:
        event("call", "outgoing")


@safe
def call_ending(cid: str | None = None, *, failed: bool = False) -> None:
    """The call hangs up or is over: a view opening from here on is another one.
    cid: only if that is still the current call. failed: a view that got no call."""
    global _live
    if (_bound or failed) and (cid is None or _cids.get(cid) == _seq):
        _live = False


@safe
def session_ref(info: dict, *, opening: bool = False) -> Ref:
    """The call and the number of a HomeKit view (its session dictionary).
    opening: it opens now, on the call that is up or on the next one."""
    global _sid
    if "_trace_sid" not in info:
        _sid += 1
        info["_trace_sid"], info["_trace_seq"] = _sid, _seq
    if opening:
        view_opening()
        info["_trace_seq"] = _seq
    return (info["_trace_seq"], info["_trace_sid"])


# ─── SIP ─────────────────────────────────────────────────────────────────────

def _headers(msg: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in msg.split("\r\n\r\n", 1)[0].split("\r\n")[1:]:
        key, _, value = line.partition(":")
        out.setdefault(key.strip().lower(), value.strip())
    return out


def _sip(direction: str, first: str | int, hdrs: dict, **meta) -> None:
    """"rx_200_invite", "tx_bye": method and code only, from fixed sets."""
    number, _, method = hdrs.get("cseq", "").partition(" ")
    method = method.strip().lower() if isinstance(first, int) else first.lower()
    if method not in _SIP_METHODS:
        method = "other"
    if number.isdigit():
        meta["cseq"] = int(number)
    event("sip", f"{direction}_{first}_{method}" if isinstance(first, int) else f"{direction}_{method}",
          ref_of(hdrs.get("call-id")), **meta)


@safe
def sip_tx(msg: str, started: float) -> None:
    """A message that has left. started: when send() was called."""
    head = msg.split("\r\n", 1)[0].split(" ")
    hdrs = _headers(msg)
    first = int(head[1]) if head[0] == "SIP/2.0" and head[1:] and head[1].isdigit() else head[0]
    _sip("tx", first, hdrs, write_ms=ms_since(started), bytes=len(msg),
         auth="authorization" in hdrs or "proxy-authorization" in hdrs)


@safe
def sip_rx(kind, hdrs: dict) -> None:
    """A message from the network. An INVITE has no call yet: its handler says
    so once it has decided that it is a ring (call_start), hence the time kept."""
    if not isinstance(kind, int | str):
        return
    cid = hdrs.get("call-id")
    if kind == "INVITE" and cid and cid not in _cids:
        _invite_at.setdefault(cid, time.monotonic())
        while len(_invite_at) > 32:
            _invite_at.popitem(last=False)
    _sip("rx", kind, hdrs)


# ─── metrics: collected in memory, one event at the end ──────────────────────

class Series:
    """Samples summed up as n, min, p50, p95, max and sum."""

    __slots__ = ("values",)

    def __init__(self) -> None:
        self.values: list[float] = []

    def add(self, value: float) -> None:
        if len(self.values) < SERIES_MAX:
            self.values.append(value)

    def summary(self, prefix: str = "") -> dict[str, float]:
        v = sorted(self.values)
        if not v:
            return {}
        return {f"{prefix}n": len(v), f"{prefix}min": v[0], f"{prefix}p50": v[len(v) // 2],
                f"{prefix}p95": v[min(len(v) - 1, int(len(v) * 0.95))], f"{prefix}max": v[-1],
                f"{prefix}sum": sum(v)}


class Count:
    __slots__ = ("total",)

    def __init__(self) -> None:
        self.total = 0

    def summary(self) -> dict[str, float]:
        return {"total": self.total}


class _Once(Count):
    """Only remembers that it happened: no total."""

    def summary(self) -> dict[str, float]:
        return {}


def _signed(value: int, bits: int) -> int:
    half = 1 << (bits - 1)
    return ((value + half) & ((1 << bits) - 1)) - half


class RtpStats:
    """One RTP stream as it passes here: complete, in order, smooth?

    buffer_ms is how long the receiver must hold packets back to play them
    without a hole: how late each one is compared with the fastest one.
    freezes counts the video frames that came so late that the picture stood
    still, by WebRTC's rule: later than three times the usual frame interval,
    and than the usual plus 150 ms.
    short_ms is the audio that is not there: elapsed time minus packet time.
    """

    def __init__(self, clock: int, *, video: bool = False, pause_s: float | None = None) -> None:
        self._clock, self._video, self._pause = clock, video, pause_s
        self.packets = self.octets = self.missing = self.reordered = self.duplicates = 0
        self.depth_max = self.bursts = self.frames = self.freezes = 0
        self.gap_max = self.freeze_ms = self.elapsed = self.jitter = 0.0
        self.late, self.buffer, self.interval = Series(), Series(), Series()
        self._usual = 0.0                  # recent mean frame interval, ms
        self._frame_at: float | None = None
        self._ptimes: dict[int, int] = {}  # RTP ticks between two packets -> times seen
        self._holes: OrderedDict[int, float] = OrderedDict()   # missing seq -> noticed at
        self._ssrc: int | None = None
        self._restart()
        self._reported = time.monotonic()

    def _restart(self) -> None:
        self._top: int | None = None
        self._top_ts = 0
        self._last: tuple[float, int] | None = None
        self._fastest: float | None = None
        self._base_ts = 0
        self._holes.clear()

    def add(self, packet: bytes) -> bool:
        """Note a packet. True when a periodic report is due."""
        now = time.monotonic()
        seq, ts, ssrc = struct.unpack_from("!HII", packet, 2)
        self.packets += 1
        self.octets += len(packet)
        if ssrc != self._ssrc:
            self._ssrc = ssrc
            self._restart()
        if self._pause and self._last and now - self._last[0] > self._pause:
            self._restart()                # Talk was released: silence, not a hole
        if self._last is None:
            self.bursts += 1
            self._base_ts = ts
        else:
            gap = now - self._last[0]
            self.elapsed += gap
            self.gap_max = max(self.gap_max, gap * 1000)
            off = abs(gap - _signed(ts - self._last[1], 32) / self._clock)
            if off < 10:                   # RFC 3550 section 6.4.1
                self.jitter += (off - self.jitter) / 16
        self._last = (now, ts)
        lateness = now - _signed(ts - self._base_ts, 32) / self._clock
        if self._fastest is None or lateness < self._fastest or lateness > self._fastest + 10:
            self._fastest = lateness       # +10 s: the sender's clock restarted
        self.buffer.add((lateness - self._fastest) * 1000)
        self._order(seq, ts, now)
        if now - self._reported < STATS_EVERY_S:
            return False
        self._reported = now
        return True

    def _order(self, seq: int, ts: int, now: float) -> None:
        if self._top is None:
            self._top, self._top_ts = seq, ts
            self._frame(now)
            return
        ahead = _signed(seq - self._top, 16)
        if ahead > 0:
            if ahead <= 128:               # more is a restart, not a loss
                for i in range(1, ahead):
                    self._holes[(self._top + i) & 0xFFFF] = now
                    self.missing += 1
                while len(self._holes) > 512:
                    self._holes.popitem(last=False)
            step = _signed(ts - self._top_ts, 32)
            if ahead == 1 and step > 0 and (step in self._ptimes or len(self._ptimes) < 32):
                self._ptimes[step] = self._ptimes.get(step, 0) + 1
            if step:
                self._frame(now)
            self._top, self._top_ts = seq, ts
        elif seq in self._holes:
            self.late.add((now - self._holes.pop(seq)) * 1000)
            self.missing -= 1
            self.reordered += 1
            self.depth_max = max(self.depth_max, -ahead)
        else:
            self.duplicates += 1

    def _frame(self, now: float) -> None:
        if not self._video:
            return
        self.frames += 1
        if self._frame_at is not None:
            ms = (now - self._frame_at) * 1000
            self.interval.add(ms)
            if self._usual and ms > max(3 * self._usual, self._usual + 150):
                self.freezes += 1
                self.freeze_ms += ms
            else:
                self._usual += (ms - self._usual) / min(len(self.interval.values), 30)
        self._frame_at = now

    def summary(self) -> dict[str, float]:
        out = {"packets": self.packets, "missing": self.missing, "reordered": self.reordered,
               "duplicates": self.duplicates, "depth_max": self.depth_max,
               "elapsed_ms": self.elapsed * 1000, "gap_max_ms": self.gap_max,
               "jitter_ms": self.jitter * 1000,
               "kbps": self.octets * 8 / 1000 / self.elapsed if self.elapsed else 0.0,
               **self.late.summary("late_ms_"), **self.buffer.summary("buffer_ms_")}
        if self._video:
            out.update(frames=self.frames, freezes=self.freezes, freeze_ms=self.freeze_ms,
                       fps=self.frames / self.elapsed if self.elapsed else 0.0,
                       **self.interval.summary("interval_ms_"))
        elif self._ptimes:
            ptime = max(self._ptimes, key=self._ptimes.__getitem__) * 1000 / self._clock
            out["ptime_ms"] = ptime
            out["bursts"] = self.bursts
            out["short_ms"] = max(0.0, self.elapsed * 1000 - (self.packets - self.bursts) * ptime)
        return out


#: A 20 ms block louder than this is sound a person hears, not line noise.
HEARD_DBFS = -45.0


class Level:
    """How loud 20 ms blocks of 16-bit sound were. The blocks are not kept, only
    how loud the last 30 s were, for echo_lag; the file gets the totals."""

    KEEP = 1500

    def __init__(self) -> None:
        self.db = Series()
        self.heard = self.clipped = 0
        self.loudness: OrderedDict[int, float] = OrderedDict()   # 20 ms slot -> RMS

    def add(self, pcm: bytes) -> None:
        samples = array.array("h", pcm[:len(pcm) // 2 * 2])
        if not samples:
            return
        rms = math.sqrt(sum(s * s for s in samples) / len(samples))
        db = 20 * math.log10(max(rms, 1.0) / 32768)
        self.db.add(db)
        self.heard += db > HEARD_DBFS
        self.clipped += max(max(samples), -min(samples)) >= 32000
        self.loudness[int(time.monotonic() * 50)] = rms
        if len(self.loudness) > self.KEEP:
            self.loudness.popitem(last=False)

    def summary(self) -> dict[str, float]:
        return {"blocks": len(self.db.values), "heard": self.heard, "clipped": self.clipped,
                **self.db.summary("dbfs_")}


def echo_lag(sent: dict[int, float], heard: dict[int, float]) -> dict[str, float]:
    """How long our voice takes to come back through the panel's microphone: the
    panel leg and the relay, both ways. From loudness alone; {} when the panel
    cancels its echo or nobody spoke, that is without a clear match."""
    if len(sent) < 50 or len(heard) < 50:
        return {}
    slots = sorted(heard)
    best = (0.0, 0)
    for lag in range(3, 76):               # 60 ms to 1.5 s
        x = [sent.get(s - lag, 0.0) for s in slots]
        y = [heard[s] for s in slots]
        mx, my = sum(x) / len(x), sum(y) / len(y)
        spread = math.sqrt(sum((a - mx) ** 2 for a in x) * sum((b - my) ** 2 for b in y))
        if spread:
            best = max(best, (sum((a - mx) * (b - my) for a, b in zip(x, y, strict=True)) / spread, lag))
    return {"lag_ms": best[1] * 20, "match": best[0]} if best[0] >= 0.5 else {}


class Pacer:
    """The voice to the panel, one 20 ms slot after the other. A hole is a slot
    with nothing to send in the middle of speech: the person at the panel hears
    the voice break up. queue_ms is the delay of the voice waiting here."""

    HOLE_MAX = 10                          # slots; a longer pause is Talk released

    def __init__(self) -> None:
        self.voice = self.holes = self.hole_slots = 0
        self.queue = Series()
        self._empty: int | None = None     # empty slots since the last voice

    def tick(self, queued: int) -> None:
        if queued < 160:
            if self._empty is not None:
                self._empty += 1
            return
        if self._empty and self._empty <= self.HOLE_MAX:
            self.holes += 1
            self.hole_slots += self._empty
        self._empty = 0
        self.voice += 1
        self.queue.add(queued / 8)

    def summary(self) -> dict[str, float]:
        return {"voice_ms": self.voice * 20, "holes": self.holes, "hole_ms": self.hole_slots * 20,
                **self.queue.summary("queue_ms_")}


class PathDelay:
    """How long sound takes through the ffmpeg that encodes it: a block goes in
    with an RTP time and comes out with the same time on another clock. Both are
    counted from their first packet, so fed() must not see a packet sent before
    that ffmpeg listened: it never got it."""

    def __init__(self, clock_in: int, clock_out: int) -> None:
        self._in, self._out = clock_in, clock_out
        self._first_in: int | None = None
        self._first_out: int | None = None
        self._fed: OrderedDict[int, float] = OrderedDict()   # ms -> when it went in
        self.ms = Series()

    def fed(self, ts: int) -> None:
        if self._first_in is None:
            self._first_in = ts
        self._fed[round(_signed(ts - self._first_in, 32) * 1000 / self._in / 20)] = time.monotonic()
        while len(self._fed) > 100:
            self._fed.popitem(last=False)

    def out(self, ts: int) -> None:
        if self._first_out is None:
            self._first_out = ts
        at = self._fed.get(round(_signed(ts - self._first_out, 32) * 1000 / self._out / 20))
        if at is not None:
            self.ms.add((time.monotonic() - at) * 1000)

    def summary(self) -> dict[str, float]:
        return self.ms.summary("ms_")


def metric(kind, layer: str, name: str, ref: Ref | None, *args, **kw):
    """The metric of this name, created the first time (None while PAUSED)."""
    if ref == PAUSED:
        return None
    ref = ref or (_seq, 0)
    mine = _metrics.get(ref)
    if mine is None:
        mine = _metrics[ref] = {}
        while len(_metrics) > 64:          # whoever never said it was done
            _metrics.popitem(last=False)
    found = mine.get((layer, name))
    if found is None:
        found = mine[layer, name] = kind(*args, **kw)
    return found


@safe
def once(layer: str, name: str, ref: Ref | None = None, **meta) -> None:
    """Note an event the first time it happens in this call (or view)."""
    seen = metric(_Once, layer, name, ref)
    if seen is None:
        return
    seen.total += 1
    if seen.total == 1:
        event(layer, name, ref, **meta)


@safe
def sample(layer: str, name: str, value: float, ref: Ref | None = None) -> None:
    series = metric(Series, layer, name, ref)
    if series is not None:
        series.add(value)


@safe
def count(layer: str, name: str, n: int = 1, ref: Ref | None = None) -> None:
    counter = metric(Count, layer, name, ref)
    if counter is not None:
        counter.total += n


@safe
def rtp(layer: str, name: str, packet: bytes, clock: int, ref: Ref | None = None, **kw) -> None:
    """A packet of a media leg: "<name>_first", then "<name>_stats" as it goes on."""
    stats = metric(RtpStats, layer, name, ref, clock, **kw)
    if stats is None:
        return
    if not stats.packets:
        event(layer, f"{name}_first", ref, bytes=len(packet))
    bursts = stats.bursts
    if stats.add(packet):
        event(layer, f"{name}_stats", ref, **stats.summary())
    if stats.bursts > bursts > 0:
        event(layer, f"{name}_again", ref, bursts=stats.bursts)


@safe
def pacer(layer: str, name: str, queued: int, ref: Ref | None = None) -> None:
    found = metric(Pacer, layer, name, ref)
    if found is not None:
        found.tick(queued)


@safe
def path(layer: str, name: str, ts: int, ref: Ref | None = None, *, out: bool = False) -> None:
    """Sound going into its encoder (8 kHz clock), or coming out (48 kHz)."""
    found = metric(PathDelay, layer, name, ref, 8000, 48000)
    if found is not None:
        found.out(ts) if out else found.fed(ts)


@safe
def level(layer: str, name: str, pcm: bytes, ref: Ref | None = None) -> None:
    found = metric(Level, layer, name, ref)
    if found is not None:
        found.add(pcm)


@safe
def end(ref: Ref, layer: str) -> None:
    """This part of the call (or view) is over: its totals, as "<name>_total"."""
    mine = _metrics.get(ref) or {}
    for key in [k for k in mine if k[0] == layer]:
        found = mine.pop(key)
        if found.summary():
            _put(layer, f"{key[1]}_total", ref, None, found.summary())
    if not mine:
        _metrics.pop(ref, None)


@safe
def echo(ref: Ref, layer: str, sent: str, heard: str) -> None:
    """Before end(): look for the voice we sent in what the panel sends back."""
    mine = _metrics.get(ref) or {}
    a, b = mine.get((layer, sent)), mine.get((layer, heard))
    if a and b:
        a, b = dict(a.loudness), dict(b.loudness)
        _put(layer, "echo", ref, None, lambda: echo_lag(a, b))


# ─── what the phone and the pictures say ─────────────────────────────────────

@safe
def phone_report(layer: str, block: bytes, clock: int, ref: Ref | None = None) -> None:
    """A reception block (RFC 3550 section 6.4.1): how our stream reached the
    phone. Away from home it is the home hub's report: the leg from the hub to
    the phone is not in it."""
    lost, jitter, last_sr, delay = block[4], *struct.unpack_from("!3I", block, 12)
    meta = {"lost_pct": lost / 2.56, "lost_total": int.from_bytes(block[5:8], "big", signed=True),
            "jitter_ms": jitter * 1000 / clock}
    if last_sr:
        now = time.time()
        ntp = ((int(now) + 2_208_988_800) & 0xFFFF) << 16 | int(now % 1 * 65536)
        rtt = _signed(ntp - last_sr - delay, 32) * 1000 / 65536
        if 0 <= rtt < 10_000:
            meta["rtt_ms"] = rtt
    event(layer, "phone_report", ref, **meta)


def picture(jpeg: bytes | None) -> dict[str, int]:
    """Size of a JPEG: few bytes for many pixels is a grey picture."""
    if not isinstance(jpeg, bytes | bytearray):
        return {}
    out = {"bytes": len(jpeg)}
    i = 2
    while i + 9 < len(jpeg) and jpeg[i] == 0xFF:
        if 0xC0 <= jpeg[i + 1] <= 0xC2:
            out["height"], out["width"] = struct.unpack_from("!HH", jpeg, i + 5)
            break
        i += 2 + struct.unpack_from("!H", jpeg, i + 2)[0]
    return out


def video_size(sps: bytes | None) -> dict[str, int]:
    """Width and height in an SPS, with the re-encoder's parser if it is loaded."""
    parser = sys.modules.get(f"{__package__}.homekit_transcode")
    size = parser._sps_dimensions(sps) if parser and sps else None
    return {"width": size[0], "height": size[1]} if size else {}


# ─── probes ──────────────────────────────────────────────────────────────────

@safe
def watch_tls(ctx, started: float) -> None:
    """Note when TCP is up and TLS begins. asyncio.open_connection does both in one
    await; it asks the context for its TLS object as soon as TCP has connected."""
    wrap = ctx.wrap_bio

    def wrap_bio(*args, **kwargs):
        event("sip", "tcp_connected", NO_CALL, ms=ms_since(started))
        return wrap(*args, **kwargs)

    ctx.wrap_bio = wrap_bio


def cpu_ms(proc) -> float:
    """CPU time a child process has used so far (Linux), 0 when unknown. One read
    of /proc, which is memory: it does not wait for a disk."""
    try:
        with open(f"/proc/{int(proc.pid)}/stat", encoding="ascii", errors="replace") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) * 1000 / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, TypeError, AttributeError):
        return 0.0
