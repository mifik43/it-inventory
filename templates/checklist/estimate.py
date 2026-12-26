"""Импорт сметы открытия площадки в отдельный этап общего чек-листа."""
import csv
import io
import re

from models import ChecklistEstimate, ChecklistTask, db


def estimate_rows(source):
    rows = []
    for row in csv.reader(io.StringIO(source, newline=''), strict=True):
        if any(cell.strip() for cell in row):
            rows.append([' '.join(cell.split()) for cell in row] + [''] * max(0, 13 - len(row)))
    return rows


def parse_estimate(source):
    rows = estimate_rows(source)
    if not rows or not any(row[2] == 'Наименование работ' for row in rows):
        raise ValueError('Не найдена шапка сметы')
    stage = rows[0][1].split('/')[0].strip()
    if not stage or len(stage) > 100:
        raise ValueError('Проверьте название площадки в первой строке')

    tasks = []
    section = group = parent = parent_name = ''
    child = 0
    numbers = set()
    for row in rows:
        number, name, unit, quantity = row[1:5]
        if number.isdigit():
            section = name
            group = parent = ''
            continue
        if not section or not name:
            continue
        if not number and not any(row[3:12]):
            group = name
            continue
        if not number and parent:
            # Строки «в т.ч.» под забором и бортом бассейна.
            child += 1
            number = f'{parent}.{child}'
            name = f'{parent_name} — {name}'
        elif re.fullmatch(r'\d+\.\d+', number):
            parent, parent_name, child = number, name.removesuffix('в т.ч.').rstrip(' :'), 0
        else:
            raise ValueError(f'Некорректная позиция «{name}»')
        if number in numbers or len(number) > 50 or len(section) > 100:
            raise ValueError(f'Проверьте номер и раздел позиции {number}')
        numbers.add(number)
        comment = ' · '.join(filter(None, (group, f'{quantity} {unit}'.strip(), row[7])))
        tasks.append(ChecklistTask(stage=stage, category=section, task_number=number,
                                   task_description=name, comment=comment, status='Не начато'))
    if not tasks:
        raise ValueError('В смете нет позиций')
    return stage, tasks


def import_estimate(source):
    stage, tasks = parse_estimate(source)
    if db.session.get(ChecklistEstimate, stage) or ChecklistTask.query.filter_by(stage=stage).first():
        raise ValueError(f'Этап «{stage}» уже существует')
    # Исходник хранится отдельно от редактируемых задач. Итоги берём из файла
    # без пересчёта по округлённым ценам и повторного учёта вложенных строк.
    db.session.add(ChecklistEstimate(stage=stage, source=source))
    db.session.add_all(tasks)
    db.session.commit()
    return stage, len(tasks)


if __name__ == '__main__':
    import argparse
    from pathlib import Path
    from flask import Flask
    from config import Config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('csv', type=Path)
    args = parser.parse_args()
    app = Flask(__name__)
    app.config.from_object(Config)
    db.init_app(app)
    with app.app_context():
        ChecklistEstimate.__table__.create(db.engine, checkfirst=True)
        stage, count = import_estimate(args.csv.read_bytes().decode('utf-8-sig'))
        print(f'Добавлен этап «{stage}», задач {count}')
