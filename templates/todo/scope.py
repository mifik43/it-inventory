"""Task queries shared by the task list, search and site passports."""
from sqlalchemy import or_

from models import Organization, Todo
from templates.base.organization_utils import ALL_ORGANIZATIONS, selected_organization_scope


def selected_tasks():
    organizations, selected = selected_organization_scope()
    if selected == ALL_ORGANIZATIONS:
        return Todo.query
    return Todo.query.filter(Todo.organization_id.in_([org.id for org in organizations]))


def search_tasks(query, term):
    pattern = f'%{term}%'
    return query.outerjoin(Todo.organization).filter(or_(
        Todo.title.ilike(pattern), Todo.description.ilike(pattern), Organization.name.ilike(pattern),
    ))
