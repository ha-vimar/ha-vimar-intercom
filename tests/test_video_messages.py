"""The answering machine's video messages (#55): the list (HTTP on the LAN, VM;GET_DB over
the cloud), playback, mark read and delete. The mailboxes here are made up; the cloud and the
calls run against the fake panel (harness), never a real plant."""
from __future__ import annotations

import asyncio
import base64
import logging
import sqlite3
import types

import pytest

from custom_components.vimar_intercom import mailbox, rest_client, rubrica_import, sensor
from custom_components.vimar_intercom import media_handler as media
from custom_components.vimar_intercom import runtime as R
from custom_components.vimar_intercom import sip_client as sip
from custom_components.vimar_intercom import video_messages as vm
from custom_components.vimar_intercom.hub import VimarIntercomHub
from tests.harness.peer import DOMAIN, PANEL, USER, answer_200, is_
from tests.harness.rig import Rig, run, wait_until

ROWS = [  # ID, CALLERID, ORIGTIME, IDMAILBOX, RECORDING, FILENAME, FLAG
    (1, "55001", 1700000000123, "60000", "x", "6000011", "R"),
    (2, "55001", 1700000100456, "60000", "x", "6000012", "U"),
    (3, "55003", 1700000200789, "60000", "x", "6000013", "U"),
]


def make_db(tmp_path, rows=ROWS, extra="", name="m.db") -> bytes:
    path = tmp_path / name
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE MAILBOX (ID INTEGER, CALLERID TEXT, ORIGTIME INTEGER, IDMAILBOX TEXT,"
                f" RECORDING TEXT, FILENAME TEXT, FLAG TEXT{extra})")
    for r in rows:
        con.execute(f"INSERT INTO MAILBOX VALUES ({','.join('?' * len(r))})", r)
    con.commit()
    con.close()
    return path.read_bytes()


# ─── mailbox.db ──────────────────────────────────────────────────────────────

def test_the_list_is_newest_first_with_what_the_tab_wrote(tmp_path):
    messages = mailbox.parse(make_db(tmp_path))
    assert [(m.id, m.read) for m in messages] == [("3", False), ("2", False), ("1", True)]
    assert messages[0].time.isoformat() == "2023-11-14T22:16:40.789000+00:00"
    assert messages[0].duration is None
    assert messages[0].command(mailbox.READ) == "VM;3;READ;1700000200789;55003"
    assert messages[0].command(mailbox.DELETED) == "VM;3;DELETED;1700000200789;55003"


def test_the_duration_is_read_where_the_column_exists(tmp_path):
    rows = [(*ROWS[0], 12.34), (*ROWS[1], None), (*ROWS[2], "x")]
    got = mailbox.parse(make_db(tmp_path, rows, ", DURATION REAL"))
    assert {m.id: m.duration for m in got} == {"1": 12.3, "2": None, "3": None}


def test_the_extension_loses_the_mailbox_number_only_in_front():
    def ext(filename, prefix):
        return mailbox.VideoMessage("1", "55001", "1", "60000", filename, False, None).extension(prefix)
    assert ext("6000099", "8000") == "800099"
    assert ext("996000060000", "8000") == "8000996000060000"
    assert ext("6000099", "") == "6000099"      # prefix not known: as it is, like the app
    assert ext("../x", "8000") is None and ext("", None) is None


@pytest.mark.parametrize("field", ["id", "origtime", "caller"])
def test_a_row_that_is_not_numbers_never_becomes_a_command(field):
    row = dict(id="1", caller="55001", origtime="5", mailbox="6", filename="7", read=False, duration=None)
    assert mailbox.VideoMessage(**row).command("READ")
    assert mailbox.VideoMessage(**{**row, field: "1\r\nVia: x"}).command("READ") is None


def test_a_time_out_of_range_is_unknown():
    assert mailbox.VideoMessage("1", "2", "9" * 30, "3", "4", False, None).time is None


@pytest.mark.parametrize("body", ["", "non base64!", base64.b64encode(b"hello").decode()])
def test_an_attachment_that_is_not_a_database_is_refused(body):
    with pytest.raises(mailbox.MailboxError):
        mailbox.decode_attachment(body)


def test_a_broken_database_is_an_error_not_a_crash():
    with pytest.raises(mailbox.MailboxError):
        mailbox.parse(mailbox.SQLITE_MAGIC + b"\0" * 200)


