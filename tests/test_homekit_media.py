"""The adapter between the HomeKit doorbell and media_handler (v1.0.9)."""
import asyncio
import os
import socket
import struct
import time

import pytest

from custom_components.vimar_intercom import homekit_media as hkm

media = hkm.media
from harness.homekit import PPS, SPS, FakeVideoProto, Recorder  # noqa: E402


def rtp(seq, payload, ts=1000, ssrc=0x1234):
    return struct.pack("!BBHII", 0x80, 96, seq, ts, ssrc) + payload


def test_a_group_without_sps_gets_it_prepended(monkeypatch):
    """The panel does not always put the SPS in the keyframe's group."""
    idr = rtp(10, b"\x65" + b"\xaa" * 50)
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([idr]))
    prefix, gop = hkm.gop_for_direct_video()
    assert gop == [idr]
    assert len(prefix) == 1 and hkm._nal_types(prefix[0]) == [7, 8]
    assert prefix[0][:12][2:] == idr[:12][2:], "same seq, timestamp and SSRC"
    assert hkm.gop_has_keyframe()


def test_a_group_with_its_own_sps_is_left_alone(monkeypatch):
    gop = [rtp(9, SPS), rtp(10, PPS), rtp(11, b"\x65" + b"\xaa" * 50)]
    monkeypatch.setattr(media, "video_proto", FakeVideoProto(gop))
    assert hkm.gop_for_direct_video() == ([], gop)


def test_an_idr_split_in_fu_a_counts_once_it_is_whole(monkeypatch):
    fu_start = rtp(10, bytes([0x7C, 0x85]) + b"\xaa" * 20)  # FU-A, start, type 5
    fu_mid = rtp(11, bytes([0x7C, 0x05]) + b"\xaa" * 20)
    fu_end = rtp(12, bytes([0x7C, 0x45]) + b"\xaa" * 20)    # FU-A, end, type 5
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([fu_start, fu_mid]))
    assert not hkm.gop_has_keyframe(), "a truncated IDR leaves the phone black"
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([fu_start, fu_mid, fu_end]))
    assert hkm.gop_has_keyframe()


def test_the_tail_of_an_idr_without_its_start_is_not_a_keyframe(monkeypatch):
    fu_end = rtp(12, bytes([0x7C, 0x45]) + b"\xaa" * 20)
    p_frame = rtp(13, b"\x41" + b"\xaa" * 20)
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([rtp(9, SPS), fu_end, p_frame]))
    assert not hkm.gop_has_keyframe()


def test_an_out_of_order_group_is_replayed_in_sequence_order(monkeypatch):
    """The cache is in arrival order: replayed as is, the phone dropped the
    packets that came before the first one and stayed black ~2.8 s."""
    p9, p10, p11 = (rtp(9, b"\x41" + b"\xbb" * 10), rtp(10, b"\x65" + b"\xaa" * 50),
                    rtp(11, b"\x41" + b"\xcc" * 10))
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([p10, p11, p9]))
    prefix, gop = hkm.gop_for_direct_video()
    assert gop == [p9, p10, p11]
    assert prefix[0][2:12] == p9[2:12], "the SPS/PPS goes right before the first packet"


def test_the_sequence_order_survives_a_wrap(monkeypatch):
    a, b, c, d = (rtp(s, b"\x41" + bytes([s & 0xFF]) * 10) for s in (65534, 65535, 0, 1))
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([c, a, d, b]))
    assert hkm.gop_for_direct_video()[1] == [a, b, c, d]
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([b, d, a, c]))
    assert hkm.gop_for_direct_video()[1] == [a, b, c, d]


def test_a_whole_idr_that_arrived_out_of_order_is_a_keyframe(monkeypatch):
    fu_start = rtp(10, bytes([0x7C, 0x85]) + b"\xaa" * 20)
    fu_mid = rtp(11, bytes([0x7C, 0x05]) + b"\xaa" * 20)
    fu_end = rtp(12, bytes([0x7C, 0x45]) + b"\xaa" * 20)
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([fu_end, fu_start, fu_mid]))
    assert hkm.gop_has_keyframe()


def test_the_video_tap_sees_packets_after_the_late_filter(monkeypatch):
    """The hook sits behind v1.0.9's duplicate/late filter, next to its GOP cache."""
    proto = media.RTPVideoProtocol()
    seen = []
    proto.rtp_sinks.append(seen.append)
    first = rtp(100, b"\x65" + b"\x00" * 10)
    proto._reorder(100, 0x1234, first[12:], first)
    late = rtp(99, b"\x41" + b"\x00" * 10)
    proto._reorder(99, 0x1234, late[12:], late)      # older than expected: dropped
    assert seen == [first]


def test_the_video_tap_skips_duplicates_still_in_the_reorder_buffer():
    """A packet waiting for a gap to fill, received twice, reached the phone twice."""
    proto = media.RTPVideoProtocol()
    seen = []
    proto.rtp_sinks.append(seen.append)
    first = rtp(100, b"\x65" + b"\x00" * 10)
    proto._reorder(100, 0x1234, first[12:], first)
    ahead = rtp(102, b"\x41" + b"\x00" * 10)          # 101 is missing: 102 waits
    proto._reorder(102, 0x1234, ahead[12:], ahead)
    proto._reorder(102, 0x1234, ahead[12:], ahead)      # the relay sends it again
    assert seen == [first, ahead]


