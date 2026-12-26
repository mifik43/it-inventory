from logger import logger

from flask import render_template, request, redirect, url_for, flash, Blueprint, Response
from sqlalchemy import func, or_

from models import WtwareConfig, WtwareDeployment, WtwareConfigRevision
from templates.base.database_helper import db

# Импорт вспомогательных модулей
from wtware_client import WTwareClient
from templates.base.requirements import permissions_required, get_current_user
from templates.roles.permissions import Permissions
from templates.base.legacy_scope import organization_predicate, scoped_query, scoped_row, creation_organization
from templates.wtware.profile_service import render_profile, save_revision, validate_target

bluprint_wtware_routes = Blueprint("wtware", __name__)


def _form_profile_values(form):
    platform = (form.get('platform') or 'wtware').strip().lower()
    protocol = (form.get('connection_protocol') or 'rdp').strip().lower()
    validate_target(platform, protocol)
    port = int(form.get('server_port') or {'rdp': 3389, 'vnc': 5900, 'ssh': 22}[protocol])
    if not 1 <= port <= 65535:
        raise ValueError('Порт должен быть от 1 до 65535')
    return platform, protocol, port


# ========== МАРШРУТЫ ДЛЯ WTWARE ==========

@bluprint_wtware_routes.route('/wtware')
@permissions_required(Permissions.wtware_read)
def wtware_list():
    logger.info("Запуск wtware_list")
    db_session = db.session

    visible = scoped_query(WtwareConfig)
    try:
        query = visible.order_by(WtwareConfig.name, WtwareConfig.created_at.desc())
        configs = query.all()

        logger.info("Найдено конфигураций WTware: %d", len(configs))
        return render_template('wtware/wtware_list.html', configs=configs)

    except Exception as e:
        logger.error("Ошибка в wtware_list: %s", str(e), exc_info=True)
        flash(f'Ошибка при загрузке конфигураций: {str(e)}', 'error')
        return render_template('wtware/wtware_list.html', configs=[])


@bluprint_wtware_routes.route('/add_wtware', methods=['GET', 'POST'])
@permissions_required(Permissions.wtware_manage)
def add_wtware():
    organization_id = creation_organization()
    logger.info("Запуск add_wtware, метод=%s", request.method)
    db_session = db.session

    if request.method == 'POST':
        logger.debug("Данные формы: name=%s, version=%s, server_ip=%s, status=%s",
                      request.form.get('name', ''), request.form.get('version', ''),
                      request.form.get('server_ip', ''), request.form.get('status', ''))

        name = request.form.get('name', '').strip()
        version = request.form.get('version', '')
        server_ip = request.form.get('server_ip', '')
        screen_width = request.form.get('screen_width', 1024)
        screen_height = request.form.get('screen_height', 768)
        auto_start = request.form.get('auto_start', '')
        network_drive = request.form.get('network_drive', '')
        printer_config = request.form.get('printer_config', '')
        startup_script = request.form.get('startup_script', '')
        shutdown_script = request.form.get('shutdown_script', '')
        custom_config = request.form.get('custom_config', '')
        status = request.form.get('status', 'Активна')
        notes = request.form.get('notes', '')
        if not name:
            flash('Название профиля обязательно', 'error')
            return render_template('wtware/add_wtware.html'), 400
        try:
            platform, protocol, port = _form_profile_values(request.form)
        except (ValueError, TypeError):
            flash('Проверьте целевую платформу, протокол и порт', 'error')
            return render_template('wtware/add_wtware.html'), 400

        try:
            if platform == 'wtware' and not server_ip.strip():
                raise ValueError('Укажите адрес сервера для профиля WTware')
            if platform == 'linux' and not server_ip.strip():
                raise ValueError('Укажите адрес сервера для Linux-профиля')
            logger.info("Создание новой конфигурации WTware: name=%s, status=%s",
                         name, status)
            config = WtwareConfig(
                organization_id=organization_id,
                name=name,
                version=version,
                server_ip=server_ip,
                server_port=port,
                platform=platform,
                connection_protocol=protocol,
                screen_width=int(screen_width) if screen_width else 1024,
                screen_height=int(screen_height) if screen_height else 768,
                auto_start=auto_start or None,
                network_drive=network_drive or None,
                printer_config=printer_config or None,
                startup_script=startup_script or None,
                shutdown_script=shutdown_script or None,
                custom_config=custom_config or None,
                status=status,
                notes=notes or None,
            )
            db_session.add(config)
            db_session.flush()
            actor = get_current_user()
            save_revision(config, actor.id if actor else None)
            db_session.commit()
            logger.info("Конфигурация WTware добавлена успешно, id=%s name=%s",
                         config.id, config.name)
            flash('Конфигурация WTware успешно добавлена!', 'success')
            return redirect(url_for('wtware.wtware_list'))

        except (ValueError, TypeError) as e:
            db_session.rollback()
            flash(str(e), 'error')
            return render_template('wtware/add_wtware.html'), 400
        except Exception as e:
            db_session.rollback()
            logger.error("Ошибка при добавлении конфигурации WTware: %s", str(e), exc_info=True)
            flash(f'Ошибка при добавлении конфигурации: {str(e)}', 'error')

    logger.debug("Рендер формы добавления конфигурации WTware")
    return render_template('wtware/add_wtware.html')


