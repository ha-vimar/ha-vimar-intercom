"""A HomeKit view that opens and closes in awkward order leaves nothing behind.

Backing out of the live view within a couple of seconds sends the phone's
"stop" while start_stream is still waiting for the call. The old code closed
the sockets under it, then start_stream carried on and attached a dead video
sink for good, or left ffmpeg running. And three parties can close a session
(the phone, the panel hanging up, ffmpeg exiting), sometimes at once.
"""
import asyncio
import hashlib
import json
import os
import re
import socket
from types import SimpleNamespace

import pytest

from custom_components.vimar_intercom import homekit_accessory as hk
from custom_components.vimar_intercom import homekit_files as hkf  # noqa: E402
from custom_components.vimar_intercom.hub import (  # noqa: E402
    DOOR_BUSY,
    DOOR_QUEUED,
    DOOR_TIMEOUT,
    DOOR_UNCONFIRMED,
)

media = hk.media
from harness.homekit import (  # noqa: E402
    FakeBridge,
    FakeHass,
    FakeProc,
    FakeState,
    FakeTap,
    FakeTranscoder,
    FakeVideo,
    Hub,
    Notes,
    QRAcc,
    Req,
    Response,
    SetupHass,
    SetupHub,
)


def session():
    a, v = socket.socket(socket.AF_INET, socket.SOCK_DGRAM), socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    return {
        "id": "s1", "stream_idx": 0, "address": "10.0.0.5", "v_port": 5000, "a_port": 5002,
        "v_srtp_key": "k", "a_srtp_key": "k", "v_ssrc": 1, "a_ssrc": 2,
        "local_v_port": 1, "local_a_port": 2, "a_sock": a, "v_sock": v,
        "created": 0.0, "lock": asyncio.Lock(),
    }


@pytest.fixture
def acc(monkeypatch):
    FakeVideo.instances.clear()
    FakeBridge.instances.clear()
    FakeTap.instances.clear()
    procs = []
    gate = {"open": None}
    sinks = []

    async def spawn_ffmpeg(*_a, **_k):
        procs.append(FakeProc())
        return procs[-1]

    async def no_stderr(*_a):
        return None

    hkm = hk.hkm
    monkeypatch.setattr(hk, "DirectVideo", FakeVideo)
    monkeypatch.setattr(hk, "AudioBridge", FakeBridge)
    monkeypatch.setattr(hk, "log_stderr", no_stderr)
    monkeypatch.setattr(hk, "ffmpeg_binary", lambda: "ffmpeg")
    monkeypatch.setattr(hk, "HANGUP_GRACE", 0.0)
    monkeypatch.setattr(hk.asyncio, "create_subprocess_exec", spawn_ffmpeg)
    monkeypatch.setattr(hkm, "AudioTap", FakeTap)
    monkeypatch.setattr(hkm, "video_ready", lambda _hub: True)
    monkeypatch.setattr(hkm, "gop_has_keyframe", lambda: True)
    monkeypatch.setattr(hkm, "gop_for_direct_video", lambda: ([], []))
    monkeypatch.setattr(hkm, "add_video_sink", sinks.append)
    # Like the real one: removing a sink that is not there is not an error.
    monkeypatch.setattr(hkm, "remove_video_sink",
                        lambda sink, _proto=None: sink in sinks and sinks.remove(sink))
    monkeypatch.setattr(hk.sip, "ringing", lambda: False)

    gate["open"] = asyncio.Event()
    a = hk.VimarDoorbell.__new__(hk.VimarDoorbell)
    a._hub, a._hass, a._smooth, a._transcoder = Hub(gate), None, False, None
    a._answer_on_open, a._answered, a._tasks, a._last_frame = False, False, set(), None
    a._answering, a._transcoder_lock = False, asyncio.Lock()
    a._call_gen, a._closed = 0, False
    a.sessions = {}
    # pyhap 6.0 reads these two: neither option is on.
    a._global_operating_mode, a.support_talkback = None, False
    a.set_streaming_available = lambda _idx: None
    a.sinks = sinks
    return a, procs, gate


def closed(sock):
    return sock.fileno() == -1


def test_a_stop_during_start_closes_what_start_opened(acc):
    a, procs, gate = acc
    info = session()
    a_sock, v_sock = info["a_sock"], info["v_sock"]

    async def scenario():
        gate["open"] = asyncio.Event()
        start = asyncio.create_task(a.start_stream(info, {}))
        await asyncio.sleep(0.01)
        stop = asyncio.create_task(a.stop_stream(info))
        await asyncio.sleep(0.01)
        gate["open"].set()
        return await start, await stop

    started, _ = asyncio.run(scenario())
    # For pyhap it started and was then stopped: reporting a failure made it
    # delete the session that its own stop was about to delete (KeyError).
    assert started is True
    assert closed(a_sock) and closed(v_sock)
    assert a.sinks == [], "no dead video sink left behind"
    assert all(p.returncode is not None for p in procs), "no orphaned ffmpeg"


def test_three_closers_at_once_close_once(acc):
    a, procs, gate = acc
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {})
        a._hub.in_call = False
        await asyncio.gather(
            a.stop_stream(info),
            a._end_from_panel(info),
            a._close_session(info),
        )

    asyncio.run(scenario())
    assert [b.stopped for b in FakeBridge.instances] == [1]
    assert [v.stopped for v in FakeVideo.instances] == [1]
    assert procs[0].returncode is not None
    assert a.sinks == []


def test_a_normal_view_opens_and_closes(acc):
    a, procs, gate = acc
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        ok = await a.start_stream(info, {})
        sinks_while_open = list(a.sinks)
        await a.stop_stream(info)
        return ok, sinks_while_open

    ok, sinks = asyncio.run(scenario())
    assert ok is True and len(sinks) == 1
    assert a.sinks == []
    assert closed(info.get("a_sock") or socket.socket()) or "a_sock" not in info


def test_when_ffmpeg_exits_by_itself_the_phone_is_told(acc):
    """The watcher asks for the close and must survive it to free the slot."""
    a, procs, gate = acc
    info = session()
    freed = []
    a.set_streaming_available = freed.append

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {})
        a.sessions[info["id"]] = info
        procs[0].terminate()              # the panel hung up; ffmpeg exits
        for _ in range(100):
            if freed:
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert freed == [0]
    assert [b.stopped for b in FakeBridge.instances] == [1]


def test_no_pyhap_internal_is_overridden_by_accident():
    """pyhap's Camera has private methods of its own (``_start_stream`` parses
    the phone's request and then calls ``start_stream``). A helper with the
    same name silently replaced it, and no stream could start at all."""
    from pyhap.camera import Camera
    ours = {n for n in vars(hk.VimarDoorbell) if n.startswith("_") and not n.startswith("__")}
    theirs = {n for klass in Camera.__mro__ for n in vars(klass)
              if n.startswith("_") and not n.startswith("__")}
    assert ours & theirs == set()


def test_a_phone_request_goes_through_pyhap_into_our_stream(acc):
    """End to end on pyhap's own path: SetupEndpoints, then the selected
    stream configuration handed to pyhap's Camera._start_stream."""
    import uuid

    from pyhap import tlv
    from pyhap.camera import SELECTED_STREAM_CONFIGURATION_TYPES, SETUP_TYPES, STREAMING_STATUS
    from test_homekit_endpoints import _Mgmt, phone_request

    a, procs, gate = acc
    a.stream_address, a.stream_address_isv6 = "127.0.0.1", b"\x00"
    a._management = [_Mgmt()]
    a._streaming_status = [STREAMING_STATUS["AVAILABLE"]]
    sid = uuid.uuid4()
    a.set_endpoints(phone_request(sid))
    selected = {SELECTED_STREAM_CONFIGURATION_TYPES["SESSION"]:
                tlv.encode(SETUP_TYPES["SESSION_ID"], sid.bytes)}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        await hk.Camera._start_stream(a, selected, False)
        info = a.sessions[sid]
        await a.stop_stream(info)

    asyncio.run(scenario())
    assert a._streaming_status[0] == STREAMING_STATUS["STREAMING"]
    assert procs, "our start_stream ran and launched ffmpeg"


def test_the_gate_never_claims_to_be_locked(monkeypatch):
    """The intercom only pulses the strike: it cannot know the gate is shut.
    After opening, the lock rests at 'unknown', not 'secured' (which iOS
    announced as 'locked again')."""
    a = hk.VimarDoorbell.__new__(hk.VimarDoorbell)

    class Char:
        def __init__(self):
            self.values = []

        def set_value(self, v):
            self.values.append(v)

    class Hub:
        async def async_door(self, **_k):
            return True, "opened", 200

    a._hub, a._char_lock_current, a._char_lock_target = Hub(), Char(), Char()
    monkeypatch.setattr(hk, "GATE_RELOCK_SECONDS", 0)
    asyncio.run(a._open_gate())
    assert a._char_lock_current.values == [hk.LOCK_UNSECURED, hk.LOCK_UNKNOWN]
    assert hk.LOCK_SECURED not in a._char_lock_current.values
    assert a._char_lock_target.values == [hk.LOCK_SECURED], "the next tap opens again"


def test_a_gate_that_did_not_open_is_never_shown_open(monkeypatch, caplog):
    """The intercom refused (or the relay is down): the Home app must not show
    the gate as unlocked, and the next tap must try again."""
    a = hk.VimarDoorbell.__new__(hk.VimarDoorbell)

    class Char:
        def __init__(self):
            self.values = []

        def set_value(self, v):
            self.values.append(v)

    class Hub:
        async def async_door(self, **_k):
            return False, "timeout", 408

    a._hub, a._char_lock_current, a._char_lock_target = Hub(), Char(), Char()
    monkeypatch.setattr(hk, "GATE_RELOCK_SECONDS", 30)        # never waited on a failure
    asyncio.run(asyncio.wait_for(a._open_gate(), 2))
    assert a._char_lock_current.values == [hk.LOCK_UNKNOWN]
    assert a._char_lock_target.values == [hk.LOCK_SECURED]
    assert any(r.levelname == "ERROR" and "timeout 408" in r.getMessage() for r in caplog.records)


def _gate_with_result(result, code):
    """A HomeKit gate whose door command ends with (False, result, code)."""
    a = hk.VimarDoorbell.__new__(hk.VimarDoorbell)

    class Char:
        def __init__(self):
            self.values = []

        def set_value(self, v):
            self.values.append(v)

    class Hub:
        async def async_door(self, **_k):
            return False, result, code

    a._hub, a._char_lock_current, a._char_lock_target = Hub(), Char(), Char()
    return a


@pytest.mark.parametrize(("result", "code"), [
    (hk.DOOR_ERROR, 486),          # the intercom answered with a SIP error
    (hk.DOOR_NOT_REGISTERED, None),  # never sent
    (hk.DOOR_SEND_FAILED, None),     # never sent
])
def test_a_refused_gate_shows_jammed_then_unknown(monkeypatch, result, code):
    """#236: the Home app must tell a refused open from a success. The command
    certainly did not open the gate, so it is jammed for a few seconds, then
    unknown as after any open, and the next tap tries again."""
    a = _gate_with_result(result, code)
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(hk.asyncio, "sleep", fake_sleep)
    asyncio.run(a._open_gate())
    assert a._char_lock_current.values == [hk.LOCK_JAMMED, hk.LOCK_UNKNOWN]
    assert hk.LOCK_UNSECURED not in a._char_lock_current.values, "never shown open"
    assert a._char_lock_target.values == [hk.LOCK_SECURED], "the next tap opens again"
    assert slept == [hk.GATE_JAMMED_SECONDS]


@pytest.mark.parametrize(("result", "code"), [
    (DOOR_TIMEOUT, None),      # no answer over local UDP
    (DOOR_UNCONFIRMED, 408),   # the cloud relay may still deliver it
    (DOOR_QUEUED, 202),        # the relay queued it
    (DOOR_BUSY, None),         # another door command is still in flight
])
def test_an_unanswered_gate_is_never_jammed(monkeypatch, result, code):
    """With no answer the gate may still open (or another command may open it):
    a jammed tile would be wrong, so it goes straight back to unknown."""
    a = _gate_with_result(result, code)
    monkeypatch.setattr(hk, "GATE_JAMMED_SECONDS", 30)        # never waited here
    asyncio.run(asyncio.wait_for(a._open_gate(), 2))
    assert a._char_lock_current.values == [hk.LOCK_UNKNOWN]
    assert a._char_lock_target.values == [hk.LOCK_SECURED]


# ─── answering a ring and hanging up (rebased on v1.0.9) ──────────────────────

def _ringing(monkeypatch, a):
    state = {"ringing": True}
    monkeypatch.setattr(hk.sip, "ringing", lambda: state["ringing"])
    a._hub.in_call = False

    async def answer():
        a._hub.log.append("answer")
        a._hub.in_call, state["ringing"] = True, False
        return True, "ok"

    a._hub.async_answer = answer
    return state


def _open_view(a, gate, info):
    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {})
        # Answer on open runs beside the opening: let it land before
        # asyncio.run cancels whatever is still pending.
        answers = [t for t in a._tasks if "_answer_for" in t.get_coro().__qualname__]
        await asyncio.gather(*answers)
    asyncio.run(scenario())


def _close(a, info):
    """The phone closes the view; then whatever the close spawned (the
    hang-up is its own task) runs to the end."""
    async def scenario():
        await a.stop_stream(info)
        while a._tasks:
            await asyncio.gather(*a._tasks)
    asyncio.run(scenario())


def test_a_ring_is_previewed_without_answering_until_talk(acc, monkeypatch):
    """Default mode: opening the view never steals the ring from the Tab."""
    a, procs, gate = acc
    _ringing(monkeypatch, a)
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {})
        assert "answer" not in a._hub.log, "the view alone does not answer"
        FakeBridge.instances[0].on_first_voice()   # the user presses Talk
        await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert a._hub.log.count("answer") == 1 and a._answered


def test_answer_on_open_answers_as_the_view_opens(acc, monkeypatch):
    a, procs, gate = acc
    _ringing(monkeypatch, a)
    a._answer_on_open = True
    _open_view(a, gate, session())
    assert a._hub.log.count("answer") == 1


def test_answer_on_open_does_not_hold_the_view(acc, monkeypatch):
    """The answer is a round trip through the relay: the view goes on opening
    meanwhile, and the answer still lands."""
    a, procs, gate = acc
    _ringing(monkeypatch, a)
    a._hub.video_active = True
    a._answer_on_open = True
    release = asyncio.Event()
    answer = a._hub.async_answer

    async def slow_answer():
        await release.wait()
        return await answer()
    monkeypatch.setattr(a._hub, "async_answer", slow_answer)
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await asyncio.wait_for(a.start_stream(info, {}), 2)
        assert "answer" not in a._hub.log, "the view opened first"
        release.set()
        await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert a._hub.log.count("answer") == 1 and "answer" in info["timeline"]


def test_closing_the_last_view_of_an_answered_ring_hangs_up(acc, monkeypatch):
    """The Home app has no hang-up button: closing the view ends the call."""
    a, procs, gate = acc
    _ringing(monkeypatch, a)
    a._answer_on_open = True
    info = session()
    _open_view(a, gate, info)
    _close(a, info)
    assert a._hub.log == ["opened", "answer", "closed", "hangup"]


def test_an_answer_that_fails_can_be_tried_again(acc, monkeypatch, caplog):
    """The relay refused the 200 OK: the view is not marked answered (closing it
    must not hang up a ring the Tab can still take), and the next Talk retries."""
    a, procs, gate = acc
    _ringing(monkeypatch, a)
    answer = a._hub.async_answer
    tries = []

    async def flaky():
        tries.append(1)
        if len(tries) == 1:
            return False, "relay busy"
        return await answer()

    a._hub.async_answer = flaky
    asyncio.run(a._answer("Talk"))
    assert not a._answered and not a._answering
    assert any(r.levelname == "WARNING" and "relay busy" in r.getMessage() for r in caplog.records)
    a.sessions = {"s1": {"proc": FakeProc()}}                  # the view is still open
    asyncio.run(a._answer("Talk"))
    assert a._answered and len(tries) == 2


def test_a_hang_up_that_raises_is_logged(acc, caplog):
    a, procs, gate = acc

    async def broken():
        raise ConnectionError("relay gone")

    a._hub.async_hangup = broken
    asyncio.run(a._hang_up())
    assert "hanging up failed" in caplog.text


def test_closing_a_preview_leaves_the_ring_alone(acc, monkeypatch):
    """Not answered: the Tab and the app can still pick the ring up."""
    a, procs, gate = acc
    _ringing(monkeypatch, a)
    info = session()
    _open_view(a, gate, info)
    _close(a, info)
    assert a._hub.log == ["opened", "closed"]


def test_an_auto_call_ends_with_its_last_view(acc):
    """v1.0.9 waits 30 s before ending an auto-call; HomeKit ends it at once."""
    a, procs, gate = acc
    a._hub._auto_called = True
    info = session()
    _open_view(a, gate, info)
    _close(a, info)
    assert a._hub.log[-1] == "hangup"


def test_another_viewer_keeps_the_call(acc):
    a, procs, gate = acc
    a._hub._auto_called = True
    info = session()
    _open_view(a, gate, info)
    a._hub._stream_viewers += 1          # someone else still watches /av
    _close(a, info)
    assert "hangup" not in a._hub.log


def test_the_audio_tap_follows_the_view(acc):
    a, procs, gate = acc
    info = session()
    _open_view(a, gate, info)
    tap = FakeTap.instances[0]
    assert tap.attached and not tap.closed
    _close(a, info)
    assert tap.closed


def _failed_start(a, gate, info):
    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        return await a.start_stream(info, {})
    return asyncio.run(scenario())


def test_a_refused_view_gives_its_viewer_place_back(acc):
    """stream_opened counts the viewer even when it says no call is coming (the
    quick-reopen pause, not registered). pyhap drops a failed start without
    calling stop_stream, so the place is given back by the start itself."""
    a, _procs, gate = acc
    a._hub.open_result = False
    info = session()
    assert _failed_start(a, gate, info) is False
    assert a._hub._stream_viewers == 0
    assert a._hub.log == ["opened", "closed"]
    assert "a_sock" not in info and "v_sock" not in info


def test_a_view_that_gets_no_call_releases_everything(acc, monkeypatch):
    a, _procs, gate = acc
    monkeypatch.setattr(hk, "CALL_WAIT", 0.05)
    a._hub.video_active = a._hub.in_call = False
    info = session()
    assert _failed_start(a, gate, info) is False
    assert a._hub._stream_viewers == 0
    assert "a_sock" not in info and "v_sock" not in info


# ─── a start that fails with an exception ─────────────────────────────────────

def _boom(*_a, **_k):
    raise OSError("boom")


async def _aboom(*_a, **_k):
    raise OSError("boom")


@pytest.mark.parametrize("where", ["video", "tap", "bridge", "ffmpeg"])
def test_an_exception_while_opening_releases_everything(acc, monkeypatch, where):
    """Only a cancellation was handled: any other exception (ffmpeg missing, a
    socket refused) left the viewer counted, the sockets open and the video
    sink on the hub's protocol, which lives as long as the hub: every later
    call streamed to that phone."""
    a, procs, gate = acc
    if where == "video":
        monkeypatch.setattr(FakeVideo, "open", _aboom)
    elif where == "tap":
        monkeypatch.setattr(hk.hkm, "AudioTap", _boom)
    elif where == "bridge":
        monkeypatch.setattr(FakeBridge, "start", _aboom)
    else:
        monkeypatch.setattr(hk.asyncio, "create_subprocess_exec", _aboom)
    info = session()
    a_sock, v_sock = info["a_sock"], info["v_sock"]
    assert _failed_start(a, gate, info) is False
    assert a._hub._stream_viewers == 0 and a._hub.log == ["opened", "closed"]
    assert a.sinks == [], "no video sink left on the hub's protocol"
    assert closed(a_sock) and closed(v_sock)
    assert all(v.stopped == 1 for v in FakeVideo.instances)
    assert all(b.stopped == 1 for b in FakeBridge.instances)
    assert all(t.closed for t in FakeTap.instances)


def test_an_encoder_that_fails_to_start_releases_the_view(acc, monkeypatch):
    a, procs, gate = acc
    FakeTranscoder.instances.clear()
    FakeTranscoder.gate = None
    monkeypatch.setattr(hk, "Transcoder", FakeTranscoder)
    monkeypatch.setattr(hk.hkm, "parameter_sets", lambda: (None, None))
    monkeypatch.setattr(FakeTranscoder, "start", _aboom)
    a._smooth = True
    info = session()
    assert _failed_start(a, gate, info) is False
    assert FakeTranscoder.instances[0].stopped, "its ffmpeg may already run"
    assert a._hub._stream_viewers == 0 and a.sinks == []


def test_a_stale_session_is_released_through_the_close(acc):
    """A prepared session that never started goes through the normal close:
    closing its sockets alone left anything else of it (the hub's viewer, a
    video sink) behind."""
    a, procs, gate = acc
    info = session()
    info["viewer"] = True
    a._hub._stream_viewers = 1
    video = FakeVideo()
    info["video"] = video
    a.sinks.append(video.on_live)
    info["video_detach"] = lambda: a.sinks.remove(video.on_live)
    info["created"] = hk.time.monotonic() - 61
    a.sessions[info["id"]] = info

    async def scenario():
        a._drop_stale_sessions()
        await asyncio.gather(*a._tasks)

    asyncio.run(scenario())
    assert a.sessions == {}
    assert a._hub._stream_viewers == 0 and a.sinks == [] and video.stopped == 1
    assert "a_sock" not in info and "v_sock" not in info


def test_a_view_closed_while_the_call_was_placed_does_not_answer(acc, monkeypatch):
    """The phone backed out while the hub waited in stream_opened. With the
    video already there, nothing checked: the view went on to answer the ring
    in answer-on-open mode."""
    a, procs, gate = acc
    _ringing(monkeypatch, a)
    a._hub.video_active = True
    a._answer_on_open = True
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        start = asyncio.create_task(a.start_stream(info, {}))
        await asyncio.sleep(0.01)
        stop = asyncio.create_task(a.stop_stream(info))
        await asyncio.sleep(0.01)
        gate["open"].set()
        await start
        await stop

    asyncio.run(scenario())
    assert "answer" not in a._hub.log
    assert a._hub._stream_viewers == 0 and procs == []


def test_the_close_does_not_wait_for_the_hang_up(acc):
    """The hang-up ran inside the session's close, under its lock: a BYE the
    cloud never answers held the close (and the next view) for ~5 s."""
    a, procs, gate = acc
    a._hub._auto_called = True
    info = session()
    _open_view(a, gate, info)
    never = []

    async def scenario():
        answered = asyncio.Event()

        async def slow_hangup():
            a._hub.log.append("hangup")
            never.append(1)
            await answered.wait()               # the cloud never answers

        a._hub.async_hangup = slow_hangup
        await asyncio.wait_for(a.stop_stream(info), 1.0)
        await asyncio.sleep(0.01)
        for t in a._tasks:
            t.cancel()

    asyncio.run(scenario())
    assert a._hub.log[-1] == "hangup" and never


# ─── the call ends while a view is still starting ─────────────────────────────

