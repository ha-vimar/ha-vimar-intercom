"""Dialoghi SIP senza rete: `send` finto che risponde da una tabella.

* una risposta non all'INVITE (es. il 200 del CANCEL, stesso Call-ID) poteva aprire
  la chiamata;
* un re-INVITE della chiamata in corso diventava un nuovo squillo (180 + 603);
* BYE incrociati: il nostro "Riaggancia" aspettava 5 s una risposta che non arriva più;
* UDP locale: media verso indirizzi fuori LAN, o un ACK tardivo che riapre il media.
"""
from __future__ import annotations

import asyncio
import time

import pytest

from custom_components.vimar_intercom import media_handler as mh
from custom_components.vimar_intercom import runtime as R
from custom_components.vimar_intercom import sip_client as sip

_REAL_KEYFRAME = sip.send_keyframe_request


def _risposta(req: str, code: int, reason: str, method: str | None = None, tag="tg", body="") -> str:
    hdr = dict(line.split(": ", 1) for line in req.split("\r\n\r\n")[0].split("\r\n")[1:] if ": " in line)
    cseq = hdr["CSeq"] if method is None else f"{hdr['CSeq'].split()[0]} {method}"
    ctype = "Content-Type: application/sdp\r\n" if body else ""
    return (f"SIP/2.0 {code} {reason}\r\nVia: {hdr['Via']}\r\n"
            f"From: {hdr['From']}\r\nTo: {hdr['To']};tag={tag}\r\n"
            f"Call-ID: {hdr['Call-ID']}\r\nCSeq: {cseq}\r\n"
            f"Contact: <sip:55001@1.2.3.4>\r\n{ctype}Content-Length: {len(body)}\r\n\r\n{body}")


@pytest.fixture
def rete(monkeypatch):
    inviati, on_send, media_aperti = [], {}, []

    async def _send(msg):
        inviati.append(msg)
        method = msg.split(" ", 1)[0]
        cid = msg.split("Call-ID: ", 1)[1].split("\r\n", 1)[0]
        q = sip.pending_responses.setdefault(cid, asyncio.Queue())
        for r in on_send.get(method, lambda m: [])(msg):
            q.put_nowait(r)

    async def _nop(*a, **k):
        pass

    async def _setup_media(remote, *a, **k):
        media_aperti.append(remote)

    monkeypatch.setattr(sip, "send", _send)
    monkeypatch.setattr(sip, "broadcast", _nop)
    monkeypatch.setattr(sip, "send_keyframe_request", _nop)
    monkeypatch.setattr(mh, "setup_media", _setup_media)
    monkeypatch.setattr(mh, "stop_media", _nop)
    monkeypatch.setattr(sip, "build_sdp", lambda offer=None, reuse_keys=False: "v=0\r\nSDP-NOSTRO\r\n")
    monkeypatch.setattr(sip, "registered", True)
    monkeypatch.setattr(sip, "in_call", False)
    monkeypatch.setattr(sip, "calling", False)
    monkeypatch.setattr(sip, "MY_IP", "10.0.0.2")
    monkeypatch.setattr(sip, "pending_responses", {})
    monkeypatch.setattr(R, "USE_LOCAL_UDP", False)
    monkeypatch.setattr(R, "INTERCOM", "sip:55001@impianto.example")
    monkeypatch.setitem(sip.pending_incoming, "active", False)
    monkeypatch.setitem(sip.pending_incoming, "cid", None)
    for k in sip.call_state:
        monkeypatch.setitem(sip.call_state, k, None)
    return inviati, on_send, media_aperti


def test_il_200_del_cancel_non_e_la_risposta_all_invite(rete):
    """Stesso Call-ID: senza guardare il CSeq un 200 non-INVITE apriva la chiamata."""
    inviati, on_send, _ = rete
    on_send["INVITE"] = lambda m: [_risposta(m, 100, "Trying"), _risposta(m, 200, "OK", "CANCEL"),
                                   _risposta(m, 486, "Busy Here")]
    ok, msg = asyncio.run(sip.do_call())
    assert (ok, msg) == (False, "486 Busy Here") and not sip.in_call


def test_chiamata_normale_connette(rete):
    inviati, on_send, _ = rete
    on_send["INVITE"] = lambda m: [_risposta(m, 100, "Trying"), _risposta(m, 200, "OK")]
    ok, msg = asyncio.run(sip.do_call())
    assert ok and sip.in_call and not sip.calling
    assert sip.call_state["local_sdp"] == "v=0\r\nSDP-NOSTRO\r\n"
    sip._set_in_call(False)


SDP_FUORI_LAN = "v=0\r\nc=IN IP4 8.8.8.8\r\nm=audio 4000 RTP/AVP 0\r\nm=video 4002 RTP/AVP 96\r\n"


def test_udp_locale_200_con_media_fuori_lan_viene_chiuso(rete, monkeypatch):
    """In UDP locale un 200 si falsifica: il media (anche il nostro microfono) non va
    verso Internet. La chiamata si chiude (ACK + BYE) invece di restare mezza aperta."""
    inviati, on_send, media_aperti = rete
    monkeypatch.setattr(R, "USE_LOCAL_UDP", True)
    on_send["INVITE"] = lambda m: [_risposta(m, 200, "OK", body=SDP_FUORI_LAN)]
    ok, msg = asyncio.run(sip.do_call())
    assert not ok and not sip.in_call and media_aperti == []
    assert [m.split(" ", 1)[0] for m in inviati] == ["INVITE", "ACK", "BYE"]


def test_ack_arrivato_a_chiamata_chiusa_non_riapre_il_media(rete, monkeypatch):
    """Offerta nell'ACK: il task parte dopo, e un BYE nel frattempo ha chiuso la chiamata."""
    _, _, media_aperti = rete
    sdp = "v=0\r\nc=IN IP4 10.0.0.9\r\nm=audio 4000 RTP/AVP 0\r\n"
    monkeypatch.setitem(sip.call_state, "call_id", "c1")
    asyncio.run(sip._media_from_ack(sdp, "c1"))            # in_call è già False: BYE arrivato
    monkeypatch.setattr(sip, "in_call", True)
    asyncio.run(sip._media_from_ack(sdp, "altra"))         # un'altra chiamata al suo posto
    assert media_aperti == []
    asyncio.run(sip._media_from_ack(sdp, "c1"))
    assert len(media_aperti) == 1


def test_invio_fallito_toglie_la_coda(rete, monkeypatch):
    """Connessione caduta: la coda delle risposte non resta in pending_responses."""
    async def _giu(msg):
        raise ConnectionResetError("TLS chiuso")
    monkeypatch.setattr(sip, "send", _giu)
    with pytest.raises(ConnectionResetError):
        asyncio.run(sip._send_request("OPTIONS x SIP/2.0\r\nCSeq: 1 OPTIONS\r\n\r\n", "cid-1"))
    assert "cid-1" not in sip.pending_responses


def test_bye_incrociati_riaggancia_subito(rete, monkeypatch):
    """La targa chiude mentre premiamo "Riaggancia": handle_incoming_bye toglie la coda del
    dialogo e la risposta al nostro BYE non arriverà più. Prima: 5 s di attesa."""
    monkeypatch.setattr(sip, "in_call", True)
    monkeypatch.setitem(sip.call_state, "call_id", "c1")

    async def scenario():
        hang = asyncio.create_task(sip.do_hangup())
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        sip.pending_responses.pop("c1")      # quello che fa handle_incoming_bye
        await asyncio.wait_for(hang, 5)
        return time.monotonic() - t0

    assert asyncio.run(scenario()) < 1


REINVITE = (
    "INVITE sip:60902@10.0.0.2:5070;transport=tls SIP/2.0\r\n"
    "Via: SIP/2.0/TLS 1.2.3.4;branch=z9hG4bKre\r\n"
    "From: <sip:55001@x>;tag=suo\r\n"
    "To: <sip:60902@x>;tag=nostro\r\n"
    "Call-ID: call-attiva\r\n"
    "CSeq: 7 INVITE\r\n"
    "Content-Type: application/sdp\r\n"
    "\r\n"
    "v=0\r\nc=IN IP4 5.6.7.8\r\nm=audio 4000 RTP/AVP 0\r\nm=video 4002 RTP/AVP 96\r\n"
)