@bluprint_wtware_routes.route('/edit_wtware/<int:config_id>', methods=['GET', 'POST'])
@permissions_required(Permissions.wtware_manage)
def edit_wtware(config_id):
    logger.info("Запуск edit_wtware, config_id=%s, метод=%s", config_id, request.method)
    db_session = db.session

    wtware_config = scoped_row(WtwareConfig, config_id)
    try:

        if not wtware_config:
            logger.warning("Конфигурация не найдена: config_id=%s", config_id)
            flash('Конфигурация не найдена', 'error')
            return redirect(url_for('wtware.wtware_list'))

        if request.method == 'POST':
            logger.debug("Данные формы редактирования: config_id=%s, name=%s, version=%s, status=%s",
                         config_id,
                         request.form.get('name', ''), request.form.get('version', ''),
                         request.form.get('status', ''))

            name = request.form.get('name', '').strip()
            version = request.form.get('version', '')
            server_ip = request.form.get('server_ip', '')
            screen_width = request.form.get('screen_width', 1024)
            screen_height = request.form.get('screen_height', 768)
            auto_start = request.form.get('auto_start', '')
            network_drive = request.form.get('network_drive', '')
            printer_config = request.form.get('printer_config', '')
            startup_script = request.form.get('startup_script', '')
            shutdown_script = request.form.get('shutdown_script', '')
            custom_config = request.form.get('custom_config', '')
            status = request.form.get('status', 'Активна')
            notes = request.form.get('notes', '')
            if not name:
                flash('Название профиля обязательно', 'error')
                return render_template('wtware/edit_wtware.html', wtware_config=wtware_config)
            try:
                if not server_ip.strip():
                    raise ValueError('Укажите адрес сервера для профиля')
                platform, protocol, port = _form_profile_values(request.form)
            except (ValueError, TypeError):
                flash('Проверьте целевую платформу, протокол и порт', 'error')
                return render_template('wtware/edit_wtware.html', wtware_config=wtware_config), 400

            try:
                logger.info("Обновление конфигурации WTware: config_id=%s, name=%s, status=%s",
                             config_id, name, status)
                scoped_query(WtwareConfig).filter(WtwareConfig.id == config_id).update({
                    WtwareConfig.name: name,
                    WtwareConfig.version: version,
                    WtwareConfig.server_ip: server_ip,
                    WtwareConfig.server_port: port,
                    WtwareConfig.platform: platform,
                    WtwareConfig.connection_protocol: protocol,
                    WtwareConfig.screen_width: int(screen_width) if screen_width else 1024,
                    WtwareConfig.screen_height: int(screen_height) if screen_height else 768,
                    WtwareConfig.auto_start: auto_start or None,
                    WtwareConfig.network_drive: network_drive or None,
                    WtwareConfig.printer_config: printer_config or None,
                    WtwareConfig.startup_script: startup_script or None,
                    WtwareConfig.shutdown_script: shutdown_script or None,
                    WtwareConfig.custom_config: custom_config or None,
                    WtwareConfig.status: status,
                    WtwareConfig.notes: notes or None,
                    WtwareConfig.updated_at: func.now(),
                })
                wtware_config.auto_start = auto_start or None
                wtware_config.network_drive = network_drive or None
                wtware_config.printer_config = printer_config or None
                wtware_config.startup_script = startup_script or None
                wtware_config.shutdown_script = shutdown_script or None
                wtware_config.status = status
                wtware_config.notes = notes or None
                wtware_config.platform = platform
                wtware_config.connection_protocol = protocol
                wtware_config.server_port = port
                wtware_config.server_ip = server_ip
                wtware_config.name = name
                wtware_config.version = version
                wtware_config.screen_width = int(screen_width) if screen_width else 1024
                wtware_config.screen_height = int(screen_height) if screen_height else 768
                wtware_config.custom_config = custom_config or None
                db_session.flush()
                actor = get_current_user()
                save_revision(wtware_config, actor.id if actor else None)
                db_session.commit()
                logger.info("Конфигурация WTware обновлена успешно: config_id=%s", config_id)
                flash('Конфигурация WTware успешно обновлена!', 'success')
                return redirect(url_for('wtware.wtware_list'))

            except Exception as e:
                db_session.rollback()
                logger.error("Ошибка при обновлении конфигурации WTware config_id=%s: %s",
                              config_id, str(e), exc_info=True)
                flash(f'Ошибка при обновлении конфигурации: {str(e)}', 'error')

        logger.debug("Рендер формы редактирования конфигурации WTware: config_id=%s", config_id)
        return render_template('wtware/edit_wtware.html', wtware_config=wtware_config)

    except Exception as e:
        logger.error("Ошибка в edit_wtware для config_id=%s: %s", config_id, str(e), exc_info=True)
        flash(f'Ошибка при загрузке конфигурации: {str(e)}', 'error')
        return redirect(url_for('wtware.wtware_list'))