def test_the_end_of_the_call_closes_a_view_still_starting(acc):
    """The call ended while the view waited for it: the view came up anyway,
    frozen and silent, and kept its place among the hub's viewers."""
    a, procs, gate = acc
    info = session()
    a.sessions[info["id"]] = info

    async def scenario():
        gate["open"] = asyncio.Event()
        start = asyncio.create_task(a.start_stream(info, {}))
        await asyncio.sleep(0.01)                 # blocked in stream_opened
        assert a._hub._stream_viewers == 1
        a.on_video_ended()
        await asyncio.sleep(0.01)
        gate["open"].set()
        started = await start
        for _ in range(100):
            if "closed" in a._hub.log:
                break
            await asyncio.sleep(0.01)
        return started

    assert asyncio.run(scenario()) is True, "for pyhap: started, then stopped"
    assert procs == [], "no ffmpeg for a call that is over"
    assert a._hub._stream_viewers == 0
    assert FakeTap.instances == [] and a.sinks == []


def test_a_cancelled_start_gives_the_viewer_back(acc):
    a, procs, gate = acc
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        start = asyncio.create_task(a.start_stream(info, {}))
        await asyncio.sleep(0.01)                 # the hub counted, then waits
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        for _ in range(100):
            if "closed" in a._hub.log:
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert a._hub._stream_viewers == 0
    assert closed(info["a_sock"] if "a_sock" in info else socket.socket()) or "a_sock" not in info


def test_a_failing_close_still_gives_the_viewer_back(acc):
    a, procs, gate = acc
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {})

        async def broken():
            raise RuntimeError("bridge stop failed")
        FakeBridge.instances[0].stop = broken
        with pytest.raises(RuntimeError):
            await a.stop_stream(info)

    asyncio.run(scenario())
    assert a._hub._stream_viewers == 0 and a._hub.log[-1] == "closed"


def test_a_view_closed_while_answering_hangs_up(acc, monkeypatch):
    """Talk pressed, then the view closed before the panel confirmed the
    answer: the close found nothing answered, and the call stayed up."""
    a, procs, gate = acc
    state = _ringing(monkeypatch, a)
    release = asyncio.Event
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {})
        slow = release()

        async def answer():
            a._hub.log.append("answer")
            await slow.wait()
            a._hub.in_call, state["ringing"] = True, False
            return True, "ok"
        a._hub.async_answer = answer
        FakeBridge.instances[0].on_first_voice()   # Talk
        FakeBridge.instances[0].on_first_voice()   # a second packet: still one answer
        await asyncio.sleep(0.01)
        await a.stop_stream(info)
        slow.set()
        for _ in range(100):
            if "hangup" in a._hub.log:
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert a._hub.log == ["opened", "answer", "closed", "hangup"]


def test_sessions_we_closed_are_forgotten(acc, monkeypatch):
    a, procs, gate = acc
    info = session()
    a.sessions[info["id"]] = info
    _open_view(a, gate, info)
    asyncio.run(a._end_from_panel(info))        # the phone never sends its stop
    a._drop_stale_sessions()
    assert info["id"] in a.sessions, "pyhap may still be about to delete it"
    info["closed_at"] -= 61
    a._drop_stale_sessions()
    assert a.sessions == {}


def test_the_stream_start_logs_its_timeline(acc, monkeypatch, caplog):
    """Measurement discipline: one INFO line says where the opening time went,
    and every stage is a DEBUG mark from the same origin."""
    a, procs, gate = acc
    _ringing(monkeypatch, a)
    a._answer_on_open = True
    info = session()
    with caplog.at_level("DEBUG", logger=hk.__name__):
        _open_view(a, gate, info)
    started = [r.getMessage() for r in caplog.records
               if r.levelname == "INFO" and "stream started" in r.getMessage()]
    assert len(started) == 1
    line = started[0]
    assert " ms (stream_opened " in line
    for stage in ("call", "keyframe", "video begin", "ffmpeg"):
        assert f"{stage} " in line and stage in info["timeline"], stage
    # The answer runs beside the opening, so it may land before or after
    # this line (test_answer_on_open_does_not_hold_the_view checks its mark).
    assert a._hub.log.count("answer") == 1
    order = list(info["timeline"])
    assert order.index("call") < order.index("keyframe") < order.index("ffmpeg")
    marks = [r.getMessage() for r in caplog.records
             if r.levelname == "DEBUG" and "timeline" in r.getMessage()]
    assert any("timeline ffmpeg +" in m for m in marks)
    FakeBridge.instances[0].on_first_voice()
    assert "first voice" in info["timeline"]
    caplog.clear()
    with caplog.at_level("INFO", logger=hk.__name__):
        FakeBridge.instances[0].on_first_audio()
    assert "first audio" in info["timeline"]
    assert any("first audio to the phone" in r.getMessage() and "stream_opened " in r.getMessage()
               for r in caplog.records if r.levelname == "INFO")
    _close(a, info)


def test_the_views_ffmpeg_reads_the_tap_on_loopback_only(acc, monkeypatch):
    """ffmpeg 8.1 bound the RTCP port of an SDP input on 0.0.0.0."""
    a, procs, gate = acc
    cmds = []

    async def spawn(*args, **_kw):
        cmds.append(args)
        procs.append(FakeProc())
        return procs[-1]

    monkeypatch.setattr(hk.asyncio, "create_subprocess_exec", spawn)
    info = session()
    _open_view(a, gate, info)
    args = cmds[0]
    i = args.index("/tmp/x.sdp")
    assert args[i - 3:i] == ("-localaddr", "127.0.0.1", "-i")
    assert args[args.index("-analyzeduration") + 1] == "0"
    assert args[args.index("-probesize") + 1] == "32"
    assert args[args.index("-max_delay") + 1] == "60000"
    _close(a, info)


def test_homehub_60ms_audio_uses_wider_tx_cap(acc, monkeypatch):
    """A Home Hub relaying remote views negotiates a_packet_time=60 ms:
    _open_audio wires a 1120 B TX cap instead of clipping against 640 B."""
    a, procs, gate = acc
    captured = []

    class CapBridge(FakeBridge):
        def __init__(self, *args, on_first_voice=None):
            captured.append(args[4])
            super().__init__(*args, on_first_voice=on_first_voice)

    monkeypatch.setattr(hk, "AudioBridge", CapBridge)
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {"a_packet_time": 60})
        await a.stop_stream(info)

    asyncio.run(scenario())
    assert len(captured) == 1
    assert captured[0].func is media.send_audio
    assert captured[0].keywords == {"max_bytes": media.tx_cap_for(60)}


# ─── the shared encoder follows the call ──────────────────────────────────────

@pytest.fixture
def transcoding(acc, monkeypatch):
    a, procs, gate = acc
    FakeTranscoder.instances.clear()
    FakeTranscoder.gate = None
    monkeypatch.setattr(hk, "Transcoder", FakeTranscoder)
    monkeypatch.setattr(hk.hkm, "parameter_sets", lambda: (None, None))
    monkeypatch.setattr(media, "video_proto", object())
    a._smooth = True
    return a


def test_an_encoder_still_starting_when_the_call_ends_is_stopped(transcoding):
    """It was not in self._transcoder yet, so the end of the call missed it and
    the next call reused it: fed by the old call, showing the old visitor."""
    a = transcoding

    async def scenario():
        FakeTranscoder.gate = asyncio.Event()
        warming = asyncio.create_task(a._ensure_transcoder())
        await asyncio.sleep(0.01)
        a.on_video_ended()
        FakeTranscoder.gate.set()
        await warming
        for _ in range(100):
            if FakeTranscoder.instances[0].stopped:
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert FakeTranscoder.instances[0].stopped
    assert a._transcoder is None


def test_the_next_call_gets_its_own_encoder(transcoding):
    """media_handler's video protocol is one per hub: the next call feeds the
    SAME protocol, so the protocol cannot tell the calls apart. The end of the
    call can: an encoder of the previous call shows the previous visitor."""
    a = transcoding
    proto = media.video_proto

    async def scenario():
        first = await a._ensure_transcoder()
        assert await a._ensure_transcoder() is first, "same call: shared"
        a.on_video_ended()                       # the call ends...
        await asyncio.sleep(0.01)
        second = await a._ensure_transcoder()    # ...and the next one starts
        return first, second

    first, second = asyncio.run(scenario())
    assert media.video_proto is proto, "the protocol never changed"
    assert second is not first and first.stopped and not second.stopped


def test_an_encoder_the_end_of_the_call_missed_is_not_reused(transcoding):
    """The stop spawned at the end of the call may not have run yet: the
    generation alone makes the next call build its own encoder."""
    a = transcoding

    async def scenario():
        first = await a._ensure_transcoder()
        a._call_gen += 1                         # the call ended, the stop not run
        second = await a._ensure_transcoder()
        return first, second

    first, second = asyncio.run(scenario())
    assert second is not first and first.stopped


def _ring(a, monkeypatch, video_flowing):
    video = {"ready": video_flowing}
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video["ready"])
    a._hub.in_call = False
    a._char_ring = a._char_ring_switch = type("C", (), {"set_value": lambda *_: None})()

    async def scenario():
        video["ready"] = True
        first = await a._ensure_transcoder()
        video["ready"] = video_flowing
        a.ring()
        video["ready"] = True                    # the ring's early media arrives
        await asyncio.gather(*a._tasks)          # the ring's prewarm
        return first

    return asyncio.run(scenario())


def test_a_new_ring_does_not_reuse_the_previous_visitors_encoder(transcoding, monkeypatch):
    a = transcoding
    first = _ring(a, monkeypatch, video_flowing=False)
    assert first.stopped and a._transcoder is not first and a._transcoder is not None


def test_a_ring_during_this_visitors_video_keeps_the_encoder(transcoding, monkeypatch):
    """A second press while the preview plays: the open views read this
    encoder, and replacing it would freeze them."""
    a = transcoding
    first = _ring(a, monkeypatch, video_flowing=True)
    assert not first.stopped and a._transcoder is first


def test_no_encoder_without_call_video(transcoding, monkeypatch):
    """The call ended between the view's start and its encoder: an encoder
    started then reads the next call's packets, or nothing."""
    a = transcoding
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: False)
    assert asyncio.run(a._ensure_transcoder()) is None
    assert FakeTranscoder.instances == []


def test_no_encoder_for_a_view_that_is_closing(transcoding):
    a = transcoding
    assert asyncio.run(a._ensure_transcoder({"stopping": True})) is None
    assert FakeTranscoder.instances == []


def test_no_encoder_once_homekit_is_off(transcoding):
    a = transcoding
    a._closed = True
    assert asyncio.run(a._ensure_transcoder()) is None
    assert FakeTranscoder.instances == []


def test_an_encoder_start_cancelled_midway_is_stopped(transcoding):
    """start_stream cancelled while ffmpeg was already spawned: the encoder
    was nobody's, and ran until Home Assistant restarted."""
    a = transcoding

    async def scenario():
        FakeTranscoder.gate = asyncio.Event()
        warming = asyncio.create_task(a._ensure_transcoder())
        await asyncio.sleep(0.01)
        warming.cancel()
        with pytest.raises(asyncio.CancelledError):
            await warming

    asyncio.run(scenario())
    assert FakeTranscoder.instances[0].stopped and a._transcoder is None


# ─── pairing ───────────────────────────────────────────────────────────────────

def test_the_setup_code_never_goes_to_stdout(capsys):
    """pyhap prints the code and a QR to stdout when unpaired: straight into
    Home Assistant's container log."""
    a = hk.VimarDoorbell.__new__(hk.VimarDoorbell)
    a.driver = type("D", (), {"state": type("S", (), {"pincode": b"123-45-678",
                                                      "setup_id": "ABCD"})()})()
    a.category = hk.CATEGORY_VIDEO_DOOR_BELL
    a.setup_message()
    out = capsys.readouterr()
    assert "123-45-678" not in out.out + out.err


def test_unpairing_rotates_the_setup_code(tmp_path, monkeypatch, assert_private_mode):
    """The old code was in the notification, maybe in a screenshot or with a
    previous owner. After the last controller removes the intercom, only a
    new code pairs it again."""
    (tmp_path / ".storage").mkdir()
    hass = FakeHass(tmp_path)
    _state, pin_path = hkf.homekit_files(hass, "e1")
    old = hk._load_or_create_pin(pin_path)
    shown = []
    monkeypatch.setattr(hk, "_show_pairing", lambda _h, _e, _acc, pin: shown.append(pin))
    driver = type("D", (), {})()
    driver.state = type("S", (), {"pincode": old.encode()})()
    changed = hk._pairing_callback(
        hass, {"acc": object(), "driver": driver, "entry_id": "e1"}, pin_path)

    async def scenario():
        changed(False)
        new = driver.state.pincode.decode()      # at once, before any await
        await asyncio.gather(*hass.tasks)
        return new

    new = asyncio.run(scenario())
    assert new != old and shown == [new]
    assert hk._load_or_create_pin(pin_path) == new, "and it survives a restart"
    assert_private_mode(tmp_path / ".storage" / "vimar_intercom.e1.homekit.pin")


def test_the_qr_follows_the_new_code(tmp_path, monkeypatch):
    """pyhap builds the QR payload from driver.state.pincode."""
    pytest.importorskip("base36")
    driver = type("D", (), {})()
    driver.state = type("S", (), {"pincode": b"111-22-333", "setup_id": "ABCD"})()
    a = hk.VimarDoorbell.__new__(hk.VimarDoorbell)
    a.driver, a.category = driver, hk.CATEGORY_VIDEO_DOOR_BELL
    before = a.xhm_uri()
    hk._rotate_pin(driver)
    assert a.xhm_uri() != before


def test_deleting_the_entry_deletes_its_pairing(tmp_path):
    (tmp_path / ".storage").mkdir()
    hass = FakeHass(tmp_path)
    for path in hkf.homekit_files(hass, "e1") + hkf.homekit_files(hass, "e2"):
        open(path, "w").close()
    hkf.remove_homekit_files(hass, "e1")
    hkf.remove_homekit_files(hass, "e1")          # twice: nothing left, no error
    assert sorted(p.name for p in (tmp_path / ".storage").iterdir()) == [
        "vimar_intercom.e2.homekit.pin", "vimar_intercom.e2.homekit.state"]


# ─── pairing stays with administrators ─────────────────────────────────────────

@pytest.fixture
def notes(monkeypatch):
    n = Notes()
    monkeypatch.setattr(hk, "persistent_notification", n)
    monkeypatch.setattr(hk, "_qr_svg", lambda uri: b"<svg>" + uri.encode() + b"</svg>")
    return n


def test_the_setup_code_is_not_in_the_notification(tmp_path, notes):
    """A persistent notification is shown to every user: with the code in it,
    anyone could pair and get video, Talk and the gate, past allowed_users."""
    hass = FakeHass(tmp_path)
    hk._show_pairing(hass, "e1", QRAcc(), "123-45-678")
    (_title, text), = notes.shown.values()
    assert "123-45-678" not in text and "homekit_qr" not in text
    assert "Configure → HomeKit" in text
    info = hass.data[hk.HOMEKIT_DATA]["pairing"]["e1"]
    assert info["pin"] == "123-45-678" and info["svg"] and info["token"]
    hk._hide_pairing(hass, "e1")
    assert notes.shown == {} and hass.data[hk.HOMEKIT_DATA]["pairing"] == {}


def _user(admin):
    return type("U", (), {"is_admin": admin})()


def test_the_qr_is_for_administrators_only(tmp_path, notes, monkeypatch):
    monkeypatch.setattr(hk, "web", type("W", (), {"Response": Response}))
    hass = FakeHass(tmp_path)
    hk._show_pairing(hass, "e1", QRAcc(), "123-45-678")
    token = hass.data[hk.HOMEKIT_DATA]["pairing"]["e1"]["token"]
    view = hk._PairingQRView(hass)
    assert view.requires_auth is True

    def get(user, t):
        return asyncio.run(view.get(Req(user, t)))

    assert get(_user(False), token).status == 403, "a user who is not admin"
    assert get(None, token).status == 403
    assert get(_user(True), "wrong").status == 404
    ok = get(_user(True), token)
    assert ok.status == 200 and ok.body.startswith(b"<svg>")
    hk._hide_pairing(hass, "e1")
    assert get(_user(True), token).status == 404, "paired or turned off: gone"


def _driver(**callbacks):
    d = hk._Driver.__new__(hk._Driver)
    d.state = FakeState()
    d.async_persist = lambda: None
    d.accessory = None                              # pyhap 5.2 reads these three
    d._failed_pairing_attempts = 0
    d._pairing_lockout_until = 0.0
    d._direct_connections = {}                      # and 6.0 these two
    d._connection_generation = 0
    d._pair_failures = 0
    d._on_pairing_change = callbacks.get("changed", lambda _p: None)
    d._on_pair_failures = callbacks.get("failures")
    return d


def test_unpairing_one_of_two_controllers_keeps_the_code():
    changes = []
    d = _driver(changed=changes.append)
    d.state.clients = 2
    d.unpair("uuid-1")
    assert changes == [], "another controller is still paired: no new code"
    d.unpair("uuid-2")
    assert changes == [False]


def test_a_pairing_resets_the_count_and_hides_the_code(monkeypatch):
    """Paired: the notification with the code goes away and the wrong codes
    counted so far do not carry over. A refused pairing changes nothing."""
    changes = []
    d = _driver(changed=changes.append)
    result = {"ok": False}
    monkeypatch.setattr(hk.AccessoryDriver, "pair", lambda self, *_a: result["ok"])
    d._pair_failures = 4
    assert d.pair(b"user", b"key", b"\x01") is False
    assert changes == [] and d._pair_failures == 4
    result["ok"] = True
    assert d.pair(b"user", b"key", b"\x01") is True
    assert changes == [True] and d._pair_failures == 0


def test_ten_wrong_codes_in_a_row_change_the_code():
    """pyhap has no limit on pairing attempts before 5.2, and only a pause from
    5.2 on: the eight digits could be tried one after another."""
    tripped = []
    d = _driver(failures=tripped.append)
    for _ in range(hk.MAX_PAIR_FAILURES - 1):
        d._pair_attempt(False)
    d._pair_attempt(True)                        # the right code resets the count
    for _ in range(hk.MAX_PAIR_FAILURES - 1):
        d._pair_attempt(False)
    assert tripped == []
    d._pair_attempt(False)
    assert tripped == [hk.MAX_PAIR_FAILURES]
    assert d._pair_failures == 0, "counting starts again with the new code"


def test_pyhaps_verifier_is_the_counting_one():
    """pyhap builds a verifier at every pair-setup M1 and checks the code with
    it at M3: ours reports each check."""
    results = []
    d = _driver()
    d._pair_attempt = results.append
    d.setup_srp_verifier()
    assert isinstance(d.srp_verifier, hk._CountingVerifier)
    salt, _b = d.srp_verifier.get_challenge()   # the rest is pyhap's own
    assert salt
    d.srp_verifier._inner = type("V", (), {"verify": lambda _s, m: b"ok" if m == b"good" else None})()
    assert d.srp_verifier.verify(b"bad") is None and d.srp_verifier.verify(b"good") == b"ok"
    assert results == [False, True]


