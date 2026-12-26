"""Explicit opt-in worker for approved marketing publication jobs."""
import argparse
import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# An independent worker must not duplicate the web application's background services.
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'


def main():
    parser = argparse.ArgumentParser(description='Отправка подтверждённых публикаций Telegram / MAX')
    parser.add_argument('--watch', action='store_true', help='Проверять очередь каждые 15 секунд')
    args = parser.parse_args()
    from app import app
    from models import db
    logging.getLogger('urllib3.connectionpool').setLevel(logging.WARNING)
    from templates.marketing.publication_service import run_one
    from templates.marketing.publish_adapters import key_ready, worker_enabled

    with app.app_context():
        if db.engine.dialect.name != 'postgresql':
            parser.error('Для реальных отправок необходим PostgreSQL.')
    if not worker_enabled() or not key_ready():
        parser.error('Для запуска задайте MARKETING_PUBLISH_ENABLED=1 и MARKETING_PUBLISH_KEY.')
    while True:
        try:
            with app.app_context():
                worked = run_one()
        except Exception:
            # Raw exception strings may include a URL containing a token.
            print('Обработка очереди не завершена. Проверьте БД и настройки.', file=sys.stderr)
            if not args.watch:
                return 1
            worked = False
        if not args.watch:
            return 0
        if not worked:
            time.sleep(15)


if __name__ == '__main__':
    sys.exit(main())
