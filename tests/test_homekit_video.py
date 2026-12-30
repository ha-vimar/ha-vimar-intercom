"""Direct video from the door panel to the phone, with real SRTP and sockets.

Through ffmpeg, the opening keyframe reached the phone inside a burst with a
presentation time already in the past, and the phone dropped it: two and a
half seconds of black until the next natural keyframe. These tests check that
what we send is a consistent RTP stream (continuous sequence, initial group
squeezed in time, live stream continuing at its own rate) and that the phone
can decrypt it packet by packet.
"""
import asyncio
import base64
import socket
import struct

import pytest

from custom_components.vimar_intercom import homekit_video as video
from custom_components.vimar_intercom import srtp

KEY = base64.b64encode(bytes(range(1, 31))).decode()
SSRC, PT = 0xABCDEF, 99


def panel(seq: int, ts: int, payload: bytes, marker: bool = False,
          ssrc: int = 0x11111111) -> bytes:
    """A packet as the panel sends it (PT 96, its own SSRC)."""
    return (bytes([0x80, (0x80 if marker else 0) | 96])
            + struct.pack("!HII", seq, ts, ssrc) + payload)


SPS = b"\x67\x42\x80\x1f"
PPS = b"\x68\xce\x3c\x80"
IDR_A = b"\x7c\x85" + b"\xaa" * 50        # FU-A, IDR start
IDR_B = b"\x7c\x45" + b"\xbb" * 30        # FU-A, IDR end
P1 = b"\x41" + b"\xcc" * 40
P2 = b"\x41" + b"\xdd" * 40


@pytest.fixture
def rig():
    loop = asyncio.new_event_loop()
    phone = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    phone.bind(("127.0.0.1", 0))
    phone.settimeout(1)
    ours = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ours.bind(("127.0.0.1", 0))
    ours.setblocking(False)
    dv = video.DirectVideo(ours, phone.getsockname(), KEY, SSRC, PT)
    loop.run_until_complete(dv.open())
    rtcp_rx = srtp.SRTCPContext(KEY)
    # The phone's own RTCP sender: its index grows with every packet.
    phone_rtcp = srtp.SRTCPContext(KEY)

    def received():
        """(plain rtp) and (plain rtcp) that reached the phone."""
        loop.run_until_complete(asyncio.sleep(0.05))
        rtp, rtcp = [], []
        phone.settimeout(0.2)
        rx = srtp.SRTPContext(KEY)  # a resend is the same packet again: this phone lost it
        while True:
            try:
                data, _ = phone.recvfrom(2048)
            except OSError:
                break
            if 200 <= data[1] <= 206:
                rtcp.append(rtcp_rx.unprotect(data))
            else:
                rtp.append(rx.unprotect(data))
        return rtp, rtcp

    def run(fn, *args):
        async def call():
            fn(*args)
        loop.run_until_complete(call())

    dv.phone_rtcp = phone_rtcp
    yield dv, received, run, phone, ours.getsockname(), loop
    loop.run_until_complete(dv.stop())
    phone.close()
    loop.close()


def seq(p): return struct.unpack_from("!H", p, 2)[0]
def ts(p): return struct.unpack_from("!I", p, 4)[0]
def ssrc(p): return struct.unpack_from("!I", p, 8)[0]


BACKLOG = [
    panel(100, 9000, SPS), panel(101, 9000, PPS),
    panel(102, 9000, IDR_A), panel(103, 9000, IDR_B, marker=True),
    panel(104, 15000, P1, marker=True), panel(105, 21000, P2, marker=True),
]


class TestTheOpeningGroup:
    def test_every_packet_decrypts_and_is_restamped_for_the_phone(self, rig):
        dv, received, run, *_ = rig
        run(dv.begin, BACKLOG, [])
        rtp, _ = received()
        assert len(rtp) == 6 and all(p is not None for p in rtp)
        assert all(ssrc(p) == SSRC and p[1] & 0x7F == PT for p in rtp)
        assert [p[12:] for p in rtp] == [b[12:] for b in BACKLOG], "payload intact"
        assert [bool(p[1] & 0x80) for p in rtp] == [False, False, False, True, True, True]

    def test_the_first_packet_to_the_phone_is_reported_once(self, rig):
        """The view's timeline marks when the phone gets its first packet."""
        dv, received, run, *_ = rig
        calls = []
        dv.on_first_packet = lambda: calls.append(dv.stats["packets"])
        run(dv.begin, BACKLOG, [])
        received()
        assert calls == [0]

    def test_sequence_is_continuous(self, rig):
        dv, received, run, *_ = rig
        run(dv.begin, BACKLOG, [])
        rtp, _ = received()
        s = [seq(p) for p in rtp]
        assert all((b - a) & 0xFFFF == 1 for a, b in zip(s, s[1:], strict=False))

    def test_the_backlog_is_squeezed_so_it_is_not_late(self, rig):
        """Three frames, 133 ms of panel video: three ticks on our side."""
        dv, received, run, *_ = rig
        run(dv.begin, BACKLOG, [])
        rtp, _ = received()
        t = [ts(p) for p in rtp]
        base = t[0]
        assert t == [base] * 4 + [(base + 1) & 0xFFFFFFFF, (base + 2) & 0xFFFFFFFF]

    def test_a_sender_report_goes_out_with_it(self, rig):
        dv, received, run, *_ = rig
        run(dv.begin, BACKLOG, [])
        _, rtcp = received()
        assert rtcp and rtcp[0] is not None and rtcp[0][1] == 200
        # In RTCP the SSRC sits at byte 4, not at byte 8 as in RTP.
        assert struct.unpack_from("!I", rtcp[0], 4)[0] == SSRC

    def test_the_added_parameter_sets_come_just_before(self, rig):
        """The SPS+PPS we add takes the slot right before the group."""
        dv, received, run, *_ = rig
        stap = panel(102, 9000, b"\x78" + b"\x00\x04" + SPS + b"\x00\x04" + PPS)
        backlog = BACKLOG[2:]
        run(dv.begin, backlog, [stap])
        rtp, _ = received()
        s = [seq(p) for p in rtp]
        assert all((b - a) & 0xFFFF == 1 for a, b in zip(s, s[1:], strict=False)), s
        assert rtp[0][12] & 0x1F == 24 and ts(rtp[0]) == ts(rtp[1])


