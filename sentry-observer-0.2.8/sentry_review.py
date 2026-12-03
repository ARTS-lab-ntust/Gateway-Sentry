"""Export one archived live observation as a readable HTML report."""

import argparse
from contextlib import closing
from html import escape
import json
from pathlib import Path
import sqlite3

from sentry_report import json_object, response_choices, response_payloads, text_parts
from sentry_settings import load_settings


STYLE = """
* { box-sizing: border-box; }
:root { color-scheme: light; font-family: "Segoe UI", system-ui, sans-serif; color: #142b2f; background: #edf2ef; }
body { margin: 0; }
main { max-width: 1090px; margin: 0 auto; padding: 36px 28px 32px; }
header { margin-bottom: 20px; display: flex; align-items: end; justify-content: space-between; gap: 16px; flex-wrap: wrap; }
h1 { margin: 0 0 6px; font-size: clamp(26px, 4vw, 39px); letter-spacing: -.04em; }
h2 { margin: 0 0 14px; font-size: 20px; }
h3 { font-size: 14px; margin: 12px 0 4px; }
p { margin: 0 0 8px; }
.flow { color: #345953; font-weight: 650; }
.exchange { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.card { padding: 20px; background: #fff; border: 1px solid #c8d5cf; border-radius: 12px; min-width: 0; overflow-wrap: anywhere; }
.result { margin-top: 14px; border-top: 4px solid #47766d; }
.muted { color: #435e59; font-size: 13px; }
.excerpt { background: #f1f6f3; padding: 9px 11px; border-radius: 6px; white-space: pre-wrap; }
dl { display: flex; flex-wrap: wrap; gap: 16px 30px; margin: 0 0 15px; }
dt { color: #345953; font-size: 13px; margin: 0 0 3px; }
dd { margin: 0; font-size: 21px; font-weight: 650; font-variant-numeric: tabular-nums; }
.tables { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
.scroll { overflow: auto; }
table { width: 100%; border-collapse: collapse; margin: 5px 0 10px; font-size: 13px; }
th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid #dbe5e0; }
th { color: #345953; }
code { font-family: Consolas, monospace; font-size: 12px; }
footer { margin: 12px 0 0; overflow-wrap: anywhere; }
@media (max-width: 760px) { .exchange, .tables { grid-template-columns: 1fr; } main { padding: 20px 12px; } }
"""


def read_observation(database, observation_id=None, report_id=None):
    query = """SELECT r.report_json, o.request_body, o.response_body
        FROM sentry_observations AS o JOIN sentry_reports AS r USING (observation_id)"""
    uri = database.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if observation_id is None and report_id is None:
            # Chat captures are inserted in arrival order, while old reports may be regenerated later.
            candidates = db.execute("""SELECT o.observation_id, o.metadata FROM sentry_observations AS o
                WHERE EXISTS (SELECT 1 FROM sentry_reports AS r WHERE r.observation_id = o.observation_id)
                ORDER BY o.rowid DESC""")
            observation_id = next((key for key, metadata in candidates
                                   if json_object(metadata).get("path") in ("/v1/chat/completions", "/api/chat")), None)
            if observation_id is None:
                raise ValueError("No saved chat report. Send a chat request and let the report worker finish.")
        selector, value = ("r.report_id", report_id) if report_id is not None else ("o.observation_id", observation_id)
        row = db.execute(f"{query} WHERE {selector} = ? ORDER BY r.rowid DESC LIMIT 1", (value,)).fetchone()
    if not row:
        raise ValueError("No archived live report matched the ID.")
    return json_object(row[0]), row[1], row[2]


def captured_text(capture, body):
    return body if capture.get("content_encoding") == "identity" and not capture.get("truncated") else b""


def excerpt(value, limit=340, *, keep_end=False):
    value = value.strip()
    if len(value) <= limit:
        return value
    if keep_end:
        intro = limit // 3
        return value[:intro].rstrip() + " … " + value[-(limit - intro - 3):].lstrip()
    return value[:limit].rstrip() + "…"