def test_the_audio_tap_delivers_the_call_audio_to_its_port(monkeypatch):
    class Proto:
        rtp_sinks: list = []

    monkeypatch.setattr(media, "audio_proto", Proto())
    tap = hkm.AudioTap()
    try:
        with open(tap.sdp_path) as f:
            sdp = f.read()
        assert f"m=audio {tap.port} RTP/AVP 0" in sdp and tap.port % 2 == 0
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", tap.port))
        rx.settimeout(1)
        tap.attach()
        voice = bytes(range(160))
        for seq in (1, 2):
            for sink in media.audio_proto.rtp_sinks:
                sink(struct.pack("!BBHII", 0x80, 0, seq, 160 * seq, 0x1234) + voice)
        first, second = rx.recv(2048), rx.recv(2048)
        assert first[12:] == voice and first[1] == 0, "the payload as sent, PT 0"
        seq1, ts1 = struct.unpack_from("!HI", first, 2)
        seq2, ts2 = struct.unpack_from("!HI", second, 2)
        assert (seq2 - seq1) & 0xFFFF == 1 and (ts2 - ts1) & 0xFFFFFFFF == 160
        for sink in media.audio_proto.rtp_sinks:
            sink(struct.pack("!BBHII", 0x80, 101, 3, 0, 1) + b"\x01\x02\x03\x04")
        rx.settimeout(0.1)
        with pytest.raises(socket.timeout):
            rx.recv(2048)  # DTMF is not audio for ffmpeg
        rx.close()
    finally:
        tap.close()
    assert media.audio_proto.rtp_sinks == []
    assert not os.path.exists(tap.sdp_path)


def test_the_audio_tap_logs_what_it_filled_and_dropped(monkeypatch, caplog):
    monkeypatch.setattr(media, "audio_proto", None)
    tap = hkm.AudioTap()
    tap.filled, tap.late_dropped = 3, 2
    with caplog.at_level("DEBUG", logger=hkm.__name__):
        tap.close()
    assert "3 silence packets filled, 2 late packets dropped" in caplog.text


def test_without_panel_audio_the_tap_sends_silence(monkeypatch):
    """The ring preview carries video only. Without audio coming in, the phone
    sends nothing when Talk is pressed, so answer-on-Talk never fired."""
    class Proto:
        rtp_sinks: list = []

    monkeypatch.setattr(media, "audio_proto", Proto())

    async def scenario():
        tap = hkm.AudioTap()
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", tap.port))
        rx.setblocking(False)
        tap.attach()
        await asyncio.sleep(0.5)
        got = []
        while True:
            try:
                got.append(rx.recv(2048))
            except BlockingIOError:
                break
        rx.close()
        tap.close()
        return got

    got = asyncio.run(scenario())
    assert len(got) >= 10
    assert all(p[12:] == b"\xff" * 160 for p in got)
    stamps = [struct.unpack_from("!HI", p, 2) for p in got]
    # The silence advances with the clock: whole 160-sample slots, one per
    # 20 ms, more when the event loop was late (a busy Pi can be).
    gaps = [((b[0] - a[0]) & 0xFFFF, (b[1] - a[1]) & 0xFFFFFFFF)
            for a, b in zip(stamps, stamps[1:], strict=False)]
    assert all(seq == 1 and gap > 0 and gap % 160 == 0 for seq, gap in gaps), gaps


# ─── the audio tap's clock ──────────────────────────────────────────────────

def _tap(monkeypatch):
    class Proto:
        rtp_sinks: list = []

    monkeypatch.setattr(media, "audio_proto", Proto())
    tap = hkm.AudioTap()
    tap._sock.close()
    tap._sock = Recorder()
    return tap


def _voice(seq, ts, ssrc=0x1234):
    return struct.pack("!BBHII", 0x80, 0, seq, ts & 0xFFFFFFFF, ssrc) + bytes(range(160))


def _stamps(tap, voice_only=False):
    return [(at, struct.unpack_from("!I", p, 4)[0]) for at, p in tap._sock.sent
            if not voice_only or p[12:] != b"\xff" * 160]


async def _live(tap, first_seq, count, ts0=0, ssrc=0x1234):
    """The panel's audio as it arrives: one packet every 20 ms."""
    loop = asyncio.get_running_loop()
    tick = loop.time()
    for n in range(count):
        tap._send(_voice(first_seq + n, ts0 + (first_seq + n) * 160, ssrc))
        tick += 0.02
        await asyncio.sleep(max(0.0, tick - loop.time()))


def test_a_live_call_is_never_padded(monkeypatch):
    """Replacing the 'no audio for FILL_AFTER' test with 'always' made every
    other test pass; this one would not."""
    tap = _tap(monkeypatch)

    async def scenario():
        tap.attach()
        await _live(tap, 0, 15)
        tap.close()

    asyncio.run(scenario())
    assert tap.filled == 0
    assert all(p[12:] == bytes(range(160)) for _at, p in tap._sock.sent)


def test_after_a_stall_silence_resumes_after_fill_after(monkeypatch):
    tap = _tap(monkeypatch)

    async def scenario():
        tap.attach()
        await _live(tap, 0, 5)
        for _ in range(100):                     # at most 2 s, on a slow Pi
            if tap.filled:
                break
            await asyncio.sleep(0.02)
        tap.close()

    asyncio.run(scenario())
    assert tap.filled
    voice, silence = tap._sock.sent[4], tap._sock.sent[5]
    assert silence[1][12:] == b"\xff" * 160
    # From the last voice packet's own time: _live sleeps 20 ms after sending it,
    # so a time taken after _live left only 10 ms of margin (it failed once).
    assert silence[0] - voice[0] >= hkm.AudioTap.FILL_AFTER - 0.03
    gap = (struct.unpack_from("!I", silence[1], 4)[0]
           - struct.unpack_from("!I", voice[1], 4)[0]) & 0xFFFFFFFF
    # The silence is stamped where it goes out, not right after the voice.
    assert gap >= int((silence[0] - voice[0]) * 8000) - 320