class TestTheLiveFlow:
    def test_continues_at_its_own_pace_from_the_last_frame(self, rig):
        dv, received, run, *_ = rig
        run(dv.begin, BACKLOG, [])
        run(dv.on_live, panel(106, 27000, P1, marker=True))
        rtp, _ = received()
        # 6000 ticks after the last frame of the group, as for the panel
        assert (ts(rtp[-1]) - ts(rtp[-2])) & 0xFFFFFFFF == 6000
        assert (seq(rtp[-1]) - seq(rtp[-2])) & 0xFFFF == 1

    def test_a_late_fragment_of_a_sent_frame_keeps_its_time(self, rig):
        dv, received, run, *_ = rig
        run(dv.begin, BACKLOG, [])
        run(dv.on_live, panel(99, 9000, SPS))
        rtp, _ = received()
        assert ts(rtp[-1]) == ts(rtp[0])

    def test_anything_older_than_the_group_is_dropped(self, rig):
        dv, received, run, *_ = rig
        run(dv.begin, BACKLOG, [])
        run(dv.on_live, panel(90, 3000, P1, marker=True))
        rtp, _ = received()
        assert len(rtp) == 6 and dv.stats["late_dropped"] == 1

    def test_without_a_group_the_live_flow_just_starts(self, rig):
        dv, received, run, *_ = rig
        run(dv.begin, [], [])
        run(dv.on_live, panel(500, 1000, P1, marker=True))
        run(dv.on_live, panel(501, 7000, P2, marker=True))
        rtp, _ = received()
        assert len(rtp) == 2 and (ts(rtp[1]) - ts(rtp[0])) & 0xFFFFFFFF == 6000


    def test_a_new_panel_stream_is_followed(self, rig):
        """media_handler resyncs on a new SSRC and keeps forwarding. Against the
        old anchor a new stream whose clock starts lower was all "late" and
        dropped for good (or, higher, jumped hours ahead)."""
        dv, received, run, *_ = rig
        run(dv.begin, BACKLOG, [])
        run(dv.on_live, panel(106, 27000, P1, marker=True))
        new = 0x22222222
        run(dv.on_live, panel(7, 500, P1, marker=True, ssrc=new))     # below the old anchor
        run(dv.on_live, panel(8, 500 + 6000, P2, marker=True, ssrc=new))
        run(dv.on_live, panel(9, 500 + 12000, P2, marker=True, ssrc=new))
        rtp, _ = received()
        assert dv.stats["late_dropped"] == 0
        assert len(rtp) == 10
        s = [seq(p) for p in rtp]
        assert all((b - a) & 0xFFFF == 1 for a, b in zip(s, s[1:], strict=False)), s
        t = [ts(p) for p in rtp[6:]]
        assert [(b - a) & 0xFFFFFFFF for a, b in zip(t, t[1:], strict=False)] == [6000, 6000, 6000]

    def test_a_new_stream_does_not_count_as_upstream_loss(self, rig):
        dv, received, run, *_ = rig
        run(dv.begin, BACKLOG, [])
        run(dv.on_live, panel(20000, 500, P1, marker=True, ssrc=0x22222222))
        run(dv.on_live, panel(20001, 6500, P1, marker=True, ssrc=0x22222222))
        assert dv.stats["upstream_missing"] == 0


class TestTheSenderReport:
    def test_without_a_group_it_waits_for_the_first_packet(self, rig):
        """A report with no packet sent tied our clock's start to 'now', and
        the first packet, stamped with that start later, looked late."""
        dv, received, run, *_ = rig
        run(dv.begin, [], [])
        rtp, rtcp = received()
        assert rtp == [] and rtcp == []
        run(dv.on_live, panel(500, 1000, P1, marker=True))
        rtp, rtcp = received()
        assert len(rtp) == 1 and len(rtcp) == 1 and rtcp[0][1] == 200
        sr_rtp = struct.unpack_from("!I", rtcp[0], 16)[0]
        assert (sr_rtp - ts(rtp[0])) & 0xFFFFFFFF < 90000 // 10, "tied to the packet just sent"


class TestWhatThePhoneTellsUs:
    def test_a_keyframe_request_is_counted(self, rig):
        """PLI (RFC 4585): until now we had no way to see it."""
        dv, received, run, phone, ours, loop = rig
        pli = struct.pack("!BBHII", 0x81, 206, 2, 0x5555, SSRC)
        phone.sendto(dv.phone_rtcp.protect(pli), ours)
        loop.run_until_complete(asyncio.sleep(0.05))
        assert dv.stats["keyframe_requests"] == 1
        assert dv.stats["rtcp_in"] == {"PLI": 1}

    def test_tmmbr_bitrate_is_parsed_and_reported(self, rig):
        """RFC 5104 §4.2.1.1: TMMBR carries exp/mantissa bitrate requests;
        DirectVideo parses the lowest ceiling for our SSRC and fires on_tmmbr."""
        dv, _received, _run, phone, ours, loop = rig
        seen = []
        dv.on_tmmbr = seen.append
        # Encode 128000 bps = 1000 << 7 (exp=7, mantissa=1000, overhead=20)
        word = (7 << 26) | (1000 << 9) | 20
        # Also include an entry for another SSRC (must be ignored)
        fci = struct.pack("!IIII", 0x9999, (1 << 26) | (500 << 9), SSRC, word)
        # RTCP RTPFB fmt=3 (TMMBR), length = (12 + 16)/4 - 1 = 6
        tmmbr = struct.pack("!BBHII", 0x83, 205, 6, 0x5555, 0) + fci
        phone.sendto(dv.phone_rtcp.protect(tmmbr), ours)
        loop.run_until_complete(asyncio.sleep(0.05))
        assert dv.stats["rtcp_in"] == {"TMMBR": 1}
        assert dv.stats["tmmbr_last_kbps"] == 128
        assert seen == [128]


