import templates.roles.permissions as permissions

from sqlalchemy import delete, func, select

from templates.base.database_helper import db as flask_db, get_db
from models import Permission as ORMPermission, Role as ORMRole, RolePermission as ORMRolePermission, UserRole as ORMUserRole, SystemSettings, User


def _permission_model_for(permission_enum, db):
    permission = db.scalars(select(ORMPermission).filter_by(name=permission_enum.value)).first()
    if permission is None:
        permission = ORMPermission(name=permission_enum.value, description=permissions.Permissions.to_name(permission_enum))
        db.add(permission)
        db.flush()
    return permission


def _role_model_to_domain(role_model):
    if role_model is None:
        return None

    permission_set = set()
    for p in role_model.permissions:
        try:
            permission_set.add(permissions.Permissions(p.name))
        except ValueError:
            continue

    return permissions.Role(
        id=role_model.id,
        name=role_model.name,
        description=role_model.description,
        permissions=permission_set
    )


def _ensure_permissions(db):
    catalog = permissions.Permissions
    # These are additional restrictions on formerly combined capabilities.
    # Seed only when the permission is first created, never after revocation.
    previous = {
        catalog.ipam_read: catalog.devices_read,
        catalog.ipam_manage: catalog.devices_manage,
        catalog.deadlines_read: catalog.devices_read,
        catalog.deadlines_manage: catalog.devices_manage,
        catalog.remote_connect: catalog.devices_read,
        catalog.remote_diagnose: catalog.devices_manage,
        catalog.remote_networks_manage: catalog.devices_manage,
        catalog.chat_cross_org_members: catalog.organizations_manage_all,
        catalog.system_settings_manage: catalog.roles_manage,
    }
    existing_permissions = {name for (name,) in db.execute(select(ORMPermission.name)).all()}
    for p in permissions.Permissions:
        if p.value not in existing_permissions:
            permission = ORMPermission(name=p.value, description=permissions.Permissions.to_name(p))
            db.add(permission)
            if p in previous:
                holders = db.scalars(select(ORMRole).join(ORMRole.permissions)
                                     .where(ORMPermission.name == previous[p].value)).all()
                for role in holders:
                    role.permissions.append(permission)
            # ITSM is a new privileged workspace; only the full built-in
            # administration role gets the new rights on first registration.
            if p.value in permissions.ITSM_RIGHT_NAMES:
                for role in db.scalars(select(ORMRole).where(ORMRole.name == 'SuperAdmin')):
                    role.permissions.append(permission)
            # Seed built-in roles once on upgrade. Later revocations must survive restarts.
            if p in (permissions.Permissions.audit_view, permissions.Permissions.sites_read, permissions.Permissions.sites_manage,
                     permissions.Permissions.helpdesk_submit, permissions.Permissions.helpdesk_manage, permissions.Permissions.social_approve,
                     permissions.Permissions.social_publish, permissions.Permissions.social_accounts_manage,
                     permissions.Permissions.social_analytics, permissions.Permissions.social_analytics_manage,
                     permissions.Permissions.news_manage, permissions.Permissions.news_publish_global,
                     permissions.Permissions.inventory_read, permissions.Permissions.inventory_manage,
                     permissions.Permissions.warehouse_read, permissions.Permissions.warehouse_manage,
                     catalog.organizations_observe_all, catalog.organizations_observe_children, catalog.helpdesk_observe,
                     catalog.kkm_operate, catalog.kkm_networks_manage, catalog.todo_submit):
                names = ['SuperAdmin', 'Reader'] if p.value.endswith('_read') else ['SuperAdmin']
                for role in db.scalars(select(ORMRole).where(ORMRole.name.in_(names))):
                    role.permissions.append(permission)
    db.flush()


def find_role_by_name(name:str, db = get_db()):
    role_model = db.scalars(select(ORMRole).filter_by(name=name)).first()
    return _role_model_to_domain(role_model)

def find_role_by_id(id:int, db = get_db()):
    role_model = db.get(ORMRole, id)
    return _role_model_to_domain(role_model)


