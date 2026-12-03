"""Local pass-through proxy for the Sentry observation study."""

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import time
import threading
import uuid
from contextlib import asynccontextmanager, closing
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response, StreamingResponse

from sentry_history import initialize
from sentry_report import follow_captures
from sentry_settings import Settings, load_settings


LOG = logging.getLogger(__name__)
ID_HEADER = "x-sentry-observation-id"
RETRIEVED_PARTS_HEADER = "x-sentry-retrieved-parts"
REQUEST_HEADERS = {"accept", "content-encoding", "content-length", "content-type", "user-agent"}
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection",
    "te", "trailer", "transfer-encoding", "upgrade",
}
CORRELATION_HEADERS = {
    "run_id": "x-sentry-run-id", "case_id": "x-sentry-case-id",
    "conversation_id": "x-sentry-conversation-id", "task_id": "x-sentry-task-id",
}
OLLAMA_ROUTES = {
    "/api/chat": "POST",
    "/api/show": "POST",
    "/api/tags": "GET",
    "/api/version": "GET",
}


@dataclass
class Capture:
    limit: int
    size: int = 0
    prefix: bytearray = field(default_factory=bytearray)

    def append(self, data: bytes) -> None:
        self.size += len(data)
        available = self.limit - len(self.prefix)
        if available > 0:
            self.prefix.extend(data[:available])

    def description(self, content_type: str, encoding: str) -> dict:
        return {
            "bytes_seen": self.size, "bytes_saved": len(self.prefix),
            "truncated": self.size > len(self.prefix),
            "content_type": content_type, "content_encoding": encoding or "identity",
        }


@dataclass
class Exchange:
    observation_id: str
    started_at: str
    method: str
    path: str
    transport_status: str
    upstream_status: int | None
    upstream_headers_ms: float | None
    relay_duration_ms: float
    backend: str
    correlation: dict
    request_capture: dict
    response_capture: dict
    retrieved_parts: dict | None = None


class Recorder:
    def __init__(self, path: Path, capacity: int = 16):
        self.path = path
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=capacity)
        self.saved = 0
        self.dropped = 0
        self.write_errors = 0

    def initialize(self) -> None:
        initialize(self.path)

    @asynccontextmanager
    async def running(self):
        try:
            await asyncio.to_thread(self.initialize)
        except (OSError, sqlite3.Error):
            LOG.warning("Sentry database initialization failed. Capture writes will retry.")
        worker = asyncio.create_task(self.write_pending())
        try:
            yield
        finally:
            await self.queue.put(None)
            await worker

    def connect(self):
        return closing(sqlite3.connect(self.path))

    def submit(self, event: Exchange, sent: bytearray, received: bytearray) -> None:
        try:
            self.queue.put_nowait((event, sent, received))
        except asyncio.QueueFull:
            self.dropped += 1
            LOG.warning("Sentry capture queue full for observation %s", event.observation_id)

    def write(self, event: Exchange, sent: bytearray, received: bytearray) -> None:
        with self.connect() as conn, conn:
            conn.execute("INSERT INTO sentry_observations VALUES (?, ?, ?, ?)", (
                event.observation_id, json.dumps(asdict(event)), sent, received,
            ))

    async def write_pending(self) -> None:
        while (item := await self.queue.get()) is not None:
            try:
                await asyncio.to_thread(self.write, *item)
                self.saved += 1
            except (OSError, sqlite3.Error):
                self.write_errors += 1
                LOG.warning("Sentry could not store observation %s", item[0].observation_id)
                try:
                    await asyncio.to_thread(self.initialize)
                except (OSError, sqlite3.Error):
                    pass


def connection_headers(value: str) -> set[str]:
    return {entry.strip().lower() for entry in value.split(",")}


def capture_retrieved_parts(values: list[str]) -> dict | None:
    if not values:
        return None
    invalid = {"status": "invalid", "parts": []}
    if len(values) != 1 or len(values[0]) > 4096:
        return invalid
    try:
        parts = json.loads(values[0])
    except (ValueError, RecursionError):
        return invalid
    if not isinstance(parts, list) or not 1 <= len(parts) <= 64:
        return invalid
    seen = set()
    for ref in parts:
        if not isinstance(ref, dict) or ref.keys() != {"message_index", "part_index"}:
            return invalid
        message, part = ref["message_index"], ref["part_index"]
        if type(message) is not int or message < 0 or (part is not None and (type(part) is not int or part < 0)):
            return invalid
        if (message, part) in seen:
            return invalid
        seen.add((message, part))
    return {"status": "received", "parts": parts}


