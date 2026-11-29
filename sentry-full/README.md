# Sentry full

This edition is for code review. It contains the relay, report worker, classifier adapters, optional local notification hooks, and a standalone HTML report exporter.

The relay passes the agent's request to an OpenAI-compatible model and returns the
upstream response. It saves a copy of the exchange in SQLite. A separate worker
reads captures, normalizes request messages, scores eligible text when a
classifier is configured, summarizes the upstream response, and saves reports.
The worker operates on a stored copy of the exchange.

## Start the two processes

Use Python 3.10 or later and a reachable OpenAI-compatible model API. Run the
following PowerShell commands from this folder. Use the same Python environment
in both terminals.

~~~powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
~~~

The default profile points to Ollama at http://127.0.0.1:11434/v1. To use another
provider, set its base URL in examples/observer.json and supply a provider token
through SENTRY_UPSTREAM_API_KEY in the relay terminal if required. Keep the
agent's model identifier set to one that the upstream serves.

In terminal 1, start the relay.

~~~powershell
$env:SENTRY_CONFIG = (Resolve-Path examples/observer.json).Path
.\.venv\Scripts\python.exe -m uvicorn sentry_proxy:app --host 127.0.0.1 --port 8010
~~~

In terminal 2, start the report worker using the same profile and database.

~~~powershell
.\.venv\Scripts\python.exe -m sentry_report --config examples/observer.json --follow
~~~

## Try one benign request and retrieve its report

Set the agent's OpenAI-compatible base URL to http://127.0.0.1:8010/v1. To check the
relay independently, use PowerShell in a third terminal. Set the model ID to an
installed model. The command generates a run ID to separate repeated demos.

~~~powershell
$model = 'llama3.1-8b-64k:latest'
$run = "review-$([Guid]::NewGuid().ToString('N'))"
$payload = @{
    model = $model
    messages = @(@{ role = 'user'; content = 'What is 7 + 5? Reply with only the number.' })
    stream = $false
} | ConvertTo-Json -Depth 6
$request = @{
    Method = 'Post'
    Uri = 'http://127.0.0.1:8010/v1/chat/completions'
    Headers = @{ 'X-Sentry-Run-Id' = $run; 'X-Sentry-Case-Id' = 'arithmetic' }
    ContentType = 'application/json'
    Body = $payload
}
$response = Invoke-WebRequest -UseBasicParsing @request
$response.Content
$id = $response.Headers['X-Sentry-Observation-Id']
$id
~~~

The worker archives the report after the response finishes. Use the observation
ID to retrieve the exact record, or use the run and case IDs to find all
matching records after they appear.

~~~powershell
.\.venv\Scripts\python.exe -m sentry_report --config examples/observer.json --history --id $id
.\.venv\Scripts\python.exe -m sentry_report --config examples/observer.json --history --run-id $run --case-id arithmetic
~~~

The report includes request and response summaries, correlation IDs, layer
results and timings, and classifier status. The schema is in
contracts/observer-v1.schema.json. The profile saves raw captured exchange bodies
and report JSON in sentry_observations.db, so keep the archive private.

## Enable the optional detector

~~~powershell
.\.venv\Scripts\python.exe -m pip install ".[classifier]"
~~~

Supply the pinned Wolf Defender Small x86 ONNX model and tokenizer as model.onnx
and tokenizer.json under .sentry-model/wolf-small-x86. The artifact revision
and checksums are in WolfDefenderSmall in sentry_classifier.py. Use
examples/wolf-observer.json in both terminals and restart the relay and worker.
Its threshold is 0.5. The profile scores eligible external text from tool
results or annotated retrieved document parts. A plain arithmetic request
contains no eligible external text. The base profile demonstrates capture and
reporting with a null verdict and a classifier status of not_configured.

## Show the report or run the notification hook

Export an HTML view of a saved report and open the file in a browser.

~~~powershell
.\.venv\Scripts\python.exe -m sentry_review --db ./sentry_observations.db --observation-id $id --out ./report.html
~~~

The profile queues injection.flagged and transport.failed events for the local
console alarm. Start the optional notification worker with the same profile
as the report worker.

~~~powershell
.\.venv\Scripts\python.exe -m sentry_hooks --config examples/observer.json --follow
~~~

Replace the configured module:function handler with an installed local callback
to connect it to your own notification system. The report.saved event can also
be added to the topics in the profile.

## Run the basic tests

~~~powershell
.\.venv\Scripts\python.exe -m unittest test_sentry
~~~

The tests use a mocked upstream and a test classifier.
