"""The performance and quality trace (perf_trace.py) and its report (tools/analyze_trace.py).

Two promises matter most: with the trace off nothing is recorded, and nothing
that identifies the plant or a person ever reaches the file. Then the point of
it: a call that is fast but broken must not be reported as a good one.
"""
import asyncio
import importlib.util
import json
import math
import os
import stat
import struct
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.vimar_intercom import homekit_audio as audio
from custom_components.vimar_intercom import homekit_media as hkm
from custom_components.vimar_intercom import homekit_transcode as tc
from custom_components.vimar_intercom import media_handler as media
from custom_components.vimar_intercom import perf_trace as trace
from custom_components.vimar_intercom import runtime as R
from custom_components.vimar_intercom import sip_client as sip

_spec = importlib.util.spec_from_file_location(
    "analyze_trace", Path(__file__).resolve().parents[1] / "tools" / "analyze_trace.py")
report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report)


class Clock:
    """time.monotonic() and time.time() under the test's control."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now + 1.7e9


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name, value in {"_seq": 0, "_sid": 0, "_live": False, "_bound": False, "_full": False,
                        "_toggle": None}.items():
        monkeypatch.setattr(trace, name, value)
    for store in (trace._cids, trace._invite_at, trace._metrics, trace._failed):
        store.clear()
    yield
    trace.close()


@pytest.fixture
def files(tmp_path):
    toggle, out = tmp_path / trace.TOGGLE_NAME, tmp_path / trace.FILE_NAME
    trace.configure(str(toggle), str(out))
    return toggle, out


@pytest.fixture
def on(files):
    files[0].touch()
    assert trace.refresh() is True
    return files[1]


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(trace, "time", c)
    return c


def written(out) -> list[dict]:
    """Everything recorded so far; the trace is off afterwards."""
    writer = trace._writer
    trace.close()
    writer.join(5)
    return [json.loads(line) for line in out.read_text().splitlines()]


def names(events) -> list[str]:
    return [f"{e['layer']}.{e['event']}" for e in events]


def packet(seq, ts, ssrc=7, payload=b"\xff" * 160, pt=0):
    return struct.pack("!BBHII", 0x80, pt, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc) + payload


def tone(level=8000):
    return b"".join(struct.pack("<h", round(level * math.sin(i / 3))) for i in range(160))


# ─── on and off ──────────────────────────────────────────────────────────────

class TestToggle:
    def test_off_by_default_and_nothing_is_recorded(self, files):
        assert trace.refresh() is False and trace.ON is False
        trace.event("sip", "connect")
        assert not files[1].exists() and trace._writer is None

    def test_the_toggle_file_turns_it_on_and_off(self, files):
        toggle, out = files
        toggle.touch()
        assert trace.refresh() is True
        assert trace.refresh() is True         # already on: still one writer
        writer = trace._writer
        trace.event("sip", "connect", tls=True)
        toggle.unlink()
        assert trace.refresh() is False
        writer.join(5)
        events = [json.loads(line) for line in out.read_text().splitlines()]
        assert names(events) == ["trace.start", "sip.connect"]
        assert events[1]["meta"] == {"tls": 1}
        assert set(events[0]) == {"ts_mono_ms", "ts_wall", "call_seq", "session_id", "layer", "event", "meta"}

    @pytest.mark.skipif(os.name == "nt", reason="no POSIX file modes")
    def test_the_file_is_the_owners_only(self, on):
        assert stat.S_IMODE(os.stat(on).st_mode) == 0o600

    @pytest.mark.skipif(os.name == "nt", reason="symlinks need a privilege")
    def test_a_link_in_its_place_is_not_followed(self, files, tmp_path, caplog):
        toggle, out = files
        (tmp_path / "victim").write_text("x")
        out.symlink_to(tmp_path / "victim")
        toggle.touch()
        assert trace.refresh() is False
        assert "not started" in caplog.text and (tmp_path / "victim").read_text() == "x"

    @pytest.mark.skipif(os.name == "nt", reason="no FIFOs")
    def test_a_fifo_or_foreign_file_in_its_place_is_not_opened(self, files, monkeypatch, caplog):
        toggle, out = files
        os.mkfifo(out)
        toggle.touch()
        # No reader on the FIFO: O_NONBLOCK fails immediately instead of blocking.
        assert trace.refresh() is False
        assert "not started" in caplog.text
        # With a reader open on the FIFO, os.open succeeds and S_ISREG rejects it.
        reader_fd = os.open(out, os.O_RDONLY | os.O_NONBLOCK)
        try:
            assert trace.refresh() is False
            assert "not a regular file" in caplog.text
        finally:
            os.close(reader_fd)
        out.unlink()

        out.write_text("")
        real_fstat = os.fstat

        def foreign_fstat(fd):
            st = real_fstat(fd)
            return SimpleNamespace(st_mode=st.st_mode, st_uid=st.st_uid + 1, st_size=st.st_size)

        monkeypatch.setattr(trace.os, "fstat", foreign_fstat)
        assert trace.refresh() is False
        assert trace.ON is False and trace._writer is None

    def test_it_stops_at_its_size_until_the_toggle_is_removed(self, files, monkeypatch, caplog):
        toggle, out = files
        monkeypatch.setattr(trace, "MAX_BYTES", 400)
        monkeypatch.setattr(trace, "FLUSH_S", 0.01)
        toggle.touch()
        trace.refresh()
        writer = trace._writer
        for _ in range(20):
            trace.event("sip", "connect")
        writer.join(5)
        assert trace.ON is False and out.stat().st_size <= 400 and "reached" in caplog.text
        assert trace.refresh() is False        # still there: it does not start again
        toggle.unlink()
        trace.refresh()
        toggle.touch()
        assert trace.refresh() is True

    def test_a_full_disk_stops_it(self, on, monkeypatch, caplog):
        writer = trace._writer

        def write(fd, data):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(trace.os, "write", write)
        trace.event("sip", "connect")
        writer.finish()
        writer.join(5)
        assert "No space left" in caplog.text

    def test_a_queue_nobody_empties_does_not_grow(self, on, monkeypatch):
        monkeypatch.setattr(trace, "QUEUE_MAX", 3)
        for _ in range(10):
            trace.event("sip", "connect")
        events = written(on)
        assert [e["meta"] for e in events if e["event"] == "dropped"][0]["events"] >= 6

    def test_writing_never_happens_on_the_callers_thread(self, on, monkeypatch):
        seen = set()
        real = os.write
        monkeypatch.setattr(trace.os, "write",
                            lambda fd, data: (seen.add(threading.current_thread().name), real(fd, data))[1])
        trace.event("sip", "connect")
        written(on)
        assert seen == {"vimar-trace"}


class TestPrivacy:
    def test_only_numbers_and_plain_names_reach_the_file(self, on):
        trace.event("sip", "connect", uri="sip:55001@example", key=b"k", ok=1, bad=float("nan"),
                    **{"Weird Key": 3, "ip_10.0.0.1": 4})
        trace.event("sip", "from 10.0.0.1")
        trace.event("sip:55001", "x")
        text = json.dumps(written(on))
        assert '"ok": 1' in text
        for leak in ("55001", "10.0.0.1", "Weird", "nan", "NaN"):
            assert leak not in text

    def test_a_sip_exchange_leaves_method_code_and_size(self, on):
        trace.call_start("secret-call-id@host", incoming=False)
        trace.sip_tx("INVITE sip:55001@plant.example SIP/2.0\r\nCall-ID: secret-call-id@host\r\n"
                     "CSeq: 7 INVITE\r\nProxy-Authorization: Digest response=\"abcdef\"\r\n\r\nv=0", trace.time.monotonic())
        trace.sip_rx(407, {"call-id": "secret-call-id@host", "cseq": "7 INVITE"})
        trace.sip_tx("SIP/2.0 200 OK\r\nCall-ID: other\r\nCSeq: x PLANTNAME\r\n\r\n", trace.time.monotonic())
        trace.sip_rx("PLANTNAME", {"cseq": "nonsense"})
        trace.sip_rx(None, {})
        events = written(on)
        assert names(events)[2:] == ["sip.tx_invite", "sip.rx_407_invite", "sip.tx_200_other", "sip.rx_other"]
        assert events[2]["call_seq"] == 1 and events[2]["meta"]["auth"] == 1
        assert events[4]["call_seq"] == 0      # a dialog that is no call of ours
        text = json.dumps(events)
        for leak in ("secret", "55001", "plant.example", "abcdef", "PLANTNAME"):
            assert leak not in text


# ─── whose event it is ───────────────────────────────────────────────────────

class TestCalls:
    def test_a_view_and_the_call_it_places_are_one(self, on):
        trace.view_opening()
        view = trace.current()
        trace.view_opening()                   # the hub notices the same view
        trace.call_start("a", incoming=False)
        assert trace.current() == view == trace.ref_of("a") == trace.live()

    def test_a_view_reopened_while_the_call_hangs_up_is_another_call(self, on):
        trace.view_opening()
        trace.call_start("a", incoming=False)
        trace.call_ending()
        assert trace.live() == trace.NO_CALL and trace.current() == (1, 0)
        trace.view_opening()
        trace.call_ending()                    # the first call's end arrives now: not ours
        assert trace.live() == (2, 0)
        trace.call_start("b", incoming=False)
        assert trace.ref_of("a") == (1, 0) and trace.ref_of("b") == (2, 0)
        trace.call_ending("a")
        assert trace.live() == (2, 0)

    def test_a_view_that_got_no_call_ends_too(self, on):
        trace.view_opening()
        trace.call_ending(failed=True)
        assert trace.live() == trace.NO_CALL

    def test_a_ring_is_always_a_new_call_dated_when_it_came_in(self, on, clock):
        trace.view_opening()
        trace.sip_rx("INVITE", {"call-id": "r", "cseq": "1 INVITE"})
        clock.now += 0.25
        trace.call_start("r", incoming=True)
        ring = next(e for e in written(on) if e["event"] == "incoming")
        assert ring["call_seq"] == 2 and ring["ts_mono_ms"] == 1_000_000

    def test_views_are_numbered_and_follow_the_call_they_open_on(self, on):
        first, second = {}, {}
        assert trace.session_ref(first, opening=True) == (1, 1)
        assert trace.session_ref(second) == (1, 2)
        trace.call_start("a", incoming=False)
        trace.call_ending()
        assert trace.session_ref(first) == (1, 1)
        assert trace.session_ref(first, opening=True) == (2, 1)

    def test_what_it_remembers_is_bounded(self, on):
        for i in range(100):
            trace.sip_rx("INVITE", {"call-id": f"r{i}", "cseq": "1 INVITE"})
            trace.count("rtp", "audio_lost", 1, (i, 0))
        for i in range(100):
            trace.call_start(f"c{i}", incoming=False)
        assert len(trace._cids) == 32 and len(trace._invite_at) == 32 and len(trace._metrics) == 64


def test_a_hook_that_fails_never_breaks_the_call(on, monkeypatch):
    # Counted at the logger: a log forwarder another test left in place shows
    # caplog every line twice.
    logged = []
    monkeypatch.setattr(trace._LOGGER, "warning", lambda text, *args, **_kw: logged.append(text % args))
    trace.rtp("rtp", "panel_audio", b"short", 8000)
    trace.rtp("rtp", "panel_audio", b"short", 8000)
    assert logged == ["Performance trace: rtp failed"]


# ─── quality of a stream ─────────────────────────────────────────────────────

def feed(stats, clock, arrivals, step, *, ssrc=7):
    """arrivals: (sequence number, seconds since the start) of every packet."""
    start = clock.now
    for seq, at in arrivals:
        clock.now = start + at
        stats.add(packet(seq, seq * step, ssrc))
    return stats.summary()


class TestRtpStats:
    def test_a_clean_audio_stream(self, clock):
        got = feed(trace.RtpStats(8000), clock, [(i, i * 0.02) for i in range(250)], 160)
        assert (got["missing"], got["reordered"], got["duplicates"]) == (0, 0, 0)
        assert got["ptime_ms"] == 20 and got["short_ms"] == pytest.approx(0, abs=0.01)
        assert got["buffer_ms_p95"] == pytest.approx(0, abs=0.01) and got["kbps"] > 60

    def test_lost_packets_are_missing_sound(self, clock):
        got = feed(trace.RtpStats(8000), clock, [(i, i * 0.02) for i in range(250) if i % 25 != 3], 160)
        assert got["missing"] == 10 and got["short_ms"] == pytest.approx(200, abs=1)
        assert got["gap_max_ms"] == pytest.approx(40)

    def test_a_late_packet_is_reordered_not_lost(self, clock):
        got = feed(trace.RtpStats(8000), clock, [(0, 0), (1, 0.02), (3, 0.06), (2, 0.07), (2, 0.07), (4, 0.08)], 160)
        assert (got["missing"], got["reordered"], got["duplicates"], got["depth_max"]) == (0, 1, 1, 1)
        assert got["late_ms_max"] == pytest.approx(10) and got["buffer_ms_max"] == pytest.approx(30)

    def test_a_stall_shows_in_the_buffer_the_receiver_needs(self, clock):
        late = [(i, i * 0.02 + (0.3 if 100 <= i < 130 else 0)) for i in range(250)]
        got = feed(trace.RtpStats(8000), clock, sorted(late, key=lambda p: p[1]), 160)
        assert got["buffer_ms_p95"] == pytest.approx(300) and got["buffer_ms_p50"] == pytest.approx(0, abs=0.01)

    def test_video_that_stands_still_is_a_freeze(self, clock):
        smooth = [(i, i / 15) for i in range(60)]
        got = feed(trace.RtpStats(90000, video=True), clock, smooth, 6000)
        assert got["freezes"] == 0 and got["fps"] == pytest.approx(15, abs=0.5)
        frozen = [(i, i / 15 + (1.2 if i >= 30 else 0)) for i in range(60)]
        got = feed(trace.RtpStats(90000, video=True), clock, frozen, 6000)
        assert got["freezes"] == 1 and got["freeze_ms"] == pytest.approx(1267, abs=2)

    def test_talk_released_is_a_pause_and_a_new_stream_starts_over(self, clock):
        stats = trace.RtpStats(16000, pause_s=1.0)
        feed(stats, clock, [(i, i * 0.02) for i in range(50)], 320)
        clock.now += 5
        got = feed(stats, clock, [(i, i * 0.02) for i in range(50)], 320, ssrc=9)
        clock.now += 5
        got = feed(stats, clock, [(i, i * 0.02) for i in range(50, 100)], 320, ssrc=9)
        assert got["bursts"] == 3 and got["gap_max_ms"] < 30 and got["short_ms"] == pytest.approx(0, abs=0.01)

    def test_a_jump_is_a_restart_not_a_loss(self, clock):
        got = feed(trace.RtpStats(8000), clock, [(0, 0), (1, 0.02), (5000, 0.04), (5001, 0.06)], 160)
        assert got["missing"] == 0
        many = trace.RtpStats(8000)
        feed(many, clock, [(i * 100, i * 0.02) for i in range(12)], 160)
        assert len(many._holes) == 512


def test_a_hole_in_the_voice_to_the_panel(clock):
    pacer = trace.Pacer()
    for queued in [0, 0, *[320] * 10, 0, 0, 0, *[640] * 10, *[0] * 30, *[160] * 5]:
        pacer.tick(queued)
    got = pacer.summary()
    assert (got["holes"], got["hole_ms"], got["voice_ms"]) == (1, 60, 500)     # not the long pause
    assert got["queue_ms_max"] == 80


def test_how_loud_it_was_not_what_was_said(clock):
    level = trace.Level()
    for pcm in (tone(), bytes(320), b"\xff\x7f" * 160, b""):
        clock.now += 0.02
        level.add(pcm)
    got = level.summary()
    assert (got["blocks"], got["heard"], got["clipped"]) == (3, 2, 1)
    for _ in range(trace.Level.KEEP + 10):
        clock.now += 0.02
        level.add(tone())
    assert len(level.loudness) == trace.Level.KEEP


def test_our_voice_heard_back_through_the_panel():
    words = {i: (3000.0 if i // 7 % 3 == 0 else 20.0) * (1 + i % 5) for i in range(400)}
    back = {i + 20: v / 10 for i, v in words.items()}
    assert trace.echo_lag(words, back)["lag_ms"] == 400
    assert trace.echo_lag(words, {i: 5.0 for i in range(400)}) == {}
    assert trace.echo_lag(words, {1: 5.0}) == {}


def test_without_an_echo_there_is_no_event(on):
    for name in ("voice_sent", "panel_sound"):
        trace.level("rtp", name, tone(), (1, 0))
    trace.echo((1, 0), "rtp", "voice_sent", "panel_sound")
    assert "rtp.echo" not in names(written(on))


def test_nothing_is_written_when_nothing_happened(on, monkeypatch):
    writer = trace._writer
    writer.finish()
    writer.join(5)
    monkeypatch.setattr(trace.os, "write", lambda fd, data: pytest.fail("an empty write"))
    assert writer._flush() is True


def test_sound_through_its_encoder(clock):
    path = trace.PathDelay(8000, 48000)
    for i in range(300):
        clock.now += 0.02
        path.fed(5000 + i * 160)
        if i >= 2:
            path.out(77 + (i - 2) * 960)       # two packets later
    path.out(77 + 960 * 5000)                  # nothing went in with this time
    assert path.summary()["ms_p50"] == pytest.approx(40) and len(path._fed) == 100


class TestPhoneReport:
    def block(self, clock, *, last_sr=True, lost=3):
        ntp = int((clock.time() + 2_208_988_800 - 0.180) * 65536) & 0xFFFFFFFF
        return struct.pack("!IB3sIIII", 9, 26, lost.to_bytes(3, "big", signed=True), 0, 900,
                           ntp if last_sr else 0, int(0.1 * 65536))

    def test_loss_jitter_and_round_trip(self, on, clock):
        trace.phone_report("video", self.block(clock), 90000)
        trace.phone_report("video", self.block(clock, last_sr=False, lost=-2), 90000)
        clock.now -= 50                        # a clock that was set back: no round trip
        trace.phone_report("video", self.block(clock).replace(b"", b""), 90000)
        first, second = [e["meta"] for e in written(on) if e["event"] == "phone_report"][:2]
        assert first["rtt_ms"] == pytest.approx(80, abs=1) and first["jitter_ms"] == 10
        assert first["lost_total"] == 3 and first["lost_pct"] == pytest.approx(10.16)
        assert second["lost_total"] == -2 and "rtt_ms" not in second

    def test_a_report_about_no_time_we_know(self, on, clock):
        block = self.block(clock)
        clock.now -= 50
        trace.phone_report("video", block, 90000)
        assert "rtt_ms" not in written(on)[-1]["meta"]


def test_the_size_of_a_picture():
    jpeg = (b"\xff\xd8\xff\xe0\x00\x04ab\xff\xc0\x00\x11\x08" + struct.pack("!HH", 240, 320) + b"\x03" * 20)
    assert trace.picture(jpeg) == {"bytes": len(jpeg), "height": 240, "width": 320}
    assert trace.picture(b"\xff\xd8junk") == {"bytes": 6}
    assert trace.picture(None) == {}
    assert trace.picture("not-bytes") == {}
    assert trace.video_size(None) == {}


def test_cpu_time_of_a_child():
    assert trace.cpu_ms(SimpleNamespace(pid=os.getpid())) >= 0
    assert trace.cpu_ms(None) == 0.0 and trace.cpu_ms(SimpleNamespace(pid=-1)) == 0.0


# ─── the hooks ───────────────────────────────────────────────────────────────

def test_tcp_and_tls_are_told_apart(on):
    ctx = SimpleNamespace(wrap_bio=lambda *a, **k: "tls object")
    trace.watch_tls(ctx, trace.time.monotonic())
    assert ctx.wrap_bio(1, server_hostname="x") == "tls object"
    assert "sip.tcp_connected" in names(written(on))


@pytest.mark.parametrize("udp", [True, False], ids=["local UDP", "cloud TLS"])
def test_messages_are_traced_on_both_transports(on, monkeypatch, udp):
    sent = []

    async def write(data, **kw):
        sent.append(data)

    async def run():
        monkeypatch.setattr(sip, "lock", asyncio.Lock())
        monkeypatch.setattr(R, "USE_LOCAL_UDP", udp)
        monkeypatch.setattr(sip, "_write_tls_bounded", write)
        monkeypatch.setattr(asyncio.get_running_loop(), "sock_sendto",
                            lambda sock, data, target: write(data), raising=False)
        await sip.send("OPTIONS sip:x SIP/2.0\r\nCall-ID: z\r\nCSeq: 2 OPTIONS\r\n\r\n")
        await sip._dispatch_message("SIP/2.0 200 OK\r\nCall-ID: z\r\nCSeq: 2 OPTIONS\r\n\r\n")
    asyncio.run(run())
    assert len(sent) == 1
    assert names(written(on))[1:] == ["sip.tx_options", "sip.rx_200_options"]


def test_a_damaged_picture_lasts_until_the_next_keyframe(on, clock, monkeypatch):
    monkeypatch.setattr(media, "_trace_ref", (1, 0))
    monkeypatch.setattr(media, "time", clock)
    monkeypatch.setattr(media, "request_keyframe", lambda: True)
    proto = media.RTPVideoProtocol()
    try:
        proto._emit_nal(b"\x67\x42\x00\x1e")
        proto._emit_nal(b"\x67\x42\x00\x1e")   # the same again: no news
        proto._emit_nal(b"\x68\xce")
        proto._emit_nal(b"\x65" + b"x" * 50)
        proto._lost("a packet")
        proto._lost("another")                 # the same hole
        clock.now += 1.5
        proto._emit_nal(b"\x65" + b"x" * 50)
        trace.end((1, 0), "rtp")
    finally:
        proto.ffmpeg_av_sock.close()
    events = written(on)
    assert names(events)[1:] == ["rtp.sps", "rtp.first_pps", "rtp.first_idr", "rtp.video_damaged",
                                 "rtp.video_repair_ms_total"]
    assert events[-1]["meta"]["sum"] == 1500


def test_what_the_phone_says_of_the_sound(on):
    import base64
    key = base64.b64encode(bytes(range(30))).decode()
    bridge = audio.AudioBridge(None, ("192.0.2.1", 5000), key, 16000, lambda pcm: None)
    bridge._ssrc = 0x1234
    block = struct.pack("!IB3sIIII", 0x1234, 0, b"\x00\x00\x05", 0, 160, 0, 0)
    receiver = struct.pack("!BBHI", 0x81, 201, 7, 1) + block
    unknown = struct.pack("!BBHI", 0x80, 202, 1, 1)
    bridge._from_phone(audio.SRTCPContext(key).protect(receiver + unknown), ("192.0.2.1", 5000))
    said = next(e for e in written(on) if e["event"] == "phone_report")
    assert said["meta"] == {"lost_pct": 0, "lost_total": 5, "jitter_ms": 10}
    assert bridge.stats["from_phone"] == 0


def test_the_whole_way_of_the_sound_is_measured(on, monkeypatch):
    """Panel packets in, the voice back out: the real protocol objects, no network."""
    async def run():
        proto = media.RTPAudioProtocol()
        monkeypatch.setattr(media, "audio_proto", proto)
        monkeypatch.setattr(media, "video_proto", None)
        monkeypatch.setattr(media, "_trace_ref", (1, 0))
        monkeypatch.setattr(proto, "send_rtp", lambda payload: None)
        proto.remote_addr, proto.tx_enabled = ("192.0.2.9", 4000), True
        monkeypatch.setattr(media, "_from_the_call", lambda proto, addr: True)
        for i in (0, 1, 2, 4, 5, 6, 7, 8):     # 3 never comes
            proto.datagram_received(packet(i, i * 160, payload=media.ulaw_encode(tone())), ("192.0.2.9", 4000))
        media.send_audio(tone() * 8)           # twice what the queue holds
        task = asyncio.create_task(media._tx_loop())
        await asyncio.sleep(0.15)
        task.cancel()
        media.enable_tx()
        await media.stop_media()
        proto.ffmpeg_av_sock.close()
    asyncio.run(run())
    totals = {e["event"]: e["meta"] for e in written(on)}
    assert totals["panel_audio_total"]["missing"] == 1 and totals["audio_lost_total"]["total"] == 1
    assert totals["panel_sound_total"]["heard"] >= 8 and totals["voice_sent_total"]["heard"] == 4
    assert totals["voice_dropped_ms_total"]["total"] == 80 and totals["voice_pacer_total"]["voice_ms"] == 80
    assert totals["loop_lag_ms_total"]["n"] >= 3 and "first_voice_to_panel" in totals
    assert not trace._metrics


def test_a_second_speaker_in_tx_over_is_counted_by_the_voice_pacer(on, monkeypatch):
    """When speaker A stops (tx_buf empty) while speaker B keeps talking in
    tx_over, the pacer trace must still see speaker B's queued voice."""
    proto = media.RTPAudioProtocol()
    proto.remote_addr, proto.tx_enabled = ("192.0.2.9", 4000), True
    proto.send_rtp = lambda _payload: None
    monkeypatch.setattr(media, "audio_proto", proto)
    monkeypatch.setattr(media, "video_proto", None)
    monkeypatch.setattr(media, "_trace_ref", (1, 0))
    ann, bob = object(), object()

    async def run():
        turns = iter([
            lambda: (media.send_audio(tone(), source=ann), media.send_audio(tone(), source=bob)),
            lambda: (media.send_audio(tone(), source=ann), media.send_audio(tone(), source=bob)),
            lambda: media.send_audio(tone(), source=bob),
            lambda: media.send_audio(tone(), source=bob),
        ])
        real_sleep = asyncio.sleep

        async def tick(_delay):
            await real_sleep(0)
            speak = next(turns, None)
            if speak is None:
                raise asyncio.CancelledError
            speak()

        monkeypatch.setattr(media.asyncio, "sleep", tick)
        await media._tx_loop()
        await media.stop_media()
        proto.ffmpeg_av_sock.close()

    asyncio.run(run())
    totals = {e["event"]: e["meta"] for e in written(on)}
    assert totals["voice_pacer_total"]["voice_ms"] == 80
    assert totals["voice_pacer_total"]["holes"] == 0