async def send_until_disconnect(
    client: httpx.AsyncClient, outgoing: httpx.Request, request: Request, upload_complete: asyncio.Event,
) -> httpx.Response:
    async def disconnect():
        await upload_complete.wait()
        while (await request.receive())["type"] != "http.disconnect":
            pass

    sending = asyncio.create_task(client.send(outgoing, stream=True))
    watching = asyncio.create_task(disconnect())
    response = None
    try:
        done, _ = await asyncio.wait((sending, watching), return_when=asyncio.FIRST_COMPLETED)
        if sending not in done:
            watching.result()
            raise ClientDisconnect
        response = sending.result()
        return response
    finally:
        sending.cancel()
        watching.cancel()
        result, _ = await asyncio.gather(sending, watching, return_exceptions=True)
        if response is None and isinstance(result, httpx.Response):
            await result.aclose()


class RelayResponse(StreamingResponse):
    def __init__(self, upstream: httpx.Response, capture: Capture, finish):
        self.upstream = upstream
        self.capture = capture
        self.finish = finish
        self.status = "client_disconnected"
        super().__init__(self.relay(), status_code=upstream.status_code)
        named = connection_headers(upstream.headers.get("connection", ""))
        excluded = HOP_HEADERS | named | {ID_HEADER}
        self.raw_headers = [(k.lower(), v) for k, v in upstream.headers.raw if k.decode("ascii").lower() not in excluded]

    async def relay(self):
        try:
            if self.upstream.is_stream_consumed:
                data = self.upstream.content
                self.capture.append(data)
                yield data
            else:
                async for data in self.upstream.aiter_raw():
                    self.capture.append(data)
                    yield data
            self.status = "complete"
        except httpx.HTTPError:
            self.status = "upstream_stream_error"
            raise

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self.upstream.aclose()
            finally:
                self.finish(self.status)


def upstream_url(value: str, setting: str) -> httpx.URL:
    if not isinstance(value, str):
        raise ValueError(f"{setting} must be an HTTP(S) base URL")
    base = httpx.URL(value.rstrip("/"))
    if base.scheme not in ("http", "https") or not base.host or base.userinfo or base.query or base.fragment:
        raise ValueError(f"{setting} must be an HTTP(S) base URL without credentials or query")
    return base