def _pair_setup(handler, code):
    """What a phone does in pair-setup up to M3, through pyhap's own HTTP
    handler. Returns (M4, the phone's session key, the proof it expects back);
    the reply to M1 alone, when that is refused, is (M2, None, None)."""
    import h11
    from pyhap import tlv
    from pyhap.hap_handler import HAP_TLV_TAGS as T
    from pyhap.params import get_srp_context

    def post(*items):
        body = tlv.encode(*items)
        request = h11.Request(method="POST", target="/pair-setup", headers=[("Host", "x")])
        response = handler.dispatch(request, body)
        assert response.status_code == 200, "pyhap failed on the request"
        return tlv.decode(response.body)

    m2 = post(T.REQUEST_TYPE, b"\x00", T.SEQUENCE_NUM, b"\x01")
    if T.ERROR_CODE in m2:
        return m2, None, None

    ctx = get_srp_context(3072, hashlib.sha512, 16)
    n, g, size = ctx["N"], ctx["g"], ctx["N_len"] // 8

    def h(*parts):
        return hashlib.sha512(b"".join(parts)).digest()

    def num(data):
        return int.from_bytes(data, "big")

    def raw(value):
        return value.to_bytes((value.bit_length() + 7) // 8, "big")

    salt, b_pub = m2[T.SALT], num(m2[T.PUBLIC_KEY])
    a = 0x1234567890ABCDEF << 192
    a_pub = pow(g, a, n)
    k = num(h(raw(n), g.to_bytes(size, "big")))
    x = num(h(salt, h(b"Pair-Setup:" + code)))
    u = num(h(a_pub.to_bytes(size, "big"), b_pub.to_bytes(size, "big")))
    key = h(raw(pow(b_pub - k * pow(g, x, n), a + u * x, n)))
    # pyhap carries the key as a number: no leading zero bytes.
    key = raw(num(key))
    group = bytes(i ^ j for i, j in zip(h(raw(n)), h(raw(g)), strict=True))
    proof = h(group, h(b"Pair-Setup"), salt, raw(a_pub), raw(b_pub), key)
    m4 = post(T.SEQUENCE_NUM, b"\x03", T.PUBLIC_KEY, raw(a_pub), T.PASSWORD_PROOF, proof)
    return m4, key, h(raw(a_pub), proof, key)


def _pair_handler(driver):
    from pyhap.hap_handler import HAPServerHandler
    return HAPServerHandler(driver, ("192.0.2.1", 50000))


def test_pair_setup_goes_from_m1_to_m4_and_wrong_codes_are_counted():
    """The whole exchange, as a phone does it, with whatever pyhap is installed:
    on pyhap 5.2 it stopped at M1, the verifier could not be replaced."""
    from pyhap.hap_handler import HAP_TLV_TAGS as T
    d = _driver()
    d.state.clients = 0                             # not paired yet
    handler = _pair_handler(d)

    reply, _key, _proof = _pair_setup(handler, b"999-99-999")
    assert reply[T.SEQUENCE_NUM] == b"\x04" and T.ERROR_CODE in reply
    assert d._pair_failures == 1, "the wrong code was counted"

    reply, key, proof = _pair_setup(handler, d.state.pincode)
    assert reply[T.SEQUENCE_NUM] == b"\x04" and T.ERROR_CODE not in reply
    assert reply[T.PASSWORD_PROOF] == proof, "the accessory knows the code too"
    # What M5 reads next.
    assert d.srp_verifier.K == int.from_bytes(key, "big")
    assert d._pair_failures == 0, "the right code resets the count"


def test_ten_wrong_codes_warn_even_with_pyhaps_own_lockout():
    """pyhap 5.2 refuses pair-setup for 60 s after five wrong codes. A refused
    attempt reaches no verifier and is not counted, but our count outlives the
    pause: the tenth wrong code still changes the setup code."""
    from pyhap import accessory_driver
    from pyhap.hap_handler import HAP_TLV_TAGS as T
    tripped = []
    d = _driver(failures=tripped.append)
    d.state.clients = 0
    handler = _pair_handler(d)
    lockout = getattr(accessory_driver, "MAX_FAILED_PAIRING_ATTEMPTS", None)

    for attempt in range(1, hk.MAX_PAIR_FAILURES + 1):
        assert tripped == []
        reply, _key, _proof = _pair_setup(handler, b"999-99-999")
        assert reply[T.SEQUENCE_NUM] == b"\x04" and T.ERROR_CODE in reply
        if lockout and attempt % lockout == 0:
            assert d.pairing_locked_out
            before = d._pair_failures
            reply, _key, _proof = _pair_setup(handler, d.state.pincode)
            assert reply[T.SEQUENCE_NUM] == b"\x02" and T.ERROR_CODE in reply
            assert d._pair_failures == before, "refused: neither counted nor reset"
            d._pairing_lockout_until = 0.0          # a minute later
    assert tripped == [hk.MAX_PAIR_FAILURES]


def test_the_driver_is_built_with_the_installed_pyhap(tmp_path):
    """pyhap 5.0's __init__ assigns srp_verifier, 5.2's the attribute under it:
    both go through ours."""
    loop = asyncio.new_event_loop()
    try:
        d = hk._Driver(on_pairing_change=lambda _p: None, loop=loop, address="127.0.0.1",
                       port=0, persist_file=str(tmp_path / "x.state"),
                       pincode=b"111-22-333", async_zeroconf_instance=object())
        d.setup_srp_verifier()
        assert isinstance(d.srp_verifier, hk._CountingVerifier)
    finally:
        loop.close()


def test_too_many_wrong_codes_rotate_it_and_warn(tmp_path, notes, caplog):
    (tmp_path / ".storage").mkdir()
    hass = FakeHass(tmp_path)
    _state, pin_path = hkf.homekit_files(hass, "e1")
    driver = _driver()
    old = driver.state.pincode
    too_many = hk._pair_failures_callback(
        hass, {"acc": QRAcc(), "driver": driver, "entry_id": "e1"}, pin_path)

    async def scenario():
        too_many(hk.MAX_PAIR_FAILURES)
        await asyncio.gather(*hass.tasks)

    asyncio.run(scenario())
    new = driver.state.pincode.decode()
    assert new.encode() != old
    assert hass.data[hk.HOMEKIT_DATA]["pairing"]["e1"]["pin"] == new
    assert hk._load_or_create_pin(pin_path) == new
    assert any(r.levelname == "WARNING" and "wrong setup codes" in r.getMessage()
               for r in caplog.records)


def test_the_code_file_is_private_and_replaced_whole(tmp_path, assert_private_mode):
    path = str(tmp_path / "x.homekit.pin")
    with open(path, "w") as f:
        f.write("{}")
    import os
    os.chmod(path, 0o644)
    old_umask = os.umask(0)
    try:
        hk._save_pin(path, "123-45-678")
    finally:
        os.umask(old_umask)
    assert_private_mode(path)
    assert hk._load_or_create_pin(path) == "123-45-678"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["x.homekit.pin"], "no temp file left"


@pytest.mark.parametrize("content", ["[]", "5", '"123-45-678"', "[" * 100_000],
                         ids=["list", "number", "string", "nested"])
def test_a_code_file_that_is_not_an_object_gets_a_new_code(tmp_path, content):
    """Valid JSON that is not an object raised TypeError (and deep nesting
    RecursionError) instead of making a new code like a broken file does."""
    path = tmp_path / "x.homekit.pin"
    path.write_text(content)
    pin = hk._load_or_create_pin(str(path))
    assert isinstance(pin, str) and hk._load_or_create_pin(str(path)) == pin


@pytest.mark.parametrize("pincode", [5, None, ["123-45-678"], "", "12345678", "123-45-67",
                                     "abc-de-fgh", "123-45-678\n"],
                         ids=["number", "null", "list", "empty", "no-dashes", "short",
                              "letters", "newline"])
def test_a_code_that_is_not_a_setup_code_gets_a_new_code(tmp_path, pincode):
    """{"pincode": 5} came back as 5 and crashed on .encode() at
    setup; a string in another format went to pyhap as the setup code."""
    path = tmp_path / "x.homekit.pin"
    path.write_text(json.dumps({"pincode": pincode}))
    pin = hk._load_or_create_pin(str(path))
    assert re.fullmatch(r"\d{3}-\d{2}-\d{3}", pin)
    assert hk._load_or_create_pin(str(path)) == pin, "the new code is saved"


def test_a_failed_code_write_leaves_the_old_file_and_no_temp_file(tmp_path, monkeypatch):
    """The setup code is written to a temporary file and renamed over the old
    one: a write that fails must leave the old code in place and no stray file
    holding (part of) the new one."""
    path = tmp_path / "x.homekit.pin"
    path.write_text(json.dumps({"pincode": "123-45-678"}))

    def broken_dump(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(hk.json, "dump", broken_dump)
    with pytest.raises(OSError):
        hk._save_pin(str(path), "987-65-432")
    monkeypatch.undo()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["x.homekit.pin"]
    assert hk._load_or_create_pin(str(path)) == "123-45-678"


def test_a_new_code_is_never_a_trivial_one(monkeypatch):
    """Apple refuses 111-11-111, 123-45-678 and 876-54-321: pairing with one fails."""
    draws = iter([11111111, 12345678, 87654321, 0, 20481234])
    monkeypatch.setattr(hk.secrets, "randbelow", lambda _n: next(draws))
    assert hk._new_pin() == "204-81-234"


@pytest.mark.parametrize("value,expected", [(b"\x63", 0x63), (97, 97), (b"", 99), (None, 99), ("x", 99)])
def test_the_payload_type_from_the_phone(value, expected):
    """pyhap hands the selected payload type as bytes from the TLV."""
    assert hk._pt(value, 99) == expected


def test_a_code_that_cannot_be_saved_is_logged(tmp_path, caplog):
    hass = FakeHass(tmp_path)
    asyncio.run(hk._store_pin(hass, str(tmp_path / "missing" / "x.pin"), "123-45-678"))
    assert any(r.levelname == "ERROR" and "not saved" in r.getMessage() for r in caplog.records)


# ─── publishing and turning off ─────────────────────────────────────────────────

@pytest.fixture
def setup_rig(tmp_path, monkeypatch, notes):
    import sys
    (tmp_path / ".storage").mkdir()
    hass = SetupHass(tmp_path)
    hub = SetupHub()
    order = []

    class Driver:
        fail_start = False

        def __init__(self, **kw):
            assert hass.in_executor, "pyhap's driver does file I/O as it is built"
            self.kw = kw
            self.state = FakeState(clients=0)
            self.state.pincode = kw["pincode"]
            Driver.last = self

        def add_accessory(self, acc):
            self.acc = acc

        async def async_start(self):
            order.append(("start", list(hub.rings), list(hub.ends)))
            if Driver.fail_start:
                raise OSError("port in use")

        async def async_stop(self):
            order.append(("stop",))

    class Acc(QRAcc):
        def __init__(self, *_a, **_k):
            self._tasks, self._closed = set(), False
            self._smooth, self._answer_on_open = True, False

        def ring(self):
            pass

        def on_video_ended(self):
            pass

        async def async_close_views(self):
            pass

        async def _stop_transcoder(self):
            order.append(("transcoder stopped", self._closed))

        _spawn = hk.VimarDoorbell._spawn

        async def _keep_last_frame(self):
            await asyncio.Event().wait()   # until HomeKit stops and cancels it

    async def source_ip(_hass):
        return "127.0.0.1"

    async def zc(_hass):
        return None

    comps = sys.modules["homeassistant.components"]
    monkeypatch.setattr(comps, "network", type("N", (), {"async_get_source_ip": staticmethod(source_ip)}),
                        raising=False)
    monkeypatch.setattr(comps, "zeroconf", type("Z", (), {"async_get_async_instance": staticmethod(zc)}),
                        raising=False)
    monkeypatch.setattr(hk, "_Driver", Driver)
    monkeypatch.setattr(hk, "VimarDoorbell", Acc)
    entry = type("E", (), {"entry_id": "e1", "options": {}})()
    return hass, hub, entry, Driver, order


def test_the_hub_callbacks_come_after_the_server_is_up(setup_rig):
    hass, hub, entry, Driver, order = setup_rig

    async def scenario():
        return await hk.async_setup_homekit(hass, entry, hub)

    stop = asyncio.run(scenario())
    assert order[0] == ("start", [], []), "nothing registered before the start"
    assert len(hub.rings) == 1 and len(hub.ends) == 1
    asyncio.run(stop())


def test_a_server_that_does_not_start_registers_nothing(setup_rig):
    hass, hub, entry, Driver, order = setup_rig
    Driver.fail_start = True
    with pytest.raises(OSError):
        asyncio.run(hk.async_setup_homekit(hass, entry, hub))
    assert hub.rings == [] and hub.ends == []
    assert ("stop",) in order, "a half-started server frees its port"


def test_turning_homekit_off_unpaired_cleans_up_and_changes_the_code(setup_rig, notes):
    hass, hub, entry, Driver, order = setup_rig

    async def scenario():
        stop = await hk.async_setup_homekit(hass, entry, hub)
        acc = Driver.last.acc
        assert notes.shown and hass.data[hk.HOMEKIT_DATA]["pairing"]["e1"]
        pending = asyncio.get_running_loop().create_future()
        acc._tasks.add(pending)
        shown_pin = Driver.last.state.pincode
        await stop()
        return acc, pending, shown_pin

    acc, pending, shown_pin = asyncio.run(scenario())
    assert acc._closed and pending.cancelled()
    assert ("transcoder stopped", True) in order
    assert notes.shown == {} and notes.dismissed, "the notification goes with it"
    assert hass.data[hk.HOMEKIT_DATA]["pairing"] == {}
    _state, pin_path = hkf.homekit_files(hass, "e1")
    new = Driver.last.state.pincode
    assert new != shown_pin and hk._load_or_create_pin(pin_path) == new.decode()
    assert hub.rings == [] and hub.ends == []


def test_the_tile_reads_the_ring_photo_once_after_a_restart(acc, monkeypatch):
    a, _procs, _gate = acc
    reads = []

    class Hass:
        async def async_add_executor_job(self, fn, *args):
            reads.append(fn)
            return b"photo"

    a._hass = Hass()
    a._photo_read = False
    monkeypatch.setattr(hk.hkm, "last_frame", lambda: None)
    assert asyncio.run(a.async_get_snapshot({})) == b"photo"
    assert asyncio.run(a.async_get_snapshot({})) == b"photo"
    assert reads == [hk.hkm.last_ring_photo], "read once, then kept"


def test_the_ring_snapshot_waits_for_the_first_frame(acc, monkeypatch):
    """iOS asks for the notification's picture as the ring goes out, before
    the first frame is decoded: it used to get the black placeholder."""
    a, _procs, _gate = acc
    _ringing(monkeypatch, a)
    frame = {"jpeg": None}
    monkeypatch.setattr(hk.hkm, "last_frame", lambda: frame["jpeg"])

    async def scenario():
        snap = asyncio.create_task(a.async_get_snapshot({}))
        await asyncio.sleep(0.35)
        assert not snap.done(), "it waits"
        frame["jpeg"] = b"first frame"
        return await asyncio.wait_for(snap, 1)
    assert asyncio.run(scenario()) == b"first frame"


def test_the_ring_snapshot_takes_the_re_encoders_picture(acc, monkeypatch):
    """The relay lost part of the first keyframe: the frame grabber waits for
    the next complete one (3.6 s on a 40517), the re-encoder conceals the loss
    and has a picture at once."""
    a, _procs, _gate = acc
    _ringing(monkeypatch, a)
    monkeypatch.setattr(hk.hkm, "last_frame", lambda: None)
    a._transcoder = SimpleNamespace(running=True, generation=a._call_gen,
                                    last_jpeg=b"concealed")

    async def scenario():
        return await asyncio.wait_for(a.async_get_snapshot({}), 0.05)
    assert asyncio.run(scenario()) == b"concealed"


def test_an_earlier_calls_re_encoder_picture_is_not_used(acc, monkeypatch):
    a, _procs, _gate = acc
    monkeypatch.setattr(hk.sip, "ringing", lambda: False)
    a._hub.in_call = False
    monkeypatch.setattr(hk.hkm, "last_frame", lambda: b"grabber")
    a._transcoder = SimpleNamespace(running=True, generation=a._call_gen - 1,
                                    last_jpeg=b"previous visitor")
    assert asyncio.run(a.async_get_snapshot({})) == b"grabber"


def test_without_a_ring_the_snapshot_does_not_wait(acc, monkeypatch):
    a, _procs, _gate = acc
    monkeypatch.setattr(hk.sip, "ringing", lambda: False)
    a._hub.in_call = False
    monkeypatch.setattr(hk.hkm, "last_frame", lambda: None)
    a._last_frame = b"earlier"

    async def scenario():
        return await asyncio.wait_for(a.async_get_snapshot({}), 0.05)
    assert asyncio.run(scenario()) == b"earlier"


def test_the_tile_keeps_the_calls_last_frame_after_it_ends(acc, monkeypatch):
    """Nobody asked for a snapshot during the view; once the call ended, the
    Home app's refresh got the black placeholder."""
    a, _procs, _gate = acc
    monkeypatch.setattr(hk.sip, "ringing", lambda: False)
    a._hub.in_call = False
    a._photo_read = True
    frame = {"jpeg": b"the courier"}
    monkeypatch.setattr(hk.hkm, "last_frame", lambda: frame["jpeg"])
    monkeypatch.setattr(hk, "FRAME_KEEP_EVERY", 0.01)

    async def scenario():
        keeper = asyncio.create_task(a._keep_last_frame())
        await asyncio.sleep(0.05)
        frame["jpeg"] = None                     # the call ended
        await asyncio.sleep(0.05)
        a._closed = True
        await keeper
        return await a.async_get_snapshot({})
    assert asyncio.run(scenario()) == b"the courier"


def test_unloading_closes_the_open_views(acc):
    """A reload or HomeKit turned off must not leave a live view's ffmpeg
    running (review of #32)."""
    a, procs, gate = acc
    first, second = session(), session()
    second["id"] = "s2"

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        a.sessions = {"s1": first, "s2": second}
        assert await a.start_stream(first, {})
        assert await a.start_stream(second, {})
        running = [p.returncode for p in procs]
        await a.async_close_views()
        return running

    running = asyncio.run(scenario())
    assert running == [None, None], "both views had a live ffmpeg"
    assert len(procs) == 2 and all(p.returncode is not None for p in procs)
    assert a.sinks == []
    assert a._hub._stream_viewers == 0


@pytest.mark.parametrize("cached, requests", [(False, 1), (True, 0)])
def test_a_view_without_a_cached_keyframe_asks_the_panel_for_one(acc, monkeypatch, cached, requests):
    """The 40515 honours picture_fast_update (IDR in ~0.25 s, measured on #31):
    a view opening with no whole keyframe cached asks for one instead of waiting
    for the panel's own (up to 3 s). With one cached, no request."""
    a, _procs, gate = acc
    sent = []

    async def request():
        sent.append(True)

    monkeypatch.setattr(hk.sip, "send_keyframe_request", request)
    monkeypatch.setattr(hk.hkm, "gop_has_keyframe", lambda: cached)
    monkeypatch.setattr(hk, "KEYFRAME_WAIT", 0.05)
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {})
        await asyncio.sleep(0)
        await a.stop_stream(info)

    asyncio.run(scenario())
    assert len(sent) == requests


def test_the_state_file_with_the_long_term_key_is_0600(monkeypatch, tmp_path, assert_private_mode):
    """The state file holds the accessory's key and the paired controllers:
    0600 like the pin file, whatever mode pyhap's own write leaves."""
    path = tmp_path / "vimar_intercom.e1.homekit.state"

    def pyhap_persist(self):
        path.write_text("{}")
        os.chmod(path, 0o644)                       # a pyhap that doesn't care

    monkeypatch.setattr(hk.AccessoryDriver, "persist", pyhap_persist)
    driver = object.__new__(hk._Driver)             # no server, no network
    driver.persist_file = str(path)
    driver.persist()
    assert path.read_text() == "{}"
    assert_private_mode(path)


def test_the_audio_does_not_wait_for_the_picture(acc, monkeypatch):
    """The audio's ffmpeg needs nothing from the video path. It started after it,
    re-encoder and keyframe wait included: on a 40515 first audio waited ~0.9 s
    for a picture it does not depend on (#32). Now it starts while the video
    still waits for its keyframe."""
    a, procs, gate = acc
    keyframe = {"in": False}
    monkeypatch.setattr(hk.hkm, "gop_has_keyframe", lambda: keyframe["in"])
    info = session()

    async def scenario():
        gate["open"].set()
        start = asyncio.create_task(a.start_stream(info, {}))
        for _ in range(100):                      # the audio's ffmpeg starts...
            await asyncio.sleep(0.01)
            if procs:
                break
        early = dict(info["timeline"])
        keyframe["in"] = True                     # ...then the panel's keyframe
        assert await start
        return early

    early = asyncio.run(scenario())
    assert "ffmpeg" in early and "video begin" not in early
    assert "video begin" in info["timeline"]
    _close(a, info)


def test_the_re_encoder_starts_while_the_call_connects(acc, monkeypatch):
    """Its ffmpeg takes about half a second to start. It used to start only once the
    call's video had arrived: the longest stage of a view on a 40515 (#32)."""
    a, procs, gate = acc
    a._smooth = True
    FakeTranscoder.instances.clear()
    FakeTranscoder.gate = None
    monkeypatch.setattr(hk, "Transcoder", FakeTranscoder)
    video = {"in": False}
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video["in"])
    monkeypatch.setattr(hk.hkm, "parameter_sets", lambda panel_uri=None: (b"sps", b"pps"))
    info = session()

    async def scenario():
        gate["open"].set()                      # the hub places the call...
        a._hub.in_call = a._hub.video_active = False   # ...which is still connecting
        start = asyncio.create_task(a.start_stream(info, {}))
        await asyncio.sleep(0.05)
        before_the_call = len(FakeTranscoder.instances)
        a._hub.in_call = a._hub.video_active = video["in"] = True
        assert await start
        return before_the_call

    assert asyncio.run(scenario()) == 1, "started before the call was up"
    assert len(FakeTranscoder.instances) == 1, "the view uses that one, not a second"
    assert info["timeline"].get("transcoder") is not None
    _close(a, info)


def test_an_early_re_encoder_goes_with_a_call_that_never_connects(acc, monkeypatch):
    a, procs, gate = acc
    a._smooth = True
    FakeTranscoder.instances.clear()
    FakeTranscoder.gate = None
    monkeypatch.setattr(hk, "Transcoder", FakeTranscoder)
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: False)
    monkeypatch.setattr(hk.hkm, "parameter_sets", lambda panel_uri=None: (b"sps", b"pps"))

    async def scenario():
        await a._ensure_transcoder(early=True)
        a.on_video_ended()                      # the placed call failed (busy, no answer)
        while a._tasks:
            await asyncio.gather(*a._tasks)

    asyncio.run(scenario())
    assert FakeTranscoder.instances and all(t.stopped for t in FakeTranscoder.instances)
    assert a._transcoder is None


def test_no_early_re_encoder_without_the_panels_parameters(acc, monkeypatch):
    """Right after a restart no call has set the panel yet: an early encoder had
    no SPS/PPS, missed the first keyframe, and the picture came at 3.6 s. It now
    waits for the video, as before, and the view still gets one."""
    a, procs, gate = acc
    a._smooth = True
    FakeTranscoder.instances.clear()
    FakeTranscoder.gate = None
    monkeypatch.setattr(hk, "Transcoder", FakeTranscoder)
    video = {"in": False}
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video["in"])
    asked = []

    def params(panel_uri=None):
        asked.append(panel_uri)
        return (None, None) if panel_uri else (b"sps", b"pps")
    monkeypatch.setattr(hk.hkm, "parameter_sets", params)
    monkeypatch.setattr(hk.R, "INTERCOM", "sip:55100@plant.example.test")
    info = session()

    async def scenario():
        gate["open"].set()
        a._hub.in_call = a._hub.video_active = False
        start = asyncio.create_task(a.start_stream(info, {}))
        await asyncio.sleep(0.05)
        early = len(FakeTranscoder.instances)
        a._hub.in_call = a._hub.video_active = video["in"] = True
        assert await start
        return early

    assert asyncio.run(scenario()) == 0
    assert "sip:55100@plant.example.test" in asked, "asked for the called panel's"
    assert len(FakeTranscoder.instances) == 1, "the view still gets one, once the video is in"
    _close(a, info)


def test_no_early_re_encoder_for_a_call_that_already_failed(acc, monkeypatch):
    """Review of #48: a placed call failing at once (486, or #41's silent panel)
    can end before the spawned early start takes its lock. The start must not
    leave an idle ffmpeg that nothing stops."""
    a, procs, gate = acc
    a._smooth = True
    FakeTranscoder.instances.clear()
    FakeTranscoder.gate = None
    monkeypatch.setattr(hk, "Transcoder", FakeTranscoder)
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: False)
    monkeypatch.setattr(hk.hkm, "parameter_sets", lambda panel_uri=None: (b"sps", b"pps"))
    a._hub.call_coming = False                  # the call is already over

    assert asyncio.run(a._ensure_transcoder(early=True)) is None
    assert FakeTranscoder.instances == []


def test_transcoder_honors_negotiated_stream_config_and_reuses_within_margin(transcoding, acc, caplog):
    """LAN views (299k, 1280x720@30) reuse a 300k/640x480@15 prewarmed encoder
    with zero restart delay; a tighter HomeHub/cellular view (132k, 480x360@15)
    replaces it cleanly and migrates existing views without blackout."""
    a, _procs, gate = acc
    info1, info2 = session(), session()
    info2["id"] = "s2"
    a.sessions = {"s1": info1, "s2": info2}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        prewarm = await a._ensure_transcoder()
        with caplog.at_level("INFO", logger=hk.__name__):
            assert await a.start_stream(info1, {
                "width": 1280, "height": 720, "fps": 30, "v_max_bitrate": 299,
                "a_sample_rate": 16, "a_max_bitrate": 24, "a_packet_time": 20,
            })
        assert a._transcoder is prewarm and not prewarm.stopped
        assert FakeVideo.instances[0].on_live in prewarm.sinks

        # Second view over cellular / HomeHub with tighter ceiling replaces prewarm
        # and migrates the first view onto the replacement encoder.
        assert await a.start_stream(info2, {
            "width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132,
            "a_sample_rate": 16, "a_max_bitrate": 24, "a_packet_time": 60,
        })
        new_tc = a._transcoder
        assert new_tc is not prewarm and prewarm.stopped
        assert (new_tc.max_width, new_tc.max_height, new_tc.max_fps, new_tc.max_bitrate) == (
            480, 360, 15, 132)
        assert FakeVideo.instances[0].on_live in new_tc.sinks
        assert FakeVideo.instances[1].on_live in new_tc.sinks
        await a.stop_stream(info1)
        await a.stop_stream(info2)

    asyncio.run(scenario())
    started = [r.getMessage() for r in caplog.records if "stream started" in r.getMessage()]
    assert any("1280x720@30fps v=299k audio=16kHz/24k/20ms" in m for m in started)