def test_reinvite_della_chiamata_riceve_200_non_uno_squillo(rete, monkeypatch):
    inviati, _, _ = rete
    eventi = []

    async def _bc(tipo, *a):
        eventi.append(tipo)

    monkeypatch.setattr(sip, "broadcast", _bc)
    monkeypatch.setattr(sip, "in_call", True)
    monkeypatch.setitem(sip.call_state, "call_id", "call-attiva")
    monkeypatch.setitem(sip.call_state, "local_sdp", "v=0\r\nSDP-NOSTRO\r\n")
    monkeypatch.setitem(sip.call_state, "remote_sdp",
                        sip.parse_sdp(REINVITE.split("\r\n\r\n", 1)[1]))

    asyncio.run(sip.handle_incoming_invite(REINVITE))

    assert len(inviati) == 1
    r = inviati[0]
    assert r.startswith("SIP/2.0 200 OK") and "CSeq: 7 INVITE" in r
    assert "To: <sip:60902@x>;tag=nostro\r\n" in r  # un solo tag, quello del dialogo
    assert "SDP-NOSTRO" in r
    assert "ring" not in eventi and not sip.ringing()


def test_reinvite_di_una_chiamata_risposta_non_e_una_ritrasmissione(rete, monkeypatch):
    """Chiamata in arrivo risposta da noi: stesso Call-ID dello squillo ma CSeq
    nuovo. Prima si rimandava il vecchio 200 OK (CSeq 1): transazione mai chiusa."""
    inviati, _, _ = rete
    monkeypatch.setattr(sip, "in_call", True)
    monkeypatch.setitem(sip.call_state, "call_id", "call-attiva")
    monkeypatch.setitem(sip.call_state, "local_sdp", "v=0\r\nSDP-NOSTRO\r\n")
    monkeypatch.setitem(sip.pending_incoming, "cid", "call-attiva")
    monkeypatch.setitem(sip.pending_incoming, "cseq", "1 INVITE")
    monkeypatch.setitem(sip.pending_incoming, "resp", "SIP/2.0 200 OK\r\nCSeq: 1 INVITE\r\n\r\n")

    asyncio.run(sip.handle_incoming_invite(REINVITE))
    assert "CSeq: 7 INVITE" in inviati[0]


def test_update_riceve_200(rete, monkeypatch):
    monkeypatch.setattr(sip, "incoming_requests", None)
    inviati, _, _ = rete
    upd = ("UPDATE sip:60902@x SIP/2.0\r\nVia: SIP/2.0/TLS 1.2.3.4;branch=z9hG4bKu\r\n"
           "From: <sip:55001@x>;tag=suo\r\nTo: <sip:60902@x>;tag=nostro\r\n"
           "Call-ID: call-attiva\r\nCSeq: 8 UPDATE\r\nContent-Length: 0\r\n\r\n")

    async def run():
        sip.incoming_requests = asyncio.Queue()
        sip.incoming_requests.put_nowait(upd)
        task = asyncio.create_task(sip.request_processor())
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(run())
    assert inviati and inviati[0].startswith("SIP/2.0 200 OK") and "CSeq: 8 UPDATE" in inviati[0]


@pytest.mark.parametrize("code, chal_hdr, expected_auth_hdr", [
    (407, 'Proxy-Authenticate: Digest realm="impianto.example", nonce="n-bye-1", qop="auth"',
     "Proxy-Authorization:"),
    (401, 'WWW-Authenticate: Digest realm="impianto.example", nonce="n-bye-2", qop="auth"',
     "Authorization:"),
])
def test_bye_authenticates_on_407_and_401(rete, monkeypatch, code, chal_hdr, expected_auth_hdr):
    """Cloud Flexisip challenges BYE with 407/401: do_hangup must retry with
    Digest credentials instead of discarding the challenge and leaving the
    entrance panel busy (486 on the next call)."""
    inviati, on_send, _ = rete
    monkeypatch.setattr(sip, "_proxy_challenge", None)
    monkeypatch.setattr(R, "SIP_DOMAIN", "impianto.example")
    monkeypatch.setattr(R, "SIP_USER", "60901")
    monkeypatch.setattr(R, "SIP_PASSWORD", "segreto")
    monkeypatch.setattr(R, "SIP_HA1", "0" * 32)
    monkeypatch.setattr(sip, "in_call", True)
    monkeypatch.setitem(sip.call_state, "call_id", "cid-bye-auth")
    monkeypatch.setitem(sip.call_state, "from_tag", "ft")
    monkeypatch.setitem(sip.call_state, "to_tag", "tt")
    monkeypatch.setitem(sip.call_state, "original_target", "sip:55001@impianto.example")

    def on_bye(m):
        if expected_auth_hdr not in m:
            hdr = dict(line.split(": ", 1) for line in m.split("\r\n\r\n")[0].split("\r\n")[1:] if ": " in line)
            return [(f"SIP/2.0 {code} Auth Required\r\nVia: {hdr['Via']}\r\n"
                     f"From: {hdr['From']}\r\nTo: {hdr['To']}\r\n"
                     f"Call-ID: {hdr['Call-ID']}\r\nCSeq: {hdr['CSeq']}\r\n"
                     f"{chal_hdr}\r\nContent-Length: 0\r\n\r\n")]
        return [_risposta(m, 200, "OK")]

    on_send["BYE"] = on_bye
    local_ends = []
    asyncio.run(sip.do_hangup(on_local_end=lambda: local_ends.append(1)))
    byes = [m for m in inviati if m.startswith("BYE ")]
    assert len(byes) == 2
    assert expected_auth_hdr not in byes[0] and expected_auth_hdr in byes[1]
    assert local_ends == [1], "on_local_end fires once on the initial BYE"
    assert sip.call_state["call_id"] is None


def test_info_501_suppresses_further_keyframe_requests_for_dialog(rete, monkeypatch):
    """40517 cloud returns 501 Not Implemented to INFO picture_fast_update:
    after the first 501/405, further requests are suppressed for that dialog."""
    inviati, on_send, _ = rete
    monkeypatch.setattr(sip, "send_keyframe_request", _REAL_KEYFRAME)
    monkeypatch.setattr(sip, "in_call", True)
    monkeypatch.setitem(sip.call_state, "call_id", "cid-501")
    monkeypatch.setitem(sip.call_state, "from_tag", "ft")
    monkeypatch.setitem(sip.call_state, "to_tag", "tt")
    monkeypatch.setitem(sip.call_state, "original_target", "sip:55001@impianto.example")
    monkeypatch.setitem(sip.call_state, "info_unsupported", False)
    on_send["INFO"] = lambda m: [_risposta(m, 501, "Not Implemented")]

    async def scenario():
        await sip.send_keyframe_request()
        assert sip.call_state["info_unsupported"] is True
        await sip.send_keyframe_request()
        await sip.send_keyframe_request()

    asyncio.run(scenario())
    assert len([m for m in inviati if m.startswith("INFO ")]) == 1

    # Also verify early-dialog 405 suppression on local UDP.
    inviati.clear()
    monkeypatch.setattr(R, "USE_LOCAL_UDP", True)
    monkeypatch.setattr(sip, "in_call", False)
    monkeypatch.setitem(sip.call_state, "call_id", None)
    monkeypatch.setitem(sip.pending_incoming, "active", True)
    monkeypatch.setitem(sip.pending_incoming, "early", True)
    monkeypatch.setitem(sip.pending_incoming, "cid", "cid-early-405")
    monkeypatch.setitem(sip.pending_incoming, "caller_uri", "sip:55001@impianto.example")
    monkeypatch.setitem(sip.pending_incoming, "caller_tag", "ct")
    monkeypatch.setitem(sip.pending_incoming, "my_tag", "mt")
    monkeypatch.setitem(sip.pending_incoming, "contact", "sip:55001@10.0.0.5")
    monkeypatch.setitem(sip.pending_incoming, "route_set", None)
    monkeypatch.setitem(sip.pending_incoming, "info_unsupported", False)
    on_send["INFO"] = lambda m: [_risposta(m, 405, "Method Not Allowed")]

    async def scenario_early():
        await sip.send_keyframe_request()
        assert sip.pending_incoming["info_unsupported"] is True
        await sip.send_keyframe_request()

    asyncio.run(scenario_early())
    assert len([m for m in inviati if m.startswith("INFO ")]) == 1


