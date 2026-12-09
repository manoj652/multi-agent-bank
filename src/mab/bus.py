"""In-process event bus with an append-only event log and idempotent consumers.

Services never call each other: they publish events and subscribe to the ones they care about. Each consumer
records the event ids it has handled, so a redelivered event (at-least-once delivery) has no second effect.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path


@dataclass
class Event:
    type: str
    payload: dict
    correlation_id: str
    id: str = field(default_factory=lambda: "EV-" + uuid.uuid4().hex[:12])
    ts: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="milliseconds"))


class Bus:
    def __init__(self, log: str | Path | None = None):
        self.subs: dict[str, list[tuple[str, Callable[[Event], None]]]] = defaultdict(list)
        self.seen: dict[str, set[str]] = defaultdict(set)
        self.log = Path(log) if log else None
        self.events: list[Event] = []

    def subscribe(self, consumer: str, event_type: str, fn: Callable[[Event], None]) -> None:
        self.subs[event_type].append((consumer, fn))

    def publish(self, ev: Event) -> None:
        self.events.append(ev)
        if self.log:
            self.log.parent.mkdir(parents=True, exist_ok=True)
            with self.log.open("a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(ev)) + "\n")
        self.deliver(ev)

    def deliver(self, ev: Event) -> None:
        """Also used to simulate redelivery: consumers that already handled the event skip it."""
        for consumer, fn in self.subs.get(ev.type, []):
            if ev.id in self.seen[consumer]:
                continue
            self.seen[consumer].add(ev.id)
            fn(ev)

    def trace(self, correlation_id: str) -> list[str]:
        return [e.type for e in self.events if e.correlation_id == correlation_id]
