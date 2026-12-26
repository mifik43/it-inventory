-- Install the pre-existing expense ledger first on older populated databases.
CREATE TABLE IF NOT EXISTS internal_expenses (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    month DATE NOT NULL,
    category VARCHAR(20) NOT NULL,
    amount_kopecks BIGINT NOT NULL,
    description VARCHAR(250) NOT NULL,
    created_by INTEGER NOT NULL,
    created_at TIMESTAMP NOT NULL,
    request_key VARCHAR(36) NOT NULL UNIQUE,
    reversal_of INTEGER UNIQUE REFERENCES internal_expenses(id)
);
CREATE INDEX IF NOT EXISTS ix_internal_expenses_org_month ON internal_expenses (organization_id, month);
CREATE TABLE IF NOT EXISTS it_budget_revisions (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    month DATE NOT NULL,
    category VARCHAR(20) NOT NULL,
    version INTEGER NOT NULL,
    limit_kopecks BIGINT NOT NULL,
    reason VARCHAR(250) NOT NULL,
    actor_id INTEGER NOT NULL,
    created_at TIMESTAMP NOT NULL,
    CONSTRAINT uq_it_budget_revision UNIQUE (organization_id, month, category, version),
    CONSTRAINT ck_it_budget_limit CHECK (limit_kopecks >= 0 AND version >= 1),
    CONSTRAINT ck_it_budget_category CHECK (category IN ('telecom', 'software', 'hardware'))
);
CREATE TABLE IF NOT EXISTS it_purchases (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    month DATE NOT NULL,
    category VARCHAR(20) NOT NULL,
    title VARCHAR(200) NOT NULL,
    supplier VARCHAR(200) NOT NULL,
    planned_kopecks BIGINT NOT NULL,
    status VARCHAR(16) NOT NULL,
    version INTEGER NOT NULL,
    request_key VARCHAR(36) NOT NULL UNIQUE,
    expense_id INTEGER UNIQUE REFERENCES internal_expenses(id),
    created_by INTEGER NOT NULL,
    created_at TIMESTAMP NOT NULL,
    CONSTRAINT ck_it_purchase_amount CHECK (planned_kopecks > 0 AND version >= 1),
    CONSTRAINT ck_it_purchase_category CHECK (category IN ('telecom', 'software', 'hardware')),
    CONSTRAINT ck_it_purchase_status CHECK (status IN ('planned', 'approved', 'ordered', 'received', 'posted', 'cancelled')),
    CONSTRAINT ck_it_purchase_expense CHECK ((status = 'posted') = (expense_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS ix_it_purchase_org_month_status ON it_purchases (organization_id, month, status);
CREATE TABLE IF NOT EXISTS it_purchase_events (
    id SERIAL PRIMARY KEY,
    purchase_id INTEGER NOT NULL REFERENCES it_purchases(id),
    version INTEGER NOT NULL,
    status VARCHAR(16) NOT NULL,
    reason VARCHAR(250) NOT NULL,
    actor_id INTEGER NOT NULL,
    created_at TIMESTAMP NOT NULL,
    CONSTRAINT uq_it_purchase_event_version UNIQUE (purchase_id, version)
);
