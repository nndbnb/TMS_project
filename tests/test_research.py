"""Protocol, physical safety, recovery and reproducibility checks for labs 2–4."""

from dataclasses import asdict, replace
import gzip
import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from warehouse.model import Scenario, State
from warehouse.research.actors import ChargeRequest
from warehouse.research.engine import StudyConfig, StudySimulation
from warehouse.research.experiments import cases, fault_scenario, generate, numeric_row
from warehouse.research.reporting import read_rows

ROOT = Path(__file__).resolve().parents[1]


def small():
    return Scenario.from_dict(dict(name='small', width=5, height=5, home=[0, 0], reserve=2,
                                   charger_slots=1, charge_rate=3,
                                   robots=[dict(id='r1', capacity=3, battery=20)],
                                   tasks=[dict(id='t1', pickup=[1, 0], dropoff=[2, 0], weight=2)]))


class ResearchProtocols(unittest.TestCase):
    def test_both_mechanisms_deliver_once_and_restore_readiness(self):
        for allocation in ('central', 'contract'):
            with self.subTest(allocation=allocation):
                sim = StudySimulation(generate(3, 3, 12), StudyConfig(allocation=allocation))
                result = sim.run()
                self.assertTrue(result['finished'])
                self.assertEqual(result['tasks_delivered'], 12)
                self.assertEqual(result['tasks_completed'], 12)
                self.assertEqual(result['duplicate_deliveries'], 0)
                self.assertEqual(result['invariant_violations'], [])
                self.assertTrue(all(w.state == State.IDLE for w in sim.workers.values()))

    def test_contract_net_has_real_bid_round_before_award(self):
        sim = StudySimulation(small(), StudyConfig(allocation='contract'))
        result = sim.run()
        sent = [e['message'] for e in sim.log.events if e['event'] == 'message_sent']
        kinds = [m['kind'] for m in sent]
        self.assertLess(kinds.index('CFP'), kinds.index('PROPOSE'))
        self.assertLess(kinds.index('PROPOSE'), kinds.index('ASSIGN'))
        self.assertGreater(result['allocation_rounds'], 0)
        self.assertGreater(result['messages_sent'], StudySimulation(small()).run()['messages_sent'])
        for msg in sent:
            self.assertEqual(msg['deliver_at'] - msg['sent_at'], 1)

    def test_concurrent_bid_rounds_cannot_double_assign_robot(self):
        data = asdict(small())
        data['tasks'] = [{**data['tasks'][0], 'id': f't{i}'} for i in range(10)]
        result = StudySimulation(Scenario.from_dict(data), StudyConfig(allocation='contract')).run()
        self.assertTrue(result['finished'])
        self.assertEqual(result['tasks_delivered'], 10)
        self.assertEqual(result['invariant_violations'], [])

    def test_release_priority_capacity_and_energy(self):
        data = asdict(small())
        data['tasks'] = [dict(id='later', pickup=[1, 0], dropoff=[2, 0], weight=2, release=30),
                         dict(id='heavy', pickup=[1, 0], dropoff=[2, 0], weight=4),
                         dict(id='far', pickup=[4, 4], dropoff=[4, 4], weight=2)]
        data['robots'][0]['battery'] = 8
        for mechanism in ('central', 'contract'):
            result = StudySimulation(Scenario.from_dict(data), StudyConfig(allocation=mechanism)).run()
            self.assertEqual(result['tasks_unassignable'], 2)
            self.assertEqual(result['tasks_delivered'], 1)
            later = next(t for t in result['tasks'] if t['id'] == 'later')
            self.assertGreaterEqual(later['first_assigned_at'], 30)

    def test_empty_workload_finishes(self):
        data = asdict(small())
        data['tasks'] = []
        result = StudySimulation(Scenario.from_dict(data)).run()
        self.assertTrue(result['finished'])
        self.assertEqual(result['tasks_completed'], 0)

    def test_priority_arbiter_changes_selection_and_age_can_override_urgency(self):
        sim = StudySimulation(generate(0), StudyConfig(charging='priority'))
        a, b = list(sim.workers)[:2]
        sim.arbiter.queue = {a: ChargeRequest(a, 1, 5, 0.9, 1), b: ChargeRequest(b, 1, 5, 0.1, 2)}
        sim.arbiter.step(5)
        self.assertIn(b, sim.arbiter.owners)
        sim.arbiter.owners.clear()
        sim.arbiter.queue = {a: ChargeRequest(a, 1, 0, 0.9, 1), b: ChargeRequest(b, 1, 30, 0.1, 2)}
        sim.arbiter.step(30)
        self.assertIn(a, sim.arbiter.owners)

    def test_fifo_arbiter_ignores_battery_priority(self):
        sim = StudySimulation(generate(0), StudyConfig(charging='fifo'))
        a, b = list(sim.workers)[:2]
        sim.arbiter.queue = {a: ChargeRequest(a, 1, 5, 0.9, 1), b: ChargeRequest(b, 1, 5, 0.1, 2)}
        sim.arbiter.step(5)
        self.assertIn(a, sim.arbiter.owners)

    def test_charge_retries_preserve_arrival_and_do_not_duplicate(self):
        sim = StudySimulation(generate(0))
        sim.world.charger_online = False
        name = next(iter(sim.workers))
        for tick in (0, 3):
            sim.bus.send(tick, name, 'arbiter', 'CHARGE_REQUEST', request_id=1, battery_ratio=0.5)
            sim.bus.deliver(tick+1)
            sim.arbiter.step(tick+1)
        self.assertEqual(len(sim.arbiter.queue), 1)
        self.assertEqual(sim.arbiter.queue[name].arrived_at, 1)

    def test_station_capacity_and_real_competition(self):
        for charging in ('fifo', 'priority'):
            result = StudySimulation(generate(4, 3, 12, resource='scarce'), StudyConfig(charging=charging)).run()
            self.assertTrue(result['finished'])
            self.assertEqual(result['max_charger_owners'], 1)
            self.assertGreater(result['max_charge_wait'], 0)
            self.assertGreater(result['charge_wait_jain'], 0)
            self.assertLessEqual(result['charge_wait_jain'], 1.00000001)


