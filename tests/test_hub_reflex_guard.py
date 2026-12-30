"""The hub's quick-reopen pause is for reflexes, not for people.

go2rtc and the stream worker reopen /av on their own right after a call ends;
the pause stops them from placing a new call. A HomeKit view is always a
person, so it passes ``reflex_guard=False``. Pure hub test: no pyhap needed.
"""
import asyncio

from custom_components.vimar_intercom import hub as hub_mod


def test_a_person_reopening_a_view_is_not_taken_for_a_reflex(monkeypatch):
    """The quick-reopen pause refused a HomeKit view reopened 4 s after the
    last one closed (seen live at 21:07:53 and 21:11:28)."""
    h = hub_mod.VimarIntercomHub()
    monkeypatch.setattr(h, "_touch", lambda: None)
    for name, value in (("in_call", False), ("calling", False), ("registered", True)):
        monkeypatch.setattr(hub_mod.sip, name, value, raising=False)
    monkeypatch.setattr(hub_mod.sip, "ringing", lambda: False)
    calls = []

    async def do_call(target=None, **_kw):
        calls.append(target)
        return True, "200"

    monkeypatch.setattr(hub_mod.sip, "do_call", do_call)
    now = hub_mod.time.monotonic()
    h._viewers_left_at = h._auto_ended_at = now - 1

    async def main():
        reflex = await h.stream_opened()
        h._stream_viewers = 0
        person = await h.stream_opened(reflex_guard=False)
        await asyncio.sleep(0)
        return reflex, person

    assert asyncio.run(main()) == (False, True)
    assert calls == [None]


def test_a_reflex_is_told_from_a_person_with_another_viewer_still_there(monkeypatch):
    """A viewer that stays (a HomeKit view held for the second ring) must not
    make the reopening of /av after a call look like a person's."""
    h = hub_mod.VimarIntercomHub()
    monkeypatch.setattr(h, "_touch", lambda: None)
    for name, value in (("in_call", True), ("calling", False), ("registered", True)):
        monkeypatch.setattr(hub_mod.sip, name, value, raising=False)
    monkeypatch.setattr(hub_mod.sip, "ringing", lambda: False)

    async def main():
        h._stream_viewers = 3
        await h.stream_closed()      # in a call: someone just left, no reflex to expect
        during = h._viewers_left_at
        monkeypatch.setattr(hub_mod.sip, "in_call", False, raising=False)
        h._auto_ended_at = hub_mod.time.monotonic()
        await h.stream_closed()      # the call is over: this one is its EOF
        return during, await h.stream_opened()

    assert asyncio.run(main()) == (-1e9, False)


def test_whether_the_last_viewer_leaving_ends_the_call(monkeypatch):
    """The public question a HomeKit view asks instead of reading the hub's
    private counters."""
    h = hub_mod.VimarIntercomHub()
    monkeypatch.setattr(hub_mod.sip, "in_call", True, raising=False)
    monkeypatch.setattr(hub_mod.sip, "calling", False, raising=False)
    h._stream_viewers, h._auto_called = 0, False
    assert not h.should_hang_up_for_viewers(), "a call someone else placed"
    assert h.should_hang_up_for_viewers(answered_for_them=True)
    h._auto_called = True
    assert h.should_hang_up_for_viewers()
    h._stream_viewers = 1
    assert not h.should_hang_up_for_viewers(answered_for_them=True), "someone still watches"
    h._stream_viewers = 0
    monkeypatch.setattr(hub_mod.sip, "in_call", False, raising=False)
    assert not h.should_hang_up_for_viewers(), "nothing left to hang up"