def test_glare_cancel_answered_elsewhere_hangs_up_call(rete, monkeypatch):
    """CANCEL (Reason: SIP;cause=200) on the exact branch we just answered
    (glare crossing our 200 OK) hangs up cleanly instead of leaving HA stuck
    in_call; a forked duplicate branch CANCEL leaves the call up."""
    inviati, on_send, _ = rete
    on_send["BYE"] = lambda m: [_risposta(m, 200, "OK")]
    monkeypatch.setattr(sip, "in_call", True)
    monkeypatch.setitem(sip.call_state, "call_id", "cid-glare")
    monkeypatch.setitem(sip.call_state, "from_tag", "my-tag")
    monkeypatch.setitem(sip.call_state, "to_tag", "panel-tag")
    monkeypatch.setitem(sip.call_state, "original_target", "sip:55001@impianto.example")
    monkeypatch.setitem(sip.pending_incoming, "active", False)
    monkeypatch.setitem(sip.pending_incoming, "cid", "cid-glare")
    monkeypatch.setitem(sip.pending_incoming, "branch", "z9hG4bKreal")

    def cancel(branch: str) -> str:
        return (
            "CANCEL sip:60901@10.0.0.2 SIP/2.0\r\n"
            f"Via: SIP/2.0/TLS 1.2.3.4;branch={branch}\r\n"
            "From: <sip:55001@x>;tag=panel-tag\r\n"
            "To: <sip:60901@x>\r\n"
            "Call-ID: cid-glare\r\n"
            "CSeq: 1 CANCEL\r\n"
            'Reason: SIP;cause=200;text="Call completed elsewhere"\r\n'
            "Content-Length: 0\r\n\r\n"
        )

    async def scenario():
        # Forked duplicate branch: 481, call stays up.
        await sip.handle_incoming_cancel(cancel("z9hG4bKdup"))
        await asyncio.sleep(0.02)
        assert sip.in_call is True
        # Matching branch we just answered: 200 + BYE hangup.
        await sip.handle_incoming_cancel(cancel("z9hG4bKreal"))
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert sip.in_call is False
    assert any(m.startswith("BYE ") for m in inviati)


def test_busy_incoming_invite_logs_486_at_info(rete, monkeypatch, caplog):
    inviati, _, _ = rete
    monkeypatch.setattr(sip, "in_call", True)
    monkeypatch.setitem(sip.call_state, "call_id", "other-call")
    inv = (
        "INVITE sip:60901@10.0.0.2 SIP/2.0\r\n"
        "Via: SIP/2.0/TLS 1.2.3.4;branch=z9hG4bKbusy\r\n"
        "From: <sip:55001@x>;tag=p1\r\n"
        "To: <sip:60901@x>\r\n"
        "Call-ID: cid-busy\r\n"
        "CSeq: 1 INVITE\r\n"
        "Content-Length: 0\r\n\r\n"
    )
    with caplog.at_level("INFO", logger=sip._LOGGER.name):
        asyncio.run(sip.handle_incoming_invite(inv))
    assert inviati and inviati[0].startswith("SIP/2.0 486 Busy Here")
    assert "486 Busy Here" in caplog.text


def _chal_407(req: str, nonce: str = "n1") -> str:
    hdr = dict(line.split(": ", 1) for line in req.split("\r\n\r\n")[0].split("\r\n")[1:] if ": " in line)
    return (f"SIP/2.0 407 Proxy Authentication Required\r\nVia: {hdr['Via']}\r\n"
            f"From: {hdr['From']}\r\nTo: {hdr['To']}\r\n"
            f"Call-ID: {hdr['Call-ID']}\r\nCSeq: {hdr['CSeq']}\r\n"
            f'Proxy-Authenticate: Digest realm="impianto.example", nonce="{nonce}"\r\n'
            f"Content-Length: 0\r\n\r\n")


def test_stale_in_dialog_reinvite_gets_481_not_phantom_ring(rete, monkeypatch):
    """A late in-dialog re-INVITE (To-tag present) after the call has ended
    must receive 481 Call/Transaction Does Not Exist and never ring the bell."""
    inviati, _, _ = rete
    eventi = []

    async def _bc(t, m):
        eventi.append((t, m))

    monkeypatch.setattr(sip, "broadcast", _bc)
    stale_reinvite = (
        "INVITE sip:60901@10.0.0.2 SIP/2.0\r\n"
        "Via: SIP/2.0/TLS 1.2.3.4;branch=z9hG4bKstale\r\n"
        "From: <sip:55001@x>;tag=panel-tag\r\n"
        "To: <sip:60901@x>;tag=old-local-tag\r\n"
        "Call-ID: old-ended-call\r\n"
        "CSeq: 5 INVITE\r\n"
        "Content-Length: 0\r\n\r\n"
    )
    asyncio.run(sip.handle_incoming_invite(stale_reinvite))
    assert inviati and inviati[0].startswith("SIP/2.0 481 Call/Transaction Does Not Exist")
    assert "To: <sip:60901@x>;tag=old-local-tag\r\n" in inviati[0]
    assert not sip.ringing()
    assert not any(ev[0] == "ring" for ev in eventi)


def test_do_hangup_407_retry_survives_concurrent_new_call(rete, monkeypatch):
    """If a new call overwrites call_state['call_id'] while the previous call's
    BYE is waiting for its 407 challenge, the old BYE must still retry with
    Proxy-Authorization instead of leaving the panel busy."""
    inviati, on_send, _ = rete
    calls = {"n": 0}

    def bye_reply(msg):
        calls["n"] += 1
        if calls["n"] == 1:
            # Simulate a new call starting concurrently right as 407 arrives.
            sip.call_state["call_id"] = "call-new"
            return [_chal_407(msg, "n-conc")]
        return [_risposta(msg, 200, "OK")]

    on_send["BYE"] = bye_reply
    monkeypatch.setattr(sip, "in_call", True)
    monkeypatch.setitem(sip.call_state, "call_id", "call-old")
    monkeypatch.setitem(sip.call_state, "from_tag", "f1")
    monkeypatch.setitem(sip.call_state, "to_tag", "t1")
    monkeypatch.setitem(sip.call_state, "original_target", "sip:55001@impianto.example")

    asyncio.run(sip.do_hangup())
    byes = [m for m in inviati if m.startswith("BYE ")]
    assert len(byes) == 2 and "Proxy-Authorization: Digest" in byes[1]
    assert sip.call_state["call_id"] == "call-new", "new call_state preserved"


def test_orphan_200_ok_bye_authenticates_on_407(rete, monkeypatch):
    """An orphan 200 OK BYE (from a cancelled INVITE) handles 407 without
    blocking _close_orphan_invite, and advances CSeq monotonically across retry."""
    inviati, on_send, _ = rete
    # Start global cseq_counter at the INVITE's CSeq (3) so the bug where
    # start_cseq=4 bypassed _next_cseq() and reused 4 on retry would trigger.
    monkeypatch.setattr(sip, "cseq_counter", 3)
    calls = {"n": 0}

    def bye_reply(msg):
        calls["n"] += 1
        if calls["n"] == 1:
            return [_chal_407(msg, "n-orph")]
        return [_risposta(msg, 200, "OK")]

    on_send["BYE"] = bye_reply
    hdrs = {
        "call-id": "cid-orphan",
        "to": "<sip:55001@impianto.example>;tag=t9",
        "from": "<sip:60901@impianto.example>;tag=f9",
        "cseq": "3 INVITE",
        "_via_all": ["SIP/2.0/TLS 10.0.0.2:5070;branch=z9hG4bKold"],
    }

    async def scenario():
        await sip._close_orphan_invite(200, hdrs)
        await asyncio.gather(*list(sip._background), return_exceptions=True)

    asyncio.run(scenario())
    assert any(m.startswith("ACK ") for m in inviati)
    byes = [m for m in inviati if m.startswith("BYE ")]
    assert len(byes) == 2 and "Proxy-Authorization: Digest" in byes[1]
    cseqs = [int(m.split("CSeq: ", 1)[1].split()[0]) for m in byes]
    assert cseqs[0] == 4 and cseqs[1] > cseqs[0], f"BYE CSeq must increase across 407 retry: {cseqs}"