def test_a_burst_after_a_stall_does_not_add_delay(monkeypatch):
    """The relay stalls, the tap fills, then the relay delivers what it held
    all at once. Stamped back to back after the silence, the burst pushed the
    stream's clock ahead of the wall clock by the length of the stall, and the
    phone's playout delay with it."""
    tap = _tap(monkeypatch)

    async def scenario():
        tap.attach()
        await _live(tap, 0, 10)
        await asyncio.sleep(0.5)                 # the stall: the relay holds 25 packets
        for n in range(10, 35):                  # the burst
            tap._send(_voice(n, n * 160))
        await _live(tap, 35, 10)
        tap.close()

    asyncio.run(scenario())
    assert tap.filled
    stamps = _stamps(tap)

    def lag(at, ts):
        return at * 8000 - _unwrap(ts, stamps[0][1])

    before = lag(*stamps[5])
    after = lag(*stamps[-1])
    # Where the stream's clock stands against the wall clock, before and after:
    # within 0.1 s (a Pi's scheduling), not the half second of the stall.
    assert abs(after - before) < 800, (before, after)


def test_a_packet_lost_upstream_keeps_its_gap(monkeypatch):
    tap = _tap(monkeypatch)
    for seq in (0, 1, 3, 4):                     # 2 never arrives
        tap._send(_voice(seq, seq * 160))
    ts = [t for _at, t in _stamps(tap)]
    assert [(b - a) & 0xFFFFFFFF for a, b in zip(ts, ts[1:], strict=False)] == [160, 320, 160]


def test_the_panel_clock_may_wrap(monkeypatch):
    tap = _tap(monkeypatch)
    for n in range(4):
        tap._send(_voice(n, (1 << 32) - 320 + n * 160))
    ts = [t for _at, t in _stamps(tap)]
    assert [(b - a) & 0xFFFFFFFF for a, b in zip(ts, ts[1:], strict=False)] == [160, 160, 160]


def test_a_restarted_panel_stream_is_followed(monkeypatch):
    tap = _tap(monkeypatch)
    for n in range(3):
        tap._send(_voice(n, 1_000_000 + n * 160))
    for n in range(3):
        tap._send(_voice(n, 5 + n * 160, ssrc=0x9999))   # new SSRC, clock far below
    assert tap.late_dropped == 0 and len(tap._sock.sent) == 6
    ts = [t for _at, t in _stamps(tap)]
    assert all(0 < (b - a) & 0xFFFFFFFF <= 480 for a, b in zip(ts, ts[1:], strict=False))


def _unwrap(ts, ref):
    return ref + ((ts - ref) & 0xFFFFFFFF)


def test_the_previous_calls_group_is_never_replayed(monkeypatch):
    """The video protocol lives as long as the hub. The end of a call resets
    its packet count but keeps the cached group until the next call's setup:
    a view opened in between got the previous visitor's keyframe."""
    idr = rtp(10, b"\x65" + b"\xaa" * 50)
    proto = FakeVideoProto([idr])
    proto.pkt_count = 0                          # the call ended
    monkeypatch.setattr(media, "video_proto", proto)
    assert hkm.gop_for_direct_video() == ([], [])
    assert not hkm.gop_has_keyframe()


# ─── the audio tap, more ────────────────────────────────────────────────────

def test_the_late_burst_is_dropped_behind_the_silence(monkeypatch):
    """After a stall the relay delivers what it held. What falls inside the
    silence already sent is dropped, and nothing is stamped before the end
    of that silence."""
    tap = _tap(monkeypatch)

    async def scenario():
        tap.attach()
        await _live(tap, 0, 10)
        await asyncio.sleep(0.5)
        for n in range(10, 35):
            tap._send(_voice(n, n * 160))
        await _live(tap, 35, 10)
        tap.close()

    asyncio.run(scenario())
    assert tap.filled and tap.late_dropped > 0
    sent = tap._sock.sent
    assert len(sent) == (45 - tap.late_dropped) + tap.filled
    silence_end = None
    for _at, p in sent:
        stamp = struct.unpack_from("!I", p, 4)[0]
        if p[12:] == b"\xff" * 160:
            silence_end = (stamp + 160) & 0xFFFFFFFF
        elif silence_end is not None:
            assert hkm._signed32(stamp - silence_end) >= 0, "voice stamped inside silence sent"


def test_a_new_ssrc_with_a_nearby_clock_is_restamped(monkeypatch):
    """A restarted stream whose clock lands next to the old one's: mapped with
    the old offset, its timestamps went backwards."""
    tap = _tap(monkeypatch)
    for n in range(3):
        tap._send(_voice(n, 1000 + n * 160))
    for n in range(3):
        tap._send(_voice(n, 1000 + n * 160, ssrc=0x9999))
    ts = [t for _at, t in _stamps(tap)]
    assert tap.late_dropped == 0 and len(ts) == 6
    assert all(hkm._signed32(b - a) > 0 for a, b in zip(ts, ts[1:], strict=False)), ts


def test_after_a_loop_stall_the_silence_does_not_catch_up_in_a_burst(monkeypatch):
    """The fill loop runs on a fixed tick. After the event loop stalled, a
    tick left behind made it fire every missed slot back to back."""
    tap = _tap(monkeypatch)

    async def scenario():
        tap.attach()
        await asyncio.sleep(0.1)
        time.sleep(0.6)                          # the event loop stalls
        stalled = time.monotonic()
        await asyncio.sleep(0.1)
        tap.close()
        return stalled

    stalled = asyncio.run(scenario())
    burst = [at for at, _p in tap._sock.sent if stalled <= at < stalled + 0.03]
    assert len(burst) <= 3, len(burst)


