"""Video transcoded on the Pi: smoother, at a cost of a few tenths of a second.

Direct video delivers the panel packets to the phone as they arrive from the
relay. When the relay loses one (it happens, two or three in a hundred), the
phone can no longer rebuild the picture. It freezes, asks for a keyframe that
the panel ignores, and waits for the panel's next one, up to three seconds.
Measured on 26 September: 13 keyframe requests in one view with a car passing
by, and all losses upstream, none on the Wi-Fi.

Here ffmpeg decodes the panel video. It conceals a lost packet (a brief smear
shows, but the picture keeps moving) and re-encodes with a keyframe every
second: the worst the phone sees is one second, not three. It costs some CPU
(320x240 is nothing for a Pi 5) and a few tens of milliseconds.

One transcoder per call, shared by all views. It starts with the call (or with
the ring, when early media is available), and every view that opens reads
from a stream that is already warm. media_handler's video protocol is one per
hub, reused by every call, so "this call's" transcoder is told apart by the
accessory's call generation, not by the protocol it reads.
"""

from __future__ import annotations

import asyncio
import base64
import bisect
import logging
import socket
import struct
import time
from collections import OrderedDict

from . import media_handler as media
from . import perf_trace as trace
from .av_stream import AvRtp
from .homekit_audio import (
    LOOPBACK_INPUT,
    _Datagrams,
    _signed16,
    _signed32,
    _unlink,
    _unlink_when_written,
    ffmpeg_binary,
    free_udp_port,
    is_rtcp,
    log_stderr,
    port_bound,
    stop_ffmpeg,
    write_sdp,
)

_LOGGER = logging.getLogger(__name__)

# One keyframe per second in steady state: the worst case after a loss is one
# second, not three. During the first two seconds of a new encoder, halve the
# interval to 0.5 s so an early FIR or relay loss during initial 4G/5G lock-in
# or a post-answer resolution switch recovers within <= 0.5 s (~250 ms average)
# without reducing steady-state bits/pixel.
KEYFRAME_SECONDS = 1.0
KEYFRAME_INITIAL_SECONDS = 0.5
KEYFRAME_INITIAL_WINDOW = 2.0
_SPS_HIGH_PROFILES = frozenset({100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135})
# Default panel frame rate hint for the input SDP (the panel SPS carries no VUI
# timing info; without a=framerate ffmpeg assumes 90000 fps). Output rate
# control uses a VFR `select` filter with `-fps_mode passthrough` and real RTP
# timestamps (no hard-coded :fps=15 in x264-params), so both 15 fps outgoing
# views and 25 fps 720x576 incoming rings stay within the negotiated ceiling
# without duplicating frames on slow streams.
PANEL_FPS = 15
KEYFRAME_INTERVAL = 15            # 1 s at 15 frames per second
DEFAULT_BITRATE = 300             # kbit/s (matches HomeKit LAN ~299 kbit/s)
MIN_BITRATE = 64                  # kbit/s floor
DEFAULT_MAX_WIDTH = 640           # caps 720x576 rings without upscaling 320x240 views
DEFAULT_MAX_HEIGHT = 480
DEFAULT_MAX_FPS = 15
MIN_FPS = 5
MAX_FPS = 30
# Bitrate-proportional quality caps: (max_bitrate_kbps, max_width, max_height, max_fps).
# HomeKit's negotiated width/height/fps are ceilings, not floors. Apple Home
# Hubs on cellular routinely open at 640x360@30fps v=132k and 5 s later send
# reconfigure_stream(1280x720@30fps v=132k) while keeping bitrate pinned at
# 132 kbit/s. On a 40517 incoming ring (720x576@25fps, 10.4 Mpx/s — 9x more
# pixels/s than an outgoing 320x240@15fps view), passing 720x576@25fps into
# 132 kbit/s drops to 0.013 bits/pixel (QP 51 macroblock mush) and restarts
# ffmpeg mid-call for no bitrate gain. Keeping resolution and fps matched to
# the bitrate budget keeps 132k rings crisp (~450x360@15fps, 4.3x higher bpp),
# eliminates the pointless 5 s mid-call reconfigure restart, and aligns 299k LAN
# views with the 640x480@15fps 300k ring prewarm.
BITRATE_QUALITY_TIERS = (
    (100, 320, 240, 12),
    (160, 480, 360, 15),
    (350, 640, 480, 15),
)


def budget_video_target(target: dict[str, int]) -> dict[str, int]:
    """Clamp negotiated resolution and fps ceilings to what ``max_bitrate`` can
    encode cleanly without QP-51 starvation (never exceeding HomeKit's limits)."""
    out = dict(target)
    bitrate = out.get("max_bitrate", DEFAULT_BITRATE)
    for ceil_kbps, cap_w, cap_h, cap_fps in BITRATE_QUALITY_TIERS:
        if bitrate <= ceil_kbps:
            out["max_width"] = min(out.get("max_width", DEFAULT_MAX_WIDTH), cap_w)
            out["max_height"] = min(out.get("max_height", DEFAULT_MAX_HEIGHT), cap_h)
            out["max_fps"] = min(out.get("max_fps", DEFAULT_MAX_FPS), cap_fps)
            return out
    # High-bitrate LAN (>350 kbit/s): preserve full negotiated dimensions, cap
    # fps at 25 (the fastest Vimar entrance panel rate).
    out["max_fps"] = min(out.get("max_fps", DEFAULT_MAX_FPS), 25)
    return out
# 40 ms reorder window (down from 100 ms): rescues cloud relay reordering
# (up to ~34 ms measured) without adding 100-220 ms stalls on every lost
# packet of a 165 pkt/s 720x576 ring stream.
TRANSCODER_MAX_DELAY_US = 40000
# How long to wait for ffmpeg to open its input port.
BIND_TIMEOUT = 3.0
# Both outputs keep the panel's 90 kHz clock. ffmpeg's default is one tick per
# declared frame (a=framerate:15): every timestamp is rounded to 1/15 s. An
# encoder started mid-call joins 1.5 ticks after its keyframe, right on the
# rounding edge, and a few ms of panel jitter gave two pictures the same
# timestamp: a third of them, so 10.3 fps instead of 15 on a 40517 view. The
# JPEG encoder refuses two equal ones ("Invalid pts (63) <= last (63)") and takes
# the whole ffmpeg down with it, the live video included.
ENC_TIME_BASE = ("-enc_time_base", "1:90000")
# A group longer than this (about 30 s of video) never saw its next SPS: the
# encoder stopped sending keyframes. Kept, it would grow for the whole call.
GOP_MAX_PACKETS = 1500
# Pictures for the Home app (the ring notification, the tile): two a second
# from the same decoder. It conceals lost packets, so it has a picture well
# before the frame grabber, which waits for a complete keyframe (up to 3 s
# on a panel that ignores keyframe requests, when the relay lost part of the
# first one).
SNAPSHOT_FPS = 2
# The frame-delay statistic: input frames remembered, output frames measured.
FRAME_DELAY_KEEP = 300               # 20 s at 15 fps
FRAME_DELAY_SAMPLES = 9000           # 10 minutes at 15 fps
# Maximum RTP-vs-wall-clock skew allowed on the SAME SSRC before re-anchoring
# AvRtp.ts_off (1.5 s at 90 kHz). On incoming 40517 rings, answering (200 OK)
# switches the panel encoder from 720x576@25fps to 320x240@15fps on the same
# SSRC with a ~15-25 s RTP timestamp jump; passed raw through -fps_mode
# passthrough, that jump spiked Home Hub RR jitter to 1,183-1,487 ms and threw
# video/audio RTCP SR lip-sync off right as audio began.
VIDEO_CLOCK_JUMP_TICKS = 135000
VIDEO_CLOCK_MAX_STEP_TICKS = 10 * 90000
FRAME_TICKS = 90000 // PANEL_FPS     # one frame in the 90 kHz RTP clock
# An H.264 Access Unit Delimiter with its start code (see Transcoder._aud_due).
_AUD = b"\x00\x00\x00\x01\x09\xf0"
# A JPEG of the panel's 320x240 is 10 to 30 KB; anything past this without
# an end marker is not one.
JPEG_MAX = 1024 * 1024


