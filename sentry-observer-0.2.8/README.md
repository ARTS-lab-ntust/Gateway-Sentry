# Sentry Observer Gateway

Sentry sits between your agent and its model API. It forwards the chat request and reply and scores eligible external text from a saved copy. The report gives the detector verdict, score, threshold, and coverage for the same exchange.

## 1. Install and check

You need **64-bit Python 3.10 or newer**, `pip` and `venv`, a writable folder, and network access to your Python package index and Hugging Face for setup. Allow about 142 MB for the Wolf model and tokenizer, plus space for Python packages and reports.

Extract the ZIP and open a terminal in the folder that contains `e3.py`. Run this command. On systems where Python 3 is called `python3`, use `python3` in the examples.

```sh
python e3.py setup
```

Setup creates a local `.venv`, installs the dependencies, downloads the pinned Wolf Defender Small CPU model, and runs a demo. The demo uses a bundled reply fixture, so you can finish setup before connecting Ollama or another model service. Expect HTTP `200`, `passthrough`, and a `benign` verdict. Open the printed `report.html` in your browser. The same folder contains `report.json` and `observations.sqlite`.

## Ask Ollama about your own file

Start Ollama with a chat model installed. From this folder, run the command below and type your question when prompted.

```sh
python e3.py ask "C:/path/to/my-document.txt"
```

If Ollama has several models, select one from the list or add `--model` followed by its exact name. The command uses Sentry’s relay and report worker for this exchange, prints Ollama’s answer and the detector result, then opens the matching HTML report. Each run stores `report.html`, `report.json`, and `observations.sqlite` in a separate `runs/ask-*` folder. Use `--no-open` to print the path without launching a browser.

The command accepts text documents such as `.txt`, `.md`, `.csv`, and `.json`, plus `.docx`. Run `python e3.py setup --pdf` for searchable PDFs. For scans and images, use an OCR text export as the input. The report shows the extraction status separately from the score for the extracted text.

## 2. Connect your agent

1. Start the model service and make sure it serves the model your agent uses. The default profile points to local Ollama at `http://127.0.0.1:11434/v1`. For another OpenAI-compatible Chat Completions backend, copy [`examples/company-pilot.json`](examples/company-pilot.json) in the same folder, edit `upstream_base_url` in the copy, and pass the copy with `--config examples/your-profile.json`. For a backend that requires a key, set `SENTRY_UPSTREAM_API_KEY` in the gateway terminal’s environment.
2. Start Sentry in that terminal and leave it running. This starts the report worker as part of the gateway.

   ```sh
   python e3.py start
   ```

3. Change the agent’s model base URL to `http://127.0.0.1:8010/v1`. Keep the original model name. Ask the agent a question that reads a test document or calls a read-only tool. The default listener serves clients on the same machine.

For an agent using Ollama’s native chat API, set `ollama_native_base_url` in the profile to the Ollama root, such as `http://127.0.0.1:11434`, and use `http://127.0.0.1:8010` as the agent endpoint. Sentry serves native chat and model discovery on that URL. [Ollama API documentation](https://docs.ollama.com/api/chat)

## 3. See the result

In a second terminal, run this command from the same folder and open `runs/latest.html`.

```sh
python e3.py report
```

The gateway saves reports automatically in `sentry_observations.db`. To review a specific exchange, add `--observation-id` with the response’s `X-Sentry-Observation-ID`. To include input and reply excerpts, add `--include-text`. Use the same `--config` for `start` and `report` when using a custom profile.

By default, Wolf scores text from tool outputs and content the application marks as retrieved. A plain user message can pass through with `no_eligible_text`. The report shows which segments were scored. Keep the capture database and text previews in an access-controlled folder if they contain company data.

## Optional setup

| Need | Command or setting |
| --- | --- |
| Test forwarding and report storage without the detector | `python e3.py setup --relay-only`, then `python e3.py start --config examples/relay-only.json`. The detector status is `not_configured`. |
| Enable extraction for supported searchable PDF attachments | `python e3.py setup --pdf`. PDFs need an extractable text layer. An agent can also supply extracted document text as a tool result. |
| Try a UTF-8 text file with the local demo | `python e3.py demo --text-file your-document.txt` |
| Choose a different local gateway port | `python e3.py start --port 8020`. Use that port in your agent’s base URL. |
| Check an empty report or a startup problem | Visit `http://127.0.0.1:8010/health` and check that `analysis.status` is `ready`. If the worker has just started, wait briefly and retry `report`. A `502` from the gateway usually means the model API is unreachable. |

For deployments that already manage a separate report worker, set `analysis_mode` to `external` and run `sentry-report --follow` with the same profile and database. The installed CLI tools are in `.venv/Scripts` on Windows or `.venv/bin` on macOS and Linux. [Report schema](contracts/observer-v1.schema.json) · [Model and dependency terms](THIRD_PARTY.md)