def test_stream_opened_settles_after_ring_answered_elsewhere(monkeypatch):
    """When the indoor monitor or VIEW app answers a ring, a HomeKit user
    tapping the notification seconds later must not INVITE the busy panel."""
    h = hub_mod.VimarIntercomHub()
    monkeypatch.setattr(h, "_touch", lambda: None)
    for name, value in (("in_call", False), ("calling", False), ("registered", True)):
        monkeypatch.setattr(hub_mod.sip, name, value, raising=False)
    monkeypatch.setattr(hub_mod.sip, "ringing", lambda: False)
    calls = []

    async def do_call(target=None, **_kw):
        calls.append(target)
        return True, "200"

    monkeypatch.setattr(hub_mod.sip, "do_call", do_call)
    h._answered_elsewhere()

    async def main():
        # Both HomeKit (reflex_guard=False) and /av (reflex_guard=True) skip auto-call.
        hk_open = await h.stream_opened(reflex_guard=False)
        h._stream_viewers = 0
        av_open = await h.stream_opened(reflex_guard=True)
        h._stream_viewers = 0
        # Once the settle window expires, HomeKit can call again.
        h._ring_elsewhere_at -= hub_mod.RING_ELSEWHERE_SETTLE + 1.0
        after_settle = await h.stream_opened(reflex_guard=False)
        await asyncio.sleep(0)
        return hk_open, av_open, after_settle

    assert asyncio.run(main()) == (False, False, True)
    assert calls == [None]


def test_answered_ring_hangs_up_when_last_other_viewer_leaves(monkeypatch):
    """If HomeKit answers a ring while /av is also open and HomeKit closes first,
    the hub remembers _answered_for_viewers and hangs up once /av disconnects."""
    h = hub_mod.VimarIntercomHub()
    monkeypatch.setattr(h, "_touch", lambda: None)
    monkeypatch.setattr(hub_mod, "STREAM_HANGUP_DELAY", 0.01)
    monkeypatch.setattr(hub_mod.sip, "in_call", True, raising=False)
    monkeypatch.setattr(hub_mod.sip, "calling", False, raising=False)
    hung_up = []

    async def fake_hangup():
        hung_up.append(True)

    monkeypatch.setattr(hub_mod.sip, "do_hangup", fake_hangup)

    async def main():
        # Both /av and HomeKit open (2 viewers); HomeKit closes first -> 1 viewer left.
        h._stream_viewers = 1
        assert not h.should_hang_up_for_viewers(answered_for_them=True)
        assert h._answered_for_viewers is True
        # Now /av closes -> 0 viewers left -> delayed hangup triggers.
        await h.stream_closed()
        assert h._hangup_task is not None
        await h._hangup_task

    asyncio.run(main())
    assert hung_up == [True]
    assert h._answered_for_viewers is False


def test_glare_answered_elsewhere_arms_settle_and_hangs_up_via_hub(monkeypatch):
    """When glare CANCEL (Reason: SIP;cause=200) crosses 200 OK, hub arms
    RING_ELSEWHERE_SETTLE and hangs up via async_hangup()."""
    h = hub_mod.VimarIntercomHub()
    monkeypatch.setattr(h, "_touch", lambda: None)
    outcomes = []
    monkeypatch.setattr(h, "_log_outcome", outcomes.append)
    hung_up = []

    async def fake_hangup():
        hung_up.append(True)

    monkeypatch.setattr(h, "async_hangup", fake_hangup)
    asyncio.run(h._handle_broadcast("glare_answered_elsewhere", "cid-1"))
    assert h._ring_elsewhere is True
    assert hub_mod.time.monotonic() - h._ring_elsewhere_at < 2.0
    assert outcomes == ["answered_elsewhere"]
    assert hung_up == [True]


def test_cloud_call_panel_checks_still_wanted(monkeypatch):
    """Cloud auto-calls skip sending INVITE if the viewer already left."""
    h = hub_mod.VimarIntercomHub()
    monkeypatch.setattr(hub_mod.R, "USE_LOCAL_UDP", False)
    called = []

    async def fake_call(**_kw):
        called.append(True)
        return True, "200"

    monkeypatch.setattr(hub_mod.sip, "do_call", fake_call)
    ok, msg = asyncio.run(h._call_panel(None, lambda: False))
    assert ok is False and "Not wanted" in msg and called == []


