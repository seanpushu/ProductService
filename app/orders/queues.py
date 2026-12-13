"""Message queues for the order pipeline.

SqsQueue wraps Amazon SQS (Standard queue, at-least-once delivery).  MemoryQueue is an
in-process stand-in with the same semantics that matter here, used by tests and by the
local load simulation:

* a received message is hidden for `visibility_timeout` seconds, not removed;
* it is removed only by `delete(receipt)`;
* if not deleted it becomes visible again, with its receive count increased;
* after `max_receives` receives it moves to the dead-letter list (SQS redrive policy);
* `duplicate_rate` re-delivers a message that was already deleted (Standard queues may
  deliver a message more than once).

The clock is injectable so a simulation can run hours of queue time in seconds.
"""

from __future__ import annotations

import itertools
import json
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field


@dataclass
class Message:
    message_id: str
    body: dict
    receipt: str
    receive_count: int


class SqsQueue:
    def __init__(self, url: str, client=None, *, wait_seconds: int = 20, visibility_timeout: int | None = None) -> None:
        if client is None:
            import boto3  # imported lazily: only the workers need it

            client = boto3.client("sqs")
        self.url = url
        self.client = client
        self.wait_seconds = wait_seconds
        self.visibility_timeout = visibility_timeout

    def send_batch(self, bodies: list[dict]) -> int:
        """Send up to 10 messages.  Returns how many were sent - all of them - or raises.

        SQS can reject single entries of a batch.  Those are retried once; if any still
        fail the whole batch counts as not sent, so the publisher re-sends all of it later.
        Re-sending entries that did arrive only creates duplicates, which the idempotent
        consumers absorb; reporting a partial count could mark the wrong rows as sent.
        """
        if not bodies:
            return 0
        entries = [{"Id": str(i), "MessageBody": json.dumps(b, default=str)} for i, b in enumerate(bodies[:10])]
        response = self.client.send_message_batch(QueueUrl=self.url, Entries=entries)
        failed_ids = {f["Id"] for f in response.get("Failed", [])}
        if failed_ids:
            retry = self.client.send_message_batch(QueueUrl=self.url, Entries=[e for e in entries if e["Id"] in failed_ids])
            if retry.get("Failed"):
                raise RuntimeError(f"SQS rejected {len(retry['Failed'])} of {len(entries)} messages")
        return len(entries)

    def receive(self, max_messages: int = 10) -> list[Message]:
        kwargs = {
            "QueueUrl": self.url,
            "MaxNumberOfMessages": max_messages,
            "WaitTimeSeconds": self.wait_seconds,
            # Both spellings: SQS accepts both; older SDKs and emulators only read AttributeNames.
            "MessageSystemAttributeNames": ["ApproximateReceiveCount"],
            "AttributeNames": ["ApproximateReceiveCount"],
        }
        if self.visibility_timeout is not None:
            kwargs["VisibilityTimeout"] = self.visibility_timeout
        response = self.client.receive_message(**kwargs)
        out = []
        for m in response.get("Messages", []):
            out.append(Message(
                message_id=m["MessageId"],
                body=json.loads(m["Body"]),
                receipt=m["ReceiptHandle"],
                receive_count=int(m.get("Attributes", {}).get("ApproximateReceiveCount", "1")),
            ))
        return out

    def delete(self, receipt: str) -> None:
        self.client.delete_message(QueueUrl=self.url, ReceiptHandle=receipt)

    def extend(self, receipt: str, seconds: int) -> None:
        self.client.change_message_visibility(QueueUrl=self.url, ReceiptHandle=receipt, VisibilityTimeout=seconds)

    def approximate_counts(self) -> tuple[int, int]:
        """(visible, in flight) as SQS reports them; approximate by design."""
        attrs = self.client.get_queue_attributes(
            QueueUrl=self.url,
            AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
        )["Attributes"]
        return int(attrs["ApproximateNumberOfMessages"]), int(attrs["ApproximateNumberOfMessagesNotVisible"])


@dataclass
class _Stored:
    message_id: str
    body: dict
    visible_at: float
    receive_count: int = 0
    receipt: str | None = None


@dataclass
class MemoryQueue:
    visibility_timeout: float = 60.0
    max_receives: int = 3
    duplicate_rate: float = 0.0
    clock: Callable[[], float] = time.monotonic
    rng: random.Random = field(default_factory=lambda: random.Random(7))

    def __post_init__(self) -> None:
        self._items: dict[str, _Stored] = {}
        self._receipts: dict[str, str] = {}
        self.dead_letters: list[dict] = []
        self.sent = 0
        self.duplicates_delivered = 0
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    def _new_id(self) -> str:
        return f"m{next(self._ids)}"

    def send_batch(self, bodies: list[dict]) -> int:
        with self._lock:
            for body in bodies[:10]:
                mid = self._new_id()
                self._items[mid] = _Stored(mid, json.loads(json.dumps(body, default=str)), self.clock())
                self.sent += 1
        return min(len(bodies), 10)

    def receive(self, max_messages: int = 10) -> list[Message]:
        now = self.clock()
        out: list[Message] = []
        with self._lock:
            for stored in sorted(self._items.values(), key=lambda s: s.visible_at):
                if len(out) >= max_messages or stored.visible_at > now:
                    continue
                if stored.receive_count >= self.max_receives:
                    # Redrive: the message already failed max_receives times.
                    self.dead_letters.append(stored.body)
                    del self._items[stored.message_id]
                    continue
                stored.receive_count += 1
                stored.visible_at = now + self.visibility_timeout
                stored.receipt = f"r{next(self._ids)}"
                self._receipts[stored.receipt] = stored.message_id
                out.append(Message(stored.message_id, dict(stored.body), stored.receipt, stored.receive_count))
        return out

    def delete(self, receipt: str) -> None:
        with self._lock:
            mid = self._receipts.pop(receipt, None)
            stored = self._items.pop(mid, None) if mid else None
            if stored is not None and self.duplicate_rate and self.rng.random() < self.duplicate_rate:
                # At-least-once delivery: the same message shows up again later.
                dup = self._new_id()
                self._items[dup] = _Stored(dup, dict(stored.body), self.clock() + self.rng.uniform(1, 30))
                self.duplicates_delivered += 1

    def extend(self, receipt: str, seconds: int) -> None:
        with self._lock:
            mid = self._receipts.get(receipt)
            if mid in self._items:
                self._items[mid].visible_at = self.clock() + seconds

    # -- inspection helpers (tests and the simulation) --------------------------------
    def backlog(self) -> int:
        now = self.clock()
        return sum(1 for s in self._items.values() if s.visible_at <= now)

    def in_flight(self) -> int:
        now = self.clock()
        return sum(1 for s in self._items.values() if s.visible_at > now)

    def oldest_age(self, sent_times: dict | None = None) -> float:
        return 0.0 if not self._items else max(0.0, self.clock() - min(s.visible_at for s in self._items.values()))

    def empty(self) -> bool:
        return not self._items

    def approximate_counts(self) -> tuple[int, int]:
        return self.backlog(), self.in_flight()
