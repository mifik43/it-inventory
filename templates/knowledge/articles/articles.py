# templates/knowledge/articles/articles.py
import json
import os
import uuid

from flask import (Blueprint, render_template, request, redirect,
                   url_for, flash, jsonify, session, send_file)
from markupsafe import escape
from werkzeug.utils import secure_filename

from templates.base.database_helper import db
from templates.base.requirements import (
    login_required, permissions_required, get_current_user_permissions
)
from templates.roles.permissions import Permissions
from models import (
    Article, User, ArticleScreenshot,
    KnowledgeDiagram, PasswordFolder, PasswordEntry,
)
from flask import abort
from templates.password_manager.disclosure import issue_secret
from templates.password_manager.access import user_can_edit_entry
from templates.password_manager.crypto import encrypt_password


# ============================================================
# НАСТРОЙКИ ЗАГРУЗКИ ФАЙЛОВ
# ============================================================

UPLOAD_FOLDER = 'static/uploads'
SCREENSHOTS_FOLDER = 'static/uploads/screenshots'
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'bmp', 'webp'}
MAX_FILE_SIZE = 16 * 1024 * 1024  # 16 МБ

os.makedirs(SCREENSHOTS_FOLDER, exist_ok=True)


# ============================================================
# BLUEPRINT
# ============================================================

bluprint_articles_routes = Blueprint('articles', __name__)


# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ (СКРИНШОТЫ)
# ============================================================

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def save_screenshot(file, article_id):
    """Сохраняет скриншот и возвращает информацию о файле."""
    if not (file and file.filename and allowed_file(file.filename)):
        return None

    file.seek(0, 2)
    file_size = file.tell()
    file.seek(0)

    if file_size > MAX_FILE_SIZE:
        raise ValueError(
            f"Файл слишком большой. Максимальный размер: {MAX_FILE_SIZE // (1024 * 1024)}MB"
        )

    filename = secure_filename(file.filename)
    unique_filename = f"{article_id}_{uuid.uuid4().hex[:8]}_{filename}"
    filepath = os.path.join(SCREENSHOTS_FOLDER, unique_filename)
    file.save(filepath)

    return {
        'filename': unique_filename,
        'original_filename': filename,
        'file_size': file_size,
        'filepath': filepath,
    }


def delete_screenshot_file(filename):
    """Удаляет физический файл скриншота."""
    try:
        os.remove(os.path.join(SCREENSHOTS_FOLDER, filename))
    except OSError:
        pass


# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ (СИНХРОНИЗАЦИЯ ПАРОЛЕЙ СХЕМ)
# ============================================================

def _get_or_create_diagram_folder(org_id=None):
    """Находит/создаёт папку «Схемы сети» для паролей."""
    folder = PasswordFolder.query.filter_by(
        name='Схемы сети', organization_id=org_id
    ).first()
    if not folder:
        folder = PasswordFolder(name='Схемы сети', organization_id=org_id)
        db.session.add(folder)
        db.session.flush()
    return folder


def _sync_diagram_passwords(diagram_data, diagram_title, user_id, can_manage_passwords):
    """
    Для каждого узла, где есть login или password:
    - создаёт/обновляет PasswordEntry в папке «Схемы сети»
    - записывает в узел password_entry_id и login
    - удаляет поле password из JSON (не храним в открытом виде)
    """
    if isinstance(diagram_data, str):
        try:
            diagram_data = json.loads(diagram_data)
        except ValueError:
            abort(400)

    if not isinstance(diagram_data, dict) or not isinstance(diagram_data.get('nodes', []), list):
        abort(400)
    nodes = diagram_data.get('nodes', [])
    if not nodes:
        return diagram_data

    folder = None
    for node in nodes:
        if not isinstance(node, dict):
            abort(400)
        login = (node.get('login') or '').strip()
        password = node.get('password') or ''
        entry_id = node.get('password_entry_id')

        if not login and not password and not entry_id:
            node.pop('password', None)
            continue

        if not can_manage_passwords:
            node['login'] = login
            node.pop('password', None)
            continue

        if folder is None:
            folder = _get_or_create_diagram_folder(
                org_id=(session.get('current_org_id')
                        if session.get('current_org_id') != 'all' else None)
            )

        entry = PasswordEntry.query.get(entry_id) if entry_id else None
        if entry_id and (not entry or entry.folder_id != folder.id or not user_can_edit_entry(user_id, entry)):
            abort(403)
        entry_name = f'Схема: {diagram_title} — {node.get("label") or "узел"}'

        if entry is None:
            encrypted = encrypt_password(password)
            entry = PasswordEntry(
                folder_id=folder.id,
                name=entry_name,
                username=login,
                password_encrypted=encrypted,
                notes=f'Узел схемы «{diagram_title}»',
                created_by=user_id,
            )
            db.session.add(entry)
            db.session.flush()
            node['password_entry_id'] = entry.id
        else:
            entry.name = entry_name
            entry.username = login
            if password:
                entry.password_encrypted = encrypt_password(password)

        node['login'] = login
        node.pop('password', None)

    return diagram_data


