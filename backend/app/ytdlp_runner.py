"""Bounded yt-dlp processes with writer-priority updates and cancellation cleanup."""

import asyncio
import logging
import os
import signal
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path

logger = logging.getLogger(__name__)


class YtDlpBusyError(RuntimeError):
    pass


async def terminate_process_tree(process):
    """Also stop FFmpeg children when a download is cancelled or times out."""
    try:
        if os.name == 'nt':
            killer = await asyncio.create_subprocess_exec('taskkill', '/PID', str(process.pid), '/T', '/F',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            await asyncio.wait_for(killer.wait(), 10)
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (OSError, TimeoutError):
        pass
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass


class YtDlpRunner:
    def __init__(self, executable: Path, concurrency: int = 2, queue_timeout: float = 5):
        self.executable = executable
        self.concurrency = concurrency
        self.queue_timeout = queue_timeout
        self._condition = asyncio.Condition()
        self._active = 0
        self._metadata = 0
        self._scans = set()
        self._writers = 0
        self._exclusive = False

    @property
    def updating(self) -> bool:
        return self._exclusive or self._writers > 0

    @asynccontextmanager
    async def _slot(self, exclusive: bool, wait: float, *, metadata=False):
        async with self._condition:
            if exclusive:
                self._writers += 1
            try:
                async with asyncio.timeout(wait):
                    await self._condition.wait_for(
                        lambda: not self._exclusive and (
                            self._active == self._metadata == 0 if exclusive
                            else self._writers == 0 and (self._metadata < 4 if metadata else self._active < self.concurrency)
                        )
                    )
                if exclusive:
                    self._exclusive = True
                elif metadata:
                    self._metadata += 1
                else:
                    self._active += 1
            except TimeoutError as exc:
                raise YtDlpBusyError(
                    "YouTube engine is busy or updating. Please retry in a moment."
                ) from exc
            finally:
                if exclusive:
                    self._writers -= 1
                self._condition.notify_all()
        try:
            yield
        finally:
            async with self._condition:
                if exclusive:
                    self._exclusive = False
                elif metadata:
                    self._metadata -= 1
                else:
                    self._active -= 1
                self._condition.notify_all()

    async def run(self, *args: str, timeout: float = 45, log_errors: bool = True) -> str:
        async with self._slot(False, self.queue_timeout):
            return await self._execute(*args, timeout=timeout, log_errors=log_errors)

    async def channel_metadata(self, url, *, limit=None, timeout=15, on_entry=None):
        # Keep deck resolution slots free while sharing the executable update lock.
        fields = 'id,title,channel_id,channel,uploader_id,playlist_channel_id,playlist_uploader_id,playlist_channel,duration,url,live_status,playlist_count'
        args = ['--flat-playlist', '--lazy-playlist', '--no-warnings', '--abort-on-error',
                '--extractor-retries', '1', '--print', '%(.{' + fields + '})j']
        if limit:
            args.extend(['--playlist-end', str(limit)])
        async with self._slot(False, self.queue_timeout, metadata=True):
            if limit:
                return await self._execute(*args, url, timeout=timeout, on_entry=on_entry)
            # Full upload scans can outlast the updater's one-minute drain timeout.
            scan = asyncio.create_task(self._execute(*args, url, timeout=timeout, on_entry=on_entry))
            self._scans.add(scan)
            try:
                return await scan
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                raise YtDlpBusyError("Catalogue scan paused for an engine update.") from None
            finally:
                self._scans.discard(scan)

    @asynccontextmanager
    async def exclusive(self):
        for scan in self._scans:
            scan.cancel()
        # All reads drain before replacing the EXE; new reads wait briefly.
        async with self._slot(True, 60):
            yield self._execute

    async def _execute(self, *args: str, timeout: float = 45, log_errors: bool = True, on_entry=None) -> str:
        if not self.executable.is_file():
            raise RuntimeError("yt-dlp is missing. Run the platform launcher (START.bat or START.command) to install it.")
        process = await asyncio.create_subprocess_exec(
            str(self.executable), "--ignore-config", *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            **({'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}),
        )
        try:
            if on_entry is None:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
            else:
                # Drain stderr concurrently so long scans cannot block on a full pipe.
                async with asyncio.timeout(timeout), asyncio.TaskGroup() as group:
                    errors = group.create_task(process.stderr.read())
                    async for line in process.stdout:
                        await on_entry(line.decode("utf-8", errors="replace"))
                    await process.wait()
                stdout, stderr = b"", errors.result()
        except (Exception, asyncio.CancelledError):
            if process.returncode is None:
                try:
                    await terminate_process_tree(process)
                except ProcessLookupError:
                    pass
            await process.communicate()
            raise
        if process.returncode:
            if log_errors:
                logger.warning("yt-dlp failed: %s", stderr.decode(errors="replace")[-1500:])
            raise RuntimeError("yt-dlp failed. Check Live logs for details and try updating the engine.")
        return stdout.decode("utf-8", errors="replace").strip()
