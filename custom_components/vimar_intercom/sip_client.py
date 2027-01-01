"""Vimar Intercom — SIP signaling: transport, auth, operations."""

import asyncio
import contextlib
import contextvars
import logging
import os
import re
import secrets
import socket
import ssl
import string
import time

from . import const as C
from . import log_redact, model_detect, validate
from . import media_handler as media
from . import perf_trace as trace
from . import plant_state as S
from . import runtime as R
from . import sdp as SDP
from . import sip_message as SM
from .inventory import DeviceInventory, _after_name
from .sdp import _answer_fits, _loggable, build_sdp, parse_sdp
from .sip_message import (
    _angle_uri,
    _call_id,
    _challenge_params,
    _clen,
    _contact_uri,
    _host_of,
    _make_auth,
    _parse,
    _reasons,
    _split_contacts,
    _split_stream,
    _tag,
    _via_block,
)

_LOGGER = logging.getLogger(__name__)

# ─── Broadcast callback (set by hub) ────────────────────────────────
_broadcast = None


def init(broadcast_fn):
    global _broadcast
    _broadcast = broadcast_fn


RING_MAX_S = 90    # squillo senza CANCEL (UDP perso, PBX riavviato): chiuso dopo 90 s
# A panel that gives up an unanswered ring stops its preview, but on local UDP
# it sends no CANCEL (#60): no RTP for this long ends the ring. Local UDP only:
# seen on the 40507, and the cloud relay sends CANCEL and may have preview gaps.
RING_MEDIA_GAP_S = 3.0
RING_MEDIA_POLL_S = 0.5

_suppress_broadcast = False


@contextlib.contextmanager
def silenced():
    """Niente broadcast finché dura (cambio targa: il BYE non è una fine chiamata)."""
    global _suppress_broadcast
    _suppress_broadcast = True
    try:
        yield
    finally:  # anche se annullato: altrimenti SIP resterebbe muto
        _suppress_broadcast = False

async def broadcast(msg_type, msg):
    if _suppress_broadcast:
        _LOGGER.debug("Broadcast suppressed: %s %s", msg_type, msg)
        return
    if _broadcast:
        await _broadcast(msg_type, msg)


# ─── State ──────────────────────────────────────────────────────────
reader = None
writer = None
lock = None
_udp_sock = None     # UDP socket (local mode)
_udp_target = None   # (host, port) target for UDP sendto
registered = False
# The plant's devices seen on the SIP channel (see inventory.py).
DEVICES = DeviceInventory()
in_call = False
calling = False
cseq_counter = 0
local_tag = None
MY_IP = None

# State change callback — hub sets this to notify entities
_state_change_callback = None

call_state = {
    "call_id": None, "from_tag": None, "to_tag": None,
    "remote_contact": None, "remote_sdp": None, "original_target": None,
    "route_set": None,   # Record-Route del dialogo, già nell'ordine per il nostro Route
    "local_sdp": None,   # il nostro SDP: riusato nel 200 a un re-INVITE
    "silence_limit": None,  # s di silenzio verso la targa (solo "Vedi esterno"); None = senza limite
    "incoming": None,    # True = incoming ring answered, False = outgoing call (SPS/PPS key)
    "info_unsupported": False,  # peer answered 405/501 to INFO picture_fast_update in this dialog
}

# Call-ID of the last call that plays a video message (#55): a ring ends it.
playback_cid: str | None = None

pending_responses: dict[str, asyncio.Queue] = {}
_CANCEL = object()   # messo nella coda di do_call da do_hangup: annulla l'INVITE
incoming_requests: asyncio.Queue = None


def set_state_callback(cb):
    """Set callback that fires on registered/in_call changes."""
    global _state_change_callback
    _state_change_callback = cb


def _notify_state_change():
    """Notify hub that SIP state changed."""
    if _state_change_callback:
        try:
            _state_change_callback()
        except Exception:
            _LOGGER.exception("State change callback error")


def _set_registered(val: bool):
    global registered
    if registered != val:
        registered = val
        _notify_state_change()


def _set_in_call(val: bool):
    global in_call
    if in_call != val:
        in_call = val
        _notify_state_change()


def _set_calling(val: bool):
    global calling
    if calling != val:
        calling = val
        _notify_state_change()


def get_local_ip():
    """Detect local IP by routing toward the SIP target."""
    target = (R.LOCAL_PROXY, C.LOCAL_SIP_PORT) if R.USE_LOCAL_UDP else (R.SIP_PROXY, C.SIP_PORT)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(target)
        ip = s.getsockname()[0]
        _LOGGER.info("Detected local IP: %s (via %s)", ip, target[0])
        return ip
    except Exception:
        _LOGGER.warning("IP detection failed, using 0.0.0.0")
        return "0.0.0.0"
    finally:
        s.close()


# ─── Transport helpers ───────────────────────────────────────────────

def _transport():
    return "UDP" if R.USE_LOCAL_UDP else "TLS"


def _my_port():
    """La porta su cui ascoltiamo **davvero**.

    connect() ripiega su una porta effimera quando LOCAL_UDP_PORT e' occupata.
    Fino alla 1.0.5 questa funzione restituiva comunque la porta configurata, e
    quel valore finiva in Via, nel Contact della REGISTER e in _simple_contact():
    la registrazione riusciva lo stesso (le risposte tornano al source port) ma
    l'INVITE in arrivo veniva instradato verso una porta dove non ascolta
    nessuno. Campanello muto, nessun errore, nessun log.
    """
    if not R.USE_LOCAL_UDP:
        return 5070
    if _udp_sock is not None:
        try:
            return int(_udp_sock.getsockname()[1])
        except OSError:
            pass
    return R.LOCAL_UDP_PORT


def _via_line(branch):
    return (f"Via: SIP/2.0/{_transport()} {MY_IP}:{_my_port()};"
            f"branch={branch};rport\r\n")


def _contact_hdr():
    """Return the full Contact header value (no 'Contact:' prefix).

    No push parameters (app-id, pn-tok, ...): HA gets its calls on its own SIP
    connection; a push profile would need a phone's FCM token, which HA has not."""
    uri = f"sip:{R.SIP_USER}@{MY_IP}:{_my_port()}"
    if not R.USE_LOCAL_UDP:
        uri += ";transport=tls"
    return f'<{uri}>;+sip.instance="<urn:uuid:{R.DEVICE_UUID}>";expires=3600'


def _route_line():
    """Route verso il proxy cloud per le richieste FUORI dialogo (REGISTER, INVITE,
    MESSAGE, OPTIONS). Per quelle nel dialogo vale `_dialog_target()`."""
    if R.USE_LOCAL_UDP:
        return ""
    return f"Route: <sip:{R.SIP_PROXY};transport=tls;lr>\r\n"


def _route_set(hdrs: dict, reverse: bool = False) -> list[str]:
    """I Record-Route di un messaggio, uno per URI. `reverse`: siamo il chiamante
    (UAC) e il route set è quello del 2xx letto al contrario (RFC 3261 §12.1.2)."""
    rs = [p.strip() for v in hdrs.get("_rr_all", []) for p in v.split(",") if p.strip()]
    return rs[::-1] if reverse else rs


def _dialog_target(contact: str | None, aor: str | None, route_set: list[str] | None) -> tuple[str, str]:
    """(Request-URI, riga Route) di una richiesta nel dialogo: ACK del 2xx, INFO, BYE.

    RFC 3261 §12.2.1.1: Request-URI = Contact del peer (remote target), Route =
    route set, cioè i Record-Route che il proxy ha messo nel 2xx (o nell'INVITE
    ricevuto). Fino alla 1.0.10 il Route era sempre quello fisso del proxy e il
    Request-URI il Contact: sul cloud Vimar il Contact è quello interno del
    proxy (sip:60002@127.0.0.1:6095) e Flexisip, senza il suo Record-Route,
    scartava INFO e BYE senza rispondere: keyframe mai richiesti, «Riaggancia»
    che aspettava il BYE della targa.

    Senza Record-Route: in locale il Contact della targa è raggiungibile e non
    serve Route; sul cloud si instrada per AOR dal proxy fisso, come l'INVITE
    (un 127.0.0.1 nel Request-URI non porta da nessuna parte).
    """
    if route_set:
        return contact or aor, f"Route: {', '.join(route_set)}\r\n"
    if R.USE_LOCAL_UDP:
        return contact or aor, ""
    return aor or contact, _route_line()


_DIALOG_METHODS = ("ACK", "BYE", "CANCEL", "INFO", "UPDATE")


def _dump(msg: str) -> str:
    """Messaggio SIP intero per il log di debug: credenziali oscurate, corpo tagliato."""
    head, _, body = msg.partition("\r\n\r\n")
    text = log_redact.redact(head.replace("\r\n", "\n"))
    if body:
        # Redact the full body BEFORE slicing to 200 chars so a secret/token
        # straddling byte 200 never leaks its prefix into debug logs.
        redacted = log_redact.redact(body)
        text += "\n\n" + redacted[:200] + ("…" if len(redacted) > 200 else "")
    return text


