import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from sqlalchemy import and_, case, desc, exists, false, func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload
from werkzeug.exceptions import HTTPException
from werkzeug.utils import secure_filename

from models import (
    DOC_ACTIONS,
    DOC_PRIORITIES,
    DOC_STATUSES,
    Document,
    DocumentApprovalRoute,
    DocumentApprovalStep,
    DocumentCategory,
    DocumentComment,
    DocumentLog,
    DocumentNotification,
    DocumentRouteTemplate,
    DocumentRouteTemplateStep,
    DocumentVersion,
    TimeTrackingEmployee,
    User,
)
from templates.base.database_helper import db
from templates.base.list_pagination import list_page
from templates.base.organization_utils import (
    ALL_ORGANIZATIONS,
    selected_organization_scope,
)
from templates.base.requirements import (
    get_current_user,
    get_current_user_permissions,
    login_required,
    permissions_required,
)
from templates.roles.database_roles import read_roles_for_user
from templates.roles.permissions import Permissions, Role

bluprint_documents = Blueprint('documents', __name__, url_prefix='/documents')

def document_path(key):
    """Only resolve flat document keys, including pre-migration records."""
    path = Path(key)
    if path.parent == Path('uploads/documents'):
        root = Path(current_app.static_folder) / 'uploads/documents'
    elif path.parent == Path('documents'):
        root = Path(current_app.instance_path) / 'documents'
    else:
        raise ValueError('Недопустимый путь к документу')
    candidate = root / path.name
    if candidate.resolve().parent != root.absolute():
        raise ValueError('Недопустимый путь к документу')
    return candidate

ALLOWED_EXTENSIONS = {
    'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx',
    'txt', 'rtf', 'odt', 'ods', 'odp',
    'jpg', 'jpeg', 'png', 'gif', 'bmp',
    'zip', 'rar', '7z', 'tar', 'gz',
    'dwg', 'dxf', 'vsd', 'vsdx'
}
MAX_FILE_SIZE = 50 * 1024 * 1024  # 50 МБ


# ========== ВСПОМОГАТЕЛЬНЫЕ ==========

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def save_file(file, doc_id):
    """Сохраняет файл на диск. Возвращает (filepath, filename, size, mime)."""
    if not file or not file.filename:
        return None
    if not allowed_file(file.filename):
        raise ValueError(f'Недопустимый тип файла: {file.filename}')

    file.seek(0, 2)
    size = file.tell()
    file.seek(0)

    if size > MAX_FILE_SIZE:
        raise ValueError(f'Файл слишком большой (макс. {MAX_FILE_SIZE // (1024*1024)} МБ)')

    original = secure_filename(file.filename)
    ext = original.rsplit('.', 1)[1].lower() if '.' in original else 'bin'
    unique = f"{doc_id}_{uuid.uuid4().hex[:12]}.{ext}"
    key = f'documents/{unique}'
    filepath = document_path(key)
    filepath.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        file.save(filepath)
    except Exception:
        filepath.unlink(missing_ok=True)
        raise

    return {
        'filepath': key,
        'filename': original,
        'filesize': size,
        'mime_type': file.mimetype,
    }


def log_action(document_id, action, details=None):
    """Логирует действие с документом."""
    user = get_current_user()
    entry = DocumentLog(
        document_id=document_id,
        user_id=user.id if user else None,
        action=action,
        details=details,
    )
    db.session.add(entry)


def notify_user(user_id, document_id, message):
    if user_id:
        db.session.add(DocumentNotification(user_id=user_id, document_id=document_id,
                                            message=message[:500]))


def notify_current_approver(route, document):
    next_step = route.steps.filter_by(status='pending').order_by(DocumentApprovalStep.order_index, DocumentApprovalStep.id).first()
    if next_step:
        notify_user(next_step.approver_id, document.id,
                    f'Требуется согласовать документ «{document.title}»')


DOCUMENT_ACCESS = (Permissions.documents_read, Permissions.documents_manage, Permissions.documents_approve)


def organization_scope():
    organizations, selected = selected_organization_scope()
    return organizations, selected, {org.id for org in organizations}


