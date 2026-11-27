"""Research runtime sharing LR1 domain types and physical route/energy rules."""

from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
from statistics import mean, pstdev
from ..agents import RobotContext
from ..model import State
from .actors import ChargeArbiter, Worker
from .coordinator import Coordinator
from .faults import FAULTS, FaultController
from .transport import Journal, Transport
from .world import World


@dataclass(frozen=True)
class StudyConfig:
    allocation: str = 'central'
    charging: str = 'fifo'
    protected: bool = True
    fault: str = 'none'
    delay: int = 1
    bid_window: int = 3
    ack_timeout: int = 8
    heartbeat_timeout: int = 15
    max_attempts: int = 5
    aging_weight: int = 20
    fault_start: int = 20
    outage_duration: int = 40
    snapshot_interval: int = 1

    def __post_init__(self):
        if self.allocation not in ('central', 'contract') or self.charging not in ('fifo', 'priority'):
            raise ValueError('Unknown allocation or charging policy')
        if self.fault not in FAULTS or type(self.protected) is not bool:
            raise ValueError('Invalid protection or fault setting')
        for name in ('delay', 'bid_window', 'ack_timeout', 'heartbeat_timeout', 'max_attempts', 'snapshot_interval'):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f'{name} must be positive integer')
        if self.bid_window < 2 * self.delay:
            raise ValueError('bid_window must allow CFP and PROPOSE delivery')
        if self.ack_timeout <= 2 * self.delay:
            raise ValueError('ack_timeout must exceed the two-way transport delay')
        for name in ('aging_weight', 'fault_start'):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ValueError(f'{name} must be nonnegative integer')
        if type(self.outage_duration) is not int or self.outage_duration == 0 or self.outage_duration < -1:
            raise ValueError('outage_duration must be positive or -1 for permanent outage')
        if self.fault == 'delay_assign' and self.outage_duration < 1:
            raise ValueError('Message delay must be finite')


