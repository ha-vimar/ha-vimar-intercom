"""The HomeKit video doorbell audio bridge, with real UDP sockets and SRTP.

Home Assistant's bridge opened the audio port only to transmit. What the phone
sent (the answering person's voice) reached a socket that nobody read. The
courier on 23 September could be heard, but he heard nothing. These tests check
that both directions really pass, and that only the right packets pass.
"""
import asyncio
import base64
import functools
import os
import socket
import struct
import time
import types

import pytest
from harness.homekit import FakeVoiceFfmpeg  # noqa: E402

from custom_components.vimar_intercom import homekit_audio as audio
from custom_components.vimar_intercom import srtp

KEY = base64.b64encode(bytes(range(30))).decode()


def rtp(seq: int, ts: int, pt: int = 110, payload: bytes = b"\x01" * 40,
        ssrc: int = 0x1234, marker: bool = False) -> bytes:
    return (bytes([0x80, (0x80 if marker else 0) | pt]) + struct.pack("!HII", seq, ts, ssrc)
            + payload)


class TestClockConversion:
    """ffmpeg stamps Opus at 48 kHz, HomeKit wants the negotiated rate."""

    def test_to_the_phone_48k_becomes_16k(self):
        out = audio.TimestampScaler(16000, 48000)(rtp(1, 48000))
        assert struct.unpack_from("!I", out, 4)[0] == 16000

    def test_from_the_phone_16k_becomes_48k(self):
        out = audio.TimestampScaler(48000, 16000)(rtp(1, 16000))
        assert struct.unpack_from("!I", out, 4)[0] == 48000

    def test_the_rest_of_the_packet_is_untouched(self):
        pkt = rtp(7, 960, payload=b"voce")
        out = audio.TimestampScaler(16000, 48000)(pkt)
        assert out[:4] == pkt[:4] and out[8:] == pkt[8:]

    def test_the_clock_stays_continuous_across_the_32_bit_wrap(self):
        """``ts * num // den`` on its own jumped when the input wrapped: from
        about 1.4e9 back to 0, as if the phone had skipped a day of audio."""
        for num, den in ((16000, 48000), (48000, 16000), (24000, 48000)):
            scale = audio.TimestampScaler(num, den)
            step = 960 if den == 48000 else 320
            start = (1 << 32) - 3 * step
            outs = [struct.unpack_from("!I", scale(rtp(n, (start + n * step) & 0xFFFFFFFF)), 4)[0]
                    for n in range(7)]
            deltas = {(b - a) & 0xFFFFFFFF for a, b in zip(outs, outs[1:], strict=False)}
            assert deltas == {step * num // den}, (num, den, outs)

    def test_a_reordered_packet_is_not_thrown_a_day_ahead(self):
        scale = audio.TimestampScaler(16000, 48000)
        first = struct.unpack_from("!I", scale(rtp(2, 96000)), 4)[0]
        older = struct.unpack_from("!I", scale(rtp(1, 95040)), 4)[0]
        assert (first - older) & 0xFFFFFFFF == 320

    def test_payload_type_changes_but_the_marker_stays(self):
        out = audio.set_payload_type(bytearray(rtp(1, 0, pt=101, marker=True)), 110)
        assert out[1] == 0x80 | 110

    def test_rtcp_is_recognised(self):
        assert audio.is_rtcp(bytes([0x81, 200]) + bytes(10))   # SR
        assert audio.is_rtcp(bytes([0x81, 201]) + bytes(10))   # RR
        assert audio.is_rtcp(bytes([0x81, 207]) + bytes(10))   # RFC 3611 XR (iOS)
        assert audio.is_rtcp(bytes([0x80, 192]) + bytes(10))   # RFC 5761 lower bound
        assert audio.is_rtcp(bytes([0x80, 223]) + bytes(10))   # RFC 5761 upper bound
        assert not audio.is_rtcp(rtp(1, 0, pt=0))
        assert not audio.is_rtcp(rtp(1, 0, pt=0, marker=True))
        assert not audio.is_rtcp(rtp(1, 0, pt=96, marker=True))
        assert not audio.is_rtcp(rtp(1, 0, pt=110))
        assert not audio.is_rtcp(rtp(1, 0, pt=110, marker=True))


@pytest.fixture
def bridge_rig(monkeypatch):
    """A real bridge, with the phone and the decoder played by sockets."""
    # The voice decoder is an ffmpeg. Here a socket listening on its port
    # replaces it, to see what reaches it. It "starts" as soon as asked, and
    # then receives what was held back.
    starts = []

    async def fake_decoder(self):
        starts.append(1)
        self._talk_ready = True
        while self._talk_pending:
            self._talk_tr.sendto(self._talk_pending.popleft(), ("127.0.0.1", self._talk_port))
        self._talk_starting = False
    monkeypatch.setattr(audio.AudioBridge, "_start_talk_decoder", fake_decoder)

    loop = asyncio.new_event_loop()
    phone = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    phone.bind(("127.0.0.1", 0))
    phone.settimeout(2)
    ours = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ours.bind(("127.0.0.1", 0))
    ours.setblocking(False)
    pcm: list[bytes] = []
    bridge = audio.AudioBridge(ours, phone.getsockname(), KEY, 16000, pcm.append)
    loop.run_until_complete(bridge.start())
    talk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    talk.bind(("127.0.0.1", 0))
    talk.settimeout(2)
    bridge._talk_port = talk.getsockname()[1]   # the decoder's port, here ours

    def pump(seconds: float = 0.1):
        loop.run_until_complete(asyncio.sleep(seconds))

    bridge._test_starts = starts
    yield loop, bridge, phone, ours.getsockname(), talk, pump
    loop.run_until_complete(bridge.stop())
    for s in (phone, talk):
        s.close()
    loop.close()


class TestToThePhone:
    def test_arrives_encrypted_with_the_negotiated_clock(self, bridge_rig):
        loop, bridge, phone, _ours, _talk, pump = bridge_rig
        enc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        enc.sendto(rtp(1, 48000 * 2, payload=b"strada"), ("127.0.0.1", bridge.encoder_port))
        pump()
        data, _ = phone.recvfrom(2048)
        plain = srtp.SRTPContext(KEY).unprotect(data)
        assert plain is not None, "the phone must be able to decrypt it"
        assert struct.unpack_from("!I", plain, 4)[0] == 16000 * 2
        assert plain.endswith(b"strada")
        enc.close()

    def test_the_first_audio_to_the_phone_is_reported_once(self, bridge_rig):
        """The view's timeline marks when the street becomes audible."""
        loop, bridge, phone, _ours, _talk, pump = bridge_rig
        seen = []
        bridge.on_first_audio = lambda: seen.append(bridge.stats["to_phone"])
        enc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for seq in range(3):
            enc.sendto(rtp(seq, seq * 960), ("127.0.0.1", bridge.encoder_port))
        pump()
        assert bridge.stats["to_phone"] == 3
        assert seen == [0], "once, as the first packet leaves"
        enc.close()

    def test_only_our_encoder_may_feed_it(self, bridge_rig):
        loop, bridge, phone, _ours, _talk, pump = bridge_rig
        first = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        intruder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        first.sendto(rtp(1, 0), ("127.0.0.1", bridge.encoder_port))
        pump()
        intruder.sendto(rtp(2, 960), ("127.0.0.1", bridge.encoder_port))
        pump()
        assert bridge.stats["to_phone"] == 1
        first.close()
        intruder.close()

    def test_sender_report_goes_out_with_first_audio_and_tracks_phone_clock(self, bridge_rig):
        """Audio RTCP SRs give iOS / HomeHub the NTP↔RTP mapping needed to
        lip-sync street audio with DirectVideo's SRs."""
        loop, bridge, phone, _ours, _talk, pump = bridge_rig
        enc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        enc.sendto(rtp(1, 48000 * 3, payload=b"strada", ssrc=0xCAFE),
                   ("127.0.0.1", bridge.encoder_port))
        pump()
        first_pkt, _ = phone.recvfrom(2048)
        second_pkt, _ = phone.recvfrom(2048)
        assert not audio.is_rtcp(first_pkt), "RTP packet leaves before its SR"
        assert audio.is_rtcp(second_pkt)
        sr = srtp.SRTCPContext(KEY).unprotect(second_pkt)
        assert sr is not None and sr[1] == 200
        sr_ssrc, ntp_sec, _ntp_frac, sr_rtp_ts, pkt_cnt, oct_cnt = struct.unpack_from("!IIIIII", sr, 4)
        assert sr_ssrc == 0xCAFE
        assert ntp_sec > audio._NTP_EPOCH
        assert abs(audio._signed32(sr_rtp_ts - 16000 * 3)) < 16000
        assert pkt_cnt == 1 and oct_cnt == len(b"strada")
        assert bridge.stats["sr_sent"] == 1
        enc.close()

    def test_sender_report_repeats_periodically(self, bridge_rig, monkeypatch):
        loop, bridge, phone, _ours, _talk, pump = bridge_rig
        monkeypatch.setattr(audio, "SR_INTERVAL", 0.04)
        enc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        enc.sendto(rtp(1, 48000, payload=b"voce"), ("127.0.0.1", bridge.encoder_port))
        pump(0.15)
        assert bridge.stats["sr_sent"] >= 3
        enc.close()

    def test_rtp_payload_len_skips_csrc_extension_and_padding(self):
        # 12B hdr + 4B CSRC + 8B ext (1 word) + 5B payload + 3B padding = 32B
        hdr = bytes([0xB1, 110]) + struct.pack("!HII", 1, 0, 1)
        csrc = b"\x00\x00\x00\x01"
        ext = b"\xbe\xde\x00\x01" + b"\x11\x22\x33\x44"
        pkt = hdr + csrc + ext + b"abcde" + b"\x00\x00\x03"
        assert audio._rtp_payload_len(pkt) == 5
        assert audio._rtp_payload_len(b"short") == 0


class TestFromThePhone:
    """The direction that Home Assistant's bridge lacked entirely."""

    def test_the_voice_is_decrypted_and_handed_to_the_decoder(self, bridge_rig):
        loop, bridge, phone, ours, talk, pump = bridge_rig
        voice = srtp.SRTPContext(KEY).protect(rtp(5, 16000, pt=101, payload=b"pronto"))
        phone.sendto(voice, ours)
        pump()
        data, _ = talk.recvfrom(2048)
        assert data[1] & 0x7F == audio.TALK_PT
        assert struct.unpack_from("!I", data, 4)[0] == 48000
        assert data.endswith(b"pronto")
        assert bridge.stats["from_phone"] == 1

    def test_a_wrong_key_is_counted_not_forwarded(self, bridge_rig):
        loop, bridge, phone, ours, talk, pump = bridge_rig
        other = base64.b64encode(os.urandom(30)).decode()
        phone.sendto(srtp.SRTPContext(other).protect(rtp(5, 0)), ours)
        pump()
        assert bridge.stats["auth_fail"] == 1
        assert bridge.stats["from_phone"] == 0

    def test_rtcp_from_the_phone_is_not_voice(self, bridge_rig):
        loop, bridge, phone, ours, talk, pump = bridge_rig
        phone.sendto(bytes([0x81, 201, 0, 7]) + bytes(40), ours)
        pump()
        assert bridge.stats["from_phone"] == 0 and bridge.stats["auth_fail"] == 0

    def test_only_the_phone_may_speak(self, bridge_rig):
        """Another address must not be able to talk to the intercom."""
        loop, bridge, phone, ours, talk, pump = bridge_rig
        bridge._phone_addr = ("192.0.2.1", bridge._phone_addr[1])
        phone.sendto(srtp.SRTPContext(KEY).protect(rtp(5, 0)), ours)
        pump()
        assert bridge.stats["from_phone"] == 0


class TestVoiceToTheIntercom:
    def test_pcm_goes_out_in_20ms_frames(self):
        """The intercom wants 160-sample packets, so the PCM is split that way."""
        frames: list[bytes] = []

        class FakeStdout:
            def __init__(self, chunks):
                self._chunks = list(chunks)

            async def read(self, _n):
                return self._chunks.pop(0) if self._chunks else b""

        class FakeProc:
            stdout = FakeStdout([b"\x00" * 500, b"\x00" * 460])

        bridge = audio.AudioBridge.__new__(audio.AudioBridge)
        bridge._talk_proc = FakeProc()
        bridge._on_pcm = frames.append
        bridge._on_first_voice, bridge._voice_fired, bridge._loud_ms = None, False, 0
        bridge.stats = {"pcm_frames": 0}
        asyncio.run(bridge._pump_pcm())
        assert [len(f) for f in frames] == [320, 320, 320]
        assert bridge.stats["pcm_frames"] == 3


class TestTheVoiceDecoderComesAndGoes:
    """ffmpeg reading RTP exits on its own after ten seconds without packets.

    On 26 September: you opened the view, waited a while, pressed "Talk", and
    the street heard nothing for the rest of the view, because the decoder had
    already exited. Now it starts with the first voice packet and restarts when
    needed, without losing the start.
    """

    def test_nothing_starts_until_someone_speaks(self, bridge_rig):
        loop, bridge, phone, ours, talk, pump = bridge_rig
        pump()
        assert bridge._test_starts == []

    def test_the_first_words_are_held_not_lost(self, bridge_rig):
        loop, bridge, phone, ours, talk, pump = bridge_rig
        ctx = srtp.SRTPContext(KEY)
        for n in range(3):
            phone.sendto(ctx.protect(rtp(10 + n, 320 * n, payload=bytes([n]) * 20)), ours)
        pump()
        got = [talk.recvfrom(2048)[0][-1] for _ in range(3)]
        assert got == [0, 1, 2], "all three, in order"
        assert len(bridge._test_starts) == 1, "a single start"

    def test_after_it_quits_the_next_voice_restarts_it(self, bridge_rig):
        loop, bridge, phone, ours, talk, pump = bridge_rig
        ctx = srtp.SRTPContext(KEY)
        phone.sendto(ctx.protect(rtp(1, 0)), ours)
        pump()
        talk.recvfrom(2048)
        bridge._talk_ready = False          # exited after the silence
        bridge._talk_proc = None
        phone.sendto(ctx.protect(rtp(2, 320, payload=b"ancora")), ours)
        pump()
        assert talk.recvfrom(2048)[0].endswith(b"ancora")
        assert len(bridge._test_starts) == 2

    def test_silence_keepalive_keeps_decoder_warm_and_reanchors_next_talk(self, bridge_rig, monkeypatch):
        """Between Talk presses (>10 s silence), periodic Opus silence keepalives
        keep ffmpeg alive, and the next phone packet re-anchors its sequence and
        timestamp cleanly without colliding with keepalive packets."""
        loop, bridge, phone, ours, talk, pump = bridge_rig
        ctx = srtp.SRTPContext(KEY)
        phone.sendto(ctx.protect(rtp(10, 16000, payload=b"ciao", ssrc=0xAAAA)), ours)
        pump()
        first, _ = talk.recvfrom(2048)
        seq0, ts0, ssrc0 = struct.unpack_from("!HII", first, 2)
        assert seq0 == 10 and ts0 == 48000 and ssrc0 == 0xAAAA

        # Simulate a pause and run the keepalive loop with a short interval.
        monkeypatch.setattr(audio, "TALK_KEEPALIVE_S", 0.03)
        fake_proc = types.SimpleNamespace(returncode=0)
        bridge._talk_proc = fake_proc
        bridge._talk_last_at = time.monotonic() - 1.0
        async def start_ka():
            bridge._track(bridge._keep_talk_alive(fake_proc))
        loop.run_until_complete(start_ka())
        pump(0.08)
        ka, _ = talk.recvfrom(2048)
        ka_seq, ka_ts, ka_ssrc = struct.unpack_from("!HII", ka, 2)
        assert ka[12:] == audio._OPUS_SILENCE
        assert ka_ssrc == 0xAAAA and ka_seq == 11 and ka_ts > ts0
        # Drain any additional keepalives sent during pump(0.08).
        talk.settimeout(0.02)
        last_ka_seq, last_ka_ts = ka_seq, ka_ts
        while True:
            try:
                more, _ = talk.recvfrom(2048)
                last_ka_seq, last_ka_ts = struct.unpack_from("!HI", more, 2)
            except OSError:
                break
        talk.settimeout(2)
        bridge._talk_proc = None  # stop keepalive loop before resuming Talk

        # Phone resumes Talk with seq=11 (would collide with keepalive seq 11!)
        # and a timestamp older than the keepalive's timestamp, even with a new SSRC.
        phone.sendto(ctx.protect(rtp(11, 16320, payload=b"eccomi", ssrc=0xBBBB)), ours)
        pump()
        resumed, _ = talk.recvfrom(2048)
        r_seq, r_ts, r_ssrc = struct.unpack_from("!HII", resumed, 2)
        assert resumed.endswith(b"eccomi")
        assert r_ssrc == 0xAAAA, "decoder SSRC stays sticky across phone SSRC change"
        assert r_seq == (last_ka_seq + 1) & 0xFFFF, "never collides with keepalive seq"
        assert audio._signed32(r_ts - last_ka_ts) >= 960, "strictly monotonic past keepalive ts"

    def test_keepalive_is_noop_before_voice_arrives(self, bridge_rig):
        _loop, bridge, _phone, _ours, _talk, _pump = bridge_rig
        assert bridge._send_talk_keepalive() is False


class TestABrokenVoiceDecoder:
    """ffmpeg that fails to start, or exits at once, was relaunched on every
    voice packet (fifty times a second) and an exception from the launch was
    never retrieved."""

    def _talk(self, monkeypatch, spawn):
        monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(audio, "TALK_RELAUNCH_S", 0.05)
        loop = asyncio.new_event_loop()
        ours = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        ours.bind(("127.0.0.1", 0))
        ours.setblocking(False)
        bridge = audio.AudioBridge(ours, ("127.0.0.1", 9), KEY, 16000, lambda _pcm: None)
        loop.run_until_complete(bridge.start())

        async def voice_for(seconds, until=None):
            end = loop.time() + seconds
            n = 0
            while loop.time() < end and not (until and until()):
                bridge._deliver_voice(rtp(n, n * 960))
                n += 1
                await asyncio.sleep(0.02)
        return loop, bridge, voice_for

    def test_it_is_retried_at_most_once_per_interval_then_given_up(self, monkeypatch, caplog):
        launches = []

        async def spawn(*args, **_kw):
            launches.append(args)
            return FakeVoiceFfmpeg()

        loop, bridge, voice_for = self._talk(monkeypatch, spawn)
        started, launch = [], bridge._launch_talk_decoder

        async def timed_launch():
            started.append(loop.time())
            return await launch()

        bridge._launch_talk_decoder = timed_launch
        try:
            # A loaded machine launches later than the clock says (0.12 s once
            # gave no launch at all): wait for the failures, not the clock.
            loop.run_until_complete(voice_for(
                10, until=lambda: bridge._talk_failures >= audio.TALK_MAX_FAILURES))
            # One launch per 0.05 s, not one per voice packet (every 0.02 s).
            # 0.03 leaves room for the Windows clock's 15 ms steps.
            gaps = [b - a for a, b in zip(started, started[1:], strict=False)]
            assert gaps and min(gaps) >= 0.03, gaps
            loop.run_until_complete(voice_for(0.3))
            assert len(launches) == audio.TALK_MAX_FAILURES, "then it stops trying"
            assert "failed to start" in caplog.text
            assert len(bridge._tasks) <= 2, "finished tasks are not kept"
        finally:
            loop.run_until_complete(bridge.stop())
            loop.close()

    def test_an_exception_from_the_launch_is_handled(self, monkeypatch):
        async def spawn(*_a, **_kw):
            raise FileNotFoundError("ffmpeg")

        loop, bridge, voice_for = self._talk(monkeypatch, spawn)
        errors = []
        loop.set_exception_handler(lambda _loop, ctx: errors.append(ctx))
        try:
            loop.run_until_complete(voice_for(
                10, until=lambda: bridge._talk_failures >= audio.TALK_MAX_FAILURES))
            assert bridge._talk_failures == audio.TALK_MAX_FAILURES
        finally:
            loop.run_until_complete(bridge.stop())
            loop.close()
        assert errors == []

    def test_the_decoder_listens_on_loopback_only_from_a_private_sdp(self, monkeypatch, assert_private_mode):
        """ffmpeg 8.1 bound the RTCP port of an SDP input on 0.0.0.0."""
        launches = []
        held = {}

        async def spawn(*args, **_kw):
            path = args[args.index("-i") + 1]
            with open(path) as f:
                # The port the bridge will send the voice to, for THIS launch: the
                # fake exits at once, and a relaunch may already have picked the
                # next port by the time the test looks.
                launches.append((args, f.read(), os.stat(path).st_mode & 0o777,
                                 held["bridge"]._talk_port))
            return FakeVoiceFfmpeg()

        loop, bridge, voice_for = self._talk(monkeypatch, spawn)
        held["bridge"] = bridge
        try:
            loop.run_until_complete(voice_for(10, until=lambda: bool(launches)))
            args, sdp, mode, port = launches[-1]
            i = args.index("-i")
            assert args[i - 2:i] == ("-localaddr", "127.0.0.1")
            path = args[i + 1]
            assert path != f"/tmp/vimar_intercom_talk_{port}.sdp", "not guessable"
            assert_private_mode(mode)
            assert f"m=audio {port} " in sdp
        finally:
            loop.run_until_complete(bridge.stop())
            loop.close()
        assert not os.path.exists(path), "the SDP goes with the bridge"


class TestReplayedVoice:
    """SRTP from the phone had no replay protection: one captured voice packet,
    sent again, was decoded and played to the street every time."""

    def test_a_packet_sent_twice_reaches_the_intercom_once(self, bridge_rig):
        loop, bridge, phone, ours, talk, pump = bridge_rig
        voice = srtp.SRTPContext(KEY).protect(rtp(5, 16000, payload=b"pronto"))
        phone.sendto(voice, ours)
        phone.sendto(voice, ours)
        pump()
        assert bridge.stats["from_phone"] == 1 and bridge.stats["replayed"] == 1
        talk.recvfrom(2048)
        talk.settimeout(0.1)
        with pytest.raises(socket.timeout):
            talk.recvfrom(2048)


class TestStopping:
    def test_a_decoder_already_gone_does_not_break_the_stop(self):
        class Gone:
            returncode = None

            def kill(self):
                raise ProcessLookupError

            async def wait(self):
                return 0

        async def scenario():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 16000, lambda _p: None)
            await bridge.start()
            bridge._talk_proc = Gone()
            await bridge.stop()

        asyncio.run(scenario())

    def test_a_stop_during_the_sdp_write_leaves_no_file(self, monkeypatch, tmp_path):
        """stop() cancels the decoder's start while the executor writes its
        SDP: the name was never assigned, and the file stayed in /tmp."""
        import threading
        release = threading.Event()
        written = []
        real = audio.write_sdp

        def slow_write(prefix, text):
            release.wait(2)
            path = real(prefix, text)
            written.append(path)
            return path

        monkeypatch.setattr(audio, "write_sdp", slow_write)

        async def scenario():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 16000, lambda _p: None)
            await bridge.start()
            bridge._deliver_voice(rtp(1, 0))
            await asyncio.sleep(0.05)               # the write is under way
            await bridge.stop()
            release.set()
            for _ in range(100):
                if written and not os.path.exists(written[0]):
                    break
                await asyncio.sleep(0.01)

        asyncio.run(scenario())
        assert written and not os.path.exists(written[0])



