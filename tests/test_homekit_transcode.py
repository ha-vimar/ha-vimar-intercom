"""The group coming out of the transcoder: where a new view starts.

A view that opens first receives the last transcoded group, from the SPS on.
It must be recognized correctly: if the group does not yet hold a whole
keyframe, the phone has nothing to decode.
"""
import struct

import pytest
from harness.homekit import FakeSdpFfmpeg  # noqa: E402

from custom_components.vimar_intercom import homekit_transcode as tc


def rtp(payload: bytes, seq: int = 1) -> bytes:
    return bytes([0x80, 96]) + struct.pack("!HII", seq, 0, 1) + payload


STAP_SPS_PPS = rtp(b"\x78" + b"\x00\x02\x67\x42" + b"\x00\x02\x68\xce", seq=1)
IDR_START = rtp(b"\x7c\x85" + b"\xaa" * 20, seq=2)
IDR_MID = rtp(b"\x7c\x05" + b"\xbb" * 20, seq=3)
IDR_END = rtp(b"\x7c\x45" + b"\xcc" * 20, seq=4)
IDR_SINGLE = rtp(b"\x65" + b"\xdd" * 20, seq=5)
P_FRAME = rtp(b"\x41" + b"\xee" * 20, seq=6)


class TestNalTypes:
    def test_single(self):
        assert tc._nal_types(P_FRAME) == [1]

    def test_stap_a_looks_inside(self):
        assert tc._nal_types(STAP_SPS_PPS) == [7, 8]

    def test_fu_a_reports_the_fragmented_type(self):
        assert tc._nal_types(IDR_START) == [5]


class TestEncodedGop:
    def test_a_whole_fragmented_keyframe_counts(self):
        g = tc.EncodedGop()
        for p in (STAP_SPS_PPS, IDR_START, IDR_MID):
            g.add(p)
        assert not g.has_keyframe, "the end of the IDR is still missing"
        g.add(IDR_END)
        assert g.has_keyframe

    def test_an_unfragmented_keyframe_counts(self):
        g = tc.EncodedGop()
        g.add(STAP_SPS_PPS)
        g.add(IDR_SINGLE)
        assert g.has_keyframe

    def test_the_group_restarts_at_every_sps(self):
        g = tc.EncodedGop()
        for p in (STAP_SPS_PPS, IDR_SINGLE, P_FRAME, P_FRAME):
            g.add(p)
        g.add(STAP_SPS_PPS)
        assert g.packets == [STAP_SPS_PPS] and not g.has_keyframe

    def test_a_group_that_never_ends_is_capped(self):
        """An encoder that stops sending keyframes made the group grow for the
        whole call. Past the cap it is dropped until the next SPS."""
        g = tc.EncodedGop()
        g.add(STAP_SPS_PPS)
        g.add(IDR_SINGLE)
        for _ in range(tc.GOP_MAX_PACKETS + 10):
            g.add(P_FRAME)
        assert len(g.packets) <= tc.GOP_MAX_PACKETS
        assert not g.has_keyframe, "what is left has no keyframe to start from"
        g.add(STAP_SPS_PPS)
        g.add(IDR_SINGLE)
        assert g.packets == [STAP_SPS_PPS, IDR_SINGLE] and g.has_keyframe

    def test_a_tail_without_its_start_is_not_a_keyframe(self):
        """Only the end of the IDR (someone lost the start): it does not count."""
        g = tc.EncodedGop()
        g.add(STAP_SPS_PPS)
        g.add(IDR_END)
        assert not g.has_keyframe

    def test_missing_middle_fragment_rejected_and_wrap_accepted(self):
        """EncodedGop requires contiguous 16-bit sequence numbers, matching
        timestamp, and matching SSRC across an FU-A IDR."""
        def pkt(seq, payload, ts=9000, ssrc=1):
            return bytes([0x80, 96]) + struct.pack("!HII", seq, ts, ssrc) + payload

        # Gap: 100 start, 101 missing, 102 end -> rejected.
        g = tc.EncodedGop()
        g.add(STAP_SPS_PPS)
        g.add(pkt(100, b"\x7c\x85" + b"\xaa" * 10))
        g.add(pkt(102, b"\x7c\x45" + b"\xcc" * 10))
        assert not g.has_keyframe

        # Mismatched timestamp -> rejected.
        g2 = tc.EncodedGop()
        g2.add(STAP_SPS_PPS)
        g2.add(pkt(100, b"\x7c\x85" + b"\xaa" * 10, ts=9000))
        g2.add(pkt(101, b"\x7c\x45" + b"\xcc" * 10, ts=15000))
        assert not g2.has_keyframe

        # 16-bit wraparound (65534, 65535, 0) -> accepted.
        g3 = tc.EncodedGop()
        g3.add(STAP_SPS_PPS)
        g3.add(pkt(65534, b"\x7c\x85" + b"\xaa" * 10))
        g3.add(pkt(65535, b"\x7c\x05" + b"\xbb" * 10))
        g3.add(pkt(0, b"\x7c\x45" + b"\xcc" * 10))
        assert g3.has_keyframe