class TestWhereThePacketsGoMissing:
    """On 26 September: 13 PLIs in one view, the passing car moving in jerks.

    A lost packet breaks its frame and every frame built on it, until the
    panel's next keyframe (three seconds). If the Wi-Fi lost it, we have it and
    resend it. If the relay lost it, there is no remedy.
    """

    def nack(self, pid: int, blp: int = 0) -> bytes:
        return struct.pack("!BBHIIHH", 0x81, 205, 3, 0x5555, SSRC, pid, blp)

    def test_a_packet_we_sent_is_sent_again(self, rig):
        dv, received, run, phone, ours, loop = rig
        run(dv.begin, BACKLOG, [])
        first, _ = received()
        lost = seq(first[2])
        phone.sendto(dv.phone_rtcp.protect(self.nack(lost)), ours)
        again, _ = received()
        assert [seq(p) for p in again] == [lost], "resent, identical"
        assert again[0] == first[2]
        assert dv.stats["nack_we_had"] == 1 and dv.stats["retransmitted"] == 1

    def test_the_bitmask_covers_the_following_packets(self, rig):
        dv, received, run, phone, ours, loop = rig
        run(dv.begin, BACKLOG, [])
        first, _ = received()
        base = seq(first[1])
        phone.sendto(dv.phone_rtcp.protect(self.nack(base, 0b101)), ours)
        again, _ = received()
        assert sorted(seq(p) for p in again) == sorted([base, (base + 1) & 0xFFFF, (base + 3) & 0xFFFF])

    def test_a_packet_we_never_had_is_counted_as_upstream(self, rig):
        dv, received, run, phone, ours, loop = rig
        run(dv.begin, BACKLOG, [])
        received()
        phone.sendto(dv.phone_rtcp.protect(self.nack(1)), ours)
        received()
        assert dv.stats["nack_never_had"] == 1 and dv.stats["retransmitted"] == 0

    def test_gaps_in_the_panel_stream_are_counted(self, rig):
        dv, received, run, *_ = rig
        run(dv.begin, BACKLOG, [])              # last from the panel: 105
        run(dv.on_live, panel(108, 27000, P1, marker=True))   # 106, 107 missing
        assert dv.stats["upstream_missing"] == 2
        run(dv.on_live, panel(106, 24000, P2, marker=True))   # 106 arrives late
        assert dv.stats["upstream_missing"] == 1 and dv.stats["upstream_late"] == 1

    def test_the_phone_loss_report_is_read(self, rig):
        dv, received, run, phone, ours, loop = rig
        block = struct.pack("!IB", SSRC, 12) + (7).to_bytes(3, "big") + struct.pack("!IIII", 100, 450, 0, 0)
        rr = struct.pack("!BBHI", 0x81, 201, 7, 0x5555) + block
        phone.sendto(dv.phone_rtcp.protect(rr), ours)
        loop.run_until_complete(asyncio.sleep(0.05))
        assert dv.stats["rr_cumulative_lost"] == 7 and dv.stats["rr_jitter_max"] == 450


def test_a_replayed_nack_is_not_answered_again(rig):
    """Anyone on the path could resend a captured NACK over and over, and each
    copy made us resend up to seventeen packets."""
    dv, received, run, phone, ours, loop = rig
    run(dv.begin, BACKLOG, [])
    first, _ = received()
    nack = dv.phone_rtcp.protect(struct.pack("!BBHIIHH", 0x81, 205, 3, 0x5555, SSRC,
                                             seq(first[2]), 0))
    for _ in range(3):
        phone.sendto(nack, ours)
    again, _ = received()
    assert len(again) == 1 and dv.stats["retransmitted"] == 1


def test_late_packets_of_the_old_stream_are_dropped_not_followed_back(rig):
    """After a switch to a new SSRC, a packet of the old stream still in flight
    re-anchored our clock to the old stream, and the next packet of the new
    one re-anchored it back: two jumps per straggler."""
    dv, received, run, *_ = rig
    old, new = 0x11111111, 0x22222222
    run(dv.begin, BACKLOG, [])
    run(dv.on_live, panel(7, 500, P1, marker=True, ssrc=new))
    run(dv.on_live, panel(106, 27000, P1, marker=True, ssrc=old))     # late, old stream
    run(dv.on_live, panel(8, 500 + 6000, P2, marker=True, ssrc=new))
    rtp, _ = received()
    assert dv._panel_ssrc == new and dv.stats["late_dropped"] == 1
    assert len(rtp) == 8
    t = [ts(p) for p in rtp[6:]]
    assert (t[1] - t[0]) & 0xFFFFFFFF == 6000, "the new stream's clock did not jump"
    # Once the grace is over the old SSRC is a stream like any other.
    dv._old_until = 0.0
    run(dv.on_live, panel(200, 90000, P1, marker=True, ssrc=old))
    assert dv._panel_ssrc == old


def test_rtp_payload_skips_csrcs_and_the_header_extension():
    """What the phone gets must start at the NAL: a panel packet with CSRCs or
    an extension, forwarded whole, would be read as a broken NAL."""
    nal = b"\x65\xaa\xbb"
    assert video.rtp_payload(panel(1, 0, nal)) == nal
    csrc = bytes([0x82, 96]) + struct.pack("!HII", 1, 0, 1) + b"\x00" * 8 + nal
    assert video.rtp_payload(csrc) == nal
    ext = (bytes([0x90, 96]) + struct.pack("!HII", 1, 0, 1)
           + struct.pack("!HH", 0xBEDE, 1) + b"\x10\x00\x00\x00" + nal)
    assert video.rtp_payload(ext) == nal


