"""Install and run the standalone Sentry gateway from this folder."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
from venv import EnvBuilder


ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".venv"
BIN = ENV / ("Scripts" if os.name == "nt" else "bin")
PILOT = "examples/company-pilot.json"
RELAY_ONLY = "examples/relay-only.json"


def executable(name):
    return BIN / (name + ".exe" if os.name == "nt" else name)


def run(name, *args):
    program = executable(name)
    if not program.is_file():
        raise SystemExit(f"Missing {name}. Run python e3.py setup from the extracted folder.")
    subprocess.run([str(program), *args], cwd=ROOT, check=True)


def setup(args):
    if not executable("python").is_file():
        EnvBuilder(with_pip=True).create(ENV)
    extras = []
    if not args.relay_only:
        extras.append("classifier")
    if args.pdf:
        extras.append("pdf")
    package = f".[{','.join(extras)}]" if extras else "."
    libraries = [package] if args.relay_only else [package, "huggingface_hub"]
    run("python", "-m", "pip", "--disable-pip-version-check", "install", *libraries)

    profile = RELAY_ONLY if args.relay_only else PILOT
    if not args.relay_only:
        from sentry_classifier import WolfDefenderSmall
        from sentry_settings import load_settings

        model_dir = load_settings(ROOT / profile).classifier["options"]["model_dir"]
        revision, _, _ = WolfDefenderSmall.revision.partition(":")
        run("hf", "download", WolfDefenderSmall.model_id, "tokenizer.json",
            WolfDefenderSmall.published_model_path, "LICENSE", "--revision", revision,
            "--local-dir", model_dir)

    run("sentry-demo", "--config", profile)
    suffix = f" --config {RELAY_ONLY}" if args.relay_only else ""
    print(f"\nStart the gateway with python e3.py start{suffix}", flush=True)


def main():
    if sys.version_info < (3, 10):
        raise SystemExit("Python 3.10 or newer is required.")
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("setup", help="Install locally and run the first demo.")
    install.add_argument("--relay-only", action="store_true", help="Install without the Wolf detector.")
    install.add_argument("--pdf", action="store_true", help="Install the searchable PDF text reader.")
    ask = commands.add_parser("ask", help="Ask Ollama about a file and open the matching Sentry report.")
    ask.add_argument("file", type=Path, help="Text, Word, or searchable PDF file.")
    ask.add_argument("--model", help="Ollama model name. Choose from the local models if omitted.")
    ask.add_argument("--config", default=PILOT, help="Settings file relative to this folder.")
    ask.add_argument("--no-open", action="store_true", help="Save the HTML report without opening a browser.")
    for name, help_text in (("start", "Start the gateway and report worker."),
                            ("demo", "Run the local demo with an optional text file."),
                            ("report", "Export the latest chat report as HTML.")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--config", default=PILOT, help="Settings file relative to this folder.")
        if name == "start":
            command.add_argument("--port", type=int, default=8010)
        elif name == "demo":
            command.add_argument("--text-file", help="UTF-8 document to use in the local demo.")
        else:
            command.add_argument("--observation-id", help="Review a specific exchange.")
            command.add_argument("--out", default="runs/latest.html")
            command.add_argument("--include-text", action="store_true", help="Include excerpts of captured input and reply.")
    args = parser.parse_args()
    try:
        if args.command == "setup":
            setup(args)
        elif args.command == "ask":
            if Path(sys.prefix).resolve() != ENV.resolve():
                model = ["--model", args.model] if args.model is not None else []
                browser = ["--no-open"] if args.no_open else []
                run("python", str(ROOT / "e3.py"), "ask", str(args.file.resolve()),
                    "--config", args.config, *model, *browser)
            else:
                from sentry_ask import ask_file

                ask_file(args.file, ROOT / args.config, args.model, open_report=not args.no_open)
        elif args.command == "start":
            run("sentry-relay", "--config", args.config, "--port", str(args.port))
        elif args.command == "demo":
            document = ["--text-file", args.text_file] if args.text_file else []
            run("sentry-demo", "--config", args.config, *document)
        else:
            selection = ["--observation-id", args.observation_id] if args.observation_id else ["--latest"]
            preview = ["--include-text"] if args.include_text else []
            run("sentry-review", "--config", args.config, *selection, "--out", args.out, *preview)
            print(f"Report saved to {(ROOT / args.out).resolve()}")
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode) from None
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(f"Sentry could not {args.command}: {error}") from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