def test_reconfigure_stream_and_tmmbr_adapt_transcoder_with_rate_limit(transcoding, acc, monkeypatch):
    """Mid-stream reconfigure_stream and RTCP TMMBR tighten (and ramp back up)
    the transcoder cleanly while rate-limiting TMMBR bursts."""
    a, _procs, gate = acc
    info = session()
    a.sessions = {"s1": info}
    monkeypatch.setattr(hk, "RECONFIGURE_MIN_INTERVAL", 10.0)

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {
            "width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299,
        })
        tc0 = a._transcoder
        assert tc0.max_bitrate == 299

        # Explicit HomeKit reconfigure_stream drops bitrate to 150k.
        assert await a.reconfigure_stream(info, {"v_max_bitrate": 150, "width": 480, "height": 360, "fps": 15})
        tc1 = a._transcoder
        assert tc1 is not tc0 and tc0.stopped and tc1.max_bitrate == 150

        # TMMBR drops further to 96k.
        a._last_reconfigure_at = 0.0
        FakeVideo.instances[0].on_tmmbr(96)
        await asyncio.gather(*a._tasks)
        tc2 = a._transcoder
        assert tc2 is not tc1 and tc1.stopped and tc2.max_bitrate == 96

        # Immediate follow-up TMMBR burst is rate-limited (no immediate ffmpeg
        # thrashing) and coalesced into a single deferred reconciliation task.
        FakeVideo.instances[0].on_tmmbr(64)
        await asyncio.sleep(0)
        assert a._transcoder is tc2
        assert a._tmmbr_pending is not None

        # Once rate-limit expires, TMMBR recovery supersedes the pending drop
        # and ramps back up (capped at negotiated 150k).
        a._last_reconfigure_at = 0.0
        FakeVideo.instances[0].on_tmmbr(500)
        await asyncio.gather(*a._tasks)
        tc3 = a._transcoder
        assert tc3 is not tc2 and tc3.max_bitrate == 150
        await a.stop_stream(info)

    asyncio.run(scenario())


def test_open_call_fails_fast_when_auto_call_dies(acc, monkeypatch):
    """If the placed auto-call fails immediately (486 Busy Here, 404, 503),
    hub.call_coming drops to False: _open_call must return immediately instead
    of spinning for the full 15 s CALL_WAIT."""
    import time as _time

    a, _procs, gate = acc
    a._hub.video_active = a._hub.in_call = False
    a._hub.call_coming = True
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()

        async def fail_fast():
            await asyncio.sleep(0.04)
            a._hub.call_coming = False

        t0 = _time.monotonic()
        task = asyncio.create_task(fail_fast())
        ok = await a.start_stream(info, {})
        await task
        return ok, _time.monotonic() - t0

    ok, elapsed = asyncio.run(scenario())
    assert ok is False
    assert elapsed < 1.0, f"should fail fast, took {elapsed:.2f}s"
    assert a._hub._stream_viewers == 0
    assert "a_sock" not in info and "v_sock" not in info


def test_no_early_re_encoder_during_a_ring(acc, monkeypatch):
    """Review of #48: a ring from another panel also makes a view "in view". The
    early start would take R.INTERCOM's SPS/PPS, not the ringing panel's; the
    ring's early media brings the video soon anyway. The view still gets an
    encoder, the usual way."""
    a, procs, gate = acc
    a._smooth = True
    FakeTranscoder.instances.clear()
    FakeTranscoder.gate = None
    monkeypatch.setattr(hk, "Transcoder", FakeTranscoder)
    monkeypatch.setattr(hk.sip, "ringing", lambda: True)
    video = {"in": False}
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video["in"])
    monkeypatch.setattr(hk.hkm, "parameter_sets", lambda panel_uri=None: (b"sps", b"pps"))
    info = session()

    async def scenario():
        gate["open"].set()
        a._hub.in_call = a._hub.video_active = False
        start = asyncio.create_task(a.start_stream(info, {}))
        await asyncio.sleep(0.05)
        early = len(FakeTranscoder.instances)
        a._hub.in_call = a._hub.video_active = video["in"] = True
        assert await start
        return early

    assert asyncio.run(scenario()) == 0
    assert len(FakeTranscoder.instances) == 1
    _close(a, info)


def test_the_early_re_encoder_starts_from_the_group_in_order(acc, monkeypatch):
    """Field test on 5G (#48): fed live from the first packet, the early encoder
    lost one the relay delivered out of order ("RTP: dropping old packet received
    too late"), its first keyframe was broken and the view fell back to the
    panel's next keyframe (3.6 s). It only warms up early; the view begins it,
    from the group replayed in sequence order, when its video is in."""
    a, procs, gate = acc
    a._smooth = True
    FakeTranscoder.instances.clear()
    FakeTranscoder.gate = None
    monkeypatch.setattr(hk, "Transcoder", FakeTranscoder)
    video = {"in": False}
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video["in"])
    monkeypatch.setattr(hk.hkm, "parameter_sets", lambda panel_uri=None: (b"sps", b"pps"))
    info = session()

    async def scenario():
        gate["open"].set()
        a._hub.in_call = a._hub.video_active = False
        start = asyncio.create_task(a.start_stream(info, {}))
        await asyncio.sleep(0.05)
        tc = FakeTranscoder.instances[0]
        before = (tc.begun, list(a.sinks))
        a._hub.in_call = a._hub.video_active = video["in"] = True
        assert await start
        return tc, before

    tc, (begun_early, sinks_early) = asyncio.run(scenario())
    assert not begun_early and tc.feed not in sinks_early, "warmed up, not fed"
    assert tc.begun and tc.begins == 1 and tc.feed in a.sinks
    _close(a, info)


# ─── the lock tap, and views closed at each stage of opening ──────────────────

def test_only_an_unlock_tap_sends_the_door_command():
    """The Home app writes the lock's target state: 'secured' (its own reset,
    or a tap on an unlocked tile) must never pulse the strike."""
    a = hk.VimarDoorbell.__new__(hk.VimarDoorbell)
    opened = []

    async def open_gate():
        opened.append(1)

    a._tasks, a._open_gate = set(), open_gate

    async def scenario():
        a._set_lock_target(hk.LOCK_SECURED)
        assert not a._tasks
        a._set_lock_target(hk.LOCK_UNSECURED)
        await asyncio.gather(*a._tasks)

    asyncio.run(scenario())
    assert opened == [1]


def _stop_while_opening(a, gate, info, reached):
    """Start a view, wait until ``reached`` says it got to the stage under test,
    then the phone stops it. Neither may take as long as the stage's own wait."""
    async def scenario():
        gate["open"].set()
        start = asyncio.create_task(a.start_stream(info, {}))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if reached():
                break
        assert reached() and not start.done(), "stopped at the stage under test"
        await asyncio.wait_for(a.stop_stream(info), 2)
        assert await asyncio.wait_for(start, 2) is True
        while a._tasks:
            await asyncio.gather(*a._tasks)

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["call", "video"])
def test_a_view_closed_while_waiting_gives_up_at_once(acc, monkeypatch, stage):
    """Backing out while the call connects, or while its video is awaited: no
    answer, no ffmpeg, and the viewer's place goes back to the hub."""
    a, procs, gate = acc
    a._answer_on_open = True
    monkeypatch.setattr(hk, "CALL_WAIT", 60)
    monkeypatch.setattr(hk, "VIDEO_WAIT", 60)
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: False)
    if stage == "call":
        a._hub.in_call = a._hub.video_active = False
    info = session()
    _stop_while_opening(a, gate, info, lambda: "opened" in a._hub.log and (
        stage == "call" or "call" in info["timeline"]))
    assert procs == [] and a.sinks == [] and FakeVideo.instances == []
    assert a._hub.log == ["opened", "closed"], "the viewer is back, nothing answered"


def test_a_view_closed_while_waiting_for_the_keyframe_never_sends_video(acc, monkeypatch):
    a, procs, gate = acc
    monkeypatch.setattr(hk, "KEYFRAME_WAIT", 60)
    monkeypatch.setattr(hk.hkm, "gop_has_keyframe", lambda: False)

    async def no_request():
        return None

    monkeypatch.setattr(hk.sip, "send_keyframe_request", no_request)
    info = session()
    _stop_while_opening(a, gate, info, lambda: bool(procs and FakeVideo.instances))
    assert a.sinks == [] and "video begin" not in info["timeline"]
    assert FakeVideo.instances[0].stopped == 1
    assert procs[0].returncode is not None


def test_a_view_closed_while_the_re_encoder_waits_for_its_keyframe(transcoding, monkeypatch, acc):
    a = transcoding
    _a, procs, gate = acc
    monkeypatch.setattr(hk, "KEYFRAME_WAIT", 60)

    class NoKeyframeYet(FakeTranscoder):
        def __init__(self, *args, **kw):
            super().__init__(*args, **kw)
            self.gop = type("G", (), {"has_keyframe": False, "packets": []})()
            self.outputs = []

        def add_sink(self, sink):
            self.outputs.append(sink)

    monkeypatch.setattr(hk, "Transcoder", NoKeyframeYet)
    info = session()
    _stop_while_opening(a, gate, info, lambda: "transcoder" in info["timeline"] and bool(procs))
    assert FakeTranscoder.instances[0].outputs == [], "the closed view is not attached"
    assert "video begin" not in info["timeline"]
    assert procs[0].returncode is not None


def test_a_call_without_video_sends_the_phone_a_black_picture(acc, monkeypatch):
    """The indoor monitor calling: without a picture the Home app keeps
    spinning. The view's ffmpeg draws it, encrypted with the phone's video key,
    from the video port the phone was told."""
    a, procs, gate = acc
    cmds = []

    async def spawn(*args, **_kw):
        cmds.append(args)
        procs.append(FakeProc())
        return procs[-1]

    monkeypatch.setattr(hk.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: False)
    monkeypatch.setattr(hk, "VIDEO_WAIT", 0)
    info = session()
    v_sock = info["v_sock"]
    _open_view(a, gate, info)
    args = cmds[0]
    assert "color=c=black:s=320x240:r=5" in args
    out = next(x for x in args if x.startswith("srtp://"))
    assert out.startswith("srtp://10.0.0.5:5000?") and "localrtpport=1" in out
    assert args[args.index("-srtp_out_params") + 1] == info["v_srtp_key"]
    assert closed(v_sock), "the port is ffmpeg's to take"
    assert FakeVideo.instances == [] and a.sinks == []
    _close(a, info)


def test_another_view_still_opening_keeps_the_answered_call(acc):
    """A second phone opening the view is not among the hub's viewers yet:
    closing the first one must not hang up under it."""
    a, _procs, _gate = acc
    other = {"id": "s2", "starting": True}
    a.sessions, a._answered = {"s2": other}, True

    async def scenario():
        await a._hang_up_if_last()
        assert not a._tasks and a._answered
        other["stopping"] = True
        await a._hang_up_if_last()
        await asyncio.gather(*a._tasks)

    asyncio.run(scenario())
    assert a._hub.log == ["hangup"]


@pytest.mark.parametrize("closed_meanwhile", [False, True])
def test_a_ring_warms_the_re_encoder_when_its_video_arrives(transcoding, monkeypatch,
                                                           closed_meanwhile):
    a = transcoding
    video = {"in": False}
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video["in"])

    async def scenario():
        warming = asyncio.create_task(a._prewarm())
        await asyncio.sleep(0.12)
        assert FakeTranscoder.instances == [], "nothing to encode yet"
        a._closed = closed_meanwhile
        video["in"] = True
        await asyncio.wait_for(warming, 2)

    asyncio.run(scenario())
    assert len(FakeTranscoder.instances) == (0 if closed_meanwhile else 1)


def test_pairing_without_a_qr_still_keeps_the_code_out_of_the_notification(
        tmp_path, notes, caplog, monkeypatch):
    """The QR library failing must not stop the pairing: the code stays on the
    options page, and the notification (Italian here) still does not carry it."""
    monkeypatch.setattr(hk, "web", type("W", (), {"Response": Response}))
    hass = FakeHass(tmp_path)
    hass.config.language = "it"

    class NoQR:
        def xhm_uri(self):
            raise ValueError("no setup id")

    hk._show_pairing(hass, "e1", NoQR(), "123-45-678")
    info = hass.data[hk.HOMEKIT_DATA]["pairing"]["e1"]
    assert info["pin"] == "123-45-678" and info["svg"] is None
    (title, text), = notes.shown.values()
    assert title.startswith("Citofono") and "123-45-678" not in title + text
    assert any("QR not generated" in r.getMessage() for r in caplog.records)
    view = hk._PairingQRView(hass)
    assert asyncio.run(view.get(Req(_user(True), info["token"]))).status == 404


def test_being_paired_removes_the_code_and_the_notification(tmp_path, notes):
    hass = FakeHass(tmp_path)
    hk._show_pairing(hass, "e1", QRAcc(), "123-45-678")
    changed = hk._pairing_callback(hass, {"entry_id": "e1"}, str(tmp_path / "x.pin"))
    changed(True)
    assert notes.shown == {} and notes.dismissed
    assert hass.data[hk.HOMEKIT_DATA]["pairing"] == {}


def test_a_failed_start_is_reported_even_if_stopping_fails_too(setup_rig, monkeypatch):
    """The reason HomeKit did not start is the first error, not the cleanup's."""
    hass, hub, entry, Driver, _order = setup_rig
    Driver.fail_start = True

    async def broken_stop(_self):
        raise RuntimeError("never started")

    monkeypatch.setattr(Driver, "async_stop", broken_stop)
    with pytest.raises(OSError, match="port in use"):
        asyncio.run(hk.async_setup_homekit(hass, entry, hub))
    assert hub.rings == [] and hub.ends == []


def test_early_transcoder_uses_negotiated_cellular_target_without_double_spawn(acc, monkeypatch):
    """Cellular / HomeHub views (480x360@15, 132k) must record v_target BEFORE
    _open_call so the early transcoder starts directly at 132k instead of
    launching at 300k and immediately restarting."""
    a, _procs, gate = acc
    a._smooth = True
    FakeTranscoder.instances.clear()
    FakeTranscoder.gate = None
    monkeypatch.setattr(hk, "Transcoder", FakeTranscoder)
    video = {"in": False}
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video["in"])
    monkeypatch.setattr(hk.hkm, "parameter_sets", lambda panel_uri=None: (b"sps", b"pps"))
    info = session()

    async def scenario():
        gate["open"].set()
        a._hub.in_call = a._hub.video_active = False
        start = asyncio.create_task(a.start_stream(info, {
            "width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132,
        }))
        await asyncio.sleep(0.05)
        a._hub.in_call = a._hub.video_active = video["in"] = True
        assert await start

    asyncio.run(scenario())
    assert len(FakeTranscoder.instances) == 1
    tc = FakeTranscoder.instances[0]
    assert (tc.max_width, tc.max_height, tc.max_fps, tc.max_bitrate) == (480, 360, 15, 132)
    _close(a, info)


def test_open_video_follows_transcoder_replacement_during_keyframe_wait(transcoding, acc):
    """If another view replaces tc0 with tc1 while view 1 waits in KEYFRAME_WAIT,
    view 1 must follow and attach to live tc1 instead of dead tc0."""
    a, _procs, gate = acc
    info1, info2 = session(), session()
    info2["id"] = "s2"
    a.sessions = {"s1": info1, "s2": info2}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        tc0 = await a._ensure_transcoder()
        tc0.gop.has_keyframe = False
        t1 = asyncio.create_task(a.start_stream(info1, {
            "width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299,
        }))
        await asyncio.sleep(0.04)
        # Tighter view 2 replaces tc0 with tc1 (which already has a keyframe).
        assert await a.start_stream(info2, {
            "width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132,
        })
        assert await t1
        tc1 = a._transcoder
        assert tc1 is not tc0 and tc0.stopped
        assert info1["video_tc"] is tc1 and info2["video_tc"] is tc1
        assert FakeVideo.instances[0].on_live in tc1.sinks
        await a.stop_stream(info1)
        await a.stop_stream(info2)

    asyncio.run(scenario())


def test_migrate_transcoder_replays_new_gop_to_live_views(transcoding, acc):
    """Migrating live views onto a replacement transcoder replays the new
    encoder's cached SPS+PPS+IDR before attaching live packets."""
    a, _procs, gate = acc
    info = session()
    a.sessions = {"s1": info}
    delivered = []

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {
            "width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299,
        })
        FakeVideo.instances[0].on_live = delivered.append
        orig_start = FakeTranscoder.start

        async def start_with_gop(self, backlog, on_ready=None, defer=False):
            ok = await orig_start(self, backlog, on_ready=on_ready, defer=defer)
            self.gop.packets = [b"sps_pps", b"idr"]
            return ok

        FakeTranscoder.start = start_with_gop
        try:
            assert await a.reconfigure_stream(info, {"v_max_bitrate": 132})
        finally:
            FakeTranscoder.start = orig_start
        await a.stop_stream(info)

    asyncio.run(scenario())
    assert delivered == [b"sps_pps", b"idr"]


def test_multi_view_high_tmmbr_does_not_starve_rate_limit_and_reconfigure_upscales_bounds(
    transcoding, acc, monkeypatch,
):
    """In a multi-view call (LAN 299k + cellular 96k), a high TMMBR from LAN
    must not burn _last_reconfigure_at, and reconfigure_stream must honor
    resolution/fps upscales."""
    a, _procs, gate = acc
    lan, cell = session(), session()
    cell["id"] = "s2"
    a.sessions = {"s1": lan, "s2": cell}
    monkeypatch.setattr(hk, "RECONFIGURE_MIN_INTERVAL", 10.0)

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(lan, {"width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299})
        assert await a.start_stream(cell, {"width": 480, "height": 360, "fps": 15, "v_max_bitrate": 96})
        tc_low = a._transcoder
        a._last_reconfigure_at = 0.0
        # LAN phone sends high TMMBR (299k): shared minimum is still 96k, so
        # _on_tmmbr must be a complete no-op and leave _last_reconfigure_at at 0.
        FakeVideo.instances[0].on_tmmbr(299)
        assert a._last_reconfigure_at == 0.0
        assert a._transcoder is tc_low
        # Cellular viewer closes, then LAN explicitly reconfigures to high
        # bitrate (500k) 640x480@30 (budgeted to 25 fps, max panel rate).
        await a.stop_stream(cell)
        del a.sessions["s2"]
        assert await a.reconfigure_stream(lan, {"width": 640, "height": 480, "fps": 30, "v_max_bitrate": 500})
        tc_hi = a._transcoder
        assert tc_hi is not tc_low
        assert (tc_hi.max_width, tc_hi.max_height, tc_hi.max_fps, tc_hi.max_bitrate) == (
            640, 480, 25, 500)
        await a.stop_stream(lan)

    asyncio.run(scenario())


def test_cellular_132k_reconfigure_to_720p_keeps_480x360_15fps_without_restart(transcoding, acc):
    """Exact live Home Hub 5G sequence: opens at 640x360@30fps v=132k, then 5 s
    later sends reconfigure_stream(1280x720@30fps v=132k). Both budget cleanly
    to 480x360@15fps 132k so a 720x576@25fps 40517 ring never pixelates into
    QP-51 mush and never restarts ffmpeg mid-call."""
    a, _procs, gate = acc
    info = session()
    a.sessions = {"s1": info}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {
            "width": 640, "height": 360, "fps": 30, "v_max_bitrate": 132,
        })
        tc0 = a._transcoder
        assert (tc0.max_width, tc0.max_height, tc0.max_fps, tc0.max_bitrate) == (
            480, 360, 15, 132)
        assert await a.reconfigure_stream(info, {
            "width": 1280, "height": 720, "fps": 30, "v_max_bitrate": 132,
        })
        assert a._transcoder is tc0 and not tc0.stopped
        await a.stop_stream(info)

    asyncio.run(scenario())


def test_ensure_transcoder_guards_stopping_and_begins_fallback_on_failure(transcoding, acc):
    """_ensure_transcoder returns None if closed/stopping even when an old
    encoder exists, and calls old.begin() if replacing a deferred encoder fails."""
    a, _procs, _gate = acc

    async def scenario():
        tc0 = await a._ensure_transcoder()
        # Stopping caller requesting tighter target must get None, not tc0.
        assert await a._ensure_transcoder({"stopping": True}, target={"max_bitrate": 96}) is None
        # Simulate deferred tc0 whose replacement fails: fallback must begin tc0.
        tc0.begun = False
        orig_start = FakeTranscoder.start

        async def fail_start(self, *_a, **_kw):
            return False

        FakeTranscoder.start = fail_start
        try:
            got = await a._ensure_transcoder(target={"max_bitrate": 96})
        finally:
            FakeTranscoder.start = orig_start
        assert got is tc0 and tc0.begun is True

    asyncio.run(scenario())


def test_ring_resets_stale_answered_and_answer_aborts_on_generation_change(acc, monkeypatch):
    """A new ring clears stale _answered when not in_call, and _answer aborts
    without setting _answered if call_gen advances while async_answer awaits."""
    a, _procs, _gate = acc
    a._char_ring = SimpleNamespace(set_value=lambda _v: None)
    a._char_ring_switch = None
    a._hub.in_call = False
    a._answered = True
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: False)
    a.ring()
    assert a._answered is False

    # If on_video_ended bumps _call_gen while async_answer is awaiting, _answer
    # must not mark _answered=True.
    monkeypatch.setattr(hk.sip, "ringing", lambda: True)

    async def slow_answer():
        a._call_gen += 1
        a._hub.in_call = False
        return True, "ok"

    a._hub.async_answer = slow_answer
    asyncio.run(a._answer("Talk"))
    assert a._answered is False


