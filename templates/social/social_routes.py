import hmac
import json
from datetime import date, datetime, time, timedelta

from flask import (
    Blueprint,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from models import ScheduledPost, SocialPlatform, SocialPost
from templates.base.database_helper import db
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import (
    get_current_user,
    get_current_user_permissions,
    login_required,
)
from templates.roles.permissions import Permissions as P

bluprint_social_routes = Blueprint('social', __name__, url_prefix='/social')
PLATFORMS = ('telegram', 'vk', 'ok', 'rutube', 'twitter', 'instagram')


@bluprint_social_routes.before_request
def protect_social():
    if not get_current_user():
        abort(401)
    rights = set(get_current_user_permissions())
    if not rights.intersection({P.social_read, P.social_manage}):
        abort(403)
    if not is_module_enabled('social'):
        abort(404)
    if request.endpoint not in ('social.social_history', 'social.scheduled_posts') and P.social_manage not in rights:
        abort(403)
    if request.method == 'POST':
        token = request.form.get('csrf_token', '')
        if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
            abort(403)


def legacy_platforms(value):
    try:
        items = json.loads(value or '[]')
    except (ValueError, TypeError):
        return []
    if not isinstance(items, list):
        return []
    return [p if isinstance(p, str) else p.get('platform') or p.get('name')
            for p in items if isinstance(p, (str, dict))]


def result_status(value):
    # Raw integration errors may include API tokens. Render only status.
    try:
        items = json.loads(value or '{}')
    except (ValueError, TypeError):
        return []
    return [(key, 'Успех' if item.get('success') else 'Ошибка') for key, item in items.items()
            if key in PLATFORMS and isinstance(item, dict)] if isinstance(items, dict) else []


@bluprint_social_routes.context_processor
def common():
    return {'can_manage_social': P.social_manage in get_current_user_permissions(),
            'legacy_platforms': legacy_platforms, 'result_status': result_status}


def date_filter(name):
    value = request.args.get(name, '')
    if not value:
        return None
    try:
        result = date.fromisoformat(value)
        if not 2000 <= result.year <= 2100:
            raise ValueError
        return result
    except ValueError:
        abort(400)


@bluprint_social_routes.route('/history')
@login_required
def social_history():
    user = get_current_user()
    query = SocialPost.query.filter_by(user_id=user.id)
    platform = request.args.get('platform', '')
    status = request.args.get('status', '')
    begin, end = date_filter('date_from'), date_filter('date_to')
    if platform:
        if platform not in PLATFORMS:
            abort(400)
        query = query.filter(SocialPost.platforms.icontains('"'+platform+'"', autoescape=True))
    if status:
        if status not in ('published', 'failed', 'draft', 'partial'):
            abort(400)
        query = query.filter_by(status=status)
    if begin and end and begin > end:
        abort(400)
    if begin:
        query = query.filter(SocialPost.published_at >= datetime.combine(begin, time.min))
    if end:
        query = query.filter(SocialPost.published_at < datetime.combine(end + timedelta(days=1), time.min))
    page = query.order_by(SocialPost.published_at.desc().nulls_last(), SocialPost.id.desc()).paginate(
        page=max(1, min(1000000, request.args.get('page', 1, type=int))), per_page=30, error_out=False)
    return render_template('social/history.html', posts=page.items, pagination=page, available_platforms=PLATFORMS,
                           filters={'platform': platform, 'status': status, 'date_from': request.args.get('date_from',''),
                                    'date_to': request.args.get('date_to','')})

@bluprint_social_routes.route('/scheduled')
@login_required
def scheduled_posts():
    user = get_current_user()
    status = request.args.get('status', '')
    labels = {'scheduled': 'Ожидает запуска', 'processing': 'В работе', 'completed': 'Завершено',
              'failed': 'Ошибка', 'cancelled': 'Отменено'}
    query = ScheduledPost.query.filter_by(user_id=user.id)
    if status:
        if status not in labels:
            abort(400)
        query = query.filter_by(status=status)
    page = query.order_by(ScheduledPost.scheduled_time.asc(), ScheduledPost.id).paginate(
        page=max(1, min(1000000, request.args.get('page', 1, type=int))), per_page=30, error_out=False)
    return render_template('social/scheduled.html', scheduled_posts=page.items, page=page, statuses=labels, status=status)

@bluprint_social_routes.route('/platforms')
@login_required
def social_platforms():
    user = get_current_user()
    platforms = SocialPlatform.query.filter_by(user_id=user.id).all()
    return render_template('social/platforms.html', platforms=platforms)

@bluprint_social_routes.route('/platforms/add', methods=['GET', 'POST'])
@login_required
def add_platform():
    user = get_current_user()
    if request.method == 'POST':
        platform = SocialPlatform(
            platform_name=request.form.get('platform_name'),
            platform_type=request.form.get('platform_type'),
            api_key=request.form.get('api_key'),
            api_secret=request.form.get('api_secret'),
            access_token=request.form.get('access_token'),
            token_secret=request.form.get('token_secret'),
            group_id=request.form.get('group_id'),
            channel_id=request.form.get('channel_id'),
            is_active=request.form.get('is_active') == 'on',
            user_id=user.id
        )
        db.session.add(platform)
        db.session.commit()
        flash('Платформа добавлена', 'success')
        return redirect(url_for('social.social_platforms'))
    return render_template('social/add_platform.html')

@bluprint_social_routes.route('/platforms/<int:platform_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_platform(platform_id):
    user = get_current_user()
    platform = SocialPlatform.query.get_or_404(platform_id)
    if platform.user_id != user.id:
        flash('Нет прав', 'error')
        return redirect(url_for('social.social_platforms'))
    if request.method == 'POST':
        platform.platform_name = request.form.get('platform_name')
        platform.platform_type = request.form.get('platform_type')
        platform.api_key = request.form.get('api_key') or platform.api_key
        platform.api_secret = request.form.get('api_secret') or platform.api_secret
        platform.access_token = request.form.get('access_token') or platform.access_token
        platform.token_secret = request.form.get('token_secret') or platform.token_secret
        platform.group_id = request.form.get('group_id')
        platform.channel_id = request.form.get('channel_id')
        platform.is_active = request.form.get('is_active') == 'on'
        db.session.commit()
        flash('Платформа обновлена', 'success')
        return redirect(url_for('social.social_platforms'))
    return render_template('social/edit_platform.html', platform=platform)

@bluprint_social_routes.post('/platforms/<int:platform_id>/delete')
@login_required
def delete_platform(platform_id):
    user = get_current_user()
    platform = SocialPlatform.query.get_or_404(platform_id)
    if platform.user_id != user.id:
        flash('Нет прав', 'error')
        return redirect(url_for('social.social_platforms'))
    db.session.delete(platform)
    db.session.commit()
    flash('Платформа удалена', 'success')
    return redirect(url_for('social.social_platforms'))

@bluprint_social_routes.post('/delete_post/<int:post_id>')
@login_required
def delete_post(post_id):
    user = get_current_user()
    post = SocialPost.query.get_or_404(post_id)
    if post.user_id != user.id:
        flash('Нет прав', 'error')
        return redirect(url_for('social.social_history'))
    db.session.delete(post)
    db.session.commit()
    flash('Публикация удалена', 'success')
    return redirect(url_for('social.social_history'))

@bluprint_social_routes.post('/cancel_scheduled/<int:post_id>')
@login_required
def cancel_scheduled(post_id):
    user = get_current_user()
    post = ScheduledPost.query.filter_by(id=post_id, user_id=user.id).with_for_update().first_or_404()
    if post.user_id != user.id:
        flash('Нет прав', 'error')
        return redirect(url_for('social.scheduled_posts'))
    if post.status != 'scheduled':
        abort(409, description='Публикация уже не ожидает запуска.')
    post.status = 'cancelled'
    db.session.commit()
    flash('Запланированная публикация отменена', 'success')
    return redirect(url_for('social.scheduled_posts'))