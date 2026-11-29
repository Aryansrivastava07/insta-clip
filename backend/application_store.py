"""Per-account application state with optimistic updates shared by API and worker."""
import json
from contextlib import closing
import database as db


def read(user_id):
    if db.USE_PRISMA:
        row = db.get_prisma().jobworkspace.find_unique(where={"user_id": user_id})
        return (row.revision, json.loads(row.content)) if row else (-1, {})
    with closing(db.get_sqlite_conn()) as conn:
        row = conn.execute("SELECT revision, content FROM job_workspaces WHERE user_id=?", (user_id,)).fetchone()
    return (row[0], json.loads(row[1])) if row else (-1, {})


def modify(user_id, change):
    """Callbacks may run again on conflict and must have no external side effects."""
    for _ in range(15):
        revision, state = read(user_id)
        before = json.dumps(state)
        result = change(state)
        content = json.dumps(state)
        if content == before:
            return result
        if db.USE_PRISMA:
            client = db.get_prisma()
            if revision < 0:
                count = client.execute_raw(
                    "INSERT INTO job_workspaces (user_id,revision,content) VALUES ($1,0,$2) ON CONFLICT DO NOTHING",
                    user_id, content)
            else:
                count = client.jobworkspace.update_many(where={"user_id": user_id, "revision": revision},
                                                        data={"content": content, "revision": revision + 1})
        else:
            with closing(db.get_sqlite_conn()) as conn, conn:
                if revision < 0:
                    count = conn.execute("INSERT OR IGNORE INTO job_workspaces VALUES (?,0,?)",
                                         (user_id, content)).rowcount
                else:
                    count = conn.execute("UPDATE job_workspaces SET revision=revision+1,content=? WHERE user_id=? AND revision=?",
                                         (content, user_id, revision)).rowcount
        if count:
            return result
    raise RuntimeError("The queue is busy. Try again.")


def account_ids():
    if db.USE_PRISMA:
        return [r["id"] for r in db.get_prisma().query_raw("SELECT id FROM users")]
    with closing(db.get_sqlite_conn()) as conn:
        return [r[0] for r in conn.execute("SELECT id FROM users")]
