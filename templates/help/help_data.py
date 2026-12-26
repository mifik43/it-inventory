from datetime import UTC, datetime

from .help_topics import HELP_CONTENT

# Сопоставление endpoint-префиксов с ключами справки
ENDPOINT_TO_HELP = {
    'index': 'dashboard',
    'news.': 'news',
    'notifications.': 'notifications',
    'audit.': 'audit',
    'availability.': 'monitoring',
    'monitoring.': 'backup',
    'db_monitoring.': 'backup',
    'deadlines.': 'deadlines',
    'ipam.': 'ipam',
    'inventory.': 'inventory',
    'warehouse.': 'warehouse',
    'helpdesk.statistics': 'helpdesk_statistics',
    'helpdesk.': 'helpdesk',
    'sites.': 'sites',
    'devices.connections': 'remote_access',
    'devices.connection_history': 'remote_access',
    'devices.equipment': 'remote_access',
    'devices.edit_equipment': 'remote_access',
    'devices.': 'devices',
    'global_search.': 'search',
    'chat.': 'chat',
    'documents.': 'documents',
    'expenses.': 'expenses',
    'kkm.': 'kkm',
    'time_tracking.': 'time_tracking',
    'providers.': 'providers',
    'organizations.': 'organizations',
    'guest_wifi.': 'guest_wifi',
    'cubes.': 'cubes',
    'todo.': 'todo',
    'shifts.': 'shifts',
    'articles.': 'articles',
    'notes.': 'notes',
    'users.profile': 'account',
    'users.change_password': 'account',
    'users.': 'users',
    'roles.': 'roles',
    'password_manager.': 'password_manager',
    'network_scan.graph_list': 'network_graph',
    'network_scan.create_graph': 'network_graph',
    'network_scan.view_graph': 'network_graph',
    'network_scan.': 'network_scan',
    'security_scan.': 'security_scan',
    'checklist.': 'checklist',
    'marketing.': 'social',
    'publication.': 'publication',
    'marketing_media.': 'marketing_media',
    'marketing_analytics.': 'marketing_analytics',
    'social.': 'social',
    'wtware.': 'wtware',
    'script.': 'scripts',
    'help.': 'help',
    'admin_modules.': 'admin_modules',
    'admin_settings.': 'admin_settings',
}

def get_help_for_endpoint(endpoint):
    """Возвращает ключ справки по endpoint."""
    if not endpoint:
        return None
    if endpoint in ENDPOINT_TO_HELP:
        return ENDPOINT_TO_HELP[endpoint]
    for prefix, key in ENDPOINT_TO_HELP.items():
        if prefix.endswith('.') and endpoint.startswith(prefix):
            return key
    return None

def sync_section(section, data):
    """Update an unmodified built-in section, retaining its original row ID."""
    from models import HelpBlock
    from templates.base.database_helper import db

    changed = (section.title != data['title'] or section.icon != data.get('icon', 'bi-question-circle')
               or section.description != data.get('description', ''))
    section.title = data['title']
    section.icon = data.get('icon', 'bi-question-circle')
    section.description = data.get('description', '')
    # Handle older duplicate indexes without retaining stale blocks.
    existing = {}
    for block in section.blocks.all():
        if block.order_index in existing:
            changed = True
            db.session.delete(block)
        else:
            existing[block.order_index] = block
    blocks = data.get('sections', [])
    for idx, item in enumerate(blocks):
        block = existing.get(idx)
        if block is None:
            changed = True
            db.session.add(HelpBlock(section_id=section.id, order_index=idx,
                                     title=item['title'], content=item['content']))
        else:
            changed = changed or block.title != item['title'] or block.content != item['content']
            block.title, block.content = item['title'], item['content']
    for idx, block in existing.items():
        if idx is None or idx < 0 or idx >= len(blocks):
            changed = True
            db.session.delete(block)
    if changed:
        section.updated_at = datetime.now(UTC).replace(tzinfo=None)


def init_help_db():
    """Seed/update built-ins; never overwrite a section explicitly edited by staff."""
    from models import HelpSection
    from templates.base.database_helper import db

    created = 0
    for key, data in HELP_CONTENT.items():
        section = HelpSection.query.filter_by(key=key).first()
        if section is None:
            section = HelpSection(key=key, title=data['title'])
            db.session.add(section)
            db.session.flush()
            created += 1
        elif section.updated_by is not None:
            continue
        sync_section(section, data)
    db.session.commit()
    print(f"[HELP] Инициализировано разделов: {created}")
    return created