def remove_permissions_for_role(id:int, db = get_db(), commit = True):
    print(f"Удаляем разрешения для роли с id={id}")
    db.execute(delete(ORMRolePermission).where(ORMRolePermission.role_id == id))
    if commit:
        db.commit()


def save_role_permissions(role : permissions.Role, db = get_db(), commit = True):
    orm_role = db.get(ORMRole, role.id)
    if orm_role is None:
        raise ValueError(f"Role with id {role.id} not found")

    print(f"Обновляем разрешения роли с id={role.id} ({role.name})")
    orm_role.permissions = [_permission_model_for(p, db) for p in role.permissions]

    if commit:
        db.commit()


def update_role(role : permissions.Role, db = get_db(), commit = True):
    print(f"Обновляем роль {role}")

    orm_role = db.get(ORMRole, role.id)
    if orm_role is None:
        raise ValueError(f"Role with id {role.id} not found")

    orm_role.name = role.name
    orm_role.description = role.description
    save_role_permissions(role, db, False)

    if commit:
        db.commit()


def save_role(role : permissions.Role, db = get_db(), commit = True):
    print(f"Сохраняем роль {role}")

    existing_role = find_role_by_name(role.name, db)
    if existing_role is not None:
        raise ValueError(f"Роль с именем \"{role.name}\" уже существует")

    if role.id is None:
        orm_role = ORMRole(name=role.name, description=role.description)
        db.add(orm_role)
        db.flush()
        role.id = orm_role.id
        print(f"Новый id роли: {role.id}")
    else:
        orm_role = ORMRole(id=role.id, name=role.name, description=role.description)
        db.add(orm_role)
        db.flush()

    save_role_permissions(role, db, False)

    if commit:
        db.commit()

def remove_role(id:int, db = get_db(), commit = True):
    print(f"Удаляем роль с id={id}")
    db.execute(delete(ORMRolePermission).where(ORMRolePermission.role_id == id))
    db.execute(delete(ORMUserRole).where(ORMUserRole.role_id == id))
    orm_role = db.get(ORMRole, id)
    if orm_role is not None:
        db.delete(orm_role)
    if commit:
        db.commit()

def read_role_permissions(id, db = get_db()):
    orm_role = db.get(ORMRole, id)
    if orm_role is None:
        return set()

    permission_set = set()
    for perm in orm_role.permissions:
        try:
            permission_set.add(permissions.Permissions(perm.name))
        except ValueError:
            continue
    return permission_set

def read_all_roles(db = get_db()) -> list[permissions.Role]:
    orm_roles = db.scalars(select(ORMRole).order_by(ORMRole.id)).all()
    return [_role_model_to_domain(role) for role in orm_roles]

def remove_all_roles_from_user(user_id:int, db = get_db(), commit = True):
    print(f"Удаляем все роли у пользователя c id={user_id}")
    db.execute(delete(ORMUserRole).where(ORMUserRole.user_id == user_id))
    if commit:
        db.commit()

def save_roles_to_user(user_id:int, roles:list[permissions.Role], db = get_db(), commit = True):
    remove_all_roles_from_user(user_id, db, False)
    for role in roles:
        print(f"Сохраняем роль {role.name} для пользователя с id={user_id}")
        db.add(ORMUserRole(role_id=role.id, user_id=user_id))
    if commit:
        db.commit()

def save_roles_to_user_by_id(user_id:int, role_ids:list[int], db = get_db(), commit = True):
    remove_all_roles_from_user(user_id, db, False)
    for role_id in role_ids:
        print(f"Сохраняем роль {role_id} для пользователя с id={user_id}")
        db.add(ORMUserRole(role_id=role_id, user_id=user_id))
    if commit:
        db.commit()

def read_roles_for_user(user_id:int, db = get_db()) -> list[permissions.Role]:
    orm_roles = db.scalars(
        select(ORMRole)
        .join(ORMUserRole, ORMRole.id == ORMUserRole.role_id)
        .where(ORMUserRole.user_id == user_id)
        .order_by(ORMRole.id)
    ).all()
    return [_role_model_to_domain(role) for role in orm_roles]