def test_a_panel_packet_with_an_extension_reaches_the_phone_as_plain_h264(rig):
    dv, received, run, *_ = rig
    ext = (bytes([0x90, 96]) + struct.pack("!HII", 500, 1000, 0x11111111)
           + struct.pack("!HH", 0xBEDE, 1) + b"\x10\x00\x00\x00" + P1)
    run(dv.begin, [], [])
    run(dv.on_live, ext)
    run(dv.on_live, b"\x80\x60\x00")                     # too short: ignored
    rtp, _ = received()
    assert len(rtp) == 1 and rtp[0][0] == 0x80 and rtp[0][12:] == P1
    assert dv.stats["octets"] == len(P1)


def test_a_first_packet_callback_that_raises_does_not_stop_the_video(rig, caplog):
    dv, received, run, *_ = rig

    def broken():
        raise RuntimeError("timeline")

    dv.on_first_packet = broken
    run(dv.begin, BACKLOG, [])
    rtp, _ = received()
    assert len(rtp) == 6
    assert "first-packet callback failed" in caplog.text


def test_only_the_last_sent_packets_are_kept_for_nacks(rig, monkeypatch):
    dv, received, run, phone, ours, loop = rig
    monkeypatch.setattr(video, "SENT_KEEP", 4)
    run(dv.begin, BACKLOG, [])
    first, _ = received()
    assert len(dv._sent) == 4 and min(dv._sent) == seq(first[2])
    phone.sendto(dv.phone_rtcp.protect(struct.pack(
        "!BBHIIHH", 0x81, 205, 3, 0x5555, SSRC, seq(first[0]), 0)), ours)
    again, _ = received()
    assert again == [] and dv.stats["nack_never_had"] == 1


def test_the_bye_is_srtcp_the_phone_can_read(rig):
    dv, received, run, *_ = rig
    run(dv.send_bye)
    _, rtcp = received()
    assert rtcp == [struct.pack("!BBHI", 0x81, 203, 1, SSRC)]


class TestTheRtcpWeRead:
    def send(self, rig, *packets):
        dv, received, run, phone, ours, loop = rig
        phone.sendto(dv.phone_rtcp.protect(b"".join(packets)), ours)
        loop.run_until_complete(asyncio.sleep(0.05))
        return dv

    @staticmethod
    def block(ssrc_, lost, jitter):
        return struct.pack("!IB", ssrc_, 0) + lost.to_bytes(3, "big") + struct.pack("!IIII", 0, jitter, 0, 0)

    def test_a_compound_packet_is_read_to_the_end(self, rig):
        """iOS sends RR + SDES (+ a feedback) in one compound packet: each counts."""
        rr = struct.pack("!BBHI", 0x81, 201, 7, 0x5555) + self.block(SSRC, 3, 90)
        sdes = struct.pack("!BBHI", 0x81, 202, 2, 0x5555) + b"\x00" * 4
        fir = struct.pack("!BBHII", 0x84, 206, 4, 0x5555, 0) + struct.pack("!II", SSRC, 0)
        tmmbr = struct.pack("!BBHII", 0x83, 205, 4, 0x5555, 0) + struct.pack("!II", SSRC, 0)
        dv = self.send(rig, rr, sdes, fir, tmmbr)
        assert dv.stats["rtcp_in"] == {"RR": 1, "SDES": 1, "FIR": 1, "TMMBR": 1}
        assert dv.stats["keyframe_requests"] == 1 and dv.stats["rr_cumulative_lost"] == 3

    def test_only_the_block_about_our_stream_is_read(self, rig):
        """An RR with a block for another stream first (the phone's audio)."""
        rr = (struct.pack("!BBHI", 0x82, 201, 13, 0x5555)
              + self.block(0x9999, 50, 9000) + self.block(SSRC, 4, 180))
        dv = self.send(rig, rr)
        assert dv.stats["rr_cumulative_lost"] == 4 and dv.stats["rr_jitter_max"] == 180

    def test_the_block_of_a_sender_report_is_after_its_sender_info(self, rig):
        sr = (struct.pack("!BBHI", 0x81, 200, 12, 0x5555) + b"\x00" * 20
              + self.block(SSRC, 6, 270))
        dv = self.send(rig, sr)
        assert dv.stats["rtcp_in"] == {"SR": 1} and dv.stats["rr_cumulative_lost"] == 6

    def test_a_report_shorter_than_its_count_stops_there(self, rig):
        rr = struct.pack("!BBHI", 0x82, 201, 7, 0x5555) + self.block(SSRC, 2, 45)
        dv = self.send(rig, rr)                       # says two blocks, carries one
        assert dv.stats["rr_cumulative_lost"] == 2

    def test_rtcp_from_another_host_rtp_or_a_bad_key_is_ignored(self, rig):
        dv, received, run, phone, ours, loop = rig
        pli = struct.pack("!BBHII", 0x81, 206, 2, 0x5555, SSRC)
        other = srtp.SRTCPContext(base64.b64encode(bytes(30)).decode())
        phone.sendto(other.protect(pli), ours)               # wrong key
        phone.sendto(panel(1, 0, P1), ours)                  # RTP, not RTCP
        dv._from_phone(dv.phone_rtcp.protect(pli), ("192.0.2.9", 5000))   # another host
        loop.run_until_complete(asyncio.sleep(0.05))
        assert dv.stats["keyframe_requests"] == 0 and dv.stats["rtcp_in"] == {}


def test_a_late_packet_with_no_gap_open_is_counted_as_late_only(rig):
    dv, received, run, *_ = rig
    run(dv.begin, BACKLOG, [])                   # last from the panel: 105
    run(dv.on_live, panel(104, 15000, P1, marker=True))   # a duplicate of the group
    assert dv.stats["upstream_late"] == 1 and dv.stats["upstream_missing"] == 0


def test_a_new_stream_before_any_packet_went_out_starts_at_our_base(rig):
    dv, received, run, *_ = rig
    dv._panel_ssrc = 0x11111111                  # known, but nothing sent yet
    run(dv.on_live, panel(40, 7000, P1, marker=True, ssrc=0x22222222))
    rtp, _ = received()
    assert len(rtp) == 1 and ts(rtp[0]) == dv._ts_base