def _log_full(direction: str, msg: str) -> None:
    """Al livello DEBUG, tutto il messaggio se è una risposta o una richiesta nel
    dialogo (in entrambe le direzioni): sono quelle che sul campo non si riesce
    a diagnosticare dalla prima riga."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return
    kind, hdrs, *_ = _parse(msg)
    if isinstance(kind, int) or kind in _DIALOG_METHODS or ";tag=" in hdrs.get("to", ""):
        _LOGGER.debug("[SIP %s]\n%s", direction, _dump(msg))


def _simple_contact():
    """Contact URI for out-of-dialog requests (MESSAGE) and local UDP."""
    port = _my_port()
    if R.USE_LOCAL_UDP:
        return f"<sip:{R.SIP_USER}@{MY_IP}:{port}>"
    return f"<sip:{R.SIP_USER}@{MY_IP}:{port};transport=tls>"


def _dialog_contact():
    """Contact header value for dialog-forming messages (INVITE, 183, 180, 200 OK).

    On cloud TLS, include ``+sip.instance`` (matching REGISTER and outgoing
    INVITE) so Flexisip can match our registered outbound/GRUU binding when
    routing in-dialog ACK/BYE back to us. On local UDP, return bare Contact.
    """
    base = _simple_contact()
    if R.USE_LOCAL_UDP:
        return base
    return f'{base};+sip.instance="<urn:uuid:{R.DEVICE_UUID}>"'


def _rr_block(route_set: list[str] | None) -> str:
    """RFC 3261 §12.1.1: copy all Record-Route headers from an incoming INVITE
    verbatim in exact order into dialog-forming 18x/2xx responses.

    Without Record-Route in 183/200 OK, Vimar's cloud 40517 (Linphonec behind
    127.0.0.1:6095) gets an empty route set and cannot route ACK or BYE back
    through Flexisip to HA: when the panel ends an answered ring, HA never sees
    BYE, stays stuck in in_call=True, and rejects follow-up rings with 486 Busy
    Here. Empty on local UDP where incoming INVITEs carry no Record-Route.
    """
    if not route_set:
        return ""
    return "".join(
        f"Record-Route: {rr}\r\n" for rr in route_set
        if "\r" not in rr and "\n" not in rr
    )


def _gen(prefix="z9hG4bK"):
    # secrets, not random: tags, branches and Call-IDs should not be guessable.
    return f"{prefix}{secrets.token_hex(4)}"


def _next_cseq(min_seq: int | None = None):
    global cseq_counter
    cseq_counter = max(cseq_counter + 1, min_seq) if min_seq is not None else cseq_counter + 1
    return cseq_counter


def _cseq_number(hdrs: dict) -> int | None:
    """The number of a response's CSeq ("2 INVITE" -> 2), None when it is missing
    or not a number: that answer cannot be matched to a request of ours."""
    m = re.match(r"\s*(\d{1,10})(?:\s|$)", hdrs.get("cseq", ""), re.ASCII)
    return int(m.group(1)) if m else None


# ─── Digest Auth ────────────────────────────────────────────────────

# L'ultima sfida del proxy (Proxy-Authenticate): con quella gli INFO di keyframe
# partono già autenticati, invece di un 407 per ognuno degli 8 del burst iniziale.
_proxy_challenge: str | None = None
AUTH_RETRIES = 2   # tetto ai tentativi autenticati di una richiesta (INVITE, INFO)


def _auth_challenge(code: int, hdrs: dict) -> tuple[str, str]:
    """Return ``(challenge, header_name)`` matching RFC 3261 §22.2–22.3:
    401 Unauthorized -> WWW-Authenticate / Authorization;
    407 Proxy Authentication Required -> Proxy-Authenticate / Proxy-Authorization.
    """
    if code == 401:
        ch = hdrs.get("www-authenticate", "") or hdrs.get("proxy-authenticate", "")
        return ch, "Authorization"
    ch = hdrs.get("proxy-authenticate", "") or hdrs.get("www-authenticate", "")
    return ch, "Proxy-Authorization"


def _retry_auth(challenge: str, tries: int, last: str | None, *, cache_proxy: bool = True) -> bool:
    """Vale la pena rimandare la richiesta con questa sfida? Al primo 407 sì; dopo
    solo se il proxy dice stale=true o cambia nonce, e mai oltre AUTH_RETRIES.
    Dal campo (2F, 28/09): ~40 INVITE in 3,5 s, uno per ogni 407 ritrasmesso."""
    global _proxy_challenge
    if not challenge or tries >= AUTH_RETRIES:
        return False
    if tries and last is not None:
        p, q = _challenge_params(challenge), _challenge_params(last)
        if p.get("stale", "").lower() != "true" and p.get("nonce") == q.get("nonce"):
            return False
    if cache_proxy:
        _proxy_challenge = challenge
    return True


# ─── Transport ──────────────────────────────────────────────────────

def _create_ssl_context(verify: bool = True):
    """Contesto TLS per la modalita' cloud.

    Con il CA di Vimar presente (`vimar_rootca.pem`) si verifica contro quello.
    Senza, e con verify=True, si verifica contro il trust store di sistema.
    verify=False disattiva ogni verifica: fino alla 1.0.5 era il comportamento
    di **tutte** le installazioni, perche' il CA non e' nel repo e il ramo else
    era l'unico attivo — in silenzio. Chi si fosse messo in mezzo avrebbe
    raccolto la REGISTER con il digest della password SIP.

    connect() ora prova prima verificando e ripiega qui solo se l'handshake
    fallisce per il certificato, scrivendolo nel log.
    """
    ctx = ssl.create_default_context()
    if os.path.exists(C.CA_PATH):
        ctx.load_verify_locations(C.CA_PATH)
    elif not verify:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _resolve_sip_targets(proxy: str, default_port: int) -> list[tuple[str, int]]:
    """Restituisce [(host, port)] per il proxy SIP cloud: SRV _sips._tcp.<proxy>,
    poi fallback noti, poi il proxy stesso."""
    targets: list[tuple[str, int]] = []
    try:
        import dns.resolver  # dnspython, in the manifest requirements
        ans = dns.resolver.resolve(f"_sips._tcp.{proxy}", "SRV")
        recs = sorted(ans, key=lambda r: (r.priority, -r.weight))
        for r in recs:
            targets.append((str(r.target).rstrip("."), int(r.port)))
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("SRV lookup _sips._tcp.%s failed: %s", proxy, e)
    if not targets and proxy.endswith("ipvdes.vimar.cloud"):
        targets = [(f"flexiprod{i}.ipvdes2.vimarsso.cloud", 7042) for i in (1, 2, 3)]
    targets.append((proxy, default_port))
    return targets


# Cloud TLS: how long sent data may stay unacknowledged before the kernel gives
# the connection up. Longer than an ordinary WAN or Wi-Fi hiccup.
TLS_USER_TIMEOUT_MS = 15_000
# When the current cloud TLS connection was opened (time.monotonic()), None when
# there is none or _reconnect() has already taken it into account.
_tls_connected_at: float | None = None


async def connect():
    global reader, writer, lock, _udp_sock, _udp_target, MY_IP, _tls_connected_at
    started = time.monotonic()
    if trace.ON:
        trace.event("sip", "connect", trace.NO_CALL, tls=not R.USE_LOCAL_UDP)
    # In the executor: in cloud mode the UDP connect() resolves the proxy's
    # name first, a blocking DNS lookup that takes seconds when the network is
    # down (Home Assistant starting before the router), and this runs at every
    # reconnect.
    MY_IP = await asyncio.get_running_loop().run_in_executor(None, get_local_ip)

    if R.USE_LOCAL_UDP:
        # ── UDP locale: apre un socket UDP verso il citofono ───────
        _udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            _udp_sock.bind(("0.0.0.0", R.LOCAL_UDP_PORT))
        except OSError as e:
            # Porta occupata (restart di HA, un altro servizio SIP, una seconda
            # entry): si ripiega su una effimera. _my_port() la rilegge dalla
            # socket, quindi Via e Contact restano veri — ma va detto, perche'
            # se qualcun altro tiene la porta standard puo' intercettare le
            # chiamate in arrivo al posto nostro.
            _udp_sock.bind(("0.0.0.0", 0))
            _LOGGER.warning(
                "Porta UDP %d occupata (%s): in ascolto sulla %d. Se un altro "
                "servizio SIP tiene la %d, le chiamate in arrivo potrebbero "
                "non raggiungere Home Assistant.",
                R.LOCAL_UDP_PORT, e, _udp_sock.getsockname()[1], R.LOCAL_UDP_PORT)
        _udp_sock.setblocking(False)
        _udp_target = (R.LOCAL_PROXY, C.LOCAL_SIP_PORT)
        if lock is None:
            lock = asyncio.Lock()
        _LOGGER.info("SIP UDP socket bound, target %s:%d",
                     R.LOCAL_PROXY, C.LOCAL_SIP_PORT)
    else:
        # ── TLS/TCP cloud mode ─────────────────────────────────────
        loop = asyncio.get_running_loop()
        # Il proxy cloud reale è pubblicato via DNS SRV (_sips._tcp.<cproxy>):
        # es. flexiprod1/2/3.ipvdes2.vimarsso.cloud:7042. <cproxy> stesso è un
        # CDN HTTPS e NON parla SIP → senza SRV la connessione resta appesa.
        candidates = await loop.run_in_executor(None, _resolve_sip_targets, R.SIP_PROXY, C.SIP_PORT)
        last_err = None
        # L'SNI è il nome del servizio cloud (<cproxy> del QR), non l'host SRV a
        # cui ci si connette. Va preso dal config entry: su un impianto con un
        # cproxy diverso da quello di default, una costante qui manderebbe in
        # handshake TLS il nome sbagliato.
        # Due giri: prima verificando il certificato, poi — solo se a fermarci
        # e' stato il certificato e non la rete — senza verifica, dicendolo.
        # L'ordine conta: chi ha un impianto che presenta un certificato
        # verificabile ottiene una connessione sicura senza dover configurare
        # niente, e chi non ce l'ha continua a funzionare come prima, ma con una
        # riga nel log invece che in silenzio.
        cert_error = None
        for verify in (True, False):
            ctx = await loop.run_in_executor(None, _create_ssl_context, verify)
            if trace.ON:
                trace.event("sip", "resolved", trace.NO_CALL, ms=trace.ms_since(started))
                trace.watch_tls(ctx, started)
            if not verify:
                _LOGGER.warning(
                    "TLS: certificato del proxy cloud non verificabile (%s). "
                    "Riprovo SENZA verifica: la connessione resta cifrata ma non "
                    "autenticata, quindi un intermediario potrebbe leggere la "
                    "REGISTER e ricavare offline la password SIP. Per chiudere "
                    "questo buco serve il CA di Vimar in %s.",
                    cert_error, C.CA_PATH)
            for host, port in candidates:
                _LOGGER.info("Connecting to SIP proxy %s:%d (SNI %s, verify=%s)...",
                             host, port, R.SIP_PROXY, verify)
                try:
                    reader, writer = await asyncio.wait_for(
                        asyncio.open_connection(host, port, ssl=ctx, server_hostname=R.SIP_PROXY),
                        timeout=12)
                    break
                except ssl.SSLCertVerificationError as e:
                    cert_error = e
                    last_err = e
                    _LOGGER.warning("SIP TLS %s:%d: certificato rifiutato: %s", host, port, e)
                    reader = writer = None
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    _LOGGER.warning("SIP TLS connect to %s:%d failed: %s", host, port, e)
                    reader = writer = None
            if writer is not None or cert_error is None:
                # Riuscito, oppure fallito per motivi che il secondo giro non
                # risolverebbe (host irraggiungibile, timeout, rete assente).
                break
        if writer is None:
            raise ConnectionError(f"Nessun proxy SIP cloud raggiungibile: {last_err}")
        if trace.ON:
            trace.event("sip", "tls_connected", trace.NO_CALL, ms=trace.ms_since(started))
        # Disable Nagle on the cloud SIP TLS socket so back-to-back small SIP
        # writes (ACK + INFO, 200 OK + INFO) leave immediately without a 40 ms
        # Nagle/Delayed-ACK stall. Cloud TLS only; local UDP uses datagrams.
        get_extra = getattr(writer, "get_extra_info", None)
        sock = get_extra("socket") if get_extra else None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            # A connection that died without a FIN or RST (router reboot, NAT
            # entry gone) still accepts writes: the kernel queues them and
            # retransmits for ~15 minutes, so the CRLF keepalive "succeeded" and
            # only the next REGISTER timeout, up to two minutes later, noticed.
            # Now the kernel fails the socket when data stays unacknowledged
            # this long, and the reader reconnects. Linux only (hasattr).
            if hasattr(socket, "TCP_USER_TIMEOUT"):
                with contextlib.suppress(OSError):
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, TLS_USER_TIMEOUT_MS)
        # Keep the existing lock across reconnects so tasks currently inside
        # `async with lock:` still serialize with newly arriving sends.
        if lock is None:
            lock = asyncio.Lock()
        if not verify:
            # Every time, not once: this connection carries the REGISTER.
            _LOGGER.warning(
                "SIP TLS connected WITHOUT certificate verification (%s): the "
                "link is encrypted but the proxy is not authenticated", cert_error)
        _tls_connected_at = time.monotonic()
        _LOGGER.info("SIP TLS connected")


def _reconnect_started() -> asyncio.Task:
    """La riconnessione in corso, o una nuova. Una sola alla volta: reader,
    keepalive e WS "reconnect" chiamavano connect() in parallelo, e ognuno
    chiudeva la connessione appena aperta dall'altro (5 connessioni e REGISTER
    falliti per un solo calo del cloud; il reader poteva restare su quella orfana)."""
    global _reconnect_task
    if _reconnect_task is None or _reconnect_task.done():
        _reconnect_task = asyncio.create_task(_reconnect())
    return _reconnect_task


async def reconnect():
    return await asyncio.shield(_reconnect_started())


def reconnecting() -> bool:
    """A reconnect is running (the reader's, or the keepalive's)."""
    return _reconnect_task is not None and not _reconnect_task.done()


def cancel_reconnect() -> None:
    """Ferma la riconnessione in corso (unload dell'integrazione)."""
    if _reconnect_task:
        _reconnect_task.cancel()


def reset_state() -> None:
    """Put the module back to its starting state (integration unload).

    The SIP state lives in module variables, which survive a reload: without
    this the new hub started out convinced it was still in a call.

    The hub being unloaded is not notified of these changes (its state
    callback is dropped first: the next hub sets its own at start), the
    transport is closed and forgotten, and whoever still waits for a response
    is woken with _CANCEL instead of waiting for a queue nobody fills.
    """
    global _last_sweep, _proxy_challenge, lock, _answering_cid, _pending_ack_sdp
    global _keyframe_lock, _state_change_callback, reader, writer, _udp_sock
    _keyframe_lock = asyncio.Lock()  # never bound to the old event loop
    lock = asyncio.Lock()
    _answering_cid = None
    _pending_ack_sdp = None
    global granted_expiry, registered_at, last_register_code, _tls_connected_at, _local_hangup
    _tls_connected_at = None
    _local_hangup = False
    cancel_reconnect()
    _cancel_call_media_watchdog()
    for task in list(_background):
        task.cancel()
    _background.clear()
    _proxy_challenge = None
    _active_byes.clear()
    _peer_closed_cids.clear()
    # A refusal from the previous session would raise the repair again before
    # the new hub's first REGISTER (a reload after pairing with a new QR).
    last_register_code = None
    _state_change_callback = None
    _set_in_call(False)
    _set_calling(False)
    _set_registered(False)
    for sock in (writer, _udp_sock):
        if sock is not None:
            with contextlib.suppress(Exception):
                sock.close()
    reader = writer = _udp_sock = None
    for key in call_state:
        call_state[key] = None
    timer = pending_incoming.pop("timer", None)
    if timer:
        timer.cancel()
    pending_incoming.clear()
    pending_incoming.update(_PENDING_INITIAL)
    for queue in list(pending_responses.values()):
        with contextlib.suppress(Exception):
            queue.put_nowait(_CANCEL)
    pending_responses.clear()
    _seen_requests.clear()
    _last_sweep = 0.0
    SDP._local_crypto_key = SDP._local_video_crypto_key = None
    granted_expiry, registered_at = None, 0.0
    DEVICES.forget_bindings()


# A cloud connection up at least this long was a good one: its first reconnect
# attempt goes out after RECONNECT_FAST_S instead of 2 s.
RECONNECT_STABLE_S = 30.0
RECONNECT_FAST_S = 0.1


async def _reconnect():
    """Reconnect / re-register with exponential backoff.

    Cloud only: when a connection that had held for RECONNECT_STABLE_S drops,
    the first attempt is almost immediate. Until we are registered again no
    ring arrives and no view can call. The 2 s are for a link that flaps, and
    one that drops again within RECONNECT_STABLE_S still gets them. Local UDP
    has no connection to lose: its delays are unchanged."""
    global _tls_connected_at
    _set_registered(False)
    dropped = writer
    delays: list[float] = [2, 4, 8, 16, 32]
    if not R.USE_LOCAL_UDP:
        # Once per connection: if all the attempts fail, the next round has no
        # connection behind it and starts from 2 s again.
        up_since, _tls_connected_at = _tls_connected_at, None
        if up_since is not None and time.monotonic() - up_since >= RECONNECT_STABLE_S:
            delays[0] = RECONNECT_FAST_S
    for attempt, delay in enumerate(delays, 1):
        if trace.ON:
            trace.event("sip", "reconnect", trace.NO_CALL, attempt=attempt, wait_ms=delay * 1000)
        _LOGGER.warning("SIP reconnect attempt %d/%d in %gs...", attempt, len(delays), delay)
        await asyncio.sleep(delay)
        # Its REGISTER may still be unanswered: wait for it (do_register times out by itself).
        while (writer and writer is not dropped and not writer.is_closing()
               and any(cid.startswith("reg-") for cid in pending_responses)):
            await asyncio.sleep(0.05)
        if (not R.USE_LOCAL_UDP and registered and writer is not dropped
                and writer and not writer.is_closing()):
            # Someone registered again on a new connection meanwhile
            # (hub.async_register_now): closing it would lose the answers still
            # expected there. One that has dropped too is no reason to stop.
            _LOGGER.info("SIP already reconnected and registered")
            return True
        try:
            if R.USE_LOCAL_UDP:
                # UDP: non serve riconnettersi, solo re-registrarsi
                ok = await do_register()
            else:
                if writer:
                    try:
                        writer.close()
                    except Exception:
                        pass
                await connect()
                _LOGGER.info("SIP reconnected, re-registering...")
                ok = await do_register()
            if ok:
                if trace.ON:
                    trace.event("sip", "reconnected", trace.NO_CALL, attempt=attempt)
                return True
        except Exception as e:
            _LOGGER.error("Reconnect attempt %d failed: %s", attempt, e)
    _LOGGER.error("All reconnect attempts failed")
    return False


# Maximum time a cloud TLS SIP write (lock acquisition + socket drain) may block
# before treating the connection as wedged/half-open and triggering recovery.
# Local UDP sends are non-blocking datagrams and keep their existing retransmit path.
TLS_WRITE_TIMEOUT_S = 4.0

# Optional per-transaction absolute loop-time deadline propagated from
# _send_request() into send() without altering send(msg)'s 1-argument signature.
_tls_write_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "vimar_tls_write_deadline", default=None,
)


class TLSWriteNotSentError(ConnectionError):
    """Cloud TLS write failed before any bytes were submitted to the transport."""


class TLSWriteLockTimeoutError(TLSWriteNotSentError, TimeoutError):
    """Cloud TLS lock acquisition timed out before any bytes were submitted."""


class TLSWriteUncertainError(ConnectionError):
    """Cloud TLS write failed after bytes were submitted to the transport, so
    delivery to the SIP proxy is uncertain (must not auto-retry side effects)."""


class TLSWriteTimeoutError(TLSWriteUncertainError, TimeoutError):
    """Cloud TLS drain timed out after bytes were submitted to the transport."""


def _fail_tls_writer(failed_writer, *, trigger_reconnect: bool = True) -> None:
    """Close a stalled or broken cloud TLS writer without touching a newer
    connection that may already have replaced it, wake pending SIP transactions,
    and schedule coalesced reconnect."""
    if R.USE_LOCAL_UDP or failed_writer is None or failed_writer is not writer:
        return
    _set_registered(False)
    try:
        failed_writer.close()
    except Exception:
        pass
    for q in list(pending_responses.values()):
        q.put_nowait(_CANCEL)
    if trigger_reconnect and not reconnecting():
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        _reconnect_started()


async def _write_tls_bounded(data: bytes, *, timeout: float | None = None,
                             trigger_reconnect: bool = True) -> None:
    """Acquire the shared SIP lock and drain ``data`` onto the cloud TLS writer
    within a hard deadline so a half-open socket can never defeat transaction
    timeouts or freeze the reader's CRLF keepalive.

    Binds the write to the ``writer`` instance active at entry so a queued
    request never migrates onto a replacement TLS connection after lock
    contention, and distinguishes pre-write failures (TLSWriteNotSentError)
    from post-write uncertain delivery failures (TLSWriteUncertainError)."""
    loop = asyncio.get_running_loop()
    if timeout is None:
        deadline_hint = _tls_write_deadline.get()
        if deadline_hint is not None:
            timeout = max(0.05, deadline_hint - loop.time())
    budget = TLS_WRITE_TIMEOUT_S if timeout is None else max(0.05, min(TLS_WRITE_TIMEOUT_S, timeout))
    deadline = loop.time() + budget
    initial_writer = writer
    if initial_writer is None:
        raise TLSWriteNotSentError("SIP TLS writer not connected")
    acquired = False
    wrote = False
    try:
        try:
            await asyncio.wait_for(lock.acquire(), timeout=max(0.01, deadline - loop.time()))
        except TimeoutError as err:
            _fail_tls_writer(initial_writer, trigger_reconnect=trigger_reconnect)
            raise TLSWriteLockTimeoutError("SIP TLS lock timed out before write") from err
        acquired = True
        if writer is None or writer is not initial_writer:
            # Connection was replaced while this write waited for the lock:
            # reject without writing to or closing the healthy replacement.
            raise TLSWriteNotSentError("SIP TLS connection replaced while write was queued")
        is_closing = getattr(initial_writer, "is_closing", None)
        if callable(is_closing) and is_closing():
            _fail_tls_writer(initial_writer, trigger_reconnect=trigger_reconnect)
            raise TLSWriteNotSentError("SIP TLS writer already closing")
        wrote = True
        initial_writer.write(data)
        await asyncio.wait_for(initial_writer.drain(), timeout=max(0.01, deadline - loop.time()))
    except TLSWriteNotSentError:
        raise
    except TimeoutError as err:
        _fail_tls_writer(initial_writer, trigger_reconnect=trigger_reconnect)
        raise TLSWriteTimeoutError("SIP TLS drain timed out after write") from err
    except (OSError, ConnectionError) as err:
        _fail_tls_writer(initial_writer, trigger_reconnect=trigger_reconnect)
        if wrote:
            raise TLSWriteUncertainError(f"SIP TLS write uncertain after submit: {err}") from err
        raise TLSWriteNotSentError(f"SIP TLS write failed before submit: {err}") from err
    finally:
        if acquired:
            lock.release()


async def send(msg: str):
    first_line = msg.split("\r\n", 1)[0]
    _LOGGER.debug("[SIP >>>] %s", first_line)
    _log_full(">>>", msg)
    started = time.monotonic() if trace.ON else 0.0
    try:
        if R.USE_LOCAL_UDP:
            loop = asyncio.get_running_loop()
            async with lock:
                await loop.sock_sendto(_udp_sock, msg.encode(), _udp_target)
        else:
            await _write_tls_bounded(msg.encode(), trigger_reconnect=True)
    except Exception as e:
        _LOGGER.error("[SIP >>>] send failed: %s", e)
        raise
    if trace.ON:
        trace.sip_tx(msg, started or time.monotonic())


# ─── Rilevamento modello dal SIP ────────────────────────────────────────────
# Ogni messaggio SIP ricevuto può portare l'identità del peer: «User-Agent»
# nelle richieste (INVITE/OPTIONS/MESSAGE dal citofono) e «Server» nelle
# risposte. model_detect.match() traduce quella stringa nel nome commerciale.

_seen_uas: set[str] = set()
_model_callback = None


def set_model_callback(cb):
    """Callback(model, fw, user_agent) invocata quando il modello cambia."""
    global _model_callback
    _model_callback = cb


def _learn_peer(hdrs: dict, first: str = "") -> None:
    """Impara il modello del citofono dagli header identificativi."""
    for key in ("user-agent", "server"):
        ua = (hdrs.get(key) or "").strip()
        if not ua or ua == C.USER_AGENT:
            continue
        if ua not in _seen_uas:
            _seen_uas.add(ua)
            _LOGGER.info("SIP peer identificato — %s: %s  [%s]", key, ua, first[:60])
        _apply_ua(ua)


def _apply_ua(ua: str) -> None:
    model, fw, priority = model_detect.match(ua)
    if not model:
        return
    # Un match più specifico (priorità più bassa) sovrascrive quello corrente
    if model == S.DETECTED_MODEL and (fw or "") == S.DETECTED_FW:
        return
    if priority > S.DETECTED_PRIORITY:
        return

    _LOGGER.info("Modello citofono rilevato: %s (fw=%s) da User-Agent «%s»",
                 model, fw or "n/d", ua)
    S.DETECTED_MODEL    = model
    S.DETECTED_FW       = fw or ""
    S.DETECTED_UA       = ua
    S.DETECTED_PRIORITY = priority

    if _model_callback:
        try:
            _model_callback(model, fw or "", ua, priority)
        except Exception:
            _LOGGER.exception("Model callback error")


