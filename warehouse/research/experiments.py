"""Paired input experiments. No external packages are required to reproduce data."""

import argparse
import csv
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import random
import sys
from ..model import Scenario
from .engine import StudyConfig, StudySimulation

SIZES = ((3, 20), (10, 100), (30, 300))
PROFILES = ('light', 'burst', 'heterogeneous')
RESOURCE_PROFILES = ('scarce', 'limited', 'ample')
STUDY_FAULTS = ('none', 'false_status', 'early_complete', 'replay', 'conflicting_assignment',
                'drop_assign', 'delay_assign', 'drop_complete', 'robot_outage', 'charger_outage', 'malformed')


def generate(seed, robots=3, tasks=20, profile='burst', resource=None):
    rng = random.Random(seed)
    specs = [{'id': f'R{i+1:02d}', 'capacity': (2, 5, 8)[i % 3],
              'battery': (60, 90, 120)[i % 3]} for i in range(robots)]
    items = []
    for i in range(tasks):
        release = i * 12 if profile == 'light' else (i // robots * 6 if profile == 'heterogeneous' else 0)
        pickup = [rng.randrange(12), rng.randrange(8)]
        dropoff = [rng.randrange(12), rng.randrange(8)]
        items.append(dict(id=f'T{i+1:03d}', pickup=pickup, dropoff=dropoff, weight=rng.randint(1, 8),
                          release=release, priority=rng.randrange(3), deadline=release + 60))
    slots, rate = max(1, robots // 3), 3
    if resource == 'scarce':
        slots, rate = 1, 1
    elif resource == 'limited':
        slots, rate = max(1, robots // 5), 2
    elif resource == 'ample':
        slots, rate = robots, 4
    return Scenario.from_dict(dict(name=f'{profile}-n{robots}-q{tasks}-s{seed}-{resource or "default"}',
                                   width=12, height=8, home=[0, 0], reserve=2,
                                   charger_slots=slots, charge_rate=rate, robots=specs, tasks=items))


def fault_scenario(seed):
    data = asdict(generate(seed, robots=3, tasks=8, profile='heterogeneous', resource='scarce'))
    for i, task in enumerate(data['tasks']):
        task['priority'] = 0
        task['release'] = 0 if i == 0 else 70 + (i-1)*3
        task['deadline'] = task['release'] + 100
    data['tasks'][0].update(pickup=[2, 1], dropoff=[9, 6], weight=1)
    data['name'] = f'faults-s{seed}'
    return Scenario.from_dict(data)


def cases(lab, seeds):
    common = StudyConfig(snapshot_interval=10)
    if lab == 'lr2':
        for n, count in SIZES:
            for profile in PROFILES:
                for seed in seeds:
                    scenario = generate(seed, n, count, profile)
                    for mechanism in ('central', 'contract'):
                        yield dict(lab=lab, robots=n, tasks=count, profile=profile, seed=seed), scenario, replace(common, allocation=mechanism), 20000
    elif lab == 'lr3':
        for n, count in SIZES:
            for resource in RESOURCE_PROFILES:
                for seed in seeds:
                    scenario = generate(seed, n, count, 'burst', resource)
                    for policy in ('fifo', 'priority'):
                        yield dict(lab=lab, robots=n, tasks=count, profile=resource, seed=seed), scenario, replace(common, charging=policy), 20000
    elif lab == 'lr4':
        for seed in seeds:
            scenario = fault_scenario(seed)
            for allocation in ('central', 'contract'):
                for protected in (False, True):
                    for fault in STUDY_FAULTS:
                        yield dict(lab=lab, robots=3, tasks=8, profile='temporary', seed=seed), scenario, replace(common, allocation=allocation, charging='priority', protected=protected, fault=fault), 800
                    for fault in ('robot_outage', 'charger_outage'):
                        yield dict(lab=lab, robots=3, tasks=8, profile='permanent', seed=seed), scenario, replace(common, allocation=allocation, charging='priority', protected=protected, fault=fault, outage_duration=-1), 800
    else:
        raise ValueError('Unknown laboratory')


def numeric_row(metadata, result, config, run_id, limit):
    excluded = {'scenario', 'config', 'tasks', 'robots', 'messages_by_kind', 'invariant_violations'}
    row = {**metadata, 'run_id': run_id, 'allocation': config.allocation, 'charging': config.charging,
           'protected': config.protected, 'fault': config.fault, 'max_ticks': limit}
    row.update({k: v for k, v in result.items() if k not in excluded})
    row['invariant_violation_count'] = len(result['invariant_violations'])
    return row


def run_suite(lab, output, seeds):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    rows, index = [], []
    for i, (metadata, scenario, config, limit) in enumerate(cases(lab, seeds)):
        run_id = f'{lab}-{i:04d}'
        directory = output / 'runs' / run_id
        directory.mkdir(parents=True, exist_ok=True)
        simulation = StudySimulation(scenario, config, directory / 'trace.jsonl.gz', retain_trace=False)
        try:
            result = simulation.run(limit)
            simulation.save(directory)
        finally:
            simulation.log.close()
        if config.fault != 'none' and not result['fault_injected']:
            raise RuntimeError(f'Fault not exercised: {run_id} {config.fault}')
        row = numeric_row(metadata, result, config, run_id, limit)
        rows.append(row)
        index.append(dict(run_id=run_id, metadata=metadata, config=asdict(config), scenario=asdict(scenario),
                          max_ticks=limit, input_sha256=result['input_sha256']))
        if (i+1) % 10 == 0:
            print(f'{lab}: {i+1} runs', flush=True)
    with (output / 'metrics.csv').open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    (output / 'run_index.json').write_text(json.dumps(index, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    manifest = dict(lab=lab, seeds=seeds, runs=len(rows), python=sys.version,
                    trace='Every message and physical action; snapshots every 10 ticks',
                    sha256_metrics=hashlib.sha256((output / 'metrics.csv').read_bytes()).hexdigest())
    source_root = Path(__file__).resolve().parents[1]
    manifest['source_sha256'] = {
        str(p.relative_to(source_root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(source_root.rglob('*.py')) if p.name != 'reporting.py'}
    (output / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description='Воспроизводимые эксперименты ЛР2–ЛР4')
    parser.add_argument('lab', choices=['lr2', 'lr3', 'lr4', 'all'])
    parser.add_argument('--seeds', type=int, default=10, help='Количество разных входов: seed=0..N-1')
    parser.add_argument('--output', type=Path, default=Path('output/experiments'))
    args = parser.parse_args(argv)
    if args.seeds < 1:
        parser.error('--seeds must be positive')
    for lab in ('lr2', 'lr3', 'lr4') if args.lab == 'all' else (args.lab,):
        rows = run_suite(lab, args.output / lab, list(range(args.seeds)))
        print(f'{lab}: complete, {len(rows)} runs, results: {args.output/lab}', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