def test_replacement_transcoder_timeout_without_keyframe_keeps_working_encoder(
    transcoding, acc, monkeypatch,
):
    """If a replacement transcoder never produces a keyframe within KEYFRAME_WAIT,
    _ensure_transcoder must stop the candidate and retain the working encoder."""
    a, _procs, gate = acc
    monkeypatch.setattr(hk, "KEYFRAME_WAIT", 0.04)
    info = session()
    a.sessions = {"s1": info}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {"width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299})
        tc0 = a._transcoder
        orig_start = FakeTranscoder.start

        async def start_no_kf(self, backlog, on_ready=None, defer=False):
            ok = await orig_start(self, backlog, on_ready=on_ready, defer=defer)
            self.gop.has_keyframe = False
            return ok

        FakeTranscoder.start = start_no_kf
        try:
            got = await a._ensure_transcoder(target={"max_bitrate": 132})
        finally:
            FakeTranscoder.start = orig_start
        assert got is tc0 and a._transcoder is tc0 and not tc0.stopped
        assert FakeTranscoder.instances[-1].stopped is True
        await a.stop_stream(info)

    asyncio.run(scenario())


def test_suppressed_tmmbr_coalesces_and_viewer_close_upscales_encoder(
    transcoding, acc, monkeypatch,
):
    """A TMMBR arriving inside RECONFIGURE_MIN_INTERVAL schedules one delayed
    reconciliation rather than dropping the final target, and closing a tight
    cellular viewer upscales the remaining LAN viewer's encoder."""
    a, _procs, gate = acc
    monkeypatch.setattr(hk, "RECONFIGURE_MIN_INTERVAL", 0.06)
    lan, cell = session(), session()
    cell["id"] = "s2"
    a.sessions = {"s1": lan, "s2": cell}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(lan, {"width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299})
        a._last_reconfigure_at = 0.0
        # First TMMBR applies immediately (299 -> 132).
        FakeVideo.instances[0].on_tmmbr(132)
        await asyncio.sleep(0.01)
        assert a._transcoder.max_bitrate == 132
        # Follow-up TMMBR inside rate-limit window (132 -> 80) is coalesced and
        # applied once the window expires.
        FakeVideo.instances[0].on_tmmbr(80)
        assert a._transcoder.max_bitrate == 132
        await asyncio.sleep(0.10)
        assert a._transcoder.max_bitrate == 80

        # Reset LAN to 299 and add a 96k cellular viewer (existing 80k encoder
        # already fits <= 96k cleanly without a wasted restart); then close
        # cellular and verify remaining LAN viewer upscales back to 299k.
        lan["v_target"]["max_bitrate"] = 299
        assert await a.start_stream(cell, {"width": 480, "height": 360, "fps": 15, "v_max_bitrate": 96})
        assert a._transcoder.max_bitrate <= 96
        await a.stop_stream(cell)
        await asyncio.sleep(0.10)
        assert a._transcoder.max_bitrate == 299
        await a.stop_stream(lan)

    asyncio.run(scenario())


def test_unexpected_transcoder_exit_falls_views_back_to_direct_video(transcoding, acc, monkeypatch):
    """If the shared transcoder crashes mid-call, attached views immediately
    migrate to direct panel video instead of freezing forever."""
    a, _procs, gate = acc
    info = session()
    a.sessions = {"s1": info}
    delivered = []
    monkeypatch.setattr(hk.hkm, "gop_for_direct_video", lambda: ([b"stap"], [b"idr"]))

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {"width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299})
        tc = a._transcoder
        FakeVideo.instances[0].on_live = delivered.append
        a._on_transcoder_exit(tc)
        await asyncio.sleep(0)
        assert a._transcoder is None
        assert "video_tc" not in info
        assert FakeVideo.instances[0].on_live in a.sinks
        assert delivered == [b"stap", b"idr"]
        await a.stop_stream(info)

    asyncio.run(scenario())


def test_unexpected_transcoder_exit_with_real_direct_video_has_unique_srtp_seqs(transcoding, acc, monkeypatch):
    """End-to-end fallback with a real DirectVideo + SRTP decryptor: _stap_a()
    copies gop[0]'s sequence number, so _on_transcoder_exit() must shift the
    prefix sequence right before gop[0] before feeding on_live(); otherwise
    both STAP-A and gop[0] encrypt under the same SRTP index and iOS drops
    the start of the IDR."""
    import base64
    import os
    import socket
    import struct

    from custom_components.vimar_intercom.homekit_video import DirectVideo
    from custom_components.vimar_intercom.srtp import SRTPContext

    a, _procs, gate = acc
    key_b64 = base64.b64encode(os.urandom(30)).decode()

    def rtp(seq: int, ts_val: int, ssrc: int, payload: bytes, marker: bool = False) -> bytes:
        return struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | 96, seq, ts_val, ssrc) + payload

    sps, pps = b"\x67\x42\xc0\x1f", b"\x68\xce\x3c\x80"
    idr_a = rtp(400, 90000, 0x12345678, b"\x7c\x85\xaa\xbb")
    idr_b = rtp(401, 90000, 0x12345678, b"\x7c\x45\xcc\xdd", marker=True)
    p_frm = rtp(402, 96000, 0x12345678, b"\x41\x9a\x01", marker=True)
    stap = hk.hkm._stap_a(sps, pps, idr_a)
    assert struct.unpack_from("!H", stap, 2)[0] == 400
    monkeypatch.setattr(hk.hkm, "gop_for_direct_video", lambda: ([stap], [idr_a, idr_b, p_frm]))

    async def scenario():
        phone = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        phone.bind(("127.0.0.1", 0))
        phone.setblocking(False)
        ours = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        ours.bind(("127.0.0.1", 0))
        dv = DirectVideo(ours, phone.getsockname(), key_b64, ssrc=0xABCDEF01, payload_type=99)
        await dv.open()
        # Simulate live frames already flowing from the transcoder (different SSRC).
        tc_p0 = rtp(10, 3000, 0x77777777, b"\x65\x88\x00", marker=True)
        tc_p1 = rtp(11, 9000, 0x77777777, b"\x41\x9a\x00", marker=True)
        dv.begin([tc_p0], [])
        dv.on_live(tc_p1)

        info = session()
        a.sessions = {"s1": info}
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {"width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299})
        tc = a._transcoder
        # Swap the real DirectVideo into the session as the transcoder sink.
        old_fake = info["video"]
        tc.remove_sink(old_fake.on_live)
        tc.add_sink(dv.on_live)
        info["video"] = dv

        a._on_transcoder_exit(tc)
        await asyncio.sleep(0.05)

        rx_srtp = SRTPContext(key_b64)
        decrypted = []
        while True:
            try:
                raw = phone.recv(4096)
            except BlockingIOError:
                break
            if raw[1] in (200, 201, 202, 203):
                continue
            plain = rx_srtp.unprotect(raw)
            assert plain is not None, "SRTP decryption failed or duplicate replay index!"
            decrypted.append(plain)

        # 2 transcoder packets + 1 STAP-A + 3 panel GOP packets = 6 unique packets
        assert len(decrypted) == 6
        seqs = [struct.unpack_from("!H", p, 2)[0] for p in decrypted]
        assert len(set(seqs)) == 6
        for prev_s, cur_s in zip(seqs, seqs[1:], strict=False):
            assert ((cur_s - prev_s) & 0xFFFF) == 1
        # Verify the 4 fallback packets arrived intact in order: STAP-A, IDR_A, IDR_B, P
        assert decrypted[2][12:] == stap[12:]
        assert decrypted[3][12:] == idr_a[12:]
        assert decrypted[4][12:] == idr_b[12:]
        assert decrypted[5][12:] == p_frm[12:]

        await dv.stop()
        phone.close()
        info["video"] = old_fake
        await a.stop_stream(info)

    asyncio.run(scenario())


def test_ring_without_early_media_opens_in_talk_mode_and_answers_on_open(acc, monkeypatch):
    """A 180 Ringing (no early media) opens AudioTap+AudioBridge in Talk mode
    (so Talk can answer) and answers immediately when answer_on_open is set."""
    a, _procs, gate = acc
    _ringing(monkeypatch, a)
    a._hub.video_active = False
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: False)
    monkeypatch.setitem(hk.sip.pending_incoming, "active", True)
    monkeypatch.setitem(hk.sip.pending_incoming, "early", False)
    monkeypatch.setitem(hk.sip.pending_incoming, "resp", "SIP/2.0 180 Ringing\r\n")
    monkeypatch.setattr(hk, "VIDEO_WAIT", 0.02)

    info = session()

    async def talk_mode():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {})
        assert "answer" not in a._hub.log
        await a.stop_stream(info)

    asyncio.run(talk_mode())

    # Now with answer_on_open=True: answers before CALL_WAIT expires.
    a._answer_on_open = True
    a._answered = False
    _ringing(monkeypatch, a)
    a._hub.video_active = False
    info2 = session()
    info2["id"] = "s2"
    _open_view(a, gate, info2)
    assert a._hub.log.count("answer") == 1
    _close(a, info2)


def test_homekit_talk_takes_over_away_message(acc):
    """Speaking via HomeKit Talk while an away message is playing cancels away
    playback and marks the call answered by HomeKit."""
    a, _procs, _gate = acc
    took = []
    a._hub.in_call = True
    a._hub.take_over_call = lambda: took.append(1) or True
    a._on_phone_voice()
    assert took == [1] and a._answered is True


def test_retiring_old_transcoder_does_not_block_incoming_view(transcoding, acc):
    """Replacing a 300k prewarmed transcoder with a 132k cellular one must
    detach the old sink synchronously and return the new transcoder without
    blocking on the old ffmpeg's ~200 ms shutdown wait."""
    import time as _time

    a, _procs, gate = acc
    info = session()
    a.sessions = {"s1": info}

    class SlowStopTranscoder(FakeTranscoder):
        async def stop(self):
            await asyncio.sleep(0.25)
            await super().stop()

    old_tc = SlowStopTranscoder(None, None, max_bitrate=300, max_width=640, max_height=480, max_fps=15)
    old_tc.generation = a._call_gen
    old_tc.video_proto = hk.media.video_proto
    a._transcoder = old_tc
    a.sinks.append(old_tc.feed)

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        t0 = _time.monotonic()
        new_tc = await a._ensure_transcoder(info, target={"max_bitrate": 132, "max_width": 480, "max_height": 360, "max_fps": 15})
        elapsed = _time.monotonic() - t0
        assert new_tc is not None and new_tc is not old_tc
        assert old_tc.feed not in a.sinks, "old sink detached synchronously"
        assert elapsed < 0.15, f"_ensure_transcoder blocked on old_tc.stop(): {elapsed:.3f}s"
        # Wait for background retirement task to finish cleanly.
        await asyncio.gather(*list(a._tasks))
        assert old_tc.stopped

    asyncio.run(scenario())


def test_outgoing_audio_starts_in_parallel_while_waiting_for_first_video_packet(acc, monkeypatch):
    """Once SIP 200 OK negotiates video (video_negotiated=True), _open_audio()
    must start immediately instead of blocking behind VIDEO_WAIT for the first
    video RTP packet (~350-520 ms saved on outgoing calls)."""
    a, procs, gate = acc
    video_ready = [False]
    prewarmed = []

    class PrewarmBridge(FakeBridge):
        def prewarm_talk(self):
            prewarmed.append(self)

    monkeypatch.setattr(hk, "AudioBridge", PrewarmBridge)
    monkeypatch.setattr(hk.hkm, "video_negotiated", lambda _hub: True)
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video_ready[0])
    info = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        task = asyncio.create_task(a.start_stream(info, {}))
        # Audio ffmpeg and Talk prewarm start BEFORE the first video packet arrives.
        for _ in range(50):
            if procs and prewarmed:
                break
            await asyncio.sleep(0.01)
        assert procs and prewarmed and not video_ready[0]
        video_ready[0] = True
        assert await task is True
        await a.stop_stream(info)

    asyncio.run(scenario())


def test_tmmbr_during_in_flight_transcoder_lock_defers_instead_of_competing(transcoding, acc):
    """A TMMBR arriving while _transcoder_lock is already held must update the
    session's v_target and schedule a deferred check instead of stamping
    _last_reconfigure_at or spawning a competing immediate reconfigure."""
    a, _procs, gate = acc
    info = session()
    a.sessions = {"s1": info}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {"width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299})
        a._last_reconfigure_at = 0.0
        async with a._transcoder_lock:
            a._on_tmmbr(info, 96)
            assert info["v_target"]["max_bitrate"] == 96
            assert a._last_reconfigure_at == 0.0
            assert a._tmmbr_pending is not None
        a._cancel_pending_reconfigure()
        await a.stop_stream(info)

    asyncio.run(scenario())


async def _drain_tasks(a) -> None:
    while a._tasks:
        await asyncio.gather(*list(a._tasks))
        await asyncio.sleep(0)


def test_dual_ring_prewarm_promotes_cellular_standby_and_retires_lan_encoder(
    transcoding, acc, monkeypatch,
):
    """During an incoming ring, _prewarm warms both the 300k LAN encoder and a
    132k (480x360) cellular standby. When a remote 4G/5G Home Hub opens at 132k,
    the warm standby is promoted directly (no 3rd ffmpeg spawn) and the unused
    300k encoder retires in the background."""
    a, _procs, gate = acc
    a._char_ring = SimpleNamespace(set_value=lambda _v: None)
    a._char_ring_switch = None
    a._hub.in_call = False
    a._answer_on_open = True
    ringing = [True]
    monkeypatch.setattr(hk.sip, "ringing", lambda: ringing[0])
    info = session()
    a.sessions = {"s1": info}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        a.ring()
        await _drain_tasks(a)
        assert len(FakeTranscoder.instances) == 2
        lan_tc, cell_tc = FakeTranscoder.instances
        assert (lan_tc.max_bitrate, lan_tc.max_width, lan_tc.max_height, lan_tc.fixed_canvas) == (
            300, 640, 480, True,
        )
        assert (cell_tc.max_bitrate, cell_tc.max_width, cell_tc.max_height, cell_tc.fixed_canvas) == (
            132, 480, 360, True,
        )
        assert a._transcoder is lan_tc and a._standby_transcoder is cell_tc

        # Simulate 4G/5G Home Hub opening on answer_on_open (sip.ringing drops
        # as 200 OK leaves).
        ringing[0] = False
        assert await a.start_stream(info, {
            "width": 640, "height": 360, "fps": 30, "v_max_bitrate": 132,
        })
        assert len(FakeTranscoder.instances) == 2, "promoted standby instead of spawning 3rd encoder"
        assert a._transcoder is cell_tc and a._standby_transcoder is None
        assert lan_tc.feed not in a.sinks
        await _drain_tasks(a)
        assert lan_tc.stopped is True and cell_tc.stopped is False
        await a.stop_stream(info)

    asyncio.run(scenario())


def test_lan_view_reuses_primary_and_retires_unused_cellular_standby(
    transcoding, acc, monkeypatch,
):
    """When a LAN view (299k) answers a dual-prewarmed ring, it reuses the 300k
    primary immediately and retires the unused 132k standby in the background."""
    a, _procs, gate = acc
    a._char_ring = SimpleNamespace(set_value=lambda _v: None)
    a._char_ring_switch = None
    a._hub.in_call = False
    monkeypatch.setattr(hk.sip, "ringing", lambda: True)
    info = session()
    a.sessions = {"s1": info}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        a.ring()
        await _drain_tasks(a)
        lan_tc, cell_tc = FakeTranscoder.instances
        assert a._transcoder is lan_tc and a._standby_transcoder is cell_tc

        assert await a.start_stream(info, {
            "width": 1280, "height": 720, "fps": 30, "v_max_bitrate": 299,
        })
        assert len(FakeTranscoder.instances) == 2
        assert a._transcoder is lan_tc and a._standby_transcoder is None
        assert cell_tc.feed not in a.sinks
        await _drain_tasks(a)
        assert cell_tc.stopped is True and lan_tc.stopped is False
        await a.stop_stream(info)

    asyncio.run(scenario())


def test_standby_ring_lifecycle_cleanup_and_fixed_canvas_boundaries(
    transcoding, acc, monkeypatch,
):
    """Covers standby shutdown on ring end, mid-start abort, unexpected standby
    exit, standby keyframe timeout fallback (preserving fixed_canvas=True on an
    answered ring), and outgoing calls keeping fixed_canvas=False."""
    a, _procs, gate = acc
    a._char_ring = SimpleNamespace(set_value=lambda _v: None)
    a._char_ring_switch = None
    a._hub.in_call = False
    ringing = [True]
    monkeypatch.setattr(hk.sip, "ringing", lambda: ringing[0])
    monkeypatch.setattr(hk, "KEYFRAME_WAIT", 0.04)

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()

        # 1. Unanswered ring ends -> both primary and standby stop cleanly.
        a.ring()
        await _drain_tasks(a)
        lan1, cell1 = FakeTranscoder.instances[-2:]
        a.on_video_ended()
        await _drain_tasks(a)
        assert lan1.stopped and cell1.stopped
        assert a._transcoder is None and a._standby_transcoder is None

        # 2. Unexpected standby exit cleans only standby without disturbing primary.
        a.ring()
        await _drain_tasks(a)
        lan2, cell2 = FakeTranscoder.instances[-2:]
        a._on_transcoder_exit(cell2)
        await _drain_tasks(a)
        assert cell2.stopped and not lan2.stopped and a._transcoder is lan2
        assert a._standby_transcoder is None

        # 3. Calling _prewarm_standby while already having one is a no-op;
        #    if ring ends mid-start, standby detaches and stops instead of leaking.
        await a._prewarm_standby(a._call_gen)
        standby_ok = a._standby_transcoder
        assert standby_ok is not None
        before = len(FakeTranscoder.instances)
        await a._prewarm_standby(a._call_gen)
        assert len(FakeTranscoder.instances) == before

        # 4. Standby with no keyframe times out on promotion, stops cleanly, and
        #    spawns a fresh 132k encoder with fixed_canvas=True even after
        #    sip.ringing() became False (ring_gen == call_gen).
        standby_ok.gop.has_keyframe = False
        standby_ok.begun = False
        ringing[0] = False
        got = await a._ensure_transcoder(target={"max_bitrate": 132, "max_width": 480, "max_height": 360, "max_fps": 15})
        await _drain_tasks(a)
        assert standby_ok.stopped is True
        assert got is a._transcoder and got.fixed_canvas is True and got.max_bitrate == 132

        # 5. Mid-start cancellation and mid-start generation bump both stop standby.
        a.on_video_ended()
        await _drain_tasks(a)
        ringing[0] = True
        a._call_gen += 1
        FakeTranscoder.gate = asyncio.Event()
        mid = asyncio.create_task(a._prewarm_standby(a._call_gen))
        await asyncio.sleep(0.01)
        a._call_gen += 1
        FakeTranscoder.gate.set()
        await mid
        assert FakeTranscoder.instances[-1].stopped is True and a._standby_transcoder is None

        FakeTranscoder.gate = asyncio.Event()
        mid2 = asyncio.create_task(a._prewarm_standby(a._call_gen))
        await asyncio.sleep(0.01)
        mid2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await mid2
        FakeTranscoder.gate = None
        assert FakeTranscoder.instances[-1].stopped is True

        # 6. Outgoing call (after on_video_ended bumped call_gen, not ringing)
        #    keeps fixed_canvas=False so 320x240 is never upscaled.
        ringing[0] = False
        a.on_video_ended()
        await _drain_tasks(a)
        out_tc = await a._ensure_transcoder(target={"max_bitrate": 299, "max_width": 640, "max_height": 480, "max_fps": 15})
        assert out_tc is not None and out_tc.fixed_canvas is False
        await a._stop_transcoder()

    asyncio.run(scenario())


def test_pyhap_reconfigure_tlv_updates_bitrate_and_preserves_tmmbr(transcoding, acc):
    """Real HAP-python Camera._start_stream(..., reconfigure=True) runs
    opts.update(session_info) after decoding the TLV. Because we store the
    negotiated ceiling under a private key instead of 'v_max_bitrate', explicit
    bitrate drops/increases through pyhap succeed and resolution-only
    reconfigurations preserve an active TMMBR cap."""
    import struct
    from uuid import uuid4

    from pyhap import tlv
    from pyhap.camera import (
        RTP_PARAM_TYPES,
        SELECTED_STREAM_CONFIGURATION_TYPES,
        SETUP_TYPES,
        STREAMING_STATUS,
        VIDEO_ATTRIBUTES_TYPES,
        VIDEO_TYPES,
    )

    a, _procs, gate = acc
    sid = uuid4()
    info = session()
    info["id"] = sid
    a.sessions = {sid: info}
    a._streaming_status = [STREAMING_STATUS["AVAILABLE"]]

    def _reconfig_objs(*, width: int, height: int, fps: int, max_bitrate: int | None):
        v_parts = [
            VIDEO_TYPES["ATTRIBUTES"],
            tlv.encode(
                VIDEO_ATTRIBUTES_TYPES["IMAGE_WIDTH"], struct.pack("<H", width),
                VIDEO_ATTRIBUTES_TYPES["IMAGE_HEIGHT"], struct.pack("<H", height),
                VIDEO_ATTRIBUTES_TYPES["FRAME_RATE"], struct.pack("<B", fps),
            ),
        ]
        if max_bitrate is not None:
            v_parts.extend([
                VIDEO_TYPES["RTP_PARAM"],
                tlv.encode(RTP_PARAM_TYPES["MAX_BIT_RATE"], struct.pack("<H", max_bitrate)),
            ])
        return {
            SELECTED_STREAM_CONFIGURATION_TYPES["SESSION"]: tlv.encode(
                SETUP_TYPES["SESSION_ID"], sid.bytes,
            ),
            SELECTED_STREAM_CONFIGURATION_TYPES["VIDEO"]: tlv.encode(*v_parts),
        }

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {
            "width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299,
        })
        assert "v_max_bitrate" not in info
        assert a._transcoder.max_bitrate == 299

        # 1. Explicit cellular downgrade through real pyhap._start_stream TLV:
        #    used to be clobbered back to 299 by opts.update(session_info).
        await a._start_stream(
            _reconfig_objs(width=480, height=360, fps=15, max_bitrate=132),
            reconfigure=True,
        )
        assert a._transcoder.max_bitrate == 132

        # 2. Reverse transition back up to 299 kbps also passes through pyhap.
        await a._start_stream(
            _reconfig_objs(width=640, height=480, fps=15, max_bitrate=299),
            reconfigure=True,
        )
        assert a._transcoder.max_bitrate == 299

        # 3. TMMBR drops effective rate to 96 kbps; a subsequent resolution-only
        #    reconfigure TLV (and one echoing the 299 ceiling) must preserve 96.
        a._last_reconfigure_at = 0.0
        FakeVideo.instances[0].on_tmmbr(96)
        await _drain_tasks(a)
        assert a._transcoder.max_bitrate == 96

        await a._start_stream(
            _reconfig_objs(width=480, height=360, fps=15, max_bitrate=None),
            reconfigure=True,
        )
        assert a._transcoder.max_bitrate == 96

        await a._start_stream(
            _reconfig_objs(width=480, height=360, fps=15, max_bitrate=299),
            reconfigure=True,
        )
        assert a._transcoder.max_bitrate == 96

        await a.stop_stream(info)
        await _drain_tasks(a)

    asyncio.run(scenario())


def test_closing_session_isolates_sinks_and_blocks_cross_call_voice(acc, monkeypatch):
    """While a closing view awaits slow ffmpeg shutdown, its video/audio sinks
    and Talk callbacks are already detached synchronously and call-generation
    guards block late voice or hangup actions from affecting a new visitor."""
    a, procs, gate = acc
    info = session()
    a.sessions = {"s1": info}
    a._char_ring = SimpleNamespace(set_value=lambda _v: None)
    a._char_ring_switch = None
    ringing = [True]
    monkeypatch.setattr(hk.sip, "ringing", lambda: ringing[0])

    release_ffmpeg = asyncio.Event()

    class SlowProc(FakeProc):
        def terminate(self):
            pass

        def kill(self):
            pass

        async def wait(self):
            await release_ffmpeg.wait()
            self.returncode = -15
            return self.returncode

    async def spawn_slow(*_a, **_k):
        p = SlowProc()
        procs.append(p)
        return p

    monkeypatch.setattr(hk.asyncio, "create_subprocess_exec", spawn_slow)

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        a._hub.in_call = False
        a._hub.video_active = True
        assert await a.start_stream(info, {})
        old_video = FakeVideo.instances[0]
        old_tap = FakeTap.instances[0]
        old_bridge = FakeBridge.instances[0]
        captured_first_voice = old_bridge.on_first_voice
        assert old_video.on_live in a.sinks
        assert old_tap.attached is True

        # Begin closing: ffmpeg is suspended on release_ffmpeg.
        closing = asyncio.create_task(a.stop_stream(info))
        await asyncio.sleep(0)

        # Even before stop_ffmpeg completes, shared sinks and callbacks are off.
        assert old_video.on_live not in a.sinks
        assert old_tap.attached is False
        assert old_bridge.muted is True
        assert old_video.on_tmmbr is None

        # A brand-new visitor rings while the old view is still shutting down.
        a._answered = True
        a._call_gen += 1
        a._hub.in_call = False
        ringing[0] = True
        captured_first_voice()
        await asyncio.sleep(0)
        assert "answer" not in a._hub.log

        # Finish closing the old session: it must not hang up the new generation.
        release_ffmpeg.set()
        await closing
        await _drain_tasks(a)
        assert "hangup" not in a._hub.log

    asyncio.run(scenario())


def test_standby_cancelled_at_transcoder_lock_cleans_up_and_viewer_adopts(transcoding, acc, monkeypatch):
    """Cancelling _prewarm_standby after start() while waiting on
    _transcoder_lock must detach and stop the standby encoder; and a cellular
    viewer arriving while standby is mid-start adopts it cleanly."""
    a, _procs, gate = acc
    ringing = [True]
    monkeypatch.setattr(hk.sip, "ringing", lambda: ringing[0])
    a._hub.in_call = False
    a._hub.video_active = True

    async def scenario():
        # 1. Cancel while waiting for _transcoder_lock after start() attached sink.
        await a._transcoder_lock.acquire()
        try:
            task = asyncio.create_task(a._prewarm_standby(a._call_gen))
            for _ in range(50):
                if FakeTranscoder.instances and FakeTranscoder.instances[-1].feed in a.sinks:
                    break
                await asyncio.sleep(0.01)
            standby = FakeTranscoder.instances[-1]
            assert standby.feed in a.sinks
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            a._transcoder_lock.release()
        assert standby.stopped is True
        assert standby.feed not in a.sinks
        assert getattr(a, "_standby_transcoder", None) is None

        # 2. Cellular viewer arriving while standby is mid-start adopts it.
        FakeTranscoder.instances.clear()
        lan_tc = await a._ensure_transcoder()
        assert lan_tc is not None and lan_tc.max_bitrate == 300
        FakeTranscoder.gate = asyncio.Event()
        a._standby_task_gen = a._call_gen
        a._standby_task = a._spawn(a._prewarm_standby(a._call_gen))
        await asyncio.sleep(0.01)
        assert len(FakeTranscoder.instances) == 2
        in_flight_standby = FakeTranscoder.instances[-1]
        assert in_flight_standby.max_bitrate == 132

        gate["open"] = asyncio.Event()
        gate["open"].set()
        info = session()
        a.sessions = {"s1": info}
        viewer_task = asyncio.create_task(a.start_stream(info, {
            "width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132,
        }))
        await asyncio.sleep(0.02)
        FakeTranscoder.gate.set()
        FakeTranscoder.gate = None
        assert await viewer_task
        await _drain_tasks(a)
        assert a._transcoder is in_flight_standby
        assert len(FakeTranscoder.instances) == 2, "no duplicate cellular ffmpeg spawned"
        await a.stop_stream(info)
        await a._stop_transcoder()
        await _drain_tasks(a)

    asyncio.run(scenario())


def test_active_ring_snapshot_timeout_returns_idle_never_previous_visitor(acc, monkeypatch):
    """During a new ring, snapshot timeout must return IDLE_IMAGE rather than
    leaking the previous visitor's _last_frame or an older disk photo; once
    idle again, the Home tile still keeps the previous visitor's image."""
    a, _procs, _gate = acc
    a._char_ring = SimpleNamespace(set_value=lambda _v: None)
    a._char_ring_switch = None
    ringing = [False]
    monkeypatch.setattr(hk.sip, "ringing", lambda: ringing[0])
    monkeypatch.setattr(hk, "SNAPSHOT_WAIT", 0.05)
    monkeypatch.setattr(hk.hkm, "last_frame", lambda: None)
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: False)
    a._hub.in_call = False
    a._last_frame = b"previous visitor"
    a._last_frame_gen = a._call_gen

    async def scenario():
        # New visitor rings: _call_gen advances, no frame arrives in time.
        ringing[0] = True
        a.ring()
        snap = await a.async_get_snapshot({})
        assert snap == hk.hkm.IDLE_IMAGE

        # Once idle again, the Home tile still displays the prior visitor.
        ringing[0] = False
        assert await a.async_get_snapshot({}) == b"previous visitor"

        # Idle disk read interrupted by a new ring must not return the old photo.
        a._last_frame = None
        a._photo_read = False
        read_started = asyncio.Event()
        allow_finish = asyncio.Event()

        class SlowHass:
            async def async_add_executor_job(self, _fn, *_args):
                read_started.set()
                await allow_finish.wait()
                return b"disk photo from yesterday"

        a._hass = SlowHass()
        idle_snap = asyncio.create_task(a.async_get_snapshot({}))
        await read_started.wait()
        ringing[0] = True
        a.ring()
        allow_finish.set()
        assert await idle_snap == hk.hkm.IDLE_IMAGE
        assert a._last_frame is None

    asyncio.run(scenario())