class TestFirstVoice:
    """Answering on Talk needs real speech, not silence or a stray mic click,
    but must tolerate natural consonant dips and conversational iPhone levels
    (the old VOICE_RMS=800 + instant-reset rule answered 0 of 33 field rings)."""

    @staticmethod
    def bridge(fired):
        b = audio.AudioBridge.__new__(audio.AudioBridge)
        b._on_first_voice = lambda: fired.append(True)
        b._voice_fired, b._loud_ms, b._quiet_ms = False, 0, 0
        return b

    @staticmethod
    def frame(amplitude):
        import struct as _s
        return _s.pack("<160h", *([amplitude, -amplitude] * 80))

    def test_silence_from_the_phone_never_answers(self):
        fired = []
        b = self.bridge(fired)
        for _ in range(100):                      # 2 s of digital silence
            b._note_voice(self.frame(0))
        for _ in range(100):                      # 2 s of room noise
            b._note_voice(self.frame(200))
        assert fired == []

    def test_talk_can_answer_the_same_visitors_second_ring(self):
        """The view moves on to it. Talk had already fired on the first."""
        fired = []
        b = self.bridge(fired)
        b._pre_answer_buf = audio.deque([b"old"])
        for _ in range(20):
            b._note_voice(self.frame(5000))
        assert fired == [True]
        b.new_ring()
        assert not b._pre_answer_buf, "nothing said to the first call reaches the second"
        b._note_voice(self.frame(5000))
        assert fired == [True], "one loud frame is still not speech"
        for _ in range(20):
            b._note_voice(self.frame(5000))
        assert fired == [True, True]

    def test_a_short_blip_followed_by_a_pause_does_not_answer(self):
        fired = []
        b = self.bridge(fired)
        n = audio.HOMEKIT_VOICE_ANSWER_MS // audio.PCM_FRAME_MS - 1
        pause = audio.HOMEKIT_VOICE_GAP_MS // audio.PCM_FRAME_MS + 1
        for _ in range(n):
            b._note_voice(self.frame(5000))
        for _ in range(pause):                    # real pause (>60 ms): count resets
            b._note_voice(self.frame(0))
        for _ in range(n):
            b._note_voice(self.frame(5000))
        assert fired == []

    def test_natural_speech_with_consonant_dips_and_normal_volume_answers(self):
        """Saying 'Pronto?' at conversational iPhone AGC levels (~RMS 500-700)
        has 20-40 ms stop-consonant closures: it must bridge them and answer."""
        fired = []
        b = self.bridge(fired)
        # First syllable (60 ms @ RMS 550), 40 ms /t/ closure (RMS 0), second syllable (60 ms @ RMS 550)
        for _ in range(3):
            b._note_voice(self.frame(550))
        for _ in range(2):
            b._note_voice(self.frame(0))
        for _ in range(3):
            b._note_voice(self.frame(550))
        assert fired == [True]

    def test_sustained_speech_answers_once(self):
        fired = []
        b = self.bridge(fired)
        for _ in range(50):
            b._note_voice(self.frame(5000))
        assert fired == [True]

    def test_separate_talk_presses_without_intervening_pcm_reset_voice_gate(self, monkeypatch):
        """When Talk is released iOS stops sending RTP (no quiet PCM frames);
        two brief 60 ms noise bursts seconds apart must not add up to 120 ms."""
        fired = []
        b = self.bridge(fired)
        clock = [100.0]
        monkeypatch.setattr(audio.time, "monotonic", lambda: clock[0])
        for _ in range(3):                        # 60 ms burst
            b._note_voice(self.frame(5000))
            clock[0] += 0.02
        b._pre_answer_buf = audio.deque([self.frame(5000)])
        clock[0] += 2.0                           # 2 s gap with zero PCM frames
        for _ in range(3):                        # another 60 ms burst
            b._note_voice(self.frame(5000))
            clock[0] += 0.02
        assert not b._pre_answer_buf
        assert fired == [], "separate bursts across a silent gap must reset accumulator"