def test_glare_cancel_during_send_200_aborts_call_and_sends_bye(rete, monkeypatch):
    """If CANCEL (Reason: SIP;cause=200) arrives while do_answer_incoming's
    await send(200 OK) is suspended, HA must NOT enter in_call, must send BYE,
    and must broadcast ring_ended with ANSWERED_ELSEWHERE."""
    inviati, on_send, _ = rete
    eventi = []

    async def _bc(t, m):
        eventi.append((t, m))

    monkeypatch.setattr(sip, "broadcast", _bc)
    on_send["BYE"] = lambda m: [_risposta(m, 200, "OK")]
    real_send = sip.send
    cancel_msg = (
        "CANCEL sip:60901@10.0.0.2 SIP/2.0\r\n"
        "Via: SIP/2.0/TLS 1.2.3.4;branch=z9hG4bKglare2\r\n"
        "From: <sip:55001@x>;tag=panel-tag\r\n"
        "To: <sip:60901@x>\r\n"
        "Call-ID: cid-glare-flight\r\n"
        "CSeq: 1 CANCEL\r\n"
        'Reason: SIP;cause=200;text="Call completed elsewhere"\r\n'
        "Content-Length: 0\r\n\r\n"
    )
    fired = {"done": False}

    async def send_with_in_flight_cancel(msg):
        await real_send(msg)
        if msg.startswith("SIP/2.0 200 OK") and not fired["done"]:
            fired["done"] = True
            await sip.handle_incoming_cancel(cancel_msg)

    monkeypatch.setattr(sip, "send", send_with_in_flight_cancel)
    sip.pending_incoming.update(
        active=True, cid="cid-glare-flight", branch="z9hG4bKglare2",
        from_hdr="<sip:55001@x>;tag=panel-tag", to_hdr="<sip:60901@x>",
        cseq="1 INVITE", via_block="Via: SIP/2.0/TLS 1.2.3.4;branch=z9hG4bKglare2\r\n",
        my_tag="my-tag", caller_uri="sip:55001@x", caller_tag="panel-tag",
        body="", sdp=None, early=False, contact="sip:55001@x", route_set=[],
        cancelled=False, cancelled_elsewhere=False,
    )

    async def scenario():
        res = await sip.do_answer_incoming()
        await asyncio.gather(*list(sip._background), return_exceptions=True)
        return res

    ok, msg = asyncio.run(scenario())
    assert ok is False and msg == sip.ANSWERED_ELSEWHERE
    assert sip.in_call is False
    assert ("ring_ended", sip.ANSWERED_ELSEWHERE) in eventi
    assert any(m.startswith("BYE ") for m in inviati)


def test_do_call_registers_queue_before_send_and_clears_calling_on_send_error(rete, monkeypatch):
    """do_call must register pending_responses[cid] before awaiting send() so
    fast replies are never dropped, and must clear calling=False if send fails."""
    monkeypatch.setattr(sip, "registered", True)

    async def fail_send(_msg):
        assert len(sip.pending_responses) == 1, "queue registered before send"
        raise OSError("network down")

    monkeypatch.setattr(sip, "send", fail_send)
    with pytest.raises(OSError):
        asyncio.run(sip.do_call())
    assert sip.calling is False and sip.pending_responses == {}


def test_dump_redacts_body_before_truncating():
    """Secrets straddling byte 200 of a SIP body must be redacted before slicing."""
    # Place `inline:SUPERSECRET...` so SUPERSECRET straddles byte 200 (193..204).
    secret_body = ("x" * 150) + "a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:SUPERSECRETKEYDATA0123456789ABCDEF"
    msg = f"INVITE sip:1@x SIP/2.0\r\nCall-ID: c1\r\n\r\n{secret_body}"
    dumped = sip._dump(msg)
    assert "SUPERSECRET" not in dumped and "inline:***" in dumped


def test_reader_task_recovers_from_dispatch_exception(rete, monkeypatch):
    """An unexpected exception inside _dispatch_message must be caught by
    reader_task's loop and trigger reconnect instead of killing reader_task."""
    monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", False)
    reconnected = []

    class _OneMsgReader:
        def __init__(self):
            self._n = 0

        async def read(self, _n):
            self._n += 1
            if self._n == 1:
                return b"OPTIONS sip:1@x SIP/2.0\r\nCall-ID: c1\r\nContent-Length: 0\r\n\r\n"
            raise asyncio.CancelledError

    async def _boom(_raw):
        raise RuntimeError("dispatch exploded")

    async def _rec():
        reconnected.append(True)

    monkeypatch.setattr(sip, "reader", _OneMsgReader())
    monkeypatch.setattr(sip, "_dispatch_message", _boom)
    monkeypatch.setattr(sip, "_reconnect_from_reader", _rec)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(sip.asyncio, "sleep", lambda _s: real_sleep(0))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(sip.reader_task())
    assert reconnected == [True]


def test_info_yields_bye_response_immediately_when_call_ended(rete, monkeypatch):
    """An in-flight INFO must immediately return a BYE's 407/200 to the shared
    Call-ID queue once in_call drops instead of stalling do_hangup for 1.5 s."""
    _, on_send, _ = rete
    monkeypatch.setattr(sip, "in_call", True)
    monkeypatch.setitem(sip.call_state, "call_id", "cid-info-bye")
    monkeypatch.setitem(sip.call_state, "from_tag", "f")
    monkeypatch.setitem(sip.call_state, "to_tag", "t")
    monkeypatch.setitem(sip.call_state, "original_target", "sip:55001@impianto.example")
    on_send["INFO"] = lambda _m: []

    async def scenario():
        t0 = asyncio.get_running_loop().time()
        task = asyncio.create_task(_REAL_KEYFRAME())
        await asyncio.sleep(0.02)
        sip.in_call = False
        bye_resp = "SIP/2.0 407 Proxy Auth\r\nCall-ID: cid-info-bye\r\nCSeq: 99 BYE\r\nContent-Length: 0\r\n\r\n"
        sip.pending_responses["cid-info-bye"].put_nowait(bye_resp)
        await task
        elapsed = asyncio.get_running_loop().time() - t0
        got = sip.pending_responses["cid-info-bye"].get_nowait()
        return elapsed, got

    elapsed, got = asyncio.run(scenario())
    assert elapsed < 0.5
    assert "99 BYE" in got


def test_failed_provisional_183_and_180_do_not_wedge_ringing(rete, monkeypatch):
    """If sending the initial 183 or 180 raises (e.g. TLS dropped mid-write),
    handle_incoming_invite must clean up pending_incoming['active'] so later
    rings and outgoing calls are not permanently blocked."""
    async def fail_send(_msg):
        raise OSError("tls broken")

    monkeypatch.setattr(sip, "send", fail_send)
    inv_sdp = (
        "INVITE sip:60901@10.0.0.2 SIP/2.0\r\n"
        "Via: SIP/2.0/TLS 1.2.3.4;branch=z9hG4bKprov1\r\n"
        "From: <sip:55001@x>;tag=p1\r\nTo: <sip:60901@x>\r\n"
        "Call-ID: cid-prov-183\r\nCSeq: 1 INVITE\r\n"
        "Content-Type: application/sdp\r\nContent-Length: 48\r\n\r\n"
        "v=0\r\nc=IN IP4 10.0.0.5\r\nm=audio 4000 RTP/AVP 0\r\n"
    )
    with pytest.raises(OSError):
        asyncio.run(sip.handle_incoming_invite(inv_sdp))
    assert not sip.ringing()

    inv_nosdp = (
        "INVITE sip:60901@10.0.0.2 SIP/2.0\r\n"
        "Via: SIP/2.0/TLS 1.2.3.4;branch=z9hG4bKprov2\r\n"
        "From: <sip:55001@x>;tag=p2\r\nTo: <sip:60901@x>\r\n"
        "Call-ID: cid-prov-180\r\nCSeq: 1 INVITE\r\n"
        "Content-Length: 0\r\n\r\n"
    )
    with pytest.raises(OSError):
        asyncio.run(sip.handle_incoming_invite(inv_nosdp))
    assert not sip.ringing()


def test_cancelled_do_call_preserves_orphan_bye_queue_for_delayed_407(rete, monkeypatch):
    """When a cancelled outgoing INVITE receives a crossed 200 OK, do_call()'s
    finally block must NOT remove the background orphan BYE's response queue
    before the cloud proxy's delayed 407 challenge arrives."""
    inviati, _, _ = rete
    monkeypatch.setattr(sip, "registered", True)
    bye_msgs: list[str] = []

    async def custom_send(msg):
        inviati.append(msg)
        method = msg.split(" ", 1)[0]
        cid = msg.split("Call-ID: ", 1)[1].split("\r\n", 1)[0]
        if method == "INVITE":
            # Hangup clears calling while 200 OK lands in do_call's queue.
            sip._set_calling(False)
            sip.pending_responses[cid].put_nowait(_risposta(msg, 200, "OK"))
        elif method == "BYE":
            bye_msgs.append(msg)

    monkeypatch.setattr(sip, "send", custom_send)

    async def scenario():
        ok, res = await sip.do_call()
        assert (ok, res) == (False, "Annullata")
        assert len(bye_msgs) == 1
        cid = bye_msgs[0].split("Call-ID: ", 1)[1].split("\r\n", 1)[0]
        assert cid in sip.pending_responses, "do_call finally must not delete BYE queue"
        # Delayed cloud 407 arrives AFTER do_call() has already returned.
        await asyncio.sleep(0.02)
        await sip._dispatch_message(_chal_407(bye_msgs[0], "n-delayed"))
        for _ in range(50):
            if len(bye_msgs) == 2:
                break
            await asyncio.sleep(0.01)
        assert len(bye_msgs) == 2 and "Proxy-Authorization: Digest" in bye_msgs[1]
        await sip._dispatch_message(_risposta(bye_msgs[1], 200, "OK"))
        await asyncio.gather(*list(sip._background), return_exceptions=True)

    asyncio.run(scenario())


