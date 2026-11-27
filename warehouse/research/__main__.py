import argparse
import json
from pathlib import Path
import sys
from ..model import Scenario
from .engine import StudyConfig, StudySimulation
from .faults import FAULTS


def main(argv=None):
    parser = argparse.ArgumentParser(description='ЛР2–ЛР4: распределение, арбитраж, сбои')
    parser.add_argument('--scenario', type=Path, default=Path(__file__).resolve().parents[2] / 'scenarios' / 'baseline.json')
    parser.add_argument('--config', type=Path, help='Точные параметры из сохранённого прогона')
    parser.add_argument('--allocation', choices=['central', 'contract'], default='central')
    parser.add_argument('--charging', choices=['fifo', 'priority'], default='fifo')
    parser.add_argument('--protection', choices=['on', 'off'], default='on')
    parser.add_argument('--fault', choices=FAULTS, default='none')
    parser.add_argument('--duration', type=int, default=40, help='Длительность сбоя; -1 — постоянный отказ')
    parser.add_argument('--max-ticks', type=int, default=10000)
    parser.add_argument('--output', type=Path, default=Path('output/research'))
    parser.add_argument('--step', action='store_true')
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args(argv)
    simulation = None
    try:
        config = (StudyConfig(**json.loads(args.config.read_text(encoding='utf-8'))) if args.config else
                  StudyConfig(allocation=args.allocation, charging=args.charging,
                              protected=args.protection == 'on', fault=args.fault, outage_duration=args.duration))
        simulation = StudySimulation(Scenario.load(args.scenario), config)
        def display(sim):
            if args.step or args.verbose:
                workers = ' | '.join(f'{name}: {w.state}, E={w.body.energy}, pos={w.body.position}'
                                     for name, w in sim.workers.items())
                print(f't={sim.tick-1}: {workers}')
            if args.step and not sim.finished and input('Enter — следующий такт, q — выход: ').lower() == 'q':
                raise KeyboardInterrupt
        try:
            simulation.run(args.max_ticks, display)
        except (KeyboardInterrupt, EOFError):
            print('Остановлено; промежуточный результат сохраняется.')
        simulation.save(args.output)
        print(json.dumps(simulation.summary(), ensure_ascii=False, indent=2))
        print(f'Результаты: {args.output.resolve()}')
        return 0 if simulation.finished else 2
    except (OSError, TypeError, ValueError, KeyError) as error:
        print(f'Ошибка: {error}', file=sys.stderr)
        return 1
    finally:
        if simulation:
            simulation.log.close()


if __name__ == '__main__':
    raise SystemExit(main())
