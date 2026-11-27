"""Scripted local simulation faults, independent of the protection switch."""

from dataclasses import replace
from ..model import State

FAULTS = ('none', 'false_status', 'early_complete', 'replay', 'conflicting_assignment',
          'drop_assign', 'delay_assign', 'drop_complete', 'robot_outage', 'charger_outage', 'malformed')


class FaultController:
    def __init__(self, simulation):
        self.sim = simulation
        self.injected = False
        self.started_at = None
        self.ended_at = None
        self.target = None
        self.recovered_at = None

    def mark(self, tick, target=None):
        self.injected, self.started_at, self.target = True, tick, target
        self.sim.log.add(tick, 'fault_injected', 'fault_controller',
                         fault=self.sim.config.fault, target=target)

    def intercept(self, msg):
        fault = self.sim.config.fault
        wanted = 'COMPLETE' if fault == 'drop_complete' else 'ASSIGN'
        if not self.injected and fault in ('drop_assign', 'drop_complete', 'delay_assign') and msg.kind == wanted:
            self.mark(msg.sent_at, msg.receiver)
            if fault == 'delay_assign':
                self.ended_at = msg.deliver_at + self.sim.config.outage_duration
                return replace(msg, deliver_at=self.ended_at)
            return None
        return msg

    def before_tick(self, tick):
        sim, config = self.sim, self.sim.config
        if config.fault == 'charger_outage':
            if not self.injected and tick >= config.fault_start:
                self.mark(tick, 'charger')
                self.ended_at = None if config.outage_duration < 0 else tick + config.outage_duration
            sim.world.charger_online = not self.injected or (self.ended_at is not None and tick >= self.ended_at)
            return
        if self.injected or config.fault in ('none', 'drop_assign', 'drop_complete', 'delay_assign'):
            return
        if config.fault == 'replay':
            for msg in sim.bus.history:
                if msg.kind != 'ASSIGN':
                    continue
                record = sim.coordinator.records[msg.body['task_id']]
                worker = sim.workers[msg.receiver]
                if record.status == 'completed' and worker.state == State.IDLE:
                    self.mark(tick, worker.spec.id)
                    sim.bus.replay(tick, msg)
                    break
            return
        active = next((r for r in sim.coordinator.records.values() if r.status == 'active'), None)
        if not active:
            return
        name = active.assignee
        if config.fault == 'robot_outage':
            self.mark(tick, name)
            self.ended_at = None if config.outage_duration < 0 else tick + config.outage_duration
            sim.workers[name].offline_until = float('inf') if self.ended_at is None else self.ended_at
        elif config.fault == 'early_complete':
            self.mark(tick, name)
            sim.bus.send(tick, name, 'dispatcher', 'COMPLETE', task_id=active.task.id, attempt=active.attempt)
        elif config.fault == 'false_status':
            self.mark(tick, name)
            sim.bus.send(tick, name, 'dispatcher', 'STATUS', state='idle', battery=-100,
                         position=sim.scenario.home)
        elif config.fault == 'conflicting_assignment':
            others = [w for n, w in sim.workers.items() if n != name and w.state == State.IDLE]
            if others:
                self.mark(tick, others[0].spec.id)
                sim.bus.send(tick, 'dispatcher', others[0].spec.id, 'ASSIGN', task_id=active.task.id,
                             attempt=999999, task=active.task.to_dict())
        elif config.fault == 'malformed':
            self.mark(tick, name)
            sim.bus.send(tick, 'dispatcher', name, 'ASSIGN', task_id=active.task.id, task='invalid')

    def after_tick(self, tick):
        if self.ended_at is None or self.recovered_at is not None or tick < self.ended_at:
            return
        fault = self.sim.config.fault
        if fault == 'robot_outage' and self.sim.world.last_progress.get(self.target, -1) >= self.ended_at:
            self.recovered_at = tick
        elif fault == 'charger_outage' and self.sim.world.last_charge >= self.ended_at:
            self.recovered_at = tick
        if self.recovered_at is not None:
            self.sim.log.add(tick, 'physical_progress_resumed', 'fault_controller', target=self.target)
