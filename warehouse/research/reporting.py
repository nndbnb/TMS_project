"""Aggregate recorded runs and export static figures; never invent measurements."""

import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
import shutil
from statistics import mean, stdev

METRICS = ('ticks', 'messages_sent', 'message_bytes', 'mean_assignment_delay', 'mean_tardiness',
           'mean_charge_wait', 'max_charge_wait', 'charge_wait_jain', 'charge_wait_std',
           'tasks_delivered', 'tasks_unfinished', 'false_completions', 'duplicate_deliveries',
           'recovery_ticks', 'retries', 'allocation_rounds')


def read_rows(path):
    with Path(path).open(encoding='utf-8', newline='') as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        for key, value in list(row.items()):
            if value in ('True', 'False'):
                row[key] = value == 'True'
            elif key in METRICS or key in ('seed', 'robots', 'tasks', 'invariant_violation_count'):
                row[key] = float(value) if value else None
        row['correct_run'] = (row['finished'] and row['tasks_delivered'] == int(row['tasks_total'])
                              and int(row['tasks_completed']) == int(row['tasks_total'])
                              and row['false_completions'] == 0 and row['duplicate_deliveries'] == 0
                              and row['invariant_violation_count'] == 0)
    return rows


def aggregate(rows, fields):
    groups = defaultdict(list)
    for row in rows:
        groups[tuple(row[k] for k in fields)].append(row)
    output = []
    for key, items in sorted(groups.items(), key=lambda x: str(x[0])):
        result = dict(zip(fields, key))
        result['runs'] = len(items)
        result['finished_rate'] = mean(r['finished'] for r in items)
        result['correct_rate'] = mean(r['correct_run'] for r in items)
        for metric in METRICS:
            values = [r[metric] for r in items if r.get(metric) is not None]
            result[metric + '_mean'] = mean(values) if values else None
            result[metric + '_sd'] = stdev(values) if len(values) > 1 else (0 if values else None)
        output.append(result)
    return output


