"""Organization scoping shared by organization-specific dashboards."""


def organization_dashboard_query(model, organization_id):
    """Return records belonging only to one organization.

    Unassigned records are intentionally never included in an organization
    dashboard, and a missing organization produces an empty query.
    """
    query = model.query
    if organization_id is None:
        return query.filter(model.id.is_(None))
    return query.filter(model.organization_id == organization_id)