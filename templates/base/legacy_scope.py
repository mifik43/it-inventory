"""Fail-closed organization boundaries for legacy organization-owned tables.

Unassigned historical rows are reserved for explicitly all-organization admins.
Never infer ownership from someone opening a record.
"""
from flask import abort
from sqlalchemy import false

from templates.base.organization_utils import (
    ALL_ORGANIZATIONS,
    selected_organization_scope,
)


def organization_predicate(model):
    organizations, selected = selected_organization_scope()
    if selected == ALL_ORGANIZATIONS:
        return model.organization_id.in_([org.id for org in organizations]) | model.organization_id.is_(None)
    if not organizations:
        return false()
    return model.organization_id.in_([org.id for org in organizations])


def scoped_query(model):
    return model.query.filter(organization_predicate(model))


def scoped_row(model, row_id):
    return scoped_query(model).filter(model.id == row_id).first_or_404()


def creation_organization():
    organizations, selected = selected_organization_scope()
    if selected == ALL_ORGANIZATIONS:
        # Legacy unassigned data is visible only to the global administrator.
        return None
    if len(organizations) != 1:
        abort(403)
    return organizations[0].id
