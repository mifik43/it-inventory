from templates.base.database_helper import db
from models import OrganizationHistory

# Отображаемые названия полей
FIELD_LABELS = {
    'name': 'Краткое название',
    'full_name': 'Полное наименование',
    'type': 'Тип',
    'inn': 'ИНН',
    'ogrn': 'ОГРН',
    'kpp': 'КПП',
    'okpo': 'ОКПО',
    'okved': 'ОКВЭД',
    'contact_person': 'Контактное лицо',
    'phone': 'Телефон',
    'email': 'Email',
    'website': 'Сайт',
    'address': 'Юридический адрес',
    'actual_address': 'Фактический адрес',
    'bank_name': 'Наименование банка',
    'bank_bik': 'БИК',
    'bank_account': 'Расчётный счёт',
    'bank_corr_account': 'Корр. счёт',
    'notes': 'Примечания',
    'parent_id': 'Родительская организация',
}

# Поля, которые нужно отслеживать
TRACKED_FIELDS = list(FIELD_LABELS.keys())


def _normalize(value):
    """Приводим значение к строке для сравнения."""
    if value is None:
        return ''
    return str(value).strip()


def log_organization_create(org, user_id):
    """Логирует создание организации."""
    entry = OrganizationHistory(
        organization_id=org.id,
        user_id=user_id,
        field_name='__create__',
        field_label='Создание организации',
        old_value=None,
        new_value=org.name,
        change_type='create',
    )
    db.session.add(entry)


def log_organization_delete(org, user_id):
    """Логирует удаление организации (до удаления записи)."""
    entry = OrganizationHistory(
        organization_id=org.id,
        user_id=user_id,
        field_name='__delete__',
        field_label='Удаление организации',
        old_value=org.name,
        new_value=None,
        change_type='delete',
    )
    db.session.add(entry)


def log_organization_changes(org, old_data: dict, user_id):
    """
    Сравнивает старые значения (old_data) с текущими у org и сохраняет изменения.
    old_data — словарь {field_name: old_value}.
    """
    changes = []
    for field in TRACKED_FIELDS:
        old_val = _normalize(old_data.get(field))
        new_val = _normalize(getattr(org, field, None))
        if old_val != new_val:
            label = FIELD_LABELS.get(field, field)
            entry = OrganizationHistory(
                organization_id=org.id,
                user_id=user_id,
                field_name=field,
                field_label=label,
                old_value=old_val or None,
                new_value=new_val or None,
                change_type='update',
            )
            db.session.add(entry)
            changes.append(entry)
    return changes


def get_organization_snapshot(org):
    """Возвращает словарь со значениями отслеживаемых полей."""
    if not org:
        return {}
    return {f: getattr(org, f, None) for f in TRACKED_FIELDS}