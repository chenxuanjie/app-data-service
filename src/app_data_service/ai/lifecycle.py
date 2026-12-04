"""Bounded initialization and cleanup with automatic dependency recovery."""

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager
from time import monotonic

logger = logging.getLogger(__name__)
RETRY_SECONDS = 5
CLEANUP_SECONDS = 60
OPERATION_TIMEOUT = 30


class RecoveringService:
    def __init__(self, name, initialize, cleanup, reset, enabled):
        self.name = name
        self.initialize = initialize
        self.cleanup = cleanup
        self.reset = reset
        self.enabled = enabled
        self.ready = False
        self.error = None
        self.task = None
        self.resources = AsyncExitStack()

    def health(self):
        if not self.enabled():
            return {"status": "disabled"}
        running = self.task is not None and not self.task.done()
        return {
            "status": "ready" if self.ready and running and self.error is None else "unavailable",
            "error": self.error,
        }

    async def _initialize(self):
        self.ready = False
        self.reset()
        try:
            async with asyncio.timeout(OPERATION_TIMEOUT):
                await self.resources.aclose()
                await self.initialize(self.resources)
            self.ready = True
            self.error = None
        except Exception as error:
            self.error = type(error).__name__
            self.reset()
            logger.error("component=%s initialization_error=%s", self.name, self.error)

    async def _supervise(self):
        next_cleanup = monotonic() + CLEANUP_SECONDS
        while True:
            await asyncio.sleep(RETRY_SECONDS)
            if not self.ready:
                await self._initialize()
            elif monotonic() >= next_cleanup:
                try:
                    async with asyncio.timeout(OPERATION_TIMEOUT):
                        await self.cleanup()
                    self.error = None
                    next_cleanup = monotonic() + CLEANUP_SECONDS
                except Exception as error:
                    self.error = type(error).__name__
                    logger.error("component=%s cleanup_error=%s", self.name, self.error)
                    next_cleanup = monotonic() + RETRY_SECONDS

    @asynccontextmanager
    async def lifespan(self):
        try:
            if self.enabled():
                await self._initialize()
                self.task = asyncio.create_task(self._supervise(), name=self.name + "-supervisor")
            yield
        finally:
            if self.task is not None:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            self.ready = False
            self.reset()
            try:
                async with asyncio.timeout(OPERATION_TIMEOUT):
                    await self.resources.aclose()
            except Exception as error:
                logger.error("component=%s shutdown_error=%s", self.name, type(error).__name__)
