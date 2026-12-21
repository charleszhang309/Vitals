"""End hub event streams when Uvicorn begins draining connections."""

import asyncio
from contextlib import aclosing

import anyio
from starlette.responses import StreamingResponse
import uvicorn


TRANSPORT_ABORT = "vitals.transport_abort"


def with_transport_abort(app):
    async def wrapped(scope, receive, send):
        if scope["type"] == "http":
            # Both Uvicorn HTTP protocols pass a bound RequestResponseCycle.send.
            cycle = send.__self__

            def abort():
                if not cycle.disconnected:
                    cycle.disconnected = True  # connection_lost runs on a later loop turn.
                    cycle.transport.abort()

            scope.setdefault("extensions", {})[TRANSPORT_ABORT] = abort
        await app(scope, receive, send)

    return wrapped


class HubServer(uvicorn.Server):
    tailnet = None

    async def startup(self, sockets=None):
        self.config.loaded_app = with_transport_abort(self.config.loaded_app)
        await super().startup(sockets=sockets)
        if self.tailnet and self.started:
            self.tailnet.start(self, sockets)
            self.config.app.state.refresh_tailnet_listeners = self.tailnet.refresh

    async def shutdown(self, sockets=None):
        # Lifespan shutdown runs after the connection drain.
        state = self.config.app.state
        if stop_codex := getattr(state, "stop_codex", None):
            stop_codex()
        if self.tailnet:
            await self.tailnet.stop()
        state.stream_shutdown.set()
        stop_audio = getattr(state, "stop_audio", None)
        audio_worker = stop_audio() if stop_audio is not None else None
        if audio_worker is None:
            await super().shutdown(sockets=sockets)
        else:
            # A stalled audio request must release its caller during connection drain.
            await asyncio.gather(super().shutdown(sockets=sockets), asyncio.to_thread(audio_worker.wait_for_stop))


class EventStreamResponse(StreamingResponse):
    shutdown = None
    abort_transport = None

    async def __call__(self, scope, receive, send):
        app = scope.get("app")
        self.shutdown = getattr(getattr(app, "state", None), "stream_shutdown", None)
        self.abort_transport = scope.get("extensions", {}).get(TRANSPORT_ABORT)
        await super().__call__(scope, receive, send)

    async def send_events(self, send):
        async with aclosing(self.body_iterator):
            async for chunk in self.body_iterator:
                if not isinstance(chunk, (bytes, memoryview)):
                    chunk = chunk.encode(self.charset)
                await send({"type": "http.response.body", "body": chunk, "more_body": True})

    async def stream_response(self, send):
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        if self.shutdown is None:
            await self.send_events(send)
        elif not self.shutdown.is_set():
            events = asyncio.create_task(self.send_events(send))
            shutdown = asyncio.create_task(self.shutdown.wait())
            try:
                done, _ = await asyncio.wait((events, shutdown), return_when=asyncio.FIRST_COMPLETED)
                if events in done:
                    await events
            finally:
                events.cancel()
                shutdown.cancel()
                # Starlette may cancel this response when the client disconnects.
                with anyio.CancelScope(shield=True):
                    await asyncio.gather(events, shutdown, return_exceptions=True)

        ending = {"type": "http.response.body", "body": b"", "more_body": False}
        if self.shutdown is not None and self.shutdown.is_set() and self.abort_transport is not None:
            with anyio.move_on_after(0.2) as deadline:
                await send(ending)
            if deadline.cancel_called:
                self.abort_transport()
        else:
            await send(ending)