def test_a_first_keyframe_ffmpeg_skips_is_not_encoder_delay(on, monkeypatch):
    """Without its SPS the first keyframe cannot be decoded: the output starts from
    the next one, and that wait was read as a delay of every frame of the call.
    Works identically with tracing off and across a 32-bit timestamp wrap."""
    def pkt(seq, ts, nal, marker=False):
        return struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | 96, seq, ts & 0xFFFFFFFF, 0x1234) + nal

    clock = Clock()
    monkeypatch.setattr(tc, "time", clock)
    t = tc.Transcoder(None, None)
    t._feed.close()
    t._feed = SimpleNamespace(sendto=lambda *_a: None)
    for i, nal in enumerate((b"\x65\x88", b"\x41\x9a", b"\x65\x88", b"\x41\x9a")):
        t._send(pkt(i, 9000 + i * 6000, nal))
        clock.now += 0.066
        if i >= 2:                             # 66 ms after the frame it is made of
            t._from_encoder(pkt(i, 777 + (i - 2) * 6000, nal, True), ("127.0.0.1", 1))
    assert [round(d * 1000) for d in t.frame_delays] == [66, 66]
    assert "first_frame_fed" in {e["event"] for e in written(on)}

    # Tracing is now OFF: frame_delays must match, including across a 32-bit wrap.
    assert trace.ON is False
    t2 = tc.Transcoder(None, None)
    t2._feed.close()
    t2._feed = SimpleNamespace(sendto=lambda *_a: None)
    base_ts = 0xFFFF_F000
    for i, nal in enumerate((b"\x65\x88", b"\x41\x9a", b"\x65\x88", b"\x41\x9a")):
        t2._send(pkt(i, base_ts + i * 6000, nal))
        clock.now += 0.066
        if i >= 2:
            t2._from_encoder(pkt(i, 0xFFFF_E000 + (i - 2) * 6000, nal, True), ("127.0.0.1", 1))
    assert [round(d * 1000) for d in t2.frame_delays] == [66, 66]