def write_csv(path, rows):
    with path.open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def build(source, destination):
    source, destination = Path(source), Path(destination)
    all_rows = {}
    for lab in ('lr2', 'lr3', 'lr4'):
        folder = destination/lab
        folder.mkdir(parents=True, exist_ok=True)
        rows = read_rows(source/lab/'metrics.csv')
        all_rows[lab] = rows
        shutil.copyfile(source/lab/'metrics.csv', folder/'metrics.csv')
        shutil.copyfile(source/lab/'manifest.json', folder/'manifest.json')
        fields = ('robots', 'tasks', 'profile', 'allocation') if lab == 'lr2' else (
            ('robots', 'tasks', 'profile', 'charging') if lab == 'lr3' else ('profile', 'fault', 'allocation', 'protected'))
        write_csv(folder/'aggregate.csv', aggregate(rows, fields))
        # A concise index reconstructs every input through the versioned generator.
        index = json.loads((source/lab/'run_index.json').read_text(encoding='utf-8'))
        concise = [{k: r[k] for k in ('run_id', 'metadata', 'config', 'max_ticks', 'input_sha256')} for r in index]
        (folder/'run_index.json').write_text(json.dumps(concise, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    return all_rows


def figures(all_rows, folder):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    plt.rcParams.update({'font.family': 'DejaVu Sans', 'font.size': 10, 'axes.spines.top': False,
                         'axes.spines.right': False, 'svg.fonttype': 'none'})
    colors = ('#246e9e', '#d57928')
    groups = [(n, p) for n in (3, 10, 30) for p in ('light', 'burst', 'heterogeneous')]
    labels = [f'{n}\n{p}' for n, p in groups]
    fig, axes = plt.subplots(2, 1, figsize=(11, 7), layout='constrained')
    for ax, metric, ylabel in zip(axes, ('ticks', 'messages_sent'), ('Такты до готовности', 'Число сообщений')):
        for i, allocation in enumerate(('central', 'contract')):
            values, errors = [], []
            for n, p in groups:
                samples = [r[metric] for r in all_rows['lr2'] if r['robots'] == n and r['profile'] == p and r['allocation'] == allocation]
                values.append(mean(samples)); errors.append(stdev(samples) if len(samples) > 1 else 0)
            ax.bar([x+(i-.5)*.36 for x in range(9)], values, .36, yerr=errors,
                   color=colors[i], label=allocation, capsize=2)
        ax.set_xticks(range(9), labels)
        ax.set_ylabel(ylabel)
        ax.grid(axis='y', alpha=.2)
    axes[0].legend()
    seed_count = len({r['seed'] for r in all_rows['lr2']})
    fig.suptitle(f'ЛР2: среднее и стандартное отклонение по {seed_count} разным входам')
    for ext in ('svg', 'png'):
        fig.savefig(folder/f'lr2.{ext}', dpi=150)
    plt.close(fig)

    groups = [(n, p) for n in (3, 10, 30) for p in ('scarce', 'limited', 'ample')]
    fig, axes = plt.subplots(2, 1, figsize=(11, 7), layout='constrained')
    for ax, metric, ylabel in zip(axes, ('mean_charge_wait', 'charge_wait_jain'), ('Ожидание заявки, такты', 'Индекс Джейна по ожиданию')):
        for i, policy in enumerate(('fifo', 'priority')):
            values = [mean(r[metric] for r in all_rows['lr3'] if r['robots'] == n and r['profile'] == p and r['charging'] == policy) for n, p in groups]
            ax.bar([x+(i-.5)*.36 for x in range(9)], values, .36, color=colors[i], label=policy)
        ax.set_xticks(range(9), [f'{n}\n{p}' for n,p in groups]); ax.set_ylabel(ylabel)
        ax.grid(axis='y', alpha=.2)
    axes[0].legend(); axes[1].set_ylim(0, 1.05)
    fig.suptitle('ЛР3: одинаковый протокол зарядки, разные правила выбора')
    for ext in ('svg', 'png'):
        fig.savefig(folder/f'lr3.{ext}', dpi=150)
    plt.close(fig)

    faults = ('none', 'early_complete', 'replay', 'conflicting_assignment', 'drop_assign', 'drop_complete', 'robot_outage', 'charger_outage')
    fig, axes = plt.subplots(1, 2, figsize=(12, 5), layout='constrained')
    for i, protected in enumerate((False, True)):
        filtered = [r for r in all_rows['lr4'] if r['profile'] == 'temporary' and r['protected'] == protected]
        success = [mean(r['correct_run'] for r in filtered if r['fault'] == f)*100 for f in faults]
        wrong = [mean(r['false_completions']+r['duplicate_deliveries'] for r in filtered if r['fault'] == f) for f in faults]
        y = [j+(i-.5)*.36 for j in range(len(faults))]
        label = 'защита включена' if protected else 'исходные проверки'
        axes[0].barh(y, success, .36, color=colors[i], label=label)
        axes[1].barh(y, wrong, .36, color=colors[i], label=label)
    for ax in axes:
        ax.set_yticks(range(len(faults)), faults); ax.invert_yaxis(); ax.grid(axis='x', alpha=.2)
    axes[0].set_xlabel('Корректно завершённые прогоны, %'); axes[0].set_xlim(0, 110)
    axes[1].set_xlabel('Ложные завершения + дубли, в среднем за прогон')
    axes[0].legend(loc='lower right', fontsize=8)
    fig.suptitle('ЛР4: парные испытания на одинаковых входах и сценариях сбоев')
    for ext in ('svg', 'png'):
        fig.savefig(folder/f'lr4.{ext}', dpi=150)
    plt.close(fig)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Агрегирование реальных экспериментальных результатов')
    parser.add_argument('--source', type=Path, default=Path('output/experiments'))
    parser.add_argument('--destination', type=Path, default=Path('results'))
    parser.add_argument('--figures', action='store_true', help='Для графиков нужен matplotlib')
    args = parser.parse_args(argv)
    rows = build(args.source, args.destination)
    if args.figures:
        figures(rows, args.destination/'figures')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