def test_after_a_restart_the_tile_shows_the_last_ring_photo(tmp_path, monkeypatch):
    """The frame grabber starts empty after a restart: the Home tile used to
    show the placeholder until the next call."""
    import json
    rl = hkm.ring_log
    photo = b"\xff\xd8photo\xff\xd9"
    (tmp_path / "squillo_20260929_101010_000.jpg").write_bytes(photo)
    (tmp_path / rl.RING_LOG).write_text(json.dumps(
        [{"time": "t", "photo": "squillo_20260929_101010_000.jpg"}]))
    monkeypatch.setattr(hkm.R, "SNAPSHOT_DIR", str(tmp_path))
    assert hkm.last_ring_photo() == photo


def test_no_photo_folder_or_a_file_outside_it_gives_nothing(tmp_path, monkeypatch):
    import json
    rl = hkm.ring_log
    monkeypatch.setattr(hkm.R, "SNAPSHOT_DIR", "")
    assert hkm.last_ring_photo() is None
    (tmp_path / rl.RING_LOG).write_text(json.dumps([{"photo": "../../etc/passwd"}]))
    monkeypatch.setattr(hkm.R, "SNAPSHOT_DIR", str(tmp_path))
    assert hkm.last_ring_photo() is None


def test_parameter_sets_never_borrow_another_panels(monkeypatch):
    """On a plant with several panels, another panel's SPS/PPS would garble
    the first frames: HomeKit waits for the calling panel's own instead."""
    vp = media.RTPVideoProtocol()
    vp._ps_by_panel = {"55002": (SPS, PPS)}
    vp.set_panel("55001")
    monkeypatch.setattr(media, "video_proto", vp)
    assert hkm.parameter_sets() == (None, None)
    vp.set_panel("55002")
    assert hkm.parameter_sets() == (SPS, PPS)


def test_parameter_sets_of_the_panel_about_to_be_called(monkeypatch):
    """Before a view's call has set its panel (after a restart: none; after a ring:
    another panel), the early encoder asks for the called panel's own."""
    vp = media.RTPVideoProtocol()
    vp._ps_by_panel = {"55100": (SPS, PPS), "55001": (b"other-sps", b"other-pps")}
    monkeypatch.setattr(media, "video_proto", vp)
    vp.set_panel(None)                                      # after a restart
    assert hkm.parameter_sets() == (None, None)
    assert hkm.parameter_sets("sip:55100@plant.example.test;transport=tls") == (SPS, PPS)
    vp.set_panel("55001")                                   # the last call was a ring
    assert hkm.parameter_sets("sip:55100@plant.example.test") == (SPS, PPS)
    assert hkm.parameter_sets("sip:55999@plant.example.test") == (None, None)
    monkeypatch.setattr(media, "video_proto", None)          # no media yet
    assert hkm.parameter_sets("sip:55100@plant.example.test") == (None, None)


# ─── what the taps read out of an RTP packet ────────────────────────────────

def test_nal_types_read_every_form_of_packet():
    assert hkm._nal_types(rtp(1, b"\x65\x00")) == [5]                     # single NAL
    stap = b"\x18" + b"".join(len(n).to_bytes(2, "big") + n for n in (SPS, PPS, b"\x65\xaa"))
    assert hkm._nal_types(rtp(1, stap)) == [7, 8, 5]                      # STAP-A
    assert hkm._nal_types(rtp(1, bytes([0x7C, 0x85, 0]))) == [5]         # FU-A start
    assert hkm._nal_types(rtp(1, bytes([0x7C, 0x05, 0]))) == []          # FU-A middle
    assert hkm._nal_types(rtp(1, bytes([0x7C]))) == []                   # FU-A cut short
    assert hkm._nal_types(rtp(1, b"")) == [] and hkm._nal_types(b"\x80") == []
    # Two CSRCs: the NAL starts 8 bytes later, not at the first CSRC's byte.
    with_csrc = bytes([0x82, 96]) + struct.pack("!HII", 1, 0, 1) + b"\x41" * 8 + b"\x67\x00"
    assert hkm._nal_types(with_csrc) == [7]
    assert hkm._nal_types(bytes([0x82, 96]) + struct.pack("!HII", 1, 0, 1) + b"\x41" * 8) == []


def test_an_idr_inside_a_stap_a_is_a_keyframe(monkeypatch):
    stap = b"\x18" + b"".join(len(n).to_bytes(2, "big") + n for n in (SPS, PPS, b"\x65\xaa\xbb"))
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([rtp(10, stap)]))
    assert hkm.gop_has_keyframe()
    prefix, gop = hkm.gop_for_direct_video()
    assert prefix == [], "the group carries its own SPS"


def test_fragments_of_other_frames_and_short_packets_are_not_a_keyframe(monkeypatch):
    p_start = rtp(10, bytes([0x7C, 0x81]) + b"\xaa" * 20)   # FU-A start, type 1
    p_end = rtp(11, bytes([0x7C, 0x41]) + b"\xaa" * 20)     # FU-A end, type 1
    monkeypatch.setattr(media, "video_proto", FakeVideoProto(
        [rtp(9, b""), rtp(8, b"\x7C"), b"\x80\x60", p_start, p_end]))
    assert not hkm.gop_has_keyframe()


def test_the_video_sink_is_attached_once_and_detached(monkeypatch):
    proto = FakeVideoProto([])
    monkeypatch.setattr(media, "video_proto", proto)
    sink = object()
    hkm.add_video_sink(sink)
    hkm.add_video_sink(sink)
    assert proto.rtp_sinks == [sink]
    hkm.remove_video_sink(sink)
    hkm.remove_video_sink(sink)                    # already gone: nothing to do
    assert proto.rtp_sinks == []
    monkeypatch.setattr(media, "video_proto", None)
    hkm.add_video_sink(sink)                       # no media yet: nothing to attach to
    hkm.remove_video_sink(sink)


