"""What the HomeKit doorbell needs from the call's media, on top of media_handler.

The accessory does not go through /av: it sends the panel's own H.264 packets to
the phone (or re-encodes them), and its ffmpeg reads the panel's audio from a
local SDP. This module is the small adapter between that and media_handler:

- the video and audio RTP taps (``rtp_sinks`` on the two protocols);
- the keyframe group to replay to a phone that joins mid-call, built from
  media_handler's own GOP cache, with SPS/PPS added when the panel sent them
  earlier than the group;
- one local audio port and SDP per open view.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import random
import socket
import struct
import time

from . import frame_grabber, ring_log
from . import media_handler as media
from . import perf_trace as trace
from . import runtime as R
from .homekit_audio import _MASK32, _signed32, _unlink, free_udp_port, port_bound, write_sdp

_LOGGER = logging.getLogger(__name__)

# A dark 320x240 JPEG for the Home tile before the first call. Returning
# nothing made the tile show "No Response".
IDLE_IMAGE = base64.b64decode(
    "/9j/4AAQSkZJRgABAgAAAQABAAD//gAQTGF2YzYyLjI4LjEwMgD/2wBDAAgYGBwYHCEhISEhISckJygoKCcnJycoKCgrKyszMzMrKysoKCsrMDAzMzc5NzQ0MzQ5OTw8PEhIRUVUVFdnZ3z/xABLAAEBAAAAAAAAAAAAAAAAAAAABwEBAAAAAAAAAAAAAAAAAAAAABABAAAAAAAAAAAAAAAAAAAAABEBAAAAAAAAAAAAAAAAAAAAAP/AABEIAPABQAMBIgACEQADEQD/2gAMAwEAAhEDEQA/AI8AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAD/2Q=="
)


# ─── video ───────────────────────────────────────────────────────────────────

def add_video_sink(sink) -> None:
    if media.video_proto and sink not in media.video_proto.rtp_sinks:
        media.video_proto.rtp_sinks.append(sink)


def remove_video_sink(sink, proto=None) -> None:
    """Detach a sink from ``proto``, by default media_handler's video protocol
    (one per hub, the same for every call)."""
    proto = proto or media.video_proto
    if proto and sink in proto.rtp_sinks:
        proto.rtp_sinks.remove(sink)


def video_ready(hub) -> bool:
    """Video packets from the panel are arriving for this call or ring preview."""
    vp = media.video_proto
    return bool(hub.video_active and vp and vp.pkt_count > 0)


def video_negotiated(hub) -> bool:
    """The current call or ring preview negotiated a video stream in SDP, even
    if the panel's first video RTP packet has not arrived yet."""
    return bool(hub.video_active and getattr(media.video_proto, "remote_addr", None))


def parameter_sets(panel_uri: str | None = None) -> tuple[bytes | None, bytes | None]:
    # Only the calling panel's own parameters: on a plant with several panels
    # another panel's SPS/PPS would garble the first frames. A panel never
    # seen before costs a slower first picture instead, never a wrong one.
    # panel_uri: the panel about to be called, before its call has set the
    # current one (after a restart there is none; before a view, the last
    # call's panel, maybe another one).
    vp = media.video_proto
    if not vp:
        return None, None
    ps = vp.sps_pps_of(media.panel_id(panel_uri)) if panel_uri else vp.sps_pps(own_only=True)
    return ps if ps else (None, None)


def _nal_types(rtp: bytes) -> list[int]:
    """NAL unit types carried by one RTP packet (inside a STAP-A too)."""
    bounds = media.rtp_payload_bounds(rtp)
    if bounds is None:
        return []
    payload = rtp[bounds[0]:bounds[1]]
    first = payload[0] & 0x1F
    if first == 28:  # FU-A: only the start fragment names the NAL
        if len(payload) > 1 and payload[1] & 0x80:
            return [payload[1] & 0x1F]
        return []
    if first == 24:  # STAP-A
        types, i = [], 1
        while i + 2 < len(payload):
            size = int.from_bytes(payload[i:i + 2], "big")
            if size == 0 or i + 2 + size > len(payload):
                break
            types.append(payload[i + 2] & 0x1F)
            i += 2 + size
        return types
    return [first]


