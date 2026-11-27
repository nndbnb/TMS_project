"""Central dispatch or explicit Contract Net, with guarded retry lifecycle."""

from dataclasses import dataclass, field
from ..model import State
from ..strategies import can_execute


@dataclass
class Record:
    task: object
    status: str = 'pending'
    assignee: str | None = None
    attempt: int = 0
    round: int = 0
    round_deadline: int | None = None
    bids: dict = field(default_factory=dict)
    offered_at: int | None = None
    first_assigned_at: int | None = None
    completed_at: int | None = None
    next_try: int = 0
    reason: str | None = None


class Coordinator:
    name = 'dispatcher'

    def __init__(self, scenario, world, bus, journal, config):
        self.scenario, self.world, self.bus, self.log, self.config = scenario, world, bus, journal, config
        self.records = {q.id: Record(q) for q in scenario.tasks}
        self.specs = {r.id: r for r in scenario.robots}
        self.statuses = {}
        self.last_heard = {}
        self.seen = set()
        self.rounds = self.retries = self.false_completions = 0

    @property
    def terminal(self):
        return all(r.status in ('completed', 'unassignable', 'failed') for r in self.records.values())

    def reserved(self):
        return {r.assignee for r in self.records.values() if r.status in ('offered', 'active')}

    def available(self):
        reserved = self.reserved()
        return [name for name in sorted(self.specs) if name not in reserved
                and self.statuses.get(name, {}).get('state') == State.IDLE]

    def _complete(self, tick, record, source):
        actual = self.world.completed(record.task.id, record.attempt, record.assignee)
        if self.config.protected and not actual:
            self.log.add(tick, 'false_result_blocked', self.name, task_id=record.task.id)
            return
        if not actual:
            self.false_completions += 1
        record.status, record.completed_at = 'completed', tick
        self.world.revoke(record.task.id, record.assignee, record.attempt)
        self.log.add(tick, 'task_completed', self.name, task_id=record.task.id,
                     attempt=record.attempt, robot=record.assignee, verified=actual, source=source)

    def _retry(self, tick, record, reason):
        # Never recreate cargo or revoke a robot already executing a physical mission.
        if record.assignee in self.world.missions:
            self.log.add(tick, 'mission_stalled', self.name, task_id=record.task.id, reason=reason)
            return
        self.world.revoke(record.task.id, record.assignee, record.attempt)
        self.statuses.pop(record.assignee, None)
        record.assignee = None
        record.status = 'failed' if record.attempt >= self.config.max_attempts else 'pending'
        record.reason = reason if record.status == 'failed' else None
        record.next_try = tick + 2
        self.retries += 1
        self.log.add(tick, 'task_retry', self.name, task_id=record.task.id, reason=reason,
                     status=record.status, attempt=record.attempt)

    def _handle(self, tick, msg):
        if msg.sender not in self.specs:
            self.log.add(tick, 'ignored_message', self.name, reason='authority')
            return
        if self.config.protected and msg.sequence in self.seen:
            self.log.add(tick, 'replay_blocked', self.name, sequence=msg.sequence)
            return
        self.seen.add(msg.sequence)
        try:
            if msg.kind == 'STATUS':
                body = msg.body
                if self.config.protected:
                    if (body['state'] not in set(State) or type(body['battery']) is not int
                            or not 0 <= body['battery'] <= self.specs[msg.sender].battery
                            or tick - msg.sent_at > self.config.heartbeat_timeout):
                        raise ValueError('invalid or stale status')
                    if body['state'] == State.IDLE and (tuple(body['position']) != self.scenario.home
                                                       or body['battery'] != self.specs[msg.sender].battery):
                        raise ValueError('invalid readiness')
                self.statuses[msg.sender] = body
                self.last_heard[msg.sender] = tick
                return
            record = self.records.get(msg.body.get('task_id'))
            if record is None:
                raise ValueError('unknown task')
            if msg.kind in ('PROPOSE', 'REFUSE'):
                if record.status == 'auction' and msg.body.get('round') == record.round:
                    if msg.kind == 'PROPOSE':
                        slack = msg.body['slack']
                        if type(slack) is not int or slack < 0:
                            raise ValueError('bid schema')
                        if self.config.protected and slack != self.specs[msg.sender].capacity - record.task.weight:
                            raise ValueError('bid disagrees with capability registry')
                        record.bids[msg.sender] = slack
                return
            if record.assignee != msg.sender or record.status not in ('offered', 'active'):
                raise ValueError('wrong assignment or phase')
            if self.config.protected and msg.body.get('attempt') != record.attempt:
                raise ValueError('expired attempt')
            self.last_heard[msg.sender] = tick
            if msg.kind == 'ACCEPT' and record.status == 'offered':
                record.status = 'active'
                self.log.add(tick, 'task_active', self.name, task_id=record.task.id, robot=record.assignee)
            elif msg.kind == 'REJECT' and record.status == 'offered':
                self._retry(tick, record, 'rejected')
            elif msg.kind == 'COMPLETE' and record.status == 'active':
                self._complete(tick, record, 'message')
            else:
                raise ValueError('message not valid in current phase')
        except (KeyError, ValueError, TypeError):
            self.log.add(tick, 'ignored_message', self.name, reason='schema_or_phase')

    def _offer(self, tick, record, robot):
        record.assignee = robot
        record.attempt += 1
        record.status, record.offered_at = 'offered', tick
        if record.first_assigned_at is None:
            record.first_assigned_at = tick
        self.world.authorize(record.task, robot, record.attempt)
        self.bus.send(tick, self.name, robot, 'ASSIGN', task_id=record.task.id,
                      attempt=record.attempt, task=record.task.to_dict())
        self.log.add(tick, 'task_offered', self.name, task_id=record.task.id, robot=robot,
                     attempt=record.attempt)

    def step(self, tick):
        for msg in self.bus.receive(self.name):
            self._handle(tick, msg)
        if self.config.protected:
            for record in self.records.values():
                if record.status == 'offered' and tick - record.offered_at >= self.config.ack_timeout:
                    if self.world.completed(record.task.id, record.attempt, record.assignee):
                        self._complete(tick, record, 'receipt_reconciliation')
                    elif self.world.missions.get(record.assignee) == (record.task, record.attempt):
                        record.status = 'active'
                        self.log.add(tick, 'accept_reconciled', self.name, task_id=record.task.id)
                    else:
                        self._retry(tick, record, 'ack_timeout')
                elif record.status == 'active' and tick - self.last_heard.get(record.assignee, 0) > self.config.heartbeat_timeout:
                    if self.world.completed(record.task.id, record.attempt, record.assignee):
                        self._complete(tick, record, 'receipt_reconciliation')
                    elif tick % self.config.heartbeat_timeout == 0:
                        self._retry(tick, record, 'heartbeat_timeout')
            # COMPLETE can be lost while later heartbeat still arrives. Reconcile against
            # actual completed mission after a bounded grace period, independent of heartbeat.
            for record in self.records.values():
                if record.status == 'active' and self.world.completed(record.task.id, record.attempt, record.assignee):
                    returned = self.world.receipts[(record.task.id, record.attempt, record.assignee)]['returned_at']
                    if tick - returned >= self.config.ack_timeout:
                        self._complete(tick, record, 'receipt_reconciliation')
        order = sorted(self.records.values(), key=lambda r: (-r.task.priority, r.task.release, r.task.id))
        for record in order:
            if record.status == 'pending' and record.task.release <= tick:
                if not any(can_execute(spec, record.task, self.scenario.home, self.scenario.reserve)
                           for spec in self.specs.values()):
                    record.status, record.reason = 'unassignable', 'capacity_or_energy'
            if record.status == 'auction' and tick >= record.round_deadline:
                candidates = [(slack, name) for name, slack in record.bids.items()
                              if name not in self.reserved()]
                if candidates:
                    self._offer(tick, record, min(candidates)[1])
                else:
                    record.status, record.next_try = 'pending', tick + 1
                    self.log.add(tick, 'auction_empty', self.name, task_id=record.task.id, round=record.round)
        auction_budget = len(self.available()) - sum(r.status == 'auction' for r in order)
        for record in order:
            if record.status != 'pending' or record.task.release > tick or tick < record.next_try:
                continue
            candidates = [name for name in self.available()
                          if can_execute(self.specs[name], record.task, self.scenario.home, self.scenario.reserve)]
            if not candidates:
                continue
            if self.config.allocation == 'central':
                chosen = min(candidates, key=lambda name: (self.specs[name].capacity - record.task.weight, name))
                self._offer(tick, record, chosen)
            elif auction_budget > 0:
                record.status = 'auction'
                record.round += 1
                record.bids.clear()
                record.round_deadline = tick + self.config.bid_window
                self.rounds += 1
                auction_budget -= 1
                for name in sorted(self.specs):
                    self.bus.send(tick, self.name, name, 'CFP', task_id=record.task.id,
                                  round=record.round, task=record.task.to_dict())
                self.log.add(tick, 'auction_started', self.name, task_id=record.task.id, round=record.round,
                             deadline=record.round_deadline)