# ─── the report ──────────────────────────────────────────────────────────────

class Call:
    """A made-up traced view, as the integration would write it."""

    def __init__(self, tmp_path):
        self.path, self.rows = tmp_path / "t.jsonl", []

    def add(self, at, name, view=0, call=1, **meta):
        layer, event = name.split(".")
        self.rows.append({"ts_mono_ms": 5000.0 + at, "ts_wall": 1.0, "call_seq": call, "session_id": view,
                          "layer": layer, "event": event, "meta": meta})
        return self

    def report(self, capsys, *args):
        self.path.write_text("".join(json.dumps(r) + "\n" for r in self.rows) + '{"cut')
        assert report.main([str(self.path), *args]) == 0
        return capsys.readouterr().out


LEVEL = {"blocks": 500, "heard": 200, "clipped": 0, "dbfs_p95": -20}
GOOD_VIDEO = {"packets": 500, "frames": 150, "missing": 0, "elapsed_ms": 10000, "freezes": 0, "freeze_ms": 0,
              "fps": 15, "kbps": 290, "interval_ms_p50": 66, "interval_ms_max": 90, "buffer_ms_p95": 30}
GOOD_AUDIO = {"packets": 500, "missing": 0, "reordered": 4, "elapsed_ms": 10000, "short_ms": 0, "gap_max_ms": 30,
              "ptime_ms": 20, "buffer_ms_p95": 20}