# ─── Reader tasks ───────────────────────────────────────────────────

async def _send_options_ping():
    """Invia OPTIONS al citofono come keepalive UDP."""
    if not registered:
        return
    cid = _gen("ping-")
    ftag = _gen("")
    branch = _gen()
    target = f"sip:{R.SIP_USER}@{R.SIP_DOMAIN}"
    msg = (f"OPTIONS {target} SIP/2.0\r\n"
           f"{_via_line(branch)}"
           f"Max-Forwards: 70\r\n"
           f"To: <{target}>\r\n"
           f"From: <sip:{R.SIP_USER}@{R.SIP_DOMAIN}>;tag={ftag}\r\n"
           f"Call-ID: {cid}\r\n"
           f"CSeq: 1 OPTIONS\r\n"
           f"User-Agent: {C.USER_AGENT}\r\n"
           f"Content-Length: 0\r\n\r\n")
    try:
        await send(msg)
    except Exception as e:
        _LOGGER.debug("OPTIONS ping failed: %s", e)


async def _dispatch_message(raw: str):
    """Smista un messaggio SIP ricevuto (sia UDP che TCP)."""
    kind, hdrs, body, first = _parse(raw)
    cid = _call_id(hdrs)
    _LOGGER.debug("[SIP <<<] %s", first)
    _log_full("<<<", raw)
    if trace.ON:
        trace.sip_rx(kind, hdrs)
    _learn_peer(hdrs, first)

    if isinstance(kind, int):
        # Risposta finale a un INVITE che nessuno aspetta più. Anche il 200 OK
        # ritrasmesso della chiamata in corso: la coda del dialogo (INFO di
        # keyframe) lo ingoiava senza ACK e la targa chiudeva la chiamata.
        orphan = kind >= 200 and hdrs.get("cseq", "").endswith("INVITE") and (
            cid not in pending_responses or (in_call and cid == call_state["call_id"]))
        if orphan:
            # A 487 is the expected end of our own CANCEL (#44): not a warning.
            _LOGGER.log(logging.DEBUG if kind == 487 else logging.WARNING,
                        "Risposta %d a un INVITE già chiuso (cid=%s)", kind, cid[:24])
            try:  # nel reader TLS un'eccezione qui lo ucciderebbe
                await _close_orphan_invite(kind, hdrs)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Chiusura della risposta orfana fallita")
        elif cid in pending_responses:
            _LOGGER.debug("reader: queuing response %d for cid=%s", kind, cid[:24])
            await pending_responses[cid].put(raw)
        elif cid.startswith("ping-"):
            # Risposta (es. 407) all'OPTIONS keepalive: _send_options_ping non
            # registra il proprio Call-ID in pending_responses per costruzione,
            # quindi è l'esito normale del keepalive, non un errore da segnalare.
            _LOGGER.debug("Keepalive response %d for cid=%s", kind, cid[:24])
        else:
            # A late answer to a request we stopped waiting for (a timed-out
            # INFO, the BYE of a call already closed): nothing is lost.
            _LOGGER.debug("Stale response %d for cid=%s", kind, cid[:24])
    elif isinstance(kind, str):
        await incoming_requests.put(raw)


def _via_branch(hdrs: dict) -> str:
    """branch del Via di una risposta, cioè della nostra richiesta (nuovo se manca)."""
    via = (hdrs.get("_via_all") or [""])[0]
    return via.split("branch=", 1)[1].split(";")[0] if "branch=" in via else _gen()


async def _close_orphan_invite(code: int, hdrs: dict, ack: bool = True) -> None:
    """Risposta finale a un nostro INVITE che nessuno aspetta più (annullato,
    scaduto dopo 45 s, task cancellato). Senza ACK la targa ritrasmette la
    risposta e, se era un 200, tiene la chiamata aperta finché non scade: nel
    frattempo risponde 486 a tutto (il «Stale response 200 … (known: [])» del
    log di campo). Un 2xx si chiude con ACK + BYE; il 2xx ritrasmesso della
    chiamata in corso (ACK perso) riceve solo un altro ACK. `ack=False`: l'ACK
    del 2xx è già partito (annullata subito dopo l'ACK, che dal #130 parte dopo
    l'avvio del media), solo il BYE."""
    cid = _call_id(hdrs)
    to_hdr, from_hdr = hdrs.get("to", ""), hdrs.get("from", "")
    num_int = _cseq_number(hdrs)
    if num_int is None:  # unreadable: our last number, so the BYE is above the INVITE's
        num_int = cseq_counter
    uri = _angle_uri(to_hdr)
    route = _route_line()
    if code >= 300:  # ACK di un non-2xx: stessa transazione, quindi stesso branch dell'INVITE
        branch = _via_branch(hdrs)
    else:  # ACK del 2xx e BYE: nel dialogo, quindi Contact + Record-Route del 2xx
        branch = _gen()
        uri, route = _dialog_target(_contact_uri(hdrs), uri, _route_set(hdrs, reverse=True))
    head = (f"{route}Max-Forwards: 70\r\nTo: {to_hdr}\r\nFrom: {from_hdr}\r\n"
            f"Call-ID: {cid}\r\n")
    if ack:
        await send(f"ACK {uri} SIP/2.0\r\n{_via_line(branch)}{head}CSeq: {num_int} ACK\r\n"
                   f"Content-Length: 0\r\n\r\n")
    if code < 300 and not (in_call and cid == call_state["call_id"]):
        _LOGGER.warning("200 OK di una chiamata già annullata (%s): chiudo il dialogo con BYE", cid[:24])
        # Send the first BYE immediately, then handle any 401/407 challenge in
        # the background so reader_task never blocks waiting for a response on
        # the very socket it reads from.
        sent = asyncio.Event()
        _spawn(
            _send_authenticated_bye(
                cid, uri, route, to_hdr, from_hdr,
                start_cseq=num_int + 1, on_sent=sent.set,
            ),
            "Orphan BYE failed",
        )
        await sent.wait()


async def _udp_reader_task():
    """Loop di lettura per modalità UDP locale."""
    loop = asyncio.get_running_loop()
    _LOGGER.info("SIP UDP reader started")
    last_ping = time.monotonic()
    # Solo il citofono: su 0.0.0.0 chiunque in LAN potrebbe fingere uno squillo
    # (e con l'anteprima farsi mandare media, foto e messaggio di assenza).
    try:
        proxy_ips = {ai[4][0] for ai in await loop.getaddrinfo(
            R.LOCAL_PROXY, C.LOCAL_SIP_PORT, type=socket.SOCK_DGRAM)}
    except OSError:
        proxy_ips = {R.LOCAL_PROXY}
    ignored: set[str] = set()  # un WARNING per mittente, poi DEBUG: un IP sbagliato nelle opzioni si deve leggere

    while True:
        try:
            data, addr = await asyncio.wait_for(
                loop.sock_recvfrom(_udp_sock, 65535), timeout=20)
            if addr[0] not in proxy_ips and addr[0] not in _dialog_hosts():
                _LOGGER.log(logging.DEBUG if addr[0] in ignored else logging.WARNING,
                            "SIP UDP da %s ignorato (non è il citofono %s)", addr[0], R.LOCAL_PROXY)
                ignored.add(addr[0])
                continue
            raw = data.decode(errors="replace")
            await _dispatch_message(raw)
            last_ping = time.monotonic()
        except TimeoutError:
            # Keepalive: OPTIONS ogni 20 s se registrato
            if registered and (time.monotonic() - last_ping) >= 20:
                await _send_options_ping()
                last_ping = time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _LOGGER.error("SIP UDP reader error: %s", e)
            await asyncio.sleep(2)


def _dialog_hosts() -> set[str]:
    """Gli host del dialogo in corso (Contact e Via dello squillo, Contact della chiamata):
    senza Record-Route le richieste nel dialogo (BYE, re-INVITE, INFO) arrivano dalla
    targa stessa, non dal proxy, e il filtro del reader le scartava: HA restava
    «in chiamata» e la targa ritrasmetteva il BYE. Solo host già visti in un
    messaggio accettato, mai indirizzi qualunque della LAN."""
    hosts = set()
    if ringing() or in_call:
        for via in (pending_incoming.get("via_block") or "").split("\r\n"):
            if via.startswith("Via:"):
                hosts.add(_host_of(via[4:]))
        if pending_incoming.get("contact"):
            hosts.add(_host_of(pending_incoming["contact"]))
    if (in_call or calling) and call_state.get("remote_contact"):
        hosts.add(_host_of(call_state["remote_contact"]))
    return hosts


_reconnect_task: asyncio.Task | None = None


async def _reconnect_from_reader():
    """reconnect() in un task a parte, e il reader torna a leggere appena c'è la
    connessione nuova.

    Fino alla 1.0.9 il reader faceva `await reconnect()`: ma la REGISTER di
    reconnect() aspetta risposte che legge solo il reader stesso. Ogni tentativo
    scadeva (15 s), tutti e cinque fallivano (~2,5 min) e la registrazione tornava
    solo col keepalive, fino a due minuti dopo: citofono muto dopo ogni chiusura
    della connessione da parte del cloud.
    """
    old = reader
    task = _reconnect_started()
    while not task.done() and (reader is old or reader is None):
        await asyncio.sleep(0.05)


async def reader_task():
    if R.USE_LOCAL_UDP:
        await _udp_reader_task()
        return

    # ── TLS/TCP reader (originale) ────────────────────────────────
    buf = b""
    while True:
        try:
            chunk = await asyncio.wait_for(reader.read(8192), timeout=30)
            if not chunk:
                _LOGGER.warning("SIP connection closed by server, reconnecting...")
                await _reconnect_from_reader()
                buf = b""
                continue
            buf += chunk
            # SM.: looked up live, so tests patch sip_message.MAX_SIP_BODY
            if len(buf) > SM.MAX_SIP_BODY:  # guard: 1 MB max — evita OOM su messaggi malformati
                _LOGGER.error("SIP TCP buffer overflow (>1 MB); reset connessione")
                await _reconnect_from_reader()
                buf = b""
                continue
            # Keep framing, dispatch, and framing-error reconnect inside try:
            # an unexpected exception here must never kill reader_task for good.
            messages, rest = _split_stream(buf)
            for raw in messages:
                await _dispatch_message(raw)
            if rest is None:
                # Broken framing (see _split_stream): nothing after it can be trusted.
                await _reconnect_after_framing_error()
                rest = b""
            buf = rest
        except TimeoutError:
            # Send CRLF keepalive (RFC 5626) with a hard write deadline so a
            # wedged TLS socket immediately fails keepalive and reconnects.
            try:
                await _write_tls_bounded(b"\r\n\r\n", trigger_reconnect=False)
            except Exception:
                _LOGGER.warning("CRLF keepalive failed, reconnecting...")
                await _reconnect_from_reader()
                buf = b""
            continue
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _LOGGER.error("SIP reader error: %s, reconnecting...", e)
            old = reader
            await _reconnect_from_reader()
            buf = b""
            # The pause is against spinning on a dead connection. On a new one
            # it only kept us from reading the answer to the REGISTER that
            # _reconnect() has just sent: a dropped link (RST, TCP_USER_TIMEOUT)
            # came back 2 s later than one closed by the server.
            if reader is old:
                await asyncio.sleep(2)
            continue


# A peer that keeps sending unframeable data would otherwise have us reconnect
# in a tight loop: at most one framing-error reconnect every this many seconds.
FRAMING_RECONNECT_MIN_S = 2.0
framing_errors = 0            # since start, for the log and diagnostics
_last_framing_reconnect = -1e9


async def _reconnect_after_framing_error() -> None:
    global framing_errors, _last_framing_reconnect
    framing_errors += 1
    wait = FRAMING_RECONNECT_MIN_S - (time.monotonic() - _last_framing_reconnect)
    if wait > 0:
        _LOGGER.warning("SIP: framing error #%d right after the last one: reconnecting "
                        "in %.1f s", framing_errors, wait)
        await asyncio.sleep(wait)
    _last_framing_reconnect = time.monotonic()
    await _reconnect_from_reader()


# Ritrasmissione delle richieste non-INVITE su UDP (RFC 3261 §17.1.2.2, Timer E).
# L'app ufficiale non ne ha bisogno perché in locale usa TCP; noi usiamo UDP, e
# fino alla 1.0.6 ogni richiesta partiva una volta sola: un datagramma perso dava
# «REGISTER: nessuna risposta finale utile (0 risposte)» e due minuti di
# «Non registrato» fino al giro successivo del keepalive.
_T1 = 0.5   # primo intervallo di ritrasmissione (s)
_T2 = 4.0   # intervallo massimo (s)


async def _send_request(msg: str, cid: str, timeout: float = 15,
                        on_sent=None, *, queue: asyncio.Queue | None = None,
                        keep_queue: bool = False) -> list[str]:
    """Invia una richiesta non-INVITE e ne raccoglie le risposte fino alla finale.

    Due differenze rispetto a `send()` + `_wait_final()`:

    * la coda delle risposte esiste **prima** dell'invio: il reader scarta come
      «stale» le risposte di un Call-ID senza coda, e il citofono risponde in
      poche decine di millisecondi;
    * su UDP la richiesta viene **ritrasmessa identica** (stesso branch, quindi la
      stessa transazione per il server) a 0,5 - 1 - 2 - 4 - 4 … secondi, finché non
      arriva una risposta qualsiasi. Su TCP/TLS il trasporto è affidabile e non si
      ritrasmette.

    on_sent: called once the request has left, before waiting for the answer.
    queue/keep_queue: let a multi-step transaction (e.g. authenticated BYE)
    own a dedicated queue across retries without an earlier caller popping it.
    """
    if queue is not None:
        q = queue
        pending_responses[cid] = q
    else:
        q = pending_responses.setdefault(cid, asyncio.Queue())
    # La coda di un dialogo (BYE) raccoglie anche i 200 degli INFO di keyframe:
    # conta solo la risposta con il CSeq di questa richiesta.
    want = _parse(msg)[1].get("cseq", "").split()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    retransmit = bool(R.USE_LOCAL_UDP)
    interval = _T1
    next_tx = loop.time() + interval
    results: list[str] = []
    try:
        if R.USE_LOCAL_UDP:
            await send(msg)  # anche un invio fallito toglie la coda (finally)
        else:
            deadline_tok = _tls_write_deadline.set(deadline)
            try:
                await send(msg)
            finally:
                _tls_write_deadline.reset(deadline_tok)
        if on_sent:
            on_sent()
        # Coda tolta da altri: BYE incrociati, handle_incoming_bye ha chiuso il dialogo e
        # la risposta al nostro BYE non arriverà qui. Si esce subito, non dopo `timeout`.
        while pending_responses.get(cid) is q:
            now = loop.time()
            if now >= deadline:
                break
            wake = min(deadline, next_tx) if retransmit else deadline
            try:
                # ponytail: al massimo 0,25 s per volta, per accorgersi della coda tolta
                raw = await asyncio.wait_for(q.get(), timeout=max(0.0, min(wake - now, 0.25)))
            except TimeoutError:
                if retransmit and loop.time() >= next_tx and loop.time() < deadline:
                    interval = min(interval * 2, _T2)
                    next_tx = loop.time() + interval
                    _LOGGER.debug("ritrasmissione cid=%s (prossima tra %.1fs)", cid[:24], interval)
                    await send(msg)
                continue
            if raw is _CANCEL:  # reset_state: nobody will answer any more
                q.put_nowait(raw)  # for whoever else waits on this queue
                break
            kind, hdrs, *_ = _parse(raw)
            if want and hdrs.get("cseq", "").split() != want:
                continue
            results.append(raw)
            # Una risposta, anche provvisoria, dice che la richiesta è arrivata.
            retransmit = False
            if isinstance(kind, int) and kind >= 200:
                break
    finally:
        if not keep_queue and pending_responses.get(cid) is q:
            pending_responses.pop(cid, None)
    return results


async def _wait_final(cid, timeout=15):
    q = pending_responses.setdefault(cid, asyncio.Queue())
    results = []
    deadline = time.monotonic() + timeout
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        try:
            raw = await asyncio.wait_for(q.get(), timeout=min(rem, 3))
            if raw is _CANCEL:  # reset_state: nobody will answer any more
                q.put_nowait(raw)
                break
            results.append(raw)
            kind, *_ = _parse(raw)
            if isinstance(kind, int) and kind >= 200:
                break
        except TimeoutError:
            continue
    pending_responses.pop(cid, None)
    return results


# ─── Operations ─────────────────────────────────────────────────────

def _record_bindings(hdrs) -> None:
    """Note who is registered on the account, us included.

    This is the only moment the registrar also lists the devices that are not
    sending anything right now.
    """
    try:
        DEVICES.forget_bindings()
        for contact in _split_contacts(hdrs):
            DEVICES.note_binding(contact, own_device_id=R.DEVICE_UUID, own_name=R.DEVICE_NAME)
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("Device inventory (bindings) skipped: %s", e)


# The hub renews the registration every REGISTER_INTERVAL seconds, sooner when
# the registrar grants a shorter lifetime (renew_delay). A grant under
# MIN_GRANTED_EXPIRES is still worth a WARNING: the renewals then run more often
# than upstream's 120 s, and one lost answer leaves little time before it lapses.
REGISTER_INTERVAL = 120
MIN_GRANTED_EXPIRES = 150
# Renew this long before the grant lapses; on short grants the margin shrinks
# to a fifth of the grant, and a renewal is never scheduled closer than this.
REGISTER_MARGIN = 60
MIN_REGISTER_INTERVAL = 5