def test_video_is_ready_only_with_packets_of_an_active_video(monkeypatch):
    import types
    proto = FakeVideoProto([rtp(1, b"\x65")])
    monkeypatch.setattr(media, "video_proto", proto)
    assert hkm.video_ready(types.SimpleNamespace(video_active=True))
    assert not hkm.video_ready(types.SimpleNamespace(video_active=False))
    proto.pkt_count = 0
    assert not hkm.video_ready(types.SimpleNamespace(video_active=True))


def test_the_audio_tap_strips_csrcs_and_the_header_extension(monkeypatch):
    """What follows the fixed header is not audio: CSRCs and an extension
    (RFC 3550 5.3.1) forwarded as PCMU are clicks on the phone."""
    tap = _tap(monkeypatch)
    pcm = bytes(range(160))
    ext = struct.pack("!HH", 0xBEDE, 2) + b"\x00" * 8            # 2 words of extension
    tap._send(bytes([0x91, 0]) + struct.pack("!HII", 1, 0, 7) + b"\x00" * 4 + ext + pcm)
    tap._send(bytes([0x80, 0]) + struct.pack("!HII", 2, 160, 7) + pcm)
    assert [p[12:] for _at, p in tap._sock.sent] == [pcm, pcm]


def test_the_audio_tap_forwards_pcmu_only(monkeypatch):
    tap = _tap(monkeypatch)
    for pt in (8, 101, 0x80 | 101):                            # PCMA, DTMF, DTMF with marker
        tap._send(bytes([0x80, pt]) + struct.pack("!HII", 1, 0, 7) + b"\x00" * 160)
    tap._send(bytes([0x80, 0]) + struct.pack("!HII", 1, 0, 7))   # a header and nothing else
    tap._send(b"\x80\x00\x00")
    tap._send(bytes([0x90, 0]) + struct.pack("!HII", 1, 0, 7) + struct.pack("!HH", 0, 50))
    assert tap._sock.sent == []


def test_a_panel_clock_that_jumps_ahead_is_restamped(monkeypatch):
    """Same SSRC, clock 2 s ahead: sent with the old offset, the phone would
    hold its audio back by those 2 s. It is tied to our clock again."""
    tap = _tap(monkeypatch)
    for n in range(3):
        tap._send(_voice(n, 1000 + n * 160))
    tap._send(_voice(3, 1000 + 3 * 160 + 2 * 8000))
    ts = [t for _at, t in _stamps(tap)]
    assert 0 < hkm._signed32(ts[3] - ts[2]) <= 8000, ts


def test_an_oversized_or_unreadable_photo_is_skipped_for_an_older_one(tmp_path, monkeypatch):
    import json
    rl = hkm.ring_log
    old, big, gone = ("squillo_20260929_101010_000.jpg", "squillo_20260929_111010_000.jpg",
                      "squillo_20260929_121010_000.jpg")
    (tmp_path / old).write_bytes(b"\xff\xd8old\xff\xd9")
    (tmp_path / big).write_bytes(b"\x00" * (hkm._PHOTO_MAX + 1))
    (tmp_path / gone).write_bytes(b"\xff\xd8gone\xff\xd9")
    (tmp_path / rl.RING_LOG).write_text(json.dumps(
        [{"time": "1", "photo": old}, {"time": "2", "photo": big}, {"time": "3", "photo": gone}]))
    monkeypatch.setattr(hkm.R, "SNAPSHOT_DIR", str(tmp_path))
    real_open = open

    def no_read(path, *a, **kw):
        if str(path).endswith(gone):
            raise PermissionError(path)
        return real_open(path, *a, **kw)

    monkeypatch.setattr("builtins.open", no_read)
    assert hkm.last_ring_photo() == b"\xff\xd8old\xff\xd9"


def test_the_audio_tap_attaches_once_and_cleans_up(monkeypatch):
    class Proto:
        rtp_sinks: list = []

    proto = Proto()
    proto.rtp_sinks = []
    monkeypatch.setattr(media, "audio_proto", proto)
    tap = hkm.AudioTap()
    tap.attach()
    tap.attach()
    assert proto.rtp_sinks == [tap._send]
    path = tap.sdp_path
    assert os.path.exists(path)
    tap.close()
    assert proto.rtp_sinks == [] and not os.path.exists(path)
    tap._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    tap.close()                                    # twice: the file is already gone


def test_out_of_order_cloud_packets_keep_their_sequence_spacing(monkeypatch):
    """Over the cloud relay ~37% of audio packets arrive out of order.
    AudioTap used to overwrite the sequence number monotonically in arrival
    order, hiding the reordering from ffmpeg's RTP jitter buffer and feeding
    backwards timestamps directly into libopus."""
    tap = _tap(monkeypatch)
    for seq in (10, 12, 11, 13):
        tap._send(_voice(seq, seq * 160))
    stamps = [struct.unpack_from("!HI", p, 2) for _at, p in tap._sock.sent]
    s0, t0 = stamps[0]
    rel_seqs = [(s - s0) & 0xFFFF for s, _ in stamps]
    rel_ts = [(t - t0) & 0xFFFFFFFF for _, t in stamps]
    assert rel_seqs == [0, 2, 1, 3], "panel sequence spacing preserved so ffmpeg can reorder"
    assert rel_ts == [0, 320, 160, 480]
    # Sorted by emitted sequence number (what ffmpeg's RTP jitter buffer does),
    # timestamps are strictly monotonic.
    ordered_ts = [t for _, t in sorted(zip(rel_seqs, rel_ts, strict=True))]
    assert ordered_ts == [0, 160, 320, 480]