class ResearchFaults(unittest.TestCase):
    def execute(self, fault, protected=True, allocation='central', duration=40):
        sim = StudySimulation(fault_scenario(0), StudyConfig(fault=fault, protected=protected,
                                                           allocation=allocation, outage_duration=duration))
        return sim, sim.run(800)

    def test_early_complete_is_detected_using_physical_receipt(self):
        _, unsafe = self.execute('early_complete', False)
        _, safe = self.execute('early_complete', True)
        self.assertGreater(unsafe['false_completions'], 0)
        self.assertEqual(safe['false_completions'], 0)
        self.assertTrue(safe['finished'])

    def test_replay_does_not_repeat_delivery_with_protection(self):
        _, unsafe = self.execute('replay', False)
        sim, safe = self.execute('replay', True)
        self.assertGreater(unsafe['duplicate_deliveries'], 0)
        self.assertEqual(safe['duplicate_deliveries'], 0)
        self.assertGreater(sim.log.counts['replay_blocked'], 0)

    def test_conflicting_assignment_requires_current_grant(self):
        _, unsafe = self.execute('conflicting_assignment', False)
        _, safe = self.execute('conflicting_assignment', True)
        self.assertGreater(unsafe['duplicate_deliveries'], 0)
        self.assertEqual(safe['duplicate_deliveries'], 0)
        self.assertEqual(safe['invariant_violations'], [])

    def test_lost_assignment_and_result_are_recovered(self):
        for allocation in ('central', 'contract'):
            for fault in ('drop_assign', 'drop_complete'):
                with self.subTest(allocation=allocation, fault=fault):
                    _, unsafe = self.execute(fault, False, allocation)
                    _, safe = self.execute(fault, True, allocation)
                    self.assertFalse(unsafe['finished'])
                    self.assertTrue(safe['finished'])
                    self.assertEqual(safe['tasks_delivered'], 8)

    def test_delayed_old_assignment_is_revoked_before_retry(self):
        sim, result = self.execute('delay_assign')
        self.assertTrue(result['finished'])
        self.assertGreater(result['retries'], 0)
        self.assertEqual(result['duplicate_deliveries'], 0)
        self.assertGreater(sim.log.counts['blocked_assignment'], 0)

    def test_invalid_status_and_payload_are_contained(self):
        for fault in ('false_status', 'malformed'):
            sim, result = self.execute(fault)
            self.assertTrue(result['finished'])
            self.assertTrue(result['fault_injected'])
            self.assertGreater(sim.log.counts['ignored_message'], 0)

    def test_offline_robot_keeps_its_cargo_until_it_resumes(self):
        sim, result = self.execute('robot_outage')
        self.assertTrue(result['finished'])
        self.assertEqual(result['duplicate_deliveries'], 0)
        start, end = result['fault_started_at'], result['fault_ended_at']
        target = sim.faults.target
        self.assertFalse(any(e['actor'] == target and e['event'] == 'moved' and start <= e['tick'] < end
                             for e in sim.log.events))
        self.assertGreater(sim.log.counts['mission_stalled'], 0)
        self.assertIsNotNone(result['recovery_ticks'])

    def test_temporary_charger_failure_suspends_energy_and_recovers(self):
        sim, result = self.execute('charger_outage')
        self.assertTrue(result['finished'])
        start, end = result['fault_started_at'], result['fault_ended_at']
        self.assertFalse(any(e['event'] == 'charged' and start <= e['tick'] < end for e in sim.log.events))
        self.assertIsNotNone(result['recovery_ticks'])

    def test_outage_after_pickup_keeps_cargo_and_does_not_create_second_mission(self):
        sim = StudySimulation(small())
        while sim.world.bodies['r1'].cargo is None:
            sim.step()
        old_attempt = sim.coordinator.records['t1'].attempt
        resume_at = sim.tick + 40
        sim.workers['r1'].offline_until = resume_at
        while sim.tick < resume_at:
            sim.step()
            self.assertEqual(sim.world.bodies['r1'].cargo, 't1')
            self.assertEqual(sim.coordinator.records['t1'].attempt, old_attempt)
            self.assertEqual(sim.world.deliveries, [])
        result = sim.run(200)
        self.assertTrue(result['finished'])
        self.assertEqual(result['tasks_delivered'], 1)
        self.assertEqual(result['duplicate_deliveries'], 0)

    def test_permanent_failure_is_bounded_and_not_reported_as_success(self):
        for fault in ('robot_outage', 'charger_outage'):
            _, result = self.execute(fault, duration=-1)
            self.assertFalse(result['finished'])
            self.assertEqual(result['ticks'], 800)
            self.assertEqual(result['false_completions'], 0)
            self.assertEqual(result['duplicate_deliveries'], 0)

    def test_missing_ack_does_not_reassign_robot_already_carrying_task(self):
        sim = StudySimulation(small())
        original = sim.bus.interceptor
        sim.bus.interceptor = lambda msg: None if msg.kind == 'ACCEPT' else original(msg)
        result = sim.run()
        self.assertTrue(result['finished'])
        self.assertEqual(result['tasks_delivered'], 1)
        self.assertEqual(result['tasks'][0]['attempts'], 1)

    def test_lost_charge_grant_and_release_are_repaired(self):
        for kind in ('CHARGE_GRANT', 'CHARGE_RELEASE'):
            sim = StudySimulation(small())
            dropped = set()
            def intercept(msg):
                if msg.kind == kind and kind not in dropped:
                    dropped.add(kind)
                    return None
                return msg
            sim.bus.interceptor = intercept
            result = sim.run(100)
            self.assertIn(kind, dropped)
            self.assertTrue(result['finished'])

    def test_retry_budget_is_finite(self):
        sim = StudySimulation(small())
        sim.bus.interceptor = lambda msg: None if msg.kind == 'ASSIGN' else msg
        result = sim.run(200)
        self.assertTrue(result['finished'])
        self.assertEqual(result['tasks_failed'], 1)
        self.assertEqual(result['tasks_delivered'], 0)
        self.assertEqual(result['tasks'][0]['attempts'], sim.config.max_attempts)


