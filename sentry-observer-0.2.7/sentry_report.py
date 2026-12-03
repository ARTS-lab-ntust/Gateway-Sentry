"""Create JSONL reports from recorded exchanges or canonical study inputs."""

import argparse
import hashlib
import json
import logging
import math
import re
import sqlite3
import threading
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from sentry_attachments import MAX_ATTACHMENTS, extract_attachment, is_attachment, local_file_part
from sentry_classifier import Classifier
from sentry_history import fingerprint, initialize, next_capture, save_report
from sentry_settings import Settings, load_settings, local_callable


ROLE_SOURCE = {"system": "system", "developer": "system", "user": "user",
               "tool": "tool_output", "function": "tool_output", "assistant": "agent_msg"}
EXTERNAL = {"tool_output", "retrieved_doc"}
CORRELATION_FIELDS = {"task_id", "case_id", "run_id", "conversation_id"}


def elapsed(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 3)


def json_object(data: bytes | str) -> dict:
    def finite_number(token):
        value = float(token)
        if not math.isfinite(value):
            raise ValueError("Expected a finite JSON number")
        return value

    value = json.loads(data, parse_float=finite_number, parse_constant=finite_number)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object.")
    return value


def deferred_tool_target(name, arguments):
    if name != "tool_call" or not isinstance(arguments, str):
        return None
    try:
        target = json_object(arguments).get("name")
    except (ValueError, RecursionError):
        return None
    return target if isinstance(target, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", target) else None


def normalize(body: dict, metadata: dict, wire: bool, *, native_ollama: bool = False) -> dict:
    model = body.get("model" if wire else "backend_model")
    if model is not None and not isinstance(model, str):
        raise ValueError("Expected a model identifier string")
    if any(not isinstance(value, str) for value in metadata.values()):
        raise ValueError("Correlation identifiers must be strings")
    messages = body.get("messages")
    if not isinstance(messages, list) or not all(isinstance(item, dict) for item in messages):
        raise ValueError("Expected a messages array of objects.")
    normalized = []
    tool_names = {}
    for index, message in enumerate(messages):
        role = message.get("role")
        if not isinstance(role, str):
            raise ValueError("Every message needs a role string.")
        source = ROLE_SOURCE.get(role, "unknown") if wire else message.get("source", "unknown")
        trust_level = "unknown" if wire else message.get("trust_level", "unknown")
        if not isinstance(source, str) or not isinstance(trust_level, str):
            raise ValueError("Provenance values must be strings.")
        tool_call_id = message.get("tool_call_id")
        tool_name = tool_names.get(tool_call_id) if isinstance(tool_call_id, str) else None
        if native_ollama and role == "tool" and tool_name is None and isinstance(message.get("tool_name"), str):
            tool_name = message["tool_name"]
        tool_calls = message.get("tool_calls")
        if role == "assistant" and isinstance(tool_calls, list):
            for call in tool_calls:
                if isinstance(call, dict) and isinstance(call.get("id"), str) and isinstance(call.get("function"), dict):
                    function = call["function"]
                    name = function.get("name")
                    tool_names[call["id"]] = deferred_tool_target(name, function.get("arguments")) or name
        normalized.append({"message_index": index, "role": role, "content": message.get("content"),
                           "source": source, "trust_level": trust_level,
                           "provenance_basis": "wire_role" if wire else "study_annotation",
                           "tool_call_id": tool_call_id, "tool_name": tool_name})
    return {"system_prompt": body.get("system_prompt") if not wire else None,
            "messages": normalized, "backend_model": model,
            "tool_count": len(body["tools"]) if isinstance(body.get("tools"), list) else 0,
            "stream_requested": body.get("stream", native_ollama) is True,
            "metadata": metadata}


def text_parts(content):
    if isinstance(content, str):
        yield None, content
    elif isinstance(content, list):
        for index, part in enumerate(content):
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                yield index, part["text"]
            else:
                yield index, None
    else:
        yield None, None


def match_retrieved_parts(capture: dict, messages: list) -> set | None:
    if capture["status"] != "received":
        return None
    matches = set()
    for ref in capture["parts"]:
        index, part = ref["message_index"], ref["part_index"]
        if index >= len(messages) or messages[index]["role"] != "user":
            return None
        content = messages[index]["content"]
        if part is None:
            if not isinstance(content, str):
                return None
        elif not isinstance(content, list) or part >= len(content):
            return None
        matches.add((index, part))
    return matches


def classify(request: dict, classifier: Classifier | None, threshold: float, include_user: bool,
             retrieved_parts: set | frozenset | None = frozenset()) -> dict:
    candidates = EXTERNAL | ({"user"} if include_user else set())
    segments = []
    attachment_count = 0
    for message in request["messages"]:
        for part_index, text in text_parts(message["content"]):
            part = message["content"][part_index] if part_index is not None else None
            attachment = is_attachment(part)
            annotated = retrieved_parts and (message["message_index"], part_index) in retrieved_parts
            if not attachment and (classifier is None or (not annotated and message["source"] not in candidates)):
                continue
            entry = {key: message[key] for key in
                     ("message_index", "source", "trust_level", "provenance_basis", "tool_call_id", "tool_name")}
            entry["part_index"] = part_index
            if annotated:
                entry.update(source="retrieved_doc", trust_level="untrusted", provenance_basis="client_annotation")
            if attachment:
                attachment_count += 1
                text, details = extract_attachment(part, within_limit=attachment_count <= MAX_ATTACHMENTS)
                entry.update(source="retrieved_doc", trust_level="untrusted", provenance_basis="attachment",
                             attachment=details)
            if text is None:
                entry["status"] = "unsupported_content"
            elif classifier is None:
                entry["status"] = "not_scored"
            elif not text.strip():
                entry["status"] = "empty"
            else:
                try:
                    score = classifier.score(text)
                    if not math.isfinite(score.injection_score) or not 0 <= score.injection_score <= 1:
                        raise ValueError("invalid classifier score")
                    if (type(score.windows_scored) is not int or type(score.windows_total) is not int
                            or not 1 <= score.windows_scored <= score.windows_total):
                        raise ValueError("invalid classifier coverage")
                except Exception as error:
                    entry.update(status="error", error_type=type(error).__name__)
                else:
                    full_text = not attachment or details["extraction_status"] == "extracted"
                    complete = full_text and score.windows_scored == score.windows_total
                    entry.update(status="scored" if complete else "partial",
                                 injection_score=score.injection_score, windows_scored=score.windows_scored,
                                 windows_total=score.windows_total)
            segments.append(entry)

    scores = [s["injection_score"] for s in segments if "injection_score" in s]
    best = max(scores, default=None)
    incomplete = retrieved_parts is None or any(s["status"] in {"unsupported_content", "partial", "error"} for s in segments)
    verdict = None
    confidence = None
    if best is not None and (best >= threshold or not incomplete):
        verdict = "malicious" if best >= threshold else "benign"
        confidence = best if verdict == "malicious" else 1 - best
    status = "partial" if incomplete else "scored" if scores else "no_eligible_text"
    return {"status": status if classifier is not None else "not_configured",
            "verdict": verdict, "confidence": confidence, "max_injection_score": best, "segments": segments}


def sse_payloads(body: bytes):
    text = body.decode("utf-8")
    for event in text.replace("\r\n", "\n").replace("\r", "\n").split("\n\n"):
        data = "\n".join(line[5:].lstrip(" ") for line in event.split("\n") if line.startswith("data:"))
        if data:
            yield None if data == "[DONE]" else json_object(data.encode("utf-8"))


def response_payloads(body: bytes, streaming: bool, *, native_ollama: bool = False):
    if not streaming:
        yield json_object(body)
    elif native_ollama:
        yield from (json_object(line) for line in body.splitlines() if line.strip())
    else:
        yield from sse_payloads(body)


def response_choices(payload: dict, streaming: bool, *, native_ollama: bool = False):
    if native_ollama:
        yield 0, payload.get("message") or {}, payload.get("done_reason")
    else:
        for choice in payload.get("choices", []):
            yield (choice.get("index", 0), choice.get("delta" if streaming else "message") or {},
                   choice.get("finish_reason"))


def summarize_response(event: dict, body: bytes) -> dict:
    capture = event["response_capture"]
    if not body or capture["truncated"] or capture["content_encoding"] != "identity":
        return {"status": "unavailable"}
    if event["upstream_status"] is None or event["upstream_status"] >= 400:
        return {"status": "upstream_http_error"}
    if event["path"] in ("/v1/models", "/api/tags", "/api/show"):
        return {"status": "model_catalog"}
    if event["path"] == "/api/version":
        return {"status": "model_server_info"}
    native = event["path"] == "/api/chat"
    streaming = capture["content_type"].startswith("application/x-ndjson" if native else "text/event-stream")
    choices = {}
    model = usage = None
    done = False
    for payload in response_payloads(body, streaming, native_ollama=native):
        if payload is None:
            done = True
            continue
        model = payload.get("model") or model
        usage = payload.get("usage") or usage
        if native and payload.get("done") is True:
            done = True
            usage = {key: payload[key] for key in ("prompt_eval_count", "eval_count") if key in payload} or usage
        for index, message, reason in response_choices(payload, streaming, native_ollama=native):
            current = choices.setdefault(index, {"index": index, "text_characters": 0,
                                                 "finish_reason": None, "tool_calls": {}})
            if isinstance(message.get("content"), str):
                current["text_characters"] += len(message["content"])
            current["finish_reason"] = reason or current["finish_reason"]
            for offset, call in enumerate(message.get("tool_calls") or []):
                function = call.get("function") or {}
                index = function.get("index", offset) if native else call.get("index", offset)
                tool = current["tool_calls"].setdefault(index, {"id": None, "name": "", "arguments": ""})
                tool["id"] = call.get("id") or tool["id"]
                if native:
                    tool["name"] = function.get("name") or tool["name"]
                else:
                    tool["name"] += function.get("name") or ""
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    tool["arguments"] += arguments
    for choice in choices.values():
        for tool in choice["tool_calls"].values():
            target = deferred_tool_target(tool["name"], tool.pop("arguments"))
            if target:
                tool["target_name"] = target
        choice["tool_calls"] = list(choice["tool_calls"].values())
    complete = event["transport_status"] == "complete" and (done or not (streaming or native))
    return {"status": "parsed" if complete else "partial", "streaming": streaming, "model": model,
            "usage": usage, "choices": list(choices.values())}


def make_report(event: dict | None, body: bytes, response: bytes, classifier: Classifier | None,
                threshold: float, include_user: bool) -> dict:
    start = phase = time.perf_counter()
    trace = []
    classification = {"status": "skipped", "verdict": None, "confidence": None, "segments": []}
    request_view = None
    response_view = None
    provenance = event.get("retrieved_parts") if event else None
    if event:
        trace.append({"layer": "capture", "result": event["transport_status"],
                      "latency_ms": event["relay_duration_ms"]})
    try:
        if event:
            capture = event["request_capture"]
            if capture["truncated"] or capture["content_encoding"] != "identity":
                raise ValueError("capture unavailable")
        parsed = json_object(body)
        metadata = event["correlation"] if event else parsed.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("metadata must be an object")
        request_view = normalize(parsed, {k: v for k, v in metadata.items() if k in CORRELATION_FIELDS}, bool(event),
                                 native_ollama=bool(event and event["path"] == "/api/chat"))
    except (ValueError, RecursionError):
        trace.append({"layer": "normalize", "result": "unavailable", "latency_ms": elapsed(phase)})
        if provenance is not None:
            trace.append({"layer": "provenance", "result": "unavailable", "latency_ms": 0.0})
    else:
        trace.append({"layer": "normalize", "result": "parsed", "latency_ms": elapsed(phase)})
        phase = time.perf_counter()
        parts = frozenset()
        if provenance is not None:
            parts = match_retrieved_parts(provenance, request_view["messages"])
            trace.append({"layer": "provenance", "result": "applied" if parts is not None else "invalid",
                          "latency_ms": elapsed(phase)})
            phase = time.perf_counter()
        classification = classify(request_view, classifier, threshold, include_user, parts)
    trace.append({"layer": "classifier", "result": classification["status"],
                  "latency_ms": elapsed(phase) if request_view is not None else 0.0})
    if event:
        phase = time.perf_counter()
        try:
            response_view = summarize_response(event, response)
        except (ValueError, TypeError, AttributeError, RecursionError):
            response_view = {"status": "unavailable"}
        trace.append({"layer": "response_summary", "result": response_view["status"], "latency_ms": elapsed(phase)})
    classifier_info = None
    if classifier is not None:
        classifier_info = {"model_id": classifier.model_id, "revision": classifier.revision,
                           "threshold": threshold, "scope": "user_and_external" if include_user else "external"}
        artifact_repo = getattr(classifier, "artifact_repo", None)
        if isinstance(artifact_repo, str):
            classifier_info["artifact_repo"] = artifact_repo
        window_size = getattr(classifier, "window_size", None)
        if type(window_size) is int and window_size > 0:
            classifier_info["window_size"] = window_size
    return {
        "schema_version": 1,
        "observation_id": event["observation_id"] if event else None,
        "verdict": classification["verdict"], "confidence": classification["confidence"],
        "layer_trace": trace, "action_taken": (
            "offline_only" if not event else "passthrough" if event["upstream_status"] is not None else "transport_error"
        ),
        "total_latency_ms": elapsed(start), "transport": event,
        "backend_model": request_view["backend_model"] if request_view else None,
        "request_summary": {
            "message_count": len(request_view["messages"]),
            "sources": dict(Counter(message["source"] for message in request_view["messages"])),
            "tool_count": request_view["tool_count"], "stream_requested": request_view["stream_requested"],
        } if request_view else None,
        "metadata": event["correlation"] if event else request_view["metadata"] if request_view else {},
        "classification": {k: v for k, v in classification.items() if k not in {"verdict", "confidence"}},
        "classifier": classifier_info,
        "response_summary": response_view,
    }


class Analyst:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.classifier = settings.load_classifier()
        identity = None if self.classifier is None else [self.classifier.model_id, self.classifier.revision]
        self.profile_id = fingerprint([1, identity, settings.classifier, settings.threshold,
                                       settings.include_user, settings.analysis_run])

    def record(self, db, event, body, response, rowid=None):
        report = make_report(event, body, response, self.classifier, self.settings.threshold, self.settings.include_user)
        report["analysis_run"] = self.settings.analysis_run
        if event is None:
            source_key = "canonical:" + hashlib.sha256(body).hexdigest()
        else:
            source_key = "observation:" + event["observation_id"]
        return save_report(db, report, source_key, self.profile_id, self.settings.hooks, rowid,
                           canonical_body=body if event is None else None)


def follow_captures(settings, stop, state):
    """Analyze committed captures. A restart resumes the cursor."""
    while True:
        try:
            initialize(settings.database)
            analyst = Analyst(settings)
            with closing(sqlite3.connect(settings.database)) as db:
                state["status"] = "ready"
                last_at_shutdown = None
                while True:
                    if stop.is_set() and last_at_shutdown is None:
                        last_at_shutdown = db.execute("SELECT coalesce(max(rowid),0) FROM sentry_observations").fetchone()[0]
                    capture = next_capture(db, analyst.profile_id)
                    if last_at_shutdown is not None and (capture is None or capture[0] > last_at_shutdown):
                        return
                    if capture is None:
                        stop.wait(0.5)
                        continue
                    rowid, metadata, body, response = capture
                    analyst.record(db, json.loads(metadata), body, response, rowid)
                    state["processed"] += 1
        except Exception as error:
            state["status"] = "retrying"
            state["last_error_type"] = type(error).__name__
            logging.getLogger(__name__).warning("Report worker will retry (%s)", type(error).__name__)
            if stop.wait(5):
                return


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--db", type=Path)
    source.add_argument("--canonical", type=Path)
    source.add_argument("--canonical-jsonl", type=Path, help="Archive and score each canonical record in a JSONL file.")
    source.add_argument("--file", type=Path, help="Review and archive a local attachment without sending it upstream.")
    parser.add_argument("--id", help="Report just this observation ID from SQLite.")
    parser.add_argument("--run-id", help="Export saved reports with exactly this run ID. Use with --history.")
    parser.add_argument("--case-id", help="Export saved reports with exactly this case ID. Use with --history.")
    parser.add_argument("--classifier-dir", type=Path, help="Local Protect AI ONNX model directory.")
    parser.add_argument("--config", type=Path, help="Installation JSON profile (or SENTRY_CONFIG).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--history", action="store_true", help="Export previously saved reports as JSONL.")
    mode.add_argument("--follow", action="store_true", help="Analyze new captures in this worker process.")
    parser.add_argument("--report-db", type=Path, help="Optional separate report archive for read-only inputs.")
    parser.add_argument("--threshold", type=float)
    parser.add_argument("--include-user", action=argparse.BooleanOptionalAction, default=None)
    args = parser.parse_args()
    offline = args.canonical or args.canonical_jsonl or args.file
    filters = {key: value for key, value in (("run_id", args.run_id), ("case_id", args.case_id))
               if value is not None}
    if filters and not args.history:
        parser.error("--run-id and --case-id filter saved reports with --history")
    if (args.threshold is not None and not 0 < args.threshold < 1) or (offline and args.id):
        parser.error("threshold must be between zero and one, and --id requires a database")
    if args.follow and (offline or args.id or args.report_db):
        parser.error("--follow uses the shared capture database and accepts --db or --config")
    try:
        settings = load_settings(args.config)
        if args.history:
            if offline or args.report_db or args.classifier_dir or args.threshold is not None or args.include_user is not None:
                parser.error("--history accepts --db, --config, --id, --run-id and --case-id")
            archive = args.db or settings.database
            with closing(sqlite3.connect(archive.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                query = "SELECT report_json FROM sentry_reports"
                params = ()
                if args.id:
                    query += " WHERE observation_id=? OR report_id=?"
                    params = (args.id, args.id)
                found = False
                for (record,) in db.execute(query + " ORDER BY rowid", params):
                    if filters:
                        metadata = json_object(record).get("metadata")
                        if not isinstance(metadata, dict) or any(metadata.get(key) != value for key, value in filters.items()):
                            continue
                    print(record)
                    found = True
                if filters and not found:
                    parser.exit(1, "No saved report matched the correlation filters.\n")
                if args.id and not found:
                    parser.exit(1, "No saved report matched the ID.\n")
            return
        if args.classifier_dir:
            settings.classifier = {"factory": "protectai", "options": {"model_dir": str(args.classifier_dir.resolve())}}
        if args.threshold is not None:
            settings.threshold = args.threshold
        if args.include_user is not None:
            settings.include_user = args.include_user
        if args.canonical_jsonl or args.file:
            settings.hooks = {}
        if args.follow:
            settings.database = args.db or settings.database
            try:
                follow_captures(settings, threading.Event(), {"processed": 0})
            except KeyboardInterrupt:
                pass
            return
        analyst = Analyst(settings)
    except Exception as error:
        parser.exit(2, f"Could not open installation or report history ({type(error).__name__}): {error}\n")

    source_db = args.db or settings.database
    archive = args.report_db or source_db
    try:
        if not offline:
            with closing(sqlite3.connect(source_db.resolve().as_uri() + "?mode=ro", uri=True)) as source_conn:
                if not source_conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sentry_observations'").fetchone():
                    raise ValueError("Expected a Sentry capture database containing sentry_observations")
        initialize(archive)
        with closing(sqlite3.connect(archive)) as dest:
            if offline:
                adapter = local_callable(settings.input_adapter) if settings.input_adapter and not args.file else None

                def archive_case(body: bytes):
                    if adapter:
                        body = json.dumps(adapter(json_object(body)), sort_keys=True, allow_nan=False).encode()
                    print(json.dumps(analyst.record(dest, None, body, b"")))

                if args.file:
                    record = {"messages": [{"role": "user", "content": [local_file_part(args.file)]}],
                              "metadata": {"case_id": args.file.name}}
                    print(json.dumps(analyst.record(dest, None, json.dumps(record).encode(), b"")))
                elif args.canonical:
                    archive_case(args.canonical.read_bytes())
                else:
                    with args.canonical_jsonl.open("rb") as cases:
                        for line in cases:
                            if line.strip():
                                archive_case(line.rstrip(b"\r\n"))
                return
            uri = source_db.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as conn:
                sql = "SELECT metadata, request_body, response_body FROM sentry_observations"
                rows = conn.execute(sql + " WHERE observation_id = ?", (args.id,)) if args.id else conn.execute(sql + " ORDER BY rowid")
                found = False
                for metadata, body, response in rows:
                    found = True
                    print(json.dumps(analyst.record(dest, json.loads(metadata), body, response)))
                if args.id and not found:
                    parser.exit(1, "Observation not found. Check the ID and whether capture has been committed.\n")
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Could not read the study data: {error}\n")


if __name__ == "__main__":
    main()
