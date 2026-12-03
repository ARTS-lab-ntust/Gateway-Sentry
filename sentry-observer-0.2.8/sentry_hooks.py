"""Deliver committed local events to installation-owned notification handlers."""

import argparse
import json
import sqlite3
import sys
import time
import uuid
from contextlib import closing
from pathlib import Path

from sentry_history import initialize, utc_now
from sentry_settings import load_settings, local_callable


def console_alarm(event: dict) -> None:
    print(json.dumps(event, allow_nan=False), flush=True)


def deliver_one(db: sqlite3.Connection, hook: str, handler: str) -> str:
    """Claim one due delivery, then run the callback outside the database transaction."""
    token = uuid.uuid4().hex
    now = time.time()
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT report_id,event_json,attempts FROM sentry_deliveries
            WHERE hook=? AND delivered_at IS NULL AND available_at<=?
            ORDER BY available_at,rowid LIMIT 1""", (hook, now)).fetchone()
        if row is None:
            return "empty"
        report_id, payload, attempts = row
        db.execute("""UPDATE sentry_deliveries SET lease=?,available_at=?,attempts=attempts+1
            WHERE report_id=? AND hook=?""", (token, now + 300, report_id, hook))
    try:
        local_callable(handler)(json.loads(payload))
    except Exception as error:
        delay = min(300, 2 ** min(attempts + 1, 9))
        with db:
            db.execute("""UPDATE sentry_deliveries SET lease=NULL,available_at=?,last_error=?
                WHERE report_id=? AND hook=? AND lease=?""",
                       (time.time() + delay, type(error).__name__, report_id, hook, token))
        print(f"Notification {hook} for {report_id} will retry ({type(error).__name__})", file=sys.stderr)
        return "failed"
    with db:
        db.execute("""UPDATE sentry_deliveries SET lease=NULL,delivered_at=?,last_error=NULL
            WHERE report_id=? AND hook=? AND lease=?""", (utc_now(), report_id, hook, token))
    return "delivered"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--follow", action="store_true", help="Continue polling for new and retried deliveries.")
    args = parser.parse_args()
    settings = load_settings(args.config)
    if not settings.hooks:
        parser.exit(0, "No notification hooks are configured.\n")
    initialize(settings.database)
    failed = False
    with closing(sqlite3.connect(settings.database)) as db:
        while True:
            results = [deliver_one(db, name, hook["handler"]) for name, hook in settings.hooks.items()]
            failed |= "failed" in results
            if all(result == "empty" for result in results):
                if not args.follow:
                    break
                time.sleep(1)
    if failed:
        parser.exit(1)


if __name__ == "__main__":
    main()
