"""Offline migration. Dry run by default; never starts the web application."""
import argparse
from flask import Flask
from config import config
from models import PasswordEntry, PasswordHistory, Provider, db
from templates.password_manager.crypto import PREFIX, decrypt_legacy, decrypt_password, encrypt_password, vault_cipher


def migrate(apply=False):
    vault_cipher()
    count = 0
    try:
        for model, field in ((PasswordEntry, 'password_encrypted'), (PasswordHistory, 'old_password_encrypted'),
                             (Provider, 'lk_password_encrypted')):
            for row in model.query.order_by(model.id).yield_per(100):
                value = getattr(row, field)
                if model is Provider and not value:
                    continue
                try:
                    if value.startswith(PREFIX):
                        decrypt_password(value)
                        continue
                    setattr(row, field, encrypt_password(decrypt_legacy(value)))
                except ValueError as exc:
                    raise ValueError(f'Не удалось проверить {model.__tablename__}, ID {row.id}') from exc
                count += 1
        if apply:
            db.session.commit()
        else:
            db.session.rollback()
        return count
    except Exception:
        db.session.rollback()
        raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    app = Flask(__name__)
    app.config.from_object(config)
    db.init_app(app)
    with app.app_context():
        print('Записано:' if args.apply else 'К миграции:', migrate(args.apply))