def _nal_types(packet: bytes) -> list[int]:
    """The NAL types of an H.264 RTP packet, including those inside STAP-A."""
    bounds = media.rtp_payload_bounds(packet)
    if bounds is None:
        return []
    payload = packet[bounds[0]:bounds[1]]
    t = payload[0] & 0x1F
    if t == 24:
        out, i = [], 1
        while i + 2 < len(payload):
            size = int.from_bytes(payload[i:i + 2], "big")
            if size == 0 or i + 2 + size > len(payload):
                break
            out.append(payload[i + 2] & 0x1F)
            i += 2 + size
        return out
    if t == 28 and len(payload) >= 2:
        return [payload[1] & 0x1F]
    return [t]


def _ends_vcl_frame(packet: bytes) -> bool:
    """Marker bit set on the last bytes of a coded slice: a single NAL of type
    1-5, or the closing FU-A fragment of one. Never a STAP-A (its NALs are
    length-prefixed, raw bytes after them would be read as another length) nor
    SPS, PPS, SEI or AUD, which do not end a picture."""
    if not packet[1] & 0x80:
        return False
    bounds = media.rtp_payload_bounds(packet)
    if bounds is None:
        return False
    start, end = bounds
    nal_type = packet[start] & 0x1F
    if nal_type == 28:
        if end - start < 2 or not packet[start + 1] & 0x40:
            return False
        nal_type = packet[start + 1] & 0x1F
    return 1 <= nal_type <= 5


def _extract_sps(packet: bytes) -> bytes | None:
    """Return raw H.264 SPS NAL bytes if ``packet`` carries one (single NAL
    type 7 or inside a STAP-A type 24), else None."""
    bounds = media.rtp_payload_bounds(packet)
    if bounds is None:
        return None
    payload = packet[bounds[0]:bounds[1]]
    t = payload[0] & 0x1F
    if t == 7:
        return payload
    if t == 24:
        i = 1
        while i + 2 < len(payload):
            size = int.from_bytes(payload[i:i + 2], "big")
            if size == 0 or i + 2 + size > len(payload):
                break
            nal = payload[i + 2:i + 2 + size]
            if (nal[0] & 0x1F) == 7:
                return nal
            i += 2 + size
    return None


def _sps_dimensions(sps: bytes | None) -> tuple[int, int] | None:
    """Decode coded luma width and height from an H.264 SPS NAL (ITU-T H.264
    §7.3.2.1.1), or return None if missing, truncated, or using scaling lists."""
    if not sps or (sps[0] & 0x1F) != 7 or len(sps) < 4:
        return None
    # Strip the 1-byte NAL header and remove emulation-prevention 0x03 bytes.
    rbsp = bytearray()
    zeros = 0
    for byte in sps[1:]:
        if zeros == 2 and byte == 3:
            zeros = 0
            continue
        rbsp.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    total_bits = len(rbsp) * 8
    pos = 0

    def read_bits(n: int) -> int:
        nonlocal pos
        if pos + n > total_bits:
            raise ValueError("truncated SPS")
        val = 0
        for _ in range(n):
            val = (val << 1) | ((rbsp[pos >> 3] >> (7 - (pos & 7))) & 1)
            pos += 1
        return val

    def read_ue() -> int:
        leading_zeros = 0
        while read_bits(1) == 0:
            leading_zeros += 1
            if leading_zeros > 31:
                raise ValueError("invalid exp-golomb")
        return ((1 << leading_zeros) - 1) + read_bits(leading_zeros) if leading_zeros else 0

    try:
        profile_idc = read_bits(8)
        read_bits(16)  # constraint flags + level_idc
        read_ue()      # seq_parameter_set_id
        chroma_format_idc = 1
        if profile_idc in _SPS_HIGH_PROFILES:
            chroma_format_idc = read_ue()
            if chroma_format_idc == 3:
                read_bits(1)  # separate_colour_plane_flag
            read_ue()         # bit_depth_luma_minus8
            read_ue()         # bit_depth_chroma_minus8
            read_bits(1)      # qpprime_y_zero_transform_bypass_flag
            if read_bits(1):  # seq_scaling_matrix_present_flag
                return None
        read_ue()  # log2_max_frame_num_minus4
        poc_type = read_ue()
        if poc_type == 0:
            read_ue()
        elif poc_type == 1:
            read_bits(1)
            read_ue()
            read_ue()
            for _ in range(read_ue()):
                read_ue()
        read_ue()  # max_num_ref_frames
        read_bits(1)  # gaps_in_frame_num_value_allowed_flag
        w_mbs = read_ue() + 1
        h_map = read_ue() + 1
        frame_mbs_only = read_bits(1)
        if not frame_mbs_only:
            read_bits(1)
        read_bits(1)  # direct_8x8_inference_flag
        crop_l = crop_r = crop_t = crop_b = 0
        if read_bits(1):  # frame_cropping_flag
            crop_l, crop_r, crop_t, crop_b = read_ue(), read_ue(), read_ue(), read_ue()
    except ValueError:
        return None
    sub_w = 2 if chroma_format_idc in (1, 2) else 1
    sub_h = 2 if chroma_format_idc == 1 else 1
    width = w_mbs * 16 - (crop_l + crop_r) * sub_w
    height = (2 - frame_mbs_only) * h_map * 16 - (crop_t + crop_b) * sub_h * (2 - frame_mbs_only)
    if 64 <= width <= 4096 and 64 <= height <= 4096:
        return (width, height)
    return None