def visible_documents(user):
    """One permission and selected-organization predicate for every document entry point."""
    permissions = set(get_current_user_permissions())
    if not user or not permissions.intersection(DOCUMENT_ACCESS):
        return Document.query.filter(false())
    _, selected, ids = organization_scope()
    query = Document.query
    if not permissions.intersection((Permissions.documents_read, Permissions.documents_manage)):
        assigned = db.session.query(DocumentApprovalRoute.document_id).join(DocumentApprovalStep).filter(
            DocumentApprovalStep.approver_id == user.id)
        query = query.filter(Document.id.in_(assigned.statement))
    if selected == ALL_ORGANIZATIONS:
        return query
    if selected is None:
        # Unassigned legacy documents are private, never a common pool.
        return query.filter(Document.organization_id.is_(None), or_(
            Document.author_id == user.id, Document.responsible_id == user.id))
    return query.filter(Document.organization_id.in_(ids))


def can_view_document(doc, user):
    return visible_documents(user).filter(Document.id == doc.id).first() is not None


def manages_document(doc, user):
    rights = get_current_user_permissions()
    return (Permissions.documents_manage in rights and can_view_document(doc, user)
            and (Permissions.organizations_manage_all in rights or user.id in (doc.author_id, doc.responsible_id)))


def can_edit_document(doc, user):
    return doc.status in ('draft', 'rejected') and manages_document(doc, user)


def can_delete_document(doc, user):
    # Approval history must survive even when a rejected document is edited again.
    return (doc.status == 'draft' and manages_document(doc, user)
            and doc.approval_routes.count() == 0)


def get_document(doc_id, *, locked=False):
    query = visible_documents(get_current_user()).filter(Document.id == doc_id)
    if locked:
        # PostgreSQL and SQLite serialize document transitions using the same parent row.
        # SQLite does not implement SELECT FOR UPDATE; a no-op UPDATE obtains the write lock.
        if db.session.get_bind().dialect.name == 'sqlite':
            query.update({Document.id: Document.id, Document.updated_at: Document.updated_at},
                         synchronize_session=False)
        else:
            query = query.with_for_update()
        query = query.populate_existing()
    return query.first_or_404()


def category_query(ids, *, org_id=None):
    return DocumentCategory.query.filter(or_(DocumentCategory.organization_id.is_(None),
        DocumentCategory.organization_id.in_([org_id] if org_id is not None else ids)))


def user_rights(user):
    return Role.get_effective_permissions(read_roles_for_user(user.id, db=db.session))


def eligible_users(org_id, *, approve=False, excluded=()):
    if org_id is None:
        return []
    users = User.query.filter_by(is_active=True, organization_id=org_id).order_by(User.username).all()
    return [user for user in users if user.id not in excluded and (
        Permissions.documents_approve in user_rights(user) if approve else
        bool(set(DOCUMENT_ACCESS).intersection(user_rights(user))))]


def approver_ids(values, doc, actor):
    values = [value for value in values if value]
    if not values or len(values) > 50 or any(not value.isdigit() for value in values):
        abort(400, 'Выберите от одного до 50 согласующих')
    ids = [int(value) for value in values]
    allowed = {u.id for u in eligible_users(doc.organization_id, approve=True,
                                           excluded=(doc.author_id, actor.id))}
    if len(set(ids)) != len(ids) or not set(ids).issubset(allowed):
        abort(403, 'Согласующий недоступен или не имеет полномочий')
    return ids


def current_pending_steps(user):
    earlier = DocumentApprovalStep.__table__.alias('earlier_step')
    return DocumentApprovalStep.query.join(DocumentApprovalRoute).join(Document).filter(
        Document.id.in_(visible_documents(user).with_entities(Document.id).statement),
        Document.status == 'on_approval', DocumentApprovalRoute.status == 'active',
        DocumentApprovalStep.approver_id == user.id, Document.author_id != user.id,
        DocumentApprovalRoute.created_by != user.id,
        Document.organization_id == user.organization_id,
        DocumentApprovalStep.status == 'pending',
        ~exists().where(and_(earlier.c.route_id == DocumentApprovalStep.route_id,
                            earlier.c.status != 'approved',
                            or_(earlier.c.order_index < DocumentApprovalStep.order_index,
                                and_(earlier.c.order_index == DocumentApprovalStep.order_index,
                                     earlier.c.id < DocumentApprovalStep.id)))))


