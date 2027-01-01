"""The Tab's answering machine: the list of its video messages (#55).

The Tab keeps the list in a small SQLite file, mailbox.db. It comes over HTTP on
the LAN, or Base64 in a SIP MESSAGE (`VM;GET_DB`) where only the relay is there.
The video itself is not in the file: each message is an extension to call.
Pure module: no Home Assistant imports.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime

SQLITE_MAGIC = b"SQLite format 3\x00"
GET_DB = "VM;GET_DB"
DELETE_ALL = "VM;ALL;DELETED"
READ = "READ"
DELETED = "DELETED"


class MailboxError(Exception):
    """Not a mailbox.db we can read."""


@dataclass(frozen=True)
class VideoMessage:
    """One row of MAILBOX. Ids and times stay as the Tab wrote them: they go
    back unchanged in the READ/DELETED commands."""

    id: str
    caller: str
    origtime: str            # Unix time in milliseconds, UTC
    mailbox: str
    filename: str
    read: bool
    duration: float | None   # only on firmwares that have the column

    @property
    def time(self) -> datetime | None:
        try:
            return datetime.fromtimestamp(int(self.origtime) / 1000, UTC)
        except (ValueError, OverflowError, OSError):
            return None

    def extension(self, vm_prefix: str | None) -> str | None:
        """The number to call to play it, None when the row gives none.

        VM_PREFIX (phonebook, SYSTEM table) + FILENAME without the mailbox number
        in front; with no known prefix, FILENAME as it is, like the VIEW app."""
        number = self.filename
        if vm_prefix:
            number = vm_prefix + number.removeprefix(self.mailbox)
        return number if number.isascii() and number.isdigit() else None

    def command(self, action: str) -> str | None:
        """`VM;<id>;READ|DELETED;<origtime>;<callerid>`, None when a field is not
        a plain number: it would end up inside a SIP message."""
        fields = (self.id, self.origtime, self.caller)
        if not all(f.isascii() and f.isdigit() for f in fields):
            return None
        return f"VM;{self.id};{action};{self.origtime};{self.caller}"


def decode_attachment(body: str) -> bytes:
    """The SQLite file from the Base64 body of a `Koala: mailbox.db` MESSAGE."""
    try:
        data = base64.b64decode("".join((body or "").split()), validate=True)
    except (binascii.Error, ValueError) as err:
        raise MailboxError(f"not Base64: {err}") from err
    if not data.startswith(SQLITE_MAGIC):
        raise MailboxError(f"not an SQLite database ({len(data)} bytes)")
    return data


def _text(value) -> str:
    return "" if value is None else str(value).strip()


def _seconds(value) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return round(seconds, 1) if 0 < seconds < 86400 else None


def parse(data: bytes) -> list[VideoMessage]:
    """The messages in mailbox.db, newest first. Blocking: SQLite wants a file."""
    fd, path = tempfile.mkstemp(prefix="vimar_mailbox_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        con = sqlite3.connect(path)
        try:
            con.row_factory = sqlite3.Row
            rows = [{k.upper(): r[k] for k in r.keys()} for r in con.execute("SELECT * FROM MAILBOX LIMIT 1000")]
        finally:
            con.close()
    except sqlite3.Error as err:
        raise MailboxError(f"mailbox.db not readable: {err}") from err
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)
    messages = [
        VideoMessage(
            id=_text(r.get("ID")), caller=_text(r.get("CALLERID")), origtime=_text(r.get("ORIGTIME")),
            mailbox=_text(r.get("IDMAILBOX")), filename=_text(r.get("FILENAME")),
            read=_text(r.get("FLAG")).upper() == "R", duration=_seconds(r.get("DURATION")))
        for r in rows if _text(r.get("ID"))
    ]
    epoch = datetime.fromtimestamp(0, UTC)
    return sorted(messages, key=lambda m: m.time or epoch, reverse=True)


def used_and_capacity(vm_level) -> tuple[int, int] | None:
    """`vm_level` ("1/100"): messages in the mailbox, and how many it holds."""
    used, sep, capacity = _text(vm_level).partition("/")
    if not sep or not (used.isdecimal() and capacity.isdecimal()) or len(used + capacity) > 12:
        return None
    return int(used), int(capacity)
