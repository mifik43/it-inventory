"""Organization-local configuration items; no copies of source secrets or addresses."""
from models import db

KINDS = ('service', 'device', 'provider', 'site', 'network', 'kkm')
SOURCE_COLUMNS = {kind: kind + '_id' for kind in KINDS if kind != 'service'}


def shape_sql():
    alternatives = []
    for kind in KINDS:
        fields = [f"kind = '{kind}'", 'name IS NOT NULL' if kind == 'service' else 'name IS NULL']
        fields += [column + (' IS NOT NULL' if key == kind else ' IS NULL')
                   for key, column in SOURCE_COLUMNS.items()]
        alternatives.append('(' + ' AND '.join(fields) + ')')
    return ' OR '.join(alternatives)


class CmdbItem(db.Model):
    __tablename__ = 'cmdb_items'
    __table_args__ = (
        db.UniqueConstraint('organization_id', 'id', name='uq_cmdb_item_org_id'),
        db.UniqueConstraint('organization_id', 'name', name='uq_cmdb_service_name'),
        *(db.UniqueConstraint('organization_id', column, name=f'uq_cmdb_{column}')
          for column in SOURCE_COLUMNS.values()),
        db.CheckConstraint(shape_sql(), name='ck_cmdb_item_shape'),
        db.CheckConstraint('name IS NULL OR length(name) BETWEEN 1 AND 160', name='ck_cmdb_item_name'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id'), nullable=False, index=True)
    kind = db.Column(db.String(12), nullable=False)
    name = db.Column(db.String(160))  # user-entered service label only
    device_id = db.Column(db.Integer, db.ForeignKey('devices.id', ondelete='RESTRICT'), index=True)
    provider_id = db.Column(db.Integer, db.ForeignKey('providers.id', ondelete='RESTRICT'), index=True)
    site_id = db.Column(db.Integer, db.ForeignKey('inventory_sites.id', ondelete='RESTRICT'), index=True)
    network_id = db.Column(db.Integer, db.ForeignKey('ip_subnets.id', ondelete='RESTRICT'), index=True)
    kkm_id = db.Column(db.String(128), db.ForeignKey('kkm_registry_objects.object_id', ondelete='RESTRICT'), index=True)


class CmdbDependency(db.Model):
    """Upstream supplies dependent; failure can potentially affect dependent."""
    __tablename__ = 'cmdb_dependencies'
    __table_args__ = (
        db.ForeignKeyConstraint(['organization_id', 'upstream_id'], ['cmdb_items.organization_id', 'cmdb_items.id'],
                                ondelete='CASCADE', name='fk_cmdb_edge_upstream'),
        db.ForeignKeyConstraint(['organization_id', 'dependent_id'], ['cmdb_items.organization_id', 'cmdb_items.id'],
                                ondelete='CASCADE', name='fk_cmdb_edge_dependent'),
        db.UniqueConstraint('organization_id', 'upstream_id', 'dependent_id', name='uq_cmdb_edge'),
        db.CheckConstraint('upstream_id != dependent_id', name='ck_cmdb_edge_no_self'),
        db.Index('ix_cmdb_edge_dependent', 'organization_id', 'dependent_id'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, nullable=False)
    upstream_id = db.Column(db.Integer, nullable=False)
    dependent_id = db.Column(db.Integer, nullable=False)