def cleanup_file(info):
    if info:
        try:
            document_path(info['filepath']).unlink(missing_ok=True)
        except (OSError, ValueError):
            current_app.logger.warning('Не удалось удалить несохранённый файл документа')


# ========== МАРШРУТЫ ==========

@bluprint_documents.route('/')
@login_required
@permissions_required(DOCUMENT_ACCESS)
def index():
    """Список документов с фильтрами."""
    user = get_current_user()

    status = request.args.get('status', '')
    category_id = request.args.get('category_id', type=int)
    org_id = request.args.get('org_id', type=int)
    search = request.args.get('q', '').strip()[:100]
    my_only = request.args.get('my') == '1'
    for_approval = request.args.get('for_approval') == '1'

    query = visible_documents(user)

    # Фильтры
    if status:
        query = query.filter(Document.status == status)
    if category_id:
        _, _, org_ids = organization_scope()
        if not category_query(org_ids).filter_by(id=category_id).first():
            abort(404)
        query = query.filter(Document.category_id == category_id)
    if org_id:
        query = query.filter(Document.organization_id == org_id)
    if search:
        search_pattern = f'%{search}%'
        query = query.filter(or_(
            Document.title.ilike(search_pattern),
            Document.document_number.ilike(search_pattern),
            Document.description.ilike(search_pattern),
            Document.tags.ilike(search_pattern),
        ))
    if my_only:
        query = query.filter(or_(
            Document.author_id == user.id,
            Document.responsible_id == user.id,
        ))
    if for_approval:
        query = query.filter(Document.id.in_(current_pending_steps(user).with_entities(
            DocumentApprovalRoute.document_id).statement)) if Permissions.documents_approve in get_current_user_permissions() else query.filter(false())

    pagination = list_page(query.options(joinedload(Document.author), joinedload(Document.category))
                           .order_by(Document.updated_at.desc(), Document.id.desc()))
    organizations, _, ids = organization_scope()
    categories = category_query(ids).order_by(DocumentCategory.name).all()
    base = visible_documents(user)
    total, on_approval, approved, my_drafts = base.with_entities(
        func.count(Document.id),
        func.count(Document.id).filter(Document.status == 'on_approval'),
        func.count(Document.id).filter(Document.status == 'approved'),
        func.count(Document.id).filter(and_(Document.author_id == user.id, Document.status == 'draft')),
    ).one()
    counters = {
        'total': total, 'on_approval': on_approval, 'approved': approved, 'my_drafts': my_drafts,
        'for_me': current_pending_steps(user).count() if Permissions.documents_approve in get_current_user_permissions() else 0,
    }

    return render_template('documents/index.html',
                           documents=pagination.items, pagination=pagination,
                           categories=categories,
                           organizations=organizations,
                           statuses=DOC_STATUSES,
                           priorities=DOC_PRIORITIES,
                           can_manage_routes=Permissions.documents_manage in get_current_user_permissions(),
                           can_approve_documents=Permissions.documents_approve in get_current_user_permissions(),
                           counters=counters,
                           status_filter=status,
                           category_id=category_id,
                           org_id=org_id,
                           search=search,
                           my_only=my_only,
                           for_approval=for_approval)