# The lifetime the registrar granted at the last successful REGISTER (None: it
# did not say), and when that was (time.monotonic(), 0.0: never).
granted_expiry: int | None = None
registered_at = 0.0
# The final code of the last REGISTER (None: no final answer yet). A 403 or 404
# means the intercom refuses these credentials: the hub shows it as a repair.
last_register_code: int | None = None


def _remember_granted_expiry(hdrs) -> int | None:
    """Record the lifetime the registrar granted and when (a 200 to REGISTER)."""
    global granted_expiry, registered_at
    granted_expiry = _granted_expires(hdrs)
    registered_at = time.monotonic()
    return granted_expiry


def renew_delay() -> float:
    """Seconds between one successful REGISTER and the next renewal.

    REGISTER_INTERVAL (upstream's 120 s) is the upper bound, so nothing changes
    on a registrar that grants 120 s or more. On a shorter grant a fixed margin
    would put the renewal right on the expiry (60 - 60 = 0), so the margin is
    min(REGISTER_MARGIN, 20% of the grant), with a floor of MIN_REGISTER_INTERVAL.
    """
    granted = granted_expiry
    if not granted:
        return float(REGISTER_INTERVAL)
    margin = min(REGISTER_MARGIN, granted * 0.2)
    return float(min(REGISTER_INTERVAL, max(MIN_REGISTER_INTERVAL, granted - margin)))


def _granted_expires(hdrs) -> int | None:
    """The lifetime the registrar granted our binding, or None if it did not say.

    Our own contact (by +sip.instance, or by our address) first: other devices
    share this SIP user and their remaining lifetime says nothing about ours.
    Then the Expires header.
    """
    instance = f"urn:uuid:{R.DEVICE_UUID}" if R.DEVICE_UUID else ""
    ours = f"{MY_IP}:{_my_port()}" if MY_IP else ""
    def _number(text: str) -> int | None:
        # isdigit() lets "²" through and int() refuses it, as it refuses more
        # than 4300 digits; hundreds of digits overflow the float in renew_delay.
        return int(text) if re.fullmatch(r"\d{1,10}", text, re.ASCII) else None

    for value in _split_contacts(hdrs):
        if (instance and instance in value) or (ours and ours in value):
            m = re.search(r";\s*expires\s*=\s*(\d+)", _after_name(value), re.I)
            if m and (granted := _number(m.group(1))) is not None:
                return granted
    return _number(str(hdrs.get("expires", "")).strip())


async def do_register():
    # In UDP mode writer is always None — skip the TLS connect check
    if R.USE_LOCAL_UDP:
        if _udp_sock is None:
            await connect()
    elif not writer or writer.is_closing():
        await connect()

    global local_tag, last_register_code
    local_tag = _gen("")
    cid = _gen("reg-")
    uri = f"sip:{R.SIP_DOMAIN}"

    def _msg(auth=None, seq=1, auth_hdr="Authorization"):
        branch = _gen()
        m = (f"REGISTER {uri} SIP/2.0\r\n"
             f"{_via_line(branch)}"
             f"{_route_line()}"
             f"Max-Forwards: 70\r\n"
             f"To: <sip:{R.SIP_USER}@{R.SIP_DOMAIN}>\r\n"
             f"From: <sip:{R.SIP_USER}@{R.SIP_DOMAIN}>;tag={local_tag}\r\n"
             f"Call-ID: {cid}\r\n"
             f"CSeq: {seq} REGISTER\r\n"
             f"Contact: {_contact_hdr()}\r\n"
             f"User-Agent: {C.USER_AGENT}\r\n"
             f"Mobile-IMEI: {R.DEVICE_IMEI}\r\n"
             f"MyName: {R.DEVICE_NAME}\r\n"
             f"Supported: replaces,outbound,gruu\r\n"
             f"Allow: INVITE,ACK,BYE,CANCEL,OPTIONS,NOTIFY,INFO,MESSAGE,UPDATE\r\n")
        if auth:
            m += f"{auth_hdr}: {auth}\r\n"
        return m + "Content-Length: 0\r\n\r\n"

    # Every failure clears `registered`: the keepalive calls this too, and a
    # failed attempt used to leave the flag True.
    # The registrar may answer an authenticated REGISTER with a fresh 401 and a
    # new nonce, without stale=true (seen at renewals on a Tab 7S Up 40517).
    # A new nonce is retried; the same nonce twice means the credentials were
    # refused, and retrying would only loop.
    seen_nonces: set[str] = set()
    auth = None
    # A 401 is answered with Authorization, a 407 with Proxy-Authorization
    # (RFC 3261 section 22.3).
    auth_hdr = "Authorization"
    resps: list[str] = []
    last_code = None
    for _attempt in range(3):
        resps = await _send_request(
            _msg(auth=auth, seq=_next_cseq(), auth_hdr=auth_hdr), cid)
        final = None
        for r in resps:
            code, hdrs, *_ = _parse(r)
            if isinstance(code, int) and code >= 200:
                final = (code, hdrs)
        if final is None:
            break
        code, hdrs = final
        last_code = last_register_code = code
        if code == 200:
            granted = _remember_granted_expiry(hdrs)
            if granted is not None and granted < MIN_GRANTED_EXPIRES:
                _LOGGER.warning("The registrar granted only %d s (Expires): renewing every "
                                "%.0f s instead of every %d s", granted, renew_delay(),
                                REGISTER_INTERVAL)
            _record_bindings(hdrs)
            _set_registered(True)
            _LOGGER.info("SIP registered successfully")
            return True
        if code not in (401, 407):
            _LOGGER.warning("REGISTER rejected: %s", code)
            _set_registered(False)
            return False
        ch = hdrs.get("www-authenticate" if code == 401 else "proxy-authenticate", "")
        nonce = _challenge_params(ch).get("nonce", "")
        if not ch or nonce in seen_nonces:
            _LOGGER.warning("REGISTER: %s", "credentials refused" if ch else
                            f"{code} without a challenge")
            _set_registered(False)
            return False
        seen_nonces.add(nonce)
        auth = _make_auth("REGISTER", uri, ch)
        auth_hdr = "Authorization" if code == 401 else "Proxy-Authorization"
    if last_code in (401, 407) and final is not None:
        # Three challenges, each with a new nonce: the credentials never passed.
        _LOGGER.warning("REGISTER: credentials refused (the registrar rotated its "
                        "nonce each time)")
        _set_registered(False)
        return False
    # Diagnostica: "0 risposte" = nulla è tornato nemmeno dopo le ritrasmissioni;
    # altrimenti diciamo quali codici sono arrivati, che prima non si leggevano.
    codes = [_parse(r)[0] for r in resps]
    _LOGGER.warning(
        "REGISTER: nessuna risposta finale utile (%d risposte%s) verso %s via %s",
        len(resps), f": {codes}" if codes else "",
        R.LOCAL_PROXY if R.USE_LOCAL_UDP else R.SIP_PROXY,
        "UDP" if R.USE_LOCAL_UDP else "TLS",
    )
    _set_registered(False)
    return False


NOT_SENT = 0  # send_message's code when nothing left (not registered)


async def do_system_message(target_uri, body_text, extra_headers=None, timeout=15):
    ok, msg, _ = await send_message(target_uri, body_text, extra_headers, timeout)
    return ok, msg


async def send_message(target_uri, body_text, extra_headers=None, timeout=15):
    """do_system_message plus the final SIP code: NOT_SENT, or None when no final
    answer came (timeout, or the signed MESSAGE failed mid-send): the MESSAGE may
    still reach its target."""
    if not registered:
        _LOGGER.warning("do_system_message: not registered, target=%s body=%s", target_uri, body_text)
        return False, "Non registrato", NOT_SENT
    _LOGGER.info("do_system_message: target=%s body=%s headers=%s", target_uri, body_text, extra_headers)
    ftag = _gen("")
    # Come l'app ufficiale (MakeCallModel/SystemMsg): Call-ID = 10 caratteri alfanumerici
    cid = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))

    def _msg(auth=None, seq=1, auth_hdr="Proxy-Authorization"):
        branch = _gen()
        m = (f"MESSAGE {target_uri} SIP/2.0\r\n"
             f"{_via_line(branch)}"
             f"{_route_line()}"
             f"Max-Forwards: 70\r\n"
             f"To: <{target_uri}>\r\n"
             f"From: <sip:{R.SIP_USER}@{R.SIP_DOMAIN}>;tag={ftag}\r\n"
             f"Call-ID: {cid}\r\n"
             f"CSeq: {seq} MESSAGE\r\n"
             f"Contact: {_simple_contact()}\r\n"
             f"User-Agent: {C.USER_AGENT}\r\n"
             f"Mobile-IMEI: {R.DEVICE_IMEI}\r\n"
             f"MyName: {R.DEVICE_NAME}\r\n")
        if extra_headers:
            for k, v in extra_headers.items():
                m += f"{k}: {v}\r\n"
        if auth:
            m += f"{auth_hdr}: {auth}\r\n"
        m += (f"Content-Type: text/plain\r\n"
              f"Content-Length: {_clen(body_text)}\r\n\r\n{body_text}")
        return m

    # On cloud TLS, pre-authenticate outgoing MESSAGE (gate open, status) with
    # the cached proxy challenge so Flexisip accepts on try 1 instead of adding
    # a 65-130 ms 407 round trip. Strictly cloud-only per AGENTS.md; a stale
    # nonce still falls back to the 407 retry loop below.
    init_auth = (
        _make_auth("MESSAGE", target_uri, _proxy_challenge)
        if not R.USE_LOCAL_UDP and _proxy_challenge else None
    )
    try:
        first_answers = await _send_request(_msg(auth=init_auth, seq=_next_cseq()), cid, timeout=timeout)
    except TLSWriteNotSentError:
        raise
    except OSError as e:
        if not R.USE_LOCAL_UDP and (init_auth or isinstance(e, TLSWriteUncertainError)):
            # Either the cloud MESSAGE was pre-authenticated (so delivery is
            # uncertain on any transport error) or bytes were already submitted
            # to the TLS writer before drain failed/timed out: return code=None
            # so hub._door_message() reports DOOR_UNCONFIRMED without retrying.
            return False, f"Send failed after write: {e}", None
        raise
    for r in first_answers:
        code, hdrs, *_ = _parse(r)
        _LOGGER.info("do_system_message: response %s for %s", code, target_uri)
        if code and code < 200:
            continue
        if code in (401, 407):
            ch, auth_hdr = _auth_challenge(code, hdrs)
            if not ch:
                return False, f"Auth vuoto ({code})", code
            _retry_auth(ch, 0, None, cache_proxy=(code == 407))
            auth = _make_auth("MESSAGE", target_uri, ch)
            try:
                answers = await _send_request(
                    _msg(auth=auth, seq=_next_cseq(), auth_hdr=auth_hdr), cid, timeout=timeout)
            except OSError as e:  # the signed MESSAGE may have left before the error
                return False, f"Send failed after the 407: {e}", None
            for r2 in answers:
                c2 = _parse(r2)[0]
                _LOGGER.info("do_system_message: auth response %s for %s", c2, target_uri)
                if c2 and 200 <= c2 < 300:
                    return True, f"OK ({c2})", c2
                if c2 and c2 >= 300:
                    return False, f"Errore: {c2}", c2
            return False, "Timeout", None
        if code and 200 <= code < 300:
            return True, f"OK ({code})", code
        if code and code >= 300:
            return False, f"Errore: {code}", code
    return False, "Timeout", None


# do_call's result when answer_timeout ran out with no final answer. The
# result reads "No answer (8s)": callers match it with startswith(NO_ANSWER).
NO_ANSWER = "No answer"