def test_do_answer_incoming_hangs_up_when_media_setup_fails(rete, monkeypatch):
    """If setup_media raises after 200 OK left in do_answer_incoming, hang up
    cleanly (BYE + in_call=False) instead of leaving an untimed active call."""
    inviati, on_send, _ = rete
    on_send["BYE"] = lambda m: [_risposta(m, 200, "OK")]

    async def boom_media(*_a, **_k):
        raise RuntimeError("bad sdp")

    monkeypatch.setattr(mh, "setup_media", boom_media)
    sip.pending_incoming.update(
        active=True, cid="cid-ans-fail", branch="z9hG4bKaf",
        from_hdr="<sip:55001@x>;tag=p1", to_hdr="<sip:60901@x>",
        cseq="1 INVITE", via_block="Via: SIP/2.0/TLS 1.2.3.4;branch=z9hG4bKaf\r\n",
        my_tag="m1", caller_uri="sip:55001@x", caller_tag="p1",
        body="v=0\r\nc=IN IP4 10.0.0.5\r\nm=audio 4000 RTP/AVP 0\r\n",
        sdp=None, early=False, contact="sip:55001@x", route_set=[],
        cancelled=False, cancelled_elsewhere=False,
    )
    ok, msg = asyncio.run(sip.do_answer_incoming())
    assert ok is False and msg == "Media non avviato"
    assert sip.in_call is False
    assert any(m.startswith("BYE ") for m in inviati)


def test_do_call_rolls_back_media_on_ack_failure_and_survives_info_failure(rete, monkeypatch):
    """Failed ACK send after 200 OK tears down already-started media; a failed
    initial keyframe INFO after connection leaves the call connected."""
    inviati, on_send, _ = rete
    monkeypatch.setattr(sip, "registered", True)
    stopped = []

    async def rec_stop():
        stopped.append(1)

    monkeypatch.setattr(mh, "stop_media", rec_stop)
    sdp_body = "v=0\r\nc=IN IP4 10.0.0.5\r\nm=audio 4000 RTP/AVP 0\r\n"
    real_send = sip.send

    async def fail_on_ack(msg):
        if msg.startswith("ACK "):
            raise OSError("ack send failed")
        await real_send(msg)

    on_send["INVITE"] = lambda m: [_risposta(m, 200, "OK", body=sdp_body)]
    monkeypatch.setattr(sip, "send", fail_on_ack)
    ok, msg = asyncio.run(sip.do_call())
    assert ok is False and "ACK" in msg and stopped == [1] and not sip.in_call

    # Now ACK succeeds, but post-connect keyframe INFO fails: call still succeeds.
    monkeypatch.setattr(sip, "send", real_send)

    async def fail_info():
        raise OSError("info failed")

    monkeypatch.setattr(sip, "send_keyframe_request", fail_info)
    ok2, _ = asyncio.run(sip.do_call())
    assert ok2 is True and sip.in_call is True
    sip._set_in_call(False)


def test_do_call_uses_183_sdp_when_200_omits_body(rete, monkeypatch):
    """When 183 Session Progress carries SDP and 200 OK omits it, do_call must
    still set up media from that transaction's validated 183 SDP."""
    _, on_send, media_aperti = rete
    monkeypatch.setattr(sip, "registered", True)
    sdp_body = "v=0\r\nc=IN IP4 10.0.0.5\r\nm=audio 4000 RTP/AVP 0\r\n"
    on_send["INVITE"] = lambda m: [
        _risposta(m, 183, "Session Progress", body=sdp_body),
        _risposta(m, 200, "OK", body=""),
    ]
    ok, _ = asyncio.run(sip.do_call())
    assert ok is True and len(media_aperti) == 1
    assert media_aperti[0]["audio"]["port"] == 4000
    sip._set_in_call(False)


def test_401_uses_authorization_header_and_preserves_proxy_challenge(rete, monkeypatch):
    """401 Unauthorized on INVITE/MESSAGE/INFO sends Authorization (not
    Proxy-Authorization) and does not overwrite cached _proxy_challenge."""
    inviati, on_send, _ = rete
    monkeypatch.setattr(sip, "registered", True)
    monkeypatch.setattr(sip, "_proxy_challenge", 'Digest realm="proxy", nonce="p0"')

    def on_msg(m):
        if "\r\nAuthorization:" not in m:
            hdr = dict(line.split(": ", 1) for line in m.split("\r\n\r\n")[0].split("\r\n")[1:] if ": " in line)
            return [(f"SIP/2.0 401 Unauthorized\r\nVia: {hdr['Via']}\r\n"
                     f"From: {hdr['From']}\r\nTo: {hdr['To']}\r\n"
                     f"Call-ID: {hdr['Call-ID']}\r\nCSeq: {hdr['CSeq']}\r\n"
                     f'WWW-Authenticate: Digest realm="origin", nonce="o1"\r\n'
                     f"Content-Length: 0\r\n\r\n")]
        return [_risposta(m, 200, "OK")]

    on_send["MESSAGE"] = on_msg
    ok, _, code = asyncio.run(sip.send_message("sip:55001@impianto.example", "OPEN_2F"))
    assert ok is True and code == 200
    msgs = [m for m in inviati if m.startswith("MESSAGE ")]
    assert "Authorization: Digest" in msgs[1] and "Proxy-Authorization:" not in msgs[1]
    assert sip._proxy_challenge == 'Digest realm="proxy", nonce="p0"'


def test_answer_fits_checks_reenabled_lines_and_transport_changes():
    """_answer_fits must reject re-INVITEs that re-enable a refused line,
    switch RTP/AVP <-> RTP/SAVP, or change video payload type."""
    ans_no_vid = "v=0\r\nm=audio 4000 RTP/AVP 0\r\nm=video 0 RTP/AVP 96\r\n"
    offer_with_vid = sip.parse_sdp("v=0\r\nc=IN IP4 10.0.0.5\r\nm=audio 4000 RTP/AVP 0\r\nm=video 4002 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n")
    assert not sip._answer_fits(ans_no_vid, offer_with_vid)

    ans_plain = "v=0\r\nm=audio 4000 RTP/AVP 0\r\nm=video 4002 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
    offer_pt97 = sip.parse_sdp("v=0\r\nc=IN IP4 10.0.0.5\r\nm=audio 4000 RTP/AVP 0\r\nm=video 4002 RTP/AVP 97\r\na=rtpmap:97 H264/90000\r\n")
    assert not sip._answer_fits(ans_plain, offer_pt97)
    offer_savp = sip.parse_sdp("v=0\r\nc=IN IP4 10.0.0.5\r\nm=audio 4000 RTP/SAVP 0\r\na=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\r\nm=video 4002 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n")
    assert not sip._answer_fits(ans_plain, offer_savp)


async def _noop_async(*_a, **_kw):
    pass


def test_incoming_183_and_200_echo_record_route_and_cloud_contact_instance(rete, monkeypatch):
    """RFC 3261 §12.1.1: 183 and 200 OK must copy all Record-Route headers from
    the incoming INVITE verbatim in order (and on cloud TLS include +sip.instance
    on Contact) so the remote panel/Flexisip can route ACK and BYE back to HA."""
    inviati, _, _ = rete
    monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", False)
    monkeypatch.setattr(sip.media, "setup_media", _noop_async)
    monkeypatch.setattr(sip.media, "stop_media", _noop_async)
    monkeypatch.setattr(sip.media, "enable_tx", lambda: None)
    monkeypatch.setattr(sip.media, "audio_proto", None)
    monkeypatch.setattr(sip.media, "video_proto", None)

    rr1 = "<sips:63.0.0.1:7042;lr>"
    rr2 = "<sip:127.0.0.1:5060;lr>"
    sdp_offer = "v=0\r\no=- 1 1 IN IP4 63.0.0.1\r\ns=T\r\nc=IN IP4 63.0.0.1\r\nt=0 0\r\nm=audio 4000 RTP/AVP 0\r\n"
    inv = (
        f"INVITE sip:id@192.0.2.1:5070;transport=tls SIP/2.0\r\n"
        f"Via: SIP/2.0/TLS 63.0.0.1:7042;branch=z9hG4bK-rr1\r\n"
        f"Record-Route: {rr1}\r\n"
        f"Record-Route: {rr2}\r\n"
        f"From: <sip:55001@127.0.0.1>;tag=ft1\r\n"
        f"To: <sip:60000@127.0.0.1>\r\n"
        f"Call-ID: cid-rr-cloud\r\n"
        f"CSeq: 20 INVITE\r\n"
        f"Contact: <sip:60002@127.0.0.1:6095>\r\n"
        f"Content-Type: application/sdp\r\n"
        f"Content-Length: {len(sdp_offer)}\r\n\r\n{sdp_offer}"
    )

    async def scenario():
        await sip.handle_incoming_invite(inv)
        r183 = next(m for m in inviati if m.startswith("SIP/2.0 183"))
        assert f"Record-Route: {rr1}\r\nRecord-Route: {rr2}\r\n" in r183
        assert ';+sip.instance="<urn:uuid:' in r183

        ok, _ = await sip.do_answer_incoming()
        assert ok is True
        r200 = next(m for m in inviati if m.startswith("SIP/2.0 200"))
        assert f"Record-Route: {rr1}\r\nRecord-Route: {rr2}\r\n" in r200
        assert ';+sip.instance="<urn:uuid:' in r200
        sip._clear_call_state()
        sip._set_in_call(False)

    asyncio.run(scenario())


