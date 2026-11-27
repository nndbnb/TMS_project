# Теория многоагентных систем — ЛР1–ЛР4

Модель складских перевозок: диспетчер распределяет задания, роботы проверяют ограничения,
перевозят грузы и заряжаются на общей станции. Склад — сетка без препятствий и столкновений.
Каждый рейс начинается на базе с полной батареей и заканчивается возвращением.

## Запуск

Нужен Python 3.11+. Симуляция, эксперименты и тесты работают без сторонних библиотек.

```bash
git clone https://github.com/nndbnb/TMS_project.git
cd TMS_project

# Исходная демонстрация ЛР1
python -m warehouse
python -m warehouse --step

# ЛР2: два механизма на одном сценарии
python -m warehouse.research --allocation central --output output/central
python -m warehouse.research --allocation contract --output output/contract

# ЛР3: одинаковый протокол, разные правила доступа к зарядке
python -m warehouse.research --charging fifo --output output/fifo
python -m warehouse.research --charging priority --output output/priority

# ЛР4: один сценарий сбоя с исходными проверками и с дополнительной защитой
python -m warehouse.research --fault drop_assign --protection off --max-ticks 800 --output output/unsafe
python -m warehouse.research --fault drop_assign --protection on --max-ticks 800 --output output/safe

# Все тесты
python -m unittest discover -s tests -v
```

В Linux при необходимости использовать `python3`, в Windows — `py -3.11`.
В PyCharm запускать модуль `warehouse` или `warehouse.research` из корня проекта.
У исследовательского режима также есть `--step`, `--verbose` и `--scenario путь.json`.
Все параметры доступны через `python -m warehouse.research --help`.

## Что показать

- **ЛР1:** роли и сообщения диспетчера/роботов; обычный и пошаговый запуск.
- **ЛР2:** `central` и `contract`; во втором режиме в трассе есть `CFP`, `PROPOSE`/`REFUSE`,
  затем `ASSIGN`, `ACCEPT` и `COMPLETE`. Сравнить время, сообщения и байты в `summary.json`.
- **ЛР3:** лучше взять вход с конкуренцией за зарядку, например
  `--scenario scenarios/arbitration.json`. Заявки `CHARGE_REQUEST`, разрешения
  `CHARGE_GRANT` и освобождения `CHARGE_RELEASE` одинаковы для обоих правил.
  На симметричном маленьком входе результаты могут совпасть; сравнение разных нагрузок — в отчёте.
- **ЛР4:** `early_complete` показывает ложное завершение, `replay` и
  `conflicting_assignment` — повторное выполнение; `drop_assign` и `drop_complete` —
  зависание без восстановления. Сравнить два значения `--protection` на одном входе.
  Также есть `false_status`, `delay_assign`, `robot_outage`, `charger_outage`, `malformed`.
  `--duration -1` задаёт постоянный отказ робота или станции.

Код выхода `0` означает завершение обработки сценария, `2` — остановку или достижение
предела тактов, `1` — ошибку входных данных. Для оценки успешности смотреть также
`tasks_delivered`, `tasks_failed`, `tasks_unfinished`, `false_completions` и `duplicate_deliveries`.
В опыте без защиты с потерей назначения код `2` ожидаем.

## Результаты и воспроизведение

Каждый исследовательский запуск сохраняет `scenario.json`, `config.json`, `summary.json`
и `trace.jsonl.gz`. Первые два файла позволяют повторить точный вход и настройки:

```bash
python -m warehouse.research --scenario output/safe/scenario.json --config output/safe/config.json --max-ticks 800 --output output/replay

# Все исследования: 10 разных seed на каждый набор условий
python -m warehouse.research.experiments all --seeds 10 --output output/experiments

# Отдельно: заменить all на lr2, lr3 или lr4
# Агрегаты без внешних библиотек
python -m warehouse.research.reporting --source output/experiments --destination results

# Графики: matplotlib нужен только для этого шага
python -m pip install -r requirements-analysis.txt
python -m warehouse.research.reporting --source output/experiments --destination results --figures
```

В [results/](results/) находятся исходные метрики всех прогонов, агрегаты, параметры,
контрольные суммы и графики. Полные трассы всех новых запусков сохраняются в
`output/experiments/<lr>/runs/<run_id>/`, рядом с точными входами и итогами.
Каждый запуск в ту же папку заменяет файлы. Для сохранения разных серий использовать разные `--output`.
В больших сериях снимки состояния записываются раз в 10 тактов; сообщения и физические действия — все.

`message_bytes` — объём UTF-8 JSON-оболочек, а не реальный сетевой трафик.
`mean_charge_wait` — ожидание от получения заявки арбитром до выдачи разрешения;
`charge_wait_ticks` дополнительно включает ожидание сообщений у робота.
При постоянном отказе остановка по горизонту не означает успешного восстановления.

## Отчёты

- [ЛР1 — спецификация и архитектура](docs/REPORT_LR1.md).
- [ЛР2 — распределение задач и координация](docs/REPORT_LR2.md).
- [ЛР3 — разрешение ресурсного конфликта](docs/REPORT_LR3.md).
- [ЛР4 — диверсионные испытания и надёжность](docs/REPORT_LR4.md).

Отчёты содержат исследования и выводы. Исходники, входные сценарии и демонстрация находятся отдельно.

## Структура

| Путь | Назначение |
|---|---|
| `warehouse/model.py`, `warehouse/strategies.py` | Общие типы, длина рейса и проверка допустимости |
| `warehouse/agents.py`, `simulation.py`, `protocol.py`, `environment.py` | Исходный режим ЛР1 |
| `warehouse/research/coordinator.py` | Диспетчеризация и контрактная сеть |
| `warehouse/research/actors.py` | Роботы и арбитр зарядки |
| `warehouse/research/world.py` | Физические действия и достоверный учёт доставки |
| `warehouse/research/transport.py`, `faults.py`, `engine.py` | Сообщения, внесение сбоев, такты и метрики |
| `warehouse/research/experiments.py`, `reporting.py` | Серии экспериментов, агрегаты и графики |
| `scenarios/`, `tests/`, `results/` | Демонстрационные входы, проверки и экспериментальные данные |

Атаки моделируются внутри симуляции. Доверенный учёт среды не является криптографической
защитой или изоляцией от произвольного Python-кода в том же процессе.
