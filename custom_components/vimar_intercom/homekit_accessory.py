"""The intercom as a HomeKit video doorbell of its own, with two-way audio.

Home Assistant's HomeKit bridge cannot carry the talk direction. Its doorbell
camera advertises a speaker, so the Home app shows Talk, but when the phone
sends SetupEndpoints the bridge answers with the phone's own ports as if they
were the accessory's, and nothing on the Home Assistant side listens there.
The visitor is heard, and never hears whoever answers.

So the integration publishes its own accessory with HAP-python, the library
the bridge is built on, without touching Home Assistant:

- SetupEndpoints announces ports we bind and read;
- the phone's audio is decrypted with the key the phone gave us, decoded, and
  sent to the panel through ``media.send_audio``, the same path as the card's
  microphone;
- doorbell, video, voice and the gate lock are one accessory, so the live view
  of a ring notification has Talk and the gate together.

Video to the phone is either the panel's own H.264 packets restamped for the
phone (fastest), or a shared ffmpeg re-encode with one keyframe per second
(the default: it hides the packets the cloud relay loses). The panel's audio
reaches the view's ffmpeg through a local SDP (``homekit_media.AudioTap``).

During a ring, opening the view previews the early media without answering,
and the first voice from the phone (Talk) answers the call. The option
``homekit_answer`` switches to answering as soon as the view opens.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import re
import secrets
import socket
import struct
import tempfile
import time
from functools import partial
from uuid import UUID

from aiohttp import web
from homeassistant.components import persistent_notification
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from pyhap import tlv
from pyhap.accessory_driver import AccessoryDriver
from pyhap.camera import (
    SETUP_ADDR_INFO,
    SETUP_SRTP_PARAM,
    SETUP_STATUS,
    SETUP_TYPES,
    SRTP_CRYPTO_SUITES,
    VIDEO_CODEC_PARAM_LEVEL_TYPES,
    VIDEO_CODEC_PARAM_PROFILE_ID_TYPES,
    Camera,
)
from pyhap.const import CATEGORY_VIDEO_DOOR_BELL
from pyhap.iid_manager import IIDManager
from pyhap.service import Service
from pyhap.util import to_base64_str

from . import homekit_media as hkm
from . import media_handler as media
from . import perf_trace as trace
from . import runtime as R
from . import sip_client as sip
from .const import (
    CONF_HOMEKIT_ANSWER,
    CONF_HOMEKIT_RING_BUTTON,
    CONF_HOMEKIT_SMOOTH,
    DEFAULT_HOMEKIT_ANSWER,
    DEFAULT_HOMEKIT_RING_BUTTON,
    DEFAULT_HOMEKIT_SMOOTH,
    DOMAIN,
    HOMEKIT_ANSWER_OPEN,
    HOMEKIT_DATA,
    HOMEKIT_QR_URL,
)
from .homekit_audio import (
    LOOPBACK_INPUT,
    AudioBridge,
    _Datagrams,
    ffmpeg_binary,
    is_rtcp,
    log_stderr,
    stop_ffmpeg,
)
from .homekit_files import homekit_files
from .homekit_transcode import (
    DEFAULT_BITRATE,
    DEFAULT_MAX_FPS,
    DEFAULT_MAX_HEIGHT,
    DEFAULT_MAX_WIDTH,
    MIN_BITRATE,
    Transcoder,
    budget_video_target,
)
from .homekit_video import DirectVideo
from .hub import DOOR_ERROR, DOOR_NOT_REGISTERED, DOOR_SEND_FAILED

_LOGGER = logging.getLogger(__name__)

ACCESSORY_NAME = "Citofono"
GATE_NAME = "Cancello"
# HAP server port: outside the range Home Assistant gives its own bridges
# (21063 and up).
HOMEKIT_PORT = 21099

# The gate opens the same door as the integration's lock (door_target). The
# intercom only pulses the strike and cannot know whether the gate is shut, so
# after opening the lock goes back to "unknown", never to "secured" (iOS
# announced the old automatic relock as "locked again").
GATE_RELOCK_SECONDS = 5.0
LOCK_UNSECURED, LOCK_SECURED, LOCK_JAMMED, LOCK_UNKNOWN = 0, 1, 2, 3
# An open that certainly did not happen shows as jammed for a few seconds, so
# the Home app tells it apart from a success (#236). Only when the command was
# never sent or the intercom refused it: with no answer ("timeout",
# "unconfirmed", "queued") the gate may still open, and "busy" means another
# command is in flight, so those stay "unknown".
GATE_JAMMED_SECONDS = 5.0
GATE_REFUSED = frozenset({DOOR_ERROR, DOOR_NOT_REGISTERED, DOOR_SEND_FAILED})

# How long a view waits for the call (or the ring preview) to carry media.
CALL_WAIT = 15.0
# Then for the panel's first video packets. They come about 0.4 s after the
# answer; without them the view goes on audio only instead of making the
# visitor wait.
VIDEO_WAIT = 2.0
# For a complete keyframe in memory before opening direct video.
KEYFRAME_WAIT = 2.0
# iOS asks for the notification's picture as the ring goes out, about a
# second before the first frame is decoded: during a ring or a call the
# snapshot waits this long for it instead of sending the black placeholder.
SNAPSHOT_WAIT = 3.0
# How often the latest frame of a call or ring is copied for the Home tile:
# the frame grabber drops its picture when the call ends.
FRAME_KEEP_EVERY = 1.0
# Minimum interval between TMMBR-triggered transcoder restarts so rapid RTCP
# bursts from iOS / HomeHub do not thrash ffmpeg.
RECONFIGURE_MIN_INTERVAL = 3.0
# A visitor who presses the bell again makes a 40517 hang up and ring anew
# (1.6 s later, seen live): an open view waits this long for that second ring.
RERING_GRACE = 3.0
# Only while the ring is this young. Later the panel hangs up because the visit
# is over, and the view must close at once instead of freezing for RERING_GRACE.
RERING_RING_AGE = 20.0
# How long an unanswered ring keeps its spare cellular encoder running. Phones
# opened 5-6 s into the ring. After this it starts again when a phone asks for
# a session, 0.5-0.7 s ahead of the stream itself on 4G/5G.
STANDBY_KEEP = 10.0
# Grace period after the last HomeKit view closes before hanging up a call
# HomeKit placed or answered. Tapping a rich doorbell notification on iOS
# tears down the preview session and opens the Home app's full view ~130-200 ms
# later (133-163 ms measured live on a 40517); hanging up immediately killed
# the answered ring before SIP ACK even arrived.
HANGUP_GRACE = 2.0
# Extended grace when a phone starts SetupEndpoints during HANGUP_GRACE
# (cellular/HomeHub setup -> start takes ~0.7-1.4 s). If the phone abandons
# the setup without calling start_stream, the call still ends here.
HANGUP_SETUP_GRACE = 3.0
# Bounded restart delays after an unexpected mid-call transcoder exit or failed
# startup, so cellular/HomeHub views promoted back onto transcoded video instead
# of staying stuck on raw ~1.5 Mbit/s panel RTP for the rest of the call.
TRANSCODER_RETRY_DELAYS = (1.0, 3.0)
# Hard per-call ceiling on transcoder restart attempts: prevents an encoder
# that keeps crashing after its first keyframe from restart-looping for the
# entire call (reset on each new call/ring generation).
TRANSCODER_MAX_RETRIES_PER_CALL = 4
# Cellular / Home Hub remote views negotiate 132 kbit/s (480x360@15fps via
# budget_video_target). Warming this tier alongside the 300 kbit/s LAN encoder
# during incoming rings lets remote 4G/5G answers promote a warm encoder in
# ~5 ms instead of spawning a second ffmpeg mid-ring (~130 ms).
CELLULAR_PREWARM_TARGET = {
    "max_bitrate": 132,
    "max_width": 480,
    "max_height": 360,
    "max_fps": DEFAULT_MAX_FPS,
}

# Resolutions offered to the phone. The panel sends 320x240 and direct video is
# copied as is: the list only lets iOS pick something.
_RESOLUTIONS = [
    [320, 240, 15], [320, 240, 30], [480, 270, 30], [480, 360, 30],
    [640, 360, 30], [640, 480, 30], [1024, 576, 30], [1024, 768, 30],
    [1280, 720, 30], [1280, 960, 30], [1920, 1080, 30],
]

_PIN_NOTIFICATION = f"{DOMAIN}_homekit_pairing"

# The first IID, minus one, for characteristics pyhap added to its own services
# after Home apps were paired (see _StableIIDManager): ours stay below it.
_LATE_IID_BASE = 100


class _StableIIDManager(IIDManager):
    """pyhap's numbering, except for the Active characteristic HAP-python 5.2
    added to every stream management service.

    The streams come first, so with 5.2 every IID from the doorbell on moved
    by three, the gate's included, and the Home app keys rooms, names and
    automations on them. Those characteristics get IIDs of their own instead,
    after ours: the rest keep the IIDs they had with 5.0.
    """

    def __init__(self) -> None:
        super().__init__()
        self._service = None
        self._late = 0

    def get_iid_for_obj(self, obj) -> int:
        # pyhap assigns a service, then each of its characteristics.
        if isinstance(obj, Service):
            self._service = obj
        elif (obj.display_name == "Active" and self._service is not None
              and self._service.display_name == "CameraRTPStreamManagement"):
            self._late += 1
            return _LATE_IID_BASE + self._late
        return super().get_iid_for_obj(obj)


class VimarDoorbell(Camera):
    """HomeKit video doorbell: video, two-way audio, ring, gate."""

    category = CATEGORY_VIDEO_DOOR_BELL
    _last_reconfigure_at = 0.0

    def __init__(self, driver, name: str, *, hass: HomeAssistant, hub,
                 stream_address: str, serial: str, smooth: bool = True,
                 answer_mode: str = DEFAULT_HOMEKIT_ANSWER,
                 ring_button: bool = DEFAULT_HOMEKIT_RING_BUTTON) -> None:
        options = {
            "video": {
                "codec": {
                    "profiles": [VIDEO_CODEC_PARAM_PROFILE_ID_TYPES["BASELINE"]],
                    "levels": [
                        VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE3_1"],
                        VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE3_2"],
                        VIDEO_CODEC_PARAM_LEVEL_TYPES["TYPE4_0"],
                    ],
                },
                "resolutions": _RESOLUTIONS,
            },
            "audio": {
                "codecs": [
                    {"type": "OPUS", "samplerate": 16},
                    {"type": "OPUS", "samplerate": 24},
                ],
            },
            "srtp": True,
            "address": stream_address,
            # Views at once (iPhone, Mac, Watch).
            "stream_count": 3,
        }
        super().__init__(options, driver, name, iid_manager=_StableIIDManager())
        self._hass = hass
        self._hub = hub
        self._smooth = smooth
        self._answer_on_open = answer_mode == HOMEKIT_ANSWER_OPEN
        # True once a view answered the current ring: closing the last view
        # then hangs up, since the Home app has no other hang-up button.
        self._answered = False
        # An answer is on its way to the panel (see _answer).
        self._answering = False
        self._last_frame: bytes | None = None
        self._last_frame_gen: int | None = None
        # After a restart the Home tile shows the last ring photo, read once.
        self._photo_read = False
        self._tasks: set[asyncio.Task] = set()
        self._transcoder: Transcoder | None = None
        self._standby_transcoder: Transcoder | None = None
        self._standby_task: asyncio.Task | None = None
        self._standby_task_gen: int | None = None
        self._standby_wanted = False
        self._transcoder_lock = asyncio.Lock()
        self._last_reconfigure_at = 0.0
        self._tmmbr_pending: asyncio.Task | None = None
        self._tc_retry_task: asyncio.Task | None = None
        self._tc_retry_count = 0
        self._direct_rtp_event: asyncio.Event | None = None
        self._retirements: dict = {}
        # Bumped when a call or ring ends (and at a new ring): media_handler's
        # video protocol is the same for every call, so this is what tells an
        # encoder of this call from one of the previous visitor.
        self._call_gen = 0
        # Call generation that started as an incoming ring, so fixed-canvas
        # scaling stays enabled even after answer_on_open sends 200 OK (~1 ms
        # before _ensure_transcoder runs, when sip.ringing() is already False).
        self._ring_gen: int | None = None
        self._ring_cid: str | None = None
        # HomeKit was turned off: nothing new may start.
        self._closed = False
        self.set_info_service(
            manufacturer="Vimar", model="Video intercom",
            serial_number=serial, firmware_revision="1.0")

        # The doorbell is the primary service: it makes this a video doorbell,
        # with the ring notification and the snapshot.
        serv_doorbell = self.add_preload_service("Doorbell")
        self.set_primary_service(serv_doorbell)
        self._char_ring = serv_doorbell.configure_char(
            "ProgrammableSwitchEvent", value=0)
        # The same ring as a button, for Home automations (optional). When it
        # is off its IIDs are still used up, so the speaker and the gate keep
        # the IIDs they had: the Home app keys rooms, names and automations on
        # them, and turning the option on or off must not reset the gate.
        self._char_ring_switch = None
        if ring_button:
            serv_switch = self.add_preload_service("StatelessProgrammableSwitch")
            self._char_ring_switch = serv_switch.configure_char(
                "ProgrammableSwitchEvent", value=0, valid_values={"SinglePress": 0})
        else:
            unused = self.driver.loader.get_service("StatelessProgrammableSwitch")
            self.iid_manager.counter += 1 + len(unused.characteristics)

        # The panel's speaker: with it the Home app shows Talk. Mute and volume
        # are the phone's; the voice itself comes over RTP (AudioBridge).
        serv_speaker = self.add_preload_service("Speaker", chars=["Volume"])
        serv_speaker.configure_char("Mute", value=False)
        serv_speaker.configure_char("Volume", value=100)

        # The gate, in the same accessory, so the live view can open it.
        serv_lock = self.add_preload_service("LockMechanism", chars=["Name"])
        serv_lock.configure_char("Name", value=GATE_NAME)
        self._char_lock_current = serv_lock.configure_char(
            "LockCurrentState", value=LOCK_UNKNOWN)
        self._char_lock_target = serv_lock.configure_char(
            "LockTargetState", value=LOCK_SECURED, setter_callback=self._set_lock_target)

    def setup_message(self) -> None:
        """pyhap prints the setup code and a QR to stdout when the accessory
        is not paired, straight into Home Assistant's container log. The
        HomeKit page of the options (administrators only) shows them."""

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    _LOGGER.error("HomeKit background task failed", exc_info=exc)

        task.add_done_callback(_done)
        return task

    def _retire_stale_generation_sessions(self, *, preserve_opening: bool = False) -> None:
        """Synchronously detach media sinks, placeholders, and Talk bridges on
        every session belonging to a retired call generation so neither an
        async on_video_ended() close nor a ring() generation bump after a
        missed end event can expose the next visitor's video or Talk channel."""
        for info in list(self.sessions.values()):
            if preserve_opening and info.get("_opening_call"):
                # Still waiting inside hub.stream_opened() (e.g. cloud
                # reconnect or hang-up settle): not yet attached to any call
                # media, so move it onto the new ring's generation instead of
                # closing it right as stream_opened() lets it join the ring.
                info["call_gen"] = self._call_gen
                continue
            if info.get("held"):
                continue    # already off the call's media (_hold_views)
            gen = info.get("call_gen")
            if gen is not None and gen != self._call_gen:
                self._detach_session_media(info)
                if ("proc" in info or info.get("starting")) and not info.get("stopping"):
                    info["stopping"] = True
                    self._spawn(self._end_from_panel(info))

    def _retire(self, stop) -> None:
        """Keep the cleanup operation until it succeeds, even if cancelled
        before its first step. Unload waits for it or retries it once."""
        if not hasattr(self, "_retirements"):
            self._retirements = {}
        task = self._spawn(stop())
        self._retirements[task] = stop

        def done(t):
            if not t.cancelled() and t.exception() is None:
                self._retirements.pop(t, None)

        task.add_done_callback(done)

    def _retire_proc(self, proc) -> None:
        self._retire(partial(stop_ffmpeg, proc, fast=True))

    def _advance_generation(self, *, preserve_opening: bool = False) -> None:
        """Take ownership of the old encoders before another call can start."""
        self._call_gen += 1
        self._tc_retry_count = 0
        self._cancel_pending_hangup()
        self._cancel_pending_reconfigure()
        self._cancel_transcoder_retry()
        self._retire_stale_generation_sessions(preserve_opening=preserve_opening)
        self._retire_standby()
        tc, self._transcoder = self._transcoder, None
        if tc is not None:
            hkm.remove_video_sink(tc.feed, tc.video_proto)
            self._retire(tc.stop)

    def on_call_started(self) -> None:
        """A call was answered (e.g. from the HA card or service): retire any
        unused cellular ring standby when no HomeKit view is active or opening."""
        if getattr(self, "_ring_gen", None) == self._call_gen:
            self._ring_connected = True
        # A call that did not come from the second ring: not theirs to see.
        self._release_held()
        if (
            not self._live_sessions()
            and not getattr(self, "_standby_wanted", False)
            and not any(info.get("starting") for info in self.sessions.values())
        ):
            self._retire_standby()

    # ── ring ──

    def ring(self) -> None:
        """Someone rang: the phone's notification starts here."""
        if not self._hub.in_call:
            # Clear stale answer state from any previous call whose end event
            # was missed before this visitor rang.
            self._answered = False
            # A different dialog can already have 183 video when the ring
            # callback runs. A repeated press in the same preview keeps it.
            ringing = sip.ringing()
            cid = sip.pending_incoming.get("cid") if ringing else None
            panel = _panel_id(sip.pending_incoming.get("caller_uri")) if ringing else None
            previous = getattr(self, "_ring_cid", None)
            if not cid or cid != previous:
                self._ring_at, self._ring_connected = time.monotonic(), False
            if not hkm.video_ready(self._hub) or (cid and previous and cid != previous):
                self._advance_generation(preserve_opening=True)
            self._ring_cid = cid
            self._ring_gen = self._call_gen
            self._ring_panel = panel
            self._settle_held(panel)
        self._char_ring.set_value(0)
        if self._char_ring_switch is not None:
            self._char_ring_switch.set_value(0)
        _LOGGER.info("HomeKit: ring sent to the doorbell")
        if trace.ON:
            trace.event("homekit", "ring_sent")
        if self._smooth:
            # Early media brings the video now: the encoder warms up while
            # whoever is at home picks up the phone.
            self._spawn(self._prewarm(self._call_gen))

    # ── the same visitor rings again ──

    _ring_at = -1e9                 # monotonic: when the current ring started
    _ring_connected = False         # that ring was answered, by anyone
    _ring_panel: str | None = None  # who is ringing
    _held_panel: str | None = None  # whose second ring the held views wait for
    _held_timer: asyncio.TimerHandle | None = None

    def _held(self) -> list[dict]:
        return [i for i in self.sessions.values() if i.get("held") and not i.get("stopping")]

    def _may_ring_again(self) -> bool:
        """The call that just ended may be a visitor pressing the bell twice:
        the panel ended it, not us nor another device, and it was a young ring."""
        if (self._closed or not self._ring_panel
                or getattr(self, "_ring_gen", None) != self._call_gen
                or time.monotonic() - self._ring_at > RERING_RING_AGE
                or getattr(self._hub, "hanging_up", False)
                or getattr(sip, "local_hangup", lambda: False)()):
            return False
        pending = sip.pending_incoming
        return self._ring_connected or bool(
            (pending.get("cancelled") or pending.get("peer_ended"))
            and not pending.get("cancelled_elsewhere"))

    def _hold_views(self) -> None:
        """Keep the open views for RERING_GRACE instead of closing them.

        A closed view does not come back: the phone stays on its dead picture
        while the second ring goes unanswered. A held one is cut off from the
        media like a closing one (last picture, silence, Talk discarded) and
        keeps the old call generation, so nothing of another call can reach it
        until _settle_held gives it the new one.
        """
        for info in self.sessions.values():
            if ("proc" not in info or info.get("starting") or info.get("stopping")
                    or info.get("video") is None or info.get("tap") is None
                    or info.get("bridge") is None):
                continue    # still opening, or a view without the panel's video
            info["held"] = True
            info.pop("video_tc", None)
            info.pop("awaiting_tc", None)
            detach = info.pop("video_detach", None)
            if detach:
                detach()
            black = self._detach_placeholder(info)    # the ring had no video yet
            if black is not None:
                self._retire_proc(black)
            info["tap"].pause()
            info["bridge"].clear_pre_answer()
            if trace.ON:
                ref = trace.session_ref(info)
                trace.event("homekit", "view_held", ref)
                # Finalize this call's per-view totals now and pause media
                # tracing while held so hold-period silence fill never bleeds
                # into the ended call as missing audio.
                for layer in ("video", "audio", "talk"):
                    trace.end(ref, layer)
                info["video"].trace_ref = info["tap"].trace_ref = info["bridge"].trace_ref = trace.PAUSED
        if self._held():
            self._held_panel = self._ring_panel
            self._held_timer = asyncio.get_running_loop().call_later(RERING_GRACE, self._release_held)

    def _release_held(self) -> None:
        """Nobody rang again, or someone else did: close the held views."""
        self._settle_held(None)

    def _settle_held(self, panel: str | None) -> None:
        """A ring from `panel` (None: no ring): the held views move to it if it
        is the same panel's, or close."""
        if self._held_timer is not None:
            self._held_timer.cancel()
            self._held_timer = None
        same = panel is not None and panel == self._held_panel
        self._held_panel = None
        for info in self._held():
            del info["held"]
            if same:
                self._hand_over(info)
            else:
                info["stopping"] = True
                info["_end_task"] = self._spawn(self._end_from_panel(info))

    def _hand_over(self, info) -> None:
        """Move a held view to the ring that is on now: same session, same
        picture on the phone, the new ring's video, sound and Talk."""
        info["call_gen"] = self._call_gen
        video, tap, bridge = info["video"], info["tap"], info["bridge"]
        if trace.ON:
            video.trace_ref = tap.trace_ref = bridge.trace_ref = trace.session_ref(info, opening=True)
            trace.event("homekit", "view_handed_over", video.trace_ref)
        _LOGGER.info("HomeKit: the visitor rang again, the open view moves to the new ring")
        bridge.new_ring()
        tap.attach()
        info["video_upgrade_task"] = self._spawn(self._upgrade_ring_video(info, {}, video))
        if self._answer_on_open:
            self._spawn(self._answer_for(info, "view still open"))

    async def _prewarm(self, gen: int | None = None) -> None:
        if gen is None:
            gen = self._call_gen
        waited = 0.0
        while gen == self._call_gen and not hkm.video_ready(self._hub) and waited < 4.0 and not self._closed:
            await asyncio.sleep(0.02)
            waited += 0.02
        if gen == self._call_gen and hkm.video_ready(self._hub) and not self._closed:
            tc = await self._ensure_transcoder()
            if (
                tc is not None
                and sip.ringing()
                and not self._hub.in_call
                and not self._live_sessions()
                and not self._closed
                and gen == self._call_gen
            ):
                # Also warm a cellular-tier (132 kbit/s, 480x360) standby
                # encoder once the 300 kbit/s LAN encoder (and notification
                # snapshot) is up. Whichever tier answers first takes over with
                # zero spawn delay and retires the unused encoder in background.
                cur_task = getattr(self, "_standby_task", None)
                if cur_task is None or cur_task.done() or getattr(self, "_standby_task_gen", None) != gen:
                    self._standby_task_gen = gen
                    self._standby_task = self._spawn(self._prewarm_standby(gen))

    def _retire_standby(self) -> None:
        """Cancel any in-progress standby start and detach/stop any unused
        cellular ring standby in the background."""
        self._standby_wanted = False
        task = getattr(self, "_standby_task", None)
        if task is not None and not task.done():
            task.cancel()
        self._standby_task = None
        self._standby_task_gen = None
        self._cancel_standby_expiry()
        standby = getattr(self, "_standby_transcoder", None)
        if standby is None:
            return
        self._standby_transcoder = None
        if trace.ON:
            trace.event("homekit", "standby_retired")
        hkm.remove_video_sink(standby.feed, standby.video_proto)
        self._retire(standby.stop)

    _standby_expiry: asyncio.TimerHandle | None = None
    _standby_expired_gen: int | None = None  # the ring whose standby stopped early

    def _cancel_standby_expiry(self) -> None:
        if self._standby_expiry is not None:
            self._standby_expiry.cancel()
            self._standby_expiry = None

    def _expire_standby(self, gen: int) -> None:
        """Nobody has opened this ring for STANDBY_KEEP: stop paying for the
        spare encoder. The primary one goes on, it also makes the photos."""
        self._standby_expiry = None
        if (gen != self._call_gen or getattr(self, "_standby_transcoder", None) is None
                or getattr(self, "_standby_wanted", False) or self._live_sessions()):
            return
        self._standby_expired_gen = gen
        self._retire_standby()

    def _rewarm_standby(self) -> None:
        """A phone asks for a session late in the ring: start the spare encoder
        again now, so it is running by the time a cellular view starts."""
        gen = self._standby_expired_gen
        if (gen is None or gen != self._call_gen or self._closed or self._hub.in_call
                or not sip.ringing() or self._live_sessions()):
            return
        self._standby_expired_gen = None
        self._standby_task_gen = gen
        self._standby_task = self._spawn(self._prewarm_standby(gen))

    async def _prewarm_standby(self, gen: int) -> None:
        """Warm a cellular-tier (132 kbit/s, 480x360) ring encoder alongside
        the 300 kbit/s LAN encoder. Runs outside _transcoder_lock so a LAN view
        opening immediately is never delayed by standby startup.

        Ownership is guarded by a single try/finally spanning construction,
        start(), and _transcoder_lock acquisition: cancelling this task at any
        point (including while waiting for _transcoder_lock) always detaches
        and stops an unadopted encoder so neither ffmpeg nor its RTP sink leaks.
        """
        if (
            self._closed
            or not self._smooth
            or gen != self._call_gen
            or not sip.ringing()
            or self._hub.in_call
            or (self._live_sessions() and not getattr(self, "_standby_wanted", False))
            or not hkm.video_ready(self._hub)
        ):
            return
        existing = getattr(self, "_standby_transcoder", None)
        if existing and existing.running and existing.generation == gen:
            return
        sps, pps = hkm.parameter_sets()
        standby: Transcoder | None = None
        to_stop: Transcoder | None = None
        adopted = False
        try:
            standby = Transcoder(
                sps, pps,
                max_bitrate=CELLULAR_PREWARM_TARGET["max_bitrate"],
                max_width=CELLULAR_PREWARM_TARGET["max_width"],
                max_height=CELLULAR_PREWARM_TARGET["max_height"],
                max_fps=CELLULAR_PREWARM_TARGET["max_fps"],
                fixed_canvas=True,
                # The primary 300k transcoder (and frame_grabber) already
                # produces JPEGs for the ring notification; keep the standby
                # video-only so dual prewarm does not waste Pi 5 CPU encoding
                # duplicate JPEGs.
                snapshots=False,
            )
            standby.generation = gen
            standby.on_exit = self._on_transcoder_exit
            standby.on_keyframe = self._on_transcoder_keyframe

            def attach() -> None:
                standby.video_proto = media.video_proto
                hkm.add_video_sink(standby.feed)

            ok = await standby.start(hkm.gop_for_direct_video, on_ready=attach, defer=False)

            async with self._transcoder_lock:
                wanted = bool(getattr(self, "_standby_wanted", False))
                still_needed = (
                    ok
                    and not self._closed
                    and gen == self._call_gen
                    and (wanted or (sip.ringing() and not self._hub.in_call and not self._live_sessions()))
                    and (
                        self._transcoder is None
                        or not self._transcoder_fits(self._transcoder, CELLULAR_PREWARM_TARGET)
                    )
                )
                if still_needed:
                    prev = getattr(self, "_standby_transcoder", None)
                    self._standby_transcoder = standby
                    adopted = True
                    self._cancel_standby_expiry()
                    self._standby_expiry = asyncio.get_running_loop().call_later(
                        STANDBY_KEEP, self._expire_standby, gen)
                    if prev is not None and prev is not standby:
                        hkm.remove_video_sink(prev.feed, prev.video_proto)
                        to_stop = prev
                    if trace.ON:
                        trace.event("homekit", "standby_ready")
                    _LOGGER.debug(
                        "HomeKit: standby cellular ring transcoder ready (%dx%d@%dfps %dk)",
                        standby.max_width, standby.max_height, standby.max_fps, standby.max_bitrate,
                    )
        finally:
            if getattr(self, "_standby_task", None) is asyncio.current_task():
                self._standby_task = None
                self._standby_task_gen = None
            if standby is not None and not adopted:
                hkm.remove_video_sink(standby.feed, standby.video_proto)
                await standby.stop()
            if to_stop is not None:
                await to_stop.stop()

    # ── answering ──

    async def _answer(self, why: str, *, expected_gen: int | None = None) -> None:
        """Answer the ring this view is previewing, once."""
        if expected_gen is not None and expected_gen != self._call_gen:
            return
        if self._answering or self._answered or self._hub.in_call or not sip.ringing():
            return
        gen = self._call_gen
        self._answering = True
        try:
            ok, msg = await self._hub.async_answer()
        finally:
            self._answering = False
        if gen != self._call_gen:
            # The next visitor may already have buffered speech.
            return
        if not ok:
            _LOGGER.warning("HomeKit: answering failed: %s", msg)
            self._clear_pre_answer_buffers()
            return
        if not self._hub.in_call:
            # The ring ended or transitioned while async_answer() was in flight:
            # do not mark a later ring as answered or hang up an unrelated call.
            self._clear_pre_answer_buffers()
            return
        self._answered = True
        # Flush buffered pre-answer Talk speech once audio TX is actually ready.
        # On offerless 180 Ringing, ACK SDP arrives later via _media_from_ack()
        # and fires media._notify_tx_ready() -> _flush_session_pre_answer().
        for info in list(self.sessions.values()):
            self._flush_session_pre_answer(info)
        _LOGGER.info("HomeKit: ring answered (%s)", why)
        if not self._live_sessions():
            # The view closed while the answer was on its way: its close
            # found nothing to hang up, so it is done here.
            await self._hang_up_if_last(expected_gen=gen)

    def _flush_session_pre_answer(self, session_info) -> None:
        if self._session_stale(session_info):
            bridge = session_info.get("bridge")
            if bridge is not None and hasattr(bridge, "clear_pre_answer"):
                bridge.clear_pre_answer()
            return
        bridge = session_info.get("bridge")
        if bridge is not None and hasattr(bridge, "flush_pre_answer"):
            bridge.flush_pre_answer()

    def _session_stale(self, session_info) -> bool:
        if session_info.get("stopping"):
            return True
        gen = session_info.get("call_gen")
        return gen is not None and gen != self._call_gen

    def _session_talk_mode(self, session_info) -> str:
        """3-state Talk forwarding mode for one HomeKit session:
        - 'discard': closing, stale generation, or no active call/ring;
        - 'hold': dialog is ringing/answering or in_call awaiting ACK media;
        - 'deliver': current generation with a valid TX-enabled audio target."""
        if self._session_stale(session_info):
            return "discard"
        # A non-HomeKit answer may fire the only TX-ready notification
        # inside enable_tx(), before SIP releases its answering flag.
        if self._hub.in_call:
            return "deliver" if media.audio_tx_ready() else "hold"
        if sip.ringing() or sip.answering() or self._answering:
            return "hold"
        return "discard"

    def _clear_pre_answer_buffers(self) -> None:
        for info in list(self.sessions.values()):
            bridge = info.get("bridge")
            if bridge is not None and hasattr(bridge, "clear_pre_answer"):
                bridge.clear_pre_answer()

    async def _answer_for(self, session_info, why: str) -> None:
        if session_info.get("stopping"):
            return
        await self._answer(why, expected_gen=session_info.get("call_gen"))
        if self._answered and not session_info.get("stopping"):
            _mark(session_info, "answer")

    def _live_sessions(self) -> bool:
        """A view is open, or opening, and not closing or held between rings."""
        return any(("proc" in i or i.get("starting")) and not i.get("stopping")
                   and not i.get("held")
                   for i in self.sessions.values())

    def _first_audio(self, session_info) -> None:
        if session_info.get("stopping"):
            return
        gen = session_info.get("call_gen")
        if gen is not None and gen != self._call_gen:
            return
        # The stage to compare with the VIEW app: the street is audible on
        # the phone. It usually comes after "stream started", so it logs the
        # timeline so far on its own line.
        _mark(session_info, "first audio")
        _LOGGER.info("HomeKit: first audio to the phone (session %s): %s",
                     session_info.get("id"), _timeline_summary(session_info))

    def _first_voice(self, session_info) -> None:
        if session_info.get("stopping"):
            return
        gen = session_info.get("call_gen")
        if gen is not None and gen != self._call_gen:
            return
        _mark(session_info, "first voice")
        self._on_phone_voice(gen)

    def _on_phone_voice(self, gen: int | None = None) -> None:
        """First voice from the phone: whoever pressed Talk takes the call."""
        if gen is not None and gen != self._call_gen:
            return
        if sip.ringing() and not self._hub.in_call:
            self._spawn(self._answer("Talk", expected_gen=gen))
        elif self._hub.in_call and hasattr(self._hub, "take_over_call"):
            # Talk while an away message is playing (or on an outgoing auto-call
            # with a limited silence keepalive): cancel the away message so it
            # won't hang up mid-sentence and lift the keepalive cap.
            if self._hub.take_over_call():
                self._answered = True
                _LOGGER.info("HomeKit: Talk took over from the away message")

    # ── re-encoding ──

    def _effective_video_target(self, extra: dict[str, int] | None = None) -> dict[str, int]:
        """Tightest video constraints across all live views (one shared encoder).

        Falls back to Transcoder's defaults for any parameter no view has
        negotiated yet (e.g. during ring prewarm or early start)."""
        targets = [
            info["v_target"]
            for info in self.sessions.values()
            if info.get("v_target") and not info.get("stopping") and not info.get("held")
        ]
        if extra:
            targets.append(extra)
        defaults = {
            "max_bitrate": DEFAULT_BITRATE,
            "max_width": DEFAULT_MAX_WIDTH,
            "max_height": DEFAULT_MAX_HEIGHT,
            "max_fps": DEFAULT_MAX_FPS,
        }
        out = {}
        for key, default in defaults.items():
            vals = [t[key] for t in targets if key in t]
            out[key] = min(vals) if vals else default
        return budget_video_target(out)

    @staticmethod
    def _transcoder_fits(
        tc: Transcoder,
        target: dict[str, int],
        *,
        allow_upscale: bool = False,
        exact_bounds: bool = False,
    ) -> bool:
        """Whether a running Transcoder already satisfies ``target``.

        Allows a 15% bitrate margin so prewarmed 300k encoders are reused
        instantly by 299k LAN views without an extra 0.5 s ffmpeg restart,
        while tightening immediately for lower cellular/HomeHub targets (e.g.
        132k, 480x360) or TMMBR requests. ``allow_upscale`` lets TMMBR /
        reconfigure ramp bitrate back up; ``exact_bounds`` (explicit HomeKit
        ``reconfigure_stream``) also honors resolution and frame-rate upscales.
        """
        if tc.max_width > target["max_width"] or tc.max_height > target["max_height"]:
            return False
        if tc.max_fps > target["max_fps"]:
            return False
        if exact_bounds and (
            tc.max_width < target["max_width"]
            or tc.max_height < target["max_height"]
            or tc.max_fps < target["max_fps"]
        ):
            return False
        margin = 1.0 if exact_bounds else 1.15
        if tc.max_bitrate > target["max_bitrate"] * margin:
            return False
        if allow_upscale and tc.max_bitrate < target["max_bitrate"] * 0.74:
            return False
        return True

    def _migrate_transcoder_sinks(self, old_tc: Transcoder, new_tc: Transcoder) -> None:
        """Move live sessions reading ``old_tc`` onto ``new_tc``.

        Uses ``DirectVideo.switch_source`` to compress ``new_tc``'s cached
        SPS+PPS+IDR onto adjacent 90 kHz ticks right after the previous live
        frame (preserving monotonic SRTP seqs, NACK cache, and immediate RTCP
        SR lip-sync) instead of injecting the cached GOP duration onto the
        live timeline.
        """
        gop = list(new_tc.gop.packets)
        for info in list(self.sessions.values()):
            if info.get("stopping") or info.get("video_tc") is not old_tc:
                continue
            video = info.get("video")
            if video is None:
                continue
            old_tc.remove_sink(video.on_live)
            video.switch_source(gop, [])
            new_tc.add_sink(video.on_live)
            info["video_tc"] = new_tc
            info.pop("awaiting_tc", None)
            info["video_detach"] = lambda v=video, t=new_tc: t.remove_sink(v.on_live)

    def _on_transcoder_keyframe(self, tc: Transcoder) -> None:
        """Promote direct-fallback views onto ``tc`` as soon as it emits its
        first complete encoded IDR."""
        if (
            self._closed
            or not self._smooth
            or tc is not self._transcoder
            or not tc.running
            or tc.generation != self._call_gen
            or not tc.gop.has_keyframe
        ):
            return
        self._promote_direct_sessions(tc)

    def _promote_direct_sessions(self, tc: Transcoder) -> None:
        """Switch any live views currently on direct-panel fallback onto the
        active transcoder ``tc`` without dropping their SRTP session."""
        gop = list(tc.gop.packets)
        if not tc.running or not tc.gop.has_keyframe:
            return
        promoted = 0
        for info in list(self.sessions.values()):
            if (
                info.get("stopping")
                or not info.get("awaiting_tc")
                or info.get("video_tc") is tc
                or info.get("call_gen") not in (None, self._call_gen)
            ):
                continue
            video = info.get("video")
            if video is None:
                continue
            detach = info.pop("video_detach", None)
            if detach:
                detach()
            video.switch_source(gop, [])
            tc.add_sink(video.on_live)
            info["video_tc"] = tc
            info.pop("awaiting_tc", None)
            info["video_detach"] = lambda t=tc, v=video: t.remove_sink(v.on_live)
            promoted += 1
        if promoted:
            self._cancel_transcoder_retry()
            _LOGGER.info(
                "HomeKit: promoted %d direct-fallback view(s) onto transcoder (%dx%d@%dfps %dk)",
                promoted, tc.max_width, tc.max_height, tc.max_fps, tc.max_bitrate,
            )

    def _cancel_transcoder_retry(self) -> None:
        task = getattr(self, "_tc_retry_task", None)
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        self._tc_retry_task = None

    def _schedule_transcoder_retry(self, gen: int, *, immediate: bool = False) -> None:
        """Schedule a bounded mid-call transcoder restart after an unexpected
        exit, startup failure, or delayed first RTP so cellular views recover
        bitrate adaptation."""
        if getattr(self, "_tc_retry_count", 0) >= TRANSCODER_MAX_RETRIES_PER_CALL:
            _LOGGER.warning(
                "HomeKit: encoder restart limit (%d) reached for this call, staying on direct video",
                TRANSCODER_MAX_RETRIES_PER_CALL,
            )
            return
        existing = getattr(self, "_tc_retry_task", None)
        if existing is not None and not existing.done():
            ev = getattr(self, "_direct_rtp_event", None)
            if immediate and ev is not None:
                ev.set()
            return
        self._tc_retry_task = self._spawn(self._retry_transcoder(gen, immediate=immediate))

    def _on_video_first_packet(self, session_info) -> None:
        if self._session_stale(session_info):
            return
        _mark(session_info, "first packet")
        if session_info.get("awaiting_tc") and self._smooth:
            self._schedule_transcoder_retry(self._call_gen, immediate=True)

    def _has_awaiting_tc_sessions(self, gen: int) -> bool:
        return any(
            info.get("awaiting_tc")
            and not info.get("stopping")
            and info.get("call_gen") in (None, gen)
            for info in self.sessions.values()
        )

    async def _retry_transcoder(self, gen: int, *, immediate: bool = False) -> None:
        ev = asyncio.Event()
        self._direct_rtp_event = ev
        try:
            delays = ((0.0,) + TRANSCODER_RETRY_DELAYS) if immediate else TRANSCODER_RETRY_DELAYS
            for attempt, delay in enumerate(delays, 1):
                if delay > 0:
                    ev.clear()
                    try:
                        await asyncio.wait_for(ev.wait(), timeout=delay)
                    except TimeoutError:
                        pass
                # If video RTP has not arrived yet (e.g. delayed first RTP past
                # VIDEO_WAIT), wait for it while the call and awaiting session
                # stay alive instead of abandoning recovery permanently.
                while (
                    not self._closed
                    and self._smooth
                    and gen == self._call_gen
                    and self._live_sessions()
                    and self._has_awaiting_tc_sessions(gen)
                    and not hkm.video_ready(self._hub)
                ):
                    if not (
                        self._hub.video_active
                        or self._hub.in_call
                        or sip.ringing()
                        or sip.answering()
                        or self._answering
                        or self._hub.call_coming
                    ):
                        return
                    ev.clear()
                    try:
                        await asyncio.wait_for(ev.wait(), timeout=0.05)
                    except TimeoutError:
                        pass
                if (
                    self._closed
                    or not self._smooth
                    or gen != self._call_gen
                    or not self._live_sessions()
                    or not hkm.video_ready(self._hub)
                    or not self._has_awaiting_tc_sessions(gen)
                ):
                    return
                used = getattr(self, "_tc_retry_count", 0)
                if used >= TRANSCODER_MAX_RETRIES_PER_CALL:
                    _LOGGER.warning(
                        "HomeKit: encoder restart limit (%d) reached for this call, staying on direct video",
                        TRANSCODER_MAX_RETRIES_PER_CALL,
                    )
                    return
                self._tc_retry_count = used + 1
                _LOGGER.info(
                    "HomeKit: retrying video transcoder (attempt %d/%d, call total %d/%d)",
                    attempt, len(delays), self._tc_retry_count, TRANSCODER_MAX_RETRIES_PER_CALL,
                )
                try:
                    tc = await self._ensure_transcoder()
                except OSError as err:
                    _LOGGER.warning("HomeKit: encoder restart failed: %s", err)
                    continue
                if tc is None or not tc.running or gen != self._call_gen or self._closed:
                    continue
                waited = 0.0
                while (
                    not tc.gop.has_keyframe
                    and tc.running
                    and tc is self._transcoder
                    and gen == self._call_gen
                    and not self._closed
                    and waited < KEYFRAME_WAIT
                ):
                    await asyncio.sleep(0.01)
                    waited += 0.01
                if tc is self._transcoder and tc.running and tc.gop.has_keyframe and gen == self._call_gen:
                    self._promote_direct_sessions(tc)
                    return
        except asyncio.CancelledError:
            pass
        finally:
            if getattr(self, "_direct_rtp_event", None) is ev:
                self._direct_rtp_event = None
            if getattr(self, "_tc_retry_task", None) is asyncio.current_task():
                self._tc_retry_task = None

    async def _ensure_transcoder(
        self,
        session_info=None,
        early: bool = False,
        *,
        target: dict[str, int] | None = None,
        allow_upscale: bool = False,
        exact_bounds: bool = False,
    ) -> Transcoder | None:
        """The current call's encoder, started (or restarted on tighter target)
        if needed; None when there is no call video to encode (or the view
        asking is closing).

        ``early``: a view is placing the call, and its video has not come yet.
        The encoder starts anyway and waits for the first packets on its port
        (see _open_call). If that call never connects, the end of it
        (on_video_ended) stops the encoder, as for any call.

        media_handler's video protocol lives as long as the hub, so the
        protocol cannot tell two calls apart. The call generation can: an
        encoder of an earlier call shows the previous visitor, and is replaced.
        """
        gen = self._call_gen
        # If a cellular ring standby is currently mid-startup for this call and
        # matches the requested target while the primary encoder does not, wait
        # briefly OUTSIDE _transcoder_lock so it can publish and be promoted
        # instead of spawning a duplicate cellular ffmpeg. LAN viewers whose
        # primary encoder already fits never enter this wait.
        standby_task = getattr(self, "_standby_task", None)
        if (
            not early
            and standby_task is not None
            and not standby_task.done()
            and getattr(self, "_standby_task_gen", None) == self._call_gen
            and not self._closed
            and (session_info is None or not session_info.get("stopping"))
        ):
            preview_effective = self._effective_video_target(target)
            cur_tc = self._transcoder
            primary_fits = (
                cur_tc is not None
                and cur_tc.running
                and cur_tc.generation == self._call_gen
                and self._transcoder_fits(
                    cur_tc, preview_effective, allow_upscale=allow_upscale, exact_bounds=exact_bounds
                )
            )
            standby_fits = (
                CELLULAR_PREWARM_TARGET["max_width"] <= preview_effective["max_width"]
                and CELLULAR_PREWARM_TARGET["max_height"] <= preview_effective["max_height"]
                and CELLULAR_PREWARM_TARGET["max_fps"] <= preview_effective["max_fps"]
                and CELLULAR_PREWARM_TARGET["max_bitrate"] <= preview_effective["max_bitrate"] * (
                    1.0 if exact_bounds else 1.15
                )
                and (not exact_bounds or (
                    CELLULAR_PREWARM_TARGET["max_width"] == preview_effective["max_width"]
                    and CELLULAR_PREWARM_TARGET["max_height"] == preview_effective["max_height"]
                    and CELLULAR_PREWARM_TARGET["max_fps"] == preview_effective["max_fps"]
                ))
            )
            if not primary_fits and standby_fits:
                self._standby_wanted = True
                try:
                    await asyncio.wait_for(asyncio.shield(standby_task), timeout=KEYFRAME_WAIT)
                except asyncio.CancelledError:
                    cur_task = asyncio.current_task()
                    if cur_task is not None and cur_task.cancelling():
                        # Propagate cancellation of the waiting viewer task
                        # instead of continuing to spawn a new transcoder.
                        raise
                except (TimeoutError, Exception):  # noqa: BLE001
                    pass
                finally:
                    self._standby_wanted = False

        async with self._transcoder_lock:
            if (self._closed or gen != self._call_gen
                    or (session_info is not None and self._session_stale(session_info))):
                return None
            tc = self._transcoder
            effective = self._effective_video_target(target)
            old_same_call: Transcoder | None = None
            if tc and tc.running and tc.generation == gen:
                if early or self._transcoder_fits(
                    tc, effective, allow_upscale=allow_upscale, exact_bounds=exact_bounds
                ):
                    if not early and not tc.begun:
                        # Warmed up before the call's video (early): it starts from
                        # the group in sequence order now, as any encoder does.
                        tc.begin()
                    if not early and session_info is not None:
                        # A live view attached to the primary encoder (e.g. LAN
                        # 299k): retire any unused cellular ring standby so it
                        # stops consuming CPU for the rest of the call.
                        self._retire_standby()
                    return tc
                # Running for this call, but exceeds the newly negotiated /
                # TMMBR target (e.g. a 132k cellular view opened after a 300k
                # prewarm): keep it feeding live views until the replacement is
                # up so views see no blackout (and survive if the restart fails).
                old_same_call = tc
            elif tc:
                # Dead, or another call's: detach it and close its sockets first.
                self._transcoder = None
                hkm.remove_video_sink(tc.feed, tc.video_proto)
                await tc.stop()
            if (self._closed or gen != self._call_gen or not (early or hkm.video_ready(self._hub))
                    or (early and not self._hub.call_coming)
                    or (session_info is not None and session_info.get("stopping"))):
                # (early) The placed call already failed (a busy panel, #41's
                # silent one) and its end came before this task took the lock:
                # an encoder started now would wait on its port with nobody
                # left to stop it (review of #48).
                # The call is over, or the view is: return None so closed or
                # stopping callers never inherit an encoder.
                return None
            # Promote the warm cellular ring standby when it already satisfies
            # the negotiated target, avoiding a fresh ~130 ms ffmpeg spawn on
            # 4G/5G ring answers while retiring the unused 300k encoder in the
            # background.
            standby = getattr(self, "_standby_transcoder", None)
            if (
                not early
                and standby is not None
                and standby.running
                and standby.generation == gen
                and self._transcoder_fits(
                    standby, effective, allow_upscale=allow_upscale, exact_bounds=exact_bounds
                )
            ):
                self._standby_transcoder = None
                try:
                    if not standby.begun:
                        standby.begin()
                    waited = 0.0
                    while (
                        not standby.gop.has_keyframe
                        and standby.running
                        and gen == self._call_gen
                        and not self._closed
                        and waited < KEYFRAME_WAIT
                    ):
                        await asyncio.sleep(0.01)
                        waited += 0.01
                except BaseException:
                    hkm.remove_video_sink(standby.feed, standby.video_proto)
                    await standby.stop()
                    raise
                if (
                    standby.running
                    and standby.gop.has_keyframe
                    and gen == self._call_gen
                    and not self._closed
                ):
                    self._transcoder = standby
                    if old_same_call is not None:
                        # Preserve any concealed JPEG already produced by the
                        # retiring primary encoder for this ring generation so
                        # snapshots during the ring remain populated while the
                        # video-only standby streams and frame_grabber catches up.
                        if getattr(old_same_call, "last_jpeg", None) and getattr(self, "_last_frame_gen", None) != gen:
                            self._last_frame = old_same_call.last_jpeg
                            self._last_frame_gen = gen
                        self._migrate_transcoder_sinks(old_same_call, standby)
                        hkm.remove_video_sink(old_same_call.feed, old_same_call.video_proto)
                        self._retire(old_same_call.stop)
                        await asyncio.sleep(0)
                    if trace.ON:
                        trace.event("homekit", "standby_promoted")
                    _LOGGER.info(
                        "HomeKit: promoted warm standby transcoder (%dx%d@%dfps %dk)",
                        standby.max_width, standby.max_height, standby.max_fps, standby.max_bitrate,
                    )
                    return standby
                hkm.remove_video_sink(standby.feed, standby.video_proto)
                self._retire(standby.stop)
            # Early, the call has not set its panel yet: the parameters of the
            # panel the view calls. Without them the encoder would miss the
            # first keyframe (seen right after a restart: picture at 3.6 s),
            # so it waits for the video like before.
            sps, pps = hkm.parameter_sets(R.INTERCOM) if early else hkm.parameter_sets()
            if early and not (sps and pps):
                return None
            # Incoming rings lock a fixed square-SAR canvas so panels that
            # switch aspect/resolution after 200 OK (e.g. 40517 720x576 ->
            # 320x240) keep a single SPS without triggering a Home Hub FIR.
            # Outgoing views stay downscale-only so 320x240 is never upscaled.
            fixed_canvas = not early and (
                getattr(self, "_ring_gen", None) == gen or bool(sip.ringing())
            )
            tc = Transcoder(
                sps, pps,
                max_bitrate=effective["max_bitrate"],
                max_width=effective["max_width"],
                max_height=effective["max_height"],
                max_fps=effective["max_fps"],
                fixed_canvas=fixed_canvas,
            )
            tc.generation = gen
            tc.on_exit = self._on_transcoder_exit
            tc.on_keyframe = self._on_transcoder_keyframe

            def attach() -> None:
                tc.video_proto = media.video_proto
                hkm.add_video_sink(tc.feed)

            try:
                ok = await tc.start(hkm.gop_for_direct_video, on_ready=attach, defer=early)
                if ok and old_same_call is not None and not early:
                    # Keep old_same_call feeding live views until the new
                    # encoder produces its first complete keyframe. If it times
                    # out without a keyframe (e.g. damaged panel GOP), reject
                    # the candidate and keep the working encoder instead of
                    # freezing live views.
                    waited = 0.0
                    while (not tc.gop.has_keyframe and tc.running
                           and gen == self._call_gen and not self._closed
                           and waited < KEYFRAME_WAIT):
                        await asyncio.sleep(0.01)
                        waited += 0.01
                    if not tc.running or not tc.gop.has_keyframe:
                        ok = False
            except BaseException:
                # Cancelled (or failed) with ffmpeg possibly running already.
                hkm.remove_video_sink(tc.feed, tc.video_proto)
                await tc.stop()
                raise
            if ok and (gen != self._call_gen or self._closed):
                # The call ended while it started: it belongs to nobody.
                ok = False
            if not ok:
                hkm.remove_video_sink(tc.feed, tc.video_proto)
                await tc.stop()
                if (old_same_call is not None and old_same_call.running
                        and gen == self._call_gen and not self._closed):
                    if not early and not old_same_call.begun:
                        old_same_call.begin()
                    _LOGGER.warning("HomeKit: transcoder reconfigure failed, keeping previous encoder")
                    return old_same_call
                if gen == self._call_gen and not self._closed:
                    _LOGGER.warning("HomeKit: re-encoding did not start, using direct video")
                return None
            self._transcoder = tc
            if not early and (session_info is not None or old_same_call is not None):
                self._retire_standby()
            if old_same_call is not None:
                self._migrate_transcoder_sinks(old_same_call, tc)
                # Detach the old encoder synchronously so panel packets stop
                # feeding it immediately, then retire its ffmpeg/sockets/SDP in
                # a tracked background task. Yield one event-loop turn so
                # teardown begins right away (SIGTERM #1) without blocking the
                # incoming view for ~192-251 ms waiting for ffmpeg to exit.
                hkm.remove_video_sink(old_same_call.feed, old_same_call.video_proto)
                self._retire(old_same_call.stop)
                await asyncio.sleep(0)
            return tc

    def _on_transcoder_exit(self, tc: Transcoder) -> None:
        """Unexpected mid-call transcoder exit: fall attached views back to
        direct panel video via DirectVideo.switch_source() instead of leaving
        them frozen while audio plays, and schedule a bounded transcoder
        restart so cellular views recover bitrate adaptation."""
        if tc is getattr(self, "_standby_transcoder", None):
            self._standby_transcoder = None
            hkm.remove_video_sink(tc.feed, tc.video_proto)
            self._retire(tc.stop)
            return
        if tc is not self._transcoder or self._closed:
            return
        _LOGGER.warning("HomeKit: shared video transcoder exited mid-call, falling back to direct video")
        self._transcoder = None
        hkm.remove_video_sink(tc.feed, tc.video_proto)
        prefix, gop = hkm.gop_for_direct_video()
        prefix_list, gop_list = list(prefix), list(gop)
        migrated = 0
        for info in list(self.sessions.values()):
            if info.get("stopping") or info.get("video_tc") is not tc:
                continue
            video = info.get("video")
            if video is None:
                continue
            tc.remove_sink(video.on_live)
            video.switch_source(gop_list, prefix_list)
            hkm.add_video_sink(video.on_live)
            info.pop("video_tc", None)
            info["awaiting_tc"] = True
            info["video_detach"] = lambda v=video: hkm.remove_video_sink(v.on_live)
            migrated += 1
        if (migrated or self._has_awaiting_tc_sessions(self._call_gen)) and self._smooth and not self._closed:
            self._schedule_transcoder_retry(self._call_gen)
        self._retire(tc.stop)

    def _cancel_pending_reconfigure(self) -> None:
        pending = getattr(self, "_tmmbr_pending", None)
        if pending and not pending.done():
            pending.cancel()
        self._tmmbr_pending = None

    def _schedule_reconfigure(self, delay: float, *, reason: str) -> None:
        """Coalesce suppressed TMMBR / viewer-close changes into one delayed
        reconciliation so the final requested bandwidth is never lost."""
        pending = getattr(self, "_tmmbr_pending", None)
        if pending and not pending.done():
            return
        self._tmmbr_pending = self._spawn(self._deferred_reconfigure(delay, reason))

    async def _deferred_reconfigure(self, delay: float, reason: str) -> None:
        try:
            await asyncio.sleep(max(0.0, delay))
            if self._closed or not self._smooth or not hkm.video_ready(self._hub):
                return
            tc = self._transcoder
            if not tc or not tc.running or tc.generation != self._call_gen:
                return
            effective = self._effective_video_target()
            if self._transcoder_fits(tc, effective, allow_upscale=True):
                return
            self._last_reconfigure_at = time.monotonic()
            await self._reconfigure_transcoder(reason=reason)
        except asyncio.CancelledError:
            pass
        finally:
            if getattr(self, "_tmmbr_pending", None) is asyncio.current_task():
                self._tmmbr_pending = None

    async def _reconfigure_transcoder(self, *, reason: str, exact_bounds: bool = False) -> None:
        if not self._smooth or self._closed or not hkm.video_ready(self._hub):
            return
        _LOGGER.debug("HomeKit: reconfiguring transcoder (%s)", reason)
        if trace.ON:
            trace.event("homekit", "reconfigure", kbps=self._effective_video_target().get("max_bitrate"))
        await self._ensure_transcoder(allow_upscale=True, exact_bounds=exact_bounds)

    def _on_tmmbr(self, session_info, kbps: int) -> None:
        """React to RTCP TMMBR bandwidth requests from the phone or Home Hub."""
        if not self._smooth or session_info.get("stopping"):
            return
        gen = session_info.get("call_gen")
        if gen is not None and gen != self._call_gen:
            return
        neg_max = session_info.get("_vimar_negotiated_max_bitrate")
        capped = max(MIN_BITRATE, min(kbps, neg_max) if neg_max else kbps)
        session_info["_vimar_tmmbr_bitrate"] = capped
        session_info.setdefault("v_target", {})["max_bitrate"] = _effective_session_bitrate(session_info) or capped
        tc = self._transcoder
        if not tc or not tc.running or tc.generation != self._call_gen:
            return
        # Check the effective target across all live views BEFORE stamping
        # _last_reconfigure_at or spawning a task: in a multi-view call (e.g.
        # LAN 299k + cellular 96k), a high TMMBR from the LAN phone does not
        # change the shared minimum (96k), so it must neither spam logs nor
        # starve a genuine drop from the cellular view.
        effective = self._effective_video_target(session_info.get("v_target"))
        if self._transcoder_fits(tc, effective, allow_upscale=True):
            return
        now = time.monotonic()
        wait = RECONFIGURE_MIN_INTERVAL - (now - self._last_reconfigure_at)
        if self._transcoder_lock.locked():
            # A transcoder start/replacement is already in flight; coalesce this
            # TMMBR into a deferred check instead of queuing a competing
            # reconfigure or prematurely stamping _last_reconfigure_at, still
            # honoring RECONFIGURE_MIN_INTERVAL so a stale pre-upgrade TMMBR
            # arriving during reconfigure_stream cannot thrash back down 250 ms
            # later.
            self._schedule_reconfigure(max(0.25, wait), reason=f"TMMBR {capped}k (in-flight)")
            return
        if wait > 0:
            # Inside the rate-limit interval: coalesce into one delayed
            # reconciliation instead of dropping the final requested bitrate.
            self._schedule_reconfigure(wait, reason=f"TMMBR {capped}k (deferred)")
            return
        self._cancel_pending_reconfigure()
        self._last_reconfigure_at = now
        _LOGGER.info("HomeKit: TMMBR %d kbit/s from %s (re-encoder %d -> %d kbit/s)",
                     capped, session_info.get("address"), tc.max_bitrate, effective["max_bitrate"])
        self._spawn(self._reconfigure_transcoder(reason=f"TMMBR {capped}k"))

    async def _stop_transcoder(self) -> None:
        self._cancel_transcoder_retry()
        self._standby_wanted = False
        self._cancel_standby_expiry()
        standby_task = getattr(self, "_standby_task", None)
        self._standby_task = None
        self._standby_task_gen = None
        if standby_task is not None and not standby_task.done():
            standby_task.cancel()
        async with self._transcoder_lock:
            tc, self._transcoder = self._transcoder, None
            standby = getattr(self, "_standby_transcoder", None)
            self._standby_transcoder = None
            if tc:
                hkm.remove_video_sink(tc.feed, tc.video_proto)
            if standby:
                hkm.remove_video_sink(standby.feed, standby.video_proto)
            to_stop = [t for t in (tc, standby) if t is not None]
            if to_stop:
                await asyncio.gather(*(t.stop() for t in to_stop))
        if standby_task is not None and standby_task is not asyncio.current_task():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await standby_task

    # ── gate ──

    def _set_lock_target(self, value: int) -> None:
        if value == LOCK_UNSECURED:
            self._spawn(self._open_gate())

    async def _open_gate(self) -> None:
        """Pulse the strike. Report unlocked, then unknown (never locked), and
        reset the target so the next tap opens again. A refused open is jammed
        for a few seconds first (GATE_REFUSED)."""
        ok, result, code = await self._hub.async_door()
        if ok:
            _LOGGER.info("HomeKit: gate opened")
            self._char_lock_current.set_value(LOCK_UNSECURED)
            await asyncio.sleep(GATE_RELOCK_SECONDS)
        else:
            _LOGGER.error("HomeKit: opening the gate failed: %s %s", result, code)
            if result in GATE_REFUSED:
                self._char_lock_current.set_value(LOCK_JAMMED)
                await asyncio.sleep(GATE_JAMMED_SECONDS)
        self._char_lock_target.set_value(LOCK_SECURED)
        self._char_lock_current.set_value(LOCK_UNKNOWN)

    # ── snapshot ──

    async def async_get_snapshot(self, image_size) -> bytes:
        """The picture for the Home tile and the ring notification."""
        if not trace.ON:
            return await self._get_snapshot(image_size)
        ref, started = trace.live(), time.monotonic()
        trace.event("snapshot", "request", ref)
        frame = await self._get_snapshot(image_size)
        tc = self._transcoder
        source = ("idle" if frame is hkm.IDLE_IMAGE
                  else "encoder" if tc is not None and frame is tc.last_jpeg
                  else "grabber" if frame is hkm.last_frame()
                  else "kept")
        trace.event("snapshot", f"from_{source}", ref, ms=trace.ms_since(started), **trace.picture(frame))
        return frame

    async def _get_snapshot(self, image_size) -> bytes:
        """The latest frame of this call or ring, else the last one we saw.

        The frame grabber drops its image when the call ends; the Home tile
        keeps showing who was at the door between calls (_keep_last_frame).
        Throughout an incoming ring AND its answered call lifetime
        (_ring_gen == call_gen), never fall back to a previous visitor's cached
        frame or historical disk photo: return a same-generation frame
        immediately if already captured (including a preserved primary-encoder
        JPEG after video-only standby promotion), else IDLE_IMAGE on timeout.
        """
        gen = self._call_gen
        is_incoming = bool(
            sip.ringing()
            or sip.answering()
            or (self._hub.in_call and getattr(self, "_ring_gen", None) == gen)
        )
        frame = self._live_picture(gen)
        waited = 0.0
        while not frame and waited < SNAPSHOT_WAIT and (
            self._call_gen == gen and (sip.ringing() or sip.answering() or self._hub.in_call)
        ):
            await asyncio.sleep(0.02)
            waited += 0.02
            frame = self._live_picture(gen)
        if waited:
            _LOGGER.debug("HomeKit: snapshot waited %.1f s for the first frame (%s)",
                          waited, "got it" if frame else "none")
        if frame and self._call_gen == gen:
            self._last_frame = frame
            self._last_frame_gen = gen
            return frame
        now_incoming = bool(
            sip.ringing()
            or sip.answering()
            or (self._hub.in_call and getattr(self, "_ring_gen", None) == self._call_gen)
        )
        if is_incoming or now_incoming:
            # Active incoming ring or answered incoming call timed out (or
            # transitioned) without a frame from this visitor: reuse
            # _last_frame only if it came from this exact generation; otherwise
            # return the neutral placeholder.
            if (
                self._last_frame is not None
                and getattr(self, "_last_frame_gen", None) == gen
                and self._call_gen == gen
            ):
                return self._last_frame
            return hkm.IDLE_IMAGE
        if self._last_frame is None and not self._photo_read and self._hass is not None:
            # Nothing seen since Home Assistant started: the last ring photo
            # rather than the placeholder, as before the restart.
            self._photo_read = True
            photo = await self._hass.async_add_executor_job(hkm.last_ring_photo)
            if (
                self._call_gen != gen
                or sip.ringing()
                or sip.answering()
                or (self._hub.in_call and getattr(self, "_ring_gen", None) == self._call_gen)
            ):
                # A ring started while reading the previous visitor's photo off
                # disk: never present that historical photo as the new visitor.
                self._photo_read = False
                return self._live_picture() or hkm.IDLE_IMAGE
            if self._last_frame is None:
                self._last_frame = photo
        return self._last_frame or hkm.IDLE_IMAGE

    async def _keep_last_frame(self) -> None:
        """Copy the latest live frame, so the tile outlives the call.

        Snapshots are rarely asked for while a view is open, and the frame
        grabber drops its picture when the call ends: without this the tile
        went black once the Home app refreshed it after a view.
        """
        while not self._closed:
            gen = self._call_gen
            frame = self._live_picture(gen)
            if frame and gen == self._call_gen:
                self._last_frame = frame
                self._last_frame_gen = gen
            await asyncio.sleep(FRAME_KEEP_EVERY)

    def _live_picture(self, expected_gen: int | None = None) -> bytes | None:
        """This call's latest picture.

        The re-encoder's first: it conceals lost packets, so it has a picture
        a few tenths of a second into the ring. The frame grabber waits for a
        complete keyframe: on a 40517, when the relay lost part of the first
        one, that took 3.6 s and the ring notification came out black. If a
        video-only standby was promoted and frame_grabber has not delivered a
        newer frame yet, reuse the same-generation preserved JPEG immediately
        without paying a 3 s snapshot wait.
        """
        if expected_gen is not None and expected_gen != self._call_gen:
            return None
        tc = self._transcoder
        if tc and tc.running and tc.generation == self._call_gen and tc.last_jpeg:
            return tc.last_jpeg
        live = hkm.last_frame()
        if live:
            return live
        if self._last_frame is not None and getattr(self, "_last_frame_gen", None) == self._call_gen:
            return self._last_frame
        return None

    # ── streaming session ──

    def set_endpoints(self, value, stream_idx=None):
        """Like pyhap's, but with ports of ours that we actually listen on.

        pyhap sends the phone its own ports back as if they were the
        accessory's and opens nothing. For audio that meant nobody ever heard
        whoever answered.
        """
        if stream_idx is None:
            stream_idx = 0
        objs = tlv.decode(value, from_base64=True)
        session_id = UUID(bytes=objs[SETUP_TYPES["SESSION_ID"]])

        addr = tlv.decode(objs[SETUP_TYPES["ADDRESS"]])
        address = addr[SETUP_ADDR_INFO["ADDRESS"]].decode("utf8")
        target_video_port = struct.unpack("<H", addr[SETUP_ADDR_INFO["VIDEO_RTP_PORT"]])[0]
        target_audio_port = struct.unpack("<H", addr[SETUP_ADDR_INFO["AUDIO_RTP_PORT"]])[0]

        video = tlv.decode(objs[SETUP_TYPES["VIDEO_SRTP_PARAM"]])
        audio = tlv.decode(objs[SETUP_TYPES["AUDIO_SRTP_PARAM"]])
        v_key = video[SETUP_SRTP_PARAM["MASTER_KEY"]]
        v_salt = video[SETUP_SRTP_PARAM["MASTER_SALT"]]
        a_key = audio[SETUP_SRTP_PARAM["MASTER_KEY"]]
        a_salt = audio[SETUP_SRTP_PARAM["MASTER_SALT"]]

        self._drop_stale_sessions()
        # Audio socket first: the phone may send as soon as it has the answer.
        a_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        a_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        a_sock.bind(("0.0.0.0", 0))  # noqa: S104
        a_sock.setblocking(False)
        local_a_port = a_sock.getsockname()[1]
        # Video socket: direct video leaves from it and the phone's RTCP comes
        # back to it. For a call without video ffmpeg takes the port over.
        v_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        v_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        v_sock.bind(("0.0.0.0", 0))  # noqa: S104
        v_sock.setblocking(False)
        local_v_port = v_sock.getsockname()[1]

        suite = SRTP_CRYPTO_SUITES["AES_CM_128_HMAC_SHA1_80"]
        video_srtp = tlv.encode(
            SETUP_SRTP_PARAM["CRYPTO"], suite,
            SETUP_SRTP_PARAM["MASTER_KEY"], v_key,
            SETUP_SRTP_PARAM["MASTER_SALT"], v_salt)
        audio_srtp = tlv.encode(
            SETUP_SRTP_PARAM["CRYPTO"], suite,
            SETUP_SRTP_PARAM["MASTER_KEY"], a_key,
            SETUP_SRTP_PARAM["MASTER_SALT"], a_salt)
        video_ssrc = int.from_bytes(os.urandom(3), "big")
        audio_ssrc = int.from_bytes(os.urandom(3), "big")

        res_address = tlv.encode(
            SETUP_ADDR_INFO["ADDRESS_VER"], self.stream_address_isv6,
            SETUP_ADDR_INFO["ADDRESS"], self.stream_address.encode("utf-8"),
            SETUP_ADDR_INFO["VIDEO_RTP_PORT"], struct.pack("<H", local_v_port),
            SETUP_ADDR_INFO["AUDIO_RTP_PORT"], struct.pack("<H", local_a_port))
        response = tlv.encode(
            SETUP_TYPES["SESSION_ID"], session_id.bytes,
            SETUP_TYPES["STATUS"], SETUP_STATUS["SUCCESS"],
            SETUP_TYPES["ADDRESS"], res_address,
            SETUP_TYPES["VIDEO_SRTP_PARAM"], video_srtp,
            SETUP_TYPES["AUDIO_SRTP_PARAM"], audio_srtp,
            SETUP_TYPES["VIDEO_SSRC"], struct.pack("<I", video_ssrc),
            SETUP_TYPES["AUDIO_SSRC"], struct.pack("<I", audio_ssrc),
            to_base64=True)

        self.sessions[session_id] = {
            "id": session_id,
            "stream_idx": stream_idx,
            "address": address,
            "v_port": target_video_port,
            "v_srtp_key": to_base64_str(v_key + v_salt),
            "v_ssrc": video_ssrc,
            "a_port": target_audio_port,
            "a_srtp_key": to_base64_str(a_key + a_salt),
            "a_ssrc": audio_ssrc,
            "local_v_port": local_v_port,
            "local_a_port": local_a_port,
            "a_sock": a_sock,
            "v_sock": v_sock,
            "created": time.monotonic(),
            # Start and close take turns: a stop that arrives while
            # start_stream works waits for it, then closes what it opened.
            "lock": asyncio.Lock(),
        }
        self._rewarm_standby()
        self._extend_pending_hangup()
        if trace.ON:
            trace.event("homekit", "setup", trace.session_ref(self.sessions[session_id], opening=True))
        _LOGGER.debug("HomeKit: session %s, phone %s v%d a%d, ours v%d a%d",
                      session_id, address, target_video_port, target_audio_port,
                      local_v_port, local_a_port)
        self._management[stream_idx].get_characteristic("SetupEndpoints").set_value(
            response)

    def _drop_stale_sessions(self) -> None:
        """Sessions prepared and never started (the phone changed its mind),
        and sessions we closed ourselves (the call ended, ffmpeg exited) whose
        stop the phone never sent. Closed ones stay a minute: pyhap deletes
        the session right after our stop_stream returns.

        One never started goes through the normal close: if anything of it
        got open (the hub's viewer, a video sink), closing its sockets alone
        would leave the rest behind."""
        now = time.monotonic()
        for sid, info in list(self.sessions.items()):
            never_started = ("proc" not in info and not info.get("starting")
                             and not info.get("stopping")
                             and now - info.get("created", now) > 60)
            closed = now - info.get("closed_at", now) > 60
            if never_started:
                self._spawn(self._close_session(info))
            elif closed:
                _close_quietly(info.get("a_sock"))
                _close_quietly(info.get("v_sock"))
            if never_started or closed:
                del self.sessions[sid]

    async def start_stream(self, session_info, stream_config) -> bool:
        # A view on its way up: the end of the call closes it too.
        session_info["starting"] = True
        # The view's timeline: every stage in ms from here (see _mark).
        session_info["t0"], session_info["timeline"] = time.monotonic(), {}
        if trace.ON:
            cfg = {k: stream_config.get(k) or 0 for k in ("width", "height", "fps")}
            trace.event("homekit", "start", trace.session_ref(session_info, opening=True),
                        kbps=stream_config.get("v_max_bitrate") or 0,
                        ptime_ms=stream_config.get("a_packet_time") or 0,
                        audio_khz=stream_config.get("a_sample_rate") or 0, **cfg)
        try:
            async with session_info["lock"]:
                ok = await self._open_stream(session_info, stream_config)
        except asyncio.CancelledError:
            # pyhap gave up on it: nobody will call stop_stream.
            self._spawn(self._close_session(session_info))
            raise
        except Exception:  # noqa: BLE001
            # ffmpeg missing, a socket refused, a bug: whatever got open
            # (the hub's viewer, the video sink on the hub's protocol, the
            # sockets) is released below, like any failed start.
            _LOGGER.exception("HomeKit: the view did not start")
            ok = False
        finally:
            session_info.pop("starting", None)
        # Closed while starting: for pyhap it started and then stopped. With
        # False pyhap deleted the session that its own stop was about to delete.
        if session_info.get("stopping"):
            return True
        if not ok:
            # pyhap drops a session that failed to start without calling
            # stop_stream: its sockets and its place among the hub's viewers
            # are released here, or every later auto-call is never hung up.
            await self._close_session(session_info)
        return ok

    async def _open_call(self, session_info) -> bool:
        """Get a call (or the ring preview) carrying media for this view."""
        if not sip.ringing():
            # Another phone is placing a new outgoing call while a previous
            # ring's view was held: release that held view immediately so its
            # viewer slot and bitrate constraints do not interfere.
            self._release_held()
        session_info["_opening_call"] = True
        try:
            if self._hangup_timer is not None:
                _LOGGER.info("HomeKit: new view took over before hang-up")
                self._cancel_pending_hangup()
            opened = await self._hub.stream_opened(reflex_guard=False)
            _mark(session_info, "stream_opened")
        finally:
            session_info.pop("_opening_call", None)
            # stream_opened counts the viewer on its first line, before any
            # await, even when it says no call is coming or this start is
            # cancelled: the close has to give that place back either way.
            session_info["viewer"] = True
        if not opened or session_info.get("stopping"):
            # Closed while the hub was placing the call: nothing more for it,
            # above all no answer. The close gives the viewer back.
            return False
        session_info["call_gen"] = self._call_gen
        if self._smooth and not hkm.video_ready(self._hub) and not sip.ringing():
            # Not during a ring: its panel may not be R.INTERCOM, whose SPS/PPS
            # the early start takes, and its early media brings the video
            # within a few hundred ms anyway (review of #48).
            # The re-encoder's ffmpeg takes about half a second to start. Started
            # only once the call's video arrived, it was the longest stage of a
            # view on a 40515: call at 1.15 s, re-encoder ready at 2.0-2.1 s (#32).
            # Started now with this view's negotiated target, it is ready when
            # the first packets arrive — with no second ffmpeg spawn on cellular.
            self._spawn(self._ensure_transcoder(
                session_info, early=True, target=session_info.get("v_target")))
        # A real 180 Ringing without early media (offerless INVITE or failed
        # early preview): video_active cannot become True until someone answers.
        # In answer-on-open mode answer immediately before waiting; in Talk mode
        # proceed straight to opening the audio bridge (AudioTap silence) so the
        # phone enables Talk and the user's voice can answer the ring.
        ring_no_early = bool(
            sip.ringing()
            and sip.pending_incoming.get("active")
            and not sip.pending_incoming.get("early")
            and (sip.pending_incoming.get("resp") or "").startswith("SIP/2.0 180")
        )
        session_info["ring_no_early"] = ring_no_early
        if ring_no_early and self._answer_on_open and not self._hub.in_call:
            self._spawn(self._answer_for(session_info, "view opened"))
        waited = 0.0
        while not (self._hub.video_active or self._hub.in_call) and waited < CALL_WAIT:
            if session_info.get("stopping"):
                return False
            if ring_no_early and not self._answer_on_open and sip.ringing():
                break
            if not self._hub.call_coming:
                # The auto-call already failed (486 Busy Here, 404, 503) or the
                # ring ended before video arrived: fail immediately instead of
                # leaving the Home app spinning for the full 15 s CALL_WAIT.
                _LOGGER.warning("HomeKit: call ended before connecting (after %.1f s)", waited)
                return False
            await asyncio.sleep(0.01)
            waited += 0.01
        if not (self._hub.video_active or self._hub.in_call or (ring_no_early and sip.ringing())):
            _LOGGER.warning("HomeKit: no call after %.0f s", CALL_WAIT)
            return False
        _mark(session_info, "call")
        if self._answer_on_open:
            # Not awaited: the view goes on opening while the answer travels
            # (a round trip through the relay). Early media already brings
            # the picture and the sound.
            self._spawn(self._answer_for(session_info, "view opened"))
        if hkm.video_negotiated(self._hub):
            # SIP 200 OK / 183 already negotiated an active video stream: let
            # _open_audio() start immediately instead of blocking first audio
            # for 350-520 ms while _open_video() awaits the first video packet.
            return not session_info.get("stopping")
        if ring_no_early and not self._answer_on_open and sip.ringing() and not self._hub.in_call:
            # 180 Ringing without early media cannot deliver panel video until
            # Talk answers and ACK carries SDP. Skip VIDEO_WAIT so _open_audio()
            # opens AudioBridge immediately (~2 s saved) while _open_video()
            # feeds a replaceable black H.264 placeholder on v_sock.
            return not session_info.get("stopping")
        waited = 0.0
        while not hkm.video_ready(self._hub) and waited < VIDEO_WAIT:
            if session_info.get("stopping"):
                return False
            await asyncio.sleep(0.01)
            waited += 0.01
        return not session_info.get("stopping")

    async def _open_stream(self, session_info, stream_config) -> bool:
        """Open the call, then video and audio side by side. Each piece goes
        into session_info as soon as it exists, so a close finds it mid-way.

        The audio needs only to know whether the call has video (without it,
        its ffmpeg sends a black picture). When SIP SDP already negotiated
        video, audio starts as soon as the call connects while _open_video()
        waits for the first video packet in parallel."""
        # Record the negotiated video target BEFORE _open_call so the early
        # transcoder launches directly at cellular/HomeHub bounds (e.g. 132k,
        # 480x360) instead of starting at 300k and immediately restarting.
        # Keep the negotiated ceiling under a private key (not "v_max_bitrate"):
        # HAP-python's Camera._start_stream() runs opts.update(session_info)
        # after decoding a reconfigure TLV, which would otherwise clobber the
        # newly requested bitrate with the initial value.
        session_info["call_gen"] = self._call_gen
        target = _video_target(stream_config)
        if target:
            session_info["v_target"] = target
            if "max_bitrate" in target:
                session_info["_vimar_negotiated_max_bitrate"] = target["max_bitrate"]
        if not await self._open_call(session_info) or session_info.get("stopping"):
            return False
        session_info["call_gen"] = self._call_gen
        pending_ring_video = bool(
            session_info.get("ring_no_early")
            and (
                (sip.ringing() and not self._hub.in_call)
                or sip.answering()
                or (self._hub.in_call and sip.call_state.get("incoming")
                    and sip.call_state.get("remote_sdp") is None)
            )
            and not hkm.video_ready(self._hub)
            and not hkm.video_negotiated(self._hub)
        )
        session_info["pending_ring_video"] = pending_ring_video
        direct = hkm.video_ready(self._hub) or hkm.video_negotiated(self._hub) or pending_ring_video
        # gather: a cancelled start cancels both; each part's pieces are in
        # session_info already, and the close releases them.
        video_mode, audio_ok = await asyncio.gather(
            self._open_video(session_info, stream_config, direct),
            self._open_audio(session_info, stream_config, direct),
            return_exceptions=True)
        for result in (video_mode, audio_ok):
            if isinstance(result, BaseException):
                raise result
        if video_mode is None or not audio_ok or session_info.get("stopping"):
            return False
        if trace.ON:
            trace.event("homekit", "started", trace.session_ref(session_info))
        _LOGGER.info("HomeKit: stream started to %s (PID %d, video %s, cfg %s) in %d ms (%s)",
                     session_info["address"], session_info["proc"].pid, video_mode,
                     _format_stream_config(stream_config),
                     _elapsed_ms(session_info), _timeline_summary(session_info))
        return True

    async def _open_video(self, session_info, stream_config, direct: bool) -> str | None:
        """The panel's video to the phone, direct or re-encoded. None: the
        view is closing."""
        address = session_info["address"]
        v_port = session_info["v_port"]
        v_pt = _pt(stream_config.get("v_payload_type"), 99)
        target = session_info.get("v_target") or _video_target(stream_config)
        if target and "v_target" not in session_info:
            session_info["v_target"] = target
            if "max_bitrate" in target:
                session_info["_vimar_negotiated_max_bitrate"] = target["max_bitrate"]
        video_mode = "black (audio-only call)"
        if direct:
            video = DirectVideo(session_info["v_sock"], (address, v_port),
                                session_info["v_srtp_key"], session_info["v_ssrc"], v_pt)
            session_info["video"] = video
            if trace.ON:
                video.trace_ref = trace.session_ref(session_info)
            video.on_first_packet = lambda: self._on_video_first_packet(session_info)
            video.on_tmmbr = lambda kbps: self._on_tmmbr(session_info, kbps)
            await video.open()
            if self._session_stale(session_info):
                return None
            if session_info.get("pending_ring_video") and not hkm.video_ready(self._hub):
                # 180 Ringing without early media in Talk mode: keep v_sock on
                # DirectVideo, feed a replaceable black H.264 stream so iOS
                # opens the live view + Talk button immediately, and upgrade
                # seamlessly via DirectVideo.switch_source() once Talk answers
                # and panel video arrives.
                _mark(session_info, "video begin")
                video.begin([], [])
                await self._start_black_placeholder(session_info, video)
                if self._session_stale(session_info):
                    return None
                session_info["video_upgrade_task"] = self._spawn(
                    self._upgrade_ring_video(session_info, stream_config, video)
                )
                return "black placeholder (180 ring)"
            if not hkm.video_ready(self._hub):
                # Audio already started in parallel once SIP negotiated video;
                # wait here for the first video RTP packet from the panel.
                waited = 0.0
                while not hkm.video_ready(self._hub) and waited < VIDEO_WAIT:
                    if self._session_stale(session_info):
                        return None
                    await asyncio.sleep(0.01)
                    waited += 0.01
            if not hkm.video_ready(self._hub):
                # SDP negotiated video, but no video RTP arrived within
                # VIDEO_WAIT: feed a replaceable black H.264 placeholder so the
                # phone still gets a valid picture (as before parallel audio)
                # and upgrades seamlessly via switch_source() if RTP arrives.
                _mark(session_info, "video begin")
                video.begin([], [])
                await self._start_black_placeholder(session_info, video)
                if self._session_stale(session_info):
                    return None
                session_info["video_upgrade_task"] = self._spawn(
                    self._upgrade_ring_video(session_info, stream_config, video)
                )
                return "black placeholder (no video yet)"
            if not hkm.gop_has_keyframe():
                # No whole keyframe cached (e.g. just after a lost packet): ask
                # for one now. A panel that honours it (the 40515: IDR in about
                # 0.25 s) opens the view at once instead of at its next own
                # keyframe (up to 3 s); one that ignores it (the 40517) loses
                # nothing but the request. Both paths below need a panel IDR:
                # the re-encoder decodes from it too.
                self._spawn(sip.send_keyframe_request())
            tc = (await self._ensure_transcoder(session_info, target=target)
                  if self._smooth else None)
            if tc:
                _mark(session_info, "transcoder")
            if self._session_stale(session_info):
                return None
            if tc:
                waited = 0.0
                while waited < KEYFRAME_WAIT:
                    if self._session_stale(session_info):
                        return None
                    # A tighter concurrent view or TMMBR may replace tc while we
                    # wait for its first keyframe: follow the live replacement
                    # so we never attach to a stopped encoder.
                    cur = self._transcoder
                    if cur is not tc and cur and cur.running and cur.generation == self._call_gen:
                        tc = cur
                    if tc is self._transcoder and tc.running and tc.gop.has_keyframe:
                        break
                    await asyncio.sleep(0.01)
                    waited += 0.01
            if self._session_stale(session_info):
                return None
            if tc and tc is self._transcoder and tc.running and tc.gop.has_keyframe:
                _mark(session_info, "keyframe")
                # No await until attached (see below).
                gop = list(tc.gop.packets)
                _mark(session_info, "video begin")
                video.begin(gop, [])
                tc.add_sink(video.on_live)
                session_info["video_tc"] = tc
                session_info["video_detach"] = lambda t=tc, v=video: t.remove_sink(v.on_live)
                video_mode = "re-encoded"
            else:
                waited = 0.0
                while not hkm.gop_has_keyframe() and waited < KEYFRAME_WAIT:
                    if self._session_stale(session_info):
                        return None
                    await asyncio.sleep(0.01)
                    waited += 0.01
                if self._session_stale(session_info):
                    return None
                if hkm.gop_has_keyframe():
                    _mark(session_info, "keyframe")
                # No await from here until attached: the replayed group and the
                # live packets must meet without a lost or doubled packet.
                prefix, gop = hkm.gop_for_direct_video()
                _mark(session_info, "video begin")
                video.begin(gop, prefix)
                hkm.add_video_sink(video.on_live)
                session_info["video_detach"] = lambda: hkm.remove_video_sink(video.on_live)
                if self._smooth:
                    # Mark smooth-mode direct fallback recoverable so cellular
                    # views never stay pinned on raw ~1.5 Mbit/s panel RTP.
                    session_info["awaiting_tc"] = True
                    if self._transcoder is None:
                        self._schedule_transcoder_retry(self._call_gen)
                    elif (
                        self._transcoder.running
                        and self._transcoder.generation == self._call_gen
                        and self._transcoder.gop.has_keyframe
                    ):
                        self._promote_direct_sessions(self._transcoder)
                        video_mode = "re-encoded"
                        return video_mode
                video_mode = "direct"
        else:
            _close_quietly(session_info.pop("v_sock", None))

        return video_mode

    async def _start_black_placeholder(self, session_info, video) -> None:
        """Feed a lightweight 5 fps black H.264 RTP stream into ``video`` over
        loopback while a Talk-mode 180 Ringing view awaits answer and video."""
        loop = asyncio.get_running_loop()
        session_info["placeholder_stopped"] = False

        def _on_pkt(data: bytes, _addr) -> None:
            if (
                session_info.get("stopping")
                or session_info.get("placeholder_stopped")
                or len(data) < 12
                or is_rtcp(data)
            ):
                return
            video.on_live(data)

        tr, _ = await loop.create_datagram_endpoint(
            lambda: _Datagrams(_on_pkt), local_addr=("127.0.0.1", 0)
        )
        local_port = tr.get_extra_info("sockname")[1]
        session_info["placeholder_tr"] = tr
        cmd = [
            ffmpeg_binary(), "-hide_banner", "-nostats", "-loglevel", "warning",
            "-re", "-f", "lavfi", "-i", "color=c=black:s=320x240:r=5",
            "-an", "-c:v", "libx264", "-preset", "ultrafast",
            "-tune", "zerolatency", "-profile:v", "baseline", "-pix_fmt", "yuv420p",
            "-g", "5", "-x264-params", "repeat-headers=1:slices=1",
            "-payload_type", "96",
            "-f", "rtp", f"rtp://127.0.0.1:{local_port}?pkt_size=1200",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
        except OSError as err:
            _LOGGER.warning("HomeKit: 180-ring black video placeholder did not start: %s", err)
            session_info.pop("placeholder_tr", None)
            tr.close()
            return
        if self._session_stale(session_info) or session_info.get("placeholder_stopped"):
            session_info.pop("placeholder_tr", None)
            tr.close()
            self._retire_proc(proc)
            return
        session_info["placeholder_proc"] = proc
        session_info["placeholder_stderr_task"] = self._spawn(
            log_stderr(proc, "ffmpeg HomeKit placeholder")
        )

    def _detach_placeholder(self, session_info):
        """Synchronously disconnect the 180-ring black placeholder transport
        and upgrade watcher, returning its ffmpeg process (if any) to stop."""
        session_info["placeholder_stopped"] = True
        upgrade = session_info.pop("video_upgrade_task", None)
        if upgrade is not None and upgrade is not asyncio.current_task() and not upgrade.done():
            upgrade.cancel()
        stderr_task = session_info.pop("placeholder_stderr_task", None)
        if stderr_task is not None and not stderr_task.done():
            stderr_task.cancel()
        tr = session_info.pop("placeholder_tr", None)
        if tr is not None:
            tr.close()
        return session_info.pop("placeholder_proc", None)

    async def _upgrade_ring_video(self, session_info, stream_config, video) -> None:
        """Wait for panel video after Talk answers a 180 Ringing dialog, then
        replace the black placeholder with transcoded or direct panel video on
        the existing DirectVideo SRTP session."""
        gen = session_info.get("call_gen")
        try:
            while (
                not self._closed
                and not session_info.get("stopping")
                and (gen is None or gen == self._call_gen)
                and not hkm.video_ready(self._hub)
            ):
                if not (
                    sip.ringing()
                    or sip.answering()
                    or self._answering
                    or self._hub.in_call
                    or self._hub.video_active
                    or self._hub.call_coming
                ):
                    return
                await asyncio.sleep(0.02)
            if (
                self._closed
                or session_info.get("stopping")
                or (gen is not None and gen != self._call_gen)
                or not hkm.video_ready(self._hub)
            ):
                return
            if not hkm.gop_has_keyframe():
                self._spawn(sip.send_keyframe_request())
            target = session_info.get("v_target") or _video_target(stream_config)
            try:
                tc = (await self._ensure_transcoder(session_info, target=target)
                      if self._smooth else None)
            except OSError as err:
                _LOGGER.warning("HomeKit: ring encoder unavailable, using direct video: %s", err)
                tc = None
            if tc:
                waited = 0.0
                while waited < KEYFRAME_WAIT:
                    if session_info.get("stopping") or (gen is not None and gen != self._call_gen):
                        return
                    cur = self._transcoder
                    if cur is not tc and cur and cur.running and cur.generation == self._call_gen:
                        tc = cur
                    if tc is self._transcoder and tc.running and tc.gop.has_keyframe:
                        break
                    await asyncio.sleep(0.01)
                    waited += 0.01
            if session_info.get("stopping") or (gen is not None and gen != self._call_gen):
                return
            if tc and tc is self._transcoder and tc.running and tc.gop.has_keyframe:
                proc = self._detach_placeholder(session_info)
                gop = list(tc.gop.packets)
                video.switch_source(gop, [])
                tc.add_sink(video.on_live)
                session_info["video_tc"] = tc
                session_info.pop("awaiting_tc", None)
                session_info["video_detach"] = lambda t=tc, v=video: t.remove_sink(v.on_live)
                _LOGGER.info("HomeKit: upgraded 180-ring placeholder to re-encoded video")
            else:
                waited = 0.0
                while not hkm.gop_has_keyframe() and waited < KEYFRAME_WAIT:
                    if session_info.get("stopping") or (gen is not None and gen != self._call_gen):
                        return
                    await asyncio.sleep(0.01)
                    waited += 0.01
                if session_info.get("stopping") or (gen is not None and gen != self._call_gen):
                    return
                proc = self._detach_placeholder(session_info)
                prefix, gop = hkm.gop_for_direct_video()
                video.switch_source(gop, prefix)
                hkm.add_video_sink(video.on_live)
                session_info["video_detach"] = lambda v=video: hkm.remove_video_sink(v.on_live)
                if self._smooth:
                    session_info["awaiting_tc"] = True
                    # The first IDR callback may have run while we were
                    # waiting for a decodable panel GOP.
                    current = self._transcoder
                    if current is None or not current.running:
                        self._schedule_transcoder_retry(self._call_gen)
                    else:
                        self._on_transcoder_keyframe(current)
                _LOGGER.info("HomeKit: replaced 180-ring placeholder with panel video")
            if proc is not None:
                self._retire_proc(proc)
        except asyncio.CancelledError:
            pass
        finally:
            if session_info.get("video_upgrade_task") is asyncio.current_task():
                session_info.pop("video_upgrade_task", None)

    async def _open_audio(self, session_info, stream_config, direct: bool) -> bool:
        """The street's audio to the phone and the phone's to the street, and
        the view's ffmpeg (which also sends the black picture of a call
        without video)."""
        address = session_info["address"]
        v_port = session_info["v_port"]
        v_pt = _pt(stream_config.get("v_payload_type"), 99)
        # A port probe and a temporary SDP file: blocking, so off the loop.
        # Shielded so cancelling _open_audio while the executor creates the tap
        # closes it cleanly instead of leaking its UDP socket and /tmp SDP.
        tap_fut = asyncio.get_running_loop().run_in_executor(None, hkm.AudioTap)
        try:
            tap = await asyncio.shield(tap_fut)
        except asyncio.CancelledError:
            tap_fut.add_done_callback(
                lambda f: f.result().close() if not f.cancelled() and f.exception() is None else None
            )
            raise
        session_info["tap"] = tap
        if trace.ON:
            tap.trace_ref = trace.session_ref(session_info)
            trace.event("audio", "tap_created", tap.trace_ref)
        if self._session_stale(session_info):
            return False
        rate = int(stream_config.get("a_sample_rate") or 16) * 1000
        a_ptime = int(stream_config.get("a_packet_time") or 20)
        # Home Hubs relaying remote calls negotiate 60 ms Opus packets (480 B
        # μ-law bursts), which clipped against the default 640 B (80 ms) cap.
        # Keep 20 ms views on the bare media.send_audio cap; size larger packet
        # times to hold two bursts plus one 20 ms pacer slot.
        tx_cap = media.tx_cap_for(a_ptime)
        on_pcm = media.send_audio if tx_cap <= media._TX_MAX else partial(media.send_audio, max_bytes=tx_cap)
        bridge = AudioBridge(
            session_info["a_sock"],
            (session_info["address"], session_info["a_port"]),
            session_info["a_srtp_key"], rate, on_pcm,
            on_first_voice=lambda: self._first_voice(session_info))
        bridge.on_first_audio = lambda: self._first_audio(session_info)
        bridge.talk_mode = lambda: self._session_talk_mode(session_info)
        session_info["tx_ready_unreg"] = media.register_tx_ready_callback(
            lambda: self._flush_session_pre_answer(session_info)
        )
        session_info["bridge"] = bridge
        if trace.ON:
            bridge.trace_ref = trace.session_ref(session_info)
        await bridge.start()
        if self._session_stale(session_info):
            return False
        # Pre-warm the Talk decoder while the view opens so the first Talk
        # press has 0 ms cold-spawn delay and no standing tx_buf backlog.
        if hasattr(bridge, "prewarm_talk"):
            bridge.prewarm_talk()

        a_pt = _pt(stream_config.get("a_payload_type"), 110)
        a_bitrate = int(stream_config.get("a_max_bitrate") or 24)
        black_video = [] if direct else [
            # A call without video (the indoor monitor calling): a black
            # picture, or the Home app keeps spinning.
            "-map", "1:v:0", "-c:v", "libx264", "-preset", "ultrafast",
            "-tune", "zerolatency", "-profile:v", "baseline", "-pix_fmt", "yuv420p",
            "-g", "10", "-an",
            "-payload_type", str(v_pt), "-ssrc", str(session_info["v_ssrc"]),
            "-f", "rtp",
            "-srtp_out_suite", "AES_CM_128_HMAC_SHA1_80",
            "-srtp_out_params", session_info["v_srtp_key"],
            f"srtp://{address}:{v_port}?rtcpport={v_port}"
            f"&localrtpport={session_info['local_v_port']}&pkt_size=1316",
        ]
        cmd = [
            ffmpeg_binary(), "-hide_banner", "-nostats", "-loglevel", "warning",
            "-protocol_whitelist", "file,udp,rtp",
            # The input SDP declares PCMU/8000 explicitly; skipping probing
            # removes ~60 ms of startup latency on every view, matching the
            # talk decoder and transcoder.
            "-analyzeduration", "0", "-probesize", "32",
            # 60 ms matches RTPAudioProtocol.REORDER_MAX (3 packets): rescues
            # cloud relay reordering up to 3 slots (20-43 ms measured) once
            # AudioTap preserves panel sequence numbers, with 0 ms added delay
            # when packets arrive in order.
            "-fflags", "+genpts", "-max_delay", "60000",
            *LOOPBACK_INPUT, "-i", tap.sdp_path,
            *(["-f", "lavfi", "-i", "color=c=black:s=320x240:r=5"] if not direct else []),
            *black_video,
            # Street audio: Opus in the clear to the bridge, which encrypts it.
            "-map", "0:a:0", "-vn", "-c:a", "libopus", "-application", "lowdelay",
            "-ac", "1", "-ar", str(rate), "-b:a", f"{a_bitrate}k",
            "-frame_duration", str(a_ptime),
            "-payload_type", str(a_pt), "-ssrc", str(session_info["a_ssrc"]),
            # A home hub (Apple TV, HomePod) relaying for a phone away from
            # home asks for 60 ms packets; a 60 ms Opus packet does not fit the
            # default 188-byte RTP packet, ffmpeg exited and the view died.
            "-f", "rtp", f"rtp://127.0.0.1:{bridge.encoder_port}?pkt_size=1316",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        except OSError as err:
            # start_stream closes the session.
            _LOGGER.error("HomeKit: ffmpeg did not start: %s", err)
            return False
        session_info["proc"] = proc
        if self._session_stale(session_info):
            return False
        _mark(session_info, "ffmpeg")
        # Only now: the tap sends to a port the ffmpeg just started listening on.
        tap.attach()
        session_info["tasks"] = [
            asyncio.create_task(log_stderr(proc, "ffmpeg HomeKit")),
            asyncio.create_task(self._watch(session_info)),
        ]
        return True

    async def _watch(self, session_info) -> None:
        """When ffmpeg exits by itself, tell the phone the slot is free."""
        proc = session_info["proc"]
        await proc.wait()
        if session_info.get("stopping"):
            return
        _LOGGER.info("HomeKit: stream ended (ffmpeg exited with %s)", proc.returncode)
        await self._close_session(session_info)
        # The session stays: the phone, told here, sends its own stop and pyhap
        # looks for it.
        if session_info["id"] in self.sessions:
            self.set_streaming_available(session_info["stream_idx"])

    # ── the call ends ──

    def on_video_ended(self) -> None:
        """Call or ring over: close the open views instead of freezing them.

        HomeKit gives an accessory no way to close the Home app's viewer, but
        ending the session stops the audio and frees the slot at once.

        Except right after a visitor pressed the bell twice: the panel hangs up
        only to ring again, and the views wait for that ring (_hold_views).
        """
        self._release_held()    # held for an earlier ring, which never came
        if self._may_ring_again():
            self._hold_views()
        self._answered = False
        self._ring_cid = None
        self._advance_generation()
        for info in list(self.sessions.values()):
            # Views still starting too: they would come up frozen and silent,
            # and keep their place among the hub's viewers.
            if (("proc" in info or info.get("starting")) and not info.get("stopping")
                    and not info.get("held")):
                self._spawn(self._end_from_panel(info))

    async def _end_from_panel(self, session_info) -> None:
        _LOGGER.info("HomeKit: the call ended, closing the view")
        for part in (session_info.get("video"), session_info.get("bridge")):
            if part:
                part.send_bye()
        await self._close_session(session_info)
        if session_info["id"] in self.sessions:
            self.set_streaming_available(session_info["stream_idx"])

    async def async_close_views(self) -> None:
        """Close every open view (unload, reload, HomeKit turned off).

        pyhap's driver stop does it too (Camera.stop), but explicitly here the
        views' ffmpegs never outlive the integration, whatever pyhap does.
        """
        pending_gen = self._hangup_gen if self._hangup_timer is not None else None
        self._cancel_pending_hangup()
        self._cancel_pending_reconfigure()
        self._cancel_transcoder_retry()
        if self._held_timer is not None:
            self._held_timer.cancel()
            self._held_timer = None
        await asyncio.gather(
            *(self._close_session(info) for info in list(self.sessions.values())),
            return_exceptions=True)
        if (pending_gen is not None and pending_gen == self._call_gen
                and self._hub.should_hang_up_for_viewers(self._answered)):
            self._answered = False
            await self._hang_up(pending_gen)
        retiring = dict(getattr(self, "_retirements", {}))
        if retiring:
            await asyncio.gather(*retiring, return_exceptions=True)
            for task, stop in retiring.items():
                if task.cancelled() or task.exception() is not None:
                    await stop()
                self._retirements.pop(task, None)

    async def stop_stream(self, session_info) -> None:
        await self._close_session(session_info)
        _LOGGER.info("HomeKit: view closed")

    def _detach_session_media(self, session_info) -> None:
        """Synchronously detach a closing session from shared media protocols,
        transcoders, and Talk/audio callbacks before awaiting subprocess
        termination, preventing a slow ffmpeg exit from leaking the next
        visitor's video or answering a new ring."""
        session_info.pop("video_tc", None)
        session_info.pop("awaiting_tc", None)
        tx_unreg = session_info.pop("tx_ready_unreg", None)
        if tx_unreg:
            tx_unreg()
        placeholder_proc = self._detach_placeholder(session_info)
        if placeholder_proc is not None:
            session_info["_pending_placeholder_proc"] = placeholder_proc
        detach = session_info.pop("video_detach", None)
        if detach:
            detach()
        video = session_info.get("video")
        if video is not None:
            video.on_tmmbr = None
            video.on_first_packet = None
        tap = session_info.get("tap")
        if tap is not None and hasattr(tap, "detach"):
            tap.detach()
        bridge = session_info.get("bridge")
        if bridge is not None:
            if hasattr(bridge, "mute"):
                bridge.mute()
            else:
                bridge.on_first_audio = None

    async def _close_session(self, session_info) -> None:
        """Close everything of the session once, whoever asks.

        Three parties ask (the phone's stop, the panel hanging up, ffmpeg
        exiting), sometimes together. The close is one task, shielded from the
        cancellation of whoever waits for it.
        """
        session_info["stopping"] = True
        self._detach_session_media(session_info)
        task = session_info.get("closing")
        if task is None:
            session_info["closing_by"] = asyncio.current_task()
            task = session_info["closing"] = asyncio.ensure_future(
                self._do_close(session_info))
        await asyncio.shield(task)

    async def _do_close(self, session_info) -> None:
        lock = session_info.get("lock")
        if lock is None:
            lock = session_info["lock"] = asyncio.Lock()
        async with lock:  # if start_stream is working, it finishes first
            # Detach again after start_stream finishes in case any sink/bridge
            # was attached just before start_stream saw stopping=True.
            self._detach_session_media(session_info)
            started = time.monotonic()
            if trace.ON:
                ref = trace.session_ref(session_info)
                trace.event("homekit", "close", ref,
                            audio_cpu_ms=trace.cpu_ms(session_info.get("proc")))
                for part in (session_info.get("video"), session_info.get("tap"), session_info.get("bridge")):
                    if getattr(part, "trace_ref", None) == trace.PAUSED:
                        part.trace_ref = ref
            try:
                # fast: these only write RTP, and our BYE to the panel comes after.
                await stop_ffmpeg(session_info.get("proc"), fast=True)
                placeholder_proc = (
                    session_info.pop("_pending_placeholder_proc", None)
                    or session_info.pop("placeholder_proc", None)
                )
                if placeholder_proc is not None:
                    await stop_ffmpeg(placeholder_proc, fast=True)
                for task in session_info.get("tasks", []):
                    # Not the watcher that asked for this close: it still has
                    # to tell the phone that the slot is free.
                    if task is session_info.get("closing_by"):
                        continue
                    task.cancel()
                tap = session_info.pop("tap", None)
                if tap:
                    tap.close()
                bridge = session_info.pop("bridge", None)
                if bridge:
                    await bridge.stop()
                _close_quietly(session_info.pop("a_sock", None))
                await self._stop_video(session_info)
            finally:
                # Whatever failed above, the hub gets its viewer back, or the
                # call it placed for this view is never hung up.
                session_info["closed_at"] = time.monotonic()
                if trace.ON:
                    trace.event("homekit", "closed", trace.session_ref(session_info), ms=trace.ms_since(started))
                if session_info.pop("viewer", False):
                    await self._hub.stream_closed()
                    await self._hang_up_if_last(expected_gen=session_info.get("call_gen"))
                # If a constrained viewer (e.g. cellular 96k) just closed while
                # a higher-cap viewer (e.g. LAN 299k) stays open, reconcile the
                # shared encoder so the remaining view ramps back up.
                if (self._smooth and not self._closed and self._live_sessions()
                        and self._transcoder and self._transcoder.running
                        and self._transcoder.generation == self._call_gen
                        and not self._transcoder_fits(
                            self._transcoder, self._effective_video_target(), allow_upscale=True)):
                    self._schedule_reconfigure(0.05, reason="viewer closed")

    _hangup_timer: asyncio.TimerHandle | None = None
    _hangup_gen: int | None = None

    def _cancel_pending_hangup(self) -> None:
        if self._hangup_timer is not None:
            self._hangup_timer.cancel()
            self._hangup_timer = None
        self._hangup_gen = None

    def _extend_pending_hangup(self) -> None:
        """A new session called SetupEndpoints during HANGUP_GRACE: keep the
        call alive long enough for start_stream() (0.7-1.4 s on 5G), while
        still hanging up if the phone abandons the setup."""
        if self._hangup_timer is None or self._closed:
            return
        self._hangup_timer.cancel()
        self._hangup_timer = asyncio.get_running_loop().call_later(
            HANGUP_SETUP_GRACE, self._fire_pending_hangup, self._hangup_gen)

    def _schedule_hangup(self, gen: int) -> None:
        self._cancel_pending_hangup()
        self._hangup_gen = gen
        self._hangup_timer = asyncio.get_running_loop().call_later(
            HANGUP_GRACE, self._fire_pending_hangup, gen)

    def _fire_pending_hangup(self, gen: int) -> None:
        self._hangup_timer = None
        self._hangup_gen = None
        if gen != self._call_gen or self._live_sessions():
            return
        if self._hub.should_hang_up_for_viewers(self._answered):
            self._answered = False
            _LOGGER.info("HomeKit: last view closed, hanging up")
            self._spawn(self._hang_up(gen))

    async def _hang_up_if_last(self, expected_gen: int | None = None) -> None:
        """The last view of a call HomeKit answered or placed is closed: hang up.

        The Home app has no hang-up button; closing the view is how you end the
        call. Without this a ring answered from HomeKit stayed up until the
        panel's own timeout, and v1.0.9 waits 30 s before ending an auto-call.
        A ring only previewed is left alone: the Tab can still answer it, and
        so is a call someone else (a camera card, /av) is still watching.

        Wait HANGUP_GRACE before hanging up so an iOS handoff (e.g. tapping a
        doorbell notification closes the preview session and opens the Home app
        ~130-200 ms later) inherits the already-connected call instead of
        sending BYE and colliding with a new INVITE. On unload (_closed) or
        when HANGUP_GRACE is 0, hang up immediately.

        The hang-up is its own task: it runs inside the session's close, under
        its lock, so waiting for the cloud BYE round-trip (up to 5 s, including
        any 407 auth retry) never stalls closing the view.
        """
        if expected_gen is not None and expected_gen != self._call_gen:
            return
        if self._live_sessions():
            return
        # If a recently released held view (or other closing view) has not yet
        # returned its hub viewer slot, wait for it so an abandoned outgoing
        # call hangs up immediately instead of waiting for STREAM_HANGUP_DELAY.
        cur = asyncio.current_task()
        pending = [
            t for i in list(self.sessions.values())
            if i.get("stopping") and i.get("viewer")
            for t in (i.get("closing") or i.get("_end_task"),)
            if t is not None and t is not cur and not t.done()
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
            if expected_gen is not None and expected_gen != self._call_gen:
                return
            if self._live_sessions():
                return
        if self._hub.should_hang_up_for_viewers(self._answered):
            gen = self._call_gen
            if self._closed or HANGUP_GRACE <= 0:
                self._cancel_pending_hangup()
                self._answered = False
                _LOGGER.info("HomeKit: last view closed, hanging up")
                self._spawn(self._hang_up(gen))
            else:
                self._schedule_hangup(gen)

    async def _hang_up(self, expected_gen: int | None = None) -> None:
        if expected_gen is not None and expected_gen != self._call_gen:
            return
        try:
            await self._hub.async_hangup()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("HomeKit: hanging up failed")

    async def _stop_video(self, session_info) -> None:
        session_info.pop("video_tc", None)
        video = session_info.pop("video", None)
        if video:
            detach = session_info.pop("video_detach", None)
            if detach:
                detach()
            await video.stop()
        _close_quietly(session_info.pop("v_sock", None))

    async def reconfigure_stream(self, session_info, stream_config) -> bool:
        """Honor iOS / HomeHub mid-stream bitrate, resolution, or fps changes."""
        target = _video_target(stream_config)
        if target:
            merged = {**session_info.get("v_target", {}), **target}
            if "max_bitrate" in target:
                old_neg = session_info.get("_vimar_negotiated_max_bitrate")
                new_neg = target["max_bitrate"]
                session_info["_vimar_negotiated_max_bitrate"] = new_neg
                if old_neg is not None and new_neg > old_neg:
                    # Explicit HomeKit ceiling increase (e.g. cellular -> Wi-Fi
                    # or controller upgrade): clear any stale TMMBR cap so the
                    # higher tier takes effect immediately.
                    session_info.pop("_vimar_tmmbr_bitrate", None)
            # Recompute the effective bitrate from negotiated ceiling + active
            # TMMBR so a resolution-only reconfigure (or one echoing the old
            # ceiling) never wipes out a lower TMMBR restriction.
            eff_br = _effective_session_bitrate(session_info)
            if eff_br is not None:
                merged["max_bitrate"] = eff_br
            session_info["v_target"] = merged
            _LOGGER.info("HomeKit: stream reconfigure for %s (%s)",
                         session_info.get("address"), _format_stream_config(stream_config))
            if self._smooth and not session_info.get("stopping") and not session_info.get("held"):
                self._cancel_pending_reconfigure()
                self._last_reconfigure_at = time.monotonic()
                bounds_changed = any(k in target for k in ("max_width", "max_height", "max_fps"))
                await self._reconfigure_transcoder(
                    reason="reconfigure", exact_bounds=bounds_changed)
        return True


def _panel_id(uri: str | None) -> str | None:
    """The number of who rings: "sip:55001@domain" -> "55001"."""
    return (uri or "").rpartition("sip:")[2].partition("@")[0].partition(";")[0] or None


def _effective_session_bitrate(session_info: dict) -> int | None:
    """Effective video bitrate ceiling for one session, combining its HomeKit
    negotiated max bitrate and any active RTCP TMMBR restriction."""
    neg = session_info.get("_vimar_negotiated_max_bitrate")
    tmmbr = session_info.get("_vimar_tmmbr_bitrate")
    if neg is not None and tmmbr is not None:
        return max(MIN_BITRATE, min(neg, tmmbr))
    if tmmbr is not None:
        return max(MIN_BITRATE, tmmbr)
    if neg is not None:
        return max(MIN_BITRATE, neg)
    return None


def _video_target(stream_config: dict) -> dict[str, int]:
    """Extract HomeKit's negotiated video limits from pyhap's stream_config."""
    target: dict[str, int] = {}
    for src, dst in (("v_max_bitrate", "max_bitrate"),
                     ("width", "max_width"),
                     ("height", "max_height"),
                     ("fps", "max_fps")):
        val = stream_config.get(src)
        if isinstance(val, int) and val > 0:
            target[dst] = val
    return target


def _format_stream_config(stream_config: dict) -> str:
    """Compact summary of negotiated HomeKit video/audio parameters for INFO logs."""
    parts = []
    w, h, fps = stream_config.get("width"), stream_config.get("height"), stream_config.get("fps")
    if w and h:
        parts.append(f"{w}x{h}@{fps or '?'}fps")
    if vbr := stream_config.get("v_max_bitrate"):
        parts.append(f"v={vbr}k")
    a_parts = []
    if sr := stream_config.get("a_sample_rate"):
        a_parts.append(f"{sr}kHz")
    if abr := stream_config.get("a_max_bitrate"):
        a_parts.append(f"{abr}k")
    if pt := stream_config.get("a_packet_time"):
        a_parts.append(f"{pt}ms")
    if a_parts:
        parts.append("audio=" + "/".join(a_parts))
    return " ".join(parts) or "default"


# ─── the view's timeline ─────────────────────────────────────────────────────

# Guessing from logs with different clocks cost days: every stage of opening a
# view is measured from one origin, start_stream, on the monotonic clock. The
# marks are DEBUG; the INFO line at "stream started" carries the summary.

def _elapsed_ms(session_info) -> int:
    t0 = session_info.get("t0")
    return round((time.monotonic() - t0) * 1000) if t0 is not None else 0


def _mark(session_info, stage: str) -> None:
    """Note a stage of the view, once, in ms since start_stream."""
    timeline = session_info.get("timeline")
    if timeline is None or stage in timeline:
        return
    timeline[stage] = ms = _elapsed_ms(session_info)
    if trace.ON:
        trace.event("homekit", stage.replace(" ", "_"), trace.session_ref(session_info))
    _LOGGER.debug("HomeKit: timeline %s +%d ms (session %s)", stage, ms,
                  session_info.get("id"))


def _timeline_summary(session_info) -> str:
    """'call 120 ms, keyframe 480 ms, ...' in the order the stages happened."""
    return ", ".join(f"{stage} {ms} ms"
                     for stage, ms in (session_info.get("timeline") or {}).items())


def _pt(value, default: int) -> int:
    if isinstance(value, (bytes, bytearray)) and value:
        return value[0]
    if isinstance(value, int):
        return value
    return default


def _close_quietly(sock) -> None:
    if sock is None:
        return
    try:
        sock.close()
    except OSError:
        pass


# ─── HAP server and pairing ─────────────────────────────────────────


# Wrong setup codes in a row before the code changes. pyhap has no limit before
# 5.2, and from 5.2 on only pauses for 60 s every five failures: without this
# one, the eight digits can be tried one after another.
MAX_PAIR_FAILURES = 10


class _CountingVerifier:
    """pyhap's SRP verifier, telling whether each pair-setup proof (M3, the
    step that checks the setup code) matched."""

    def __init__(self, inner, on_result) -> None:
        self._inner = inner
        self._on_result = on_result

    def verify(self, proof):
        hamk = self._inner.verify(proof)
        self._on_result(hamk is not None)
        return hamk

    def __getattr__(self, name):
        return getattr(self._inner, name)


class _Driver(AccessoryDriver):
    """pyhap's driver, telling us when the pairing changes, and when too many
    wrong setup codes came in a row."""

    def __init__(self, *, on_pairing_change, on_pair_failures=None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._on_pairing_change = on_pairing_change
        self._on_pair_failures = on_pair_failures
        self._pair_failures = 0

    def persist(self) -> None:
        """The state file holds the accessory's long-term key and the paired
        controllers: 0600, like the pin file. pyhap writes it through a
        temporary file that is 0600 today; this keeps it so whatever pyhap
        does. Runs in the executor, as pyhap's own persist does."""
        super().persist()
        os.chmod(self.persist_file, 0o600)

    @property
    def srp_verifier(self):
        """pyhap 5.0 assigns this attribute; in 5.2 it is a read-only property
        over ``_srp_verifier``. One property with a setter serves both."""
        return self._srp_verifier

    @srp_verifier.setter
    def srp_verifier(self, verifier) -> None:
        self._srp_verifier = verifier

    def setup_srp_verifier(self) -> None:
        """pyhap builds a verifier at every pair-setup M1 and checks the code
        with it at M3: ours counts the failures."""
        super().setup_srp_verifier()
        self.srp_verifier = _CountingVerifier(self.srp_verifier, self._pair_attempt)

    def _pair_attempt(self, ok: bool) -> None:
        if ok:
            self._pair_failures = 0
            return
        self._pair_failures += 1
        if self._pair_failures >= MAX_PAIR_FAILURES:
            failures, self._pair_failures = self._pair_failures, 0
            if self._on_pair_failures:
                self._on_pair_failures(failures)

    def pair(self, client_username_bytes, client_public, client_permissions) -> bool:
        ok = super().pair(client_username_bytes, client_public, client_permissions)
        if ok:
            self._pair_failures = 0
            self._on_pairing_change(True)
        return ok

    def unpair(self, client_uuid) -> None:
        super().unpair(client_uuid)
        if not self.state.paired:
            self._on_pairing_change(False)


def _new_pin() -> str:
    digits = f"{secrets.randbelow(10**8):08d}"
    # Apple refuses trivial codes.
    while len(set(digits)) == 1 or digits in ("12345678", "87654321"):
        digits = f"{secrets.randbelow(10**8):08d}"
    return f"{digits[:3]}-{digits[3:5]}-{digits[5:]}"


def _save_pin(path: str, pin: str) -> None:
    """Mode 0600: whoever has the code can pair the intercom.

    Written to a private temporary file next to it, then renamed over it: a
    crash never leaves half a file, and there is no moment when the name is
    free for someone else to take."""
    fd, tmp = tempfile.mkstemp(prefix=".homekit_pin_", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pincode": pin}, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


async def _store_pin(hass: HomeAssistant, path: str, pin: str) -> None:
    """_save_pin in the executor, for a code already in use: a failure is
    logged, since the next restart would bring the previous code back."""
    try:
        await hass.async_add_executor_job(_save_pin, path, pin)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("HomeKit: the new setup code was not saved; after a "
                          "restart the previous one would pair again")


def _load_or_create_pin(path: str) -> str:
    """The setup code stays the same across restarts, until the accessory is
    unpaired (see _rotate_pin)."""
    try:
        with open(path, encoding="utf-8") as f:
            pin = json.load(f)["pincode"]
        # A code that is not in the format _new_pin writes counts as a broken
        # file: pyhap would get it as the setup code (or .encode() would fail).
        if isinstance(pin, str) and re.fullmatch(r"\d{3}-\d{2}-\d{3}", pin, re.ASCII):
            os.chmod(path, 0o600)
            return pin
    # TypeError: JSON that is not an object; RecursionError: nested too deep
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        pass
    pin = _new_pin()
    _save_pin(path, pin)
    return pin


def _rotate_pin(driver: AccessoryDriver) -> str:
    """A new setup code: after the last controller removed the accessory,
    after too many wrong codes, or when HomeKit is turned off unpaired.

    The old code may be in a screenshot or with a previous owner. pyhap reads
    ``driver.state.pincode`` for every pairing attempt and for the QR payload,
    so the new code counts from this moment; the file only carries it across
    restarts.
    """
    pin = _new_pin()
    driver.state.pincode = pin.encode()
    return pin


class _PairingQRView(HomeAssistantView):
    """The pairing QR for the HomeKit options page: administrators only, and
    behind a random token that stops working once the accessory is paired.

    Pairing gives live video, Talk and the gate, which the integration's
    ``allowed_users`` option keeps from other users; the QR must not be
    reachable by them either. The options page shows the image through a
    signed path, which authenticates as the administrator viewing it."""

    url = HOMEKIT_QR_URL
    name = "api:vimar_intercom:homekit_qr"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        user = request.get("hass_user")
        if user is None or not user.is_admin:
            return web.Response(status=403)
        given = request.query.get("t", "").encode()
        for info in _pairing_data(self._hass).values():
            if info.get("svg") and secrets.compare_digest(given, info["token"].encode()):
                return web.Response(body=info["svg"], content_type="image/svg+xml",
                                    headers={"Cache-Control": "no-store"})
        return web.Response(status=404)


def _qr_svg(uri: str) -> bytes:
    import pyqrcode  # noqa: PLC0415 - only needed for pairing

    buf = io.BytesIO()
    pyqrcode.create(uri).svg(buf, scale=6, module_color="#000", background="#FFF")
    return buf.getvalue()


async def async_setup_homekit(hass: HomeAssistant, entry: ConfigEntry, hub):
    """Publish the video doorbell to HomeKit. Returns the stop function."""
    from homeassistant.components import network, zeroconf  # noqa: PLC0415

    state_path, pin_path = homekit_files(hass, entry.entry_id)
    pincode = await hass.async_add_executor_job(_load_or_create_pin, pin_path)
    address = await network.async_get_source_ip(hass)
    aiozc = await zeroconf.async_get_async_instance(hass)

    holder: dict = {"entry_id": entry.entry_id}
    # pyhap's driver reads its state file and generates keys as it is built:
    # blocking, so in the executor, as Home Assistant's own HomeKit does.
    driver = await hass.async_add_executor_job(partial(
        _Driver,
        on_pairing_change=_pairing_callback(hass, holder, pin_path),
        on_pair_failures=_pair_failures_callback(hass, holder, pin_path),
        loop=hass.loop, address=address, port=HOMEKIT_PORT,
        persist_file=state_path, pincode=pincode.encode(),
        async_zeroconf_instance=aiozc))
    acc = VimarDoorbell(
        driver, ACCESSORY_NAME, hass=hass, hub=hub,
        stream_address=address, serial=entry.entry_id[:8],
        smooth=bool(entry.options.get(CONF_HOMEKIT_SMOOTH, DEFAULT_HOMEKIT_SMOOTH)),
        answer_mode=entry.options.get(CONF_HOMEKIT_ANSWER, DEFAULT_HOMEKIT_ANSWER),
        ring_button=bool(entry.options.get(CONF_HOMEKIT_RING_BUTTON, DEFAULT_HOMEKIT_RING_BUTTON)))
    holder["acc"], holder["driver"] = acc, driver
    await hass.async_add_executor_job(driver.add_accessory, acc)
    try:
        await driver.async_start()
    except BaseException:
        # Half started (the server bound, zeroconf failed): free the port for
        # the next try. Nothing of ours is registered with the hub yet.
        try:
            await driver.async_stop()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("HomeKit: stopping a driver that did not start", exc_info=True)
        raise
    # Only now: a ring or the end of a call reaches an accessory that is up.
    hub.register_ring_callback(acc.ring)
    unregister_video_end = hub.register_video_end_callback(acc.on_video_ended)
    reg_call_start = getattr(hub, "register_call_start_callback", None)
    unregister_call_start = reg_call_start(acc.on_call_started) if reg_call_start else None
    acc._spawn(acc._keep_last_frame())
    _LOGGER.info("HomeKit: video doorbell published on %s:%d (%s, video %s, answer on %s)",
                 address, HOMEKIT_PORT, "paired" if driver.state.paired else "not paired",
                 "re-encoded" if acc._smooth else "direct",
                 "open" if acc._answer_on_open else "Talk")

    hk_data = hass.data.setdefault(HOMEKIT_DATA, {})
    if not hk_data.get("qr_view"):
        hass.http.register_view(_PairingQRView(hass))
        hk_data["qr_view"] = True
    if not driver.state.paired:
        _show_pairing(hass, entry.entry_id, acc, pincode)

    async def _stop() -> None:
        acc._closed = True
        hub.unregister_ring_callback(acc.ring)
        unregister_video_end()
        if unregister_call_start is not None:
            unregister_call_start()
        # The notification and the QR link would otherwise outlive HomeKit.
        _hide_pairing(hass, entry.entry_id)
        for task in list(acc._tasks):
            if task not in getattr(acc, "_retirements", {}):
                task.cancel()
        await acc.async_close_views()
        await acc._stop_transcoder()
        await driver.async_stop()
        if not driver.state.paired:
            # Turned off before pairing: the code shown so far stops working.
            await _store_pin(hass, pin_path, _rotate_pin(driver))

    return _stop


def _pairing_callback(hass: HomeAssistant, holder: dict, pin_path: str):
    """What happens when the pairing changes. ``holder`` gets the accessory
    and the driver once they exist (the driver needs the callback first)."""

    def changed(paired: bool) -> None:
        if paired:
            _hide_pairing(hass, holder.get("entry_id"))
            _LOGGER.info("HomeKit: intercom paired")
            return
        # Before anything else: from here on only the new code pairs.
        pincode = _rotate_pin(holder["driver"])
        _LOGGER.info("HomeKit: intercom unpaired, new setup code on the HomeKit options page")
        _show_pairing(hass, holder.get("entry_id"), holder["acc"], pincode)
        hass.async_create_task(_store_pin(hass, pin_path, pincode))

    return changed


def _pair_failures_callback(hass: HomeAssistant, holder: dict, pin_path: str):
    """Too many wrong setup codes in a row: someone may be guessing it."""

    def too_many(failures: int) -> None:
        pincode = _rotate_pin(holder["driver"])
        _LOGGER.warning("HomeKit: %d wrong setup codes in a row, the setup code has been "
                        "changed; the new one is on the HomeKit options page", failures)
        _show_pairing(hass, holder.get("entry_id"), holder["acc"], pincode)
        hass.async_create_task(_store_pin(hass, pin_path, pincode))

    return too_many


def _pairing_data(hass: HomeAssistant) -> dict:
    """entry_id → {"pin", "token", "svg"} of each accessory waiting to be paired."""
    return hass.data.setdefault(HOMEKIT_DATA, {}).setdefault("pairing", {})


def _notification_id(entry_id: str | None) -> str:
    return f"{_PIN_NOTIFICATION}_{entry_id}"


def _show_pairing(hass: HomeAssistant, entry_id: str | None, acc: VimarDoorbell,
                  pincode: str) -> None:
    """Waiting to be paired: the code and the QR go to the HomeKit options
    page, which only administrators can open, and a notification says where
    they are. A notification is shown to every user: with the code in it any
    of them could pair and get video, Talk and the gate, past allowed_users."""
    info = {"pin": pincode, "token": secrets.token_urlsafe(16), "svg": None}
    try:
        info["svg"] = _qr_svg(acc.xhm_uri())
    except Exception:  # noqa: BLE001
        _LOGGER.exception("HomeKit: pairing QR not generated")
    _pairing_data(hass)[entry_id] = info
    if (hass.config.language or "").startswith("it"):
        title = "Citofono: abbinamento HomeKit"
        text = ("Il videocitofono HomeKit aspetta l'abbinamento. Il codice e il QR sono in "
                "**Impostazioni → Dispositivi e servizi → Vimar Intercom → Configura → "
                "HomeKit**, visibile solo agli amministratori.")
    else:
        title = "Intercom: HomeKit pairing"
        text = ("The HomeKit video doorbell is waiting to be paired. The setup code and the "
                "QR code are in **Settings → Devices & services → Vimar Intercom → "
                "Configure → HomeKit**, which only administrators can open.")
    persistent_notification.async_create(
        hass, text, title=title, notification_id=_notification_id(entry_id))


def _hide_pairing(hass: HomeAssistant, entry_id: str | None) -> None:
    """Paired, or HomeKit turned off: no notification, no code, no QR link."""
    persistent_notification.async_dismiss(hass, _notification_id(entry_id))
    hass.data.get(HOMEKIT_DATA, {}).get("pairing", {}).pop(entry_id, None)
