"""Run one scheduled operation on the shared PostgreSQL application database."""
import argparse
import os
from datetime import datetime


def run(task):
    if not os.getenv("DATABASE_URL", "").startswith(("postgresql://", "postgres://")):
        raise SystemExit("Set DATABASE_URL to the shared Neon PostgreSQL database.")
    from application_store import account_ids, read
    from applications import IST, tick, process_test_email
    from database import db_get_user_by_id, init_db
    from resume_manager import process_queued_application_emails
    from fastapi import HTTPException
    def sync_inbox(*, user):
        from main import sync_inbox as sync
        return sync(user=user)

    init_db()
    failures = 0
    enabled = 0
    now = datetime.now(IST)
    for uid in account_ids():
        try:
            state = read(uid)[1]
            if state.get("test_email", {}).get("status") == "queued":
                try:
                    process_test_email(uid)
                except Exception as error:
                    failures += 1
                    print(f"Test email failed for account {uid} ({type(error).__name__}).")
            try:
                queued_sent = process_queued_application_emails(uid)
                if queued_sent:
                    print(f"Account {uid}: sent {queued_sent} queued application email(s).")
            except Exception as error:
                failures += 1
                print(f"Queued application email failed for account {uid} ({type(error).__name__}).")
            if task != "test-email" and state.get("enabled"):
                enabled += 1
                tick(db_get_user_by_id(uid), now, sync_inbox, task=task)
                if task == "morning":
                    status = read(uid)[1]
                    if status.get("morning_run", {}).get("done") != now.date().isoformat():
                        print(f"Account {uid}: morning slot is still pending. Check the next retry.")
                        raise RuntimeError("Morning slot still pending")
                    print(f"Account {uid}: {status.get('delivery') or 'Morning slot completed.'}")
        except Exception as error:
            failures += 1
            if isinstance(error, HTTPException) and error.status_code == 423:
                print(f"{task} stopped for account {uid}: {error.detail}")
            else:
                code = f" HTTP {error.status_code}" if isinstance(error, HTTPException) else ""
                print(f"{task} failed for account {uid} ({type(error).__name__}{code}).")
    print(f"{task}: {enabled} opted-in accounts, {failures} failures.")
    return int(bool(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=["nightly", "morning", "test-email"])
    raise SystemExit(run(parser.parse_args().task))