async def do_call(target=None, silence_limit=None, answer_timeout=None, ring_timeout=None, playback=False):
    """INVITE a SIP target (default: intercom targa 55001).

    silence_limit: solo per la vista in uscita ("Vedi esterno"), vedi media.setup_media.
    answer_timeout: give up (CANCEL) after this many seconds without a final
    answer, instead of 45, and return NO_ANSWER: the caller may try again.
    ring_timeout: the same, sooner, when a 100 Trying came and no 180/183
    followed within this many seconds (a panel that swallowed the INVITE).
    playback: a video message (#55), which a ring may end: see handle_incoming_invite."""
    global playback_cid
    if not registered:
        _LOGGER.error("do_call: NOT registered")
        return False, "Non registrato"
    if in_call or calling or answering():
        _LOGGER.error("do_call: already in call/calling")
        return False, "Già in chiamata"
    if ringing():
        # Una chiamata ora sostituirebbe il media (e le chiavi) dell'anteprima dello squillo.
        return False, "Squillo in corso"

    _set_calling(True)
    target_uri = target or R.INTERCOM
    _LOGGER.info("do_call: target=%s", target_uri)
    ftag = _gen("")
    cid = _gen("call-")
    sdp = build_sdp()
    if trace.ON:
        trace.call_start(cid, incoming=False)
    call_state["call_id"] = cid
    if playback:
        playback_cid = cid
    call_state["from_tag"] = ftag
    call_state["original_target"] = target_uri
    call_state["local_sdp"] = sdp
    call_state["silence_limit"] = silence_limit
    call_state["incoming"] = False
    call_state["info_unsupported"] = False

    vimar_callid = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))
    inv_branch = ""

    def _inv(auth=None, seq=1, auth_hdr="Proxy-Authorization"):
        nonlocal inv_branch
        branch = inv_branch = _gen()
        m = (f"INVITE {target_uri} SIP/2.0\r\n"
             f"{_via_line(branch)}"
             f"{_route_line()}"
             f"Max-Forwards: 70\r\n"
             f"To: <{target_uri}>\r\n"
             f"From: <sip:{R.SIP_USER}@{R.SIP_DOMAIN}>;tag={ftag}\r\n"
             f"Call-ID: {cid}\r\n"
             f"CSeq: {seq} INVITE\r\n"
             f"Contact: {_simple_contact()}"
             f';+sip.instance="<urn:uuid:{R.DEVICE_UUID}>"\r\n'
             f"User-Agent: {C.USER_AGENT}\r\n"
             f"Supported: replaces,outbound,gruu,timer\r\n"
             f"Allow: INVITE,ACK,BYE,CANCEL,OPTIONS,NOTIFY,INFO,MESSAGE,UPDATE\r\n"
             f"Session-Expires: 600;refresher=uas\r\n"
             f"Min-SE: 90\r\n")
        if auth:
            m += f"{auth_hdr}: {auth}\r\n"
        m += (f"Mobile-IMEI: {R.DEVICE_IMEI}\r\n"
              f"MyName: {R.DEVICE_NAME}\r\n"
              f"X-Call-ID: {vimar_callid}\r\n"
              f"Content-Type: application/sdp\r\n"
              f"Content-Length: {_clen(sdp)}\r\n\r\n{sdp}")
        return m

    def _ack(to_tag, seq, branch=None):
        # ACK di un non-2xx: fa parte della transazione dell'INVITE, quindi porta il
        # suo branch (RFC 3261 §17.1.1.3) e la stessa strada (Route fisso). Con un
        # branch nuovo la targa/proxy non lo riconosce e continua a ritrasmettere
        # il 4xx/6xx. ACK del 2xx: transazione nuova, nel dialogo (§13.2.2.4).
        if branch:
            uri, route = target_uri, _route_line()
        else:
            branch = _gen()
            uri, route = _dialog_target(call_state["remote_contact"], target_uri,
                                        call_state["route_set"])
        to_hdr = f"<{target_uri}>"
        if to_tag:
            to_hdr += f";tag={to_tag}"
        return (f"ACK {uri} SIP/2.0\r\n"
                f"{_via_line(branch)}"
                f"{route}"
                f"Max-Forwards: 70\r\n"
                f"To: {to_hdr}\r\n"
                f"From: <sip:{R.SIP_USER}@{R.SIP_DOMAIN}>;tag={ftag}\r\n"
                f"Call-ID: {cid}\r\n"
                f"CSeq: {seq} ACK\r\n"
                f"Content-Length: 0\r\n\r\n")

    async def _cancel():
        # Stessa transazione dell'INVITE in corso: stesso branch, stesso CSeq.
        # Il 487 (o il 200 incrociato) lo chiude poi _close_orphan_invite.
        try:
            await send(f"CANCEL {target_uri} SIP/2.0\r\n"
                       f"{_via_line(inv_branch)}"
                       f"{_route_line()}"
                       f"Max-Forwards: 70\r\n"
                       f"To: <{target_uri}>\r\n"
                       f"From: <sip:{R.SIP_USER}@{R.SIP_DOMAIN}>;tag={ftag}\r\n"
                       f"Call-ID: {cid}\r\n"
                       f"CSeq: {cur_seq} CANCEL\r\n"
                       f"Content-Length: 0\r\n\r\n")
        except Exception as e:  # noqa: BLE001
            # TLS caduto: la chiamata è annullata lo stesso, l'esito torna a chi chiama
            # (prima usciva un'eccezione da do_call).
            _LOGGER.warning("CANCEL non inviato (%s): annullo in locale", e)

    cur_seq, inv_msg, retx, retx_iv, retx_at = 0, "", False, _T1, 0.0
    trying_at, rang = None, False  # for ring_timeout
    early_remote = None  # validated 183 SDP for this transaction (in case 200 omits SDP)

    async def _invite(auth=None, auth_hdr="Proxy-Authorization"):
        nonlocal cur_seq, inv_msg, retx, retx_iv, retx_at, trying_at
        trying_at = None  # a new INVITE (after a challenge): its own 100
        cur_seq = _next_cseq()
        inv_msg = _inv(auth=auth, seq=cur_seq, auth_hdr=auth_hdr)
        await send(inv_msg)
        # UDP: l'INVITE si ritrasmette finché arriva una risposta qualsiasi (Timer A,
        # RFC 3261 §17.1.1.2). Perso il primo, "Vedi esterno" aspettava 45 s.
        retx, retx_iv = bool(R.USE_LOCAL_UDP), _T1
        retx_at = time.monotonic() + retx_iv

    # Register a dedicated response queue BEFORE sending the INVITE and only
    # pop it on exit if it is still ours: if _close_orphan_invite or do_hangup
    # replaces pending_responses[cid] with its own BYE queue, our finally block
    # must never delete the BYE's queue before its cloud 407 challenge arrives.
    q = asyncio.Queue()
    pending_responses[cid] = q
    deadline = time.monotonic() + (answer_timeout or 45)
    auth_tries, last_ch = 0, None

    def _release_q() -> None:
        if pending_responses.get(cid) is q:
            pending_responses.pop(cid, None)

    try:
        # On cloud TLS, pre-authenticate outgoing INVITE with the cached proxy
        # challenge (matching INFO and BYE) to eliminate an unnecessary 407 RTT
        # (~65-130 ms on every outgoing view). Keep auth_tries = 0 so an expired
        # nonce still retries cleanly on 407. Strictly cloud-only per AGENTS.md.
        if not R.USE_LOCAL_UDP and _proxy_challenge:
            await _invite(
                _make_auth("INVITE", target_uri, _proxy_challenge),
                auth_hdr="Proxy-Authorization",
            )
        else:
            await _invite()
        await broadcast("log", "INVITE inviato...")
        if not calling and q.empty():
            await _cancel()
            return False, "Annullata"
        _LOGGER.debug("do_call: cid=%s, q id=%s, pending_keys=%s", cid[:24], id(q), list(pending_responses.keys())[:3])
        while True:
            limit = deadline
            if ring_timeout and trying_at is not None and not rang:
                limit = min(limit, trying_at + ring_timeout)
            if time.monotonic() >= limit:
                break
            _LOGGER.debug("do_call: waiting q.get (qsize=%d, cid_in_pending=%s, q_is_same=%s)",
                           q.qsize(), cid in pending_responses, pending_responses.get(cid) is q)
            try:
                wait = min(3, max(0.01, retx_at - time.monotonic())) if retx else 3
                if answer_timeout or ring_timeout:  # to the deadline, not up to 3 s past it
                    wait = min(wait, max(0.01, limit - time.monotonic()))
                raw = await asyncio.wait_for(q.get(), timeout=wait)
            except TimeoutError:
                if retx and time.monotonic() >= retx_at:
                    await send(inv_msg)
                    retx_iv *= 2
                    retx_at = time.monotonic() + retx_iv
                continue

            if raw is _CANCEL:  # do_hangup durante lo squillo della targa
                await _cancel()
                return False, "Annullata"

            code, hdrs, body, first = _parse(raw)
            if "INVITE" not in hdrs.get("cseq", "INVITE"):
                continue  # non è una risposta all'INVITE (es. il 200 di un CANCEL)
            ttag = _tag(hdrs.get("to", ""))
            _LOGGER.debug("do_call: response %s (body=%dB)", code, len(body) if body else 0)
            retx = False

            if code in (100, 180, 183):
                if code == 100 and trying_at is None:
                    trying_at = time.monotonic()
                elif code != 100:
                    rang = True
                if code == 183 and body:
                    with contextlib.suppress(ValueError):  # media fuori LAN: ignorato
                        early_remote = call_state["remote_sdp"] = _remote_media(body)
                continue

            if code in (401, 407):
                rseq = _cseq_number(hdrs)
                if rseq is None:
                    continue  # no CSeq we can read: not an answer to an INVITE of ours
                await send(_ack(ttag, rseq, _via_branch(hdrs)))
                if rseq != cur_seq:
                    continue  # ritrasmissione di una sfida già soddisfatta: solo l'ACK
                ch, auth_hdr = _auth_challenge(code, hdrs)
                if not ch:
                    _release_q()
                    _set_calling(False)
                    return False, f"Auth vuoto ({code})"
                if not _retry_auth(ch, auth_tries, last_ch, cache_proxy=(code == 407)):
                    _LOGGER.error("INVITE: %d dopo %d tentativi autenticati, mi fermo", code, auth_tries)
                    _release_q()
                    _set_calling(False)
                    return False, f"Autenticazione rifiutata ({code})"
                auth_tries, last_ch = auth_tries + 1, ch
                await _invite(_make_auth("INVITE", target_uri, ch), auth_hdr=auth_hdr)
                continue

            if 200 <= code < 300:
                try:
                    remote = _remote_media(body) if body else early_remote
                except ValueError as e:  # UDP locale: SDP verso indirizzi fuori LAN
                    _LOGGER.error("200 OK rifiutato: %s", e)
                    await _close_orphan_invite(code, hdrs)  # ACK + BYE
                    return False, "SDP rifiutato"
                call_state["to_tag"] = ttag
                call_state["remote_contact"] = _contact_uri(hdrs)
                call_state["route_set"] = _route_set(hdrs, reverse=True)

                async def _annullata(acked: bool):
                    # do_hangup ha azzerato `calling` mentre si lavorava il 200 OK (già
                    # in coda, durante setup_media o subito dopo l'ACK): ha chiuso media e stato
                    # (call_ended), e la chiamata ripartiva lo stesso, senza nessuno
                    # che la chiudesse. Il dialogo aperto dal 200 si chiude con BYE.
                    # Awaited before the loop moves on, so code/hdrs are this response's.
                    await _close_orphan_invite(code, hdrs, ack=not acked)  # noqa: B023
                    await media.stop_media()
                    if call_state["call_id"] == cid:
                        _clear_call_state()
                    return False, "Annullata"

                if not calling:
                    return await _annullata(acked=False)

                # Media first, then the ACK (#130): the panel starts its video when the ACK
                # arrives, and until setup_media sets remote_addr every packet is dropped, so
                # the first IDR (with SPS/PPS) was lost and the picture waited for the next
                # one, 3 s later. Sending media after the 200 and before the ACK is allowed.
                if remote:
                    call_state["remote_sdp"] = remote
                    _LOGGER.info("SDP: audio=%s video=%s", _loggable(remote.get('audio')),
                                 _loggable(remote.get('video')))
                    try:
                        await media.setup_media(remote, SDP._local_crypto_key, SDP._local_video_crypto_key,
                                                silence_limit=call_state["silence_limit"])
                    except Exception:
                        # No ACK has left yet: close the dialog the 200 opened (ACK + BYE)
                        # instead of leaving the panel to retransmit it.
                        _LOGGER.exception("Media setup failed after the 200 OK: closing the call")
                        await _annullata(acked=False)
                        return False, "Media non avviato"
                    if not calling:
                        return await _annullata(acked=False)
                try:
                    await send(_ack(ttag, cur_seq))
                except Exception as e:
                    # Media already started before ACK; roll it back so failed
                    # calls never leave active RTP/STUN/frame_grabber behind.
                    _LOGGER.error("ACK send failed after 200 OK (%s): tearing down media", e)
                    await media.stop_media()
                    if call_state["call_id"] == cid:
                        _clear_call_state()
                    return False, f"ACK non inviato: {e}"
                if not calling:
                    return await _annullata(acked=True)

                _set_in_call(True)
                _set_calling(False)
                if trace.ON:
                    trace.event("call", "connected", trace.ref_of(cid))
                _start_call_media_watchdog(cid)
                await broadcast("call_started", "Connesso!")
                # Request keyframe immediately — best-effort optimization after
                # connection: a send failure here must not turn a connected call
                # into an auto-call failure.
                try:
                    await send_keyframe_request()
                except Exception as e:  # noqa: BLE001
                    _LOGGER.debug("Initial keyframe INFO failed: %s", e)
                _release_q()
                return True, "Connesso!"

            if code >= 300:
                _LOGGER.error("INVITE rejected: %d", code)
                await _close_orphan_invite(code, hdrs)  # ACK nella transazione dell'INVITE
                _release_q()
                _set_calling(False)
                reason = first.split(" ", 2)[2] if first.count(" ") >= 2 else str(code)
                return False, f"{code} {reason}"

        _release_q()
        _set_calling(False)
        stalled = bool(ring_timeout and trying_at is not None and not rang
                       and time.monotonic() < deadline)
        if stalled:
            _LOGGER.warning("INVITE: 100 Trying and no 180 from %s after %.0fs", target_uri, ring_timeout)
        elif answer_timeout:
            _LOGGER.warning("INVITE: no final answer from %s after %.0fs", target_uri, answer_timeout)
        else:
            _LOGGER.error("INVITE timeout (45s) for %s", target_uri)
        await _cancel()  # la targa non resti a squillare (e a rispondere dopo)
        if stalled:
            return False, f"{NO_ANSWER} (no 180 after {ring_timeout:.0f}s)"
        if answer_timeout:
            return False, f"{NO_ANSWER} ({answer_timeout:.0f}s)"
        return False, "Timeout (45s)"
    finally:
        # Ogni uscita dalla transazione — return, timeout o eccezione sollevata
        # da parse_sdp()/setup_media() dopo il 200 OK — deve liberare la nostra
        # coda (senza mai togliere quella di un BYE subentrato) e azzerare `calling`.
        _release_q()
        _set_calling(False)


_background: set[asyncio.Task] = set()


def _spawn(coro, failed: str = "Background SIP task failed") -> asyncio.Task:
    """A task nobody awaits, kept referenced until it is done. `failed` starts
    the error line logged if it raises."""
    t = asyncio.create_task(coro)
    _background.add(t)
    t.add_done_callback(_background.discard)
    t.add_done_callback(
        lambda t: _LOGGER.error("%s: %s", failed, t.exception())
        if not t.cancelled() and t.exception() else None)
    return t


_keyframe_lock = asyncio.Lock()  # an INFO picture_fast_update waits for its answer


async def send_keyframe_request():
    """One picture_fast_update at a time: concurrent ones read the same dialog queue
    and took each other's 407. A request made while one is in flight is dropped;
    media_handler asks again a second later if the IDR does not come. In the ring
    preview only on local UDP: the cloud 40515 answers every INFO there 491 or 501."""
    if _keyframe_lock.locked():
        _LOGGER.debug("Keyframe request dropped: one is in flight")
        return
    if in_call and call_state["call_id"]:
        if call_state.get("info_unsupported"):
            return
    elif R.USE_LOCAL_UDP and early_media():
        if pending_incoming.get("info_unsupported"):
            return
    else:
        return
    async with _keyframe_lock:
        await _send_keyframe_request()


async def _send_keyframe_request():
    """Send SIP INFO picture_fast_update to get a video keyframe (SPS/PPS).

    L'INFO è in-dialog: request-URI = Contact del peer (55100/targa), non
    l'hardcode R.INTERCOM (55001). Gestisce la challenge 407/401 rispedendo
    con Proxy-Authorization (come MESSAGE/INVITE) invece di lasciare il proxy
    a rifiutare a ripetizione ("Stale response 407").

    Anche nell'anteprima dello squillo (dialogo early del nostro 183, RFC 3261 §12.1.1):
    foto, clip e card non aspettano l'IDR della targa (~3 s), e un pacchetto perso
    durante l'anteprima si recupera subito (media_handler._lost)."""
    if in_call and call_state["call_id"]:
        cid, to_uri = call_state["call_id"], call_state.get("original_target") or R.INTERCOM
        to_tag, from_tag = call_state["to_tag"], call_state["from_tag"]
        contact, route_set = call_state.get("remote_contact"), call_state.get("route_set")
    elif early_media():
        p = pending_incoming
        cid, to_uri, to_tag, from_tag = p["cid"], p["caller_uri"], p["caller_tag"], p["my_tag"]
        contact, route_set = p["contact"], p["route_set"]
    else:
        return
    info_target, route = _dialog_target(contact, to_uri, route_set)
    body = ('<?xml version="1.0" encoding="utf-8" ?>'
            '<media_control><vc_primitive><to_encoder>'
            '<picture_fast_update></picture_fast_update>'
            '</to_encoder></vc_primitive></media_control>')
    seq = 0

    def _info(auth=None, auth_hdr="Proxy-Authorization"):
        nonlocal seq
        seq = _next_cseq()
        m = (
            f"INFO {info_target} SIP/2.0\r\n"
            f"{_via_line(_gen())}"
            f"{route}"
            f"Max-Forwards: 70\r\n"
            f"To: <{to_uri}>;tag={to_tag}\r\n"
            f"From: <sip:{R.SIP_USER}@{R.SIP_DOMAIN}>;tag={from_tag}\r\n"
            f"Call-ID: {cid}\r\n"
            f"CSeq: {seq} INFO\r\n")
        if auth:
            m += f"{auth_hdr}: {auth}\r\n"
        m += (f"Content-Type: application/media_control+xml\r\n"
              f"Content-Length: {_clen(body)}\r\n\r\n{body}")
        return m

    # Registra la coda PRIMA di inviare: la risposta arriva sul Call-ID del
    # dialog attivo, che _wait_final consuma; senza questo il reader la scarta
    # come "Stale response".
    pending_responses.setdefault(cid, asyncio.Queue())
    # Già autenticato con l'ultima sfida del proxy: il burst iniziale (8 INFO a
    # 150 ms) faceva 8 volte 407 + INFO ripetuto. Se la sfida è vecchia arriva un
    # 407 stale=true e si rimanda con quella nuova, aspettandone la risposta.
    auth_tries, last_ch = 0, None
    await send(_info(_make_auth("INFO", info_target, _proxy_challenge) if _proxy_challenge else None))
    _LOGGER.debug("Sent INFO picture_fast_update → %s", info_target)

    # Attendi risposta breve; su 407/401 rimanda con auth (al più AUTH_RETRIES).
    #
    # Le risposte che non sono per il nostro INFO (es. il 200 di un BYE, se un
    # hangup concorrente condivide la coda del dialog) vanno restituite alla coda,
    # ma solo **dopo** il ciclo. Fino alla 1.0.6 venivano rimesse in coda subito e
    # rilette al giro successivo: da Python 3.12 `asyncio.wait_for` su una coda già
    # piena non sospende, quindi il ciclo girava senza mai cedere l'event loop fino
    # alla scadenza — Home Assistant fermo 3 secondi, ogni 5 secondi, per tutta la
    # chiamata (misurato: 0,01 s su 3.11, 3,01 s su 3.12 e 3.13).
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 1.5
    foreign: list[str] = []
    try:
        while loop.time() < deadline:
            if not in_call and not early_media():
                # Call/ring ended while waiting for INFO: exit immediately so
                # we neither hold _keyframe_lock nor steal a concurrent BYE's
                # 407/200 response from the shared Call-ID queue.
                break
            try:
                raw = await asyncio.wait_for(
                    pending_responses[cid].get(), timeout=min(0.2, deadline - loop.time())
                )
            except TimeoutError:
                continue
            except KeyError:
                break
            if raw is _CANCEL:  # reset_state, or do_hangup for do_call: not ours
                foreign.append(raw)
                break
            code, hdrs, *_ = _parse(raw)
            cseq = hdrs.get("cseq", "").split()
            if "INFO" not in hdrs.get("cseq", "INFO"):
                foreign.append(raw)
                if not in_call and not early_media():
                    # Put BYE's 407/200 straight back on the queue with 0 ms delay.
                    break
                continue
            if cseq != [str(seq), "INFO"]:
                continue  # risposta a un INFO precedente (es. il 200 dopo un 407): non è la nostra
            if not isinstance(code, int) or code < 200:
                continue
            if code in (401, 407):
                ch, auth_hdr = _auth_challenge(code, hdrs)
                if _retry_auth(ch, auth_tries, last_ch, cache_proxy=(code == 407)):
                    auth_tries, last_ch = auth_tries + 1, ch
                    await send(_info(auth=_make_auth("INFO", info_target, ch), auth_hdr=auth_hdr))
                    _LOGGER.debug("Re-sent INFO with %s after %d", auth_hdr, code)
                    continue  # e si aspetta la risposta di QUESTO INFO (seq nuovo)
            elif code in (405, 501):
                # Peer explicitly refuses SIP INFO picture_fast_update (e.g.
                # 40517 cloud returns 501): stop hammering it on every lost
                # video packet for the remainder of this dialog.
                if cid == call_state.get("call_id"):
                    call_state["info_unsupported"] = True
                elif cid == pending_incoming.get("cid"):
                    pending_incoming["info_unsupported"] = True
                _LOGGER.debug("INFO picture_fast_update unsupported (%d) for call %s: suppressing",
                              code, cid[:24])
            break
    finally:
        queue = pending_responses.get(cid)
        for raw in foreign:
            if queue is None:
                break
            try:
                queue.put_nowait(raw)
            except asyncio.QueueFull:
                break
    # Nota: NON facciamo pop() qui — un do_call/_wait_final concorrente potrebbe
    # possedere la stessa coda. La coda del dialog viene ripulita a hangup.


# Call-IDs currently executing an outgoing BYE (_send_authenticated_bye) and
# those already closed from the peer side by handle_incoming_bye. Tracking by
# Call-ID instead of checking `call_state["call_id"] == cid` ensures a new call
# starting concurrently never aborts the previous call's 407 BYE retry.
_active_byes: set[str] = set()
_peer_closed_cids: set[str] = set()


