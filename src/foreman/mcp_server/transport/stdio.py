"""Newline-delimited JSON on stdin and stdout. Everything else goes to stderr.

A stray ``print`` in a handler breaks a session in a way that looks like a parser
bug somewhere else. So while a session runs, file descriptor 1 *is* stderr, and
only this module holds the real one. That covers C extensions too.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, BinaryIO

from foreman.mcp_server.protocol import INVALID_REQUEST, encode
from foreman.mcp_server.server import McpServer
from foreman.models.tenancy import Principal

__all__ = ["guarded_stdout", "serve", "serve_stdio"]

MAX_MESSAGE_BYTES = 4 * 1024 * 1024


@contextmanager
def guarded_stdout() -> Iterator[BinaryIO]:
    """The real stdout, for protocol messages. Anything printed goes to stderr."""
    sys.stdout.flush()
    real = os.dup(1)
    before = sys.stdout
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    try:
        with os.fdopen(real, "wb", closefd=False) as out:
            yield out
    finally:
        sys.stdout = before
        os.dup2(real, 1)
        os.close(real)


async def serve(server: McpServer, caller: Principal, source: BinaryIO, out: BinaryIO) -> None:
    """Run one session until the client closes its end."""
    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=100)
    writing = asyncio.Lock()

    def write(text: str) -> None:
        out.write(text.encode() + b"\n")
        out.flush()

    async def send(message: dict[str, Any]) -> None:
        async with writing:
            await asyncio.to_thread(write, encode(message))

    def read() -> None:
        """Reads on a thread, so this works for a pipe, a file and a terminal alike."""
        try:
            while line := source.readline(MAX_MESSAGE_BYTES + 1):
                asyncio.run_coroutine_threadsafe(lines.put(line), loop).result()
            asyncio.run_coroutine_threadsafe(lines.put(None), loop).result()
        except (RuntimeError, ValueError, asyncio.CancelledError):
            return  # The session ended while this was waiting.

    session = server.open(send, caller)
    # A daemon, because a read from a terminal cannot be interrupted.
    threading.Thread(target=read, name="mcp-stdin", daemon=True).start()
    try:
        while (line := await lines.get()) is not None:
            if len(line) > MAX_MESSAGE_BYTES:
                error = {"code": INVALID_REQUEST, "message": "message too large"}
                await send({"jsonrpc": "2.0", "id": None, "error": error})
                return  # The rest of that line is still to come, so the stream is lost.
            if line.strip():
                await session.receive(line)
        await session.drain()
    except BrokenPipeError:
        pass  # The client went away. There is nobody left to answer.
    finally:
        await session.close()


async def serve_stdio(server: McpServer, caller: Principal) -> None:
    with guarded_stdout() as out:
        await serve(server, caller, sys.stdin.buffer, out)
