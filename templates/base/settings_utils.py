from templates.base.database_helper import db
from models import SystemSettings

# Значения по умолчанию для всех настроек
DEFAULT_SETTINGS = {
    'registration_enabled': 'false',   # открыта ли регистрация
    'registration_requires_approval': 'true',  # требуется ли подтверждение админа
    'default_role_on_register': 'user',  # роль по умолчанию при регистрации
    'default_organization_on_register': '',  # id организации по умолчанию (пусто = без организации)
}


def get_setting(key, default=None):
    """Возвращает значение настройки или значение по умолчанию."""
    if default is None:
        default = DEFAULT_SETTINGS.get(key)
    row = SystemSettings.query.filter_by(key=key).first()
    return row.value if row else default


def set_setting(key, value, user_id=None):
    """Сохраняет настройку."""
    row = SystemSettings.query.filter_by(key=key).first()
    if row:
        row.value = str(value)
        row.updated_by = user_id
    else:
        row = SystemSettings(key=key, value=str(value), updated_by=user_id)
        db.session.add(row)
    db.session.commit()


def get_bool_setting(key, default=False):
    val = get_setting(key)
    if val is None:
        return default
    return str(val).lower() in ('true', '1', 'yes', 'on')


def is_registration_enabled():
    return get_bool_setting('registration_enabled', False)


def is_registration_requires_approval():
    return get_bool_setting('registration_requires_approval', True)


def ensure_default_settings():
    """Создаёт записи для всех настроек, если их ещё нет."""
    created = 0
    for key, value in DEFAULT_SETTINGS.items():
        if not SystemSettings.query.filter_by(key=key).first():
            db.session.add(SystemSettings(key=key, value=value))
            created += 1
    if created:
        db.session.commit()
    return created