class TestPortPairs:
    """Every ffmpeg RTP input binds its port and the next one (RTCP)."""

    def test_ports_come_in_even_pairs_that_are_free(self):
        port = audio.free_udp_port()
        assert port % 2 == 0
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as a, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as b:
            a.bind(("127.0.0.1", port))
            b.bind(("127.0.0.1", port + 1))

    def test_a_pair_just_handed_out_is_not_handed_out_again(self, monkeypatch):
        """The transcoder's and a view's ffmpeg start together, before either has
        bound its ports: the kernel may suggest the same port twice. One of them
        got "bind failed: Address in use" on a 40515."""
        first = audio.free_udp_port()
        again = iter([first + 1, first])
        real = audio._ephemeral_port
        monkeypatch.setattr(audio, "_ephemeral_port", lambda: next(again, None) or real())
        second = audio.free_udp_port()
        assert {second, second + 1}.isdisjoint({first, first + 1})

    def test_two_threads_never_get_the_same_pair(self, monkeypatch):
        """The audio tap picks its port in an executor thread while the transcoder
        picks on the loop: both could probe the same pair before either reserved
        it (review of #45). Here the kernel suggests the same port to both, and
        each pauses between closing its probe and reserving the pair."""
        import threading
        import types
        first = audio.free_udp_port()           # a pair known to be free...
        audio._RESERVED.pop(first)              # ...and not reserved any more

        class SlowClose(socket.socket):
            def __exit__(self, *exc):
                super().__exit__(*exc)
                time.sleep(0.05)                # the gap before _RESERVED is written

        monkeypatch.setattr(audio, "socket", types.SimpleNamespace(
            socket=SlowClose, AF_INET=socket.AF_INET, SOCK_DGRAM=socket.SOCK_DGRAM))
        real, asked = audio._ephemeral_port, []

        def suggest():                          # the same port for the first two probes
            asked.append(1)
            return first if len(asked) <= 2 else real()

        monkeypatch.setattr(audio, "_ephemeral_port", suggest)
        got = []
        threads = [threading.Thread(target=lambda: got.append(audio.free_udp_port())) for _ in range(2)]
        threads[0].start()
        time.sleep(0.07)                        # both probe sockets closed, not yet reserved
        threads[1].start()
        for t in threads:
            t.join(5)
        assert len(got) == 2 and len(set(got)) == 2, got

    def test_a_pair_whose_rtcp_port_is_taken_is_not_offered(self, monkeypatch):
        """An even port that is free is not enough: ffmpeg also binds port + 1."""
        first = audio.free_udp_port()
        audio._RESERVED.pop(first)
        real, suggested = audio._ephemeral_port, []

        def suggest():
            suggested.append(1)
            return first if len(suggested) == 1 else real()

        monkeypatch.setattr(audio, "_ephemeral_port", suggest)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
            busy.bind(("127.0.0.1", first + 1))
            assert audio.free_udp_port() != first
        assert len(suggested) >= 2 and first not in audio._RESERVED

    def test_no_free_pair_is_an_error_not_a_busy_port(self, monkeypatch):
        port = audio.free_udp_port()
        audio._RESERVED.pop(port)
        monkeypatch.setattr(audio, "_ephemeral_port", lambda: port)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
            busy.bind(("127.0.0.1", port))
            with pytest.raises(OSError, match="no free UDP port pair"):
                audio.free_udp_port()

    def test_a_reservation_expires(self, monkeypatch):
        # A clock of our own: on Windows time.monotonic() moves in steps of about
        # 15 ms, so after a 10 ms sleep the reservation was often still "now" and
        # the only free pair stayed reserved ("no free UDP port pair on loopback").
        clock = [1000.0]
        monkeypatch.setattr(audio, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
        first = audio.free_udp_port()
        monkeypatch.setattr(audio, "_ephemeral_port", lambda: first)
        clock[0] += audio.RESERVE_SECONDS + 0.001
        assert audio.free_udp_port() == first


class TestALongView:
    """The scaler counts from a base. Past 2^31 ticks from it (12 h at 48 kHz) the
    signed difference would turn negative and the clock jump back half a day:
    the base moves along at 2^30."""

    @pytest.mark.parametrize("num,den", [(16000, 48000), (48000, 16000), (24000, 48000)])
    def test_the_clock_stays_continuous_over_many_hours(self, num, den):
        scale = audio.TimestampScaler(num, den)
        step = 1 << 28                      # ~1.5 h at 48 kHz per packet
        outs = [struct.unpack_from("!I", scale(rtp(n, (n * step) & 0xFFFFFFFF)), 4)[0]
                for n in range(40)]         # the input wraps two and a half times
        want = step * num / den
        for a, b in zip(outs, outs[1:], strict=False):
            assert abs(((b - a) & 0xFFFFFFFF) - want) <= 1, (num, den, outs)


class _ListeningDecoder:
    """A voice decoder that starts listening on the SDP's port, like ffmpeg, and
    exits when told to."""

    def __init__(self, port: int) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", port))
        self.sock.settimeout(2)
        self.returncode = None
        self.stdout = self.stderr = None
        self._exited = asyncio.Event()

    def exit(self) -> None:
        self.returncode = 0
        self._exited.set()

    def kill(self) -> None:
        self.exit()

    async def wait(self):
        await self._exited.wait()
        return self.returncode


class TestAVoiceDecoderThatStarts:
    def test_held_words_reach_it_and_its_exit_is_noticed(self, monkeypatch):
        """The real start path: ffmpeg listens, gets the held-back packets, the
        failure count resets; when it exits after the silence the bridge knows."""
        decoders: list[_ListeningDecoder] = []

        async def spawn(*args, **_kw):
            with open(args[args.index("-i") + 1]) as f:
                port = int(f.read().split("m=audio ")[1].split()[0])
            decoders.append(_ListeningDecoder(port))
            return decoders[-1]

        monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", spawn)

        async def scenario():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 16000, lambda _p: None)
            await bridge.start()
            bridge._talk_failures = 2                  # earlier failed starts
            try:
                for n in range(3):
                    bridge._deliver_voice(rtp(n, n * 960, payload=bytes([n]) * 8))
                for _ in range(100):
                    if bridge._talk_ready:
                        break
                    await asyncio.sleep(0.01)
                assert bridge._talk_ready and len(decoders) == 1
                assert bridge._talk_failures == 0
                await asyncio.sleep(0.05)              # the proactor sends on the loop
                got =[decoders[0].sock.recvfrom(2048)[0][-1] for _ in range(3)]
                assert got == [0, 1, 2]
                bridge._deliver_voice(rtp(3, 3 * 960, payload=b"dopo"))
                await asyncio.sleep(0.05)              # the proactor sends on the loop
                assert decoders[0].sock.recvfrom(2048)[0].endswith(b"dopo")
                decoders[0].exit()                     # ten seconds of silence
                await asyncio.sleep(0.05)
                assert not bridge._talk_ready and bridge._talk_proc is None
            finally:
                await bridge.stop()
                for d in decoders:
                    d.sock.close()

        asyncio.run(scenario())

    def test_a_decoder_that_never_listens_is_a_failed_start(self, monkeypatch):
        class Deaf(_ListeningDecoder):
            def __init__(self):
                self.returncode = None
                self.stdout = self.stderr = None
                self._exited = asyncio.Event()

        deaf = []

        async def spawn(*_a, **_kw):
            deaf.append(Deaf())
            deaf[-1].exit()                            # gone before binding
            return deaf[-1]

        monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", spawn)

        async def scenario():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 16000, lambda _p: None)
            await bridge.start()
            try:
                bridge._deliver_voice(rtp(1, 0))
                for _ in range(500):
                    if bridge._talk_failures:
                        break
                    await asyncio.sleep(0.01)
                assert not bridge._talk_ready and bridge._talk_failures == 1
            finally:
                await bridge.stop()

        asyncio.run(scenario())