class EncodedGop:
    """The last group out of the transcoder, from the SPS on.

    The transcoder puts SPS and PPS in front of every keyframe
    (``repeat-headers``), so the group always starts with a packet that
    carries the SPS, and we restart the group there.
    """

    def __init__(self) -> None:
        self.packets: list[bytes] = []
        # Tracks an in-progress FU-A IDR fragment sequence as
        # (ssrc, ts, expected_seq) so missing middle packets never mark
        # has_keyframe True.
        self._idr_state: tuple[int, int, int] | None = None
        self.has_keyframe = False
        # Too long a group was dropped: nothing is kept until the next SPS.
        self._overflow = False

    def add(self, packet: bytes) -> None:
        types = _nal_types(packet)
        if 7 in types:
            self.packets = []
            self.has_keyframe = False
            self._idr_state = None
            self._overflow = False
        elif self._overflow:
            return
        elif len(self.packets) >= GOP_MAX_PACKETS:
            self.packets = []
            self.has_keyframe = False
            self._idr_state = None
            self._overflow = True
            return
        self.packets.append(packet)
        if self.has_keyframe:
            return
        if 5 not in types:
            self._idr_state = None
            return
        bounds = media.rtp_payload_bounds(packet)
        if bounds is None:
            self._idr_state = None
            return
        payload = packet[bounds[0]:bounds[1]]
        if (payload[0] & 0x1F) == 28 and len(payload) >= 2:
            fu = payload[1]
            seq, ts, ssrc = struct.unpack_from("!HII", packet, 2)
            if fu & 0x80:
                if fu & 0x40:
                    self.has_keyframe = True
                    self._idr_state = None
                else:
                    self._idr_state = (ssrc, ts, (seq + 1) & 0xFFFF)
            elif self._idr_state is not None:
                open_ssrc, open_ts, expected_seq = self._idr_state
                if ssrc != open_ssrc or ts != open_ts:
                    self._idr_state = None
                elif seq == expected_seq:
                    if fu & 0x40:
                        self.has_keyframe = True
                        self._idr_state = None
                    else:
                        self._idr_state = (open_ssrc, open_ts, (seq + 1) & 0xFFFF)
                elif seq != (expected_seq - 1) & 0xFFFF:
                    # Missing middle fragment inside FU-A IDR.
                    self._idr_state = None
        else:
            self.has_keyframe = True
            self._idr_state = None


