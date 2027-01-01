"""The hub's side of the answering machine (#55): read the list, play a message,
mark it read or delete it. Mixed into VimarIntercomHub; the file format is in mailbox.py.

READ and DELETED are the VIEW app's own commands, read in its code: nobody has seen
them on the wire yet. They leave only when a user calls the service.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import os
import tempfile
import time

from . import mailbox, rest_client, rubrica_import, validate
from . import media_handler as media
from . import runtime as R
from . import sip_client as sip

_LOGGER = logging.getLogger(__name__)

# Result keys of the services, in English like open_door's.
OK = "ok"
BUSY = "busy"                    # a call or a ring is on
NOT_FOUND = "not_found"
NOT_PLAYABLE = "not_playable"    # the row gives no number to call
NOTHING_TO_DO = "nothing_to_do"
INVALID = "invalid_message"      # a field of the row is not a number
NO_LIST = "list_unavailable"
QUEUED = "queued"                # a 202: the relay kept it

# One announcement often comes in several copies, next to a new vm_ver.
REFRESH_DELAY_S = 1.0
# VM;GET_DB: the file comes back as a MESSAGE of its own (87 ms on a 40515).
GET_DB_WAIT_S = 10.0
# After READ/DELETED the Tab announces the change. If it does not, read the list anyway.
AFTER_COMMAND_S = 5.0
# A plant that never answers is not asked again at every status reply, only when
# the mailbox changes or a service needs the list.
MAX_TRIES = 3
# At the end of a message the RTP stops and the Tab keeps the call open: the BYE is ours.
PLAY_END_SILENCE_S = 3.0
PLAY_START_TIMEOUT_S = 10.0
PLAY_POLL_S = 0.5


class VideoMessages:
    """Expects the hub's stats, _spawn, _touch, async_hangup and _http_status_possible."""

    video_messages: list[mailbox.VideoMessage] | None = None   # None: never read
    _mailbox_ver: str | None = None        # the vm_ver of the list we have
    _mailbox_refresh: asyncio.Task | None = None
    _mailbox_waiting = False               # that task has not started the download yet
    _mailbox_tries = 0                     # failed in a row, for the vm_ver in _mailbox_ver
    _mailbox_waiter: asyncio.Future | None = None
    _vm_prefix: str | None = None          # read from the Tab, when the options have none
    _vm_prefix_tried = False

    # ─── the list ────────────────────────────────────────────────────────

    def mailbox_status(self) -> None:
        """A status reply came in: read the list again if the mailbox changed.

        An empty mailbox needs no request: vm_level says so by itself."""
        ver, level = self.stats.get("vm_ver"), mailbox.used_and_capacity(self.stats.get("vm_level"))
        if level is not None and level[0] == 0:
            self.video_messages, self._mailbox_ver, self._mailbox_tries = [], ver, 0
            return
        if level is None and ver is None:
            return   # a plant with no answering machine
        if ver != self._mailbox_ver:
            self._mailbox_ver, self._mailbox_tries = ver, 0
        elif self.video_messages is not None and not self._mailbox_tries:
            return
        if self._mailbox_tries < MAX_TRIES:
            self.mailbox_changed()

    def mailbox_changed(self, delay: float = REFRESH_DELAY_S) -> None:
        """Read the list in `delay` s. A later call replaces a refresh still waiting."""
        if not self._running:
            return
        task = self._mailbox_refresh
        if task is not None and not task.done() and self._mailbox_waiting:
            task.cancel()
        self._mailbox_waiting = True
        self._mailbox_refresh = self._spawn(self._refresh_later(delay), "video messages")

    async def _refresh_later(self, delay: float) -> None:
        await asyncio.sleep(delay)
        self._mailbox_waiting = False
        await self.async_refresh_video_messages()

    async def async_refresh_video_messages(self) -> bool:
        """Download mailbox.db and read it. False: the old list stays."""
        async with self._mailbox_lock:
            try:
                data = await (self._mailbox_http() if R.USE_LOCAL_UDP else self._mailbox_sip())
                loop = asyncio.get_running_loop()
                messages = await loop.run_in_executor(None, mailbox.parse, data)
            except (mailbox.MailboxError, rest_client.RestError, OSError) as err:
                self._mailbox_tries += 1
                _LOGGER.info("Video messages not read: %s", err)
                return False
            self.video_messages, self._mailbox_tries = messages, 0
            _LOGGER.info("Video messages: %d, %d not played", len(messages),
                         sum(not m.read for m in messages))
            self._touch()
            return True

    async def _mailbox_http(self) -> bytes:
        """On the LAN the Tab serves the file (seen on a 40507). Not VM;GET_DB here:
        its 11 KB answer over UDP would travel in fragments, and was never tried."""
        if not self._http_status_possible():
            raise mailbox.MailboxError("the Tab does not answer on its local HTTP API")
        data, _ = await asyncio.get_running_loop().run_in_executor(None, functools.partial(
            rest_client.download_db, R.LOCAL_PROXY, R.SIP_USER, R.SIP_PASSWORD, rest_client.DB_MAILBOX))
        return data

    async def _mailbox_sip(self) -> bytes:
        waiter = self._mailbox_waiter = asyncio.get_running_loop().create_future()
        try:
            ok, msg = await self._vm_command(mailbox.GET_DB)
            if not ok and msg != QUEUED and not waiter.done():
                raise mailbox.MailboxError(f"VM;GET_DB: {msg}")
            try:
                body = await asyncio.wait_for(waiter, GET_DB_WAIT_S)
            except TimeoutError:
                raise mailbox.MailboxError("VM;GET_DB accepted, but no file came back") from None
        finally:
            self._mailbox_waiter = None
        return mailbox.decode_attachment(body)

    def on_mailbox_file(self, body: str) -> None:
        """A `Koala: mailbox.db` MESSAGE. Only the answer to a request of ours is read."""
        waiter = self._mailbox_waiter
        if waiter is None or waiter.done():
            _LOGGER.debug("mailbox.db received without asking for it: ignored")
            return
        waiter.set_result(body)

    async def _vm_command(self, body: str) -> tuple[bool, str]:
        """A VM; command to the PICG (Panda: blue). A 202 is not done: the relay kept it."""
        try:
            ok, msg, code = await sip.send_message(
                f"sip:{R.PICG_TARGET}@{R.SIP_DOMAIN}", body, extra_headers={"Panda": "blue"},
                timeout=15 if R.USE_LOCAL_UDP else 20)
        except Exception as err:  # noqa: BLE001
            return False, str(err)
        return (False, QUEUED) if code == 202 else (ok, msg)

    # ─── play ────────────────────────────────────────────────────────────

    def _find(self, message_id: str | None) -> mailbox.VideoMessage | None:
        """The message with that id; without one, the newest not played, else the newest."""
        messages = self.video_messages or []
        if message_id:
            return next((m for m in messages if m.id == message_id), None)
        return next((m for m in messages if not m.read), messages[0] if messages else None)

    async def async_play_video_message(self, message_id: str | None = None) -> tuple[bool, str]:
        """Call the message's extension: it shows in the camera and the card like a call.

        Hung up here when it is over. A ring ends it (sip_client, `playback`)."""
        if self.video_messages is None and not await self.async_refresh_video_messages():
            return False, NO_LIST
        message = self._find(message_id)
        if message is None:
            return False, NOT_FOUND
        if self.call_active:
            return False, BUSY
        number = message.extension(await self._prefix())
        if number is None or validate.sip_target(number) is None:
            return False, NOT_PLAYABLE
        if self.call_active:    # the prefix may have taken a download
            return False, BUSY
        self._auto_called = False    # not a view: closing the camera does not end it
        self._explicit_gen += 1
        _LOGGER.info("Playing video message %s (extension %s)", message.id, number)
        ok, msg = await sip.do_call(target=f"sip:{number}@{R.SIP_DOMAIN}",
                                    silence_limit=R.VIEW_KEEPALIVE, playback=True)
        if ok:
            self._spawn(self._end_playback(sip.call_state["call_id"]), "video message playback")
        return ok, msg

    async def _end_playback(self, call_id: str) -> None:
        """Hang up when the message is over: its RTP has stopped, or never came."""
        started = time.monotonic()
        while sip.in_call and sip.call_state["call_id"] == call_id:
            age = media.last_rx_age()
            over = (age >= PLAY_END_SILENCE_S if age is not None
                    else time.monotonic() - started >= PLAY_START_TIMEOUT_S)
            if over:
                _LOGGER.info("Video message over%s", "" if age is not None else ": no media came")
                await self.async_hangup()
                return
            await asyncio.sleep(PLAY_POLL_S)

    async def _prefix(self) -> str | None:
        """VM_PREFIX: saved with the phonebook, or read once from the Tab on the LAN."""
        if R.VM_PREFIX or self._vm_prefix:
            return R.VM_PREFIX or self._vm_prefix
        if not self._vm_prefix_tried and self._http_status_possible():
            self._vm_prefix_tried = True
            try:
                self._vm_prefix = await asyncio.get_running_loop().run_in_executor(None, _download_prefix)
            except (rest_client.RestError, rubrica_import.RubricaImportError, OSError) as err:
                self._vm_prefix_tried = False    # the Tab may answer next time
                _LOGGER.info("VM_PREFIX not read from the phonebook: %s", err)
        return self._vm_prefix

    # ─── mark read, delete ───────────────────────────────────────────────

    async def async_mark_video_message(self, action: str, message_id: str | None) -> tuple[bool, str]:
        """READ or DELETED on one message; DELETED with no id empties the mailbox.

        Nothing changes here: the Tab updates its file and we read it again."""
        if self.video_messages is None and not await self.async_refresh_video_messages():
            return False, NO_LIST
        if message_id is None and action == mailbox.DELETED:
            command = mailbox.DELETE_ALL if self.video_messages else None
        else:
            message = self._find(message_id) if message_id else None
            if message is None:
                return False, NOT_FOUND
            if action == mailbox.READ and message.read:
                return True, NOTHING_TO_DO
            command = message.command(action)
            if command is None:
                return False, INVALID
        if command is None:
            return True, NOTHING_TO_DO
        ok, msg = await self._vm_command(command)
        self.mailbox_changed(AFTER_COMMAND_S)
        return ok, OK if ok else msg


def _download_prefix() -> str | None:
    """VM_PREFIX from the Tab's phonebook. Blocking."""
    fd, path = tempfile.mkstemp(prefix="vimar_rubrica_")
    os.close(fd)
    try:
        rest_client.download_db(R.LOCAL_PROXY, R.SIP_USER, R.SIP_PASSWORD, rest_client.DB_RUBRICA, dest=path)
        return rubrica_import.vm_prefix(rubrica_import.parse_rubrica_file(path)["system"])
    finally:
        os.unlink(path)
