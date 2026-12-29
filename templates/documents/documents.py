from templates.auth import delegation
from werkzeug.exceptions import HTTPException
from pathlib import Path
import uuid
from datetime import datetime, timedelta
from flask import (Blueprint, render_template, request, redirect, url_for,
                   flash, jsonify, send_file, abort, current_app)
from werkzeug.utils import secure_filename
from sqlalchemy import desc, or_, and_, func
from templates.base.database_helper import db
from templates.base.requirements import (login_required, permissions_required,
                                         get_current_user, get_current_user_permissions)
from templates.roles.permissions import Permissions
from models import (Document, DocumentCategory, DocumentVersion, DocumentApprovalRoute,
                    DocumentApprovalStep, DocumentComment, DocumentLog,
                    Organization, User, TimeTrackingEmployee, DocumentRouteTemplate,
                    DocumentRouteTemplateStep, DocumentNotification,
                    DOC_STATUSES, DOC_PRIORITIES, DOC_ACTIONS)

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
    file.save(filepath)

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
    next_step = route.steps.filter_by(status='pending').order_by(DocumentApprovalStep.order_index).first()
    if next_step:
        notify_user(next_step.approver_id, document.id,
                    f'Требуется согласовать документ «{document.title}»')


def scoped(query, column):
    if delegation.global_scope():
        return query
    return query.filter(column.in_(delegation.organizations().with_entities(Organization.id)))


def visible_documents(user):
    if not user or not {Permissions.documents_read, Permissions.documents_manage,
                        Permissions.documents_approve}.intersection(get_current_user_permissions()):
        return Document.query.filter(False)
    query = scoped(Document.query, Document.organization_id)
    if {Permissions.documents_read, Permissions.documents_manage}.intersection(get_current_user_permissions()):
        return query
    assigned = db.session.query(DocumentApprovalRoute.document_id).join(
        DocumentApprovalStep, DocumentApprovalStep.route_id == DocumentApprovalRoute.id
    ).filter(DocumentApprovalStep.approver_id == user.id)
    return query.filter(Document.id.in_(assigned))


def can_view_document(doc, user):
    return visible_documents(user).filter_by(id=doc.id).first() is not None


def can_edit_document(doc, user):
    return (Permissions.documents_manage in get_current_user_permissions()
            and (user.id in (doc.author_id, doc.responsible_id) or delegation.global_scope())
            and can_view_document(doc, user) and doc.status in ('draft', 'rejected'))


def validate_people(org_id, ids):
    ids = set(ids)
    if ids and User.query.filter(User.is_active.is_(True), User.organization_id == org_id,
                                 User.id.in_(ids)).count() != len(ids):
        abort(403)


def visible_ids():
    return visible_documents(get_current_user()).with_entities(Document.id)


