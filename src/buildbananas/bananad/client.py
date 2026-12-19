"""A front end's side of the socket: calls and their replies, and pushed events."""

import asyncio
import contextlib
import itertools
from collections.abc import Callable
from pathlib import Path
from typing import Any

from buildbananas.bananad.protocol import (
    LINE_LIMIT,
    decode,
    encode,
    request,
    socket_path,
)

NOT_RUNNING = "bananad is not running: install it once with `bananad install`"


class BananadError(Exception):
    """bananad answered with an error; `message` is for the user."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Disconnected(ConnectionError):
    pass


class Client:
    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.reader = reader
        self.writer = writer
        # The `params` of each `event` notification, in the order they came.
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._ids = itertools.count(1)
        self._waiting: dict[int, asyncio.Future[Any]] = {}
        # Set once bananad closed the connection: no reply or event comes after.
        self.ended = asyncio.Event()
        # When set, takes each event as it is read, before any reply read after it.
        self.on_event: Callable[[dict[str, Any]], None] | None = None
        self._reading = asyncio.create_task(self._read())

    @classmethod
    async def connect(cls, path: Path | None = None) -> "Client":
        """systemd starts bananad on the first connection, if it is not running."""
        reader, writer = await asyncio.open_unix_connection(
            path or socket_path(), limit=LINE_LIMIT
        )
        return cls(reader, writer)

    async def call(self, method: str, **params: Any) -> Any:
        if self._reading.done():
            raise Disconnected("bananad closed the connection")
        id = next(self._ids)
        reply: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._waiting[id] = reply
        try:
            self.writer.write(encode(request(method, params, id)))
            await self.writer.drain()
            return await reply
        finally:
            self._waiting.pop(id, None)

    async def _read(self) -> None:
        try:
            while line := await self.reader.readline():
                self._take(decode(line))
        except (ConnectionError, ValueError):
            pass
        finally:
            self.ended.set()
            for reply in self._waiting.values():
                if not reply.done():
                    reply.set_exception(Disconnected("bananad closed the connection"))

    def _take(self, message: dict[str, Any]) -> None:
        if message.get("method") == "event":
            if self.on_event:
                self.on_event(message["params"])
            else:
                self.events.put_nowait(message["params"])
            return
        reply = self._waiting.get(message.get("id"))
        if reply is None or reply.done():
            return
        if "error" in message:
            failure = message["error"]
            reply.set_exception(BananadError(failure["code"], failure["message"]))
        else:
            reply.set_result(message.get("result"))

    async def close(self) -> None:
        self.writer.close()
        with contextlib.suppress(ConnectionError):
            await self.writer.wait_closed()
        self._reading.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._reading