class Transcoder:
    """ffmpeg that decodes the panel stream and re-encodes it for the phones."""

    # For the trace: the call it works for, and its own name in it (a ring has
    # two encoders). Set by start().
    _trace_count = 0
    _trace_ref = trace.NO_CALL
    _trace_name = "encoder"
    _trace_started = 0.0
    # The newest keyframe fed before the first output frame, and its relative
    # timestamp offset. ffmpeg skips what it cannot decode (a first keyframe
    # without its SPS), and otherwise every delay reads too long by that much.
    _first_idr_label: int | None = None
    _in_skip = 0

    def __init__(
        self,
        sps: bytes | None,
        pps: bytes | None,
        *,
        max_bitrate: int = DEFAULT_BITRATE,
        max_width: int = DEFAULT_MAX_WIDTH,
        max_height: int = DEFAULT_MAX_HEIGHT,
        max_fps: int = DEFAULT_MAX_FPS,
        fixed_canvas: bool = False,
        snapshots: bool = True,
    ) -> None:
        self._sps, self._pps = sps, pps
        self.max_bitrate = max(MIN_BITRATE, int(max_bitrate))
        self.max_width = max(160, int(max_width) & ~1)
        self.max_height = max(120, int(max_height) & ~1)
        self.max_fps = max(MIN_FPS, min(MAX_FPS, int(max_fps)))
        self.fixed_canvas = bool(fixed_canvas)
        self.snapshots = bool(snapshots)
        self._last_in_sps: bytes | None = sps
        self._in_port = 0
        self._sdp = ""
        # Normalize inbound panel RTP to PT 96 and keep SSRC/seq/ts continuous
        # across B2BUA leg switches (matching /av's AvRtp): panels like 40507
        # negotiate PT 97 on incoming rings, which ffmpeg's PT-96 SDP silently
        # dropped, and mid-call SSRC switches stalled ffmpeg with "too late".
        self._in_rtp = AvRtp(3000)
        self._feed = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._feed.setblocking(False)
        self._out_tr: asyncio.DatagramTransport | None = None
        self._enc_sender = None
        self._proc: asyncio.subprocess.Process | None = None
        self._tasks: list[asyncio.Task] = []
        self._sinks: list = []
        self._listening = False
        self._ready = False
        self._backlog_fn = lambda: ([], [])
        self._on_ready = None
        # Optional callback invoked if ffmpeg exits unexpectedly while active.
        self.on_exit = None
        # Optional callback invoked whenever the encoder completes a keyframe
        # (gop.has_keyframe transitions False -> True), allowing direct-fallback
        # sessions to promote back onto the transcoder immediately.
        self.on_keyframe = None
        # The panel stream (media_handler's video protocol: one per hub, the
        # same for every call) whose packets feed this transcoder. Set by
        # whoever attaches it, to detach it from the same place.
        self.video_proto = None
        # The accessory's call generation this transcoder was started for.
        # The protocol cannot tell two calls apart; the generation can.
        self.generation: int | None = None
        self.gop = EncodedGop()
        self.stats = {"in": 0, "out": 0}
        # How far behind the panel the re-encoded video runs: for each input
        # frame (RTP timestamp, relative to the first one fed) the time its
        # last packet went to ffmpeg; for each output frame, the time it came
        # back. Input frames are filed under the timestamp ffmpeg will give
        # them, not always their own: see _close_frame.
        # The first output frame is the first one fed (the group starts
        # at its keyframe). The encoder rounds its timestamps to its own
        # 15 fps clock while the panel's are slightly irregular, so a later
        # output frame matches the nearest input frame within half a frame.
        # A diagnostic for the log only: if ffmpeg drops that first frame (a
        # keyframe damaged on the relay), every later sample shifts by a frame
        # or stops matching, so compare views with that in mind.
        self._in_first_ts: int | None = None
        self._in_at: OrderedDict[int, float] = OrderedDict()
        # Maps each ffmpeg output label (rel_label) to the input frame's true
        # capture timestamp relative to _in_first_ts. Because early AUD flush
        # makes ffmpeg stamp frame N+1 with frame N's closing timestamp, any
        # panel pause (such as a 40517's ~500 ms 720x576 -> 320x240 switch)
        # would otherwise emit frame N+1 ~500 ms in the past, spiking Home Hub
        # RTCP jitter and triggering FIR requests.
        self._in_true: OrderedDict[int, int] = OrderedDict()
        self._record_delay = True
        # The newest frame being fed (see _close_frame): its RTP timestamp, the
        # one ffmpeg will give it, whether an AUD closed it, whether it has to
        # be restamped and already was, and its key in _in_at (None: no entry).
        self._frame_ts: int | None = None
        self._frame_label: int | None = None
        self._frame_closed = False
        self._restamp = self._restamped = False
        self._fed_label: int | None = None
        # Early frame flush (see _aud_due): the panel SSRC it applies to, the
        # newest frame-ending packet (sequence, timestamp), and whether this
        # stream proved to set the marker on more than one packet per frame.
        self._aud_ssrc: int | None = None
        self._aud_mark: tuple[int, int] | None = None
        self._aud_off = False
        # Live wall-clock continuity tracker for same-SSRC encoder clock jumps.
        # _last_live_ts/_last_live_at track the previous frame; _clock_base_ts/
        # _clock_base_at track the stream's minimum-delay wall-clock baseline
        # so a transient network stall followed by a delayed burst (even with
        # missing frames inside the burst) never triggers a false re-anchor.
        self._last_live_ts: int | None = None
        self._last_live_at: float | None = None
        self._clock_base_ts: int | None = None
        self._clock_base_at: float | None = None
        self._out_first_ts: int | None = None
        self._last_raw_out_ts: int | None = None
        self._last_remapped_ts: int | None = None
        self.frame_delays: list[float] = []
        # The latest decoded picture, as JPEG (SNAPSHOT_FPS).
        self.last_jpeg: bytes | None = None

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self, backlog_fn, on_ready=None, defer: bool = False) -> bool:
        """Start ffmpeg and, as soon as it listens, give it the panel group.

        ``backlog_fn`` returns ``(prefix, group)`` of the panel packets already
        in memory. Without them the transcoder would have no keyframe to start
        from until the panel's next one, three seconds later.

        ``defer``: only start ffmpeg; begin() later gives it the group and the
        live stream. An encoder started before the call's video exists (#48)
        must not take the first packets live: the relay delivers them a little
        out of order, ffmpeg's RTP input dropped the late one as "received too
        late", the first keyframe was broken, and the view fell back to the
        panel's next keyframe (3.6 s). The group replayed in sequence order is
        what the encoder always started from.
        """
        loop = asyncio.get_running_loop()
        if trace.ON:
            Transcoder._trace_count += 1
            self._trace_name = f"encoder_{Transcoder._trace_count}"
            self._trace_ref, self._trace_started = trace.current(), time.monotonic()
            trace.event(self._trace_name, "spawn", self._trace_ref, kbps=self.max_bitrate,
                        width=self.max_width, height=self.max_height, fps=self.max_fps,
                        early=defer, standby=not self.snapshots)
        self._out_tr, _ = await loop.create_datagram_endpoint(
            lambda: _Datagrams(self._from_encoder), local_addr=("127.0.0.1", 0))
        out_port = self._out_tr.get_extra_info("sockname")[1]
        # Picked right before ffmpeg takes it, so nobody else can in between.
        self._in_port = free_udp_port()
        sprop = ""
        if self._sps and self._pps:
            sprop = (";sprop-parameter-sets="
                     f"{base64.b64encode(self._sps).decode()},"
                     f"{base64.b64encode(self._pps).decode()}")
        # The frame rate must be declared. The panel SPS carries no timing
        # info, and without it ffmpeg assumes 90000 frames per second (the RTP
        # clock). The encoder then spreads 300 kbit over ninety thousand frames:
        # three bits each, which is a grey blur. Seen on 26 September.
        sdp = ("v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=Vimar transcode\r\n"
               "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
               f"m=video {self._in_port} RTP/AVP 96\r\n"
               "a=rtpmap:96 H264/90000\r\n"
               f"a=framerate:{PANEL_FPS}\r\n"
               f"a=fmtp:96 packetization-mode=1{sprop}\r\n")
        # Shielded: cancellation while the executor writes the temp SDP must
        # still unlink the file instead of leaking it in /tmp.
        written = loop.run_in_executor(
            None, write_sdp, "vimar_intercom_transcode_", sdp)
        try:
            self._sdp = await asyncio.shield(written)
        except asyncio.CancelledError:
            written.add_done_callback(_unlink_when_written)
            raise
        # True VFR leaky-bucket rate limiter + downscale-only filter:
        # - Register 0 (ld(0)) tracks the next ideal release timestamp,
        #   advancing by 1/max_fps from max(t, ld(0)) on each accepted frame,
        #   with a half-frame tolerance (0.5/max_fps) that absorbs real panel
        #   RTP jitter (40-81 ms measured on 40517 15 fps streams) without
        #   exceeding max_fps long-term. Restores full ~15 fps on jittered
        #   15 fps views (up from 8.8-10.0 fps under the old fixed 0.95/F gap),
        #   lifts 25 fps incoming rings from 12.5 to 15.0 fps, caps 16+ fps
        #   streams at <=max_fps, never duplicates slower streams (e.g. 8 fps),
        #   resets cleanly on timestamp wrap (lt(t, ld(0)-1)), and drops 100%
        #   of 1-tick compressed mid-GOP backlog frames before the live edge.
        # - -fps_mode passthrough preserves exact panel RTP timestamps so x264
        #   VFR VBV stays on target across both 15 fps views and 25 fps rings
        #   (ffmpeg 8.1's -fpsmax runs CFR and duplicates slow streams; the old
        #   hard-coded :fps=15 overran 25 fps rings by 1.67x to 520-750 kbit/s).
        f = self.max_fps
        if self.fixed_canvas:
            # Incoming rings on panels like the Vimar 40517 start at
            # 720x576 (5:4) during 183 early media and switch to 320x240 (4:3)
            # ~600 ms after 200 OK. With downscale-only `min(iw,W)` scaling,
            # libx264 locks on 450x360 SAR 1:1 during 720x576 and then
            # stretches 320x240 back into 450x360 with SAR 16:15, emitting a
            # second SPS mid-stream that makes Apple Home Hub send an immediate
            # FIR and stutter. Padding into a fixed canvas with square pixels
            # (`setsar=1`) keeps one identical SPS across the switch. Clamping
            # the canvas to the opening SPS dimensions (when known) avoids
            # upscaling steady 320x240 panels such as the 40515.
            dims = _sps_dimensions(self._sps)
            canvas_w = max(160, min(self.max_width, dims[0]) & ~1) if dims else self.max_width
            canvas_h = max(120, min(self.max_height, dims[1]) & ~1) if dims else self.max_height
            scale_vf = (
                f"scale={canvas_w}:{canvas_h}"
                ":force_original_aspect_ratio=decrease:force_divisible_by=2,"
                f"pad={canvas_w}:{canvas_h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
            )
        else:
            scale_vf = (
                f"scale='min(iw,{self.max_width})':'min(ih,{self.max_height})'"
                ":force_original_aspect_ratio=decrease:force_divisible_by=2"
            )
        video_vf = (
            f"select='if(eq(n,0)+lt(t,ld(0)-1),st(0,t+1/{f})*0+1,"
            f"if(gte(t,ld(0)-0.5/{f}),st(0,max(t,ld(0))+1/{f})*0+1,0))',"
            f"{scale_vf}"
        )
        # Second output (when snapshots=True): pictures for the Home app from
        # the same decoder. Timestamp-based `select` + `-fps_mode passthrough`
        # emits the very first decoded frame immediately (~225-279 ms faster
        # than `fps=2`, which waited for subsequent timestamps before choosing
        # its first frame), resets cleanly on timestamp wrap, and emits at most
        # SNAPSHOT_FPS thereafter. Standby prewarm encoders pass snapshots=False
        # so dual-tier rings do not encode duplicate JPEGs on the Pi 5.
        snapshot_interval = 1.0 / SNAPSHOT_FPS
        snapshot_vf = (
            f"select='isnan(prev_selected_t)+lt(t,prev_selected_t)"
            f"+gte(t-prev_selected_t,{snapshot_interval:g})'"
        )
        snapshot_out = [
            "-an", "-vf", snapshot_vf, "-fps_mode", "passthrough", *ENC_TIME_BASE,
            "-c:v", "mjpeg", "-strict", "unofficial", "-threads", "1", "-q:v", "5",
            "-flush_packets", "1", "-f", "image2pipe", "pipe:1",
        ] if self.snapshots else []
        self._proc = await asyncio.create_subprocess_exec(
            ffmpeg_binary(), "-hide_banner", "-nostats", "-loglevel", "warning",
            "-protocol_whitelist", "file,udp,rtp",
            "-analyzeduration", "0", "-probesize", "32",
            # 40 ms to reorder packets delivered out of order by the cloud relay
            # (~34 ms measured), then move on instead of stalling 100-220 ms per
            # lost packet on high-rate 720x576@25 rings.
            "-max_delay", str(TRANSCODER_MAX_DELAY_US),
            # One decoding thread. ffmpeg's default frame threading (4 threads
            # on a Pi 5) keeps 4 frames in the decoder: measured on a 40517,
            # every re-encoded frame reached the phone 335-345 ms after it was
            # fed (p90 up to 538 ms); 69 ms with one thread on the synthetic
            # stream. The photo and passive stream decoders already run this way.
            "-threads", "1",
            *LOOPBACK_INPUT, "-i", self._sdp,
            "-an", "-vf", video_vf, *ENC_TIME_BASE,
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-profile:v", "baseline", "-pix_fmt", "yuv420p",
            "-fps_mode", "passthrough",
            # Keyframes by time, not by count: the panel frame rate fluctuates.
            # Emit at 0.5 s cadence during the first 2 s for fast initial 4G/5G
            # lock-in and FIR recovery, then settle to 1.0 s steady state.
            "-force_key_frames",
            (
                f"expr:isnan(prev_forced_t)+gte(t,prev_forced_t+"
                f"if(lt(t,{KEYFRAME_INITIAL_WINDOW:g}),"
                f"{KEYFRAME_INITIAL_SECONDS:g},{KEYFRAME_SECONDS:g}))"
            ),
            "-g", str(self.max_fps * 2), "-sc_threshold", "0", "-bf", "0",
            "-b:v", f"{self.max_bitrate}k",
            "-maxrate", f"{self.max_bitrate}k",
            "-bufsize", f"{self.max_bitrate}k",
            # One slice per frame, one thread: the usual shape for HomeKit
            # (otherwise zerolatency cuts every frame in three).
            "-threads", "1",
            "-x264-params", "repeat-headers=1:slices=1",
            "-payload_type", "96", "-f", "rtp",
            f"rtp://127.0.0.1:{out_port}?pkt_size=1200",
            *snapshot_out,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if self.snapshots else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE)
        # The decoder reports every lost packet it conceals. That is its job,
        # not a failure, and with the relay losing two in a hundred it would
        # flood the Home Assistant log. An early (defer=True) encoder that
        # bound its port and timed out before any RTP arrived (a call that
        # never answered) is benign too.
        self._tasks.append(asyncio.create_task(
            log_stderr(
                self._proc, "ffmpeg transcode", concealment_is_normal=True,
                timeout_is_normal=(lambda: self._listening and not self._ready) if defer else False,
            )))
        if self.snapshots and self._proc.stdout is not None:
            self._tasks.append(asyncio.create_task(self._read_pictures(self._proc.stdout)))
        if self.on_exit is not None:
            self._tasks.append(asyncio.create_task(self._watch_exit(self._proc)))

        # ffmpeg opens the port only after reading the SDP: anything that
        # arrives earlier is lost. We wait until the port is taken.
        waited = 0.0
        while not port_bound(self._in_port) and waited < BIND_TIMEOUT:
            if not self.running:
                return False
            await asyncio.sleep(0.01)
            waited += 0.01
        if not self.running or not port_bound(self._in_port):
            await stop_ffmpeg(self._proc, fast=True)
            return False
        self._listening = True
        self._backlog_fn, self._on_ready = backlog_fn, on_ready
        if trace.ON:
            trace.event(self._trace_name, "ready", self._trace_ref, ms=trace.ms_since(self._trace_started))
        if defer:
            _LOGGER.debug("Transcoder ready, waiting for the call's video")
        else:
            self.begin()
        return True

    @property
    def begun(self) -> bool:
        return self._ready

    def begin(self) -> None:
        """Give ffmpeg the panel group in sequence order, then the live stream.
        No await inside: the two join with no lost or duplicated packet."""
        if self._ready:
            return
        prefix, gop = self._backlog_fn()
        prefix_list, gop_list = list(prefix), list(gop)
        if prefix_list and gop_list and len(gop_list[0]) >= 12:
            # Synthesized SPS/PPS prefix packets copy gop[0]'s sequence number
            # (see homekit_media._stap_a). Place them immediately before gop[0]
            # in sequence space so ffmpeg's RTP demuxer does not drop gop[0]
            # (the IDR FU-A start fragment) as a duplicate sequence number.
            first_seq = struct.unpack_from("!H", gop_list[0], 2)[0]
            shifted = []
            for i, pkt in enumerate(prefix_list):
                if len(pkt) >= 12:
                    p = bytearray(pkt)
                    struct.pack_into("!H", p, 2, (first_seq - len(prefix_list) + i) & 0xFFFF)
                    shifted.append(bytes(p))
                else:
                    shifted.append(pkt)
            prefix_list = shifted
        # Mid-GOP join (e.g. a 5G HomeKit view opening 5 s into a 40517 ring,
        # replacing the 300k prewarm with a 132k encoder): gop_list can hold
        # 250+ packets (~40 frames = 1.6 s of past video). Feeding them with
        # their original RTP timestamps makes ffmpeg decode AND re-encode all
        # 40 stale frames at 10x speed, blasting ~32 KB and +1.4 s of RTP clock
        # into DirectVideo.on_live() in ~150 ms — observed live on a 40517 over
        # 5G as 855 ms RR jitter, FIR/PLI panic requests, and multi-second A/V
        # buffer delay on the Home Hub.
        #
        # Compressing intermediate backlog frames (frames 1..N-2) to 1-tick
        # (0.011 ms) spacing lets ffmpeg's H.264 decoder rebuild its full DPB
        # reference state cleanly while the VFR `select` filter drops 100% of
        # those stale intermediate frames before libx264. Frame 0 stays as the
        # immediate opening IDR, frame N-1 (the live edge) lands one frame step
        # later, and AvRtp.ts_off shifts live packets seamlessly onto that edge
        # (~5 ms RFC 3550 jitter, zero burst, clean decode).
        prefix_list, gop_list, live_ts_off = self._compress_backlog(prefix_list, gop_list)
        # Skip recording synthetic 1-tick compressed intermediate timestamps in
        # _in_at so _fed_at's median frame spacing stays accurate from frame 1.
        live_edge_ts = (
            struct.unpack_from("!I", gop_list[-1], 4)[0]
            if live_ts_off is not None and gop_list and len(gop_list[-1]) >= 12
            else None
        )
        first_ts = (
            struct.unpack_from("!I", gop_list[0], 4)[0]
            if live_ts_off is not None and gop_list and len(gop_list[0]) >= 12
            else None
        )
        # A panel that marks every slice shows it in the group already: look
        # before feeding it, or the opening keyframe itself would be split.
        for pkt in gop_list:
            if len(pkt) >= 12:
                self._aud_due(pkt, struct.unpack_from("!I", pkt, 8)[0])
        self._aud_mark = None    # the same packets come again, renumbered
        try:
            for pkt in prefix_list + gop_list:
                self._record_delay = not (
                    live_edge_ts is not None and len(pkt) >= 12
                    and struct.unpack_from("!I", pkt, 4)[0] not in (first_ts, live_edge_ts)
                )
                self._send(pkt)
        finally:
            self._record_delay = True
        if live_ts_off is not None:
            self._in_rtp.ts_off = (self._in_rtp.ts_off + live_ts_off) & 0xFFFFFFFF
        if self._in_rtp.last is not None:
            now = time.monotonic()
            self._last_live_ts = self._in_rtp.last[1]
            self._last_live_at = now
            self._clock_base_ts = self._last_live_ts
            self._clock_base_at = now
        self._ready = True
        if trace.ON:
            trace.event(self._trace_name, "begin", self._trace_ref, packets=len(prefix_list) + len(gop_list))
        if self._on_ready:
            self._on_ready()    # anchor to the live stream, at the same instant
        _LOGGER.info(
            "Transcoding started (%d panel packets, max %dx%d@%dfps %dk)",
            len(prefix_list) + len(gop_list), self.max_width, self.max_height,
            self.max_fps, self.max_bitrate)

    def _compress_backlog(
        self, prefix_list: list[bytes], gop_list: list[bytes],
    ) -> tuple[list[bytes], list[bytes], int | None]:
        """Compress intermediate frame timestamps in a multi-frame panel GOP so
        ffmpeg decodes all reference frames while `select` skips stale ones."""
        if len(gop_list) < 3 or any(len(p) < 12 for p in gop_list):
            return prefix_list, gop_list, None
        ssrc0 = struct.unpack_from("!I", gop_list[0], 8)[0]
        if any(struct.unpack_from("!I", p, 8)[0] != ssrc0 for p in gop_list[1:]):
            return prefix_list, gop_list, None
        distinct_ts: list[int] = []
        seen: set[int] = set()
        for p in gop_list:
            ts = struct.unpack_from("!I", p, 4)[0]
            if ts not in seen:
                seen.add(ts)
                distinct_ts.append(ts)
        # Ensure live edge passes select (>= 0.95 / max_fps) with headroom.
        step = max(9000, int(90000 / self.max_fps) + 900)
        if len(distinct_ts) <= 2 or len(distinct_ts) - 1 >= step:
            return prefix_list, gop_list, None
        ts_first, ts_last = distinct_ts[0], distinct_ts[-1]
        span = (ts_last - ts_first) & 0xFFFFFFFF
        if not (step < span < 0x80000000):
            return prefix_list, gop_list, None
        mapped_last = (ts_first + step) & 0xFFFFFFFF
        ts_map = {ts_first: ts_first, ts_last: mapped_last}
        for idx, orig_ts in enumerate(distinct_ts[1:-1], start=1):
            ts_map[orig_ts] = (ts_first + idx) & 0xFFFFFFFF

        def _remap(packets: list[bytes]) -> list[bytes]:
            out = []
            for p in packets:
                if len(p) >= 12:
                    orig = struct.unpack_from("!I", p, 4)[0]
                    if orig in ts_map:
                        b = bytearray(p)
                        struct.pack_into("!I", b, 4, ts_map[orig])
                        out.append(bytes(b))
                        continue
                out.append(p)
            return out

        live_ts_off = (mapped_last - ts_last) & 0xFFFFFFFF
        return _remap(prefix_list), _remap(gop_list), live_ts_off

    async def _read_pictures(self, stdout) -> None:
        """Keep the latest JPEG. Read to the end whatever happens: a full
        pipe would block ffmpeg, and the phones' video with it."""
        buf = b""
        while True:
            try:
                chunk = await stdout.read(65536)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Transcoder pictures: read failed", exc_info=True)
                return
            if not chunk:
                return
            buf += chunk
            while True:
                start = buf.find(b"\xff\xd8")
                if start < 0:
                    buf = b""
                    break
                end = buf.find(b"\xff\xd9", start + 2)
                if end < 0:
                    buf = buf[start:]
                    if len(buf) > JPEG_MAX:
                        buf = b""
                    break
                self.last_jpeg = buf[start:end + 2]
                if trace.ON:
                    trace.once(self._trace_name, "first_jpeg", self._trace_ref, **trace.picture(self.last_jpeg))
                buf = buf[end + 2:]

    def feed(self, packet: bytes) -> None:
        """A live packet from the panel."""
        if self._ready:
            self._send(packet)

    def _aud_due(self, out: bytes, ssrc: int) -> bool:
        """Whether to close this packet's frame with an Access Unit Delimiter.

        ffmpeg's H.264 parser releases a frame only when it sees the next one
        begin, so every live frame waited one frame interval (67 ms at 15 fps)
        before it was even decoded. An AUD glued to the last packet of a frame
        IS the beginning of the next one: the frame is decoded at once. The
        snapshots do the same (see frame_grabber). Inside the same RTP packet,
        so no sequence number moves.

        The marker bit says which packet is the last. A panel that sets it on
        every slice would get its frames cut in pieces: a second packet of an
        already closed frame turns this off for the rest of that stream (SSRC).
        "Second" by sequence number: the relay delivers out of order, and an
        earlier fragment that arrives after the marker is not one.
        """
        if ssrc != self._aud_ssrc:
            self._aud_ssrc, self._aud_mark, self._aud_off = ssrc, None, False
        seq, ts = struct.unpack_from("!HI", out, 2)
        ends = _ends_vcl_frame(out)
        mark = self._aud_mark
        if mark is not None and ts == mark[1] and not self._aud_off:
            ahead = _signed16(seq - mark[0])
            if ahead > 0 or (ends and ahead < 0):
                self._aud_off = True
                _LOGGER.debug("Transcoder: the panel sets the marker before the end of "
                              "a frame, early frame flush off for this stream")
        if not ends:
            return False
        if mark is None or _signed32(ts - mark[1]) >= 0:
            self._aud_mark = (seq, ts)
        # With padding (P=1) the end of the packet is not the end of the NAL.
        return not self._aud_off and not out[0] & 0x20

    def _close_frame(self, out: bytes, ssrc: int) -> bytes:
        """The packet as ffmpeg should get it: with an AUD if it ends its frame.

        ffmpeg stamps a frame with the RTP timestamp of the packet it begins
        in. After an AUD that is the packet that closed the frame before, so
        every frame comes out one input timestamp early. That is harmless as
        long as it is every frame: at each change from "own timestamp" to
        "the one before" two frames in a row get the same one, and the
        `select` filter drops the second. It cannot be avoided for the first
        frame of all. But the relay loses packets, and with a lost marker the
        frame gets no AUD: the next one would keep its own timestamp and the
        one after that, a good frame, was dropped (6 frames in 8 s of a real
        40517 call replayed with 3% loss). So the frame that follows an unclosed one is
        given the timestamp it would have had, on the packets it can begin in.
        """
        was_off = self._aud_off      # before a new SSRC gets its own chance
        due = self._aud_due(out, ssrc)
        ts = struct.unpack_from("!I", out, 4)[0]
        if self._frame_ts is None or _signed32(ts - self._frame_ts) > 0:
            early = self._frame_label != self._frame_ts and not was_off
            self._restamp, self._restamped = early and not self._frame_closed, False
            self._frame_label = self._frame_ts if early or self._frame_closed else ts
            self._frame_ts, self._frame_closed = ts, False
            if self._in_first_ts is None:
                self._in_first_ts = ts
            label = (self._frame_label - self._in_first_ts) & 0xFFFFFFFF
            # Taken: the frame before has it too, `select` drops this one.
            self._fed_label = None if label in self._in_at else label
        elif ts != self._frame_ts:
            return out + _AUD if due else out     # a late packet of an earlier frame
        if self._restamp:
            # The closing packet must keep its own timestamp: the next frame
            # begins in it. A frame that is all in one packet cannot have both:
            # it is left open, and the next one is restamped in its turn.
            start = media.rtp_payload_bounds(out)
            fragment = start is not None and out[start[0]] & 0x1F == 28
            if not due or not (fragment or self._restamped):
                self._restamped = True
                return out[:4] + struct.pack("!I", self._frame_label) + out[8:]
        if due:
            self._frame_closed = True
            return out + _AUD
        return out

    def _note_fed(self, ts: int) -> None:
        """Remember when the newest frame went in, under the timestamp it comes
        out with. Matched on its own it read one whole frame too much: about
        68 ms with the AUD and without it, while the real delay had dropped
        from 68 to 2 ms."""
        if self._record_delay and ts == self._frame_ts and self._fed_label is not None:
            self._in_at[self._fed_label] = time.monotonic()   # the frame's last packet so far
            self._in_at.move_to_end(self._fed_label)
            true_rel = (ts - self._in_first_ts) & 0xFFFFFFFF
            self._in_true[self._fed_label] = true_rel
            self._in_true.move_to_end(self._fed_label)
            while len(self._in_at) > FRAME_DELAY_KEEP:
                old_label, _ = self._in_at.popitem(last=False)
                self._in_true.pop(old_label, None)

    def _send(self, packet: bytes) -> None:
        fed_ts = None
        if len(packet) >= 12:
            raw_seq = struct.unpack_from("!H", packet, 2)[0]
            raw_ssrc = struct.unpack_from("!I", packet, 8)[0]
            prev_ssrc = self._in_rtp.ssrc
            prev_head = self._in_rtp.head
            prev_last = self._in_rtp.last
            in_sps = _extract_sps(packet)
            if in_sps is not None:
                if (
                    self._ready
                    and self._last_in_sps is not None
                    and in_sps != self._last_in_sps
                    and prev_ssrc is not None
                    and raw_ssrc == prev_ssrc
                    and prev_head is not None
                ):
                    # When a panel (e.g. Vimar 40517) answers a ring and
                    # switches resolution on the same SSRC (720x576 -> 320x240),
                    # it aborts the in-flight frame, leaving a 6-7 packet
                    # sequence hole right before the new SPS. Closing that hole
                    # via AvRtp.follow() avoids ffmpeg's 40 ms RTP reorder
                    # stall, "RTP: missed N packets" warnings, and a concealed
                    # transition frame, while leaving ordinary same-SPS relay
                    # losses untouched so reordered packets are still rescued.
                    expected_raw_seq = (prev_head - self._in_rtp.seq_off) & 0xFFFF
                    raw_gap = _signed16(raw_seq - expected_raw_seq)
                    if 1 < raw_gap < 1000:
                        self._in_rtp.follow(raw_seq)
                        _LOGGER.debug(
                            "Transcoder: panel SPS changed across %d-packet seq gap, closing gap",
                            raw_gap - 1,
                        )
                self._last_in_sps = in_sps
            out = self._in_rtp.fix(packet, 96)
            if self._ready:
                now = time.monotonic()
                out_seq, out_ts = struct.unpack_from("!HI", out, 2)
                ssrc_swapped = prev_ssrc is not None and raw_ssrc != prev_ssrc
                if ssrc_swapped or self._last_live_ts is None or self._last_live_at is None:
                    self._last_live_ts = out_ts
                    self._last_live_at = now
                    self._clock_base_ts = out_ts
                    self._clock_base_at = now
                else:
                    dt_wall = max(0.0, now - self._last_live_at)
                    expected = round(dt_wall * 90000)
                    dt_rtp = _signed32(out_ts - self._last_live_ts)
                    base_wall = max(0.0, now - self._clock_base_at)
                    wall_ts = (self._clock_base_ts + round(base_wall * 90000)) & 0xFFFFFFFF
                    drift = _signed32(out_ts - wall_ts)
                    # Only re-anchor on genuine clock discontinuities:
                    # - forward jump: BOTH stepped >1.5 s faster than packet-to-packet
                    #   wall time AND landed >1.5 s ahead of the stream's wall-clock
                    #   baseline (rules out delayed bursts after a network stall and
                    #   missing-frame holes inside a delayed burst);
                    # - backward jump / reset: timestamp went backwards >1.5 s.
                    jumped_forward = (
                        dt_rtp > expected + VIDEO_CLOCK_JUMP_TICKS
                        and drift > VIDEO_CLOCK_JUMP_TICKS
                    )
                    jumped_backward = dt_rtp < -VIDEO_CLOCK_JUMP_TICKS
                    if jumped_forward or jumped_backward:
                        seq_ahead = prev_head is None or _signed16(out_seq - prev_head) > 0
                        if seq_ahead:
                            # Same-SSRC encoder clock jump or reset: re-anchor
                            # ts_off to the stream's wall-clock baseline so
                            # ffmpeg's -fps_mode passthrough emits continuous
                            # timestamps without locking in stall drift.
                            wall_step = _signed32(wall_ts - self._last_live_ts)
                            step = max(FRAME_TICKS, min(VIDEO_CLOCK_MAX_STEP_TICKS, wall_step))
                            target_ts = (self._last_live_ts + step) & 0xFFFFFFFF
                            self._in_rtp.ts_off = (
                                self._in_rtp.ts_off + target_ts - out_ts
                            ) & 0xFFFFFFFF
                            b = bytearray(out)
                            struct.pack_into("!I", b, 4, target_ts)
                            out = bytes(b)
                            self._in_rtp.last = (out_seq, target_ts)
                            out_ts = target_ts
                            self._last_live_ts = target_ts
                            self._last_live_at = now
                            self._clock_base_ts = target_ts
                            self._clock_base_at = now
                            _LOGGER.info(
                                "Transcoder: panel video clock jumped by %+.2f s on same SSRC, re-anchoring",
                                (dt_rtp - expected) / 90000,
                            )
                        else:
                            # Late straggler from before a recent clock jump
                            # (either direction): drop it and preserve AvRtp.last.
                            self._in_rtp.last = prev_last
                            return
                    else:
                        if 0 < drift <= VIDEO_CLOCK_JUMP_TICKS:
                            # Gently track minimum-delay arrival so fast
                            # oscillators or an initially delayed packet never
                            # accumulate false positive drift over time.
                            self._clock_base_ts = out_ts
                            self._clock_base_at = now
                        if _signed32(out_ts - self._last_live_ts) >= 0:
                            self._last_live_ts = out_ts
                            self._last_live_at = now
            # On the packet as ffmpeg gets it: timestamps already re-anchored.
            fed_ts = struct.unpack_from("!I", out, 4)[0]
            out = self._close_frame(out, raw_ssrc)
        else:
            out = packet
        try:
            self._feed.sendto(out, ("127.0.0.1", self._in_port))
            self.stats["in"] += 1
        except OSError:
            return
        if fed_ts is not None:
            self._note_fed(fed_ts)
            if self._out_first_ts is None and 5 in _nal_types(packet):
                self._first_idr_label = self._fed_label

    def _from_encoder(self, data: bytes, addr) -> None:
        if len(data) < 12 or is_rtcp(data):
            return
        # Only our ffmpeg: the first sender that writes to this socket.
        if self._enc_sender is None:
            self._enc_sender = addr
        elif addr != self._enc_sender:
            return
        self.stats["out"] += 1
        raw_ts = struct.unpack_from("!I", data, 4)[0]
        if self._out_first_ts is None:
            self._out_first_ts = raw_ts
            if self._first_idr_label in self._in_at:
                self._in_skip = self._first_idr_label
                if trace.ON:
                    trace.event(self._trace_name, "first_frame_fed", self._trace_ref,
                                at=self._in_at[self._first_idr_label])
        rel = ((raw_ts - self._out_first_ts) + self._in_skip) & 0xFFFFFFFF
        remapped_ts = self._remap_out_ts(raw_ts, rel)
        if remapped_ts != raw_ts:
            data = data[:4] + struct.pack("!I", remapped_ts) + data[8:]
        if trace.ON:
            trace.rtp(self._trace_name, "encoded", data, 90000, self._trace_ref, video=True)
        if data[1] & 0x80:                        # the last packet of an output frame
            fed = self._fed_at(rel)
            if fed is not None and len(self.frame_delays) < FRAME_DELAY_SAMPLES:
                self.frame_delays.append(time.monotonic() - fed)
        had_keyframe = self.gop.has_keyframe
        self.gop.add(data)
        for sink in tuple(self._sinks):
            try:
                sink(data)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Forwarding the transcoded video failed")
        # Fire on_keyframe AFTER forwarding to existing sinks so a newly
        # promoted direct-fallback session (which replays self.gop.packets
        # including ``data`` and then attaches via add_sink) never receives
        # ``data`` twice.
        if trace.ON and not had_keyframe and self.gop.has_keyframe:
            trace.once(self._trace_name, "first_keyframe", self._trace_ref)
        if not had_keyframe and self.gop.has_keyframe and self.on_keyframe is not None:
            try:
                self.on_keyframe(self)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Transcoder on_keyframe callback failed")

    def add_sink(self, sink) -> None:
        self._sinks.append(sink)

    def remove_sink(self, sink) -> None:
        if sink in self._sinks:
            self._sinks.remove(sink)

    async def _watch_exit(self, proc) -> None:
        """Notify the accessory if the shared transcoder crashes mid-call so
        attached views fall back to direct video instead of freezing forever."""
        try:
            await proc.wait()
        except asyncio.CancelledError:
            return
        if self._proc is proc and self._ready:
            self._ready = False
            cb = self.on_exit
            if cb is not None:
                try:
                    cb(self)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Transcoder on_exit callback failed")

    async def stop(self) -> None:
        self._ready = False
        self._sinks.clear()
        sdp = self._sdp
        self._sdp = ""
        started, cpu = time.monotonic(), trace.cpu_ms(self._proc) if trace.ON else 0.0
        try:
            # ffmpeg first: its readers drain stdout and stderr until it is gone,
            # so it never blocks on a full pipe while it shuts down. fast: it only
            # writes RTP and a pipe of pictures, there is no file to finish.
            await stop_ffmpeg(self._proc, fast=True)
        finally:
            for task in self._tasks:
                task.cancel()
            if self._out_tr:
                self._out_tr.close()
                self._out_tr = None
            self._feed.close()
            if sdp:
                try:
                    await asyncio.get_running_loop().run_in_executor(None, _unlink, sdp)
                except asyncio.CancelledError:
                    asyncio.get_running_loop().run_in_executor(None, _unlink, sdp)
                    raise
        if trace.ON:
            delays = trace.Series()
            delays.values = [d * 1000 for d in self.frame_delays]
            trace.event(self._trace_name, "stop", self._trace_ref, ms=trace.ms_since(started), cpu_ms=cpu,
                        packets_in=self.stats["in"], packets_out=self.stats["out"],
                        aud_off=self._aud_off, **delays.summary("frame_delay_ms_"))
            trace.end(self._trace_ref, self._trace_name)
        _LOGGER.info("Transcoding stopped: %d panel packets in, %d transcoded packets out%s",
                     self.stats["in"], self.stats["out"], self.delay_summary())

    def _match_label(self, rel: int) -> int | None:
        """Find the nearest recorded input label within half a frame of ``rel``.

        Derives the frame tick spacing from observed input timestamps instead of
        assuming 15 fps (6000 ticks), so 25 fps rings (3600 ticks) do not match
        adjacent frames."""
        rels = sorted(self._in_at)
        if not rels:
            return None
        if len(rels) >= 2:
            steps = sorted(b - a for a, b in zip(rels, rels[1:], strict=False) if b > a)
            step = max(1500, min(9000, steps[len(steps) // 2])) if steps else FRAME_TICKS
        else:
            step = FRAME_TICKS
        tol = step // 2
        i = bisect.bisect_left(rels, rel)
        near = [r for r in rels[max(0, i - 1):i + 1] if abs(r - rel) <= tol]
        if not near:
            return None
        return min(near, key=lambda r: abs(r - rel))

    def _remap_out_ts(self, raw_ts: int, rel: int) -> int:
        """Restore the input frame's true capture RTP timestamp after early AUD
        flush caused ffmpeg to stamp frame N+1 with frame N's closing timestamp."""
        if self._last_raw_out_ts is not None and raw_ts == self._last_raw_out_ts:
            return self._last_remapped_ts
        matched = self._match_label(rel)
        if matched is not None:
            shift = _signed32(self._in_true[matched] - matched)
            new_ts = (raw_ts + shift) & 0xFFFFFFFF
        else:
            new_ts = raw_ts
        if (
            self._last_remapped_ts is not None
            and self._last_raw_out_ts is not None
            and _signed32(raw_ts - self._last_raw_out_ts) > 0
            and _signed32(new_ts - self._last_remapped_ts) <= 0
        ):
            new_ts = (self._last_remapped_ts + _signed32(raw_ts - self._last_raw_out_ts)) & 0xFFFFFFFF
        self._last_raw_out_ts = raw_ts
        self._last_remapped_ts = new_ts
        return new_ts

    def _fed_at(self, rel: int) -> float | None:
        """When the input frame that comes out with timestamp `rel` was fed,
        the nearest within half a frame (_in_at is keyed by output timestamp,
        see _close_frame)."""
        matched = self._match_label(rel)
        return None if matched is None else self._in_at[matched]

    def delay_summary(self) -> str:
        """", frame delay median 68 ms (p90 75 ms, 120 frames)", or "" with none."""
        d = sorted(self.frame_delays)
        if not d:
            return ""
        return (f", frame delay median {d[len(d) // 2] * 1000:.0f} ms"
                f" (p90 {d[int(len(d) * 0.9)] * 1000:.0f} ms, {len(d)} frames)")