def test_reordered_packet_before_ssrc_switch_never_reuses_srtp_seq(rig):
    """A late reordered packet right before an SSRC switch must not pull
    _last_seq/_last_ts backwards, or _follow_new_stream reuses already-encrypted
    SRTP sequence numbers (AES-CTR IV reuse + libsrtp replay drops)."""
    dv, received, run, *_ = rig
    run(dv.begin, BACKLOG, [])                      # panel seq 100..105, ts 9000..21000
    run(dv.on_live, panel(106, 27000, P1, marker=True))
    # Late fragment of frame 9000 arrives out of order just before SSRC switch.
    run(dv.on_live, panel(99, 9000, SPS))
    # Now panel switches to a new SSRC.
    run(dv.on_live, panel(1, 500, SPS, ssrc=0x22222222))
    run(dv.on_live, panel(2, 500, PPS, ssrc=0x22222222))
    rtp, _ = received()
    seqs = [seq(p) for p in rtp]
    # Every sequence number emitted to the phone is unique (zero SRTP IV reuse),
    # and the new SSRC continues strictly past the highest seq emitted before it.
    assert len(seqs) == len(set(seqs)), f"reused SRTP sequence numbers: {seqs}"
    old_max_seq = seq(rtp[6])                       # panel 106 (highest before switch)
    new_first_seq = seq(rtp[8])                     # new SSRC seq 1
    assert (new_first_seq - old_max_seq) & 0xFFFF == 1
    assert (ts(rtp[8]) - ts(rtp[6])) & 0xFFFFFFFF == 6000


def test_rr_cumulative_lost_handles_signed_24bit_negative(rig):
    """RFC 3550 §6.4.1 cumulative_lost is a signed 24-bit integer (negative on
    duplicate packets), not an unsigned 16-million count."""
    dv, _received, _run, phone, ours, loop = rig
    neg3 = (-3).to_bytes(3, "big", signed=True)
    block = struct.pack("!IB", SSRC, 0) + neg3 + struct.pack("!IIII", 100, 90, 0, 0)
    rr = struct.pack("!BBHI", 0x81, 201, 7, 0x5555) + block
    phone.sendto(dv.phone_rtcp.protect(rr), ours)
    loop.run_until_complete(asyncio.sleep(0.05))
    assert dv.stats["rr_cumulative_lost"] == -3


def test_rtp_payload_strips_padding_and_rejects_malformed_extension():
    """DirectVideo.rtp_payload must strip P=1 padding and reject truncated X=1
    extensions or zero-length padding instead of forwarding garbage."""
    padded = struct.pack("!BBHII", 0xA0, 96, 1, 9000, 1) + b"\x41\xaa\xbb" + b"\x00\x00\x03"
    assert video.rtp_payload(padded) == b"\x41\xaa\xbb"
    zero_pad = struct.pack("!BBHII", 0xA0, 96, 1, 9000, 1) + b"\x41\xaa\x00"
    assert video.rtp_payload(zero_pad) == b""
    trunc_ext = struct.pack("!BBHII", 0x90, 96, 1, 9000, 1) + b"\xbe\xde"
    assert video.rtp_payload(trunc_ext) == b""


def test_udp_oserror_does_not_crash_direct_video(rig):
    """Transient OSError on sendto must not crash RTP, SR, NACK, or BYE."""
    dv, _received, run, *_ = rig

    class BrokenTr:
        def sendto(self, _d, _a):
            raise OSError("network unreachable")

        def close(self):
            pass

    real_tr = dv._tr
    dv._tr = BrokenTr()
    try:
        dv._sent[10] = b"pkt"
        dv._last_ts = 9000
        dv._last_wall = 1.0
        dv._send(panel(1, 9000, P1), 9000, 11)
        assert dv._last_seq == 11, "SRTP sequence still advanced on OSError"
        dv._send_sr()
        dv._on_nack(struct.pack("!HH", 10, 0))
        dv.send_bye()
    finally:
        dv._tr = real_tr


def test_tmmbr_tracks_min_and_last_and_logs_on_stop(rig, caplog):
    """DirectVideo records both minimum and latest TMMBR bitrates and prints
    them in its close summary for live cellular diagnostics."""
    import logging

    dv, _received, _run, phone, ours, loop = rig
    caplog.set_level(logging.INFO, logger=video.__name__)

    def send_tmmbr(kbps: int):
        bps = kbps * 1000
        exp = 0
        mant = bps
        while mant > 0x1FFFF:
            mant >>= 1
            exp += 1
        word = (exp << 26) | (mant << 9)
        pkt = struct.pack("!BBHIIII", 0x83, 205, 4, 0x5555, 0, SSRC, word)
        phone.sendto(dv.phone_rtcp.protect(pkt), ours)

    send_tmmbr(200)
    send_tmmbr(96)
    send_tmmbr(150)
    loop.run_until_complete(asyncio.sleep(0.05))
    assert dv.stats["tmmbr_min_kbps"] == 96
    assert dv.stats["tmmbr_last_kbps"] == 150
    loop.run_until_complete(dv.stop())
    assert "TMMBR min=96k last=150k" in caplog.text