def test_reordered_packets_right_after_silence_keep_their_slots(monkeypatch):
    """When voice resumes after silence with packet N+1 arriving just before N,
    re-anchoring leaves slot N open instead of pushing N behind the silence."""
    tap = _tap(monkeypatch)
    for n in range(5):
        tap._send(_voice(n, n * 160))
    # Force a silence fill after a 0.3 s gap.
    tap._last_audio = time.monotonic() - (hkm.AudioTap.FILL_AFTER + 0.1)
    tap._last_at = time.monotonic() - 0.3
    tap._fill_once()
    assert tap.filled == 1
    sil_seq, sil_ts = struct.unpack_from("!HI", tap._sock.sent[-1][1], 2)
    # First packet after silence is 1 slot ahead of fill_end, then the slot
    # right at fill_end arrives out of order.
    slots_to_fill_end = ((tap._fill_end - tap._offset) & 0xFFFFFFFF) // 160
    tap._send(_voice(slots_to_fill_end + 1, (slots_to_fill_end + 1) * 160))
    tap._send(_voice(slots_to_fill_end, slots_to_fill_end * 160))
    assert tap.late_dropped == 0
    s_hi, t_hi = struct.unpack_from("!HI", tap._sock.sent[-2][1], 2)
    s_lo, t_lo = struct.unpack_from("!HI", tap._sock.sent[-1][1], 2)
    assert (s_lo - sil_seq) & 0xFFFF == 1
    assert (s_hi - sil_seq) & 0xFFFF == 2
    assert (t_hi - t_lo) & 0xFFFFFFFF == 160
    assert (t_lo - sil_ts) & 0xFFFFFFFF == 160


def test_late_packet_behind_silence_sequence_fence_is_dropped(monkeypatch):
    """A packet whose sequence falls behind silence already sent is dropped,
    and after MAX_SEQ_JUMP healthy packets the 16-bit fence retires so a
    22-minute wraparound never trips it."""
    tap = _tap(monkeypatch)
    tap._send(_voice(10, 10 * 160))
    tap._last_audio = time.monotonic() - (hkm.AudioTap.FILL_AFTER + 0.1)
    tap._last_at = time.monotonic() - 0.3
    tap._fill_once()
    # Anchor voice right at fill_end using panel seq 20, then send seq 19 with a
    # timestamp at fill_end (simulating mismatched panel seq/ts behind silence).
    fill_panel_ts = (tap._fill_end - tap._offset) & 0xFFFFFFFF
    tap._send(_voice(20, fill_panel_ts))
    before = len(tap._sock.sent)
    tap._send(_voice(19, fill_panel_ts))
    assert tap.late_dropped == 1 and len(tap._sock.sent) == before
    # Advance past MAX_SEQ_JUMP packets: fence clears cleanly.
    for i in range(1, hkm.AudioTap.MAX_SEQ_JUMP + 5):
        tap._send(_voice(20 + i, fill_panel_ts + i * 160))
    assert tap._fill_seq_end is None


def test_large_panel_seq_jump_on_same_ssrc_resyncs(monkeypatch):
    """A B2BUA leg switch jumping sequence numbers without changing SSRC
    re-anchors the sequence offset instead of stalling ffmpeg."""
    tap = _tap(monkeypatch)
    tap._send(_voice(10, 1600))
    s0 = struct.unpack_from("!H", tap._sock.sent[-1][1], 2)[0]
    tap._send(_voice(10 + hkm.AudioTap.MAX_SEQ_JUMP + 100, 1760))
    s1 = struct.unpack_from("!H", tap._sock.sent[-1][1], 2)[0]
    assert (s1 - s0) & 0xFFFF == 1


def test_rtp_padding_is_stripped_in_audio_tap(monkeypatch):
    """Padded PCMU packets must not emit trailing padding bytes with P=0."""
    tap = _tap(monkeypatch)
    padded = struct.pack("!BBHII", 0xA0, 0, 1, 160, 0x1234) + (b"\x10" * 160) + b"\x00\x00\x03"
    tap._send(padded)
    assert len(tap._sock.sent) == 1
    assert tap._sock.sent[0][1][12:] == b"\x10" * 160
    # Padding-only packet is ignored.
    pad_only = struct.pack("!BBHII", 0xA0, 0, 2, 320, 0x1234) + b"\x00\x02"
    tap._send(pad_only)
    # Illegal zero-length padding (RFC 3550 §5.1) and truncated header extension (X=1) are ignored.
    zero_pad = struct.pack("!BBHII", 0xA0, 0, 3, 480, 0x1234) + (b"\x10" * 160) + b"\x00"
    trunc_ext = struct.pack("!BBHII", 0x90, 0, 4, 640, 0x1234) + b"\xbe\xde"
    tap._send(zero_pad)
    tap._send(trunc_ext)
    assert len(tap._sock.sent) == 1


def test_stale_packet_behind_max_seq_jump_is_dropped_without_rewinding_ts(monkeypatch):
    """A delayed UDP packet 6 s behind (>MAX_SEQ_JUMP, still inside RESYNC_BEHIND=10 s)
    must be dropped instead of re-anchoring _seq_offset and feeding a backwards
    timestamp into libopus."""
    tap = _tap(monkeypatch)
    tap._send(_voice(400, 400 * 160))
    s0, t0 = struct.unpack_from("!HI", tap._sock.sent[-1][1], 2)
    # 300 packets (6 s) behind in both seq and ts.
    tap._send(_voice(100, 100 * 160))
    assert tap.late_dropped == 1
    assert len(tap._sock.sent) == 1
    # Next live packet continues cleanly without a sequence discontinuity.
    tap._send(_voice(401, 401 * 160))
    s1, t1 = struct.unpack_from("!HI", tap._sock.sent[-1][1], 2)
    assert (s1 - s0) & 0xFFFF == 1
    assert (t1 - t0) & 0xFFFFFFFF == 160


