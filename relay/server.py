#!/usr/bin/env python3
"""Browser relay for InfoFer lookups. Standard library only.

InfoFer only answers its itinerary search after a Cloudflare Turnstile check
that runs in the visitor's browser. This server sits next to an ordinary
Chrome; the extension in relay/extension asks it for work, opens the train's
page in a normal tab, and posts back what the site returned.

    API  --POST /fetch-->  server  <--GET /next--  extension
                                   <--POST /result--

Listens on loopback only. Every request must carry X-Relay-Token.

Environment:
    RELAY_TOKEN   shared secret (required)
    RELAY_PORT    default 8121
    RELAY_WAIT    seconds /fetch waits for the browser, default 50
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

TOKEN = os.environ.get("RELAY_TOKEN", "").strip()
PORT = int(os.environ.get("RELAY_PORT", "8121"))
WAIT = float(os.environ.get("RELAY_WAIT", "50"))
POLL = 20.0          # how long /next holds an idle request open

NUMBER = re.compile(r"^\d{1,6}$")
DATE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")


class Job:
    def __init__(self, number: str, day: str) -> None:
        self.id = secrets.token_hex(8)
        self.number = number
        self.date = day
        self.created = time.monotonic()
        self.claimed = 0.0
        self.done = threading.Event()
        self.result: dict = {}


lock = threading.Condition()
jobs: dict[str, Job] = {}          # id -> job, until delivered or expired
last_seen = 0.0                    # when the extension last asked for work
served = 0
failed = 0


def _expire() -> None:
    now = time.monotonic()
    for jid, job in list(jobs.items()):
        if now - job.created > WAIT + 30:
            jobs.pop(jid, None)


def submit(number: str, day: str) -> dict:
    global served, failed
    with lock:
        _expire()
        # Two callers asking for the same run share one page load.
        job = next((j for j in jobs.values()
                    if j.number == number and j.date == day and not j.done.is_set()),
                   None)
        if job is None:
            job = Job(number, day)
            jobs[job.id] = job
            lock.notify_all()
    if not job.done.wait(WAIT):
        with lock:
            jobs.pop(job.id, None)
        failed += 1
        stale = time.monotonic() - last_seen > POLL + 15
        return {"error": "browser-offline" if stale else "timeout"}
    if job.result.get("error"):
        failed += 1
    else:
        served += 1
    return job.result


def next_job(wait: float) -> Job | None:
    global last_seen
    deadline = time.monotonic() + wait
    with lock:
        while True:
            last_seen = time.monotonic()
            now = last_seen
            for job in sorted(jobs.values(), key=lambda j: j.created):
                # A claim that went nowhere (extension restarted) is retried.
                if not job.done.is_set() and (not job.claimed or now - job.claimed > WAIT):
                    job.claimed = now
                    return job
            left = deadline - now
            if left <= 0:
                return None
            lock.wait(left)


def finish(jid: str, result: dict) -> bool:
    with lock:
        job = jobs.get(jid)
        if not job:
            return False
        job.result = result
        job.done.set()
        jobs.pop(jid, None)
        return True


class Handler(BaseHTTPRequestHandler):
    server_version = "relay/1"

    def log_message(self, fmt, *args):  # one short line per request
        if self.path.startswith("/next"):
            return
        print(f"{self.command} {self.path.split('?')[0]} {args[1] if len(args) > 1 else ''}",
              flush=True)

    def _send(self, code: int, body: dict | None = None) -> bool:
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            return False                 # the caller gave up; nothing to tell
        return True

    def _authorised(self) -> bool:
        if TOKEN and secrets.compare_digest(self.headers.get("X-Relay-Token", ""), TOKEN):
            return True
        self._send(403, {"error": "forbidden"})
        return False

    def _json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 5_000_000:
            raise ValueError("too large")
        return json.loads(self.rfile.read(n) or b"{}")

    def do_OPTIONS(self):  # the extension's fetch never needs CORS, but be explicit
        self._send(403, {"error": "forbidden"})

    def do_GET(self):
        if not self._authorised():
            return
        url = urlparse(self.path)
        if url.path == "/next":
            try:
                wait = min(float(parse_qs(url.query).get("wait", [POLL])[0]), POLL)
            except ValueError:
                wait = POLL
            job = next_job(wait)
            if job is None:
                return self._send(204)
            if not self._send(200, {"id": job.id, "number": job.number, "date": job.date}):
                with lock:               # handed to a poll that had already gone
                    job.claimed = 0.0
                    lock.notify_all()
            return
        if url.path == "/health":
            with lock:
                pending = sum(1 for j in jobs.values() if not j.done.is_set())
            seen = round(time.monotonic() - last_seen) if last_seen else None
            return self._send(200, {"extension_seen_seconds_ago": seen, "pending": pending,
                                    "served": served, "failed": failed})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._authorised():
            return
        try:
            body = self._json()
        except (ValueError, json.JSONDecodeError):
            return self._send(400, {"error": "bad json"})
        path = urlparse(self.path).path
        if path == "/fetch":
            number, day = str(body.get("number", "")), str(body.get("date", ""))
            if not NUMBER.match(number) or not DATE.match(day):
                return self._send(400, {"error": "bad request"})
            return self._send(200, submit(number, day))
        if path == "/result":
            result = {"html": body["html"]} if isinstance(body.get("html"), str) \
                else {"error": str(body.get("error") or "unknown")[:200]}
            ok = finish(str(body.get("id", "")), result)
            return self._send(200 if ok else 410, {"ok": ok})
        self._send(404, {"error": "not found"})


def main() -> None:
    if not TOKEN:
        raise SystemExit("RELAY_TOKEN is not set")
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    print(f"relay listening on 127.0.0.1:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
