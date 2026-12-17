#!/usr/bin/env python3
"""Private cutover spool. Keep the journal for audit and use one drainer."""
import argparse
from contextlib import closing
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import hmac
import json
import os
from pathlib import Path
import sqlite3
import stat
from time import time_ns

ROUTES = {"/webhook/tradingview", "/api/tradedesk/lifecycle"}
MAX_BODY = 32 * 1024


def open_journal(path):
    parent = path.parent.stat()
    if (path.is_symlink() or parent.st_mode & 0o077 or parent.st_uid != os.geteuid()
            or (path.exists() and (not path.is_file() or path.stat().st_mode & 0o077))):
        raise ValueError("Queue requires an owner-only directory and a regular database")
    connection = sqlite3.connect(path, timeout=1)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS packets (
            seq INTEGER PRIMARY KEY, route TEXT NOT NULL, event_id TEXT NOT NULL,
            arrived_ns INTEGER NOT NULL, body BLOB NOT NULL, delivered_ns INTEGER
        )
    """)
    return connection


def credential(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "r") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or info.st_uid != os.geteuid() or info.st_size > 4096):
            raise ValueError("Credential file must be private")
        key = stream.read().strip()
    if not key or any(not (32 <= ord(character) <= 126) for character in key):
        raise ValueError("Invalid webhook credential")
    return key


def handler_for(journal, secret):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(2)

        def log_message(self, *_args):
            pass

        def reply(self, status, payload):
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if self.path not in ROUTES:
                return self.reply(404, {})
            length = self.headers.get_all("Content-Length") or []
            if self.headers.get("Transfer-Encoding") or len(length) != 1 or not length[0].isdigit():
                return self.reply(400, {})
            length = int(length[0])
            if not 0 < length <= MAX_BODY:
                return self.reply(413, {})
            try:
                body = self.rfile.read(length)
                data = json.loads(body) if len(body) == length else None
            except (ValueError, OSError):
                data = None
            if not isinstance(data, dict):
                return self.reply(400, {})
            header = self.headers.get("X-EDGE2-Webhook-Secret", "").strip()
            bearer = self.headers.get("Authorization", "").strip()
            candidate = header or (bearer[7:].strip() if bearer.lower().startswith("bearer ")
                                   else str(data.get("webhook_secret") or "").strip() if self.path == "/webhook/tradingview" else "")
            if not hmac.compare_digest(candidate.encode(), secret.encode()):
                return self.reply(401, {})
            event_id = data.get("event_id")
            if not isinstance(event_id, str) or not event_id.strip():
                return self.reply(400, {})
            try:
                with closing(open_journal(journal)) as db, db:
                    order = db.execute(
                        "INSERT INTO packets(route,event_id,arrived_ns,body) VALUES(?,?,?,?)",
                        (self.path, event_id.strip(), time_ns(), body),
                    ).lastrowid
            except (sqlite3.Error, OSError):
                return self.reply(503, {"queued": False})
            # The transaction above has committed and fsynced before acknowledgment.
            return self.reply(202, {"queued": True, "sequence": order})

    return Handler


def deliver(payload, port, secret):
    _, route, event_id, body = payload
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=15)) as conn:
        conn.request("POST", route, body, {"Content-Type": "application/json",
                                         "X-EDGE2-Webhook-Secret": secret})
        result = conn.getresponse()
        data = json.loads(result.read(1024 * 1024 + 1))
    return (result.status in (200, 201) and data.get("ok") is True and data.get("event_id") == event_id
            and (route == "/api/tradedesk/lifecycle" or data.get("accepted") is True
                 or data.get("duplicate") is True))


def drain(journal, send):
    with journal.with_suffix(".drain.lock").open("a") as guard, closing(open_journal(journal)) as db:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        done = 0
        while True:
            packet = db.execute(
                "SELECT seq,route,event_id,body FROM packets WHERE delivered_ns IS NULL ORDER BY seq LIMIT 1"
            ).fetchone()
            if packet is None:
                return done
            if not send(packet):
                raise RuntimeError("Upstream has not confirmed the next packet")
            with db:
                db.execute("UPDATE packets SET delivered_ns=? WHERE seq=?", (time_ns(), packet[0]))
            done += 1


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("serve", "drain"))
    parser.add_argument("--journal", required=True, type=Path)
    parser.add_argument("--credential", required=True, type=Path)
    parser.add_argument("--port", required=True, type=int)
    args = parser.parse_args()
    try:
        secret = credential(args.credential)
        with closing(open_journal(args.journal)):
            pass
        if args.action == "serve":
            with ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(args.journal, secret)) as server:
                server.serve_forever()
        else:
            print(f"Delivered {drain(args.journal, lambda packet: deliver(packet, args.port, secret))} packet(s)")
    except (OSError, ValueError, RuntimeError, sqlite3.Error, http.client.HTTPException):
        parser.exit(2, "Spool operation failed. Preserve the journal and investigate before retrying.\n")


if __name__ == "__main__":
    main()