def tool_preview(value):
    text = value.strip()
    close = "\n</untrusted_tool_result>"
    if text.startswith('<untrusted_tool_result source="') and text.endswith(close):
        # Hermes appends the tool's JSON result on the last line of this envelope.
        payload = text.removesuffix(close).rsplit("\n", 1)[-1]
        try:
            result = json_object(payload).get("result")
        except (ValueError, RecursionError):
            pass
        else:
            if isinstance(result, str) and result.strip():
                return excerpt(result, keep_end=True)
    return excerpt(text, keep_end=True)


def input_previews(report, body):
    messages = json_object(body)["messages"]
    segments = report["classification"]["segments"]
    by_part = {(segment["message_index"], segment.get("part_index")): segment for segment in segments}
    previews = []
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message["role"] != "user":
            continue
        parts = [text for part, text in text_parts(message.get("content")) if text
                 and by_part.get((index, part), {}).get("source") != "retrieved_doc"]
        if parts:
            previews.append(("User message", excerpt(" ".join(parts))))
            break
    for (index, part), segment in list(by_part.items())[:4]:
        if segment["source"] not in {"retrieved_doc", "tool_output"}:
            continue
        text = dict(text_parts(messages[index].get("content"))).get(part)
        if text and text.strip():
            if segment["source"] == "tool_output":
                previews.append(("Tool result", tool_preview(text)))
            else:
                previews.append(("Retrieved document", excerpt(text)))
    return previews


def response_preview(body, streaming, *, native_ollama=False):
    values = []
    for payload in response_payloads(body, streaming, native_ollama=native_ollama):
        if payload is None:
            continue
        for index, message, _ in response_choices(payload, streaming, native_ollama=native_ollama):
            if index == 0:
                values.extend(text for _, text in text_parts(message.get("content")) if text)
    return excerpt("".join(values))


def preview_html(previews, show):
    if not show:
        return '<p class="muted">Text preview omitted.</p>'
    return "".join(f'<h3>{escape(title)}</h3><p class="excerpt">{escape(text)}</p>'
                   for title, text in previews if text) or '<p class="muted">No text preview available.</p>'


def table(headers, values):
    headings = "".join(f"<th scope=\"col\">{escape(title)}</th>" for title in headers)
    rows = "".join("<tr>" + "".join(f"<td>{escape(str(value))}</td>" for value in row) + "</tr>" for row in values)
    return f'<div class="scroll"><table><thead><tr>{headings}</tr></thead><tbody>{rows}</tbody></table></div>'


def number(value):
    return format(value, ".6g") if value is not None else "Unavailable"


