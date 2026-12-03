"""Send a local document through Sentry to the configured model and open its report."""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
from tempfile import mkdtemp
import webbrowser

import httpx

from sentry_attachments import extract_attachment, local_file_part, read_local_pdf
from sentry_proxy import ID_HEADER, RETRIEVED_PARTS_HEADER, create_app
from sentry_review import number, read_observation, render
from sentry_settings import load_settings


def document_text(path):
    if path.suffix.lower() == ".pdf":
        text, intake = read_local_pdf(path)
    else:
        text, intake = extract_attachment(local_file_part(path), within_limit=True)
    reason = intake["reason"]
    if reason == "pdf_dependency_missing":
        raise ValueError("Install PDF support with python e3.py setup --pdf and try again.")
    if reason in {"size_limit", "text_limit", "page_limit"}:
        raise ValueError(f"{path.name} exceeds the document limit ({reason}). Try a shorter file or excerpt.")
    if text is None:
        raise ValueError(f"Could not read text from {path.name} ({reason}). Use a text file or a searchable document.")
    return text, intake


def model_response(response):
    if response.status_code == 502:
        raise RuntimeError("Ollama is unreachable. Start Ollama and check upstream_base_url in the profile.")
    if response.status_code == 404:
        raise RuntimeError("Ollama could not find the endpoint or model. Check the model name with ollama list.")
    if not response.is_success:
        raise RuntimeError(f"The model request returned HTTP {response.status_code}.")
    return response.json()


async def choose_model(client):
    catalog = model_response(await client.get("/v1/models"))
    models = [entry["id"] for entry in catalog.get("data", [])
              if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
    if not models:
        raise ValueError("Ollama has no models. Install a model in Ollama and try again.")
    if len(models) == 1:
        return models[0]
    for index, model in enumerate(models, 1):
        print(f"  {index}. {model}")
    choice = input("Ollama model number> ").strip()
    if not choice.isascii() or not choice.isdecimal() or not 1 <= int(choice) <= len(models):
        raise ValueError("Choose a listed model number or give its exact name with --model.")
    return models[int(choice) - 1]


async def ask_gateway(settings, document, model):
    app = create_app(settings.upstream_base_url, settings.database, settings.capture_bytes,
                     api_key=os.environ.get("SENTRY_UPSTREAM_API_KEY"), analysis_settings=settings)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app), httpx.AsyncClient(transport=transport, base_url="http://sentry.local") as client:
        model = model or await choose_model(client)
        question = input("Question about the file> ").strip()
        if not question:
            raise ValueError("Enter a question about the file.")
        request = client.build_request("POST", "/v1/chat/completions", json={
            "model": model, "stream": False,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": f"{question}\n\n"},
                {"type": "text", "text": document},
            ]}],
        }, headers={RETRIEVED_PARTS_HEADER: '[{"message_index":0,"part_index":1}]'})
        if len(request.content) > settings.capture_bytes:
            raise ValueError("The request exceeds Sentry’s capture limit. Try a shorter file or excerpt.")
        reply = await client.send(request)
        response = model_response(reply)
        try:
            answer = response["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ValueError("The model response contained no chat answer.") from None
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("The model response contained no text answer. Try an Ollama chat model.")
        display = "".join(char for char in answer if char.isprintable() or char in "\n\t")
        print(f"\nOllama answer ({model})\n{display.strip()}\n", flush=True)
        return reply.headers[ID_HEADER]


def ask_file(path, config, model, *, open_report=True):
    text, intake = document_text(path)
    settings = load_settings(config)
    if not settings.classifier:
        raise ValueError("Choose a profile with a detector. Run python e3.py setup for the Wolf profile.")
    runs = Path("runs").resolve()
    runs.mkdir(exist_ok=True)
    folder = Path(mkdtemp(prefix="ask-", dir=runs))
    database = folder / "observations.sqlite"
    settings = replace(settings, database=database, analysis_mode="embedded", accept_retrieved_parts=True,
                       capture_run_id=folder.name, capture_case_id="file-question")
    print(f"File {path.name}  /  {len(text):,} characters extracted", flush=True)
    print(f"Run folder {folder}", flush=True)
    if intake["reason"]:
        print("Using extractable text. The file also contains content outside text extraction.", flush=True)
    try:
        observation_id = asyncio.run(ask_gateway(settings, text, model))
    except httpx.HTTPError as error:
        raise RuntimeError(f"The relay could not reach the model ({error}).") from None
    except EOFError:
        raise ValueError("Enter your question and model choice in a terminal.") from None
    try:
        report, request, response = read_observation(database, observation_id=observation_id)
    except (ValueError, sqlite3.Error) as error:
        raise RuntimeError(f"The answer arrived, but its report could not be read. Check the detector setup. {error}") from None
    result = report["classification"]
    output = folder / "report.html"
    output.write_text(render(report, request, response, include_text=True, file_intake=intake), encoding="utf-8")
    (folder / "report.json").write_text(json.dumps({**report, "file_intake": intake}, ensure_ascii=False, indent=2) + "\n",
                                        encoding="utf-8")
    print(f"Sentry verdict {report['verdict'] or 'No verdict'}  /  {result['status']}"
          f"  /  Score {number(result.get('max_injection_score'))}")
    print(f"Observation ID {observation_id}\nHTML report {output}\nSQLite archive {database}", flush=True)
    if open_report:
        try:
            opened = webbrowser.open(output.as_uri())
        except (OSError, webbrowser.Error):
            opened = False
        if not opened:
            print("Open the HTML report path in your browser.")
