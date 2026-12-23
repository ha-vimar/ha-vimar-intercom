"""Video from the door panel to the phone, with no ffmpeg in between.

The panel already sends H.264 over RTP. Passing it through ffmpeg
(``-c:v copy``) did not transform it. It only repacketized it, at a cost of
about seven tenths of a second for startup and probing. Worse, it delivered the
opening keyframe to the phone inside a burst (half a second of video in one
millisecond) with a presentation time already in the past. The phone dropped
it and waited for the panel's next natural keyframe: the two and a half
seconds measured on 20 September, which no other fix had reduced.

Here the panel packets go to the phone as they are, restamped for it
(negotiated SSRC and payload type, continuous sequence numbers) and encrypted
with its key:

- first the group already in memory, from the keyframe on, with its times
  squeezed into a few ticks: the phone decodes all of it, references
  included, and shows it at once instead of treating it as backlog;
- then the live stream, at its own rate, with the clock continuing from there;
- an RTCP Sender Report with the first packet and then every two seconds, as
  ffmpeg did.

This is the same shape as the VIEW app: the panel stream, decoded directly,
with no second stream built on top.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import struct
import time
from collections import OrderedDict

from . import media_handler as media
from . import perf_trace as trace
from .homekit_audio import _MASK32, _Datagrams, _signed16, _signed32, is_rtcp
from .srtp import SRTCPContext, SRTPContext

_LOGGER = logging.getLogger(__name__)

_NTP_EPOCH = 2208988800           # 1900 → 1970
_VIDEO_CLOCK = 90000
# One panel frame (15 per second) on the 90 kHz clock.
_FRAME_TICKS = _VIDEO_CLOCK // 15
# Maximum RTP-vs-wall-clock skew allowed on the SAME SSRC before re-anchoring
# _anchor (1.5 s at 90 kHz). Guards direct-video mode (and belt-and-suspenders
# transcoded mode) against mid-call same-SSRC encoder clock jumps or resets
# (e.g. Vimar 40517 switching 720x576@25fps -> 320x240@15fps on 200 OK).
_CLOCK_JUMP_TICKS = 135000
_CLOCK_MAX_STEP_TICKS = 10 * _VIDEO_CLOCK
SR_INTERVAL = 2.0
# How many sent packets we keep to answer NACKs. At 20-30 packets per second
# this is about fifteen seconds, well beyond any phone's buffer.
SENT_KEEP = 512
_RTPFB_NAMES = {1: "NACK", 3: "TMMBR", 4: "TMMBN", 15: "TWCC"}
# After the panel stream changes SSRC, packets of the old one still in flight
# are dropped for this long instead of being followed back.
OLD_STREAM_GRACE = 1.0

_RTCP_NAMES = {200: "SR", 201: "RR", 202: "SDES", 203: "BYE", 204: "APP",
               205: "RTPFB", 206: "PSFB"}


def rtp_payload(packet: bytes) -> bytes:
    """The payload of an RTP packet, skipping CSRC, extension and padding."""
    bounds = media.rtp_payload_bounds(packet)
    return b"" if bounds is None else packet[bounds[0]:bounds[1]]


def _seq(packet: bytes) -> int:
    return struct.unpack_from("!H", packet, 2)[0]


def _ts(packet: bytes) -> int:
    return struct.unpack_from("!I", packet, 4)[0]


def _ssrc(packet: bytes) -> int:
    return struct.unpack_from("!I", packet, 8)[0]


class DirectVideo:
    """A video session to one phone, from the port we gave it."""

    trace_ref = trace.NO_CALL    # the view, for the trace

    def __init__(self, sock: socket.socket, phone_addr: tuple[str, int],
                 srtp_key_b64: str, ssrc: int, payload_type: int) -> None:
        self._sock = sock
        self._phone = phone_addr
        self._srtp = SRTPContext(srtp_key_b64)
        self._srtcp = SRTCPContext(srtp_key_b64)
        self._srtcp_rx = SRTCPContext(srtp_key_b64)
        self._ssrc = ssrc & _MASK32
        self._pt = payload_type & 0x7F
        # Sequence and clock start from random values, as RFC 3550 requires.
        self._seq_off = int.from_bytes(os.urandom(2), "big")
        self._ts_base = int.from_bytes(os.urandom(4), "big")
        # Panel times → ours, for the frames of the initial group.
        self._ts_map: dict[int, int] = {}
        # The live anchor point: (panel time, our time).
        self._anchor: tuple[int, int] | None = None
        self._last_ts: int | None = None
        self._last_seq: int | None = None
        # Bit n records a protected packet n positions behind the high water
        # mark, independent of sendto success and NACK cache insertion order.
        self._protected_window = 0
        # Per-source minimum outgoing sequence floor (set after synthetic prefix
        # or source switch) so late opening packets from before the source start
        # can never reuse an already-encrypted SRTP packet index.
        self._source_min_seq: int | None = None
        self._last_wall = 0.0
        self._last_pkt_mono: float | None = None
        # Stream minimum-delay wall-clock baseline (our_ts, monotonic_s):
        # distinguishes genuine same-SSRC encoder clock jumps from a transient
        # network stall followed by a delayed burst of frames.
        self._clock_base_ts: int | None = None
        self._clock_base_at: float | None = None
        # The panel stream we follow. A new SSRC is a new stream (the relay or
        # the encoder restarted), with its own sequence and clock.
        self._panel_ssrc: int | None = None
        # The stream we followed before it, and when we left it: its late
        # packets are dropped, not followed back (see _follow_new_stream).
        self._old_ssrc: int | None = None
        self._old_until = 0.0
        self._sr_sent = False
        self._tr: asyncio.DatagramTransport | None = None
        self._sr_task: asyncio.Task | None = None
        # Packets already sent, encrypted, to resend them when the phone
        # reports them lost (NACK).
        self._sent: OrderedDict[int, bytes] = OrderedDict()
        self._panel_max_seq: int | None = None
        # Called once, as the first packet leaves for the phone (the view's
        # timeline).
        self.on_first_packet = None
        # Called with the requested bitrate in kbit/s when the phone or Home Hub
        # sends an RTCP TMMBR (RFC 5104 §4.2.1.1).
        self.on_tmmbr = None
        self.stats = {"packets": 0, "octets": 0, "backlog": 0, "late_dropped": 0,
                      "rtcp_in": {}, "keyframe_requests": 0,
                      "tmmbr_last_kbps": None, "tmmbr_min_kbps": None,
                      # Where packets get lost: before us (the panel, the
                      # relay) or after us (the Wi-Fi to the phone).
                      "upstream_missing": 0, "upstream_late": 0,
                      "nack_lost": 0, "nack_we_had": 0, "nack_never_had": 0,
                      "retransmitted": 0,
                      "rr_fraction_lost": None, "rr_cumulative_lost": None,
                      "rr_jitter_max": 0}

    async def open(self) -> None:
        """Open the socket in the event loop. Send nothing yet."""
        loop = asyncio.get_running_loop()
        self._tr, _ = await loop.create_datagram_endpoint(
            lambda: _Datagrams(self._from_phone), sock=self._sock)

    def begin(self, backlog: list[bytes], prefix: list[bytes] | None = None) -> None:
        """Send the initial group. Call it with NO await between reading the
        group and anchoring to the live stream, or a packet is lost."""
        prefix = prefix or []
        packets = list(prefix) + list(backlog)
        if trace.ON:
            trace.event("video", "begin", self.trace_ref, packets=len(packets))
        if backlog:
            first_seq = _seq(backlog[0])
            k = 0
            for pkt in packets:
                panel_ts = _ts(pkt)
                if panel_ts not in self._ts_map:
                    self._ts_map[panel_ts] = (self._ts_base + k) & _MASK32
                    k += 1
            for i, pkt in enumerate(prefix):
                # The prefix (SPS+PPS that we add) goes right before it.
                self._send(
                    pkt, self._ts_map[_ts(pkt)],
                    (first_seq + self._seq_off - len(prefix) + i) & 0xFFFF,
                    allow_prefix=True,
                )
            if prefix:
                self._source_min_seq = (first_seq + self._seq_off) & 0xFFFF
            for pkt in backlog:
                self._send(pkt, self._ts_map[_ts(pkt)])
            last = backlog[-1]
            self._anchor = (_ts(last), self._ts_map[_ts(last)])
            self._panel_max_seq = _seq(last)
            self._panel_ssrc = _ssrc(last)
            self._clock_base_ts = self._last_ts
            self._clock_base_at = self._last_pkt_mono
            self.stats["backlog"] = len(packets)
        # Without a group nothing is sent yet, and a report now would tie our
        # clock to a moment no packet belongs to: it goes with the first one.
        self._send_sr()
        self._sr_task = asyncio.get_running_loop().create_task(self._sr_loop())

    def switch_source(self, backlog: list[bytes], prefix: list[bytes] | None = None) -> None:
        """Seamlessly switch DirectVideo to a replacement H.264 RTP source
        (new transcoder, direct panel fallback, or 180-ring video upgrade).

        Preserves our outgoing SSRC, monotonic SRTP sequence numbers, and
        NACK retransmission cache; compresses the replacement GOP into adjacent
        90 kHz ticks starting immediately after the previous live frame (rather
        than replaying the historical GOP span onto the live timeline); anchors
        subsequent live packets to the replacement GOP's end; and sends an
        immediate RTCP Sender Report so iOS/HomeHub lip-sync stays locked.
        """
        prefix = list(prefix or [])
        backlog = list(backlog)
        packets = prefix + backlog
        if trace.ON:
            trace.event("video", "switch_source", self.trace_ref, packets=len(packets))
        prev_ssrc = self._panel_ssrc
        now = time.monotonic()

        if self._last_ts is None:
            base_ts = self._ts_base
        else:
            elapsed_ticks = (
                round(max(0.0, now - self._last_pkt_mono) * _VIDEO_CLOCK)
                if self._last_pkt_mono is not None else _FRAME_TICKS
            )
            step = max(_FRAME_TICKS, min(_CLOCK_MAX_STEP_TICKS, elapsed_ticks))
            base_ts = (self._last_ts + step) & _MASK32

        self._ts_map.clear()
        if backlog:
            new_ssrc = _ssrc(backlog[-1])
            if prev_ssrc is not None and new_ssrc != prev_ssrc:
                self._old_ssrc = prev_ssrc
                self._old_until = now + OLD_STREAM_GRACE
            first_seq = _seq(backlog[0])
            if self._last_seq is not None:
                # Start strictly one sequence past the highest packet already
                # encrypted so we never reuse an SRTP index (AES-CTR IV).
                next_seq = (self._last_seq + 1) & 0xFFFF
                prefix_base = next_seq
                self._seq_off = (next_seq + len(prefix) - first_seq) & 0xFFFF
            else:
                prefix_base = (first_seq + self._seq_off - len(prefix)) & 0xFFFF
            k = 0
            for pkt in packets:
                panel_ts = _ts(pkt)
                if panel_ts not in self._ts_map:
                    self._ts_map[panel_ts] = (base_ts + k) & _MASK32
                    k += 1
            for i, pkt in enumerate(prefix):
                self._send(
                    pkt, self._ts_map[_ts(pkt)],
                    (prefix_base + i) & 0xFFFF,
                    allow_prefix=True,
                )
            # Fence the new source's outgoing sequence space at backlog[0] so
            # late opening packets (e.g. reordered SPS/PPS with panel_seq <
            # backlog[0]) can never collide with synthetic prefix or prior-stream
            # SRTP indices.
            self._source_min_seq = (first_seq + self._seq_off) & 0xFFFF
            for pkt in backlog:
                self._send(pkt, self._ts_map[_ts(pkt)])
            last = backlog[-1]
            self._anchor = (_ts(last), self._ts_map[_ts(last)])
            self._panel_max_seq = _seq(last)
            self._panel_ssrc = new_ssrc
            self._clock_base_ts = self._last_ts
            self._clock_base_at = self._last_pkt_mono
            self.stats["backlog"] += len(packets)
            self._send_sr()
        else:
            # Switching before the new source has a cached GOP: fence off the
            # old SSRC and defer the SR until the first replacement packet
            # arrives and advances the RTP clock by bounded elapsed wall time.
            if prev_ssrc is not None:
                self._old_ssrc = prev_ssrc
                self._old_until = now + OLD_STREAM_GRACE
            self._panel_ssrc = None
            self._anchor = None
            self._panel_max_seq = None
            self._clock_base_ts = None
            self._clock_base_at = None

        if self._sr_task is None:
            self._sr_task = asyncio.get_running_loop().create_task(self._sr_loop())

    def on_live(self, packet: bytes) -> None:
        """A live packet from the panel, as it arrives."""
        if len(packet) < 12:
            return
        ssrc = _ssrc(packet)
        ssrc_swapped = False
        if ssrc == self._old_ssrc and ssrc != self._panel_ssrc and time.monotonic() < self._old_until:
            # A late packet of the stream we just left. Followed, it
            # re-anchored our clock to the old stream and the next packet
            # of the new one re-anchored it back: two jumps per straggler.
            self.stats["late_dropped"] += 1
            return
        if self._panel_ssrc is None:
            if self._last_ts is not None or self._last_seq is not None:
                # Arriving after switch_source([]) on an already-live session:
                # continue our outgoing sequence and clock smoothly.
                self._follow_new_stream(packet)
                ssrc_swapped = True
            else:
                self._panel_ssrc = ssrc
        elif ssrc != self._panel_ssrc:
            self._follow_new_stream(packet)
            ssrc_swapped = True
        seq = _seq(packet)
        prev_max_seq = self._panel_max_seq
        self._count_upstream(seq)
        panel_ts = _ts(packet)
        if panel_ts in self._ts_map:
            # A late fragment of a frame already sent.
            self._send(packet, self._ts_map[panel_ts])
            return
        if self._anchor is None:
            self._anchor = (panel_ts, self._ts_base)
        anchor_panel, anchor_ours = self._anchor
        delta = (panel_ts - anchor_panel) & _MASK32
        clock_reanchored = False
        if (not ssrc_swapped and self._last_ts is not None and self._last_pkt_mono is not None
                and self._clock_base_at is not None and self._clock_base_ts is not None):
            now = time.monotonic()
            dt_wall = max(0.0, now - self._last_pkt_mono)
            expected = round(dt_wall * _VIDEO_CLOCK)
            raw_our_ts = (anchor_ours + delta) & _MASK32
            dt_rtp = _signed32(raw_our_ts - self._last_ts)
            base_wall = max(0.0, now - self._clock_base_at)
            wall_ts = (self._clock_base_ts + round(base_wall * _VIDEO_CLOCK)) & _MASK32
            drift = _signed32(raw_our_ts - wall_ts)
            seq_ahead = prev_max_seq is None or _signed16(seq - prev_max_seq) > 0
            # Re-anchor only on true clock discontinuities:
            # - forward jump: BOTH stepped >1.5 s faster than packet-to-packet
            #   wall time AND landed >1.5 s ahead of the stream's wall-clock
            #   baseline (never fires on a transient 2 s network stall followed
            #   by a burst of delayed frames, nor on a missing-frame hole inside
            #   a delayed burst);
            # - backward jump / reset: timestamp went backwards >1.5 s (or fell
            #   below the anchor on a forward sequence, e.g. reset to 0 early).
            jumped_forward = (
                dt_rtp > expected + _CLOCK_JUMP_TICKS
                and drift > _CLOCK_JUMP_TICKS
            )
            jumped_backward = (
                dt_rtp < -_CLOCK_JUMP_TICKS
                or (seq_ahead and dt_rtp < -_FRAME_TICKS and delta > 0x7FFFFFFF)
            )
            if jumped_forward or jumped_backward:
                if seq_ahead:
                    # Same-SSRC encoder clock jump or reset: re-anchor cleanly
                    # to the stream's wall-clock baseline instead of spiking RR
                    # jitter or dropping all subsequent frames on a reset to 0.
                    wall_step = _signed32(wall_ts - self._last_ts)
                    step = max(_FRAME_TICKS, min(_CLOCK_MAX_STEP_TICKS, wall_step))
                    next_ts = (self._last_ts + step) & _MASK32
                    self._anchor = (panel_ts, next_ts)
                    self._ts_map.clear()
                    self._clock_base_ts = next_ts
                    self._clock_base_at = now
                    anchor_panel, anchor_ours = self._anchor
                    delta = 0
                    clock_reanchored = True
                    _LOGGER.info(
                        "HomeKit: panel video clock jumped by %+.2f s on same SSRC, re-anchoring",
                        (dt_rtp - expected) / _VIDEO_CLOCK,
                    )
                else:
                    # Late straggler from before a recent clock jump (either direction).
                    self.stats["late_dropped"] += 1
                    return
            elif 0 < drift <= _CLOCK_JUMP_TICKS:
                # Gently track minimum-delay arrival (absorbs fast oscillators
                # or an initially delayed packet without drifting).
                self._clock_base_ts = raw_our_ts
                self._clock_base_at = now
        if delta > 0x7FFFFFFF:
            # Older than the anchor and not among those sent: backlog.
            self.stats["late_dropped"] += 1
            return
        self._send(packet, (anchor_ours + delta) & _MASK32)
        if not self._sr_sent or ssrc_swapped or clock_reanchored:
            # Refresh the NTP↔RTP Sender Report immediately on the first packet,
            # on a transcoder/panel SSRC swap, or after a same-SSRC clock
            # re-anchor so iOS/HomeHub does not wait up to SR_INTERVAL (2 s)
            # with a stale lip-sync mapping.
            self._send_sr()

    def _follow_new_stream(self, packet: bytes) -> None:
        """The panel stream restarted with a new SSRC (media_handler resyncs
        and keeps forwarding). Its sequence and clock have nothing to do with
        the old ones: against the old anchor about half of its packets looked
        older and were dropped for good, the rest jumped by hours. Our stream
        carries on from where it was, one frame later."""
        _LOGGER.info("HomeKit: the panel video restarted (SSRC %08x → %08x), following it",
                     self._panel_ssrc or 0, _ssrc(packet))
        if self._panel_ssrc is not None:
            self._old_ssrc, self._old_until = self._panel_ssrc, time.monotonic() + OLD_STREAM_GRACE
        self._panel_ssrc = _ssrc(packet)
        if self._last_ts is None:
            next_ts = self._ts_base
        else:
            now = time.monotonic()
            elapsed_ticks = (
                round(max(0.0, now - self._last_pkt_mono) * _VIDEO_CLOCK)
                if self._last_pkt_mono is not None else _FRAME_TICKS
            )
            step = max(_FRAME_TICKS, min(_CLOCK_MAX_STEP_TICKS, elapsed_ticks))
            next_ts = (self._last_ts + step) & _MASK32
        self._anchor = (_ts(packet), next_ts)
        if self._last_seq is not None:
            next_seq = (self._last_seq + 1) & 0xFFFF
            self._seq_off = (next_seq - _seq(packet)) & 0xFFFF
            self._source_min_seq = next_seq
        self._ts_map.clear()
        self._panel_max_seq = None
        self._clock_base_ts = None
        self._clock_base_at = None

    def _count_upstream(self, seq: int) -> None:
        """Gaps in the panel sequence: packets that never reach us."""
        if self._panel_max_seq is None:
            self._panel_max_seq = seq
            return
        d = (seq - self._panel_max_seq) & 0xFFFF
        if 0 < d < 0x8000:
            self.stats["upstream_missing"] += d - 1
            self._panel_max_seq = seq
        elif d:
            # It arrives after a newer one: a gap that closes late.
            self.stats["upstream_late"] += 1
            if self.stats["upstream_missing"]:
                self.stats["upstream_missing"] -= 1

    def _send(self, packet: bytes, our_ts: int, our_seq: int | None = None,
              *, allow_prefix: bool = False) -> None:
        if self._tr is None:
            return
        if our_seq is None:
            our_seq = (_seq(packet) + self._seq_off) & 0xFFFF
        payload = rtp_payload(packet)
        if not payload:
            return
        if not allow_prefix:
            # Guarantee unique SRTP packet indices across source migrations,
            # synthetic prefixes, and late opening SPS/PPS packets before
            # invoking SRTP AES-CTR encryption (protect).
            if self._source_min_seq is not None:
                if _signed16(our_seq - self._source_min_seq) < 0:
                    self.stats["late_dropped"] += 1
                    return
                if (self._last_seq is not None
                        and _signed16(self._last_seq - self._source_min_seq) > SENT_KEEP * 2):
                    self._source_min_seq = None
        advance = 1 if self._last_seq is None else _signed16(our_seq - self._last_seq)
        if advance <= -SENT_KEEP or (advance <= 0 and self._protected_window & (1 << -advance)):
            self.stats["late_dropped"] += 1
            return
        rtp = (bytes([0x80, (packet[1] & 0x80) | self._pt])
               + struct.pack("!HII", our_seq, our_ts, self._ssrc) + payload)
        srtp = self._srtp.protect(rtp)
        if advance > 0:
            self._last_seq = our_seq
            self._protected_window = ((self._protected_window << advance) | 1) & ((1 << SENT_KEEP) - 1)
        else:
            self._protected_window |= 1 << -advance
        try:
            self._tr.sendto(srtp, self._phone)
        except OSError as err:
            _LOGGER.debug("HomeKit: video RTP send failed: %s", err)
            return
        if trace.ON:
            trace.rtp("video", "to_phone", rtp, _VIDEO_CLOCK, self.trace_ref, video=True)
        if not self.stats["packets"] and self.on_first_packet:
            try:
                self.on_first_packet()
            except Exception:  # noqa: BLE001
                _LOGGER.exception("HomeKit: first-packet callback failed")
        self._sent[our_seq] = srtp
        if len(self._sent) > SENT_KEEP:
            self._sent.popitem(last=False)
        self.stats["packets"] += 1
        self.stats["octets"] += len(payload)
        if self._last_ts is None or _signed32(our_ts - self._last_ts) >= 0:
            self._last_ts = our_ts
            self._last_wall = time.time()
            self._last_pkt_mono = time.monotonic()
            if self._clock_base_ts is None:
                self._clock_base_ts = our_ts
                self._clock_base_at = self._last_pkt_mono

    def _sender_report(self) -> bytes:
        # Extrapolate RTP timestamp using monotonic elapsed time so an NTP
        # wall-clock adjustment cannot jump or rewind the reported RTP clock,
        # while stamping the NTP wall-clock header from time.time().
        now = time.time()
        dt = max(0.0, time.monotonic() - self._last_pkt_mono) if self._last_pkt_mono is not None else 0.0
        rtp_now = (self._last_ts + int(dt * _VIDEO_CLOCK)) & _MASK32
        frac = int((now % 1) * (1 << 32)) & _MASK32
        return struct.pack("!BBHIIIIII", 0x80, 200, 6, self._ssrc,
                           (int(now) + _NTP_EPOCH) & _MASK32, frac, rtp_now,
                           self.stats["packets"] & _MASK32,
                           self.stats["octets"] & _MASK32)

    def _send_sr(self) -> None:
        # Only once a packet went out: the report maps our RTP clock to the
        # wall clock, and before that there is nothing to map it from.
        if self._tr is not None and self._last_ts is not None:
            try:
                self._tr.sendto(self._srtcp.protect(self._sender_report()), self._phone)
            except OSError as err:
                _LOGGER.debug("HomeKit: video RTCP SR send failed: %s", err)
                return
            if trace.ON and not self._sr_sent:
                trace.event("video", "first_report_sent", self.trace_ref)
            self._sr_sent = True

    async def _sr_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(SR_INTERVAL)
                self._send_sr()
        except asyncio.CancelledError:
            pass

    def _from_phone(self, data: bytes, addr) -> None:
        """Process incoming SRTCP from the phone (RR stats, NACK resends, TMMBR, PLI/FIR)."""
        if addr[0] != self._phone[0] or not is_rtcp(data):
            return
        plain = self._srtcp_rx.unprotect(data)
        if plain is None:
            return
        off = 0
        while off + 4 <= len(plain):
            pt = plain[off + 1]
            fmt = plain[off] & 0x1F
            name = _RTCP_NAMES.get(pt, str(pt))
            length = (struct.unpack_from("!H", plain, off + 2)[0] + 1) * 4
            if pt == 206 and fmt in (1, 4):   # PLI, FIR: "send me a keyframe"
                name = "PLI" if fmt == 1 else "FIR"
                self.stats["keyframe_requests"] += 1
                if trace.ON:
                    trace.event("video", "keyframe_request", self.trace_ref)
                if self.stats["keyframe_requests"] <= 3:
                    _LOGGER.info("HomeKit: the phone asks for a keyframe (%s)", name)
            elif pt == 205:
                name = _RTPFB_NAMES.get(fmt, f"RTPFB{fmt}")
                if fmt == 1:
                    self._on_nack(plain[off + 12:off + length])
                elif fmt == 3:
                    self._on_tmmbr(plain[off + 12:off + length])
            elif pt in (200, 201):
                self._on_report(plain[off:off + length], rc=fmt)
            counts = self.stats["rtcp_in"]
            counts[name] = counts.get(name, 0) + 1
            off += length

    def _on_nack(self, fci: bytes) -> None:
        """RFC 4585 §6.2.1: "I lost these". If we have them, we resend them."""
        for i in range(0, len(fci) - 3, 4):
            pid, blp = struct.unpack_from("!HH", fci, i)
            lost = [pid] + [(pid + b + 1) & 0xFFFF for b in range(16) if blp >> b & 1]
            for seq in lost:
                self.stats["nack_lost"] += 1
                packet = self._sent.get(seq)
                if packet is None:
                    self.stats["nack_never_had"] += 1
                    continue
                self.stats["nack_we_had"] += 1
                if self._tr is not None:
                    try:
                        self._tr.sendto(packet, self._phone)
                    except OSError as err:
                        _LOGGER.debug("HomeKit: video NACK resend failed: %s", err)
                        continue
                    self.stats["retransmitted"] += 1
            if self.stats["nack_lost"] <= len(lost):
                _LOGGER.info("HomeKit: the phone lost %s", lost)

    def _on_tmmbr(self, fci: bytes) -> None:
        """RFC 5104 §4.2.1.1: temporary maximum media stream bit rate request.

        Each 8-byte FCI entry carries target SSRC (4 B), 6-bit exponent, 17-bit
        mantissa and 9-bit measured overhead. Take the tightest ceiling targeted
        at our SSRC (or 0) and report it in kbit/s so the transcoder can adapt
        instead of flooding cellular / HomeHub links."""
        lowest_bps: int | None = None
        for i in range(0, len(fci) - 7, 8):
            target_ssrc, word = struct.unpack_from("!II", fci, i)
            if target_ssrc not in (0, self._ssrc):
                continue
            exp = (word >> 26) & 0x3F
            mantissa = (word >> 9) & 0x1FFFF
            if mantissa == 0:
                continue
            bps = mantissa << exp
            if lowest_bps is None or bps < lowest_bps:
                lowest_bps = bps
        if lowest_bps is None:
            return
        kbps = max(1, lowest_bps // 1000)
        self.stats["tmmbr_last_kbps"] = kbps
        if trace.ON:
            trace.event("video", "bitrate_request", self.trace_ref, kbps=kbps)
        prev_min = self.stats["tmmbr_min_kbps"]
        self.stats["tmmbr_min_kbps"] = kbps if prev_min is None else min(prev_min, kbps)
        if self.on_tmmbr:
            try:
                self.on_tmmbr(kbps)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("HomeKit: TMMBR callback failed")

    def _on_report(self, packet: bytes, rc: int) -> None:
        """The reception block for our stream (RFC 3550 §6.4)."""
        first = 8 if packet[1] == 201 else 28
        for i in range(rc):
            off = first + i * 24
            if off + 24 > len(packet):
                return
            if struct.unpack_from("!I", packet, off)[0] != self._ssrc:
                continue
            if trace.ON:
                trace.phone_report("video", packet[off:off + 24], _VIDEO_CLOCK, self.trace_ref)
            self.stats["rr_fraction_lost"] = packet[off + 4]
            # RFC 3550 §6.4.1: 24-bit signed two's-complement cumulative lost
            # (can be negative when duplicate packets arrive).
            self.stats["rr_cumulative_lost"] = int.from_bytes(
                packet[off + 5:off + 8], "big", signed=True)
            jitter = struct.unpack_from("!I", packet, off + 12)[0]
            if jitter > self.stats["rr_jitter_max"]:
                self.stats["rr_jitter_max"] = jitter
                if jitter > 250 * 90:
                    _LOGGER.debug(
                        "HomeKit: video RR jitter peak %.0f ms (cum_lost=%d)",
                        jitter / 90, self.stats["rr_cumulative_lost"],
                    )

    def send_bye(self) -> None:
        """RTCP BYE (RFC 3550 §6.6): "this stream has ended"."""
        if self._tr is not None:
            bye = struct.pack("!BBHI", 0x81, 203, 1, self._ssrc)
            try:
                self._tr.sendto(self._srtcp.protect(bye), self._phone)
            except OSError:
                pass

    async def stop(self) -> None:
        if self._sr_task:
            self._sr_task.cancel()
        if self._tr:
            self._tr.close()
            self._tr = None
        st = self.stats
        if trace.ON:
            trace.event("video", "stop", self.trace_ref, **{
                k: v for k, v in st.items() if k != "rtcp_in" and v is not None})
            trace.end(self.trace_ref, "video")
        tmmbr_info = (
            f" | TMMBR min={st['tmmbr_min_kbps']}k last={st['tmmbr_last_kbps']}k"
            if st["tmmbr_last_kbps"] is not None else ""
        )
        _LOGGER.info(
            "HomeKit: direct video closed. %d packets to the phone (%d from the initial "
            "group), %d backlog packets dropped | lost BEFORE us (panel/relay): %d, "
            "arrived late: %d | the phone asked for %d: %d we had and "
            "resent, %d we never had | RR: cumulative loss %s, jitter "
            "max %.0f ms%s | RTCP from the phone %s",
            st["packets"], st["backlog"], st["late_dropped"],
            st["upstream_missing"], st["upstream_late"],
            st["nack_lost"], st["nack_we_had"], st["nack_never_had"],
            st["rr_cumulative_lost"], st["rr_jitter_max"] / 90, tmmbr_info, st["rtcp_in"])