@bluprint_wtware_routes.post('/delete_wtware/<int:config_id>')
@permissions_required(Permissions.wtware_manage)
def delete_wtware(config_id):
    config = scoped_row(WtwareConfig, config_id)
    if not config:
        flash('Профиль не найден', 'error')
        return redirect(url_for('wtware.wtware_list'))
    db.session.delete(config)
    db.session.commit()
    flash('Профиль и его ревизии удалены', 'success')
    return redirect(url_for('wtware.wtware_list'))


@bluprint_wtware_routes.route('/wtware_search')
@permissions_required(Permissions.wtware_read)
def wtware_search():
    query = request.args.get('q', '')
    logger.info("Запуск wtware_search, query=%s", query)
    db_session = db.session

    visible = scoped_query(WtwareConfig)
    try:
        patterns = [f'%{query}%']
        configs = visible.filter(
            or_(
                WtwareConfig.name.ilike(patterns[0]),
                WtwareConfig.server_ip.ilike(patterns[0]),
                WtwareConfig.version.ilike(patterns[0]),
                WtwareConfig.notes.ilike(patterns[0]),
            )
        ).order_by(WtwareConfig.name, WtwareConfig.created_at.desc()).all()

        logger.info("Найдено конфигураций по запросу '%s': %d", query, len(configs))
        return render_template('wtware/wtware_list.html', configs=configs, search_query=query)

    except Exception as e:
        logger.error("Ошибка при поиске конфигураций WTware: %s", str(e), exc_info=True)
        flash(f'Ошибка при поиске: {str(e)}', 'error')
        return render_template('wtware/wtware_list.html', configs=[], search_query=query)


# ========== ЭКСПОРТ / ИМПОРТ ==========

@bluprint_wtware_routes.route('/export/wtware')
@permissions_required(Permissions.wtware_read)
def export_wtware():
    return redirect(url_for('export_data', data_type='wtware.wtware_list'))


@bluprint_wtware_routes.route('/import/wtware', methods=['GET', 'POST'])
@permissions_required(Permissions.wtware_manage)
def import_wtware():
    return redirect(url_for('import_data', data_type='wtware.wtware_list'), code=307)


# ========== МАРШРУТЫ ДЛЯ УДАЛЕННОГО УПРАВЛЕНИЯ WTWARE ==========

@bluprint_wtware_routes.route('/wtware_connect/<int:config_id>', methods=['GET'])
@permissions_required(Permissions.wtware_read)
def wtware_connect(config_id):
    """Подключение к устройству WTware"""
    logger.info("Запуск wtware_connect, config_id=%s, метод=%s", config_id, request.method)
    db_session = db.session

    config = scoped_row(WtwareConfig, config_id)
    try:
        if not config:
            logger.warning("Конфигурация не найдена: config_id=%s", config_id)
            flash('Конфигурация не найдена', 'error')
            return redirect(url_for('wtware.wtware_list'))

        system_info = {}

        logger.info("Рендер страницы подключения к WTware: config_id=%s", config_id)
        try:
            generated_profile = render_profile(config)
            profile_error = None
        except ValueError as exc:
            generated_profile = ''
            profile_error = str(exc)
        return render_template('wtware/wtware_connect.html',
                              wtware_config=config,
                              system_info=system_info,
                              generated_profile=generated_profile,
                              profile_error=profile_error)

    except Exception as e:
        logger.error("Ошибка в wtware_connect для config_id=%s: %s", config_id, str(e), exc_info=True)
        flash(f'Ошибка при загрузке страницы подключения: {str(e)}', 'error')
        return redirect(url_for('wtware.wtware_list'))