def _has_manage_passwords():
    """Проверяет, есть ли у текущего пользователя право управлять паролями."""
    try:
        perms = get_current_user_permissions()
        return Permissions.password_manager_manage in perms
    except Exception:
        return False


# ============================================================
# СТАТЬИ
# ============================================================

@bluprint_articles_routes.route('/articles_list')
@permissions_required(Permissions.articles_read)
def articles_list():
    articles = db.session.query(Article, User.username.label('author_name'))\
        .join(User, Article.author_id == User.id)\
        .filter(Article.is_published == True)\
        .order_by(Article.updated_at.desc())\
        .all()

    categories = db.session.query(Article.category)\
        .filter(Article.is_published == True)\
        .distinct()\
        .order_by(Article.category)\
        .all()
    category_list = [c[0] for c in categories]

    from datetime import datetime
    today = datetime.now().date()
    today_updated = db.session.query(db.func.count(Article.id))\
        .filter(db.func.date(Article.updated_at) == today)\
        .filter(Article.is_published == True)\
        .scalar() or 0

    return render_template(
        'knowledge/articles/articles.html',
        articles=articles,
        categories=category_list,
        today_updated=today_updated,
    )


@bluprint_articles_routes.route('/add_article', methods=['GET', 'POST'])
@permissions_required(Permissions.articles_manage)
def add_article():
    source = None
    if 'ticket_id' in request.args:
        from templates.helpdesk.scope import is_staff, visible_tickets
        ticket_id = request.args.get('ticket_id', type=int)
        if not is_staff() or not ticket_id:
            abort(403)
        source = visible_tickets().filter_by(id=ticket_id).first_or_404()
        if not source.resolution:
            abort(404)
    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        content = request.form.get('content', '').strip()
        category = request.form.get('category', '').strip()
        tags = request.form.get('tags', '').strip()
        is_published = request.form.get('is_published') == '1'

        if not title or not content:
            flash('Заголовок и содержание обязательны для заполнения', 'error')
            return render_template('knowledge/articles/add_article.html', source=source)

        article = Article(
            title=title,
            # Article bodies support HTML, while HelpDesk solutions are plain text.
            content=str(escape(content)) if source else content,
            category=category,
            tags=tags,
            author_id=session['user_id'],
            is_published=is_published,
        )
        db.session.add(article)
        db.session.flush()

        uploaded_count = 0
        if 'screenshots' in request.files:
            for file in request.files.getlist('screenshots'):
                if file and file.filename:
                    try:
                        info = save_screenshot(file, article.id)
                    except ValueError as e:
                        flash(str(e), 'warning')
                        continue
                    if info:
                        db.session.add(ArticleScreenshot(
                            article_id=article.id,
                            filename=info['filename'],
                            original_filename=info['original_filename'],
                            file_size=info['file_size'],
                        ))
                        uploaded_count += 1

        try:
            db.session.commit()
            msg = 'Статья успешно создана!'
            if uploaded_count:
                msg += f' Загружено {uploaded_count} скриншотов.'
            flash(msg, 'success')
            if not article.is_published:
                return redirect(url_for('articles.edit_article', article_id=article.id))
            return redirect(url_for('articles.view_article', article_id=article.id))
        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка при создании статьи: {str(e)}', 'error')

    return render_template('knowledge/articles/add_article.html', source=source)


@bluprint_articles_routes.route('/articles/<int:article_id>')
@permissions_required(Permissions.articles_read)
def view_article(article_id):
    article = Article.query.get_or_404(article_id)
    if not article.is_published and article.author_id != session.get('user_id'):
        abort(404)
    article.views = (article.views or 0) + 1
    db.session.commit()

    author = User.query.get(article.author_id)

    return render_template(
        'knowledge/articles/view_article.html',
        article=article,
        screenshots=article.screenshots,
        author_name=author.username if author else 'Неизвестен',
    )


