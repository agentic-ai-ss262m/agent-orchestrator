"""Event log — the feed the tracker app will read.

Every step of a run emits an event. Phase 1 writes them to a JSON Lines file
(uploaded as a CI artifact) and, if TRACKER_WEBHOOK_URL is set, POSTs each one
there. In Phase 3 the webhook becomes a Supabase function that fills the
tracker database, so the event shape below is the contract to keep stable.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

# Run statuses the tracker app understands.
STATUSES = ("queued", "running", "succeeded", "failed", "needs_review")


@dataclass
class Event:
    run_id: str
    project: str
    issue: int
    step: str  # e.g. "setup", "code", "test", "guardrails", "pull_request"
    status: str  # "started" | "succeeded" | "failed" | "info"
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: uuid.uuid4().hex)


class EventLog:
    def __init__(self, project: str, issue: int, path: Path | None = None, webhook_url: str | None = None):
        self.run_id = uuid.uuid4().hex[:12]
        self.project = project
        self.issue = issue
        self.path = path or Path(os.environ.get("ORCH_EVENT_LOG", "agent-events.jsonl"))
        self.webhook_url = webhook_url if webhook_url is not None else os.environ.get("TRACKER_WEBHOOK_URL")
        self.webhook_secret = os.environ.get("TRACKER_WEBHOOK_SECRET", "")
        self.events: list[Event] = []

    def emit(self, step: str, status: str, message: str = "", **data: Any) -> Event:
        ev = Event(self.run_id, self.project, self.issue, step, status, message, data)
        self.events.append(ev)
        line = json.dumps(asdict(ev))
        with self.path.open("a") as f:
            f.write(line + "\n")
        print(f"[{step}] {status}: {message}", flush=True)
        if self.webhook_url:
            try:
                httpx.post(
                    self.webhook_url,
                    content=line,
                    headers={"content-type": "application/json", "x-orchestrator-secret": self.webhook_secret},
                    timeout=5,
                )
            except httpx.HTTPError as e:  # the tracker being down must never break a run
                print(f"[events] webhook failed: {e}", flush=True)
        return ev
