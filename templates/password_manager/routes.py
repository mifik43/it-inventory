import os
import uuid
import json

from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, jsonify, send_file, session)
from werkzeug.utils import secure_filename

from templates.base.database_helper import db
from templates.base.requirements import (login_required, permissions_required,
                                         get_current_user)
from templates.roles.permissions import Permissions
from models import (PasswordFolder, PasswordEntry, PasswordAccess,
                    PasswordHistory, PasswordAttachment,
                    Organization, User)
from .crypto import encrypt_password, decrypt_password, generate_password
from .bearpass_import import import_bearpass_json


# ============================================================
# СОЗДАНИЕ BLUEPRINT (должно быть ДО маршрутов!)
# ============================================================
password_bp = Blueprint('password_manager', __name__, url_prefix='/passwords')


# ============================================================
# КОНСТАНТЫ И ПАПКИ
# ============================================================
ATTACHMENTS_FOLDER = 'static/uploads/password_files'
os.makedirs(ATTACHMENTS_FOLDER, exist_ok=True)

ALLOWED_ATTACHMENT_EXT = {
    'pdf', 'doc', 'docx', 'xls', 'xlsx', 'txt', 'rtf', 'odt',
    'jpg', 'jpeg', 'png', 'gif', 'bmp',
    'zip', 'rar', '7z', 'tar', 'gz',
    'key', 'pem', 'crt', 'cer', 'ovpn', 'conf', 'cfg', 'ini',
}
MAX_ATTACHMENT_SIZE = 20 * 1024 * 1024  # 20 МБ


# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================
def user_can_view_entry(user_id, entry):
    """Может ли пользователь просматривать запись."""
    if not entry:
        return False
    if entry.created_by == user_id:
        return True

    access = PasswordAccess.query.filter_by(
        entry_id=entry.id, user_id=user_id
    ).first()
    if access and access.can_view:
        return True

    # Если папка привязана к организации и пользователь из неё
    if entry.folder and entry.folder.organization_id:
        user = User.query.get(user_id)
        if user and user.organization_id == entry.folder.organization_id:
            return True

    return False


def user_can_edit_entry(user_id, entry):
    """Может ли пользователь редактировать запись."""
    if not entry:
        return False
    if entry.created_by == user_id:
        return True

    access = PasswordAccess.query.filter_by(
        entry_id=entry.id, user_id=user_id
    ).first()
    if access and access.can_edit:
        return True

    return False