def _stap_a(sps: bytes, pps: bytes, template: bytes) -> bytes:
    """One RTP packet carrying SPS and PPS as a STAP-A (RFC 6184 §5.7.1).

    The panel does not always put the SPS in the same group as the keyframe;
    without it the phone has nothing to decode until a group that has one.
    The header copies seq, timestamp, SSRC, and payload type from the group's
    first packet, while clearing CSRC/X/P and Marker so the synthetic STAP-A
    never carries leftover extension/padding flags or marks end-of-frame.
    Callers that feed both prefix and group to an RTP receiver shift the prefix
    sequence number right before ``group[0]`` (see ``DirectVideo.begin`` and
    ``Transcoder.begin``).
    """
    hdr = bytearray(template[:12])
    hdr[0] = 0x80       # V=2, P=0, X=0, CC=0
    hdr[1] &= 0x7F      # M=0 (SPS/PPS precedes the access unit's last packet)
    nri = max(sps[0] & 0x60, pps[0] & 0x60)
    payload = bytes([nri | 24])
    for nal in (sps, pps):
        payload += len(nal).to_bytes(2, "big") + nal
    return bytes(hdr) + payload


def _gop_in_sequence_order() -> list[bytes]:
    """media_handler's cached keyframe group, sorted by RTP sequence number.

    The cache fills in the order packets ARRIVE, ahead of the reorder buffer.
    Replayed as it is, the phone's decoder takes the first packet as its
    reference and drops the ones that belong before it: an incomplete IDR,
    and a black picture until the next keyframe (2.8 s measured).

    Empty when the protocol has had no packet since the call began: the
    protocol lives as long as the hub, and the end of a call resets its
    packet count but leaves the cached group, the previous visitor's, in
    place until the next call's media setup.
    """
    vp = media.video_proto
    if not vp or not vp.pkt_count:
        return []
    return vp.gop_in_sequence_order()


def gop_has_keyframe() -> bool:
    """True when the cached group holds a WHOLE IDR, not only its first pieces.

    An IDR split in FU-A counts only when its start, every intervening
    fragment, and its end fragment are present with matching SSRC, timestamp,
    and contiguous 16-bit RTP sequence numbers (tolerating duplicates): a
    missing middle fragment leaves the phone black until the next natural
    keyframe, three seconds later. media_handler caches the group in ARRIVAL
    order, so it is put in sequence order first so reordered fragments assemble
    before validation.
    """
    idr_state: tuple[int, int, int] | None = None  # (ssrc, ts, expected_seq)
    for rtp in _gop_in_sequence_order():
        bounds = media.rtp_payload_bounds(rtp)
        if bounds is None:
            continue
        payload = rtp[bounds[0]:bounds[1]]
        if payload[0] & 0x1F != 28:            # single NAL or STAP-A
            if 5 in _nal_types(rtp):
                return True
            idr_state = None
            continue
        if len(payload) < 2:
            idr_state = None
            continue
        fu = payload[1]
        if fu & 0x1F != 5:
            idr_state = None
            continue
        seq, ts, ssrc = struct.unpack_from("!HII", rtp, 2)
        if fu & 0x80:
            if fu & 0x40:
                return True
            idr_state = (ssrc, ts, (seq + 1) & 0xFFFF)
        elif idr_state is not None:
            open_ssrc, open_ts, expected_seq = idr_state
            if ssrc != open_ssrc or ts != open_ts:
                idr_state = None
            elif seq == expected_seq:
                if fu & 0x40:
                    return True
                idr_state = (open_ssrc, open_ts, (seq + 1) & 0xFFFF)
            elif seq != (expected_seq - 1) & 0xFFFF:
                # Gap inside the fragmented IDR (e.g. 100 start, 101 lost, 102 end).
                idr_state = None
    return False


