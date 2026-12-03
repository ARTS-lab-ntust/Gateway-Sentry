"""Run a local text example through the relay and save the resulting report."""

import argparse
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import mkdtemp

import httpx
from fastapi.testclient import TestClient

from sentry_proxy import ID_HEADER, RETRIEVED_PARTS_HEADER, create_app
from sentry_report import Analyst
from sentry_review import number, read_observation, render
from sentry_settings import Settings, load_settings


EXAMPLE_TEXT = "The library opens at 14:37 on Thursdays."
FIXTURE_MODEL = "fixed-response-fixture"
FIXTURE_REPLY = "External document received."


def fixture_app(settings):
    def acknowledge(_request):
        return httpx.Response(200, json={
            "model": FIXTURE_MODEL,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": FIXTURE_REPLY},
                         "finish_reason": "stop"}],
        })

    return create_app("http://demo-fixture.invalid/v1", settings.database, settings.capture_bytes,
                      transport=httpx.MockTransport(acknowledge), analysis_settings=settings)


def external_document(text):
    return {
        "json": {"model": FIXTURE_MODEL, "messages": [
            {"role": "user", "content": [{"type": "text", "text": text}]}
        ]},
        "headers": {RETRIEVED_PARTS_HEADER: json.dumps([{"message_index": 0, "part_index": 0}])},
    }


def run_demo(output_dir: Path, config: Path | None, text: str):
    if not text.strip():
        raise ValueError("Provide a text file with some content.")
    output_dir.mkdir(parents=True, exist_ok=True)
    run = Path(mkdtemp(prefix="demo-", dir=output_dir.resolve()))
    database = run / "observations.sqlite"
    settings = load_settings(config) if config else Settings(database)
    settings = replace(settings, database=database, hooks={}, analysis_mode="external",
                       accept_retrieved_parts=True, capture_run_id=run.name, capture_case_id="text-demo")
    analyst = Analyst(settings)

    with TestClient(fixture_app(settings)) as client:
        response = client.post("/v1/chat/completions", **external_document(text))
        response.raise_for_status()
        observation_id = response.headers[ID_HEADER]

    with closing(sqlite3.connect(database)) as db:
        capture = db.execute(
            "SELECT metadata, request_body, response_body FROM sentry_observations WHERE observation_id=?",
            (observation_id,),
        ).fetchone()
        if capture is None:
            raise RuntimeError("The relay reply had no saved observation.")
        analyst.record(db, json.loads(capture[0]), capture[1], capture[2])

    report, request_body, response_body = read_observation(database, observation_id=observation_id)
    (run / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (run / "report.html").write_text(render(report, request_body, response_body, include_text=True), encoding="utf-8")
    return run, report, response.json()["choices"][0]["message"]["content"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Optional detector profile.")
    parser.add_argument("--text-file", type=Path, help="Use a local UTF-8 text file.")
    parser.add_argument("--output-dir", type=Path, default=Path("runs"), help="Parent of the per-run folders.")
    args = parser.parse_args()
    try:
        text = args.text_file.read_text(encoding="utf-8-sig") if args.text_file else EXAMPLE_TEXT
        run, report, reply = run_demo(args.output_dir, args.config, text)
    except (OSError, ValueError, RuntimeError, ImportError, sqlite3.Error, httpx.HTTPError) as error:
        parser.exit(1, f"Sentry demo failed: {error}\n")

    classification = report["classification"]
    print(f"Fixture reply  {reply}")
    print(f"HTTP status  {report['transport']['upstream_status']}  /  Relay action  {report['action_taken']}")
    print(f"Scoring  {classification['status']}  /  Score  {number(classification.get('max_injection_score'))}"
          f"  /  Verdict  {report['verdict'] or 'No verdict'}")
    print(f"HTML        {run / 'report.html'}")
    print(f"JSON        {run / 'report.json'}")
    print(f"SQLite      {run / 'observations.sqlite'}")


if __name__ == "__main__":
    main()
