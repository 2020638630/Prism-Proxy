"""Transport boundary for both standalone and orchestrated Agent turns."""

import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from enum import Enum, auto
from typing import Any

import anyio
from fastapi.responses import StreamingResponse


class Signal(Enum):
    APPROVAL_HEARTBEAT = auto()
    DONE = auto()


AgentEvent = dict[str, Any] | Signal


async def as_sse(events: AsyncGenerator[AgentEvent, None]) -> AsyncGenerator[str, None]:
    """Only the HTTP boundary serializes Agent events, including SSE comments."""
    async with aclosing(events):
        async for event in events:
            if event is Signal.APPROVAL_HEARTBEAT:
                yield ": waiting for approval\n\n"
            elif event is Signal.DONE:
                yield "data: [DONE]\n\n"
                return
            else:
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


class PiResponse(StreamingResponse):
    def __init__(self, events, *, release):
        super().__init__(
            as_sse(events),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
        self.release = release

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await self.body_iterator.aclose()
                finally:
                    self.release()