def test_direct_fallback_promotes_on_first_keyframe_and_exit_retries_transcoder(
    transcoding, acc, monkeypatch,
):
    """A cellular view that fell back to direct panel RTP (initial keyframe
    timeout) is marked awaiting_tc and promoted onto the transcoder as soon as
    on_keyframe fires; an unexpected mid-call transcoder exit retries with
    bounded backoff and promotes the view back onto the replacement."""
    a, _procs, gate = acc
    info = session()
    a.sessions = {"s1": info}
    monkeypatch.setattr(hk, "KEYFRAME_WAIT", 0.03)
    monkeypatch.setattr(hk, "TRANSCODER_RETRY_DELAYS", (0.02, 0.05))

    orig_start = FakeTranscoder.start
    first_has_kf = [False]

    async def start_maybe_kf(self, backlog, on_ready=None, defer=False):
        ok = await orig_start(self, backlog, on_ready=on_ready, defer=defer)
        self.gop.has_keyframe = first_has_kf[0]
        self.gop.packets = [b"sps_tc", b"idr_tc"] if first_has_kf[0] else []
        return ok

    FakeTranscoder.start = start_maybe_kf
    try:
        async def scenario():
            gate["open"] = asyncio.Event()
            gate["open"].set()
            # 1. Opening transcoder has no keyframe within KEYFRAME_WAIT -> direct fallback.
            assert await a.start_stream(info, {
                "width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132,
            })
            tc1 = a._transcoder
            video = FakeVideo.instances[0]
            assert tc1 is not None and tc1.max_bitrate == 132
            assert info.get("awaiting_tc") is True
            assert "video_tc" not in info
            assert video.on_live in a.sinks

            # Transcoder completes its first valid IDR -> promotes automatically!
            tc1.gop.has_keyframe = True
            tc1.gop.packets = [b"sps_tc1", b"idr_tc1"]
            tc1.on_keyframe(tc1)
            assert info.get("video_tc") is tc1
            assert not info.get("awaiting_tc")
            assert video.on_live not in a.sinks
            assert video.on_live in tc1.sinks
            assert video.switches[-1] == ([b"sps_tc1", b"idr_tc1"], [])

            # 2. Unexpected mid-call exit falls back to direct, then bounded retry recovers!
            first_has_kf[0] = True
            a._on_transcoder_exit(tc1)
            assert a._transcoder is None
            assert info.get("awaiting_tc") is True
            assert video.on_live in a.sinks

            for _ in range(50):
                if a._transcoder is not None and info.get("video_tc") is a._transcoder:
                    break
                await asyncio.sleep(0.01)
            tc2 = a._transcoder
            assert tc2 is not None and tc2 is not tc1
            assert tc2.max_bitrate == 132
            assert info.get("video_tc") is tc2
            assert not info.get("awaiting_tc")
            assert video.on_live in tc2.sinks
            assert video.on_live not in a.sinks

            await a.stop_stream(info)
            await a._stop_transcoder()
            await _drain_tasks(a)

        asyncio.run(scenario())
    finally:
        FakeTranscoder.start = orig_start


def test_180_ring_talk_mode_skips_video_wait_and_upgrades_placeholder_after_answer(
    transcoding, acc, monkeypatch,
):
    """A Talk-mode 180 Ringing without early media skips the 2.0 s VIDEO_WAIT
    so AudioBridge opens immediately, keeps v_sock on DirectVideo with a
    replaceable black placeholder, and upgrades via DirectVideo.switch_source()
    once Talk answers and panel video starts flowing."""
    import time as _time

    a, procs, gate = acc
    _ringing(monkeypatch, a)
    a._hub.video_active = False
    video_ready = [False]
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video_ready[0])
    monkeypatch.setattr(hk.hkm, "video_negotiated", lambda _hub: video_ready[0])
    monkeypatch.setitem(hk.sip.pending_incoming, "active", True)
    monkeypatch.setitem(hk.sip.pending_incoming, "early", False)
    monkeypatch.setitem(hk.sip.pending_incoming, "resp", "SIP/2.0 180 Ringing\r\n")
    # Keep real VIDEO_WAIT = 2.0 s to prove we do NOT stall for it!
    monkeypatch.setattr(hk, "VIDEO_WAIT", 2.0)

    info = session()
    a.sessions = {"s1": info}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        t0 = _time.monotonic()
        assert await a.start_stream(info, {
            "width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132,
        })
        elapsed = _time.monotonic() - t0
        assert elapsed < 0.5, f"should skip 2 s VIDEO_WAIT, took {elapsed:.2f}s"
        assert "answer" not in a._hub.log
        assert info.get("video") is FakeVideo.instances[0]
        assert info.get("placeholder_proc") is not None
        assert not closed(info["v_sock"])

        # User presses Talk -> answers -> ACK negotiates video and RTP arrives!
        FakeBridge.instances[0].on_first_voice()
        await asyncio.sleep(0.01)
        assert "answer" in a._hub.log
        a._hub.video_active = True
        video_ready[0] = True

        for _ in range(50):
            if info.get("video_tc") is not None:
                break
            await asyncio.sleep(0.01)

        tc = a._transcoder
        assert tc is not None and tc.max_bitrate == 132
        assert info.get("video_tc") is tc
        assert info.get("placeholder_proc") is None
        assert FakeVideo.instances[0].on_live in tc.sinks
        assert len(FakeVideo.instances[0].switches) == 1

        await a.stop_stream(info)
        await a._stop_transcoder()
        await _drain_tasks(a)

    asyncio.run(scenario())


def test_standby_is_video_only_preserves_primary_snapshot_and_answer_flushes_pre_answer(
    transcoding, acc, monkeypatch,
):
    """M7 + H4: Standby cellular prewarm runs with snapshots=False, preserves
    the retiring primary encoder's concealed JPEG on promotion and returns it
    IMMEDIATELY (0 ms wait, NOT 3 s SNAPSHOT_WAIT) until frame_grabber produces
    a newer frame, and 3-state talk_mode holds across unanswered / offerless
    answer until media._notify_tx_ready() flushes buffered audio."""
    import time as _time

    a, _procs, gate = acc
    ringing = [True]
    monkeypatch.setattr(hk.sip, "ringing", lambda: ringing[0])
    # Keep real SNAPSHOT_WAIT = 3.0 s to prove preserved standby JPEG returns immediately!
    monkeypatch.setattr(hk, "SNAPSHOT_WAIT", 3.0)
    grabber = [None]
    monkeypatch.setattr(hk.hkm, "last_frame", lambda: grabber[0])
    ap = SimpleNamespace(remote_addr=None, tx_enabled=False, tx_buf=bytearray(),
                                tx_over={}, tx_owner=media._NOBODY)
    monkeypatch.setattr(media, "audio_proto", ap)
    a._hub.in_call = False
    a._hub.video_active = True

    async def scenario():
        primary = await a._ensure_transcoder()
        assert primary is not None and primary.snapshots is True
        primary.last_jpeg = b"concealed_ring_jpeg"
        await a._prewarm_standby(a._call_gen)
        standby = a._standby_transcoder
        assert standby is not None and standby.snapshots is False

        # Cellular viewer promotes video-only standby: primary's ring JPEG is
        # returned immediately (not waiting 3 s) while frame_grabber catches up.
        gate["open"] = asyncio.Event()
        gate["open"].set()
        info = session()
        a.sessions = {"s1": info}
        assert await a.start_stream(info, {
            "width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132,
        })
        await _drain_tasks(a)
        assert a._transcoder is standby
        t0 = _time.monotonic()
        assert await a.async_get_snapshot({}) == b"concealed_ring_jpeg"
        assert _time.monotonic() - t0 < 0.2, "must not pay 3 s SNAPSHOT_WAIT for preserved JPEG"
        # Once frame_grabber delivers a live frame, snapshot prefers the live one.
        grabber[0] = b"fresh_live_jpeg"
        assert await a.async_get_snapshot({}) == b"fresh_live_jpeg"

        # 3-state talk_mode: holds during ring AND after offerless answer until
        # media._notify_tx_ready() signals audio_proto.remote_addr + tx_enabled!
        bridge = FakeBridge.instances[0]
        events = []
        bridge.flush_pre_answer = lambda: events.append("flush")
        bridge.clear_pre_answer = lambda: events.append("clear")
        assert bridge.talk_mode() == "hold"

        ringing[0] = False
        await a._answer("Talk", expected_gen=a._call_gen)  # ringing already False -> set True to answer
        ringing[0] = True
        await a._answer("Talk", expected_gen=a._call_gen)
        ringing[0] = False
        assert bridge.talk_mode() == "hold", "offerless in_call without audio_tx_ready still holds"

        # ACK SDP sets up audio TX -> talk_mode flips to 'deliver' and _notify_tx_ready flushes!
        ap.remote_addr = ("192.0.2.1", 4000)
        ap.tx_enabled = True
        assert bridge.talk_mode() == "deliver"
        before_notify = len(events)
        media._notify_tx_ready()
        assert len(events) == before_notify + 1 and events[-1] == "flush"

        # Failed answer clears any pre-answer buffer instead of leaking it.
        a._answered = False
        a._hub.in_call = False
        ringing[0] = True

        async def fail_answer():
            return False, "busy"

        monkeypatch.setattr(a._hub, "async_answer", fail_answer)
        await a._answer("Talk", expected_gen=a._call_gen)
        assert events[-1] == "clear"

        await a.stop_stream(info)
        await a._stop_transcoder()
        await _drain_tasks(a)

    asyncio.run(scenario())


def test_180_ring_placeholder_survives_delayed_200ok_send_and_unload_kills_retired_proc(
    transcoding, acc, monkeypatch,
):
    """H3 + M3:
    1) During a delayed 200 OK send (ringing=False, in_call=False,
       call_coming=False, sip.answering()=True), _upgrade_ring_video() MUST stay
       alive and upgrade the placeholder once ACK delivers video.
    2) If unload cancels the placeholder retirement task before its first step,
       async_close_views() still terminates the owned retiring process."""
    a, procs, gate = acc
    _ringing(monkeypatch, a)
    a._hub.video_active = False
    a._hub.call_coming = False
    video_ready = [False]
    answering_flag = [False]
    ringing_flag = [True]
    monkeypatch.setattr(hk.sip, "ringing", lambda: ringing_flag[0])
    monkeypatch.setattr(hk.sip, "answering", lambda _cid=None: answering_flag[0])
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video_ready[0])
    monkeypatch.setattr(hk.hkm, "video_negotiated", lambda _hub: video_ready[0])
    monkeypatch.setitem(hk.sip.pending_incoming, "active", True)
    monkeypatch.setitem(hk.sip.pending_incoming, "early", False)
    monkeypatch.setitem(hk.sip.pending_incoming, "resp", "SIP/2.0 180 Ringing\r\n")

    info = session()
    a.sessions = {"s1": info}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {
            "width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132,
        })
        placeholder_proc = info["placeholder_proc"]
        assert placeholder_proc is not None

        # Simulate transient 200 OK send window: ringing=False, in_call=False,
        # call_coming=False, ONLY sip.answering()=True for 60 ms (3 poll ticks).
        ringing_flag[0] = False
        answering_flag[0] = True
        a._hub.in_call = False
        a._hub.call_coming = False
        await asyncio.sleep(0.06)
        assert info.get("video_upgrade_task") is not None and not info["video_upgrade_task"].done()

        # 200 OK completes and ACK delivers video -> placeholder upgrades!
        answering_flag[0] = False
        a._hub.in_call = True
        a._hub.video_active = True
        video_ready[0] = True
        for _ in range(50):
            if info.get("video_tc") is not None:
                break
            await asyncio.sleep(0.01)
        assert info.get("video_tc") is a._transcoder
        assert info.get("placeholder_proc") is None

        # M3: Simulate an unstarted retirement task cancelled on unload:
        # _retire_proc keeps ownership so async_close_views() terminates it!
        unstarted = FakeProc()
        a._retire_proc(unstarted)
        for task in list(a._tasks):
            task.cancel()  # cancel BEFORE the retirement task runs its first step!
        assert unstarted.returncode is None
        await a.async_close_views()
        assert unstarted.returncode is not None, "unload must terminate retired placeholder proc"
        await a._stop_transcoder()
        await _drain_tasks(a)

    asyncio.run(scenario())


def test_delayed_first_rtp_and_zero_migrated_crash_recover_cellular_transcoder(
    transcoding, acc, monkeypatch,
):
    """H5:
    1) When SDP negotiated video but first RTP arrives after VIDEO_WAIT, the
       session still sets awaiting_tc=True and recovers to the 132k transcoder
       once delayed RTP arrives.
    2) If a transcoder exits mid-call before producing its first IDR (0
       migrated transcoded sinks, 1 awaiting_tc direct session), recovery still
       schedules and promotes the waiting session."""
    a, _procs, gate = acc
    monkeypatch.setattr(hk, "VIDEO_WAIT", 0.02)
    monkeypatch.setattr(hk, "KEYFRAME_WAIT", 0.02)
    monkeypatch.setattr(hk, "TRANSCODER_RETRY_DELAYS", (0.02, 0.05))
    video_ready = [False]
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video_ready[0])
    monkeypatch.setattr(hk.hkm, "video_negotiated", lambda _hub: True)

    async def scenario():
        # Part 1: delayed first RTP after VIDEO_WAIT starts the replaceable
        # black placeholder immediately and promotes to the 132k transcoder
        # once panel video finally arrives.
        gate["open"] = asyncio.Event()
        gate["open"].set()
        info = session()
        a.sessions = {"s1": info}
        assert await a.start_stream(info, {
            "width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132,
        })
        assert info.get("placeholder_proc") is not None
        assert info.get("video_upgrade_task") is not None
        assert a._transcoder is None
        # Keep waiting while video_ready is still False (upgrade watcher must NOT give up!).
        await asyncio.sleep(0.08)
        assert a._transcoder is None
        assert info.get("placeholder_proc") is not None

        # Delayed RTP finally arrives -> placeholder retires & 132k transcoder takes over!
        video_ready[0] = True
        for _ in range(50):
            if a._transcoder is not None and info.get("video_tc") is a._transcoder:
                break
            await asyncio.sleep(0.01)
        tc1 = a._transcoder
        assert tc1 is not None and tc1.max_bitrate == 132
        assert info.get("video_tc") is tc1
        assert info.get("placeholder_proc") is None

        # Part 2: encoder exits with 0 attached video_tc sinks while a view has awaiting_tc=True.
        info.pop("video_tc", None)
        info["awaiting_tc"] = True
        a._on_transcoder_exit(tc1)
        assert a._transcoder is None
        for _ in range(50):
            if a._transcoder is not None and info.get("video_tc") is a._transcoder:
                break
            await asyncio.sleep(0.01)
        tc2 = a._transcoder
        assert tc2 is not None and tc2 is not tc1 and info.get("video_tc") is tc2

        await a.stop_stream(info)
        await a._stop_transcoder()
        await _drain_tasks(a)

    asyncio.run(scenario())


def test_generation_bump_detaches_old_media_synchronously_and_standby_wait_propagates_cancel(
    transcoding, acc, monkeypatch,
):
    """H6 + M2 + M7:
    1) Both on_video_ended() and a ring() generation bump (after a missed end
       event) detach old-generation video sinks and mute old bridges synchronously
       BEFORE any async teardown runs.
    2) Cancelling a viewer awaiting an in-flight standby propagates CancelledError
       instead of swallowing it and spawning a leaked transcoder.
    3) An answered incoming call (_ring_gen == _call_gen, in_call=True,
       ringing=False) with no frame yet still returns IDLE_IMAGE rather than
       leaking the previous visitor's _last_frame."""
    a, _procs, gate = acc
    a._char_ring = SimpleNamespace(set_value=lambda _v: None)
    a._char_ring_switch = None
    ringing = [False]
    video_ready = [True]
    monkeypatch.setattr(hk.sip, "ringing", lambda: ringing[0])
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video_ready[0])
    monkeypatch.setattr(hk.hkm, "last_frame", lambda: None)
    monkeypatch.setattr(hk, "SNAPSHOT_WAIT", 0.04)

    async def scenario():
        # H6: direct view opened on gen 0; ring() bumps gen to 1 -> synchronous detach!
        a._smooth = False
        gate["open"] = asyncio.Event()
        gate["open"].set()
        info = session()
        a.sessions = {"s1": info}
        assert await a.start_stream(info, {})
        old_video = FakeVideo.instances[0]
        old_bridge = FakeBridge.instances[0]
        assert old_video.on_live in a.sinks
        assert old_bridge.talk_mode() in ("hold", "deliver")

        # Missed end event: new ring arrives with video_ready=False -> gen bumps 0 -> 1.
        a._hub.in_call = False
        video_ready[0] = False
        ringing[0] = True
        a.ring()
        # Synchronously (no await!) old sink is detached and talk_mode is 'discard'.
        assert old_video.on_live not in a.sinks
        assert old_bridge.muted is True
        assert old_bridge.talk_mode() == "discard"
        await _drain_tasks(a)

        # M7: answered incoming call (_ring_gen == _call_gen) never leaks prior visitor!
        a._last_frame = b"previous visitor"
        a._last_frame_gen = a._call_gen - 1
        ringing[0] = False
        a._hub.in_call = True
        assert await a.async_get_snapshot({}) == hk.hkm.IDLE_IMAGE

        # M2: cancelling _ensure_transcoder() while awaiting in-flight standby propagates cancel!
        a._smooth = True
        a._hub.in_call = False
        video_ready[0] = True
        ringing[0] = True
        a.sessions = {}
        FakeTranscoder.instances.clear()
        lan_tc = await a._ensure_transcoder()
        assert lan_tc is not None
        FakeTranscoder.gate = asyncio.Event()
        a._standby_task_gen = a._call_gen
        a._standby_task = a._spawn(a._prewarm_standby(a._call_gen))
        await asyncio.sleep(0.01)
        before_count = len(FakeTranscoder.instances)

        waiter = asyncio.create_task(a._ensure_transcoder(
            target={"max_bitrate": 132, "max_width": 480, "max_height": 360, "max_fps": 15},
        ))
        await asyncio.sleep(0.01)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert len(FakeTranscoder.instances) == before_count, "cancelled viewer must not spawn new tc"

        FakeTranscoder.gate.set()
        FakeTranscoder.gate = None
        await a._stop_transcoder()
        await _drain_tasks(a)

    asyncio.run(scenario())