def gop_for_direct_video() -> tuple[list[bytes], list[bytes]]:
    """(prefix, group): the last keyframe group in sequence order, plus SPS/PPS
    when it lacks either parameter set, placed right before the group's first
    packet.

    Taken with no await in between by the caller, together with adding its
    sink, so the replayed group and the live packets meet without a gap.
    """
    gop = _gop_in_sequence_order()
    if not gop:
        return [], []
    has_sps = False
    has_pps = False
    for p in gop:
        types = _nal_types(p)
        if 7 in types:
            has_sps = True
        if 8 in types:
            has_pps = True
        if has_sps and has_pps:
            return [], gop
    sps, pps = parameter_sets()
    return ([_stap_a(sps, pps, gop[0])] if sps and pps else []), gop


# Largest photo read back for the Home tile (a ring photo is ~20-60 KB).
_PHOTO_MAX = 2 * 1024 * 1024


def last_ring_photo() -> bytes | None:
    """The newest ring photo on disk, for the Home tile after a restart.

    Blocking file I/O: run it in the executor. Only a photo that ring_log
    lists and that is really inside the snapshot folder (ring_photo_path).
    """
    folder = R.SNAPSHOT_DIR
    if not folder:
        return None
    for ring in ring_log.recent_rings(folder, 10):
        path = ring_log.ring_photo_path(folder, str(ring.get("photo") or ""))
        if not path:
            continue
        try:
            if os.path.getsize(path) > _PHOTO_MAX:
                continue
            with open(path, "rb") as fh:
                return fh.read()
        except OSError:
            continue
    return None


def last_frame() -> bytes | None:
    """The frame grabber's latest JPEG of this call or ring preview."""
    return frame_grabber.last_jpeg


# ─── audio ───────────────────────────────────────────────────────────────────

_PCMU_RATE = 8000
_SLOT = 0.02            # one PCMU packet, 160 samples


def _signed16(value: int) -> int:
    value &= 0xFFFF
    return value - 0x10000 if value & 0x8000 else value