def test_dead_call_media_watchdog_hangs_up_when_rtp_stops(monkeypatch):
    """When an active cloud call has received RTP and then goes completely silent
    for CALL_MEDIA_GAP_S (lost remote BYE), _watch_call_media closes the dead call.
    On local UDP the watchdog stays disabled."""
    monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", False)
    monkeypatch.setattr(sip, "CALL_MEDIA_POLL_S", 0.01)
    monkeypatch.setattr(sip, "CALL_MEDIA_GAP_S", 0.03)
    hung_up = []

    async def fake_hangup():
        hung_up.append(True)
        sip._set_in_call(False)

    monkeypatch.setattr(sip, "do_hangup", fake_hangup)
    sip._set_in_call(True)
    sip.call_state["call_id"] = "cid-dead-watch"

    # Zero packets arrived yet: watchdog must NOT fire.
    monkeypatch.setattr(sip, "_rx_packets", lambda: 0)

    async def run_zero():
        task = asyncio.create_task(sip._watch_call_media("cid-dead-watch"))
        await asyncio.sleep(0.05)
        task.cancel()
        await task

    asyncio.run(run_zero())
    assert hung_up == []

    # Packets flowed (count=42) and then stopped completely -> fires do_hangup().
    monkeypatch.setattr(sip, "_rx_packets", lambda: 42)
    asyncio.run(asyncio.wait_for(sip._watch_call_media("cid-dead-watch"), timeout=0.5))
    assert hung_up == [True]

    # Local UDP: neither _start_call_media_watchdog nor _watch_call_media runs.
    hung_up.clear()
    monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", True)
    sip._set_in_call(True)
    sip.call_state["call_id"] = "cid-udp-watch"

    async def run_udp():
        sip._start_call_media_watchdog("cid-udp-watch")
        assert sip._call_media_task is None
        await sip._watch_call_media("cid-udp-watch")

    asyncio.run(run_udp())
    assert hung_up == []
    sip._set_in_call(False)


def test_same_panel_invite_preempts_dead_in_call_instead_of_486(rete, monkeypatch):
    """A new INVITE from the same panel while active-call RTP has been dead for
    >= DEAD_CALL_PREEMPT_S tears down the zombie dialog and accepts the new ring;
    live media or a different panel still gets 486 Busy Here."""
    inviati, _, _ = rete
    eventi = []

    async def _cap_broadcast(t, msg):
        eventi.append((t, msg))

    monkeypatch.setattr(sip, "broadcast", _cap_broadcast)
    monkeypatch.setattr(sip.media, "setup_media", _noop_async)
    monkeypatch.setattr(sip.media, "stop_media", _noop_async)

    def mk_inv(caller: str, cid: str) -> str:
        return (
            f"INVITE sip:id@192.0.2.1:5070;transport=tls SIP/2.0\r\n"
            f"Via: SIP/2.0/TLS 63.0.0.1:7042;branch=z9hG4bK-{cid}\r\n"
            f"From: <sip:{caller}@127.0.0.1>;tag=t-{cid}\r\n"
            f"To: <sip:60000@127.0.0.1>\r\n"
            f"Call-ID: {cid}\r\n"
            f"CSeq: 20 INVITE\r\n"
            f"Content-Length: 0\r\n\r\n"
        )

    async def scenario():
        # Case 1: Active media flowing (0.05 s ago) -> 486 Busy Here.
        sip._set_in_call(True)
        sip.call_state.update(call_id="live-1", original_target="sip:55001@127.0.0.1")
        monkeypatch.setattr(sip.media, "last_rx_age", lambda: 0.05)
        await sip.handle_incoming_invite(mk_inv("55001", "echo-1"))
        assert any("486 Busy Here" in m and "echo-1" in m for m in inviati)

        # Case 2: Dead media (2.0 s), but DIFFERENT panel (55002) -> 486 Busy Here.
        monkeypatch.setattr(sip.media, "last_rx_age", lambda: 2.0)
        await sip.handle_incoming_invite(mk_inv("55002", "other-1"))
        assert any("486 Busy Here" in m and "other-1" in m for m in inviati)

        # Case 3: Local UDP with dead media from SAME panel still gets 486 Busy Here.
        monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", True)
        await sip.handle_incoming_invite(mk_inv("55001", "udp-same-1"))
        assert any("486 Busy Here" in m and "udp-same-1" in m for m in inviati)
        assert sip.in_call and sip.call_state["call_id"] == "live-1"
        assert not sip.ringing()

        # Case 4: Cloud with dead media (2.0 s), SAME panel (55001) -> preempt zombie & accept ring!
        monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", False)
        await sip.handle_incoming_invite(mk_inv("55001", "ring-2"))
        assert not any("486 Busy Here" in m and "ring-2" in m for m in inviati)
        assert any("180 Ringing" in m and "ring-2" in m for m in inviati)
        assert ("call_ended", "Chiamata terminata (nessun media)") in eventi
        assert sip.ringing("ring-2")
        sip._close_ring()

    asyncio.run(scenario())


def test_cloud_outgoing_invite_and_message_preauthenticate_only_on_cloud(rete, monkeypatch):
    """On cloud TLS with a cached _proxy_challenge, outgoing INVITE and MESSAGE
    pre-authenticate on attempt 1 (saving a 407 RTT) while still retrying if the
    nonce is stale. Local UDP stays unauthenticated on attempt 1."""
    inviati, on_send, _ = rete
    monkeypatch.setattr(sip, "registered", True)
    monkeypatch.setattr(sip.media, "setup_media", _noop_async)
    monkeypatch.setattr(sip.media, "stop_media", _noop_async)
    monkeypatch.setattr(sip, "send_keyframe_request", _noop_async)
    cached = 'Digest realm="cloud.example", nonce="n1"'

    # Cloud TLS: MESSAGE pre-authenticates on attempt 1.
    monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", False)
    monkeypatch.setattr(sip, "_proxy_challenge", cached)
    on_send["MESSAGE"] = lambda m: [_risposta(m, 200, "OK")]
    ok, _, code = asyncio.run(sip.send_message("sip:55001@cloud.example", "OPEN_2F"))
    assert ok and code == 200
    sent_msgs = [m for m in inviati if m.startswith("MESSAGE ")]
    assert len(sent_msgs) == 1 and "Proxy-Authorization: Digest" in sent_msgs[0]

    # Cloud TLS: INVITE pre-authenticates on attempt 1 and still retries on stale 407.
    inviati.clear()
    calls = {"n": 0}

    def on_inv(m):
        calls["n"] += 1
        if calls["n"] == 1:
            hdr = dict(line.split(": ", 1) for line in m.split("\r\n\r\n")[0].split("\r\n")[1:] if ": " in line)
            return [(f"SIP/2.0 407 Proxy Authentication Required\r\nVia: {hdr['Via']}\r\n"
                     f"From: {hdr['From']}\r\nTo: {hdr['To']};tag=p407\r\n"
                     f"Call-ID: {hdr['Call-ID']}\r\nCSeq: {hdr['CSeq']}\r\n"
                     f'Proxy-Authenticate: Digest realm="cloud.example", nonce="n2"\r\n'
                     f"Content-Length: 0\r\n\r\n")]
        return [_risposta(m, 200, "OK")]

    on_send["INVITE"] = on_inv
    ok, _ = asyncio.run(sip.do_call("sip:55001@cloud.example"))
    assert ok is True
    invs = [m for m in inviati if m.startswith("INVITE ")]
    assert len(invs) == 2
    assert 'nonce="n1"' in invs[0] and 'nonce="n2"' in invs[1]
    sip._clear_call_state()
    sip._set_in_call(False)

    # Local UDP: never pre-authenticates attempt 1 even if _proxy_challenge is set.
    inviati.clear()
    monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", True)
    monkeypatch.setattr(sip, "_proxy_challenge", cached)
    on_send["MESSAGE"] = lambda m: [_risposta(m, 200, "OK")]
    ok, _, _ = asyncio.run(sip.send_message("sip:55001@192.168.1.2", "OPEN_2F"))
    assert ok is True
    udp_msgs = [m for m in inviati if m.startswith("MESSAGE ")]
    assert len(udp_msgs) == 1 and "Proxy-Authorization:" not in udp_msgs[0]