def test_combined_sip_offerless_180_answer_ack_flushes_real_talk_bridge_and_upgrades_video(
    transcoding, acc, monkeypatch,
):
    """End-to-end integration of production sip.do_answer_incoming(),
    sip._process_request(ACK), media._notify_tx_ready(), real AudioBridge
    pre-answer buffering, and VimarDoorbell 180-ring placeholder upgrade with
    controlled async barriers (exercises H3 + H4 + M3 without mocking the
    answer/flush glue)."""
    import base64
    import struct

    from custom_components.vimar_intercom import homekit_audio as hka

    a, _procs, gate = acc
    sip = hk.sip
    monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", False)
    # Restore real sip.ringing (the acc fixture stubs it to False).
    monkeypatch.setattr(
        sip, "ringing",
        lambda cid=None: bool(sip.pending_incoming["active"])
        and (cid is None or sip.pending_incoming["cid"] == cid),
    )
    video_ready = [False]
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: video_ready[0])
    monkeypatch.setattr(hk.hkm, "video_negotiated", lambda _hub: video_ready[0])
    ap = SimpleNamespace(remote_addr=None, tx_enabled=False, tx_buf=bytearray(),
                                tx_over={}, tx_owner=media._NOBODY)
    monkeypatch.setattr(media, "audio_proto", ap)

    send_entered = asyncio.Event()
    release_send = asyncio.Event()

    async def fake_sip_send(msg):
        if msg.startswith("SIP/2.0 200 OK"):
            send_entered.set()
            await release_send.wait()

    async def fake_setup_media(remote, *_args):
        ap.remote_addr = ("192.0.2.10", remote["audio"]["port"])
        ap.tx_enabled = True
        media._notify_tx_ready()

    async def noop_async(*_a, **_k):
        pass

    monkeypatch.setattr(sip, "send", fake_sip_send)
    monkeypatch.setattr(sip.media, "setup_media", fake_setup_media)
    monkeypatch.setattr(sip, "broadcast", noop_async)
    monkeypatch.setattr(sip, "send_keyframe_request", noop_async)
    monkeypatch.setattr(sip, "_start_call_media_watchdog", lambda _cid: None)

    # Wire real Hub properties backed by real sip state.
    a._hub.video_active = False
    a._hub.in_call = False
    a._hub.call_coming = False

    async def real_async_answer():
        ok, msg = await sip.do_answer_incoming()
        a._hub.in_call = sip.in_call
        return ok, msg

    monkeypatch.setattr(a._hub, "async_answer", real_async_answer)

    # Use real AudioBridge (with socket start stubbed) so _pump_pcm + flush_pre_answer run for real.
    bridges: list[hka.AudioBridge] = []

    class LiveAudioBridge(hka.AudioBridge):
        encoder_port = 9

        async def start(self):
            bridges.append(self)

        def prewarm_talk(self):
            pass

        async def stop(self):
            self._stopping = True
            self.clear_pre_answer()

    monkeypatch.setattr(hk, "AudioBridge", LiveAudioBridge)

    ack_sdp = (
        "v=0\r\no=- 1 1 IN IP4 192.0.2.10\r\ns=panel\r\nc=IN IP4 192.0.2.10\r\nt=0 0\r\n"
        "m=audio 4000 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=sendrecv\r\n"
        "m=video 4002 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=sendrecv\r\n"
    )
    ack_msg = (
        "ACK sip:u@192.0.2.1:5070 SIP/2.0\r\n"
        "Via: SIP/2.0/TLS 192.0.2.10:5061;branch=z9hG4bKack9\r\n"
        "From: <sip:55001@vimar.test>;tag=c1\r\n"
        "To: <sip:u@vimar.test>;tag=m1\r\n"
        "Call-ID: cid-e2e-180\r\n"
        "CSeq: 1 ACK\r\n"
        "Content-Type: application/sdp\r\n"
        f"Content-Length: {len(ack_sdp)}\r\n\r\n{ack_sdp}"
    )
    loud = struct.pack("<160h", *([4000, -4000] * 80))

    class OnceStdout:
        def __init__(self, data: bytes):
            self._data = data

        async def read(self, _n):
            d, self._data = self._data, b""
            return d

    async def scenario():
        sip.pending_incoming.update({
            "active": True,
            "early": False,
            "cid": "cid-e2e-180",
            "via_block": "Via: SIP/2.0/TLS 192.0.2.10:5061;branch=z9hG4bKinv9\r\n",
            "from_hdr": "<sip:55001@vimar.test>;tag=c1",
            "to_hdr": "<sip:u@vimar.test>",
            "cseq": "1 INVITE",
            "my_tag": "m1",
            "caller_uri": "sip:55001@vimar.test",
            "caller_tag": "c1",
            "contact": "sip:55001@192.0.2.10:5061",
            "route_set": [],
            "body": "",
            "sdp": None,
            "resp": "SIP/2.0 180 Ringing\r\n",
            "cancelled": False,
            "cancelled_elsewhere": False,
        })
        gate["open"] = asyncio.Event()
        gate["open"].set()
        info = session()
        info["a_srtp_key"] = base64.b64encode(b"\x11" * 30).decode()
        a.sessions = {"s1": info}
        assert await a.start_stream(info, {
            "width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132,
        })
        bridge = bridges[0]

        # Caller speaks 120 ms (6 loud 20 ms frames) then pauses: voice gate
        # triggers real sip.do_answer_incoming(), which suspends in send(200 OK).
        bridge._talk_proc = SimpleNamespace(stdout=OnceStdout(loud * 6))
        await bridge._pump_pcm()
        await asyncio.wait_for(send_entered.wait(), 1.0)

        # Transient 200 OK send window: ringing=False, in_call=False, answering=True.
        assert sip.ringing() is False and sip.in_call is False and sip.answering("cid-e2e-180") is True
        await asyncio.sleep(0.05)  # > 2 upgrade-watcher polls
        assert info.get("video_upgrade_task") is not None and not info["video_upgrade_task"].done()
        assert len(bridge._pre_answer_buf) == 6 and len(ap.tx_buf) == 0

        # 200 OK finishes, in_call=True, still awaiting ACK SDP -> buffer STILL held!
        release_send.set()
        for _ in range(50):
            if sip.in_call:
                break
            await asyncio.sleep(0.01)
        assert sip.in_call is True and a._answered is True
        assert len(bridge._pre_answer_buf) == 6 and len(ap.tx_buf) == 0

        # Delayed-offer ACK arrives -> setup_media enables TX -> buffer flushes
        # automatically even though the user stopped speaking!
        ack_tasks = []
        await sip._process_request(ack_msg, lambda c, _n: ack_tasks.append(asyncio.create_task(c)))
        await asyncio.gather(*ack_tasks)
        assert len(bridge._pre_answer_buf) == 0
        assert len(ap.tx_buf) == 6 * 160, "all 120 ms flushed intact (>640 B LAN cap) on ACK media setup"

        # Panel video starts flowing -> placeholder upgrades onto 132k transcoder!
        a._hub.video_active = True
        video_ready[0] = True
        for _ in range(50):
            if info.get("video_tc") is not None:
                break
            await asyncio.sleep(0.01)
        assert info.get("video_tc") is a._transcoder
        assert a._transcoder.max_bitrate == 132
        assert info.get("placeholder_proc") is None

        await a.stop_stream(info)
        await a._stop_transcoder()
        await _drain_tasks(a)

    asyncio.run(scenario())


def test_external_answer_tx_ready_and_stale_answer_completion(acc, monkeypatch):
    a, _, _ = acc
    monkeypatch.setattr(hk.sip, "answering", lambda: True)
    monkeypatch.setattr(media, "audio_proto", SimpleNamespace(remote_addr=("127.0.0.1", 1), tx_enabled=True))
    a._hub.in_call = True
    # enable_tx fires the only callback while SIP is still completing an HA answer.
    assert a._session_talk_mode({"call_gen": 0}) == "deliver"

    a._hub.in_call = False
    monkeypatch.setattr(hk.sip, "ringing", lambda: True)
    cleared = []

    async def replaced():
        a._call_gen += 1
        bridge = SimpleNamespace(clear_pre_answer=lambda: cleared.append(True))
        a.sessions["new"] = {"bridge": bridge, "call_gen": a._call_gen}
        return False, "ended"

    a._hub.async_answer = replaced
    asyncio.run(a._answer("Talk"))
    assert not cleared


def test_old_teardown_cannot_stop_next_calls_encoder(transcoding):
    a = transcoding

    async def scenario():
        old = await a._ensure_transcoder()
        a.on_video_ended()
        # No scheduling gap between the end event and the new startup.
        new = await a._ensure_transcoder()
        await _drain_tasks(a)
        assert old.stopped and new.running and a._transcoder is new
        assert new.feed in a.sinks
        await a._stop_transcoder()

    asyncio.run(scenario())


def test_unload_before_standby_retirement_starts(transcoding, monkeypatch):
    a = transcoding
    _ringing(monkeypatch, a)

    async def scenario():
        await a._prewarm_standby(a._call_gen)
        standby = a._standby_transcoder
        a._retire_standby()
        for task in list(a._tasks):
            task.cancel()
        await a.async_close_views()
        assert standby.stopped and standby.feed not in a.sinks

    asyncio.run(scenario())


def test_new_sip_dialog_with_fast_early_video_invalidates_previous_snapshot(acc, monkeypatch):
    a, _, _ = acc
    _ringing(monkeypatch, a)
    a._char_ring = SimpleNamespace(set_value=lambda _v: None)
    a._char_ring_switch = None
    monkeypatch.setattr(hk.hkm, "last_frame", lambda: None)
    monkeypatch.setattr(hk, "SNAPSHOT_WAIT", 0)
    monkeypatch.setitem(hk.sip.pending_incoming, "cid", "first")
    a.ring()
    a._last_frame, a._last_frame_gen = b"previous", a._call_gen
    a.ring()
    assert asyncio.run(a.async_get_snapshot({})) == b"previous"
    # Missed end and 183 media already flowing before the ring callback.
    monkeypatch.setitem(hk.sip.pending_incoming, "cid", "second")
    a.ring()
    assert asyncio.run(a.async_get_snapshot({})) == hk.hkm.IDLE_IMAGE


def test_encoder_waiter_cannot_retire_next_calls_standby(transcoding):
    a = transcoding

    async def scenario():
        tc = await a._ensure_transcoder()
        async with a._transcoder_lock:
            info = {"call_gen": a._call_gen}
            waiter = asyncio.create_task(a._ensure_transcoder(info))
            await asyncio.sleep(0)
            info["stopping"] = True
        assert await waiter is None
        assert a._transcoder is tc
        await a._stop_transcoder()

    asyncio.run(scenario())


def test_late_offerless_ack_on_open_survives_encoder_spawn_errors(transcoding, acc, monkeypatch):
    a, _, gate = acc
    _ringing(monkeypatch, a)
    a._answer_on_open = True
    a._hub.video_active = False
    monkeypatch.setitem(hk.sip.pending_incoming, "active", True)
    monkeypatch.setitem(hk.sip.pending_incoming, "early", False)
    monkeypatch.setitem(hk.sip.pending_incoming, "resp", "SIP/2.0 180 Ringing\r\n")
    monkeypatch.setitem(hk.sip.call_state, "incoming", True)
    monkeypatch.setitem(hk.sip.call_state, "remote_sdp", None)
    monkeypatch.setattr(hk.hkm, "video_ready", lambda hub: hub.video_active)
    monkeypatch.setattr(hk.hkm, "video_negotiated", lambda hub: hub.video_active)
    monkeypatch.setattr(hk, "VIDEO_WAIT", 0.02)
    monkeypatch.setattr(hk, "TRANSCODER_RETRY_DELAYS", (0.01, 0.01))
    start = FakeTranscoder.start

    async def flaky_start(tc, *args, **kwargs):
        if len(FakeTranscoder.instances) < 3:
            raise OSError("transient spawn failure")
        return await start(tc, *args, **kwargs)

    monkeypatch.setattr(FakeTranscoder, "start", flaky_start)

    async def scenario():
        gate["open"].set()
        info = session()
        a.sessions = {"s1": info}
        assert await a.start_stream(info, {"v_max_bitrate": 132})
        assert info.get("placeholder_proc") is not None
        a._hub.video_active = True
        await asyncio.wait_for(info["video_upgrade_task"], 1)
        assert info["awaiting_tc"] and info["video"].on_live in a.sinks
        await asyncio.wait_for(_drain_tasks(a), 1)
        assert info["video_tc"].max_bitrate == 132
        assert all(tc.stopped for tc in FakeTranscoder.instances[:2])
        await a.stop_stream(info)
        await a._stop_transcoder()

    asyncio.run(scenario())


def test_closing_a_view_kills_its_rtp_only_ffmpegs_at_once(acc):
    """No SIGTERM and wait: they have no file to finish, and the BYE that frees
    the panel for the next call comes after them."""
    a, _procs, _gate = acc
    signals = []

    class Proc(FakeProc):
        def terminate(self):
            signals.append("terminate")
            super().terminate()

        def kill(self):
            signals.append("kill")
            self.returncode = -9
            self._done.set()

    async def scenario():
        info = session()
        info.update(proc=Proc(), placeholder_proc=Proc())
        await a._do_close(info)
        a._retire_proc(Proc())
        await asyncio.gather(*a._tasks)

    asyncio.run(scenario())
    assert signals == ["kill"] * 3


def test_negotiated_video_with_no_rtp_ever_falls_back_to_black_placeholder(
    transcoding, acc, monkeypatch,
):
    """When SIP SDP negotiates video (video_negotiated=True) but panel video
    RTP never arrives within VIDEO_WAIT, the view must feed the black H.264
    placeholder instead of leaving DirectVideo silent, and clean it up on close."""
    a, _procs, gate = acc
    monkeypatch.setattr(hk, "VIDEO_WAIT", 0.02)
    monkeypatch.setattr(hk.hkm, "video_negotiated", lambda _hub: True)
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: False)

    async def scenario():
        gate["open"].set()
        info = session()
        a.sessions = {"s1": info}
        assert await a.start_stream(info, {"width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299})
        placeholder = info.get("placeholder_proc")
        assert placeholder is not None
        assert info.get("placeholder_tr") is not None
        assert info.get("video_upgrade_task") is not None
        # Video never arrives during the whole call: placeholder stays running.
        await asyncio.sleep(0.05)
        assert info.get("placeholder_proc") is placeholder
        assert a._transcoder is None
        # Closing the view tears down the placeholder cleanly.
        await a.stop_stream(info)
        await _drain_tasks(a)
        assert placeholder.returncode is not None
        assert info.get("placeholder_proc") is None
        assert info.get("placeholder_tr") is None

    asyncio.run(scenario())


def test_opening_view_waiting_in_stream_opened_joins_arriving_ring(acc, monkeypatch):
    """A view still waiting inside hub.stream_opened() (e.g. cloud reconnect or
    settle) when a ring arrives must move onto the ring's generation instead of
    being retired by ring() -> _advance_generation()."""
    a, _procs, gate = acc
    a._char_ring = SimpleNamespace(set_value=lambda _v: None)
    a._char_ring_switch = None
    a._hub.video_active = False
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: a._hub.video_active)
    monkeypatch.setattr(hk.hkm, "video_negotiated", lambda _hub: a._hub.video_active)

    async def scenario():
        gate["open"] = asyncio.Event()
        info = session()
        a.sessions[info["id"]] = info
        start = asyncio.create_task(a.start_stream(info, {}))
        await asyncio.sleep(0.02)  # blocked inside hub.stream_opened()
        assert info.get("_opening_call") is True
        old_gen = a._call_gen

        # Ring arrives while the view waits in stream_opened().
        _ringing(monkeypatch, a)
        monkeypatch.setitem(hk.sip.pending_incoming, "cid", "ring-while-opening")
        a.ring()
        assert a._call_gen == old_gen + 1
        assert info.get("call_gen") == a._call_gen
        assert not info.get("stopping")

        # stream_opened() returns True and early ring video arrives -> view joins!
        a._hub.video_active = True
        gate["open"].set()
        assert await asyncio.wait_for(start, 1.0) is True
        assert not info.get("stopping")
        assert info.get("call_gen") == a._call_gen
        await a.stop_stream(info)
        await _drain_tasks(a)

    asyncio.run(scenario())


def test_card_answer_retires_cellular_standby_without_homekit_view(transcoding, acc, monkeypatch):
    """When a ring is answered from the HA card (no HomeKit view open or
    opening), on_call_started() must retire the cellular standby encoder right
    away instead of leaving it encoding until the call ends."""
    a, _procs, gate = acc
    _ringing(monkeypatch, a)
    monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: True)

    async def scenario():
        a._standby_transcoder = FakeTranscoder(b"s", b"p", max_bitrate=132)
        a._standby_transcoder.generation = a._call_gen
        standby = a._standby_transcoder

        # Answered from the HA card with no HomeKit viewer -> standby retired!
        a._hub.in_call = True
        a.on_call_started()
        await _drain_tasks(a)
        assert a._standby_transcoder is None
        assert standby.stopped is True

        # If a HomeKit view IS starting (e.g. answer_on_open), standby stays available.
        a._standby_transcoder = FakeTranscoder(b"s", b"p", max_bitrate=132)
        standby2 = a._standby_transcoder
        info = session()
        info["starting"] = True
        a.sessions = {"s1": info}
        a.on_call_started()
        assert a._standby_transcoder is standby2
        assert not standby2.stopped
        await a._stop_transcoder()
        await _drain_tasks(a)

    asyncio.run(scenario())


def test_hub_register_call_start_callback_fires_and_unregisters(monkeypatch):
    """VimarIntercomHub.register_call_start_callback invokes listeners on
    call_started (e.g. HA card answer) and stops invoking them after unregister."""
    from custom_components.vimar_intercom import hub as hub_mod

    h = hub_mod.VimarIntercomHub()
    fired = []
    unreg = h.register_call_start_callback(lambda: fired.append("started"))
    monkeypatch.setattr(h, "_start_call_timeout", lambda: None)
    monkeypatch.setattr(h, "_start_keyframe_loop", lambda: None)

    async def scenario():
        await h._handle_broadcast("call_started", "Chiamata attiva!")
        assert fired == ["started"]
        unreg()
        await h._handle_broadcast("call_started", "Chiamata attiva!")
        assert fired == ["started"]

    asyncio.run(scenario())