def test_same_ssrc_clock_jump_and_reset_reanchor_smoothly(rig, monkeypatch, caplog):
    """Same-SSRC encoder clock jumps (+20 s) or resets to 0 must re-anchor
    DirectVideo smoothly to wall-clock elapsed time instead of spiking RR jitter
    or dropping all subsequent frames as 'late'; late pre-jump stragglers drop."""
    import logging

    dv, received, run, phone, ours, loop = rig
    caplog.set_level(logging.DEBUG, logger=video.__name__)
    clock = [100.0]

    def at(t: float, fn, *args):
        clock[0] = t
        with monkeypatch.context() as mp:
            mp.setattr(video.time, "monotonic", lambda: clock[0])
            run(fn, *args)

    at(100.0, dv.begin, BACKLOG, [])
    t1 = 100.0 + 1 / 15
    at(t1, dv.on_live, panel(106, 27000, P1, marker=True))

    # Same-SSRC +20 s jump after 0.8 s pause (6 missed packets): re-anchors to +0.8 s.
    jumped = 27000 + 20 * 90000
    at(t1 + 0.8, dv.on_live, panel(113, jumped, IDR_A))
    at(t1 + 0.8, dv.on_live, panel(114, jumped, IDR_B, marker=True))
    # Pre-jump straggler (old seq 107, old ts): dropped cleanly.
    at(t1 + 0.8, dv.on_live, panel(107, 33000, P2, marker=True))
    # Next normal frame after jump: +6000 ticks (exact 1/15 s).
    at(t1 + 0.8 + 1 / 15, dv.on_live, panel(115, jumped + 6000, P1, marker=True))
    # Same-SSRC backward reset to 0 after 0.5 s: re-anchors instead of freezing.
    at(t1 + 0.8 + 1 / 15 + 0.5, dv.on_live, panel(118, 0, P2, marker=True))

    rtp, _ = received()
    assert dv.stats["late_dropped"] == 1
    # 6 backlog + 1 live + 2 jumped IDR + 1 next + 1 reset = 11 sent
    assert len(rtp) == 11
    t_live = ts(rtp[6])
    t_jump_a, t_jump_b = ts(rtp[7]), ts(rtp[8])
    t_next = ts(rtp[9])
    t_reset = ts(rtp[10])
    assert t_jump_a == t_jump_b
    assert (t_jump_a - t_live) & 0xFFFFFFFF == int(0.8 * 90000)
    assert (t_next - t_jump_b) & 0xFFFFFFFF == 6000
    assert (t_reset - t_next) & 0xFFFFFFFF == int(0.5 * 90000)
    assert "clock jumped by" in caplog.text

    # High RR jitter peak (>250 ms) is logged at DEBUG for live diagnostics.
    block = (struct.pack("!IB", SSRC, 0) + (0).to_bytes(3, "big")
             + struct.pack("!IIII", 0, 500 * 90, 0, 0))
    rr = struct.pack("!BBHI", 0x81, 201, 7, 0x5555) + block
    phone.sendto(dv.phone_rtcp.protect(rr), ours)
    loop.run_until_complete(asyncio.sleep(0.05))
    assert "RR jitter peak 500 ms" in caplog.text


def test_network_stall_and_delayed_burst_does_not_shift_clock(rig, monkeypatch, caplog):
    """A 2 s network stall followed by the delayed frames arriving in a burst
    must NOT trigger clock re-anchoring (which would push video ~2 s ahead for
    the rest of the call). Also verifies a missing-frame hole inside a delayed
    burst does not re-anchor, while an early reset-to-0 (<1.5 s) still does."""
    import logging

    dv, received, run, _phone, _ours, _loop = rig
    caplog.set_level(logging.INFO, logger=video.__name__)
    clock = [100.0]

    def at(t: float, fn, *args):
        clock[0] = t
        with monkeypatch.context() as mp:
            mp.setattr(video.time, "monotonic", lambda: clock[0])
            run(fn, *args)

    # Start clean on live frames at 25 fps (3600 ticks / 40 ms per frame).
    at(100.00, dv.begin, [], [])
    at(100.00, dv.on_live, panel(100, 900_000, IDR_A, marker=True))
    # Slightly early packet (+10 ms ahead of baseline) gently tracks oscillator.
    at(100.03, dv.on_live, panel(101, 903_600, P1, marker=True))
    at(100.08, dv.on_live, panel(102, 907_200, P2, marker=True))

    # 2.0 s network stall: 50 queued frames (100.12 .. 102.08) arrive in 50 ms.
    for i in range(1, 51):
        at(102.08 + i * 0.001, dv.on_live, panel(102 + i, 907_200 + i * 3600, P1, marker=True))

    # 4.0 s stall followed by a delayed burst containing a 2.0 s missing-frame hole:
    # the jump from +40 ms to +2.04 s is still behind wall clock, so no re-anchor.
    at(106.13, dv.on_live, panel(153, 907_200 + 51 * 3600, P2, marker=True))
    at(106.131, dv.on_live, panel(154, 907_200 + 101 * 3600, P1, marker=True))
    at(106.14, dv.on_live, panel(155, 907_200 + 150 * 3600, P2, marker=True))

    rtp, _ = received()
    assert "clock jumped by" not in caplog.text
    assert dv.stats["late_dropped"] == 0
    # Unshifted timestamps: frame 152 (index 52) is exactly +50*3600 ticks after frame 102 (index 2).
    assert (ts(rtp[52]) - ts(rtp[2])) & 0xFFFFFFFF == 50 * 3600
    assert (ts(rtp[55]) - ts(rtp[2])) & 0xFFFFFFFF == 150 * 3600

    # Early reset to 0 (<1.5 s after start on a fresh DirectVideo): must re-anchor
    # instead of dropping every subsequent frame under delta > 0x7FFFFFFF.
    dv._panel_ssrc = None
    dv._anchor = None
    dv._last_ts = None
    dv._last_pkt_mono = None
    dv._clock_base_ts = None
    dv._clock_base_at = None
    dv._panel_max_seq = None
    dv._ts_map.clear()
    at(200.0, dv.on_live, panel(1, 50_000, IDR_A, marker=True))
    at(200.5, dv.on_live, panel(2, 95_000, P1, marker=True))
    at(200.6, dv.on_live, panel(3, 0, P2, marker=True))
    rtp2, _ = received()
    assert len(rtp2) == 3
    assert "clock jumped by" in caplog.text
    assert (ts(rtp2[2]) - ts(rtp2[1])) & 0xFFFFFFFF == int(0.1 * 90000)