@bluprint_documents.route('/')
@login_required
@permissions_required([Permissions.documents_read, Permissions.documents_manage, Permissions.documents_approve])
def index():
    """Список документов с фильтрами."""
    user = get_current_user()

    status = request.args.get('status', '')
    category_id = request.args.get('category_id', type=int)
    org_id = request.args.get('org_id', type=int)
    search = request.args.get('q', '').strip()
    my_only = request.args.get('my') == '1'
    for_approval = request.args.get('for_approval') == '1'

    query = visible_documents(user)

    # Фильтры
    if status:
        query = query.filter(Document.status == status)
    if category_id:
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
        # Только те, где я должен согласовать и решение ещё не принято
        subq = db.session.query(DocumentApprovalStep.route_id).filter(
            DocumentApprovalStep.approver_id == user.id,
            DocumentApprovalStep.status == 'pending',
        )
        subq_docs = db.session.query(DocumentApprovalRoute.document_id).filter(
            DocumentApprovalRoute.id.in_(subq),
            DocumentApprovalRoute.status == 'active',
        )
        query = query.filter(Document.id.in_(subq_docs), Document.status == 'on_approval')

    documents = query.order_by(desc(Document.updated_at)).all()

    categories = DocumentCategory.query.order_by(DocumentCategory.name).all()
    organizations = delegation.organizations().order_by(Organization.name).all()

    # Счётчики
    counters = {
        'total': visible_documents(user).count(),
        'on_approval': visible_documents(user).filter_by(status='on_approval').count(),
        'approved': visible_documents(user).filter_by(status='approved').count(),
        'my_drafts': visible_documents(user).filter_by(author_id=user.id, status='draft').count(),
    }

    # Счётчик «ждут моего согласования»
    my_pending = db.session.query(DocumentApprovalStep).join(
        DocumentApprovalRoute,
        DocumentApprovalStep.route_id == DocumentApprovalRoute.id
    ).filter(
        DocumentApprovalStep.approver_id == user.id,
        DocumentApprovalStep.status == 'pending',
        DocumentApprovalRoute.document_id.in_(visible_ids()),
        DocumentApprovalRoute.status == 'active',
    ).count()
    counters['for_me'] = my_pending

    return render_template('documents/index.html',
                           documents=documents,
                           categories=categories,
                           organizations=organizations,
                           statuses=DOC_STATUSES,
                           priorities=DOC_PRIORITIES,
                           can_manage_routes=Permissions.documents_manage in get_current_user_permissions(),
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

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        if not title or len(title) > 500:
            flash('Укажите название до 500 символов', 'error')
            return redirect(url_for('documents.create'))

        if 'file' not in request.files or not request.files['file'].filename:
            flash('Прикрепите файл документа', 'error')
            return redirect(url_for('documents.create'))

        org = request.form.get('organization_id', type=int)
        if not org or not delegation.organizations().filter_by(id=org).first():
            abort(403)
        responsible = request.form.get('responsible_id', type=int)
        validate_people(org, [responsible] if responsible else [])
        info = None
        try:
            # Создаём документ
            category_id = request.form.get('category_id')

            doc = Document(
                title=title,
                description=request.form.get('description', '').strip(),
                category_id=int(category_id) if category_id and category_id.isdigit() else None,
                organization_id=org,
                responsible_id=responsible,
                author_id=user.id,
                status='draft',
                document_number=request.form.get('document_number', '').strip(),
                tags=request.form.get('tags', '').strip(),
                priority=request.form.get('priority', 'normal'),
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
                template = scoped(DocumentRouteTemplate.query, DocumentRouteTemplate.organization_id).filter_by(
                    id=template_id, organization_id=doc.organization_id
                ).first() if template_id and doc.organization_id else None
                if template_id and not template:
                    abort(403)
                route_steps = []
                if template:
                    for template_step in template.steps.order_by(DocumentRouteTemplateStep.order_index).all():
                        employee = TimeTrackingEmployee.query.filter_by(
                            organization_id=doc.organization_id, position=template_step.position,
                            is_active=True,
                        ).filter(TimeTrackingEmployee.user_id.isnot(None)).first()
                        if not employee or not employee.user or not employee.user.is_active:
                            raise ValueError(f'Не найден активный сотрудник с должностью «{template_step.position}»')
                        route_steps.append((employee.user_id, template_step.position, template_step.deadline_days))
                else:
                    approvers = request.form.getlist('approver_id')
                    route_steps = [(int(a), None, 3) for a in approvers if a and a.isdigit()]
                validate_people(doc.organization_id, [item[0] for item in route_steps])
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
                            due_at=datetime.utcnow() + timedelta(days=max(1, min(deadline_days, 365))),
                            status='pending',
                        )
                        db.session.add(step)
                    doc.status = 'on_approval'
                    notify_user(route_steps[0][0], doc.id, f'Требуется согласовать документ «{doc.title}»')
                    log_action(doc.id, 'sent_to_approval',
                               f'Согласующие: {len(route_steps)} чел.')

            db.session.commit()

        except Exception as error:
            db.session.rollback()
            if info:
                document_path(info['filepath']).unlink(missing_ok=True)
            if isinstance(error, HTTPException):
                raise
            flash('Ошибка при создании документа', 'error')
            return redirect(url_for('documents.create'))

        flash('Документ создан', 'success')
        return redirect(url_for('documents.view', doc_id=doc.id))

    categories = DocumentCategory.query.order_by(DocumentCategory.name).all()
    organizations = delegation.organizations().order_by(Organization.name).all()
    users = delegation.users().filter_by(is_active=True).order_by(User.username).all()
    route_templates = scoped(DocumentRouteTemplate.query, DocumentRouteTemplate.organization_id).all()
    return render_template('documents/create.html',
                           categories=categories,
                           organizations=organizations,
                           users=users,
                           priorities=DOC_PRIORITIES, route_templates=route_templates)


@bluprint_documents.route('/view/<int:doc_id>')
@login_required
@permissions_required([Permissions.documents_read, Permissions.documents_manage, Permissions.documents_approve])
def view(doc_id):
    """Карточка документа."""
    doc = visible_documents(get_current_user()).filter_by(id=doc_id).first_or_404()
    user = get_current_user()

    users = delegation.users().filter_by(is_active=True, organization_id=doc.organization_id).order_by(User.username).all()

    if not can_view_document(doc, user):
        flash('Нет доступа к этому документу', 'error')
        return redirect(url_for('documents.index'))

    versions = doc.versions.order_by(desc(DocumentVersion.version_number)).all()
    comments = doc.comments.filter_by(parent_id=None).order_by(desc(DocumentComment.created_at)).all()
    logs = DocumentLog.query.filter_by(document_id=doc.id)\
        .order_by(desc(DocumentLog.created_at)).limit(50).all()

    # Активный маршрут
    active_route = doc.approval_routes.filter_by(status='active').first()
    route_steps = []
    if active_route:
        route_steps = active_route.steps.order_by(DocumentApprovalStep.order_index).all()

    # Могу ли я согласовать на текущем шаге
    can_approve = False
    if active_route and doc.status == 'on_approval':
        current_step = next((s for s in route_steps if s.status == 'pending'), None)
        if current_step and current_step.approver_id == user.id and Permissions.documents_approve in get_current_user_permissions():
            can_approve = True

    can_edit = can_edit_document(doc, user)

    return render_template('documents/view.html',
                           doc=doc,
                           versions=versions,
                           comments=comments,
                           logs=logs,
                           route=active_route,
                           route_steps=route_steps,
                           can_approve=can_approve,
                           can_edit=can_edit,
                           statuses=DOC_STATUSES,
                           priorities=DOC_PRIORITIES,
                           users=users,
                           actions=DOC_ACTIONS,
                           now=datetime.utcnow())


@bluprint_documents.route('/view/<int:doc_id>/download/<int:version_id>')
@login_required
@permissions_required([Permissions.documents_read, Permissions.documents_manage, Permissions.documents_approve])
def download(doc_id, version_id):
    """Скачивание версии документа."""
    doc = visible_documents(get_current_user()).filter_by(id=doc_id).first_or_404()
    user = get_current_user()
    if not can_view_document(doc, user):
        flash('Нет доступа', 'error')
        return redirect(url_for('documents.index'))

    version = DocumentVersion.query.get_or_404(version_id)
    if version.document_id != doc.id:
        flash('Версия не принадлежит документу', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    full_path = document_path(version.filepath)
    if not full_path.is_file():
        flash('Файл не найден на диске', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    return send_file(full_path, as_attachment=True, download_name=version.filename)


@bluprint_documents.route('/view/<int:doc_id>/upload', methods=['POST'])
@login_required
@permissions_required([Permissions.documents_manage])
def upload_version(doc_id):
    """Загрузка новой версии."""
    doc = visible_documents(get_current_user()).filter_by(id=doc_id).first_or_404()
    user = get_current_user()
    if not can_edit_document(doc, user):
        flash('Нет прав загружать версии', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    if 'file' not in request.files or not request.files['file'].filename:
        flash('Выберите файл', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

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
    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка: {str(e)}', 'error')

    return redirect(url_for('documents.view', doc_id=doc_id))


@bluprint_documents.route('/view/<int:doc_id>/comment', methods=['POST'])
@login_required
@permissions_required([Permissions.documents_read, Permissions.documents_manage, Permissions.documents_approve])
def add_comment(doc_id):
    """Добавление комментария."""
    doc = visible_documents(get_current_user()).filter_by(id=doc_id).first_or_404()
    user = get_current_user()
    if not can_view_document(doc, user):
        flash('Нет доступа', 'error')
        return redirect(url_for('documents.index'))

    text = request.form.get('text', '').strip()
    if not text:
        flash('Комментарий пуст', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    parent_id = request.form.get('parent_id')
    parent_id = int(parent_id) if parent_id and parent_id.isdigit() else None

    if parent_id and not DocumentComment.query.filter_by(id=parent_id, document_id=doc.id).first():
        abort(404)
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
    doc = visible_documents(get_current_user()).filter_by(id=doc_id).first_or_404()
    user = get_current_user()

    if not can_edit_document(doc, user):
        flash('Нет прав', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    if doc.status == 'on_approval':
        flash('Документ уже на согласовании', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    approvers = request.form.getlist('approver_id')
    approvers = [int(a) for a in approvers if a and a.isdigit()]

    validate_people(doc.organization_id, approvers)
    if not approvers:
        flash('Выберите хотя бы одного согласующего', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    # Отменяем старые активные маршруты, если есть
    old = DocumentApprovalRoute.query.filter_by(document_id=doc.id, status='active').all()
    for r in old:
        r.status = 'cancelled'

    route = DocumentApprovalRoute(
        document_id=doc.id,
        name=request.form.get('route_name', 'Основной маршрут'),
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
            due_at=datetime.utcnow() + timedelta(days=3),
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
    doc = visible_documents(get_current_user()).filter_by(id=doc_id).first_or_404()
    db.session.refresh(doc, with_for_update=True)
    step = DocumentApprovalStep.query.get_or_404(step_id)
    first = step.route.steps.filter_by(status='pending').order_by(DocumentApprovalStep.order_index).first()
    if doc.status != 'on_approval' or step.route.status != 'active' or first != step:
        abort(409)
    user = get_current_user()

    if step.route.document_id != doc.id:
        flash('Шаг не относится к этому документу', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    if step.approver_id != user.id:
        flash('Вы не являетесь согласующим этого шага', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    if step.status != 'pending':
        flash('Решение уже принято', 'warning')
        return redirect(url_for('documents.view', doc_id=doc_id))

    decision = request.form.get('decision')
    comment = request.form.get('comment', '').strip()

    if decision not in ('approved', 'rejected'):
        flash('Неверное решение', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    step.decision = decision
    step.comment = comment
    step.status = decision
    step.decided_at = datetime.utcnow()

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
            doc.status = 'approved'
            step.route.status = 'completed'
            step.route.completed_at = datetime.utcnow()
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
    doc = visible_documents(get_current_user()).filter_by(id=doc_id).first_or_404()
    user = get_current_user()
    if not can_edit_document(doc, user):
        flash('Нет прав', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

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
    doc = visible_documents(get_current_user()).filter_by(id=doc_id).first_or_404()
    user = get_current_user()

    if not can_edit_document(doc, user) or (doc.author_id != user.id and not delegation.global_scope()):
        flash('Нет прав на удаление', 'error')
        return redirect(url_for('documents.view', doc_id=doc_id))

    # Удаляем файлы с диска
    for v in doc.versions:
        try:
            document_path(v.filepath).unlink(missing_ok=True)
        except Exception:
            pass

    db.session.delete(doc)
    db.session.commit()
    flash('Документ удалён', 'success')
    return redirect(url_for('documents.index'))


# ========== МОИ ЗАДАЧИ ==========

@bluprint_documents.route('/my-approvals')
@login_required
@permissions_required([Permissions.documents_read, Permissions.documents_manage, Permissions.documents_approve])
def my_approvals():
    """Документы, ожидающие моего согласования."""
    user = get_current_user()

    steps = DocumentApprovalStep.query.filter_by(
        approver_id=user.id, status='pending'
    ).join(DocumentApprovalRoute).filter(
        DocumentApprovalRoute.document_id.in_(visible_ids()),
        DocumentApprovalRoute.status == 'active'
    ).order_by(DocumentApprovalStep.created_at).all()

    return render_template('documents/my_approvals.html', steps=steps,
                           statuses=DOC_STATUSES)


@bluprint_documents.route('/notifications')
@login_required
@permissions_required([Permissions.documents_read, Permissions.documents_manage, Permissions.documents_approve])
def notifications():
    user = get_current_user()
    rows = DocumentNotification.query.filter(DocumentNotification.document_id.in_(visible_ids())).filter_by(user_id=user.id).order_by(
        DocumentNotification.created_at.desc()).limit(100).all()
    return render_template('documents/notifications.html', notifications=rows)


@bluprint_documents.route('/notifications/<int:notification_id>/read', methods=['POST'])
@login_required
@permissions_required([Permissions.documents_read, Permissions.documents_manage, Permissions.documents_approve])
def read_notification(notification_id):
    notification = DocumentNotification.query.filter(DocumentNotification.document_id.in_(visible_ids())).filter_by(
        id=notification_id, user_id=get_current_user().id).first_or_404()
    notification.read_at = datetime.utcnow()
    db.session.commit()
    return redirect(url_for('documents.view', doc_id=notification.document_id))


@bluprint_documents.route('/routes', methods=['GET', 'POST'])
@login_required
@permissions_required([Permissions.documents_manage])
def route_templates():
    organizations = delegation.organizations().order_by(Organization.name).all()
    if request.method == 'POST':
        org_id = request.form.get('organization_id', type=int)
        name = request.form.get('name', '').strip()
        positions = request.form.getlist('position[]')
        deadlines = request.form.getlist('deadline_days[]')
        if not delegation.organizations().filter_by(id=org_id).first() or not name:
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
        if not steps:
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
    templates = scoped(DocumentRouteTemplate.query, DocumentRouteTemplate.organization_id).order_by(DocumentRouteTemplate.created_at.desc()).all()
    return render_template('documents/routes.html', organizations=organizations, templates=templates)