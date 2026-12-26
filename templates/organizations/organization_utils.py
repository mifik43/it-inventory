"""Compatibility import: use one scope and cycle-safe traversal everywhere."""
from templates.base.organization_utils import (
    ALL_ORGANIZATIONS, get_all_children, get_user_visible_organizations,
    filter_by_organization as _filter_by_organization,
)


def filter_by_organization(query, model_class, org_id, user_role=None):
    return _filter_by_organization(query, model_class, org_id)
