"""Single-flight static reads for one Case on its Host event loop."""

import asyncio
import logging
from collections import defaultdict


def read_key(request, epochs):
    return (
        request.case_id,
        request.device,
        request.command,
        epochs["config_epoch"],
        epochs["state_epoch"],
    )


class ReadCoordinator:
    """Only the Host submits speculative work. Agent actions already run one at a time."""

    def __init__(self):
        self._queued = {}
        self._running = {}
        self._devices = defaultdict(asyncio.Lock)
        self._slots = asyncio.Semaphore(8)
        self._closing = False

    def submit(self, key, operation, *, priority):
        if not self._closing and key not in self._running:
            self._queued.setdefault(key, (priority, operation))

    def start(self):
        # Reserve two slots for demand. Do not fill the queue of a busy device.
        busy = {key[1] for key in self._running}
        for key in sorted(self._queued, key=lambda k: self._queued[k][0]):
            if len(self._running) >= 6:
                break
            if key[1] not in busy:
                self._launch(key)
                busy.add(key[1])

    async def foreground(self, device, operation):
        async with self._devices[device], self._slots:
            return await operation()

    def _launch(self, key):
        _, operation = self._queued.pop(key)
        task = asyncio.create_task(self.foreground(key[1], operation))
        self._running[key] = task
        task.add_done_callback(lambda done: self._finished(key, done))
        return task

    def _finished(self, key, task):
        del self._running[key]
        if not task.cancelled() and (error := task.exception()):
            logging.error("Background CLI collection failed", exc_info=error)
        if not self._closing:
            self.start()

    def shared(self, request, epochs):
        """Return a deferred join. Preparing an Agent action must not dispatch I/O."""
        key = read_key(request, epochs)
        if key not in self._queued and key not in self._running:
            return None

        async def join():
            task = self._running.get(key)
            if task is None and key in self._queued:
                task = self._launch(key)
            if task is not None:
                await asyncio.shield(task)
            # Reopen and authorize the committed archive in the Agent's transaction.
            return True

        return join

    async def close(self):
        self._closing = True
        self._queued.clear()
        pending = set(self._running.values())
        for task in pending:
            task.cancel()
        cancelled = False
        while pending:
            try:
                _, pending = await asyncio.wait(pending)
            except asyncio.CancelledError:
                cancelled = True
        return cancelled