def create_app(
    upstream_base_url: str, database: Path, capture_bytes: int = 2 * 1024 * 1024,
    api_key: str | None = None, transport: httpx.AsyncBaseTransport | None = None,
    analysis_settings: Settings | None = None,
) -> FastAPI:
    base = upstream_url(upstream_base_url, "SENTRY_UPSTREAM_BASE_URL")
    if capture_bytes < 1:
        raise ValueError("SENTRY_CAPTURE_BYTES must be positive")
    recorder = Recorder(database)
    settings = analysis_settings or Settings(database)
    if settings.database != database:
        raise ValueError("The relay and its report worker must use the same database")
    native = None if settings.ollama_native_base_url is None else upstream_url(
        settings.ollama_native_base_url, "SENTRY_OLLAMA_NATIVE_BASE_URL")
    if native is not None and native.path not in ("", "/"):
        raise ValueError("Set the Ollama native upstream to its root URL without /v1")
    fixed_correlation = {key: value for key, value in
                         (("run_id", settings.capture_run_id), ("case_id", settings.capture_case_id))
                         if value is not None}
    analysis_state = ({"status": "external"} if settings.analysis_mode == "external"
                      else {"status": "starting", "processed": 0})

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop = threading.Event()
        worker = None
        try:
            async with recorder.running(), httpx.AsyncClient(
                timeout=httpx.Timeout(300, connect=10), transport=transport,
                trust_env=False, follow_redirects=False,
            ) as client:
                app.state.upstream = client
                if settings.analysis_mode == "embedded":
                    worker = asyncio.create_task(asyncio.to_thread(follow_captures, settings, stop, analysis_state))
                yield
        finally:
            stop.set()
            if worker is not None:
                await worker

    app = FastAPI(title="Sentry Observer", lifespan=lifespan)

    @app.get("/health")
    async def health():
        return {"mode": "observer", "queued": recorder.queue.qsize(), "saved": recorder.saved,
                "dropped": recorder.dropped, "write_errors": recorder.write_errors, "analysis": analysis_state.copy()}

    @app.get("/v1/models")
    @app.post("/v1/chat/completions")
    async def proxy(request: Request):
        route = request.url.path
        target, path = (native, route) if route in OLLAMA_ROUTES else (base, route.removeprefix("/v1"))
        request_id = uuid.uuid4().hex
        start = time.perf_counter()
        timestamp = datetime.now(timezone.utc).isoformat()
        request_capture, response_capture = Capture(capture_bytes), Capture(capture_bytes)
        status_code = headers_ms = None
        response_type = response_encoding = ""
        upload_complete = asyncio.Event()
        correlation = {key: request.headers[header][:128] for key, header in CORRELATION_HEADERS.items()
                       if header in request.headers}
        correlation.update(fixed_correlation)
        retrieved_parts = None
        if settings.accept_retrieved_parts and request.method == "POST":
            retrieved_parts = capture_retrieved_parts(request.headers.getlist(RETRIEVED_PARTS_HEADER))

        def finish(status: str) -> None:
            recorder.submit(Exchange(
                request_id, timestamp, request.method, route, status, status_code, headers_ms,
                round((time.perf_counter() - start) * 1000, 3), str(target), correlation,
                request_capture.description(request.headers.get("content-type", ""), request.headers.get("content-encoding", "")),
                response_capture.description(response_type, response_encoding),
                retrieved_parts,
            ), request_capture.prefix, response_capture.prefix)

        async def upload():
            async for data in request.stream():
                if data:
                    request_capture.append(data)
                    yield data
            upload_complete.set()

        address = target.copy_with(path=target.path.rstrip("/") + path,
                                   query=request.scope["query_string"] or None)
        excluded = connection_headers(",".join(request.headers.getlist("connection")))
        headers = [(k, v) for k, v in request.headers.items() if k in REQUEST_HEADERS - excluded]
        headers.append(("accept-encoding", "identity"))
        if api_key and target is base:
            headers.append(("authorization", f"Bearer {api_key}"))
        outgoing = httpx.Request(request.method, address, headers=headers,
                                 content=upload() if request.method == "POST" else None)
        if request.method != "POST":
            upload_complete.set()
        try:
            upstream = await send_until_disconnect(request.app.state.upstream, outgoing, request, upload_complete)
        except httpx.RequestError as error:
            finish("upstream_timeout" if isinstance(error, httpx.TimeoutException) else "upstream_connection_error")
            return JSONResponse({"error": {"message": "The model backend was unavailable."}},
                                status_code=504 if isinstance(error, httpx.TimeoutException) else 502,
                                headers={ID_HEADER: request_id})
        except ClientDisconnect:
            finish("client_disconnected")
            return Response(status_code=499, headers={ID_HEADER: request_id})
        except asyncio.CancelledError:
            finish("client_disconnected")
            raise

        status_code = upstream.status_code
        headers_ms = round((time.perf_counter() - start) * 1000, 3)
        response_type = upstream.headers.get("content-type", "")
        response_encoding = upstream.headers.get("content-encoding", "")
        response = RelayResponse(upstream, response_capture, finish)
        response.headers[ID_HEADER] = request_id
        return response

    if native is not None:
        for route, method in OLLAMA_ROUTES.items():
            app.add_api_route(route, proxy, methods=[method])
    return app


def app_from_settings(settings: Settings) -> FastAPI:
    return create_app(settings.upstream_base_url, settings.database, settings.capture_bytes,
                      api_key=os.environ.get("SENTRY_UPSTREAM_API_KEY"), analysis_settings=settings)


def main():
    import uvicorn

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Installation JSON profile.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()
    try:
        relay = app_from_settings(load_settings(args.config))
    except (OSError, ValueError) as error:
        parser.exit(1, f"Sentry setup failed: {error}\n")
    uvicorn.run(relay, host=args.host, port=args.port)


app = app_from_settings(load_settings())
