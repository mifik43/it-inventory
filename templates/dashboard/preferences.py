"""Per-account dashboard appearance; authorization is calculated before applying it."""
from hmac import compare_digest

from flask import abort, request, session
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from models import DashboardPreference, db
from templates.base.module_registry import is_module_enabled

WIDGET_LABELS = {
    'quick_actions': 'Быстрые действия',
    'favorites': 'Избранные разделы',
    'news': 'Последние новости',
    'devices': 'Карточки и статистика устройств',
    'providers': 'Карточки провайдеров и расходы',
    'guest_wifi': 'Карточки и статистика гостевого Wi-Fi',
    'cubes': 'Лицензии программ и расходы',
    'shifts': 'График смен',
    'users': 'Количество пользователей',
    'articles': 'Количество статей',
    'notes': 'Количество заметок',
}


def available_widgets(access, quick_actions, global_admin):
    keys = {'favorites'}
    if quick_actions:
        keys.add('quick_actions')
    if is_module_enabled('news'):
        keys.add('news')
    keys.update(key for key in ('devices', 'providers', 'guest_wifi', 'cubes', 'shifts') if access.get(key))
    if global_admin:
        keys.update(key for key in ('users', 'articles', 'notes') if access.get(key))
    return {key: label for key, label in WIDGET_LABELS.items() if key in keys}


def hidden_widgets(user_id):
    row = db.session.get(DashboardPreference, user_id)
    values = row.hidden_widgets if row else []
    if not isinstance(values, list):
        return set()
    return {key for key in values if isinstance(key, str) and key in WIDGET_LABELS}


def apply_preferences(access, hidden):
    # Only reduce authorized data queries. The separate operational summary
    # continues to report critical events, independently of these display choices.
    return {key: allowed and key not in hidden for key, allowed in access.items()}


def save_preferences(user_id, available):
    token = request.form.get('csrf_token', '')
    if not token or not token.isascii() or not compare_digest(token, session.get('browser_csrf_token', '')):
        abort(400, description='Обновите страницу перед повторной отправкой.')
    action = request.form.get('action')
    if action == 'reset':
        hidden = set()
    elif action == 'save':
        visible = request.form.getlist('widgets')
        if len(visible) > len(available) or len(visible) != len(set(visible)) or set(visible) - available.keys():
            abort(400, description='Набор доступных виджетов изменился. Обновите страницу.')
        # Preserve old preferences for a temporarily disabled module or role.
        hidden = (hidden_widgets(user_id) - available.keys()) | (available.keys() - set(visible))
    else:
        abort(400)
    insert = (pg_insert if db.session.get_bind().dialect.name == 'postgresql' else sqlite_insert)
    stmt = insert(DashboardPreference).values(user_id=user_id, hidden_widgets=sorted(hidden))
    db.session.execute(stmt.on_conflict_do_update(
        index_elements=[DashboardPreference.user_id],
        set_={'hidden_widgets': stmt.excluded.hidden_widgets},
    ))
    db.session.commit()