async def _send_authenticated_bye(
    cid: str,
    target_uri: str,
    route: str,
    to_hdr: str,
    from_hdr: str,
    *,
    timeout: float = 5.0,
    on_sent=None,
    start_cseq: int | None = None,
) -> None:
    """Send an in-dialog BYE, pre-authenticating with any cached proxy challenge
    and retrying on 401/407 within ``timeout`` and AUTH_RETRIES.

    Vimar's cloud Flexisip proxy challenges in-dialog BYE with 407 (or 401):
    unauthenticated BYEs left the entrance panel busy until its own timeout
    (486 on the next call). Shared by do_hangup, _close_orphan_invite, and
    crossed-200-OK glare cleanup."""
    first_cseq = start_cseq

    def _bye_msg(auth=None, auth_hdr="Proxy-Authorization"):
        nonlocal first_cseq
        if first_cseq is not None:
            # Advance the global counter at least past start_cseq so a 401/407
            # retry never reuses the initial BYE's CSeq number.
            seq = _next_cseq(min_seq=first_cseq)
            first_cseq = None
        else:
            seq = _next_cseq()
        m = (f"BYE {target_uri} SIP/2.0\r\n"
             f"{_via_line(_gen())}"
             f"{route}"
             f"Max-Forwards: 70\r\n"
             f"To: {to_hdr}\r\n"
             f"From: {from_hdr}\r\n"
             f"Call-ID: {cid}\r\n"
             f"CSeq: {seq} BYE\r\n"
             f"User-Agent: {C.USER_AGENT}\r\n")
        if auth:
            m += f"{auth_hdr}: {auth}\r\n"
        return m + "Content-Length: 0\r\n\r\n"

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    auth = _make_auth("BYE", target_uri, _proxy_challenge) if _proxy_challenge else None
    auth_hdr = "Proxy-Authorization"
    auth_tries, last_ch = 0, None
    sent_cb = on_sent
    # Own a dedicated response queue for the full BYE + 401/407 retry cycle so
    # an enclosing do_call()'s finally block cannot delete it before 407 lands.
    bye_q = asyncio.Queue()
    pending_responses[cid] = bye_q
    _active_byes.add(cid)
    try:
        while cid not in _peer_closed_cids:
            rem = deadline - loop.time()
            if rem <= 0:
                break
            # Come le altre non-INVITE: su UDP ritrasmesso finché la targa risponde.
            resps = await _send_request(
                _bye_msg(auth=auth, auth_hdr=auth_hdr), cid, timeout=rem,
                on_sent=sent_cb, queue=bye_q, keep_queue=True)
            sent_cb = None
            final = None
            for r in resps:
                code, hdrs, *_ = _parse(r)
                if isinstance(code, int) and code >= 200:
                    final = (code, hdrs)
            if final is None:
                _LOGGER.info("BYE senza risposta finale (call %s)", cid[:24])
                break
            code, hdrs = final
            if code in (401, 407):
                ch, next_hdr = _auth_challenge(code, hdrs)
                if _retry_auth(ch, auth_tries, last_ch, cache_proxy=(code == 407)) and cid not in _peer_closed_cids:
                    auth_tries, last_ch = auth_tries + 1, ch
                    auth_hdr = next_hdr
                    auth = _make_auth("BYE", target_uri, ch)
                    _LOGGER.debug("Re-sending BYE with %s after %d", auth_hdr, code)
                    continue
                _LOGGER.info("BYE rifiutato (%d, call %s)", code, cid[:24])
                break
            _LOGGER.info("BYE risposta %d (call %s)", code, cid[:24])
            break
    except Exception as e:  # noqa: BLE001
        # Connessione caduta (TLS cloud in riconnessione): la chiamata si chiude
        # comunque qui. Prima restava in_call per sempre, col media acceso, il timer
        # di durata massima già annullato e il citofono sordo (486 a ogni squillo).
        _LOGGER.warning("BYE non inviato (%s): chiudo la chiamata in locale", e)
    finally:
        if sent_cb is not None:
            sent_cb()
        if pending_responses.get(cid) is bye_q:
            pending_responses.pop(cid, None)
        _active_byes.discard(cid)
        _peer_closed_cids.discard(cid)


_local_hangup = False


def local_hangup() -> bool:
    """True while do_hangup() is ending the current call locally."""
    return _local_hangup


def _bye_of_the_call() -> tuple[str, str, str, str, str]:
    """What the BYE of the current call needs, for _send_authenticated_bye."""
    to_uri = call_state.get("original_target") or R.INTERCOM
    target_uri, route = _dialog_target(call_state.get("remote_contact"), to_uri,
                                       call_state.get("route_set"))
    to_hdr = f"<{to_uri}>"
    if ttag := call_state["to_tag"]:
        to_hdr += f";tag={ttag}"
    ftag = call_state["from_tag"] or local_tag or _gen("")
    return (call_state["call_id"], target_uri, route, to_hdr,
            f"<sip:{R.SIP_USER}@{R.SIP_DOMAIN}>;tag={ftag}")


async def do_hangup(on_local_end=None):
    """End the call: at once locally, then wait for the BYE's answer.

    on_local_end: called once the call has ended locally (media off,
    call_ended broadcast) and the BYE has left, before that wait.
    """
    global _local_hangup
    if calling and (q := pending_responses.get(call_state["call_id"])):
        # "Annulla" mentre la targa squilla: do_call manda il CANCEL ed esce. Fino
        # alla 1.0.9 do_call restava in attesa e, al 200 OK, la chiamata partiva
        # lo stesso dopo il riaggancio.
        q.put_nowait(_CANCEL)
    _local_hangup = True
    try:
        _set_calling(False)
        if not in_call or not call_state["call_id"]:
            _set_in_call(False)
            local_only = True
        else:
            local_only = False
    finally:
        _local_hangup = False
    if local_only:
        if not ringing():  # non spegnere l'anteprima di uno squillo
            await media.stop_media()
        await broadcast("call_ended", "Chiamata terminata")
        if on_local_end:
            on_local_end()
        return

    bye = _bye_of_the_call()
    cid = bye[0]

    # INFO: nei log del campo si deve leggere chi ha chiuso, noi o il citofono.
    _LOGGER.info("BYE inviato da Home Assistant (call %s)", cid[:24])
    # La chiamata è finita quando il BYE parte (RFC 3261 §15.1.1), non quando
    # risponde: media spento e stato idle subito. Fino alla 1.0.10 si aspettava la
    # risposta, e sul cloud un BYE non autenticato o senza risposta teneva la card
    # "in chiamata" per 5 s. call_state resta finché il BYE finisce, così un BYE
    # incrociato della targa trova ancora il dialogo (200, non 481).
    _local_hangup = True
    try:
        _set_in_call(False)
    finally:
        _local_hangup = False
    _cancel_call_media_watchdog()
    try:
        await media.stop_media()
        await broadcast("call_ended", "Chiamata terminata")
        await _send_authenticated_bye(*bye, on_sent=on_local_end)
    finally:
        if call_state["call_id"] == cid:
            # Altrimenti BYE incrociati: handle_incoming_bye ha già ripulito, o è già
            # arrivato altro (l'anteprima di uno squillo, un'altra chiamata).
            _clear_call_state()


def _clear_call_state() -> None:
    _cancel_call_media_watchdog()
    call_state.update(call_id=None, from_tag=None, to_tag=None, remote_contact=None,
                      remote_sdp=None, original_target=None, route_set=None, local_sdp=None,
                      silence_limit=None, incoming=None, info_unsupported=False)


async def do_options(target=None):
    if not registered:
        return False, "Non registrato"
    target = target or R.INTERCOM
    ftag = _gen("")
    cid = _gen("opt-")

    def _msg(auth=None, seq=1, auth_hdr="Proxy-Authorization"):
        branch = _gen()
        m = (f"OPTIONS {target} SIP/2.0\r\n"
             f"{_via_line(branch)}"
             f"{_route_line()}"
             f"Max-Forwards: 70\r\n"
             f"To: <{target}>\r\n"
             f"From: <sip:{R.SIP_USER}@{R.SIP_DOMAIN}>;tag={ftag}\r\n"
             f"Call-ID: {cid}\r\n"
             f"CSeq: {seq} OPTIONS\r\n"
             f"User-Agent: {C.USER_AGENT}\r\n"
             f"Accept: application/sdp\r\n")
        if auth:
            m += f"{auth_hdr}: {auth}\r\n"
        return m + "Content-Length: 0\r\n\r\n"

    try:
        pending_responses.setdefault(cid, asyncio.Queue())
        await send(_msg(seq=_next_cseq()))
        for r in await _wait_final(cid):
            code, hdrs, *_ = _parse(r)
            if code and code < 200:
                continue
            if code in (401, 407):
                ch, auth_hdr = _auth_challenge(code, hdrs)
                if not ch:
                    return False, "Auth vuoto"
                pending_responses.setdefault(cid, asyncio.Queue())
                await send(_msg(auth=_make_auth("OPTIONS", target, ch), seq=_next_cseq(), auth_hdr=auth_hdr))
                for r2 in await _wait_final(cid):
                    c2 = _parse(r2)[0]
                    if c2 and c2 < 200:
                        continue  # 100 Trying: the final answer follows
                    if c2 and 200 <= c2 < 300:
                        return True, f"OK: {c2}"
                    return False, f"Errore: {c2}"
                return False, "Timeout"
            if code and 200 <= code < 300:
                return True, f"OK: {code}"
            if code and code >= 300:
                return False, f"Errore: {code}"
        return False, "Timeout"
    finally:
        pending_responses.pop(cid, None)


# ─── Incoming SIP ───────────────────────────────────────────────────

pending_incoming = {
    "active": False, "cid": None, "branch": None, "from_hdr": None, "to_hdr": None,
    "cseq": None, "via_block": None, "my_tag": None,
    "caller_uri": None, "caller_tag": None, "body": None,
    "sdp": None, "early": False, "resp": None,
    "contact": None, "route_set": None,   # remote target e route set del dialogo (UAS)
    "info_unsupported": False,
    "cancelled": False, "cancelled_elsewhere": False,
}
_PENDING_INITIAL = dict(pending_incoming)  # what reset_state puts back


async def handle_incoming_invite(raw):
    _, hdrs, body, first = _parse(raw)
    from_hdr = hdrs.get("from", "?")
    cid = _call_id(hdrs)
    via_block = _via_block(hdrs)
    to_hdr = hdrs.get("to", "")
    cseq = hdrs.get("cseq", "1 INVITE")

    if in_call and cid == call_state["call_id"] and _tag(to_hdr):
        # re-INVITE nel dialogo (refresh di sessione, cambio media): la stessa
        # chiamata, non uno squillo. Fino alla 1.0.9 riceveva il 200 del primo
        # INVITE (CSeq sbagliato) o, su una chiamata in uscita, 180 + 603: la
        # targa resta senza risposta al suo re-INVITE e chiude la chiamata.
        try:
            remote = _remote_media(body) if body else None
        except ValueError as e:  # SDP inaccettabile (media fuori LAN): la chiamata resta com'è
            _LOGGER.error("re-INVITE rifiutato: %s", e)
            await send(f"SIP/2.0 488 Not Acceptable Here\r\n{via_block}To: {to_hdr}\r\nFrom: {from_hdr}\r\n"
                       f"Call-ID: {cid}\r\nCSeq: {cseq}\r\nContent-Length: 0\r\n\r\n")
            return
        sdp = call_state.get("local_sdp")
        keys = (SDP._local_crypto_key, SDP._local_video_crypto_key)
        if not sdp or not _answer_fits(sdp, remote):
            # The re-offer adds, drops or declines a line: the old answer no
            # longer has the offer's m-lines (RFC 3264 section 8). The keys
            # the media already sends with stay: a new key in the answer and
            # the old one in srtp_tx would make our audio undecryptable.
            sdp = call_state["local_sdp"] = build_sdp(remote, reuse_keys=True)
        rr = _rr_block(_route_set(hdrs))
        await send(f"SIP/2.0 200 OK\r\n{via_block}{rr}To: {to_hdr}\r\nFrom: {from_hdr}\r\n"
                   f"Call-ID: {cid}\r\nCSeq: {cseq}\r\nContact: {_dialog_contact()}\r\n"
                   f"Content-Type: application/sdp\r\n"
                   f"Content-Length: {_clen(sdp)}\r\n\r\n{sdp}")
        rekeyed = keys != (SDP._local_crypto_key, SDP._local_video_crypto_key)
        if remote and (remote != call_state["remote_sdp"] or rekeyed):
            # rekeyed: a line turned to SRTP (or back) and got a key it had
            # not: the media must encrypt with what the answer says.
            call_state["remote_sdp"] = remote
            await media.setup_media(remote, SDP._local_crypto_key, SDP._local_video_crypto_key,
                                    silence_limit=call_state["silence_limit"])
            _spawn(send_keyframe_request(), "Keyframe request")
        return

    if _tag(to_hdr):
        # In-dialog re-INVITE (To-tag present, RFC 3261 §12.2.2) for a dialog
        # that is no longer active (e.g. a late session-timer refresh arriving
        # after hangup): never trigger a phantom doorbell ring; reply 481
        # preserving the existing To-tag verbatim.
        _LOGGER.info("Incoming stale in-dialog INVITE (cid=%s): 481", cid[:24])
        await send(f"SIP/2.0 481 Call/Transaction Does Not Exist\r\n"
                   f"{via_block}To: {to_hdr}\r\nFrom: {from_hdr}\r\n"
                   f"Call-ID: {cid}\r\nCSeq: {cseq}\r\nContent-Length: 0\r\n\r\n")
        return

    if cid == pending_incoming["cid"]:
        if _via_branch(hdrs) != pending_incoming["branch"]:
            # Stesso Call-ID, altro branch: il relay cloud biforca lo squillo (due INVITE
            # a pochi ms, non una ritrasmissione: T1 = 500 ms) e poi annulla il ramo
            # doppio ~70 ms dopo il nostro 200 OK (m4r1k, 40517 cloud). Il secondo ramo
            # è una richiesta «merged» (RFC 3261 §8.2.2.2): 482 sul suo Via, e lo
            # squillo resta quello del primo.
            _LOGGER.info("INVITE biforcato (cid=%s): 482 al secondo ramo", cid[:24])
            await send(f"SIP/2.0 482 Loop Detected\r\n{via_block}To: {to_hdr};tag={_gen('')}\r\n"
                       f"From: {from_hdr}\r\nCall-ID: {cid}\r\nCSeq: {cseq}\r\nContent-Length: 0\r\n\r\n")
            return
        # Ritrasmissione UDP dello stesso INVITE: stessa risposta, non un nuovo squillo.
        # Dopo la risposta riceve di nuovo il 200 OK (perso via UDP); dopo un rifiuto,
        # un CANCEL o lo scadere dello squillo di nuovo quella risposta finale: senza,
        # la targa ritrasmetteva fino a scadere e il PBX teneva lo squillo aperto.
        resp = pending_incoming["resp"] or ""
        if ringing() or (in_call and call_state.get("call_id") == cid) or resp.startswith(
                ("SIP/2.0 4", "SIP/2.0 5", "SIP/2.0 6")):
            await send(resp)
        return

    async def _refused_while_closing() -> bool:
        """The ring was cancelled while we closed the call it takes the place of."""
        if pending_incoming["cid"] != cid or not pending_incoming["cancelled"]:
            return False
        _LOGGER.info("Ring %s cancelled while the call before it was closing", cid[:24])
        resp = (f"SIP/2.0 487 Request Terminated\r\n{via_block}To: {to_hdr};tag={_gen('')}\r\n"
                f"From: {from_hdr}\r\nCall-ID: {cid}\r\nCSeq: {cseq}\r\n"
                f"Content-Length: 0\r\n\r\n")
        pending_incoming["resp"] = resp
        await send(resp)
        return True

    if in_call and not calling and not ringing() and call_state["call_id"] == playback_cid:
        # Somebody is at the door while a video message plays (#55): the ring wins.
        # No 486, and the recording is closed with its BYE in the background.
        _LOGGER.info("Ring while a video message plays: closing the message")
        bye = _bye_of_the_call()
        _set_in_call(False)
        _clear_call_state()
        pending_incoming.update(cid=cid, branch=_via_branch(hdrs), resp=None,
                                cancelled=False, cancelled_elsewhere=False)
        _spawn(_send_authenticated_bye(*bye), "BYE of the video message failed")
        await media.stop_media()
        await broadcast("call_ended", "Chiamata terminata")
        if await _refused_while_closing():
            return

    if not R.USE_LOCAL_UDP and in_call and not calling and not ringing():
        # Cloud-only belt-and-suspenders recovery when a remote BYE was lost on
        # the cloud relay: a single-bus Vimar panel cannot be talking to us AND
        # originating a brand-new INVITE at the same time. Only preempt when
        # the incoming caller matches the active call's panel AND RTP has
        # already flowed and been completely dead for >= DEAD_CALL_PREEMPT_S
        # (never trips on echoes of a live outgoing call or a second panel on a
        # multi-entrance gateway). Left off on local UDP to avoid changing LAN
        # panel behavior without 40507 hardware testing.
        incoming_panel = media.panel_id(_angle_uri(from_hdr))
        active_panel = media.panel_id(call_state.get("original_target"))
        rx_age = media.last_rx_age()
        if (incoming_panel and incoming_panel == active_panel
                and rx_age is not None and rx_age >= DEAD_CALL_PREEMPT_S):
            _LOGGER.warning(
                "New INVITE from same panel %s while active call %s has had "
                "no RTP for %.1f s: closing dead call and accepting ring",
                incoming_panel, (call_state.get("call_id") or "")[:24], rx_age,
            )
            _set_in_call(False)
            _clear_call_state()
            # Ours before the first await: the relay's second branch comes a few
            # ms later and must find the ring taken (482), not take it itself.
            pending_incoming.update(cid=cid, branch=_via_branch(hdrs), resp=None,
                                    cancelled=False, cancelled_elsewhere=False)
            await media.stop_media()
            await broadcast("call_ended", "Chiamata terminata (nessun media)")
            if await _refused_while_closing():
                return

    if ringing() or answering() or in_call or calling:
        # Occupato (un'altra targa mentre questa squilla, o durante una chiamata):
        # 486 e basta. Prima sovrascriveva lo squillo in corso (che restava senza
        # risposta finale) e, in chiamata, finiva in un 603: un 6xx fa annullare al
        # PBX la chiamata anche verso il Tab e gli altri telefoni (RFC 3261 §16.7).
        _LOGGER.info("Incoming INVITE from %s refused (486 Busy Here): "
                     "in_call=%s calling=%s ringing=%s",
                     _angle_uri(from_hdr), in_call, calling, ringing())
        await send(f"SIP/2.0 486 Busy Here\r\n{via_block}To: {to_hdr};tag={_gen('')}\r\n"
                   f"From: {from_hdr}\r\nCall-ID: {cid}\r\nCSeq: {cseq}\r\n"
                   f"Content-Length: 0\r\n\r\n")
        return

    caller_tag = _tag(from_hdr)
    caller_uri = _angle_uri(from_hdr)

    _LOGGER.info("Incoming INVITE from %s", caller_uri)
    if trace.ON:
        trace.call_start(cid, incoming=True)

    my_tag = _gen("")

    old_timer = pending_incoming.pop("timer", None)
    if old_timer:
        old_timer.cancel()
    pending_incoming.update(
        active=True, cid=cid, branch=_via_branch(hdrs), from_hdr=from_hdr, to_hdr=to_hdr,
        cseq=cseq, via_block=via_block, my_tag=my_tag,
        caller_uri=caller_uri, caller_tag=caller_tag, body=body,
        sdp=None, early=False, info_unsupported=False,
        cancelled=False, cancelled_elsewhere=False, peer_ended=False,
        # RFC 3261 §12.1.1 (UAS): remote target = Contact dell'INVITE, route set =
        # i suoi Record-Route nell'ordine in cui stanno.
        contact=_contact_uri(hdrs) or caller_uri, route_set=_route_set(hdrs),
    )

    rr = _rr_block(pending_incoming["route_set"])
    head = (f"{via_block}{rr}To: {to_hdr};tag={my_tag}\r\nFrom: {from_hdr}\r\n"
            f"Call-ID: {cid}\r\nCSeq: {cseq}\r\n"
            f"Contact: {_dialog_contact()}\r\n")
    if body and not (in_call or calling):
        # Early media: 183 con il nostro SDP → la targa manda il video già
        # durante lo squillo (l'"anteprima" dell'app VIEW), senza rispondere.
        # Il 200 OK riusa questo SDP e le sue chiavi SRTP. Mai durante una
        # nostra chiamata: setup_media sostituirebbe il suo media.
        # Set up media BEFORE sending 183 (matching #130 in do_call): the panel
        # starts streaming as soon as 183 arrives, and until setup_media sets
        # remote_addr every opening packet (including SPS/PPS/IDR) is dropped.
        sdp = build_sdp(parse_sdp(body))
        resp = (f"SIP/2.0 183 Session Progress\r\n{head}"
                f"Content-Type: application/sdp\r\n"
                f"Content-Length: {_clen(sdp)}\r\n\r\n{sdp}")
        pending_incoming.update(sdp=sdp, early=True, resp=resp)
        try:
            await media.setup_media(_remote_media(body), SDP._local_crypto_key,
                                    SDP._local_video_crypto_key, early=True)
        except Exception:  # SDP anomalo: niente anteprima, ma il campanello deve suonare
            _LOGGER.exception("Anteprima dello squillo non avviata")
            await media.stop_media()
            pending_incoming["early"] = False  # la risposta farà un setup_media normale
        if not ringing(cid) or in_call:
            if not in_call:
                await media.stop_media()  # CANCEL arrivato mentre il video partiva
            return
        if pending_incoming["early"]:
            try:
                await send(resp)
            except Exception:
                # Provisional 183 never left: close this unestablished ring so
                # pending_incoming["active"] cannot stay stuck True forever.
                if ringing(cid):
                    await _end_ring()
                else:
                    await media.stop_media()
                raise
            if not ringing(cid) and not in_call:
                await media.stop_media()
                return
            if R.USE_LOCAL_UDP:
                _spawn(_watch_ring_media(cid))
        else:
            resp = f"SIP/2.0 180 Ringing\r\n{head}Content-Length: 0\r\n\r\n"
            pending_incoming.update(sdp=None, resp=resp)
            try:
                await send(resp)
            except Exception:
                if ringing(cid):
                    await _end_ring()
                raise
    else:
        resp = f"SIP/2.0 180 Ringing\r\n{head}Content-Length: 0\r\n\r\n"
        pending_incoming["resp"] = resp
        try:
            await send(resp)
        except Exception:
            if ringing(cid):
                await _end_ring()
            raise

    if not ringing(cid):
        return
    # CANCEL perso (UDP, riavvio del PBX): l'anteprima non deve restare accesa per sempre.
    pending_incoming["timer"] = asyncio.get_running_loop().call_later(
        RING_MAX_S, lambda: _spawn(_ring_timeout(cid), "Ring timeout failed"))
    if trace.ON:
        trace.event("call", "ring", trace.ref_of(cid))
    await broadcast("ring", f"Chiamata da: {caller_uri}")