@bluprint_documents.route('/create', methods=['GET', 'POST'])
@login_required
@permissions_required([Permissions.documents_manage])
def create():
    """Создание документа (с загрузкой первой версии)."""
    user = get_current_user()
    organizations, _, org_ids = organization_scope()

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        if not title or len(title) > 500:
            flash('Название обязательно', 'error')
            return redirect(url_for('documents.create'))

        if 'file' not in request.files or not request.files['file'].filename:
            flash('Прикрепите файл документа', 'error')
            return redirect(url_for('documents.create'))

        org_id = request.form.get('organization_id', type=int)
        if org_id is None and len(org_ids) == 1 and not request.form.get('organization_id'):
            org_id = next(iter(org_ids))
        if org_id not in org_ids:
            abort(403)
        category_id = request.form.get('category_id', type=int)
        if request.form.get('category_id') and not category_query(org_ids, org_id=org_id).filter_by(id=category_id).first():
            abort(403)
        responsible_id = request.form.get('responsible_id', type=int)
        if request.form.get('responsible_id') and responsible_id not in {u.id for u in eligible_users(org_id)}:
            abort(403)
        priority = request.form.get('priority', 'normal')
        if priority not in DOC_PRIORITIES:
            abort(400)
        info = None
        try:

            doc = Document(
                title=title,
                description=request.form.get('description', '').strip(),
                category_id=category_id,
                organization_id=org_id,
                responsible_id=responsible_id,
                author_id=user.id,
                status='draft',
                document_number=request.form.get('document_number', '').strip(),
                tags=request.form.get('tags', '').strip(),
                priority=priority,
            )
            doc_date = request.form.get('document_date')
            if doc_date:
                doc.document_date = datetime.strptime(doc_date, '%Y-%m-%d').date()
            valid_until = request.form.get('valid_until')
            if valid_until:
                doc.valid_until = datetime.strptime(valid_until, '%Y-%m-%d').date()

            db.session.add(doc)
            db.session.flush()  # получаем doc.id

            # Сохраняем файл
            info = save_file(request.files['file'], doc.id)
            version = DocumentVersion(
                document_id=doc.id,
                version_number=1,
                filename=info['filename'],
                filepath=info['filepath'],
                filesize=info['filesize'],
                mime_type=info['mime_type'],
                comment=request.form.get('version_comment', '').strip() or 'Первоначальная версия',
                uploaded_by=user.id,
            )
            db.session.add(version)
            db.session.flush()

            doc.current_version_id = version.id

            log_action(doc.id, 'created', f'Создан документ: {title}')

            # Если выбрана опция «сразу на согласование» — создаём маршрут
            if request.form.get('send_to_approval') == 'on':
                template_id = request.form.get('route_template_id', type=int)
                template = DocumentRouteTemplate.query.filter_by(
                    id=template_id, organization_id=doc.organization_id
                ).first() if template_id and doc.organization_id else None
                if request.form.get('route_template_id') and not template:
                    abort(403)
                route_steps = []
                if template:
                    for template_step in template.steps.order_by(DocumentRouteTemplateStep.order_index).all():
                        employees = TimeTrackingEmployee.query.filter_by(
                            organization_id=doc.organization_id, position=template_step.position,
                            is_active=True,
                        ).filter(TimeTrackingEmployee.user_id.isnot(None)).all()
                        allowed = {u.id for u in eligible_users(doc.organization_id, approve=True, excluded=(user.id,))}
                        candidates = {employee.user_id for employee in employees if employee.user_id in allowed}
                        if len(candidates) != 1:
                            raise ValueError('Не найден однозначный уполномоченный согласующий по должности')
                        route_steps.append((candidates.pop(), template_step.position, template_step.deadline_days))
                else:
                    approvers = approver_ids(request.form.getlist('approver_id'), doc, user)
                    route_steps = [(a, None, 3) for a in approvers]
                approver_ids([str(step[0]) for step in route_steps], doc, user)
                if route_steps:
                    route = DocumentApprovalRoute(
                        document_id=doc.id,
                        name=template.name if template else 'Основной маршрут',
                        created_by=user.id,
                    )
                    db.session.add(route)
                    db.session.flush()
                    for idx, (ap_id, position, deadline_days) in enumerate(route_steps):
                        step = DocumentApprovalStep(
                            route_id=route.id,
                            order_index=idx,
                            approver_id=ap_id,
                            position=position,
                            due_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=max(1, min(deadline_days, 365))),
                            status='pending',
                        )
                        db.session.add(step)
                    doc.status = 'on_approval'
                    notify_user(route_steps[0][0], doc.id, f'Требуется согласовать документ «{doc.title}»')
                    log_action(doc.id, 'sent_to_approval',
                               f'Согласующие: {len(route_steps)} чел.')

            db.session.commit()
            flash('Документ создан', 'success')
            return redirect(url_for('documents.view', doc_id=doc.id))

        except HTTPException:
            db.session.rollback()
            cleanup_file(info)
            raise
        except (SQLAlchemyError, OSError, ValueError):
            db.session.rollback()
            cleanup_file(info)
            current_app.logger.warning('Ошибка создания документа', exc_info=False)
            flash('Не удалось создать документ. Проверьте поля и файл.', 'error')
            return redirect(url_for('documents.create'))

    org_id = request.args.get('organization_id', type=int)
    if request.args.get('organization_id') and org_id not in org_ids:
        abort(403)
    if org_id is None and len(org_ids) == 1:
        org_id = next(iter(org_ids))
    categories = category_query(org_ids, org_id=org_id).order_by(DocumentCategory.name).all()
    users = eligible_users(org_id)
    approvers = eligible_users(org_id, approve=True, excluded=(user.id,))
    route_templates = DocumentRouteTemplate.query.filter_by(organization_id=org_id).all() if org_id else []
    return render_template('documents/create.html', categories=categories, organizations=organizations,
                           users=users, approvers=approvers, org_id=org_id,
                           priorities=DOC_PRIORITIES, route_templates=route_templates)