def test_immediate_sr_on_ssrc_swap_and_clock_reanchor_and_monotonic_delta(rig, monkeypatch):
    """After an SSRC swap (e.g. transcoder migration) or same-SSRC clock jump,
    DirectVideo emits an RTCP SR right away instead of waiting up to SR_INTERVAL.
    Also verifies _sender_report uses monotonic elapsed time immune to NTP steps."""
    dv, received, run, _phone, _ours, _loop = rig
    monkeypatch.setattr(video, "SR_INTERVAL", 60.0)
    clock = [100.0]

    def at(t: float, fn, *args):
        clock[0] = t
        with monkeypatch.context() as mp:
            mp.setattr(video.time, "monotonic", lambda: clock[0])
            run(fn, *args)

    run(dv.begin, [], [])
    at(100.0, dv.on_live, panel(10, 90000, IDR_A, marker=True, ssrc=0x1111))
    _, rtcp0 = received()
    assert len(rtcp0) == 1 and rtcp0[0][1] == 200

    # SSRC swap emits a fresh SR immediately.
    at(100.05, dv.on_live, panel(1, 5000, IDR_A, marker=True, ssrc=0x2222))
    _, rtcp1 = received()
    assert len(rtcp1) == 1 and rtcp1[0][1] == 200

    # Same-SSRC +20 s clock jump re-anchor also emits a fresh SR immediately.
    at(100.10, dv.on_live, panel(2, 5000 + 20 * 90000, P1, marker=True, ssrc=0x2222))
    _, rtcp2 = received()
    assert len(rtcp2) == 1 and rtcp2[0][1] == 200

    # NTP wall-clock backward step does not corrupt RTP extrapolation in _sender_report.
    mono = [500.0]
    wall = [1_700_000_000.0]
    monkeypatch.setattr(video.time, "monotonic", lambda: mono[0])
    monkeypatch.setattr(video.time, "time", lambda: wall[0])
    dv._last_ts = 100000
    dv._last_pkt_mono = mono[0]
    mono[0] = 500.25
    wall[0] = 1_699_999_900.0
    sr = dv._sender_report()
    assert struct.unpack_from("!I", sr, 16)[0] == 100000 + int(0.25 * 90000)


def test_switch_source_compresses_replacement_gop_keeps_seq_nack_and_sends_sr(rig, monkeypatch):
    """Switching sources mid-stream must compress an 800 ms replacement GOP
    onto adjacent 90 kHz ticks (~66.8 ms advance instead of 866.7 ms), keep
    SSRC + monotonic SRTP seqs + pre-switch NACK cache, drop old-SSRC
    stragglers, and emit an immediate RTCP Sender Report."""
    dv, received, run, phone, ours, loop = rig
    # Never due: the event loop reads the clock faked below, so a 60 s timer set at
    # "200 s" would fire on a machine that has been up for 260 s, as a CI runner is.
    monkeypatch.setattr(video, "SR_INTERVAL", 1e9)
    clock = [200.0]

    def at(t: float, fn, *args):
        clock[0] = t
        with monkeypatch.context() as mp:
            mp.setattr(video.time, "monotonic", lambda: clock[0])
            run(fn, *args)

    at(200.0, dv.begin, [panel(10, 90000, IDR_A, marker=True, ssrc=0x1111)], [])
    at(200.0 + 1 / 15, dv.on_live, panel(11, 96000, P1, marker=True, ssrc=0x1111))
    before_rtp, _ = received()
    assert len(before_rtp) == 2
    first_sent_seq = seq(before_rtp[0])
    last_before_seq = seq(before_rtp[-1])
    last_before_ts = ts(before_rtp[-1])

    # Replacement GOP from a new encoder SSRC spanning 800 ms (13 frames @ 15 fps).
    new_gop = [
        panel(500 + i, 1000 + i * 6000, IDR_A if i == 0 else P1, marker=True, ssrc=0x2222)
        for i in range(13)
    ]
    at(200.0 + 1 / 15 + 0.005, dv.switch_source, new_gop, [])
    # Old-SSRC straggler must be dropped during OLD_STREAM_GRACE.
    at(200.0 + 1 / 15 + 0.01, dv.on_live, panel(12, 102000, P2, marker=True, ssrc=0x1111))
    # First live packet after the replacement GOP advances cleanly by 6000 ticks.
    at(200.0 + 2 / 15, dv.on_live, panel(513, 1000 + 13 * 6000, P2, marker=True, ssrc=0x2222))

    after_rtp, after_rtcp = received()
    assert dv.stats["late_dropped"] == 1
    assert len(after_rtp) == 14  # 13 replacement GOP + 1 live
    assert any(r[1] == 200 for r in after_rtcp), "immediate SR sent on switch_source"
    # Outgoing SSRC preserved and seqs strictly consecutive across the switch.
    assert all(struct.unpack_from("!I", p, 8)[0] == SSRC for p in after_rtp)
    seqs = [last_before_seq] + [seq(p) for p in after_rtp]
    for prev_s, cur_s in zip(seqs, seqs[1:], strict=False):
        assert ((cur_s - prev_s) & 0xFFFF) == 1
    # Replacement GOP compressed: 6000 ticks (1 frame) + 12 adjacent ticks = 6012 ticks (~66.8 ms).
    gop_advance = (ts(after_rtp[12]) - last_before_ts) & 0xFFFFFFFF
    assert gop_advance == video._FRAME_TICKS + 12
    assert ((ts(after_rtp[13]) - ts(after_rtp[12])) & 0xFFFFFFFF) == 6000

    # Pre-switch NACK cache entry is still preserved and retransmitted on NACK.
    # RFC 4585 NACK: 12-byte header (V/FMT/PT/len + sender SSRC + media SSRC) + 4-byte FCI (PID + BLP).
    nack = struct.pack("!BBHIIHH", 0x81, 205, 3, 0x5555, SSRC, first_sent_seq, 0)
    phone.sendto(dv.phone_rtcp.protect(nack), ours)
    loop.run_until_complete(asyncio.sleep(0.05))
    assert dv.stats["nack_we_had"] == 1 and dv.stats["retransmitted"] == 1

    # Empty switch_source([]) across a 1.5 s interruption advances RTP clock by
    # bounded elapsed wall time (matching SR extrapolation, not fixed 6000 ticks).
    prev_last_seq = dv._last_seq
    prev_last_ts = dv._last_ts
    prev_mono = dv._last_pkt_mono
    at(prev_mono + 0.05, dv.switch_source, [], [])
    # No premature SR before replacement packet arrives.
    _, mid_rtcp = received()
    assert mid_rtcp == []
    at(prev_mono + 1.5, dv.on_live, panel(42, 77777, IDR_A, marker=True, ssrc=0x3333))
    empty_rtp, empty_rtcp = received()
    assert len(empty_rtp) == 1
    assert any(r[1] == 200 for r in empty_rtcp)
    assert ((seq(empty_rtp[-1]) - prev_last_seq) & 0xFFFF) == 1
    assert ((ts(empty_rtp[-1]) - prev_last_ts) & 0xFFFFFFFF) == round(1.5 * 90000)