class TestAVoiceDecoderSlowToListen:
    def test_the_words_are_held_until_its_port_is_open(self, monkeypatch):
        """Sent before ffmpeg has bound its port they are lost (a loaded HA host
        takes a while to start it): they wait, and the decoder is not ready."""
        listening = {"now": False}
        monkeypatch.setattr(audio, "port_bound", lambda _port: listening["now"])
        procs = []

        async def spawn(*_a, **_kw):
            procs.append(_ListeningDecoder(0))
            return procs[-1]

        monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", spawn)

        async def scenario():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 16000, lambda _p: None)
            await bridge.start()
            try:
                bridge._deliver_voice(rtp(1, 0))
                for _ in range(500):
                    if procs:
                        break
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.1)
                assert procs and not bridge._talk_ready
                bridge._deliver_voice(rtp(2, 960))
                assert len(bridge._talk_pending) == 2 and len(procs) == 1
                listening["now"] = True
                for _ in range(100):
                    if bridge._talk_ready:
                        break
                    await asyncio.sleep(0.01)
                assert bridge._talk_ready and not bridge._talk_pending
            finally:
                await bridge.stop()
                for p in procs:
                    p.sock.close()

        asyncio.run(scenario())


class TestEndOfTheStream:
    def test_the_bye_is_srtcp_the_phone_can_read(self, bridge_rig):
        loop, bridge, phone, _ours, _talk, pump = bridge_rig
        bridge.send_bye()                              # no SSRC yet: nothing to say
        enc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        enc.sendto(rtp(1, 0, ssrc=0xCAFE), ("127.0.0.1", bridge.encoder_port))
        pump()
        phone.recvfrom(2048)                           # the audio packet
        sr_plain = srtp.SRTCPContext(KEY).unprotect(phone.recvfrom(2048)[0])
        assert sr_plain[1] == 200                      # immediate audio RTCP SR
        bridge.send_bye()
        pump()
        plain = srtp.SRTCPContext(KEY).unprotect(phone.recvfrom(2048)[0])
        assert plain == struct.pack("!BBHI", 0x81, 203, 1, 0xCAFE)
        enc.close()

    def test_short_packets_and_rtcp_from_the_encoder_are_dropped(self, bridge_rig):
        loop, bridge, phone, _ours, _talk, pump = bridge_rig
        enc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        enc.sendto(b"\x80\x6e\x00", ("127.0.0.1", bridge.encoder_port))
        enc.sendto(bytes([0x81, 200]) + bytes(26), ("127.0.0.1", bridge.encoder_port))
        pump()
        assert bridge.stats["to_phone"] == 0 and bridge._ssrc is None
        enc.close()


