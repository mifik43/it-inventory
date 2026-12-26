from sqlalchemy import or_
from models import PasswordAccess, PasswordEntry, PasswordFolder


def visible_entries(user):
    """Same row-level ACL for search, detail and equipment credential picker."""
    rules = [PasswordEntry.created_by == user.id, PasswordEntry.accesses.any(
        (PasswordAccess.user_id == user.id) & PasswordAccess.can_view.is_(True))]
    if user.organization_id is not None:
        rules.append(PasswordFolder.organization_id == user.organization_id)
    return PasswordEntry.query.join(PasswordFolder).filter(or_(*rules))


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
