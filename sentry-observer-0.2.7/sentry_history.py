"""Append-only capture and report history. Notifications commit with their report."""

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def fingerprint(value) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS sentry_observations (
                observation_id TEXT PRIMARY KEY, metadata TEXT NOT NULL,
                request_body BLOB NOT NULL, response_body BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sentry_reports (
                report_id TEXT PRIMARY KEY, observation_id TEXT, profile_id TEXT NOT NULL,
                created_at TEXT NOT NULL, report_json TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS reports_by_observation ON sentry_reports(observation_id);
            CREATE TABLE IF NOT EXISTS sentry_case_inputs (
                report_id TEXT PRIMARY KEY REFERENCES sentry_reports(report_id),
                canonical_body BLOB NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sentry_analysis_cursor (
                profile_id TEXT PRIMARY KEY, last_rowid INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sentry_deliveries (
                report_id TEXT NOT NULL REFERENCES sentry_reports(report_id), hook TEXT NOT NULL,
                event_json TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                available_at REAL NOT NULL DEFAULT 0, lease TEXT, delivered_at TEXT, last_error TEXT,
                PRIMARY KEY(report_id, hook)
            );
            CREATE INDEX IF NOT EXISTS deliveries_due ON sentry_deliveries(hook, available_at)
                WHERE delivered_at IS NULL;
        """)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def next_capture(db: sqlite3.Connection, profile_id: str):
    return db.execute("""SELECT rowid, metadata, request_body, response_body FROM sentry_observations
        WHERE rowid > COALESCE((SELECT last_rowid FROM sentry_analysis_cursor WHERE profile_id=?), 0)
        ORDER BY rowid LIMIT 1""", (profile_id,)).fetchone()


def save_report(db, report, source_key, profile_id, hooks, rowid=None, *, canonical_body=None):
    report_id = fingerprint([source_key, profile_id])
    created = utc_now()
    report = {**report, "report_id": report_id, "profile_id": profile_id}
    with db:
        inserted = db.execute("""INSERT INTO sentry_reports VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(report_id) DO NOTHING""", (report_id, report["observation_id"], profile_id, created,
                                                  json.dumps(report, allow_nan=False))).rowcount
        if inserted:
            transport = report["transport"] or {}
            topics = ["report.saved"]
            if report["verdict"] == "malicious":
                topics.append("injection.flagged")
            if transport and (transport["transport_status"] != "complete" or (transport["upstream_status"] or 0) >= 400):
                topics.append("transport.failed")
            event = {"schema_version": 1, "report_id": report_id, "observation_id": report["observation_id"],
                     "created_at": created, "topics": topics, "verdict": report["verdict"],
                     "confidence": report["confidence"]}
            for name, hook in hooks.items():
                if set(topics).intersection(hook["on"]):
                    db.execute("INSERT INTO sentry_deliveries (report_id,hook,event_json) VALUES (?,?,?)",
                               (report_id, name, json.dumps(event)))
        else:
            report = json.loads(db.execute("SELECT report_json FROM sentry_reports WHERE report_id=?",
                                           (report_id,)).fetchone()[0])
        if canonical_body is not None:
            db.execute("""INSERT INTO sentry_case_inputs (report_id, canonical_body) VALUES (?,?)
                ON CONFLICT(report_id) DO NOTHING""", (report_id, canonical_body))
        if rowid is not None:
            db.execute("""INSERT INTO sentry_analysis_cursor VALUES (?, ?) ON CONFLICT(profile_id)
                DO UPDATE SET last_rowid=max(last_rowid,excluded.last_rowid)""", (profile_id, rowid))
    return report