def test_forward_seq_jump_with_stale_timestamp_keeps_timestamps_monotonic(monkeypatch):
    """A forward seq discontinuity whose timestamp is not ahead of _last_ts
    must re-anchor timestamps forward too so libopus never receives backwards ts."""
    tap = _tap(monkeypatch)
    tap._send(_voice(10, 16000))
    s0, t0 = struct.unpack_from("!HI", tap._sock.sent[-1][1], 2)
    tap._send(_voice(10 + hkm.AudioTap.MAX_SEQ_JUMP + 50, 15840))  # ts behind previous
    s1, t1 = struct.unpack_from("!HI", tap._sock.sent[-1][1], 2)
    assert (s1 - s0) & 0xFFFF == 1
    assert hkm._signed32(t1 - t0) > 0


def test_ssrc_restart_fences_prior_sequence_space_against_reordering(monkeypatch):
    """After packets have already gone out on SSRC A, SSRC B arriving reordered
    (501 then 500) must drop 500 rather than colliding with SSRC A's seq."""
    tap = _tap(monkeypatch)
    tap._send(_voice(10, 1600, ssrc=0x1111))
    tap._send(_voice(11, 1760, ssrc=0x1111))
    s_old = struct.unpack_from("!H", tap._sock.sent[-1][1], 2)[0]
    tap._send(_voice(501, 80160, ssrc=0x2222))
    s_new = struct.unpack_from("!H", tap._sock.sent[-1][1], 2)[0]
    assert (s_new - s_old) & 0xFFFF == 1
    before = len(tap._sock.sent)
    tap._send(_voice(500, 80000, ssrc=0x2222))
    assert tap.late_dropped == 1
    assert len(tap._sock.sent) == before


def test_stap_a_clears_extension_padding_and_marker_bits():
    """Synthesized STAP-A must have clean V=2/P=0/X=0/CC=0 and M=0 even when
    the template packet carried extension, padding, CSRC, or marker bits."""
    # V=2, P=1, X=1, CC=1 -> 0xB1; M=1, PT=97 -> 0xE1
    template = struct.pack("!BBHII", 0xB1, 0xE1, 42, 9000, 0x1234) + b"\x00" * 20
    pkt = hkm._stap_a(SPS, PPS, template)
    assert pkt[0] == 0x80
    assert pkt[1] == 97
    assert struct.unpack_from("!HII", pkt, 2) == (42, 9000, 0x1234)
    assert hkm._nal_types(pkt) == [7, 8]


def test_nal_types_and_gop_has_keyframe_handle_extensions_and_padding(monkeypatch):
    """RTP packets with X=1 header extensions and P=1 padding must still be
    recognized as IDR frames, and truncated extensions must be ignored."""
    ext = struct.pack("!HH", 0xBEDE, 1) + b"\x00\x00\x00\x00"  # 8-byte extension
    idr_start = struct.pack("!BBHII", 0xB0, 96, 1, 9000, 1) + ext + b"\x7c\x85\xaa\xbb" + b"\x00\x02"
    idr_end = struct.pack("!BBHII", 0xB0, 0x80 | 96, 2, 9000, 1) + ext + b"\x7c\x45\xcc\xdd" + b"\x00\x02"
    assert hkm._nal_types(idr_start) == [5]
    assert hkm._nal_types(struct.pack("!BBHII", 0x90, 96, 3, 9000, 1) + b"\xbe\xde") == []
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([idr_start, idr_end]))
    assert hkm.gop_has_keyframe() is True


def test_moderate_backwards_sequence_restart_resyncs_after_five_packets(monkeypatch):
    """A relay keeping SSRC and advancing timestamps while restarting seq 100
    packets lower (< MAX_SEQ_JUMP) must resync after RESYNC_BEHIND_RUN packets
    instead of stalling ffmpeg for ~2 seconds."""
    tap = _tap(monkeypatch)
    for n in range(10):
        tap._send(_voice(200 + n, (200 + n) * 160))
    head_seq = struct.unpack_from("!H", tap._sock.sent[-1][1], 2)[0]
    # Sequence jumps 100 packets backwards while timestamps keep advancing!
    for i in range(hkm.AudioTap.RESYNC_BEHIND_RUN):
        tap._send(_voice(100 + i, (210 + i) * 160))
    resynced_seq = struct.unpack_from("!H", tap._sock.sent[-1][1], 2)[0]
    assert (resynced_seq - head_seq) & 0xFFFF == 1


def test_silence_fill_does_not_creep_forward_under_tick_jitter(monkeypatch):
    """Repeated >10 ms scheduling hiccups followed by on-time ticks previously
    ratcheted _last_ts forward by +20 ms per event (+120 ms over 17.5 s).
    Advancing on the 20 ms slot grid keeps long-term silence drift at 0 ms."""
    now = [100.0]
    monkeypatch.setattr(hkm.time, "monotonic", lambda: now[0])
    tap = _tap(monkeypatch)
    tap._last_audio = 0.0  # past FILL_AFTER
    tap._fill_once()
    ts0 = struct.unpack_from("!I", tap._sock.sent[0][1], 4)[0]
    # Simulate 200 pairs of (31 ms late tick, 9 ms catch-up tick) = 8.000 s total.
    for _ in range(200):
        now[0] += 0.031
        tap._fill_once()
        now[0] += 0.009
        tap._fill_once()
    ts_end = struct.unpack_from("!I", tap._sock.sent[-1][1], 4)[0]
    elapsed_samples = (ts_end - ts0) & 0xFFFFFFFF
    expected_samples = round(8.0 * 8000)
    assert abs(elapsed_samples - expected_samples) <= 160, (elapsed_samples, expected_samples)


