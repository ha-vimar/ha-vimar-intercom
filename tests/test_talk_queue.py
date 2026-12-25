"""The voice queued for the panel is capped, so the delay cannot build up."""

import asyncio
import struct

import pytest

from custom_components.vimar_intercom import media_handler as media


def test_a_burst_keeps_only_the_newest_80_ms(monkeypatch):
    proto = media.RTPAudioProtocol()
    proto.remote_addr = ("198.51.100.7", 40000)
    monkeypatch.setattr(media, "audio_proto", proto)
    for i in range(50):                       # 1 s of voice at once (20 ms blocks)
        media.send_audio(bytes([i]) * 320)
    assert len(proto.tx_buf) == media._TX_MAX == 640
    assert proto.tx_buf[-1] == media.ulaw_encode(bytes([49]) * 2)[0], "newest kept"


def test_homehub_60ms_bursts_do_not_clip_opening_syllables(monkeypatch):
    """Home Hubs relaying remote HomeKit views negotiate 60 ms Opus packets
    (480 B μ-law per burst). With the default 640 B cap, two 60 ms bursts back
    to back clipped 320 B (40 ms = 33%); tx_cap_for(60) holds two bursts plus
    one 20 ms pacer slot (1120 B) with zero clipping while keeping 20 ms at 640 B."""
    assert media.tx_cap_for(20) == 640
    assert media.tx_cap_for(40) == 800
    assert media.tx_cap_for(60) == 1120

    proto = media.RTPAudioProtocol()
    proto.remote_addr = ("198.51.100.7", 40000)
    monkeypatch.setattr(media, "audio_proto", proto)
    cap = media.tx_cap_for(60)
    # Two 60 ms bursts (960 samples = 1920 PCM bytes -> 960 μ-law bytes) arrive together
    # due to Wi-Fi / HomeHub jitter or voice-decoder startup flush.
    for burst in (1, 2):
        media.send_audio(bytes([burst]) * 960, max_bytes=cap)
    assert len(proto.tx_buf) == 960, "neither 60 ms burst was clipped"
    # Standing backlog is still tightly bounded at 140 ms (1120 B).
    for burst in range(3, 10):
        media.send_audio(bytes([burst]) * 960, max_bytes=cap)
    assert len(proto.tx_buf) == 1120


def _speaking(monkeypatch):
    proto = media.RTPAudioProtocol()
    proto.remote_addr, proto.tx_enabled = ("198.51.100.7", 40000), True
    sent = []
    proto.send_rtp = sent.append
    monkeypatch.setattr(media, "audio_proto", proto)
    return proto, sent


def _pcm(value, frames=1):
    return struct.pack("<h", value) * 160 * frames


def _played(sent):
    """The level of each 20 ms the panel got (each test frame is one level)."""
    return [struct.unpack_from("<h", media.ulaw_decode(f))[0] for f in sent]


def _pacer(monkeypatch, turns):
    """Run the real pacer, one `turns` entry before each of its 20 ms ticks."""
    async def run():
        ticks = iter(turns)
        real_sleep = asyncio.sleep

        async def tick(_delay):
            await real_sleep(0)
            speak = next(ticks, None)
            if speak is None:
                raise asyncio.CancelledError
            speak()

        monkeypatch.setattr(media.asyncio, "sleep", tick)
        await media._tx_loop()

    asyncio.run(run())


def test_two_people_talking_at_once_are_mixed_not_queued(monkeypatch):
    """Two phones pressing Talk together shared one 80 ms queue: it filled at
    twice the speed the panel plays it, and half of both voices was dropped."""
    proto, sent = _speaking(monkeypatch)
    ann, bob = object(), object()

    def both():
        media.send_audio(_pcm(4000), source=ann)
        media.send_audio(_pcm(2000), source=bob)

    _pacer(monkeypatch, [both] * 50 + [lambda: None])
    levels = _played(sent)
    assert len(levels) == 51
    assert all(abs(level - 6000) < 300 for level in levels[:50]), "every frame holds both voices"
    assert levels[50] == 0, "nothing left behind: no delay built up"
    assert not proto.tx_buf and not proto.tx_over


def test_the_second_voice_joins_and_leaves_without_touching_the_first(monkeypatch):
    proto, sent = _speaking(monkeypatch)
    ann, bob = object(), object()

    def one():
        media.send_audio(_pcm(4000), source=ann)

    def both():
        one()
        media.send_audio(_pcm(-1000), source=bob)

    _pacer(monkeypatch, [one, one, both, both, one, one])
    assert [round(level / 1000) for level in _played(sent)] == [4, 4, 3, 3, 4, 4]


def test_a_mixed_voice_clips_instead_of_wrapping_round(monkeypatch):
    _proto, sent = _speaking(monkeypatch)
    ann, bob = object(), object()

    def both():
        media.send_audio(_pcm(30000), source=ann)
        media.send_audio(_pcm(30000), source=bob)

    _pacer(monkeypatch, [both])
    assert _played(sent)[0] > 31000


def test_each_speaker_has_their_own_cap_and_backlog(monkeypatch):
    """One phone's stall must not drop the other's words, nor count as theirs."""
    proto, _sent = _speaking(monkeypatch)
    ann, bob = object(), object()
    media.send_audio(_pcm(4000), source=ann)
    media.send_audio(_pcm(2000, frames=20), source=bob)
    assert media.voice_queued(proto, ann) == 160
    assert media.voice_queued(proto, bob) == media._TX_MAX
    assert media.voice_queued(proto, object()) == 0
    media._drop_voice(proto)
    assert media.voice_queued(proto, ann) == media.voice_queued(proto, bob) == 0


def test_a_lone_speaker_never_leaves_the_plain_queue(monkeypatch):
    """The usual case: one queue, no mixing, whoever speaks after whom."""
    proto, sent = _speaking(monkeypatch)
    monkeypatch.setattr(media, "_mix_voices", lambda *_a: pytest.fail("nobody to mix"))
    ann, bob = object(), object()
    _pacer(monkeypatch, [lambda: media.send_audio(_pcm(4000), source=ann),
                         lambda: media.send_audio(_pcm(2000), source=bob),
                         lambda: media.send_audio(_pcm(1000))])
    assert [round(level / 1000) for level in _played(sent)] == [4, 2, 1]
    assert not proto.tx_over


def test_part_of_a_frame_waits_for_the_rest(monkeypatch):
    """The browser's blocks are 43 ms, not a multiple of 20."""
    proto, sent = _speaking(monkeypatch)
    ann, card = object(), None

    def first():
        media.send_audio(_pcm(4000), source=ann)
        media.send_audio(_pcm(2000)[:100], source=card)

    def rest():
        media.send_audio(_pcm(2000)[100:], source=card)

    _pacer(monkeypatch, [first, rest])
    assert [round(level / 1000) for level in _played(sent)] == [4, 2]
    assert not proto.tx_over