@bluprint_documents.route('/view/<int:doc_id>')
@login_required
@permissions_required(DOCUMENT_ACCESS)
def view(doc_id):
    """Карточка документа."""
    doc = get_document(doc_id)
    user = get_current_user()

    users = eligible_users(doc.organization_id, approve=True, excluded=(doc.author_id, user.id)) if can_edit_document(doc, user) else []

    versions = doc.versions.order_by(desc(DocumentVersion.version_number)).all()
    comments = doc.comments.filter_by(parent_id=None).order_by(desc(DocumentComment.created_at)).all()
    logs = DocumentLog.query.filter_by(document_id=doc.id)\
        .order_by(desc(DocumentLog.created_at)).limit(50).all()

    # Активный маршрут
    active_route = doc.approval_routes.filter_by(status='active').first()
    displayed_route = active_route or doc.approval_routes.order_by(DocumentApprovalRoute.id.desc()).first()
    route_steps = []
    if displayed_route:
        route_steps = displayed_route.steps.order_by(DocumentApprovalStep.order_index, DocumentApprovalStep.id).all()

    # Могу ли я согласовать на текущем шаге
    can_approve = False
    if active_route and doc.status == 'on_approval' and Permissions.documents_approve in get_current_user_permissions() and doc.organization_id == user.organization_id and doc.author_id != user.id and active_route.created_by != user.id:
        current_step = next((s for s in route_steps if s.status == 'pending'), None)
        if current_step and current_step.approver_id == user.id:
            can_approve = True

    can_edit = can_edit_document(doc, user)

    return render_template('documents/view.html',
                           doc=doc,
                           versions=versions,
                           comments=comments,
                           logs=logs,
                           route=displayed_route,
                           route_steps=route_steps,
                           can_approve=can_approve,
                           can_edit=can_edit,
                           can_delete=can_delete_document(doc, user),
                           can_archive=doc.status == 'approved' and manages_document(doc, user),
                           statuses=DOC_STATUSES,
                           priorities=DOC_PRIORITIES,
                           users=users,
                           actions=DOC_ACTIONS,
                           now=datetime.now(UTC).replace(tzinfo=None))