@bluprint_articles_routes.route('/edit_article/<int:article_id>', methods=['GET', 'POST'])
@permissions_required(Permissions.articles_manage)
def edit_article(article_id):
    article = Article.query.get_or_404(article_id)

    if (article.author_id != session.get('user_id')
            and session.get('role') not in ('admin', 'superadmin')):
        flash('У вас нет прав для редактирования этой статьи', 'error')
        return redirect(url_for('articles.articles_list'))

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        content = request.form.get('content', '').strip()
        category = request.form.get('category', '').strip()
        tags = request.form.get('tags', '').strip()
        is_published = request.form.get('is_published') == '1'

        if not title or not content:
            flash('Заголовок и содержание обязательны', 'error')
            return render_template('knowledge/articles/edit_article.html',
                                   article=article,
                                   screenshots=article.screenshots)

        article.title = title
        article.content = content
        article.category = category
        article.tags = tags
        article.is_published = is_published

        from datetime import datetime
        article.updated_at = datetime.utcnow()

        if 'screenshots' in request.files:
            for file in request.files.getlist('screenshots'):
                if file and file.filename:
                    try:
                        info = save_screenshot(file, article.id)
                    except ValueError as e:
                        flash(str(e), 'warning')
                        continue
                    if info:
                        db.session.add(ArticleScreenshot(
                            article_id=article.id,
                            filename=info['filename'],
                            original_filename=info['original_filename'],
                            file_size=info['file_size'],
                        ))

        try:
            db.session.commit()
            flash('Статья успешно обновлена!', 'success')
            return redirect(url_for('articles.view_article', article_id=article.id))
        except Exception as e:
            db.session.rollback()
            flash(f'Ошибка при обновлении статьи: {str(e)}', 'error')

    return render_template('knowledge/articles/edit_article.html',
                           article=article,
                           screenshots=article.screenshots)


@bluprint_articles_routes.route('/delete_article/<int:article_id>')
@permissions_required(Permissions.articles_manage)
def delete_article(article_id):
    article = Article.query.get_or_404(article_id)

    if (article.author_id != session.get('user_id')
            and session.get('role') not in ('admin', 'superadmin')):
        flash('У вас нет прав для удаления этой статьи', 'error')
        return redirect(url_for('articles.articles_list'))

    try:
        for screenshot in article.screenshots:
            delete_screenshot_file(screenshot.filename)
        db.session.delete(article)
        db.session.commit()
        flash('Статья и все связанные скриншоты успешно удалены!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка при удалении статьи: {str(e)}', 'error')

    return redirect(url_for('articles.articles_list'))


# ============================================================
# СКРИНШОТЫ СТАТЕЙ
# ============================================================

@bluprint_articles_routes.route('/articles/screenshot/<int:screenshot_id>/description',
                                methods=['POST'])
@permissions_required(Permissions.articles_manage)
def update_screenshot_description(screenshot_id):
    data = request.get_json()
    if not data or 'description' not in data:
        return jsonify({'success': False, 'error': 'Неверные данные'})

    screenshot = ArticleScreenshot.query.get(screenshot_id)
    if not screenshot:
        return jsonify({'success': False, 'error': 'Скриншот не найден'})

    article = Article.query.get(screenshot.article_id)
    if (article.author_id != session.get('user_id')
            and session.get('role') not in ('admin', 'superadmin')):
        return jsonify({'success': False, 'error': 'Нет прав доступа'})

    try:
        screenshot.description = data['description']
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)})


@bluprint_articles_routes.route('/delete_screenshot/<int:screenshot_id>')
@permissions_required(Permissions.articles_manage)
def delete_screenshot(screenshot_id):
    screenshot = ArticleScreenshot.query.get(screenshot_id)
    if not screenshot:
        flash('Скриншот не найден', 'error')
        return redirect(url_for('articles.articles_list'))

    article = Article.query.get(screenshot.article_id)
    if (article.author_id != session.get('user_id')
            and session.get('role') not in ('admin', 'superadmin')):
        flash('У вас нет прав для удаления этого скриншота', 'error')
        return redirect(url_for('articles.view_article', article_id=article.id))

    try:
        delete_screenshot_file(screenshot.filename)
        article_id = screenshot.article_id
        db.session.delete(screenshot)
        db.session.commit()
        flash('Скриншот успешно удалён!', 'success')
        return redirect(url_for('articles.edit_article', article_id=article_id))
    except Exception as e:
        db.session.rollback()
        flash(f'Ошибка при удалении скриншота: {str(e)}', 'error')
        return redirect(url_for('articles.edit_article', article_id=article.id))


# ============================================================
# СХЕМЫ (диаграммы)
# ============================================================

