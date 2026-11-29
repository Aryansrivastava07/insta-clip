"""Run one scheduled operation on the shared PostgreSQL application database."""
import argparse
import os
from datetime import datetime


def run(task):
    if not os.getenv("DATABASE_URL", "").startswith(("postgresql://", "postgres://")):
        raise SystemExit("Set DATABASE_URL to the shared Neon PostgreSQL database.")
    from application_store import account_ids, read
    from applications import IST, tick
    from database import db_get_user_by_id
    from main import sync_inbox

    failures = 0
    enabled = 0
    now = datetime.now(IST)
    for uid in account_ids():
        try:
            if read(uid)[1].get("enabled"):
                enabled += 1
                tick(db_get_user_by_id(uid), now, sync_inbox, task=task)
        except Exception as error:
            failures += 1
            print(f"{task} failed for account {uid} ({type(error).__name__}).")
    print(f"{task}: {enabled} opted-in accounts, {failures} failures.")
    return int(bool(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=["nightly", "morning"])
    raise SystemExit(run(parser.parse_args().task))
