"""The cleanup of an SDP file whose writer was cancelled mid-write (homekit_audio)."""

from __future__ import annotations

import asyncio
import os

from custom_components.vimar_intercom import homekit_audio as audio


def test_unlink_ignores_a_missing_file(tmp_path):
    audio._unlink(str(tmp_path / "gone.sdp"))      # must not raise
    f = tmp_path / "there.sdp"
    f.write_text("x")
    audio._unlink(str(f))
    assert not f.exists()


def test_a_written_file_is_removed_when_the_writer_was_cancelled(tmp_path):
    f = tmp_path / "talk.sdp"
    f.write_text("v=0")

    async def run():
        done = asyncio.get_running_loop().create_future()
        done.set_result(str(f))
        audio._unlink_when_written(done)
        for _ in range(100):
            if not os.path.exists(f):
                break
            await asyncio.sleep(0.01)

    asyncio.run(run())
    assert not f.exists()


def test_nothing_is_removed_when_the_write_itself_failed_or_was_cancelled():
    async def run():
        loop = asyncio.get_running_loop()
        failed = loop.create_future()
        failed.set_exception(OSError("disk full"))
        audio._unlink_when_written(failed)         # no path to remove, no error
        cancelled = loop.create_future()
        cancelled.cancel()
        audio._unlink_when_written(cancelled)
        failed.exception()                         # mark as retrieved

    asyncio.run(run())