class ResearchReproducibility(unittest.TestCase):
    def test_reporting_does_not_call_forged_completion_a_correct_run(self):
        config = StudyConfig(fault='early_complete', protected=False)
        result = StudySimulation(fault_scenario(0), config).run(800)
        self.assertTrue(result['finished'])
        self.assertEqual(result['tasks_delivered'], result['tasks_total'])
        row = numeric_row(dict(seed=0, robots=3, tasks=8), result, config, 'test', 800)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'metrics.csv'
            with path.open('w', newline='', encoding='utf-8') as f:
                writer = csv.DictWriter(f, fieldnames=list(row))
                writer.writeheader()
                writer.writerow(row)
            self.assertFalse(read_rows(path)[0]['correct_run'])

    def test_deterministic_inputs_traces_and_summaries(self):
        first, second = StudySimulation(generate(7)), StudySimulation(generate(7))
        self.assertEqual(first.run(), second.run())
        self.assertEqual(first.log.events, second.log.events)
        self.assertNotEqual(asdict(generate(7)), asdict(generate(8)))

    def test_experiment_pairs_have_identical_physical_input(self):
        for lab in ('lr2', 'lr3'):
            inputs = list(cases(lab, [0]))
            for i in range(0, len(inputs), 2):
                self.assertEqual(asdict(inputs[i][1]), asdict(inputs[i+1][1]))
                a, b = asdict(inputs[i][2]), asdict(inputs[i+1][2])
                changed = {k for k in a if a[k] != b[k]}
                self.assertEqual(changed, {'allocation'} if lab == 'lr2' else {'charging'})

    def test_fault_scripts_are_identical_for_both_protection_modes(self):
        items = list(cases('lr4', [0]))
        self.assertEqual(len(items), 52)
        grouped = {}
        for meta, scenario, config, limit in items:
            key = (config.allocation, config.fault, meta['profile'])
            grouped.setdefault(key, []).append((scenario, config, limit))
        for pair in grouped.values():
            self.assertEqual(asdict(pair[0][0]), asdict(pair[1][0]))
            self.assertEqual(asdict(replace(pair[0][1], protected=True)), asdict(pair[1][1]))

    def test_streamed_trace_and_saved_config_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            sim = StudySimulation(small(), trace_path=path/'trace.jsonl.gz', retain_trace=False)
            expected = sim.run()
            sim.save(path)
            with gzip.open(path/'trace.jsonl.gz', 'rt', encoding='utf-8') as f:
                events = [json.loads(line) for line in f]
            self.assertEqual(events[0]['event'], 'configuration')
            self.assertTrue(any(e['event'] == 'delivered' for e in events))
            replay = StudySimulation(Scenario.load(path/'scenario.json'),
                                     StudyConfig(**json.loads((path/'config.json').read_text())))
            self.assertEqual(expected, replay.run())

    def test_invalid_configuration_and_reserved_id(self):
        for kwargs in ({'allocation': 'bad'}, {'bid_window': 1}, {'max_attempts': 0},
                       {'outage_duration': 0}, {'snapshot_interval': 0}, {'protected': 'on'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                StudyConfig(**kwargs)
        data = asdict(small())
        data['robots'][0]['id'] = 'arbiter'
        with self.assertRaises(ValueError):
            StudySimulation(Scenario.from_dict(data))

    def test_research_cli_and_bounded_failure_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            command = [sys.executable, '-m', 'warehouse.research', '--allocation', 'contract', '--output', directory]
            result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((Path(directory)/'trace.jsonl.gz').is_file())
            result = subprocess.run(command + ['--max-ticks', '1'], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)


if __name__ == '__main__':
    unittest.main()