def test_watchdog_does_not_cancel_its_own_do_hangup_and_clears_dialog_state(rete, monkeypatch):
    """When _watch_call_media runs inside _call_media_task and calls the REAL
    do_hangup(), _cancel_call_media_watchdog() must not self-cancel the running
    task before media.stop_media() and BYE complete. Also verifies do_hangup()
    clears call_state in finally even if cancelled mid-BYE."""
    inviati, on_send, _ = rete
    monkeypatch.setattr(sip, "CALL_MEDIA_POLL_S", 0.01)
    monkeypatch.setattr(sip, "CALL_MEDIA_GAP_S", 0.02)
    monkeypatch.setattr(sip, "_rx_packets", lambda: 10)
    media_stopped = []

    async def slow_stop_media():
        await asyncio.sleep(0.02)
        media_stopped.append(True)

    monkeypatch.setattr(sip.media, "stop_media", slow_stop_media)
    on_send["BYE"] = lambda m: [_risposta(m, 200, "OK")]

    async def scenario():
        sip._set_in_call(True)
        sip.call_state.update(
            call_id="cid-self-hangup",
            from_tag="ft1",
            to_tag="tt1",
            original_target="sip:55001@127.0.0.1",
            remote_contact="sip:60002@127.0.0.1:6095",
        )
        sip._start_call_media_watchdog("cid-self-hangup")
        task = sip._call_media_task
        assert task is not None
        await asyncio.wait_for(task, timeout=1.0)
        assert media_stopped == [True]
        assert any(m.startswith("BYE ") and "cid-self-hangup" in m for m in inviati)
        assert sip.call_state["call_id"] is None and not sip.in_call

        # Also verify cancellation mid-BYE still cleans up call_state if owned.
        async def cancel_bye(*_a, **_kw):
            raise asyncio.CancelledError

        monkeypatch.setattr(sip, "_send_authenticated_bye", cancel_bye)
        sip._set_in_call(True)
        sip.call_state.update(call_id="cid-cancel-bye", original_target="sip:55001@127.0.0.1")
        with pytest.raises(asyncio.CancelledError):
            await sip.do_hangup()
        assert sip.call_state["call_id"] is None

    asyncio.run(scenario())


def test_cloud_first_media_timeout_closes_silent_call_but_local_udp_does_not(monkeypatch):
    """A confirmed cloud call with negotiated RX media that never receives its
    first RTP packet closes at CALL_FIRST_MEDIA_TIMEOUT_S; local UDP and
    inactive/recvonly remote SDP are untouched."""
    monkeypatch.setattr(sip, "CALL_MEDIA_POLL_S", 0.01)
    monkeypatch.setattr(sip, "CALL_FIRST_MEDIA_TIMEOUT_S", 0.03)
    monkeypatch.setattr(sip, "_rx_packets", lambda: 0)
    hung_up = []

    async def fake_hangup():
        hung_up.append(True)
        sip._set_in_call(False)

    monkeypatch.setattr(sip, "do_hangup", fake_hangup)

    assert sip._has_negotiated_rx_media(None) is False
    assert sip._has_negotiated_rx_media({"audio": {"port": 4000, "dir": "inactive"}}) is False
    assert sip._has_negotiated_rx_media({"audio": {"port": 4000, "dir": "recvonly"}}) is False
    assert sip._has_negotiated_rx_media({
        "audio": {"port": 4000, "dir": "recvonly"},
        "video": {"port": 5000, "dir": "sendrecv", "refused": True},
    }) is False
    assert sip._has_negotiated_rx_media({"video": {"port": 5000, "dir": "sendonly"}}) is True

    async def run_case(use_udp: bool, sdp: dict):
        hung_up.clear()
        monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", use_udp)
        sip._set_in_call(True)
        sip.call_state["call_id"] = "cid-first-media"
        sip.call_state["remote_sdp"] = sdp
        task = asyncio.create_task(sip._watch_call_media("cid-first-media"))
        await asyncio.sleep(0.08)
        if not task.done():
            task.cancel()
        await task
        return list(hung_up)

    rx_sdp = {"audio": {"port": 4000, "dir": "sendrecv"}}
    refused_video_sdp = {
        "audio": {"port": 4000, "dir": "recvonly"},
        "video": {"port": 5000, "dir": "sendrecv", "refused": True},
    }
    assert asyncio.run(run_case(use_udp=True, sdp=rx_sdp)) == []
    assert asyncio.run(run_case(use_udp=False, sdp={"audio": {"port": 4000, "dir": "inactive"}})) == []
    assert asyncio.run(run_case(use_udp=False, sdp=refused_video_sdp)) == []
    assert asyncio.run(run_case(use_udp=False, sdp=rx_sdp)) == [True]
    monkeypatch.setitem(sip.call_state, "incoming", True)
    assert asyncio.run(run_case(use_udp=False, sdp=None)) == [True]
    assert asyncio.run(run_case(use_udp=True, sdp=None)) == []


def test_cloud_tls_send_enforces_write_deadline_and_recovers_only_failed_writer(monkeypatch):
    """A wedged cloud TLS drain or lock wait must time out within
    TLS_WRITE_TIMEOUT_S, close only the failed writer instance, wake pending
    response queues, and schedule coalesced reconnect without hanging."""
    monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", False)
    monkeypatch.setattr(sip, "TLS_WRITE_TIMEOUT_S", 0.05)

    class StalledWriter:
        def __init__(self):
            self.closed = False
            self.written = []

        def write(self, data):
            self.written.append(data)

        async def drain(self):
            await asyncio.sleep(5.0)

        def close(self):
            self.closed = True

    reconnects = []

    def fake_reconnect_started():
        reconnects.append(True)
        return asyncio.create_task(asyncio.sleep(0))

    monkeypatch.setattr(sip, "_reconnect_started", fake_reconnect_started)

    async def scenario():
        monkeypatch.setattr(sip, "lock", asyncio.Lock())
        w1 = StalledWriter()
        monkeypatch.setattr(sip, "writer", w1)
        sip._set_registered(True)
        q = asyncio.Queue()
        sip.pending_responses["cid-wait"] = q

        with pytest.raises(TimeoutError):
            await sip.send("OPTIONS sip:x SIP/2.0\r\n\r\n")

        assert w1.closed is True
        assert sip.registered is False
        assert reconnects == [True]
        assert q.get_nowait() is sip._CANCEL
        sip.pending_responses.pop("cid-wait", None)

        # _send_request transaction timeout caps the TLS write deadline cleanly.
        w_tx = StalledWriter()
        monkeypatch.setattr(sip, "writer", w_tx)
        monkeypatch.setattr(sip, "TLS_WRITE_TIMEOUT_S", 5.0)
        with pytest.raises(TimeoutError):
            await sip._send_request(
                "OPTIONS sip:x SIP/2.0\r\nCall-ID: cid-tx\r\nCSeq: 1 OPTIONS\r\n\r\n",
                "cid-tx",
                timeout=0.05,
            )
        assert w_tx.closed is True

        # Stale writer failure must NOT close a newer writer already installed.
        w2 = StalledWriter()
        monkeypatch.setattr(sip, "writer", w2)
        sip._fail_tls_writer(w1)
        assert w2.closed is False

        # Missing writer raises ConnectionError cleanly.
        monkeypatch.setattr(sip, "writer", None)
        with pytest.raises(ConnectionError):
            await sip.send("OPTIONS sip:x SIP/2.0\r\n\r\n")

    asyncio.run(scenario())