class StudySimulation:
    def __init__(self, scenario, config=None, trace_path=None, retain_trace=True):
        self.scenario, self.config = scenario, config or StudyConfig()
        if any(r.id == 'arbiter' for r in scenario.robots):
            raise ValueError('arbiter is a reserved research participant ID')
        self.log = Journal(trace_path, retain_trace)
        self.bus = Transport({'dispatcher', 'arbiter', *(r.id for r in scenario.robots)}, self.log, self.config.delay)
        self.world = World(scenario, self.log, self.config.protected)
        self.arbiter = ChargeArbiter(self.world, self.bus, self.log, self.config, scenario.charger_slots)
        self.coordinator = Coordinator(scenario, self.world, self.bus, self.log, self.config)
        context = RobotContext.from_scenario(scenario)
        self.workers = {r.id: Worker(r, context, self.world, self.bus, self.log, self.config, self.arbiter)
                        for r in sorted(scenario.robots, key=lambda r: r.id)}
        self.tick, self.finished = 0, False
        self.faults = FaultController(self)
        self.bus.interceptor = self.faults.intercept
        self.violations = set()
        self.log.add(0, 'configuration', 'scheduler', scenario=asdict(scenario), config=asdict(self.config))

    def _check(self):
        problems = []
        if len(self.arbiter.owners) > self.arbiter.slots:
            problems.append('charger_capacity')
        assigned = [r.assignee for r in self.coordinator.records.values() if r.status in ('offered', 'active')]
        if len(assigned) != len(set(assigned)):
            problems.append('robot_double_assignment')
        tasks = [q.id for q, _ in self.world.missions.values()]
        if len(tasks) != len(set(tasks)):
            problems.append('task_double_execution')
        for name, body in self.world.bodies.items():
            if not (0 <= body.energy <= self.world.specs[name].battery
                    and 0 <= body.position[0] < self.scenario.width
                    and 0 <= body.position[1] < self.scenario.height):
                problems.append('physical_bounds')
        for problem in problems:
            if problem not in self.violations:
                self.log.add(self.tick, 'invariant_violation', 'monitor', reason=problem)
            self.violations.add(problem)

    def step(self):
        if self.finished:
            raise RuntimeError('Simulation already finished')
        t = self.tick
        self.faults.before_tick(t)
        self.bus.deliver(t)
        self.coordinator.step(t)
        self.arbiter.step(t)
        for worker in self.workers.values():
            worker.step(t)
        self.faults.after_tick(t)
        self._check()
        if t % self.config.snapshot_interval == 0:
            self.log.add(t, 'snapshot', 'scheduler', bodies=self.world.snapshot(),
                         states={name: str(w.state) for name, w in self.workers.items()},
                         tasks={name: r.status for name, r in self.coordinator.records.items()},
                         charger_owners=sorted(self.arbiter.owners), charger_queue=list(self.arbiter.queue))
        self.finished = (self.coordinator.terminal and not self.world.missions
                         and all(w.state == State.IDLE for w in self.workers.values())
                         and not self.bus.pending and not self.arbiter.queue and not self.arbiter.owners)
        self.tick += 1

    def run(self, max_ticks=10000, on_step=None):
        if type(max_ticks) is not int or max_ticks < 1:
            raise ValueError('max_ticks must be positive integer')
        while not self.finished and self.tick < max_ticks:
            self.step()
            if on_step:
                on_step(self)
        return self.summary()

    def summary(self):
        records = list(self.coordinator.records.values())
        statuses = Counter(r.status for r in records)
        deliveries = defaultdict(list)
        for d in self.world.deliveries:
            deliveries[d['task_id']].append(d['tick'])
        waits = defaultdict(list)
        for robot, wait in self.arbiter.waits:
            waits[robot].append(wait)
        robot_means = [mean(v) for v in waits.values()]
        utilities = [1 / (1 + w) for w in robot_means]
        jain = sum(utilities) ** 2 / (len(utilities) * sum(x*x for x in utilities)) if utilities else None
        completed_times = [r.completed_at for r in records if r.status == 'completed']
        actual_times = [v['returned_at'] for v in self.world.receipts.values() if v['returned_at'] is not None]
        delays = [r.first_assigned_at - r.task.release for r in records if r.first_assigned_at is not None]
        tardiness = [max(0, min(deliveries[r.task.id]) - r.task.deadline) for r in records
                     if r.task.deadline is not None and r.task.id in deliveries]
        fault = self.faults
        scenario_json = json.dumps(asdict(self.scenario), sort_keys=True, separators=(',', ':'))
        return dict(
            scenario=self.scenario.name, input_sha256=hashlib.sha256(scenario_json.encode()).hexdigest(),
            config=asdict(self.config), finished=self.finished, ticks=self.tick,
            tasks_total=len(records), tasks_completed=statuses['completed'], tasks_delivered=len(deliveries),
            tasks_unassignable=statuses['unassignable'], tasks_failed=statuses['failed'],
            tasks_unfinished=sum(r.status not in ('completed', 'unassignable', 'failed') for r in records),
            false_completions=self.coordinator.false_completions,
            duplicate_deliveries=sum(len(v)-1 for v in deliveries.values()),
            invariant_violations=sorted(self.violations), messages_sent=self.bus.sent,
            message_bytes=self.bus.bytes, messages_by_kind=dict(self.bus.by_kind), messages_dropped=self.bus.dropped,
            allocation_rounds=self.coordinator.rounds, retries=self.coordinator.retries,
            mean_assignment_delay=mean(delays) if delays else None,
            mean_tardiness=mean(tardiness) if tardiness else None,
            mission_makespan=max(completed_times, default=None), actual_makespan=max(actual_times, default=None),
            distance=sum(b.distance for b in self.world.bodies.values()),
            charge_wait_ticks=sum(w.wait_ticks for w in self.workers.values()),
            mean_charge_wait=mean([v for _, v in self.arbiter.waits]) if self.arbiter.waits else 0,
            max_charge_wait=max((v for _, v in self.arbiter.waits), default=0),
            charge_wait_std=pstdev(robot_means) if robot_means else 0, charge_wait_jain=jain,
            charge_requests_served=len(self.arbiter.waits), charge_requests_pending=len(self.arbiter.queue),
            max_pending_charge_age=max((self.tick-r.arrived_at for r in self.arbiter.queue.values()), default=0),
            max_charger_owners=self.arbiter.max_owners,
            fault_injected=fault.injected, fault_started_at=fault.started_at, fault_ended_at=fault.ended_at,
            recovery_ticks=(fault.recovered_at-fault.ended_at if fault.recovered_at is not None else None),
            blocked_events=sum(self.log.counts[k] for k in ('replay_blocked', 'blocked_assignment',
                                                          'false_result_blocked', 'ignored_message')),
            tasks=[dict(id=r.task.id, status=r.status, assignee=r.assignee, attempts=r.attempt,
                        rounds=r.round, first_assigned_at=r.first_assigned_at, completed_at=r.completed_at,
                        delivered_at=min(deliveries[r.task.id]) if r.task.id in deliveries else None,
                        reason=r.reason) for r in records],
            robots=[dict(id=name, state=str(w.state), battery=w.body.energy, position=w.body.position,
                         distance=w.body.distance, charge_wait_ticks=w.wait_ticks,
                         mean_charge_wait=mean(waits[name]) if waits[name] else None)
                    for name, w in self.workers.items()])

    def save(self, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        for name, data in [('summary', self.summary()), ('scenario', asdict(self.scenario)), ('config', asdict(self.config))]:
            (directory / (name + '.json')).write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        if self.log.retain:
            import gzip
            with gzip.open(directory / 'trace.jsonl.gz', 'wt', encoding='utf-8') as f:
                for event in self.log.events:
                    f.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + '\n')
        self.log.close()
