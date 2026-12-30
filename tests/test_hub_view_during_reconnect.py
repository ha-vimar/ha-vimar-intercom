"""A view opened while the cloud connection is being re-established.

It used to fail at once ("No response" in the Home app) although the
registration came back a moment later. It now waits for the reconnect already
running, on the cloud only. Pure hub test: no pyhap, no network.
"""
import asyncio

import pytest

from custom_components.vimar_intercom import hub as hub_mod
from custom_components.vimar_intercom import sip_client as sip


@pytest.fixture
def h(monkeypatch):
    """A hub that is not registered, with a reconnect that finishes when told."""
    hub = hub_mod.VimarIntercomHub()
    monkeypatch.setattr(hub, "_touch", lambda: None)
    monkeypatch.setattr(hub_mod.R, "USE_LOCAL_UDP", False)
    for name in ("in_call", "calling", "registered"):
        monkeypatch.setattr(sip, name, False)
    monkeypatch.setattr(sip, "_reconnect_task", None)
    hub.calls = []

    async def do_call(target=None, **_kw):
        hub.calls.append(target)
        return True, "200"

    async def _reconnect():
        ok = await hub.outcome
        monkeypatch.setattr(sip, "registered", ok)
        return ok

    monkeypatch.setattr(sip, "do_call", do_call)
    monkeypatch.setattr(sip, "_reconnect", _reconnect)
    return hub


def _scenario(h, body):
    async def main():
        h.outcome = asyncio.get_running_loop().create_future()
        sip._reconnect_started()
        try:
            return await body()
        finally:
            sip.cancel_reconnect()
            for task in asyncio.all_tasks() - {asyncio.current_task()}:
                task.cancel()
    return asyncio.run(main())


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


def test_the_view_waits_for_the_reconnect_and_calls_once(h):
    async def body():
        views = [asyncio.create_task(h.stream_opened(reflex_guard=False)) for _ in range(2)]
        await _settle()
        assert not any(v.done() for v in views) and h.calls == []
        h.outcome.set_result(True)
        opened = await asyncio.gather(*views)
        await _settle()
        return opened

    assert _scenario(h, body) == [True, True]
    assert h.calls == [None], "the second view joins the first one's call"
    assert h._stream_viewers == 2


def test_a_reconnect_that_fails_gives_no_call(h):
    async def body():
        view = asyncio.create_task(h.stream_opened(reflex_guard=False))
        await _settle()
        h.outcome.set_result(False)
        return await view

    assert _scenario(h, body) is False
    assert h.calls == []


def test_the_wait_is_bounded_and_leaves_the_reconnect_running(h, monkeypatch):
    monkeypatch.setattr(hub_mod, "RECONNECT_VIEW_WAIT", 0.02)

    async def body():
        opened = await h.stream_opened(reflex_guard=False)
        return opened, sip.reconnecting()

    assert _scenario(h, body) == (False, True)


def test_a_reconnect_that_raises_or_is_cancelled_is_no_call(h):
    async def raising():
        view = asyncio.create_task(h.stream_opened(reflex_guard=False))
        await _settle()
        h.outcome.set_exception(OSError("unreachable"))
        return await view

    async def unloading():
        view = asyncio.create_task(h.stream_opened(reflex_guard=False))
        await _settle()
        sip.cancel_reconnect()
        return await view

    assert _scenario(h, raising) is False
    assert _scenario(h, unloading) is False, "not a CancelledError in the viewer's face"
    assert h.calls == []


def test_a_viewer_cancelled_while_waiting_leaves_the_count_balanced(h):
    """The callers (HomeKit, /av) call stream_closed() in a finally."""
    async def body():
        async def viewer():
            try:
                return await h.stream_opened()
            finally:
                await h.stream_closed()

        view = asyncio.create_task(viewer())
        await _settle()
        assert h._stream_viewers == 1
        view.cancel()
        with pytest.raises(asyncio.CancelledError):
            await view
        still_running = sip.reconnecting()
        h.outcome.set_result(True)
        await _settle()
        return still_running

    assert _scenario(h, body) is True, "the reconnect is not the viewer's to cancel"
    assert h._stream_viewers == 0 and h.calls == [] and h._auto_called is False


def test_a_viewer_who_left_during_the_wait_gets_no_call(h):
    async def body():
        view = asyncio.create_task(h.stream_opened(reflex_guard=False))
        await _settle()
        await h.stream_closed()
        h.outcome.set_result(True)
        return await view

    assert _scenario(h, body) is False
    assert h.calls == [] and h._stream_viewers == 0


def test_a_ring_or_a_pause_that_came_up_meanwhile_is_respected(h, monkeypatch):
    async def ring():
        view = asyncio.create_task(h.stream_opened(reflex_guard=False))
        await _settle()
        monkeypatch.setattr(sip, "ringing", lambda: True)
        h.outcome.set_result(True)
        return await view

    async def answered_elsewhere():
        monkeypatch.setattr(sip, "ringing", lambda: False)
        monkeypatch.setattr(sip, "registered", False)
        view = asyncio.create_task(h.stream_opened(reflex_guard=False))
        await _settle()
        h._ring_elsewhere_at = hub_mod.time.monotonic()
        h.outcome.set_result(True)
        return await view

    assert _scenario(h, ring) is True, "the ring's own video is coming"
    assert _scenario(h, answered_elsewhere) is False
    assert h.calls == []


@pytest.mark.parametrize("local_udp, running", [(True, True), (False, False)],
                         ids=["local-udp", "no-reconnect-running"])
def test_otherwise_an_unregistered_view_still_fails_at_once(h, monkeypatch, local_udp, running):
    monkeypatch.setattr(hub_mod.R, "USE_LOCAL_UDP", local_udp)
    monkeypatch.setattr(sip, "reconnecting", lambda: running)

    async def no_wait():
        raise AssertionError("must not wait for a reconnect")

    monkeypatch.setattr(sip, "reconnect", no_wait)
    assert asyncio.run(h.stream_opened(reflex_guard=False)) is False
    assert h.calls == [] and h._stream_viewers == 1