def test_silenced_switch_hangup_clears_ring_answered_for_door_routing(monkeypatch):
    """Hanging up inside sip.silenced() (WS panel switch) suppresses call_ended
    broadcast, so async_hangup must still clear _ring_answered and not route a
    subsequent door command through OPEN_CURRENT."""
    h = hub_mod.VimarIntercomHub()
    monkeypatch.setattr(h, "_touch", lambda: None)

    async def fake_bye(on_local_end=None):
        if on_local_end:
            on_local_end()

    monkeypatch.setattr(hub_mod.sip, "do_hangup", fake_bye)
    h._ring_answered = True

    async def main():
        with hub_mod.sip.silenced():
            await h.async_hangup()

    asyncio.run(main())
    assert h._ring_answered is False


def test_auto_call_retry_does_not_fire_video_ended_prematurely(monkeypatch):
    """When _do_auto_call fails on try 1 and retries (or falls back to the last
    ringing panel), _on_sip_state_change must not fire _video_ended() while
    _auto_attempting is True, or HomeKit tears down the starting view."""
    h = hub_mod.VimarIntercomHub()
    monkeypatch.setattr(h, "_touch", lambda: None)
    monkeypatch.setattr(hub_mod.R, "CAMERA_TARGET_CONFIGURED", False)
    monkeypatch.setattr(hub_mod.R, "USE_LOCAL_UDP", False)
    h._last_ring_panel = "55002"
    ended = []
    h.register_video_end_callback(lambda: ended.append(1))
    tries = {"n": 0}

    async def fake_do_call(target=None, **_kw):
        tries["n"] += 1
        monkeypatch.setattr(hub_mod.sip, "calling", True, raising=False)
        h._on_sip_state_change()
        monkeypatch.setattr(hub_mod.sip, "calling", False, raising=False)
        if tries["n"] == 1:
            h._on_sip_state_change()
            return False, "404 Not Found"
        monkeypatch.setattr(hub_mod.sip, "in_call", True, raising=False)
        h._on_sip_state_change()
        return True, "Connesso!"

    monkeypatch.setattr(hub_mod.sip, "do_call", fake_do_call)
    h._stream_viewers = 1
    h._auto_called = True
    asyncio.run(h._do_auto_call(gen=h._auto_gen))
    assert tries["n"] == 2
    assert ended == [], "_video_ended must not fire during intermediate fallback retry"


def test_auto_call_drop_during_initial_keyframe_info_fires_video_ended(monkeypatch):
    """If the panel hangs up (BYE) while sip.do_call() is still awaiting the
    post-200 OK keyframe INFO, _on_sip_state_change sees _auto_attempting=True
    and defers _video_ended(); once do_call() returns ok=True with no active
    call left, _do_auto_call() must still fire _video_ended() so open views close."""
    h = hub_mod.VimarIntercomHub()
    monkeypatch.setattr(h, "_touch", lambda: None)
    monkeypatch.setattr(hub_mod.R, "USE_LOCAL_UDP", False)
    ended = []
    h.register_video_end_callback(lambda: ended.append(1))

    async def fake_do_call(target=None, **_kw):
        # 200 OK connects the call...
        monkeypatch.setattr(hub_mod.sip, "in_call", True, raising=False)
        h._on_sip_state_change()
        # ...then remote BYE drops it while awaiting the initial keyframe INFO.
        monkeypatch.setattr(hub_mod.sip, "in_call", False, raising=False)
        h._on_sip_state_change()
        return True, "Connesso!"

    monkeypatch.setattr(hub_mod.sip, "do_call", fake_do_call)
    h._stream_viewers = 1
    h._auto_called = True
    asyncio.run(h._do_auto_call(gen=h._auto_gen))
    assert ended == [1]
    assert h._auto_called is False