def _remote_media(body: str) -> dict:
    """SDP remoto da usare per il media. In UDP locale solo indirizzi della LAN:
    lì un INVITE si falsifica, e il media (anche il nostro microfono) andrebbe
    dove dice l'SDP. Col cloud il media passa dai relay Vimar, pubblici."""
    remote = parse_sdp(body)
    ips = {remote.get("conn"), remote["audio"].get("ip"), remote["video"].get("ip")} - {"", None}
    if R.USE_LOCAL_UDP and not all(validate.is_private_host(ip) for ip in ips):
        raise ValueError(f"media verso indirizzi fuori LAN rifiutato: {sorted(ips)}")
    return remote


def _final(p: dict, status: str) -> str:
    """Risposta finale senza corpo all'INVITE dello squillo `p` (603, 480, 487, 488).
    Va anche in pending_incoming["resp"], per l'INVITE ritrasmesso (UDP)."""
    pending_incoming["resp"] = resp = (
        f"SIP/2.0 {status}\r\n"
        f"{p['via_block']}To: {p['to_hdr']};tag={p['my_tag']}\r\nFrom: {p['from_hdr']}\r\n"
        f"Call-ID: {p['cid']}\r\nCSeq: {p['cseq']}\r\n"
        f"Content-Length: 0\r\n\r\n")
    return resp


def _close_ring() -> None:
    """Squillo non più in corso: timer dei 90 s annullato, niente anteprima attesa."""
    timer = pending_incoming.pop("timer", None)
    if timer:
        timer.cancel()
    pending_incoming.update(active=False, early=False, sdp=None)


def ringing(cid=None) -> bool:
    """Squillo in corso (se cid è dato: proprio quello)."""
    p = pending_incoming
    return p["active"] and (cid is None or p["cid"] == cid)


def early_media() -> bool:
    """Anteprima video dello squillo in corso."""
    return pending_incoming["active"] and pending_incoming["early"]


async def _ring_timeout(cid) -> None:
    if ringing(cid) and not in_call:
        # Risposta finale anche qui: se il CANCEL si è solo perso, la targa smette.
        await do_decline_incoming("480 Temporarily Unavailable", msg="Squillo scaduto")


def _rx_packets() -> int:
    return sum(p.pkt_count for p in (media.audio_proto, media.video_proto) if p is not None)


# Active-call RTP inactivity watchdog: if a call already received RTP from the
# panel and then receives zero audio AND zero video packets for CALL_MEDIA_GAP_S,
# the panel already hung up and its BYE was lost (e.g. cloud relay drop).
# Preempt threshold when the SAME panel sends a brand-new INVITE while media on
# the current dialog is dead.
CALL_MEDIA_POLL_S = 1.0
CALL_MEDIA_GAP_S = 8.0
# Cloud-only deadline when a confirmed call with negotiated receive media never
# receives its first RTP packet (avoids waiting for the 300 s hub safety cap).
CALL_FIRST_MEDIA_TIMEOUT_S = 15.0
DEAD_CALL_PREEMPT_S = 1.0
_call_media_task: asyncio.Task | None = None


def _has_negotiated_rx_media(remote_sdp: dict | None) -> bool:
    """Whether ``remote_sdp`` negotiated at least one active, non-refused
    stream that should deliver RTP to us (port > 0, refused is falsy, and
    remote direction neither inactive nor recvonly)."""
    if not isinstance(remote_sdp, dict):
        return False
    for kind in ("audio", "video"):
        section = remote_sdp.get(kind)
        if (
            isinstance(section, dict)
            and not section.get("refused")
            and (section.get("port") or 0) > 0
        ):
            direction = (section.get("dir") or "sendrecv").lower()
            if direction not in ("inactive", "recvonly"):
                return True
    return False


def _cancel_call_media_watchdog() -> None:
    global _call_media_task
    task, _call_media_task = _call_media_task, None
    try:
        current = asyncio.current_task()
    except RuntimeError:
        current = None
    # Never cancel ourselves when the watchdog itself is running do_hangup(),
    # otherwise the next suspending await (media.stop_media / BYE) raises
    # CancelledError and leaves dialog teardown incomplete.
    if task is not None and task is not current and not task.done():
        task.cancel()


def _start_call_media_watchdog(cid: str) -> None:
    global _call_media_task
    _cancel_call_media_watchdog()
    if R.USE_LOCAL_UDP:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    _call_media_task = _spawn(_watch_call_media(cid), "Call media watchdog failed")


async def _watch_call_media(cid: str) -> None:
    """Cloud-only active-call media watchdog: closes a call if panel RTP starts
    flowing and then stops dead for CALL_MEDIA_GAP_S (preventing a lost cloud
    BYE from leaving HA stuck in_call=True), if negotiated receive media never
    arrives within CALL_FIRST_MEDIA_TIMEOUT_S, or if an offerless incoming
    cloud INVITE never receives its ACK SDP within CALL_FIRST_MEDIA_TIMEOUT_S."""
    if R.USE_LOCAL_UDP:
        return
    ack_wait = 0.0
    last, quiet, no_media = _rx_packets(), 0.0, 0.0
    try:
        while in_call and call_state.get("call_id") == cid:
            await asyncio.sleep(CALL_MEDIA_POLL_S)
            if not in_call or call_state.get("call_id") != cid:
                return
            if (call_state.get("incoming")
                    and call_state.get("remote_sdp") is None):
                ack_wait += CALL_MEDIA_POLL_S
                if ack_wait >= CALL_FIRST_MEDIA_TIMEOUT_S:
                    _LOGGER.warning("Missing delayed-offer ACK SDP, closing cloud call")
                    await do_hangup()
                    return
                continue
            n = _rx_packets()
            if n == 0:
                quiet = 0.0
                if _has_negotiated_rx_media(call_state.get("remote_sdp")):
                    no_media += CALL_MEDIA_POLL_S
                    if no_media >= CALL_FIRST_MEDIA_TIMEOUT_S and in_call and call_state.get("call_id") == cid:
                        _LOGGER.warning(
                            "No call media received within %.0f s (cid=%s): closing dead cloud call",
                            no_media, cid[:24],
                        )
                        await do_hangup()
                        return
            else:
                no_media = 0.0
                quiet = quiet + CALL_MEDIA_POLL_S if n == last else 0.0
                if quiet >= CALL_MEDIA_GAP_S and in_call and call_state.get("call_id") == cid:
                    _LOGGER.warning(
                        "Call media stopped for %.0f s (cid=%s): closing dead call",
                        quiet, cid[:24],
                    )
                    await do_hangup()
                    return
            last = n
    except asyncio.CancelledError:
        pass


async def _watch_ring_media(cid) -> None:
    """End the ring when the panel's preview stops: that is the panel giving up.
    Armed only once some RTP arrived, so a panel that sends no preview keeps
    RING_MAX_S. The 480 is for a CANCEL that got lost while the panel still rings."""
    last, quiet = _rx_packets(), 0.0
    while ringing(cid) and early_media() and not in_call:
        await asyncio.sleep(RING_MEDIA_POLL_S)
        n = _rx_packets()
        quiet = quiet + RING_MEDIA_POLL_S if n == last and n else 0.0
        last = n
        if quiet >= RING_MEDIA_GAP_S and ringing(cid) and not in_call:
            _LOGGER.info("Ring preview stopped for %.0f s: the panel gave up", quiet)
            await do_decline_incoming("480 Temporarily Unavailable", msg="Squillo terminato dalla targa")
            return


_answering_cid: str | None = None
_pending_ack_sdp: tuple[str, str] | None = None


def answering(cid: str | None = None) -> bool:
    """True while do_answer_incoming() is sending 200 OK for an incoming ring
    (bridging the transient window after _close_ring() and before in_call=True)."""
    return bool(_answering_cid) and (cid is None or _answering_cid == cid)


async def do_answer_incoming():
    global _answering_cid, _pending_ack_sdp
    if not ringing():
        return False, "Nessuna chiamata in arrivo"

    # Copia e chiusura dello squillo PRIMA del primo await: due risposte
    # ravvicinate (timer del messaggio + "Rispondi") non mandano due 200 OK.
    p = dict(pending_incoming)
    _close_ring()
    _answering_cid = p["cid"]
    _pending_ack_sdp = None
    if trace.ON:
        trace.event("call", "answer", trace.ref_of(p["cid"]))
    try:
        remote = None
        if p["body"]:
            try:
                remote = _remote_media(p["body"])
            except ValueError as e:
                # SDP inaccettabile (UDP locale, media fuori LAN): 488 e niente chiamata.
                # Prima il 200 OK partiva e la chiamata restava in piedi senza media.
                _LOGGER.error("Risposta rifiutata: %s", e)
                with contextlib.suppress(Exception):
                    await send(_final(p, "488 Not Acceptable Here"))
                await _end_ring()
                await broadcast("ring_ended", "SDP rifiutato")
                return False, "SDP rifiutato"
        # con early media: stesso SDP/chiavi del 183
        sdp = p["sdp"] or build_sdp(parse_sdp(p["body"]) if p.get("body") else None)
        rr = _rr_block(p.get("route_set"))
        resp = (
            f"SIP/2.0 200 OK\r\n"
            f"{p['via_block']}{rr}To: {p['to_hdr']};tag={p['my_tag']}\r\nFrom: {p['from_hdr']}\r\n"
            f"Call-ID: {p['cid']}\r\nCSeq: {p['cseq']}\r\n"
            f"Contact: {_dialog_contact()}\r\n"
            f"Content-Type: application/sdp\r\n"
            f"Content-Length: {_clen(sdp)}\r\n\r\n{sdp}")
        pending_incoming["resp"] = resp  # per le ritrasmissioni dell'INVITE

        # Il 200 parte una volta e la chiamata non dipende dall'ACK: sul relay cloud
        # Vimar l'ACK del nostro 200 non arriva MAI, anche a chiamata perfetta (m4r1k,
        # 40517, 28/09). Un «niente ACK → BYE» (Timer H) chiuderebbe ogni chiamata
        # cloud dopo ~32 s; su UDP l'INVITE ritrasmesso riceve di nuovo `resp`.
        try:
            await send(resp)
        except Exception as e:  # connessione caduta: niente chiamata, niente anteprima orfana
            if p["early"]:
                await media.stop_media()
            # Lo squillo è chiuso: senza ring_ended l'hub resta "in squillo" e il prossimo
            # non lancia evento né webhook.
            await broadcast("ring_ended", "Risposta non inviata")
            return False, f"Risposta non inviata: {e}"

        if not answering(p["cid"]) or pending_incoming.get("cid") != p["cid"]:
            return False, "Chiamata terminata"
        if pending_incoming.get("peer_ended"):
            if p["early"]:
                await media.stop_media()
            await broadcast("ring_ended", "Chiamata terminata")
            return False, "Chiamata terminata"
        if pending_incoming.get("cancelled"):
            # Glare race: CANCEL arrived on our exact branch while send(200 OK)
            # awaited. Never enter in_call; tear down early media, send a BYE in
            # case the remote side accepted our crossed 200 OK, and tell the hub so
            # RING_ELSEWHERE_SETTLE arms when cause=200 was present.
            elsewhere = bool(pending_incoming.get("cancelled_elsewhere"))
            _LOGGER.info("Incoming CANCEL crossed our 200 OK in flight (cid=%s, elsewhere=%s)",
                         p["cid"][:24], elsewhere)
            if p["early"]:
                await media.stop_media()
            target_uri, route = _dialog_target(
                p["contact"] or p["caller_uri"], p["caller_uri"], p["route_set"])
            to_hdr = f"<{p['caller_uri']}>" + (f";tag={p['caller_tag']}" if p["caller_tag"] else "")
            from_hdr = f"<sip:{R.SIP_USER}@{R.SIP_DOMAIN}>;tag={p['my_tag']}"
            _spawn(
                _send_authenticated_bye(p["cid"], target_uri, route, to_hdr, from_hdr),
                "Crossed 200 OK BYE failed",
            )
            msg = ANSWERED_ELSEWHERE if elsewhere else "Chiamata cancellata"
            await broadcast("ring_ended", msg)
            return False, msg

        _set_in_call(True)
        call_state["call_id"] = p["cid"]
        call_state["from_tag"] = p["my_tag"]
        call_state["to_tag"] = p["caller_tag"]
        call_state["remote_contact"] = p["contact"] or p["caller_uri"]
        call_state["route_set"] = p["route_set"]
        # Per il BYE (do_hangup) di una chiamata IN ARRIVO: il To: deve puntare al
        # CHIAMANTE, non alla targa di default (R.INTERCOM).
        call_state["original_target"] = p["caller_uri"]
        call_state["local_sdp"] = sdp
        call_state["remote_sdp"] = None  # senza offerta nell'INVITE arriva con l'ACK
        call_state["incoming"] = True
        call_state["info_unsupported"] = False

        if not remote and _pending_ack_sdp is not None and _pending_ack_sdp[0] == p["cid"]:
            # Delayed-offer ACK carrying the panel's SDP arrived while
            # send(200 OK) was still awaiting drain: consume it right now.
            ack_body = _pending_ack_sdp[1]
            _pending_ack_sdp = None
            try:
                remote = _remote_media(ack_body)
            except ValueError as e:
                _LOGGER.error("Early ACK SDP refused: %s", e)
                await do_hangup()
                return False, "SDP rifiutato"

        if remote:
            call_state["remote_sdp"] = remote
            _LOGGER.info("Answer SDP: audio=%s video=%s", _loggable(remote.get('audio')),
                         _loggable(remote.get('video')))
            # Con early media il flusso è già aperto, salvo che qualcosa l'abbia chiuso.
            # The early media may be audio only: either line being open counts.
            early_open = any(proto is not None and proto.remote_addr
                             for proto in (media.audio_proto, media.video_proto))
            if not (p["early"] and early_open):
                try:
                    await media.setup_media(remote, SDP._local_crypto_key, SDP._local_video_crypto_key)
                except Exception:
                    # 200 OK already left and in_call is True, so leaving this
                    # unhandled would skip call_started (no 5-min hub safety timer)
                    # and leave an untimed active call with broken media.
                    _LOGGER.exception("Media setup failed after answering 200 OK: hanging up")
                    await do_hangup()
                    return False, "Media non avviato"
            else:
                media.enable_tx()  # l'anteprima riceveva soltanto

        # A BYE during asynchronous media setup has already ended this call.
        if not in_call or call_state["call_id"] != p["cid"]:
            return False, "Chiamata terminata"
        _start_call_media_watchdog(p["cid"])
        if trace.ON:
            trace.event("call", "connected", trace.ref_of(p["cid"]))
        await broadcast("call_started", "Chiamata attiva!")
        # Ask for a keyframe without waiting for the INFO's answer: it is a round
        # trip through the relay (more with a 407), and the caller (a view, the
        # card's Answer, HomeKit's Talk) would wait for it before anything else.
        _spawn(send_keyframe_request())
        return True, "Risposto!"
    finally:
        if _answering_cid == p["cid"]:
            _answering_cid = None
        if _pending_ack_sdp is not None and _pending_ack_sdp[0] == p["cid"]:
            _pending_ack_sdp = None


