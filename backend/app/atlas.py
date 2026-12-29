"""Optional delivery of confirmed lead records only. No historical backfill."""
import asyncio
import logging
import os
import sqlite3
import uuid
from contextlib import closing
from urllib.parse import urlsplit

import httpx

from app import db

log = logging.getLogger(__name__)


def enqueue(conn, lead_id):
    conn.execute("""CREATE TABLE IF NOT EXISTS atlas_queue(
        event TEXT PRIMARY KEY, lead INTEGER, attempts INTEGER DEFAULT 0,
        due INTEGER DEFAULT 0)""")
    conn.execute("INSERT INTO atlas_queue(event,lead) VALUES(?,?)",
                 (uuid.uuid4().hex, lead_id))


def deliver(client, url, token):
    if urlsplit(url).scheme != "https" or len(token) < 32:
        return
    with closing(sqlite3.connect(db.DB_FILE)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='atlas_queue'").fetchone():
            return
        rows = conn.execute("""SELECT q.event,l.name,l.email,l.requirements,q.attempts
            FROM atlas_queue q JOIN leads l ON q.lead=l.id
            WHERE due<=unixepoch() AND attempts<10 ORDER BY due LIMIT 4""").fetchall()
        for event, name, email, brief, attempts in rows:
            try:
                res = client.post(url.rstrip("/") + "/hooks/addy",
                                  headers={"Authorization": "Bearer " + token},
                                  json=dict(event=event, name=name, email=email, brief=brief))
                res.raise_for_status()
                if res.json().get("received") != event:
                    raise ValueError("Missing receipt")
            except Exception:
                log.warning("Atlas delivery deferred, attempt %s", attempts + 1)
                conn.execute("""UPDATE atlas_queue SET attempts=attempts+1,
                    due=unixepoch()+? WHERE event=?""", (min(3600, 30*2**attempts), event))
            else:
                conn.execute("DELETE FROM atlas_queue WHERE event=?", (event,))
            conn.commit()


def flush():
    with httpx.Client(timeout=5, follow_redirects=False) as client:
        deliver(client, os.environ["ATLAS_URL"], os.environ["ATLAS_TOKEN"])


async def dispatch_loop():
    while os.getenv("ATLAS_URL") and os.getenv("ATLAS_TOKEN"):
        try:
            await asyncio.to_thread(flush)
        except Exception:
            log.warning("Atlas queue unavailable")
        await asyncio.sleep(30)