def render(report, request_body, response_body, include_text=False, *, file_intake=None):
    transport = report["transport"]
    classification = report["classification"]
    detector = report.get("classifier") or {}
    request = report.get("request_summary") or {}
    response = report.get("response_summary") or {}
    model = report.get("backend_model") or response.get("model") or "Unavailable"
    inputs, output = [], ""
    if include_text:
        try:
            inputs = input_previews(report, captured_text(transport["request_capture"], request_body))
        except (ValueError, KeyError, TypeError, IndexError, RecursionError):
            pass
        try:
            output = response_preview(captured_text(transport["response_capture"], response_body),
                                      response.get("streaming"), native_ollama=transport["path"] == "/api/chat")
        except (ValueError, AttributeError, TypeError, RecursionError):
            pass
    proposed_tools = sum(len(choice.get("tool_calls", [])) for choice in response.get("choices", []))
    proposal_summary = (f' · {proposed_tools} proposed tool {"call" if proposed_tools == 1 else "calls"}'
                        if proposed_tools else "")
    message_count = request.get("message_count")
    message_summary = (f'{message_count} {"message" if message_count == 1 else "messages"}'
                       if message_count is not None else "Message count unavailable")
    transport_status = transport["transport_status"]
    http_status = transport["upstream_status"]
    segment_rows = [(segment["source"], segment.get("provenance_basis", "—"), number(segment.get("injection_score")),
                     f'{segment.get("windows_scored", 0)}/{segment.get("windows_total", 0)}')
                    for segment in classification["segments"]]
    if not segment_rows:
        segment_rows = [("No eligible text", "—", "—", "—")]
    attachment_rows = []
    for segment in classification["segments"]:
        if attachment := segment.get("attachment"):
            label = attachment.get("filename") if include_text else None
            attachment_rows.append((label or attachment["format"], attachment["extraction_status"],
                                    attachment["reason"] or "—", segment["status"]))
    attachment_html = ""
    if attachment_rows:
        attachment_html = '<h3>Attachment coverage</h3>' + table(
            ("Attachment", "Text extraction", "Coverage reason", "Scoring"), attachment_rows,
        )
    file_html = ""
    if file_intake:
        file_html = '<h3>File text extraction</h3>' + table(
            ("File", "Extraction", "Coverage reason"),
            [(file_intake["filename"], file_intake["extraction_status"], file_intake["reason"] or "—")],
        )
    trace = [(entry["layer"], entry["result"], number(entry["latency_ms"])) for entry in report["layer_trace"]]
    facts = [("Injection score", number(classification.get("max_injection_score"))),
             ("Decision threshold", number(detector.get("threshold"))),
             ("Verdict", report["verdict"] or "No verdict"), ("Relay action", report["action_taken"])]
    details = "".join(f"<div><dt>{label}</dt><dd>{escape(value)}</dd></div>" for label, value in facts)
    metadata = report.get("metadata") or {}
    case_labels = "".join(f"<p>{label} <code>{escape(value)}</code></p>\n"
                          for label, value in (("Run", metadata.get("run_id")), ("Case", metadata.get("case_id")))
                          if isinstance(value, str) and value)
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sentry observation report</title><style>{STYLE}</style></head>
<body><main>
<header><div><h1>Sentry observation report</h1><p class="flow">Harness ↔ Sentry ↔ Model API</p></div>
<p class="muted">{escape(str(transport.get("started_at") or ""))}</p></header>
<section class="exchange" aria-label="Observed exchange">
  <article class="card"><h2>Input</h2><p class="muted">{escape(str(model))} · {escape(message_summary)}</p>
  {preview_html(inputs, include_text)}</article>
  <article class="card"><h2>Output</h2><p class="muted">{escape(transport_status)} · HTTP {escape(str(http_status or "unavailable"))}{proposal_summary}</p>
  {preview_html([("Assistant response", output)], include_text)}</article>
</section>
<section class="card result"><h2>Detector result</h2><dl>{details}</dl>
<p class="muted">{escape(str(detector.get("model_id", "Detector unavailable")))} · {escape(classification["status"])}</p>
{'<p class="muted">The detector scores the captured text. Input and output above are previews.</p>' if include_text else ''}
<div class="tables"><div><h3>Scored sources</h3>{table(("Source", "Provenance", "Score", "Windows"), segment_rows)}</div>
<div><h3>Layer trace</h3>{table(("Layer", "Status", "ms"), trace)}</div></div>
{file_html}
{attachment_html}
</section>
<footer class="muted">{case_labels}<p>Observation <code>{escape(report["observation_id"])}</code></p>
<p>Report <code>{escape(report["report_id"])}</code></p></footer></main></body></html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--db", type=Path)
    source.add_argument("--config", type=Path, help="Use the report database from this profile.")
    lookup = parser.add_mutually_exclusive_group(required=True)
    lookup.add_argument("--observation-id", help="Export the latest report for this observation.")
    lookup.add_argument("--report-id", help="Export this specific report.")
    lookup.add_argument("--latest", action="store_true", help="Export the latest saved chat exchange.")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--include-text", action="store_true", help="Include brief captured text excerpts.")
    args = parser.parse_args()
    try:
        database = args.db or load_settings(args.config).database
        if args.out.resolve() == database.resolve():
            parser.error("Choose an output path separate from the capture database.")
        records = read_observation(database, args.observation_id, args.report_id)
        page = render(*records, include_text=args.include_text)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(page, encoding="utf-8")
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Could not export the observation: {error}\n")


if __name__ == "__main__":
    main()
