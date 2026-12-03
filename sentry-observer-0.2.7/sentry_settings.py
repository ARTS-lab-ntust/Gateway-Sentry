"""Installation settings shared by the relay, analyst and notification process."""

import importlib
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path

from sentry_classifier import HorizonSmall, PIGuard, ProtectAI, WolfDefenderSmall


BUILT_IN_CLASSIFIERS = {
    "protectai": ProtectAI,
    "horizon-small": HorizonSmall,
    "piguard": PIGuard,
    "wolf-defender-small": WolfDefenderSmall,
}


def local_callable(reference: str):
    module, separator, name = reference.partition(":")
    if not separator or not module or not name:
        raise ValueError("Use an installed module:function reference")
    target = getattr(importlib.import_module(module), name)
    if not callable(target):
        raise ValueError(f"{reference} must be callable")
    return target


@dataclass
class Settings:
    database: Path
    upstream_base_url: str = "http://127.0.0.1:11434/v1"
    capture_bytes: int = 2 * 1024 * 1024
    threshold: float = 0.5
    include_user: bool = False
    classifier: dict = field(default_factory=dict)
    hooks: dict = field(default_factory=dict)
    input_adapter: str | None = None
    analysis_run: str | None = None
    accept_retrieved_parts: bool = False
    analysis_mode: str = "embedded"
    capture_run_id: str | None = None
    capture_case_id: str | None = None
    ollama_native_base_url: str | None = None

    def __post_init__(self):
        if self.analysis_mode not in ("embedded", "external"):
            raise ValueError("analysis_mode must be embedded or external")
        for name in ("capture_run_id", "capture_case_id"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not 1 <= len(value) <= 128
                                      or not value.isprintable() or value != value.strip()):
                raise ValueError(f"{name} must be 1–128 printable characters without surrounding whitespace")

    def load_classifier(self):
        if not self.classifier:
            return None
        factory = self.classifier["factory"]
        options = self.classifier.get("options", {})
        if factory in BUILT_IN_CLASSIFIERS:
            return BUILT_IN_CLASSIFIERS[factory](Path(options["model_dir"]), threads=options.get("threads"),
                                                 window_size=options.get("window_size"))
        model = local_callable(factory)(**options)
        if not (callable(getattr(model, "score", None)) and isinstance(model.model_id, str)
                and isinstance(model.revision, str)):
            raise ValueError("Classifier must implement score(text), model_id and revision")
        return model


def load_settings(path: Path | None = None) -> Settings:
    configured = path or os.environ.get("SENTRY_CONFIG")
    root = Path.cwd()
    data = {}
    if configured:
        config = Path(configured).resolve()
        root = config.parent
        data = json.loads(config.read_text(encoding="utf-8-sig"))
    database = root / data.get("database", "sentry_observations.db")
    if "SENTRY_DB" in os.environ:
        database = Path(os.environ["SENTRY_DB"])
    classifier = data.get("classifier") or {}
    if classifier.get("factory") in BUILT_IN_CLASSIFIERS:
        options = classifier["options"]
        options["model_dir"] = str((root / options["model_dir"]).resolve())
    cfg = Settings(
        database=database,
        upstream_base_url=os.environ.get("SENTRY_UPSTREAM_BASE_URL", data.get("upstream_base_url", Settings.upstream_base_url)),
        capture_bytes=int(os.environ.get("SENTRY_CAPTURE_BYTES", data.get("capture_bytes", Settings.capture_bytes))),
        threshold=data.get("threshold", 0.5), include_user=data.get("include_user", False),
        classifier=classifier, hooks=data.get("hooks", {}), input_adapter=data.get("input_adapter"),
        analysis_run=data.get("analysis_run"), accept_retrieved_parts=data.get("accept_retrieved_parts", False),
        analysis_mode=os.environ.get("SENTRY_ANALYSIS_MODE", data.get("analysis_mode", "embedded")),
        capture_run_id=os.environ.get("SENTRY_RUN_ID", data.get("capture_run_id")),
        capture_case_id=os.environ.get("SENTRY_CASE_ID", data.get("capture_case_id")),
        ollama_native_base_url=os.environ.get("SENTRY_OLLAMA_NATIVE_BASE_URL", data.get("ollama_native_base_url")),
    )
    if not math.isfinite(cfg.threshold) or not 0 < cfg.threshold < 1 or type(cfg.include_user) is not bool:
        raise ValueError("Set a threshold between 0 and 1 and a boolean include_user")
    if cfg.analysis_run is not None and not isinstance(cfg.analysis_run, str):
        raise ValueError("analysis_run must be a string")
    if type(cfg.accept_retrieved_parts) is not bool:
        raise ValueError("accept_retrieved_parts must be a boolean")
    for name, hook in cfg.hooks.items():
        if not name or not isinstance(hook.get("handler"), str) or not isinstance(hook.get("on"), list):
            raise ValueError("Each named hook requires a handler and an on array")
        if not hook["on"] or set(hook["on"]) - {"report.saved", "injection.flagged", "transport.failed"}:
            raise ValueError(f"Invalid notification topics for {name}")
    return cfg