def test_transcoder_retries_bounded_per_call_across_repeated_crashes(transcoding, acc, monkeypatch):
    """An encoder that repeatedly produces a keyframe and crashes mid-call must
    stop restarting once TRANSCODER_MAX_RETRIES_PER_CALL is exhausted, staying
    on direct video until a new call generation resets the budget."""
    a, _procs, gate = acc
    monkeypatch.setattr(hk, "TRANSCODER_RETRY_DELAYS", (0.01, 0.01))
    monkeypatch.setattr(hk, "TRANSCODER_MAX_RETRIES_PER_CALL", 2)

    async def scenario():
        gate["open"].set()
        info = session()
        a.sessions = {"s1": info}
        assert await a.start_stream(info, {"width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132})
        initial_tc = a._transcoder
        assert initial_tc is not None

        # Crash 1 and Crash 2 both recover (using up the 2-retry call budget).
        for _ in range(2):
            cur = a._transcoder
            assert cur is not None
            a._on_transcoder_exit(cur)
            for _ in range(50):
                if a._transcoder is not None and info.get("video_tc") is a._transcoder:
                    break
                await asyncio.sleep(0.01)
            assert a._transcoder is not None and a._transcoder is not cur

        # Crash 3 exceeds the per-call limit: stays on direct video, no new transcoder.
        count_before = len(FakeTranscoder.instances)
        a._on_transcoder_exit(a._transcoder)
        await asyncio.sleep(0.06)
        assert a._transcoder is None
        assert len(FakeTranscoder.instances) == count_before
        assert info.get("awaiting_tc") is True

        # A new call generation resets the retry budget.
        a._advance_generation()
        assert a._tc_retry_count == 0
        await a.stop_stream(info)
        await a._stop_transcoder()
        await _drain_tasks(a)

    asyncio.run(scenario())


# ── the visitor presses the bell twice ──
#
# A 40517 then hangs up the call and rings anew 1.6 s later. The view closed
# with the first call, and the phone stayed on its last picture for the whole
# second ring.

REAL_RINGING = hk.sip.ringing      # the acc fixture replaces it
PANEL, OTHER_PANEL = "sip:55001@example.invalid", "sip:55002@example.invalid"


class Street:
    """An accessory with an open view, and a panel that rings and hangs up."""

    def __init__(self, a, gate, monkeypatch, answer_on_open=True):
        self.a, self.gate, self.monkeypatch = a, gate, monkeypatch
        self.pending = {"active": False, "cid": None, "caller_uri": None}
        self.video = False
        self.free, self.byes, self.calls = [], [], 0
        monkeypatch.setattr(hk.sip, "pending_incoming", self.pending)
        monkeypatch.setattr(hk.sip, "ringing", lambda cid=None: self.pending["active"])
        monkeypatch.setattr(hk.hkm, "video_ready", lambda _hub: self.video)
        monkeypatch.setattr(hk.hkm, "video_negotiated", lambda _hub: self.video)
        monkeypatch.setattr(FakeVideo, "send_bye", lambda v: self.byes.append(v))
        monkeypatch.setattr(hk, "RERING_GRACE", 0.08)
        a._char_ring, a._char_ring_switch = SimpleNamespace(set_value=lambda _v: None), None
        a._answer_on_open, a._hub.in_call, a._hub.hanging_up = answer_on_open, False, False
        a._hub._busy_now = False
        a.set_streaming_available = self.free.append
        answer = a._hub.async_answer

        async def async_answer():
            ok = await answer()
            self.pending["active"] = False
            a.on_call_started()
            return ok

        a._hub.async_answer = async_answer

    def ring(self, caller=PANEL):
        self.calls += 1
        self.pending.clear()
        self.pending.update(active=True, cid=f"call{self.calls}", caller_uri=caller,
                            cancelled=False, cancelled_elsewhere=False)
        self.a._hub.in_call, self.video = False, False
        self.a.ring()
        self.video = True

    async def open(self):
        self.gate["open"] = asyncio.Event()
        self.gate["open"].set()
        info = self.a.sessions["s1"] = session()
        assert await self.a.start_stream(info, {"width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132})
        await asyncio.sleep(0.01)
        return info

    def panel_hangs_up(self, **reason):
        self.pending.update(active=False, **reason)
        self.a._hub.in_call = self.video = False
        self.a.on_video_ended()

    async def gone(self, info):
        for _ in range(100):
            if "closed_at" in info:
                break
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.01)
        assert info["stopping"] and FakeBridge.instances[0].stopped and FakeVideo.instances[0].stopped
        assert not FakeTap.instances[0].attached
        assert self.free == [0], "the phone is told once that the slot is free"
        assert self.a._hub._stream_viewers == 0


def test_a_second_press_of_the_bell_keeps_the_open_view(transcoding, acc, monkeypatch):
    a, procs, gate = acc

    async def scenario():
        s = Street(a, gate, monkeypatch)
        s.ring()
        info = await s.open()
        video, bridge, tap = info["video"], info["bridge"], info["tap"]
        assert a._answered and tap.attached
        first = a._transcoder

        s.panel_hangs_up()
        await asyncio.sleep(0.02)
        assert not s.byes and not s.free and not info.get("stopping")
        assert first.sinks == [] and not tap.attached, "cut off from the media of the call that ended"
        assert a._session_talk_mode(info) == "discard"

        s.ring()
        await asyncio.sleep(0.05)
        assert info["call_gen"] == a._call_gen and not info.get("held")
        assert a._transcoder is not first and a._transcoder.sinks == [video.on_live]
        assert len(video.switches) == 1 and tap.attached and bridge.rings == 1
        assert a._hub.log.count("answer") == 2 and a._answered
        await asyncio.sleep(0.1)          # past the grace: it stays open
        assert not s.byes and not s.free and not video.stopped and not bridge.stopped

        await a.stop_stream(info)
        await asyncio.sleep(0.02)
        assert a._hub.log[-1] == "hangup", "closing it ends the second call, as usual"
        await a._stop_transcoder()

    asyncio.run(scenario())
    assert all(p.returncode is not None for p in procs)


@pytest.mark.parametrize("transport", ["tls", "udp"])
@pytest.mark.parametrize("gap", [0.0, 0.3])
def test_a_held_view_does_not_let_a_reconnecting_av_call_the_panel(gap, transport, acc, monkeypatch):
    """/av (go2rtc, a recording) reopens by itself when the ring ends. The view
    held for the second ring still counts as a viewer, so the hub took that
    reopening for a person and called the panel: the second ring got 486."""
    from harness.peer import is_
    from harness.rig import Rig, run, wait_until

    a, _procs, _gate = acc

    async def scenario():
        async with Rig(monkeypatch, transport) as rig:
            hub = a._hub = rig.hub
            monkeypatch.setattr(hk.sip, "ringing", REAL_RINGING)
            monkeypatch.setattr(hk.hkm, "video_ready", lambda h: h.video_active)
            monkeypatch.setattr(hk.hkm, "video_negotiated", lambda h: h.video_active)
            a._char_ring, a._char_ring_switch = SimpleNamespace(set_value=lambda _v: None), None
            hub.register_ring_callback(a.ring)
            hub.register_video_end_callback(a.on_video_ended)
            hub.register_call_start_callback(a.on_call_started)
            await rig.register()
            rig.answer()
            rig.ring("ring-a")
            await wait_until(lambda: rig.rings == 1)
            info = a.sessions["s1"] = session()
            assert await a.start_stream(info, {})
            assert await hub.stream_opened(), "/av watches the same ring"

            rig.peer.request("CANCEL", "ring-a", 1, "pnl")
            await wait_until(lambda: rig.events("ring_ended"))
            assert info.get("held")
            await hub.stream_closed()
            await asyncio.sleep(gap)
            assert not await hub.stream_opened()
            await asyncio.sleep(0.1)
            rig.ring("ring-b")
            await wait_until(lambda: rig.rings == 2)
            assert not rig.peer.got(is_("INVITE")) and not rig.peer.got(is_(code=486))
            await a.async_close_views()

    run(scenario())


@pytest.mark.parametrize("caller", [OTHER_PANEL, None])
def test_a_ring_from_another_panel_never_reaches_the_held_view(caller, transcoding, acc, monkeypatch):
    a, _procs, gate = acc

    async def scenario():
        s = Street(a, gate, monkeypatch)
        s.ring()
        info = await s.open()
        s.panel_hangs_up()
        s.ring(caller)
        assert info["stopping"], "closed before the new call has any media"
        await s.gone(info)
        assert info["call_gen"] != a._call_gen
        assert not FakeVideo.instances[0].switches and a._hub.log.count("answer") == 1
        await a._stop_transcoder()

    asyncio.run(scenario())


def test_without_a_second_ring_the_view_closes_after_the_grace(transcoding, acc, monkeypatch):
    a, _procs, gate = acc

    async def scenario():
        s = Street(a, gate, monkeypatch)
        s.ring()
        info = await s.open()
        s.panel_hangs_up()
        await s.gone(info)
        assert s.byes == [FakeVideo.instances[0]]
        s.ring()                         # the next visitor, at the same panel
        await asyncio.sleep(0.03)
        assert not FakeVideo.instances[0].switches and not FakeTap.instances[0].attached
        assert a._hub.log.count("answer") == 1
        a.on_video_ended()
        await _drain_tasks(a)

    asyncio.run(scenario())


@pytest.mark.parametrize("why", ["we hung up", "a long call", "an outgoing call", "answered elsewhere",
                                 "declined here"])
def test_any_other_end_of_a_call_closes_the_view_at_once(why, transcoding, acc, monkeypatch):
    a, _procs, gate = acc
    monkeypatch.setattr(hk, "RERING_GRACE", 30.0)

    async def scenario():
        preview = why in ("answered elsewhere", "declined here")
        s = Street(a, gate, monkeypatch, answer_on_open=not preview)
        monkeypatch.setattr(hk, "RERING_GRACE", 30.0)
        s.ring()
        if why == "an outgoing call":
            s.panel_hangs_up()
            s.video = a._hub.in_call = True
        info = await s.open()
        if why == "a long call":
            a._ring_at -= hk.RERING_RING_AGE + 1
        a._hub.hanging_up = why == "we hung up"
        s.panel_hangs_up(**({"cancelled": True, "cancelled_elsewhere": True}
                            if why == "answered elsewhere" else {}))
        await s.gone(info)

    asyncio.run(scenario())


def test_a_ring_only_watched_moves_on_and_talk_can_answer_it(transcoding, acc, monkeypatch):
    """Answer on Talk: the panel cancels the first ring, nobody answers the
    second one until someone speaks."""
    a, _procs, gate = acc

    async def scenario():
        s = Street(a, gate, monkeypatch, answer_on_open=False)
        s.ring()
        info = await s.open()
        s.panel_hangs_up(cancelled=True)
        s.ring()
        await asyncio.sleep(0.03)
        assert info["call_gen"] == a._call_gen and info["tap"].attached
        assert "answer" not in a._hub.log
        info["bridge"].on_first_voice()
        await asyncio.sleep(0.02)
        assert a._hub.log.count("answer") == 1 and a._answered
        await a.stop_stream(info)
        await a._stop_transcoder()

    asyncio.run(scenario())


@pytest.mark.parametrize("event", ["the phone closes it", "another call starts", "unload"])
def test_a_held_view_can_still_be_closed(event, transcoding, acc, monkeypatch):
    a, _procs, gate = acc

    async def scenario():
        s = Street(a, gate, monkeypatch)
        monkeypatch.setattr(hk, "RERING_GRACE", 30.0)
        s.ring()
        info = await s.open()
        s.panel_hangs_up()
        assert a._held() == [info]
        if event == "the phone closes it":
            await a.stop_stream(info)
        elif event == "another call starts":
            a.on_call_started()
            await _drain_tasks(a)
        else:
            await a.async_close_views()
            assert a._held_timer is None
        assert a._held() == [] and FakeBridge.instances[0].stopped == 1
        s.ring()
        await asyncio.sleep(0.02)
        assert not FakeVideo.instances[0].switches, "gone for good"
        a.on_video_ended()
        await _drain_tasks(a)

    asyncio.run(scenario())


def test_a_held_view_drops_its_black_placeholder(transcoding, acc, monkeypatch):
    """The first ring had no video yet: its black picture and the task waiting
    to replace it end with it, instead of running beside the second ring's."""
    a, _procs, gate = acc

    async def scenario():
        s = Street(a, gate, monkeypatch)
        s.ring()
        info = await s.open()
        black = info["placeholder_proc"] = FakeProc()
        waiting = info["video_upgrade_task"] = a._spawn(asyncio.sleep(30))
        s.panel_hangs_up()
        await asyncio.sleep(0.01)
        assert info["held"] and black.returncode is not None and waiting.cancelled()
        assert "placeholder_proc" not in info and "video_upgrade_task" not in info
        s.ring()
        await asyncio.sleep(0.03)
        assert len(info["video"].switches) == 1 and info["call_gen"] == a._call_gen
        await a.stop_stream(info)
        await a._stop_transcoder()

    asyncio.run(scenario())


def test_a_view_still_opening_when_the_panel_hangs_up_is_not_held(transcoding, acc, monkeypatch):
    """Half open: there is no session to hand over."""
    a, _procs, gate = acc

    async def scenario():
        s = Street(a, gate, monkeypatch)
        s.ring()
        gate["open"] = asyncio.Event()
        info = a.sessions["s1"] = session()
        start = asyncio.create_task(a.start_stream(info, {}))
        await asyncio.sleep(0.01)
        a._ring_connected = True
        s.panel_hangs_up()
        assert a._held() == [] and a._held_timer is None
        gate["open"].set()
        await start
        await _drain_tasks(a)
        assert "closed_at" in info

    asyncio.run(scenario())


def test_a_held_view_is_not_live_and_does_not_constrain_an_outgoing_view(transcoding, acc, monkeypatch):
    """A held cellular view waits between rings: it is not live, does not
    constrain another phone's outgoing view, and closes as soon as that phone
    starts a new outgoing call."""
    a, _procs, gate = acc

    async def scenario():
        s = Street(a, gate, monkeypatch)
        monkeypatch.setattr(hk, "RERING_GRACE", 30.0)
        s.ring()
        held = await s.open()  # cellular 132k, 480x360
        s.panel_hangs_up()
        assert held["held"]
        assert not a._live_sessions()
        assert a._effective_video_target()["max_bitrate"] == hk.DEFAULT_BITRATE

        # Reconfigure while held updates v_target for handover without touching
        # the reconfigure throttle or spawning a transcoder.
        a._last_reconfigure_at = 0.0
        assert await a.reconfigure_stream(held, {"v_max_bitrate": 96})
        assert held["v_target"]["max_bitrate"] == 96
        assert a._last_reconfigure_at == 0.0

        # A LAN phone opens an outgoing view during the grace window.
        s.video = a._hub.in_call = True
        gate["open"] = asyncio.Event()
        gate["open"].set()
        lan = a.sessions["s2"] = {**session(), "id": "s2", "stream_idx": 1}
        assert await a.start_stream(lan, {"width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299})
        assert held["stopping"], "the held view is released when a new outgoing call opens"
        assert a._transcoder is not None and a._transcoder.max_bitrate == 299
        await _drain_tasks(a)
        assert "closed_at" in held
        await a.stop_stream(lan)
        await a._stop_transcoder()

    asyncio.run(scenario())


def test_cancelling_an_outgoing_view_while_a_held_view_closes_still_hangs_up_at_once(
    transcoding, acc, monkeypatch
):
    """Phone B opens an outgoing view while Phone A is held, then cancels before
    Phone A's ffmpeg finishes exiting: once Phone A releases its hub viewer slot,
    Phone B's hang-up check still hangs up immediately instead of waiting 30 s."""
    a, _procs, gate = acc
    real_stop = hk.stop_ffmpeg
    unblock_held = asyncio.Event()
    held_closing = asyncio.Event()

    async def scenario():
        s = Street(a, gate, monkeypatch)
        monkeypatch.setattr(hk, "RERING_GRACE", 30.0)
        s.ring()
        held = await s.open()
        held_proc = held["proc"]
        s.panel_hangs_up()
        assert held["held"] and a._hub._stream_viewers == 1

        async def slow_held_stop(proc, **kw):
            if proc is held_proc:
                held_closing.set()
                await unblock_held.wait()
            return await real_stop(proc, **kw)

        monkeypatch.setattr(hk, "stop_ffmpeg", slow_held_stop)

        s.video = a._hub.in_call = a._hub._busy_now = a._hub._auto_called = True
        gate["open"] = asyncio.Event()
        gate["open"].set()
        lan = a.sessions["s2"] = {**session(), "id": "s2", "stream_idx": 1}
        assert await a.start_stream(lan, {"width": 640, "height": 480, "fps": 15, "v_max_bitrate": 299})
        await held_closing.wait()
        assert held.get("viewer") is True, "held view still holds its hub viewer slot"

        stop_lan = asyncio.create_task(a.stop_stream(lan))
        await asyncio.sleep(0.01)
        unblock_held.set()
        await stop_lan
        await _drain_tasks(a)
        assert a._hub._stream_viewers == 0
        assert "hangup" in a._hub.log
        await a._stop_transcoder()

    asyncio.run(scenario())


# ── the spare cellular encoder of a ring nobody opens ──

def _unopened_ring(a, monkeypatch, keep):
    a._char_ring, a._char_ring_switch = SimpleNamespace(set_value=lambda _v: None), None
    a._hub.in_call = False
    monkeypatch.setattr(hk.sip, "ringing", lambda: True)
    monkeypatch.setattr(hk, "STANDBY_KEEP", keep)
    a.ring()


def test_an_unopened_ring_stops_its_spare_encoder_early(transcoding, acc, monkeypatch):
    """It ran to the end of every unanswered ring, 25-30 s of encoding for
    nobody. A phone that asks for a session later gets it back in time."""
    a, _procs, gate = acc

    async def scenario():
        _unopened_ring(a, monkeypatch, 0.03)
        await _drain_tasks(a)
        primary, spare = FakeTranscoder.instances
        assert a._standby_transcoder is spare
        await asyncio.sleep(0.05)
        await _drain_tasks(a)
        assert spare.stopped and a._standby_transcoder is None and spare.feed not in a.sinks
        assert a._transcoder is primary and not primary.stopped, "the photos go on"

        a._rewarm_standby()              # set_endpoints: 0.5 s before the start on 5G
        a._rewarm_standby()              # a second phone asks too
        await _drain_tasks(a)
        again = a._standby_transcoder
        assert len(FakeTranscoder.instances) == 3 and again.running
        gate["open"] = asyncio.Event()
        gate["open"].set()
        info = a.sessions["s1"] = session()
        assert await a.start_stream(info, {"width": 480, "height": 360, "fps": 15, "v_max_bitrate": 132})
        assert a._transcoder is again and len(FakeTranscoder.instances) == 3, "no new ffmpeg to wait for"
        await asyncio.sleep(0.05)
        assert again.running, "in use: its timer is gone"
        await a.stop_stream(info)
        await a._stop_transcoder()

    asyncio.run(scenario())


def test_the_spare_encoder_stays_while_a_view_is_opening(transcoding, acc, monkeypatch):
    a, _procs, _gate = acc

    async def scenario():
        _unopened_ring(a, monkeypatch, 30.0)
        await _drain_tasks(a)
        spare = a._standby_transcoder
        assert a._standby_expiry is not None
        a._expire_standby(a._call_gen - 1)             # an earlier ring's timer
        a.sessions["s1"] = {"starting": True}
        a._expire_standby(a._call_gen)
        assert a._standby_transcoder is spare and spare.running
        a._rewarm_standby()                            # nothing expired: nothing to do
        assert not a._tasks
        a.sessions.clear()
        a.on_video_ended()
        assert a._standby_expiry is None
        await _drain_tasks(a)
        assert spare.stopped

    asyncio.run(scenario())


def test_stale_tmmbr_during_reconfigure_stream_honors_cooldown(transcoding, acc, monkeypatch):
    """A pre-upgrade TMMBR (e.g. 228k) arriving while reconfigure_stream(299k)
    holds _transcoder_lock must wait for RECONFIGURE_MIN_INTERVAL rather than
    downgrading back to 228k 250 ms later, and reconfigure_stream cancels any
    older pending deferred TMMBR task."""
    a, _procs, gate = acc
    info = session()
    a.sessions = {"s1": info}
    scheduled_delays: list[float] = []
    orig_schedule = a._schedule_reconfigure

    def spy_schedule(delay: float, *, reason: str) -> None:
        scheduled_delays.append(delay)
        orig_schedule(delay, reason=reason)

    monkeypatch.setattr(a, "_schedule_reconfigure", spy_schedule)
    monkeypatch.setattr(hk, "RECONFIGURE_MIN_INTERVAL", 3.0)

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        assert await a.start_stream(info, {
            "width": 640, "height": 360, "fps": 30, "v_max_bitrate": 132,
        })
        assert a._transcoder.max_bitrate == 132

        # Pretend an older deferred TMMBR task is already queued; reconfigure_stream
        # must cancel it before starting the new 299k encoder.
        old_pending = a._spawn(asyncio.sleep(10.0))
        a._tmmbr_pending = old_pending

        # Block inside _ensure_transcoder so _transcoder_lock is held when the
        # Home Hub's stale 228k TMMBR arrives mid-upgrade.
        FakeTranscoder.gate = asyncio.Event()
        reconf = asyncio.create_task(a.reconfigure_stream(info, {
            "width": 1280, "height": 720, "fps": 30, "v_max_bitrate": 299,
        }))
        while not a._transcoder_lock.locked():
            await asyncio.sleep(0.005)
        assert old_pending.cancelled() or old_pending.done()

        # Stale 228k TMMBR arrives 14 ms after reconfigure_stream(299k) started.
        a._on_tmmbr(info, 228)
        assert len(scheduled_delays) == 1
        assert scheduled_delays[0] > 2.5, (
            f"expected cooldown ~3.0 s, got {scheduled_delays[0]:.3f} s"
        )

        # Finish the 299k encoder upgrade: it stays at 299k (no 250 ms downgrade).
        FakeTranscoder.gate.set()
        assert await reconf is True
        tc_299 = a._transcoder
        assert tc_299.max_bitrate == 299

        # Home Hub then ramps TMMBR to 299k: cancels nothing needed and stays on tc_299.
        a._on_tmmbr(info, 299)
        assert a._transcoder is tc_299
        a._cancel_pending_reconfigure()
        await a.stop_stream(info)
        await a._stop_transcoder()

    asyncio.run(scenario())


def test_hold_views_finalizes_trace_totals_and_pauses_hold_media(transcoding, acc, monkeypatch, tmp_path):
    """Holding a view between double-press rings finalizes that call's media
    totals and sets trace_ref to trace.PAUSED so hold silence never taints the
    ended call; closing a held view restores trace_ref for final stop events."""
    a, _procs, gate = acc
    toggle = tmp_path / ".vimar_trace_enabled"
    out = tmp_path / "trace.jsonl"
    toggle.write_text("")
    hk.trace.configure(str(toggle), str(out))
    hk.trace.refresh()
    try:
        async def scenario():
            s = Street(a, gate, monkeypatch)
            monkeypatch.setattr(hk, "RERING_GRACE", 30.0)
            s.ring()
            info = await s.open()
            ref = hk.trace.session_ref(info)
            # Record one audio metric under this view before the panel hangs up.
            hk.trace.count("audio", "sent_probe", 1, ref)
            s.panel_hangs_up()
            assert info["held"] is True
            assert info["video"].trace_ref == hk.trace.PAUSED
            assert info["tap"].trace_ref == hk.trace.PAUSED
            assert info["bridge"].trace_ref == hk.trace.PAUSED
            # Closing while held restores trace_ref so stop events stay on the call.
            await a.stop_stream(info)
            await _drain_tasks(a)
            await a._stop_transcoder()

        asyncio.run(scenario())
    finally:
        writer = hk.trace._writer
        hk.trace.close()
        if writer is not None:
            writer.join(5)
        hk.trace.configure(None)
        hk.trace._metrics.clear()
    import json as _json
    lines = [_json.loads(line) for line in out.read_text().splitlines() if line.strip()]
    events = [(e["call_seq"], e["layer"], e["event"]) for e in lines]
    assert any(layer == "homekit" and ev == "view_held" for _, layer, ev in events)
    assert any(layer == "audio" and ev == "sent_probe_total" for _, layer, ev in events)
    assert all(call_seq >= 0 for call_seq, _, _ in events)


# ── handoff grace before hanging up the last view ──


def test_a_view_reopened_during_hangup_grace_keeps_the_answered_ring(acc, monkeypatch):
    """Tapping an iOS doorbell notification tears down the preview session and
    opens the Home app ~130-200 ms later: HANGUP_GRACE keeps the answered ring
    alive for the second view instead of sending BYE mid-handoff."""
    a, _procs, gate = acc
    monkeypatch.setattr(hk, "HANGUP_GRACE", 0.06)
    _ringing(monkeypatch, a)
    a._answer_on_open = True
    s1 = session()
    s2 = {**session(), "id": "s2", "stream_idx": 1}

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        a.sessions = {"s1": s1, "s2": s2}
        assert await a.start_stream(s1, {})
        await asyncio.sleep(0.01)
        assert a._answered and a._hub.in_call
        await a.stop_stream(s1)
        assert a._hangup_timer is not None and a._answered
        assert "hangup" not in a._hub.log

        # Second view takes over before HANGUP_GRACE expires.
        await asyncio.sleep(0.02)
        assert await a.start_stream(s2, {})
        assert a._hangup_timer is None and a._answered
        await asyncio.sleep(0.08)   # past the original grace window: still live
        assert "hangup" not in a._hub.log and a._answered

        # Closing the second view hangs up cleanly once HANGUP_GRACE elapses.
        await a.stop_stream(s2)
        assert "hangup" not in a._hub.log
        await asyncio.sleep(0.09)
        await _drain_tasks(a)

    asyncio.run(scenario())
    assert a._hub.log[-1] == "hangup" and not a._answered


def test_setup_endpoints_extends_hangup_grace_and_abandoned_setup_still_hangs_up(acc, monkeypatch):
    """A 5G phone calling SetupEndpoints during HANGUP_GRACE extends the grace
    to HANGUP_SETUP_GRACE; if it never calls start_stream, the call still ends."""
    a, _procs, gate = acc
    monkeypatch.setattr(hk, "HANGUP_GRACE", 0.04)
    monkeypatch.setattr(hk, "HANGUP_SETUP_GRACE", 0.12)
    a._hub._auto_called = True
    s1 = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        a.sessions = {"s1": s1}
        assert await a.start_stream(s1, {})
        await a.stop_stream(s1)
        assert a._hangup_timer is not None

        # SetupEndpoints arrives before HANGUP_GRACE expires.
        await asyncio.sleep(0.02)
        a._extend_pending_hangup()
        await asyncio.sleep(0.05)   # past 0.04 s HANGUP_GRACE, inside 0.12 s setup grace
        assert "hangup" not in a._hub.log and a._hangup_timer is not None

        # Phone never sends start_stream: hangs up after HANGUP_SETUP_GRACE.
        await asyncio.sleep(0.11)
        await _drain_tasks(a)

    asyncio.run(scenario())
    assert a._hub.log[-1] == "hangup"


def test_extend_pending_hangup_is_noop_when_idle_or_closed(acc, monkeypatch):
    a, _procs, _gate = acc
    a._extend_pending_hangup()
    assert a._hangup_timer is None

    async def scenario():
        monkeypatch.setattr(hk, "HANGUP_GRACE", 1.0)
        a._schedule_hangup(a._call_gen)
        timer = a._hangup_timer
        a._closed = True
        a._extend_pending_hangup()
        assert a._hangup_timer is timer
        a._cancel_pending_hangup()

    asyncio.run(scenario())


def test_generation_change_cancels_pending_hangup(acc, monkeypatch):
    """If the panel hangs up (or a new ring arrives) during HANGUP_GRACE,
    advancing the call generation cancels the pending hang-up timer."""
    a, _procs, gate = acc
    monkeypatch.setattr(hk, "HANGUP_GRACE", 0.05)
    a._hub._auto_called = True
    s1 = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        a.sessions = {"s1": s1}
        assert await a.start_stream(s1, {})
        await a.stop_stream(s1)
        assert a._hangup_timer is not None
        a.on_video_ended()
        assert a._hangup_timer is None
        await asyncio.sleep(0.08)
        await _drain_tasks(a)

    asyncio.run(scenario())
    assert "hangup" not in a._hub.log


def test_fire_pending_hangup_guards_stale_gen_live_view_and_other_viewers(acc):
    """_fire_pending_hangup skips stale generations, newly started views, and
    calls another viewer (e.g. /av) started watching during HANGUP_GRACE."""
    a, _procs, _gate = acc
    a._answered = True

    async def scenario():
        a._call_gen = 2
        a._fire_pending_hangup(1)                                  # stale gen
        assert a._answered and "hangup" not in a._hub.log

        a.sessions = {"s2": {"id": "s2", "starting": True}}
        a._fire_pending_hangup(2)                                  # live view
        assert a._answered and "hangup" not in a._hub.log

        a.sessions = {}
        a._hub._stream_viewers = 1                                 # /av watching
        a._fire_pending_hangup(2)
        assert a._answered and "hangup" not in a._hub.log

    asyncio.run(scenario())


def test_async_close_views_hangs_up_call_waiting_in_hangup_grace(acc, monkeypatch):
    """Disabling HomeKit while a call is sitting in HANGUP_GRACE hangs up
    immediately instead of waiting or leaking the call."""
    a, _procs, gate = acc
    monkeypatch.setattr(hk, "HANGUP_GRACE", 30.0)
    a._hub._auto_called = True
    s1 = session()

    async def scenario():
        gate["open"] = asyncio.Event()
        gate["open"].set()
        a.sessions = {"s1": s1}
        assert await a.start_stream(s1, {})
        await a.stop_stream(s1)
        assert a._hangup_timer is not None and "hangup" not in a._hub.log
        await a.async_close_views()
        assert a._hangup_timer is None

    asyncio.run(scenario())
    assert a._hub.log[-1] == "hangup"