class TestCallbacksThatFail:
    def test_a_first_audio_callback_that_raises_does_not_stop_the_audio(self, bridge_rig, caplog):
        loop, bridge, phone, _ours, _talk, pump = bridge_rig

        def broken():
            raise RuntimeError("timeline")

        bridge.on_first_audio = broken
        enc = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for seq in range(2):
            enc.sendto(rtp(seq, seq * 960), ("127.0.0.1", bridge.encoder_port))
        pump()
        assert bridge.stats["to_phone"] == 2
        assert "first-audio callback failed" in caplog.text
        enc.close()

    def test_a_first_voice_callback_that_raises_fires_once(self, caplog):
        calls = []

        def broken():
            calls.append(1)
            raise RuntimeError("answer")

        b = audio.AudioBridge.__new__(audio.AudioBridge)
        b._on_first_voice, b._voice_fired, b._loud_ms = broken, False, 0
        loud = struct.pack("<160h", *([5000, -5000] * 80))
        for _ in range(100):
            b._note_voice(loud)
        assert calls == [1]
        assert "first-voice callback failed" in caplog.text

    def test_an_error_forwarding_the_pcm_is_logged_not_raised(self, caplog):
        class Stdout:
            async def read(self, _n):
                return b"\x00" * 640

        b = audio.AudioBridge.__new__(audio.AudioBridge)
        b._talk_proc = types.SimpleNamespace(stdout=Stdout())
        b._on_first_voice, b._voice_fired, b._loud_ms = None, False, 0
        b.stats = {"pcm_frames": 0}

        def broken(_frame):
            raise OSError("intercom socket closed")

        b._on_pcm = broken
        asyncio.run(b._pump_pcm())
        assert "error forwarding the voice" in caplog.text


def _plain_logger(monkeypatch, caplog, name):
    """Once a test has run log_buffer.install(), the package logger stops
    propagating and forwards redacted copies, sometimes twice: the records are
    read from a logger of our own instead."""
    import logging
    log = logging.getLogger(name)
    monkeypatch.setattr(audio, "_LOGGER", log)
    caplog.set_level(logging.DEBUG, logger=name)
    return log


class TestDecryptFailuresInTheLog:
    def test_warned_at_the_first_and_the_fiftieth_only(self, caplog, monkeypatch):
        _plain_logger(monkeypatch, caplog, "test_homekit_audio_decrypt")
        b = audio.AudioBridge(socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
                              ("127.0.0.1", 9), KEY, 16000, lambda _p: None)
        try:
            other = srtp.SRTPContext(base64.b64encode(os.urandom(30)).decode())
            for n in range(60):
                b._from_phone(other.protect(rtp(n, n * 320)), ("127.0.0.1", 9))
        finally:
            b._phone_sock.close()
        assert b.stats["auth_fail"] == 60
        warnings = [r for r in caplog.records if "fails to decrypt" in r.getMessage()]
        assert [r.args[0] for r in warnings] == [1, 50]


class _Stderr:
    def __init__(self, lines):
        self._lines = [line.encode() + b"\n" for line in lines]

    async def readline(self):
        return self._lines.pop(0) if self._lines else b""


class TestFfmpegMessages:
    """What ffmpeg prints goes to the log at DEBUG, except real failures."""

    @pytest.fixture(autouse=True)
    def _own_logger(self, monkeypatch, caplog):
        _plain_logger(monkeypatch, caplog, "test_homekit_audio_ffmpeg")

    @staticmethod
    def levels(caplog, lines, **flags):
        caplog.clear()
        proc = types.SimpleNamespace(stderr=_Stderr(lines))
        asyncio.run(audio.log_stderr(proc, "ffmpeg test", **flags))
        return [(r.levelname, r.getMessage().split(": ", 1)[1]) for r in caplog.records]

    def test_a_failure_is_a_warning_and_chatter_is_debug(self, caplog):
        assert self.levels(caplog, ["Input #0, sdp", "Error opening input: bad", "Unable to bind"]) == [
            ("DEBUG", "Input #0, sdp"), ("WARNING", "Error opening input: bad"),
            ("WARNING", "Unable to bind")]

    def test_after_our_stop_request_nothing_is_a_failure(self, caplog):
        assert self.levels(caplog, ["Error before", "Immediate exit requested",
                                    "Error writing trailer"]) == [
            ("WARNING", "Error before"), ("DEBUG", "Immediate exit requested"),
            ("DEBUG", "Error writing trailer")]

    def test_concealment_is_normal_only_when_asked(self, caplog):
        line = "[h264] error while decoding MB 3 4"
        assert self.levels(caplog, [line]) == [("WARNING", line)]
        assert self.levels(caplog, [line], concealment_is_normal=True) == [("DEBUG", line)]

    def test_a_timeout_is_normal_only_for_the_voice_decoder(self, caplog):
        line = "udp: Operation timed out: error"
        assert self.levels(caplog, [line]) == [("WARNING", line)]
        assert self.levels(caplog, [line], timeout_is_normal=True) == [("DEBUG", line)]

    def test_callable_timeout_is_normal_quiets_early_transcoder_output_timeout(self, caplog):
        lines = [
            "Error opening output file rtp://127.0.0.1:35048?pkt_size=1200.",
            "Error opening output files: Invalid argument",
            "Unable to bind",
        ]
        state = {"idle": True}
        assert self.levels(caplog, lines, timeout_is_normal=lambda: state["idle"]) == [
            ("DEBUG", lines[0]), ("DEBUG", lines[1]), ("WARNING", lines[2]),
        ]
        state["idle"] = False
        assert self.levels(caplog, lines[:2], timeout_is_normal=lambda: state["idle"]) == [
            ("WARNING", lines[0]), ("WARNING", lines[1]),
        ]

    def test_no_stderr_is_nothing_to_read(self):
        asyncio.run(audio.log_stderr(types.SimpleNamespace(stderr=None), "x"))


class _Stubborn:
    """An ffmpeg that ignores the first `deaf_to` termination requests."""

    def __init__(self, deaf_to: int, gone: bool = False) -> None:
        self.calls: list[str] = []
        self.returncode = None
        self._deaf_to, self._gone = deaf_to, gone
        self._exited: asyncio.Event | None = None

    def _signal(self, name):
        self.calls.append(name)
        if self._gone:
            raise ProcessLookupError
        if name == "kill" or self.calls.count("terminate") > self._deaf_to:
            self.returncode = -9 if name == "kill" else -15
            self._exited.set()

    def terminate(self):
        self._signal("terminate")

    def kill(self):
        self._signal("kill")

    async def wait(self):
        await self._exited.wait()
        return self.returncode


class TestStoppingFfmpeg:
    """One SIGTERM, a short wait, a second SIGTERM (ffmpeg in the UDP poll wants
    two), then SIGKILL."""

    @staticmethod
    def stop(proc):
        async def run():
            if proc is not None and hasattr(proc, "_exited"):
                proc._exited = asyncio.Event()
            await audio.stop_ffmpeg(proc)
        asyncio.run(run())

    def test_one_terminate_is_enough_when_it_listens(self):
        p = _Stubborn(0)
        self.stop(p)
        assert p.calls == ["terminate"] and p.returncode == -15

    def test_a_second_terminate_for_one_stuck_in_the_poll(self):
        p = _Stubborn(1)
        self.stop(p)
        assert p.calls == ["terminate", "terminate"] and p.returncode == -15

    def test_kill_when_it_ignores_both(self):
        p = _Stubborn(99)
        self.stop(p)
        assert p.calls == ["terminate", "terminate", "kill"] and p.returncode == -9

    def test_one_already_gone_is_left_alone(self):
        p = _Stubborn(0, gone=True)
        self.stop(p)
        assert p.calls == ["terminate"]
        done = _Stubborn(0)
        done.returncode = 0
        self.stop(done)
        assert done.calls == []
        self.stop(None)