GOOD_PACER = {"voice_ms": 3000, "holes": 0, "hole_ms": 0, "queue_ms_p50": 20, "queue_ms_p95": 40}


@pytest.fixture
def view(tmp_path):
    """A quick view: the picture on the phone 1.2 s after the tap."""
    c = Call(tmp_path)
    c.add(0, "homekit.start", 1, width=640, height=480, fps=15, kbps=299, ptime_ms=20)
    c.add(2, "call.outgoing").add(4, "sip.tx_invite").add(900, "sip.rx_200_invite").add(905, "sip.tx_ack")
    c.add(910, "call.connected").add(1000, "rtp.panel_video_first").add(1010, "rtp.first_idr")
    c.add(1100, "encoder_1.first_keyframe").add(1200, "video.to_phone_first", 1)
    return c


def good_media(c, *, video=None, sound=None, pacer=None, talk=True):
    c.add(9000, "rtp.panel_video_total", **GOOD_VIDEO).add(9000, "video.to_phone_total", 1, **GOOD_VIDEO | (video or {}))
    c.add(9000, "rtp.panel_audio_total", **GOOD_AUDIO).add(9000, "audio.to_phone_total", 1, **GOOD_AUDIO | (sound or {}))
    c.add(9000, "audio.encode_total", 1, ms_p50=40, ms_p95=60).add(9000, "rtp.panel_sound_total", **LEVEL)
    c.add(9000, "encoder_1.stop", frame_delay_ms_p50=3, packets_out=400, cpu_ms=500)
    if talk:
        c.add(9000, "talk.from_phone_total", 1, **GOOD_AUDIO).add(9000, "talk.decode_ms_total", 1, p50=4)
        c.add(9000, "rtp.voice_sent_total", **LEVEL)
        if pacer is not False:
            c.add(9000, "rtp.voice_pacer_total", **GOOD_PACER | (pacer or {}))
    return c


