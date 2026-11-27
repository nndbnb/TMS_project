"""Explicit one-tick message transport and optional streaming experiment trace."""

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict, dataclass
import gzip
import json
from pathlib import Path


class Journal:
    def __init__(self, path=None, retain=True):
        self.events = []
        self.retain = retain
        self.counts = Counter()
        self.stream = None
        if path:
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            self.stream = gzip.open(path, 'wt', encoding='utf-8', compresslevel=1)

    def add(self, tick, event, actor, **data):
        item = dict(tick=tick, event=event, actor=actor, **data)
        self.counts[event] += 1
        if self.retain:
            self.events.append(item)
        if self.stream:
            self.stream.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + '\n')

    def close(self):
        if self.stream:
            self.stream.close()
            self.stream = None


@dataclass(frozen=True)
class Envelope:
    sequence: int
    sent_at: int
    deliver_at: int
    sender: str
    receiver: str
    kind: str
    body: dict


class Transport:
    def __init__(self, participants, journal, delay=1):
        self.participants = set(participants)
        self.journal = journal
        self.delay = delay
        self.pending = []
        self.inboxes = defaultdict(list)
        self.sent = self.bytes = self.dropped = 0
        self.by_kind = Counter()
        self.history = []
        self.interceptor = None

    def send(self, tick, sender, receiver, kind, **body):
        if sender not in self.participants or receiver not in self.participants:
            raise ValueError('Unknown transport participant')
        self.sent += 1
        msg = Envelope(self.sent, tick, tick + self.delay, sender, receiver, kind, deepcopy(body))
        self.bytes += len(json.dumps(asdict(msg), sort_keys=True, ensure_ascii=False).encode('utf-8'))
        self.by_kind[kind] += 1
        self.history.append(msg)
        self.journal.add(tick, 'message_sent', sender, message=asdict(msg))
        if self.interceptor:
            msg = self.interceptor(msg)
        if msg is None:
            self.dropped += 1
            self.journal.add(tick, 'message_dropped', sender, sequence=self.sent)
        else:
            self.pending.append(msg)

    def replay(self, tick, message):
        # Same transport ID: replay protection must see the original sequence number.
        msg = Envelope(message.sequence, message.sent_at, tick + self.delay,
                       message.sender, message.receiver, message.kind, deepcopy(message.body))
        self.sent += 1
        self.by_kind[msg.kind] += 1
        self.bytes += len(json.dumps(asdict(msg), sort_keys=True, ensure_ascii=False).encode('utf-8'))
        self.pending.append(msg)
        self.journal.add(tick, 'message_replayed', message.sender, message=asdict(msg))

    def deliver(self, tick):
        due = [m for m in self.pending if m.deliver_at <= tick]
        self.pending = [m for m in self.pending if m.deliver_at > tick]
        for msg in due:
            self.inboxes[msg.receiver].append(msg)
            self.journal.add(tick, 'message_delivered', msg.receiver, sequence=msg.sequence)

    def receive(self, name):
        return self.inboxes.pop(name, [])