@bluprint_wtware_routes.route('/wtware_deploy_config/<int:config_id>', methods=['POST'])
@permissions_required(Permissions.wtware_manage)
def wtware_deploy_config(config_id):
    scoped_row(WtwareConfig, config_id)
    """No reliable, authenticated deployment transport is configured yet."""
    flash('Автоматическое применение отключено. Скачайте ревизию и разверните ее официальным способом для выбранной платформы.', 'warning')
    return redirect(url_for('wtware.wtware_revisions', config_id=config_id))


@bluprint_wtware_routes.route('/wtware_restart_service/<int:config_id>', methods=['POST'])
@permissions_required(Permissions.wtware_manage)
def wtware_restart_service(config_id):
    scoped_row(WtwareConfig, config_id)
    flash('Удаленная перезагрузка отключена до настройки аутентифицированного и проверяемого агента.', 'warning')
    return redirect(url_for('wtware.wtware_connect', config_id=config_id))


@bluprint_wtware_routes.route('/wtware_get_current_config/<int:config_id>', methods=['POST'])
@permissions_required(Permissions.wtware_manage)
def wtware_get_current_config(config_id):
    scoped_row(WtwareConfig, config_id)
    flash('Получение файла по SSH отключено: путь /etc/wtware.conf и SSH не являются универсальным интерфейсом WTware.', 'warning')
    return redirect(url_for('wtware.wtware_connect', config_id=config_id))


# ========== СКАЧИВАНИЕ КОНФИГУРАЦИИ ==========

@bluprint_wtware_routes.route('/download_wtware_config/<int:config_id>')
@permissions_required(Permissions.wtware_read)
def download_wtware_config(config_id):
    """Скачивание конфигурационного файла WTware"""
    logger.info("Запуск download_wtware_config, config_id=%s", config_id)
    db_session = db.session

    config = scoped_row(WtwareConfig, config_id)
    try:
        if not config:
            logger.warning("Конфигурация не найдена: config_id=%s", config_id)
            flash('Конфигурация не найдена', 'error')
            return redirect(url_for('wtware.wtware_list'))

        revision_number = request.args.get('revision', type=int)
        revision = None
        if revision_number:
            revision = db_session.query(WtwareConfigRevision).filter_by(
                config_id=config_id, revision=revision_number).first()
            if not revision:
                flash('Ревизия конфигурации не найдена', 'error')
                return redirect(url_for('wtware.wtware_list'))
        config_content = revision.content if revision else render_profile(config)

        safe_name = ''.join(c if c.isalnum() or c in '-_' else '_' for c in config.name)[:80] or 'profile'
        filename = f'{safe_name}_r{revision.revision if revision else "latest"}.conf'
        logger.info("Скачивание конфигурации WTware: config_id=%s, filename=%s",
                     config_id, filename)

        return Response(
            config_content,
            mimetype="text/plain",
            headers={"Content-Disposition": f"attachment; filename=\"{filename}\"",
                     "X-Content-Type-Options": "nosniff"}
        )

    except Exception as e:
        logger.error("Ошибка при скачивании конфигурации WTware config_id=%s: %s",
                      config_id, str(e), exc_info=True)
        flash(f'Ошибка при скачивании: {str(e)}', 'error')
        return redirect(url_for('wtware.wtware_list'))


@bluprint_wtware_routes.route('/wtware_revisions/<int:config_id>')
@permissions_required(Permissions.wtware_read)
def wtware_revisions(config_id):
    config = scoped_row(WtwareConfig, config_id)
    if not config:
        flash('Профиль не найден', 'error')
        return redirect(url_for('wtware.wtware_list'))
    revisions = WtwareConfigRevision.query.filter_by(config_id=config_id).order_by(
        WtwareConfigRevision.revision.desc()).all()
    return render_template('wtware/wtware_revisions.html', wtware_config=config,
                           revisions=revisions)


@bluprint_wtware_routes.route('/wtware_deployments')
@permissions_required(Permissions.wtware_read)
def wtware_deployments():
    """История развертываний конфигураций"""
    logger.info("Запуск wtware_deployments")
    db_session = db.session

    predicate = organization_predicate(WtwareConfig)
    try:
        query = db_session.query(
            WtwareDeployment,
            WtwareConfig.name.label('config_name')
        ).join(
            WtwareConfig, WtwareDeployment.config_id == WtwareConfig.id
        ).filter(predicate).order_by(WtwareDeployment.deployed_at.desc()).limit(50)

        deployments = query.all()
        logger.info("Найдено записей о развертываниях: %d", len(deployments))
        return render_template('wtware/wtware_deployments.html', deployments=deployments)

    except Exception as e:
        logger.error("Ошибка в wtware_deployments: %s", str(e), exc_info=True)
        flash(f'Ошибка при загрузке истории развертываний: {str(e)}', 'error')
        return render_template('wtware/wtware_deployments.html', deployments=[])