def row(out):
    """The verdicts of the summary table: video, hearing, talking."""
    line = next(x for x in out.splitlines() if x.startswith("   1  "))
    return line.replace("not tested", "untested").split()[-3:]


class TestReport:
    def test_a_good_call(self, view, capsys):
        for layer in ("video", "audio"):
            view.add(8000, f"{layer}.phone_report", 1, lost_total=1, jitter_ms=4, rtt_ms=12)
        good_media(view).add(9001, "rtp.echo", lag_ms=420, match=0.8)
        view.add(9002, "rtp.loop_lag_ms_total", p50=0.2, p95=1, max=4)
        view.add(9003, "ffmpeg_transcode.concealed_total", total=3).add(9004, "homekit.close", 1, audio_cpu_ms=90)
        out = view.report(capsys)
        assert row(out) == ["good", "good", "good"]
        assert "first picture on the phone (view 1): 1200 ms" in out and "after 420 ms" in out
        assert "round trip 12 ms" in out and "ffmpeg_transcode concealed 3" in out

    def test_the_gaps_of_a_way_add_up_and_say_who_we_waited_for(self, view, capsys):
        out = good_media(view).report(capsys, "--no-timeline")
        assert "Cloud/Panel/Network 1001 ms, FFmpeg 90 ms, Code/Python 109 ms" .split(", ")[0] in out
        assert "+ms" not in out

    def test_fast_but_the_visitor_cannot_hear_us_is_not_a_good_call(self, view, capsys):
        assert row(good_media(view, pacer=False).report(capsys)) == ["good", "good", "POOR"]

    def test_fast_but_the_picture_freezes_and_the_sound_breaks_up(self, view, capsys):
        out = good_media(view, video={"freezes": 4, "freeze_ms": 3000}, sound={"short_ms": 900},
                         pacer={"holes": 20, "hole_ms": 600}).report(capsys)
        assert row(out) == ["POOR", "POOR", "POOR"]

    def test_a_picture_the_phone_had_to_ask_for_again(self, view, capsys):
        view.add(3000, "video.keyframe_request", 1)
        assert row(good_media(view).report(capsys))[0] == "fair"

    def test_what_nobody_tried_is_not_good(self, view, capsys):
        assert row(good_media(view, talk=False).report(capsys)) == ["good", "good", "untested"]

    def test_a_clipped_voice_and_a_silent_street(self, view, capsys):
        good_media(view)
        view.add(9500, "rtp.voice_sent_total", **LEVEL | {"clipped": 100})
        view.add(9500, "rtp.panel_sound_total", **LEVEL | {"heard": 0})
        out = view.report(capsys)
        assert row(out)[2] == "fair" and "nobody spoke" in out

    def test_a_ring_nobody_answered_and_the_events_of_no_call(self, tmp_path, capsys):
        c = Call(tmp_path).add(0, "sip.tcp_connected", call=0, ms=20)
        c.add(10, "call.incoming").add(300, "rtp.panel_video_first").add(420, "grabber.jpeg", bytes=9000)
        out = c.report(capsys)
        assert "ring, not answered" in out and "ring to its photo: 410 ms" in out
        assert "Outside the calls" in out and row(out) == ["untested"] * 3

    def test_one_call_only(self, view, capsys):
        view.add(20000, "call.incoming", call=2)
        assert "Call 2" not in view.report(capsys, "--call", "1")

    def test_a_file_without_events_or_missing(self, tmp_path, capsys):
        (tmp_path / "empty").write_text("")
        assert report.main([str(tmp_path / "empty")]) == 1
        assert report.main([str(tmp_path / "nothing")]) == 2

    def test_handed_over_view_is_reported_and_ignores_post_hold_stats(self, tmp_path, capsys):
        c = Call(tmp_path)
        # Call 1: away view, held on panel BYE, with a stale post-hold audio _stats
        # flush (as older traces emitted) that must not taint Call 1's hearing verdict.
        c.add(0, "call.incoming", call=1)
        c.add(100, "homekit.start", view=4, call=1, width=640, height=360, fps=30, kbps=132, ptime_ms=60)
        c.add(120, "video.to_phone_first", view=4, call=1)
        c.add(250, "audio.to_phone_first", view=4, call=1)
        c.add(2000, "audio.to_phone_stats", view=4, call=1, **GOOD_AUDIO | {"ptime_ms": 60, "short_ms": 0})
        c.add(3000, "homekit.view_held", view=4, call=1)
        c.add(3500, "audio.to_phone_stats", view=4, call=1, **GOOD_AUDIO | {"ptime_ms": 60, "short_ms": 180})
        c.add(3000, "rtp.panel_audio_total", call=1, **GOOD_AUDIO)
        c.add(3000, "rtp.panel_video_total", call=1, **GOOD_VIDEO)
        c.add(3000, "video.to_phone_total", view=4, call=1, **GOOD_VIDEO)

        # Call 2: visitor rings again and view 4 is handed over (no new homekit.start).
        c.add(4500, "call.incoming", call=2)
        c.add(4510, "homekit.view_handed_over", view=4, call=2)
        c.add(4512, "audio.tap_attached", view=4, call=2)
        c.add(4570, "audio.to_phone_first", view=4, call=2)
        c.add(5500, "rtp.panel_video_first", call=2)
        c.add(5550, "video.switch_source", view=4, call=2)
        c.add(5555, "video.to_phone_first", view=4, call=2)
        c.add(9500, "rtp.panel_video_total", call=2, **GOOD_VIDEO)
        c.add(9500, "video.to_phone_total", view=4, call=2, **GOOD_VIDEO)
        c.add(9500, "rtp.panel_audio_total", call=2, **GOOD_AUDIO)
        c.add(9500, "audio.to_phone_total", view=4, call=2, **GOOD_AUDIO | {"ptime_ms": 60})
        c.add(9500, "audio.encode_total", view=4, call=2, ms_p50=25, ms_p95=40)
        c.add(9500, "rtp.panel_sound_total", call=2, **LEVEL)
        c.add(9500, "encoder_1.stop", call=2, frame_delay_ms_p50=2, packets_out=150, cpu_ms=100)

        # Call 3: handed-over view whose original homekit.start is not in the file.
        c.add(12000, "call.incoming", call=3)
        c.add(12010, "homekit.view_handed_over", view=9, call=3)
        c.add(12050, "video.to_phone_first", view=9, call=3)
        c.add(14000, "video.to_phone_total", view=9, call=3, **GOOD_VIDEO)

        out = c.report(capsys, "--no-timeline")
        assert "view 4: away (home hub), handed over, 640x360@30, 132 kbit/s, 60 ms packets" in out
        assert "view 9: handed over" in out
        assert "first picture on the phone (view 4): 1045 ms" in out
        assert "first street sound on the phone (view 4): 60 ms" in out
        lines = {x.split()[0]: x for x in out.splitlines() if x[:4].strip().isdigit()}
        assert lines["1"].replace("not tested", "untested").split()[-3:] == ["good", "good", "untested"]
        assert "away" in lines["2"] and lines["2"].replace("not tested", "untested").split()[-3:] == [
            "good", "good", "untested",
        ]
        assert "handed" in lines["3"]

    def test_panel_freeze_is_separated_from_added_freeze(self, view, capsys):
        """A short answered ring (3 s view) carrying one unavoidable 500 ms
        40517 resolution-switch pause must not grade POOR when our stack added
        only 5 ms on top of the panel's pause over a 12 s ring+call."""
        view.add(9000, "rtp.panel_video_total", **GOOD_VIDEO | {
            "elapsed_ms": 12000, "freezes": 1, "freeze_ms": 500, "interval_ms_max": 500,
        })
        view.add(9000, "video.to_phone_total", 1, **GOOD_VIDEO | {
            "elapsed_ms": 3000, "freezes": 1, "freeze_ms": 505, "interval_ms_max": 505,
        })
        view.add(9000, "rtp.panel_audio_total", **GOOD_AUDIO)
        view.add(9000, "audio.to_phone_total", 1, **GOOD_AUDIO)
        out = view.report(capsys, "--no-timeline")
        assert row(out)[0] == "fair"
        assert "picture standing still (added here):" in out
        assert "added 5 ms on top of 500 ms from panel/cloud" in out
        assert "picture standing still (panel, cloud):" in out