@bluprint_articles_routes.route('/diagrams')
@permissions_required(Permissions.articles_read)
def diagrams_list():
    current_org = session.get('current_org_id')
    q = KnowledgeDiagram.query
    if current_org and current_org != 'all':
        q = q.filter(
            (KnowledgeDiagram.organization_id == current_org) |
            (KnowledgeDiagram.organization_id.is_(None))
        )
    diagrams = q.order_by(KnowledgeDiagram.updated_at.desc()).all()
    return render_template('knowledge/diagrams/diagrams.html', diagrams=diagrams)


@bluprint_articles_routes.route('/diagrams/create', methods=['GET', 'POST'])
@permissions_required(Permissions.articles_manage)
def diagram_create():
    if request.method == 'POST':
        title = (request.form.get('title') or '').strip()
        if not title:
            flash('Название обязательно', 'error')
            return redirect(url_for('articles.diagram_create'))

        raw_data = request.form.get('data') or '{"nodes":[],"edges":[]}'
        can_manage_pw = _has_manage_passwords()

        synced_data = _sync_diagram_passwords(
            raw_data, title, session.get('user_id'), can_manage_pw
        )

        diagram = KnowledgeDiagram(
            title=title,
            description=(request.form.get('description') or '').strip(),
            category=request.form.get('category', 'Общее'),
            data=json.dumps(synced_data) if not isinstance(synced_data, str) else synced_data,
            article_id=request.form.get('article_id') or None,
            organization_id=(session.get('current_org_id')
                             if session.get('current_org_id') != 'all' else None),
            created_by=session.get('user_id'),
        )
        db.session.add(diagram)
        db.session.commit()
        flash('Схема создана', 'success')
        return redirect(url_for('articles.diagram_edit', diagram_id=diagram.id))

    articles = Article.query.order_by(Article.title).all()
    return render_template('knowledge/diagrams/diagram_form.html',
                           diagram=None, articles=articles)


@bluprint_articles_routes.route('/diagrams/<int:diagram_id>/edit', methods=['GET', 'POST'])
@permissions_required(Permissions.articles_manage)
def diagram_edit(diagram_id):
    diagram = KnowledgeDiagram.query.get_or_404(diagram_id)

    if request.method == 'POST':
        new_title = (request.form.get('title') or diagram.title).strip()

        raw_data = request.form.get('data') or diagram.data
        can_manage_pw = _has_manage_passwords()

        synced_data = _sync_diagram_passwords(
            raw_data, new_title, session.get('user_id'), can_manage_pw
        )

        diagram.title = new_title
        diagram.description = (request.form.get('description') or '').strip()
        diagram.category = request.form.get('category', diagram.category)
        diagram.data = (json.dumps(synced_data)
                        if not isinstance(synced_data, str) else synced_data)
        diagram.article_id = request.form.get('article_id') or None
        db.session.commit()
        flash('Схема сохранена', 'success')
        return redirect(url_for('articles.diagram_edit', diagram_id=diagram.id))

    articles = Article.query.order_by(Article.title).all()
    return render_template('knowledge/diagrams/diagram_form.html',
                           diagram=diagram, articles=articles)


@bluprint_articles_routes.route('/diagrams/<int:diagram_id>')
@permissions_required(Permissions.articles_read)
def diagram_view(diagram_id):
    diagram = KnowledgeDiagram.query.get_or_404(diagram_id)
    return render_template('knowledge/diagrams/diagram_view.html', diagram=diagram)


@bluprint_articles_routes.route('/diagrams/<int:diagram_id>/delete', methods=['POST'])
@permissions_required(Permissions.articles_manage)
def diagram_delete(diagram_id):
    diagram = KnowledgeDiagram.query.get_or_404(diagram_id)
    db.session.delete(diagram)
    db.session.commit()
    flash('Схема удалена', 'success')
    return redirect(url_for('articles.diagrams_list'))


@bluprint_articles_routes.post('/diagrams/<int:diagram_id>/node/<node_id>/password')
@permissions_required(Permissions.articles_read)
@permissions_required([Permissions.password_manager_read])
def diagram_node_password(diagram_id, node_id):
    """JSON: возвращает логин и расшифрованный пароль для узла схемы."""
    diagram = KnowledgeDiagram.query.get_or_404(diagram_id)

    try:
        data = (json.loads(diagram.data)
                if isinstance(diagram.data, str) else diagram.data)
    except Exception:
        return jsonify({'success': False, 'error': 'Повреждённые данные схемы'}), 400

    node = next((n for n in (data.get('nodes') or [])
                 if n.get('id') == node_id), None)
    if not node:
        return jsonify({'success': False, 'error': 'Узел не найден'}), 404

    entry_id = node.get('password_entry_id')
    if not entry_id:
        return jsonify({'success': False, 'error': 'У узла нет сохранённого пароля'}), 404

    return issue_secret(entry_id, with_login=True)
