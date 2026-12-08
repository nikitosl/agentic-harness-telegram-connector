import asyncio
import logging
import os
import time

log = logging.getLogger(__name__)


class Liveness:
    """Time of the last successful Telegram getUpdates call."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.last = clock()

    def mark(self):
        self.last = self.clock()

    def stale(self, limit):
        return self.clock() - self.last > limit


async def watch(liveness, limit, interval, sleep=asyncio.sleep, exit=os._exit):
    """Exit the process when polling hangs, so launchd starts a fresh one."""
    while True:
        await sleep(interval)
        if liveness.stale(limit):
            log.error("Telegram polling made no progress for %ss, exiting for a restart", limit)
            exit(1)