def allowed_attachment(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_ATTACHMENT_EXT


# ============================================================
# ПАПКИ
# ============================================================
@password_bp.route('/folders')
@login_required
@permissions_required([Permissions.password_manager_read])
def folders():
    user = get_current_user()
    organizations = Organization.query.order_by(Organization.name).all()

    if session.get('role') in ('admin', 'superadmin'):
        folders_list = PasswordFolder.query.order_by(PasswordFolder.name).all()
    else:
        folders_list = PasswordFolder.query.filter(
            (PasswordFolder.organization_id == user.organization_id) |
            (PasswordFolder.organization_id.is_(None))
        ).order_by(PasswordFolder.name).all()

    return render_template(
        'password_manager/folders.html',
        folders=folders_list,
        organizations=organizations,
    )


@password_bp.route('/folder/add', methods=['POST'])
@login_required
@permissions_required([Permissions.password_manager_manage])
def add_folder():
    name = (request.form.get('name') or '').strip()
    if not name:
        flash('Название обязательно', 'error')
        return redirect(url_for('password_manager.folders'))

    org_id = request.form.get('organization_id')
    organization_id = int(org_id) if org_id and org_id.isdigit() else None

    folder = PasswordFolder(name=name, organization_id=organization_id)
    db.session.add(folder)
    db.session.commit()
    flash('Папка создана', 'success')
    return redirect(url_for('password_manager.folders'))


@password_bp.route('/folder/<int:folder_id>')
@login_required
@permissions_required([Permissions.password_manager_read])
def folder_entries(folder_id):
    folder = PasswordFolder.query.get_or_404(folder_id)
    user = get_current_user()

    if (folder.organization_id
            and user.organization_id != folder.organization_id
            and session.get('role') not in ('admin', 'superadmin')):
        flash('Нет доступа к этой папке', 'error')
        return redirect(url_for('password_manager.folders'))

    entries = PasswordEntry.query.filter_by(folder_id=folder_id)\
        .order_by(PasswordEntry.name).all()

    if session.get('role') not in ('admin', 'superadmin'):
        entries = [e for e in entries if user_can_view_entry(user.id, e)]

    return render_template('password_manager/entries.html',
                           folder=folder, entries=entries)


# ============================================================
# ЗАПИСИ (CRUD)
# ============================================================
@password_bp.route('/entry/add/<int:folder_id>', methods=['GET', 'POST'])
@login_required
@permissions_required([Permissions.password_manager_manage])
def add_entry(folder_id):
    folder = PasswordFolder.query.get_or_404(folder_id)
    user = get_current_user()

    if request.method == 'POST':
        name = (request.form.get('name') or '').strip()
        username = (request.form.get('username') or '').strip()
        url = (request.form.get('url') or '').strip()
        plain_password = request.form.get('password') or ''
        notes = (request.form.get('notes') or '').strip()
        comment = (request.form.get('comment') or '').strip()
        tags = (request.form.get('tags') or '').strip()
        importance = request.form.get('importance', 'low') or 'low'

        if not name:
            flash('Название обязательно', 'error')
            return render_template('password_manager/entry_form.html',
                                   folder=folder, entry=None)

        if not plain_password:
            plain_password = generate_password(16, True, True, True)

        try:
            encrypted = encrypt_password(plain_password)
        except Exception as e:
            flash(f'Ошибка шифрования: {e}', 'error')
            return render_template('password_manager/entry_form.html',
                                   folder=folder, entry=None)

        entry = PasswordEntry(
            folder_id=folder_id,
            name=name,
            username=username,
            url=url,
            password_encrypted=encrypted,
            notes=notes,
            comment=comment,
            tags=tags,
            importance=importance,
            created_by=user.id,
        )
        db.session.add(entry)
        db.session.commit()
        flash('Запись создана', 'success')
        return redirect(url_for('password_manager.folder_entries',
                                folder_id=folder_id))

    return render_template('password_manager/entry_form.html',
                           folder=folder, entry=None)


@password_bp.route('/entry/<int:entry_id>')
@login_required
@permissions_required([Permissions.password_manager_read])
def view_entry(entry_id):
    entry = PasswordEntry.query.get_or_404(entry_id)
    user = get_current_user()

    if not user_can_view_entry(user.id, entry):
        flash('Нет доступа к этой записи', 'error')
        return redirect(url_for('password_manager.folders'))

    try:
        decrypted = decrypt_password(entry.password_encrypted)
    except Exception:
        decrypted = ''

    attachments = PasswordAttachment.query.filter_by(entry_id=entry.id)\
        .order_by(PasswordAttachment.uploaded_at.desc()).all()

    return render_template('password_manager/entry_view.html',
                           entry=entry, decrypted=decrypted,
                           attachments=attachments)


@password_bp.route('/entry/<int:entry_id>/edit', methods=['GET', 'POST'])
@login_required
@permissions_required([Permissions.password_manager_manage])
def edit_entry(entry_id):
    entry = PasswordEntry.query.get_or_404(entry_id)
    user = get_current_user()

    if not user_can_edit_entry(user.id, entry):
        flash('Нет прав на редактирование', 'error')
        return redirect(url_for('password_manager.folders'))

    if request.method == 'POST':
        old_encrypted = entry.password_encrypted

        entry.name = (request.form.get('name') or '').strip()
        entry.username = (request.form.get('username') or '').strip()
        entry.url = (request.form.get('url') or '').strip()
        entry.notes = (request.form.get('notes') or '').strip()
        entry.comment = (request.form.get('comment') or '').strip()
        entry.tags = (request.form.get('tags') or '').strip()
        entry.importance = request.form.get('importance', 'low') or 'low'

        new_plain = request.form.get('password') or ''
        if new_plain:
            try:
                new_encrypted = encrypt_password(new_plain)
                entry.password_encrypted = new_encrypted

                history = PasswordHistory(
                    entry_id=entry.id,
                    old_password_encrypted=old_encrypted,
                    changed_by=user.id,
                )
                db.session.add(history)
            except Exception as e:
                flash(f'Ошибка шифрования: {e}', 'error')
                return redirect(url_for('password_manager.edit_entry',
                                        entry_id=entry.id))

        db.session.commit()
        flash('Запись обновлена', 'success')
        return redirect(url_for('password_manager.view_entry', entry_id=entry.id))

    try:
        decrypted = decrypt_password(entry.password_encrypted)
    except Exception:
        decrypted = ''

    return render_template('password_manager/entry_form.html',
                           folder=entry.folder, entry=entry, decrypted=decrypted)


@password_bp.route('/entry/<int:entry_id>/delete', methods=['POST'])
@login_required
@permissions_required([Permissions.password_manager_manage])
def delete_entry(entry_id):
    entry = PasswordEntry.query.get_or_404(entry_id)
    user = get_current_user()

    if session.get('role') not in ('admin', 'superadmin') \
            and entry.created_by != user.id:
        flash('Нет прав на удаление', 'error')
        return redirect(url_for('password_manager.folders'))

    folder_id = entry.folder_id

    # Удаляем файлы вложений с диска
    for att in PasswordAttachment.query.filter_by(entry_id=entry.id).all():
        try:
            full_path = os.path.join('static', att.file_path)
            if os.path.exists(full_path):
                os.remove(full_path)
        except Exception:
            pass

    db.session.delete(entry)
    db.session.commit()
    flash('Запись удалена', 'success')
    return redirect(url_for('password_manager.folder_entries',
                            folder_id=folder_id))


# ============================================================
# ИСТОРИЯ ИЗМЕНЕНИЙ ПАРОЛЯ
# ============================================================
@password_bp.route('/history/<int:entry_id>')
@login_required
@permissions_required([Permissions.password_manager_read])
def history(entry_id):
    entry = PasswordEntry.query.get_or_404(entry_id)
    user = get_current_user()

    if not user_can_view_entry(user.id, entry):
        flash('Нет доступа', 'error')
        return redirect(url_for('password_manager.folders'))

    history_rows = PasswordHistory.query.filter_by(entry_id=entry_id)\
        .order_by(PasswordHistory.changed_at.desc()).all()

    history_data = []
    for h in history_rows:
        try:
            old_plain = decrypt_password(h.old_password_encrypted)
        except Exception:
            old_plain = '—'
        changer = User.query.get(h.changed_by)
        history_data.append({
            'old_password': old_plain,
            'changed_at': h.changed_at,
            'changer': changer.username if changer else 'Unknown',
        })

    return render_template('password_manager/history.html',
                           entry=entry, history=history_data)


# ============================================================
# КОММЕНТАРИИ
# ============================================================
@password_bp.route('/entry/<int:entry_id>/comment', methods=['POST'])
@login_required
@permissions_required([Permissions.password_manager_read])
def add_comment(entry_id):
    entry = PasswordEntry.query.get_or_404(entry_id)
    user = get_current_user()

    if not user_can_view_entry(user.id, entry):
        flash('Нет доступа', 'error')
        return redirect(url_for('password_manager.folders'))

    text = (request.form.get('comment') or request.form.get('text') or '').strip()
    if not text:
        flash('Комментарий пуст', 'error')
        return redirect(url_for('password_manager.view_entry', entry_id=entry_id))

    # Сохраняем в поле comment записи (если нужно — отдельная модель)
    entry.comment = (entry.comment + '\n' if entry.comment else '') + \
                    f'[{user.username}] {text}'
    db.session.commit()

    flash('Комментарий добавлен', 'success')
    return redirect(url_for('password_manager.view_entry', entry_id=entry_id))


# ============================================================
# ВЛОЖЕНИЯ
# ============================================================
@password_bp.route('/entry/<int:entry_id>/attach', methods=['POST'])
@login_required
@permissions_required([Permissions.password_manager_manage])
def upload_attachment(entry_id):
    entry = PasswordEntry.query.get_or_404(entry_id)
    user = get_current_user()

    if not user_can_edit_entry(user.id, entry):
        flash('Нет прав на добавление файлов', 'error')
        return redirect(url_for('password_manager.view_entry', entry_id=entry_id))

    file = request.files.get('attachment')
    if not file or not file.filename:
        flash('Файл не выбран', 'error')
        return redirect(url_for('password_manager.view_entry', entry_id=entry_id))

    if not allowed_attachment(file.filename):
        flash('Недопустимый тип файла', 'error')
        return redirect(url_for('password_manager.view_entry', entry_id=entry_id))

    # Проверка размера
    file.seek(0, 2)
    size = file.tell()
    file.seek(0)
    if size > MAX_ATTACHMENT_SIZE:
        flash(f'Файл слишком большой (макс. {MAX_ATTACHMENT_SIZE // (1024*1024)} МБ)',
              'error')
        return redirect(url_for('password_manager.view_entry', entry_id=entry_id))

    original = secure_filename(file.filename)
    ext = original.rsplit('.', 1)[-1].lower() if '.' in original else 'bin'
    unique = f"{entry_id}_{uuid.uuid4().hex[:8]}.{ext}"
    full_path = os.path.join(ATTACHMENTS_FOLDER, unique)
    file.save(full_path)

    attachment = PasswordAttachment(
        entry_id=entry.id,
        filename=original,
        file_path=f'uploads/password_files/{unique}',
        file_size=size,
    )
    db.session.add(attachment)
    db.session.commit()

    flash('Файл прикреплён', 'success')
    return redirect(url_for('password_manager.view_entry', entry_id=entry_id))


@password_bp.route('/attachment/<int:attachment_id>/download')
@login_required
@permissions_required([Permissions.password_manager_read])
def download_attachment(attachment_id):
    attachment = PasswordAttachment.query.get_or_404(attachment_id)
    entry = PasswordEntry.query.get(attachment.entry_id)
    user = get_current_user()

    if not entry or not user_can_view_entry(user.id, entry):
        flash('Нет доступа', 'error')
        return redirect(url_for('password_manager.folders'))

    full_path = os.path.join('static', attachment.file_path)
    if not os.path.exists(full_path):
        flash('Файл не найден на диске', 'error')
        return redirect(url_for('password_manager.view_entry', entry_id=entry.id))

    return send_file(full_path, as_attachment=True,
                     download_name=attachment.filename)


@password_bp.route('/attachment/<int:attachment_id>/delete', methods=['POST'])
@login_required
@permissions_required([Permissions.password_manager_manage])
def delete_attachment(attachment_id):
    attachment = PasswordAttachment.query.get_or_404(attachment_id)
    entry = PasswordEntry.query.get(attachment.entry_id)
    user = get_current_user()

    if not entry or not user_can_edit_entry(user.id, entry):
        flash('Нет прав', 'error')
        return redirect(url_for('password_manager.folders'))

    try:
        full_path = os.path.join('static', attachment.file_path)
        if os.path.exists(full_path):
            os.remove(full_path)
    except Exception:
        pass

    entry_id = attachment.entry_id
    db.session.delete(attachment)
    db.session.commit()

    flash('Файл удалён', 'success')
    return redirect(url_for('password_manager.view_entry', entry_id=entry_id))


# ============================================================
# ИМПОРТ ИЗ BEARPASS
# ============================================================
@password_bp.route('/import/bearpass', methods=['POST'])
@login_required
@permissions_required([Permissions.password_manager_manage])
def import_bearpass():
    if 'file' not in request.files:
        flash('Файл не выбран', 'error')
        return redirect(url_for('password_manager.folders'))

    file = request.files['file']
    if not file or not file.filename.endswith('.json'):
        flash('Поддерживаются только JSON-файлы', 'error')
        return redirect(url_for('password_manager.folders'))

    try:
        data = json.loads(file.read().decode('utf-8'))
    except Exception as e:
        flash(f'Ошибка чтения JSON: {e}', 'error')
        return redirect(url_for('password_manager.folders'))

    user = get_current_user()
    org_id = session.get('current_org_id')
    if org_id == 'all':
        org_id = None

    stats = import_bearpass_json(data, user_id=user.id,
                                 organization_id=org_id)

    if stats['errors']:
        flash(f"Импорт завершён с ошибками: {'; '.join(stats['errors'][:5])}",
              'warning')
    else:
        flash(
            f"Импорт из BearPass завершён. "
            f"Создано папок: {stats['folders_created']}, "
            f"записей: {stats['entries_created']}. "
            f"Пропущено дубликатов: папок {stats['folders_skipped']}, "
            f"записей {stats['entries_skipped']}.",
            'success',
        )

    return redirect(url_for('password_manager.folders'))

# ============================================================
# УДАЛЕНИЕ И ПЕРЕНОС ПАПОК
# ============================================================

@password_bp.route('/folder/<int:folder_id>/delete', methods=['POST'])
@login_required
@permissions_required([Permissions.password_manager_manage])
def delete_folder(folder_id):
    """Удаление папки. Если есть вложенные папки/записи — требуется подтверждение."""
    folder = PasswordFolder.query.get_or_404(folder_id)
    user = get_current_user()
    role = session.get('role')

    # Проверка прав: только админ или владелец организации
    if role not in ('admin', 'superadmin'):
        if folder.organization_id and user.organization_id != folder.organization_id:
            flash('Нет прав на удаление этой папки', 'error')
            return redirect(url_for('password_manager.folders'))

    force = request.form.get('force') == '1'
    entries_count = PasswordEntry.query.filter_by(folder_id=folder_id).count()
    children_count = PasswordFolder.query.filter_by(parent_id=folder_id).count()

    if (entries_count > 0 or children_count > 0) and not force:
        flash(
            f'В папке есть {entries_count} записей и {children_count} вложенных папок. '
            f'Подтвердите удаление с содержимым.',
            'warning'
        )
        return redirect(url_for('password_manager.folders'))

    # Рекурсивное удаление
    def delete_recursive(fid):
        # Сначала удаляем файлы вложений
        for entry in PasswordEntry.query.filter_by(folder_id=fid).all():
            for att in PasswordAttachment.query.filter_by(entry_id=entry.id).all():
                try:
                    full_path = os.path.join('static', att.file_path)
                    if os.path.exists(full_path):
                        os.remove(full_path)
                except Exception:
                    pass
                db.session.delete(att)
            db.session.delete(entry)

        # Рекурсивно удаляем дочерние папки
        for child in PasswordFolder.query.filter_by(parent_id=fid).all():
            delete_recursive(child.id)

        # Удаляем саму папку
        f = PasswordFolder.query.get(fid)
        if f:
            db.session.delete(f)

    try:
        delete_recursive(folder.id)
        db.session.commit()
        flash('Папка и всё её содержимое удалены', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка при удалении: {str(e)}', 'error')

    return redirect(url_for('password_manager.folders'))


@password_bp.route('/folder/<int:folder_id>/move', methods=['POST'])
@login_required
@permissions_required([Permissions.password_manager_manage])
def move_folder(folder_id):
    """Перенос папки в другую организацию."""
    folder = PasswordFolder.query.get_or_404(folder_id)
    user = get_current_user()
    role = session.get('role')

    if role not in ('admin', 'superadmin'):
        flash('Нет прав на перенос папок', 'error')
        return redirect(url_for('password_manager.folders'))

    org_id = request.form.get('organization_id')
    new_org_id = int(org_id) if org_id and org_id.isdigit() else None

    old_org_id = folder.organization_id
    if old_org_id == new_org_id:
        flash('Папка уже в этой организации', 'info')
        return redirect(url_for('password_manager.folders'))

    # Опция: переносить ли дочерние папки
    move_children = request.form.get('move_children') == '1'

    try:
        folder.organization_id = new_org_id

        if move_children:
            def move_recursive(fid):
                for child in PasswordFolder.query.filter_by(parent_id=fid).all():
                    child.organization_id = new_org_id
                    move_recursive(child.id)
            move_recursive(folder.id)

        db.session.commit()
        flash(
            f'Папка перенесена'
            f'{" вместе с вложенными" if move_children else ""}',
            'success'
        )
    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка при переносе: {str(e)}', 'error')

    return redirect(url_for('password_manager.folders'))

# ============================================================
# ПЕРЕИМЕНОВАНИЕ ПАПКИ
# ============================================================

@password_bp.route('/folder/<int:folder_id>/rename', methods=['POST'])
@login_required
@permissions_required([Permissions.password_manager_manage])
def rename_folder(folder_id):
    """Переименование папки."""
    folder = PasswordFolder.query.get_or_404(folder_id)
    new_name = (request.form.get('name') or '').strip()

    if not new_name:
        flash('Новое название не может быть пустым', 'error')
        return redirect(url_for('password_manager.folders'))

    # Проверка на дубликат в той же родительской папке и организации
    existing = PasswordFolder.query.filter(
        PasswordFolder.name == new_name,
        PasswordFolder.parent_id == folder.parent_id,
        PasswordFolder.id != folder.id,
    )
    if folder.organization_id is None:
        existing = existing.filter(PasswordFolder.organization_id.is_(None))
    else:
        existing = existing.filter(PasswordFolder.organization_id == folder.organization_id)

    if existing.first():
        flash(f'Папка с именем «{new_name}» уже существует', 'error')
        return redirect(url_for('password_manager.folders'))

    old_name = folder.name
    folder.name = new_name
    db.session.commit()
    flash(f'Папка переименована: «{old_name}» → «{new_name}»', 'success')
    return redirect(url_for('password_manager.folders'))


# ============================================================
# МАССОВОЕ УДАЛЕНИЕ ПАПОК
# ============================================================

@password_bp.route('/folders/bulk_delete', methods=['POST'])
@login_required
@permissions_required([Permissions.password_manager_manage])
def bulk_delete_folders():
    """Массовое удаление папок (с содержимым)."""
    folder_ids = request.form.getlist('folder_ids')
    folder_ids = [int(fid) for fid in folder_ids if fid.isdigit()]

    if not folder_ids:
        flash('Не выбрано ни одной папки', 'warning')
        return redirect(url_for('password_manager.folders'))

    user = get_current_user()
    role = session.get('role')

    deleted_count = 0
    skipped = []

    def delete_recursive(fid):
        # Файлы вложений
        for entry in PasswordEntry.query.filter_by(folder_id=fid).all():
            for att in PasswordAttachment.query.filter_by(entry_id=entry.id).all():
                try:
                    full_path = os.path.join('static', att.file_path)
                    if os.path.exists(full_path):
                        os.remove(full_path)
                except Exception:
                    pass
                db.session.delete(att)
            db.session.delete(entry)

        # Дочерние папки
        for child in PasswordFolder.query.filter_by(parent_id=fid).all():
            delete_recursive(child.id)

        f = PasswordFolder.query.get(fid)
        if f:
            db.session.delete(f)

    try:
        for fid in folder_ids:
            folder = PasswordFolder.query.get(fid)
            if not folder:
                skipped.append(f'ID {fid}: не найдена')
                continue

            # Проверка прав
            if role not in ('admin', 'superadmin'):
                if (folder.organization_id
                        and user.organization_id != folder.organization_id):
                    skipped.append(f'«{folder.name}»: нет прав')
                    continue

            delete_recursive(fid)
            deleted_count += 1

        db.session.commit()
        flash(f'Удалено папок: {deleted_count}', 'success')
        if skipped:
            flash('Пропущено: ' + '; '.join(skipped), 'warning')

    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка при массовом удалении: {e}', 'error')

    return redirect(url_for('password_manager.folders'))