def init_default_admin_role(db):
    _ensure_permissions(db)

    role_count = db.scalar(select(func.count()).select_from(ORMRole))
    if role_count == 0:
        print("Ролей не найдено. Создаём роль админа по умолчанию")
        admin_role = permissions.create_full_access_role()
        save_role(admin_role, db, False)

        reader_role = permissions.create_read_only_role()
        save_role(reader_role, db, False)
        

APPLICANT_ROLE_NAME = 'Заявитель HelpDesk'


def seed_applicant_role(db):
    """Create the least-privilege role once, without overriding admin choices."""
    key = 'helpdesk_applicant_role_seeded_v1'
    if db.scalars(select(SystemSettings).filter_by(key=key)).first():
        return
    name = APPLICANT_ROLE_NAME
    if find_role_by_name(name, db) is None:
        save_role(permissions.Role(id=None, name=name,
            description='Только свои заявки и переписка с техподдержкой. Назначайте без других ролей.',
            permissions={permissions.Permissions.helpdesk_submit}), db, False)
    db.add(SystemSettings(key=key, value='true'))
    db.flush()


CHAT_ACCESS_SEED = 'chat_access_permissions_seeded_v1'


def seed_chat_access(db):
    """Preserve old staff chat access once without opening applicant-only accounts."""
    from templates.roles.catalog import LEGACY_NAMES
    P = permissions.Permissions
    if db.scalars(select(SystemSettings).filter_by(key=CHAT_ACCESS_SEED)).first():
        return
    chat = _permission_model_for(P.chat_access, db)
    rows = db.scalars(select(ORMRole).order_by(ORMRole.id)).all()
    # Existing role holders other than HelpDesk-only/empty roles could chat
    # already. Do not grant the new right to either of those special cases.
    old_rights = {role.id: {item.name for item in role.permissions} - LEGACY_NAMES - {P.chat_access.value}
                  for role in rows}
    for role in rows:
        if old_rights[role.id] - {P.helpdesk_submit.value} and chat not in role.permissions:
            role.permissions.append(chat)
    db.flush()

    # Some old, active staff had no live role or rights at all and could still
    # chat. Preserve only their existing access with a narrowly scoped role.
    roles_by_user = {}
    for user_id, role_id in db.execute(select(ORMUserRole.user_id, ORMUserRole.role_id)):
        roles_by_user.setdefault(user_id, set()).add(role_id)
    row_lookup = {role.id: role for role in rows}
    fallback = None
    for uid in db.scalars(select(User.id).where(User.is_active.is_(True)).order_by(User.id)):
        assigned = [row_lookup[rid] for rid in roles_by_user.get(uid, set()) if rid in row_lookup]
        prior = set().union(*(old_rights[r.id] for r in assigned))
        applicant = (prior == {P.helpdesk_submit.value} or
                     (not prior and any(r.name == APPLICANT_ROLE_NAME for r in assigned)))
        if applicant or any(chat in r.permissions for r in assigned):
            continue
        if fallback is None:
            base = 'Доступ к чату (перенос)'
            name, number = base, 1
            existing_names = {r.name for r in rows}
            while name in existing_names:
                number += 1
                name = f'{base} {number}'
            fallback = ORMRole(name=name, description='Сохраняет прежний доступ к чату сотрудников без действующих ролей.', permissions=[chat])
            db.add(fallback)
            db.flush()
        db.add(ORMUserRole(user_id=uid, role_id=fallback.id))
    db.add(SystemSettings(key=CHAT_ACCESS_SEED, value='true'))
    db.flush()


def create_roles_tables(db):
    bind = None
    if hasattr(db, 'get_bind'):
        bind = db.get_bind()
    elif hasattr(db, 'bind'):
        bind = db.bind

    if bind is None:
        raise RuntimeError('Unable to determine bind for create_roles_tables')

    flask_db.metadata.create_all(bind=bind)
    _ensure_permissions(db)
    init_default_admin_role(db)
    seed_applicant_role(db)
    seed_chat_access(db)