def test_the_panel_video_is_read_on_loopback_from_a_private_sdp(monkeypatch, assert_private_mode):
    """ffmpeg 8.1 bound the RTCP port of an SDP input on 0.0.0.0, and the SDP
    had a guessable name in /tmp that open() would follow as a symlink."""
    import asyncio
    import os

    seen = {}

    async def spawn(*args, **_kw):
        path = args[args.index("-i") + 1]
        seen["args"], seen["mode"] = args, os.stat(path).st_mode & 0o777
        with open(path) as f:
            seen["sdp"] = f.read()
        return FakeSdpFfmpeg()

    monkeypatch.setattr(tc.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(tc, "port_bound", lambda _port: True)

    async def scenario():
        t = tc.Transcoder(None, None)
        assert await t.start(lambda: ([], []))
        path = seen["args"][seen["args"].index("-i") + 1]
        await t.stop()
        return t, path

    t, path = asyncio.run(scenario())
    out = seen["args"][seen["args"].index("image2pipe") - 1:]
    assert out[1:] == ("image2pipe", "pipe:1"), "pictures for the Home app on stdout"
    i = seen["args"].index("-i")
    assert seen["args"][i - 2:i] == ("-localaddr", "127.0.0.1")
    # One decoding thread, as an input option: frame threading kept every frame
    # ~340 ms behind the panel on a 40517 (#56).
    j = seen["args"].index("-threads")
    assert j < i and seen["args"][j + 1] == "1"
    assert_private_mode(seen["mode"])
    assert f"/vimar_intercom_transcode_{t._in_port}.sdp" not in path
    assert f"m=video {t._in_port} " in seen["sdp"]
    assert not os.path.exists(path)


def test_only_our_encoder_may_feed_the_phones():
    t = tc.Transcoder(None, None)
    got = []
    t.add_sink(got.append)
    pkt = rtp(b"\x41" + b"\x00" * 10)
    t._from_encoder(pkt, ("127.0.0.1", 40000))
    t._from_encoder(pkt, ("127.0.0.1", 40001))   # another local process
    t._feed.close()
    assert got == [pkt]



def test_the_latest_picture_is_kept_across_reads():
    """JPEGs split across reads, with bytes before the first one: the last
    whole picture is kept, and the pipe is read to its end."""
    import asyncio

    one = b"\xff\xd8" + b"first" + b"\xff\xd9"
    two = b"\xff\xd8" + b"second\x00\xff\x00" + b"\xff\xd9"
    stream = b"junk" + one + two + b"\xff\xd8partial"

    async def scenario():
        reader = asyncio.StreamReader()
        for i in range(0, len(stream), 5):
            reader.feed_data(stream[i:i + 5])
        reader.feed_eof()
        t = tc.Transcoder(None, None)
        await asyncio.wait_for(t._read_pictures(reader), 1)
        t._feed.close()
        return t.last_jpeg
    assert asyncio.run(scenario()) == two


def test_a_deferred_start_feeds_nothing_until_begin(monkeypatch):
    """#48: an encoder warmed up before the call's video takes no live packet;
    begin() gives it the group in sequence order first, then the live stream."""
    import asyncio

    async def spawn(*_a, **_kw):
        return FakeSdpFfmpeg()

    monkeypatch.setattr(tc.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(tc, "port_bound", lambda _port: True)
    group = [rtp(b"\x67" + b"\x00" * 4), rtp(b"\x68" + b"\x00" * 2), rtp(b"\x65" + b"\x00" * 8)]
    live = rtp(b"\x41" + b"\x00" * 6)
    attached = []

    async def scenario():
        t = tc.Transcoder(None, None)
        sent = []
        t._send = sent.append
        assert await t.start(lambda: ([], group), on_ready=lambda: attached.append(1), defer=True)
        t.feed(live)                              # a live packet before begin: ignored
        early = (list(sent), t.begun, list(attached))
        t.begin()
        t.feed(live)
        t.begin()                                 # once only
        await t.stop()
        return early, sent

    (early_sent, early_begun, early_attached), sent = asyncio.run(scenario())
    assert early_sent == [] and not early_begun and early_attached == []
    assert sent == group + [live], "the group in order first, then the live stream"
    assert attached == [1]


def test_deferred_transcoder_quiets_idle_timeout_only_while_unbegun(monkeypatch):
    """An early (defer=True) encoder that bound its UDP port and timed out
    waiting for a call that never answered suppresses its timeout warning,
    while startup failures (before port_bound) and mid-call errors still warn."""
    import asyncio

    captured = {}

    async def fake_log(proc, label, **kw):
        captured["timeout_is_normal"] = kw.get("timeout_is_normal")

    async def spawn(*_a, **_kw):
        return FakeSdpFfmpeg()

    bound = {"ready": False}
    monkeypatch.setattr(tc, "log_stderr", fake_log)
    monkeypatch.setattr(tc.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(tc, "port_bound", lambda _port: bound["ready"])

    async def scenario():
        t = tc.Transcoder(None, None)
        start = asyncio.create_task(t.start(lambda: ([], []), defer=True))
        await asyncio.sleep(0.02)
        pred = captured["timeout_is_normal"]
        assert callable(pred) and pred() is False, "startup error before port bind still warns"
        bound["ready"] = True
        assert await start
        assert pred() is True, "listening without begin() treats 10 s RTP timeout as benign"
        t.begin()
        assert pred() is False, "once begun, mid-call errors warn again"
        await t.stop()

    asyncio.run(scenario())


def test_the_frame_delay_is_measured_from_feed_to_encoder_output(monkeypatch):
    """How far behind the panel the re-encoded video runs (#56): input frames by
    their RTP timestamp relative to the first one fed, output frames likewise
    (-fps_mode passthrough keeps them), matched on the output frame's last packet."""
    import struct as st

    def pkt(ts, marker=False):
        return st.pack("!BBHII", 0x80, (0x80 if marker else 0) | 96, 1, ts, 0x1234) + b"\x41\x00"

    clock = {"t": 100.0}
    monkeypatch.setattr(tc.time, "monotonic", lambda: clock["t"])
    t = tc.Transcoder(None, None)
    t._feed.close()
    t._feed = type("F", (), {"sendto": lambda *_a: None})()
    t._send(pkt(9000))                 # frame 0 fed at 100.00
    clock["t"] = 100.066
    t._send(pkt(15000))                # frame 1 fed at 100.066
    clock["t"] = 100.30
    t._from_encoder(pkt(777, marker=True), ("127.0.0.1", 1))    # frame 0 out: 300 ms
    clock["t"] = 100.40
    t._from_encoder(pkt(777 + 6000), ("127.0.0.1", 1))          # not its last packet
    t._from_encoder(pkt(777 + 6000, marker=True), ("127.0.0.1", 1))  # frame 1 out: 334 ms
    assert [round(d * 1000) for d in t.frame_delays] == [300, 334]
    assert t.delay_summary() == ", frame delay median 334 ms (p90 334 ms, 2 frames)"
    assert tc.Transcoder(None, None).delay_summary() == ""


def test_the_frame_delay_matches_the_panels_irregular_timestamps(monkeypatch):
    """Field test (#56): the encoder rounds its timestamps to its 15 fps clock
    (exact 6000-tick steps), the panel's are a little irregular. Exact matching
    measured one frame per view; the nearest input frame within half a frame
    is the one."""
    import struct as st

    def pkt(ts, marker=False):
        return st.pack("!BBHII", 0x80, (0x80 if marker else 0) | 96, 1, ts, 0x1234) + b"\x41\x00"

    clock = {"t": 0.0}
    monkeypatch.setattr(tc.time, "monotonic", lambda: clock["t"])
    t = tc.Transcoder(None, None)
    t._feed.close()
    t._feed = type("F", (), {"sendto": lambda *_a: None})()
    panel = [0, 5940, 12090, 17950, 24060]           # irregular, about 6000 apart
    for i, ts in enumerate(panel):
        clock["t"] = i * 0.066
        t._send(pkt(50000 + ts))
    for i in range(len(panel)):
        clock["t"] = i * 0.066 + 0.3                  # each frame out 300 ms later
        t._from_encoder(pkt(9 + i * 6000, marker=True), ("127.0.0.1", 1))
    assert [round(d * 1000) for d in t.frame_delays] == [300] * 5
    t._from_encoder(pkt(9 + 40 * 6000, marker=True), ("127.0.0.1", 1))   # nothing near: no sample
    assert len(t.frame_delays) == 5


def _start(monkeypatch, sps, pps, bound=lambda _port: True, proc=None):
    """Start a transcoder with a fake ffmpeg; returns (started, SDP text, ffmpeg)."""
    import asyncio

    seen = {}
    proc = proc or FakeSdpFfmpeg()

    async def spawn(*args, **_kw):
        with open(args[args.index("-i") + 1]) as f:
            seen["sdp"] = f.read()
        return proc

    monkeypatch.setattr(tc.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(tc, "port_bound", bound)
    monkeypatch.setattr(tc, "BIND_TIMEOUT", 0.2)

    async def scenario():
        t = tc.Transcoder(sps, pps)
        started = await t.start(lambda: ([], []))
        await t.stop()
        return started

    return asyncio.run(scenario()), seen["sdp"], proc


def test_the_sdp_declares_the_frame_rate_and_the_panels_parameter_sets(monkeypatch):
    """Without a=framerate ffmpeg assumed 90000 fps and spread 300 kbit over
    them (a grey blur, 26 September). With the panel's SPS/PPS in the SDP the
    decoder starts at the first keyframe, not at the next in-band SPS."""
    import base64
    sps, pps = b"\x67\x42\x00\x1e", b"\x68\xce\x3c\x80"
    started, sdp, _ = _start(monkeypatch, sps, pps)
    lines = [line.strip() for line in sdp.splitlines()]
    assert started
    assert f"a=framerate:{tc.PANEL_FPS}" in lines
    assert ("a=fmtp:96 packetization-mode=1;sprop-parameter-sets="
            f"{base64.b64encode(sps).decode()},{base64.b64encode(pps).decode()}") in lines
    _, sdp, _ = _start(monkeypatch, None, pps)       # half a pair: none at all
    assert "a=fmtp:96 packetization-mode=1" in [line.strip() for line in sdp.splitlines()]


def test_an_ffmpeg_that_exits_before_it_listens_is_not_started(monkeypatch):
    gone = FakeSdpFfmpeg()
    gone.returncode = 1
    started, _sdp, _ = _start(monkeypatch, None, None, bound=lambda _port: False, proc=gone)
    assert started is False


def test_an_ffmpeg_that_never_listens_is_not_started(monkeypatch):
    class Silent(FakeSdpFfmpeg):
        pass

    proc = Silent()
    started, _sdp, _ = _start(monkeypatch, None, None, bound=lambda _port: False, proc=proc)
    # Waited BIND_TIMEOUT and still never bound the input UDP port: stop the
    # deaf ffmpeg and report failure so HomeKit can fall back to DirectVideo.
    assert started is False


def _pictures(stream: bytes, chunk: int = 5000):
    import asyncio

    async def scenario():
        reader = asyncio.StreamReader(limit=1 << 22)
        for i in range(0, len(stream), chunk):
            reader.feed_data(stream[i:i + chunk])
        reader.feed_eof()
        t = tc.Transcoder(None, None)
        await asyncio.wait_for(t._read_pictures(reader), 5)
        t._feed.close()
        return t.last_jpeg
    return asyncio.run(scenario())


def test_a_picture_that_never_ends_is_dropped_and_the_next_one_kept():
    """A JPEG start with no end marker within JPEG_MAX is not a picture: kept,
    the buffer would grow with every read for the whole call."""
    good = b"\xff\xd8" + b"ok" + b"\xff\xd9"
    broken = b"\xff\xd8" + b"\x00" * (tc.JPEG_MAX + 70000)    # past JPEG_MAX a read earlier
    assert _pictures(broken + good, chunk=65536) == good
    assert _pictures(b"no picture here at all") is None


def test_a_failed_pipe_read_ends_the_reader_quietly(caplog):
    import asyncio
    import logging

    class Broken:
        async def read(self, _n):
            raise ConnectionResetError("pipe")

    caplog.set_level(logging.DEBUG, logger=tc.__name__)
    t = tc.Transcoder(None, None)
    asyncio.run(t._read_pictures(Broken()))
    t._feed.close()
    assert "read failed" in caplog.text and t.last_jpeg is None


def test_a_sink_that_raises_does_not_starve_the_others(caplog):
    t = tc.Transcoder(None, None)
    got = []

    def broken(_p):
        raise RuntimeError("phone gone")

    t.add_sink(broken)
    t.add_sink(got.append)
    pkt = rtp(b"\x41" + b"\x00" * 10)
    t._from_encoder(pkt, ("127.0.0.1", 40000))
    t.remove_sink(broken)
    t.remove_sink(broken)                       # already gone
    t._from_encoder(pkt, ("127.0.0.1", 40000))
    t._from_encoder(b"\x80\x60", ("127.0.0.1", 40000))                   # too short
    t._from_encoder(bytes([0x81, 200]) + bytes(26), ("127.0.0.1", 40000))   # RTCP
    t._feed.close()
    assert got == [pkt, pkt] and t.stats["out"] == 2
    assert "Forwarding the transcoded video failed" in caplog.text


def test_a_packet_the_socket_refuses_is_not_counted_and_the_frame_memory_is_capped():
    import struct as st

    class Feed:
        refuse = True

        def sendto(self, *_a):
            if self.refuse:
                raise OSError("buffer full")

        def close(self):
            pass

    t = tc.Transcoder(None, None)
    t._feed.close()
    t._feed = Feed()
    t._send(rtp(b"\x41"))
    assert t.stats["in"] == 0 and not t._in_at
    t._feed.refuse = False
    for n in range(tc.FRAME_DELAY_KEEP + 50):
        t._send(st.pack("!BBHII", 0x80, 96, n, n * 6000, 1) + b"\x41")
    assert t.stats["in"] == tc.FRAME_DELAY_KEEP + 50
    assert len(t._in_at) == tc.FRAME_DELAY_KEEP
    assert min(t._in_at) == 50 * 6000, "the oldest frames are forgotten first"


def test_nal_types_of_a_packet_with_no_payload():
    assert tc._nal_types(rtp(b"")) == []


def test_transcoder_honors_negotiated_bitrate_scale_fps_and_40ms_max_delay(monkeypatch):
    """Verify Transcoder passes negotiated scale, VFR select + -fps_mode passthrough,
    VBV bitrate, 40 ms -max_delay, and omits hard-coded :fps=15 from -x264-params
    (preventing both 25 fps ring bitrate overrun and slow-stream frame duplication)."""
    import asyncio

    seen = {}

    async def spawn(*args, **_kw):
        seen["args"] = args
        return FakeSdpFfmpeg()

    monkeypatch.setattr(tc.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(tc, "port_bound", lambda _port: True)

    async def scenario():
        t = tc.Transcoder(None, None, max_bitrate=132, max_width=481, max_height=361, max_fps=20)
        assert (t.max_bitrate, t.max_width, t.max_height, t.max_fps) == (132, 480, 360, 20)
        assert await t.start(lambda: ([], []))
        await t.stop()

    asyncio.run(scenario())
    args = seen["args"]
    assert args[args.index("-max_delay") + 1] == "40000"
    assert args[args.index("-fps_mode") + 1] == "passthrough"
    assert "-fpsmax" not in args
    assert args[args.index("-b:v") + 1] == "132k"
    assert args[args.index("-maxrate") + 1] == "132k"
    assert args[args.index("-bufsize") + 1] == "132k"
    assert args[args.index("-g") + 1] == "40"
    x264 = args[args.index("-x264-params") + 1]
    assert x264 == "repeat-headers=1:slices=1" and "fps=" not in x264
    vf = args[args.index("-vf") + 1]
    assert (
        "select='if(eq(n,0)+lt(t,ld(0)-1),st(0,t+1/20)*0+1,"
        "if(gte(t,ld(0)-0.5/20),st(0,max(t,ld(0))+1/20)*0+1,0))'"
    ) in vf
    assert "min(iw,480)" in vf and "min(ih,360)" in vf and "force_divisible_by=2" in vf
    mjpeg_i = args.index("mjpeg")
    mjpeg_tail = args[mjpeg_i:]
    assert "-strict" in mjpeg_tail and mjpeg_tail[mjpeg_tail.index("-strict") + 1] == "unofficial"
    assert "-threads" in mjpeg_tail and mjpeg_tail[mjpeg_tail.index("-threads") + 1] == "1"
    assert "-flush_packets" in mjpeg_tail and mjpeg_tail[mjpeg_tail.index("-flush_packets") + 1] == "1"


def test_transcoder_normalizes_pt_and_ssrc_and_shifts_prefix_seq():
    """Panels like 40507 send PT=97, synthesized STAP-A prefixes copy gop[0]'s
    seq, and B2BUA relays switch SSRC mid-call: Transcoder must normalize to
    PT=96, place prefix right before gop[0], and keep SSRC/seq/ts continuous."""
    sent: list[bytes] = []
    t = tc.Transcoder(None, None)
    t._feed.close()
    t._feed = type("F", (), {"sendto": lambda _self, p, _addr: sent.append(p)})()
    idr_start = bytes([0x80, 97]) + struct.pack("!HII", 100, 9000, 0x1111) + b"\x7c\x85" + b"\xaa" * 10
    idr_end = bytes([0x80, 0x80 | 97]) + struct.pack("!HII", 101, 9000, 0x1111) + b"\x7c\x45" + b"\xbb" * 10
    # Prefix copies gop[0]'s seq (100) just like homekit_media._stap_a does.
    prefix = bytes([0x80, 97]) + struct.pack("!HII", 100, 9000, 0x1111) + b"\x78\x00\x02\x67\x42"
    t._backlog_fn = lambda: ([prefix], [idr_start, idr_end])
    t.begin()
    # Mid-call SSRC switch on PT=98
    after_switch = bytes([0x80, 0x80 | 98]) + struct.pack("!HII", 5, 100, 0x2222) + b"\x41\x00"
    t.feed(after_switch)

    assert len(sent) == 4
    assert all((p[1] & 0x7F) == 96 for p in sent), "all packets rewritten to SDP PT 96"
    assert [struct.unpack_from("!H", p, 2)[0] for p in sent] == [99, 100, 101, 102]
    assert len({struct.unpack_from("!I", p, 8)[0] for p in sent}) == 1, "single SSRC to ffmpeg"
    assert struct.unpack_from("!I", sent[-1], 4)[0] == 12000, "timestamp advances cleanly on SSRC swap"


def test_transcoder_start_stops_proc_on_bind_timeout_and_cleans_sdp_on_cancel(monkeypatch):
    """If ffmpeg never binds its UDP port, start() stops it and returns False;
    if cancelled while write_sdp runs, the temp SDP file is still unlinked."""
    import asyncio
    import os
    import threading

    class HungProc(FakeSdpFfmpeg):
        def __init__(self):
            super().__init__()
            self.stopped = False

        def kill(self):    # SIGKILL: there is no file to finish
            self.stopped = True
            super().kill()

    proc = HungProc()

    async def spawn(*_a, **_kw):
        return proc

    monkeypatch.setattr(tc.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(tc, "port_bound", lambda _port: False)
    monkeypatch.setattr(tc, "BIND_TIMEOUT", 0.04)

    async def bind_timeout_case():
        t = tc.Transcoder(None, None)
        ok = await t.start(lambda: ([], []))
        await t.stop()
        return ok

    assert asyncio.run(bind_timeout_case()) is False
    assert proc.stopped

    # Cancel during write_sdp: file must be unlinked once executor finishes.
    release = threading.Event()
    written = []
    real_write = tc.write_sdp

    def slow_write(prefix, text):
        release.wait(2)
        path = real_write(prefix, text)
        written.append(path)
        return path

    monkeypatch.setattr(tc, "write_sdp", slow_write)

    async def cancel_case():
        t = tc.Transcoder(None, None)
        task = asyncio.create_task(t.start(lambda: ([], [])))
        await asyncio.sleep(0.03)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        release.set()
        for _ in range(100):
            if written and not os.path.exists(written[0]):
                break
            await asyncio.sleep(0.01)
        await t.stop()

    asyncio.run(cancel_case())
    assert written and not os.path.exists(written[0])


def test_frame_delay_adapts_to_25fps_ring_timestamps(monkeypatch):
    """On 25 fps rings (3600 ticks/frame), tolerance shrinks to ~1800 ticks
    instead of 3000 ticks (which nearly spanned an adjacent frame)."""
    import struct as st

    def pkt(ts, marker=False):
        return st.pack("!BBHII", 0x80, (0x80 if marker else 0) | 96, 1, ts, 0x1234) + b"\x41\x00"

    clock = {"t": 0.0}
    monkeypatch.setattr(tc.time, "monotonic", lambda: clock["t"])
    t = tc.Transcoder(None, None)
    t._feed.close()
    t._feed = type("F", (), {"sendto": lambda *_a: None})()
    for i in range(4):
        clock["t"] = i * 0.04
        t._send(pkt(10000 + i * 3600))
    clock["t"] = 0.04 + 0.08
    # Output frame at rel=3600 matches frame 1 (80 ms delay); rel=13100 is 2300
    # ticks past the last input frame (10800) — outside the 1800-tick 25 fps
    # half-frame window (would have falsely matched under the old 3000-tick cap).
    t._from_encoder(pkt(100, marker=True), ("127.0.0.1", 1))
    t._from_encoder(pkt(100 + 3600, marker=True), ("127.0.0.1", 1))
    assert t._fed_at(10800 + 2300) is None
    assert round(t.frame_delays[-1] * 1000) == 80


def test_transcoder_unexpected_exit_invokes_on_exit(monkeypatch):
    """If the shared transcoder exits mid-call while active, on_exit fires so
    VimarDoorbell can fall attached views back to direct video."""
    import asyncio

    proc = FakeSdpFfmpeg()

    async def spawn(*_a, **_kw):
        return proc

    monkeypatch.setattr(tc.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(tc, "port_bound", lambda _port: True)
    exited = []

    async def scenario():
        t = tc.Transcoder(None, None)
        t.on_exit = exited.append
        assert await t.start(lambda: ([], []))
        proc.terminate()
        await asyncio.sleep(0.05)
        await t.stop()
        return t

    t = asyncio.run(scenario())
    assert exited == [t]


def test_budget_video_target_prevents_bitrate_starvation():
    """HomeKit negotiated resolution/fps ceilings are clamped to match the
    available bitrate so 720x576@25fps rings never starve at 132 kbit/s."""
    # Severely constrained cellular (<=100k): 320x240 @ 12 fps
    assert tc.budget_video_target({
        "max_bitrate": 80, "max_width": 640, "max_height": 480, "max_fps": 30,
    }) == {"max_bitrate": 80, "max_width": 320, "max_height": 240, "max_fps": 12}
    # Home Hub cellular (132k): 480x360 @ 15 fps even when Hub asks for 720p@30
    assert tc.budget_video_target({
        "max_bitrate": 132, "max_width": 1280, "max_height": 720, "max_fps": 30,
    }) == {"max_bitrate": 132, "max_width": 480, "max_height": 360, "max_fps": 15}
    # Never exceeds a tighter HomeKit ceiling (e.g. 320x240@10 negotiated at 132k)
    assert tc.budget_video_target({
        "max_bitrate": 132, "max_width": 320, "max_height": 240, "max_fps": 10,
    }) == {"max_bitrate": 132, "max_width": 320, "max_height": 240, "max_fps": 10}
    # HomeKit LAN (299k): 640x480 @ 15 fps (matches 300k ring prewarm)
    assert tc.budget_video_target({
        "max_bitrate": 299, "max_width": 1280, "max_height": 720, "max_fps": 30,
    }) == {"max_bitrate": 299, "max_width": 640, "max_height": 480, "max_fps": 15}
    # High-bitrate LAN (>350k): keeps full negotiated dimensions, caps fps at 25
    assert tc.budget_video_target({
        "max_bitrate": 500, "max_width": 1280, "max_height": 720, "max_fps": 30,
    }) == {"max_bitrate": 500, "max_width": 1280, "max_height": 720, "max_fps": 25}


def test_begin_compresses_mid_gop_backlog_and_keeps_live_timestamps_continuous():
    """Joining mid-GOP on a 25 fps ring (e.g. 15 frames / 600 ms backlog) must
    compress intermediate frames to 1-tick spacing so ffmpeg decodes all
    references while `select` skips encoding them, and adjust AvRtp.ts_off so
    subsequent live packets continue smoothly from the live edge."""
    import struct as st

    sent: list[bytes] = []

    class CaptureFeed:
        def sendto(self, data, _addr):
            sent.append(data)

        def close(self):
            pass

    def mk(seq, ts, ssrc=0x1111, payload=b"\x41\x00"):
        return st.pack("!BBHII", 0x80, 96, seq, ts, ssrc) + payload

    t = tc.Transcoder(None, None, max_bitrate=132, max_width=480, max_height=360, max_fps=15)
    t._feed.close()
    t._feed = CaptureFeed()
    prefix = [mk(100, 90000, payload=b"\x78\x00\x01\x67")]
    gop = [mk(100 + i, 90000 + i * 3600) for i in range(15)]
    t._backlog_fn = lambda: (prefix, gop)
    t.begin()

    # Prefix + frame 0 stay at 90000; frames 1..13 sit at 90001..90013 (< 1 ms);
    # frame 14 (live edge) sits at 90000 + 9000 = 99000.
    ts_out = [st.unpack_from("!I", p, 4)[0] for p in sent]
    assert ts_out[0] == 90000 and ts_out[1] == 90000
    assert ts_out[2:15] == [90000 + i for i in range(1, 14)]
    assert ts_out[15] == 99000

    # A late fragment of frame 14 (orig ts = 90000 + 14*3600 = 140400) lands at
    # the exact same 99000, and live frame 15 (144000) lands at 99000 + 3600.
    t.feed(mk(115, 90000 + 14 * 3600))
    t.feed(mk(116, 90000 + 15 * 3600))
    assert st.unpack_from("!I", sent[-2], 4)[0] == 99000
    assert st.unpack_from("!I", sent[-1], 4)[0] == 102600

    # Short GOP (<= 2 frames) or mixed-SSRC GOP is left untouched.
    t2 = tc.Transcoder(None, None)
    t2._feed.close()
    short_gop = [mk(1, 90000), mk(2, 93600)]
    assert t2._compress_backlog([], short_gop) == ([], short_gop, None)
    mixed = [mk(1, 90000, ssrc=1), mk(2, 93600, ssrc=1), mk(3, 120000, ssrc=2)]
    assert t2._compress_backlog([], mixed) == ([], mixed, None)
    tiny_span = [mk(1, 90000), mk(2, 90100), mk(3, 90200)]
    assert t2._compress_backlog([], tiny_span) == ([], tiny_span, None)


def test_transcoder_reanchors_same_ssrc_clock_jump_and_drops_old_straggler(monkeypatch, caplog):
    """When a panel switches encoder mid-call on the same SSRC (40517 answering
    a ring: 720x576@25fps -> 320x240@15fps with a ~20 s RTP clock jump or reset
    to 0), Transcoder re-anchors AvRtp.ts_off to wall-clock elapsed time and
    drops any pre-jump straggler without disturbing a genuine network pause."""
    import logging
    import struct as st

    sent: list[bytes] = []

    class CaptureFeed:
        def sendto(self, data, _addr):
            sent.append(data)

        def close(self):
            pass

    def mk(seq, ts, ssrc=0x1111, payload=b"\x41\x00"):
        return st.pack("!BBHII", 0x80, 96, seq, ts, ssrc) + payload

    clock = [100.0]
    monkeypatch.setattr(tc.time, "monotonic", lambda: clock[0])
    caplog.set_level(logging.INFO, logger=tc.__name__)

    t = tc.Transcoder(None, None)
    t._feed.close()
    t._feed = CaptureFeed()
    t._backlog_fn = lambda: ([], [mk(100, 90000), mk(101, 93600)])
    t.begin()

    # Normal live packet 40 ms later (+3600 ticks): untouched.
    clock[0] = 100.04
    t.feed(mk(102, 97200))
    assert st.unpack_from("!I", sent[-1], 4)[0] == 97200

    # Genuine 3.0 s network pause where panel RTP clock matches wall clock:
    # skew == 0, so NO re-anchor occurs.
    clock[0] = 103.04
    t.feed(mk(103, 97200 + 270000))
    assert st.unpack_from("!I", sent[-1], 4)[0] == 367200

    # Encoder switch on same SSRC: 0.8 s pause + 6 missed packets + +20 s jump.
    clock[0] = 103.84
    jumped_raw = 367200 + 20 * 90000
    t.feed(mk(110, jumped_raw))          # fragment 1 of new IDR
    t.feed(mk(111, jumped_raw))          # fragment 2 of same IDR (keeps exact ts)
    expected_ts = 367200 + int(0.8 * 90000)
    assert st.unpack_from("!I", sent[-2], 4)[0] == expected_ts
    assert st.unpack_from("!I", sent[-1], 4)[0] == expected_ts
    assert "clock jumped by" in caplog.text

    # Late pre-jump straggler (old seq 104, old ts) is dropped cleanly.
    before_count = len(sent)
    prev_last = t._in_rtp.last
    t.feed(mk(104, 367200 + 3600))
    assert len(sent) == before_count
    assert t._in_rtp.last == prev_last

    # Next 15 fps frame advances smoothly by +6000 ticks (exact 1/15 s).
    clock[0] = 103.84 + 1 / 15
    t.feed(mk(112, jumped_raw + 6000))
    assert st.unpack_from("!I", sent[-1], 4)[0] == expected_ts + 6000

    # Same-SSRC backward reset to 0 after 0.5 s also re-anchors smoothly.
    clock[0] = 103.84 + 1 / 15 + 0.5
    t.feed(mk(115, 0))
    assert st.unpack_from("!I", sent[-1], 4)[0] == expected_ts + 6000 + int(0.5 * 90000)

    # Empty-backlog start initializes live tracker on the first live packet.
    t2 = tc.Transcoder(None, None)
    t2._feed.close()
    t2._feed = CaptureFeed()
    t2._backlog_fn = lambda: ([], [])
    t2.begin()
    t2.feed(mk(1, 50000))
    assert t2._last_live_ts == 50000


def test_transcoder_stall_and_delayed_burst_does_not_shift_clock(monkeypatch, caplog):
    """A 2 s network stall followed by queued frames arriving in a burst must
    NOT trigger same-SSRC clock re-anchoring (otherwise video stays ~2 s ahead
    for the rest of the call). A 2 s missing-frame hole inside a 4 s delayed
    burst also stays unshifted because it is still behind wall clock."""
    import logging
    import struct as st

    sent: list[bytes] = []

    class CaptureFeed:
        def sendto(self, data, _addr):
            sent.append(data)

        def close(self):
            pass

    def mk(seq, ts_val, ssrc=0x1111):
        return st.pack("!BBHII", 0x80, 96, seq, ts_val, ssrc) + b"\x41\x00"

    clock = [100.0]
    monkeypatch.setattr(tc.time, "monotonic", lambda: clock[0])
    caplog.set_level(logging.INFO, logger=tc.__name__)

    t = tc.Transcoder(None, None)
    t._feed.close()
    t._feed = CaptureFeed()
    t._backlog_fn = lambda: ([], [mk(100, 900_000)])
    t.begin()

    # Slightly early packet (+10 ms ahead of baseline) gently tracks oscillator.
    clock[0] = 100.03
    t.feed(mk(101, 903_600))
    clock[0] = 100.08
    t.feed(mk(102, 907_200))

    # 2.0 s network stall: 50 queued frames arrive in a 50 ms burst.
    for i in range(1, 51):
        clock[0] = 102.08 + i * 0.001
        t.feed(mk(102 + i, 907_200 + i * 3600))
    assert st.unpack_from("!I", sent[-1], 4)[0] == 907_200 + 50 * 3600

    # 4.0 s stall followed by a delayed burst with a 2.0 s missing-frame hole.
    clock[0] = 106.13
    t.feed(mk(153, 907_200 + 51 * 3600))
    clock[0] = 106.131
    t.feed(mk(154, 907_200 + 101 * 3600))
    clock[0] = 106.14
    t.feed(mk(155, 907_200 + 150 * 3600))
    assert st.unpack_from("!I", sent[-1], 4)[0] == 907_200 + 150 * 3600
    assert "clock jumped by" not in caplog.text


def _pack_bits(*fields: tuple[int, int]) -> bytes:
    """Pack (value, bit_width) tuples big-endian into bytes (for synthetic SPS)."""
    bits = "".join(f"{val:0{width}b}" for val, width in fields)
    pad = (-len(bits)) % 8
    bits += "0" * pad
    return bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8))


def _ue_bits(val: int) -> tuple[int, int]:
    """Encode an unsigned Exp-Golomb code as (int_value, bit_width)."""
    n = val + 1
    k = n.bit_length() - 1
    return (n, 2 * k + 1)


def test_extract_sps_and_sps_dimensions():
    """_extract_sps pulls raw SPS bytes from single-NAL and STAP-A packets, and
    _sps_dimensions decodes real H.264 SPS dimensions (including cropping and
    emulation prevention) while rejecting truncated or scaling-matrix SPSs."""
    sps_320 = bytes.fromhex("6742c00cd90141fb0110000003001000000301e0f142a480")
    sps_480 = bytes.fromhex("6742c015d901e0bfe5c044000003000400000300783c58b920")
    sps_720 = bytes.fromhex("6742c01ed900b4126c0440000003004000000783c58b92")
    sps_1080 = bytes.fromhex("6742c028d900780227e5c044000003000400000300783c60c920")

    assert tc._extract_sps(rtp(sps_720)) == sps_720
    stap = rtp(
        b"\x78"
        + len(b"\x68\xce").to_bytes(2, "big") + b"\x68\xce"
        + len(sps_320).to_bytes(2, "big") + sps_320
    )
    assert tc._extract_sps(stap) == sps_320
    assert tc._extract_sps(rtp(b"\x78\x00\x02\x68\xce")) is None
    assert tc._extract_sps(rtp(b"\x78\x00\x00")) is None
    assert tc._extract_sps(P_FRAME) is None
    assert tc._extract_sps(rtp(b"")) is None

    assert tc._sps_dimensions(sps_320) == (320, 240)
    assert tc._sps_dimensions(sps_480) == (480, 360)
    assert tc._sps_dimensions(sps_720) == (720, 576)
    assert tc._sps_dimensions(sps_1080) == (1920, 1080)

    # High profile (100), chroma_format_idc=3 (4:4:4), poc_type=1, interlaced (frame_mbs_only=0), no crop -> 640x480
    high_sps = b"\x67" + _pack_bits(
        (100, 8), (0, 8), (31, 8), _ue_bits(0),
        _ue_bits(3), (0, 1), _ue_bits(0), _ue_bits(0), (0, 1), (0, 1),
        _ue_bits(0), _ue_bits(1), (0, 1), _ue_bits(0), _ue_bits(0), _ue_bits(1), _ue_bits(0),
        _ue_bits(1), (0, 1),
        _ue_bits(39), _ue_bits(14),  # 40*16=640, 2*15*16=480
        (0, 1), (0, 1), (1, 1), (0, 1),
    )
    assert tc._sps_dimensions(high_sps) == (640, 480)

    # High profile with seq_scaling_matrix_present_flag=1 returns None (safe fallback)
    high_scaled = b"\x67" + _pack_bits(
        (100, 8), (0, 8), (31, 8), _ue_bits(0),
        _ue_bits(1), _ue_bits(0), _ue_bits(0), (0, 1), (1, 1),
    )
    assert tc._sps_dimensions(high_scaled) is None

    # Invalid / truncated / out-of-range SPSs all return None safely
    tiny_sps = b"\x67" + _pack_bits(
        (66, 8), (0, 8), (30, 8), _ue_bits(0),
        _ue_bits(0), _ue_bits(2), _ue_bits(1), (0, 1),
        _ue_bits(0), _ue_bits(0),  # 16x16 < 64
        (1, 1), (1, 1), (0, 1),
    )
    assert tc._sps_dimensions(tiny_sps) is None
    assert tc._sps_dimensions(None) is None
    assert tc._sps_dimensions(b"\x68\xee\x01\x44") is None
    assert tc._sps_dimensions(b"\x67\x42") is None
    assert tc._sps_dimensions(b"\x67\x42\xc0\x1f") is None
    assert tc._sps_dimensions(b"\x67\x42\xc0\x1f" + b"\x00" * 8) is None


def test_fixed_canvas_and_fast_initial_keyframes_in_ffmpeg_args(monkeypatch):
    """fixed_canvas=True locks a square-SAR padded canvas clamped to the opening
    SPS (no upscaling on 320x240 panels, single SPS across 720x576 -> 320x240),
    and -force_key_frames emits 0.5 s keyframes for the first 2 s then 1 s."""
    import asyncio

    seen = []

    async def spawn(*args, **_kw):
        seen.append(args)
        return FakeSdpFfmpeg()

    monkeypatch.setattr(tc.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(tc, "port_bound", lambda _port: True)

    sps_720 = bytes.fromhex("6742c01ed900b4126c0440000003004000000783c58b92")
    sps_320 = bytes.fromhex("6742c00cd90141fb0110000003001000000301e0f142a480")
    pps = b"\x68\xee\x01\x44"

    async def run_one(sps, **kw):
        t = tc.Transcoder(sps, pps if sps else None, **kw)
        assert await t.start(lambda: ([], []))
        await t.stop()

    asyncio.run(run_one(sps_720, max_width=480, max_height=360, fixed_canvas=True))
    asyncio.run(run_one(sps_320, max_width=640, max_height=480, fixed_canvas=True))
    asyncio.run(run_one(None, max_width=480, max_height=360, fixed_canvas=True))
    asyncio.run(run_one(sps_320, max_width=640, max_height=480, fixed_canvas=False))

    # 720x576 ring into 480x360 cellular tier -> 480x360 fixed canvas with setsar=1
    vf0 = seen[0][seen[0].index("-vf") + 1]
    assert "scale=480:360:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=480:360:(ow-iw)/2:(oh-ih)/2,setsar=1" in vf0
    assert seen[0][seen[0].index("-force_key_frames") + 1] == "expr:isnan(prev_forced_t)+gte(t,prev_forced_t+if(lt(t,2),0.5,1))"

    # 320x240 ring (e.g. 40515) into 640x480 LAN tier -> clamped to 320x240 (zero upscaling)
    vf1 = seen[1][seen[1].index("-vf") + 1]
    assert "scale=320:240:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=320:240:(ow-iw)/2:(oh-ih)/2,setsar=1" in vf1

    # Unknown SPS with fixed_canvas=True -> falls back to max_width x max_height
    vf2 = seen[2][seen[2].index("-vf") + 1]
    assert "scale=480:360:force_original_aspect_ratio=decrease:force_divisible_by=2,pad=480:360:(ow-iw)/2:(oh-ih)/2,setsar=1" in vf2

    # Outgoing view (fixed_canvas=False) -> downscale-only without pad/setsar
    vf3 = seen[3][seen[3].index("-vf") + 1]
    assert "scale='min(iw,640)':'min(ih,480)'" in vf3 and "pad=" not in vf3


def test_transcoder_closes_seq_gap_only_on_mid_stream_sps_change(caplog):
    """When a panel switches resolution on the same SSRC after aborting an
    in-flight frame (leaving a 6-7 packet seq hole before the new SPS),
    Transcoder._send() closes that hole via AvRtp.follow(). Ordinary same-SPS
    relay losses and contiguous SPS changes are left untouched."""
    import logging
    import struct as st

    sent: list[bytes] = []

    class CaptureFeed:
        def sendto(self, data, _addr):
            sent.append(data)

        def close(self):
            pass

    def mk(seq, ts_val, payload, ssrc=0x1111):
        return st.pack("!BBHII", 0x80, 96, seq, ts_val, ssrc) + payload

    sps_720 = bytes.fromhex("6742c01ed900b4126c0440000003004000000783c58b92")
    sps_320 = bytes.fromhex("6742c00cd90141fb0110000003001000000301e0f142a480")

    caplog.set_level(logging.DEBUG, logger=tc.__name__)
    t = tc.Transcoder(sps_720, b"\x68\xee\x01\x44")
    t._feed.close()
    t._feed = CaptureFeed()
    t._backlog_fn = lambda: ([], [mk(100, 90000, sps_720), mk(101, 90000, b"\x65\x00")])
    t.begin()

    # Normal relay loss (7 packets dropped) followed by the SAME SPS: gap preserved.
    t.feed(mk(109, 93600, sps_720))
    assert st.unpack_from("!H", sent[-1], 2)[0] == 109
    assert "closing gap" not in caplog.text

    # Resolution switch: 7 packets aborted (110..116) followed by NEW SPS at 117.
    t.feed(mk(117, 97200, sps_320))
    t.feed(mk(118, 97200, b"\x65\x00"))
    assert st.unpack_from("!H", sent[-2], 2)[0] == 110
    assert st.unpack_from("!H", sent[-1], 2)[0] == 111
    assert "panel SPS changed across 7-packet seq gap, closing gap" in caplog.text

    # Contiguous SPS switch (raw_gap == 1) does not shift seq_off further.
    prev_off = t._in_rtp.seq_off
    t.feed(mk(119, 100800, sps_720))
    assert t._in_rtp.seq_off == prev_off
    assert st.unpack_from("!H", sent[-1], 2)[0] == 112

    # Switch via STAP-A across a second gap (5 packets aborted) also closes cleanly.
    stap_320 = b"\x78" + len(sps_320).to_bytes(2, "big") + sps_320
    t.feed(mk(125, 104400, stap_320))
    assert st.unpack_from("!H", sent[-1], 2)[0] == 113


def test_transcoder_on_keyframe_fires_after_existing_sinks_once():
    """Transcoder.on_keyframe fires once when gop.has_keyframe transitions
    False -> True, AFTER forwarding the completing packet to existing sinks, so
    a newly promoted sink that replays gop.packets and registers via add_sink
    never receives the IDR end fragment twice."""
    t = tc.Transcoder(b"\x67\x42\xc0\x1f", b"\x68\xee\x01\x44")
    t._feed.close()
    existing_seen: list[bytes] = []
    promoted_seen: list[bytes] = []
    fired: list[int] = []
    t.add_sink(existing_seen.append)

    def _promote(enc):
        fired.append(len(enc.gop.packets))
        promoted_seen.extend(enc.gop.packets)
        enc.add_sink(promoted_seen.append)

    t.on_keyframe = _promote
    addr = ("127.0.0.1", 5555)
    t._from_encoder(STAP_SPS_PPS, addr)
    t._from_encoder(IDR_START, addr)
    t._from_encoder(IDR_MID, addr)
    assert fired == []
    t._from_encoder(IDR_END, addr)
    assert fired == [4]
    assert promoted_seen == [STAP_SPS_PPS, IDR_START, IDR_MID, IDR_END]
    t._from_encoder(P_FRAME, addr)
    assert promoted_seen == [STAP_SPS_PPS, IDR_START, IDR_MID, IDR_END, P_FRAME]
    assert existing_seen == [STAP_SPS_PPS, IDR_START, IDR_MID, IDR_END, P_FRAME]


def test_snapshot_branch_uses_immediate_select_and_standby_omits_mjpeg(monkeypatch):
    """Primary transcoders emit the first JPEG immediately via timestamp-based
    select + -fps_mode passthrough (instead of fps=2), while video-only standby
    encoders (snapshots=False) omit the mjpeg branch and stdout pipe entirely."""
    import asyncio

    calls: list[tuple[tuple, dict]] = []

    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        return FakeSdpFfmpeg()

    monkeypatch.setattr(tc.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(tc, "port_bound", lambda _p: True)

    async def run():
        t_primary = tc.Transcoder(None, None, snapshots=True)
        assert await t_primary.start(lambda: ([], []))
        await t_primary.stop()

        t_standby = tc.Transcoder(None, None, max_bitrate=132, snapshots=False)
        assert await t_standby.start(lambda: ([], []))
        await t_standby.stop()

    asyncio.run(run())
    p_args, p_kw = calls[0]
    assert "mjpeg" in p_args and "image2pipe" in p_args and "pipe:1" in p_args
    assert p_kw["stdout"] is asyncio.subprocess.PIPE
    mjpeg_vf_idx = [i for i, a in enumerate(p_args) if a == "-vf"][-1]
    assert p_args[mjpeg_vf_idx + 1] == "select='isnan(prev_selected_t)+lt(t,prev_selected_t)+gte(t-prev_selected_t,0.5)'"
    assert p_args[mjpeg_vf_idx + 2:mjpeg_vf_idx + 4] == ("-fps_mode", "passthrough")

    s_args, s_kw = calls[1]
    assert "mjpeg" not in s_args and "image2pipe" not in s_args and "pipe:1" not in s_args
    assert s_kw["stdout"] is asyncio.subprocess.DEVNULL



# ─── Early frame flush (AUD) ─────────────────────────────────────────────────

AUD = b"\x00\x00\x00\x01\x09\xf0"


def _capturing(**kw):
    """A transcoder that records what it hands to ffmpeg."""
    sent: list[bytes] = []
    t = tc.Transcoder(None, None, **kw)
    t._feed.close()
    t._feed = type("F", (), {"sendto": lambda _s, d, _a: sent.append(d), "close": lambda _s: None})()
    return t, sent


def _pkt(payload, seq=1, ts=9000, marker=True, ssrc=0x1111, first=0x80, header=b"", pad=b""):
    return (struct.pack("!BBHII", first, (0x80 if marker else 0) | 96, seq, ts, ssrc)
            + header + payload + pad)


@pytest.mark.parametrize("packet", [
    _pkt(b"\x41\xaa"),                                                # P slice
    _pkt(b"\x65\xaa"),                                                # IDR slice
    _pkt(b"\x7c\x45\xaa"),                                            # last fragment of an IDR
    _pkt(b"\x5c\x41\xaa"),                                            # last fragment of a P slice
    _pkt(b"\x41\xaa", first=0x82, header=bytes(8)),                   # two CSRCs
    _pkt(b"\x41\xaa", first=0x90, header=b"\xbe\xde\x00\x01" + bytes(4)),   # header extension
], ids=["p", "idr", "fua-idr-end", "fua-p-end", "csrc", "extension"])
def test_the_last_packet_of_a_frame_closes_it_for_the_parser(packet):
    t, sent = _capturing()
    t._send(packet)
    assert sent == [packet + AUD]


@pytest.mark.parametrize("packet", [
    _pkt(b"\x41\xaa", marker=False),                                  # not the last packet
    _pkt(b"\x7c\x05\xaa"),                                            # middle fragment
    _pkt(b"\x7c\x47\xaa"),                                            # last fragment of an SPS
    _pkt(b"\x7c"),                                                     # truncated FU-A
    _pkt(b"\x78\x00\x02\x41\xaa"),                                    # STAP-A: length-prefixed NALs
    _pkt(b"\x67\x42"), _pkt(b"\x68\xce"), _pkt(b"\x06\x05"), _pkt(b"\x09\xf0"),
    _pkt(b"\x41\xaa", first=0xA0, pad=b"\x00\x00\x03"),               # padding after the NAL
    _pkt(b""),                                                         # no payload
    _pkt(b"\x41\xaa", first=0x90, header=b"\xbe\xde\x00\x09"),        # extension past the end
    # A CSRC whose first byte looks like a P slice in front of an SPS.
    _pkt(b"\x67\x42", first=0x81, header=b"\x41\x00\x00\x00"),
], ids=["no-marker", "fua-middle", "fua-sps", "fua-truncated", "stap-a", "sps", "pps", "sei", "aud",
        "padded", "empty", "bad-extension", "csrc-lookalike"])
def test_any_other_packet_reaches_ffmpeg_untouched(packet):
    t, sent = _capturing()
    t._send(packet)
    assert sent == [packet]


def test_a_panel_that_marks_every_slice_turns_the_flush_off_for_that_stream(caplog):
    t, sent = _capturing()
    with caplog.at_level("DEBUG", logger=tc.__name__):
        t._send(_pkt(b"\x41\x01", seq=1, ts=9000))
        t._send(_pkt(b"\x41\x02", seq=2, ts=9000))         # same frame, after its marker
        t._send(_pkt(b"\x41\x03", seq=3, ts=15000))
        t._send(_pkt(b"\x41\x04", seq=4, ts=15000))
    assert [p.endswith(AUD) for p in sent] == [True, False, False, False]
    assert caplog.text.count("early frame flush off") == 1
    # Another leg is another encoder: it gets its own chance.
    t._send(_pkt(b"\x41\x05", seq=900, ts=77, ssrc=0x2222))
    assert sent[-1].endswith(AUD)


def test_a_marked_slice_overtaken_by_the_next_one_counts_too():
    t, sent = _capturing()
    t._send(_pkt(b"\x41\x02", seq=2))
    t._send(_pkt(b"\x41\x01", seq=1))
    t._send(_pkt(b"\x41\x03", seq=3, ts=15000))
    assert [p.endswith(AUD) for p in sent] == [True, False, False]


def test_relay_reordering_and_duplicates_do_not_turn_the_flush_off():
    """The cloud relay swaps packets: an earlier fragment that arrives after
    the marker of its frame is not a second end of the frame."""
    t, sent = _capturing()
    t._send(_pkt(b"\x7c\x81\x01", seq=65534, marker=False))
    t._send(_pkt(b"\x7c\x41\x03", seq=0))                        # the end, early (and past the wrap)
    t._send(_pkt(b"\x7c\x01\x02", seq=65535, marker=False))      # the middle, late
    t._send(_pkt(b"\x7c\x41\x03", seq=0))                        # the end again
    t._send(_pkt(b"\x41\x04", seq=1, ts=15000))
    t._send(_pkt(b"\x7c\x01\x02", seq=65535, marker=False))      # later still, a frame behind
    t._send(_pkt(b"\x41\x05", seq=2, ts=21000))
    assert [p.endswith(AUD) for p in sent] == [False, True, False, True, True, False, True]


def test_a_group_with_a_marker_on_every_slice_is_never_split():
    """The opening keyframe is in the group: seen before it is fed, or the
    view would start from a keyframe cut in two."""
    t, sent = _capturing()
    gop = [_pkt(b"\x65\x01", seq=1), _pkt(b"\x65\x02", seq=2), b"\x80short"]
    t._backlog_fn = lambda: ([], gop)
    t.begin()
    t.feed(_pkt(b"\x41\x03", seq=3, ts=15000))
    assert not any(p.endswith(AUD) for p in sent)

    t2, sent2 = _capturing()
    t2._backlog_fn = lambda: ([], [_pkt(b"\x65\x01", seq=1), _pkt(b"\x41\x02", seq=2, ts=15000)])
    t2.begin()
    t2.feed(_pkt(b"\x41\x03", seq=3, ts=21000))
    assert [p.endswith(AUD) for p in sent2] == [True, True, True]


def test_the_frame_delay_is_true_with_the_early_flush(monkeypatch):
    """After an AUD ffmpeg stamps every frame with the timestamp of the one
    before. Matched on its own timestamp a frame out after 5 ms read 72 ms."""
    clock = {"t": 0.0}
    monkeypatch.setattr(tc.time, "monotonic", lambda: clock["t"])
    t, _ = _capturing()
    for i in range(6):
        clock["t"] = i * 0.067
        t._send(_pkt(b"\x7c\x81\x01", seq=2 * i, ts=9000 + i * 6000, marker=False))
        t._send(_pkt(b"\x7c\x41\x02", seq=2 * i + 1, ts=9000 + i * 6000))
        if i == 1:
            continue                             # same timestamp as frame 0: `select` drops it
        clock["t"] += 0.005
        t._from_encoder(_pkt(b"\x41", ts=777 + max(0, i - 1) * 6000), ("127.0.0.1", 1))
    assert [round(d * 1000) for d in t.frame_delays] == [5] * 5


def test_the_frame_delay_follows_a_lost_marker_and_ignores_a_late_packet(monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(tc.time, "monotonic", lambda: clock["t"])
    t, _ = _capturing()

    def feed(at, seq, ts, payload, marker=False):
        clock["t"] = at
        t._send(_pkt(payload, seq=seq, ts=ts, marker=marker))

    feed(1.0, 1, 0, b"\x41\x01", marker=True)
    feed(2.0, 2, 6000, _START)                # comes out as 0, like the first: no entry
    feed(3.0, 5, 12000, _START)               # the marker (4) is lost: comes out as 6000
    feed(3.1, 6, 12000, _END, marker=True)
    feed(3.5, 3, 6000, _MIDDLE)               # late, a frame behind
    feed(4.0, 7, 18000, b"\x41\x05", marker=True)
    assert dict(t._in_at) == {0: 1.0, 6000: 3.1, 12000: 4.0}


# A P slice in fragments, as the 40517 sends it.
_START, _MIDDLE, _END = b"\x5c\x81\x01", b"\x5c\x01\x02", b"\x5c\x41\x03"


def _stamps(sent):
    return [(struct.unpack_from("!H", p, 2)[0], struct.unpack_from("!I", p, 4)[0], p.endswith(AUD))
            for p in sent]


def _labels(sent):
    """The timestamp ffmpeg gives each frame: that of the packet it begins in,
    in sequence order. An AUD begins the next frame inside the packet it ends."""
    labels, begun = [], None
    for p in sorted(sent, key=lambda p: struct.unpack_from("!H", p, 2)[0]):
        ts = struct.unpack_from("!I", p, 4)[0]
        nal = p[12] & 0x1F
        if nal != 28 or p[13] & 0x80:                    # a slice begins here
            labels.append(ts if begun is None else begun)
            begun = None
        if p.endswith(AUD):
            begun = ts
    return labels


def test_a_lost_marker_costs_no_frame_after_it():
    """Two frames with one timestamp: the `select` filter drops the second. A
    lost marker made the frame after the next one, a good one, such a second."""
    t, sent = _capturing()
    seq = 0
    for n in range(8):
        for payload, marker in ((_START, False), (_END, True)):
            if not (n == 3 and marker):                  # the relay loses it
                t._send(_pkt(payload, seq=seq, ts=6000 * n, marker=marker))
            seq += 1
    labels = _labels(sent)
    assert labels == [0, 0, 6000, 12000, 18000, 24000, 30000, 36000]
    # Only the start of the frame after the loss is restamped.
    own = {2 * n + k: 6000 * n for n in range(8) for k in (0, 1)}
    assert [s for s, ts, _ in _stamps(sent) if ts != own[s]] == [8]


def test_the_restamp_survives_reordering():
    t, sent = _capturing()
    t._send(_pkt(_START, seq=0, ts=0, marker=False))
    t._send(_pkt(_END, seq=1, ts=0))
    t._send(_pkt(_START, seq=2, ts=6000, marker=False))  # its end (3) is lost
    t._send(_pkt(_END, seq=6, ts=12000))                 # the end overtakes the rest
    t._send(_pkt(_MIDDLE, seq=5, ts=12000, marker=False))
    t._send(_pkt(_START, seq=4, ts=12000, marker=False))
    assert _stamps(sent)[3:] == [(6, 12000, True), (5, 6000, False), (4, 6000, False)]
    t._send(_pkt(_START, seq=7, ts=18000, marker=False))
    assert _labels(sent) == [0, 0, 6000, 12000]


def test_a_marker_that_was_only_late_still_closes_its_frame():
    t, sent = _capturing()
    t._send(_pkt(_START, seq=0, ts=0, marker=False))
    t._send(_pkt(_END, seq=1, ts=0))
    t._send(_pkt(_START, seq=2, ts=6000, marker=False))
    t._send(_pkt(_START, seq=4, ts=12000, marker=False))
    t._send(_pkt(_END, seq=3, ts=6000))                  # after the next frame began
    t._send(_pkt(_END, seq=5, ts=12000))
    t._send(_pkt(_START, seq=6, ts=18000, marker=False))
    assert _stamps(sent)[4] == (3, 6000, True)
    assert _labels(sent) == [0, 0, 6000, 12000]


def test_a_whole_frame_in_one_packet_after_a_lost_marker_is_left_open():
    """Its packet cannot carry both the timestamp of this frame and that of the
    next one, so the flush waits for the next frame in fragments."""
    t, sent = _capturing()
    t._send(_pkt(b"\x41\x01", seq=0, ts=0))
    t._send(_pkt(_START, seq=1, ts=6000, marker=False))  # its end (2) is lost
    t._send(_pkt(b"\x41\x02", seq=3, ts=12000))
    t._send(_pkt(b"\x41\x03", seq=4, ts=18000))
    t._send(_pkt(_START, seq=5, ts=24000, marker=False))
    t._send(_pkt(_END, seq=6, ts=24000))
    t._send(_pkt(b"\x41\x04", seq=7, ts=30000))
    assert _labels(sent) == [0, 0, 6000, 12000, 18000, 24000]
    assert [aud for _, _, aud in _stamps(sent)] == [True, False, False, False, False, True, True]


def test_a_stream_without_the_flush_is_never_restamped():
    t, sent = _capturing()
    packets = [_pkt(b"\x41\x01", seq=n, ts=6000 * n, marker=False) for n in range(4)]
    for p in packets:
        t._send(p)
    assert sent == packets


def test_no_output_rounds_the_panels_timestamps(monkeypatch):
    """By default ffmpeg counts encoder time in declared frames: 1/15 s. An encoder
    started mid-call puts its frames on the rounding edge, and pairs of them came out
    with one timestamp (10.3 fps instead of 15); two JPEGs with one timestamp are an
    error that ends the whole ffmpeg. Every output needs its own option."""
    import asyncio

    calls = []

    async def spawn(*args, **_kw):
        calls.append(args)
        return FakeSdpFfmpeg()

    monkeypatch.setattr(tc.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(tc, "port_bound", lambda _p: True)

    async def run():
        for snapshots in (True, False):
            t = tc.Transcoder(None, None, snapshots=snapshots)
            assert await t.start(lambda: ([], []))
            await t.stop()

    asyncio.run(run())
    for args, encoders in zip(calls, (["libx264", "mjpeg"], ["libx264"]), strict=True):
        # An output's options run from the "-an" that opens it to the next one.
        starts = [i for i, a in enumerate(args) if a == "-an"] + [len(args)]
        outputs = [args[a:b] for a, b in zip(starts, starts[1:], strict=False)]
        assert [o[o.index("-c:v") + 1] for o in outputs] == encoders
        for o in outputs:
            assert o.count("-enc_time_base") == 1
            i = o.index("-enc_time_base")
            assert o[i + 1] == "1:90000" and i < o.index("-c:v")


def test_output_timestamps_follow_true_capture_time_across_panel_pause(monkeypatch):
    """Early AUD flush causes ffmpeg to stamp frame N+1 with frame N's closing
    timestamp. Across a ~500 ms 40517 resolution-switch pause that left frame
    N+1 ~500 ms in the past, spiking Home Hub RTCP jitter and triggering FIRs.
    _from_encoder() remaps every packet of each output frame back to its true
    input capture timestamp while preserving frame_delays and monotonicity."""
    clock = {"t": 0.0}
    monkeypatch.setattr(tc.time, "monotonic", lambda: clock["t"])
    t, _ = _capturing()
    out_pkts: list[bytes] = []
    t.add_sink(out_pkts.append)
    addr = ("127.0.0.1", 5555)

    # 3 frames at 25 fps (3600 ticks), then a 500 ms (+45000 ticks) panel pause,
    # then 2 frames at 15 fps (6000 ticks).
    in_ts = [9000, 12600, 16200, 61200, 67200]
    for i, ts_val in enumerate(in_ts):
        clock["t"] = (ts_val - in_ts[0]) / 90000.0
        t._send(_pkt(_START, seq=2 * i, ts=ts_val, marker=False))
        t._send(_pkt(_END, seq=2 * i + 1, ts=ts_val, marker=True))
        if i == 1:
            continue  # duplicate AUD label (0), dropped by select
        # ffmpeg emits frame i with frame i-1's timestamp (label = in_ts[i-1] - 9000)
        label_delta = 0 if i == 0 else in_ts[i - 1] - in_ts[0]
        raw_out_ts = 777 + label_delta
        clock["t"] += 0.005
        # Multi-packet output frame on the post-pause IDR (i == 3)
        if i == 3:
            t._from_encoder(_pkt(_START, seq=100, ts=raw_out_ts, marker=False), addr)
            t._from_encoder(_pkt(_END, seq=101, ts=raw_out_ts, marker=True), addr)
        else:
            t._from_encoder(_pkt(b"\x41", seq=90 + i, ts=raw_out_ts, marker=True), addr)

    emitted_ts = [struct.unpack_from("!I", p, 4)[0] for p in out_pkts]
    # Expected true capture timestamps anchored at 777:
    # i=0: 777 + 0, i=2: 777 + 7200, i=3 (2 pkts): 777 + 52200, i=4: 777 + 58200
    assert emitted_ts == [777, 777 + 7200, 777 + 52200, 777 + 52200, 777 + 58200]
    # Gap across the 500 ms pause is the true 45000 ticks (500 ms), not 3600 (40 ms)!
    assert emitted_ts[2] - emitted_ts[1] == 45000
    assert emitted_ts[4] - emitted_ts[3] == 6000
    assert [round(d * 1000) for d in t.frame_delays] == [5, 5, 5, 5]

    # Monotonicity fallback: an unmatched frame whose raw_ts lands at/behind the
    # last remapped timestamp still advances monotonically without colliding.
    t._in_at.clear()
    t._in_true.clear()
    # raw_ts = 777 + 58200 (advances past prev raw_ts = 777 + 52200 by +6000,
    # equal to last remapped_ts = 777 + 58200) -> must step forward by +6000.
    t._from_encoder(_pkt(b"\x41", seq=105, ts=777 + 58200, marker=True), addr)
    assert struct.unpack_from("!I", out_pkts[-1], 4)[0] == 777 + 64200


def test_in_true_evicts_alongside_in_at():
    """_in_true stays bounded to FRAME_DELAY_KEEP entries in lockstep with _in_at."""
    t, _ = _capturing()
    for i in range(tc.FRAME_DELAY_KEEP + 5):
        t._send(_pkt(b"\x41\x01", seq=i, ts=i * 6000, marker=False))
    assert len(t._in_at) == tc.FRAME_DELAY_KEEP
    assert set(t._in_true) == set(t._in_at)
