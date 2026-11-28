import json
from templates.base.database_helper import db
from models import PasswordFolder, PasswordEntry
from .crypto import encrypt_password

ROOT_FOLDER_NAME = 'Импорт BearPass'


def _get(d, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and k in d:
            return d[k]
    return default


def import_bearpass_json(data, user_id, organization_id=None):
    """
    Импортирует данные из BearPass JSON в менеджер паролей.
    Записи без папки попадают в корневую папку «Импорт BearPass».
    Каждая запись создаётся в отдельном savepoint — плохая строка не рушит импорт.
    """
    stats = {
        'folders_created': 0,
        'folders_skipped': 0,
        'entries_created': 0,
        'entries_skipped': 0,
        'errors': [],
    }

    folder_cache = {}

    # ---------- Папки ----------

    def get_or_create_folder(name, parent_id=None):
        if not name:
            name = 'Без названия'
        name = name.strip()
        key = (name, parent_id)
        if key in folder_cache:
            return folder_cache[key]

        q = PasswordFolder.query.filter_by(name=name, parent_id=parent_id)
        if organization_id:
            q = q.filter_by(organization_id=organization_id)
        else:
            q = q.filter(PasswordFolder.organization_id.is_(None))

        existing = q.first()
        if existing:
            folder_cache[key] = existing
            stats['folders_skipped'] += 1
            return existing

        folder = PasswordFolder(
            name=name,
            parent_id=parent_id,
            organization_id=organization_id,
        )
        db.session.add(folder)
        db.session.flush()
        folder_cache[key] = folder
        stats['folders_created'] += 1
        return folder

    def get_root_folder():
        """Корневая папка для записей без явной папки."""
        return get_or_create_folder(ROOT_FOLDER_NAME, None)

    # ---------- Записи ----------

    def create_entry(item, folder_id):
        name = (_get(item, 'name', 'title', 'login', default='') or '').strip()
        if not name:
            stats['entries_skipped'] += 1
            return

        # Если папка не задана — кладём в корневую
        if folder_id is None:
            folder_id = get_root_folder().id

        username = _get(item, 'username', 'login', 'user', default='') or ''
        password = _get(item, 'password', 'pass', 'secret', default='') or ''
        url = _get(item, 'url', 'website', default='') or ''
        notes = _get(item, 'notes', 'comment', 'description', default='') or ''
        tags = _get(item, 'tags', default='') or ''
        if isinstance(tags, list):
            tags = ', '.join(str(t) for t in tags)

        importance = _get(item, 'importance', default='low') or 'low'

        # Пропускаем дубликаты
        existing = PasswordEntry.query.filter_by(folder_id=folder_id, name=name).first()
        if existing:
            stats['entries_skipped'] += 1
            return

        # Шифруем
        try:
            encrypted_password = encrypt_password(password)
        except Exception as e:
            stats['errors'].append(f'Шифрование «{name}»: {e}')
            stats['entries_skipped'] += 1
            return

        # Вставка в savepoint — при ошибке откатываем только эту запись
        try:
            with db.session.begin_nested():
                entry = PasswordEntry(
                    folder_id=folder_id,
                    name=name,
                    username=username,
                    url=url,
                    password_encrypted=encrypted_password,
                    notes=notes,
                    comment=notes,
                    tags=tags,
                    importance=importance,
                    created_by=user_id,
                )
                db.session.add(entry)
            stats['entries_created'] += 1
        except Exception as e:
            stats['errors'].append(f'Запись «{name}»: {e}')
            stats['entries_skipped'] += 1

    # ---------- Обход JSON ----------

    def walk(node, parent_folder_id=None, vault_name=None):
        if isinstance(node, list):
            for item in node:
                walk(item, parent_folder_id, vault_name)
            return

        if not isinstance(node, dict):
            return

        node_type = (_get(node, 'type', default='') or '').lower()

        # Папка / группа / коллекция
        if node_type in ('folder', 'group', 'collection') or \
           ('items' in node or 'folders' in node or 'records' in node or 'entries' in node):
            folder_name = _get(node, 'name', 'title', default=None)
            if not folder_name and vault_name:
                folder_name = vault_name

            if folder_name:
                folder = get_or_create_folder(folder_name, parent_folder_id)
                new_parent_id = folder.id
            else:
                new_parent_id = parent_folder_id

            for key in ('folders', 'groups', 'collections'):
                if key in node:
                    walk(node[key], new_parent_id, None)
            for key in ('items', 'records', 'entries', 'passwords'):
                if key in node:
                    for child in node[key]:
                        walk(child, new_parent_id, None)
            return

        # Сейфы
        if 'vaults' in node:
            for vault in node['vaults']:
                vname = _get(vault, 'name', 'title', default='Сейф')
                walk(vault, parent_folder_id, vname)
            return

        # Запись пароля
        if node_type in ('password', 'entry', 'login') or \
           'password' in node or 'login' in node:
            create_entry(node, parent_folder_id)
            return

        # Резервный вариант: dict с полями записи
        if 'name' in node and ('password' in node or 'login' in node):
            create_entry(node, parent_folder_id)

    # ---------- Запуск ----------

    try:
        if isinstance(data, list):
            # Проход 1: сначала создаём папки
            for item in data:
                if isinstance(item, dict):
                    t = (_get(item, 'type', default='') or '').lower()
                    if t in ('folder', 'group'):
                        walk(item, None, None)
            # Проход 2: потом записи
            for item in data:
                if isinstance(item, dict):
                    t = (_get(item, 'type', default='') or '').lower()
                    if t not in ('folder', 'group'):
                        walk(item, None, None)
        else:
            walk(data, None, None)

        db.session.commit()
    except Exception as e:
        db.session.rollback()
        stats['errors'].append(f'Общая ошибка: {e}')

    return stats