@pytest.mark.parametrize("level, expected", [
    ("1/100", (1, 100)), ("0/100", (0, 100)), (None, None), ("", None), ("7", None), ("a/b", None),
    ("9" * 5000 + "/1", None)])
def test_vm_level(level, expected):
    assert mailbox.used_and_capacity(level) == expected


@pytest.mark.parametrize("value, expected", [("8000", "8000"), (None, None), ("80\r\n", "80"), ("8x", None)])
def test_vm_prefix_from_the_phonebook(value, expected):
    assert rubrica_import.vm_prefix({"VM_PREFIX": value}) == expected


# ─── the hub: when to read the list, and from where ──────────────────────────

@pytest.fixture
def hub(monkeypatch):
    monkeypatch.setattr(vm, "REFRESH_DELAY_S", 0.0)
    monkeypatch.setattr(vm, "AFTER_COMMAND_S", 0.0)
    for k, v in dict(USE_LOCAL_UDP=True, LOCAL_PROXY="192.0.2.1", SIP_USER=USER, SIP_PASSWORD="p",
                     SIP_DOMAIN=DOMAIN, PICG_TARGET="55001", VM_PREFIX="8000", VIEW_KEEPALIVE=5).items():
        monkeypatch.setattr(R, k, v)
    h = VimarIntercomHub()
    h._running = True
    monkeypatch.setattr(h, "_touch", lambda: None)
    return h