class AudioTap:
    """The panel's audio for one HomeKit view: RTP to a local port, and an SDP
    that the view's ffmpeg opens.

    Plain PCMU (payload type 0, 8 kHz), with the tap's own SSRC and continuous
    timeline. When the panel sends no audio (the ring preview: early media
    carries video only) the tap sends silence instead: without an audio stream
    coming in, the phone sends nothing when Talk is pressed, and answering on
    Talk never happens. Each view has its own port and file, so a view that
    is closing never takes a new one with it.

    Sequence numbers preserve the panel's relative spacing instead of stamping
    a monotonic counter in arrival order. ``AudioTap`` taps ``audio_proto``
    ahead of ``RTPAudioProtocol._reorder``, and Vimar's cloud relay reorders
    roughly a third of audio packets by 1-2 slots (~20-40 ms). Stamping a
    monotonic sequence number onto out-of-order timestamps made ffmpeg's RTP
    demuxer believe the packets were already ordered and feed backwards
    timestamps straight into ``libopus`` (``Queue input is backward in time``,
    corrupting >60% of Opus timestamps on ffmpeg 8.1). Preserving sequence
    spacing lets ffmpeg's ``-max_delay`` jitter buffer reorder packets cleanly
    before encoding, while leaving in-order packets with zero added delay.

    Timestamps follow time, not only the payload length. The panel's packets
    keep the panel's own spacing (a packet lost upstream leaves its gap), the
    silence advances with the wall clock, and after a stall the panel's late
    burst is not stacked behind the silence already sent: what falls inside it
    is dropped. Stamped back to back, every stall added its length to the
    phone's playout delay.
    """

    #: No panel audio for this long: fill with silence until it comes back.
    #: Longer than any relay jitter, so a live call is never padded.
    FILL_AFTER = 0.2
    #: The panel's clock moved this far from ours: its stream restarted.
    RESYNC_AHEAD = _PCMU_RATE          # 1 s
    RESYNC_BEHIND = 10 * _PCMU_RATE    # 10 s
    #: A panel sequence jump larger than this on the same SSRC (5 s at 20 ms)
    #: is a discontinuity (e.g. B2BUA leg switch), not packet reordering:
    #: re-anchor our sequence offset so ffmpeg does not stall waiting for it.
    MAX_SEQ_JUMP = 250
    #: Consecutive packets whose sequence jumped moderately backwards (>-10,
    #: <=MAX_SEQ_JUMP) while timestamps keep moving forward: re-anchor instead
    #: of making ffmpeg drop ~2 s of new speech waiting for seq to catch up.
    RESYNC_BEHIND_RUN = 5
    _SILENCE = b"\xff" * 160

    trace_ref = trace.NO_CALL    # the view, for the trace
    _trace_heard = False         # ffmpeg listens: from here on it gets what we send

    def __init__(self) -> None:
        self.port = free_udp_port()
        self.sdp_path = write_sdp(
            "vimar_intercom_homekit_",
            "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=Vimar\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {self.port} RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\n")
        try:
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        except BaseException:
            try:
                os.unlink(self.sdp_path)
            except OSError:
                pass
            raise
        self._dest = ("127.0.0.1", self.port)
        self._attached = False
        # Strictly one past the highest sequence number emitted so far (mod 2^16),
        # so silence fill and stream resyncs always stay ahead of live packets.
        self._next_seq = random.randrange(1 << 16)
        self._seq_offset: int | None = None
        self._seq_behind_run = 0
        self._ssrc = random.randrange(1, 1 << 32)
        # Our clock: the timestamp of the newest packet sent and when it left.
        self._last_ts = random.randrange(1 << 32)
        self._last_at: float | None = None
        # Panel timestamp → ours, while the panel's audio flows.
        self._offset: int | None = None
        self._panel_ssrc: int | None = None
        # Where the last silence we sent ends, on our clock and sequence space.
        self._fill_end: int | None = None
        self._fill_seq_end: int | None = None
        self._filled_since_audio = False
        self._last_audio = 0.0
        self._filler: asyncio.Task | None = None
        self.filled = 0
        self.late_dropped = 0

    def _now_ts(self, now: float) -> int:
        """Our clock now: the newest packet plus the 20 ms slots gone by since
        it left (at least one, so time never stands still)."""
        if self._last_at is None:
            return self._last_ts
        slots = max(1, round((now - self._last_at) / _SLOT))
        return (self._last_ts + slots * 160) & _MASK32

    def _emit(self, payload: bytes, ts: int, now: float, seq: int | None = None) -> None:
        if seq is None:
            seq = self._next_seq
        header = struct.pack("!BBHII", 0x80, 0, seq & 0xFFFF, ts, self._ssrc)
        if _signed16(seq - self._next_seq) >= 0:
            self._next_seq = (seq + 1) & 0xFFFF
            if (self._fill_seq_end is not None
                    and _signed16(self._next_seq - self._fill_seq_end) > self.MAX_SEQ_JUMP):
                # Well past the fence boundary: retire the 16-bit sequence
                # fence long before _signed16's 32768-packet (~10.9 min at
                # 20 ms) half-range wrap could falsely trip it.
                self._fill_seq_end = None
        if self._last_at is None or _signed32(ts - self._last_ts) > 0:
            self._last_ts, self._last_at = ts, now
        if trace.ON:
            if not self._trace_heard and port_bound(self.port):
                self._trace_heard = True
                trace.event("audio", "encoder_listens", self.trace_ref)
            if self._trace_heard:
                trace.path("audio", "encode", ts, self.trace_ref)
        try:
            self._sock.sendto(header + payload, self._dest)
        except OSError:
            pass

    def _send(self, rtp: bytes) -> None:
        """A decrypted packet of the call's audio."""
        if len(rtp) < 12 or rtp[1] & 0x7F != 0:  # PCMU only (not DTMF, not PCMA)
            return
        # Validate CSRC, header extension (X=1) and padding (P=1) before
        # emitting our clean P=0/X=0 header, rejecting truncated extensions or
        # illegal zero/oversized padding.
        bounds = media.rtp_payload_bounds(rtp)
        if bounds is None:
            return
        hlen, end = bounds
        panel_seq, panel_ts, ssrc = struct.unpack_from("!HII", rtp, 2)
        now = time.monotonic()
        self._last_audio = now
        ts = None
        if self._offset is not None and ssrc == self._panel_ssrc:
            ts = (panel_ts + self._offset) & _MASK32
            drift = _signed32(ts - self._now_ts(now))
            if drift > self.RESYNC_AHEAD or drift < -self.RESYNC_BEHIND:
                ts = None                    # the panel's stream restarted
            elif self._fill_end is not None and _signed32(ts - self._fill_end) < 0:
                # Late: silence already went out in its place.
                self.late_dropped += 1
                return
        if ts is None:
            # First packet, or after a restart / SSRC change: tie both the
            # panel's clock and its sequence space to ours at this moment.
            # If packets were already emitted earlier, fence _fill_seq_end at
            # _next_seq so a reordered packet from the new leg (e.g. seq 500
            # arriving right after 501) cannot overwrite previously sent seqs.
            ts = self._now_ts(now)
            self._offset = (ts - panel_ts) & _MASK32
            self._panel_ssrc = ssrc
            self._seq_offset = (self._next_seq - panel_seq) & 0xFFFF
            self._seq_behind_run = 0
            self._fill_seq_end = self._next_seq if self._last_at is not None else None
            self._filled_since_audio = False
            seq = self._next_seq
        else:
            if self._filled_since_audio or self._seq_offset is None:
                # Silence filled the gap on our sequence counter while panel
                # packets were lost or delayed. Re-anchor the sequence offset
                # ahead of the silence, leaving exact slots open if packet N+1
                # arrives right before packet N at the edge of the silence fill.
                slots_ahead = (
                    min(50, max(0, _signed32(ts - self._fill_end) // 160))
                    if self._fill_end is not None else 0
                )
                self._seq_offset = (self._next_seq + slots_ahead - panel_seq) & 0xFFFF
                self._seq_behind_run = 0
                self._filled_since_audio = False
            seq = (panel_seq + self._seq_offset) & 0xFFFF
            seq_delta = _signed16(seq - self._next_seq)
            if abs(seq_delta) > self.MAX_SEQ_JUMP:
                if (seq_delta < -self.MAX_SEQ_JUMP and self._last_at is not None
                        and _signed32(ts - self._last_ts) <= 0):
                    # Stale UDP packet far behind in both sequence (>5 s) and
                    # timestamp (still inside RESYNC_BEHIND=10 s): drop it
                    # instead of re-anchoring _seq_offset and feeding a
                    # backwards timestamp into libopus.
                    self.late_dropped += 1
                    return
                # Genuine sequence discontinuity on the same SSRC (e.g. B2BUA
                # leg switch): re-anchor sequence, fence already-sent seqs, and
                # ensure timestamps stay strictly forward into ffmpeg.
                self._seq_offset = (self._next_seq - panel_seq) & 0xFFFF
                self._seq_behind_run = 0
                if self._last_at is not None:
                    self._fill_seq_end = self._next_seq
                    if _signed32(ts - self._last_ts) <= 0:
                        ts = self._now_ts(now)
                        self._offset = (ts - panel_ts) & _MASK32
                seq = self._next_seq
            elif (seq_delta < -10 and self._last_at is not None
                  and _signed32(ts - self._last_ts) > 0):
                # Moderate backwards sequence restart (11..MAX_SEQ_JUMP behind)
                # with timestamps still moving forward: matches
                # RTPAudioProtocol.RESYNC_LATE so a relay restarting lower on
                # the same SSRC does not stall ffmpeg for seconds.
                self._seq_behind_run += 1
                if self._seq_behind_run >= self.RESYNC_BEHIND_RUN:
                    self._seq_offset = (self._next_seq - panel_seq) & 0xFFFF
                    self._fill_seq_end = self._next_seq
                    self._seq_behind_run = 0
                    seq = self._next_seq
                elif self._fill_seq_end is not None and _signed16(seq - self._fill_seq_end) < 0:
                    self.late_dropped += 1
                    return
            else:
                self._seq_behind_run = 0
                if self._fill_seq_end is not None and _signed16(seq - self._fill_seq_end) < 0:
                    # Sequence falls behind silence or a prior leg already sent.
                    self.late_dropped += 1
                    return
        self._emit(rtp[hlen:end], ts, now, seq=seq)

    def _fill_once(self) -> None:
        now = time.monotonic()
        if now - self._last_audio < self.FILL_AFTER:
            return
        if self._last_at is None:
            ts = self._last_ts
            grid_at = now
        else:
            # Advance on the 20 ms slot grid instead of resetting _last_at to
            # jittered wall time with max(1, round(...)): a >10 ms scheduling
            # hiccup followed by an on-time tick previously ratcheted the
            # silence clock forward by +20 ms per event (~+120 ms over 17.5 s).
            slots = round((now - self._last_at) / _SLOT)
            if slots < 1:
                return
            ts = (self._last_ts + slots * 160) & _MASK32
            grid_at = self._last_at + slots * _SLOT
            if abs(now - grid_at) > 0.2:
                grid_at = now
        self._emit(self._SILENCE, ts, grid_at)
        self._fill_end = (ts + len(self._SILENCE)) & _MASK32
        self._fill_seq_end = self._next_seq
        self._filled_since_audio = True
        self.filled += 1

    async def _fill(self) -> None:
        loop = asyncio.get_running_loop()
        tick = loop.time()
        try:
            while True:
                tick += _SLOT
                await asyncio.sleep(max(0.0, tick - loop.time()))
                if tick < loop.time() - 0.2:
                    tick = loop.time()  # the loop stalled: no burst to catch up
                self._fill_once()
        except asyncio.CancelledError:
            pass

    def attach(self) -> None:
        if media.audio_proto and not self._attached:
            media.audio_proto.rtp_sinks.append(self._send)
            self._attached = True
            if trace.ON:
                trace.event("audio", "tap_attached", self.trace_ref)
        if self._filler is None:
            try:
                self._filler = asyncio.get_running_loop().create_task(self._fill())
            except RuntimeError:  # no loop (tests): only the forwarding
                pass

    def detach(self) -> None:
        """Synchronously detach from audio_proto and cancel silence fill.

        Called when a HomeKit view starts closing (before awaiting ffmpeg
        termination) so a slow shutdown never forwards the next call's audio
        into a dying session. Keeps the UDP socket and SDP file intact until
        close() runs after ffmpeg exits."""
        if self._filler:
            self._filler.cancel()
            self._filler = None
        self.pause()

    def pause(self) -> None:
        """No more panel audio, but the silence goes on: the view waits for
        the same visitor to ring again, and its ffmpeg must not time out.
        attach() takes up the next call's audio."""
        if self._attached and media.audio_proto and self._send in media.audio_proto.rtp_sinks:
            media.audio_proto.rtp_sinks.remove(self._send)
        self._attached = False
        # The next call has its own clock, even on the same SSRC: measured
        # against this one, all of its audio would look late and be dropped.
        self._offset = None

    def close(self) -> None:
        self.detach()
        self._sock.close()
        if trace.ON:
            trace.event("audio", "tap_closed", self.trace_ref, filled=self.filled, late=self.late_dropped)
        # What the relay cost this view: silence put in for lost audio, late packets dropped.
        _LOGGER.debug("HomeKit audio: %d silence packets filled, %d late packets dropped",
                      self.filled, self.late_dropped)
        # A view closes on the event loop, where file I/O is blocking: the file
        # goes in the executor. Without a loop there is nothing to block.
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _unlink(self.sdp_path)
        else:
            loop.run_in_executor(None, _unlink, self.sdp_path)