class TestStoppingFfmpegFast:
    """An ffmpeg that only writes RTP has nothing to finish: SIGKILL at once."""

    @staticmethod
    def stop(proc):
        async def run():
            proc._exited = asyncio.Event()
            await audio.stop_ffmpeg(proc, fast=True)
        asyncio.run(run())

    def test_killed_and_reaped_without_a_terminate(self):
        p = _Stubborn(99)
        self.stop(p)
        assert p.calls == ["kill"] and p.returncode == -9

    def test_one_already_gone_is_left_alone(self):
        p = _Stubborn(0, gone=True)
        self.stop(p)
        assert p.calls == ["kill"]
        done = _Stubborn(0)
        done.returncode = 0
        self.stop(done)
        assert done.calls == []
        asyncio.run(audio.stop_ffmpeg(None, fast=True))

    def test_only_an_explicit_fast_skips_the_polite_way(self):
        with pytest.raises(TypeError):
            asyncio.run(audio.stop_ffmpeg(_Stubborn(0), True))


def test_port_bound_sees_a_taken_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        assert audio.port_bound(s.getsockname()[1])
    port = audio.free_udp_port()
    assert not audio.port_bound(port)


class TestAudioBridgeHardening:
    """Regression tests for talk keepalive timing, bidirectional SSRC jumps,
    bind-timeout cleanup, UDP OSError resilience, and background task logging."""

    def test_keep_talk_alive_sleeps_only_remaining_interval(self, monkeypatch):
        """Voice ending just after the keepalive task starts must still get a
        keepalive at ~TALK_KEEPALIVE_S, not 2 * TALK_KEEPALIVE_S (~10 s)."""
        monkeypatch.setattr(audio, "TALK_KEEPALIVE_S", 0.08)

        async def scenario():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 16000, lambda _p: None)
            await bridge.start()
            sent_at: list[float] = []
            proc = object()
            bridge._talk_proc = proc
            bridge._talk_ready = True
            bridge._talk_ssrc = 0x1234
            bridge._talk_next_seq = 1
            bridge._talk_last_ts = 960
            t0 = time.monotonic()
            bridge._talk_last_at = t0

            orig = bridge._send_talk_keepalive

            def track_ka():
                ok = orig()
                if ok:
                    sent_at.append(time.monotonic())
                return ok

            monkeypatch.setattr(bridge, "_send_talk_keepalive", track_ka)
            task = asyncio.create_task(bridge._keep_talk_alive(proc))
            # Simulate a voice packet arriving 0.02 s into the first sleep.
            await asyncio.sleep(0.02)
            last_voice = time.monotonic()
            bridge._talk_last_at = last_voice
            await asyncio.sleep(0.10)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            bridge._talk_proc = None
            await bridge.stop()
            assert sent_at, "keepalive must fire right after TALK_KEEPALIVE_S"
            gap = sent_at[0] - last_voice
            assert gap < audio.TALK_KEEPALIVE_S * 1.5, f"keepalive delayed too long: {gap:.3f}s"

        asyncio.run(scenario())

    def test_prepare_talk_packet_reanchors_forward_ssrc_timestamp_jump(self):
        """A phone SSRC swap jumping +10 hours ahead must re-anchor smoothly to
        wall-clock pace, just like a backward timestamp jump."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        try:
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 24000, lambda _p: None)
            p1 = bridge._prepare_talk_packet(rtp(10, 10000, ssrc=0x1111))
            ts1 = struct.unpack_from("!I", p1, 4)[0]
            # New SSRC starts +500 million ticks (~5.8 hours at 24 kHz) ahead.
            p2 = bridge._prepare_talk_packet(rtp(1, (10000 + 500_000_000) & 0xFFFFFFFF, ssrc=0x2222))
            p3 = bridge._prepare_talk_packet(rtp(2, (10480 + 500_000_000) & 0xFFFFFFFF, ssrc=0x2222))
            seq1, seq2, seq3 = (struct.unpack_from("!H", p, 2)[0] for p in (p1, p2, p3))
            ts2 = struct.unpack_from("!I", p2, 4)[0]
            ts3 = struct.unpack_from("!I", p3, 4)[0]
            assert (seq2 - seq1) & 0xFFFF == 1
            assert (seq3 - seq2) & 0xFFFF == 1
            delta = audio._signed32(ts2 - ts1)
            assert 960 <= delta < 48000, f"expected smooth re-anchor, got delta={delta}"
            assert (ts3 - ts2) & 0xFFFFFFFF == 960
        finally:
            sock.close()

    def test_launch_talk_decoder_stops_proc_when_port_never_binds(self, monkeypatch):
        """If ffmpeg never binds the loopback port within the wait window, the
        launch fails cleanly, kills the stuck process, and holds pending packets."""
        stopped = []

        class HungFfmpeg:
            returncode = None
            stdout = None
            stderr = None

            def terminate(self):
                stopped.append("term")
                self.returncode = -15

            def kill(self):
                stopped.append("kill")
                self.returncode = -9

            async def wait(self):
                return self.returncode if self.returncode is not None else 0

        async def spawn(*_a, **_kw):
            return HungFfmpeg()

        monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(audio, "port_bound", lambda _port: False)
        real_sleep = asyncio.sleep
        monkeypatch.setattr(audio.asyncio, "sleep", lambda _s: real_sleep(0))

        async def scenario():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 16000, lambda _p: None)
            await bridge.start()
            bridge._talk_pending.append(rtp(1, 960))
            ok = await bridge._launch_talk_decoder()
            assert ok is False
            assert bridge._talk_ready is False
            assert bridge._talk_proc is None
            assert len(bridge._talk_pending) == 1
            assert stopped, "stuck ffmpeg must be stopped on bind timeout"
            await bridge.stop()

        asyncio.run(scenario())

    def test_udp_oserror_does_not_crash_bridge_sends(self, caplog):
        """Transient OSError on UDP sendto must not kill _sr_loop, keepalive,
        encoder forwarding, voice delivery, or BYE."""
        class BrokenTransport:
            def sendto(self, _data, _addr):
                raise OSError("network unreachable")

            def close(self):
                pass

        async def scenario():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 16000, lambda _p: None)
            await bridge.start()
            # Swap transports for broken ones to exercise every OSError guard.
            real_phone, real_talk = bridge._phone_tr, bridge._talk_tr
            bridge._phone_tr = BrokenTransport()
            bridge._talk_tr = BrokenTransport()
            bridge._talk_ready = True
            bridge._talk_ssrc = 0x1111
            bridge._talk_next_seq = 1
            bridge._talk_last_ts = 960
            bridge._talk_last_at = time.monotonic() - 1.0
            bridge._from_encoder(rtp(1, 960, ssrc=0x2222), ("127.0.0.1", 55555))
            bridge._last_rtp_ts = 960
            bridge._last_rtp_mono = time.monotonic()
            bridge._send_sr()
            assert bridge.stats["sr_sent"] == 0
            assert bridge._send_talk_keepalive() is False
            bridge._deliver_voice(rtp(2, 1920))
            bridge.send_bye()

            async def boom():
                raise RuntimeError("background task boom")

            task = bridge._track(boom())
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)
            bridge._phone_tr, bridge._talk_tr = real_phone, real_talk
            await bridge.stop()

        asyncio.run(scenario())
        assert "HomeKit audio background task failed" in caplog.text

    def test_failed_initial_sr_starts_only_one_periodic_loop(self):
        """If RTP succeeds while RTCP SR repeatedly raises OSError, _from_encoder
        must still start only one _sr_loop task, not one per audio packet."""
        calls = {"rtp": 0, "sr": 0}

        class FailRtcpOnly:
            def sendto(self, data, _addr):
                if audio.is_rtcp(data):
                    calls["sr"] += 1
                    raise OSError("rtcp blocked")
                calls["rtp"] += 1

            def close(self):
                pass

        async def scenario():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 16000, lambda _p: None)
            await bridge.start()
            real_phone = bridge._phone_tr
            bridge._phone_tr = FailRtcpOnly()
            for seq in range(1, 6):
                bridge._from_encoder(rtp(seq, seq * 960, ssrc=0x2222), ("127.0.0.1", 55555))
            sr_tasks = [t for t in bridge._tasks if "_sr_loop" in t.get_coro().__qualname__]
            assert len(sr_tasks) == 1, f"expected 1 _sr_loop task, got {len(sr_tasks)}"
            assert calls["rtp"] == 5 and calls["sr"] == 1
            bridge._phone_tr = real_phone
            await bridge.stop()

        asyncio.run(scenario())

    def test_prewarm_talk_seeds_keepalive_discards_prewarm_pcm_and_reanchors_voice(self, monkeypatch):
        """prewarm_talk() starts ffmpeg ahead of the first Talk press, sends
        one Opus silence keepalive to initialize the decoder, discards decoded
        prewarm silence in _pump_pcm(), and seamlessly re-anchors seq/ts when
        the phone's first real Talk SSRC arrives."""
        decoders: list[_ListeningDecoder] = []
        forwarded_pcm: list[bytes] = []

        async def spawn(*args, **_kw):
            with open(args[args.index("-i") + 1]) as f:
                port = int(f.read().split("m=audio ")[1].split()[0])
            dec = _ListeningDecoder(port)
            decoders.append(dec)
            return dec

        monkeypatch.setattr(audio.asyncio, "create_subprocess_exec", spawn)

        async def scenario():
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 16000, forwarded_pcm.append)
            await bridge.start()
            try:
                bridge.prewarm_talk()
                bridge.prewarm_talk()  # idempotent while starting
                for _ in range(100):
                    if bridge._talk_ready:
                        break
                    await asyncio.sleep(0.01)
                assert bridge._talk_ready and bridge._talk_prewarmed and len(decoders) == 1
                await asyncio.sleep(0.02)
                ka_pkt, _ = decoders[0].sock.recvfrom(2048)
                ka_seq, ka_ts, ka_ssrc = struct.unpack_from("!HII", ka_pkt, 2)
                assert ka_pkt[12:] == audio._OPUS_SILENCE

                # Prewarmed silence decoded before any phone packet is ignored.
                orig_proc = bridge._talk_proc
                bridge._talk_proc = type(
                    "P", (), {"returncode": 0, "stdout": type("S", (), {
                        "chunks": [b"\x00" * 320],
                        "read": lambda self, _n: asyncio.sleep(0, result=self.chunks.pop(0) if self.chunks else b""),
                    })()}
                )()
                await bridge._pump_pcm()
                bridge._talk_proc = orig_proc
                assert forwarded_pcm == [] and bridge.stats["pcm_frames"] == 0

                # First real phone packet (different SSRC, arbitrary random seq/ts)
                # clears _talk_prewarmed and re-anchors cleanly past the keepalive.
                phone_tx = audio.SRTPContext(KEY)
                voice_plain = rtp(41234, 99999999, ssrc=0x55555555, payload=b"\xab\xcd\xef")
                bridge._from_phone(phone_tx.protect(voice_plain), ("127.0.0.1", 9))
                assert not bridge._talk_prewarmed and bridge.stats["from_phone"] == 1
                await asyncio.sleep(0.02)
                v_pkt, _ = decoders[0].sock.recvfrom(2048)
                v_seq, v_ts, v_ssrc = struct.unpack_from("!HII", v_pkt, 2)
                assert v_ssrc == ka_ssrc
                assert v_seq == (ka_seq + 1) & 0xFFFF
                assert audio._signed32(v_ts - ka_ts) >= 960
                assert v_pkt[12:] == b"\xab\xcd\xef"
            finally:
                await bridge.stop()
                for d in decoders:
                    d.sock.close()

        asyncio.run(scenario())

    def test_sender_report_uses_monotonic_delta_immune_to_wall_clock_step(self, monkeypatch):
        """An NTP wall-clock jump must not distort the RTP timestamp in audio SRs."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        try:
            bridge = audio.AudioBridge(sock, ("127.0.0.1", 9), KEY, 16000, lambda _p: None)
            bridge._ssrc = 0x1234
            bridge._last_rtp_ts = 10000
            mono = [500.0]
            wall = [1_700_000_000.0]
            monkeypatch.setattr(audio.time, "monotonic", lambda: mono[0])
            monkeypatch.setattr(audio.time, "time", lambda: wall[0])
            bridge._last_rtp_mono = mono[0]
            # Wall clock jumps backwards by 60 s (NTP step) while 0.25 s elapses monotonically.
            mono[0] = 500.25
            wall[0] = 1_699_999_940.0
            sr = bridge._sender_report()
            rtp_ts = struct.unpack_from("!I", sr, 16)[0]
            assert rtp_ts == 10000 + int(0.25 * 16000)
        finally:
            sock.close()

    def test_port_bound_falls_back_to_bind_probe_without_procfs(self, monkeypatch):
        """On platforms without /proc/net/udp, port_bound falls back to binding."""
        monkeypatch.setattr(audio, "_PROC_UDP_LOCAL", {"/nonexistent/proc/udp": ("0100007F",)})
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            assert audio.port_bound(port) is True
        assert audio.port_bound(port) is False

    def test_stop_ffmpeg_kills_process_on_cancellation(self):
        """Cancelling stop_ffmpeg mid-wait (e.g. during HA shutdown while a
        background transcoder retirement runs) must SIGKILL the process."""
        class StubbornProc:
            returncode = None
            killed = False

            def terminate(self):
                pass

            def kill(self):
                self.killed = True
                self.returncode = -9

            async def wait(self):
                await asyncio.sleep(10)

        async def scenario():
            proc = StubbornProc()
            task = asyncio.create_task(audio.stop_ffmpeg(proc))
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert proc.killed

        asyncio.run(scenario())

    def test_mute_stops_pcm_forwarding_and_first_voice(self):
        """AudioBridge.mute() synchronously prevents decoded PCM frames from
        forwarding to the panel or firing on_first_voice while closing."""
        frames: list[bytes] = []
        voices: list[bool] = []
        loud = struct.pack("<160h", *([4000, -4000] * 80))

        class FakeStdout:
            def __init__(self):
                self._left = 2

            async def read(self, _n):
                if self._left:
                    self._left -= 1
                    return loud * 6
                return b""

        bridge = audio.AudioBridge.__new__(audio.AudioBridge)
        bridge._stopping = False
        bridge._talk_proc = types.SimpleNamespace(stdout=FakeStdout())
        bridge._on_pcm = frames.append
        bridge._on_first_voice = lambda: voices.append(True)
        bridge.on_first_audio = lambda: None
        bridge._voice_fired, bridge._loud_ms = False, 0
        bridge.stats = {"pcm_frames": 0}
        bridge.mute()
        asyncio.run(bridge._pump_pcm())
        assert frames == []
        assert voices == []
        assert bridge.on_first_audio is None

    def test_pre_answer_buffer_preserves_opening_word_on_lan_and_restores_cap(self, monkeypatch):
        """H4 + M1:
        - While negotiating (talk_mode='hold' OR audio_proto has no remote_addr/
          tx_enabled yet, e.g. offerless 180 awaiting ACK SDP), flush_pre_answer()
          retains buffered speech instead of discarding it into a disabled queue.
        - Once audio TX is ready, all buffered frames flush intact (>640 B LAN cap).
        - At the exact 640 B boundary, post-enqueue checking avoids clipping 20 ms.
        - Quiet inter-word frames shrink backlog silently; continuous loud speech
          past the drain window reduces cap gradually instead of abruptly.
        - Stale call generation (talk_mode='discard') clears and drops PCM."""
        ap = types.SimpleNamespace(remote_addr=None, tx_enabled=False, tx_buf=bytearray(),
                                tx_over={}, tx_owner=audio.media._NOBODY)
        monkeypatch.setattr(audio.media, "audio_proto", ap)
        mode = ["hold"]
        voices: list[bool] = []
        loud = struct.pack("<160h", *([4000, -4000] * 80))
        quiet = b"\x00" * 320

        class ChunkedStdout:
            def __init__(self, chunks):
                self._chunks = list(chunks)

            async def read(self, _n):
                return self._chunks.pop(0) if self._chunks else b""

        bridge = audio.AudioBridge.__new__(audio.AudioBridge)
        bridge._stopping = False
        bridge._on_pcm = audio.media.send_audio
        bridge._on_first_voice = lambda: voices.append(True)
        bridge.on_first_audio = None
        bridge._voice_fired, bridge._loud_ms, bridge._quiet_ms = False, 0, 0
        bridge._last_voice_at = None
        bridge.talk_mode = lambda: mode[0]
        bridge._pre_answer_buf = audio.deque(maxlen=audio.PRE_ANSWER_MAX_FRAMES)
        bridge._pre_answer_cap = 0
        bridge._pre_answer_drain_until = 0.0
        bridge._pre_answer_shrink_ticks = 0
        bridge.stats = {"pcm_frames": 0}

        # 8 loud 20 ms frames (160 ms) arrive while ringing: voice gate triggers
        # at 120 ms and all 160 ms stay buffered locally.
        bridge._talk_proc = types.SimpleNamespace(stdout=ChunkedStdout([loud * 8]))
        asyncio.run(bridge._pump_pcm())
        assert voices == [True]
        assert len(ap.tx_buf) == 0
        assert len(bridge._pre_answer_buf) == 8

        # H4: Even if mode flips to 'deliver' before ACK SDP populates remote_addr
        # and tx_enabled, flush_pre_answer() refuses to discard into an unready queue!
        mode[0] = "deliver"
        assert bridge.flush_pre_answer() == 0
        assert len(bridge._pre_answer_buf) == 8
        assert len(ap.tx_buf) == 0

        # ACK SDP sets remote_addr + tx_enabled=True -> flush preserves all 8 frames!
        ap.remote_addr = ("192.0.2.1", 4000)
        ap.tx_enabled = True
        assert bridge.flush_pre_answer() == 8
        assert len(ap.tx_buf) == 8 * 160
        assert bridge.stats["pcm_frames"] == 8

        # M1 boundary: pacer drains down to EXACTLY 640 B (normal_cap); appending
        # the next 160 B loud frame must NOT clip 20 ms (post-enqueue = 800 B)!
        del ap.tx_buf[:4 * 160]
        assert len(ap.tx_buf) == 640
        bridge._talk_proc = types.SimpleNamespace(stdout=ChunkedStdout([loud]))
        asyncio.run(bridge._pump_pcm())
        assert len(ap.tx_buf) == 800

        # M1 silence shrink: quiet inter-word frame is skipped while excess backlog
        # exists (pacer drains 160 B without adding 160 B of silence).
        before_frames = bridge.stats["pcm_frames"]
        bridge._talk_proc = types.SimpleNamespace(stdout=ChunkedStdout([quiet]))
        asyncio.run(bridge._pump_pcm())
        assert len(ap.tx_buf) == 800 and bridge.stats["pcm_frames"] == before_frames

        # Once pacer drains to 480 B (480 + 160 = 640 <= normal_cap), normal cap resumes.
        del ap.tx_buf[:2 * 160]
        assert len(ap.tx_buf) == 480
        bridge._talk_proc = types.SimpleNamespace(stdout=ChunkedStdout([loud]))
        asyncio.run(bridge._pump_pcm())
        assert len(ap.tx_buf) == 640 and bridge._pre_answer_cap == 0

        # M1 gradual reduction past drain window on continuous non-stop speech.
        bridge._pre_answer_cap = 1280
        bridge._pre_answer_drain_until = 0.0
        bridge._pre_answer_shrink_ticks = 0
        ap.tx_buf[:] = b"\xaa" * 1280
        bridge._talk_proc = types.SimpleNamespace(stdout=ChunkedStdout([loud * 10]))
        asyncio.run(bridge._pump_pcm())
        assert bridge._pre_answer_cap == 1120, "stepped down gradually by 160 B, not abrupt drop to 640"

        # H6 stale generation ('discard') clears buffer and drops PCM without forwarding.
        mode[0] = "hold"
        bridge._talk_proc = types.SimpleNamespace(stdout=ChunkedStdout([loud * 3]))
        asyncio.run(bridge._pump_pcm())
        assert len(bridge._pre_answer_buf) == 3
        mode[0] = "discard"
        ap.tx_buf.clear()
        bridge._talk_proc = types.SimpleNamespace(stdout=ChunkedStdout([loud * 2]))
        asyncio.run(bridge._pump_pcm())
        assert len(bridge._pre_answer_buf) == 0
        assert len(ap.tx_buf) == 0

        # 60 ms HomeHub burst schedule (tx_cap=1120 B): flushing 8 frames (1280 B),
        # draining 1 burst (480 B -> 800 B), and receiving a 60 ms burst (3 frames)
        # preserves speech cleanly without clipping at the 1120 B boundary.
        mode[0] = "hold"
        bridge._on_pcm = audio.functools.partial(audio.media.send_audio, max_bytes=audio.media.tx_cap_for(60))
        bridge._talk_proc = types.SimpleNamespace(stdout=ChunkedStdout([loud * 8]))
        asyncio.run(bridge._pump_pcm())
        mode[0] = "deliver"
        assert bridge.flush_pre_answer() == 8
        assert len(ap.tx_buf) == 1280
        del ap.tx_buf[:320]  # pacer drained 40 ms -> 960 B left
        bridge._talk_proc = types.SimpleNamespace(stdout=ChunkedStdout([loud * 3]))
        asyncio.run(bridge._pump_pcm())
        assert len(ap.tx_buf) == 1440  # all nine frames retained

        # The 120 ms trigger itself fits the Hub cap. A 60 ms burst can
        # arrive before the first pacer tick and must preserve the first word.
        ap.tx_buf.clear()
        bridge._pre_answer_buf.extend([loud] * 6)
        assert bridge.flush_pre_answer() == 6
        other = struct.pack("<160h", *([1000, -1000] * 80))
        bridge._talk_proc = types.SimpleNamespace(stdout=ChunkedStdout([other * 3]))
        asyncio.run(bridge._pump_pcm())
        assert ap.tx_buf == audio.media.ulaw_encode(loud * 6 + other * 3)


class TestStandingTalkBacklog:
    """Voice comes in as fast as it goes out: what a network stall piles up in
    the Talk queue used to stay there until Talk was released."""

    LOUD = struct.pack("<160h", *([4000, -4000] * 80))
    QUIET = bytes(320)

    def _run(self, monkeypatch, ptime, speech, stall=0.12, seconds=6.0):
        """The bridge and a 20 ms pacer on a fake clock: one stall after 1 s.
        Returns (backlog in ms ahead of each packet, loud frames in, loud out)."""
        clock = {"t": 1000.0}
        monkeypatch.setattr(audio.time, "monotonic", lambda: clock["t"])
        ap = types.SimpleNamespace(remote_addr=("192.0.2.1", 4000), tx_enabled=True, tx_buf=bytearray(),
                                tx_over={}, tx_owner=audio.media._NOBODY)
        monkeypatch.setattr(audio.media, "audio_proto", ap)
        cap = audio.media.tx_cap_for(ptime)
        bridge = audio.AudioBridge.__new__(audio.AudioBridge)
        bridge._on_pcm = (audio.media.send_audio if cap <= audio.media._TX_MAX
                          else functools.partial(audio.media.send_audio, max_bytes=cap))
        bridge.stats = {"pcm_frames": 0}
        per_packet, slots = ptime // 20, int(seconds / 0.02)
        ahead, held, loud_in, loud_out = [], [], 0, 0
        loud_ulaw = audio.media.ulaw_encode(self.LOUD)
        for slot in range(slots):
            clock["t"] += 0.02
            if slot % per_packet == 0:
                held.append([speech(slot + i) for i in range(per_packet)])
            if not 1.0 <= slot * 0.02 < 1.0 + stall:
                for packet in held:
                    ahead.append((slot * 0.02, len(ap.tx_buf) / 8))
                    for i, loud in enumerate(packet):
                        loud_in += loud
                        bridge._forward_live_pcm(self.LOUD if loud else self.QUIET,
                                                 burst_remaining_ulaw=(per_packet - 1 - i) * 160)
                held = []
            frame = bytes(ap.tx_buf[:160])
            del ap.tx_buf[:160]
            loud_out += frame == loud_ulaw
        return ahead, loud_in, loud_out + ap.tx_buf.count(loud_ulaw), bridge

    @pytest.mark.parametrize("ptime, one_packet", [(20, 20), (60, 60)])
    def test_the_pauses_between_words_drain_it(self, monkeypatch, ptime, one_packet):
        # 400 ms of speech, 100 ms of pause.
        ahead, loud_in, loud_out, _ = self._run(monkeypatch, ptime, lambda s: s % 25 < 20)
        after = [ms for t, ms in ahead if 1.2 <= t < 1.4]
        settled = [ms for t, ms in ahead if t >= 3.0]
        assert min(after) > one_packet, "the stall left a backlog"
        assert max(settled) <= one_packet
        clipped = max(0, 0.12 * 1000 - audio.media.tx_cap_for(ptime) / 8) / 20 + 3
        assert loud_in - loud_out <= clipped, "only the queue's cap cuts speech, never the drain"

    @pytest.mark.parametrize("ptime", [20, 60])
    def test_speech_without_a_pause_is_never_cut(self, monkeypatch, ptime):
        ahead, _, _, bridge = self._run(monkeypatch, ptime, lambda _s: True)
        assert bridge._backlog_draining, "it waits for a pause"
        assert bridge.stats["pcm_frames"] == int(6.0 / 0.02) // (ptime // 20) * (ptime // 20)

    @pytest.mark.parametrize("ptime", [20, 60])
    def test_an_ordinary_schedule_drops_nothing(self, monkeypatch, ptime):
        _, _, _, bridge = self._run(monkeypatch, ptime, lambda s: s % 25 < 20, stall=0)
        assert bridge.stats["pcm_frames"] == int(6.0 / 0.02)

    def test_a_backlog_that_passes_by_itself_is_left_alone(self, monkeypatch):
        """Under TALK_BACKLOG_S it is jitter: the clock restarts."""
        clock = {"t": 50.0}
        monkeypatch.setattr(audio.time, "monotonic", lambda: clock["t"])
        ap = types.SimpleNamespace(remote_addr=("192.0.2.1", 4000), tx_buf=bytearray(480),
                                tx_over={}, tx_owner=audio.media._NOBODY)
        monkeypatch.setattr(audio.media, "audio_proto", ap)
        bridge = audio.AudioBridge.__new__(audio.AudioBridge)
        bridge._on_pcm = audio.media.send_audio
        assert not bridge._drain_standing_backlog(self.QUIET)
        clock["t"] += 0.4
        assert not bridge._drain_standing_backlog(self.QUIET)
        ap.tx_buf[:] = bytes(160)
        assert not bridge._drain_standing_backlog(self.QUIET)
        ap.tx_buf[:] = bytes(480)
        clock["t"] += 0.4
        assert not bridge._drain_standing_backlog(self.QUIET)
        clock["t"] += 0.5
        assert not bridge._drain_standing_backlog(self.LOUD)
        assert bridge._drain_standing_backlog(self.QUIET)
        bridge.clear_pre_answer()
        assert not bridge._drain_standing_backlog(self.QUIET), "a new press starts afresh"

    def test_another_destination_or_no_call_is_not_touched(self, monkeypatch):
        got = []
        bridge = audio.AudioBridge.__new__(audio.AudioBridge)
        bridge.stats = {"pcm_frames": 0}
        bridge._on_pcm = got.append
        monkeypatch.setattr(audio.media, "audio_proto", types.SimpleNamespace(tx_buf=bytearray(640),
                                tx_over={}, tx_owner=audio.media._NOBODY))
        bridge._backlog_since, bridge._backlog_draining = 0.0, True
        bridge._forward_live_pcm(self.QUIET)
        monkeypatch.setattr(audio.media, "audio_proto", None)
        bridge._forward_live_pcm(self.QUIET)
        assert got == [self.QUIET] * 2
