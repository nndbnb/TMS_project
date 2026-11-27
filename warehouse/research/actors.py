"""Worker state machine and charge arbiter with explicit request/grant/release."""

from dataclasses import dataclass
from ..model import Task, State
from ..strategies import can_execute


def decode_task(data):
    if not isinstance(data, dict):
        raise ValueError('task must be an object')
    return Task(**{**data, 'pickup': tuple(data['pickup']), 'dropoff': tuple(data['dropoff'])})


@dataclass
class ChargeRequest:
    robot: str
    request_id: int
    arrived_at: int
    battery_ratio: float
    sequence: int


class ChargeArbiter:
    name = 'arbiter'

    def __init__(self, world, bus, journal, config, slots):
        self.world, self.bus, self.log, self.config = world, bus, journal, config
        self.slots = slots
        self.queue = {}
        self.owners = {}
        self.waits = []
        self.seen = set()
        self.sequence = 0
        self.max_owners = 0

    def _grant(self, tick, request):
        self.bus.send(tick, self.name, request.robot, 'CHARGE_GRANT', request_id=request.request_id)

    def step(self, tick):
        for msg in self.bus.receive(self.name):
            if msg.sender not in self.world.specs or msg.kind not in ('CHARGE_REQUEST', 'CHARGE_RELEASE'):
                self.log.add(tick, 'ignored_message', self.name, reason='authority')
                continue
            try:
                rid = msg.body['request_id']
                if type(rid) is not int or rid < 1:
                    raise ValueError('request_id')
                if msg.kind == 'CHARGE_RELEASE':
                    current = self.owners.get(msg.sender)
                    if current and current.request_id == rid:
                        if self.config.protected and self.world.bodies[msg.sender].energy != self.world.specs[msg.sender].battery:
                            raise ValueError('premature release')
                        del self.owners[msg.sender]
                        self.log.add(tick, 'charge_released', self.name, robot=msg.sender, request_id=rid)
                    continue
                ratio = msg.body['battery_ratio']
                if not isinstance(ratio, (float, int)) or not 0 <= ratio <= 1:
                    raise ValueError('battery_ratio')
                if self.config.protected:
                    body = self.world.bodies[msg.sender]
                    if body.position != self.world.home or msg.sender in self.world.missions:
                        raise ValueError('not at charging station')
                if msg.sender in self.owners:
                    if self.owners[msg.sender].request_id == rid:
                        self._grant(tick, self.owners[msg.sender])
                    continue
                existing = self.queue.get(msg.sender)
                if existing and existing.request_id == rid:
                    continue  # retries preserve the original arrival time and priority.
                if self.config.protected and existing:
                    raise ValueError('another request already queued')
                self.sequence += 1
                self.queue[msg.sender] = ChargeRequest(msg.sender, rid, tick, ratio, self.sequence)
                self.log.add(tick, 'charge_requested', self.name, robot=msg.sender, request_id=rid)
            except (KeyError, ValueError, TypeError):
                self.log.add(tick, 'ignored_message', self.name, reason='charge_schema')
        if self.config.protected:
            for name in list(self.owners):
                if self.world.bodies[name].energy == self.world.specs[name].battery:
                    del self.owners[name]
                    self.log.add(tick, 'charge_reconciled', self.name, robot=name)
        if not self.world.charger_online:
            return
        while self.queue and len(self.owners) < self.slots:
            def key(req):
                if self.config.charging == 'fifo':
                    return (req.sequence, req.robot)
                score = tick - req.arrived_at + self.config.aging_weight * (1 - req.battery_ratio)
                return (-score, req.sequence, req.robot)
            selected = min(self.queue.values(), key=key)
            del self.queue[selected.robot]
            self.owners[selected.robot] = selected
            self.waits.append((selected.robot, tick - selected.arrived_at))
            self.log.add(tick, 'charge_granted', self.name, robot=selected.robot,
                         request_id=selected.request_id, wait=tick - selected.arrived_at)
            self._grant(tick, selected)
        self.max_owners = max(self.max_owners, len(self.owners))


