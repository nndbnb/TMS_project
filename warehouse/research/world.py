"""Trusted physical ledger. Messages cannot create cargo delivery receipts."""

from dataclasses import dataclass
from ..model import distance


@dataclass
class Body:
    position: tuple
    energy: int
    cargo: str | None = None
    distance: int = 0


class World:
    def __init__(self, scenario, journal, protected):
        self.home = scenario.home
        self.width, self.height = scenario.width, scenario.height
        self.reserve = scenario.reserve
        self.charge_rate = scenario.charge_rate
        self.specs = {r.id: r for r in scenario.robots}
        self.tasks = {q.id: q for q in scenario.tasks}
        self.bodies = {r.id: Body(self.home, r.battery) for r in scenario.robots}
        self.journal, self.protected = journal, protected
        self.grants = {}  # task -> (robot, attempt); only the coordinator updates this ledger.
        self.missions = {}  # robot -> (task, attempt)
        self.receipts = {}  # (task, attempt, robot) -> actual unloading and return times.
        self.deliveries = []
        self.charger_online = True
        self.last_progress = {}
        self.last_charge = -1

    def authorize(self, task, robot, attempt):
        self.grants[task.id] = (robot, attempt)

    def revoke(self, task_id, robot, attempt):
        if self.grants.get(task_id) == (robot, attempt):
            self.grants.pop(task_id)

    def begin(self, tick, robot, task, attempt):
        body, spec = self.bodies[robot], self.specs[robot]
        if robot in self.missions or body.position != self.home or body.energy != spec.battery:
            return False
        if (task.weight > spec.capacity or task.mission_distance(self.home) + self.reserve > body.energy
                or task.release > tick):
            return False
        if self.protected and (self.grants.get(task.id) != (robot, attempt)
                               or self.tasks.get(task.id) != task
                               or any(d['task_id'] == task.id for d in self.deliveries)):
            self.journal.add(tick, 'blocked_assignment', 'world', robot=robot, task_id=task.id)
            return False
        self.missions[robot] = (task, attempt)
        self.journal.add(tick, 'mission_started', 'world', robot=robot, task_id=task.id, attempt=attempt)
        return True

    def move(self, tick, robot, target):
        body = self.bodies[robot]
        if body.position == target:
            return True
        x, y = body.position
        if x != target[0]:
            x += 1 if x < target[0] else -1
        else:
            y += 1 if y < target[1] else -1
        if body.energy <= 0 or not (0 <= x < self.width and 0 <= y < self.height):
            raise RuntimeError('Physical move violates energy or map bounds')
        body.position = (x, y)
        body.energy -= 1
        body.distance += 1
        self.last_progress[robot] = tick
        self.journal.add(tick, 'moved', robot, position=body.position, energy=body.energy)
        return body.position == target

    def load(self, tick, robot):
        task, attempt = self.missions[robot]
        body = self.bodies[robot]
        if body.position != task.pickup or body.cargo is not None:
            raise RuntimeError('Invalid pickup')
        body.cargo = task.id
        self.journal.add(tick, 'loaded', 'world', robot=robot, task_id=task.id, attempt=attempt)

    def unload(self, tick, robot):
        task, attempt = self.missions[robot]
        body = self.bodies[robot]
        if body.position != task.dropoff or body.cargo != task.id:
            raise RuntimeError('Invalid delivery')
        if self.protected and any(d['task_id'] == task.id for d in self.deliveries):
            raise RuntimeError('Duplicate delivery blocked by physical ledger')
        body.cargo = None
        self.receipts[(task.id, attempt, robot)] = {'delivered_at': tick, 'returned_at': None}
        event = dict(task_id=task.id, attempt=attempt, robot=robot, tick=tick)
        self.deliveries.append(event)
        self.journal.add(tick, 'delivered', 'world', task_id=task.id, attempt=attempt, robot=robot)

    def finish(self, tick, robot):
        task, attempt = self.missions[robot]
        body = self.bodies[robot]
        if body.position != self.home or body.cargo is not None:
            raise RuntimeError('Return is not physically complete')
        self.receipts[(task.id, attempt, robot)]['returned_at'] = tick
        self.missions.pop(robot)
        self.journal.add(tick, 'returned', 'world', task_id=task.id, attempt=attempt, robot=robot)

    def completed(self, task_id, attempt, robot):
        receipt = self.receipts.get((task_id, attempt, robot))
        return receipt is not None and receipt['returned_at'] is not None

    def charge(self, tick, robot, authorized):
        body, spec = self.bodies[robot], self.specs[robot]
        if not authorized or body.position != self.home or body.cargo is not None:
            raise RuntimeError('Charging without resource ownership')
        if self.charger_online:
            body.energy = min(spec.battery, body.energy + self.charge_rate)
            self.last_charge = tick
            self.last_progress[robot] = tick
            self.journal.add(tick, 'charged', robot, energy=body.energy)
        return body.energy == spec.battery

    def snapshot(self):
        return {name: {'position': body.position, 'battery': body.energy, 'cargo': body.cargo}
                for name, body in self.bodies.items()}