def test_switch_source_rejects_late_opening_sps_pps_and_preserves_srtp_uniqueness_across_wrap(
    monkeypatch,
):
    """H2: Across 16-bit sequence wraparound with a synthetic STAP-A prefix,
    late opening SPS/PPS packets arriving with panel_seq < backlog[0] must be
    dropped BEFORE SRTP encryption (never colliding with the prefix or prior
    stream indices), while legitimate missing middle fragments still recover
    and a single persistent SRTP receiver decrypts every packet cleanly."""
    import base64
    import os
    import socket

    from custom_components.vimar_intercom import homekit_media as hkm
    from custom_components.vimar_intercom.srtp import SRTPContext

    key_b64 = base64.b64encode(os.urandom(30)).decode()
    phone = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    phone.bind(("127.0.0.1", 0))
    phone.setblocking(False)
    ours = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    ours.bind(("127.0.0.1", 0))
    ours.setblocking(False)

    async def scenario():
        dv = video.DirectVideo(ours, phone.getsockname(), key_b64, SSRC, PT)
        # Position outgoing sequence right at the 16-bit wrap boundary (65534).
        dv._seq_off = (65534 - 10) & 0xFFFF
        await dv.open()
        dv.begin([panel(10, 90000, IDR_A, marker=True, ssrc=0x1111)], [])
        assert dv._last_seq == 65534

        # Replacement GOP has panel_seq 10 and 12 (missing middle fragment 11)
        # plus synthetic STAP-A prefix (outgoing 65535 -> wrap -> 0, 2).
        idr0 = panel(10, 5000, IDR_A, ssrc=0x2222)
        idr2 = panel(12, 5000, IDR_B, marker=True, ssrc=0x2222)
        stap = hkm._stap_a(SPS, PPS, idr0)
        dv.switch_source([idr0, idr2], [stap])
        assert dv._last_seq == 2
        orig_65535 = dv._sent[65535]
        orig_65534 = dv._sent[65534]

        # Late opening SPS (seq 9 -> would collide with prefix 65535) and
        # PPS (seq 8 -> would collide with prior stream 65534) MUST be dropped.
        dv.on_live(panel(9, 5000, SPS, ssrc=0x2222))
        dv.on_live(panel(8, 5000, PPS, ssrc=0x2222))
        # Duplicate of already-sent seq 10 (outgoing 0) MUST also be dropped.
        dv.on_live(idr0)
        assert dv.stats["late_dropped"] == 3
        assert dv._sent[65535] == orig_65535
        assert dv._sent[65534] == orig_65534

        # Legitimate missing fragment seq 11 (outgoing 1) STILL recovers!
        dv.on_live(panel(11, 5000, P1, ssrc=0x2222))
        # Next live frame seq 13 (outgoing 3) flows normally.
        dv.on_live(panel(13, 11000, P2, marker=True, ssrc=0x2222))

        # The Windows (proactor) transport sends its queue as the loop runs.
        await asyncio.sleep(0.1)
        # Single persistent SRTPContext decrypts EVERY emitted RTP packet with
        # zero replay rejections and strictly unique outgoing sequence numbers.
        rx = SRTPContext(key_b64)
        out_seqs: list[int] = []
        while True:
            try:
                raw = phone.recv(4096)
            except BlockingIOError:
                break
            if video.is_rtcp(raw):
                continue
            plain = rx.unprotect(raw)
            assert plain is not None, "SRTP receiver rejected packet (index reuse / replay!)"
            out_seqs.append(seq(plain))

        assert out_seqs == [65534, 65535, 0, 2, 1, 3]
        assert len(set(out_seqs)) == len(out_seqs)
        await dv.stop()

    try:
        asyncio.run(scenario())
    finally:
        phone.close()
        ours.close()



def test_sequence_history_survives_send_failure_and_reordered_cache_eviction(rig, monkeypatch):
    dv, _, run, *_ = rig
    monkeypatch.setattr(video, "SENT_KEEP", 4)
    run(dv.begin, [panel(10, 100, P1)], [])
    for n in (13, 11, 12, 14, 15, 16):
        dv.on_live(panel(n, 100, P1))
    # 13 was evicted in insertion order, but is still inside the sequence window.
    assert (13 + dv._seq_off) & 0xFFFF not in dv._sent
    dv.on_live(panel(13, 100, P2))
    assert dv.stats["packets"] == 7

    def fail(*_args):
        raise OSError("send failed")

    run(dv.switch_source, [], [])
    with monkeypatch.context() as mp:
        mp.setattr(dv._tr, "sendto", fail)
        dv.on_live(panel(20, 200, P1, ssrc=2))
    # The first packet consumed a sequence number even though sendto failed.
    dv.on_live(panel(20, 200, P2, ssrc=2))
    dv.on_live(panel(21, 6200, P1, ssrc=2))
    assert dv.stats["packets"] == 8
    assert dv.stats["late_dropped"] == 2
