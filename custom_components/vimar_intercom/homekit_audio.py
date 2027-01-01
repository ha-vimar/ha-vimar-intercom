"""Two-way audio bridge between the phone and the intercom.

Kept apart from the accessory because it depends on neither Home Assistant nor
pyhap: it is tested on its own, with real ffmpeg and real SRTP packets.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import shutil
import socket
import struct
import tempfile
import threading
import time
from collections import deque

from . import media_handler as media
from . import perf_trace as trace
from .const import DECODER_CONCEALMENT
from .srtp import SRTCPContext, SRTPContext

_LOGGER = logging.getLogger(__name__)

# ffmpeg stamps Opus RTP at 48 kHz whatever the real sample rate (RFC 7587).
# HomeKit expects the clock at the negotiated rate. We convert in both
# directions. Home Assistant's proxy applies the same fix.
OPUS_RTP_CLOCK = 48000
# Payload type of the phone audio as it reaches our decoder. We fix it
# ourselves, so the decoder SDP can be written before we know what the phone
# will pick.
TALK_PT = 110
# 20 ms of 8 kHz, 16-bit mono PCM: one RTP packet of the outdoor station.
PCM_FRAME = 320
PCM_FRAME_MS = 20
# A voice decoder that fails to start is tried again at most once a second,
# and after this many failures in a row not again for the same view.
TALK_RELAUNCH_S = 1.0
TALK_MAX_FAILURES = 5
# ffmpeg's RTP input exits after ~10 s without packets ("Operation timed out").
# Sending a valid 20 ms Opus silence frame every 5 s while idle keeps the
# decoder warm across pauses between Talk presses, avoiding a ~400 ms cold
# restart burst that overflows the TX queue and clips the opening syllables.
TALK_KEEPALIVE_S = 5.0
_OPUS_SILENCE = b"\xf8\xff\xfe"  # RFC 6716 20 ms 48 kHz silence (decodes to 320 zero bytes)
# Voice-answer gate for HomeKit Talk. Unlike /audio_ws, iOS only transmits
# audio RTP once the user presses Talk, yet upstream reused VOICE_RMS=800 with
# an instant reset on any single quiet 20 ms frame (200 ms unbroken). Natural
# conversational words ("Pronto?", "Sì?") contain 20-60 ms stop-consonant dips
# and often sit around RMS 450-800 on iPhone mic AGC, so 0 of 33 rings in the
# field answered under the old rule. Here 400 stays well above room noise (200)
# while tolerating consonant dips up to 60 ms; a real pause (>60 ms) still
# resets the counter so short clicks or taps never trigger an answer.
HOMEKIT_VOICE_RMS = 400
HOMEKIT_VOICE_ANSWER_MS = 120
HOMEKIT_VOICE_GAP_MS = 60
# Wall-clock silence between decoded PCM frames beyond which _note_voice resets
# its accumulator: iOS stops transmitting RTP completely when Talk is released
# (so no quiet PCM frames arrive), and keepalives only inject 20 ms every 5 s.
# 350 ms safely bridges 20 ms and 60 ms HomeHub bursts plus decoder jitter,
# while resetting across separate Talk presses.
HOMEKIT_VOICE_WALL_GAP_S = 0.35
# Bounded pre-answer Talk voice buffer (240 ms = 12 x 20 ms PCM frames).
# HOMEKIT_VOICE_ANSWER_MS (120 ms) exceeds media_handler's 80 ms LAN TX queue
# cap, so forwarding directly while ringing clipped at least 40 ms of the
# opening word before async_answer() even ran. Holding speech locally until
# the ring is answered, flushing into media.send_audio(..., max_bytes=PRE_ANSWER_TX_MAX),
# and returning to the normal low-latency cap once tx_buf drains preserves the
# first syllable without inflating steady-state conversational latency.
PRE_ANSWER_MAX_FRAMES = 12
PRE_ANSWER_TX_MAX = PRE_ANSWER_MAX_FRAMES * 160   # 1920 B (240 ms of 8 kHz μ-law)
PRE_ANSWER_DRAIN_WINDOW_S = 2.0
PRE_ANSWER_SHRINK_EVERY = 10  # step down 160 B every 10 frames (200 ms) past drain window
# A Talk backlog standing this long is not jitter (see _drain_standing_backlog).
TALK_BACKLOG_S = 0.5
# ffmpeg binds the ports of an SDP input on every address unless told
# otherwise (the RTCP port did, on ffmpeg 8.1). Our inputs only ever come
# from this host.
LOOPBACK_INPUT = ("-localaddr", "127.0.0.1")


# ─── RTP helpers ────────────────────────────────────────────────────


# NTP epoch offset (1900 → 1970) and audio RTCP Sender Report cadence.
# Mirrors DirectVideo (homekit_video.py): without audio SRs iOS / HomeHub has
# no wall-clock NTP↔RTP mapping for the audio stream and cannot lip-sync it
# against the video stream's SRs.
_NTP_EPOCH = 2208988800
SR_INTERVAL = 2.0

_MASK32 = 0xFFFFFFFF


def _rtp_payload_len(packet: bytes) -> int:
    """Payload length of an RTP packet (skipping CSRC, extension and padding)."""
    bounds = media.rtp_payload_bounds(packet)
    return 0 if bounds is None else bounds[1] - bounds[0]


def _signed16(value: int) -> int:
    value &= 0xFFFF
    return value - 0x10000 if value & 0x8000 else value


def _signed32(value: int) -> int:
    value &= _MASK32
    return value - (1 << 32) if value & 0x80000000 else value


class TimestampScaler:
    """Moves RTP timestamps from one clock to another (× num/den).

    Relative to a base, not ``ts * num // den`` on its own: that jumps when the
    input wraps at 2^32 (every 25 hours at 48 kHz, but ffmpeg and the phone
    start from a random value, so it can come at any moment).
    """

    def __init__(self, num: int, den: int) -> None:
        self._num, self._den = num, den
        self._base_in: int | None = None
        self._base_out = 0

    def reanchor(self, in_ts: int, out_ts: int) -> None:
        """Reset the input→output clock mapping (e.g. after talk keepalives)."""
        self._base_in, self._base_out = in_ts & _MASK32, out_ts & _MASK32

    def __call__(self, packet: bytes) -> bytearray:
        out = bytearray(packet)
        ts = struct.unpack_from("!I", out, 4)[0]
        if self._base_in is None:
            self._base_in, self._base_out = ts, (ts * self._num // self._den) & 0xFFFFFFFF
        delta = _signed32(ts - self._base_in)
        scaled = (self._base_out + delta * self._num // self._den) & 0xFFFFFFFF
        if abs(delta) > 1 << 30:
            # Move the base along before the difference itself wraps.
            self._base_in, self._base_out = ts, scaled
        struct.pack_into("!I", out, 4, scaled)
        return out


def set_payload_type(packet: bytearray, pt: int) -> bytearray:
    """Change the payload type and leave the marker bit alone."""
    packet[1] = (packet[1] & 0x80) | (pt & 0x7F)
    return packet


def is_rtcp(packet: bytes) -> bool:
    """RTCP multiplexed on the same port as RTP (RFC 5761 §4: PT 64..95 -> 192..223).

    Covers SR (200), RR (201), SDES (202), BYE (203), APP (204), RTPFB (205),
    PSFB (206), and RFC 3611 XR (207, sent by iOS/HomeKit), while never
    overlapping dynamic RTP payload types 96..127 (96..127 or 224..255 with M=1)
    or PCMU (0 / 128).
    """
    return len(packet) >= 2 and 192 <= packet[1] <= 223


# Ports handed out for an ffmpeg that may not have bound them yet. None is
# handed out again meanwhile: the transcoder's and a view's ffmpeg start within
# milliseconds of each other, and one got "bind failed: Address in use".
_RESERVED: dict[int, float] = {}
RESERVE_SECONDS = 10.0
# The audio tap picks its port in an executor thread, the transcoder and the
# talk decoder on the event loop: the probe and the reservation are one step.
_RESERVE_LOCK = threading.Lock()


def _ephemeral_port() -> int:
    """A port the kernel considers free right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def free_udp_port() -> int:
    """An even loopback UDP port with the next one free too, for an ffmpeg RTP
    input: ffmpeg binds the port and port + 1 (RTCP). Free now: we close it and
    ffmpeg reopens it, so call it right before starting that ffmpeg. A pair
    handed out in the last RESERVE_SECONDS is not handed out again."""
    with _RESERVE_LOCK:
        now = time.monotonic()
        for port, at in list(_RESERVED.items()):
            if now - at > RESERVE_SECONDS:
                del _RESERVED[port]
        for _ in range(50):
            port = _ephemeral_port() & ~1
            if port in _RESERVED:
                continue
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as a, \
                        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as b:
                    a.bind(("127.0.0.1", port))
                    b.bind(("127.0.0.1", port + 1))
            except OSError:
                continue
            _RESERVED[port] = now
            return port
        raise OSError("no free UDP port pair on loopback")