@bluprint_documents.route('/view/<int:doc_id>/download/<int:version_id>')
@login_required
@permissions_required(DOCUMENT_ACCESS)
def download(doc_id, version_id):
    """Скачивание версии документа."""
    doc = get_document(doc_id)

    version = DocumentVersion.query.filter_by(id=version_id, document_id=doc.id).first_or_404()

    try:
        full_path = document_path(version.filepath)
    except ValueError:
        abort(404)
    if not full_path.is_file():
        flash('Файл не найден на диске', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    return send_file(full_path, as_attachment=True, download_name=version.filename)


@bluprint_documents.route('/view/<int:doc_id>/upload', methods=['POST'])
@login_required
@permissions_required([Permissions.documents_manage])
def upload_version(doc_id):
    """Загрузка новой версии."""
    doc = get_document(doc_id, locked=True)
    user = get_current_user()
    if not can_edit_document(doc, user):
        abort(403)

    if 'file' not in request.files or not request.files['file'].filename:
        flash('Выберите файл', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    info = None
    try:
        last_version = doc.versions.order_by(desc(DocumentVersion.version_number)).first()
        next_num = (last_version.version_number + 1) if last_version else 1

        info = save_file(request.files['file'], doc.id)
        version = DocumentVersion(
            document_id=doc.id,
            version_number=next_num,
            filename=info['filename'],
            filepath=info['filepath'],
            filesize=info['filesize'],
            mime_type=info['mime_type'],
            comment=request.form.get('version_comment', '').strip(),
            uploaded_by=user.id,
        )
        db.session.add(version)
        db.session.flush()

        doc.current_version_id = version.id
        log_action(doc.id, 'uploaded_version',
                   f'Версия {next_num}: {info["filename"]}')

        db.session.commit()
        flash(f'Версия {next_num} загружена', 'success')
    except (SQLAlchemyError, OSError, ValueError):
        db.session.rollback()
        cleanup_file(info)
        current_app.logger.warning('Ошибка загрузки версии документа', exc_info=False)
        flash('Не удалось сохранить файл документа', 'error')

    return redirect(url_for('documents.view', doc_id=doc_id))


@bluprint_documents.route('/view/<int:doc_id>/comment', methods=['POST'])
@login_required
@permissions_required(DOCUMENT_ACCESS)
def add_comment(doc_id):
    """Добавление комментария."""
    doc = get_document(doc_id)
    user = get_current_user()

    text = request.form.get('text', '').strip()
    if not text:
        flash('Комментарий пуст', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    parent_id = request.form.get('parent_id')
    if parent_id and (not parent_id.isdigit() or not DocumentComment.query.filter_by(id=int(parent_id), document_id=doc.id).first()):
        abort(404)
    parent_id = int(parent_id) if parent_id else None

    comment = DocumentComment(
        document_id=doc.id,
        user_id=user.id,
        text=text,
        parent_id=parent_id,
    )
    db.session.add(comment)
    log_action(doc.id, 'commented', text[:100])
    db.session.commit()

    return redirect(url_for('documents.view', doc_id=doc_id))


# ========== СОГЛАСОВАНИЕ ==========

@bluprint_documents.route('/view/<int:doc_id>/approval/create', methods=['POST'])
@login_required
@permissions_required([Permissions.documents_manage])
def create_approval_route(doc_id):
    """Отправка документа на согласование."""
    doc = get_document(doc_id, locked=True)
    user = get_current_user()

    if not can_edit_document(doc, user):
        abort(403)

    approvers = approver_ids(request.form.getlist('approver_id'), doc, user)

    # Отменяем старые активные маршруты, если есть
    old = DocumentApprovalRoute.query.filter_by(document_id=doc.id, status='active').all()
    for r in old:
        r.status = 'cancelled'
        r.steps.filter_by(status='pending').update({'status': 'skipped'})

    route = DocumentApprovalRoute(
        document_id=doc.id,
        name=request.form.get('route_name', 'Основной маршрут')[:200],
        created_by=user.id,
        status='active',
    )
    db.session.add(route)
    db.session.flush()

    for idx, ap_id in enumerate(approvers):
        db.session.add(DocumentApprovalStep(
            route_id=route.id,
            order_index=idx,
            approver_id=ap_id,
            due_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=3),
            status='pending',
        ))

    doc.status = 'on_approval'
    notify_user(approvers[0], doc.id, f'Требуется согласовать документ «{doc.title}»')
    log_action(doc.id, 'route_created',
               f'Маршрут создан. Согласующих: {len(approvers)}')
    log_action(doc.id, 'sent_to_approval')

    db.session.commit()
    flash(f'Документ отправлен на согласование ({len(approvers)} шагов)', 'success')
    return redirect(url_for('documents.view', doc_id=doc_id))


@bluprint_documents.route('/view/<int:doc_id>/step/<int:step_id>/decide', methods=['POST'])
@login_required
@permissions_required([Permissions.documents_approve])
def decide_step(doc_id, step_id):
    """Решение по шагу согласования (одобрить/отклонить)."""
    doc = get_document(doc_id, locked=True)
    user = get_current_user()
    if doc.status != 'on_approval':
        abort(409)
    route = doc.approval_routes.filter_by(status='active').all()
    if len(route) != 1:
        abort(409)
    step = DocumentApprovalStep.query.filter_by(id=step_id, route_id=route[0].id).first_or_404()
    if (step.approver_id != user.id or doc.organization_id != user.organization_id
            or doc.author_id == user.id or route[0].created_by == user.id):
        abort(403)
    current_step = route[0].steps.filter_by(status='pending').order_by(DocumentApprovalStep.order_index, DocumentApprovalStep.id).first()
    if not current_step or step.id != current_step.id or step.status != 'pending':
        abort(409)
    if route[0].steps.filter(DocumentApprovalStep.order_index < step.order_index,
                             DocumentApprovalStep.status != 'approved').count():
        abort(409)

    decision = request.form.get('decision')
    comment = request.form.get('comment', '').strip()

    if decision not in ('approved', 'rejected'):
        abort(400)

    step.decision = decision
    step.comment = comment
    step.status = decision
    step.decided_at = datetime.now(UTC).replace(tzinfo=None)

    if decision == 'rejected':
        # Отклонён — документ переходит в статус rejected, маршрут отменяется
        doc.status = 'rejected'
        step.route.status = 'cancelled'
        # Остальные pending шаги пропускаем
        DocumentApprovalStep.query.filter_by(route_id=step.route_id, status='pending')\
            .update({'status': 'skipped'})
        log_action(doc.id, 'rejected', f'{user.username}: {comment[:200]}')
        notify_user(doc.author_id, doc.id, f'Документ «{doc.title}» отклонён')
    else:
        log_action(doc.id, 'approved', f'Шаг {step.order_index + 1}: {user.username}')
        # Проверяем, все ли шаги пройдены
        remaining = DocumentApprovalStep.query.filter_by(
            route_id=step.route_id, status='pending'
        ).count()
        if remaining == 0:
            if step.route.steps.filter(DocumentApprovalStep.status != 'approved').count():
                abort(409)
            doc.status = 'approved'
            step.route.status = 'completed'
            step.route.completed_at = datetime.now(UTC).replace(tzinfo=None)
            log_action(doc.id, 'approved', 'Документ полностью согласован')
            notify_user(doc.author_id, doc.id, f'Документ «{doc.title}» полностью согласован')
        else:
            notify_current_approver(step.route, doc)

    db.session.commit()
    return redirect(url_for('documents.view', doc_id=doc_id))


@bluprint_documents.route('/view/<int:doc_id>/archive', methods=['POST'])
@login_required
@permissions_required([Permissions.documents_manage])
def archive(doc_id):
    """Отправка документа в архив."""
    doc = get_document(doc_id, locked=True)
    user = get_current_user()
    if doc.status != 'approved' or not manages_document(doc, user):
        abort(403)

    doc.status = 'archived'
    log_action(doc.id, 'archived')
    db.session.commit()
    flash('Документ перемещён в архив', 'success')
    return redirect(url_for('documents.view', doc_id=doc_id))


@bluprint_documents.route('/view/<int:doc_id>/delete', methods=['POST'])
@login_required
@permissions_required([Permissions.documents_manage])
def delete(doc_id):
    """Удаление документа."""
    doc = get_document(doc_id, locked=True)
    user = get_current_user()

    if not can_delete_document(doc, user):
        abort(403)
    paths = [v.filepath for v in doc.versions]
    # Break the current-version FK before removing versions. Unlink only after commit.
    doc.current_version_id = None
    db.session.flush()
    db.session.delete(doc)
    db.session.commit()
    for key in paths:
        cleanup_file({'filepath': key})
    flash('Документ удалён', 'success')
    return redirect(url_for('documents.index'))


# ========== МОИ ЗАДАЧИ ==========

@bluprint_documents.route('/my-approvals')
@login_required
@permissions_required([Permissions.documents_approve])
def my_approvals():
    """Документы, ожидающие моего согласования."""
    user = get_current_user()

    # Preserve the exact pending-step authorization and sequence rules.
    # Load only one bounded page; eager-load the scalar relationships used in the table.
    priority = case({'urgent': 0, 'high': 1, 'normal': 2, 'low': 3},
                    value=Document.priority, else_=4)
    pagination = list_page(current_pending_steps(user).options(
        joinedload(DocumentApprovalStep.route).joinedload(DocumentApprovalRoute.document).joinedload(Document.author),
    ).order_by(DocumentApprovalStep.due_at.asc().nulls_last(), priority,
               DocumentApprovalStep.created_at.asc().nulls_last(), DocumentApprovalStep.id))
    return render_template('documents/my_approvals.html', steps=pagination.items,
                           pagination=pagination, priorities=DOC_PRIORITIES,
                           now=datetime.now(UTC).replace(tzinfo=None))


@bluprint_documents.route('/notifications')
@login_required
@permissions_required(DOCUMENT_ACCESS)
def notifications():
    user = get_current_user()
    rows = DocumentNotification.query.filter_by(user_id=user.id).filter(
        DocumentNotification.document_id.in_(visible_documents(user).with_entities(Document.id).statement)).order_by(
        DocumentNotification.created_at.desc()).limit(100).all()
    return render_template('documents/notifications.html', notifications=rows)


@bluprint_documents.route('/notifications/<int:notification_id>/read', methods=['POST'])
@login_required
@permissions_required(DOCUMENT_ACCESS)
def read_notification(notification_id):
    notification = DocumentNotification.query.filter_by(
        id=notification_id, user_id=get_current_user().id).filter(
            DocumentNotification.document_id.in_(visible_documents(get_current_user()).with_entities(Document.id).statement)).first_or_404()
    notification.read_at = datetime.now(UTC).replace(tzinfo=None)
    db.session.commit()
    return redirect(url_for('documents.view', doc_id=notification.document_id))


@bluprint_documents.route('/routes', methods=['GET', 'POST'])
@login_required
@permissions_required([Permissions.documents_manage])
def route_templates():
    organizations, _, org_ids = organization_scope()
    if request.method == 'POST':
        org_id = request.form.get('organization_id', type=int)
        name = request.form.get('name', '').strip()
        positions = request.form.getlist('position[]')
        deadlines = request.form.getlist('deadline_days[]')
        if org_id not in org_ids:
            abort(403)
        if not name:
            flash('Выберите организацию и укажите название маршрута', 'error')
            return redirect(url_for('documents.route_templates'))
        steps = []
        for index, position in enumerate(positions):
            position = position.strip()[:100]
            if not position:
                continue
            try:
                days = int(deadlines[index])
            except (ValueError, IndexError):
                days = 3
            if not 1 <= days <= 365:
                flash('Срок шага должен быть от 1 до 365 дней', 'error')
                return redirect(url_for('documents.route_templates'))
            steps.append((position, days))
        if not steps or len(steps) > 50:
            flash('Добавьте хотя бы один шаг с должностью', 'error')
            return redirect(url_for('documents.route_templates'))
        template = DocumentRouteTemplate(organization_id=org_id, name=name[:200],
                                         created_by=get_current_user().id)
        db.session.add(template)
        db.session.flush()
        for index, (position, days) in enumerate(steps):
            db.session.add(DocumentRouteTemplateStep(template_id=template.id,
                order_index=index, position=position, deadline_days=days))
        db.session.commit()
        flash('Шаблон маршрута сохранён', 'success')
        return redirect(url_for('documents.route_templates'))
    templates = DocumentRouteTemplate.query.filter(DocumentRouteTemplate.organization_id.in_(org_ids)).order_by(DocumentRouteTemplate.created_at.desc()).all()
    return render_template('documents/routes.html', organizations=organizations, templates=templates)