def test_cloud_preauth_door_drain_timeout_returns_unconfirmed_and_no_queued_migration(monkeypatch):
    """H1 + M5:
    1) A pre-authenticated cloud gate MESSAGE whose bytes were written before
       drain() times out must return DOOR_UNCONFIRMED with may_retry=False so
       the hub never sends a duplicate door-open command.
    2) A write queued behind lock contention on a failed writer must NOT
       migrate onto a healthy replacement writer installed before lock release,
       nor close that healthy replacement."""
    from custom_components.vimar_intercom import hub as hub_mod

    monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", False)
    monkeypatch.setattr(sip, "TLS_WRITE_TIMEOUT_S", 0.05)

    class FakeWriter:
        def __init__(self, stall: bool):
            self.stall = stall
            self.closed = False
            self.written: list[bytes] = []

        def is_closing(self):
            return self.closed

        def write(self, data: bytes):
            self.written.append(data)

        async def drain(self):
            if self.stall:
                await asyncio.sleep(5.0)

        def close(self):
            self.closed = True

    monkeypatch.setattr(sip, "_reconnect_started", lambda: asyncio.create_task(asyncio.sleep(0)))

    async def scenario():
        # Part 1 (H1): pre-authenticated door MESSAGE written, drain stalls.
        monkeypatch.setattr(sip, "lock", asyncio.Lock())
        w_stall = FakeWriter(stall=True)
        monkeypatch.setattr(sip, "writer", w_stall)
        sip._set_registered(True)
        monkeypatch.setattr(
            sip, "_proxy_challenge",
            'Digest realm="vimar.test", nonce="n-preauth", qop="auth"',
        )
        ok, result, code, may_retry = await hub_mod.VimarIntercomHub._door_message(
            "sip:55001@vimar.test", "OPEN_DOOR"
        )
        assert len(w_stall.written) == 1
        assert b"Proxy-Authorization:" in w_stall.written[0]
        assert ok is False
        assert result == hub_mod.DOOR_UNCONFIRMED
        assert code is None
        assert may_retry is False
        assert w_stall.closed is True

        # Part 2 (M5): queued write bound to w_old must NOT write to or close w_new.
        monkeypatch.setattr(sip, "lock", asyncio.Lock())
        w_old = FakeWriter(stall=False)
        w_new = FakeWriter(stall=False)
        monkeypatch.setattr(sip, "writer", w_old)
        await sip.lock.acquire()
        queued = asyncio.create_task(sip.send("MESSAGE sip:x SIP/2.0\r\n\r\n"))
        await asyncio.sleep(0.01)  # queued is now waiting on lock.acquire() with initial_writer=w_old
        monkeypatch.setattr(sip, "writer", w_new)
        sip.lock.release()
        with pytest.raises(sip.TLSWriteNotSentError):
            await queued
        assert w_old.written == []
        assert w_new.written == []
        assert w_new.closed is False

    asyncio.run(scenario())


def test_do_answer_incoming_tracks_answering_state_and_captures_early_ack_sdp(monkeypatch):
    """H3: While send(200 OK) is suspended after _close_ring(), sip.answering()
    stays True (keeping hub.call_coming/call_active and HomeKit's 180-ring
    placeholder watcher alive), and an early delayed-offer ACK carrying SDP is
    captured and applied as soon as 200 OK finishes."""
    monkeypatch.setattr(sip.R, "USE_LOCAL_UDP", False)
    send_entered = asyncio.Event()
    release_send = asyncio.Event()
    setup_calls = []

    async def fake_send(msg):
        if msg.startswith("SIP/2.0 200 OK"):
            send_entered.set()
            await release_send.wait()

    async def fake_setup_media(remote, *_a):
        setup_calls.append(remote)

    async def fake_broadcast(*_a):
        pass

    async def fake_kf():
        pass

    monkeypatch.setattr(sip, "send", fake_send)
    monkeypatch.setattr(sip.media, "setup_media", fake_setup_media)
    monkeypatch.setattr(sip, "broadcast", fake_broadcast)
    monkeypatch.setattr(sip, "send_keyframe_request", fake_kf)

    ack_sdp = (
        "v=0\r\no=- 1 1 IN IP4 192.0.2.10\r\ns=panel\r\nc=IN IP4 192.0.2.10\r\nt=0 0\r\n"
        "m=audio 4000 RTP/AVP 0\r\na=rtpmap:0 PCMU/8000\r\na=sendrecv\r\n"
        "m=video 4002 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\na=sendrecv\r\n"
    )
    ack_msg = (
        "ACK sip:u@192.0.2.1:5070 SIP/2.0\r\n"
        "Via: SIP/2.0/TLS 192.0.2.10:5061;branch=z9hG4bKack1\r\n"
        "From: <sip:55001@vimar.test>;tag=caller1\r\n"
        "To: <sip:u@vimar.test>;tag=mytag1\r\n"
        "Call-ID: cid-offerless-180\r\n"
        "CSeq: 1 ACK\r\n"
        "Content-Type: application/sdp\r\n"
        f"Content-Length: {len(ack_sdp)}\r\n\r\n{ack_sdp}"
    )

    async def scenario():
        sip.pending_incoming.update({
            "active": True,
            "early": False,
            "cid": "cid-offerless-180",
            "via_block": "Via: SIP/2.0/TLS 192.0.2.10:5061;branch=z9hG4bKinv1\r\n",
            "from_hdr": "<sip:55001@vimar.test>;tag=caller1",
            "to_hdr": "<sip:u@vimar.test>",
            "cseq": "1 INVITE",
            "my_tag": "mytag1",
            "caller_uri": "sip:55001@vimar.test",
            "caller_tag": "caller1",
            "contact": "sip:55001@192.0.2.10:5061",
            "route_set": [],
            "body": "",
            "sdp": None,
            "resp": "SIP/2.0 180 Ringing\r\n",
            "cancelled": False,
            "cancelled_elsewhere": False,
        })
        ans_task = asyncio.create_task(sip.do_answer_incoming())
        await send_entered.wait()
        # Transient window: ringing=False, in_call=False, answering=True!
        assert sip.ringing() is False
        assert sip.in_call is False
        assert sip.answering("cid-offerless-180") is True

        # Early delayed-offer ACK arrives before send(200 OK) completes.
        await sip._process_request(ack_msg, lambda coro, _name: asyncio.create_task(coro))
        release_send.set()
        ok, _ = await ans_task
        assert ok is True
        assert sip.answering() is False
        assert sip.in_call is True
        assert len(setup_calls) == 1
        assert setup_calls[0]["audio"]["port"] == 4000
        assert setup_calls[0]["video"]["port"] == 4002

    asyncio.run(scenario())


@pytest.mark.parametrize("peer_ends", [False, True])
def test_answer_owns_dialog_during_200_write(rete, monkeypatch, peer_ends):
    """Competing INVITEs cannot steal the pending offer or hide a crossed BYE."""
    incoming = (
        "INVITE sip:unit@example.invalid SIP/2.0\r\n"
        "Via: SIP/2.0/TLS example.invalid;branch=z9hG4bK-test\r\n"
        "From: <sip:visitor@example.invalid>;tag=test\r\nTo: <sip:unit@example.invalid>\r\n"
        "Call-ID: first\r\nCSeq: 1 INVITE\r\nContent-Length: 0\r\n\r\n"
    )
    entered, release = asyncio.Event(), asyncio.Event()
    messages = []

    async def send(msg):
        messages.append(msg)
        if msg.startswith("SIP/2.0 200") and "CSeq: 1 INVITE" in msg:
            entered.set()
            await release.wait()

    monkeypatch.setattr(sip, "send", send)

    async def scenario():
        await sip.handle_incoming_invite(incoming)
        answer = asyncio.create_task(sip.do_answer_incoming())
        await asyncio.wait_for(entered.wait(), 1)
        await sip.handle_incoming_invite(incoming.replace("first", "second"))
        assert messages[-1].startswith("SIP/2.0 486")
        assert sip.pending_incoming["cid"] == "first"
        assert not (await asyncio.wait_for(sip.do_call(), 0.1))[0]
        if peer_ends:
            await sip.handle_incoming_bye(incoming.replace("INVITE", "BYE"))
            assert messages[-1].startswith("SIP/2.0 200")
        release.set()
        assert (await answer)[0] is not peer_ends
        assert sip.in_call is not peer_ends
        assert not sip.answering()

    asyncio.run(scenario())


def test_rr_block_skips_entries_with_bare_cr_or_lf():
    """Record-Route entries containing bare CR or LF must be skipped so a
    malformed peer header cannot inject arbitrary SIP headers into our reply."""
    routes = [
        "<sip:hop1.example.invalid;lr>",
        "<sip:bad-lf.example.invalid;lr>\nX-Injected: evil",
        "<sip:bad-cr.example.invalid;lr>\rX-Injected: evil",
        "<sip:hop2.example.invalid;lr>",
    ]
    block = sip._rr_block(routes)
    assert block == (
        "Record-Route: <sip:hop1.example.invalid;lr>\r\n"
        "Record-Route: <sip:hop2.example.invalid;lr>\r\n"
    )
    assert "X-Injected" not in block
    assert sip._rr_block([]) == ""
    assert sip._rr_block(None) == ""