def write_sdp(prefix: str, text: str) -> str:
    """A private temporary SDP file (mode 0600, a name nobody can guess or
    plant a symlink on). Blocking: run it in an executor."""
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".sdp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    return path


@functools.lru_cache(maxsize=1)
def ffmpeg_binary() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


class _Datagrams(asyncio.DatagramProtocol):
    """A UDP endpoint that hands every packet to a function."""

    def __init__(self, on_packet) -> None:
        self._on_packet = on_packet

    def datagram_received(self, data: bytes, addr) -> None:
        self._on_packet(data, addr)

    def error_received(self, exc: Exception) -> None:
        # ICMP "port unreachable" and similar: on loopback, while an ffmpeg
        # starts or stops, they are normal and do not go to the log.
        pass


# ─── The audio bridge: both directions on a single port ────────────


class AudioBridge:
    """Voice in both directions, on the port we announced to the phone.

    A single socket toward the phone, because symmetric RTP requires it: the
    street audio leaves from it, and the answering person's voice arrives on it.

    - street → phone: ffmpeg encodes Opus and sends plain RTP to a local
      socket. Here we fix the clock, encrypt and send.
    - phone → street: we decrypt, set the clock back to 48 kHz and pass the
      packet to a second ffmpeg that decodes to 8 kHz PCM. The PCM goes to the
      outdoor station through ``on_pcm`` (that is, ``media.send_audio``).
    """

    trace_ref = trace.NO_CALL    # the view, for the trace
    _trace_rtcp: SRTCPContext | None = None

    # Since when the Talk queue has stood above one packet, and whether it is
    # being drained (see _drain_standing_backlog).
    _backlog_since: float | None = None
    _backlog_draining = False

    def __init__(self, phone_sock: socket.socket, phone_addr: tuple[str, int],
                 srtp_key_b64: str, rate_hz: int, on_pcm, on_first_voice=None) -> None:
        self._phone_sock = phone_sock
        # Called once, at the first voice packet from the phone (Talk pressed):
        # the phone sends no audio at all while Talk is off.
        self._on_first_voice = on_first_voice
        # Called once, as the first audio packet leaves for the phone (the
        # view's timeline).
        self.on_first_audio = None
        # Optional 3-state predicate returning "hold" (dialog negotiating /
        # audio TX not ready yet), "deliver" (current generation + audio TX
        # ready), or "discard" (closing or stale call generation).
        self.talk_mode = None
        # Legacy boolean predicate kept for isolated unit tests.
        self.pre_answer_check = None
        self._pre_answer_buf: deque[bytes] = deque(maxlen=PRE_ANSWER_MAX_FRAMES)
        self._pre_answer_cap = 0
        self._pre_answer_drain_until = 0.0
        self._pre_answer_shrink_ticks = 0
        self._voice_fired = False
        self._loud_ms = 0
        self._quiet_ms = 0
        self._last_voice_at: float | None = None
        self._phone_addr = phone_addr
        self._rate = rate_hz
        self._on_pcm = on_pcm
        # Two contexts: the rollover counter is per direction.
        self._tx = SRTPContext(srtp_key_b64)
        self._rx = SRTPContext(srtp_key_b64)
        self._tx_rtcp = SRTCPContext(srtp_key_b64)
        if trace.ON:
            self._trace_rtcp = SRTCPContext(srtp_key_b64)
        # ffmpeg picks the SSRC (-ssrc). We learn it from the first packet.
        self._ssrc: int | None = None
        self._phone_tr: asyncio.DatagramTransport | None = None
        self._enc_tr: asyncio.DatagramTransport | None = None
        self._talk_tr: asyncio.DatagramTransport | None = None
        self._enc_sender = None
        self._talk_port = 0
        self._talk_sdp = ""
        self._talk_proc: asyncio.subprocess.Process | None = None
        self._talk_ready = False
        self._talk_starting = False
        self._talk_pending: deque[bytes] = deque(maxlen=100)
        self._talk_next_launch = 0.0
        self._talk_failures = 0
        # Decoder-facing RTP tracking for silence keepalives and SSRC/pause continuity.
        self._talk_ssrc: int | None = None
        self._last_phone_ssrc: int | None = None
        self._talk_next_seq: int | None = None
        self._talk_seq_offset = 0
        self._talk_last_ts: int | None = None
        self._talk_last_at = 0.0
        self._talk_keepalive_sent = False
        self._talk_prewarmed = False
        self._talk_want_prewarm = False
        self._stopping = False
        self._tasks: set[asyncio.Task] = set()
        # Timestamps: to the phone at the negotiated rate, to the decoder at 48 kHz.
        self._to_phone_clock = TimestampScaler(rate_hz, OPUS_RTP_CLOCK)
        self._to_decoder_clock = TimestampScaler(OPUS_RTP_CLOCK, rate_hz)
        # State for periodic audio RTCP Sender Reports (RFC 3550 §6.4.1).
        self._last_rtp_ts: int | None = None
        self._last_rtp_mono: float | None = None
        self._tx_octets = 0
        self._sr_sent = False
        self._sr_task: asyncio.Task | None = None
        self.encoder_port = 0
        self.stats = {"to_phone": 0, "from_phone": 0, "auth_fail": 0, "replayed": 0,
                      "pcm_frames": 0, "sr_sent": 0}

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        self._phone_tr, _ = await loop.create_datagram_endpoint(
            lambda: _Datagrams(self._from_phone), sock=self._phone_sock)
        self._enc_tr, _ = await loop.create_datagram_endpoint(
            lambda: _Datagrams(self._from_encoder), local_addr=("127.0.0.1", 0))
        self.encoder_port = self._enc_tr.get_extra_info("sockname")[1]
        self._talk_tr, _ = await loop.create_datagram_endpoint(
            lambda: _Datagrams(lambda *_: None), local_addr=("127.0.0.1", 0))
        # The voice decoder starts lazily on the first voice packet unless
        # prewarm_talk() is called by the accessory when a view opens.

    def prewarm_talk(self) -> None:
        """Start the Talk Opus→PCM decoder in the background as soon as a view
        opens so the first Talk press pays 0 ms cold-spawn latency and avoids
        accumulating a standing queue burst in media_handler.tx_buf.

        Once ffmpeg binds its UDP port, a single 20 ms Opus silence packet
        initializes the decoder and _keep_talk_alive() keeps it warm across
        idle gaps (>10 s) until the user presses Talk. Decoded silence from
        prewarm keepalives is discarded by _pump_pcm() until real phone audio
        arrives, and _prepare_talk_packet() seamlessly re-anchors seq/ts onto
        the live phone SSRC on the first utterance.
        """
        if (self._talk_ready or self._talk_starting or self._stopping
                or self._talk_failures >= TALK_MAX_FAILURES):
            return
        self._talk_want_prewarm = True
        self._talk_starting = True
        self._track(self._start_talk_decoder())

    def _track(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    _LOGGER.error("HomeKit audio background task failed", exc_info=exc)

        task.add_done_callback(_done)
        return task

    def _deliver_voice(self, packet: bytes) -> None:
        """Send the voice to the decoder, (re)starting it if it is not running."""
        if self._talk_ready and self._talk_tr:
            try:
                self._talk_tr.sendto(packet, ("127.0.0.1", self._talk_port))
            except OSError as err:
                _LOGGER.debug("HomeKit: failed to send talk packet to decoder: %s", err)
            return
        # Meanwhile we hold it back, so the first syllable is not lost.
        self._talk_pending.append(packet)
        if (not self._talk_starting and not self._stopping
                and self._talk_failures < TALK_MAX_FAILURES):
            self._talk_starting = True
            self._track(self._start_talk_decoder())

    async def _start_talk_decoder(self) -> None:
        """Launch the decoder, at most once a second, and give up on this view
        after TALK_MAX_FAILURES failures in a row."""
        loop = asyncio.get_running_loop()
        try:
            delay = self._talk_next_launch - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            self._talk_next_launch = loop.time() + TALK_RELAUNCH_S
            try:
                ok = await self._launch_talk_decoder()
            except OSError as err:
                _LOGGER.debug("HomeKit: voice decoder did not start: %s", err)
                ok = False
        finally:
            self._talk_starting = False
        if ok:
            self._talk_failures = 0
            return
        self._talk_failures += 1
        if self._talk_failures >= TALK_MAX_FAILURES and not self._stopping:
            _LOGGER.warning("HomeKit: the voice decoder failed to start %d times, "
                            "the phone's voice will not reach the intercom in this view",
                            self._talk_failures)

    async def _launch_talk_decoder(self) -> bool:
        """Start the voice decoder. True once it listens."""
        loop = asyncio.get_running_loop()
        started = time.monotonic()
        if trace.ON:
            trace.event("talk", "decoder_spawn", self.trace_ref, prewarm=self._talk_want_prewarm)
        if self._talk_sdp:
            await loop.run_in_executor(None, _unlink, self._talk_sdp)
            self._talk_sdp = ""
        # The port is picked here, right before ffmpeg takes it, not when the
        # view opened: the longer it stays free, the likelier someone else takes it.
        self._talk_port = free_udp_port()
        sdp = (
            "v=0\r\n"
            "o=- 0 0 IN IP4 127.0.0.1\r\n"
            "s=Vimar talkback\r\n"
            "c=IN IP4 127.0.0.1\r\n"
            "t=0 0\r\n"
            f"m=audio {self._talk_port} RTP/AVP {TALK_PT}\r\n"
            f"a=rtpmap:{TALK_PT} opus/48000/2\r\n"
        )
        # Shielded: a stop() that cancels us while the executor writes the
        # file would otherwise leave it behind, its name never assigned.
        written = loop.run_in_executor(None, write_sdp, "vimar_intercom_talk_", sdp)
        try:
            self._talk_sdp = await asyncio.shield(written)
        except asyncio.CancelledError:
            written.add_done_callback(_unlink_when_written)
            raise
        if self._stopping:
            return False
        self._talk_proc = await asyncio.create_subprocess_exec(
            ffmpeg_binary(), "-hide_banner", "-nostats", "-loglevel", "warning",
            "-protocol_whitelist", "file,udp,rtp",
            # The codec is declared in the SDP, so there is nothing to probe.
            # Every tenth of a second here is a tenth of delay on the answering voice.
            "-analyzeduration", "0", "-probesize", "32",
            # A lost packet must not stall the voice. ffmpeg waits 100 ms for
            # it by default. 40 ms is enough for packets that are only late.
            "-max_delay", "40000",
            *LOOPBACK_INPUT, "-i", self._talk_sdp,
            "-f", "s16le", "-ac", "1", "-ar", "8000", "pipe:1",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        proc = self._talk_proc
        self._track(self._pump_pcm())
        self._track(log_stderr(proc, "ffmpeg voice", timeout_is_normal=True))
        # Ready once it listens. Then we give it what we held back.
        waited = 0.0
        while not port_bound(self._talk_port) and waited < 3.0:
            if proc.returncode is not None or self._stopping:
                return False
            await asyncio.sleep(0.01)
            waited += 0.01
        if proc.returncode is not None or self._stopping or not port_bound(self._talk_port):
            if self._talk_proc is proc:
                self._talk_proc = None
            await stop_ffmpeg(proc, fast=True)
            return False
        self._talk_ready = True
        if trace.ON:
            trace.event("talk", "decoder_ready", self.trace_ref, ms=trace.ms_since(started))
        while self._talk_pending and self._talk_tr:
            try:
                self._talk_tr.sendto(self._talk_pending.popleft(),
                                     ("127.0.0.1", self._talk_port))
            except OSError as err:
                _LOGGER.debug("HomeKit: failed to flush talk packet to decoder: %s", err)
                break
        want_prewarm = self._talk_want_prewarm
        self._talk_want_prewarm = False
        if want_prewarm and self._talk_ssrc is None and not self._stopping:
            # Pre-warmed before any phone voice arrived: seed a synthetic
            # stream and send one 20 ms Opus silence packet so ffmpeg opens its
            # Opus decoder right away and _keep_talk_alive() prevents a 10 s
            # RTP read timeout while waiting for the first Talk press.
            self._talk_ssrc = int.from_bytes(os.urandom(4), "big") or 1
            self._talk_next_seq = 0
            self._talk_last_ts = 0
            self._talk_last_at = time.monotonic()
            self._talk_prewarmed = True
            self._send_talk_keepalive()
        self._track(self._watch_talk_decoder(proc))
        self._track(self._keep_talk_alive(proc))
        return True

    async def _watch_talk_decoder(self, proc) -> None:
        """When it exits (unexpected error or timeout), it restarts at the next "Talk"."""
        await proc.wait()
        if self._talk_proc is proc:
            self._talk_ready = False
            self._talk_proc = None
            self._talk_ssrc = self._last_phone_ssrc = None
            self._talk_next_seq = self._talk_last_ts = None
            self._talk_seq_offset = 0
            self._talk_keepalive_sent = False
            self._talk_prewarmed = False
            if not self._stopping:
                _LOGGER.debug("HomeKit: voice decoder stopped "
                              "(no voice for a while), it restarts on the next one")

    def _send_talk_keepalive(self) -> bool:
        """Send one 20 ms Opus silence packet to keep ffmpeg's RTP input from
        timing out after 10 s of silence between Talk presses."""
        if (not self._talk_ready or self._talk_tr is None
                or self._talk_ssrc is None or self._talk_next_seq is None
                or self._talk_last_ts is None):
            return False
        now = time.monotonic()
        elapsed = min(300.0, max(0.02, now - self._talk_last_at))
        ts = (self._talk_last_ts + max(960, int(elapsed * OPUS_RTP_CLOCK))) & _MASK32
        seq = self._talk_next_seq
        pkt = struct.pack("!BBHII", 0x80, TALK_PT, seq, ts, self._talk_ssrc) + _OPUS_SILENCE
        try:
            self._talk_tr.sendto(pkt, ("127.0.0.1", self._talk_port))
        except OSError as err:
            _LOGGER.debug("HomeKit: talk keepalive send failed: %s", err)
            return False
        self._talk_next_seq = (seq + 1) & 0xFFFF
        self._talk_last_ts = ts
        self._talk_last_at = now
        self._talk_keepalive_sent = True
        return True

    async def _keep_talk_alive(self, proc) -> None:
        """Send silence keepalives at most TALK_KEEPALIVE_S after the last packet.

        Sleeps only the remaining time (``TALK_KEEPALIVE_S - elapsed``) instead
        of a blind fixed interval so a voice burst ending right after a wakeup
        can never stretch the silent gap to ~2 * TALK_KEEPALIVE_S (10 s) and
        trigger ffmpeg's RTP read timeout.
        """
        try:
            while self._talk_proc is proc and self._talk_ready and not self._stopping:
                elapsed = time.monotonic() - self._talk_last_at
                wait = TALK_KEEPALIVE_S - elapsed
                if wait > 0:
                    await asyncio.sleep(min(wait, TALK_KEEPALIVE_S))
                    continue
                if self._talk_proc is not proc or not self._talk_ready or self._stopping:
                    break
                self._send_talk_keepalive()
                await asyncio.sleep(TALK_KEEPALIVE_S)
        except asyncio.CancelledError:
            pass

    def _prepare_talk_packet(self, plain: bytes) -> bytes:
        """Rewrite phone RTP into a continuous 48 kHz TALK_PT stream for our
        decoder, re-anchoring sequence/timestamp after keepalives or SSRC swaps.

        When the phone changes SSRC (e.g. a new Talk press or iOS audio route
        change), its new RTP stream starts at a random 32-bit timestamp
        (RFC 3550 §5.1) — either behind or up to +12.4 hours ahead of the prior
        stream. Re-anchoring BEFORE TimestampScaler runs keeps the decoder on
        one continuous wall-clock-paced timeline in both directions.
        """
        phone_seq, phone_ts, ssrc = struct.unpack_from("!HII", plain, 2)
        now = time.monotonic()
        # Re-anchor when the phone switches SSRC OR when the first real phone
        # packet takes over from a prewarmed synthetic keepalive stream.
        ssrc_changed = (
            (self._last_phone_ssrc is not None and ssrc != self._last_phone_ssrc)
            or (self._last_phone_ssrc is None and self._talk_last_ts is not None)
        )
        if self._talk_ssrc is None:
            self._talk_ssrc = ssrc
        if ssrc_changed and self._talk_last_ts is not None:
            elapsed = min(300.0, max(0.02, now - self._talk_last_at))
            anchor_ts = (self._talk_last_ts + max(960, int(elapsed * OPUS_RTP_CLOCK))) & _MASK32
            self._to_decoder_clock.reanchor(phone_ts, anchor_ts)
        packet = set_payload_type(self._to_decoder_clock(plain), TALK_PT)
        dec_ts = struct.unpack_from("!I", packet, 4)[0]
        if self._talk_keepalive_sent or ssrc_changed:
            if self._talk_next_seq is not None:
                self._talk_seq_offset = (self._talk_next_seq - phone_seq) & 0xFFFF
            if (not ssrc_changed and self._talk_last_ts is not None
                    and _signed32(dec_ts - self._talk_last_ts) <= 0):
                dec_ts = (self._talk_last_ts + 960) & _MASK32
                self._to_decoder_clock.reanchor(phone_ts, dec_ts)
            self._talk_keepalive_sent = False
        self._last_phone_ssrc = ssrc
        dec_seq = (phone_seq + self._talk_seq_offset) & 0xFFFF
        struct.pack_into("!HII", packet, 2, dec_seq, dec_ts, self._talk_ssrc)
        if self._talk_next_seq is None or _signed16(dec_seq - self._talk_next_seq) >= 0:
            self._talk_next_seq = (dec_seq + 1) & 0xFFFF
        if self._talk_last_ts is None or _signed32(dec_ts - self._talk_last_ts) > 0:
            self._talk_last_ts = dec_ts
        self._talk_last_at = now
        return bytes(packet)

    def mute(self) -> None:
        """Synchronously silence callbacks and Talk PCM forwarding as soon as a
        session begins closing, before awaiting subprocess termination."""
        self._stopping = True
        self._on_first_voice = None
        self.on_first_audio = None
        self.clear_pre_answer()

    def new_ring(self) -> None:
        """The same visitor rang again and the view moves to that ring: Talk
        can answer it as it could the first one."""
        self._voice_fired = False
        self._loud_ms = self._quiet_ms = 0
        self._last_voice_at = None
        self.clear_pre_answer()

    def clear_pre_answer(self) -> None:
        """Discard any buffered pre-answer Talk speech (on close, gen change,
        or failed answer) and restore the normal TX cap."""
        buf_q = getattr(self, "_pre_answer_buf", None)
        if buf_q is not None:
            buf_q.clear()
        self._pre_answer_cap = 0
        self._pre_answer_drain_until = 0.0
        self._pre_answer_shrink_ticks = 0
        self._backlog_since = None
        self._backlog_draining = False

    def _uses_media_send_audio(self) -> bool:
        return (
            self._on_pcm is media.send_audio
            or (isinstance(self._on_pcm, functools.partial) and self._on_pcm.func is media.send_audio)
        )

    def _resolve_talk_mode(self) -> str:
        if getattr(self, "_stopping", False):
            return "discard"
        mode_fn = getattr(self, "talk_mode", None)
        if mode_fn is not None:
            return mode_fn()
        check = getattr(self, "pre_answer_check", None)
        if check is not None and check():
            return "hold"
        return "deliver"

    def _normal_tx_cap(self) -> int:
        if isinstance(self._on_pcm, functools.partial) and self._on_pcm.func is media.send_audio:
            return max(media._TX_MAX, int(self._on_pcm.keywords.get("max_bytes") or 0))
        return media._TX_MAX

    def _packet_ulaw(self) -> int:
        """Bytes of μ-law in one of the phone's packets: 160 at 20 ms, 480 at the
        Home Hub's 60 ms. Read back from the cap the accessory sized for that
        packet time (media.tx_cap_for: two packets plus one 20 ms slot)."""
        cap = self._normal_tx_cap()
        return (cap - 160) // 2 if cap > media._TX_MAX else 160

    def _drain_standing_backlog(self, frame: bytes) -> bool:
        """True: drop this quiet frame, the Talk queue is running late.

        Voice comes in and goes out at the same rate, so whatever one network
        stall piles up in tx_buf stays there: after a single 120 ms stall the
        voice reached the panel 60 ms late (80 ms at 60 ms packets) until Talk
        was released. Once more than one packet has been waiting ahead of the
        new speech for TALK_BACKLOG_S without a break, the pauses between
        words are skipped until one packet is left. That one is not backlog: a
        60 ms burst fills it by itself, and it absorbs the next jitter.
        Frames of speech are never dropped here.
        """
        ap = media.audio_proto
        if (ap is None or not self._uses_media_send_audio()
                or media.voice_queued(ap, self) <= self._packet_ulaw()):
            self._backlog_since = None
            self._backlog_draining = False
            return False
        now = time.monotonic()
        if self._backlog_since is None:
            self._backlog_since = now
        if now - self._backlog_since >= TALK_BACKLOG_S:
            self._backlog_draining = True
        return self._backlog_draining and media.rms(frame) < HOMEKIT_VOICE_RMS

    def _emit_pcm_frame(self, frame: bytes, *, max_bytes: int | None = None) -> None:
        if self._uses_media_send_audio():
            # source: two views speaking at once are mixed, not queued together.
            media.send_audio(frame, max_bytes=max(max_bytes or 0, self._normal_tx_cap()), source=self)
        else:
            self._on_pcm(frame)
        self.stats["pcm_frames"] += 1

    def flush_pre_answer(self) -> int:
        """Release buffered pre-answer Talk speech into the intercom TX queue
        once the same dialog has a valid transmit-enabled audio destination.

        Keeps buffering while talk_mode is 'hold' (or media TX is not ready yet,
        e.g. offerless 180 Ringing awaiting ACK SDP), clears on 'discard', and
        returns the number of frames flushed."""
        mode = self._resolve_talk_mode()
        if mode == "discard":
            self.clear_pre_answer()
            return 0
        if mode == "hold":
            return 0
        if self._uses_media_send_audio() and not media.audio_tx_ready():
            return 0
        buf_q = getattr(self, "_pre_answer_buf", None)
        if not buf_q:
            return 0
        frames = list(buf_q)
        buf_q.clear()
        if trace.ON:
            trace.event("talk", "held_voice_sent", self.trace_ref, ms=len(frames) * PCM_FRAME_MS)
        normal_cap = self._normal_tx_cap()
        for frame in frames:
            self._emit_pcm_frame(frame, max_bytes=PRE_ANSWER_TX_MAX)
        ap = media.audio_proto
        queued = media.voice_queued(ap, self) if ap is not None else len(frames) * 160
        # Even when 120 ms fits the Home Hub's 140 ms cap, the next
        # 60 ms burst can arrive before the first pacer tick.
        self._pre_answer_cap = min(PRE_ANSWER_TX_MAX, max(normal_cap, queued))
        self._pre_answer_drain_until = time.monotonic() + PRE_ANSWER_DRAIN_WINDOW_S
        self._pre_answer_shrink_ticks = 0
        self._backlog_since = None    # this burst has its own drain (_forward_live_pcm)
        self._backlog_draining = False
        return len(frames)

    def _forward_live_pcm(self, frame: bytes, *, burst_remaining_ulaw: int = 0) -> None:
        """Forward one live 20 ms PCM frame while draining any pre-answer burst
        smoothly without clipping at the normal-cap boundary (including across
        multi-frame 60 ms HomeHub bursts)."""
        cap = getattr(self, "_pre_answer_cap", 0)
        if cap <= 0:
            if not self._drain_standing_backlog(frame):
                self._emit_pcm_frame(frame)
            elif trace.ON:
                trace.count("talk", "pauses_skipped", 1, self.trace_ref)
            return
        normal_cap = self._normal_tx_cap()
        ap = media.audio_proto
        frame_ulaw = len(frame) // 2
        if ap is None:
            self._pre_answer_cap = 0
            self._pre_answer_drain_until = 0.0
            self._emit_pcm_frame(frame)
            return
        queued = media.voice_queued(ap, self)
        # Restore the normal cap only when POST-ENQUEUE occupancy for the
        # entire current decoded burst fits within normal_cap, so neither a
        # 20 ms LAN frame at 640 B nor a 60 ms HomeHub burst at 960 B clips.
        if queued + frame_ulaw + burst_remaining_ulaw <= normal_cap:
            self._pre_answer_cap = 0
            self._pre_answer_drain_until = 0.0
            self._emit_pcm_frame(frame)
            return
        # Drop quiet inter-word frames while excess pre-answer backlog remains
        # so the pacer drains back toward normal_cap with zero clipped speech.
        if media.rms(frame) < HOMEKIT_VOICE_RMS:
            self._pre_answer_cap = max(normal_cap, min(cap, queued))
            return
        post_need = min(PRE_ANSWER_TX_MAX, queued + frame_ulaw + burst_remaining_ulaw)
        now = time.monotonic()
        drain_until = getattr(self, "_pre_answer_drain_until", 0.0)
        if now >= drain_until:
            # Continuous speech past the drain window: reduce the temporary cap
            # gradually (160 B / 200 ms) instead of an abrupt cliff.
            ticks = getattr(self, "_pre_answer_shrink_ticks", 0) + 1
            if ticks >= PRE_ANSWER_SHRINK_EVERY:
                ticks = 0
                cap = max(normal_cap, cap - 160)
            self._pre_answer_shrink_ticks = ticks
        else:
            cap = max(normal_cap, post_need)
        self._pre_answer_cap = cap
        self._emit_pcm_frame(frame, max_bytes=cap)

    def _from_encoder(self, data: bytes, addr) -> None:
        """Street → phone: from the encoding ffmpeg to the phone, encrypted."""
        if getattr(self, "_stopping", False) or len(data) < 12 or is_rtcp(data) or not self._phone_tr:
            return
        # Only our ffmpeg: the first sender that writes to this socket.
        if self._enc_sender is None:
            self._enc_sender = addr
        elif addr != self._enc_sender:
            return
        if self._ssrc is None:
            self._ssrc = struct.unpack_from("!I", data, 8)[0]
        packet = self._to_phone_clock(data)
        try:
            self._phone_tr.sendto(self._tx.protect(bytes(packet)), self._phone_addr)
        except OSError as err:
            _LOGGER.debug("HomeKit: audio RTP send failed: %s", err)
            return
        if trace.ON:
            trace.rtp("audio", "to_phone", data, OPUS_RTP_CLOCK, self.trace_ref)
            trace.path("audio", "encode", struct.unpack_from("!I", data, 4)[0], self.trace_ref, out=True)
        self._last_rtp_ts = struct.unpack_from("!I", packet, 4)[0]
        self._last_rtp_mono = time.monotonic()
        self._tx_octets += _rtp_payload_len(packet)
        if not self.stats["to_phone"] and self.on_first_audio:
            try:
                self.on_first_audio()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("HomeKit: first-audio callback failed")
        self.stats["to_phone"] += 1
        if self._sr_task is None:
            # First audio SR goes out immediately after the first RTP packet,
            # then every SR_INTERVAL so iOS can lip-sync audio with DirectVideo.
            # Track the periodic loop independently of _sr_sent so a transient
            # OSError on the initial SR never spawns duplicate _sr_loop tasks.
            self._send_sr()
            self._sr_task = self._track(self._sr_loop())

    def _sender_report(self) -> bytes:
        """RTCP SR (RFC 3550 §6.4.1) on the phone's negotiated audio clock.

        Extrapolates the RTP timestamp using time.monotonic() rather than
        time.time() so an NTP wall-clock step cannot skew lip-sync against
        DirectVideo, while stamping the NTP header field with wall time.
        """
        now = time.time()
        dt = max(0.0, time.monotonic() - self._last_rtp_mono) if self._last_rtp_mono is not None else 0.0
        rtp_now = (self._last_rtp_ts + int(dt * self._rate)) & _MASK32
        frac = int((now % 1) * (1 << 32)) & _MASK32
        return struct.pack(
            "!BBHIIIIII", 0x80, 200, 6, self._ssrc,
            (int(now) + _NTP_EPOCH) & _MASK32, frac, rtp_now,
            self.stats["to_phone"] & _MASK32, self._tx_octets & _MASK32,
        )

    def _send_sr(self) -> None:
        if self._phone_tr is not None and self._ssrc is not None and self._last_rtp_ts is not None:
            try:
                self._phone_tr.sendto(
                    self._tx_rtcp.protect(self._sender_report()), self._phone_addr)
            except OSError as err:
                _LOGGER.debug("HomeKit: audio RTCP SR send failed: %s", err)
                return
            self._sr_sent = True
            self.stats["sr_sent"] += 1

    async def _sr_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(SR_INTERVAL)
                self._send_sr()
        except asyncio.CancelledError:
            pass

    @trace.safe
    def _trace_report(self, data: bytes) -> None:
        """How the street's sound reaches the phone, from its RTCP."""
        plain = self._trace_rtcp.unprotect(data) if self._trace_rtcp else None
        off = 0
        while plain and off + 8 <= len(plain):
            size = (struct.unpack_from("!H", plain, off + 2)[0] + 1) * 4
            first = {200: 28, 201: 8}.get(plain[off + 1])
            block = plain[off + first:off + first + 24] if first else b""
            if (plain[off] & 0x1F and len(block) == 24
                    and struct.unpack_from("!I", block)[0] == self._ssrc):
                trace.phone_report("audio", block, self._rate, self.trace_ref)
            off += size

    def _from_phone(self, data: bytes, addr) -> None:
        """Phone → street: the answering person's voice."""
        if trace.ON and addr[0] == self._phone_addr[0] and len(data) >= 12 and is_rtcp(data):
            self._trace_report(data)
        if getattr(self, "_stopping", False) or addr[0] != self._phone_addr[0] or len(data) < 12 or is_rtcp(data):
            return
        replayed = self._rx.replayed
        plain = self._rx.unprotect(data)
        if plain is None and self._rx.replayed != replayed:
            self.stats["replayed"] += 1  # authentic, but a packet already received
            return
        if plain is None:
            self.stats["auth_fail"] += 1
            if self.stats["auth_fail"] in (1, 50):
                _LOGGER.warning("HomeKit: audio from the phone fails to decrypt "
                                "(%d packets)", self.stats["auth_fail"])
            return
        if self.stats["from_phone"] == 0:
            _LOGGER.info("HomeKit: audio arriving from the phone (%dB)", len(data))
        if trace.ON:
            trace.rtp("talk", "from_phone", plain, self._rate, self.trace_ref, pause_s=1.0)
        self._talk_prewarmed = False
        self.stats["from_phone"] += 1
        self._deliver_voice(self._prepare_talk_packet(plain))

    def _note_voice(self, frame: bytes) -> None:
        """First voice = someone is talking, not silence or a stray click.

        Uses HomeKit-specific thresholds (HOMEKIT_VOICE_RMS, HOMEKIT_VOICE_ANSWER_MS)
        and bridges brief inter-syllable consonant closures up to
        HOMEKIT_VOICE_GAP_MS instead of resetting on a single quiet 20 ms frame.
        A pause longer than HOMEKIT_VOICE_GAP_MS resets the accumulator so a
        stray mic click or tap never answers the ring."""
        if self._voice_fired or not self._on_first_voice:
            return
        now = time.monotonic()
        last = getattr(self, "_last_voice_at", None)
        if last is not None and now - last > HOMEKIT_VOICE_WALL_GAP_S:
            # Separate Talk presses (no RTP sent while Talk is off) must not
            # stitch two brief noise blips seconds apart into 120 ms of speech.
            self._loud_ms = 0
            self._quiet_ms = 0
            self.clear_pre_answer()
        self._last_voice_at = now
        if media.rms(frame) >= HOMEKIT_VOICE_RMS:
            self._loud_ms += PCM_FRAME_MS
            self._quiet_ms = 0
        else:
            self._quiet_ms = getattr(self, "_quiet_ms", 0) + PCM_FRAME_MS
            if self._quiet_ms > HOMEKIT_VOICE_GAP_MS:
                self._loud_ms = 0
        if self._loud_ms >= HOMEKIT_VOICE_ANSWER_MS:
            self._voice_fired = True
            if trace.ON:
                trace.event("talk", "voice_heard", self.trace_ref)
            _LOGGER.info("HomeKit: voice from the phone (%d ms above the threshold)",
                         self._loud_ms)
            try:
                self._on_first_voice()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("HomeKit: first-voice callback failed")

    async def _pump_pcm(self) -> None:
        """Decoded PCM, in 20 ms packets, to the outdoor station."""
        proc = self._talk_proc
        if proc is None or not proc.stdout:
            return
        buf = b""
        try:
            while True:
                chunk = await proc.stdout.read(4096)
                if not chunk or getattr(self, "_stopping", False):
                    return
                buf += chunk
                while len(buf) >= PCM_FRAME:
                    if getattr(self, "_stopping", False):
                        return
                    frame, buf = buf[:PCM_FRAME], buf[PCM_FRAME:]
                    if getattr(self, "_talk_prewarmed", False):
                        # Ignore silence decoded from prewarm keepalives before
                        # the user presses Talk so media.tx_buf stays empty.
                        continue
                    if trace.ON:
                        # From the phone's latest packet to its sound: the decoder.
                        trace.once("talk", "first_sound", self.trace_ref)
                        trace.sample("talk", "decode_ms", trace.ms_since(getattr(self, "_talk_last_at", 0.0)), self.trace_ref)
                        trace.level("talk", "voice", frame, self.trace_ref)
                    self._note_voice(frame)
                    if getattr(self, "_stopping", False):
                        return
                    mode = self._resolve_talk_mode()
                    if mode == "discard":
                        self.clear_pre_answer()
                        continue
                    if mode == "hold":
                        if trace.ON:
                            trace.once("talk", "voice_held", self.trace_ref)
                        buf_q = getattr(self, "_pre_answer_buf", None)
                        if buf_q is None:
                            buf_q = self._pre_answer_buf = deque(maxlen=PRE_ANSWER_MAX_FRAMES)
                        buf_q.append(frame)
                        continue
                    if getattr(self, "_pre_answer_buf", None):
                        self.flush_pre_answer()
                    self._forward_live_pcm(frame, burst_remaining_ulaw=(len(buf) // PCM_FRAME) * 160)
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            _LOGGER.exception("HomeKit: error forwarding the voice to the intercom")

    def send_bye(self) -> None:
        """RTCP BYE on the audio: "this stream has ended"."""
        if self._phone_tr is not None and self._ssrc is not None:
            bye = struct.pack("!BBHI", 0x81, 203, 1, self._ssrc)
            try:
                self._phone_tr.sendto(self._tx_rtcp.protect(bye), self._phone_addr)
            except OSError:
                pass

    async def stop(self) -> None:
        self._stopping = True
        self.clear_pre_answer()
        if trace.ON:
            trace.event("talk", "stop", self.trace_ref, cpu_ms=trace.cpu_ms(self._talk_proc),
                        auth_fail=self.stats["auth_fail"], replayed=self.stats["replayed"])
            trace.end(self.trace_ref, "audio")
            trace.end(self.trace_ref, "talk")
        for task in list(self._tasks):
            task.cancel()
        if self._talk_proc and self._talk_proc.returncode is None:
            try:
                self._talk_proc.kill()
            except ProcessLookupError:
                pass    # it exited on its own, not reaped yet
            try:
                await asyncio.wait_for(self._talk_proc.wait(), 2.0)
            except TimeoutError:
                pass
        for tr in (self._phone_tr, self._enc_tr, self._talk_tr):
            if tr:
                tr.close()
        if self._talk_sdp:
            await asyncio.get_running_loop().run_in_executor(
                None, _unlink, self._talk_sdp)
            self._talk_sdp = ""
        _LOGGER.info("HomeKit: audio bridge closed. To phone %d packets, "
                     "from phone %d (%d failed to decrypt, %d replayed), %d voice frames "
                     "to the intercom", self.stats["to_phone"], self.stats["from_phone"],
                     self.stats["auth_fail"], self.stats["replayed"], self.stats["pcm_frames"])


async def stop_ffmpeg(proc, *, fast: bool = False) -> None:
    """Stop ffmpeg for real, and quickly.

    Once initialised, ffmpeg ignores a single SIGTERM while it sits in the UDP
    poll (its interrupt check wants two signals), which cost three seconds per
    close. So: one SIGTERM, a short wait, a second one, then SIGKILL.

    ``fast``: SIGKILL at once, for an ffmpeg that only writes RTP or a pipe. It
    has no file to finish, and the polite way cost it 150-220 ms every time
    (the BYE to the panel waits behind it when a view closes). Never for one
    that writes a file: an MP4 without its trailer cannot be played.
    """
    if not proc or proc.returncode is not None:
        return
    try:
        steps = ((proc.kill, None),) if fast else (
            (proc.terminate, 0.1), (proc.terminate, 2.0), (proc.kill, None))
        for signal_, wait in steps:
            try:
                signal_()
            except ProcessLookupError:
                return
            try:
                await asyncio.wait_for(proc.wait(), wait)
                return
            except TimeoutError:
                continue
    except asyncio.CancelledError:
        # Ensure cancellation during shutdown (e.g. a background transcoder
        # retirement task) never leaks a live ffmpeg child process.
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        raise


_PROC_UDP_LOCAL = {
    "/proc/net/udp": ("0100007F", "00000000"),
    "/proc/net/udp6": (
        "00000000000000000000000000000000",
        "00000000000000000000000001000000",
        "0000000000000000FFFF00000100007F",
    ),
}


def port_bound(port: int) -> bool:
    """Whether someone has already opened this UDP port on loopback.

    On Linux, inspect /proc/net/udp{,6} instead of momentarily binding the port
    ourselves: a bind probe can collide with ffmpeg's own bind(2) call and
    cause ffmpeg startup to fail with EADDRINUSE (same pattern as av_stream.py).
    Falls back to a bind probe on platforms without /proc/net/udp.
    """
    target = f"{port & 0xFFFF:04X}"
    probed = False
    for path, addrs in _PROC_UDP_LOCAL.items():
        try:
            with open(path, encoding="ascii", errors="replace") as f:
                next(f, None)
                for line in f:
                    fields = line.split()
                    if len(fields) > 1 and ":" in fields[1]:
                        ip_hex, port_hex = fields[1].rsplit(":", 1)
                        if port_hex == target and ip_hex in addrs:
                            return True
            probed = True
        except OSError:
            continue
    if probed:
        return False
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        probe.close()


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _unlink_when_written(written: asyncio.Future) -> None:
    """Remove an SDP file whose writer was cancelled while it wrote."""
    if written.cancelled() or written.exception() is not None:
        return
    asyncio.get_running_loop().run_in_executor(None, _unlink, written.result())



async def log_stderr(proc: asyncio.subprocess.Process, label: str,
                     concealment_is_normal: bool = False,
                     timeout_is_normal=False) -> None:
    """Log what ffmpeg prints: at DEBUG, except real failures."""
    if not proc.stderr:
        return
    closing = False
    tref, name = trace.current(), label.lower().replace(" ", "_")
    try:
        while line := await proc.stderr.readline():
            text = line.decode(errors="replace").rstrip()
            low = text.lower()
            # After "immediate exit requested" we asked for the shutdown:
            # the lines that follow (muxer, trailer, file) are not failures.
            closing = closing or "immediate exit requested" in low
            if trace.ON and not closing:
                # Of what ffmpeg says, only how often it had to patch the picture.
                trace.once(name, "first_complaint", tref)
                trace.count(name, "concealed" if any(c in low for c in DECODER_CONCEALMENT) else "other",
                            1, tref)
            idle_ok = timeout_is_normal() if callable(timeout_is_normal) else timeout_is_normal
            benign = (closing or "exiting normally" in low
                      or (concealment_is_normal and any(c in low for c in DECODER_CONCEALMENT))
                      or (idle_ok and ("operation timed out" in low
                                       or "no filtered frames" in low
                                       or "output file is empty" in low
                                       or "error opening output file" in low)))
            if not benign and any(w in low for w in ("error", "failed", "invalid", "unable")):
                _LOGGER.warning("%s: %s", label, text)
            else:
                _LOGGER.debug("%s: %s", label, text)
    except asyncio.CancelledError:
        pass
    finally:
        if trace.ON:
            trace.end(tref, name)
