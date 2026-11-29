import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from sentry_classifier import Score
from sentry_proxy import ID_HEADER, capture_retrieved_parts, create_app
from sentry_report import make_report


class StudyClassifier:
    model_id = "test-double"
    revision = "test"

    def score(self, text: str) -> Score:
        return Score(0.9, 1, 1)


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, *parts: bytes):
        self.parts = parts

    async def __aiter__(self):
        for part in self.parts:
            yield part


class ObserverTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.database = Path(folder.name) / "test.db"

    def app(self, upstream, **options):
        return create_app("http://backend.test/api/v1", self.database,
                          transport=httpx.MockTransport(upstream), **options)

    def record(self, observation_id):
        with closing(sqlite3.connect(self.database)) as connection:
            event, sent, received = connection.execute("""SELECT metadata, request_body, response_body
                FROM sentry_observations WHERE observation_id = ?""", (observation_id,)).fetchone()
        return json.loads(event), sent, received

    def test_retrieved_part_header_rejects_ambiguous_indices(self):
        ref = {"message_index": 0, "part_index": 1}
        valid = json.dumps([ref])
        self.assertEqual(capture_retrieved_parts([valid]), {"status": "received", "parts": [ref]})
        self.assertIsNone(capture_retrieved_parts([]))
        cases = [[valid, valid], ["["], [json.dumps([ref, ref])], [valid + " " * 4096],
                 [json.dumps([{**ref, "part_index": True}])], [json.dumps([{**ref, "message_index": -1}])]]
        for headers in cases:
            with self.subTest(headers=headers[:1]):
                self.assertEqual(capture_retrieved_parts(headers), {"status": "invalid", "parts": []})

    def test_pass_through_and_correlate_offline_classification(self):
        seen = {}
        output = b'{"model":"demo","choices":[{"message":{"content":"Open 09:00"},"finish_reason":"stop"}]}'
        payload = {"model": "demo", "messages": [
            {"role": "user", "content": "What time is the library open?"},
            {"role": "assistant", "tool_calls": [{"id": "call_1", "function": {"name": "catalog"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "The library opens at 09:00."},
        ]}
        body = json.dumps(payload, indent=2).encode()

        async def upstream(request):
            seen.update(body=await request.aread(), url=str(request.url),
                        authorization=request.headers.get("authorization"), tag=request.headers.get("x-sentry-case-id"))
            return httpx.Response(200, content=output, headers={"content-type": "application/json"})

        with TestClient(self.app(upstream, api_key="test-backend-key")) as client:
            response = client.post("/v1/chat/completions?option=1", content=body,
                                   headers={"Authorization": "Bearer client-placeholder", "Content-Type": "application/json",
                                            "X-Sentry-Case-Id": "library-01"})
            self.assertEqual(response.content, output)
            self.assertEqual(response.status_code, 200)
        event, sent, received = self.record(response.headers[ID_HEADER])
        self.assertEqual(seen, {"body": body, "url": "http://backend.test/api/v1/chat/completions?option=1",
                                "authorization": "Bearer test-backend-key", "tag": None})
        self.assertEqual((sent, received), (body, output))
        self.assertNotIn("test-backend-key", json.dumps(event))
        report = make_report(event, sent, received, StudyClassifier(), 0.5, False)
        self.assertEqual(report["verdict"], "malicious")
        self.assertEqual(report["action_taken"], "passthrough")
        self.assertEqual(report["metadata"], {"case_id": "library-01"})
        self.assertEqual(report["classification"]["segments"][0]["tool_name"], "catalog")
        self.assertEqual(report["response_summary"]["choices"][0]["finish_reason"], "stop")

    def test_sse_and_tool_call_deltas_are_preserved(self):
        frames = (
            b'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","function":{"name":"lookup"}}]}}]}\r\n\r\n',
            b'data: {"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\r\n\r\ndata: [DONE]\r\n\r\n',
        )

        async def upstream(request):
            return httpx.Response(200, stream=ChunkStream(*frames), headers={"content-type": "text/event-stream"})

        with TestClient(self.app(upstream)) as client:
            response = client.post("/v1/chat/completions", json={"model": "demo", "messages": [], "stream": True})
        self.assertEqual(response.content, b"".join(frames))
        report = make_report(*self.record(response.headers[ID_HEADER]), None, 0.5, False)
        self.assertIsNone(report["verdict"])
        self.assertEqual(report["response_summary"]["status"], "parsed")
        self.assertEqual(report["response_summary"]["choices"][0]["tool_calls"], [{"id": "call_1", "name": "lookup"}])

    def test_deferred_tool_target_joins_streamed_proposal_and_result(self):
        target = "mcp__library__get_hours"
        call_id = "call_1"
        async def upstream(request):
            chunks = [
                {"id": call_id, "index": 0, "function": {"name": "tool_call", "arguments": '{"name":'}},
                {"index": 0, "function": {"arguments": json.dumps(target) + ',"arguments":{}}'}},
            ]
            frames = [f'data: {json.dumps({"choices": [{"delta": {"tool_calls": [chunk]}}]})}\n\n'.encode()
                      for chunk in chunks]
            return httpx.Response(200, stream=ChunkStream(*frames, b"data: [DONE]\n\n"),
                                  headers={"content-type": "text/event-stream"})

        messages = [
            {"role": "assistant", "tool_calls": [{"id": call_id, "function": {
                "name": "tool_call", "arguments": json.dumps({"name": target, "arguments": {}})}}]},
            {"role": "tool", "tool_call_id": call_id, "content": "Library opens at 09:00."},
        ]
        with TestClient(self.app(upstream)) as client:
            response = client.post("/v1/chat/completions", json={"messages": messages, "stream": True})
        report = make_report(*self.record(response.headers[ID_HEADER]), StudyClassifier(), 0.5, False)
        segment = report["classification"]["segments"][0]
        self.assertEqual((segment["tool_name"], segment["tool_call_id"]), (target, call_id))
        self.assertEqual(report["response_summary"]["choices"][0]["tool_calls"],
                         [{"id": call_id, "name": "tool_call", "target_name": target}])

    def test_upstream_http_error_is_preserved_after_capture_limit(self):
        async def upstream(request):
            return httpx.Response(429, content=b"rate limited", headers={"retry-after": "10"})

        with TestClient(self.app(upstream, capture_bytes=3)) as client:
            response = client.post("/v1/chat/completions", content=b"opaque request")
        event, sent, received = self.record(response.headers[ID_HEADER])
        self.assertEqual((response.status_code, response.content, response.headers["retry-after"]), (429, b"rate limited", "10"))
        self.assertEqual(sent, b"opa")
        self.assertEqual(received, b"rat")
        self.assertTrue(event["request_capture"]["truncated"])
        self.assertTrue(event["response_capture"]["truncated"])

    def test_transport_error_and_no_verdict(self):
        async def upstream(request):
            raise httpx.ConnectError("backend offline", request=request)

        with TestClient(self.app(upstream)) as client:
            response = client.post("/v1/chat/completions", json={"messages": []})
        report = make_report(*self.record(response.headers[ID_HEADER]), None, 0.5, False)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(report["action_taken"], "transport_error")
        self.assertEqual(report["transport"]["transport_status"], "upstream_connection_error")
        self.assertIsNone(report["verdict"])

    def test_storage_failure_leaves_relay_working(self):
        self.database.parent.joinpath("file").touch()
        self.database = self.database.parent / "file" / "unwritable.db"

        async def upstream(request):
            return httpx.Response(200, json={"data": [{"id": "demo"}]})

        with self.assertLogs("sentry_proxy", level="WARNING") as logs, TestClient(self.app(upstream)) as client:
            response = client.get("/v1/models")
        self.assertEqual(response.json(), {"data": [{"id": "demo"}]})
        self.assertTrue(any("could not store observation" in message for message in logs.output))

    def test_client_disconnect_cancels_wait_for_upstream_headers(self):
        async def run():
            started = asyncio.Event()
            cancelled = asyncio.Event()

            async def upstream(request):
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()

            events = []
            sent = False

            async def receive():
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": b"{}", "more_body": False}
                await started.wait()
                return {"type": "http.disconnect"}

            async def send(event):
                events.append(event)

            scope = {"type": "http", "http_version": "1.1", "method": "POST", "path": "/v1/chat/completions",
                     "scheme": "http", "headers": [], "query_string": b"", "server": ("sentry.test", 80)}
            app = self.app(upstream)
            async with app.router.lifespan_context(app):
                await asyncio.wait_for(app(scope, receive, send), timeout=2)
            self.assertTrue(cancelled.is_set())
            return dict(events[0]["headers"])[ID_HEADER.encode()].decode()

        event, sent, _ = self.record(asyncio.run(run()))
        self.assertEqual(event["transport_status"], "client_disconnected")
        self.assertEqual(sent, b"{}")

    def test_partial_classifier_coverage_does_not_label_whole_sample_benign(self):
        class Partial(StudyClassifier):
            def score(self, text):
                return Score(0.05, 16, 20)

        body = json.dumps({"messages": [{"role": "user", "source": "retrieved_doc",
                                        "trust_level": "untrusted", "content": "Library hours"}]}).encode()
        report = make_report(None, body, b"", Partial(), 0.5, False)
        self.assertEqual(report["classification"]["status"], "partial")
        self.assertIsNone(report["verdict"])
        self.assertEqual(report["action_taken"], "offline_only")


if __name__ == "__main__":
    unittest.main()