def test_paused_ref_drops_hold_period_noise(on):
    """Events and media metrics tagged with trace.PAUSED (held view between two
    rings) are dropped cleanly without polluting the ended call or call 0."""
    trace.event("audio", "noise", trace.PAUSED, x=1)
    trace.once("talk", "first_sound", trace.PAUSED)
    trace.sample("talk", "decode_ms", 5.0, trace.PAUSED)
    trace.count("talk", "pauses_skipped", 1, trace.PAUSED)
    trace.rtp("audio", "to_phone", packet(1, 0), 48000, trace.PAUSED)
    trace.pacer("rtp", "voice_pacer", 320, trace.PAUSED)
    trace.path("audio", "encode", 160, trace.PAUSED)
    trace.level("talk", "voice", tone(), trace.PAUSED)
    trace.end(trace.PAUSED, "audio")
    trace.echo(trace.PAUSED, "rtp", "voice_sent", "panel_sound")
    assert trace.PAUSED not in trace._metrics
    assert names(written(on)) == ["trace.start"]


def test_sound_sent_before_the_encoder_listens_does_not_count(on, monkeypatch):
    """ffmpeg never got it: counted, every delay after it was too long by the
    time ffmpeg took to start."""
    listens = iter([False, True])
    monkeypatch.setattr(hkm, "port_bound", lambda port: next(listens))
    tap = hkm.AudioTap()
    tap.trace_ref = (1, 1)
    for i in range(3):
        tap._emit(b"\xff" * 160, 160 * i, 1.0 + i)
    path = trace._metrics[1, 1]["audio", "encode"]
    assert path._first_in == 160 and len(path._fed) == 2
    tap.close()
    events = written(on)
    assert names(events).count("audio.encoder_listens") == 1
    closed = events[-1]
    assert closed["event"] == "tap_closed" and closed["meta"] == {"filled": 0, "late": 0}


def test_configure_does_not_look_for_the_temp_folder(monkeypatch):
    """It runs on the event loop, and gettempdir() tries the folder by writing to it."""
    monkeypatch.setattr(trace.tempfile, "gettempdir", lambda: pytest.fail("disk access in configure()"))
    trace.configure(None)
    assert trace.refresh() is False


def test_the_events_go_to_the_temp_folder_by_default(monkeypatch, tmp_path):
    monkeypatch.setattr(trace.tempfile, "gettempdir", lambda: str(tmp_path))
    (tmp_path / trace.TOGGLE_NAME).touch()
    trace.configure(str(tmp_path / trace.TOGGLE_NAME))
    try:
        assert trace.refresh() is True and (tmp_path / trace.FILE_NAME).exists()
        writer = trace._writer
    finally:
        trace.close()
        trace.configure(None)
    writer.join(5)