def test_video_negotiated_reflects_active_remote_video_addr(monkeypatch):
    import types
    proto = FakeVideoProto([])
    proto.remote_addr = None
    monkeypatch.setattr(media, "video_proto", proto)
    assert not hkm.video_negotiated(types.SimpleNamespace(video_active=True))
    proto.remote_addr = ("192.0.2.1", 4002)
    assert hkm.video_negotiated(types.SimpleNamespace(video_active=True))
    assert not hkm.video_negotiated(types.SimpleNamespace(video_active=False))


def test_fu_a_idr_rejects_missing_middle_fragment_and_handles_wrap(monkeypatch):
    """A fragmented IDR missing an intervening packet (100 start, 101 lost,
    102 end) must NOT be reported as a complete keyframe; contiguous wraparound
    (65534, 65535, 0) and harmless duplicates still pass."""
    fu_start = rtp(100, bytes([0x7C, 0x85]) + b"\xaa" * 20, ts=9000, ssrc=0x1234)
    fu_mid = rtp(101, bytes([0x7C, 0x05]) + b"\xbb" * 20, ts=9000, ssrc=0x1234)
    fu_end = rtp(102, bytes([0x7C, 0x45]) + b"\xcc" * 20, ts=9000, ssrc=0x1234)
    # Missing seq 101 -> incomplete!
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([fu_start, fu_end]))
    assert not hkm.gop_has_keyframe()
    # Mismatched timestamp or SSRC -> incomplete!
    bad_ts_end = rtp(101, bytes([0x7C, 0x45]) + b"\xcc" * 20, ts=15000, ssrc=0x1234)
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([fu_start, bad_ts_end]))
    assert not hkm.gop_has_keyframe()
    bad_ssrc_end = rtp(101, bytes([0x7C, 0x45]) + b"\xcc" * 20, ts=9000, ssrc=0x9999)
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([fu_start, bad_ssrc_end]))
    assert not hkm.gop_has_keyframe()
    # Harmless duplicate fragment -> still valid!
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([fu_start, fu_mid, fu_mid, fu_end]))
    assert hkm.gop_has_keyframe()
    # 16-bit sequence wraparound: contiguous (65534, 65535, 0) passes, gap (65535, 1) fails.
    w0 = rtp(65534, bytes([0x7C, 0x85]) + b"\xaa" * 10, ts=9000, ssrc=0x1234)
    w1 = rtp(65535, bytes([0x7C, 0x05]) + b"\xbb" * 10, ts=9000, ssrc=0x1234)
    w2 = rtp(0, bytes([0x7C, 0x45]) + b"\xcc" * 10, ts=9000, ssrc=0x1234)
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([w2, w0, w1]))
    assert hkm.gop_has_keyframe()
    w_gap_start = rtp(65535, bytes([0x7C, 0x85]) + b"\xaa" * 10, ts=9000, ssrc=0x1234)
    w_gap_end = rtp(1, bytes([0x7C, 0x45]) + b"\xcc" * 10, ts=9000, ssrc=0x1234)
    monkeypatch.setattr(media, "video_proto", FakeVideoProto([w_gap_start, w_gap_end]))
    assert not hkm.gop_has_keyframe()


def test_gop_with_sps_without_pps_still_prepends_cached_stap_a(monkeypatch):
    """Presence of SPS alone without PPS must NOT suppress prepending the
    cached STAP-A (SPS+PPS) prefix."""
    gop = [rtp(9, SPS), rtp(10, b"\x65" + b"\xaa" * 50)]
    monkeypatch.setattr(media, "video_proto", FakeVideoProto(gop))
    prefix, out_gop = hkm.gop_for_direct_video()
    assert out_gop == gop
    assert len(prefix) == 1 and hkm._nal_types(prefix[0]) == [7, 8]


def test_a_second_call_is_heard_even_on_the_same_ssrc(monkeypatch):
    """The visitor rings twice and the open view moves to the second call. Its
    audio starts from zero on the same SSRC: against the first call's clock all
    of it looked late, and the street stayed silent."""
    tap = _tap(monkeypatch)

    async def scenario():
        tap.attach()
        await _live(tap, 0, 20, ts0=48000)
        tap.pause()
        assert media.audio_proto.rtp_sinks == []
        await asyncio.sleep(0.3)
        silent = tap.filled
        tap.attach()
        assert media.audio_proto.rtp_sinks == [tap._send]
        await _live(tap, 0, 20)
        tap.close()
        return silent

    assert asyncio.run(scenario()) > 0, "the view's ffmpeg is fed while it waits"
    assert tap.late_dropped == 0 and len(_stamps(tap, voice_only=True)) == 40
    stamps = [ts for _at, ts in _stamps(tap)]
    assert all(hkm._signed32(b - a) > 0 for a, b in zip(stamps, stamps[1:], strict=False)), "never back in time"


def test_a_closed_tap_removes_its_sdp_off_the_event_loop(monkeypatch):
    """A view closes on the event loop, where file I/O is blocking."""
    import threading

    removed_in = []
    real = hkm._unlink

    def unlink(path):
        removed_in.append(threading.current_thread())
        real(path)

    monkeypatch.setattr(hkm, "_unlink", unlink)

    async def run():
        tap = await asyncio.get_running_loop().run_in_executor(None, hkm.AudioTap)
        tap.close()
        return tap.sdp_path

    path = asyncio.run(run())  # asyncio.run() waits for the executor
    assert len(removed_in) == 1 and removed_in[0] is not threading.main_thread()
    assert not os.path.exists(path)