class Worker:
    def __init__(self, spec, context, world, bus, journal, config, arbiter):
        self.spec, self.context, self.world, self.bus = spec, context, world, bus
        self.log, self.config, self.arbiter = journal, config, arbiter
        self.state = State.IDLE
        self.task = None
        self.attempt = None
        self.last_state = None
        self.seen = set()
        self.request_id = 0
        self.request_at = None
        self.last_request = -100
        self.wait_ticks = 0
        self.offline_until = -1

    @property
    def body(self):
        return self.world.bodies[self.spec.id]

    def online(self, tick):
        return tick >= self.offline_until

    def status(self, tick):
        self.bus.send(tick, self.spec.id, 'dispatcher', 'STATUS', state=str(self.state),
                      position=self.body.position, battery=self.body.energy)
        self.last_state = self.state

    def reject(self, tick, msg, reason):
        self.bus.send(tick, self.spec.id, 'dispatcher', 'REJECT',
                      task_id=msg.body.get('task_id'), attempt=msg.body.get('attempt'), reason=reason)
        self.status(tick)

    def _handle(self, tick, msg):
        if self.config.protected and msg.sequence in self.seen:
            self.log.add(tick, 'replay_blocked', self.spec.id, sequence=msg.sequence)
            return
        self.seen.add(msg.sequence)
        if msg.kind == 'CHARGE_GRANT' and msg.sender == 'arbiter':
            owned = self.arbiter.owners.get(self.spec.id)
            if (self.state == State.WAITING_CHARGE and msg.body.get('request_id') == self.request_id
                    and owned and owned.request_id == self.request_id):
                self.state = State.CHARGING
            return
        if msg.sender != 'dispatcher' or msg.kind not in ('CFP', 'ASSIGN'):
            self.log.add(tick, 'ignored_message', self.spec.id, reason='authority')
            return
        try:
            task = decode_task(msg.body['task'])
            if task.id != msg.body['task_id'] or type(task.weight) is not int or task.weight < 1:
                raise ValueError('task identity or weight')
            if self.config.protected:
                if task != self.world.tasks.get(task.id):
                    raise ValueError('unknown or altered task')
                if any(type(c) is not int for p in (task.pickup, task.dropoff) for c in p):
                    raise ValueError('coordinates')
            eligible = (self.state == State.IDLE and self.task is None and task.release <= tick
                        and can_execute(self.spec, task, self.context.home, self.context.reserve))
            if msg.kind == 'CFP':
                self.bus.send(tick, self.spec.id, 'dispatcher', 'PROPOSE' if eligible else 'REFUSE',
                              task_id=task.id, round=msg.body['round'], slack=self.spec.capacity - task.weight)
                return
            attempt = msg.body['attempt']
            if type(attempt) is not int or attempt < 1:
                raise ValueError('attempt')
            if self.config.protected and self.world.grants.get(task.id) != (self.spec.id, attempt):
                self.log.add(tick, 'blocked_assignment', self.spec.id, task_id=task.id, attempt=attempt)
                self.reject(tick, msg, 'revoked_or_conflicting_attempt')
                return
            if eligible and self.world.begin(tick, self.spec.id, task, attempt):
                self.task, self.attempt, self.state = task, attempt, State.TO_PICKUP
                self.bus.send(tick, self.spec.id, 'dispatcher', 'ACCEPT', task_id=task.id, attempt=attempt)
                self.log.add(tick, 'assignment_accepted', self.spec.id, task_id=task.id, attempt=attempt)
            else:
                self.reject(tick, msg, 'busy_or_infeasible_or_revoked')
        except (KeyError, TypeError, ValueError):
            self.log.add(tick, 'ignored_message', self.spec.id, reason='assignment_schema')

    def step(self, tick):
        if not self.online(tick):
            return
        for msg in self.bus.receive(self.spec.id):
            self._handle(tick, msg)
        if self.state == State.TO_PICKUP:
            if self.world.move(tick, self.spec.id, self.task.pickup):
                self.state = State.LOADING
        elif self.state == State.LOADING:
            self.world.load(tick, self.spec.id)
            self.state = State.TO_DROPOFF
        elif self.state == State.TO_DROPOFF:
            if self.world.move(tick, self.spec.id, self.task.dropoff):
                self.state = State.UNLOADING
        elif self.state == State.UNLOADING:
            self.world.unload(tick, self.spec.id)
            self.state = State.RETURNING
        elif self.state == State.RETURNING:
            if self.world.move(tick, self.spec.id, self.context.home):
                self.world.finish(tick, self.spec.id)
                self.bus.send(tick, self.spec.id, 'dispatcher', 'COMPLETE',
                              task_id=self.task.id, attempt=self.attempt)
                self.task, self.attempt = None, None
                if self.body.energy < self.spec.battery:
                    self.state = State.WAITING_CHARGE
                    self.request_id += 1
                    self.request_at = tick
                    self.last_request = -100
                else:
                    self.state = State.IDLE
        elif self.state == State.WAITING_CHARGE:
            self.wait_ticks += 1
            if self.last_request < self.request_at or (self.config.protected and tick - self.last_request >= 6):
                self.bus.send(tick, self.spec.id, 'arbiter', 'CHARGE_REQUEST',
                              request_id=self.request_id, battery_ratio=self.body.energy / self.spec.battery)
                self.last_request = tick
        elif self.state == State.CHARGING:
            owned = self.arbiter.owners.get(self.spec.id)
            if self.world.charge(tick, self.spec.id, owned and owned.request_id == self.request_id):
                self.bus.send(tick, self.spec.id, 'arbiter', 'CHARGE_RELEASE', request_id=self.request_id)
                self.state = State.IDLE
        if self.last_state != self.state or (self.config.protected and tick % 5 == 0):
            self.status(tick)