async def do_decline_incoming(reason: str = "603 Decline", *, msg: str = "Squillo rifiutato") -> bool:
    """True se c'era uno squillo da rifiutare."""
    if not ringing():
        return False

    try:
        await send(_final(pending_incoming, reason))
    except Exception as e:  # noqa: BLE001
        # TLS caduto: lo squillo si chiude lo stesso. Rimasto "attivo" bloccava le
        # chiamate e faceva rispondere 486 a ogni squillo nuovo, per sempre.
        _LOGGER.warning("Rifiuto dello squillo non inviato (%s): lo chiudo in locale", e)
    await _end_ring()
    # Senza ring_ended l'hub resta "in squillo" (_was_ringing) e il prossimo squillo
    # non lancia evento né webhook. Non per l'eco di una nostra chiamata: non è uno squillo.
    if not (in_call or calling):
        await broadcast("ring_ended", msg)
    return True


async def _end_ring():
    """Squillo finito senza risposta nostra: chiude l'eventuale early media."""
    _close_ring()
    pending_responses.pop(pending_incoming["cid"], None)  # coda dell'INFO di keyframe dell'anteprima
    # Anche se un secondo INVITE ha sovrascritto lo squillo, l'anteprima del primo
    # va chiusa: fuori da una nostra chiamata non deve restare media acceso.
    if not (in_call or calling):
        await media.stop_media()


async def handle_incoming_bye(raw):
    _, hdrs, *_ = _parse(raw)
    cid = _call_id(hdrs)
    from_hdr = hdrs.get("from", "")
    to_hdr = hdrs.get("to", "")
    cseq = hdrs.get("cseq", "1 BYE")

    # Record the peer's hangup before awaiting the reply on the same TLS lock.
    crossed_answer = answering(cid) and not in_call
    if crossed_answer:
        pending_incoming["peer_ended"] = True
    elif cid != call_state["call_id"]:
        # BYE di un dialogo che non è la nostra chiamata: non chiudere quella attiva.
        await send(
            f"SIP/2.0 481 Call/Transaction Does Not Exist\r\n"
            f"{_via_block(hdrs)}To: {to_hdr}\r\nFrom: {from_hdr}\r\n"
            f"Call-ID: {cid}\r\nCSeq: {cseq}\r\n"
            f"Content-Length: 0\r\n\r\n")
        return

    await send(
        f"SIP/2.0 200 OK\r\n"
        f"{_via_block(hdrs)}To: {to_hdr}\r\nFrom: {from_hdr}\r\n"
        f"Call-ID: {cid}\r\nCSeq: {cseq}\r\n"
        f"Content-Length: 0\r\n\r\n")

    if crossed_answer or cid != call_state["call_id"]:
        return
    _LOGGER.info("BYE dal citofono (call %s) Reason=%s", cid[:24], hdrs.get("reason", "-"))
    if cid in _active_byes:
        _peer_closed_cids.add(cid)
    was_in_call = in_call
    _set_in_call(False)
    pending_responses.pop(cid, None)  # coda del dialogo (INFO di keyframe): non resta appesa
    _clear_call_state()
    if was_in_call:  # altrimenti BYE incrociati: do_hangup ha già chiuso media e chiamata
        await media.stop_media()
        await broadcast("call_ended", "Chiamata terminata")


async def handle_incoming_options(raw):
    _, hdrs, *_ = _parse(raw)
    from_hdr = hdrs.get("from", "")
    to_hdr = hdrs.get("to", "")
    cid = _call_id(hdrs)
    cseq = hdrs.get("cseq", "1 OPTIONS")
    await send(
        f"SIP/2.0 200 OK\r\n"
        f"{_via_block(hdrs)}To: {to_hdr}\r\nFrom: {from_hdr}\r\n"
        f"Call-ID: {cid}\r\nCSeq: {cseq}\r\n"
        f"Allow: INVITE,ACK,BYE,CANCEL,OPTIONS,NOTIFY,INFO,MESSAGE,UPDATE\r\n"
        f"Content-Length: 0\r\n\r\n")


# ring_ended message for a ring another device answered: the hub matches it.
ANSWERED_ELSEWHERE = "Risposto altrove"


def _answered_elsewhere(hdrs) -> bool:
    """A CANCEL with `Reason: SIP;cause=200` (RFC 3326, "Call completed elsewhere"):
    another device took the ring (Vimar app on a 40507, indoor monitor or app on the
    40517 in #164). Any SIP reason-value of any Reason header counts; a Q.850 cause
    200 does not."""
    return any(protocol == "SIP" and params.get("cause") == "200" for protocol, params in _reasons(hdrs))


async def handle_incoming_cancel(raw):
    _, hdrs, *_ = _parse(raw)
    cid = _call_id(hdrs)
    from_hdr = hdrs.get("from", "")
    to_hdr = hdrs.get("to", "")
    cseq = hdrs.get("cseq", "1 CANCEL")

    _LOGGER.info("Incoming CANCEL for %s", cid[:24])

    # La transazione da annullare è (Call-ID, branch): il CANCEL del ramo doppio che
    # il relay cloud manda dopo il nostro 200 OK non è lo squillo (né la chiamata)
    # che finisce. Su Call-ID e basta chiudeva la chiamata vera appena risposta.
    known = cid == pending_incoming["cid"] and _via_branch(hdrs) == pending_incoming["branch"]
    elsewhere = _answered_elsewhere(hdrs)
    if known:
        pending_incoming["cancelled"] = True
        if elsewhere:
            pending_incoming["cancelled_elsewhere"] = True
    await send(
        f"SIP/2.0 {'200 OK' if known else '481 Call/Transaction Does Not Exist'}\r\n"
        f"{_via_block(hdrs)}To: {to_hdr}\r\nFrom: {from_hdr}\r\n"
        f"Call-ID: {cid}\r\nCSeq: {cseq}\r\n"
        f"Content-Length: 0\r\n\r\n")

    if known and ringing(cid):
        await send(_final(pending_incoming, "487 Request Terminated"))
        await _end_ring()
        # Solo il CANCEL dello squillo in corso: un altro annullerebbe il suo timer.
        await broadcast("ring_ended", ANSWERED_ELSEWHERE if elsewhere else "Chiamata cancellata")
    elif known and in_call and call_state["call_id"] == cid and elsewhere:
        # Glare race: another device (e.g. indoor Tab) answered the ring and
        # the proxy sent CANCEL (Reason: SIP;cause=200) on our exact branch
        # right after our 200 OK raised in_call. Notify the hub first so it arms
        # RING_ELSEWHERE_SETTLE, logs "answered_elsewhere", and hangs up via
        # async_hangup() (protecting concurrent views with _hanging_up); fall
        # back to do_hangup() directly when running without a hub (unit tests).
        # Forked duplicate-branch CANCELs have known=False and stay untouched.
        _LOGGER.info("Incoming CANCEL (answered elsewhere) crossed our 200 OK "
                     "for %s: hanging up", cid[:24])
        await broadcast("glare_answered_elsewhere", cid)
        if in_call and call_state["call_id"] == cid:
            _spawn(do_hangup(), "Glare CANCEL hangup failed")


async def request_processor():
    def _fire(coro, name: str):
        # Kept referenced by _spawn: the loop alone would let the GC drop it.
        _spawn(coro, f"{name} handler error")

    while True:
        raw = await incoming_requests.get()
        try:
            await _process_request(raw, _fire)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            # A reply that cannot be sent (connection down during a reconnect)
            # used to end this loop for good: no ring was processed after it.
            _LOGGER.warning("SIP request not handled: %s", e)


# The relay delivers some requests twice (and a lost 200 brings a
# retransmission): a door, status or phonebook MESSAGE seen again within this
# window is answered but not broadcast a second time.
DUPLICATE_WINDOW = 30.0
_seen_requests: dict[tuple, float] = {}
_last_sweep = 0.0  # monotonic time of the last sweep of _seen_requests


def _is_duplicate(kind: str, hdrs) -> bool:
    """True when this request is a copy of one already handled."""
    key = (kind, _call_id(hdrs), hdrs.get("cseq", ""))
    if not key[1]:
        return False
    global _last_sweep
    now = time.monotonic()
    if now - _last_sweep >= 1.0:  # at most once a second, not on every request
        _last_sweep = now
        for old_key, seen_at in list(_seen_requests.items()):
            if now - seen_at > DUPLICATE_WINDOW:
                del _seen_requests[old_key]
    seen_at = _seen_requests.get(key)
    duplicate = seen_at is not None and now - seen_at <= DUPLICATE_WINDOW
    _seen_requests[key] = now
    return duplicate


async def _process_request(raw, _fire):
    kind, hdrs, body, first = _parse(raw)
    try:
        DEVICES.note_peer(hdrs, own_device_id=R.DEVICE_IMEI)
    except Exception as e:  # noqa: BLE001
        _LOGGER.debug("Device inventory (peer) skipped: %s", e)
    if kind == "INVITE":
        _fire(handle_incoming_invite(raw), "INVITE")
    elif kind == "CANCEL":
        _fire(handle_incoming_cancel(raw), "CANCEL")
    elif kind == "BYE":
        _fire(handle_incoming_bye(raw), "BYE")
    elif kind == "OPTIONS":
        _fire(handle_incoming_options(raw), "OPTIONS")
    elif kind == "MESSAGE":
        # Cap generoso (era 200: troncava GET_INIT_STATUS_REPLY ~266B → perdeva dnd/voicemail).
        panda = hdrs.get("panda", "").strip().lower()
        # The answer to VM;GET_DB (#55): a whole file in Base64, neither logged nor cut.
        mailbox_file = panda == "grey" and hdrs.get("koala", "").strip().lower() == "mailbox.db"
        _LOGGER.debug("SIP MESSAGE body=%r from=%s",
                      f"<mailbox.db, {len(body or '')} characters>" if mailbox_file else body,
                      hdrs.get("from", ""))
        if _is_duplicate(kind, hdrs):
            _LOGGER.debug("Duplicate MESSAGE, answered but not broadcast")
        elif mailbox_file:
            await broadcast("mailbox", body or "")
        elif panda != "blue":
            # The apps drop every MESSAGE whose Panda is not blue, header missing
            # included (PROTOCOL §4): a text message must not reach the parser.
            _LOGGER.debug("MESSAGE with Panda %r is not a system message, not broadcast", panda)
        else:
            await broadcast("message", (body or "")[:4096])
        from_hdr = hdrs.get("from", "")
        to_hdr = hdrs.get("to", "")
        msg_cid = hdrs.get("call-id", "")
        msg_cseq = hdrs.get("cseq", "1 MESSAGE")
        await send(
            f"SIP/2.0 200 OK\r\n"
            f"{_via_block(hdrs)}To: {to_hdr}\r\nFrom: {from_hdr}\r\n"
            f"Call-ID: {msg_cid}\r\nCSeq: {msg_cseq}\r\n"
            f"Content-Length: 0\r\n\r\n")
    elif kind in ("INFO", "UPDATE"):  # UPDATE: refresh di sessione, annunciato in Allow
        from_hdr = hdrs.get("from", "")
        to_hdr = hdrs.get("to", "")
        info_cid = hdrs.get("call-id", "")
        info_cseq = hdrs.get("cseq", "1 INFO")
        await send(
            f"SIP/2.0 200 OK\r\n"
            f"{_via_block(hdrs)}To: {to_hdr}\r\nFrom: {from_hdr}\r\n"
            f"Call-ID: {info_cid}\r\nCSeq: {info_cseq}\r\n"
            f"Content-Length: 0\r\n\r\n")
    elif kind == "NOTIFY":
        # Il Tab può notificare cambi di stato (segreteria, DND, ...) via
        # NOTIFY. Catturiamo body + evento SIP e rispondiamo 200 OK.
        ev = hdrs.get("event", "")
        _LOGGER.info("SIP NOTIFY event=%s body=%s hdrs=%s",
                     ev, (body or "")[:300], first[:80])
        if not _is_duplicate(kind, hdrs):
            await broadcast("message", f"NOTIFY {ev}: {(body or '')[:200]}")
        from_hdr = hdrs.get("from", "")
        to_hdr = hdrs.get("to", "")
        n_cid = hdrs.get("call-id", "")
        n_cseq = hdrs.get("cseq", "1 NOTIFY")
        await send(
            f"SIP/2.0 200 OK\r\n"
            f"{_via_block(hdrs)}To: {to_hdr}\r\nFrom: {from_hdr}\r\n"
            f"Call-ID: {n_cid}\r\nCSeq: {n_cseq}\r\n"
            f"Content-Length: 0\r\n\r\n")
    elif kind == "ACK":
        global _pending_ack_sdp
        # Offerta ritardata (INVITE senza SDP): l'offerta era nel nostro 200 OK
        # e la risposta della targa arriva qui. Senza, chiamata muta e senza video.
        ack_cid = _call_id(hdrs)
        if body.strip():
            if in_call and ack_cid == call_state["call_id"] and not call_state["remote_sdp"]:
                _fire(_media_from_ack(body, ack_cid), "ACK")
            elif _answering_cid == ack_cid and not pending_incoming.get("cancelled"):
                # Early delayed-offer ACK arrived while send(200 OK) was still
                # awaiting drain: stash its SDP for do_answer_incoming().
                _pending_ack_sdp = (ack_cid, body)
    else:
        _LOGGER.debug("Unhandled SIP request: %s", kind)


async def _media_from_ack(body: str, cid: str) -> None:
    # Il task parte dopo: nel frattempo un BYE può aver chiuso la chiamata (o un'altra
    # averla sostituita), e il media non va riaperto verso chi non è più in linea.
    if not (in_call and call_state["call_id"] == cid and not call_state["remote_sdp"]):
        return
    call_state["remote_sdp"] = remote = _remote_media(body)
    await media.setup_media(remote, SDP._local_crypto_key, SDP._local_video_crypto_key)
    await send_keyframe_request()