def _serve(monkeypatch, answers):
    """download_db answers, in order; the last one repeats."""
    asked = []

    def download(host, user, password, name, dest=None):
        asked.append(name)
        answer = answers[min(len(asked), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer, None
    monkeypatch.setattr(rest_client, "download_db", download)
    return asked


async def _settle(hub):
    for _ in range(200):
        await asyncio.sleep(0.005)
        if not hub._background:
            return


def _status(hub, ver, level):
    hub._handle_incoming_message(
        f'GET_INIT_STATUS_REPLY;[{{"PARAM":"vm_ver","VALUE":"{ver}"}},{{"PARAM":"vm_level","VALUE":"{level}"}}]')


def test_on_the_lan_the_list_follows_vm_ver_and_the_announcements(hub, monkeypatch, tmp_path):
    asked = _serve(monkeypatch, [make_db(tmp_path)])

    async def go():
        _status(hub, "aa", "0/100")     # empty: nothing to download
        await _settle(hub)
        assert asked == [] and hub.video_messages == []
        _status(hub, "bb", "3/100")
        await _settle(hub)
        assert asked == ["mailbox"] and len(hub.video_messages) == 3
        _status(hub, "bb", "3/100")     # same version: nothing
        await _settle(hub)
        assert len(asked) == 1
        for _ in range(3):              # the same announcement in copies: one download
            hub._handle_incoming_message("VM;VIDEO_MESSAGE_CHANGE;NEW;0")
        await _settle(hub)
        assert len(asked) == 2
    asyncio.run(go())


def test_a_tab_that_does_not_give_the_list_is_not_asked_forever(hub, monkeypatch, tmp_path):
    asked = _serve(monkeypatch, [rest_client.RestError("no")] * 3 + [make_db(tmp_path)])

    async def go():
        for _ in range(6):
            _status(hub, "aa", "3/100")
            await _settle(hub)
        assert len(asked) == vm.MAX_TRIES and hub.video_messages is None
        _status(hub, "bb", "3/100")     # the mailbox changed: worth another try
        await _settle(hub)
        assert len(hub.video_messages) == 3
    asyncio.run(go())


def test_a_plant_with_no_answering_machine_is_left_alone(hub, monkeypatch):
    asked = _serve(monkeypatch, [b""])
    hub.mailbox_status()
    hub._running = False
    hub.mailbox_changed()               # and nothing starts on a hub that is not running
    assert asked == [] and hub.video_messages is None


def test_when_the_tab_refuses_the_http_api_the_list_stays_unknown(hub):
    hub._status_over_http = False
    assert asyncio.run(hub.async_refresh_video_messages()) is False
    assert asyncio.run(hub.async_play_video_message()) == (False, vm.NO_LIST)
    assert asyncio.run(hub.async_mark_video_message(mailbox.READ, "1")) == (False, vm.NO_LIST)


def test_a_file_nobody_asked_for_is_ignored(hub):
    hub.on_mailbox_file("x")
    assert hub.video_messages is None


# ─── play ────────────────────────────────────────────────────────────────────

@pytest.fixture
def calls(hub, monkeypatch, tmp_path):
    hub.video_messages = mailbox.parse(make_db(tmp_path))
    placed = []

    async def do_call(**kw):
        placed.append(kw)
        return False, "refused"
    monkeypatch.setattr(sip, "do_call", do_call)
    return placed


def test_play_calls_the_newest_not_seen_or_the_one_asked_for(hub, calls):
    assert asyncio.run(hub.async_play_video_message()) == (False, "refused")
    assert asyncio.run(hub.async_play_video_message("1"))[1] == "refused"
    assert [c["target"] for c in calls] == [f"sip:800013@{DOMAIN}", f"sip:800011@{DOMAIN}"]
    assert all(c["playback"] for c in calls)
    assert asyncio.run(hub.async_play_video_message("99")) == (False, vm.NOT_FOUND)
    hub.video_messages = []
    assert asyncio.run(hub.async_play_video_message()) == (False, vm.NOT_FOUND)


def test_play_does_not_touch_a_call_or_a_ring(hub, calls, monkeypatch):
    monkeypatch.setattr(sip, "in_call", True)
    assert asyncio.run(hub.async_play_video_message()) == (False, vm.BUSY)
    assert calls == []


def test_a_ring_that_starts_while_the_prefix_is_read_wins(hub, calls, monkeypatch):
    async def prefix():
        monkeypatch.setattr(sip, "in_call", True)
        return "8000"
    monkeypatch.setattr(hub, "_prefix", prefix)
    assert asyncio.run(hub.async_play_video_message()) == (False, vm.BUSY)
    assert calls == []


def test_a_row_with_no_number_is_not_called(hub, calls):
    hub.video_messages = [mailbox.VideoMessage("1", "55001", "5", "6", "abc", False, None)]
    assert asyncio.run(hub.async_play_video_message()) == (False, vm.NOT_PLAYABLE)
    assert calls == []


def test_on_the_lan_a_missing_prefix_is_read_from_the_phonebook_once(hub, calls, monkeypatch):
    monkeypatch.setattr(R, "VM_PREFIX", "")
    asked = []

    def download(host, user, password, name, dest=None):
        asked.append(name)
        if len(asked) == 1:
            raise rest_client.RestError("timeout")
        con = sqlite3.connect(dest)
        con.execute("CREATE TABLE SYSTEM (PARAM TEXT, VALUE TEXT)")
        con.execute("INSERT INTO SYSTEM VALUES ('VM_PREFIX','7000')")
        con.commit()
        con.close()
    monkeypatch.setattr(rest_client, "download_db", download)
    for _ in range(3):
        asyncio.run(hub.async_play_video_message("1"))
    # The first download failed: FILENAME as it is; then the prefix, kept.
    assert [c["target"].split("@")[0] for c in calls] == ["sip:6000011", "sip:700011", "sip:700011"]
    assert asked == ["rubrica", "rubrica"]


# ─── mark read, delete ───────────────────────────────────────────────────────

@pytest.fixture
def sent(hub, calls, monkeypatch):
    out, answer = [], types.SimpleNamespace(value=(True, "OK", 200))

    async def send_message(uri, body, extra_headers=None, timeout=15):
        out.append((uri, body, extra_headers))
        if isinstance(answer.value, Exception):
            raise answer.value
        return answer.value
    monkeypatch.setattr(sip, "send_message", send_message)
    refreshed = []
    monkeypatch.setattr(hub, "mailbox_changed", lambda delay=0: refreshed.append(delay))
    return types.SimpleNamespace(out=out, answer=answer, refreshed=refreshed)


def _mark(hub, action, message_id):
    return asyncio.run(hub.async_mark_video_message(action, message_id))


def test_read_and_delete_send_the_apps_commands_and_read_the_list_again(hub, sent):
    assert _mark(hub, mailbox.READ, "2") == (True, vm.OK)
    assert _mark(hub, mailbox.DELETED, "1") == (True, vm.OK)
    assert _mark(hub, mailbox.DELETED, None) == (True, vm.OK)
    uri, blue = f"sip:55001@{DOMAIN}", {"Panda": "blue"}
    assert sent.out == [(uri, "VM;2;READ;1700000100456;55001", blue),
                        (uri, "VM;1;DELETED;1700000000123;55001", blue), (uri, "VM;ALL;DELETED", blue)]
    assert len(sent.refreshed) == 3
    assert [m.read for m in hub.video_messages] == [False, False, True]   # only the Tab changes them


def test_nothing_is_sent_when_there_is_nothing_to_change(hub, sent):
    assert _mark(hub, mailbox.READ, "1") == (True, vm.NOTHING_TO_DO)
    assert _mark(hub, mailbox.READ, "99") == (False, vm.NOT_FOUND)
    assert _mark(hub, mailbox.DELETED, "99") == (False, vm.NOT_FOUND)
    hub.video_messages = [mailbox.VideoMessage("1", "x", "5", "6", "7", False, None)]
    assert _mark(hub, mailbox.READ, "1") == (False, vm.INVALID)
    hub.video_messages = []
    assert _mark(hub, mailbox.DELETED, None) == (True, vm.NOTHING_TO_DO)
    assert sent.out == []


def test_a_command_the_relay_only_queued_or_that_failed_is_not_ok(hub, sent):
    sent.answer.value = (True, "Accepted", 202)
    assert _mark(hub, mailbox.READ, "2") == (False, vm.QUEUED)
    sent.answer.value = RuntimeError("boom")
    assert _mark(hub, mailbox.READ, "2") == (False, "boom")


# ─── the sensor ──────────────────────────────────────────────────────────────

def test_the_sensor_counts_the_messages_not_seen(hub, tmp_path):
    d = next(d for d in sensor.SENSORS if d.key == "video_messages")
    assert d.value_fn(hub) is None
    assert d.attrs_fn(hub) == {"messages": [], "total": None, "full": None}
    hub.video_messages = mailbox.parse(make_db(tmp_path))
    hub.stats["vm_level"] = "3/3"
    attrs = d.attrs_fn(hub)
    assert d.value_fn(hub) == 2 and attrs["total"] == 3 and attrs["full"] is True
    assert attrs["messages"][0]["id"] == "3" and "messages" in d.unrecorded_attrs


# ─── against the fake panel ──────────────────────────────────────────────────

def _mailbox_message(peer, body: str) -> str:
    return (f"MESSAGE sip:{USER}@127.0.0.1 SIP/2.0\r\n"
            f"Via: SIP/2.0/TLS 127.0.0.1:{peer.port};branch=z9hG4bKdb1\r\n"
            f"From: <sip:{PANEL}@{DOMAIN}>;tag=db\r\nTo: <sip:{USER}@{DOMAIN}>\r\n"
            f"Call-ID: db1\r\nCSeq: 1 MESSAGE\r\nPanda: grey\r\nKoala: mailbox.db\r\n"
            f"Content-Type: text/plain\r\nContent-Length: {len(body)}\r\n\r\n{body}")


def test_over_the_cloud_the_list_comes_from_get_db(monkeypatch, tmp_path, caplog):
    body = base64.b64encode(make_db(tmp_path)).decode()
    assert len(body) > 4096            # more than a system message may carry
    caplog.set_level(logging.DEBUG)

    async def go():
        async with Rig(monkeypatch, "tls") as rig:
            await sip.do_register()
            task = asyncio.create_task(rig.hub.async_refresh_video_messages())
            ask = await rig.peer.wait_for(is_("MESSAGE"))
            assert ask.body.strip() == "VM;GET_DB" and ask.h("panda") == "blue"
            rig.peer.send(_mailbox_message(rig.peer, body))
            assert await task is True
            await rig.peer.wait_for(is_(code=200, cid="db1"))
            assert [m.id for m in rig.hub.video_messages] == ["3", "2", "1"]
            assert rig.hub.stats.get("last_message_in") is None
    run(go())
    assert body[:60] not in caplog.text


def test_over_the_cloud_no_file_keeps_the_old_list(monkeypatch):
    monkeypatch.setattr(vm, "GET_DB_WAIT_S", 0.1)

    async def go():
        async with Rig(monkeypatch, "tls") as rig:
            await sip.do_register()
            rig.hub.video_messages = []
            assert await rig.hub.async_refresh_video_messages() is False
            assert rig.hub.video_messages == []
            monkeypatch.setattr(sip, "registered", False)   # not even sent
            assert await rig.hub.async_refresh_video_messages() is False
    run(go())


@pytest.mark.parametrize("transport", ["udp", "tls"])
def test_when_the_message_is_over_we_hang_up(monkeypatch, tmp_path, transport):
    """The Tab stops the RTP and keeps the call open: the BYE is ours."""
    monkeypatch.setattr(vm, "PLAY_POLL_S", 0.02)
    age = [0.1]
    monkeypatch.setattr(media, "last_rx_age", lambda: age[0])

    async def go():
        async with Rig(monkeypatch, transport) as rig:
            monkeypatch.setattr(R, "VM_PREFIX", "8000")
            rig.peer.on_invite = answer_200
            await sip.do_register()
            rig.hub.video_messages = mailbox.parse(make_db(tmp_path))
            ok, msg = await rig.hub.async_play_video_message("2")
            assert ok, msg
            assert "sip:800012@" in rig.peer.got(is_("INVITE"))[0].first
            await asyncio.sleep(0.2)
            assert sip.in_call and not rig.peer.got(is_("BYE"))
            age[0] = vm.PLAY_END_SILENCE_S
            await rig.peer.wait_for(is_("BYE"))
            await wait_until(lambda: not sip.in_call)
    run(go())


def test_a_message_that_sends_nothing_is_closed_too(monkeypatch, tmp_path):
    monkeypatch.setattr(vm, "PLAY_POLL_S", 0.02)
    monkeypatch.setattr(vm, "PLAY_START_TIMEOUT_S", 0.1)

    async def go():
        async with Rig(monkeypatch) as rig:
            rig.peer.on_invite = answer_200
            await sip.do_register()
            rig.hub.video_messages = mailbox.parse(make_db(tmp_path))
            assert (await rig.hub.async_play_video_message())[0]
            await rig.peer.wait_for(is_("BYE"))
    run(go())


@pytest.mark.parametrize("transport", ["udp", "tls"])
def test_a_ring_interrupts_the_message(monkeypatch, tmp_path, transport):
    """Somebody at the door while a message plays: HA rings, no 486, the message is closed."""
    async def go():
        async with Rig(monkeypatch, transport) as rig:
            rig.peer.on_invite = answer_200
            await sip.do_register()
            rig.hub.video_messages = mailbox.parse(make_db(tmp_path))
            assert (await rig.hub.async_play_video_message())[0]
            played = rig.peer.got(is_("INVITE"))[0].cid
            rig.peer.request("INVITE", "ring1", 1, "rt", body=rig.peer.sdp())
            await wait_until(lambda: rig.rings == 1, what="squillo")
            await rig.peer.wait_for(is_("BYE", cid=played))
            assert sip.ringing("ring1") and not sip.in_call
            assert not rig.peer.got(is_(code=486))
    run(go())


def test_a_ring_during_a_normal_call_is_still_refused(monkeypatch):
    async def go():
        async with Rig(monkeypatch) as rig:
            rig.peer.on_invite = answer_200
            await sip.do_register()
            assert (await rig.hub.async_call("55002"))[0]
            rig.peer.request("INVITE", "ring1", 1, "rt", body=rig.peer.sdp())
            await rig.peer.wait_for(is_(code=486, cid="ring1"))
            assert sip.in_call and rig.rings == 0
    run(go())


def test_a_ring_cancelled_while_the_message_closes_gets_its_487(monkeypatch, tmp_path):
    async def go():
        async with Rig(monkeypatch) as rig:
            rig.peer.on_invite = answer_200
            await sip.do_register()
            rig.hub.video_messages = mailbox.parse(make_db(tmp_path))
            assert (await rig.hub.async_play_video_message())[0]
            stop, slow = media.stop_media, asyncio.Event()

            async def stop_media():
                await slow.wait()
                await stop()
            monkeypatch.setattr(media, "stop_media", stop_media)
            rig.peer.request("INVITE", "ring1", 1, "rt", body=rig.peer.sdp())
            await wait_until(lambda: not sip.in_call)
            rig.peer.request("CANCEL", "ring1", 1, "rt")
            await wait_until(lambda: sip.pending_incoming["cancelled"])
            slow.set()
            await rig.peer.wait_for(is_(code=487, cid="ring1"))
            assert rig.rings == 0
    run(go())
